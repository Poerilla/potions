from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pandas as pd

from live.v2b_equity_overlay_robustness import (
    _day_structure,
    bh_qvalues,
    build_pit_sp500_breadth,
    empirical_p,
    score_mask,
    score_nets,
)


def test_score_nets_matches_source_stress_convention() -> None:
    result = score_nets(np.array([10.0, -4.0, -8.0, 5.0]))
    assert result["net"] == 3.0
    assert result["stress"] == -12.0
    assert result["ns"] == 0.25


def test_score_mask_zeroes_sitout_campaigns() -> None:
    result = score_mask(np.array([10.0, -4.0, -8.0, 5.0]), np.array([True, False, True, False]))
    assert result["n_taken"] == 2
    assert result["net"] == 2.0
    assert result["d_net"] == -1.0


def test_day_structure_stratifies_by_year_and_campaign_count() -> None:
    campaigns = pd.DataFrame(
        {
            "entry_date": pd.to_datetime(
                ["2024-01-02", "2024-01-02", "2024-01-03", "2025-01-02", "2025-01-03"]
            )
        }
    )
    mask = np.array([True, True, False, True, False])
    dates, codes, day_on, strata = _day_structure(campaigns, mask)
    assert len(dates) == 4
    assert codes.tolist() == [0, 0, 1, 2, 3]
    assert day_on.tolist() == [True, False, True, False]
    assert sorted((len(ids), taken) for ids, taken in strata) == [(1, 0), (1, 1), (2, 1)]


def test_empirical_p_uses_plus_one_continuity() -> None:
    assert empirical_p(3.0, [0.0, 1.0, 2.0, 3.0]) == 2.0 / 5.0


def test_bh_qvalues_are_monotone_in_rank() -> None:
    q = bh_qvalues([0.01, 0.04, 0.03, 0.20])
    assert np.allclose(q, [0.04, 0.05333333333333334, 0.05333333333333334, 0.20])


def test_pit_breadth_reports_missing_constituent_price_columns() -> None:
    dates = pd.bdate_range("2024-01-02", periods=151)
    md = SimpleNamespace(
        close=pd.DataFrame({"A": 100.0, "B": 90.0}, index=dates),
        hist500=pd.DataFrame({"date": [dates[0]], "tickers": ["A,B,C"]}),
    )

    result = build_pit_sp500_breadth(md)

    assert result.iloc[-1]["pit_member_n_total"] == 3
    assert result.iloc[-1]["pit_member_n_with_price_column"] == 2
    assert result.iloc[-1]["pit_missing_price_column_n"] == 1
    assert result.iloc[-1]["pit_valid_n"] == 2
    assert np.isclose(result.iloc[-1]["pit_price_column_coverage"], 2.0 / 3.0)
