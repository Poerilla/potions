from __future__ import annotations

import pandas as pd

from live.prior_opposed_causal_deep_check import NY, build_daily_features
from live.rare_prior_session_sma150_retest_prior_opposed import (
    CONDITION,
    CONDITION_LEVEL,
    MODEL_NAME,
    build_session_feature_gate,
    validation_gates,
)
from live.rare_prior_session_sma150_sizeup_experiment import (
    add_comparison_deltas,
    experimental_validation_gates,
    risk_normalized_sizing,
)


def _daily_history() -> pd.DataFrame:
    rows = []
    sessions = pd.bdate_range("2023-01-02", periods=152)
    for index, session in enumerate(sessions):
        close = 115.0 if index == 150 else 100.0
        low = 99.0 if index == 150 else 101.0
        high = 116.0 if index == 150 else 102.0
        day = pd.Timestamp(session).tz_localize(NY)
        rows.append(
            {
                "session_date": session.strftime("%Y-%m-%d"),
                "open": 101.0,
                "high": high,
                "low": low,
                "close": close,
                "volume": 1000.0,
                "bars": 390,
                "last_bar_ts": day + pd.Timedelta(hours=15, minutes=59),
                "available_at": day + pd.Timedelta(hours=16),
            }
        )
    return pd.DataFrame(rows)


def test_model_name_matches_requested_name() -> None:
    assert MODEL_NAME == "rare prior-session SMA150 retest - prior opposed"


def test_retest_level_is_frozen_before_retest_session_close() -> None:
    features = build_daily_features(_daily_history())
    retest = features.iloc[150]

    assert retest[CONDITION]
    assert retest[CONDITION_LEVEL] == 100.0
    assert retest["sma150"] != retest[CONDITION_LEVEL]


def test_session_gate_consumes_retest_only_on_next_session() -> None:
    gate = build_session_feature_gate(_daily_history())
    feature_day = gate.iloc[150]
    next_day = gate.iloc[151]

    assert not bool(feature_day["eligible"])
    assert bool(next_day["eligible"])
    assert bool(next_day["causal"])
    assert next_day["feature_session_date"] == feature_day["session_date"]
    assert next_day["feature_available_at"] < next_day["decision_ts"]


def test_failed_fdr_gate_blocks_size_up_but_not_research_model() -> None:
    rows = []
    for dataset, segment, campaigns, net, pf, top_share in [
        ("nq_extended_2010_2026", "all", 50, 214245.0, 6.15, 12.4),
        ("nq_extended_2010_2026", "pre_split", 35, 32887.5, 1.80, 25.0),
        ("nq_extended_2010_2026", "post_split", 15, 181357.5, 26.69, 14.7),
        ("mnq_refresh_20261114", "all", 15, 18046.0, 26.15, 14.8),
    ]:
        rows.append(
            {
                "dataset": dataset,
                "segment": segment,
                "campaigns": campaigns,
                "net_usd": net,
                "profit_factor": pf,
                "top_winner_share_pct": top_share,
            }
        )
    performance = pd.DataFrame(rows)
    condition_rows = {
        "nq_extended_2010_2026": pd.Series(
            {
                "bh_q": 0.616,
                "status": "OOS_INTEREST_FDR_FAIL",
                "oos_consistent": True,
                "discovery_effect_avg_usd": 130.68,
                "holdout_effect_avg_usd": 9340.55,
            }
        ),
        "mnq_refresh_20261114": pd.Series(
            {
                "status": "LOW_SAMPLE",
            }
        ),
    }
    causality = pd.DataFrame([{"passed": True}])

    gates, decision = validation_gates(performance, condition_rows, causality)

    assert decision["standalone_model_decision"] == "PASS_RESEARCH_MODEL"
    assert decision["size_up_decision"] == "NOT_VALIDATED"
    assert decision["base_size_up_applied"] is False
    assert not gates.loc[gates["gate"] == "extended_fdr", "passed"].iloc[0]


def test_experimental_policy_is_isolated_and_explicitly_permissive() -> None:
    common = {
        "oos_consistent": True,
        "discovery_effect_avg_usd": 100.0,
        "holdout_effect_avg_usd": 200.0,
        "years_tested": 3,
        "year_direction_consistency": 1.0,
    }
    mnq = pd.Series({**common, "bh_q": 0.305, "n_condition": 15})
    nq = pd.Series({**common, "bh_q": 0.616, "n_condition": 50})

    gates, decision = experimental_validation_gates(
        mnq,
        nq,
        canonical_causality_pass=True,
        canonical_replay_parity_pass=True,
    )

    assert gates["passed"].all()
    assert decision["decision"] == "EXPERIMENT_ENABLED_PAPER_ONLY"
    assert decision["threshold_selected_post_hoc"] is True
    assert decision["canonical_size_up_decision_unchanged"] == "NOT_VALIDATED"


def test_stress_normalized_sizing_rounds_to_executable_ladders() -> None:
    mnq = risk_normalized_sizing(-13550.5, -4254.25)
    nq = risk_normalized_sizing(-68610.0, -42593.5)

    assert (mnq["entry_qty"], mnq["tp1_qty"], mnq["tp2_qty"], mnq["runner_qty"]) == (
        16,
        3,
        3,
        10,
    )
    assert (nq["entry_qty"], nq["tp1_qty"], nq["tp2_qty"], nq["runner_qty"]) == (
        8,
        2,
        2,
        4,
    )


def test_comparison_deltas_separate_sleeve_target_from_overlay_lift() -> None:
    comparison = pd.DataFrame(
        [
            {
                "market": "MNQ",
                "variant": "base_reference",
                "net_usd": 100.0,
                "intrabar_stress_dd_usd": -10.0,
                "net_over_stress": 10.0,
            },
            {
                "market": "MNQ",
                "variant": "normalized_standalone",
                "net_usd": 50.0,
                "intrabar_stress_dd_usd": -11.0,
                "net_over_stress": 4.5,
            },
            {
                "market": "MNQ",
                "variant": "base_with_sizeup_overlay",
                "net_usd": 140.0,
                "intrabar_stress_dd_usd": -12.0,
                "net_over_stress": 11.5,
            },
        ]
    )

    enriched = add_comparison_deltas(comparison).set_index("variant")

    assert enriched.loc["normalized_standalone", "stress_target_error_pct"] == 10.0
    assert enriched.loc["base_with_sizeup_overlay", "delta_net_vs_base_usd"] == 40.0
    assert enriched.loc[
        "base_with_sizeup_overlay", "delta_net_over_stress_vs_base"
    ] == 1.5
