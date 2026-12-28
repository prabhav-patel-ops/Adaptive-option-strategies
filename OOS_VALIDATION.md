# Adaptive options: chronological holdout protocol

**Status:** implemented and tested on synthetic data only. Historical NIFTY results remain pending an authorized archive collection. This study is an engineering and research-methodology demonstration, not live trading, an actual historical return, or evidence of an exploitable edge.

## Question and benchmark design

Can gamma-sensitive delta rebalancing reduce futures hedge costs without materially increasing downside risk relative to a daily delta hedge? We start each complete calendar month with the same selected same-expiry futures/call pair, short 10 option lots at the next open, mark each leg to close and liquidate on the final close. The futures order is decided using only the previous close's option IV and Black-76 Greeks; execution is whole futures lots at the next open. No rollover after observing future prices. See [Research protocol](RESEARCH.md) for contract validation, lot sizes and calendars.

Five policies on the **identical** held-out cohorts:

1. Unhedged: the same short call with no futures protection.
2. Daily: nearest whole-lot delta target every session.
3. Static deadband: ignore drift up to 0.15; isolates reduction in turnover from any gamma effect.
4. Fixed gamma-aware rule: deadband = 0.15 / (1 + abs(gamma × futures close × 1% shock) / 0.15).
5. Calibrated adaptive (or daily fallback): choose one band from {0.05, 0.10, 0.15, 0.20, 0.25, 0.30} using **only** the calibration months at base assumed costs. Minimize calibration futures hedge cost subject to expected shortfall and maximum drawdown no worse than daily +5%; tie-break on net P&L then smaller band. If none qualifies, retain daily and report the fallback.

Specify the first held-out month before running. The program requires ≥12 contiguous calibration months and ≥6 contiguous holdout months; all complete months and scheduled quotes must be present. No gaps or silently dropped cohorts. Do not change the chosen rule when evaluating the holdout or the cost scenarios. If extending or tuning after seeing the result, reserve an untouched subsequent holdout. Month-end dates and the expiry eligibility cutoff must refer to a schedule available at the initial decision; for actual history, verify the as-known calendar if special sessions change it.

Base, wider, and stress **assumed per-trade** cost scenarios are respectively 2/10, 5/25 and 10/50 bps on futures notional / option premium. Entry, rebalance and exit costs are debited separately. They are sensitivity assumptions, not verified NSE/broker charges. Open/close marks are execution proxies; fill quality, bid/ask spreads, tax/fees, financing, margin feasibility, capital calls and market impact are not reconstructed. The ₹2 million reference capital is a fixed reporting denominator, not a certified margin amount.

Report INR gross/net P&L, hedge/option cost, turnover, Sharpe, expected shortfall (mean of worst ceil(5% × n) daily losses), worst day, maximum drawdown and monthly losses. For a paired comparison, report the average monthly net P&L difference versus daily and a deterministic circular 3-month moving-block bootstrap interval (2,000 draws). This preserves pairing and approximates short serial dependence; few months, dependence beyond the block, strategy search and synthetic model uncertainty make the interval exploratory rather than proof of profitability.

## Reproducible results: synthetic fixture only

Seed 20261229. Fake weekday session labels (not real NSE trading sessions) from January 2024 through December 2025; synthetic futures with four alternating vol regimes and occasional gaps, synthetic Black-76 marks and volumes, same UDiFF-shaped normalizer, contract selection and IV/Greek inference as the local research pipeline. First 12 months calibration, last 12 months holdout (261 sessions, including signal days with no position). Python 3.12.16, NumPy 2.3.5, pandas 2.2.3, SciPy 1.17.0.

### Base-cost holdout (INR, rounded)

