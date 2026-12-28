"""Chronological holdout of the monthly short-call hedging experiment.

This opt-in local study never fetches data or publishes anything. Synthetic mode
exercises the same contract selection, Black-76 IV inference and execution engine;
it is not a historical backtest or evidence of profitable trading.
"""

import argparse
import hashlib
import json
import platform
from datetime import date, datetime, timedelta
from itertools import groupby
from pathlib import Path

import numpy as np
import pandas as pd
import scipy

from backtest import simulate, summarize
from fetch_nse import DataError, MAX_ZIP_BYTES, iso_day, read_archive, read_calendar
from prepare import choose_contract, match_contract, normalized
from pricing import price
from run_research import SETTINGS, IST, _check_month_coverage, _window, write_json

# Locked before running the example. Estimate the band on calibration months only.
BANDS = (.05, .10, .15, .20, .25, .30)
RISK_TOLERANCE = .05
MIN_TRAIN_MONTHS = 12
MIN_HOLDOUT_MONTHS = 6
COST_SCENARIOS = {
    "base": (2, 10),    # futures notional bps / option premium bps per trade
    "wide": (5, 25),
    "stress": (10, 50),
}
SYNTHETIC_SEED = 20261229
BOOTSTRAP_SEED = 271228
BOOTSTRAP_DRAWS = 2000
BLOCK_MONTHS = 3


def prepare_cohorts(sessions, contracts):
    """Select the first-session eligible pair only, then require all quotes."""
    cohorts = []
    for month, dates in groupby(sessions, key=lambda d: d.strftime("%Y-%m")):
        days = list(dates)
        if len(days) < 2:
            raise DataError(f"{month}: fewer than two sessions")
        try:
            frame = normalized(contracts(day, SETTINGS["symbol"]) for day in days)
            strike, expiry = choose_contract(frame, days, SETTINGS["kind"], SETTINGS["expiry_buffer_days"])
            panel = match_contract(frame, days, strike, expiry, SETTINGS["kind"], SETTINGS["rate"])
        except DataError as exc:
            raise DataError(f"{month}: {exc}") from None
        cohorts.append((month, panel))
    return cohorts


def split_cohorts(cohorts, holdout_start):
    """Require contiguous full months, no overlapping train/test and no silent skips."""
    boundary = pd.Period(holdout_start, freq="M")
    if holdout_start.day != 1:
        raise DataError("holdout start must be the first day of a calendar month")
    if not cohorts:
        raise DataError("empty study")
    keys = [month for month, _ in cohorts]
    if keys != [str(p) for p in pd.period_range(keys[0], keys[-1], freq="M")]:
        raise DataError("cohorts must be strictly ordered, unique and contiguous")
    train = [(m, p) for m, p in cohorts if pd.Period(m, freq="M") < boundary]
    holdout = [(m, p) for m, p in cohorts if pd.Period(m, freq="M") >= boundary]
    if len(train) < MIN_TRAIN_MONTHS or len(holdout) < MIN_HOLDOUT_MONTHS:
        raise DataError(f"need >= {MIN_TRAIN_MONTHS} calibration and >= {MIN_HOLDOUT_MONTHS} holdout months")
    return train, holdout


def run_policy(cohorts, policy, band=.15, shock=.01, costs=COST_SCENARIOS["base"]):
    blocks = []
    for month, panel in cohorts:
        ledger = simulate(
            panel, policy=policy, band=band, shock=shock,
            cost_bps=costs[0], option_cost_bps=costs[1],
            option_lot=panel.NewBrdLotQty_option.iloc[0],
            futures_lot=panel.NewBrdLotQty_future.iloc[0],
            option_lots=SETTINGS["option_lots"],
        )
        ledger["month"] = month
        if ledger.hedge.iloc[-1] != 0:
            raise AssertionError("cohort exit must be flat")
        blocks.append(ledger)
    if not blocks:
        raise DataError("empty policy cohort list")
    return pd.concat(blocks, ignore_index=True)


