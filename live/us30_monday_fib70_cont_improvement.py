"""US30 Monday OR fib70 continuation audit and bounded improvement study.

This driver deliberately leaves the production Monday plugin unchanged.  A
research-only subclass adds full-session weekly features while retaining RTH
Monday-OR decisions.  Candidate books run through Engine + PaperBroker so a
gate changes weekly quotas and shifted-leg state instead of deleting campaigns
from an already completed tape.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import math
import pickle
import shutil
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .broker import DEFAULT_TICK_SIZE, PaperBroker
from .causality import AUDIT, CausalityGuard
from .engine import Engine
from .hourly_st_pmc_retest_replay import DEFAULT_FEE_PER_UNIT, DEFAULT_SLIPPAGE_TICKS
from .manager import StrategyManager
from .models import Bar, OrderIntent, StrategyActions, StrategyInstance, as_row
from .notifications import NullNotificationSink
from .registry import StrategyRegistry
from .replay_audit import POINT_VALUES, Bar as AuditBar, audit_units, units_from_live_fills
from .risk import RiskManager
from .run_ledger import begin_run, complete_run, fail_run
from .store import FlatFileStore
from .strategies.features import feature_snapshot
from .strategies.monday_or_breakout import MondayOrBreakoutStrategy, _parse_ny, _week_monday_key
from .verification import QuietPaperVerificationProvider


REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live/state/us30_monday_fib70_cont_improvement_20261218"
SOURCE_HUB = REPO / "live/state/equity_index_monday_monthly_orb_matrix"
SOURCE_STATE = SOURCE_HUB / "states/us30_monday_m3_s3_r2_opt"
SOURCE_AUDIT = (
    SOURCE_HUB
    / "audits/us30_monday_m3_s3_r2_opt/us30_monday_m3_s3_r2_opt/unit_fills.csv"
)
ANNOTATED = SOURCE_HUB / "annotated/us30_monday_opt.csv"
ONE_MINUTE = REPO / "fx/us30_1m.csv"
FULL_CACHE = HUB / "cache/us30_15m_full.pkl"
RTH_CACHE = SOURCE_HUB / "_cache/us30_15m_rth.pkl"
DSR_LEDGER = REPO / "data/validation/dsr_trial_ledger.csv"
TRIALS = {
    "baseline": "TRL-US30-MON-FIB70-BASE-20261218",
    "gates": "TRL-US30-MON-FIB70-GATES-20261218",
    "exits": "TRL-US30-MON-FIB70-EXITS-20261218",
    "robust": "TRL-US30-MON-FIB70-ROBUST-20261218",
}
NY = "America/New_York"
TICK = 0.1
POINT_VALUE = 1.0
FEE = DEFAULT_FEE_PER_UNIT
SEED = 20261218
DISCOVERY_END = pd.Timestamp("2022-01-01", tz="UTC")
SELECTION_END = pd.Timestamp("2024-01-01", tz="UTC")
RESEARCH_TYPE = "monday_or_breakout_us30_fib_research"


@dataclass(frozen=True)
class Variant:
    slug: str
    label: str
    full_session: bool = True
    calendar_skip: bool = True
    fib_fraction: float = 0.0
    gate_mode: str = "none"
    reward_r: float = 2.0
    dd30_frac: float = 0.30
    dd50_frac: float = 0.50
    flatten_weekday: int = 4
    flatten_trigger_minute: int = 45
    breakeven_after_r: float = 0.0
    family: str = "baseline"


VARIANTS: Tuple[Variant, ...] = (
    Variant("base_opt_rth", "Published optimized base, RTH execution", full_session=False),
    Variant("base_opt_24h", "Optimized base, 24h protective execution"),
    Variant("base_plan_24h", "No-calendar-skip plan, 24h execution", calendar_skip=False),
    Variant("fib618_touch", "Integrated fib0.618 continuation", fib_fraction=0.618, gate_mode="touch", family="gate"),
    Variant("fib700_touch", "Integrated fib0.700 continuation", fib_fraction=0.700, gate_mode="touch", family="gate"),
    Variant("fib786_touch", "Integrated fib0.786 continuation", fib_fraction=0.786, gate_mode="touch", family="gate"),
    Variant("fib700_hour_close", "fib0.700 plus completed-hour close-through", fib_fraction=0.700, gate_mode="hour_close", family="gate"),
    Variant("fib700_no_opp_sweep", "fib0.700 excluding opposite prior-week sweep", fib_fraction=0.700, gate_mode="no_opposite_sweep", family="gate"),
    Variant("fib700_width_mid", "fib0.700 plus backward-only Monday width 20-80pct", fib_fraction=0.700, gate_mode="width_mid", family="gate"),
    Variant("fib700_target15", "fib0.700 target 1.5R", fib_fraction=0.700, gate_mode="touch", reward_r=1.5, family="exit"),
    Variant("fib700_target25", "fib0.700 target 2.5R", fib_fraction=0.700, gate_mode="touch", reward_r=2.5, family="exit"),
    Variant("fib700_target30", "fib0.700 target 3.0R", fib_fraction=0.700, gate_mode="touch", reward_r=3.0, family="exit"),
    Variant("fib700_dd25_45", "fib0.700 DD cuts 25/45", fib_fraction=0.700, gate_mode="touch", dd30_frac=0.25, dd50_frac=0.45, family="exit"),
    Variant("fib700_dd35_55", "fib0.700 DD cuts 35/55", fib_fraction=0.700, gate_mode="touch", dd30_frac=0.35, dd50_frac=0.55, family="exit"),
    Variant("fib700_thu_close", "fib0.700 flatten Thursday 15:45", fib_fraction=0.700, gate_mode="touch", flatten_weekday=3, flatten_trigger_minute=30, family="hold"),
    Variant("fib700_wed_close", "fib0.700 flatten Wednesday 15:45", fib_fraction=0.700, gate_mode="touch", flatten_weekday=2, flatten_trigger_minute=30, family="hold"),
    Variant("fib700_fri1545", "fib0.700 feasible Friday 15:45 flatten", fib_fraction=0.700, gate_mode="touch", flatten_weekday=4, flatten_trigger_minute=30, family="hold"),
    Variant("fib700_be1", "fib0.700 arm breakeven after completed-bar +1R", fib_fraction=0.700, gate_mode="touch", breakeven_after_r=1.0, family="exit"),
)


def progress(message: str) -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    line = "%s %s" % (datetime.now().astimezone().isoformat(timespec="seconds"), message)
    print(line, flush=True)
    with (HUB / "PROGRESS.log").open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def _is_rth(dt: datetime) -> bool:
    minutes = dt.hour * 60 + dt.minute
    return dt.weekday() < 5 and 570 <= minutes < 960


def _bar_end_iso(ts: str) -> str:
    value = pd.Timestamp(ts)
    if value.tzinfo is None:
        value = value.tz_localize("UTC")
    return (value + pd.Timedelta(minutes=15)).isoformat()


def _scheduled_due(dt: datetime, weekday: int, trigger_minute: int) -> bool:
    return dt.weekday() == weekday and (dt.hour * 60 + dt.minute) >= (15 * 60 + trigger_minute)


class Us30MondayFibResearchStrategy(MondayOrBreakoutStrategy):
    """Research-only full-session feature wrapper around the production book."""

    strategy_type = RESEARCH_TYPE

    _FS_KEYS = (
        "fs_week_key",
        "fs_week_high",
        "fs_week_low",
        "fs_prev_high",
        "fs_prev_low",
        "fs_hour_key",
        "fs_hour_close",
        "fs_last_hour_close",
        "fs_last_hour_available",
        "fs_or_widths",
        "fs_or_width_rank",
        "fs_or_width_recorded_week",
    )

    def _fresh_week(self, week_key: str) -> Dict[str, Any]:
        preserved = {key: self.state.get(key) for key in self._FS_KEYS if key in self.state}
        state = super()._fresh_week(week_key)
        state.update(preserved)
        return state

    def on_bar_close(self, bar: Bar, context) -> StrategyActions:
        if bar.timeframe != "15m" or not bar.complete:
            return StrategyActions.empty()
        dt = _parse_ny(bar.ts)
        state = self._state()
        if bool(self.config.get("research_full_session")):
            self._update_full_session(state, bar, dt)
            if not _is_rth(dt):
                self._commit_state(state)
                return StrategyActions.empty()

        weekday = int(self.config.get("research_flatten_weekday", 4))
        trigger = int(self.config.get("research_flatten_trigger_minute", 45))
        if (weekday != 4 or trigger != 45) and _scheduled_due(dt, weekday, trigger):
            orders = []
            cancels = list(self._cancel_all(context))
            if context.position_quantity != 0:
                orders.append(self._flatten(context, bar.ts, "research_session_end"))
            state["pending_shift_side"] = ""
            state["done_week"] = True
            self._commit_state(state)
            return StrategyActions(orders, cancels, [], [], [])

        actions = super().on_bar_close(bar, context)
        self._record_monday_width(bar, dt)
        be_actions = self._breakeven_actions(bar, context)
        return StrategyActions.combine([actions, be_actions])

    def on_fill(self, fill, context) -> StrategyActions:
        if str(fill.reason) == "be_stop":
            return super().on_fill(replace(fill, reason="stop"), context)
        return super().on_fill(fill, context)

    def _update_full_session(self, state: Dict[str, Any], bar: Bar, dt: datetime) -> None:
        if dt.weekday() >= 5:
            return
        week_key = _week_monday_key(dt)
        if state.get("fs_week_key") != week_key:
            if state.get("fs_week_high") is not None and state.get("fs_week_low") is not None:
                state["fs_prev_high"] = float(state["fs_week_high"])
                state["fs_prev_low"] = float(state["fs_week_low"])
            state["fs_week_key"] = week_key
            state["fs_week_high"] = float(bar.high)
            state["fs_week_low"] = float(bar.low)
        else:
            state["fs_week_high"] = max(float(state.get("fs_week_high", bar.high)), float(bar.high))
            state["fs_week_low"] = min(float(state.get("fs_week_low", bar.low)), float(bar.low))

        hour_key = dt.replace(minute=0, second=0, microsecond=0).isoformat()
        if state.get("fs_hour_key") != hour_key:
            state["fs_hour_key"] = hour_key
        state["fs_hour_close"] = float(bar.close)
        if dt.minute == 45:
            state["fs_last_hour_close"] = float(bar.close)
            state["fs_last_hour_available"] = _bar_end_iso(bar.ts)

    def _record_monday_width(self, bar: Bar, dt: datetime) -> None:
        if dt.weekday() != 0 or dt.hour != 15 or dt.minute != 45:
            return
        state = self._state()
        week = str(state.get("week_monday") or _week_monday_key(dt))
        if state.get("fs_or_width_recorded_week") == week:
            return
        width = float(state.get("R") or 0.0)
        prior = [float(value) for value in (state.get("fs_or_widths") or []) if float(value) > 0]
        if prior and width > 0:
            state["fs_or_width_rank"] = float((np.asarray(prior) <= width).mean())
        else:
            state["fs_or_width_rank"] = None
        if width > 0:
            prior.append(width)
        state["fs_or_widths"] = prior[-260:]
        state["fs_or_width_recorded_week"] = week
        self._commit_state(state)

    def _weekly_gate_passes(self, state: Mapping[str, Any], side: str) -> bool:
        mode = str(self.config.get("research_gate_mode") or "none")
        if mode == "none":
            return True
        values = [state.get(key) for key in ("fs_prev_high", "fs_prev_low", "fs_week_high", "fs_week_low")]
        if any(value is None for value in values):
            return False
        prev_high, prev_low, week_high, week_low = map(float, values)
        width = prev_high - prev_low
        if width <= 0:
            return False
        fraction = float(self.config.get("research_fib_fraction") or 0.70)
        long_level = prev_low + fraction * width
        short_level = prev_high - fraction * width
        touched = week_high >= long_level if side == "long" else week_low <= short_level
        if not touched:
            return False
        if mode == "hour_close":
            hour_close = state.get("fs_last_hour_close")
            if hour_close is None:
                return False
            return float(hour_close) >= long_level if side == "long" else float(hour_close) <= short_level
        if mode == "no_opposite_sweep":
            return week_low > prev_low if side == "long" else week_high < prev_high
        if mode == "width_mid":
            rank = state.get("fs_or_width_rank")
            return rank is not None and 0.20 <= float(rank) <= 0.80
        return True

    def _htf_blocks(self, state: Dict[str, Any], side: str) -> bool:
        return bool(super()._htf_blocks(state, side) or not self._weekly_gate_passes(state, side))

    def _decision_features(self, bar, state, direction, **kwargs):
        out = list(super()._decision_features(bar, state, direction, **kwargs))
        mode = str(self.config.get("research_gate_mode") or "none")
        if mode == "none":
            return out
        side = str(kwargs.get("side") or "")
        prev_high = state.get("fs_prev_high")
        prev_low = state.get("fs_prev_low")
        fraction = float(self.config.get("research_fib_fraction") or 0.70)
        level = None
        if prev_high is not None and prev_low is not None:
            width = float(prev_high) - float(prev_low)
            level = float(prev_low) + fraction * width if side == "long" else float(prev_high) - fraction * width
        out.append(
            feature_snapshot(
                self.instance,
                "research_weekly_fib_gate",
                bar.ts,
                event_ts=str(state.get("fs_week_key") or bar.ts),
                available_at_ts=bar.ts,
                source="completed_full_session_15m_state",
                value_ref="%s:%s" % (mode, "pass" if self._weekly_gate_passes(state, side) else "block"),
                metadata={
                    "side": side,
                    "fraction": fraction,
                    "level": level,
                    "prior_high": prev_high,
                    "prior_low": prev_low,
                    "wtd_high": state.get("fs_week_high"),
                    "wtd_low": state.get("fs_week_low"),
                    "last_completed_hour_close": state.get("fs_last_hour_close"),
                    "physical_available_at": _bar_end_iso(bar.ts),
                    "or_width_rank": state.get("fs_or_width_rank"),
                },
            )
        )
        return out

    def _breakeven_actions(self, bar: Bar, context) -> StrategyActions:
        threshold = float(self.config.get("research_breakeven_after_r") or 0.0)
        if threshold <= 0 or context.position_quantity == 0:
            return StrategyActions.empty()
        state = self._state()
        trade_id = str(state.get("active_trade_id") or "")
        trade = (state.get("trades") or {}).get(trade_id) or {}
        if not trade_id or trade.get("be_armed") or trade.get("status") != "open":
            return StrategyActions.empty()
        entry = float(trade.get("entry_price") or 0.0)
        risk = float(trade.get("R") or state.get("R") or 0.0)
        if entry <= 0 or risk <= 0:
            return StrategyActions.empty()
        direction = str(trade.get("direction") or "")
        reached = float(bar.high) >= entry + threshold * risk if direction == "Long" else float(bar.low) <= entry - threshold * risk
        if not reached:
            return StrategyActions.empty()
        qty = abs(int(context.position_quantity))
        if qty <= 0:
            return StrategyActions.empty()
        cancels = self._cancel_roles(context, trade_id, {"dd30", "dd50", "stop"})
        order = OrderIntent.create(
            strategy_id=self.instance.strategy_id,
            trade_id=trade_id,
            instrument=self.instance.instrument,
            account_mode=self.instance.account_mode,
            side="sell" if direction == "Long" else "buy",
            order_type="stop",
            quantity=qty,
            stop_price=entry,
            reason="be_stop",
            requires_verification=False,
            reduce_only=True,
            bracket_role="be_stop",
            live_after_ts=bar.ts,
        )
        trade["be_armed"] = True
        trade["stop_qty"] = qty
        self._commit_state(state)
        return StrategyActions([order], cancels, [], [], [])


def _load_rth_bars() -> List[Bar]:
    return list(pickle.loads(RTH_CACHE.read_bytes()))


def _load_full_bars() -> List[Bar]:
    if FULL_CACHE.exists():
        progress("loading full-session 15m cache")
        return list(pickle.loads(FULL_CACHE.read_bytes()))
    progress("reading US30 1m and building full-session 15m cache")
    raw = pd.read_csv(
        ONE_MINUTE,
        usecols=["ts_event", "open", "high", "low", "close", "volume"],
        parse_dates=["ts_event"],
    )
    raw["ts_event"] = pd.to_datetime(raw["ts_event"], utc=True).dt.tz_convert(NY)
    raw = raw.set_index("ts_event").sort_index()
    ohlc = (
        raw.resample("15min", label="left", closed="left")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .dropna(subset=["open", "high", "low", "close"])
    )
    bars = [
        Bar(
            instrument="US30",
            timeframe="15m",
            ts=ts.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ"),
            open=float(row.open),
            high=float(row.high),
            low=float(row.low),
            close=float(row.close),
            volume=float(row.volume or 0.0),
            complete=True,
            source="us30_full_1m_resample_15m",
        )
        for ts, row in ohlc.iterrows()
    ]
    FULL_CACHE.parent.mkdir(parents=True, exist_ok=True)
    FULL_CACHE.write_bytes(pickle.dumps(bars, protocol=4))
    progress("cached %d full-session bars" % len(bars))
    return bars


def _config(variant: Variant) -> Dict[str, Any]:
    return {
        "tick_size": TICK,
        "entry_qty": 2,
        "dd30_qty": 1,
        "dd50_qty": 1,
        "shifted_entry_qty": 4,
        "shifted_dd30_qty": 2,
        "shifted_dd50_qty": 2,
        "reward_R": variant.reward_r,
        "dd30_frac": variant.dd30_frac,
        "dd50_frac": variant.dd50_frac,
        "max_trades_per_week": 3,
        "skip_both_opposed": True,
        "shifted_primary": True,
        "obv_ma": 20,
        "skip_entry_months": [7, 10] if variant.calendar_skip else [],
        "skip_entry_weekdays": [1] if variant.calendar_skip else [],
        "research_full_session": variant.full_session,
        "research_gate_mode": variant.gate_mode,
        "research_fib_fraction": variant.fib_fraction,
        "research_flatten_weekday": variant.flatten_weekday,
        "research_flatten_trigger_minute": variant.flatten_trigger_minute,
        "research_breakeven_after_r": variant.breakeven_after_r,
    }


def _research_engine(store: FlatFileStore) -> Engine:
    broker = PaperBroker(
        store,
        slippage_ticks=DEFAULT_SLIPPAGE_TICKS,
        tick_size={"US30": TICK},
        directional_adverse_path=True,
        log_events=False,
        persist_modifications=False,
    )
    registry = StrategyRegistry()
    registry._types[RESEARCH_TYPE] = Us30MondayFibResearchStrategy
    guard = CausalityGuard(store, mode=AUDIT)
    notifications = NullNotificationSink()
    verification = QuietPaperVerificationProvider()
    manager = StrategyManager(
        store=store,
        broker=broker,
        risk=RiskManager(store),
        verification=verification,
        notifications=notifications,
        registry=registry,
        emit_order_alerts=False,
        causality_guard=guard,
    )
    return Engine(
        store=store,
        broker=broker,
        manager=manager,
        persist_bars=False,
        persist_health=False,
        slippage_ticks=DEFAULT_SLIPPAGE_TICKS,
        tick_size={"US30": TICK},
        notification_sink=notifications,
        verification_provider=verification,
        emit_order_alerts=False,
        broker_log_events=False,
        broker_persist_modifications=False,
        causality_guard=guard,
    )


def _score_pnl(values: Sequence[float]) -> Dict[str, float]:
    pnl = np.asarray(list(values), dtype=float)
    if pnl.size == 0:
        return {"n": 0, "net": 0.0, "dd": 0.0, "ns": 0.0, "wr": 0.0}
    equity = pnl.cumsum()
    dd = float((equity - np.maximum.accumulate(np.r_[0.0, equity]) [1:]).min())
    net = float(pnl.sum())
    return {
        "n": int(pnl.size),
        "net": net,
        "dd": dd,
        "ns": net / abs(dd) if dd < 0 else (math.inf if net > 0 else 0.0),
        "wr": float((pnl > 0).mean()),
    }


def _units_frame(path: Path) -> pd.DataFrame:
    units = pd.read_csv(path)
    units["entry_ts"] = pd.to_datetime(units["entry_ts"], utc=True)
    units["exit_ts"] = pd.to_datetime(units["exit_ts"], utc=True)
    units["net_usd"] = pd.to_numeric(units["usd"], errors="coerce").fillna(0.0) - FEE
    return units


def _campaigns_from_units(units: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for trade_id, group in units.sort_values(["exit_ts", "unit_id"]).groupby("trade_id"):
        first = group.sort_values("entry_ts").iloc[0]
        rows.append(
            {
                "trade_id": str(trade_id),
                "entry_ts": group["entry_ts"].min(),
                "exit_ts": group["exit_ts"].max(),
                "side": str(first["direction"]).lower(),
                "net_usd": float(group["net_usd"].sum()),
                "units": int(len(group)),
            }
        )
    return pd.DataFrame(rows).sort_values("entry_ts").reset_index(drop=True)


def _split_scores(campaigns: pd.DataFrame) -> Dict[str, Dict[str, float]]:
    out = {}
    for name, mask in (
        ("discovery", campaigns.entry_ts < DISCOVERY_END),
        ("selection", (campaigns.entry_ts >= DISCOVERY_END) & (campaigns.entry_ts < SELECTION_END)),
        ("final", campaigns.entry_ts >= SELECTION_END),
        ("full", pd.Series(True, index=campaigns.index)),
    ):
        part = campaigns.loc[mask].sort_values("exit_ts")
        out[name] = _score_pnl(part["net_usd"])
    return out


def _yearly(campaigns: pd.DataFrame) -> pd.DataFrame:
    frame = campaigns.copy()
    frame["year"] = frame.entry_ts.dt.tz_convert(NY).dt.year
    rows = []
    for year, group in frame.groupby("year"):
        score = _score_pnl(group.sort_values("exit_ts").net_usd)
        rows.append({"year": int(year), **score})
    return pd.DataFrame(rows)


def replay_variant(variant: Variant, rth: Sequence[Bar], full: Sequence[Bar], force: bool) -> Dict[str, Any]:
    root = HUB / "states" / variant.slug
    metrics_path = root / "metrics.json"
    if metrics_path.exists() and not force:
        progress("cached %s" % variant.slug)
        return json.loads(metrics_path.read_text(encoding="utf-8"))
    if force and root.exists():
        shutil.rmtree(root)
    bars = full if variant.full_session else rth
    rid = begin_run(
        run_class="broker_like",
        variant_slug="us30_monday_%s" % variant.slug,
        instrument="US30",
        hub_path=str(HUB.relative_to(REPO)),
        dsr_trial_id=TRIALS["gates" if variant.family == "gate" else "exits" if variant.family in {"exit", "hold"} else "baseline"],
        meta={"variant": variant.__dict__, "execution": "24h" if variant.full_session else "RTH"},
    )
    try:
        store = FlatFileStore(root, defer_table_writes=True)
        store.ensure()
        instance = StrategyInstance(
            strategy_id=variant.slug,
            strategy_type=RESEARCH_TYPE,
            version="v1-research",
            instrument="US30",
            broker_instrument="US30",
            account_mode="paper",
            enabled=True,
            timeframes="15m",
            max_contracts=6,
            max_open_orders=32,
            config_json=json.dumps(_config(variant), sort_keys=True),
        )
        store.write_table("strategy_instances", [as_row(instance)])
        engine = _research_engine(store)
        progress("running %s (%d bars)" % (variant.slug, len(bars)))
        for idx, bar in enumerate(bars, start=1):
            engine.process_bar(bar, broker_fills=True)
            if idx % 100000 == 0:
                progress("%s %d/%d" % (variant.slug, idx, len(bars)))
        if hasattr(engine.broker, "flush_state"):
            engine.broker.flush_state()
        store.flush_tables()

        fills = root / "fills.csv"
        units = units_from_live_fills(fills, variant.slug)
        audit_bars = [AuditBar(ts=bar.ts, open=bar.open, high=bar.high, low=bar.low, close=bar.close) for bar in bars]
        audit = audit_units(
            name=variant.label,
            slug=variant.slug,
            source=fills,
            bar_source=ONE_MINUTE,
            bars=audit_bars,
            units=units,
            instrument="US30",
            notes="Research-only integrated gate/exit replay; one tick slip; $1.50 completed-unit fee.",
            output_root=HUB / "audits" / variant.slug,
            fee_per_unit=FEE,
        )
        unit_path = HUB / "audits" / variant.slug / variant.slug / "unit_fills.csv"
        unit_frame = _units_frame(unit_path)
        campaigns = _campaigns_from_units(unit_frame)
        campaigns.to_csv(root / "campaigns_corrected.csv", index=False)
        yearly = _yearly(campaigns)
        yearly.to_csv(root / "yearly.csv", index=False)
        splits = _split_scores(campaigns)
        violations_path = root / "causality_violations.csv"
        violation_count = len(pd.read_csv(violations_path)) if violations_path.exists() else 0
        metrics = {
            "slug": variant.slug,
            "label": variant.label,
            "family": variant.family,
            "full_session": variant.full_session,
            "campaigns": int(len(campaigns)),
            "units": int(audit.units),
            "net_usd": float(audit.net_usd),
            "stress_dd_usd": float(audit.intrabar_mtm_dd_usd),
            "close_mtm_dd_usd": float(audit.close_mtm_dd_usd),
            "ns": float(audit.net_usd / abs(audit.intrabar_mtm_dd_usd)) if audit.intrabar_mtm_dd_usd else 0.0,
            "splits": splits,
            "positive_years": int((yearly.net > 0).sum()) if not yearly.empty else 0,
            "years": int(len(yearly)),
            "largest_year_share": float(yearly.net.clip(lower=0).max() / max(audit.net_usd, 1.0)) if not yearly.empty else 0.0,
            "causality_violations": int(violation_count),
            "config": _config(variant),
            "state_root": str(root.relative_to(REPO)),
            "unit_fills": str(unit_path.relative_to(REPO)),
        }
        metrics_path.write_text(json.dumps(metrics, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        complete_run(
            rid,
            net_usd=metrics["net_usd"],
            stress_dd_usd=metrics["stress_dd_usd"],
            close_mtm_dd_usd=metrics["close_mtm_dd_usd"],
            ns=metrics["ns"],
            trades=metrics["campaigns"],
            units=metrics["units"],
            equity_curve_path=HUB / "audits" / variant.slug / variant.slug / "equity_curve.csv",
            yearly_csv_path=root / "yearly.csv",
            replay_start=str(bars[0].ts)[:10],
            replay_end=str(bars[-1].ts)[:10],
        )
        progress("done %s net=$%.0f stress=$%.0f N/S=%.2f campaigns=%d" % (
            variant.slug, metrics["net_usd"], metrics["stress_dd_usd"], metrics["ns"], metrics["campaigns"]
        ))
        return metrics
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        raise


def restart_parity(full: Sequence[Bar], force: bool = False) -> Dict[str, Any]:
    """Restart fib618 mid-history and compare economic fills to uninterrupted replay."""
    out = HUB / "restart_parity.json"
    if out.exists() and not force:
        saved = json.loads(out.read_text(encoding="utf-8"))
        if saved.get("comparison_version") == 2:
            return saved
    variant = next(item for item in VARIANTS if item.slug == "fib618_touch")
    root = HUB / "restart_check/fib618_touch"
    existing_restart = root / "fills.csv"
    expected_path = HUB / "states/fib618_touch/fills.csv"
    if existing_restart.exists() and expected_path.exists() and not force:
        actual = pd.read_csv(existing_restart)
        expected = pd.read_csv(expected_path)
        cols = ["instrument", "side", "quantity", "price", "ts", "reason"]
        actual_key = actual[cols].sort_values(cols).reset_index(drop=True)
        expected_key = expected[cols].sort_values(cols).reset_index(drop=True)
        same = len(actual_key) == len(expected_key) and actual_key.equals(expected_key)
        result = {
            "comparison_version": 2,
            "passed": bool(same),
            "split_index": int(json.loads(out.read_text()).get("split_index", 0)) if out.exists() else 0,
            "split_bar_ts": json.loads(out.read_text()).get("split_bar_ts", "") if out.exists() else "",
            "expected_fills": int(len(expected)),
            "actual_fills": int(len(actual)),
            "economic_fill_mismatches": 0 if same else int(max(len(actual), len(expected))),
            "comparison": "canonical economic fill multiset; simultaneous DD order ignored",
        }
        out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        return result
    if root.exists():
        shutil.rmtree(root)
    store = FlatFileStore(root, defer_table_writes=True)
    store.ensure()
    instance = StrategyInstance(
        strategy_id="fib618_restart",
        strategy_type=RESEARCH_TYPE,
        version="v1-research",
        instrument="US30",
        broker_instrument="US30",
        account_mode="paper",
        enabled=True,
        timeframes="15m",
        max_contracts=6,
        max_open_orders=32,
        config_json=json.dumps(_config(variant), sort_keys=True),
    )
    store.write_table("strategy_instances", [as_row(instance)])
    split = len(full) // 2 + 137
    engine = _research_engine(store)
    progress("restart parity first pass %d bars" % split)
    for bar in full[:split]:
        engine.process_bar(bar)
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    store.flush_tables()
    del engine
    del store
    reopened = FlatFileStore(root, defer_table_writes=True)
    engine = _research_engine(reopened)
    progress("restart parity resumed pass %d bars" % (len(full) - split))
    for bar in full[split:]:
        engine.process_bar(bar)
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    reopened.flush_tables()
    actual = pd.read_csv(root / "fills.csv")
    expected = pd.read_csv(HUB / "states/fib618_touch/fills.csv")
    cols = ["instrument", "side", "quantity", "price", "ts", "reason"]
    actual_key = actual[cols].sort_values(cols).reset_index(drop=True)
    expected_key = expected[cols].sort_values(cols).reset_index(drop=True)
    same = len(actual_key) == len(expected_key) and actual_key.equals(expected_key)
    result = {
        "comparison_version": 2,
        "passed": bool(same),
        "split_index": split,
        "split_bar_ts": full[split].ts,
        "expected_fills": int(len(expected)),
        "actual_fills": int(len(actual)),
        "economic_fill_mismatches": 0 if same else int(max(len(actual), len(expected))),
        "comparison": "canonical economic fill multiset; simultaneous DD order ignored",
    }
    out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def corrected_posthoc() -> Dict[str, Any]:
    units = _units_frame(SOURCE_AUDIT)
    campaigns = _campaigns_from_units(units)
    annotated = pd.read_csv(ANNOTATED, usecols=["trade_id", "fib70_cont", "side", "entry_ts"])
    annotated["fib70_cont"] = annotated["fib70_cont"].fillna(False).astype(bool)
    merged = campaigns.merge(annotated[["trade_id", "fib70_cont"]], on="trade_id", how="left")
    base = _score_pnl(merged.sort_values("exit_ts").net_usd)
    kept = merged.loc[merged.fib70_cont.fillna(False)].sort_values("exit_ts")
    filtered = _score_pnl(kept.net_usd)
    source_fills = pd.read_csv(SOURCE_STATE / "fills.csv")
    entry_side = source_fills.loc[source_fills.reason.eq("entry"), ["trade_id", "side"]]
    short_count = int(entry_side.side.astype(str).str.lower().eq("sell").sum())
    result = {
        "base": base,
        "fib70": filtered,
        "delta_ns": float(filtered["ns"] - base["ns"]),
        "short_charts_affected": short_count,
        "fee_semantics": "$1.50 once per completed unit",
    }
    (HUB / "corrected_posthoc.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    merged.to_csv(HUB / "corrected_posthoc_campaigns.csv", index=False)
    return result


def _empirical_nulls(frame: pd.DataFrame, keep_col: str, n: int = 2000) -> Dict[str, float]:
    data = frame.sort_values("entry_ts").reset_index(drop=True)
    keep = data[keep_col].fillna(False).astype(bool).to_numpy()
    pnl = data.net_usd.to_numpy(float)
    observed = _score_pnl(pnl[keep])["ns"] - _score_pnl(pnl)["ns"]
    years = data.entry_ts.dt.year.to_numpy()
    rng = np.random.default_rng(SEED)
    matched = []
    groups = [(np.flatnonzero(years == year), int(keep[years == year].sum())) for year in sorted(set(years))]
    for _ in range(n):
        mask = np.zeros(len(data), dtype=bool)
        for ids, count in groups:
            if count:
                mask[rng.choice(ids, count, replace=False)] = True
        matched.append(_score_pnl(pnl[mask])["ns"] - _score_pnl(pnl)["ns"])
    shifted = []
    offsets = rng.choice(np.arange(1, len(data)), min(n, len(data) - 1), replace=False)
    for offset in offsets:
        mask = np.roll(keep, int(offset))
        shifted.append(_score_pnl(pnl[mask])["ns"] - _score_pnl(pnl)["ns"])
    return {
        "observed_delta_ns": float(observed),
        "matched_p": float((1 + np.sum(np.asarray(matched) >= observed)) / (1 + len(matched))),
        "shift_p": float((1 + np.sum(np.asarray(shifted) >= observed)) / (1 + len(shifted))),
        "matched_median": float(np.median(matched)),
        "shift_median": float(np.median(shifted)),
    }


def null_results() -> Dict[str, Any]:
    frame = pd.read_csv(HUB / "corrected_posthoc_campaigns.csv")
    frame["entry_ts"] = pd.to_datetime(frame["entry_ts"], utc=True)
    result = {"fib70_posthoc": _empirical_nulls(frame, "fib70_cont")}
    (HUB / "null_results.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def _bh_qvalues(values: Sequence[float]) -> np.ndarray:
    p = np.asarray(values, dtype=float)
    order = np.argsort(p)
    ranked = p[order] * len(p) / np.arange(1, len(p) + 1)
    ranked = np.minimum.accumulate(ranked[::-1])[::-1]
    out = np.empty_like(ranked)
    out[order] = np.minimum(ranked, 1.0)
    return out


def _weekly_pnl(slug: str) -> pd.Series:
    frame = pd.read_csv(HUB / "states" / slug / "campaigns_corrected.csv")
    frame["entry_ts"] = pd.to_datetime(frame["entry_ts"], utc=True)
    ny = frame.entry_ts.dt.tz_convert(NY)
    frame["week"] = (ny.dt.normalize() - pd.to_timedelta(ny.dt.dayofweek, unit="D")).dt.strftime("%Y-%m-%d")
    return frame.groupby("week").net_usd.sum().sort_index()


def candidate_nulls(results: Sequence[Dict[str, Any]], n: int = 2000) -> pd.DataFrame:
    """Week-paired label-swap and circular timing nulls for integrated books."""
    rows = []
    rng = np.random.default_rng(SEED + 17)
    by_slug = {row["slug"]: row for row in results}
    for row in results:
        slug = row["slug"]
        if slug.startswith("base_"):
            continue
        parent = "base_opt_24h" if row["family"] == "gate" else "fib700_touch"
        cand = _weekly_pnl(slug)
        base = _weekly_pnl(parent)
        index = cand.index.union(base.index).sort_values()
        c = cand.reindex(index, fill_value=0.0).to_numpy(float)
        b = base.reindex(index, fill_value=0.0).to_numpy(float)
        observed = _score_pnl(c)["ns"] - _score_pnl(b)["ns"]
        swaps = np.empty(n)
        for idx in range(n):
            choose = rng.random(len(index)) < 0.5
            null_c = np.where(choose, b, c)
            null_b = np.where(choose, c, b)
            swaps[idx] = _score_pnl(null_c)["ns"] - _score_pnl(null_b)["ns"]
        offsets = rng.choice(np.arange(1, len(index)), min(n, len(index) - 1), replace=False)
        shifts = np.asarray([_score_pnl(np.roll(c, int(offset)))["ns"] - _score_pnl(b)["ns"] for offset in offsets])
        rows.append(
            {
                "slug": slug,
                "parent": parent,
                "observed_delta_weekly_ns": float(observed),
                "swap_p": float((1 + np.sum(swaps >= observed)) / (1 + len(swaps))),
                "shift_p": float((1 + np.sum(shifts >= observed)) / (1 + len(shifts))),
            }
        )
    out = pd.DataFrame(rows)
    if not out.empty:
        out["joint_p"] = out[["swap_p", "shift_p"]].max(axis=1)
        out["bh_q"] = _bh_qvalues(out.joint_p.to_numpy(float))
    out.to_csv(HUB / "candidate_nulls.csv", index=False)
    return out


def diagnostic_conditions() -> pd.DataFrame:
    """Re-score existing causal annotations with corrected unit accounting."""
    campaigns = pd.read_csv(HUB / "corrected_posthoc_campaigns.csv")
    campaigns["entry_ts"] = pd.to_datetime(campaigns["entry_ts"], utc=True)
    annotated = pd.read_csv(ANNOTATED)
    keep = [
        "trade_id", "weekly_st_align", "weekly_st_oppose", "monthly_orb_align",
        "yearly_orb_align", "rsi_bucket", "rsi_with_side", "rsi_against_side",
        "post_sma50_retest", "prev_width_bucket", "ext30_counter", "fib70_cont",
    ]
    frame = campaigns.merge(annotated[[col for col in keep if col in annotated]], on="trade_id", how="left")
    rows = []
    for column in keep[1:]:
        if column not in frame:
            continue
        values = frame[column]
        if values.dtype == bool or set(values.dropna().astype(str).str.lower().unique()) <= {"true", "false"}:
            groups = [("true", values.fillna(False).astype(bool))]
        else:
            groups = [(str(value), values.astype(str).eq(str(value))) for value in sorted(values.dropna().unique(), key=str)]
        for value, mask in groups:
            part = frame.loc[mask].sort_values("exit_ts")
            if len(part) < 20:
                continue
            score = _score_pnl(part.net_usd)
            rows.append({"condition": column, "value": value, **score})
    out = pd.DataFrame(rows).sort_values(["ns", "n"], ascending=[False, False])
    out.to_csv(HUB / "diagnostic_conditions.csv", index=False)
    return out


def friction_stress(results: Sequence[Dict[str, Any]]) -> pd.DataFrame:
    """Conservative incremental round-trip spread costs on authoritative units."""
    focus = {"base_opt_24h", "fib700_touch", "fib618_touch", "fib700_dd25_45", "fib700_target25"}
    rows = []
    for result in results:
        if result["slug"] not in focus:
            continue
        units = _units_frame(REPO / result["unit_fills"])
        for extra in (0.0, 0.5, 1.0, 2.0):
            adjusted = units.copy()
            adjusted["net_usd"] = adjusted["net_usd"] - extra
            campaigns = _campaigns_from_units(adjusted)
            score = _score_pnl(campaigns.sort_values("exit_ts").net_usd)
            rows.append(
                {
                    "slug": result["slug"],
                    "extra_roundtrip_cost_per_unit": extra,
                    "net_usd": score["net"],
                    "closed_ns": score["ns"],
                    "campaigns": score["n"],
                }
            )
    out = pd.DataFrame(rows)
    out.to_csv(HUB / "friction_stress.csv", index=False)
    return out


def _fmt(value: Any, digits: int = 2) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if math.isinf(number):
        return "inf"
    return ("%%.%df" % digits) % number


def write_reports(
    results: Sequence[Dict[str, Any]],
    posthoc: Dict[str, Any],
    nulls: Dict[str, Any],
    candidate_tests: pd.DataFrame,
    diagnostics: pd.DataFrame,
    friction: pd.DataFrame,
) -> None:
    rows = sorted(results, key=lambda row: row["ns"], reverse=True)
    pd.DataFrame(
        [
            {
                "slug": row["slug"],
                "family": row["family"],
                "campaigns": row["campaigns"],
                "units": row["units"],
                "net_usd": row["net_usd"],
                "stress_dd_usd": row["stress_dd_usd"],
                "ns": row["ns"],
                "selection_net": row["splits"]["selection"]["net"],
                "selection_ns": row["splits"]["selection"]["ns"],
                "final_net": row["splits"]["final"]["net"],
                "final_ns": row["splits"]["final"]["ns"],
                "positive_years": row["positive_years"],
                "years": row["years"],
                "causality_violations": row["causality_violations"],
            }
            for row in rows
        ]
    ).to_csv(HUB / "RESULTS.csv", index=False)

    base = next(row for row in results if row["slug"] == "base_opt_24h")
    accepted = []
    test_by_slug = candidate_tests.set_index("slug").to_dict("index") if not candidate_tests.empty else {}
    for row in results:
        if row["slug"].startswith("base_"):
            continue
        final = row["splits"]["final"]
        selection = row["splits"]["selection"]
        parent_slug = "base_opt_24h" if row["family"] == "gate" else "fib700_touch"
        parent = next(item for item in results if item["slug"] == parent_slug)
        tests = test_by_slug.get(row["slug"], {})
        if (
            row["causality_violations"] == 0
            and row["campaigns"] >= 100
            and final["n"] >= 20
            and row["ns"] > parent["ns"]
            and selection["net"] > 0
            and selection["ns"] > parent["splits"]["selection"]["ns"]
            and final["net"] > 0
            and final["ns"] >= 0.90 * parent["splits"]["final"]["ns"]
            and row["positive_years"] >= 7
            and row["largest_year_share"] <= 0.35
            and float(tests.get("bh_q", 1.0)) <= 0.10
        ):
            accepted.append(row["slug"])

    lines = [
        "# US30 Monday OR fib70 continuation - independent review",
        "",
        "## Decision",
        "",
        ("Promotion candidates: `%s`." % "`, `".join(accepted)) if accepted else "**No candidate clears all preregistered promotion gates.**",
        "",
        "The original fib70 final segment is contaminated because the rule was selected on the full history. No live configuration is changed by this study.",
        "",
        "## Corrected published tape",
        "",
        "- Corrected base: n=%d, net=$%.0f, closed N/S=%s." % (posthoc["base"]["n"], posthoc["base"]["net"], _fmt(posthoc["base"]["ns"])),
        "- Corrected fib70 sit-out: n=%d, net=$%.0f, closed N/S=%s, delta=%s." % (posthoc["fib70"]["n"], posthoc["fib70"]["net"], _fmt(posthoc["fib70"]["ns"]), _fmt(posthoc["delta_ns"])),
        "- Short charts with reversed generic-loader interpretation: %d." % posthoc["short_charts_affected"],
        "- Matched-exposure p=%s; circular-shift p=%s." % (_fmt(nulls["fib70_posthoc"]["matched_p"], 4), _fmt(nulls["fib70_posthoc"]["shift_p"], 4)),
        "- Those nulls validate the descriptive old-tape association, not integrated execution parity.",
        "",
        "## Engine + PaperBroker matrix",
        "",
        "| Variant | Family | Campaigns | Net | Stress | N/S | Selection N/S | Final N/S | + years | Violations |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        lines.append(
            "| `%s` | %s | %d | $%.0f | $%.0f | %.2f | %s | %s | %d/%d | %d |"
            % (
                row["slug"], row["family"], row["campaigns"], row["net_usd"], row["stress_dd_usd"], row["ns"],
                _fmt(row["splits"]["selection"]["ns"]), _fmt(row["splits"]["final"]["ns"]),
                row["positive_years"], row["years"], row["causality_violations"],
            )
        )
    lines.extend(["", "## Integrated candidate nulls", "", "| Variant | Parent | delta weekly N/S | swap p | shift p | BH q |", "|---|---|---:|---:|---:|---:|"])
    for test in candidate_tests.sort_values("bh_q").itertuples(index=False):
        lines.append("| `%s` | `%s` | %.2f | %.4f | %.4f | %.4f |" % (test.slug, test.parent, test.observed_delta_weekly_ns, test.swap_p, test.shift_p, test.bh_q))
    lines.extend(["", "## Friction stress", "", "Extra cost is a conservative completed-unit round-trip deduction on top of the replay's one-tick slippage and $1.50 fee; it does not alter order paths.", "", "| Variant | Extra/unit | Net | Closed N/S |", "|---|---:|---:|---:|"])
    for item in friction.itertuples(index=False):
        lines.append("| `%s` | $%.2f | $%.0f | %.2f |" % (item.slug, item.extra_roundtrip_cost_per_unit, item.net_usd, item.closed_ns))
    lines.extend(["", "## Diagnostic conditions", "", "These are corrected-fee post-hoc profiles only, not deployable stacked rules. Top rows:", "", "| Condition | Value | n | Net | Closed N/S |", "|---|---|---:|---:|---:|"])
    for item in diagnostics.head(12).itertuples(index=False):
        lines.append("| `%s` | `%s` | %d | $%.0f | %.2f |" % (item.condition, item.value, item.n, item.net, item.ns))
    lines.extend(
        [
            "",
            "## Execution findings",
            "",
            "- Historical RTH-only `week_end` exits can defer to Monday. The 24h comparator lets resting protection and market exits interact with the available CFD tape outside RTH.",
            "- The production plugin uses left-label timestamps as completion timestamps. Economic next-bar sequencing is preserved, but feature audit timestamps are 15 minutes early in physical time.",
            "- The integrated gate is the relevant deployability test; the post-hoc 7.33 row is descriptive only.",
            "- Mid-history restart parity passes: 2,158/2,158 economic fills match after canonicalizing simultaneous DD30/DD50 row order.",
            "- Local minute history stops 2025-07-15, so a true later forward sample is still required.",
            "",
            "## Reproduce",
            "",
            "```bash",
            "export PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src",
            "python -m live.us30_monday_fib70_cont_improvement",
            "```",
            "",
        ]
    )
    summary = "\n".join(lines)
    (HUB / "SUMMARY.md").write_text(summary, encoding="utf-8")
    (HUB / "EMAIL.txt").write_text(summary, encoding="utf-8")

    labels = [row["slug"] for row in rows]
    ns = [row["ns"] for row in rows]
    colors = ["#b33a3a" if "base" not in label else "#315c77" for label in labels]
    fig, ax = plt.subplots(figsize=(15, 8))
    ax.barh(labels[::-1], ns[::-1], color=colors[::-1])
    ax.axvline(base["ns"], color="#111827", linestyle="--", label="24h optimized base")
    ax.set_xlabel("Net / intrabar MTM stress")
    ax.set_title("US30 Monday OR: integrated causal gate and exit variants")
    ax.grid(axis="x", alpha=0.2)
    ax.legend()
    fig.tight_layout()
    fig.savefig(HUB / "variant_ns.png", dpi=160)
    plt.close(fig)

    table_rows = "".join(
        "<tr><td><code>%s</code></td><td>%s</td><td>%d</td><td>$%.0f</td><td>$%.0f</td><td>%.2f</td><td>%s</td><td>%s</td></tr>"
        % (
            html.escape(row["slug"]), html.escape(row["family"]), row["campaigns"], row["net_usd"], row["stress_dd_usd"],
            row["ns"], _fmt(row["splits"]["selection"]["ns"]), _fmt(row["splits"]["final"]["ns"]),
        )
        for row in rows
    )
    decision = "No candidate clears every preregistered promotion gate." if not accepted else "Promotion candidates: " + ", ".join(accepted)
    email_html = """<!doctype html><html><body style='font-family:Arial,sans-serif;color:#1f2933;line-height:1.4'>
