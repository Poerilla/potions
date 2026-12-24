"""Weekly 5m P75 SuperTrend Range Breakout (StrategyPlugin).

Strictly causal 5m RTH plugin for Engine + PaperBroker supporting both range sources:
  - ``range_source == "prev_week_last"``: active range for week W is week W-1's LAST
    causal 5m P75 trigger candle [low, high].
  - ``range_source == "curr_week_first"``: active range for week W is week W's FIRST
    causal 5m P75 trigger candle [low, high] (arms/trades only on subsequent bars).

Rules:
  - Price must visit inside [rng_lo, rng_hi] (low <= rng_hi and high >= rng_lo) to arm.
  - First 5m close outside range submits a market entry (``live_after_ts = bar.ts`` ->
    fills on next bar open with Engine slippage/spread).
  - SL = opposite range boundary (rng_lo for long, rng_hi for short).
  - Exit modes:
      * ``"all_6r"``: 3 contracts, all targeting 6R (or EOW flatten).
      * ``"ladder_be_tp1"``: 3 contracts (1 @ 1R, 1 @ 3R, 1 EOW runner); when 1R hits,
        move remaining SL(s) to BE.
      * ``"ladder_be_tp2"``: 3 contracts (1 @ 1R, 1 @ 3R, 1 EOW runner); when 3R hits,
        move runner SL to BE.
  - Friday EOW flatten at 15:50 NY (or first bar of new week if holiday early close).
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from ..models import Bar, CancelIntent, OrderIntent, StrategyActions
from .base import StrategyContext, StrategyPlugin


class WeeklyP755mStrategy(StrategyPlugin):
    strategy_type = "weekly_p75_5m"
    version = "v1"

    def __init__(self, store, instance):
        super().__init__(store, instance)
        self.config: Dict[str, Any] = {
            "timeframe": "5m",
            "atr_len": 14,
            "atr_mult": 3.0,
            "min_legs": 10,
            "range_source": "prev_week_last",  # "prev_week_last" | "curr_week_first"
            "long_only": False,
            "allowed_days": ["Mon", "Tue", "Wed", "Thu", "Fri"],
            "skip_1030_1200": False,
            "only_1200_1400": False,
            "only_0930_1030_and_1200_1400": False,
            "skip_gap_first_bar": False,
            "require_same_day_touch": False,
            "eod_flatten": False,
            "max_trades_per_week": 0,  # 0 => unlimited
            "exit_mode": "ladder_be_tp1",  # "ladder_be_tp1" | "ladder_be_tp2" | "all_6r" | "all_rr" | "all_atr"
            "rr": 6.0,
            "atr_target_mult": 10.0,
            "qty": 3,
        }
        try:
            self.config.update(json.loads(instance.config_json or "{}"))
        except json.JSONDecodeError:
            pass

        # Incremental ST state
        self._prev_close: Optional[float] = None
        self._atr_run: Optional[float] = None
        self._atr: Optional[float] = None
        self._fu: Optional[float] = None
        self._fl: Optional[float] = None
        self._trend = 1
        self._st: Optional[float] = None
        self._bar_count = 0

        # Causal leg-peak tracking
        self._leg_peaks: List[float] = []
        self._cur_leg_max: float = 0.0
        self._leg_triggered: bool = False
        self._p75: Optional[float] = None

        # Weekly / daily tracking
        self._cur_week: str = ""
        self._cur_day: str = ""
        self._week_last_p75: Optional[tuple] = None  # (lo, hi, atr)
        self._active_rng: Optional[tuple] = None  # (lo, hi, atr)
        self._armed: bool = False
        self._wk_trades: int = 0

    def _update_st(self, bar: Bar) -> Optional[float]:
        hi = float(bar.high)
        lo = float(bar.low)
        cl = float(bar.close)
        atr_len = int(self.config.get("atr_len") or 14)
        mult = float(self.config.get("atr_mult") or 3.0)
        alpha = 1.0 / float(atr_len)

        if self._prev_close is None:
            tr = hi - lo
            self._atr_run = tr
        else:
            tr = max(hi - lo, abs(hi - self._prev_close), abs(lo - self._prev_close))
            self._atr_run = alpha * tr + (1.0 - alpha) * float(self._atr_run)

        i = self._bar_count
        self._bar_count += 1
        if i < atr_len - 1:
            self._atr = None
            self._fu = None
            self._fl = None
            self._trend = 1
            self._st = None
            self._prev_close = cl
            return None

        self._atr = float(self._atr_run)
        hl2 = 0.5 * (hi + lo)
        bu = hl2 + mult * self._atr
        bl = hl2 - mult * self._atr

        if self._fu is None:
            fu = bu
            fl = bl
        else:
            pc = float(self._prev_close)
            fu = bu if (bu < self._fu or pc > self._fu) else self._fu
            fl = bl if (bl > self._fl or pc < self._fl) else self._fl

        prev_trend = self._trend
        if prev_trend == 1:
            trend = -1 if cl < fl else 1
        else:
            trend = 1 if cl > fu else -1

        if self._st is not None and trend != prev_trend:
            if self._cur_leg_max > 0.0:
                self._leg_peaks.append(self._cur_leg_max)
                if len(self._leg_peaks) >= int(self.config.get("min_legs") or 10):
                    self._p75 = float(np.percentile(self._leg_peaks, 75))
            self._cur_leg_max = 0.0
            self._leg_triggered = False

        self._fu = fu
        self._fl = fl
        self._trend = trend
        self._st = fl if trend == 1 else fu
        self._prev_close = cl

        if self._atr <= 0 or self._st is None:
            return None
        dev = (hi - self._st) / self._atr if self._trend == 1 else (self._st - lo) / self._atr
        if dev > self._cur_leg_max:
            self._cur_leg_max = dev
        return dev

    def _flatten_all(self, bar: Bar, context: StrategyContext, reason: str) -> StrategyActions:
        orders: List[OrderIntent] = []
        cancels: List[CancelIntent] = []
        for o in context.strategy_open_orders:
            cancels.append(CancelIntent(strategy_id=self.instance.strategy_id, broker_order_id=o.broker_order_id, reason=reason))
        qty = int(context.position_quantity)
        if qty != 0:
            side = "sell" if qty > 0 else "buy"
            state = self._state()
            orders.append(
                OrderIntent.create(
                    strategy_id=self.instance.strategy_id,
                    trade_id=str(state.get("active_trade_id") or "eow"),
                    instrument=self.instance.instrument,
                    account_mode=self.instance.account_mode,
                    side=side,
                    order_type="market",
                    quantity=abs(qty),
                    reason=reason,
                    requires_verification=False,
                    reduce_only=True,
                    bracket_role="close",
                    live_after_ts=bar.ts,
                )
            )
            state["pending_trade_id"] = ""
            self._save_state(state)
        return StrategyActions(orders, cancels, [], [], [])

    def on_bar_close(self, bar: Bar, context: StrategyContext) -> StrategyActions:
        if bar.timeframe != str(self.config["timeframe"]) or not bar.complete:
            return StrategyActions.empty()

        ts = pd.Timestamp(bar.ts)
        if ts.tzinfo is None:
            ts_ny = ts.tz_localize("America/New_York")
        else:
            ts_ny = ts.tz_convert("America/New_York")
        week_start = (ts_ny.tz_localize(None) - pd.Timedelta(days=ts_ny.weekday())).strftime("%Y-%m-%d")
        day_str = ts_ny.strftime("%Y-%m-%d")
        is_first_bar_of_day = day_str != self._cur_day
        if is_first_bar_of_day:
            self._cur_day = day_str
            if bool(self.config.get("require_same_day_touch")):
                self._armed = False

        # Week rollover handling
        roll_actions: Optional[StrategyActions] = None
        if week_start != self._cur_week:
            if self._cur_week and (context.position_quantity != 0 or context.strategy_open_orders):
                roll_actions = self._flatten_all(bar, context, "eow_roll")
            if str(self.config.get("range_source")) == "prev_week_last":
                self._active_rng = self._week_last_p75
            else:
                self._active_rng = None
            self._week_last_p75 = None
            self._cur_week = week_start
            self._armed = False
            self._wk_trades = 0

        dev_atr = self._update_st(bar)
        if dev_atr is not None and self._p75 is not None and dev_atr >= self._p75 and not self._leg_triggered:
            self._leg_triggered = True
            if float(bar.high) > float(bar.low) and self._atr:
                tup = (float(bar.low), float(bar.high), float(self._atr))
                self._week_last_p75 = tup
                if str(self.config.get("range_source")) == "curr_week_first" and self._active_rng is None:
                    self._active_rng = tup
                    # Do not enter on the exact trigger bar itself
                    return roll_actions if roll_actions is not None else StrategyActions.empty()

        if roll_actions is not None:
            return roll_actions

        # Daily EOD flatten (optional) or Friday EOW flatten at 15:50 NY (executes on 15:55 bar open)
        is_eod_time = ts_ny.hour > 15 or (ts_ny.hour == 15 and ts_ny.minute >= 50)
        if is_eod_time and (bool(self.config.get("eod_flatten")) or ts_ny.weekday() == 4):
            if context.position_quantity != 0 or context.strategy_open_orders:
                return self._flatten_all(bar, context, "eod_close" if bool(self.config.get("eod_flatten")) else "eow_close")
            return StrategyActions.empty()

        if self._active_rng is None:
            return StrategyActions.empty()

        rlo, rhi, patr = self._active_rng
        bar_touches_range = float(bar.low) <= rhi and float(bar.high) >= rlo
        if bar_touches_range:
            self._armed = True

        state = self._state()
        if context.position_quantity != 0 or state.get("pending_trade_id"):
            return StrategyActions.empty()

        max_wk = int(self.config.get("max_trades_per_week") or 0)
        if max_wk > 0 and self._wk_trades >= max_wk:
            return StrategyActions.empty()

        if not self._armed:
            return StrategyActions.empty()

        cl = float(bar.close)
        if cl > rhi:
            side = "buy"
            sl = rlo
        elif cl < rlo:
            side = "sell"
            sl = rhi
        else:
            return StrategyActions.empty()

        # Disarm on breakout close; check causal filters
        self._armed = False
        if bool(self.config.get("skip_gap_first_bar")) and is_first_bar_of_day and not bar_touches_range:
            return StrategyActions.empty()
        if bool(self.config.get("long_only")) and side != "buy":
            return StrategyActions.empty()

        dow = ts_ny.day_name()[:3]
        allowed_days = set(self.config.get("allowed_days") or ["Mon", "Tue", "Wed", "Thu", "Fri"])
        if dow not in allowed_days:
            return StrategyActions.empty()

        hr = ts_ny.hour + ts_ny.minute / 60.0
        if bool(self.config.get("skip_1030_1200")) and (10.5 <= hr < 12.0):
            return StrategyActions.empty()
        if bool(self.config.get("only_1200_1400")) and not (12.0 <= hr < 14.0):
            return StrategyActions.empty()
        if bool(self.config.get("only_0930_1030_and_1200_1400")) and not ((9.5 <= hr < 10.5) or (12.0 <= hr < 14.0)):
            return StrategyActions.empty()

        # Submit market entry (fills on next bar open via live_after_ts)
        self._wk_trades += 1
        trade_id = self._next_trade_id(state)
        qty = int(self.config.get("qty") or 3)
        state["pending_trade_id"] = trade_id
        state["pending_side"] = side
        state["pending_sl"] = float(sl)
        state["pending_patr"] = float(patr)
        self._save_state(state)

        order = OrderIntent.create(
            strategy_id=self.instance.strategy_id,
            trade_id=trade_id,
            instrument=self.instance.instrument,
            account_mode=self.instance.account_mode,
            side=side,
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
            ep = float(fill.price)
            side = str(state.get("pending_side") or "buy")
            exit_side = "sell" if side == "buy" else "buy"
            sgn = 1.0 if side == "buy" else -1.0
            sl = float(state.get("pending_sl") or 0.0)
            patr = float(state.get("pending_patr") or 0.0)
            r_pts = (ep - sl) * sgn
            state["pending_trade_id"] = ""
            state["active_trade_id"] = fill.trade_id
            state["entry_px"] = ep
            state["entry_side"] = side
            state["exit_side"] = exit_side

            if r_pts <= 0:
                orders.append(
                    OrderIntent.create(
                        strategy_id=self.instance.strategy_id,
                        trade_id=fill.trade_id,
                        instrument=self.instance.instrument,
                        account_mode=self.instance.account_mode,
                        side=exit_side,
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

            emode = str(self.config.get("exit_mode") or "ladder_be_tp1")
            if emode in ("all_6r", "all_rr", "all_atr"):
                if emode == "all_atr":
                    tp = ep + sgn * float(self.config.get("atr_target_mult") or 10.0) * patr
                else:
                    rr = 6.0 if emode == "all_6r" else float(self.config.get("rr") or 6.0)
                    tp = ep + sgn * rr * r_pts
                oco = f"{fill.trade_id}_all"
                orders.append(
                    OrderIntent.create(
                        strategy_id=self.instance.strategy_id,
                        trade_id=fill.trade_id,
                        instrument=self.instance.instrument,
                        account_mode=self.instance.account_mode,
                        side=exit_side,
                        order_type="stop",
                        quantity=int(fill.quantity),
                        stop_price=sl,
                        reason="sl_all",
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
                        quantity=int(fill.quantity),
                        limit_price=tp,
                        reason="tp_all",
                        requires_verification=False,
                        reduce_only=True,
                        bracket_role="target",
                        oco_group=oco,
                        live_after_ts=fill.ts,
                    )
                )
            else:
                # 3-unit ladder: u1 @ 1R, u2 @ 3R, u3 EOW runner (stop only)
                legs = [("tp1_1r", 1.0), ("tp2_3r", 3.0), ("runner", None)]
                for idx_u, (tag, mult) in enumerate(legs, start=1):
                    oco = f"{fill.trade_id}_u{idx_u}"
                    orders.append(
                        OrderIntent.create(
                            strategy_id=self.instance.strategy_id,
                            trade_id=fill.trade_id,
                            instrument=self.instance.instrument,
                            account_mode=self.instance.account_mode,
                            side=exit_side,
                            order_type="stop",
                            quantity=1,
                            stop_price=sl,
                            reason=f"sl_u{idx_u}",
                            requires_verification=False,
                            reduce_only=True,
                            bracket_role="stop",
                            oco_group=oco if mult is not None else "",
                            live_after_ts=fill.ts,
                        )
                    )
                    if mult is not None:
                        orders.append(
                            OrderIntent.create(
                                strategy_id=self.instance.strategy_id,
                                trade_id=fill.trade_id,
                                instrument=self.instance.instrument,
                                account_mode=self.instance.account_mode,
                                side=exit_side,
                                order_type="limit",
                                quantity=1,
                                limit_price=ep + sgn * mult * r_pts,
                                reason=tag,
                                requires_verification=False,
                                reduce_only=True,
                                bracket_role="target",
                                oco_group=oco,
                                live_after_ts=fill.ts,
                            )
                        )
            self._save_state(state)
            return StrategyActions(orders, cancels, [], [], [])

        # Move remaining stops to BE when TP1 or TP2 fills
        emode = str(self.config.get("exit_mode") or "ladder_be_tp1")
        move_reasons = []
        if emode == "ladder_be_tp1" and fill.reason == "tp1_1r":
            move_reasons = ["sl_u2", "sl_u3"]
        elif emode == "ladder_be_tp2" and fill.reason == "tp2_3r":
            move_reasons = ["sl_u3"]

        if move_reasons:
            ep = float(state.get("entry_px") or 0.0)
            exit_side = str(state.get("exit_side") or "sell")
            target_ocos = {f"{fill.trade_id}_u2"} if "sl_u2" in move_reasons else set()
            include_runner = "sl_u3" in move_reasons
            for o in context.strategy_open_orders:
                if o.trade_id == fill.trade_id and o.order_type == "stop" and o.reduce_only:
                    if (o.oco_group in target_ocos) or (include_runner and not o.oco_group):
                        cancels.append(CancelIntent(strategy_id=self.instance.strategy_id, broker_order_id=o.broker_order_id, reason="move_to_be"))
                        orders.append(
                            OrderIntent.create(
                                strategy_id=self.instance.strategy_id,
                                trade_id=fill.trade_id,
                                instrument=self.instance.instrument,
                                account_mode=self.instance.account_mode,
                                side=exit_side,
                                order_type="stop",
                                quantity=int(o.quantity),
                                stop_price=ep,
                                reason="sl_be",
                                requires_verification=False,
                                reduce_only=True,
                                bracket_role="stop",
                                oco_group=o.oco_group,
                                live_after_ts=fill.ts,
                            )
                        )
        return StrategyActions(orders, cancels, [], [], [])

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
