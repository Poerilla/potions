"""3-minute SuperTrend session trend (ride / break).

Assumptions (research book):
- Signal TF ``3m``, ATR SuperTrend 14 × 3.0 (EWM-style incremental, same family
  as ``intraday_st_dca`` / wick-retest).
- After ``entry_start`` (NY): if flat, **ride** the current ST direction once,
  then allow **re-entry on ST flip** (break) until ``entry_cutoff``.
- Protective **resting stop** at the live SuperTrend level (wick can fill).
- Flatten on ST flip against the position, or at ``eod_cutoff`` (cash close).
- One contract; continuous ST across the Globex tape (driver feeds ETH+RTH).
"""

from __future__ import annotations

import json
from datetime import time
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from ..models import Bar, CancelIntent, OrderIntent, StrategyActions
from .base import StrategyContext, StrategyPlugin


class St3mSessionTrendStrategy(StrategyPlugin):
    strategy_type = "st3m_session_trend"
    version = "v1"

    def __init__(self, store, instance):
        super().__init__(store, instance)
        self.config = {
            "timeframe": "3m",
            "atr_len": 14,
            "atr_mult": 3.0,
            "tick_size": 0.25,
            "entry_qty": 1,
            "entry_start": "08:00",
            "entry_cutoff": "15:45",
            "eod_cutoff": "15:57",
            "max_trades_per_day": 8,
            "ride_at_open": True,
            "allow_flip_reentry": True,
        }
        try:
            self.config.update(json.loads(instance.config_json or "{}"))
        except json.JSONDecodeError:
            pass

        self._bars: List[Bar] = []
        self._trs: List[float] = []
        self._atr: Optional[float] = None
        self._final_upper: Optional[float] = None
        self._final_lower: Optional[float] = None
        self._trend = 1  # 1 long / -1 short
        self._st: Optional[float] = None
        self._ready = False
        self._day_key = ""

    def on_bar_close(self, bar: Bar, context: StrategyContext) -> StrategyActions:
        if bar.timeframe != str(self.config["timeframe"]) or not bar.complete:
            return StrategyActions.empty()

        day = self._session_date(bar.ts)
        if day != self._day_key:
            self._roll_day(day)

        prev_trend = self._trend
        st_level, trend, flipped = self._update_supertrend(bar)
        state = self._state()
        orders: List[OrderIntent] = []
        cancels: List[CancelIntent] = []
        qty = int(context.position_quantity)

        # --- EOD flatten ---
        if qty != 0 and self._is_eod(bar.ts):
            cancels.extend(self._cancel_stops(context, "eod_flat"))
            orders.append(self._flatten(context, bar.ts, "eod_flat"))
            state["close_pending"] = "eod_flat"
            self._save_state(state)
            return StrategyActions(orders, cancels, [], [], [])

        # --- Manage open position ---
        if qty != 0:
            side = "long" if qty > 0 else "short"
            against = (side == "long" and trend == -1) or (side == "short" and trend == 1)
            if against and flipped:
                cancels.extend(self._cancel_stops(context, "st_flip"))
                orders.append(self._flatten(context, bar.ts, "st_flip"))
                state["close_pending"] = "st_flip"
                # Arm opposite ride on the next bar (new trend already confirmed).
                if bool(self.config.get("allow_flip_reentry")):
                    state["armed_side"] = "long" if trend == 1 else "short"
                self._save_state(state)
                return StrategyActions(orders, cancels, [], [], [])

            if st_level is not None:
                cancels.extend(self._cancel_stops(context, "refresh_trail"))
                orders.append(
                    OrderIntent.create(
                        strategy_id=self.instance.strategy_id,
                        trade_id=state.get("active_trade_id") or self.instance.strategy_id,
                        instrument=self.instance.instrument,
                        account_mode=self.instance.account_mode,
                        side="sell" if qty > 0 else "buy",
                        order_type="stop",
                        quantity=abs(qty),
                        stop_price=float(st_level),
                        reason="protective_stop",
                        requires_verification=False,
                        reduce_only=True,
                        bracket_role="stop",
                        live_after_ts=bar.ts,
                    )
                )
            state["active_side"] = side
            self._save_state(state)
            return StrategyActions(orders, cancels, [], [], [])

        # Flat — clear close_pending after flatten fill path
        if state.get("close_pending"):
            state["close_pending"] = ""
            self._save_state(state)

        if not self._ready or st_level is None:
            return StrategyActions.empty()
        if not self._in_entry_window(bar.ts):
            return StrategyActions.empty()
        if int(state.get("trades_today") or 0) >= int(self.config["max_trades_per_day"]):
            return StrategyActions.empty()
        if state.get("pending_entry_trade_id"):
            return StrategyActions.empty()

        side: Optional[str] = None
        style = "entry"
        ride_done = bool(state.get("rode_today"))
        armed = str(state.get("armed_side") or "")
        if armed in {"long", "short"}:
            side = armed
            style = "break"
            state["armed_side"] = ""
        elif bool(self.config.get("ride_at_open")) and not ride_done:
            side = "long" if trend == 1 else "short"
            style = "ride"
        elif bool(self.config.get("allow_flip_reentry")) and flipped:
            # Enter the *new* trend after a break (same bar, already flat)
            side = "long" if trend == 1 else "short"
            style = "break"
        if side is None:
            return StrategyActions.empty()

        trade_id = self._next_trade_id(state)
        state["pending_entry_trade_id"] = trade_id
        state["pending_side"] = side
        state["pending_style"] = style
        if style == "ride":
            state["rode_today"] = True
        qty_e = int(self.config["entry_qty"])
        # Fill reason must be "entry" for units_from_live_fills matching.
        orders.append(
            OrderIntent.create(
                strategy_id=self.instance.strategy_id,
                trade_id=trade_id,
                instrument=self.instance.instrument,
                account_mode=self.instance.account_mode,
                side="buy" if side == "long" else "sell",
                order_type="market",
                quantity=qty_e,
                reason="entry",
                requires_verification=False,
                bracket_role="entry",
                bracket_stop_price=float(st_level),
                live_after_ts=bar.ts,
            )
        )
        self._save_state(state)
        return StrategyActions(orders, cancels, [], [], [])

    def on_fill(self, fill, context: StrategyContext) -> StrategyActions:
        state = self._state()
        if fill.reason == "entry":
            state["active_trade_id"] = fill.trade_id
            state["active_side"] = state.get("pending_side") or (
                "long" if fill.side == "buy" else "short"
            )
            state["pending_entry_trade_id"] = ""
            state["pending_side"] = ""
            state["close_pending"] = ""
            self._save_state(state)
        elif fill.reason in {
            "protective_stop",
            "stop",
            "st_flip",
            "eod_flat",
            "close",
            "market_close",
        }:
            if context.position_quantity == 0:
                state["active_trade_id"] = ""
                state["active_side"] = ""
                state["close_pending"] = ""
                state["trades_today"] = int(state.get("trades_today") or 0) + 1
                state["pending_entry_trade_id"] = ""
                self._save_state(state)
        return StrategyActions.empty()

    # --- SuperTrend ---

    def _update_supertrend(self, bar: Bar) -> Tuple[Optional[float], int, bool]:
        prev_close = self._bars[-1].close if self._bars else None
        tr = max(
            bar.high - bar.low,
            abs(bar.high - prev_close) if prev_close is not None else bar.high - bar.low,
            abs(bar.low - prev_close) if prev_close is not None else bar.high - bar.low,
        )
        self._trs.append(float(tr))
        atr_len = int(self.config["atr_len"])
        atr_mult = float(self.config["atr_mult"])
        idx = len(self._bars)
        self._bars.append(bar)
        prev_trend = self._trend

        if len(self._trs) < atr_len:
            return None, self._trend, False

        if self._atr is None:
            self._atr = sum(self._trs[:atr_len]) / float(atr_len)
        else:
            self._atr = (self._atr * (atr_len - 1) + tr) / float(atr_len)

        hl2 = (bar.high + bar.low) / 2.0
        basic_upper = hl2 + atr_mult * float(self._atr)
        basic_lower = hl2 - atr_mult * float(self._atr)

        if self._final_upper is None or idx == atr_len - 1:
            self._final_upper = basic_upper
            self._final_lower = basic_lower
            self._trend = 1 if bar.close >= hl2 else -1
            self._ready = True
        else:
            prev_bar = self._bars[-2]
            assert self._final_upper is not None and self._final_lower is not None
            if basic_upper < self._final_upper or prev_bar.close > self._final_upper:
                self._final_upper = basic_upper
            if basic_lower > self._final_lower or prev_bar.close < self._final_lower:
                self._final_lower = basic_lower
            if self._trend == 1 and bar.close < float(self._final_lower):
                self._trend = -1
            elif self._trend == -1 and bar.close > float(self._final_upper):
                self._trend = 1

        self._st = float(self._final_lower) if self._trend == 1 else float(self._final_upper)
        flipped = self._ready and (self._trend != prev_trend) and idx >= atr_len
        return self._st, self._trend, flipped

    # --- helpers ---

    def _flatten(self, context: StrategyContext, ts: str, reason: str) -> OrderIntent:
        return OrderIntent.create(
            strategy_id=self.instance.strategy_id,
            trade_id=self._state().get("active_trade_id") or self.instance.strategy_id,
            instrument=self.instance.instrument,
            account_mode=self.instance.account_mode,
            side="sell" if context.position_quantity > 0 else "buy",
            order_type="market",
            quantity=abs(context.position_quantity),
            reason=reason,
            requires_verification=False,
            reduce_only=True,
            bracket_role="close",
            live_after_ts=ts,
        )

    def _cancel_stops(self, context: StrategyContext, reason: str) -> List[CancelIntent]:
        return [
            CancelIntent(self.instance.strategy_id, order.broker_order_id, reason)
            for order in context.strategy_open_orders
            if order.reduce_only
        ]

    def _state(self) -> Dict[str, Any]:
        state: Dict[str, Any] = dict(self.state or {})
        state.setdefault("trade_seq", 0)
        state.setdefault("trades_today", 0)
        state.setdefault("rode_today", False)
        state.setdefault("armed_side", "")
        state.setdefault("pending_entry_trade_id", "")
        state.setdefault("active_trade_id", "")
        return state

    def _save_state(self, state: Dict[str, Any]) -> None:
        self.state = state
        self.save_state()

    def _next_trade_id(self, state: Dict[str, Any]) -> str:
        seq = int(state.get("trade_seq") or 0) + 1
        state["trade_seq"] = seq
        return "%s_%05d" % (self.instance.strategy_id, seq)

    def _roll_day(self, day: str) -> None:
        self._day_key = day
        state = self._state()
        state["trades_today"] = 0
        state["rode_today"] = False
        state["armed_side"] = ""
        state["session"] = day
        self._save_state(state)

    def _session_date(self, ts: str) -> str:
        # CME session date: times >= 18:00 ET belong to next calendar trading day label
        t = pd.Timestamp(ts).tz_convert("America/New_York")
        if t.time() >= time(18, 0):
            return (t + pd.Timedelta(days=1)).date().isoformat()
        return t.date().isoformat()

    def _time_et(self, ts: str) -> time:
        return pd.Timestamp(ts).tz_convert("America/New_York").time()

    def _parse_time(self, value: str) -> time:
        hour, minute = str(value).split(":")[:2]
        return time(int(hour), int(minute))

    def _in_entry_window(self, ts: str) -> bool:
        t = self._time_et(ts)
        return self._parse_time(str(self.config["entry_start"])) <= t <= self._parse_time(
            str(self.config["entry_cutoff"])
        )

    def _is_eod(self, ts: str) -> bool:
        return self._time_et(ts) >= self._parse_time(str(self.config["eod_cutoff"]))
