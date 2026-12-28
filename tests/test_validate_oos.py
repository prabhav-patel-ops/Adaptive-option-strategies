from datetime import date

import pandas as pd
import pytest

from fetch_nse import DataError
from validate_oos import (
    calibrate, paired_blocks, prepare_cohorts, run_policy, split_cohorts,
    synthetic_contracts, validate, main,
)


@pytest.fixture(scope="module")
def cohorts():
    sessions, fixture = synthetic_contracts()
    return prepare_cohorts(sessions, lambda day, _symbol: fixture[day])


def test_chronological_split_and_guard(cohorts):
    train, holdout = split_cohorts(cohorts, date(2025, 1, 1))
    assert len(train) == len(holdout) == 12
    assert train[-1][0] == "2024-12"
    assert holdout[0][0] == "2025-01"
    with pytest.raises(DataError, match="first day"):
        split_cohorts(cohorts, date(2025, 1, 2))
    with pytest.raises(DataError, match="contiguous"):
        split_cohorts(cohorts[:-2] + cohorts[-1:], date(2025, 1, 1))
    with pytest.raises(DataError, match="calibration"):
        split_cohorts(cohorts, date(2024, 12, 1))


def test_locked_calibration_not_affected_by_holdout_changes(cohorts):
    original = validate(cohorts, date(2025, 1, 1))
    changed = [(month, p.copy()) for month, p in cohorts]
    # Deliberately alter only the holdout marks. The selected band, including
    # candidate scores, must remain bit-for-bit identical.
    for _, panel in changed[12:]:
        panel["option_close"] *= 1.01
    second = validate(changed, date(2025, 1, 1))
    assert original["calibration"] == second["calibration"]
    assert original["policies"] == second["policies"]
    assert original["scenarios"]["base"]["holdout_metrics"] != second["scenarios"]["base"]["holdout_metrics"]


def test_same_gross_pnl_across_cost_scenarios_and_flat_exits(cohorts):
    train, holdout = split_cohorts(cohorts, date(2025, 1, 1))
    chosen = calibrate(train)["selection"]
    low = run_policy(holdout, **chosen, costs=(2, 10))
    high = run_policy(holdout, **chosen, costs=(10, 50))
    assert (low.date == high.date).all()
    assert (low.turnover == high.turnover).all()
    assert (low.groupby("month").hedge.last() == 0).all()
    assert (low.groupby("month").pnl.first() == 0).all()
    assert (low.pnl + low.cost).tolist() == pytest.approx((high.pnl + high.cost).tolist())
    assert high.cost.sum() == pytest.approx(5 * low.cost.sum())
    assert high.pnl.sum() < low.pnl.sum()


def test_paired_bootstrap_is_deterministic_and_requires_alignment():
    daily = pd.DataFrame({"month": ["2025-01", "2025-02", "2025-03"],
                          "date": pd.date_range("2025-01-01", periods=3, freq="MS"),
                          "pnl": [1, 3, 5]})
    alternative = daily.copy()
    alternative.pnl += 4
    first = paired_blocks(daily, alternative)
    assert first == paired_blocks(daily, alternative)
    assert first["mean_monthly_net_pnl_difference"] == 4
    assert first["percentile_interval_95"] == [4, 4]
    with pytest.raises(ValueError, match="identical"):
        paired_blocks(daily, alternative.iloc[:-1])


def test_real_input_requires_explicit_authorization(tmp_path):
    with pytest.raises(SystemExit) as exc:
        main(["--raw-dir", str(tmp_path), "--calendar", str(tmp_path / "calendar.json"),
              "--start", "2024-01-01", "--end", "2025-12-31", "--holdout-start", "2025-01-01"])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        main(["--synthetic", "--authorized-local"])
    assert exc.value.code == 2
