"""Daily P75 long-only FIFO ladder accumulation (StrategyPlugin).

Frozen causal Daily P75 V2B long signal (expanding P75, ``min_legs=10``):
signal known at daily close; market entry/exit with ``live_after_ts=bar.ts``
→ Engine + PaperBroker fills next session open (1-tick slip via hardened kwargs).

System rules (pre-registered, not swept):
- Each signal adds +1 lot during the cycle.
- No selling in the first 182 calendar days of a cycle.
- After that, when a signal fires: if the oldest lot is >= 182 days old, close
  it (FIFO) then add a new lot (net constant). Cap may block the add only.
- Caps: ``max_lots`` 0 = uncapped, else hard cap (skip add when full and no FIFO).
- Cycle length: 1461 calendar days (~4y); flatten all and restart.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from ..models import Bar, OrderIntent, StrategyActions
from .base import StrategyContext, StrategyPlugin


def _parse_ts(ts: str) -> datetime:
    raw = str(ts).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is not None:
        dt = dt.replace(tzinfo=None)
    return dt


class DailyP75FifoLadderStrategy(StrategyPlugin):
    strategy_type = "daily_p75_fifo_ladder"
    version = "v1"

    def __init__(self, store, instance):
        super().__init__(store, instance)
        self.config = {
            "timeframe": "1d",
            "atr_len": 14,
            "atr_mult": 3.0,
            "min_legs": 10,
            "fixed_p75_atr": 0.0,
            "after_march": False,
            "lot_lock_days": 182,
            "cycle_days": 1461,
            "max_lots": 0,  # 0 = uncapped
            "cycle_start_ts": "",  # optional ISO; default = first bar
        }
        try:
            self.config.update(json.loads(instance.config_json or "{}"))
        except json.JSONDecodeError:
            pass

        self._prev_close: Optional[float] = None
        self._atr: Optional[float] = None
        self._fu: Optional[float] = None
        self._fl: Optional[float] = None
        self._trend = 1
        self._st: Optional[float] = None
        self._bar_count = 0
        self._leg_peaks: List[float] = []
        self._cur_leg_max: float = 0.0
        self._rng_lo: Optional[float] = None
        self._rng_hi: Optional[float] = None
        self._rng_used: bool = False

    def on_bar_close(self, bar: Bar, context: StrategyContext) -> StrategyActions:
        if bar.timeframe != str(self.config["timeframe"]) or not bar.complete:
            return StrategyActions.empty()

        state = self._state()
        orders: List[OrderIntent] = []

        # Initialize cycle on first bar if needed
        if not state.get("cycle_start_ts"):
            cfg_start = str(self.config.get("cycle_start_ts") or "").strip()
            state["cycle_start_ts"] = cfg_start or bar.ts
            self._save_state(state)

        bar_dt = _parse_ts(bar.ts)
        cycle_start = _parse_ts(str(state["cycle_start_ts"]))
        cycle_days = int(self.config.get("cycle_days") or 1461)
        lock_days = int(self.config.get("lot_lock_days") or 182)
        max_lots = int(self.config.get("max_lots") or 0)

        # Cycle flatten: at/after cycle end, flatten everything and restart
        if (bar_dt - cycle_start).days >= cycle_days:
            qty = int(context.position_quantity)
            if qty > 0 and not state.get("pending_flatten"):
                tid = self._next_trade_id(state)
                orders.append(
                    OrderIntent.create(
                        strategy_id=self.instance.strategy_id,
                        trade_id=tid,
                        instrument=self.instance.instrument,
                        account_mode=self.instance.account_mode,
                        side="sell",
                        order_type="market",
                        quantity=qty,
                        reason="cycle_flatten",
                        requires_verification=False,
                        reduce_only=True,
                        bracket_role="close",
                        live_after_ts=bar.ts,
                    )
                )
                state["pending_flatten"] = True
                state["pending_flatten_qty"] = qty
                state["lots"] = []  # lots closed on fill; clear intent ages now
                self._save_state(state)
                return StrategyActions(orders, [], [], [], [])
            if qty == 0:
                # Restart cycle from this bar (signal day of flatten completion path)
                state["cycle_start_ts"] = bar.ts
                state["pending_flatten"] = False
                state["pending_flatten_qty"] = 0
                state["lots"] = []
                state["cycle_seq"] = int(state.get("cycle_seq") or 0) + 1
                self._save_state(state)
                cycle_start = bar_dt

        if state.get("pending_entry") or state.get("pending_fifo_close") or state.get("pending_flatten"):
            # Wait for fills before new decisions
            dev_atr = self._update_st(bar)
            _ = dev_atr
            return StrategyActions.empty()

        dev_atr = self._update_st(bar)
        if dev_atr is None:
            return StrategyActions.empty()

        fixed = float(self.config.get("fixed_p75_atr") or 0.0)
        if fixed > 0.0:
            p75 = fixed
        elif len(self._leg_peaks) >= int(self.config.get("min_legs") or 10):
            p75 = float(np.quantile(self._leg_peaks, 0.75))
        else:
            p75 = None

        if p75 is not None and dev_atr > p75:
            if bar.high > bar.low:
                self._rng_lo = float(bar.low)
                self._rng_hi = float(bar.high)
                self._rng_used = False
            return StrategyActions.empty()

        if self._rng_hi is None or self._rng_lo is None or self._rng_used:
            return StrategyActions.empty()

        if bool(self.config.get("after_march")):
            ts = pd.Timestamp(bar.ts)
            if ts.month <= 3:
                return StrategyActions.empty()

        # Long-only V2B breakout signal: close > range high
        if float(bar.close) <= self._rng_hi:
            return StrategyActions.empty()

        self._rng_used = True
        lots: List[Dict[str, Any]] = list(state.get("lots") or [])
        n_lots = len(lots)
        cycle_age = (bar_dt - cycle_start).days
        in_lock = cycle_age < lock_days

        # FIFO close eligible?
        fifo_idx = None
        if not in_lock and n_lots > 0:
            oldest = lots[0]
            age = (bar_dt - _parse_ts(str(oldest["entry_ts"]))).days
            if age >= lock_days:
                fifo_idx = 0

        will_add = True
        if max_lots > 0 and n_lots >= max_lots and fifo_idx is None:
            will_add = False  # capped, no FIFO room

        if fifo_idx is not None:
            old = lots.pop(0)
            tid_close = str(old.get("trade_id") or self._next_trade_id(state))
            orders.append(
                OrderIntent.create(
                    strategy_id=self.instance.strategy_id,
                    trade_id=tid_close,
                    instrument=self.instance.instrument,
                    account_mode=self.instance.account_mode,
                    side="sell",
                    order_type="market",
                    quantity=1,
                    reason="fifo_close",
                    requires_verification=False,
                    reduce_only=True,
                    bracket_role="close",
                    live_after_ts=bar.ts,
                )
            )
            state["pending_fifo_close"] = True
            state["fifo_closes"] = int(state.get("fifo_closes") or 0) + 1

        if will_add:
            tid = self._next_trade_id(state)
            # Lot booked on fill; reserve slot with signal ts for age tracking fallback
            orders.append(
                OrderIntent.create(
                    strategy_id=self.instance.strategy_id,
                    trade_id=tid,
                    instrument=self.instance.instrument,
                    account_mode=self.instance.account_mode,
                    side="buy",
                    order_type="market",
                    quantity=1,
                    reason="entry" if n_lots == 0 and fifo_idx is None else "add",
                    requires_verification=False,
                    bracket_role="entry",
                    live_after_ts=bar.ts,
                )
            )
            state["pending_entry"] = True
            state["pending_entry_trade_id"] = tid
            state["pending_entry_signal_ts"] = bar.ts
            state["signals"] = int(state.get("signals") or 0) + 1
        else:
            state["skipped_cap"] = int(state.get("skipped_cap") or 0) + 1

        state["lots"] = lots
        self._save_state(state)
        return StrategyActions(orders, [], [], [], [])

    def on_fill(self, fill, context: StrategyContext) -> StrategyActions:
        state = self._state()
        lots: List[Dict[str, Any]] = list(state.get("lots") or [])
        reason = str(getattr(fill, "reason", "") or "")
        side = str(getattr(fill, "side", "") or "").lower()

        # PaperBroker may rewrite reasons to generic entry/close — use side + pending flags.
        if side == "buy" or reason in {"entry", "add"}:
            if state.get("pending_entry") or reason in {"entry", "add"}:
                # One lot per unit filled
                qty = max(1, int(getattr(fill, "quantity", 1) or 1))
                for _ in range(qty):
                    lots.append(
                        {
                            "trade_id": fill.trade_id,
                            "entry_ts": fill.ts,
                            "entry_px": float(fill.price),
                            "signal_ts": state.get("pending_entry_signal_ts") or fill.ts,
                        }
                    )
                state["pending_entry"] = False
                state["pending_entry_trade_id"] = ""
                state["pending_entry_signal_ts"] = ""
                state["lots"] = lots
                self._save_state(state)
                return StrategyActions.empty()

        if side == "sell" or reason in {"fifo_close", "cycle_flatten", "close", "eod_flatten"}:
            if state.get("pending_flatten") or reason == "cycle_flatten":
                state["pending_flatten"] = False
                state["pending_flatten_qty"] = 0
                state["lots"] = []
                state["cycle_start_ts"] = fill.ts
                state["cycle_seq"] = int(state.get("cycle_seq") or 0) + 1
                self._save_state(state)
                return StrategyActions.empty()
            if state.get("pending_fifo_close") or reason == "fifo_close":
                state["pending_fifo_close"] = False
                # lots already popped on signal
                state["lots"] = lots
                self._save_state(state)
                return StrategyActions.empty()
            # Unsolicited/broker close: drop matching qty from front (FIFO)
            qty = max(1, int(getattr(fill, "quantity", 1) or 1))
            state["lots"] = lots[qty:] if len(lots) > qty else []
            state["pending_fifo_close"] = False
            self._save_state(state)
            return StrategyActions.empty()

        return StrategyActions.empty()

    def _update_st(self, bar: Bar) -> Optional[float]:
        h, l, c = float(bar.high), float(bar.low), float(bar.close)
        if self._prev_close is None:
            tr = h - l
        else:
            tr = max(h - l, abs(h - self._prev_close), abs(l - self._prev_close))
        atr_len = int(self.config["atr_len"])
        mult = float(self.config["atr_mult"])
        alpha = 1.0 / float(atr_len)
        self._atr = tr if self._atr is None else alpha * tr + (1.0 - alpha) * self._atr
        hl2 = 0.5 * (h + l)
        bu = hl2 + mult * self._atr
        bl = hl2 - mult * self._atr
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

        if self._bar_count < atr_len or self._atr <= 0:
            return None

        dev_pts = (c - self._st) if self._trend == 1 else (self._st - c)
        dev_atr = dev_pts / self._atr

        if self._trend != prev_trend and self._bar_count > atr_len:
            if self._cur_leg_max > 0:
                self._leg_peaks.append(self._cur_leg_max)
            self._cur_leg_max = max(0.0, dev_atr)
        else:
            self._cur_leg_max = max(self._cur_leg_max, dev_atr)

        return dev_atr

    def _state(self) -> Dict[str, Any]:
        s = dict(self.state or {})
        s.setdefault("trade_seq", 0)
        s.setdefault("lots", [])
        s.setdefault("cycle_start_ts", "")
        s.setdefault("cycle_seq", 0)
        s.setdefault("pending_entry", False)
        s.setdefault("pending_fifo_close", False)
        s.setdefault("pending_flatten", False)
        return s

    def _save_state(self, s: Dict[str, Any]) -> None:
        self.state = s
        self.save_state()

    def _next_trade_id(self, s: Dict[str, Any]) -> str:
        seq = int(s.get("trade_seq") or 0) + 1
        s["trade_seq"] = seq
        return f"{self.instance.strategy_id}_{seq:05d}"