def metrics(ledger):
    result = summarize(ledger, SETTINGS["capital"])
    result.update(
        gross_pnl=float((ledger.pnl + ledger.cost).sum()),
        option_cost=float(ledger.option_cost.sum()),
        worst_day=float(ledger.pnl.min()),
        mean_daily_pnl=float(ledger.pnl.mean()),
        daily_pnl_std=float(ledger.pnl.std()),
        days=len(ledger),
        months=ledger.month.nunique(),
        losing_months=int((ledger.groupby("month").pnl.sum() < 0).sum()),
    )
    return result


def calibrate(train):
    """Minimize futures hedge cost subject to daily's tail loss/drawdown +5%.

    Compare all candidate bands only to calibration daily baseline. If none is
    feasible, lock the daily hedge and reveal that adaptive failed selection.
    This cannot access holdout data.
    """
    daily = metrics(run_policy(train, "daily"))
    es_limit = daily["es_95"] + RISK_TOLERANCE * abs(daily["es_95"])
    dd_limit = daily["max_drawdown"] * (1 + RISK_TOLERANCE)
    candidates = []
    for band in BANDS:
        m = metrics(run_policy(train, "adaptive", band=band))
        feasible = m["es_95"] <= es_limit and m["max_drawdown"] <= dd_limit
        candidates.append({"band": band, "feasible": bool(feasible), **m})
    feasible = [c for c in candidates if c["feasible"]]
    if feasible:
        best = min(feasible, key=lambda c: (c["hedge_cost"], -c["pnl"], c["band"]))
        chosen = {"policy": "adaptive", "band": best["band"], "shock": .01}
    else:
        chosen = {"policy": "daily", "band": .15, "shock": .01}
    return {
        "objective": "minimum calibration futures cost subject to 5% ES and drawdown tolerance vs daily",
        "base_cost_bps": dict(futures=2, option=10),
        "limits": {"es_95": es_limit, "max_drawdown": dd_limit},
        "daily": daily,
        "candidates": candidates,
        "selection": chosen,
        "fallback_to_daily": not bool(feasible),
    }


def paired_blocks(daily, alternative):
    """Paired circular moving-block bootstrap of mean monthly net P&L difference.

    Resample adjacent 3-month blocks; monthly differences stay paired. With
    limited cohorts the interval is exploratory, not a statistical edge claim.
    """
    if not daily[["month", "date"]].reset_index(drop=True).equals(
            alternative[["month", "date"]].reset_index(drop=True)):
        raise ValueError("comparison requires identical dates and cohort membership")
    a = daily.groupby("month", sort=False).pnl.sum()
    b = alternative.groupby("month", sort=False).pnl.sum()
    if not a.index.equals(b.index):
        raise ValueError("comparison requires identical dates and cohort membership")
    difference = (b - a).to_numpy()
    n = len(difference)
    rng = np.random.default_rng(BOOTSTRAP_SEED)
    starts = rng.integers(0, n, size=(BOOTSTRAP_DRAWS, int(np.ceil(n / BLOCK_MONTHS))))
    idx = ((starts[..., None] + np.arange(BLOCK_MONTHS)) % n).reshape(BOOTSTRAP_DRAWS, -1)[:, :n]
    means = difference[idx].mean(axis=1)
    return {
        "months": n,
        "mean_monthly_net_pnl_difference": float(difference.mean()),
        "percentile_interval_95": [float(v) for v in np.quantile(means, [.025, .975])],
        "positive_months": int((difference > 0).sum()),
        "seed": BOOTSTRAP_SEED,
        "draws": BOOTSTRAP_DRAWS,
        "block_months": BLOCK_MONTHS,
        "interpretation": "exploratory paired resampling, not a proof of profitability",
    }


