"""Daily P75 SuperTrend over-extension range V2B breakout (StrategyPlugin).

Causal daily-bar plugin for Engine + PaperBroker:
- Incremental EWM ATR(14) x 3.0 SuperTrend (matches ``compute_supertrend``).
- Tracks completed ST leg peak ``dev_atr`` causally; once ``min_legs`` legs have
  completed, ``p75_thresh`` is the expanding 75th percentile of prior leg peaks
  (or a fixed override if ``fixed_p75_atr`` > 0).
- When a bar prints ``dev_atr > p75_thresh``, its ``[low, high]`` becomes the
  active range until the next P75 bar.
- First daily close above ``high`` (long-only; optional ``after_march`` i.e.
  month >= 4) submits a market entry (``live_after_ts = bar.ts`` → fills on
  next bar open).
- On entry fill, places OCO bracket(s):
  - ``exit_mode == "rr"``: 1 contract, SL at range ``low``, TP at ``rr * R``.
  - ``exit_mode == "scale_1_1_1"``: 3 contracts (1 @ 0.5R, 1 @ 1.0R, 1 @ 3.0R),
    initial SL at range ``low``; when the 1.0R target fills, runner SL moves to BE.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from ..models import Bar, CancelIntent, OrderIntent, StrategyActions
from .base import StrategyContext, StrategyPlugin


class DailyP75RangeV2bStrategy(StrategyPlugin):
    strategy_type = "daily_p75_range_v2b"
    version = "v1"

    def __init__(self, store, instance):
        super().__init__(store, instance)
        self.config = {
            "timeframe": "1d",
            "atr_len": 14,
            "atr_mult": 3.0,
            "min_legs": 10,
            "fixed_p75_atr": 0.0,  # 0 => causal expanding P75
            "after_march": False,
            "exit_mode": "rr",  # "rr" | "scale_1_1_1" | "ladder"
            "rr": 2.0,
            "tp1_qty": 1,
            "tp2_qty": 1,
            "runner_qty": 1,
        }
        try:
            self.config.update(json.loads(instance.config_json or "{}"))
        except json.JSONDecodeError:
            pass

        # Incremental ST state
        self._prev_close: Optional[float] = None
        self._atr: Optional[float] = None
        self._fu: Optional[float] = None
        self._fl: Optional[float] = None
        self._trend = 1
        self._st: Optional[float] = None
        self._bar_count = 0

        # Causal leg-peak tracking
        self._leg_peaks: List[float] = []
        self._cur_leg_max: float = 0.0

        # Active P75 range
        self._rng_lo: Optional[float] = None
        self._rng_hi: Optional[float] = None
        self._rng_used: bool = False

    def on_bar_close(self, bar: Bar, context: StrategyContext) -> StrategyActions:
        if bar.timeframe != str(self.config["timeframe"]) or not bar.complete:
            return StrategyActions.empty()

        dev_atr = self._update_st(bar)
        if dev_atr is None:
            return StrategyActions.empty()

        # Check P75 threshold (strictly causal: uses completed prior legs only)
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

        # If already in a position or pending entry, let OCO brackets manage exit
        state = self._state()
        if context.position_quantity != 0 or state.get("pending_trade_id"):
            return StrategyActions.empty()

        if self._rng_hi is None or self._rng_lo is None or self._rng_used:
            return StrategyActions.empty()

        if bool(self.config.get("after_march")):
            ts = pd.Timestamp(bar.ts)
            if ts.month <= 3:
                return StrategyActions.empty()

        # Long-only V2B breakout: close > range high
        if float(bar.close) <= self._rng_hi:
            return StrategyActions.empty()

        self._rng_used = True
        trade_id = self._next_trade_id(state)
        emode = str(self.config.get("exit_mode") or "rr")
        if emode == "scale_1_1_1":
            qty = 3
        elif emode == "ladder":
            qty = int(self.config.get("tp1_qty", 0)) + int(self.config.get("tp2_qty", 0)) + int(self.config.get("runner_qty", 0))
            qty = max(1, qty)
        else:
            qty = 1
        state["pending_trade_id"] = trade_id
        state["pending_sl_lo"] = float(self._rng_lo)
        self._save_state(state)

        order = OrderIntent.create(
            strategy_id=self.instance.strategy_id,
            trade_id=trade_id,
            instrument=self.instance.instrument,
            account_mode=self.instance.account_mode,
            side="buy",
            order_type="market",
            quantity=qty,
            reason="entry",
            requires_verification=False,
            bracket_role="entry",
            live_after_ts=bar.ts,
        )
        return StrategyActions([order], [], [], [], [])

    def on_fill(self, fill, context: StrategyContext) -> StrategyActions:
        state = self._state()
        orders: List[OrderIntent] = []
        cancels: List[CancelIntent] = []

        if fill.reason == "entry":
            entry_px = float(fill.price)
            sl_lo = float(state.get("pending_sl_lo") or 0.0)
            r_pts = entry_px - sl_lo
            state["pending_trade_id"] = ""
            state["active_trade_id"] = fill.trade_id
            state["entry_px"] = entry_px
            state["sl_lo"] = sl_lo

            if r_pts <= 0:
                # Gapped below stop before fill — flatten immediately
                orders.append(
                    OrderIntent.create(
                        strategy_id=self.instance.strategy_id,
                        trade_id=fill.trade_id,
                        instrument=self.instance.instrument,
                        account_mode=self.instance.account_mode,
                        side="sell",
                        order_type="market",
                        quantity=int(fill.quantity),
                        reason="gap_invalid_flat",
                        requires_verification=False,
                        reduce_only=True,
                        bracket_role="close",
                        live_after_ts=fill.ts,
                    )
                )
                self._save_state(state)
                return StrategyActions(orders, cancels, [], [], [])

            mode = str(self.config.get("exit_mode") or "rr")
            if mode in {"scale_1_1_1", "ladder"}:
                if mode == "scale_1_1_1":
                    legs = [("tp1_05r", 0.5, 1), ("tp2_10r", 1.0, 1), ("tp3_30r", 3.0, 1)]
                else:
                    legs = [
                        ("tp1_05r", 0.5, int(self.config.get("tp1_qty", 0))),
                        ("tp2_10r", 1.0, int(self.config.get("tp2_qty", 0))),
                        ("tp3_30r", 3.0, int(self.config.get("runner_qty", 0))),
                    ]
                for idx_u, (tag, mult, q) in enumerate(legs, start=1):
                    if q <= 0:
                        continue
                    oco = f"{fill.trade_id}_u{idx_u}"
                    orders.append(
                        OrderIntent.create(
                            strategy_id=self.instance.strategy_id,
                            trade_id=fill.trade_id,
                            instrument=self.instance.instrument,
                            account_mode=self.instance.account_mode,
                            side="sell",
                            order_type="stop",
                            quantity=q,
                            stop_price=sl_lo,
                            reason=f"sl_u{idx_u}",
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
                            side="sell",
                            order_type="limit",
                            quantity=q,
                            limit_price=entry_px + mult * r_pts,
                            reason=tag,
                            requires_verification=False,
                            reduce_only=True,
                            bracket_role="target",
                            oco_group=oco,
                            live_after_ts=fill.ts,
                        )
                    )
            else:
                rr = float(self.config.get("rr") or 2.0)
                oco = f"{fill.trade_id}_exit"
                orders.append(
                    OrderIntent.create(
                        strategy_id=self.instance.strategy_id,
                        trade_id=fill.trade_id,
                        instrument=self.instance.instrument,
                        account_mode=self.instance.account_mode,
                        side="sell",
                        order_type="stop",
                        quantity=int(fill.quantity),
                        stop_price=sl_lo,
                        reason="stop",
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
                        side="sell",
                        order_type="limit",
                        quantity=int(fill.quantity),
                        limit_price=entry_px + rr * r_pts,
                        reason="target",
                        requires_verification=False,
                        reduce_only=True,
                        bracket_role="target",
                        oco_group=oco,
                        live_after_ts=fill.ts,
                    )
                )
            self._save_state(state)
            return StrategyActions(orders, cancels, [], [], [])

        # Move Unit 3 stop to BE when Unit 2 (1.0R) target fills
        if fill.reason == "tp2_10r" and context.position_quantity > 0:
            entry_px = float(state.get("entry_px") or 0.0)
            u3_oco = f"{fill.trade_id}_u3"
            u3_qty = 0
            for o in context.strategy_open_orders:
                if o.reduce_only and o.order_type == "stop" and o.oco_group == u3_oco:
                    u3_qty += int(o.quantity)
                    cancels.append(CancelIntent(self.instance.strategy_id, o.broker_order_id, "move_u3_be"))
            if u3_qty > 0:
                orders.append(
                    OrderIntent.create(
                        strategy_id=self.instance.strategy_id,
                        trade_id=fill.trade_id,
                        instrument=self.instance.instrument,
                        account_mode=self.instance.account_mode,
                        side="sell",
                        order_type="stop",
                        quantity=u3_qty,
                        stop_price=entry_px,
                        reason="sl_u3_be",
                        requires_verification=False,
                        reduce_only=True,
                        bracket_role="stop",
                        oco_group=u3_oco,
                        live_after_ts=fill.ts,
                    )
                )
            return StrategyActions(orders, cancels, [], [], [])

        if context.position_quantity == 0:
            state["active_trade_id"] = ""
            self._save_state(state)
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

        # Track leg peaks causally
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
        s.setdefault("pending_trade_id", "")
        s.setdefault("active_trade_id", "")
        return s

    def _save_state(self, s: Dict[str, Any]) -> None:
        self.state = s
        self.save_state()

    def _next_trade_id(self, s: Dict[str, Any]) -> str:
        seq = int(s.get("trade_seq") or 0) + 1
        s["trade_seq"] = seq
        return f"{self.instance.strategy_id}_{seq:05d}"
