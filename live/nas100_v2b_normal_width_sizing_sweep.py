"""Causal sizing sweep for the NAS100 base V2B normal-width book.

The normal-width decision is frozen from the preregistered trailing-60 native
OR-width study. Seven distinct TP1/TP2/runner support classes receive fresh
Engine+PaperBroker replays; quantities are expanded only within a fixed class,
where they cannot change strategy state, and one expansion is replay-verified.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import math
import shutil
import traceback
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Sequence, Set, Tuple

import numpy as np
import pandas as pd

from .engine import Engine
from .models import Bar, StrategyInstance, as_row
from .notify_email import send_email
from .replay_audit import POINT_VALUES, Unit
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .spread_model import SpreadModel
from .store import FlatFileStore
from .v2b_strategy_replay import AuditBar, fast_intraday_audit, units_from_v2b_fills


REPO = Path(__file__).resolve().parents[1]
BAR_PATH = REPO / "fx/nas100_1m.csv"
WIDTH_PATH = REPO / "live/state/intraday_native_or_width_filter/nas_rth_widths.csv"
DEFAULT_OUTPUT = REPO / "live/state/nas100_v2b_normal_width_sizing_sweep"
DSR_LEDGER = REPO / "data/validation/dsr_trial_ledger.csv"
TRIAL_ID = "TRL-NAS100-BASE-V2B-NORMAL-WIDTH-SIZING-20261217"
NY = "America/New_York"
FEE_PER_UNIT = 1.50
TICK_SIZE = 0.1
SLIPPAGE_TICKS = 1.0

# Fixed before results are inspected. Tuple order is TP1 / TP2 / EOD runner.
SIZINGS: Sequence[Tuple[int, int, int]] = (
    (1, 0, 0), (2, 0, 0), (3, 0, 0), (5, 0, 0),
    (0, 1, 0), (0, 2, 0), (0, 3, 0), (0, 5, 0),
    (0, 0, 1), (0, 0, 2), (0, 0, 3), (0, 0, 5),
    (1, 1, 0), (1, 1, 1), (2, 1, 1), (1, 2, 1), (1, 1, 2),
    (2, 2, 1), (2, 1, 2), (1, 2, 2),
    (3, 1, 1), (1, 3, 1), (1, 1, 3),
    (3, 2, 1), (2, 3, 1), (1, 2, 3),
)

# Quantity changes are exactly linear only within one of these seven support
# classes. Presence/absence of TP1, TP2, and runner changes strategy state.
ANCHORS: Sequence[Tuple[int, int, int]] = (
    (1, 0, 0), (0, 1, 0), (0, 0, 1),
    (1, 1, 0), (1, 0, 1), (0, 1, 1), (1, 1, 1),
)
PARITY_SIZING = (2, 1, 1)


@dataclass(frozen=True)
class SweepResult:
    sizing: Tuple[int, int, int]
    strategy_id: str
    state_root: Path
    sessions: int
    campaigns: int
    units: int
    net_usd: float
    closed_dd_usd: float
    stress_dd_usd: float
    ns: float
    campaign_wr: float
    campaign_pf: float
    max_open_units: int
    pre_net_usd: float
    pre_stress_dd_usd: float
    pre_ns: float
    holdout_net_usd: float
    holdout_stress_dd_usd: float
    holdout_ns: float
    positive_years: int
    years: int

    @property
    def slug(self) -> str:
        return "S_%d_%d_%d" % self.sizing


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _write_csv(path: Path, rows: Iterable[Dict[str, object]]) -> None:
    rows = list(rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _preregister() -> None:
    existing: Set[str] = set()
    if DSR_LEDGER.exists():
        with DSR_LEDGER.open(encoding="utf-8", newline="") as handle:
            existing = {row.get("trial_id", "") for row in csv.DictReader(handle)}
    if TRIAL_ID in existing:
        return
    with DSR_LEDGER.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["trial_id", "ts", "family", "instrument", "hypothesis", "status"],
        )
        writer.writerow(
            {
                "trial_id": TRIAL_ID,
                "ts": datetime.now().astimezone().isoformat(),
                "family": "nas100_base_v2b_normal_width_sizing",
                "instrument": "NAS100",
                "hypothesis": (
                    "A fixed TP1/TP2/runner allocation improves stress-adjusted return and "
                    "remains positive in the final 30% chronological holdout"
                ),
                "status": "peek_pending",
            }
        )


def _mark_trial(status: str) -> None:
    with DSR_LEDGER.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    for row in rows:
        if row.get("trial_id") == TRIAL_ID:
            row["status"] = status
    with DSR_LEDGER.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _normal_sessions() -> Set[str]:
    widths = pd.read_csv(WIDTH_PATH, usecols=["session_date", "width_bucket"])
    return set(widths.loc[widths["width_bucket"].eq("normal"), "session_date"].astype(str))


def _load_bars(sessions: Set[str]) -> Tuple[List[AuditBar], List[Bar], List[str], List[Dict[str, object]]]:
    pieces: List[pd.DataFrame] = []
    usecols = ["ts_event", "open", "high", "low", "close", "volume"]
    for chunk in pd.read_csv(BAR_PATH, usecols=usecols, chunksize=100_000):
        utc = pd.to_datetime(chunk["ts_event"], utc=True, errors="coerce")
        local = utc.dt.tz_convert(NY)
        day = local.dt.strftime("%Y-%m-%d")
        clock = local.dt.strftime("%H:%M")
        keep = day.isin(sessions) & clock.between("09:30", "16:00")
        if not keep.any():
            continue
        part = chunk.loc[keep].copy()
        part["ts"] = local.loc[keep]
        part["session_date"] = day.loc[keep]
        part["clock"] = clock.loc[keep]
        pieces.append(part)
    if not pieces:
        raise RuntimeError("no bars matched the frozen normal-width session mask")
    frame = pd.concat(pieces, ignore_index=True).sort_values("ts")
    for col in ("open", "high", "low", "close", "volume"):
        frame[col] = pd.to_numeric(frame[col], errors="coerce")
    frame = frame.dropna(subset=["ts", "open", "high", "low", "close"])

    coverage: List[Dict[str, object]] = []
    eligible: List[str] = []
    for day, group in frame.groupby("session_date", sort=True):
        clocks = set(group["clock"].astype(str))
        or_count = int(group["clock"].between("09:30", "09:44").sum())
        complete = or_count == 15 and "09:30" in clocks and "15:59" in clocks and "16:00" in clocks
        coverage.append(
            {
                "session_date": day,
                "bars": len(group),
                "or_bars": or_count,
                "first_bar": min(clocks),
                "last_bar": max(clocks),
                "eligible": bool(complete),
                "exclusion_reason": "" if complete else "missing_OR_or_post_1559_broker_pass",
            }
        )
        if complete:
            eligible.append(str(day))
    eligible_set = set(eligible)
    frame = frame[frame["session_date"].isin(eligible_set)].copy()

    audit_bars: List[AuditBar] = []
    engine_bars: List[Bar] = []
    for row in frame.itertuples(index=False):
        ts = pd.Timestamp(row.ts).isoformat()
        audit_bars.append(AuditBar(ts, float(row.open), float(row.high), float(row.low), float(row.close)))
        engine_bars.append(
            Bar(
                instrument="NAS100",
                timeframe="1m",
                ts=ts,
                open=float(row.open),
                high=float(row.high),
                low=float(row.low),
                close=float(row.close),
                volume=float(row.volume or 0.0),
                complete=True,
                source=str(BAR_PATH),
            )
        )
    return audit_bars, engine_bars, eligible, coverage


def _subset(units: Sequence[Unit], bars: Sequence[AuditBar], days: Set[str]) -> Tuple[List[Unit], List[AuditBar]]:
    selected_units = [unit for unit in units if str(unit.entry_ts)[:10] in days]
    selected_bars = [bar for bar in bars if str(bar.ts)[:10] in days]
    return selected_units, selected_bars


def _path_metrics(units: Sequence[Unit], bars: Sequence[AuditBar]) -> Dict[str, float]:
    point_value = POINT_VALUES["NAS100"]
    units = sorted(units, key=lambda unit: (unit.entry_ts, unit.exit_ts, unit.unit_id))
    entries = sorted(units, key=lambda unit: unit.entry_ts)
    exits = sorted(units, key=lambda unit: unit.exit_ts)
    entry_i = 0
    exit_i = 0
    active: List[Unit] = []
    realized = 0.0
    peak = 0.0
    close_dd = 0.0
    stress_dd = 0.0
    max_open = 0
    for bar in bars:
        while exit_i < len(exits) and exits[exit_i].exit_ts < bar.ts:
            realized += exits[exit_i].points * point_value - FEE_PER_UNIT
            exit_i += 1
        while entry_i < len(entries) and entries[entry_i].entry_ts <= bar.ts:
            active.append(entries[entry_i])
            entry_i += 1
        active = [unit for unit in active if unit.exit_ts >= bar.ts]
        close_equity = realized + sum(
            (bar.close - unit.entry_price) * unit.sign * point_value for unit in active
        )
        stress_equity = realized + sum(
            ((bar.low - unit.entry_price) if unit.sign > 0 else (unit.entry_price - bar.high))
            * point_value
            for unit in active
        )
        close_dd = min(close_dd, close_equity - peak)
        stress_dd = min(stress_dd, stress_equity - peak)
        peak = max(peak, close_equity)
        max_open = max(max_open, len(active))
    nets = [unit.points * point_value - FEE_PER_UNIT for unit in units]
    net = float(sum(nets))
    return {
        "net_usd": net,
        "closed_dd_usd": close_dd,
        "stress_dd_usd": stress_dd,
        "ns": net / abs(stress_dd) if stress_dd else 0.0,
        "max_open_units": max_open,
    }


def _campaign_metrics(units: Sequence[Unit]) -> Tuple[int, float, float]:
    campaign: Dict[str, float] = {}
    for unit in units:
        campaign[unit.trade_id] = campaign.get(unit.trade_id, 0.0) + unit.points - FEE_PER_UNIT
    values = np.asarray(list(campaign.values()), dtype=float)
    if not len(values):
        return 0, 0.0, 0.0
    gains = float(values[values > 0].sum())
    losses = abs(float(values[values < 0].sum()))
    return len(values), float((values > 0).mean()), gains / losses if losses else math.inf


def _score_units(
    output: Path,
    sizing: Tuple[int, int, int],
    strategy_id: str,
    state_root: Path,
    units: Sequence[Unit],
    audit_bars: Sequence[AuditBar],
    eligible: Sequence[str],
    cutoff: str,
) -> Tuple[SweepResult, List[Dict[str, object]]]:
    slug = "S_%d_%d_%d" % sizing
    full = fast_intraday_audit(
        strategy_id=strategy_id,
        state_root=state_root,
        bars=list(audit_bars),
        units=list(units),
        instrument="NAS100",
        fee_per_unit=FEE_PER_UNIT,
    )
    pre_days = {day for day in eligible if day <= cutoff}
    holdout_days = set(eligible) - pre_days
    pre_units, pre_bars = _subset(units, audit_bars, pre_days)
    holdout_units, holdout_bars = _subset(units, audit_bars, holdout_days)
    pre = _path_metrics(pre_units, pre_bars)
    holdout = _path_metrics(holdout_units, holdout_bars)
    campaigns, campaign_wr, campaign_pf = _campaign_metrics(units)

    yearly_rows: List[Dict[str, object]] = []
    for year in sorted({day[:4] for day in eligible}):
        year_days = {day for day in eligible if day.startswith(year)}
        year_units, year_bars = _subset(units, audit_bars, year_days)
        score = _path_metrics(year_units, year_bars)
        yearly_rows.append(
            {
                "sizing": slug,
                "year": year,
                "sessions": len(year_days),
                "campaigns": len({unit.trade_id for unit in year_units}),
                "units": len(year_units),
                **score,
            }
        )
    positive_years = sum(float(row["net_usd"]) > 0 for row in yearly_rows)
    stress = float(full["intrabar_stress_dd_usd"])
    result = SweepResult(
        sizing=sizing,
        strategy_id=strategy_id,
        state_root=state_root,
        sessions=len(eligible),
        campaigns=campaigns,
        units=len(units),
        net_usd=float(full["net_usd"]),
        closed_dd_usd=float(full["closed_dd_usd"]),
        stress_dd_usd=stress,
        ns=float(full["net_usd"]) / abs(stress) if stress else 0.0,
        campaign_wr=campaign_wr,
        campaign_pf=campaign_pf,
        max_open_units=int(full["max_open_units"]),
        pre_net_usd=float(pre["net_usd"]),
        pre_stress_dd_usd=float(pre["stress_dd_usd"]),
        pre_ns=float(pre["ns"]),
        holdout_net_usd=float(holdout["net_usd"]),
        holdout_stress_dd_usd=float(holdout["stress_dd_usd"]),
        holdout_ns=float(holdout["ns"]),
        positive_years=positive_years,
        years=len(yearly_rows),
    )
    return result, yearly_rows


def _replay(
    output: Path,
    sizing: Tuple[int, int, int],
    engine_bars: Sequence[Bar],
    audit_bars: Sequence[AuditBar],
    eligible: Sequence[str],
    cutoff: str,
) -> Tuple[SweepResult, List[Dict[str, object]], List[Unit]]:
    tp1, tp2, runner = sizing
    slug = "S_%d_%d_%d" % sizing
    strategy_id = "nas100_base_v2b_normal_width_%s" % slug
    state_root = output / "states" / strategy_id
    if state_root.exists():
        shutil.rmtree(str(state_root))
    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    entry_qty = tp1 + tp2 + runner
    config = {
        "mode": "oco_then_reverse",
        "entry_qty": entry_qty,
        "tp1_qty": tp1,
        "tp2_qty": tp2,
        "tick_size": TICK_SIZE,
        "rth_start": "09:30",
        "or_end": "09:45",
        "or_bars": 15,
        "eod_cutoff": "15:59",
        "eod_order_type": "market",
        "use_regime_filter": False,
        "use_or_width_normal_filter": False,
        "record_levels": False,
        "frozen_session_mask_source": str(WIDTH_PATH.relative_to(REPO)),
    }
    instance = StrategyInstance(
        strategy_id=strategy_id,
        strategy_type="v2b_scaleout",
        version="v1",
        instrument="NAS100",
        broker_instrument="NAS100",
        account_mode="paper",
        enabled=True,
        timeframes="1m",
        max_contracts=entry_qty,
        max_open_orders=24,
        config_json=json.dumps(config, sort_keys=True),
    )
    store.write_table("strategy_instances", [as_row(instance)])
    spread = SpreadModel(tick_size=TICK_SIZE)
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        slippage_ticks=SLIPPAGE_TICKS,
        tick_size={"NAS100": TICK_SIZE},
        spread_model=spread,
        directional_adverse_path=True,
    )
    for bar in engine_bars:
        engine.process_bar(bar)
    store.flush_tables()
    units = units_from_v2b_fills(state_root / "fills.csv", strategy_id)
    result, yearly_rows = _score_units(
        output, sizing, strategy_id, state_root, units, audit_bars, eligible, cutoff
    )
    return result, yearly_rows, units


def _anchor_for(sizing: Tuple[int, int, int]) -> Tuple[int, int, int]:
    anchor = tuple(1 if value > 0 else 0 for value in sizing)
    if anchor not in ANCHORS:
        raise ValueError("unsupported zero sizing %r" % (sizing,))
    return anchor  # type: ignore[return-value]


def _expand_anchor_units(
    units: Sequence[Unit],
    anchor: Tuple[int, int, int],
    sizing: Tuple[int, int, int],
    candidate: str,
) -> List[Unit]:
    """Expand an anchor tape within the same state-machine support class."""
    slots = [index for index, value in enumerate(anchor) if value]
    by_trade: Dict[str, List[Unit]] = {}
    for unit in units:
        by_trade.setdefault(unit.trade_id, []).append(unit)
    expanded: List[Unit] = []
    sequence = 0
    for trade_id, trade_units in sorted(by_trade.items(), key=lambda item: min(u.entry_ts for u in item[1])):
        ordered = sorted(trade_units, key=lambda unit: int(unit.unit_id))
        if len(ordered) != len(slots):
            raise RuntimeError(
                "anchor %r trade %s has %d units, expected %d"
                % (anchor, trade_id, len(ordered), len(slots))
            )
        for slot, unit in zip(slots, ordered):
            for _ in range(int(sizing[slot])):
                sequence += 1
                expanded.append(
                    Unit(
                        candidate=candidate,
                        trade_id=trade_id,
                        unit_id=str(sequence),
                        direction=unit.direction,
                        entry_ts=unit.entry_ts,
                        entry_price=unit.entry_price,
                        exit_ts=unit.exit_ts,
                        exit_price=unit.exit_price,
                        exit_reason=unit.exit_reason,
                        entry_reason=unit.entry_reason,
                        hard_stop_price=unit.hard_stop_price,
                        be_after_ts=unit.be_after_ts,
                    )
                )
    return expanded


def _derive_from_anchor(
    output: Path,
    sizing: Tuple[int, int, int],
    anchor: Tuple[int, int, int],
    anchor_units: Sequence[Unit],
    audit_bars: Sequence[AuditBar],
    eligible: Sequence[str],
    cutoff: str,
) -> Tuple[SweepResult, List[Dict[str, object]]]:
    slug = "S_%d_%d_%d" % sizing
    strategy_id = "nas100_base_v2b_normal_width_%s" % slug
    state_root = output / "derived" / strategy_id
    if state_root.exists():
        shutil.rmtree(str(state_root))
    state_root.mkdir(parents=True, exist_ok=True)
    units = _expand_anchor_units(anchor_units, anchor, sizing, strategy_id)
    metadata = {
        "method": "exact_unit_multiplicity_expansion",
        "anchor": "S_%d_%d_%d" % anchor,
        "sizing": slug,
        "reason": "quantities do not alter state transitions within a fixed nonzero bucket support",
    }
    (state_root / "DERIVATION.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    return _score_units(output, sizing, strategy_id, state_root, units, audit_bars, eligible, cutoff)


def _summary_rows(results: Sequence[SweepResult]) -> List[Dict[str, object]]:
    baseline = next(result for result in results if result.sizing == (1, 1, 1))
    rows: List[Dict[str, object]] = []
    for result in results:
        risk_scale = abs(baseline.stress_dd_usd) / abs(result.stress_dd_usd) if result.stress_dd_usd else 0.0
        positive_year_share = result.positive_years / float(result.years) if result.years else 0.0
        balance_score = (
            0.50 * result.ns
            + 0.30 * max(-2.0, min(8.0, result.holdout_ns))
            + 0.20 * positive_year_share
        )
        rows.append(
            {
                "sizing": result.slug,
                "tp1_qty": result.sizing[0],
                "tp2_qty": result.sizing[1],
                "runner_qty": result.sizing[2],
                "entry_qty": sum(result.sizing),
                "sessions": result.sessions,
                "campaigns": result.campaigns,
                "units": result.units,
                "net_usd": round(result.net_usd, 2),
                "closed_dd_usd": round(result.closed_dd_usd, 2),
                "stress_dd_usd": round(result.stress_dd_usd, 2),
                "ns": round(result.ns, 4),
                "campaign_win_rate": round(result.campaign_wr, 4),
                "campaign_pf": round(result.campaign_pf, 4),
                "max_open_units": result.max_open_units,
                "pre_net_usd": round(result.pre_net_usd, 2),
                "pre_stress_dd_usd": round(result.pre_stress_dd_usd, 2),
                "pre_ns": round(result.pre_ns, 4),
                "holdout_net_usd": round(result.holdout_net_usd, 2),
                "holdout_stress_dd_usd": round(result.holdout_stress_dd_usd, 2),
                "holdout_ns": round(result.holdout_ns, 4),
                "positive_years": result.positive_years,
                "years": result.years,
                "risk_scale_to_S_1_1_1": round(risk_scale, 4),
                "risk_normalized_net_usd": round(result.net_usd * risk_scale, 2),
                "balance_score": round(balance_score, 4),
            }
        )
    return sorted(rows, key=lambda row: (float(row["balance_score"]), float(row["holdout_ns"])), reverse=True)


def _reports(
    output: Path,
    rows: Sequence[Dict[str, object]],
    cutoff: str,
    coverage: Sequence[Dict[str, object]],
    elapsed_note: str,
) -> Tuple[str, str]:
    top = rows[0]
    baseline = next(row for row in rows if row["sizing"] == "S_1_1_1")
    pure = [row for row in rows if sum(int(row[key]) > 0 for key in ("tp1_qty", "tp2_qty", "runner_qty")) == 1]
    pure.sort(key=lambda row: float(row["balance_score"]), reverse=True)
    risk_cap = abs(float(baseline["stress_dd_usd"])) * 1.05
    same_risk = [row for row in pure if abs(float(row["stress_dd_usd"])) <= risk_cap]
    same_risk.sort(key=lambda row: float(row["net_usd"]), reverse=True)
    runner_same_risk = next(row for row in same_risk if int(row["runner_qty"]) > 0)
    tp2_same_risk = next(row for row in same_risk if int(row["tp2_qty"]) > 0)
    eligible = sum(bool(row["eligible"]) for row in coverage)
    excluded = len(coverage) - eligible
    lines = [
        "# NAS100 Base V2B Normal-Width Sizing Sweep",
        "",
        "Fresh Engine+PaperBroker anchors on the frozen causal normal-width session mask. "
        "Sizing is `TP1 / TP2 / EOD runner`; seven presence/absence classes are replayed because bucket presence changes state, while quantities within a class are exactly expanded and parity-checked.",
        "",
        "## Decision",
        "",
        "- Balanced research leader: **%s** (net `$%s`, stress `$%s`, N/S `%.2f`, holdout N/S `%.2f`)."
        % (top["sizing"], f'{float(top["net_usd"]):,.2f}', f'{float(top["stress_dd_usd"]):,.2f}', float(top["ns"]), float(top["holdout_ns"])),
        "- Live-candidate baseline `S_1_1_1`: net `$%s`, stress `$%s`, N/S `%.2f`, holdout N/S `%.2f`."
        % (f'{float(baseline["net_usd"]):,.2f}', f'{float(baseline["stress_dd_usd"]):,.2f}', float(baseline["ns"]), float(baseline["holdout_ns"])),
        "- Best pure bucket: **%s** (N/S `%.2f`, holdout N/S `%.2f`)."
        % (pure[0]["sizing"], float(pure[0]["ns"]), float(pure[0]["holdout_ns"])),
        "- At approximately the baseline stress budget, **%s** returns `$%s` on `$%s` stress; **%s** returns `$%s` on `$%s`."
        % (
            runner_same_risk["sizing"], f'{float(runner_same_risk["net_usd"]):,.2f}', f'{float(runner_same_risk["stress_dd_usd"]):,.2f}',
            tp2_same_risk["sizing"], f'{float(tp2_same_risk["net_usd"]):,.2f}', f'{float(tp2_same_risk["stress_dd_usd"]):,.2f}',
        ),
        "- Pure-book quantity rows are exact leverage copies: size changes dollars and stress, not N/S. Choose quantity from the paper account risk budget, not rank position.",
        "- This is sizing selection on an already selected width regime, not fresh out-of-sample evidence. Keep any winner in paper/demo until forward evidence accumulates.",
        "",
        "## Replay Contract",
        "",
        "- Frozen middle-third trailing-60 OR-width mask; the just-completed OR was available at 09:44 ET.",
        "- Complete sessions only: `%d` eligible, `%d` excluded; no missing-tail or early-close extension." % (eligible, excluded),
        "- Chronological 70/30 cutoff: `%s`." % cutoff,
        "- One-tick adverse slippage, synthetic half-spread, conservative stop-first ambiguity, `$%.2f` round-turn fee per unit." % FEE_PER_UNIT,
        "- Causal EOD market order created after 15:59 and eligible on the 16:00 broker pass.",
        "- Seven state-distinct Engine anchors plus an independent `S_2_1_1` parity replay; derived quantity paths must match net and stress within one cent.",
        "- `%s`" % elapsed_note,
        "",
        "## Ranking",
        "",
        "| Rank | Sizing | Qty | Net | Stress DD | N/S | Holdout net | Holdout N/S | Positive years | Risk-normalized net |",
        "|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for rank, row in enumerate(rows, start=1):
        lines.append(
            "| %d | %s | %d | $%s | $%s | %.2f | $%s | %.2f | %d/%d | $%s |"
            % (
                rank, row["sizing"], row["entry_qty"], f'{float(row["net_usd"]):,.0f}',
                f'{float(row["stress_dd_usd"]):,.0f}', float(row["ns"]),
                f'{float(row["holdout_net_usd"]):,.0f}', float(row["holdout_ns"]),
                row["positive_years"], row["years"], f'{float(row["risk_normalized_net_usd"]):,.0f}',
            )
        )
    lines.extend(
        [
            "",
            "## Interpretation",
            "",
            "`balance_score` is an explicit research ranking: 50% full N/S, 30% capped holdout N/S, and 20% positive-year share. "
            "Raw dollars are not the ranking target because larger tuples mechanically increase both profit and risk. "
            "Risk-normalized net scales every row to the `S_1_1_1` stress budget.",
            "",
            "Artifacts: `summary.csv`, `yearly.csv`, `session_coverage.csv`, `RUN_MANIFEST.json`, and `states/`.",
        ]
    )
    markdown = "\n".join(lines) + "\n"
    table_rows = "".join(
        "<tr><td>%d</td><td><b>%s</b></td><td>%d</td><td>$%s</td><td>$%s</td><td>%.2f</td><td>$%s</td><td>%.2f</td><td>%d/%d</td></tr>"
        % (
            rank, html.escape(str(row["sizing"])), row["entry_qty"], f'{float(row["net_usd"]):,.0f}',
            f'{float(row["stress_dd_usd"]):,.0f}', float(row["ns"]),
            f'{float(row["holdout_net_usd"]):,.0f}', float(row["holdout_ns"]), row["positive_years"], row["years"],
        )
        for rank, row in enumerate(rows, start=1)
    )
    html_body = """<!doctype html><html><body style="font-family:Georgia,serif;color:#17252a;background:#f4f0e6;padding:24px">
