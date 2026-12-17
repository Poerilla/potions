from __future__ import annotations

import numpy as np
import pandas as pd

from live.mnq_v2b_plain_or_width_filter import _bh, _score
from live.v2b_family_validation import _decompose, _frozen_or_bins, _mechanism_metrics


def test_decomposition_reconstructs_average_trade_delta() -> None:
    trades = pd.DataFrame(
        {
            "period": ["pre", "pre", "pre", "post", "post", "post"],
            "direction": ["Long", "Long", "Short", "Long", "Short", "Short"],
            "net_usd": [10.0, 20.0, -5.0, -10.0, -20.0, 5.0],
        }
    )
    result = _decompose(trades, "direction")
    observed = trades.loc[trades.period == "post", "net_usd"].mean() - trades.loc[
        trades.period == "pre", "net_usd"
    ].mean()
    assert np.isclose(result["reconstructed_delta"], observed)


def test_or_width_bins_are_frozen_on_pre_period() -> None:
    trades = pd.DataFrame(
        {
            "session_date": ["2025-01-01"] * 8 + ["2026-04-01"] * 2,
            "or_width_points": [10, 20, 30, 40, 50, 60, 70, 80, 1000, 2000],
        }
    )
    bins = _frozen_or_bins(trades, "2026-03-06")
    assert list(bins.tail(2)) == ["Q4", "Q4"]


def test_mechanism_metrics_treats_exit_reason_as_diagnostic() -> None:
    trades = pd.DataFrame(
        {
            "period": ["pre", "pre", "post", "post"],
            "exit_reason": ["tp1", "wide_stop", "tp1", "eod_close"],
            "or_width_points": [50.0, 50.0, 100.0, 100.0],
            "net_usd": [100.0, -100.0, 200.0, -20.0],
        }
    )
    metrics = _mechanism_metrics(trades).set_index("period")
    assert metrics.loc["pre", "target_rate_pct"] == 50.0
    assert metrics.loc["pre", "wide_stop_rate_pct"] == 50.0
    assert metrics.loc["post", "or_width_median_points"] == 100.0


def test_or_filter_score_includes_initial_loss_in_drawdown() -> None:
    score = _score([-10.0, 5.0, -2.0])
    assert score["net"] == -7.0
    assert score["stress"] == 10.0


def test_or_filter_bh_is_monotone_by_p_rank() -> None:
    pvalues = np.asarray([0.04, 0.01, 0.20, 0.03])
    qvalues = _bh(pvalues)
    ranked = qvalues[np.argsort(pvalues)]
    assert np.all(np.diff(ranked) >= -1e-12)
    assert np.all(qvalues >= pvalues)
