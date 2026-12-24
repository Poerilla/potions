"""Opening-range displacement, then a touch of the 5-minute SMA150.

The New York opening range is the three left-labeled 5-minute bars in
[09:30, 09:45). When that range completes, its high and low are compared with
the SMA150 of 5-minute closes, including the bar that just closed. A long is
armed only when the whole range is above that average. A short is armed only
when the whole range is below it. If the average sits inside the range, the
day is skipped.

The entry is one contract (book S_0_0_1, the runner only) as a limit at the
SMA, rounded to the tick. The stop is ``stop_or_mult`` times the opening-range
width beyond the fill. There is no target. Whatever is still open is flattened
on the 15:50 bar, so the last five minutes carry the exit into the close.
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional

import pytz

from ..models import CancelIntent, FeatureSnapshot, OrderIntent, StrategyActions, new_id
from .base import StrategyContext, StrategyPlugin
from .features import feature_snapshot

NY = pytz.timezone("America/New_York")


class Sma150OrTouchStrategy(StrategyPlugin):
    strategy_type = "sma150_or_touch"
    version = "v1"

    def __init__(self, store, instance):
        super().__init__(store, instance)
        self.config = {
            "tick_size": 0.25,
            "entry_qty": 1,
            "stop_or_mult": 0.5,
            "sma_period": 150,
            "rth_start": "09:30",
            "or_end": "09:45",
            "or_bars": 3,
            "eod_cutoff": "15:50",
            "session_end": "16:00",
            "bar_minutes": 5,
        }
        try:
            self.config.update(json.loads(instance.config_json or "{}"))
        except json.JSONDecodeError:
            pass

    def on_bar_close(self, bar, context: StrategyContext) -> StrategyActions:
        tf = str(bar.timeframe or "").lower()
        if tf not in {"5m", "5min", "5minute"} or not bar.complete:
            return StrategyActions.empty()
        return self._on_5m(bar, context)

    def on_fill(self, fill, context: StrategyContext) -> StrategyActions:
        state = self._state()
        role = str(fill.reason or "")
        if role == "entry":
            direction = "Long" if fill.side == "buy" else "Short"
            width = float(state.get("or_width") or 0.0)
            mult = float(self.config["stop_or_mult"])
            risk = max(width * mult, float(self.config["tick_size"]))
            if direction == "Long":
                stop = _round_tick(float(fill.price) - risk, float(self.config["tick_size"]))
                stop = min(stop, float(fill.price) - float(self.config["tick_size"]))
            else:
                stop = _round_tick(float(fill.price) + risk, float(self.config["tick_size"]))
                stop = max(stop, float(fill.price) + float(self.config["tick_size"]))
            state["phase"] = "in_trade"
            state["entry_price"] = float(fill.price)
            state["stop"] = float(stop)
            state["active_trade_id"] = fill.trade_id
            state["direction"] = direction
            self._commit(state)
            return StrategyActions([self._stop_order(fill.trade_id, direction, stop, state)], [], [], [], [])

        if role in {"wide_stop", "eod_close"} and context.position_quantity == 0:
            state["phase"] = "done"
            state["active_trade_id"] = ""
            cancels = self._cancel_all(context)
            self._commit(state)
            return StrategyActions([], cancels, [], [], [])
        return StrategyActions.empty()

    def _on_5m(self, bar, context: StrategyContext) -> StrategyActions:
        dt = _parse_dt(bar.ts)
        t = dt.time()
        if time(17, 0) <= t < time(18, 0):
            return StrategyActions.empty()
        session = _session_day(dt)
        state = self._state()
        orders: List[OrderIntent] = []
        cancels: List[CancelIntent] = []
        features: List[FeatureSnapshot] = []

        if state.get("session_date") != session:
            if context.position_quantity != 0 or self._has_open_entry(context):
                cancels.extend(self._cancel_all(context))
                if context.position_quantity != 0:
                    orders.append(self._close_all(context, bar.ts))
                state["session_date"] = session
                state["phase"] = "flatten_roll"
                self._commit(state)
                return StrategyActions(orders, cancels, [], [], [], features)
            state["session_date"] = session
            state["phase"] = "feed"
            state["or_high"] = None
            state["or_low"] = None
            state["or_bars"] = 0
            state["decided"] = False
            state["direction"] = ""
            state["active_trade_id"] = ""

        self._push_close(state, float(bar.close))
        last = str(getattr(bar, "source", "") or "").endswith("session_last")
        # 18:00 is the next session, not the cash close. Flatten only in the
        # afternoon, or when this bar is the last one before a halt.
        eod = (self._time("eod_cutoff") <= t < time(17, 0)) or last
        if eod and (context.position_quantity != 0 or self._has_open_entry(context) or state.get("phase") == "armed"):
            cancels.extend(self._cancel_all(context))
            if context.position_quantity != 0:
                orders.append(self._close_all(context, _completion_ts(bar.ts, int(self.config["bar_minutes"]))))
            state["phase"] = "done"
            self._commit(state)
            return StrategyActions(orders, cancels, [], [], [], features)

        rth = self._time("rth_start")
        or_end = self._time("or_end")
        if t < rth or t >= time(18, 0) or state.get("decided"):
            return StrategyActions.empty()
        if t < or_end:
            hi = float(bar.high)
            lo = float(bar.low)
            state["or_high"] = hi if state.get("or_high") is None else max(float(state["or_high"]), hi)
            state["or_low"] = lo if state.get("or_low") is None else min(float(state["or_low"]), lo)
            state["or_bars"] = int(state.get("or_bars") or 0) + 1
            if t >= time(9, 40) and int(state["or_bars"]) >= int(self.config["or_bars"]):
                features.extend(self._decide(bar, state))
                pending = state.pop("_pending_order", None)
                if pending is not None:
                    orders.append(pending)
            return StrategyActions(orders, cancels, [], [], [], features)

        state["decided"] = True
        state["phase"] = "skip"
        features.append(self._decision_feature(bar, state, "incomplete_or"))
        return StrategyActions([], [], [], [], [], features)

    def _decide(self, bar, state: Dict[str, Any]) -> List[FeatureSnapshot]:
        state["decided"] = True
        sma = state.get("sma")
        oh = state.get("or_high")
        ol = state.get("or_low")
        if sma is None or oh is None or ol is None or float(oh) <= float(ol):
            state["phase"] = "skip"
            return [self._decision_feature(bar, state, "not_ready")]
        sma_f = float(sma)
        oh_f = float(oh)
        ol_f = float(ol)
        if ol_f > sma_f:
            side, direction = "buy", "Long"
            relation = "above"
        elif oh_f < sma_f:
            side, direction = "sell", "Short"
            relation = "below"
        else:
            state["phase"] = "skip"
            return [self._decision_feature(bar, state, "overlap")]
        limit = _round_tick(sma_f, float(self.config["tick_size"]))
        trade_id = self._new_trade_id(state)
        state.update(
            {
                "phase": "armed",
                "direction": direction,
                "relation": relation,
                "or_width": oh_f - ol_f,
                "limit_price": limit,
                "active_trade_id": trade_id,
                "sma_decision": sma_f,
            }
        )
        self._commit(state)
        state["_pending_order"] = self._entry_order(bar, trade_id, side, limit, state)
        return [self._decision_feature(bar, state, relation)]

    def _decision_feature(self, bar, state, relation: str) -> FeatureSnapshot:
        return feature_snapshot(
            self.instance,
            "sma150_or_decision",
            bar.ts,
            source="sma150_or_touch.5m",
            metadata={
                "relation": relation,
                "sma": state.get("sma"),
                "or_high": state.get("or_high"),
                "or_low": state.get("or_low"),
                "stop_or_mult": self.config["stop_or_mult"],
                "session": state.get("session_date"),
            },
        )

    def _entry_order(self, bar, trade_id: str, side: str, limit: float, state: Dict[str, Any]) -> OrderIntent:
        return OrderIntent.create(
            strategy_id=self.instance.strategy_id,
            trade_id=trade_id,
            instrument=self.instance.instrument,
            account_mode=self.instance.account_mode,
            side=side,
            order_type="limit",
            quantity=int(self.config["entry_qty"]),
            limit_price=float(limit),
            reason="entry",
            requires_verification=False,
            reduce_only=False,
            bracket_role="entry",
            live_after_ts=_completion_ts(bar.ts, int(self.config["bar_minutes"])),
            expires_after_ts=_session_expiry(str(state.get("session_date") or "")),
        )

    def _stop_order(self, trade_id: str, direction: str, stop: float, state: Dict[str, Any]) -> OrderIntent:
        return OrderIntent.create(
            strategy_id=self.instance.strategy_id,
            trade_id=trade_id,
            instrument=self.instance.instrument,
            account_mode=self.instance.account_mode,
            side="sell" if direction == "Long" else "buy",
            order_type="stop",
            quantity=int(self.config["entry_qty"]),
            stop_price=float(stop),
            reason="wide_stop",
            requires_verification=False,
            reduce_only=True,
            bracket_role="wide_stop",
            expires_after_ts=_session_expiry(str(state.get("session_date") or "")),
        )

    def _close_all(self, context: StrategyContext, ts: str) -> OrderIntent:
        return OrderIntent.create(
            strategy_id=self.instance.strategy_id,
            trade_id=str(self._state().get("active_trade_id") or new_id("trade")),
            instrument=self.instance.instrument,
            account_mode=self.instance.account_mode,
            side="sell" if context.position_quantity > 0 else "buy",
            order_type="market_close",
            quantity=abs(int(context.position_quantity)),
            reason="eod_close",
            requires_verification=False,
            reduce_only=True,
            bracket_role="eod_close",
            live_after_ts=ts,
        )

    def _push_close(self, state: Dict[str, Any], close: float) -> None:
        closes = list(state.get("closes") or [])
        closes.append(float(close))
        period = int(self.config["sma_period"])
        if len(closes) > period:
            closes = closes[-period:]
        state["closes"] = closes
        state["sma"] = (sum(closes) / float(period)) if len(closes) >= period else None

    def _state(self) -> Dict[str, Any]:
        if not self.state:
            self.state = {
                "session_date": "",
                "phase": "feed",
                "closes": [],
                "sma": None,
                "decided": False,
                "or_high": None,
                "or_low": None,
                "or_bars": 0,
            }
        return self.state

    def _commit(self, state: Dict[str, Any]) -> None:
        # The close window is only needed in memory. Keep the stored row small.
        stored = dict(state)
        stored.pop("closes", None)
        stored.pop("_pending_order", None)
        self.state = state
        self.store.put_state(self.instance.strategy_id, stored)

    def _new_trade_id(self, state: Dict[str, Any]) -> str:
        state["trade_seq"] = int(state.get("trade_seq") or 0) + 1
        return "%s_%s_%02d" % (self.instance.strategy_id, str(state.get("session_date", "")).replace("-", ""), state["trade_seq"])

    def _cancel_all(self, context: StrategyContext) -> List[CancelIntent]:
        return [CancelIntent(self.instance.strategy_id, order.broker_order_id, "sma150_or_done") for order in context.strategy_open_orders]

    def _has_open_entry(self, context: StrategyContext) -> bool:
        return any(not order.reduce_only for order in context.strategy_open_orders)

    def _time(self, key: str) -> time:
        hh, mm = str(self.config[key]).split(":")
        return time(int(hh), int(mm))


def _round_tick(price: float, tick: float) -> float:
    return round(float(price) / tick) * tick


def _parse_dt(ts: str) -> datetime:
    value = str(ts)
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return NY.localize(dt)
    return dt.astimezone(NY)


def _session_day(dt: datetime) -> str:
    day = dt.date()
    if dt.time() >= time(18, 0):
        day = day + timedelta(days=1)
    return day.isoformat()


def _completion_ts(ts: str, bar_minutes: int) -> str:
    dt = _parse_dt(ts) + timedelta(minutes=int(bar_minutes))
    return dt.astimezone(pytz.UTC).isoformat().replace("+00:00", "Z")


def _session_expiry(session: str) -> str:
    try:
        day = date.fromisoformat(session[:10])
    except ValueError:
        return session
    return NY.localize(datetime.combine(day, time(15, 55))).isoformat()
