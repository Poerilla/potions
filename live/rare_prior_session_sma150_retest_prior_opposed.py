"""Causal standalone model for the rare prior-session SMA150 retest.

The model keeps the existing prior-opposed resting-limit v2b rules unchanged
and adds one pre-session eligibility rule:

1. Build the SMA150 through session D-1.
2. Session D must trade through that already-known level.
3. Session D is complete and the result is available after its final RTH bar.
4. The prior-opposed strategy may trade on the next RTH session only.

The report deliberately separates standalone economic viability from permission
to increase risk in the two base strategies.  A size-up is not promoted unless
the frozen deep-check's multiplicity-aware validation gates pass.
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .nq_v2b_prior_opposed_replay import run as run_prior_opposed_replay
from .prior_opposed_causal_deep_check import (
    NY,
    build_daily_features,
    load_campaigns,
    load_rth_daily,
    score,
)


REPO = Path(__file__).resolve().parents[1]
MODEL_NAME = "rare prior-session SMA150 retest - prior opposed"
MODEL_SLUG = "rare_prior_session_sma150_retest_prior_opposed"
STUDY = "rare_prior_session_sma150_retest_prior_opposed_v1"
DEFAULT_OUTPUT = REPO / "live" / "state" / MODEL_SLUG
CONDITION = "prior_session_retest_ma150"
CONDITION_LEVEL = "prior_session_retest_ma150_level"
SEED = 20261125


@dataclass(frozen=True)
class DatasetSpec:
    key: str
    label: str
    market: str
    root: Path
    split_date: str
    role: str

    @property
    def campaigns_path(self) -> Path:
        return self.root / "annotated_campaigns.csv"

    @property
    def condition_results_path(self) -> Path:
        return self.root / "condition_results.csv"

    @property
    def rth_daily_path(self) -> Path:
        return self.root / "rth_daily.csv"


DEEP_ROOT = REPO / "live" / "state" / "prior_opposed_causal_deep_check"
DATASETS: Tuple[DatasetSpec, ...] = (
    DatasetSpec(
        "mnq_banked",
        "MNQ banked",
        "mnq",
        DEEP_ROOT / "mnq_banked",
        "2024-10-30",
        "published_base",
    ),
    DatasetSpec(
        "mnq_refresh_20261114",
        "MNQ through 2026-11-14",
        "mnq",
        DEEP_ROOT / "mnq_refresh_20261114",
        "2024-10-30",
        "refresh_stress",
    ),
    DatasetSpec(
        "nq_banked",
        "NQ banked",
        "nq",
        DEEP_ROOT / "nq_banked",
        "2024-10-30",
        "modern_contract_check",
    ),
    DatasetSpec(
        "nq_extended_2010_2026",
        "NQ extended 2010-2026",
        "nq",
        DEEP_ROOT / "nq_extended_2010_2026",
        "2021-03-04",
        "long_history",
    ),
)

REPLAY_CONFIG: Mapping[str, Mapping[str, object]] = {
    "mnq": {
        "source_dataset": "mnq_refresh_20261114",
        "minute_bars": REPO / "mnq" / "raw" / "mnq_1m_20210304_20261114.csv",
        "daily": REPO / "mnq" / "mnq_daily_through_20261114.csv",
        "st_fills": REPO
        / "live"
        / "state"
        / "mnq_hourly_st_pmc_sl25_tp75_3r_through_20261114"
        / "combined_state"
        / "fills.csv",
        "st_orders": REPO
        / "live"
        / "state"
        / "mnq_hourly_st_pmc_sl25_tp75_3r_through_20261114"
        / "combined_state"
        / "orders.csv",
        "start": date(2021, 3, 4),
    },
    "nq": {
        "source_dataset": "nq_extended_2010_2026",
        "minute_bars": REPO / "nq" / "raw" / "nq_front_1m_20100606_20261114.csv",
        "daily": REPO / "nq" / "nq_daily_through_20261114.csv",
        "st_fills": REPO
        / "live"
        / "state"
        / "hourly_st_pmc_strategyplugin_variants_cross_market"
        / "nq"
        / "combined_state"
        / "fills.csv",
        "st_orders": REPO
        / "live"
        / "state"
        / "hourly_st_pmc_strategyplugin_variants_cross_market"
        / "nq"
        / "combined_state"
        / "orders.csv",
        "start": date(2010, 6, 6),
    },
}


def _bool_series(values: pd.Series) -> pd.Series:
    if values.dtype == bool:
        return values.fillna(False)
    return values.astype(str).str.strip().str.lower().isin({"1", "true", "yes"})


def _as_bool(value: object) -> bool:
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes"}


def _finite(value: object, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _json_value(value: object) -> object:
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    return value


def _money(value: object) -> str:
    number = float(value)
    if number < 0:
        return "-${:,.0f}".format(abs(number))
    return "${:,.0f}".format(number)


def _load_annotated(spec: DatasetSpec) -> pd.DataFrame:
    frame = pd.read_csv(spec.campaigns_path)
    frame["entry_ts"] = pd.to_datetime(frame["entry_ts"], utc=True).dt.tz_convert(NY)
    frame["exit_ts"] = pd.to_datetime(frame["exit_ts"], utc=True).dt.tz_convert(NY)
    frame["daily_available_at"] = pd.to_datetime(
        frame["daily_available_at"], utc=True, errors="coerce"
    ).dt.tz_convert(NY)
    frame["net_usd"] = pd.to_numeric(frame["net_usd"], errors="coerce").fillna(0.0)
    frame[CONDITION] = _bool_series(frame[CONDITION])
    frame[CONDITION + "_valid"] = _bool_series(frame[CONDITION + "_valid"])
    frame["dataset"] = spec.key
    frame["dataset_label"] = spec.label
    return frame.sort_values("entry_ts").reset_index(drop=True)


def _condition_row(spec: DatasetSpec) -> pd.Series:
    results = pd.read_csv(spec.condition_results_path)
    rows = results[results["condition"].astype(str) == CONDITION]
    if len(rows) != 1:
        raise ValueError("%s must contain exactly one %s row" % (spec.key, CONDITION))
    return rows.iloc[0]


def build_session_feature_gate(rth_daily: pd.DataFrame) -> pd.DataFrame:
    """Return a fail-closed pre-session gate for every RTH session in the cache."""
    daily = build_daily_features(rth_daily)
    sessions = pd.DataFrame({"session_date": daily["session_date"].astype(str)})
    decision_naive = pd.to_datetime(sessions["session_date"], errors="raise")
    sessions["decision_ts"] = decision_naive.dt.tz_localize(NY) + pd.Timedelta(
        hours=9, minutes=30
    )
    right = daily[
        [
            "session_date",
            "available_at",
            CONDITION,
            CONDITION + "_valid",
            CONDITION_LEVEL,
            "low",
            "high",
        ]
    ].copy()
    right = right.rename(
        columns={
            "session_date": "feature_session_date",
            "available_at": "feature_available_at",
            "low": "feature_low",
            "high": "feature_high",
        }
    )
    gate = pd.merge_asof(
        sessions.sort_values("decision_ts"),
        right.sort_values("feature_available_at"),
        left_on="decision_ts",
        right_on="feature_available_at",
        direction="backward",
        allow_exact_matches=False,
    )
    gate[CONDITION] = _bool_series(gate[CONDITION])
    gate[CONDITION + "_valid"] = _bool_series(gate[CONDITION + "_valid"])
    gate["eligible"] = gate[CONDITION] & gate[CONDITION + "_valid"]
    gate["causal"] = gate["feature_available_at"].notna() & (
        gate["feature_available_at"] < gate["decision_ts"]
    )
    gate.loc[~gate["causal"], "eligible"] = False
    return gate.sort_values("decision_ts").reset_index(drop=True)


def _attach_retest_audit(frame: pd.DataFrame, spec: DatasetSpec) -> pd.DataFrame:
    daily = build_daily_features(load_rth_daily(spec.rth_daily_path))
    audit = daily[
        [
            "session_date",
            "available_at",
            "low",
            "high",
            CONDITION,
            CONDITION + "_valid",
            CONDITION_LEVEL,
        ]
    ].rename(
        columns={
            "session_date": "feature_session_date",
            "available_at": "audit_available_at",
            "low": "audit_low",
            "high": "audit_high",
            CONDITION: "audit_condition",
            CONDITION + "_valid": "audit_valid",
            CONDITION_LEVEL: "audit_retest_level",
        }
    )
    out = frame.merge(audit, on="feature_session_date", how="left", validate="many_to_one")
    out["audit_condition"] = _bool_series(out["audit_condition"])
    out["audit_valid"] = _bool_series(out["audit_valid"])
    return out


def causality_audit(frame: pd.DataFrame, spec: DatasetSpec) -> pd.DataFrame:
    selected = _attach_retest_audit(frame.loc[frame[CONDITION]].copy(), spec)
    rows: List[Dict[str, object]] = []
    for row in selected.itertuples(index=False):
        checks = {
            "annotated_feature_before_entry": pd.Timestamp(row.daily_available_at)
            < pd.Timestamp(row.entry_ts),
            "recomputed_feature_before_entry": pd.Timestamp(row.audit_available_at)
            < pd.Timestamp(row.entry_ts),
            "feature_session_precedes_trade": str(row.feature_session_date)
            < str(row.session_date),
            "condition_recomputes_true": bool(row.audit_condition),
            "condition_history_valid": bool(row.audit_valid),
            "known_level_inside_feature_session_range": float(row.audit_low)
            <= float(row.audit_retest_level)
            <= float(row.audit_high),
        }
        for check, passed in checks.items():
            rows.append(
                {
                    "dataset": spec.key,
                    "campaign_id": row.campaign_id,
                    "session_date": row.session_date,
                    "check": check,
                    "passed": bool(passed),
                    "feature_session_date": row.feature_session_date,
                    "feature_available_at": row.audit_available_at,
                    "entry_ts": row.entry_ts,
                    "retest_level": row.audit_retest_level,
                }
            )
    return pd.DataFrame(rows)


def _performance_row(frame: pd.DataFrame, spec: DatasetSpec, segment: str) -> Dict[str, object]:
    values = frame["net_usd"].to_numpy(float)
    metrics = score(values)
    top_winner_share = 0.0
    if metrics["net"] > 0 and len(frame):
        top_winner_share = max(0.0, float(frame["net_usd"].max())) / float(metrics["net"])
    return {
        "dataset": spec.key,
        "label": spec.label,
        "market": spec.market.upper(),
        "role": spec.role,
        "segment": segment,
        "campaigns": int(metrics["n"]),
        "net_usd": float(metrics["net"]),
        "closed_dd_usd": float(metrics["closed_dd"]),
        "net_over_closed_dd": float(metrics["ns"]),
        "win_rate_pct": 100.0 * float(metrics["wr"]),
        "profit_factor": float(metrics["pf"]),
        "average_usd": float(metrics["avg"]),
        "top_winner_share_pct": 100.0 * top_winner_share,
    }


def _performance_tables(
    selected: Mapping[str, pd.DataFrame], specs: Mapping[str, DatasetSpec]
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    performance_rows: List[Dict[str, object]] = []
    yearly_rows: List[Dict[str, object]] = []
    for key, frame in selected.items():
        spec = specs[key]
        performance_rows.append(_performance_row(frame, spec, "all"))
        split = pd.Timestamp(spec.split_date, tz=NY)
        performance_rows.append(
            _performance_row(frame[frame["entry_ts"] < split], spec, "pre_split")
        )
        performance_rows.append(
            _performance_row(frame[frame["entry_ts"] >= split], spec, "post_split")
        )
        for year, group in frame.groupby(frame["entry_ts"].dt.year):
            row = _performance_row(group, spec, "year")
            row["year"] = int(year)
            yearly_rows.append(row)
    return pd.DataFrame(performance_rows), pd.DataFrame(yearly_rows)


def _size_up_sensitivity(
    all_campaigns: Mapping[str, pd.DataFrame], specs: Mapping[str, DatasetSpec]
) -> pd.DataFrame:
    rows: List[Dict[str, object]] = []
    for key, frame in all_campaigns.items():
        base_values = frame["net_usd"].to_numpy(float)
        mask = frame[CONDITION].to_numpy(bool)
        base_score = score(base_values)
        for multiplier in (1.0, 1.20, 1.25, 2.0):
            sized = base_values.copy()
            sized[mask] *= multiplier
            metrics = score(sized)
            rows.append(
                {
                    "dataset": key,
                    "label": specs[key].label,
                    "multiplier": multiplier,
                    "condition_campaigns": int(mask.sum()),
                    "coverage_pct": 100.0 * float(mask.mean()),
                    "net_usd": metrics["net"],
                    "closed_dd_usd": metrics["closed_dd"],
                    "net_over_closed_dd": metrics["ns"],
                    "delta_net_usd": metrics["net"] - base_score["net"],
                    "delta_net_over_closed_dd": metrics["ns"] - base_score["ns"],
                    "status": "sensitivity_only",
                }
            )
    return pd.DataFrame(rows)


def _gate_row(name: str, category: str, passed: bool, observed: object, rule: str) -> Dict[str, object]:
    return {
        "gate": name,
        "category": category,
        "passed": bool(passed),
        "observed": observed,
        "rule": rule,
    }


def validation_gates(
    performance: pd.DataFrame,
    condition_rows: Mapping[str, pd.Series],
    causality: pd.DataFrame,
) -> Tuple[pd.DataFrame, Dict[str, object]]:
    def perf(key: str, segment: str = "all") -> pd.Series:
        rows = performance[
            (performance["dataset"] == key) & (performance["segment"] == segment)
        ]
        if len(rows) != 1:
            raise ValueError("missing performance row for %s/%s" % (key, segment))
        return rows.iloc[0]

    nq_ext = perf("nq_extended_2010_2026")
    nq_old = perf("nq_extended_2010_2026", "pre_split")
    nq_modern = perf("nq_extended_2010_2026", "post_split")
    mnq_refresh = perf("mnq_refresh_20261114")
    failed_causal = int((~causality["passed"].astype(bool)).sum()) if not causality.empty else 0

    model_gates = [
        _gate_row("causality", "standalone_model", failed_causal == 0, failed_causal, "zero failed checks"),
        _gate_row(
            "extended_sample",
            "standalone_model",
            int(nq_ext["campaigns"]) >= 30,
            int(nq_ext["campaigns"]),
            "NQ extended campaigns >= 30",
        ),
        _gate_row(
            "mnq_sample",
            "standalone_model",
            int(mnq_refresh["campaigns"]) >= 10,
            int(mnq_refresh["campaigns"]),
            "MNQ refresh campaigns >= 10",
        ),
        _gate_row(
            "older_era_economics",
            "standalone_model",
            float(nq_old["net_usd"]) > 0 and float(nq_old["profit_factor"]) > 1.0,
            "net=%s PF=%.2f" % (_money(nq_old["net_usd"]), nq_old["profit_factor"]),
            "pre-2021 NQ net > 0 and PF > 1",
        ),
        _gate_row(
            "modern_era_economics",
            "standalone_model",
            float(nq_modern["net_usd"]) > 0 and float(nq_modern["profit_factor"]) > 1.0,
            "net=%s PF=%.2f" % (_money(nq_modern["net_usd"]), nq_modern["profit_factor"]),
            "modern NQ net > 0 and PF > 1",
        ),
        _gate_row(
            "concentration",
            "standalone_model",
            float(nq_ext["top_winner_share_pct"]) <= 50.0,
            "%.1f%%" % nq_ext["top_winner_share_pct"],
            "largest winner <= 50% of selected net",
        ),
    ]
    ext_condition = condition_rows["nq_extended_2010_2026"]
    mnq_condition = condition_rows["mnq_refresh_20261114"]
    size_gates = [
        _gate_row(
            "extended_fdr",
            "size_up",
            _finite(ext_condition["bh_q"], 1.0) <= 0.10,
            "q=%.3f" % _finite(ext_condition["bh_q"], 1.0),
            "Benjamini-Hochberg q <= 0.10",
        ),
        _gate_row(
            "extended_status",
            "size_up",
            str(ext_condition["status"]) == "VALIDATED_HYPOTHESIS",
            str(ext_condition["status"]),
            "deep-check status is VALIDATED_HYPOTHESIS",
        ),
        _gate_row(
            "mnq_sample_status",
            "size_up",
            str(mnq_condition["status"]) == "VALIDATED_HYPOTHESIS",
            str(mnq_condition["status"]),
            "MNQ refresh status is VALIDATED_HYPOTHESIS",
        ),
        _gate_row(
            "chronological_sign",
            "size_up",
            _as_bool(ext_condition["oos_consistent"]),
            "discovery=%.2f holdout=%.2f"
            % (
                _finite(ext_condition["discovery_effect_avg_usd"]),
                _finite(ext_condition["holdout_effect_avg_usd"]),
            ),
            "discovery and holdout effects have the same non-zero sign",
        ),
    ]
    gates = pd.DataFrame(model_gates + size_gates)
    model_pass = bool(gates.loc[gates["category"] == "standalone_model", "passed"].all())
    size_pass = model_pass and bool(gates.loc[gates["category"] == "size_up", "passed"].all())
    decision = {
        "model_name": MODEL_NAME,
        "model_slug": MODEL_SLUG,
        "standalone_model_decision": "PASS_RESEARCH_MODEL" if model_pass else "FAIL",
        "size_up_decision": "PASS" if size_pass else "NOT_VALIDATED",
        "base_size_up_applied": bool(size_pass),
        "base_strategy_action": "add pre-session size-up filter"
        if size_pass
        else "leave MNQ and NQ base sizing unchanged",
        "decision_standard": "frozen before report generation",
    }
    return gates, decision


def _overlap_table(selected: Mapping[str, pd.DataFrame]) -> pd.DataFrame:
    mnq = selected["mnq_refresh_20261114"][
        ["session_date", "entry_ts", "side", "net_usd"]
    ].rename(columns={"net_usd": "mnq_net_usd", "entry_ts": "mnq_entry_ts"})
    nq = selected["nq_banked"][["session_date", "entry_ts", "side", "net_usd"]].rename(
        columns={"net_usd": "nq_net_usd", "entry_ts": "nq_entry_ts"}
    )
    overlap = mnq.merge(nq, on=["session_date", "side"], how="outer", indicator=True)
    overlap["nq_mnq_equivalent_usd"] = overlap["nq_net_usd"] / 10.0
    overlap["equivalent_difference_usd"] = (
        overlap["nq_mnq_equivalent_usd"] - overlap["mnq_net_usd"]
    )
    return overlap.sort_values("session_date").reset_index(drop=True)


def _write_performance_chart(
    output_root: Path, selected: Mapping[str, pd.DataFrame], yearly: pd.DataFrame
) -> None:
    charts = output_root / "charts"
    charts.mkdir(parents=True, exist_ok=True)
    nq = selected["nq_extended_2010_2026"].copy()
    nq["equity"] = nq["net_usd"].cumsum()
    nq["drawdown"] = nq["equity"] - nq["equity"].cummax()
    split = pd.Timestamp("2021-03-04", tz=NY)

    fig, axes = plt.subplots(2, 2, figsize=(15, 9))
    ax = axes[0, 0]
    ax.plot(nq["entry_ts"], nq["equity"], color="#0b6e69", linewidth=2.0)
    ax.axvline(split, color="#c06c21", linestyle="--", linewidth=1.2, label="modern split")
    ax.set_title("NQ extended selected-model equity")
    ax.set_ylabel("Campaign-close equity ($)")
    ax.legend(frameon=False)

    ax = axes[0, 1]
    ax.fill_between(nq["entry_ts"], nq["drawdown"], 0, color="#b33a3a", alpha=0.38)
    ax.axvline(split, color="#c06c21", linestyle="--", linewidth=1.2)
    ax.set_title("NQ extended campaign-close drawdown")
    ax.set_ylabel("Drawdown ($)")

    annual = yearly[yearly["dataset"] == "nq_extended_2010_2026"].sort_values("year")
    ax = axes[1, 0]
    colors = np.where(annual["net_usd"] >= 0, "#24796b", "#b33a3a")
    bars = ax.bar(annual["year"].astype(str), annual["net_usd"], color=colors)
    for bar, count in zip(bars, annual["campaigns"]):
        y = bar.get_height()
        ax.text(
            bar.get_x() + bar.get_width() / 2.0,
            y,
            "n=%d" % int(count),
            ha="center",
            va="bottom" if y >= 0 else "top",
            fontsize=8,
        )
    ax.axhline(0, color="#333333", linewidth=0.8)
    ax.set_title("NQ selected-model yearly net")
    ax.tick_params(axis="x", rotation=45)
    ax.set_ylabel("Net ($)")

    ax = axes[1, 1]
    event_no = np.arange(1, len(nq) + 1)
    colors = np.where(nq["entry_ts"] < split, "#6d8796", "#d07a2d")
    ax.axhline(0, color="#333333", linewidth=0.8)
    ax.vlines(event_no, 0, nq["net_usd"], color=colors, alpha=0.55, linewidth=1.0)
    ax.scatter(event_no, nq["net_usd"], c=colors, s=32, zorder=3)
    ax.set_title("Every NQ occurrence: older history vs modern")
    ax.set_xlabel("Occurrence number")
    ax.set_ylabel("Campaign net ($)")

    for axis in axes.flat:
        axis.grid(True, alpha=0.18)
    fig.suptitle(MODEL_NAME, fontsize=16, fontweight="bold")
    fig.tight_layout(rect=(0, 0, 1, 0.96))
    fig.savefig(charts / "model_performance.png", dpi=150, bbox_inches="tight")
    plt.close(fig)


def _write_contract_chart(output_root: Path, overlap: pd.DataFrame) -> None:
    both = overlap[overlap["_merge"] == "both"].copy()
    charts = output_root / "charts"
    fig, axes = plt.subplots(1, 2, figsize=(14, 5.5))
    axes[0].plot(
        pd.to_datetime(both["session_date"]),
        both["mnq_net_usd"].cumsum(),
        label="MNQ",
        color="#0b6e69",
        linewidth=2.0,
    )
    axes[0].plot(
        pd.to_datetime(both["session_date"]),
        both["nq_mnq_equivalent_usd"].cumsum(),
        label="NQ / 10",
        color="#d07a2d",
        linewidth=1.7,
        linestyle="--",
    )
    axes[0].set_title("Modern overlap: cumulative equivalent P&L")
    axes[0].set_ylabel("Net ($, MNQ equivalent)")
    axes[0].legend(frameon=False)

    axes[1].scatter(
        both["mnq_net_usd"],
        both["nq_mnq_equivalent_usd"],
        color="#275d71",
        s=45,
        alpha=0.85,
    )
    low = float(min(both["mnq_net_usd"].min(), both["nq_mnq_equivalent_usd"].min()))
    high = float(max(both["mnq_net_usd"].max(), both["nq_mnq_equivalent_usd"].max()))
    axes[1].plot([low, high], [low, high], color="#777777", linestyle="--", linewidth=1.0)
    corr = both[["mnq_net_usd", "nq_mnq_equivalent_usd"]].corr().iloc[0, 1]
    axes[1].set_title("Same underlying sessions, correlation %.4f" % corr)
    axes[1].set_xlabel("MNQ campaign net ($)")
    axes[1].set_ylabel("NQ / 10 campaign net ($)")
    for axis in axes:
        axis.grid(True, alpha=0.18)
    fig.suptitle("MNQ and NQ are a contract-scale check, not independent markets", fontweight="bold")
    fig.tight_layout(rect=(0, 0, 1, 0.93))
    fig.savefig(charts / "mnq_nq_contract_comparison.png", dpi=150, bbox_inches="tight")
    plt.close(fig)


def _write_condition_chart(output_root: Path, selected_nq: pd.DataFrame, spec: DatasetSpec) -> None:
    daily = build_daily_features(load_rth_daily(spec.rth_daily_path)).copy()
    daily["date"] = pd.to_datetime(daily["session_date"])
    event = selected_nq[["feature_session_date", "net_usd"]].copy()
    event["feature_session_date"] = event["feature_session_date"].astype(str)
    daily = daily.merge(
        event.rename(columns={"feature_session_date": "session_date", "net_usd": "next_net_usd"}),
        on="session_date",
        how="left",
    )
    distance = 100.0 * (daily["close"] - daily[CONDITION_LEVEL]) / daily[CONDITION_LEVEL]
    modern = daily[daily["date"] >= pd.Timestamp("2021-01-01")]
    hits = daily[daily["next_net_usd"].notna()]

    charts = output_root / "charts"
    fig, axes = plt.subplots(2, 1, figsize=(15, 8), sharex=False)
    axes[0].plot(daily["date"], distance, color="#536d79", linewidth=1.0)
    axes[0].axhline(0, color="#222222", linewidth=0.8)
    axes[0].scatter(
        hits["date"],
        100.0 * (hits["close"] - hits[CONDITION_LEVEL]) / hits[CONDITION_LEVEL],
        c=np.where(hits["next_net_usd"] >= 0, "#147d64", "#b33a3a"),
        s=42,
        zorder=4,
        label="retest followed by selected campaign",
    )
    axes[0].set_title("Feature session close versus the SMA150 known at its open")
    axes[0].set_ylabel("Close distance from live SMA150 (%)")
    axes[0].legend(frameon=False)

    axes[1].plot(modern["date"], modern["close"], color="#173f5f", linewidth=1.5, label="NQ RTH close")
    axes[1].plot(
        modern["date"],
        modern[CONDITION_LEVEL],
        color="#d07a2d",
        linewidth=1.3,
        label="SMA150 through D-1",
    )
    modern_hits = modern[modern["next_net_usd"].notna()]
    axes[1].scatter(
        modern_hits["date"],
        modern_hits[CONDITION_LEVEL],
        c=np.where(modern_hits["next_net_usd"] >= 0, "#147d64", "#b33a3a"),
        s=58,
        zorder=4,
        label="retest feature day",
    )
    axes[1].set_title("Modern retest locations; trade, if any, occurs next RTH session")
    axes[1].set_ylabel("NQ points")
    axes[1].legend(frameon=False, ncol=3)
    axes[1].xaxis.set_major_locator(mdates.YearLocator())
    axes[1].xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    for axis in axes:
        axis.grid(True, alpha=0.18)
    fig.suptitle("Causal condition anatomy", fontsize=16, fontweight="bold")
    fig.tight_layout(rect=(0, 0, 1, 0.96))
    fig.savefig(charts / "sma150_retest_condition.png", dpi=150, bbox_inches="tight")
    plt.close(fig)


def _parity_signature(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.copy()
    out["entry_ts"] = pd.to_datetime(out["entry_ts"], utc=True).dt.tz_convert(NY)
    out["exit_ts"] = pd.to_datetime(out["exit_ts"], utc=True).dt.tz_convert(NY)
    out["key"] = out["entry_ts"].astype(str) + "|" + out["side"].astype(str)
    return out[["key", "entry_ts", "exit_ts", "side", "entry_price", "net_usd"]]


def replay_parity(
    replay_campaigns: pd.DataFrame, expected: pd.DataFrame, market: str
) -> pd.DataFrame:
    actual = _parity_signature(replay_campaigns).rename(
        columns={
            "entry_ts": "actual_entry_ts",
            "exit_ts": "actual_exit_ts",
            "entry_price": "actual_entry_price",
            "net_usd": "actual_net_usd",
        }
    )
    wanted = _parity_signature(expected).rename(
        columns={
            "entry_ts": "expected_entry_ts",
            "exit_ts": "expected_exit_ts",
            "entry_price": "expected_entry_price",
            "net_usd": "expected_net_usd",
        }
    )
    merged = wanted.merge(actual, on=["key", "side"], how="outer", indicator=True)
    merged["market"] = market.upper()
    merged["net_diff_usd"] = merged["actual_net_usd"] - merged["expected_net_usd"]
    merged["entry_price_diff"] = merged["actual_entry_price"] - merged["expected_entry_price"]
    merged["matches"] = (
        (merged["_merge"] == "both")
        & merged["net_diff_usd"].abs().le(0.01)
        & merged["entry_price_diff"].abs().le(1e-9)
        & (merged["actual_exit_ts"] == merged["expected_exit_ts"])
    )
    return merged.sort_values("key").reset_index(drop=True)


def run_replays(
    output_root: Path,
    selected: Mapping[str, pd.DataFrame],
    specs: Mapping[str, DatasetSpec],
    *,
    force: bool,
) -> pd.DataFrame:
    parity_rows: List[pd.DataFrame] = []
    for market in ("mnq", "nq"):
        cfg = REPLAY_CONFIG[market]
        source_key = str(cfg["source_dataset"])
        source_spec = specs[source_key]
        gate = build_session_feature_gate(load_rth_daily(source_spec.rth_daily_path))
        replay_root = output_root / "replays" / market
        replay_root.mkdir(parents=True, exist_ok=True)
        gate.to_csv(replay_root / "session_feature_gate.csv", index=False)
        eligible_dates = gate.loc[gate["eligible"], "session_date"].astype(str).tolist()
        result = run_prior_opposed_replay(
            replay_root,
            force=force,
            market=market,
            start=cfg["start"],  # type: ignore[arg-type]
            dbn_path=Path(cfg["minute_bars"]),
            daily_path=Path(cfg["daily"]),
            st_fills_path=Path(cfg["st_fills"]),
            st_orders_path=Path(cfg["st_orders"]),
            gate_mode="resting_limit",
            prior_opposite_only=True,
            book="S_1_1_3",
            session_gate_dates=eligible_dates,
            strategy_id_override="%s_%s" % (market, MODEL_SLUG),
        )
        replay_campaigns = load_campaigns(result.state_root / "unit_trades.csv")
        parity = replay_parity(replay_campaigns, selected[source_key], market)
        parity.to_csv(replay_root / "replay_parity.csv", index=False)
        parity_rows.append(parity)
    return pd.concat(parity_rows, ignore_index=True)


def _write_report(
    output_root: Path,
    performance: pd.DataFrame,
    yearly: pd.DataFrame,
    gates: pd.DataFrame,
    decision: Mapping[str, object],
    overlap: pd.DataFrame,
    parity: Optional[pd.DataFrame],
) -> None:
    all_rows = performance[performance["segment"] == "all"].set_index("dataset")
    old = performance[
        (performance["dataset"] == "nq_extended_2010_2026")
        & (performance["segment"] == "pre_split")
    ].iloc[0]
    modern = performance[
        (performance["dataset"] == "nq_extended_2010_2026")
        & (performance["segment"] == "post_split")
    ].iloc[0]
    parity_text = "not run"
    if parity is not None and not parity.empty:
        parity_text = "%d / %d exact campaign matches" % (
            int(parity["matches"].sum()),
            len(parity),
        )
    common = overlap[overlap["_merge"] == "both"]
    corr = common[["mnq_net_usd", "nq_mnq_equivalent_usd"]].corr().iloc[0, 1]
    replay_rows = []
    for market in ("mnq", "nq"):
        path = output_root / "replays" / market / "summary.csv"
        if path.exists():
            replay_rows.append(pd.read_csv(path).iloc[0])
    lines = [
        "# %s" % MODEL_NAME,
        "",
        "Model slug: `%s`. This is a separate, replayable research model; it is not an activated size-up."
        % MODEL_SLUG,
        "",
        "## Result",
        "",
        "| Dataset | Campaigns | Net | Closed DD | Net/DD | Win rate | PF | Avg |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for key in ["mnq_banked", "mnq_refresh_20261114", "nq_banked", "nq_extended_2010_2026"]:
        row = all_rows.loc[key]
        lines.append(
            "| %s | %d | %s | %s | %.2f | %.1f%% | %.2f | %s |"
            % (
                row["label"],
                int(row["campaigns"]),
                _money(row["net_usd"]),
                _money(row["closed_dd_usd"]),
                row["net_over_closed_dd"],
                row["win_rate_pct"],
                row["profit_factor"],
                _money(row["average_usd"]),
            )
        )
    if replay_rows:
        lines.extend(
            [
                "",
                "## Broker replay risk",
                "",
                "| Market | Campaigns | Net | Intrabar stress DD | Net/stress | PF | Causal violations |",
                "|---|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for row in replay_rows:
            market = str(row["strategy_id"]).split("_", 1)[0].upper()
            lines.append(
                "| %s | %d | %s | %s | %.2f | %.2f | %d |"
                % (
                    market,
                    int(row["trades"]),
                    _money(row["net_usd"]),
                    _money(row["intrabar_stress_dd_usd"]),
                    float(row["net_over_stress"]),
                    float(row["profit_factor"]),
                    int(row["causality_violations"]),
                )
            )
        lines.extend(
            [
                "",
                "Broker intrabar stress is the authoritative risk denominator. "
                "It is materially larger than the campaign-close drawdown shown in the first table.",
            ]
        )
    lines.extend(
        [
            "",
            "NQ extended split: pre-2021 `%d` campaigns, %s net, PF `%.2f`; modern `%d` campaigns, %s net, PF `%.2f`."
            % (
                int(old["campaigns"]),
                _money(old["net_usd"]),
                old["profit_factor"],
                int(modern["campaigns"]),
                _money(modern["net_usd"]),
                modern["profit_factor"],
            ),
            "",
            "## Causality",
            "",
            "The gate uses session D's RTH high/low against the SMA150 formed through D-1. "
            "It becomes available only after D's final RTH bar and is consumed at the next session's 09:30 decision point. "
            "The prior-opposed ST resting-limit event must still exist before the v2b order arms.",
            "",
            "Replay parity: **%s**. No realized entry price is used by this model." % parity_text,
            "",
            "## Promotion decision",
            "",
            "- Standalone model: **%s**." % decision["standalone_model_decision"],
            "- Size-up: **%s**." % decision["size_up_decision"],
            "- Base action: **%s**." % decision["base_strategy_action"],
            "",
            "The selected model holds up economically, but it does not clear the stricter risk-promotion standard. "
            "Extended NQ has raw `p=0.026` but `BH q=0.616`, and MNQ remains `LOW_SAMPLE`. "
            "Therefore the code leaves both base strategies at their existing size.",
            "",
            "MNQ and NQ are not independent confirmations: `%d` modern sessions overlap and NQ/10 versus MNQ P&L correlation is `%.4f`."
            % (len(common), corr),
            "",
            "## Limits",
            "",
            "- This is a post-selection research model. The extended NQ history was part of the investigation, not a fresh untouched holdout.",
            "- It inherits the base replay's documented full-day front-contract selection, 15:59 exit-ordering, early-close, and one-minute fill-ambiguity limitations.",
            "- The replay uses a causally generated static date map. A paper implementation must recompute the next-session flag only after each completed RTH session.",
            "",
            "## Charts",
            "",
            "- [Performance and yearly stability](charts/model_performance.png)",
            "- [MNQ versus NQ contract comparison](charts/mnq_nq_contract_comparison.png)",
            "- [Causal SMA150 retest anatomy](charts/sma150_retest_condition.png)",
            "",
            "## Gate ledger",
            "",
            gates.to_markdown(index=False),
            "",
            "`size_up_sensitivity.csv` is linear sensitivity only, not an executable sizing claim. "
            "A prospective paper sample or genuinely untouched underlying is the next promotion test.",
            "",
            "## Artifacts",
            "",
            "`performance_summary.csv`, `yearly_performance.csv`, `selected_campaigns_*.csv`, "
            "`causality_audit.csv`, `validation_gates.csv`, `size_up_decision.json`, "
            "`mnq_nq_overlap.csv`, and `replays/`.",
        ]
    )
    (output_root / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def run(*, output_root: Path = DEFAULT_OUTPUT, replay: bool = False, force: bool = True) -> Path:
    output_root.mkdir(parents=True, exist_ok=True)
    specs = {spec.key: spec for spec in DATASETS}
    all_campaigns: Dict[str, pd.DataFrame] = {}
    selected: Dict[str, pd.DataFrame] = {}
    condition_rows: Dict[str, pd.Series] = {}
    causal_parts: List[pd.DataFrame] = []
    for spec in DATASETS:
        frame = _load_annotated(spec)
        all_campaigns[spec.key] = frame
        chosen = _attach_retest_audit(frame.loc[frame[CONDITION]].copy(), spec)
        selected[spec.key] = chosen.sort_values("entry_ts").reset_index(drop=True)
        selected[spec.key].to_csv(
            output_root / ("selected_campaigns_%s.csv" % spec.key), index=False
        )
        condition_rows[spec.key] = _condition_row(spec)
        causal_parts.append(causality_audit(frame, spec))

    performance, yearly = _performance_tables(selected, specs)
    sensitivity = _size_up_sensitivity(all_campaigns, specs)
    causality = pd.concat(causal_parts, ignore_index=True)
    gates, decision = validation_gates(performance, condition_rows, causality)
    overlap = _overlap_table(selected)

    performance.to_csv(output_root / "performance_summary.csv", index=False)
    yearly.to_csv(output_root / "yearly_performance.csv", index=False)
    sensitivity.to_csv(output_root / "size_up_sensitivity.csv", index=False)
    causality.to_csv(output_root / "causality_audit.csv", index=False)
    gates.to_csv(output_root / "validation_gates.csv", index=False)
    overlap.to_csv(output_root / "mnq_nq_overlap.csv", index=False)

    parity: Optional[pd.DataFrame] = None
    if replay:
        parity = run_replays(output_root, selected, specs, force=force)
        parity.to_csv(output_root / "replay_parity.csv", index=False)
    elif (output_root / "replay_parity.csv").exists():
        parity = pd.read_csv(output_root / "replay_parity.csv")
        parity["matches"] = _bool_series(parity["matches"])

    if parity is not None and not parity.empty:
        decision["replay_parity_rows"] = int(len(parity))
        decision["replay_parity_matches"] = int(parity["matches"].sum())
        decision["replay_parity_pass"] = bool(parity["matches"].all())
        gates = pd.concat(
            [
                gates,
                pd.DataFrame(
                    [
                        _gate_row(
                            "broker_replay_parity",
                            "standalone_model",
                            bool(parity["matches"].all()),
                            "%d/%d" % (int(parity["matches"].sum()), len(parity)),
                            "every gated campaign exactly matches its frozen source tape",
                        )
                    ]
                ),
            ],
            ignore_index=True,
        )
        if not bool(parity["matches"].all()):
            decision["standalone_model_decision"] = "FAIL_REPLAY_PARITY"
            decision["size_up_decision"] = "NOT_VALIDATED"
            decision["base_size_up_applied"] = False
            decision["base_strategy_action"] = "leave MNQ and NQ base sizing unchanged"
        gates.to_csv(output_root / "validation_gates.csv", index=False)

    decision_payload = {key: _json_value(value) for key, value in decision.items()}
    (output_root / "size_up_decision.json").write_text(
        json.dumps(decision_payload, indent=2) + "\n", encoding="utf-8"
    )
    model_spec = {
        "study": STUDY,
        "model_name": MODEL_NAME,
        "model_slug": MODEL_SLUG,
        "base_strategy": "prior-opposed resting-limit v2b S_1_1_3",
        "condition": CONDITION,
        "condition_sequence": [
            "SMA150 formed through D-1",
            "completed RTH session D high/low retests that fixed level",
            "feature becomes available after D final RTH bar",
            "next RTH session may arm only after a prior-opposed ST resting-limit event",
        ],
        "uses_realized_entry_price": False,
        "size_up_decision": decision_payload["size_up_decision"],
        "base_size_up_applied": decision_payload["base_size_up_applied"],
        "seed": SEED,
    }
    (output_root / "MODEL_SPEC.json").write_text(
        json.dumps(model_spec, indent=2) + "\n", encoding="utf-8"
    )

    _write_performance_chart(output_root, selected, yearly)
    _write_contract_chart(output_root, overlap)
    _write_condition_chart(output_root, selected["nq_extended_2010_2026"], specs["nq_extended_2010_2026"])
    _write_report(output_root, performance, yearly, gates, decision_payload, overlap, parity)
    print("Wrote %s" % (output_root / "SUMMARY.md"))
    return output_root


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--replay",
        action="store_true",
        help="Run true Engine + PaperBroker replays for MNQ refresh and NQ extended.",
    )
    parser.add_argument("--no-force", action="store_true")
    args = parser.parse_args(argv)
    run(output_root=args.output_root, replay=bool(args.replay), force=not args.no_force)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
