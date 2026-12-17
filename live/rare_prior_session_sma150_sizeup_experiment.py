"""Paper-only size-up experiment for the rare prior-session SMA150 model.

This driver does not weaken the canonical q<=0.10 decision. It creates a
separate, explicitly post-hoc policy with q<=0.65, derives integer sizing from
frozen broker intrabar stress, replays both the standalone sleeve and a full
base-book overlay, then deep-checks the selected campaigns again.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import numpy as np
import pandas as pd

from .nq_v2b_prior_opposed_replay import Result, run as run_prior_opposed_replay
from .prior_opposed_causal_deep_check import (
    build_daily_features,
    load_campaigns,
    load_rth_daily,
    run as run_deep_check,
    score,
)
from .rare_prior_session_sma150_retest_prior_opposed import (
    CONDITION,
    CONDITION_LEVEL,
    DATASETS,
    DEFAULT_OUTPUT as CANONICAL_OUTPUT,
    MODEL_NAME,
    REPLAY_CONFIG,
    build_session_feature_gate,
)


REPO = Path(__file__).resolve().parents[1]
STUDY = "rare_prior_session_sma150_retest_prior_opposed_sizeup_experiment_v1"
DEFAULT_OUTPUT = REPO / "live" / "state" / "rare_prior_session_sma150_retest_prior_opposed_sizeup_experiment"
EVENT_CALENDAR = REPO / "data" / "validation" / "us_macro_event_calendar_2010_2026.csv"
EXPERIMENTAL_FDR_Q_MAX = 0.65
CANONICAL_FDR_Q_MAX = 0.10
BASE_ENTRY_QTY = 5
SEED = 20261125


@dataclass(frozen=True)
class MarketSpec:
    market: str
    label: str
    source_dataset: str
    base_unit_trades: Path
    base_stress_summary: Path
    base_stress_scope: str
    rare_replay_summary: Path
    split_date: str


MARKET_SPECS: Tuple[MarketSpec, ...] = (
    MarketSpec(
        market="mnq",
        label="MNQ refresh through 2026-11-14",
        source_dataset="mnq_refresh_20261114",
        base_unit_trades=REPO
        / "live/state/mnq_v2b_prior_opposed_stpmc_resting_limit_through_20261114/states"
        / "mnq_v2b_prior_opposed_stpmc_only_S_1_1_3/unit_trades.csv",
        base_stress_summary=REPO
        / "live/state/mnq_v2b_prior_opposed_stpmc_resting_limit_through_20261114/summary.csv",
        base_stress_scope="MNQ refresh base, same 2021-2026 window",
        rare_replay_summary=CANONICAL_OUTPUT / "replays/mnq/summary.csv",
        split_date="2024-10-30",
    ),
    MarketSpec(
        market="nq",
        label="NQ extended 2010-2026",
        source_dataset="nq_extended_2010_2026",
        base_unit_trades=REPO
        / "live/state/prior_opposed_causal_deep_check/nq_extended_2010_2026/source_unit_trades.csv",
        base_stress_summary=REPO
        / "live/state/nq_v2b_prior_opposed_causal_proxies/resting_limit/summary.csv",
        base_stress_scope="published NQ resting-limit stress anchor; extended campaign tape",
        rare_replay_summary=CANONICAL_OUTPUT / "replays/nq/summary.csv",
        split_date="2021-03-04",
    ),
)


def _read_one_row(path: Path) -> pd.Series:
    frame = pd.read_csv(path)
    if len(frame) != 1:
        raise ValueError("expected one row in %s" % path)
    return frame.iloc[0]


def _condition_row(dataset: str) -> pd.Series:
    root = next(spec.root for spec in DATASETS if spec.key == dataset)
    frame = pd.read_csv(root / "condition_results.csv")
    rows = frame[frame["condition"].astype(str) == CONDITION]
    if len(rows) != 1:
        raise ValueError("expected one %s row for %s" % (CONDITION, dataset))
    return rows.iloc[0]


def _bool_value(value: object) -> bool:
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes"}


def _gate_row(name: str, market: str, passed: bool, observed: object, rule: str) -> Dict[str, object]:
    return {
        "gate": name,
        "market": market.upper(),
        "passed": bool(passed),
        "observed": observed,
        "experimental_rule": rule,
    }


def experimental_validation_gates(
    mnq_condition: pd.Series,
    nq_condition: pd.Series,
    *,
    canonical_causality_pass: bool,
    canonical_replay_parity_pass: bool,
    q_max: float = EXPERIMENTAL_FDR_Q_MAX,
) -> Tuple[pd.DataFrame, Dict[str, object]]:
    rows: List[Dict[str, object]] = [
        _gate_row(
            "canonical_causality",
            "both",
            canonical_causality_pass,
            canonical_causality_pass,
            "all canonical availability checks pass",
        ),
        _gate_row(
            "canonical_replay_parity",
            "both",
            canonical_replay_parity_pass,
            canonical_replay_parity_pass,
            "all canonical selected campaigns match broker replay",
        ),
    ]
    for market, condition, minimum in (
        ("mnq", mnq_condition, 10),
        ("nq", nq_condition, 30),
    ):
        q_value = float(condition["bh_q"])
        rows.extend(
            [
                _gate_row(
                    "permissive_fdr",
                    market,
                    q_value <= q_max,
                    "q=%.3f" % q_value,
                    "post-hoc experimental BH q <= %.2f" % q_max,
                ),
                _gate_row(
                    "experimental_sample",
                    market,
                    int(condition["n_condition"]) >= minimum,
                    int(condition["n_condition"]),
                    "selected campaigns >= %d" % minimum,
                ),
                _gate_row(
                    "chronological_sign",
                    market,
                    _bool_value(condition["oos_consistent"]),
                    "discovery=%.2f holdout=%.2f"
                    % (
                        float(condition["discovery_effect_avg_usd"]),
                        float(condition["holdout_effect_avg_usd"]),
                    ),
                    "discovery and holdout effects have the same sign",
                ),
                _gate_row(
                    "year_consistency",
                    market,
                    int(condition["years_tested"]) >= 3
                    and float(condition["year_direction_consistency"]) >= 0.60,
                    "%d years / %.1f%%"
                    % (
                        int(condition["years_tested"]),
                        100.0 * float(condition["year_direction_consistency"]),
                    ),
                    ">=3 years and >=60% direction consistency",
                ),
            ]
        )
    gates = pd.DataFrame(rows)
    enabled = bool(gates["passed"].all())
    decision = {
        "decision": "EXPERIMENT_ENABLED_PAPER_ONLY" if enabled else "EXPERIMENT_BLOCKED",
        "enabled": enabled,
        "canonical_fdr_q_max": CANONICAL_FDR_Q_MAX,
        "experimental_fdr_q_max": q_max,
        "threshold_selected_post_hoc": True,
        "canonical_size_up_decision_unchanged": "NOT_VALIDATED",
        "interpretation": "permission to run a paper experiment, not statistical validation",
    }
    return gates, decision


def risk_normalized_sizing(
    base_stress_usd: float,
    rare_stress_usd: float,
    base_entry_qty: int = BASE_ENTRY_QTY,
) -> Dict[str, object]:
    if base_stress_usd == 0 or rare_stress_usd == 0:
        raise ValueError("stress inputs must be non-zero")
    multiplier = abs(float(base_stress_usd)) / abs(float(rare_stress_usd))
    entry_qty = max(base_entry_qty, int(math.floor(base_entry_qty * multiplier + 0.5)))
    scale_qty = max(1, int(math.floor(entry_qty / 5.0 + 0.5)))
    while 2 * scale_qty > entry_qty:
        scale_qty -= 1
    runner_qty = entry_qty - 2 * scale_qty
    estimated_stress = abs(float(rare_stress_usd)) * entry_qty / float(base_entry_qty)
    return {
        "raw_stress_multiplier": multiplier,
        "entry_qty": entry_qty,
        "tp1_qty": scale_qty,
        "tp2_qty": scale_qty,
        "runner_qty": runner_qty,
        "contract_multiplier": entry_qty / float(base_entry_qty),
        "linear_estimated_stress_usd": estimated_stress,
        "target_stress_usd": abs(float(base_stress_usd)),
        "linear_target_error_pct": 100.0
        * (estimated_stress - abs(float(base_stress_usd)))
        / abs(float(base_stress_usd)),
    }


def build_sizing_table() -> pd.DataFrame:
    canonical_perf = pd.read_csv(CANONICAL_OUTPUT / "performance_summary.csv")
    rows: List[Dict[str, object]] = []
    for spec in MARKET_SPECS:
        base = load_campaigns(spec.base_unit_trades)
        rare_perf = canonical_perf[
            (canonical_perf["dataset"] == spec.source_dataset)
            & (canonical_perf["segment"] == "all")
        ]
        if len(rare_perf) != 1:
            raise ValueError("missing canonical performance for %s" % spec.source_dataset)
        rare_row = rare_perf.iloc[0]
        base_summary = _read_one_row(spec.base_stress_summary)
        rare_summary = _read_one_row(spec.rare_replay_summary)
        normalized = risk_normalized_sizing(
            float(base_summary["intrabar_stress_dd_usd"]),
            float(rare_summary["intrabar_stress_dd_usd"]),
        )
        base_losses = int((base["net_usd"] < 0).sum())
        rare_selected = pd.read_csv(
            CANONICAL_OUTPUT / ("selected_campaigns_%s.csv" % spec.source_dataset)
        )
        rare_losses = int((pd.to_numeric(rare_selected["net_usd"]) < 0).sum())
        frequency_qty = int(
            math.floor(BASE_ENTRY_QTY * len(base) / float(len(rare_selected)) + 0.5)
        )
        loss_frequency_qty = int(
            math.floor(BASE_ENTRY_QTY * base_losses / float(max(rare_losses, 1)) + 0.5)
        )
        rows.append(
            {
                "market": spec.market.upper(),
                "base_campaigns": len(base),
                "rare_campaigns": int(rare_row["campaigns"]),
                "base_win_rate_pct": 100.0 * float((base["net_usd"] > 0).mean()),
                "rare_win_rate_pct": float(rare_row["win_rate_pct"]),
                "base_losing_campaigns": base_losses,
                "rare_losing_campaigns": rare_losses,
                "base_intrabar_stress_usd": float(base_summary["intrabar_stress_dd_usd"]),
                "rare_intrabar_stress_usd": float(rare_summary["intrabar_stress_dd_usd"]),
                "base_stress_scope": spec.base_stress_scope,
                **normalized,
                "frequency_equalized_entry_qty_sensitivity": frequency_qty,
                "loss_frequency_equalized_entry_qty_sensitivity": loss_frequency_qty,
                "executable_method": "historical_intrabar_stress_match",
                "frequency_sensitivities_executable": False,
            }
        )
    return pd.DataFrame(rows)


def build_session_sizing_overrides(
    gate: pd.DataFrame, sizing: Mapping[str, object]
) -> Dict[str, Dict[str, object]]:
    eligible = gate[gate["eligible"].map(_bool_value) & gate["causal"].map(_bool_value)]
    overrides: Dict[str, Dict[str, object]] = {}
    for row in eligible.itertuples(index=False):
        overrides[str(row.session_date)] = {
            "entry_qty": int(sizing["entry_qty"]),
            "tp1_qty": int(sizing["tp1_qty"]),
            "tp2_qty": int(sizing["tp2_qty"]),
            "available_at_ts": str(row.feature_available_at),
            "feature_session_date": str(row.feature_session_date),
            "feature": CONDITION,
            "policy": "post_hoc_q_le_0.65_paper_experiment",
        }
    return overrides


def _result_row(market: str, variant: str, result: Result) -> Dict[str, object]:
    return {
        "market": market.upper(),
        "variant": variant,
        "metric_basis": "full Engine + PaperBroker replay",
        "campaigns": result.trades,
        "units": result.units,
        "net_usd": result.net_usd,
        "closed_dd_usd": result.closed_dd_usd,
        "intrabar_stress_dd_usd": result.stress_dd_usd,
        "net_over_stress": result.net_stress,
        "win_rate_pct": result.win_rate_pct,
        "profit_factor": result.profit_factor,
        "causality_violations": result.causality_violations,
        "state_root": str(result.state_root),
    }


def _base_reference_row(spec: MarketSpec) -> Dict[str, object]:
    campaigns = load_campaigns(spec.base_unit_trades)
    metrics = score(campaigns["net_usd"])
    stress = _read_one_row(spec.base_stress_summary)
    return {
        "market": spec.market.upper(),
        "variant": "base_reference",
        "metric_basis": "frozen campaign tape; broker stress anchor",
        "campaigns": len(campaigns),
        "units": int(campaigns["units"].sum()),
        "net_usd": metrics["net"],
        "closed_dd_usd": metrics["closed_dd"],
        "intrabar_stress_dd_usd": float(stress["intrabar_stress_dd_usd"]),
        "net_over_stress": metrics["net"] / abs(float(stress["intrabar_stress_dd_usd"])),
        "win_rate_pct": 100.0 * metrics["wr"],
        "profit_factor": metrics["pf"],
        "causality_violations": 0,
        "state_root": str(spec.base_unit_trades.parent),
    }


def add_comparison_deltas(comparison: pd.DataFrame) -> pd.DataFrame:
    out = comparison.copy()
    out["stress_target_error_pct"] = np.nan
    out["delta_net_vs_base_usd"] = np.nan
    out["delta_net_over_stress_vs_base"] = np.nan
    for market in out["market"].unique():
        market_mask = out["market"] == market
        base_rows = out[market_mask & out["variant"].eq("base_reference")]
        if len(base_rows) != 1:
            raise ValueError("expected one base reference for %s" % market)
        base = base_rows.iloc[0]
        normalized_mask = market_mask & out["variant"].eq("normalized_standalone")
        overlay_mask = market_mask & out["variant"].eq("base_with_sizeup_overlay")
        out.loc[normalized_mask, "stress_target_error_pct"] = 100.0 * (
            out.loc[normalized_mask, "intrabar_stress_dd_usd"].abs()
            - abs(float(base["intrabar_stress_dd_usd"]))
        ) / abs(float(base["intrabar_stress_dd_usd"]))
        out.loc[overlay_mask, "delta_net_vs_base_usd"] = (
            out.loc[overlay_mask, "net_usd"] - float(base["net_usd"])
        )
        out.loc[overlay_mask, "delta_net_over_stress_vs_base"] = (
            out.loc[overlay_mask, "net_over_stress"] - float(base["net_over_stress"])
        )
    return out


def _campaign_key(frame: pd.DataFrame) -> pd.Series:
    entry = pd.to_datetime(frame["entry_ts"], utc=True).dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return entry + "|" + frame["side"].astype(str).str.lower()


def execution_audit(
    spec: MarketSpec,
    standalone_state: Path,
    overlay_state: Path,
    overrides: Mapping[str, Mapping[str, object]],
) -> pd.DataFrame:
    base = load_campaigns(spec.base_unit_trades).copy()
    standalone = load_campaigns(standalone_state / "unit_trades.csv").copy()
    overlay = load_campaigns(overlay_state / "unit_trades.csv").copy()
    for frame in (base, standalone, overlay):
        frame["key"] = _campaign_key(frame)
        frame["session_date"] = pd.to_datetime(frame["entry_ts"], utc=True).dt.tz_convert(
            "America/New_York"
        ).dt.strftime("%Y-%m-%d")
    expected_selected = base[base["session_date"].isin(overrides)].copy()
    expected_selected["expected_units"] = expected_selected["session_date"].map(
        lambda value: int(overrides[value]["entry_qty"])
    )
    standalone_audit = expected_selected.merge(
        standalone[["key", "entry_price", "exit_ts", "units"]],
        on="key",
        how="outer",
        suffixes=("_expected", "_actual"),
        indicator=True,
    )
    standalone_audit["market"] = spec.market.upper()
    standalone_audit["variant"] = "normalized_standalone"
    standalone_audit["entry_matches"] = (
        standalone_audit["entry_price_expected"] - standalone_audit["entry_price_actual"]
    ).abs().le(1e-9)
    standalone_audit["exit_matches"] = pd.to_datetime(
        standalone_audit["exit_ts_expected"], utc=True
    ).eq(pd.to_datetime(standalone_audit["exit_ts_actual"], utc=True))
    standalone_audit["units_match"] = standalone_audit["expected_units"].eq(
        standalone_audit["units_actual"]
    )

    base["expected_units"] = base["session_date"].map(
        lambda value: int(overrides[value]["entry_qty"]) if value in overrides else BASE_ENTRY_QTY
    )
    overlay_audit = base.merge(
        overlay[["key", "entry_price", "exit_ts", "units"]],
        on="key",
        how="outer",
        suffixes=("_expected", "_actual"),
        indicator=True,
    )
    overlay_audit["market"] = spec.market.upper()
    overlay_audit["variant"] = "base_with_sizeup_overlay"
    overlay_audit["entry_matches"] = (
        overlay_audit["entry_price_expected"] - overlay_audit["entry_price_actual"]
    ).abs().le(1e-9)
    overlay_audit["exit_matches"] = pd.to_datetime(
        overlay_audit["exit_ts_expected"], utc=True
    ).eq(pd.to_datetime(overlay_audit["exit_ts_actual"], utc=True))
    overlay_audit["units_match"] = overlay_audit["expected_units"].eq(overlay_audit["units_actual"])

    columns = [
        "market",
        "variant",
        "key",
        "session_date",
        "expected_units",
        "units_actual",
        "entry_matches",
        "exit_matches",
        "units_match",
        "_merge",
    ]
    return pd.concat(
        [standalone_audit[columns], overlay_audit[columns]], ignore_index=True
    )


def run_replays(
    output_root: Path,
    sizing: pd.DataFrame,
    *,
    force: bool,
) -> Tuple[pd.DataFrame, pd.DataFrame, Dict[str, Path]]:
    result_rows: List[Dict[str, object]] = []
    audit_rows: List[pd.DataFrame] = []
    standalone_states: Dict[str, Path] = {}
    dataset_lookup = {spec.key: spec for spec in DATASETS}
    for spec in MARKET_SPECS:
        row = sizing[sizing["market"] == spec.market.upper()].iloc[0].to_dict()
        dataset = dataset_lookup[spec.source_dataset]
        gate = build_session_feature_gate(load_rth_daily(dataset.rth_daily_path))
        gate.to_csv(output_root / ("session_feature_gate_%s.csv" % spec.market), index=False)
        overrides = build_session_sizing_overrides(gate, row)
        (output_root / ("session_sizing_overrides_%s.json" % spec.market)).write_text(
            json.dumps(overrides, indent=2) + "\n", encoding="utf-8"
        )
        cfg = REPLAY_CONFIG[spec.market]
        common = {
            "force": force,
            "market": spec.market,
            "start": cfg["start"],
            "dbn_path": Path(cfg["minute_bars"]),
            "daily_path": Path(cfg["daily"]),
            "st_fills_path": Path(cfg["st_fills"]),
            "st_orders_path": Path(cfg["st_orders"]),
            "gate_mode": "resting_limit",
            "prior_opposite_only": True,
            "book": "S_1_1_3",
            "session_sizing_overrides": overrides,
        }
        standalone_root = output_root / "replays" / spec.market / "normalized_standalone"
        standalone = run_prior_opposed_replay(
            standalone_root,
            session_gate_dates=sorted(overrides),
            strategy_id_override="%s_rare_sma150_stress_normalized" % spec.market,
            **common,
        )
        overlay_root = output_root / "replays" / spec.market / "base_sizeup_overlay"
        overlay = run_prior_opposed_replay(
            overlay_root,
            strategy_id_override="%s_prior_opposed_rare_sma150_sizeup_experiment" % spec.market,
            **common,
        )
        result_rows.extend(
            [
                _base_reference_row(spec),
                _result_row(spec.market, "normalized_standalone", standalone),
                _result_row(spec.market, "base_with_sizeup_overlay", overlay),
            ]
        )
        audit_rows.append(execution_audit(spec, standalone.state_root, overlay.state_root, overrides))
        standalone_states[spec.market] = standalone.state_root
    return pd.DataFrame(result_rows), pd.concat(audit_rows, ignore_index=True), standalone_states


def run_subset_deep_checks(
    output_root: Path, standalone_states: Mapping[str, Path]
) -> pd.DataFrame:
    dataset_lookup = {spec.key: spec for spec in DATASETS}
    shortlist_rows: List[pd.DataFrame] = []
    for spec in MARKET_SPECS:
        deep_root = output_root / "deep_check" / spec.market
        dataset = dataset_lookup[spec.source_dataset]
        run_deep_check(
            unit_trades=standalone_states[spec.market] / "unit_trades.csv",
            event_calendar=EVENT_CALENDAR,
            output_root=deep_root,
            label="%s stress-normalized rare SMA150 subset" % spec.market.upper(),
            market=spec.market,
            daily_rth=dataset.rth_daily_path,
            split_date=spec.split_date,
            min_total=3 if spec.market == "mnq" else 5,
            min_split=1 if spec.market == "mnq" else 2,
            null_shifts=999,
            bootstrap_samples=2000,
            seed=SEED,
        )
        results = pd.read_csv(deep_root / "condition_results.csv")
        results["market"] = spec.market.upper()
        results["winner_rate_lift_pct"] = (
            results["condition_wr_pct"] - results["complement_wr_pct"]
        )
        results["experimental_q_pass"] = results["bh_q"].le(EXPERIMENTAL_FDR_Q_MAX)
        results["nested_post_selection"] = True
        results["deployable_from_this_run"] = False
        eligible = results[
            results["deployment_eligible"].map(_bool_value)
            & results["sample_ok"].map(_bool_value)
            & results["oos_consistent"].map(_bool_value)
            & results["effect_avg_usd"].gt(0)
        ].copy()
        shortlist_rows.append(eligible)
    if not shortlist_rows:
        return pd.DataFrame()
    combined = pd.concat(shortlist_rows, ignore_index=True)
    return combined.sort_values(
        ["experimental_q_pass", "bh_q", "winner_rate_lift_pct"],
        ascending=[False, True, False],
    ).reset_index(drop=True)


def _write_daily_signal_chart(output_root: Path, spec: MarketSpec) -> None:
    dataset = next(value for value in DATASETS if value.key == spec.source_dataset)
    daily = build_daily_features(load_rth_daily(dataset.rth_daily_path)).copy()
    daily["date"] = pd.to_datetime(daily["session_date"], errors="raise")

    selected = pd.read_csv(
        CANONICAL_OUTPUT / ("selected_campaigns_%s.csv" % spec.source_dataset)
    )
    selected["session_date"] = selected["session_date"].astype(str)
    selected["entry_price"] = pd.to_numeric(selected["entry_price"], errors="raise")
    entries = selected[["session_date", "entry_price"]].merge(
        daily[["session_date", "date"]],
        on="session_date",
        how="left",
        validate="one_to_one",
    )
    if entries["date"].isna().any():
        missing = entries.loc[entries["date"].isna(), "session_date"].tolist()
        raise ValueError(
            "selected campaign dates missing from %s daily history: %s"
            % (spec.market, missing)
        )

    charts = output_root / "charts"
    charts.mkdir(parents=True, exist_ok=True)
    figure, axis = plt.subplots(figsize=(18, 8.8), facecolor="#f1eadc")
    axis.set_facecolor("#fbf8f1")
    dates = daily["date"].to_numpy()
    axis.fill_between(
        dates,
        daily["low"].to_numpy(dtype=float),
        daily["high"].to_numpy(dtype=float),
        color="#6f8c96",
        alpha=0.12,
        linewidth=0,
        label="daily RTH high-low",
    )
    axis.plot(
        dates,
        daily["close"].to_numpy(dtype=float),
        color="#173f50",
        linewidth=1.25,
        label="RTH close",
        zorder=2,
    )
    axis.plot(
        dates,
        daily[CONDITION_LEVEL].to_numpy(dtype=float),
        color="#d28a2e",
        linewidth=1.8,
        label="SMA150 known at session open (through D-1)",
        zorder=3,
    )
    axis.scatter(
        entries["date"],
        entries["entry_price"],
        color="#c6322b",
        edgecolor="#fffaf0",
        linewidth=0.9,
        s=54,
        zorder=5,
        label="rare SMA150 prior-opposed entry (D+1)",
    )

    axis.set_yscale("log")
    axis.yaxis.set_major_formatter(
        mticker.FuncFormatter(lambda value, _pos: "%0.0f" % value)
    )
    axis.yaxis.set_minor_formatter(mticker.NullFormatter())
    years = max(1.0, (daily["date"].max() - daily["date"].min()).days / 365.25)
    axis.xaxis.set_major_locator(mdates.YearLocator(base=2 if years > 8 else 1))
    axis.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    axis.grid(
        axis="both", which="major", color="#8d8a82", alpha=0.19, linewidth=0.8
    )
    axis.set_ylabel("RTH price (log scale)", color="#2d3c40")
    axis.set_xlabel("Session date", color="#2d3c40")
    axis.tick_params(colors="#46565a")
    for side in ("top", "right"):
        axis.spines[side].set_visible(False)
    axis.spines["left"].set_color("#9b978e")
    axis.spines["bottom"].set_color("#9b978e")
    axis.legend(loc="upper left", frameon=False, ncol=2, fontsize=10)
    axis.text(
        0.99,
        0.035,
        "%d selected campaigns | %s to %s"
        % (
            len(entries),
            entries["date"].min().strftime("%Y-%m-%d"),
            entries["date"].max().strftime("%Y-%m-%d"),
        ),
        transform=axis.transAxes,
        ha="right",
        va="bottom",
        fontsize=10,
        color="#5b5048",
        bbox={
            "boxstyle": "round,pad=0.45",
            "facecolor": "#f1eadc",
            "edgecolor": "none",
            "alpha": 0.92,
        },
    )
    figure.suptitle(
        "%s daily RTH | rare prior-session SMA150 retest - prior opposed"
        % spec.market.upper(),
        x=0.055,
        y=0.965,
        ha="left",
        fontsize=18,
        fontweight="bold",
        color="#173f50",
    )
    axis.set_title(
        "Red dots are actual D+1 strategy entries; the plotted SMA is shifted one session and contains no current-day close",
        loc="left",
        fontsize=11,
        color="#665f58",
        pad=13,
    )
    figure.text(
        0.055,
        0.025,
        "Causal sequence: session D tests the SMA150 formed through D-1; only after D closes may session D+1 become eligible.",
        fontsize=10,
        color="#665f58",
    )
    figure.tight_layout(rect=(0.03, 0.065, 0.99, 0.92))
    figure.savefig(
        charts / ("%s_daily_rare_sma150_prior_opposed.png" % spec.market),
        dpi=170,
        bbox_inches="tight",
        facecolor=figure.get_facecolor(),
    )
    plt.close(figure)


def _write_charts(
    output_root: Path,
    sizing: pd.DataFrame,
    comparison: pd.DataFrame,
    shortlist: pd.DataFrame,
) -> None:
    charts = output_root / "charts"
    charts.mkdir(parents=True, exist_ok=True)
    markets = ["MNQ", "NQ"]
    fig, axes = plt.subplots(1, 3, figsize=(15, 4.8))
    x = np.arange(len(markets))
    width = 0.36
    base_stress = [
        abs(float(sizing.loc[sizing["market"] == market, "base_intrabar_stress_usd"].iloc[0]))
        for market in markets
    ]
    normalized_stress = [
        abs(
            float(
                comparison.loc[
                    (comparison["market"] == market)
                    & (comparison["variant"] == "normalized_standalone"),
                    "intrabar_stress_dd_usd",
                ].iloc[0]
            )
        )
        for market in markets
    ]
    axes[0].bar(x - width / 2, base_stress, width, label="base target", color="#315d68")
    axes[0].bar(x + width / 2, normalized_stress, width, label="normalized sleeve", color="#d47b32")
    axes[0].set_xticks(x, markets)
    axes[0].set_title("Broker intrabar stress")
    axes[0].set_ylabel("absolute USD drawdown")
    axes[0].legend(frameon=False)

    entry_qty = [
        int(sizing.loc[sizing["market"] == market, "entry_qty"].iloc[0]) for market in markets
    ]
    axes[1].bar(x - width / 2, [BASE_ENTRY_QTY] * 2, width, label="base", color="#315d68")
    axes[1].bar(x + width / 2, entry_qty, width, label="size-up", color="#d47b32")
    axes[1].set_xticks(x, markets)
    axes[1].set_title("Contracts on flagged sessions")
    axes[1].set_ylabel("entry contracts")
    axes[1].legend(frameon=False)

    base_ns = [
        float(
            comparison.loc[
                (comparison["market"] == market) & (comparison["variant"] == "base_reference"),
                "net_over_stress",
            ].iloc[0]
        )
        for market in markets
    ]
    overlay_ns = [
        float(
            comparison.loc[
                (comparison["market"] == market)
                & (comparison["variant"] == "base_with_sizeup_overlay"),
                "net_over_stress",
            ].iloc[0]
        )
        for market in markets
    ]
    axes[2].bar(x - width / 2, base_ns, width, label="base", color="#315d68")
    axes[2].bar(x + width / 2, overlay_ns, width, label="overlay", color="#d47b32")
    axes[2].set_xticks(x, markets)
    axes[2].set_title("Whole-book Net / stress")
    axes[2].set_ylabel("N/S")
    axes[2].legend(frameon=False)
    for axis in axes:
        axis.grid(axis="y", alpha=0.2)
    fig.suptitle("Rare prior-session SMA150 retest: paper size-up experiment", fontweight="bold")
    fig.tight_layout(rect=(0, 0, 1, 0.94))
    fig.savefig(charts / "risk_normalization_and_overlay.png", dpi=160, bbox_inches="tight")
    plt.close(fig)

    fig, axes = plt.subplots(1, 2, figsize=(14, 5), sharey=False)
    for axis, spec in zip(axes, MARKET_SPECS):
        base = load_campaigns(spec.base_unit_trades).sort_values("entry_ts")
        overlay_root = Path(
            comparison.loc[
                (comparison["market"] == spec.market.upper())
                & (comparison["variant"] == "base_with_sizeup_overlay"),
                "state_root",
            ].iloc[0]
        )
        overlay = load_campaigns(overlay_root / "unit_trades.csv").sort_values("entry_ts")
        axis.plot(base["entry_ts"], base["net_usd"].cumsum(), label="base", color="#315d68")
        axis.plot(
            overlay["entry_ts"],
            overlay["net_usd"].cumsum(),
            label="size-up overlay",
            color="#d47b32",
        )
        axis.set_title(spec.market.upper())
        axis.set_ylabel("cumulative net USD")
        axis.grid(True, alpha=0.2)
        axis.legend(frameon=False)
    fig.suptitle("Whole-book campaign equity", fontweight="bold")
    fig.tight_layout(rect=(0, 0, 1, 0.94))
    fig.savefig(charts / "base_vs_sizeup_equity.png", dpi=160, bbox_inches="tight")
    plt.close(fig)

    if not shortlist.empty:
        chart_rows = shortlist.head(12).copy()
        chart_rows["label"] = chart_rows["market"] + " | " + chart_rows["condition"]
        chart_rows = chart_rows.sort_values("effect_avg_usd")
        fig, axis = plt.subplots(figsize=(10, max(3.8, 0.55 * len(chart_rows) + 1.5)))
        colors = ["#147d64" if value > 0 else "#b33a3a" for value in chart_rows["effect_avg_usd"]]
        axis.barh(chart_rows["label"], chart_rows["effect_avg_usd"], color=colors)
        axis.axvline(0, color="#222222", linewidth=0.8)
        axis.set_xlabel("condition minus complement average P&L (USD)")
        axis.set_title("Nested deep-check leads (all BH q=1.0; diagnostic only)")
        axis.grid(axis="x", alpha=0.2)
        fig.tight_layout()
        fig.savefig(charts / "nested_deep_check_effects.png", dpi=160, bbox_inches="tight")
        plt.close(fig)

    for spec in MARKET_SPECS:
        _write_daily_signal_chart(output_root, spec)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _write_report(
    output_root: Path,
    gates: pd.DataFrame,
    decision: Mapping[str, object],
    sizing: pd.DataFrame,
    comparison: pd.DataFrame,
    audit: pd.DataFrame,
    shortlist: pd.DataFrame,
) -> None:
    audit_pass = bool(
        audit["entry_matches"].fillna(False).all()
        and audit["exit_matches"].fillna(False).all()
        and audit["units_match"].fillna(False).all()
        and audit["_merge"].astype(str).eq("both").all()
    )
    lines = [
        "# %s - size-up experiment" % MODEL_NAME,
        "",
        "**Decision: %s.** This is a paper-only, post-hoc experiment. The canonical q<=0.10 "
        "decision remains NOT_VALIDATED; q<=0.65 was chosen specifically to admit the observed NQ q=0.616."
        % decision["decision"],
        "",
        "## Sizing",
        "",
        "Executable quantity matches the rare sleeve's historical broker intrabar stress to the frozen base "
        "stress anchor. That path statistic already reflects observed frequency, win/loss order, and payoff. "
        "Direct frequency and win-rate equalization is shown only as a sensitivity because it produces extreme "
        "sizes from one MNQ loss and twelve NQ losses.",
        "",
        sizing[
            [
                "market",
                "base_campaigns",
                "rare_campaigns",
                "base_win_rate_pct",
                "rare_win_rate_pct",
                "raw_stress_multiplier",
                "entry_qty",
                "tp1_qty",
                "tp2_qty",
                "runner_qty",
                "frequency_equalized_entry_qty_sensitivity",
                "loss_frequency_equalized_entry_qty_sensitivity",
            ]
        ].to_markdown(index=False),
        "",
        "## Broker replay",
        "",
        comparison[
            [
                "market",
                "variant",
                "campaigns",
                "units",
                "net_usd",
                "intrabar_stress_dd_usd",
                "stress_target_error_pct",
                "net_over_stress",
                "delta_net_vs_base_usd",
                "delta_net_over_stress_vs_base",
                "win_rate_pct",
                "causality_violations",
            ]
        ].to_markdown(index=False),
        "",
        "Execution audit: **%s** across %d campaign comparisons."
        % ("PASS" if audit_pass else "FAIL", len(audit)),
        "",
        "## Nested deep-check",
        "",
        "The small normalized sleeves were rerun with 999 circular shifts and 2,000 bootstrap samples. "
        "These are nested, post-selection diagnostics: no newly discovered row is deployable from this run.",
        "",
    ]
    if shortlist.empty:
        lines.append("No condition had a positive, same-sign discovery/holdout effect with the relaxed subset sample rules.")
    else:
        lines.append(
            shortlist[
                [
                    "market",
                    "condition",
                    "n_condition",
                    "condition_wr_pct",
                    "complement_wr_pct",
                    "winner_rate_lift_pct",
                    "effect_avg_usd",
                    "bh_q",
                    "status",
                ]
            ].head(12).to_markdown(index=False)
        )
    lines.extend(
        [
            "",
            "## Experimental gates",
            "",
            gates.to_markdown(index=False),
            "",
            "## Guardrails",
            "",
            "- Paper/shadow only. This run does not authorize funded or demo-live quantities.",
            "- Sizing is ex-post stress matching, not a prospective risk guarantee; liquidity and market impact are not modeled.",
            "- Recompute the SMA150 flag only after the completed prior RTH session. Missing/future override timestamps fall back to five contracts.",
            "- Do not use the 100-plus-contract frequency sensitivities as executable sizes.",
            "- Preserve the canonical q<=0.10 results and require a prospective sample before promotion.",
            "",
            "Chart: [risk normalization and whole-book overlay](charts/risk_normalization_and_overlay.png)",
            "",
            "Charts: [base versus overlay equity](charts/base_vs_sizeup_equity.png) and "
            "[nested deep-check effects](charts/nested_deep_check_effects.png).",
            "",
            "Daily model entries: [MNQ](charts/mnq_daily_rare_sma150_prior_opposed.png) and "
            "[NQ](charts/nq_daily_rare_sma150_prior_opposed.png).",
        ]
    )
    (output_root / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def run(*, output_root: Path = DEFAULT_OUTPUT, force: bool = True) -> Path:
    output_root.mkdir(parents=True, exist_ok=True)
    causality = pd.read_csv(CANONICAL_OUTPUT / "causality_audit.csv")
    parity = pd.read_csv(CANONICAL_OUTPUT / "replay_parity.csv")
    causal_pass = bool(causality["passed"].map(_bool_value).all())
    parity_pass = bool(parity["matches"].map(_bool_value).all())
    gates, decision = experimental_validation_gates(
        _condition_row("mnq_refresh_20261114"),
        _condition_row("nq_extended_2010_2026"),
        canonical_causality_pass=causal_pass,
        canonical_replay_parity_pass=parity_pass,
    )
    if not bool(decision["enabled"]):
        raise RuntimeError("experimental gates failed; refusing to create sizing overlays")
    sizing = build_sizing_table()
    sizing.to_csv(output_root / "sizing_normalization.csv", index=False)
    gates.to_csv(output_root / "experimental_validation_gates.csv", index=False)
    (output_root / "experimental_policy.json").write_text(
        json.dumps(decision, indent=2) + "\n", encoding="utf-8"
    )

    comparison, audit, standalone_states = run_replays(output_root, sizing, force=force)
    comparison = add_comparison_deltas(comparison)
    comparison.to_csv(output_root / "replay_comparison.csv", index=False)
    audit.to_csv(output_root / "replay_execution_audit.csv", index=False)
    shortlist = run_subset_deep_checks(output_root, standalone_states)
    shortlist.to_csv(output_root / "nested_deep_check_shortlist.csv", index=False)
    _write_charts(output_root, sizing, comparison, shortlist)
    _write_report(output_root, gates, decision, sizing, comparison, audit, shortlist)

    inputs = [
        CANONICAL_OUTPUT / "causality_audit.csv",
        CANONICAL_OUTPUT / "replay_parity.csv",
        CANONICAL_OUTPUT / "performance_summary.csv",
        EVENT_CALENDAR,
    ]
    for spec in MARKET_SPECS:
        inputs.extend(
            [
                spec.base_unit_trades,
                spec.base_stress_summary,
                spec.rare_replay_summary,
            ]
        )
    manifest = {
        "study": STUDY,
        "model_name": MODEL_NAME,
        "canonical_fdr_q_max": CANONICAL_FDR_Q_MAX,
        "experimental_fdr_q_max": EXPERIMENTAL_FDR_Q_MAX,
        "threshold_selected_post_hoc": True,
        "sizing_method": "round(5 * abs(base broker stress) / abs(rare broker stress))",
        "deep_check": {
            "null_shifts": 999,
            "bootstrap_samples": 2000,
            "mnq_min_total": 3,
            "mnq_min_split": 1,
            "nq_min_total": 5,
            "nq_min_split": 2,
            "nested_post_selection": True,
        },
        "inputs": [
            {"path": str(path.resolve()), "sha256": _sha256(path)} for path in inputs
        ],
        "outputs": [
            "SUMMARY.md",
            "sizing_normalization.csv",
            "experimental_validation_gates.csv",
            "replay_comparison.csv",
            "replay_execution_audit.csv",
            "nested_deep_check_shortlist.csv",
            "charts/risk_normalization_and_overlay.png",
            "charts/base_vs_sizeup_equity.png",
            "charts/nested_deep_check_effects.png",
            "charts/mnq_daily_rare_sma150_prior_opposed.png",
            "charts/nq_daily_rare_sma150_prior_opposed.png",
        ],
    }
    (output_root / "EXPERIMENT_SPEC.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    print("Wrote %s" % (output_root / "SUMMARY.md"))
    return output_root


def refresh_reports(output_root: Path = DEFAULT_OUTPUT) -> Path:
    sizing = pd.read_csv(output_root / "sizing_normalization.csv")
    comparison = add_comparison_deltas(pd.read_csv(output_root / "replay_comparison.csv"))
    comparison.to_csv(output_root / "replay_comparison.csv", index=False)
    audit = pd.read_csv(output_root / "replay_execution_audit.csv")
    shortlist = pd.read_csv(output_root / "nested_deep_check_shortlist.csv")
    gates = pd.read_csv(output_root / "experimental_validation_gates.csv")
    decision = json.loads((output_root / "experimental_policy.json").read_text(encoding="utf-8"))
    _write_charts(output_root, sizing, comparison, shortlist)
    _write_report(output_root, gates, decision, sizing, comparison, audit, shortlist)
    spec_path = output_root / "EXPERIMENT_SPEC.json"
    manifest = json.loads(spec_path.read_text(encoding="utf-8"))
    for name in (
        "charts/base_vs_sizeup_equity.png",
        "charts/nested_deep_check_effects.png",
        "charts/mnq_daily_rare_sma150_prior_opposed.png",
        "charts/nq_daily_rare_sma150_prior_opposed.png",
    ):
        if name not in manifest["outputs"]:
            manifest["outputs"].append(name)
    spec_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print("Refreshed %s" % (output_root / "SUMMARY.md"))
    return output_root


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--no-force", action="store_true")
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args(argv)
    if args.report_only:
        refresh_reports(args.output_root)
    else:
        run(output_root=args.output_root, force=not args.no_force)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
