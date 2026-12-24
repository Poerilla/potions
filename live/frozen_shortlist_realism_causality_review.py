"""Independent realism and causality review for frozen portfolio shortlists.

This module is intentionally read-only with respect to strategy state. It audits
the banked tapes and writes a separate review hub; it does not replay, optimize,
or alter any strategy or frozen ranking.
"""

from __future__ import annotations

import csv
import hashlib
import html
import json
import math
import os
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


REPO = Path(__file__).resolve().parents[1]
SOURCE_HUB = REPO / "live/state/frozen_portfolio_research_shortlists"
OUTPUT_HUB = SOURCE_HUB / "codex_realism_causality_review_20261220"

SHORTLISTS = (
    "SHORTLIST_A_OVERALL_CFD_FX_METALS.csv",
    "SHORTLIST_B_EXCLUSIONS_CFD_FX_METALS.csv",
    "SHORTLIST_C_OVERALL_FUTURES.csv",
    "SHORTLIST_D_NO_PRIOR_OPPOSED_FUTURES.csv",
)

# The frozen manifest points at compact audit copies for several books. These
# paths resolve each book to the original Engine state needed for timestamp joins.
STATE_PATHS = {
    "es_daily_p75": "live/state/daily_p75_range_v2b_broker/states/es_p75_v2b_long_apr_dec_2R",
    "gbpusd_daily_p75": "live/state/daily_p75_range_v2b_fx_cfd_metals/states/gbpusd_apr_dec_S_0_1_0",
    "mes_daily_p75": "live/state/daily_p75_range_v2b_broker/states/mes_p75_v2b_long_apr_dec_2R",
    "mes_monthly_oco": "live/state/equity_index_monday_monthly_orb_matrix/states/mes_monthly_oco_S_1_1_1",
    "mes_po_s050": "live/state/v2b_full_history_winners/prior_runs/mes_s_0_5_0/states/mes_v2b_full_history_prior_opposed_s_0_5_0",
    "mnq_clean_break": "live/state/v2b_clean_break_pyramid_trail_sizing_v1/states/mnq_v2b_clean_break_trail06_m4_e2_out_be",
    "mnq_monday_opt": "live/state/mnq_monday_or_m3_s3_r2_optimized/states/mnq_monday_or_m3_s3_r2_skipjuloct_skiptue",
    "mnq_monthly_oco": "live/state/mnq_monthly_orb_variant_sweep_broker/states/mnq_monthly_oco_S_1_1_1",
    "mnq_plain_s010": "live/state/mnq_v2b_plain_ablation_review/states/tp2_preopen_market1600_reverse",
    "mnq_plain_s100": "live/state/mnq_v2b_plain_ablation_review/states/tp1_preopen_market1600_stop_after_tp1",
    "mnq_po_s311": "live/state/mnq_prior_opposed_sizing_sweep_through_20261114/books/S_3_1_1/states/mnq_v2b_prior_opposed_stpmc_only_S_3_1_1",
    "mnq_weekly_p75": "live/state/weekly_p75_5m_broker/engine_states/mnq_prev_week_last_all_6r_long",
    "mym_daily_p75": "live/state/daily_p75_range_v2b_sizing_sweep/states/mym_apr_dec_S_1_1_3",
    "mym_monthly_oco": "live/state/equity_index_monday_monthly_orb_matrix/states/mym_monthly_oco_S_1_1_1",
    "mym_po_s500": "live/state/v2b_full_history_winners/prior_runs/mym_s_5_0_0/states/mym_v2b_full_history_prior_opposed_s_5_0_0",
    "nas100_clean_break": "live/state/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_validation/states/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill",
    "nas100_daily_p75": "live/state/daily_p75_range_v2b_fx_cfd_metals/states/nas100_all_year_S_0_1_0",
    "nas100_monday_or": "live/state/nasdaq_monday_monthly_native_or_width/states/nas100_monday_or_m3_s3_r2_skipjuloct_skiptue",
    "nas100_v2b_s111": "live/state/nas100_v2b_normal_width_sizing_sweep/states/nas100_base_v2b_normal_width_S_1_1_1",
    "nq_plain_s010": "live/state/v2b_full_history_winners/states/nq_v2b_full_history_plain_s_0_1_0",
    "spx500_daily_p75": "live/state/daily_p75_range_v2b_fx_cfd_metals/states/spx500_all_year_S_1_1_1",
    "usdjpy_asia_range": "live/state/fx_v2b_asia_range_london_usdjpy_filters/states/usdjpy_v2b_asia_range_london_S_3_1_3_flt",
    "xagusd_daily_p75": "live/state/daily_p75_range_v2b_fx_cfd_metals/states/xagusd_apr_dec_S_1_2_2",
    "xauusd_daily_p75": "live/state/daily_p75_range_v2b_fx_cfd_metals/states/xauusd_all_year_S_3R",
    "xauusd_monday_or": "live/state/monday_or_phase2/tuneup_broker/states/xauusd_m2_s2_r3_tuneup",
    "ym_daily_p75": "live/state/daily_p75_range_v2b_sizing_sweep/states/ym_apr_dec_S_3R",
    "ym_po_s050": "live/state/v2b_full_history_winners/prior_runs/ym_s_0_5_0/states/ym_v2b_full_history_prior_opposed_s_0_5_0",
    "ym_weekly_p75": "live/state/weekly_p75_5m_broker/engine_states/ym_prev_week_last_all_6r_long",
}