| Policy | Net P&L | Futures hedge cost | Futures lots traded | 95% daily ES | Max drawdown | Fixed-capital Sharpe |
|---|---:|---:|---:|---:|---:|---:|
| Unhedged | 236,784 | 0 | 0 | 200,791 | 1,247,180 | 0.185 |
| Daily | 44,224 | 29,841 | 218 | 33,928 | 140,908 | 0.175 |
| Static deadband | 111,869 | 22,225 | 162 | 41,393 | 158,098 | 0.387 |
| Fixed gamma-aware | 19,238 | 22,723 | 166 | 43,454 | 175,646 | 0.065 |
| Calibrated adaptive | 44,224 | 29,841 | 218 | 33,928 | 140,908 | 0.175 |

**Interpretation:** calibration chose 0.05, the sole candidate meeting both risk constraints. It produced exactly the same hedge and P&L as daily (the deadband was too small to avoid whole-lot trades). The fixed gamma rule saved ₹7,118 futures costs (23.85%) and 52 lot trades, but net P&L was ₹24,986 lower, ES rose 28.1% and drawdown rose 24.7%. Static deadband's higher synthetic P&L also exceeded both downside-risk tolerances. The unhedged P&L is not an appropriate standalone winner: tail losses are roughly 5.9× daily ES. Gamma-aware is therefore **not** demonstrated superior. The paired interval for its monthly net P&L difference versus daily includes zero (approximately -₹14,076 to +₹10,095; 12 held-out months).

| Costs (futures/premium bps) | Daily net P&L | Fixed gamma net P&L | Static band net P&L |
|---|---:|---:|---:|
| 2 / 10 | 44,224 | 19,238 | 111,869 |
| 5 / 25 | -10,116 | -24,425 | 68,953 |
| 10 / 50 | -100,683 | -97,196 | -2,573 |

Even where the fixed gamma rule improves relative net P&L under stress costs, its risk is higher; none establishes real-market efficacy. The fixture tests accounting and methodology, not realism or broker fills. It is deliberately unoptimized to manufacture a favorable result.

## Reproduce locally

```sh
python -m pip install -r requirements.txt
python -m pytest -q
python validate_oos.py --synthetic --output data/oos_synthetic.json
```

The complete local JSON records the seed, split, package versions, full calibration candidate scores, locked policies, test metrics and paired uncertainty. No synthetic raw archive is needed and no raw quote appears in the manifest. With the versions above, the JSON SHA-256 from the verified run is `2d83784ed1c73d98495d2668b86b749a861dac8752a69d2b791010fc5c88236f`.

### Real historical evaluation: not run

Use only locally licensed archives whose terms explicitly permit storage and automated backtesting (separate rights for cloud processing and publication of derived results). The script does not fetch data or call the network. Confirm permission first, then provide a complete calendar and ZIP collection in original UDiFF format:

```sh
python validate_oos.py --authorized-local \
  --raw-dir data/import --calendar data/calendar.json \
  --start 2024-01-01 --end 2025-12-31 --holdout-start 2025-01-01 \
  --output data/oos_private.json
```

These dates are an example, not verified licensed coverage. Choose adequate actual coverage before opening the holdout. The local manifest includes a SHA-256 commitment to the calendar and every validated archive byte stream; never add the source collection or private result to Git. If processing fails on a missing archive or selected quote, investigate and report the failure rather than substituting later contracts. The existing Pages publishing code and authorization flags are unchanged; the new study is local-only. No market-data authorization, account credential, or source URL is inferred or shared.

## Verification

21 tests passed (16 existing + five added), plus dashboard JavaScript syntax checks. New tests enforce contiguous chronological split and minimum history, prove changing holdout marks cannot change calibration or selected parameters, verify identical gross P&L and trades across cost scenarios and flat exits, check deterministic paired bootstrap/date alignment, and require explicit local authorization. Synthetic fixture results provide a reproducible negative/control finding. Remaining blocker is actual, authorized source data and an independent as-known exchange calendar.

Independent archive-mode smoke check: all 523 generated fake ZIP files replayed through the explicit local-input path; all five policies and three scenarios matched the in-memory synthetic result on net P&L, cost, expected shortfall and drawdown within 0.00001 INR. The archive fixture is synthetic, not licensed NSE history.
