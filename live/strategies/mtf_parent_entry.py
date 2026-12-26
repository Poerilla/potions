"""Research plugin: frozen HTF parent opportunity + LTF catalog entry.

Hourly P75 parent is rebuilt from completed execution bars. Optional
``parent=daily_p75`` rebuilds NY-calendar daily bars from the same M1 tape
and completes a day at 23:59 NY or on the next calendar-date jump. Optional
``parent=h4_p75`` rebuilds the banked NAS100 4-hour grid, starts at 01/05/09/13/17/21 UTC,
and completes a bucket at its last minute or on the next bucket jump. Pattern
events are read from a precomputed causal cache aligned to the same tape.
Fills occur only after ``live_after_ts``. Research only; not wired to demos.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from ..models import Bar, CancelIntent, OrderIntent, StrategyActions
from ..mtf_entry.cache import load_pattern_block
from ..mtf_entry.p75 import P75Book
from .base import StrategyContext, StrategyPlugin

NY = "America/New_York"
E2_PATTERNS = {
    "fvg_retest",
    "ob_retest",
    "ote_retest",
    "fib_retrace",
    "ema_pullback",
    "ema_pullback_long",
    "vwap_reclaim",
    "nested_p75",
    "boundary_reclaim",
    "prior_day_reclaim",
    "supertrend_flip",
    "kama_flip",
    "kama_flip_long",
}
E3_PATTERNS = {
    "nr7_breakout",
    "inside_bar_breakout",
    "donchian_breakout",
    "opening_range_breakout",
    "rectangle_breakout",
    "bos",
}


class MtfParentEntryStrategy(StrategyPlugin):
    strategy_type = "mtf_parent_entry"
    version = "v1"

    def __init__(self, store, instance):
        super().__init__(store, instance)
        self.config = {
            "parent": "hourly_p75",
            "exec_timeframe": "1m",
            "pattern_id": "",
            "entry_model": "E0",
            "risk_model": "R0",
            "sides": "both",
            "max_trades_per_range": 1,
            "qty": 1,
            "tick": 0.05,
            "min_stop_ticks": 2,
            "pattern_cache": "",
            "opportunity_log": "",
            "lag_ma_kind": "ema",
            "lag_ma_n": 300,
            "h1_ema_n": 100,
            "stop_frac": 1.0,
            "reentry_after_stop": False,
            "delay_mode": "",
            "penetration_frac": 0.0,
            "delay_minutes": 0,
            "risk_budget_units": 0,
            "max_qty": 20,
            "scale_adds": "",
            "scale_budget_units": 0,
            "cancel_if_target_before_entry": False,
            "split_stop_fracs": "",
        }
        try:
            self.config.update(json.loads(instance.config_json or "{}"))
        except json.JSONDecodeError:
            pass
        self._p75 = P75Book()
        self._i = -1
        self._hour_key = None
        self._h_o = self._h_h = self._h_l = self._h_c = None
        self._h_v = 0.0
        self._h_last_ts = ""
        self._entry_hour_key = None
        self._entry_h_c = None
        self._entry_h_last_ts = ""
        self._h1_ema = None
        self._h1_ema_n_seen = 0
        self._h1_last_close = None
        self._h1_last_complete_ts = ""
        self._parent = str(self.config.get("parent") or "hourly_p75")
        self._range_seq = 0
        self._trades_this_range = 0
        self._opp_side = ""
        self._opp_id = ""
        self._rng_lo = None
        self._rng_hi = None
        self._orig_stop = None
        self._orig_target = None
        self._pending_flatten = False
        self._ema300 = None
        self._ema300_n = 0
        self._sma_buf: List[float] = []
        self._sma_sum = 0.0
        self._lag_wait_closed = False
        self._reentry_ready = False
        self._reentry_after_ts = ""
        self._arm_ts = ""
        self._delay_closed = False
        self._adds_done: List[float] = []
        self._entry_fill_ts = ""
        self._attempt_stopped = False
        self._cache = None
        cache_path = str(self.config.get("pattern_cache") or "")
        pattern_id = str(self.config.get("pattern_id") or "")
        if cache_path and pattern_id and pattern_id not in {"boundary_reclaim", "ema300_lag", "h1_ema_lag"}:
            self._cache = {pattern_id: load_pattern_block(Path(cache_path), pattern_id)}
        self._log_path = str(self.config.get("opportunity_log") or "")
        if self._log_path:
            p = Path(self._log_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            if not p.exists():
                p.write_text(
                    "event,opp_id,range_seq,side,ts,pattern,entry_model,risk_model,price,stop,target,reason\n",
                    encoding="utf-8",
                )

    def _log(self, **row: Any) -> None:
        if not self._log_path:
            return
        line = ",".join(
            str(row.get(k, "")).replace(",", ";")
            for k in (
                "event",
                "opp_id",
                "range_seq",
                "side",
                "ts",
                "pattern",
                "entry_model",
                "risk_model",
                "price",
                "stop",
                "target",
                "reason",
            )
        )
        with open(self._log_path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def _working_entry(self, context: StrategyContext):
        for order in context.strategy_open_orders:
            if str(order.reason) == "entry" or str(getattr(order, "bracket_role", "")) == "entry":
                return order
        return None

    def _complete_hour(self, bar: Bar) -> Dict[str, Any]:
        feat = self._p75.update(float(self._h_h), float(self._h_l), float(self._h_c))
        feat["hour_close_ts"] = self._h_last_ts
        feat["hour_close"] = float(self._h_c)
        return feat

    def _parent_bucket(self, ts: pd.Timestamp) -> Tuple[Any, bool]:
        if self._parent == "daily_p75":
            return ts.normalize(), bool(ts.hour == 23 and ts.minute == 59)
        if self._parent == "h4_p75":
            utc = ts.tz_convert("UTC")
            hour = int(utc.hour)
            if hour == 0:
                start = utc.normalize() - pd.Timedelta(days=1) + pd.Timedelta(hours=21)
            else:
                start_hour = ((hour - 1) // 4) * 4 + 1
                start = utc.normalize() + pd.Timedelta(hours=int(start_hour))
            done = utc.floor("min") == start + pd.Timedelta(hours=3, minutes=59)
            return start, bool(done)
        return ts.floor("h"), bool(ts.minute == 59)

    def _lag_ma_n(self) -> int:
        return int(self.config.get("lag_ma_n") or 300)

    def _lag_ma_kind(self) -> str:
        return str(self.config.get("lag_ma_kind") or "ema").lower()

    def _h1_ema_n(self) -> int:
        return int(self.config.get("h1_ema_n") or 100)

    def _update_ema300(self, close: float) -> None:
        n = self._lag_ma_n()
        self._ema300_n += 1
        if self._lag_ma_kind() == "sma":
            self._sma_buf.append(float(close))
            self._sma_sum += float(close)
            if len(self._sma_buf) > n:
                self._sma_sum -= self._sma_buf.pop(0)
            self._ema300 = (self._sma_sum / float(n)) if len(self._sma_buf) >= n else None
            return
        alpha = 2.0 / (float(n) + 1.0)
        if self._ema300 is None:
            self._ema300 = float(close)
        else:
            self._ema300 = alpha * float(close) + (1.0 - alpha) * float(self._ema300)

    def _ema300_ready(self) -> bool:
        return self._ema300_n >= self._lag_ma_n() and self._ema300 is not None

    def _complete_entry_hour(self) -> None:
        n = self._h1_ema_n()
        close = float(self._entry_h_c)
        self._h1_ema_n_seen += 1
        alpha = 2.0 / (float(n) + 1.0)
        if self._h1_ema is None:
            self._h1_ema = close
        else:
            self._h1_ema = alpha * close + (1.0 - alpha) * float(self._h1_ema)
        self._h1_last_close = close
        self._h1_last_complete_ts = str(self._entry_h_last_ts)

    def _update_entry_hour(self, ts: pd.Timestamp, bar: Bar) -> None:
        hour_key = ts.floor("h")
        if self._entry_hour_key is None:
            self._entry_hour_key = hour_key
            self._entry_h_c = float(bar.close)
            self._entry_h_last_ts = str(bar.ts)
        elif hour_key != self._entry_hour_key:
            self._complete_entry_hour()
            self._entry_hour_key = hour_key
            self._entry_h_c = float(bar.close)
            self._entry_h_last_ts = str(bar.ts)
        else:
            self._entry_h_c = float(bar.close)
            self._entry_h_last_ts = str(bar.ts)
        if ts.minute == 59 and self._entry_hour_key == hour_key:
            self._complete_entry_hour()
            self._entry_hour_key = None

    def _h1_ema_ready(self) -> bool:
        return self._h1_ema_n_seen >= self._h1_ema_n() and self._h1_ema is not None and self._h1_last_close is not None

    def on_bar_close(self, bar: Bar, context: StrategyContext) -> StrategyActions:
        if bar.timeframe != str(self.config["exec_timeframe"]) or not bar.complete:
            return StrategyActions.empty()
        self._i += 1
        self._update_ema300(float(bar.close))
        ts = pd.Timestamp(bar.ts)
        if ts.tzinfo is None:
            ts = ts.tz_localize(NY)
        else:
            ts = ts.tz_convert(NY)
        self._update_entry_hour(ts, bar)
        hour_key, bar_done = self._parent_bucket(ts)
        completed = None
        if self._hour_key is None:
            self._hour_key = hour_key
            self._h_o, self._h_h, self._h_l, self._h_c = float(bar.open), float(bar.high), float(bar.low), float(bar.close)
            self._h_v = float(bar.volume or 0.0)
            self._h_last_ts = str(bar.ts)
        elif hour_key != self._hour_key:
            completed = self._complete_hour(bar)
            self._hour_key = hour_key
            self._h_o, self._h_h, self._h_l, self._h_c = float(bar.open), float(bar.high), float(bar.low), float(bar.close)
            self._h_v = float(bar.volume or 0.0)
            self._h_last_ts = str(bar.ts)
        else:
            self._h_h = max(float(self._h_h), float(bar.high))
            self._h_l = min(float(self._h_l), float(bar.low))
            self._h_c = float(bar.close)
            self._h_v += float(bar.volume or 0.0)
            self._h_last_ts = str(bar.ts)
        # Hourly: complete at :59 or hour jump. Daily: complete at 23:59 NY or date jump.
        if completed is None and bar_done and self._hour_key == hour_key:
            completed = self._complete_hour(bar)
            self._hour_key = None

        actions_orders: List[OrderIntent] = []
        cancels: List[CancelIntent] = []
        state = self.state or {}

        if self._pending_flatten:
            self._pending_flatten = False

        if completed is not None and completed.get("new_range"):
            for order in context.strategy_open_orders:
                cancels.append(CancelIntent(self.instance.strategy_id, order.broker_order_id, "new_range_cancel"))
            if context.position_quantity != 0:
                side = "sell" if context.position_quantity > 0 else "buy"
                actions_orders.append(self._market_close(str(state.get("active_trade_id") or "flat"), abs(int(context.position_quantity)), bar.ts, "new_range_flat", side))
            self._range_seq = int(completed.get("range_seq") or self._range_seq + 1)
            self._trades_this_range = 0
            self._opp_side = ""
            self._orig_stop = None
            self._orig_target = None
            self._lag_wait_closed = False
            self._reentry_ready = False
            self._reentry_after_ts = ""
            self._arm_ts = ""
            self._delay_closed = False
            self._adds_done = []
            self._entry_fill_ts = ""
            self._attempt_stopped = False
            self._rng_lo = completed.get("rng_lo")
            self._rng_hi = completed.get("rng_hi")
            self._log(event="new_range", range_seq=self._range_seq, ts=bar.ts, reason="new_p75_range")
            if str(self.config.get("entry_model")) == "OCO" and self._rng_hi is not None and self._rng_lo is not None:
                actions_orders.extend(self._oco_breakout_orders(bar))
            return StrategyActions(actions_orders, cancels, [], [], [])

        if completed is not None:
            self._rng_lo = completed.get("rng_lo")
            self._rng_hi = completed.get("rng_hi")

        if context.position_quantity != 0:
            if str(self.config.get("scale_adds") or ""):
                return self._maybe_scale_add(bar, context)
            return StrategyActions.empty()

        cap = int(self.config.get("max_trades_per_range") or 0)
        if cap > 0 and self._trades_this_range >= cap and not self._reentry_ready:
            working = self._working_entry(context)
            if working is not None:
                cancels.append(CancelIntent(self.instance.strategy_id, working.broker_order_id, "cap_cancel"))
                return StrategyActions([], cancels, [], [], [])
            return StrategyActions.empty()

        # Arm parent opportunity on completed parent-bar breakout.
        if completed is not None and self._rng_hi is not None and self._rng_lo is not None and not self._opp_side:
            sides = str(self.config.get("sides") or "both")
            long_bo = bool(completed.get("long_bo")) and sides in {"long", "both"}
            short_bo = bool(completed.get("short_bo")) and sides in {"short", "both"}
            if long_bo or short_bo:
                side = "long" if long_bo else "short"
                width = float(self._rng_hi) - float(self._rng_lo)
                if width > 0:
                    self._opp_side = side
                    self._opp_id = f"r{self._range_seq}_{side}_{bar.ts}"
                    if side == "long":
                        self._orig_stop = float(self._rng_lo)
                        self._orig_target = float(self._rng_hi) + width
                    else:
                        self._orig_stop = float(self._rng_hi)
                        self._orig_target = float(self._rng_lo) - width
                    self._lag_wait_closed = False
                    self._arm_ts = str(bar.ts)
                    self._delay_closed = False
                    self._log(
                        event="arm",
                        opp_id=self._opp_id,
                        range_seq=self._range_seq,
                        side=side,
                        ts=bar.ts,
                        pattern=self.config.get("pattern_id"),
                        entry_model=self.config.get("entry_model"),
                        risk_model=self.config.get("risk_model"),
                        stop=self._orig_stop,
                        target=self._orig_target,
                        reason={"daily_p75": "d1_breakout", "h4_p75": "h4_breakout"}.get(self._parent, "h1_breakout"),
                    )
                    if str(self.config.get("entry_model")) == "E0":
                        return self._submit_e0(bar, context, cancels)

        working = self._working_entry(context)
        if working is not None and completed is not None and str(self.config.get("sides")) == "both":
            working_side = str(working.side)
            opposite = (working_side == "buy" and bool(completed.get("short_bo"))) or (
                working_side == "sell" and bool(completed.get("long_bo"))
            )
            if opposite:
                cancels.append(CancelIntent(self.instance.strategy_id, working.broker_order_id, "opposite_break_cancel"))
                self._log(event="cancel", opp_id=self._opp_id, range_seq=self._range_seq, side=self._opp_side, ts=bar.ts, reason="opposite_break")
                self._opp_side = ""
                self._reentry_ready = False
                return StrategyActions([], cancels, [], [], [])

        if self._reentry_ready and completed is not None and str(self.config.get("sides")) == "both":
            opposite = (self._opp_side == "long" and bool(completed.get("short_bo"))) or (
                self._opp_side == "short" and bool(completed.get("long_bo"))
            )
            if opposite:
                self._log(event="cancel", opp_id=self._opp_id, range_seq=self._range_seq, side=self._opp_side, ts=bar.ts, reason="opposite_break_reentry")
                self._opp_side = ""
                self._reentry_ready = False
                return StrategyActions.empty()

        if str(self.config.get("entry_model")) == "OCO":
            return StrategyActions.empty()
        if str(self.config.get("entry_model")) == "E0":
            return StrategyActions.empty()
        if self._target_cancel_due(bar):
            cancels = [
                CancelIntent(self.instance.strategy_id, order.broker_order_id, "target_before_entry")
                for order in context.strategy_open_orders
                if str(order.reason) == "entry" or str(getattr(order, "bracket_role", "")) == "entry"
            ]
            self._log(event="cancel", opp_id=self._opp_id, range_seq=self._range_seq, side=self._opp_side, ts=bar.ts, reason="target_before_entry")
            self._opp_side = ""
            self._reentry_ready = False
            return StrategyActions([], cancels, [], [], [])
        if not self._opp_side:
            return StrategyActions.empty()
        if working is not None:
            return StrategyActions.empty()
        if str(self.config.get("delay_mode") or ""):
            return self._maybe_delay_entry(bar, context)
        return self._maybe_pattern_entry(bar, context)

    def _target_cancel_due(self, bar: Bar) -> bool:
        if not bool(self.config.get("cancel_if_target_before_entry")):
            return False
        if not self._opp_side or self._trades_this_range != 0 or self._reentry_ready or not self._arm_ts:
            return False
        if self._orig_target is None:
            return False
        if self._opp_side == "long":
            return float(bar.high) >= float(self._orig_target)
        return float(bar.low) <= float(self._orig_target)

    def _oco_breakout_orders(self, bar: Bar) -> List[OrderIntent]:
        width = float(self._rng_hi) - float(self._rng_lo)
        qty = int(self.config.get("qty") or 1)
        group = "r%s_entry_oco" % self._range_seq
        orders = []
        for side, stop_price in (("buy", float(self._rng_hi)), ("sell", float(self._rng_lo))):
            trade_id = "r%s_%s_%s" % (self._range_seq, "long" if side == "buy" else "short", bar.ts)
            orders.append(
                OrderIntent.create(
                    strategy_id=self.instance.strategy_id,
                    trade_id=trade_id,
                    instrument=self.instance.instrument,
                    account_mode=self.instance.account_mode,
                    side=side,
                    order_type="stop",
                    quantity=qty,
                    stop_price=stop_price,
                    reason="entry",
                    requires_verification=False,
                    bracket_role="entry",
                    oco_group=group,
                    live_after_ts=bar.ts,
                )
            )
        self._log(event="submit", range_seq=self._range_seq, ts=bar.ts, price=float(self._rng_hi), stop=float(self._rng_lo), reason="oco_breakout", entry_model="OCO")
        _ = width
        return orders

    def _submit_e0(self, bar: Bar, context: StrategyContext, cancels: List[CancelIntent]) -> StrategyActions:
        side = "buy" if self._opp_side == "long" else "sell"
        limit_px = float(self._rng_hi) if self._opp_side == "long" else float(self._rng_lo)
        stop_px, target_px = self._risk_prices(limit_px, self._orig_stop, None)
        if stop_px is None:
            self._log(event="reject", opp_id=self._opp_id, ts=bar.ts, reason="invalid_e0_geometry")
            return StrategyActions([], cancels, [], [], [])
        trade_id = self._opp_id or f"e0_{bar.ts}"
        self.state["pending_stop"] = stop_px
        self.state["pending_target"] = target_px
        self.state["pending_side"] = side
        self.state["active_trade_id"] = trade_id
        order = OrderIntent.create(
            strategy_id=self.instance.strategy_id,
            trade_id=trade_id,
            instrument=self.instance.instrument,
            account_mode=self.instance.account_mode,
            side=side,
            order_type="limit",
            quantity=int(self.config.get("qty") or 1),
            limit_price=limit_px,
            reason="entry",
            requires_verification=False,
            bracket_role="entry",
            live_after_ts=bar.ts,
        )
        self._log(event="submit", opp_id=self._opp_id, side=self._opp_side, ts=bar.ts, price=limit_px, stop=stop_px, target=target_px, reason="e0_limit", entry_model="E0", risk_model=self.config.get("risk_model"))
        return StrategyActions([order], cancels, [], [], [])

    def _sized_qty(self, entry_px: float) -> int:
        budget = float(self.config.get("risk_budget_units") or 0)
        base = int(self.config.get("qty") or 1)
        if budget <= 0 or self._rng_hi is None or self._rng_lo is None or self._orig_stop is None:
            return base
        width = abs(float(self._rng_hi) - float(self._rng_lo))
        stop_dist = abs(float(entry_px) - float(self._orig_stop))
        if width <= 0 or stop_dist <= 0:
            return 0
        qty = int(round(budget * width / stop_dist))
        cap = int(self.config.get("max_qty") or 20)
        return max(1, min(qty, cap))

    def _maybe_delay_entry(self, bar: Bar, context: StrategyContext) -> StrategyActions:
        if self._delay_closed or not self._arm_ts:
            return StrategyActions.empty()
        if pd.Timestamp(bar.ts) <= pd.Timestamp(self._arm_ts):
            return StrategyActions.empty()
        side = self._opp_side
        stop = float(self._stop_price())
        target = float(self._orig_target)
        hit_stop = float(bar.low) <= stop if side == "long" else float(bar.high) >= stop
        hit_target = float(bar.high) >= target if side == "long" else float(bar.low) <= target
        if hit_stop or hit_target:
            self._delay_closed = True
            self._log(
                event="skip",
                opp_id=self._opp_id,
                side=side,
                ts=bar.ts,
                reason="stop_before_entry" if hit_stop else "target_before_entry",
            )
            return StrategyActions.empty()
        mode = str(self.config.get("delay_mode") or "")
        ready = False
        if mode == "penetration":
            width = abs(float(self._rng_hi) - float(self._rng_lo))
            if width <= 0:
                return StrategyActions.empty()
            if side == "long":
                pen = max(0.0, float(self._rng_hi) - float(bar.low))
            else:
                pen = max(0.0, float(bar.high) - float(self._rng_lo))
            ready = (pen / width) + 1e-12 >= float(self.config.get("penetration_frac") or 0)
        elif mode == "time":
            elapsed = (pd.Timestamp(bar.ts) - pd.Timestamp(self._arm_ts)).total_seconds() / 60.0
            ready = elapsed + 1e-9 >= float(self.config.get("delay_minutes") or 0)
        if not ready:
            return StrategyActions.empty()
        expected_px = float(bar.close)
        if side == "long" and expected_px >= target:
            self._delay_closed = True
            self._log(event="skip", opp_id=self._opp_id, ts=bar.ts, reason="target_already_reached")
            return StrategyActions.empty()
        if side == "short" and expected_px <= target:
            self._delay_closed = True
            self._log(event="skip", opp_id=self._opp_id, ts=bar.ts, reason="target_already_reached")
            return StrategyActions.empty()
        stop_px, target_px = self._risk_prices(expected_px, None, None)
        if float(self.config.get("scale_budget_units") or 0) > 0:
            qty = self._entry_qty(expected_px)
        else:
            qty = self._sized_qty(expected_px)
        if stop_px is None or target_px is None or qty <= 0:
            self._log(event="reject", opp_id=self._opp_id, ts=bar.ts, reason="invalid_delay_geometry")
            return StrategyActions.empty()
        order_side = "buy" if side == "long" else "sell"
        self.state["pending_stop"] = stop_px
        self.state["pending_target"] = target_px
        self.state["pending_side"] = order_side
        self.state["active_trade_id"] = self._opp_id
        order = OrderIntent.create(
            strategy_id=self.instance.strategy_id,
            trade_id=self._opp_id,
            instrument=self.instance.instrument,
            account_mode=self.instance.account_mode,
            side=order_side,
            order_type="market",
            quantity=qty,
            reason="entry",
            requires_verification=False,
            bracket_role="entry",
            live_after_ts=bar.ts,
        )
        self._log(
            event="submit",
            opp_id=self._opp_id,
            side=side,
            ts=bar.ts,
            pattern=mode,
            entry_model=self.config.get("entry_model"),
            risk_model=self.config.get("risk_model"),
            price=expected_px,
            stop=stop_px,
            target=target_px,
            reason="delay_%s_qty_%d" % (mode, qty),
        )
        return StrategyActions([order], [], [], [], [])

    def _maybe_pattern_entry(self, bar: Bar, context: StrategyContext) -> StrategyActions:
        pattern_id = str(self.config.get("pattern_id") or "")
        model = str(self.config.get("entry_model") or "E1")
        side = self._opp_side
        long_sig = short_sig = False
        stop_ltf = None
        retest = None
        trigger = None
        if pattern_id in {"ema300_lag", "h1_ema_lag"}:
            if self._lag_wait_closed:
                return StrategyActions.empty()
            stop = float(self._orig_stop)
            target = float(self._orig_target)
            abort_stop = float(bar.low) <= stop if side == "long" else float(bar.high) >= stop
            abort_tgt = float(bar.high) >= target if side == "long" else float(bar.low) <= target
            if abort_stop or abort_tgt:
                self._lag_wait_closed = True
                self._log(
                    event="skip",
                    opp_id=self._opp_id,
                    range_seq=self._range_seq,
                    side=side,
                    ts=bar.ts,
                    pattern=pattern_id,
                    stop=stop,
                    target=target,
                    reason="stop_before_entry" if abort_stop else "target_before_entry",
                )
                return StrategyActions.empty()
            if pattern_id == "h1_ema_lag":
                if not self._h1_ema_ready():
                    return StrategyActions.empty()
                lagged = float(self._h1_last_close) < float(self._h1_ema) if side == "long" else float(self._h1_last_close) > float(self._h1_ema)
            else:
                if not self._ema300_ready():
                    return StrategyActions.empty()
                lagged = float(bar.close) < float(self._ema300) if side == "long" else float(bar.close) > float(self._ema300)
            if not lagged:
                return StrategyActions.empty()
            long_sig = side == "long"
            short_sig = side == "short"
        elif pattern_id == "boundary_reclaim":
            if side == "long" and self._rng_hi is not None and float(bar.low) <= float(self._rng_hi) and float(bar.close) > float(self._rng_hi):
                long_sig = True
                stop_ltf = float(bar.low)
                retest = float(self._rng_hi)
            if side == "short" and self._rng_lo is not None and float(bar.high) >= float(self._rng_lo) and float(bar.close) < float(self._rng_lo):
                short_sig = True
                stop_ltf = float(bar.high)
                retest = float(self._rng_lo)
        elif self._cache is not None and pattern_id in self._cache and 0 <= self._i < len(self._cache[pattern_id]["long"]):
            block = self._cache[pattern_id]
            if side == "long" and bool(block["long"][self._i]):
                long_sig = True
                stop_ltf = float(block["long_stop"][self._i])
                retest = float(block["long_retest"][self._i])
                trigger = float(block["long_trigger"][self._i])
            if side == "short" and bool(block["short"][self._i]):
                short_sig = True
                stop_ltf = float(block["short_stop"][self._i])
                retest = float(block["short_retest"][self._i])
                trigger = float(block["short_trigger"][self._i])
        if not ((side == "long" and long_sig) or (side == "short" and short_sig)):
            return StrategyActions.empty()
        if self._reentry_ready and self._reentry_after_ts and pd.Timestamp(bar.ts) <= pd.Timestamp(self._reentry_after_ts):
            return StrategyActions.empty()
        if self._reentry_ready:
            self._opp_id = "r%s_%s_%s_re2" % (self._range_seq, side, bar.ts)
            self._log(
                event="arm",
                opp_id=self._opp_id,
                range_seq=self._range_seq,
                side=side,
                ts=bar.ts,
                pattern=pattern_id,
                entry_model=model,
                risk_model=self.config.get("risk_model"),
                stop=self._orig_stop,
                target=self._orig_target,
                reason="second_reclaim",
            )
            self._reentry_ready = False

        order_side = "buy" if side == "long" else "sell"
        tick = float(self.config.get("tick") or 0.05)
        expected_px = float(bar.close)
        order_type = "market"
        limit_price = None
        stop_price = None
        if model == "E2":
            if pattern_id not in E2_PATTERNS or not np.isfinite(retest):
                self._log(event="skip", opp_id=self._opp_id, ts=bar.ts, pattern=pattern_id, reason="e2_no_retest_level")
                return StrategyActions.empty()
            order_type = "limit"
            limit_price = float(retest)
            expected_px = limit_price
        elif model == "E3":
            if pattern_id not in E3_PATTERNS or not np.isfinite(trigger):
                self._log(event="skip", opp_id=self._opp_id, ts=bar.ts, pattern=pattern_id, reason="e3_no_native_trigger")
                return StrategyActions.empty()
            order_type = "stop"
            stop_price = float(trigger)
            expected_px = stop_price
        stop_px, target_px = self._risk_prices(expected_px, stop_ltf, None)
        if stop_px is None or target_px is None:
            self._log(event="reject", opp_id=self._opp_id, ts=bar.ts, pattern=pattern_id, reason="invalid_stop_geometry")
            return StrategyActions.empty()
        # original target already consumed
        if side == "long" and expected_px >= float(self._orig_target):
            self._log(event="skip", opp_id=self._opp_id, ts=bar.ts, reason="target_already_reached")
            return StrategyActions.empty()
        if side == "short" and expected_px <= float(self._orig_target):
            self._log(event="skip", opp_id=self._opp_id, ts=bar.ts, reason="target_already_reached")
            return StrategyActions.empty()
        if abs(expected_px - stop_px) < float(self.config.get("min_stop_ticks") or 2) * tick:
            self._log(event="reject", opp_id=self._opp_id, ts=bar.ts, reason="stop_too_small")
            return StrategyActions.empty()
        if self._entry_qty(expected_px) <= 0:
            self._log(event="reject", opp_id=self._opp_id, ts=bar.ts, reason="zero_scale_qty")
            return StrategyActions.empty()
        trade_id = self._opp_id
        self.state["pending_stop"] = stop_px
        self.state["pending_target"] = target_px
        self.state["pending_side"] = order_side
        self.state["active_trade_id"] = trade_id
        kwargs: Dict[str, Any] = {}
        if limit_price is not None:
            kwargs["limit_price"] = limit_price
        if stop_price is not None:
            kwargs["stop_price"] = stop_price
        order = OrderIntent.create(
            strategy_id=self.instance.strategy_id,
            trade_id=trade_id,
            instrument=self.instance.instrument,
            account_mode=self.instance.account_mode,
            side=order_side,
            order_type=order_type,
            quantity=self._entry_qty(expected_px),
            reason="entry",
            requires_verification=False,
            bracket_role="entry",
            live_after_ts=bar.ts,
            **kwargs,
        )
        self._log(
            event="submit",
            opp_id=self._opp_id,
            side=side,
            ts=bar.ts,
            pattern=pattern_id,
            entry_model=model,
            risk_model=self.config.get("risk_model"),
            price=expected_px,
            stop=stop_px,
            target=target_px,
            reason=order_type,
        )
        return StrategyActions([order], [], [], [], [])

    def _risk_prices(self, entry_px: float, ltf_stop: Optional[float], _unused) -> tuple:
        risk = str(self.config.get("risk_model") or "R0")
        side = self._opp_side
        orig_stop = float(self._orig_stop)
        orig_target = float(self._orig_target)
        width = abs(float(self._rng_hi) - float(self._rng_lo))
        stop_frac = float(self.config.get("stop_frac") or 1.0)
        if risk == "R0":
            stop = orig_stop
            target = orig_target
            if 0.0 < stop_frac < 1.0 and self._rng_hi is not None and self._rng_lo is not None:
                if side == "long":
                    stop = float(self._rng_hi) - stop_frac * width
                else:
                    stop = float(self._rng_lo) + stop_frac * width
        elif risk == "R1":
            if ltf_stop is None or not np.isfinite(ltf_stop):
                return None, None
            stop = float(ltf_stop)
            target = orig_target
        elif risk == "R2":
            if ltf_stop is None or not np.isfinite(ltf_stop):
                return None, None
            stop = float(ltf_stop)
            r = abs(entry_px - stop)
            target = entry_px + r if side == "long" else entry_px - r
        else:  # R3
            stop = orig_stop
            r = abs(entry_px - orig_stop)
            target = entry_px + r if side == "long" else entry_px - r
        if side == "long" and not (stop < entry_px < target):
            return None, None
        if side == "short" and not (target < entry_px < stop):
            return None, None
        _ = width
        return stop, target

    def on_fill(self, fill, context: StrategyContext) -> StrategyActions:
        if fill.reason == "entry" and str(self.config.get("entry_model")) == "OCO":
            side = "long" if fill.side == "buy" else "short"
            self._opp_side = side
            self._opp_id = str(fill.trade_id)
            width = abs(float(self._rng_hi) - float(self._rng_lo))
            if side == "long":
                self._orig_stop = float(self._rng_lo)
                self._orig_target = float(self._rng_hi) + width
            else:
                self._orig_stop = float(self._rng_hi)
                self._orig_target = float(self._rng_lo) - width
            stop_px, target_px = self._risk_prices(float(fill.price), None, None)
            if stop_px is None or target_px is None:
                close_side = "sell" if fill.side == "buy" else "buy"
                return StrategyActions([self._market_close(str(fill.trade_id), abs(int(fill.quantity)), fill.ts, "invalid_oco_geometry", close_side)], [], [], [], [])
            self.state["pending_stop"] = stop_px
            self.state["pending_target"] = target_px
            self.state["pending_side"] = fill.side
            self.state["active_trade_id"] = fill.trade_id
        if fill.reason == "add":
            stop_px = float(self.state.get("pending_stop") or 0.0)
            target_px = float(self.state.get("pending_target") or 0.0)
            side = str(self.state.get("pending_side") or fill.side)
            exit_side = "sell" if side == "buy" else "buy"
            qty = abs(int(context.position_quantity))
            trade_id = str(fill.trade_id)
            cancels = [
                CancelIntent(self.instance.strategy_id, order.broker_order_id, "scale_replace")
                for order in context.strategy_open_orders
                if order.trade_id == trade_id and order.reduce_only
            ]
            self._log(event="add", opp_id=self._opp_id, ts=fill.ts, price=fill.price, stop=stop_px, target=target_px, reason="filled")
            if qty <= 0:
                return StrategyActions([], cancels, [], [], [])
            oco = "%s_x_%s" % (trade_id, fill.ts)
            orders = [
                OrderIntent.create(
                    strategy_id=self.instance.strategy_id,
                    trade_id=trade_id,
                    instrument=self.instance.instrument,
                    account_mode=self.instance.account_mode,
                    side=exit_side,
                    order_type="stop",
                    quantity=qty,
                    stop_price=stop_px,
                    reason="sl",
                    requires_verification=False,
                    reduce_only=True,
                    bracket_role="stop",
                    oco_group=oco,
                    live_after_ts=fill.ts,
                ),
                OrderIntent.create(
                    strategy_id=self.instance.strategy_id,
                    trade_id=trade_id,
                    instrument=self.instance.instrument,
                    account_mode=self.instance.account_mode,
                    side=exit_side,
                    order_type="limit",
                    quantity=qty,
                    limit_price=target_px,
                    reason="tp",
                    requires_verification=False,
                    reduce_only=True,
                    bracket_role="target",
                    oco_group=oco,
                    live_after_ts=fill.ts,
                ),
            ]
            return StrategyActions(orders, cancels, [], [], [])
        if fill.reason != "entry":
            if str(fill.reason) in {"stop", "sl"}:
                self._attempt_stopped = True
            if context.position_quantity == 0:
                self._trades_this_range += 1
                self._log(event="exit", opp_id=self._opp_id, ts=fill.ts, price=fill.price, reason=fill.reason)
                cap = int(self.config.get("max_trades_per_range") or 0)
                stopped = self._attempt_stopped or str(fill.reason) in {"stop", "sl"}
                allow_reentry = bool(self.config.get("reentry_after_stop")) and stopped and self._trades_this_range == 1
                self._attempt_stopped = False
                if allow_reentry and self._opp_side:
                    self._reentry_ready = True
                    self._reentry_after_ts = str(fill.ts)
                else:
                    self._opp_side = ""
                    self._reentry_ready = False
                    self._reentry_after_ts = ""
            return StrategyActions.empty()
        stop_px = float(self.state.get("pending_stop") or 0.0)
        target_px = float(self.state.get("pending_target") or 0.0)
        side = str(self.state.get("pending_side") or fill.side)
        exit_side = "sell" if side == "buy" else "buy"
        qty = abs(int(fill.quantity))
        self._entry_fill_ts = str(fill.ts)
        self._attempt_stopped = False
        split = [float(part) for part in str(self.config.get("split_stop_fracs") or "").split(",") if part.strip()]
        if split:
            return self._split_brackets(fill, side, exit_side, split)
        self._log(event="entry", opp_id=self._opp_id, ts=fill.ts, price=fill.price, stop=stop_px, target=target_px, reason="filled")
        oco = f"{fill.trade_id}_x"
        orders = [
            OrderIntent.create(
                strategy_id=self.instance.strategy_id,
                trade_id=fill.trade_id,
                instrument=self.instance.instrument,
                account_mode=self.instance.account_mode,
                side=exit_side,
                order_type="stop",
                quantity=qty,
                stop_price=stop_px,
                reason="sl",
                requires_verification=False,
                reduce_only=True,
                bracket_role="stop",
                oco_group=oco,
                live_after_ts=fill.ts,
            ),
            OrderIntent.create(
                strategy_id=self.instance.strategy_id,
                trade_id=fill.trade_id,
                instrument=self.instance.instrument,
                account_mode=self.instance.account_mode,
                side=exit_side,
                order_type="limit",
                quantity=qty,
                limit_price=target_px,
                reason="tp",
                requires_verification=False,
                reduce_only=True,
                bracket_role="target",
                oco_group=oco,
                live_after_ts=fill.ts,
            ),
        ]
        return StrategyActions(orders, [], [], [], [])

    def _split_brackets(self, fill, side: str, exit_side: str, fracs: List[float]) -> StrategyActions:
        width = abs(float(self._rng_hi) - float(self._rng_lo))
        target_px = float(self._orig_target)
        orders = []
        for index, frac in enumerate(fracs):
            if self._opp_side == "long":
                stop_px = float(self._rng_hi) - float(frac) * width
            else:
                stop_px = float(self._rng_lo) + float(frac) * width
            oco = "%s_x_%d" % (fill.trade_id, index)
            orders.append(
                OrderIntent.create(
                    strategy_id=self.instance.strategy_id,
                    trade_id=fill.trade_id,
                    instrument=self.instance.instrument,
                    account_mode=self.instance.account_mode,
                    side=exit_side,
                    order_type="stop",
                    quantity=1,
                    stop_price=stop_px,
                    reason="sl",
                    requires_verification=False,
                    reduce_only=True,
                    bracket_role="stop",
                    oco_group=oco,
                    live_after_ts=fill.ts,
                )
            )
            orders.append(
                OrderIntent.create(
                    strategy_id=self.instance.strategy_id,
                    trade_id=fill.trade_id,
                    instrument=self.instance.instrument,
                    account_mode=self.instance.account_mode,
                    side=exit_side,
                    order_type="limit",
                    quantity=1,
                    limit_price=target_px,
                    reason="tp",
                    requires_verification=False,
                    reduce_only=True,
                    bracket_role="target",
                    oco_group=oco,
                    live_after_ts=fill.ts,
                )
            )
            self._log(event="bracket", opp_id=self._opp_id, ts=fill.ts, price=fill.price, stop=stop_px, target=target_px, reason="split_%.2f" % frac)
        _ = side
        return StrategyActions(orders, [], [], [], [])

    def _scale_levels(self) -> List[float]:
        raw = str(self.config.get("scale_adds") or "")
        return [float(part) for part in raw.split(",") if part.strip()]

    def _stop_price(self) -> float:
        width = abs(float(self._rng_hi) - float(self._rng_lo))
        stop_frac = float(self.config.get("stop_frac") or 1.0)
        if self._opp_side == "long":
            return float(self._rng_hi) - stop_frac * width
        return float(self._rng_lo) + stop_frac * width

    def _entry_qty(self, entry_px: float) -> int:
        levels = self._scale_levels()
        budget_units = float(self.config.get("scale_budget_units") or 0)
        if budget_units <= 0 or self._rng_hi is None or self._rng_lo is None:
            return int(self.config.get("qty") or 1)
        width = abs(float(self._rng_hi) - float(self._rng_lo))
        stop_frac = float(self.config.get("stop_frac") or 1.0)
        budget = budget_units * stop_frac * width
        leg_budget = budget / float(1 + len(levels))
        stop_dist = abs(float(entry_px) - self._stop_price())
        if stop_dist <= 0:
            return 0
        qty = int(round(leg_budget / stop_dist))
        return max(1, min(qty, int(self.config.get("max_qty") or 20)))

    def _maybe_scale_add(self, bar: Bar, context: StrategyContext) -> StrategyActions:
        levels = self._scale_levels()
        pending = [depth for depth in levels if depth not in self._adds_done]
        if self._trades_this_range != 0:
            return StrategyActions.empty()
        if not pending or not self._entry_fill_ts or pd.Timestamp(bar.ts) <= pd.Timestamp(self._entry_fill_ts):
            return StrategyActions.empty()
        if any(not order.reduce_only for order in context.strategy_open_orders):
            return StrategyActions.empty()
        side = self._opp_side
        stop = float(self.state.get("pending_stop") or self._stop_price())
        target = float(self.state.get("pending_target") or self._orig_target)
        hit_stop = float(bar.low) <= stop if side == "long" else float(bar.high) >= stop
        hit_target = float(bar.high) >= target if side == "long" else float(bar.low) <= target
        if hit_stop or hit_target:
            return StrategyActions.empty()
        width = abs(float(self._rng_hi) - float(self._rng_lo))
        if width <= 0:
            return StrategyActions.empty()
        if side == "long":
            pen = max(0.0, float(self._rng_hi) - float(bar.low))
        else:
            pen = max(0.0, float(bar.high) - float(self._rng_lo))
        depth = pending[0]
        if (pen / width) + 1e-12 < depth:
            return StrategyActions.empty()
        expected_px = float(bar.close)
        stop_dist = abs(expected_px - stop)
        budget_units = float(self.config.get("scale_budget_units") or 0)
        stop_frac = float(self.config.get("stop_frac") or 1.0)
        leg_budget = (budget_units * stop_frac * width) / float(1 + len(levels))
        if stop_dist <= 0 or leg_budget <= 0:
            return StrategyActions.empty()
        qty = max(1, min(int(round(leg_budget / stop_dist)), int(self.config.get("max_qty") or 20)))
        if abs(int(context.position_quantity)) + qty > int(self.config.get("max_qty") or 20) * (1 + len(levels)):
            return StrategyActions.empty()
        self._adds_done.append(depth)
        order_side = "buy" if side == "long" else "sell"
        order = OrderIntent.create(
            strategy_id=self.instance.strategy_id,
            trade_id=str(self.state.get("active_trade_id") or self._opp_id),
            instrument=self.instance.instrument,
            account_mode=self.instance.account_mode,
            side=order_side,
            order_type="market",
            quantity=qty,
            reason="add",
            requires_verification=False,
            bracket_role="entry",
            live_after_ts=bar.ts,
        )
        self._log(event="submit", opp_id=self._opp_id, side=side, ts=bar.ts, price=expected_px, stop=stop, target=target, reason="add_%.2f_qty_%d" % (depth, qty))
        return StrategyActions([order], [], [], [], [])

    def _market_close(self, trade_id: str, qty: int, ts: str, reason: str, side: str) -> OrderIntent:
        return OrderIntent.create(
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