UNDERLYING = {
    "NAS100": "NASDAQ100",
    "NQ": "NASDAQ100",
    "MNQ": "NASDAQ100",
    "SPX500": "SP500",
    "ES": "SP500",
    "MES": "SP500",
    "US30": "DOW30",
    "YM": "DOW30",
    "MYM": "DOW30",
}

PAPER_PRIORITIES = {
    "mes_po_s050+mnq_po_s311+mym_po_s500": (1, "Best sleeve-level causal evidence; three liquid micro contracts, but one correlated prior-opposed family."),
    "nas100_v2b_s111+spx500_daily_p75+usdjpy_asia_range": (2, "No duplicate underlier; SPX500 has only 10 campaigns and the Asia daemon trades a different long ladder."),
    "gbpusd_daily_p75+nas100_clean_break+nas100_v2b_s111": (3, "Better campaign depth than SPX-led baskets, but two NAS100 books cannot be independently managed in one netting account."),
    "es_daily_p75+mnq_monday_opt+ym_daily_p75": (4, "No prior-opposed sleeve, but daily P75 legs are sparse and the Monday book is optimized on the same history."),
}

AUTOMATION_NOTES = {
    "nas100_clean_break": "OANDA practice plugin and adherence evidence exist; 1m synthetic bid/ask replay is not tick/queue proof.",
    "nas100_v2b_s111": "OANDA practice plumbing exists; basket tape is the S_1_1_1 research sizing, so deployment config must be hash-pinned.",
    "nas100_monday_or": "Engine strategy exists, but combining it with another NAS100 book needs separate accounts or portfolio-aware netting.",
    "usdjpy_asia_range": "Automated OANDA practice path exists, but the running/restart-stable long ladder is 0/0/7 while this frozen tape is S_3_1_3_flt.",
}

FAMILY_NOTES = {
    "daily_p75": "Expanding P75 uses completed prior legs, but daily OHLC pathing and synthetic costs cannot prove intraday broker fills; sparse samples dominate several ranks.",
    "weekly_p75": "Prior completed week and next-bar 5m entries are causal; no historical queue or true bid/ask proof.",
    "v2b_prior_opposed": "Completed-hour gate, resting-limit activation, and causal pre-open contract selection are represented in the banked Engine states.",
    "v2b_plain": "Repaired pre-open selection is causal, but the family decays out of sample and is negative in nine of ten full-history portability rows.",
    "clean_break": "The frozen tapes force close-dependent reactive exits at the completed signal-bar close. Live routing occurs afterward, so a next-pass replay is required.",
    "monday_or": "Opening-range sequencing is automatable; selected skip-month/day variants are optimization-conditioned.",
    "monthly_orb_oco": "OCO state is automatable in Engine, but compact daily audit tapes do not establish shared-account broker parity.",
    "v2b_normal_width": "Completed opening range and trailing width mask are causal; source uses synthetic spread/slippage and retrospective regime selection.",
    "asia_range": "Session sequencing is automatable, but the frozen S_3_1_3_flt tape is not identical to the restart-stable live 0/0/7 ladder.",
}