def validate(cohorts, holdout_start):
    train, holdout = split_cohorts(cohorts, holdout_start)
    calibration = calibrate(train)
    fixed = {
        "unhedged": {"policy": "unhedged", "band": .15, "shock": .01},
        "daily": {"policy": "daily", "band": .15, "shock": .01},
        # Isolate gamma adaptation from merely avoiding small rebalances.
        "static_band": {"policy": "adaptive", "band": .15, "shock": 0.0},
        "gamma_fixed": {"policy": "adaptive", "band": .15, "shock": .01},
        "calibrated_or_daily": calibration["selection"],
    }
    scenarios = {}
    for name, costs in COST_SCENARIOS.items():
        ledgers = {k: run_policy(holdout, **setting, costs=costs) for k, setting in fixed.items()}
        m = {k: metrics(ledger) for k, ledger in ledgers.items()}
        comparisons = {}
        for k, ledger in ledgers.items():
            if k == "daily":
                continue
            comparisons[k] = {
                "net_pnl_difference_vs_daily": m[k]["pnl"] - m["daily"]["pnl"],
                "futures_cost_saved_vs_daily": m["daily"]["hedge_cost"] - m[k]["hedge_cost"],
                "turnover_saved_vs_daily": m["daily"]["turnover"] - m[k]["turnover"],
                "es_95_difference_vs_daily": m[k]["es_95"] - m["daily"]["es_95"],
                "max_drawdown_difference_vs_daily": m[k]["max_drawdown"] - m["daily"]["max_drawdown"],
                "holdout_risk_within_tolerance": (
                    m[k]["es_95"] <= m["daily"]["es_95"] + RISK_TOLERANCE * abs(m["daily"]["es_95"])
                    and m[k]["max_drawdown"] <= m["daily"]["max_drawdown"] * (1 + RISK_TOLERANCE)
                ),
                "paired_month_bootstrap": paired_blocks(ledgers["daily"], ledger),
            }
        scenarios[name] = {
            "futures_notional_bps_per_trade": costs[0],
            "option_premium_bps_per_trade": costs[1],
            "holdout_metrics": m,
            "holdout_comparisons_vs_daily": comparisons,
        }
    return {
        "calibration_months": [m for m, _ in train],
        "holdout_months": [m for m, _ in holdout],
        "calibration": calibration,
        "policies": fixed,
        "scenarios": scenarios,
    }


