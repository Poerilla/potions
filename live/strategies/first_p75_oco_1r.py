"""First same-day P75 candle → OCO stop entries @ range boundaries.

On 1m (RTH) bars:
- SuperTrend ATR(14)×3 + separate EWM ATR(14) for ``dev`` (hi/lo extreme vs ST),
  matching the MNQ 1m RTH P75 day charts.
- Expanding P75 of completed ST-leg peak ``dev`` (``min_legs``).
- Per-leg P75 latch (continuous across sessions; clears only on ST flip), matching charts.
- First *eligible* P75 of each NY session: arm entry
  (``live_after_ts`` = trigger bar so fills start next bar).
- Optional **v2b-style 15m ORB gate** (``orb_minutes=15``):
  build OR over ``[09:30, or_end)``, wait for first breakout, then only arm a
  P75 whose SuperTrend direction matches that break. Entry modes:
  - ``entry_mode=stop_oco`` (default): buy-stop @ high / sell-stop @ low
  - ``entry_mode=limit_pullback``: one-sided limit at the pullback edge
    (long → buy limit @ P75 low; short → sell limit @ P75 high)
- On fill: protective stop at the opposing boundary (``sl_r`` · R).
- Exit modes: ``rr`` / ``eod`` / ``scale_1_0_1`` as before.
- One campaign per session; cancel resting entries at RTH end; EOD flatten if open.
"""

from __future__ import annotations

import json
from datetime import time
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from ..models import Bar, CancelIntent, OrderIntent, StrategyActions, new_id
from .base import StrategyContext, StrategyPlugin

NY = "America/New_York"
RTH_END = time(15, 59)