<div style="max-width:1050px;margin:auto;background:#fff;padding:28px;border-top:7px solid #135d66">
<h1>NAS100 normal-width V2B sizing sweep</h1>
<p><b>Balanced research leader: %s</b><br>Net $%s | stress $%s | N/S %.2f | holdout N/S %.2f</p>
<p>Baseline S_1_1_1: net $%s | stress $%s | N/S %.2f | holdout N/S %.2f.</p>
<p>Seven fresh state-distinct broker-engine anchors plus an independent parity replay, %d complete sessions, cutoff %s. The winner is a paper research lead, not fresh OOS promotion.</p>
<table style="border-collapse:collapse;width:100%%"><thead><tr style="background:#135d66;color:white"><th>Rank</th><th>Sizing</th><th>Qty</th><th>Net</th><th>Stress</th><th>N/S</th><th>Holdout net</th><th>Holdout N/S</th><th>+ years</th></tr></thead><tbody>%s</tbody></table>
<p style="color:#52616b">Sizing is TP1 / TP2 / EOD runner. Risk-normalized details and complete methodology are attached in summary.csv and SUMMARY.md.</p>
</div></body></html>""" % (
        top["sizing"], f'{float(top["net_usd"]):,.2f}', f'{float(top["stress_dd_usd"]):,.2f}', float(top["ns"]), float(top["holdout_ns"]),
        f'{float(baseline["net_usd"]):,.2f}', f'{float(baseline["stress_dd_usd"]):,.2f}', float(baseline["ns"]), float(baseline["holdout_ns"]),
        eligible, cutoff, table_rows,
    )
    return markdown, html_body


def run(output: Path, email: bool = False) -> List[Dict[str, object]]:
    output.mkdir(parents=True, exist_ok=True)
    _preregister()
    run_id = begin_run(
        run_class="sweep",
        variant_slug="nas100_base_v2b_normal_width_sizing_sweep",
        instrument="NAS100",
        hub_path=output,
        engine="Engine+PaperBroker",
        dsr_trial_id=TRIAL_ID,
        meta={"sizings": ["S_%d_%d_%d" % sizing for sizing in SIZINGS]},
    )
    started = datetime.now().astimezone()
    try:
        normal = _normal_sessions()
        audit_bars, engine_bars, eligible, coverage = _load_bars(normal)
        if not eligible:
            raise RuntimeError("no complete sessions passed replay acceptance")
        cutoff = eligible[max(0, int(len(eligible) * 0.70) - 1)]
        _write_csv(output / "session_coverage.csv", coverage)
        anchor_results: Dict[Tuple[int, int, int], SweepResult] = {}
        anchor_units: Dict[Tuple[int, int, int], List[Unit]] = {}
        anchor_yearly: Dict[Tuple[int, int, int], List[Dict[str, object]]] = {}
        for index, sizing in enumerate(ANCHORS, start=1):
            print("[anchor %d/%d] replay S_%d_%d_%d" % ((index, len(ANCHORS)) + sizing), flush=True)
            result, year_rows, units = _replay(output, sizing, engine_bars, audit_bars, eligible, cutoff)
            anchor_results[sizing] = result
            anchor_units[sizing] = units
            anchor_yearly[sizing] = year_rows

        results: List[SweepResult] = []
        yearly: List[Dict[str, object]] = []
        for sizing in SIZINGS:
            anchor = _anchor_for(sizing)
            if sizing == anchor:
                result = anchor_results[anchor]
                year_rows = anchor_yearly[anchor]
            else:
                result, year_rows = _derive_from_anchor(
                    output, sizing, anchor, anchor_units[anchor], audit_bars, eligible, cutoff
                )
            results.append(result)
            yearly.extend(year_rows)

        print("[parity] independent replay S_%d_%d_%d" % PARITY_SIZING, flush=True)
        parity_result, _parity_yearly, _parity_units = _replay(
            output / "parity", PARITY_SIZING, engine_bars, audit_bars, eligible, cutoff
        )
        derived_parity = next(result for result in results if result.sizing == PARITY_SIZING)
        parity = {
            "sizing": "S_%d_%d_%d" % PARITY_SIZING,
            "derived_net_usd": derived_parity.net_usd,
            "engine_net_usd": parity_result.net_usd,
            "net_delta_usd": derived_parity.net_usd - parity_result.net_usd,
            "derived_stress_dd_usd": derived_parity.stress_dd_usd,
            "engine_stress_dd_usd": parity_result.stress_dd_usd,
            "stress_delta_usd": derived_parity.stress_dd_usd - parity_result.stress_dd_usd,
            "derived_campaigns": derived_parity.campaigns,
            "engine_campaigns": parity_result.campaigns,
            "passed": (
                abs(derived_parity.net_usd - parity_result.net_usd) < 0.01
                and abs(derived_parity.stress_dd_usd - parity_result.stress_dd_usd) < 0.01
                and derived_parity.campaigns == parity_result.campaigns
            ),
        }
        (output / "PARITY_CHECK.json").write_text(json.dumps(parity, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        if not parity["passed"]:
            raise RuntimeError("anchor multiplicity parity failed: %r" % parity)

        result_by_sizing = {result.sizing: result for result in results}
        result_by_sizing[PARITY_SIZING] = parity_result
        results = [result_by_sizing[sizing] for sizing in SIZINGS]
        yearly = [row for row in yearly if row["sizing"] != "S_%d_%d_%d" % PARITY_SIZING]
        yearly.extend(_parity_yearly)
        for result in results:
            anchor = _anchor_for(result.sizing)
            actual_engine = result.sizing in ANCHORS or result.sizing == PARITY_SIZING
            log_run(
                run_class="broker_like" if actual_engine else "sweep",
                variant_slug="nas100_base_v2b_normal_width_%s" % result.slug,
                instrument="NAS100",
                hub_path=result.state_root,
                engine="Engine+PaperBroker" if actual_engine else "exact_anchor_multiplicity",
                parent_run_id=run_id,
                dsr_trial_id=TRIAL_ID,
                net_usd=result.net_usd,
                stress_dd_usd=result.stress_dd_usd,
                close_mtm_dd_usd=result.closed_dd_usd,
                ns=result.ns,
                trades=result.campaigns,
                units=result.units,
                replay_start=eligible[0],
                replay_end=eligible[-1],
                notes=(
                    "Fresh causal frozen normal-width Engine replay"
                    if actual_engine
                    else "Exact quantity expansion from state-distinct anchor S_%d_%d_%d" % anchor
                ),
                meta={
                    "sizing": result.slug,
                    "holdout_ns": result.holdout_ns,
                    "cutoff": cutoff,
                    "anchor": "S_%d_%d_%d" % anchor,
                    "engine_replayed": actual_engine,
                },
            )
        rows = _summary_rows(results)
        _write_csv(output / "summary.csv", rows)
        _write_csv(output / "yearly.csv", yearly)
        duration = datetime.now().astimezone() - started
        note = "Runtime %s; source history %s through %s." % (str(duration).split(".")[0], eligible[0], eligible[-1])
        markdown, html_body = _reports(output, rows, cutoff, coverage, note)
        (output / "SUMMARY.md").write_text(markdown, encoding="utf-8")
        (output / "EMAIL.txt").write_text(markdown, encoding="utf-8")
        (output / "EMAIL.html").write_text(html_body, encoding="utf-8")
        manifest = {
            "status": "COMPLETE",
            "completed_at": datetime.now().astimezone().isoformat(),
            "trial_id": TRIAL_ID,
            "bar_path": str(BAR_PATH.relative_to(REPO)),
            "bar_sha256": _sha256(BAR_PATH),
            "width_path": str(WIDTH_PATH.relative_to(REPO)),
            "width_sha256": _sha256(WIDTH_PATH),
            "normal_mask_sessions": len(normal),
            "eligible_sessions": len(eligible),
            "cutoff": cutoff,
            "sizings": ["S_%d_%d_%d" % sizing for sizing in SIZINGS],
            "engine_anchors": ["S_%d_%d_%d" % sizing for sizing in ANCHORS],
            "independent_parity_sizing": "S_%d_%d_%d" % PARITY_SIZING,
            "parity_check": parity,
            "friction": {"slippage_ticks": SLIPPAGE_TICKS, "tick_size": TICK_SIZE, "fee_per_unit": FEE_PER_UNIT},
        }
        (output / "RUN_MANIFEST.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        (output / "RUN_COMPLETE.json").write_text(json.dumps({"status": "COMPLETE", "run_id": run_id}, indent=2) + "\n", encoding="utf-8")
        best = rows[0]
        complete_run(
            run_id,
            net_usd=best["net_usd"],
            stress_dd_usd=best["stress_dd_usd"],
            close_mtm_dd_usd=best["closed_dd_usd"],
            ns=best["ns"],
            trades=best["campaigns"],
            units=best["units"],
            replay_start=eligible[0],
            replay_end=eligible[-1],
            meta={"winner": best["sizing"], "cutoff": cutoff, "candidate_count": len(rows)},
            notes="Sizing-sweep row records the balanced research leader; see summary.csv for all cells.",
        )
        _mark_trial("peek_pass" if float(best["holdout_net_usd"]) > 0 and float(best["holdout_ns"]) > 0 else "peek_fail")
        if email:
            send_email(
                subject="potions: NAS100 normal-width V2B sizing sweep complete",
                body=markdown,
                html=html_body,
                to="tshepok13@gmail.com",
                attachments=[output / "summary.csv", output / "yearly.csv", output / "SUMMARY.md"],
            )
        return rows
    except Exception as exc:
        fail_run(run_id, notes="%s\n%s" % (exc, traceback.format_exc()))
        (output / "RUN_FAILED.txt").write_text(traceback.format_exc(), encoding="utf-8")
        if email:
            send_email(
                subject="potions: NAS100 normal-width V2B sizing sweep FAILED",
                body="The sweep failed. Hub: %s\n\n%s" % (output, traceback.format_exc()),
                to="tshepok13@gmail.com",
            )
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args()
    run(args.output_root.resolve(), email=args.email)


if __name__ == "__main__":
    main()