def read_csv(path: Path) -> List[Dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def iter_csv(path: Path) -> Iterable[Dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        yield from csv.DictReader(handle)


def write_csv(path: Path, rows: Sequence[Mapping[str, object]], fields: Sequence[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(fields), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_ts(value: str) -> Optional[datetime]:
    if not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def intish(value: str) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def floatish(value: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return math.nan


def audit_state(book: Mapping[str, str]) -> Dict[str, object]:
    book_id = book["book_id"]
    source_path = REPO / book["source_path"]
    state_path = REPO / STATE_PATHS[book_id]
    orders_path = state_path / "orders.csv"
    fills_path = state_path / "fills.csv"
    features_path = state_path / "feature_snapshots.csv"
    violations_path = state_path / "causality_violations.csv"
    pending_path = state_path / "pending_verifications.csv"

    orders: Dict[str, Dict[str, str]] = {}
    if orders_path.exists():
        orders = {row.get("broker_order_id", ""): row for row in iter_csv(orders_path)}

    fill_count = 0
    fill_unjoined = 0
    fill_at_or_before_live_after = 0
    entry_at_or_before_live_after = 0
    scheduled_close_at_activation = 0
    reactive_close_at_activation = 0
    other_at_or_before_live_after = 0
    spread_fills = 0
    if fills_path.exists():
        for fill in iter_csv(fills_path):
            fill_count += 1
            order = orders.get(fill.get("broker_order_id", ""))
            if order is None:
                fill_unjoined += 1
                continue
            fill_ts = parse_ts(fill.get("ts", ""))
            live_after = parse_ts(order.get("live_after_ts", ""))
            if fill_ts is not None and live_after is not None and fill_ts <= live_after:
                fill_at_or_before_live_after += 1
                reduce_only = str(order.get("reduce_only", "")).lower() == "true"
                role = str(order.get("bracket_role", "")).lower()
                reason = str(fill.get("reason", "")).lower()
                if not reduce_only or role == "entry" or reason in {"entry", "add"}:
                    entry_at_or_before_live_after += 1
                elif reason in {"failed_clean_close", "close_back_into_range", "ambiguous_break_close", "stop_close"}:
                    reactive_close_at_activation += 1
                elif reason in {"eod_close", "close", "month_end_flatten", "week_end"}:
                    scheduled_close_at_activation += 1
                else:
                    other_at_or_before_live_after += 1
            if fill.get("bid_price") and fill.get("ask_price"):
                spread_fills += 1

    feature_count = 0
    feature_order_bad = 0
    if features_path.exists():
        for feature in iter_csv(features_path):
            feature_count += 1
            event_ts = parse_ts(feature.get("event_ts", ""))
            available_ts = parse_ts(feature.get("available_at_ts", ""))
            current_ts = parse_ts(feature.get("current_bar_ts", ""))
            if all((event_ts, available_ts, current_ts)) and not event_ts <= available_ts <= current_ts:
                feature_order_bad += 1

    violation_count = sum(1 for _ in iter_csv(violations_path)) if violations_path.exists() else -1
    pending_count = sum(1 for _ in iter_csv(pending_path)) if pending_path.exists() else -1
    source_hash = sha256(source_path) if source_path.exists() else ""
    evidence_complete = all(
        (
            source_path.exists(),
            state_path.exists(),
            bool(orders),
            fill_count > 0,
            violation_count == 0,
            feature_order_bad == 0,
            fill_unjoined == 0,
        )
    )
    if not evidence_complete:
        structural_status = "INCOMPLETE_OR_FAIL"
    elif entry_at_or_before_live_after or other_at_or_before_live_after:
        structural_status = "FAIL_ORDER_AT_OR_BEFORE_ACTIVATION"
    elif reactive_close_at_activation:
        structural_status = "FAIL_REACTIVE_SAME_BAR_EXIT"
    elif scheduled_close_at_activation:
        structural_status = "NEEDS_PRESUBMIT_OR_NEXT_PASS"
    elif feature_count == 0:
        structural_status = "PASS_ORDER_TIMING_FEATURE_LOG_MISSING"
    else:
        structural_status = "PASS_TIMESTAMPED"

    campaigns = intish(book.get("campaigns", ""))
    sample_grade = "DEEP" if campaigns >= 500 else "MODERATE" if campaigns >= 100 else "THIN" if campaigns >= 30 else "VERY_THIN"
    return {
        "book_id": book_id,
        "instrument": book["instrument"],
        "family": book["family"],
        "config": book["config"],
        "campaigns": campaigns,
        "fills_manifest": intish(book.get("fills", "")),
        "sample_grade": sample_grade,
        "source_path": book["source_path"],
        "state_path": STATE_PATHS[book_id],
        "source_exists": source_path.exists(),
        "source_hash_match": source_hash == book.get("source_sha256", ""),
        "orders": len(orders),
        "fills": fill_count,
        "features": feature_count,
        "causality_violations": violation_count,
        "feature_order_bad": feature_order_bad,
        "fills_at_or_before_live_after": fill_at_or_before_live_after,
        "entry_at_or_before_live_after": entry_at_or_before_live_after,
        "scheduled_close_at_activation": scheduled_close_at_activation,
        "reactive_close_at_activation": reactive_close_at_activation,
        "other_at_or_before_live_after": other_at_or_before_live_after,
        "fills_unjoined": fill_unjoined,
        "fills_with_bid_ask": spread_fills,
        "pending_verifications": pending_count,
        "structural_causality": structural_status,
        "automation_note": AUTOMATION_NOTES.get(book_id, "No exact forward daemon parity was identified for this frozen configuration."),
        "realism_note": FAMILY_NOTES.get(book["family"], "Engine tape exists; exact broker and restart parity remains unverified."),
    }


def load_contributions() -> Dict[Tuple[str, str], float]:
    result: Dict[Tuple[str, str], float] = {}
    for path in (
        REPO / "live/state/certified_cfd_fx_metals_exhaustive_baskets/SLEEVE_CONTRIBUTIONS.csv",
        REPO / "live/state/certified_futures_exhaustive_baskets/SLEEVE_CONTRIBUTIONS.csv",
    ):
        for row in iter_csv(path):
            if row.get("window") == "max_shared":
                result[(row["basket_id"], row["book_id"])] = floatish(row["profit_share"])
    return result


def clean_break_next_pass_sensitivity() -> List[Dict[str, object]]:
    """Price reactive closes at the next bar open without changing trade state.

    This is a narrow net-P/L sensitivity, not a replacement Engine replay. It
    deliberately leaves stress and order interactions unreported.
    """
    specs = (
        {
            "book_id": "mnq_clean_break",
            "state": REPO / STATE_PATHS["mnq_clean_break"],
            "bars": REPO / "mnq/mnq_5min_rth.csv",
            "delay_minutes": 5,
            "tick": 0.25,
            "half_spread": 0.0,
            "point_value": 2.0,
        },
        {
            "book_id": "nas100_clean_break",
            "state": REPO / STATE_PATHS["nas100_clean_break"],
            "bars": REPO / "fx/nas100_1m.csv",
            "delay_minutes": 1,
            "tick": 0.1,
            "half_spread": 0.05,
            "point_value": 1.0,
        },
    )
    reactive = {"failed_clean_close", "close_back_into_range", "ambiguous_break_close", "stop_close"}
    output: List[Dict[str, object]] = []
    for spec in specs:
        pending: List[Tuple[Dict[str, str], datetime]] = []
        target_keys = set()
        for fill in iter_csv(spec["state"] / "fills.csv"):
            if fill.get("reason") not in reactive:
                continue
            fill_ts = parse_ts(fill.get("ts", ""))
            if fill_ts is None:
                continue
            target = fill_ts + timedelta(minutes=int(spec["delay_minutes"]))
            key = target.strftime("%Y-%m-%dT%H:%M")
            pending.append((fill, target))
            target_keys.add(key)

        opens: Dict[str, float] = {}
        for bar in iter_csv(spec["bars"]):
            bar_ts = parse_ts(bar.get("ts_event", ""))
            if bar_ts is None:
                continue
            key = bar_ts.strftime("%Y-%m-%dT%H:%M")
            if key in target_keys:
                opens[key] = floatish(bar.get("open", ""))

        deltas: List[float] = []
        missing = 0
        for fill, target in pending:
            key = target.strftime("%Y-%m-%dT%H:%M")
            next_open = opens.get(key)
            if next_open is None or not math.isfinite(next_open):
                missing += 1
                continue
            side = str(fill.get("side", "")).lower()
            adverse = float(spec["tick"]) + float(spec["half_spread"])
            corrected_price = next_open - adverse if side == "sell" else next_open + adverse
            direction = 1.0 if side == "sell" else -1.0
            deltas.append(
                direction
                * (corrected_price - floatish(fill.get("price", "")))
                * floatish(fill.get("quantity", ""))
                * float(spec["point_value"])
            )

        old_net = sum(floatish(row.get("net_usd", "")) for row in iter_csv(spec["state"] / "unit_trades.csv"))
        net_delta = sum(deltas)
        output.append(
            {
                "book_id": spec["book_id"],
                "reactive_same_bar_fills": len(pending),
                "matched_next_bars": len(deltas),
                "missing_next_bars": missing,
                "next_pass_minutes": spec["delay_minutes"],
                "old_native_net": old_net,
                "next_pass_net_delta": net_delta,
                "sensitivity_native_net": old_net + net_delta,
                "worse_fills": sum(delta < 0 for delta in deltas),
                "better_fills": sum(delta > 0 for delta in deltas),
                "scope": "net_only_posthoc; stress/order-state not recomputed",
            }
        )
    return output


def basket_rows(
    books: Mapping[str, Mapping[str, str]],
    sleeve_audits: Mapping[str, Mapping[str, object]],
) -> List[Dict[str, object]]:
    contributions = load_contributions()
    output: List[Dict[str, object]] = []
    for filename in SHORTLISTS:
        for source in iter_csv(SOURCE_HUB / filename):
            members = source["basket_id"].split("+")
            underliers = [UNDERLYING.get(books[m]["instrument"], books[m]["instrument"]) for m in members]
            duplicate_underlier = len(set(underliers)) != len(underliers)
            shares = [contributions.get((source["basket_id"], member), math.nan) for member in members]
            finite_shares = [share for share in shares if math.isfinite(share)]
            max_share = max(finite_shares) if finite_shares else math.nan
            all_structural = all(str(sleeve_audits[m]["structural_causality"]).startswith("PASS_") for m in members)
            min_campaigns = min(int(sleeve_audits[m]["campaigns"]) for m in members)
            priority, priority_note = PAPER_PRIORITIES.get(source["basket_id"], ("", ""))
            blockers = [
                "retrospective DD50 sizing uses future drawdown",
                "shared-account Engine/PaperBroker replay absent",
                "holdout is selection-conditioned",
            ]
            if source["shortlist"] in {"C", "D"}:
                blockers.append("published performance uses fractional arithmetic scaling, not an integer-contract replay")
                blockers.append("constant inception-margin proxy is not point-in-time maintenance/liquidation accounting")
            else:
                blockers.append("CFD/FX shared margin, financing, spread spikes, and netting are not jointly modeled")
            if duplicate_underlier:
                blockers.append("duplicate underlier creates strategy-netting/ownership conflict")
            if min_campaigns < 30:
                blockers.append("at least one sleeve has fewer than 30 campaigns")
            output.append(
                {
                    "shortlist": source["shortlist"],
                    "rank": source["rank"],
                    "basket_id": source["basket_id"],
                    "quoted_ns": source["quoted_ns"],
                    "quoted_cagr_pct": source["quoted_cagr_pct"],
                    "quoted_holdout_ns": source["quoted_holdout_ns"],
                    "members": "+".join(members),
                    "underliers": "+".join(underliers),
                    "duplicate_underlier": duplicate_underlier,
                    "min_campaigns": min_campaigns,
                    "max_profit_share": max_share,
                    "all_sleeves_structural_causality_pass": all_structural,
                    "prospective_sizing": False,
                    "integer_contract_performance": False if source["shortlist"] in {"C", "D"} else "NA",
                    "shared_account_replay": False,
                    "untouched_holdout": False,
                    "forward_result_equivalence": "NOT_ESTABLISHED",
                    "readiness": "RESEARCH_ONLY_CONTINUE_PAPER",
                    "paper_rebuild_priority": priority,
                    "priority_note": priority_note,
                    "blocking_reasons": "; ".join(blockers),
                }
            )
    return output


def source_manifest() -> List[Dict[str, object]]:
    paths = [SOURCE_HUB / "FROZEN_BOOK_MANIFEST.csv", SOURCE_HUB / "BENCHMARK_PORTFOLIOS.csv"]
    paths.extend(SOURCE_HUB / name for name in SHORTLISTS)
    paths.extend(
        (
            REPO / "live/state/certified_cfd_fx_metals_exhaustive_baskets/SLEEVE_CONTRIBUTIONS.csv",
            REPO / "live/state/certified_futures_exhaustive_baskets/SLEEVE_CONTRIBUTIONS.csv",
            REPO / "live/state/certified_cfd_fx_metals_exhaustive_baskets/JOINT_BROKER_VERIFICATION.csv",
            REPO / "live/state/certified_futures_exhaustive_baskets/JOINT_BROKER_VERIFICATION.csv",
            REPO / "mnq/mnq_5min_rth.csv",
            REPO / "fx/nas100_1m.csv",
        )
    )
    return [
        {
            "path": str(path.relative_to(REPO)),
            "sha256": sha256(path),
            "bytes": path.stat().st_size,
        }
        for path in paths
    ]


def markdown_summary(
    sleeves: Sequence[Mapping[str, object]],
    baskets: Sequence[Mapping[str, object]],
    clean_break_sensitivity: Sequence[Mapping[str, object]],
) -> str:
    timestamped_pass = sum(row["structural_causality"] == "PASS_TIMESTAMPED" for row in sleeves)
    order_only_pass = sum(row["structural_causality"] == "PASS_ORDER_TIMING_FEATURE_LOG_MISSING" for row in sleeves)
    reactive_fail = sum(row["structural_causality"] == "FAIL_REACTIVE_SAME_BAR_EXIT" for row in sleeves)
    scheduled_proof = sum(row["structural_causality"] == "NEEDS_PRESUBMIT_OR_NEXT_PASS" for row in sleeves)
    violations = sum(max(0, int(row["causality_violations"])) for row in sleeves)
    bad_entries = sum(int(row["entry_at_or_before_live_after"]) for row in sleeves)
    reactive_fills = sum(int(row["reactive_close_at_activation"]) for row in sleeves)
    scheduled_fills = sum(int(row["scheduled_close_at_activation"]) for row in sleeves)
    bad_features = sum(int(row["feature_order_bad"]) for row in sleeves)
    thin = [row["book_id"] for row in sleeves if row["sample_grade"] in {"THIN", "VERY_THIN"}]
    priority_lines = []
    for basket_id, (rank, note) in sorted(PAPER_PRIORITIES.items(), key=lambda item: item[1][0]):
        priority_lines.append(f"{rank}. `{basket_id}`: {note}")
    return f"""# Frozen shortlist realism and causality review

Review date: 2026-12-20. Run ledger: `brl_a13e156efe00`.

## Decision

**No published shortlist basket is validated for forward-result equivalence. Keep every row research-only and continue paper.**

The individual signal evidence is mixed but mostly repairable: {timestamped_pass}/{len(sleeves)} unique sleeves pass full timestamped checks, another {order_only_pass} pass order timing but did not emit feature snapshots, {scheduled_proof} need proof that scheduled closes were pre-submitted or moved to a later broker pass, and {reactive_fail} fail because a close-dependent decision receives the already-completed close price. Across all tapes there are {violations} recorded guard violations, {bad_entries} entries at or before activation, {bad_features} feature-order inversions, {reactive_fills} reactive same-bar exits, and {scheduled_fills} scheduled closes at activation.

The published economics cannot reasonably be assumed in a forward demo because all lists use retrospective DD50 sizing from future worst drawdown, all joint broker checks are unverified additive tapes, holdout is selection-conditioned, and futures results use fractional arithmetic scaling plus a constant inception-margin proxy rather than integer contracts in a shared account. CFD/FX lists likewise omit joint margin, financing, spread spikes, and cross-strategy netting.

## Highest-impact findings

1. **Critical, sizing lookahead:** DD50 determines each sleeve's scale from the completed evaluation period's worst drawdown. Signals remain causal, but published dollars, CAGR, margin, and rankings are not a forward sizing result.
2. **Critical, no joint execution:** Every basket is assembled from standalone tapes. Concurrent order reservation, OCO ownership, netting, margin calls, liquidation, and restart reconciliation were never replayed through one broker account.
3. **Critical, clean-break exit timing:** frozen MNQ and NAS100 clean-break detect failure/re-entry from a completed 5m close, then force 560 and 965 reactive exits respectively at that same close. A live order is routed afterward. The live daemon uses a different timestamp mode and receives a later broker fill, so the frozen clean-break economics require a next-pass correction. A narrow next-open sensitivity changes native net by **+$178.50 MNQ** and **+$51.10 NAS100**, so it does not show favorable net inflation; stress and order state still require a full replay.
4. **High, scheduled-close sequencing:** monthly OCO, MNQ prior-opposed, and USDJPY Asia tapes fill scheduled EOD/month-end orders exactly at activation. This is executable only if the order is pre-submitted; the stored callback sequence does not prove that. Canonical next-pass replay is safer.
5. **High, futures quantities:** List C/D performance is fractional arithmetic scaling. The minimum-capital test only proves at least one native integer copy fits a constant proxy; it does not reproduce reported P/L with integer contracts.
6. **High, selection:** The 40 rows were selected from thousands of pairs/triples, and the 2023 holdout was used in reporting after family/config selection. It is chronology, not untouched out-of-sample confirmation.
7. **High, apparent diversification:** many rows repeat the same US-equity-index risk or even the same underlier. Same-instrument CFD books cannot independently own exits in a netting account without separate accounts or a portfolio-aware router.
8. **High, sparse sleeves:** {', '.join(f'`{book}`' for book in thin)} have fewer than 100 campaigns; several daily-P75 leaders have only 10-26 campaigns and materially influence rank.
9. **Medium, broker fidelity:** most replays use bar OHLC plus synthetic spread/slippage. No tape proves tick order, queue position, live spread spikes, rejects, partial fills, or financing.
10. **Medium, identity parity:** the frozen USDJPY Asia sleeve is `S_3_1_3_flt`; the restart-stable practice behavior is the separately documented 0/0/7 long ladder. Similar-looking live behavior is not exact tape parity.

## Paper rebuild order

{os.linesep.join(priority_lines)}

These are rebuild priorities, not deployment recommendations. Each needs a frozen prospective size, integer quantities where applicable, one shared-account replay, and then a genuinely untouched forward demo period.

## Evidence

- `SLEEVE_AUDIT.csv`: source hashes, timestamp joins, feature ordering, sample depth, and automation caveats for all 28 unique sleeves.
- `BASKET_SCORECARD.csv`: all 40 frozen rows scored against forward execution requirements.
- `TOP_PAPER_REBUILD_CANDIDATES.csv`: the four least-bad candidates and their blockers.
- `CLEAN_BREAK_NEXT_PASS_SENSITIVITY.csv`: narrow net-only correction for the impossible same-close reactive exits.
- `SOURCE_MANIFEST.csv`: hashes of every shortlist and portfolio evidence input used here.

No strategy, daemon, account, sizing, or frozen ranking was changed.
"""


def html_email(summary: str, baskets: Sequence[Mapping[str, object]]) -> str:
    priorities = sorted((row for row in baskets if row["paper_rebuild_priority"] != ""), key=lambda row: int(row["paper_rebuild_priority"]))
    rows = "".join(
        "<tr>"
        f"<td>{html.escape(str(row['paper_rebuild_priority']))}</td>"
        f"<td><code>{html.escape(str(row['basket_id']))}</code></td>"
        f"<td>{html.escape(str(row['quoted_ns']))}</td>"
        f"<td>{html.escape(str(row['quoted_holdout_ns']))}</td>"
        f"<td>{html.escape(str(row['priority_note']))}</td>"
        "</tr>"
        for row in priorities
    )
    return f"""<!doctype html><html><body style="font-family:Arial,sans-serif;color:#17202a;line-height:1.45">
<h1>Frozen strategy basket realism and causality review</h1>
<p><strong>Decision:</strong> no published basket is validated for forward-result equivalence. Keep all rows research-only and continue paper.</p>
<p>Most underlying Engine tapes passed the structural timestamp checks, but the published basket economics use retrospective DD50 sizing, additive standalone tapes, selection-conditioned holdout, and incomplete shared-account margin/execution. Causal signals do not make the portfolio result executable.</p>
<h2>Highest-impact blockers</h2>
<ol>
<li>Future worst drawdown sets DD50 sleeve scales, so dollars, CAGR, margin, and rank are not prospective.</li>
<li>No basket has a shared-account Engine/PaperBroker replay for concurrent orders, netting, OCO ownership, margin, liquidation, or restart.</li>
<li>Frozen clean-break tapes use completed-close information and fill reactive exits at that same close; live routing gets a later price. A net-only next-open sensitivity is slightly positive, but stress still needs replay.</li>
<li>Futures performance uses fractional arithmetic scaling rather than integer-contract execution.</li>
<li>Holdout is selection-conditioned and many daily-P75 sleeves have only 10-26 campaigns.</li>
<li>Bar data and synthetic costs do not prove tick ordering, queue position, partial fills, spread spikes, or financing.</li>
</ol>
<h2>Best candidates to rebuild in paper</h2>
<table style="border-collapse:collapse;width:100%"><thead><tr><th style="text-align:left;border-bottom:1px solid #999">Priority</th><th style="text-align:left;border-bottom:1px solid #999">Basket</th><th style="text-align:left;border-bottom:1px solid #999">N/S</th><th style="text-align:left;border-bottom:1px solid #999">Reported holdout N/S</th><th style="text-align:left;border-bottom:1px solid #999">Why</th></tr></thead><tbody>{rows}</tbody></table>
<p>The attached scorecards contain all 40 basket rows and all 28 sleeve audits. No strategy, daemon, account, or frozen ranking was changed.</p>
<p>Hub: <code>live/state/frozen_portfolio_research_shortlists/codex_realism_causality_review_20261220/</code></p>
</body></html>"""


def main() -> int:
    OUTPUT_HUB.mkdir(parents=True, exist_ok=True)
    books = {row["book_id"]: row for row in read_csv(SOURCE_HUB / "FROZEN_BOOK_MANIFEST.csv") if row.get("shortlist_membership")}
    missing = sorted(set(books) - set(STATE_PATHS))
    if missing:
        raise RuntimeError(f"Missing state mappings: {missing}")

    sleeves = [audit_state(books[book_id]) for book_id in sorted(books)]
    sleeve_map = {row["book_id"]: row for row in sleeves}
    baskets = basket_rows(books, sleeve_map)
    priorities = sorted((row for row in baskets if row["paper_rebuild_priority"] != ""), key=lambda row: int(row["paper_rebuild_priority"]))
    clean_break_sensitivity = clean_break_next_pass_sensitivity()

    write_csv(OUTPUT_HUB / "SLEEVE_AUDIT.csv", sleeves, list(sleeves[0]))
    write_csv(OUTPUT_HUB / "BASKET_SCORECARD.csv", baskets, list(baskets[0]))
    write_csv(OUTPUT_HUB / "TOP_PAPER_REBUILD_CANDIDATES.csv", priorities, list(baskets[0]))
    write_csv(
        OUTPUT_HUB / "CLEAN_BREAK_NEXT_PASS_SENSITIVITY.csv",
        clean_break_sensitivity,
        list(clean_break_sensitivity[0]),
    )
    manifest = source_manifest()
    write_csv(OUTPUT_HUB / "SOURCE_MANIFEST.csv", manifest, list(manifest[0]))

    summary = markdown_summary(sleeves, baskets, clean_break_sensitivity)
    (OUTPUT_HUB / "SUMMARY.md").write_text(summary, encoding="utf-8")
    email_text = "\n".join(line for line in summary.splitlines() if not line.startswith("#"))
    (OUTPUT_HUB / "EMAIL.txt").write_text(email_text.strip() + "\n", encoding="utf-8")
    (OUTPUT_HUB / "EMAIL.html").write_text(html_email(summary, baskets), encoding="utf-8")

    run_manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "run_ledger_id": "brl_a13e156efe00",
        "review_type": "read_only_realism_causality",
        "source_hub": str(SOURCE_HUB.relative_to(REPO)),
        "output_hub": str(OUTPUT_HUB.relative_to(REPO)),
        "unique_sleeves": len(sleeves),
        "basket_rows": len(baskets),
        "strategy_replays_run": 0,
        "optimization_run": False,
        "production_changes": False,
        "structural_causality_pass": sum(str(row["structural_causality"]).startswith("PASS_") for row in sleeves),
        "reactive_same_bar_fail": sum(row["structural_causality"] == "FAIL_REACTIVE_SAME_BAR_EXIT" for row in sleeves),
        "scheduled_close_needs_proof": sum(row["structural_causality"] == "NEEDS_PRESUBMIT_OR_NEXT_PASS" for row in sleeves),
        "source_manifest_sha256": sha256(OUTPUT_HUB / "SOURCE_MANIFEST.csv"),
    }
    (OUTPUT_HUB / "run_manifest.json").write_text(json.dumps(run_manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (OUTPUT_HUB / "RUN_COMPLETE.json").write_text(
        json.dumps({"status": "complete", **run_manifest}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(run_manifest, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