def synthetic_contracts():
    """Deterministic UDiFF-shaped fake marks and fake trading calendar, no NSE data.

    Independent shocks create a mixture of calm/volatile and gapping regimes.
    Option prices are Black-76 values, *not* bid/ask observations or actual fills.
    Dates are weekday labels, including fake exchange holidays.
    """
    rng = np.random.default_rng(SYNTHETIC_SEED)
    sessions = [d.date() for d in pd.bdate_range("2024-01-01", "2025-12-31")]
    observations = {}
    previous = 22500.0
    for i, (month, dates) in enumerate(groupby(sessions, key=lambda d: d.strftime("%Y-%m"))):
        days = list(dates)
        expiry = days[-1] + timedelta(days=28)
        anchor = round(previous / 100) * 100
        sigma = [.12, .25, .40, .18][i % 4]
        for day in days:
            gap = sigma * .35 / np.sqrt(252) * rng.normal()
            # Occasional known synthetic gap regime; no future data used to hedge.
            if i % 4 == 2 and rng.random() < .12:
                gap += rng.choice([-1., 1.]) * .025
            opn = previous * np.exp(gap)
            close = opn * np.exp(sigma * .9 / np.sqrt(252) * rng.normal())
            iv_close = float(np.clip(sigma + .04 + .012 * rng.normal(), .08, .65))
            iv_open = float(np.clip(sigma + .04 + .012 * rng.normal(), .08, .65))
            t = (expiry - day).days / 365
            fields = ["TradDt", "TckrSymb", "FinInstrmTp", "XpryDt", "StrkPric",
                      "OptnTp", "OpnPric", "ClsPric", "NewBrdLotQty", "TtlTradgVol"]
            rows = [[day.isoformat(), "NIFTY", "IDF", expiry.isoformat(), 0, "",
                     opn, close, 25, 1000]]
            for strike in (anchor - 100, anchor, anchor + 100):
                rows.append([day.isoformat(), "NIFTY", "IDO", expiry.isoformat(), strike, "CE",
                             price(opn, strike, t, .06, iv_open),
                             price(close, strike, t, .06, iv_close), 25, 1000])
            observations[day] = pd.DataFrame(rows, columns=fields)
            previous = close
    return sessions, observations


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--synthetic", action="store_true")
    parser.add_argument("--raw-dir", type=Path)
    parser.add_argument("--calendar", type=Path)
    parser.add_argument("--start", type=iso_day)
    parser.add_argument("--end", type=iso_day)
    parser.add_argument("--holdout-start", type=iso_day)
    parser.add_argument("--authorized-local", action="store_true",
                        help="confirm the data agreement permits local storage AND this backtest")
    parser.add_argument("--output", type=Path, default=Path("data/oos_validation.json"))
    args = parser.parse_args(argv)
    if args.synthetic:
        if any([args.raw_dir, args.calendar, args.start, args.end, args.holdout_start, args.authorized_local]):
            parser.error("synthetic mode has a locked calendar and holdout boundary; no real input allowed")
        sessions, fixture = synthetic_contracts()
        cohorts = prepare_cohorts(sessions, lambda day, _symbol: fixture[day])
        boundary = date(2025, 1, 1)
        provenance = {
            "data_kind": "synthetic Black-76 fixture, not historical NSE data",
            "generator_seed": SYNTHETIC_SEED,
            "calendar": "weekdays only, not NSE session calendar",
        }
    else:
        if not all([args.raw_dir, args.calendar, args.start, args.end, args.holdout_start, args.authorized_local]):
            parser.error("licensed local mode requires raw-dir, calendar, start, end, holdout-start and authorized-local; no fetch")
        start, end = _window(args.start, args.end, datetime.now(IST))
        calendar_bytes = args.calendar.read_bytes()
        sessions = read_calendar(calendar_bytes, start, end)
        _check_month_coverage(sessions, start, end)
        digest = hashlib.sha256(calendar_bytes)

        def contracts(day, symbol):
            path = args.raw_dir / f"{day:%Y%m%d}.zip"
            if not path.is_file() or path.stat().st_size > MAX_ZIP_BYTES:
                raise DataError("missing or oversized local archive")
            raw = path.read_bytes()
            digest.update(day.isoformat().encode("ascii"))
            digest.update(hashlib.sha256(raw).digest())
            return read_archive(raw, day, symbol)

        cohorts = prepare_cohorts(sessions, contracts)
        boundary = args.holdout_start
        provenance = {
            "data_kind": "user-authorized local UDiFF archives",
            "input_hash_sha256": digest.hexdigest(),
            "calendar": "user-supplied validated trading sessions",
            "publication": "private output; no derived publication authorization assumed",
        }
    result = validate(cohorts, boundary)
    payload = {
        "schema": 1,
        "provenance": provenance,
        "calendar_from": sessions[0].isoformat(),
        "calendar_through": sessions[-1].isoformat(),
        "holdout_start": boundary.isoformat(),
        "versions": {"python": platform.python_version(), "numpy": np.__version__,
                     "pandas": pd.__version__, "scipy": scipy.__version__},
        "settings": SETTINGS,
        "limitations": ["cost scenarios are not broker/exchange fee schedules",
                        "OHLC proxy fills omit market impact, spreads, financing and actual margin",
                        "one short-call position with matched futures per month, not live trading",
                        "small number of monthly cohorts; holdout inference is exploratory"],
        **result,
    }
    write_json(args.output, payload)
    print(f"Completed {len(result['calibration_months'])} calibration and "
          f"{len(result['holdout_months'])} holdout cohorts. "
          f"Data: {provenance['data_kind']}. Private output saved.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (DataError, OSError) as exc:
        raise SystemExit(str(exc)) from None