class FirstP75Oco1rStrategy(StrategyPlugin):
    strategy_type = "first_p75_oco_1r"
    version = "v1"

    def __init__(self, store, instance):
        super().__init__(store, instance)
        self.config = {
            "timeframe": "1m",
            "atr_len": 14,
            "atr_mult": 3.0,
            "min_legs": 10,
            "qty": 1,
            "rth_only": True,
            "trade_start_date": "",  # YYYY-MM-DD; empty = arm from first ready day
            "flatten_rth_end": True,
            # rr | eod | scale_1_0_1
            #   rr: all qty TP at tp_r·R
            #   eod: stop-only runner → RTH flatten
            #   scale_1_0_1: 1 lot TP@tp_r (default 1R) + 1 lot runner to EOD
            "exit_mode": "rr",
            "tp_r": 1.0,
            # Stop distance in R from the broken edge (1.0 = opposing boundary; 0.5 = mid).
            "sl_r": 1.0,
            # v2b 15m ORB gate (0 = off). Classic window ends at 09:45.
            "orb_minutes": 0,
            "orb_end": "09:45",
            # stop_oco | limit_pullback (limit only used with orb gate / aligned side)
            "entry_mode": "stop_oco",
        }
        try:
            self.config.update(json.loads(instance.config_json or "{}"))
        except json.JSONDecodeError:
            pass

        # Incremental SuperTrend
        self._prev_close: Optional[float] = None
        self._st_atr: Optional[float] = None
        self._fu: Optional[float] = None
        self._fl: Optional[float] = None
        self._trend = 1
        self._st: Optional[float] = None
        self._bar_count = 0

        # Separate ATR for P75 deviation (matches chart script)
        self._dev_atr: Optional[float] = None
        self._dev_prev_close: Optional[float] = None

        # Causal leg peaks
        self._leg_peaks: List[float] = []
        self._cur_leg_max = 0.0
        self._leg_triggered = False
        self._last_dev = 0.0

        # Session bookkeeping
        self._session: str = ""

    def on_bar_close(self, bar: Bar, context: StrategyContext) -> StrategyActions:
        if not bar.complete:
            return StrategyActions.empty()
        cfg_tf = str(self.config.get("timeframe", "1m")).lower().replace("min", "m")
        bar_tf = str(bar.timeframe or "").lower().replace("min", "m")
        aliases = {
            "1m": {"1m", "m1", "1"},
            "5m": {"5m", "m5", "5"},
            "15m": {"15m", "m15", "15"},
        }
        allowed = aliases.get(cfg_tf, {cfg_tf})
        if bar_tf not in allowed and bar_tf.replace("m", "") not in {a.replace("m", "") for a in allowed}:
            return StrategyActions.empty()

        ts = pd.Timestamp(bar.ts)
        if ts.tzinfo is None:
            ts = ts.tz_localize(NY)
        else:
            ts = ts.tz_convert(NY)
        hm = ts.hour * 60 + ts.minute
        if bool(self.config.get("rth_only", True)):
            if hm < 9 * 60 + 30 or hm >= 16 * 60:
                return StrategyActions.empty()

        session = ts.strftime("%Y-%m-%d")
        state = self._state()
        actions = StrategyActions.empty()

        # New NY session → reset day flags; cancel leftover entry OCO from prior day.
        # Do NOT clear `_leg_triggered`: that latch is per ST-leg (same as charts).
        # Resetting it daily re-armed P75 on a continuing overnight leg (false open /
        # mid-leg fires before the chart's first same-day P75).
        if session != self._session:
            if self._session:
                actions = self._merge(actions, self._cancel_entry_orders(context, "new_session"))
            self._session = session
            state["session"] = session
            state["day_armed"] = False
            state["day_filled"] = False
            state["pending_trade_id"] = ""
            state["rng_lo"] = None
            state["rng_hi"] = None
            state["r_width"] = None
            state["or_high"] = None
            state["or_low"] = None
            state["or_finalized"] = False
            state["or_break"] = ""  # long | short | ""
            self._save_state(state)

        # Update ST + P75 (always, including warmup days)
        p75_fire = self._update_features(bar)
        state = self._update_orb(bar, ts, state)

        trade_start = str(self.config.get("trade_start_date") or "").strip()
        can_trade = (not trade_start) or (session >= trade_start)
        at_rth_end = bool(self.config.get("flatten_rth_end", True)) and ts.time() >= RTH_END
        orb_minutes = int(self.config.get("orb_minutes") or 0)
        entry_mode = str(self.config.get("entry_mode") or "stop_oco").strip().lower()

        # Arm signal: ungated uses first per-leg P75 latch; ORB gate uses first
        # post-break bar whose extension is ≥ P75 with ST matching the break
        # (may re-touch the same continuing leg after the OR break).
        if orb_minutes > 0:
            side = self._eligible_entry_side(state)
            want_arm = side in {"long", "short"} and self._dev_ge_p75()
        else:
            side = ""
            want_arm = bool(p75_fire)

        # Arm first eligible P75. Skip at RTH end (overnight leftover arm bug).
        if (
            can_trade
            and want_arm
            and not at_rth_end
            and not bool(state.get("day_armed"))
            and not bool(state.get("day_filled"))
            and context.position_quantity == 0
            and not self._has_entry_orders(context)
        ):
            rng_lo = float(bar.low)
            rng_hi = float(bar.high)
            r_width = rng_hi - rng_lo
            if r_width > 0:
                trade_id = self._next_trade_id(state)
                state["day_armed"] = True
                state["pending_trade_id"] = trade_id
                state["rng_lo"] = rng_lo
                state["rng_hi"] = rng_hi
                state["r_width"] = r_width
                state["active_trade_id"] = ""
                state["entry_side_pref"] = side
                self._save_state(state)
                if orb_minutes > 0 and entry_mode in {"limit_pullback", "limit", "limit_aligned"}:
                    intents = self._entry_limit_aligned(trade_id, side, rng_lo, rng_hi, bar.ts)
                elif orb_minutes > 0 and entry_mode == "stop_one":
                    intents = self._entry_stop_one(trade_id, side, rng_lo, rng_hi, bar.ts)
                else:
                    intents = self._entry_oco(trade_id, rng_lo, rng_hi, bar.ts)
                if intents:
                    actions = self._merge(actions, StrategyActions(intents, [], [], [], []))

        # RTH end: cancel resting entries; flatten open risk
        if at_rth_end:
            actions = self._merge(actions, self._cancel_entry_orders(context, "rth_end"))
            if context.position_quantity != 0:
                actions = self._merge(actions, self._flatten(context, bar.ts, "rth_end_flat"))

        return actions

    def on_fill(self, fill, context: StrategyContext) -> StrategyActions:
        state = self._state()
        # PaperBroker records fill.reason from bracket_role ("entry"), not the intent reason.
        reason = str(fill.reason or "")
        is_entry = reason == "entry" or reason.endswith("_oco_entry")
        if is_entry and context.position_quantity != 0:
            rng_lo = float(state.get("rng_lo") or 0.0)
            rng_hi = float(state.get("rng_hi") or 0.0)
            r_width = float(state.get("r_width") or (rng_hi - rng_lo))
            if r_width <= 0 or rng_hi <= rng_lo:
                return StrategyActions.empty()
            state["day_filled"] = True
            state["pending_trade_id"] = ""
            state["active_trade_id"] = fill.trade_id
            state["entry_side"] = fill.side
            self._save_state(state)

            long_entry = fill.side == "buy"
            exit_side = "sell" if long_entry else "buy"
            sl_r = float(self.config.get("sl_r") or 1.0)
            # Risk from broken edge: sl_r=1 → opposing boundary; sl_r=0.5 → mid.
            if long_entry:
                sl = rng_hi - sl_r * r_width
            else:
                sl = rng_lo + sl_r * r_width
            exit_mode = str(self.config.get("exit_mode") or "rr").strip().lower()
            tp_r = float(self.config.get("tp_r") or 1.0)
            qty = int(fill.quantity)
            orders: List[OrderIntent] = []

            def _stop(q: int, oco: str = "") -> OrderIntent:
                return OrderIntent.create(
                    strategy_id=self.instance.strategy_id,
                    trade_id=fill.trade_id,
                    instrument=self.instance.instrument,
                    account_mode=self.instance.account_mode,
                    side=exit_side,
                    order_type="stop",
                    quantity=q,
                    stop_price=sl,
                    reason=f"stop_{sl_r:g}r",
                    requires_verification=False,
                    reduce_only=True,
                    bracket_role="stop",
                    live_after_ts=fill.ts,
                    oco_group=oco,
                )

            def _target(q: int, mult: float, oco: str) -> OrderIntent:
                tp = (rng_hi + mult * r_width) if long_entry else (rng_lo - mult * r_width)
                return OrderIntent.create(
                    strategy_id=self.instance.strategy_id,
                    trade_id=fill.trade_id,
                    instrument=self.instance.instrument,
                    account_mode=self.instance.account_mode,
                    side=exit_side,
                    order_type="limit",
                    quantity=q,
                    limit_price=tp,
                    reason=f"target_{mult:g}r",
                    requires_verification=False,
                    reduce_only=True,
                    bracket_role="target",
                    live_after_ts=fill.ts,
                    oco_group=oco,
                )

            if exit_mode == "eod":
                orders.append(_stop(qty))
            elif exit_mode in {"scale_1_0_1", "1_0_1"}:
                # 1 lot scales at tp_r (default 1R); 1 lot runner to EOD. Both risk sl_r.
                tp_qty = 1
                run_qty = max(1, qty - tp_qty)
                oco1 = f"{fill.trade_id}_u1"
                orders.append(_stop(tp_qty, oco1))
                orders.append(_target(tp_qty, tp_r if tp_r > 0 else 1.0, oco1))
                orders.append(_stop(run_qty))  # runner: stop only
            else:
                oco = f"{fill.trade_id}_exit"
                orders.append(_stop(qty, oco))
                orders.append(_target(qty, tp_r, oco))
            return StrategyActions(orders, [], [], [], [])

        if context.position_quantity == 0:
            state["active_trade_id"] = ""
            self._save_state(state)
        return StrategyActions.empty()

    # ------------------------------------------------------------------ helpers

    def _update_features(self, bar: Bar) -> bool:
        """Update ST + expanding P75. Return True if this bar is the P75 trigger."""
        h, l, c = float(bar.high), float(bar.low), float(bar.close)
        atr_len = int(self.config["atr_len"])
        mult = float(self.config["atr_mult"])
        alpha = 1.0 / float(atr_len)

        # --- SuperTrend (same recurrence as DailyP75RangeV2b) ---
        if self._prev_close is None:
            tr_st = h - l
        else:
            tr_st = max(h - l, abs(h - self._prev_close), abs(l - self._prev_close))
        self._st_atr = tr_st if self._st_atr is None else alpha * tr_st + (1.0 - alpha) * self._st_atr
        hl2 = 0.5 * (h + l)
        bu = hl2 + mult * self._st_atr
        bl = hl2 - mult * self._st_atr
        prev_trend = self._trend
        if self._fu is None or self._fl is None:
            self._fu = bu
            self._fl = bl
            self._trend = 1
        else:
            pc = float(self._prev_close)
            if bu < self._fu or pc > self._fu:
                self._fu = bu
            if bl > self._fl or pc < self._fl:
                self._fl = bl
            if self._trend == 1 and c < self._fl:
                self._trend = -1
            elif self._trend == -1 and c > self._fu:
                self._trend = 1
        self._prev_close = c
        self._bar_count += 1
        self._st = self._fl if self._trend == 1 else self._fu

        # --- Deviation ATR (chart-style separate EWM) ---
        if self._dev_prev_close is None:
            tr_d = h - l
        else:
            tr_d = max(h - l, abs(h - self._dev_prev_close), abs(l - self._dev_prev_close))
        self._dev_atr = tr_d if self._dev_atr is None else alpha * tr_d + (1.0 - alpha) * self._dev_atr
        self._dev_prev_close = c

        if self._bar_count < atr_len or self._st is None or not self._dev_atr or self._dev_atr <= 0:
            return False

        # Leg flip → archive peak, clear per-leg trigger latch
        if self._trend != prev_trend and self._bar_count > atr_len:
            if self._cur_leg_max > 0:
                self._leg_peaks.append(self._cur_leg_max)
            self._cur_leg_max = 0.0
            self._leg_triggered = False

        # Extreme-of-bar deviation vs ST (matches day-chart attach_st_p75)
        if self._trend == 1:
            dev = (h - float(self._st)) / float(self._dev_atr)
        else:
            dev = (float(self._st) - l) / float(self._dev_atr)
        self._last_dev = float(dev)
        if dev > self._cur_leg_max:
            self._cur_leg_max = float(dev)

        min_legs = int(self.config.get("min_legs") or 10)
        if len(self._leg_peaks) < min_legs:
            return False
        p75 = float(np.percentile(self._leg_peaks, 75))
        if (not self._leg_triggered) and dev >= p75:
            self._leg_triggered = True
            return True
        return False

    def _dev_ge_p75(self) -> bool:
        """True when current-bar ST deviation is ≥ expanding P75 (enough legs)."""
        if self._st is None or not self._dev_atr or self._dev_atr <= 0:
            return False
        min_legs = int(self.config.get("min_legs") or 10)
        if len(self._leg_peaks) < min_legs:
            return False
        # Use last computed _cur_leg_max / need bar extremes — stored after _update_features
        p75 = float(np.percentile(self._leg_peaks, 75))
        return float(self._cur_leg_max) >= p75 and self._last_dev >= p75

    def _orb_end_hm(self) -> int:
        raw = str(self.config.get("orb_end") or "09:45").strip()
        try:
            hh, mm = raw.split(":")
            return int(hh) * 60 + int(mm)
        except Exception:
            return 9 * 60 + 45

    def _update_orb(self, bar: Bar, ts: pd.Timestamp, state: Dict[str, Any]) -> Dict[str, Any]:
        """Accumulate 15m OR and latch first breakout direction (v2b-style)."""
        orb_minutes = int(self.config.get("orb_minutes") or 0)
        if orb_minutes <= 0:
            return state
        hm = ts.hour * 60 + ts.minute
        or_end = self._orb_end_hm()
        h, l = float(bar.high), float(bar.low)
        # Build OR on bars with left edge in [09:30, or_end)
        if hm < or_end:
            state["or_high"] = h if state.get("or_high") is None else max(float(state["or_high"]), h)
            state["or_low"] = l if state.get("or_low") is None else min(float(state["or_low"]), l)
            self._save_state(state)
            return state
        if not bool(state.get("or_finalized")):
            if state.get("or_high") is not None and state.get("or_low") is not None:
                if float(state["or_high"]) > float(state["or_low"]):
                    state["or_finalized"] = True
                    self._save_state(state)
        if bool(state.get("or_finalized")) and not str(state.get("or_break") or ""):
            oh, ol = float(state["or_high"]), float(state["or_low"])
            # First break wins (causal on completed bar extremes).
            long_brk = h > oh
            short_brk = l < ol
            if long_brk and not short_brk:
                state["or_break"] = "long"
            elif short_brk and not long_brk:
                state["or_break"] = "short"
            elif long_brk and short_brk:
                # Both sides pierced same bar: use close vs mid.
                mid = 0.5 * (oh + ol)
                state["or_break"] = "long" if float(bar.close) >= mid else "short"
            if state.get("or_break"):
                self._save_state(state)
        return state

    def _eligible_entry_side(self, state: Dict[str, Any]) -> Optional[str]:
        """OR breakout side must match current SuperTrend direction."""
        if not bool(state.get("or_finalized")):
            return None
        brk = str(state.get("or_break") or "")
        if brk not in {"long", "short"}:
            return None
        # ST trend: +1 bull → long P75 extremes; -1 bear → short
        if brk == "long" and self._trend == 1:
            return "long"
        if brk == "short" and self._trend == -1:
            return "short"
        return None

    def _entry_qty(self) -> int:
        exit_mode = str(self.config.get("exit_mode") or "rr").strip().lower()
        if exit_mode in {"scale_1_0_1", "1_0_1"}:
            return max(2, int(self.config.get("qty") or 2))
        return int(self.config.get("qty") or 1)

    def _entry_oco(self, trade_id: str, rng_lo: float, rng_hi: float, ts: str) -> List[OrderIntent]:
        qty = self._entry_qty()
        oco = f"{trade_id}_entry_oco"
        common = dict(
            strategy_id=self.instance.strategy_id,
            trade_id=trade_id,
            instrument=self.instance.instrument,
            account_mode=self.instance.account_mode,
            order_type="stop",
            quantity=qty,
            requires_verification=True,
            bracket_role="entry",
            oco_group=oco,
            live_after_ts=ts,
        )
        return [
            OrderIntent.create(**common, side="buy", stop_price=rng_hi, reason="long_oco_entry"),
            OrderIntent.create(**common, side="sell", stop_price=rng_lo, reason="short_oco_entry"),
        ]

    def _entry_limit_aligned(
        self, trade_id: str, side: str, rng_lo: float, rng_hi: float, ts: str
    ) -> List[OrderIntent]:
        """Pullback limit: long buys P75 low; short sells P75 high."""
        qty = self._entry_qty()
        common = dict(
            strategy_id=self.instance.strategy_id,
            trade_id=trade_id,
            instrument=self.instance.instrument,
            account_mode=self.instance.account_mode,
            order_type="limit",
            quantity=qty,
            requires_verification=True,
            bracket_role="entry",
            live_after_ts=ts,
        )
        if side == "long":
            return [OrderIntent.create(**common, side="buy", limit_price=rng_lo, reason="long_limit_entry")]
        if side == "short":
            return [OrderIntent.create(**common, side="sell", limit_price=rng_hi, reason="short_limit_entry")]
        return []

    def _entry_stop_one(
        self, trade_id: str, side: str, rng_lo: float, rng_hi: float, ts: str
    ) -> List[OrderIntent]:
        qty = self._entry_qty()
        common = dict(
            strategy_id=self.instance.strategy_id,
            trade_id=trade_id,
            instrument=self.instance.instrument,
            account_mode=self.instance.account_mode,
            order_type="stop",
            quantity=qty,
            requires_verification=True,
            bracket_role="entry",
            live_after_ts=ts,
        )
        if side == "long":
            return [OrderIntent.create(**common, side="buy", stop_price=rng_hi, reason="long_stop_entry")]
        if side == "short":
            return [OrderIntent.create(**common, side="sell", stop_price=rng_lo, reason="short_stop_entry")]
        return []

    def _is_entry_order(self, o) -> bool:
        if o.reduce_only:
            return False
        reason = str(o.reason or "")
        return (
            reason.endswith("_oco_entry")
            or reason.endswith("_limit_entry")
            or reason.endswith("_stop_entry")
            or "oco_entry" in reason
        )

    def _has_entry_orders(self, context: StrategyContext) -> bool:
        return any(self._is_entry_order(o) for o in context.strategy_open_orders)

    def _cancel_entry_orders(self, context: StrategyContext, why: str) -> StrategyActions:
        cancels: List[CancelIntent] = []
        for o in context.strategy_open_orders:
            if self._is_entry_order(o):
                cancels.append(CancelIntent(self.instance.strategy_id, o.broker_order_id, why))
        state = self._state()
        if cancels:
            state["pending_trade_id"] = ""
            self._save_state(state)
        return StrategyActions([], cancels, [], [], []) if cancels else StrategyActions.empty()

    def _flatten(self, context: StrategyContext, ts: str, reason: str) -> StrategyActions:
        qty = abs(context.position_quantity)
        if qty <= 0:
            return StrategyActions.empty()
        side = "sell" if context.position_quantity > 0 else "buy"
        trade_id = str(self._state().get("active_trade_id") or new_id("trade"))
        # Cancel resting exit brackets first
        cancels = [
            CancelIntent(self.instance.strategy_id, o.broker_order_id, reason)
            for o in context.strategy_open_orders
            if o.reduce_only
        ]
        order = OrderIntent.create(
            strategy_id=self.instance.strategy_id,
            trade_id=trade_id,
            instrument=self.instance.instrument,
            account_mode=self.instance.account_mode,
            side=side,
            order_type="market",
            quantity=qty,
            reason=reason,
            requires_verification=False,
            reduce_only=True,
            bracket_role="close",
            live_after_ts=ts,
        )
        return StrategyActions([order], cancels, [], [], [])

    @staticmethod
    def _merge(a: StrategyActions, b: StrategyActions) -> StrategyActions:
        if b is None or (
            not b.order_intents
            and not b.cancel_intents
            and not b.modify_intents
            and not b.alerts
            and not b.level_updates
        ):
            return a
        return StrategyActions(
            list(a.order_intents) + list(b.order_intents),
            list(a.cancel_intents) + list(b.cancel_intents),
            list(a.modify_intents) + list(b.modify_intents),
            list(a.level_updates) + list(b.level_updates),
            list(a.alerts) + list(b.alerts),
        )

    def _state(self) -> Dict[str, Any]:
        s = dict(self.state or {})
        s.setdefault("trade_seq", 0)
        s.setdefault("pending_trade_id", "")
        s.setdefault("active_trade_id", "")
        s.setdefault("day_armed", False)
        s.setdefault("day_filled", False)
        s.setdefault("session", "")
        return s

    def _save_state(self, s: Dict[str, Any]) -> None:
        self.state = s
        self.save_state()

    def _next_trade_id(self, s: Dict[str, Any]) -> str:
        seq = int(s.get("trade_seq") or 0) + 1
        s["trade_seq"] = seq
        return f"{self.instance.strategy_id}_{seq:05d}"