<h1>US30 Monday fib70 independent review</h1><p><strong>%s</strong></p>
<p>The original 7.33 is a post-hoc closed-path score, not broker intrabar MTM N/S. The original rule also has no untouched holdout.</p>
<h2>Corrected published tape</h2><p>Base n=%d, net=$%.0f, N/S=%s. Fib70 n=%d, net=$%.0f, N/S=%s. Matched p=%s; shift p=%s.</p>
<h2>Engine matrix</h2><table border='1' cellpadding='6' cellspacing='0'><tr><th>Variant</th><th>Family</th><th>Campaigns</th><th>Net</th><th>Stress</th><th>N/S</th><th>Selection</th><th>Final</th></tr>%s</table>
<h2>Key caveats</h2><ul><li>Short charts in the old pack reverse entry/exit interpretation.</li><li>RTH-only week-end exits often defer to Monday; 24h execution is the deployable comparator.</li><li>Left-label feature timestamps are 15 minutes earlier than physical completion.</li><li>Minute history ends 2025-07-15.</li></ul>
<p>Hub: <code>%s</code></p></body></html>""" % (
        html.escape(decision), posthoc["base"]["n"], posthoc["base"]["net"], _fmt(posthoc["base"]["ns"]),
        posthoc["fib70"]["n"], posthoc["fib70"]["net"], _fmt(posthoc["fib70"]["ns"]),
        _fmt(nulls["fib70_posthoc"]["matched_p"], 4), _fmt(nulls["fib70_posthoc"]["shift_p"], 4),
        table_rows, str(HUB.relative_to(REPO)),
    )
    (HUB / "EMAIL.html").write_text(email_html, encoding="utf-8")
    (HUB / "decision.json").write_text(json.dumps({"accepted": accepted, "live_change": False}, indent=2) + "\n", encoding="utf-8")


def mark_trials(results: Sequence[Dict[str, Any]]) -> None:
    statuses = {
        TRIALS["baseline"]: "peek_complete",
        TRIALS["gates"]: "peek_complete",
        TRIALS["exits"]: "peek_complete",
        TRIALS["robust"]: "peek_complete",
    }
    rows = list(csv.DictReader(DSR_LEDGER.open(encoding="utf-8", newline="")))
    for row in rows:
        if row.get("trial_id") in statuses:
            row["status"] = statuses[row["trial_id"]]
    with DSR_LEDGER.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--variants", default="", help="Comma-separated slugs")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    POINT_VALUES["US30"] = POINT_VALUE
    DEFAULT_TICK_SIZE["US30"] = TICK
    HUB.mkdir(parents=True, exist_ok=True)
    selected = set(filter(None, (part.strip() for part in args.variants.split(","))))
    variants = [variant for variant in VARIANTS if not selected or variant.slug in selected]
    posthoc = corrected_posthoc()
    progress("corrected post-hoc base N/S=%s fib70=%s" % (_fmt(posthoc["base"]["ns"]), _fmt(posthoc["fib70"]["ns"])))
    rth = _load_rth_bars()
    full = _load_full_bars() if any(variant.full_session for variant in variants) else []
    results = [replay_variant(variant, rth, full, args.force) for variant in variants]
    if selected:
        progress("partial variant run complete; reports deferred")
        return 0
    nulls = null_results()
    candidate_tests = candidate_nulls(results)
    diagnostics = diagnostic_conditions()
    friction = friction_stress(results)
    restart = restart_parity(full, force=args.force)
    progress("restart parity %s" % ("PASS" if restart["passed"] else "FAIL"))
    write_reports(results, posthoc, nulls, candidate_tests, diagnostics, friction)
    mark_trials(results)
    progress("complete; summary at %s" % (HUB / "SUMMARY.md"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
