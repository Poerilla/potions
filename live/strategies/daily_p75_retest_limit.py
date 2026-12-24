"""Daily P75 range breakout → retest limit (StrategyPlugin).

Causal daily-bar plugin:
- Same expanding P75 SuperTrend range as ``daily_p75_range_v2b``.
- Wait for a daily close beyond the range, then rest a limit at the broken
  edge. Long: close > high, buy limit at high. Short: close < low, sell limit
  at low. Default SL is the opposite range edge (`stop_r = 1.0`). `stop_r`
  places the stop that fraction of original range width from the broken edge.
- Family ladder: TP1 0.5R / TP2 1.0R / runner 3.0R on original range R
  (fill-to-far-edge). Any runner moves SL to breakeven when TP1 is hit.
- A new P75 range cancels resting entry limits and flattens open trades on
  the next bar, then waits for a breakout of the new range.
- Optional ``max_trades_per_range`` (0 = unlimited).
- ``sides``: ``long`` (default), ``short``, or ``both``. ``long_only`` remains
  the backward-compatible default when ``sides`` is unset.
- Optional causal width/ATR quartile policy (``cwatr_policy``). Empty policy
  leaves the unfiltered book unchanged. Width/ATR uses the P75-bar range
  width and SuperTrend ATR. The expanding quartile uses prior taken
  campaigns only, with a 40-campaign warm-up.
- Optional ``campaign_take_seqs`` (for example ``1,3``). Empty leaves the
  unfiltered cap book unchanged. Skipped filled-campaign opportunities keep
  a virtual lifecycle so later sequences stay aligned with the unfiltered
  cap. Opportunity sequence and executed campaign count both reset on a new
  P75 range.
- Optional research ``shifted_campaign2`` (default off). Maps the Monday OR
  shifted-primary second chance onto campaign 2 only: after campaign 1 fails
  to reach TP2, campaign 2 is armed only on the opposite P75 extreme.
  Campaigns 1 and 3 keep the original retest-limit geometry. Default off
  leaves every existing book unchanged.
"""

from __future__ import annotations

import csv
import json
import math
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from ..models import Bar, CancelIntent, OrderIntent, StrategyActions
from ..p75_shadow_fill import entry_limit_fill, make_spread, market_fill, protective_exit, stop_fill
from .base import StrategyContext, StrategyPlugin


class DailyP75RetestLimitStrategy(StrategyPlugin):
    strategy_type = "daily_p75_retest_limit"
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
            "long_only": True,
            "sides": "",
            "tp1_qty": 0,
            "tp2_qty": 1,
            "runner_qty": 0,
            "tp1_r": 0.5,
            "tp2_r": 1.0,
            "runner_r": 3.0,
            "max_trades_per_range": 0,
            "stop_r": 1.0,
            "cwatr_policy": "",
            "cwatr_min_hist": 40,
            "cwatr_skip_scope": "range",
            "runner_be": True,
            "campaign_take_seqs": "",
            "shadow_tick_size": 0.05,
            "shadow_slippage_ticks": 1.0,
            "shadow_point_value": 100.0,
            # Research-only. Default off preserves every banked book.
            "shifted_campaign2": False,
            "shifted_lifecycle": "independent",  # independent | matched
            "shifted_risk": "S1",  # S1 original planned target; S2 1R from fill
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
        self._rng_atr: Optional[float] = None
        self._range_seq = 0
        self._trades_this_range = 0
        self._opportunities_this_range = 0
        self._executed_this_range = 0
        self._range_blocked = False
        self._width_hist: List[float] = []
        self._last_bar_ts = ""
        self._shadow_spread = make_spread(float(self.config.get("shadow_tick_size") or 0.05))
        self._campaign_log: List[Dict[str, Any]] = []
        self._seq1_side = ""
        self._seq1_failed = False
        self._submitted_this_range = 0
        self._restore_cwatr_state()
        self._restore_campaign_state()

    def on_bar_close(self, bar: Bar, context: StrategyContext) -> StrategyActions:
        actions = self._on_bar_close_impl(bar, context)
        if (
            self._shadow_runtime_enabled()
            and bar.timeframe == str(self.config["timeframe"])
            and bar.complete
            and float(bar.high) > 0
            and float(bar.low) > 0
            and float(bar.high) >= float(bar.low)
        ):
            self._shadow_second_pass(bar)
        return actions

    def _on_bar_close_impl(self, bar: Bar, context: StrategyContext) -> StrategyActions:
        if bar.timeframe != str(self.config["timeframe"]) or not bar.complete:
            return StrategyActions.empty()
        if float(bar.high) <= 0 or float(bar.low) <= 0 or float(bar.high) < float(bar.low):
            return StrategyActions.empty()

        prev_close = self._prev_close
        prev_ts = self._last_bar_ts
        if self._shadow_runtime_enabled():
            self._advance_shadow(bar, prev_ts, prev_close)

        dev_atr = self._update_st(bar)
        self._last_bar_ts = str(bar.ts)
        if dev_atr is None:
            return StrategyActions.empty()

        new_range = self._maybe_set_range(bar, dev_atr)
        if new_range:
            return self._reset_for_new_range(bar, context)

        if self._shadow_runtime_enabled():
            self._maybe_cancel_shadow_opposite(bar)

        be_actions = self._maybe_arm_runner_be_from_bar(bar, context)
        state = self._state()

        if state.get("pending_flatten"):
            return be_actions

        if context.position_quantity != 0:
            return be_actions

        if self._shadow_busy():
            return be_actions

        if self._rng_hi is None or self._rng_lo is None:
            return be_actions

        cap = int(self.config.get("max_trades_per_range") or 0)
        cap_count = (
            self._opportunities_this_range
            if (self._shadow_enabled() or self._shifted_enabled())
            else self._trades_this_range
        )
        if cap > 0 and cap_count >= cap:
            return be_actions
        if self._range_blocked:
            return be_actions

        in_blackout = False
        if bool(self.config.get("after_march")):
            ts = pd.Timestamp(bar.ts)
            in_blackout = ts.month <= 3

        sides = self._sides()
        close = float(bar.close)
        long_bo = close > float(self._rng_hi)
        short_bo = close < float(self._rng_lo)
        want_long = (not in_blackout) and long_bo and sides in {"long", "both"}
        want_short = (not in_blackout) and short_bo and sides in {"short", "both"}

        working = self._working_entry(context)
        if state.get("pending_trade_id") and working is None:
            return be_actions
        cancels: List[CancelIntent] = list(be_actions.cancel_intents)
        if working is not None:
            working_side = str(working.side)
            opposite_raw = (working_side == "buy" and short_bo) or (working_side == "sell" and long_bo)
            if sides == "both" and opposite_raw:
                cancels.append(CancelIntent(self.instance.strategy_id, working.broker_order_id, "opposite_break_cancel"))
                pending_seq = int(state.get("pending_opportunity_seq") or 0)
                pending_shifted = bool(state.get("pending_shifted"))
                state["pending_trade_id"] = ""
                self._log_campaign(
                    {
                        "event": "cancel",
                        "executed": 0,
                        "opportunity_seq": pending_seq,
                        "range_seq": self._range_seq,
                        "side": "long" if working_side == "buy" else "short",
                        "ts": bar.ts,
                        "reason": "opposite_break_cancel",
                    }
                )
                if pending_shifted and pending_seq == 2:
                    # Missed shifted campaign 2 stays sequence 2; do not promote the next break.
                    self._opportunities_this_range = max(self._opportunities_this_range, 2)
                    state["opportunities_this_range"] = self._opportunities_this_range
                self._save_state(state)
            else:
                return be_actions
        elif in_blackout or (not want_long and not want_short):
            return be_actions

        width = float(self._rng_hi) - float(self._rng_lo)
        stop_r = float(self.config.get("stop_r") or 1.0)
        if width <= 0 or stop_r <= 0:
            return StrategyActions(list(be_actions.order_intents), cancels, [], [], [])
        allow, size_mult, bucket, width_atr = self._cwatr_decision()
        if not allow:
            if str(self.config.get("cwatr_skip_scope") or "range").strip().lower() != "entry":
                self._range_blocked = True
            state["cwatr_bucket"] = bucket
            state["cwatr_width_atr"] = width_atr
            state["range_blocked"] = self._range_blocked
            self._save_state(state)
            return StrategyActions(list(be_actions.order_intents), cancels, [], [], [])
        if want_long:
            side = "buy"
            limit_px = float(self._rng_hi)
            far_sl = float(self._rng_lo)
            sl_px = float(self._rng_hi) - stop_r * width
        elif want_short:
            side = "sell"
            limit_px = float(self._rng_lo)
            far_sl = float(self._rng_hi)
            sl_px = float(self._rng_lo) + stop_r * width
        else:
            return StrategyActions(list(be_actions.order_intents), cancels, [], [], [])

        qty = self._scaled_qty(self._entry_qty(), size_mult)
        if qty <= 0:
            return StrategyActions(list(be_actions.order_intents), cancels, [], [], [])
        next_seq = int(self._opportunities_this_range) + 1
        shifted_action = self._shifted_campaign2_gate(
            bar=bar,
            next_seq=next_seq,
            side=side,
            want_long=want_long,
            want_short=want_short,
            width=width,
            stop_r=stop_r,
            size_mult=size_mult,
            width_atr=width_atr,
            bucket=bucket,
            cancels=cancels,
            be_actions=be_actions,
        )
        if shifted_action is not None:
            return shifted_action
        if self._shadow_enabled() and not self._take_seq(next_seq):
            self._start_shadow(
                bar=bar,
                side=side,
                limit_px=limit_px,
                sl_px=sl_px,
                far_sl=far_sl,
                width=width,
                seq=next_seq,
                cancels=cancels,
            )
            return StrategyActions(list(be_actions.order_intents), cancels, [], [], [])
        trade_id = self._next_trade_id(state)
        state["pending_trade_id"] = trade_id
        state["pending_side"] = side
        state["pending_sl"] = sl_px
        state["pending_far_sl"] = far_sl
        state["pending_limit"] = limit_px
        state["pending_width_atr"] = width_atr
        state["pending_cwatr_bucket"] = bucket
        state["pending_size_mult"] = size_mult
        state["pending_qty"] = qty
        state["pending_opportunity_seq"] = next_seq
        state["pending_shifted"] = bool(self._shifted_enabled() and int(next_seq) == 2)
        state["pending_orig_target"] = (float(self._rng_hi) + width) if side == "buy" else (float(self._rng_lo) - width)
        state["opportunities_this_range"] = self._opportunities_this_range
        state["executed_this_range"] = self._executed_this_range
        self._submitted_this_range += 1
        state["submitted_this_range"] = self._submitted_this_range
        self._save_state(state)
        self._log_campaign(
            {
                "event": "submit",
                "executed": 1,
                "opportunity_seq": next_seq,
                "range_seq": self._range_seq,
                "trade_id": trade_id,
                "side": "long" if side == "buy" else "short",
                "ts": bar.ts,
                "price": limit_px,
                "limit_px": limit_px,
                "sl_px": sl_px,
                "reason": "submit",
            }
        )

        order = OrderIntent.create(
            strategy_id=self.instance.strategy_id,
            trade_id=trade_id,
            instrument=self.instance.instrument,
            account_mode=self.instance.account_mode,
            side=side,
            order_type="limit",
            quantity=qty,
            limit_price=limit_px,
            reason="entry",
            requires_verification=False,
            bracket_role="entry",
            bracket_stop_price=sl_px,
            live_after_ts=bar.ts,
        )
        return StrategyActions(
            list(be_actions.order_intents) + [order],
            cancels,
            [],
            [],
            [],
        )

    def on_fill(self, fill, context: StrategyContext) -> StrategyActions:
        state = self._state()
        orders: List[OrderIntent] = []
        cancels: List[CancelIntent] = []

        if fill.reason == "entry":
            entry_px = float(fill.price)
            side = str(state.get("pending_side") or fill.side or "buy")
            exit_side = "sell" if side == "buy" else "buy"
            sl_px = float(state.get("pending_sl") or 0.0)
            far_sl = float(state.get("pending_far_sl") or sl_px)
            r_pts = (entry_px - far_sl) if side == "buy" else (far_sl - entry_px)
            stop_pts = (entry_px - sl_px) if side == "buy" else (sl_px - entry_px)
            state["pending_trade_id"] = ""
            state["active_trade_id"] = fill.trade_id
            state["entry_px"] = entry_px
            state["entry_side"] = side
            state["exit_side"] = exit_side
            state["sl_px"] = sl_px
            state["runner_be"] = False
            state["active_opportunity_seq"] = int(state.get("pending_opportunity_seq") or self._opportunities_this_range)
            self._trades_this_range += 1
            self._executed_this_range += 1
            self._opportunities_this_range += 1
            state["trades_this_range"] = self._trades_this_range
            state["executed_this_range"] = self._executed_this_range
            state["opportunities_this_range"] = self._opportunities_this_range
            seq = int(state.get("pending_opportunity_seq") or self._opportunities_this_range)
            self._log_campaign(
                {
                    "event": "entry",
                    "executed": 1,
                    "opportunity_seq": seq,
                    "range_seq": self._range_seq,
                    "trade_id": fill.trade_id,
                    "side": "long" if side == "buy" else "short",
                    "ts": fill.ts,
                    "price": entry_px,
                    "limit_px": float(state.get("pending_limit") or 0.0),
                    "sl_px": sl_px,
                    "reason": "entry",
                }
            )
            pending_width = state.get("pending_width_atr")
            try:
                pending_width_f = float(pending_width)
            except (TypeError, ValueError):
                pending_width_f = float("nan")
            if math.isfinite(pending_width_f):
                self._width_hist.append(pending_width_f)
            state["cwatr_hist"] = list(self._width_hist)

            if r_pts <= 0 or stop_pts <= 0:
                orders.append(self._market_close(fill.trade_id, int(fill.quantity), fill.ts, "gap_invalid_flat", exit_side))
                self._save_state(state)
                return StrategyActions(orders, cancels, [], [], [])

            tp1_r = float(self.config.get("tp1_r") or 0.5)
            tp2_r = float(self.config.get("tp2_r") or 1.0)
            runner_r = float(self.config.get("runner_r") or 3.0)
            sgn = 1.0 if side == "buy" else -1.0
            seq = int(state.get("pending_opportunity_seq") or self._opportunities_this_range)
            use_orig_target = (
                self._shifted_enabled()
                and seq == 2
                and str(self.config.get("shifted_risk") or "S1").upper() == "S1"
                and state.get("pending_orig_target") not in (None, "")
            )
            orig_target = float(state.get("pending_orig_target") or 0.0)
            state["tp1_px"] = entry_px + sgn * tp1_r * r_pts
            legs = [
                ("tp1", tp1_r, int(self.config.get("tp1_qty", 0))),
                ("tp2", tp2_r, int(self.config.get("tp2_qty", 0))),
                ("runner", runner_r, int(self.config.get("runner_qty", 0))),
            ]
            size_mult = float(state.get("pending_size_mult") or 1.0)
            for idx_u, (tag, mult, q) in enumerate(legs, start=1):
                q = self._scaled_qty(q, size_mult)
                if q <= 0:
                    continue
                oco = f"{fill.trade_id}_u{idx_u}"
                if use_orig_target and tag == "tp2":
                    tp_px = orig_target
                else:
                    tp_px = entry_px + sgn * mult * r_pts
                orders.append(
                    OrderIntent.create(
                        strategy_id=self.instance.strategy_id,
                        trade_id=fill.trade_id,
                        instrument=self.instance.instrument,
                        account_mode=self.instance.account_mode,
                        side=exit_side,
                        order_type="stop",
                        quantity=q,
                        stop_price=sl_px,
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
                        side=exit_side,
                        order_type="limit",
                        quantity=q,
                        limit_price=tp_px,
                        reason=tag,
                        requires_verification=False,
                        reduce_only=True,
                        bracket_role=tag,
                        oco_group=oco,
                        live_after_ts=fill.ts,
                    )
                )
            self._save_state(state)
            return StrategyActions(orders, cancels, [], [], [])

        # PaperBroker stamps fill.reason from bracket_role, so TP1 must use role "tp1".
        if fill.reason in {"tp1", "tp1_05r"} and context.position_quantity != 0:
            if bool(self.config.get("runner_be", True)):
                return self._move_runner_to_be(fill.trade_id, fill.ts, context, state)
            return StrategyActions.empty()

        if fill.reason in {"new_range_flat", "gap_invalid_flat"} or context.position_quantity == 0:
            if context.position_quantity == 0:
                if fill.reason != "entry":
                    seq_done = int(state.get("active_opportunity_seq") or self._opportunities_this_range)
                    side_done = "long" if str(state.get("entry_side") or "") == "buy" else "short"
                    failed = str(fill.reason) != "tp2"
                    if seq_done == 1:
                        self._seq1_side = side_done
                        self._seq1_failed = failed
                        state["seq1_side"] = self._seq1_side
                        state["seq1_failed"] = self._seq1_failed
                    self._log_campaign(
                        {
                            "event": "exit",
                            "executed": 1,
                            "opportunity_seq": seq_done,
                            "range_seq": self._range_seq,
                            "trade_id": fill.trade_id,
                            "side": side_done,
                            "ts": fill.ts,
                            "price": float(fill.price),
                            "reason": str(fill.reason),
                        }
                    )
                state["active_trade_id"] = ""
                state["pending_flatten"] = False
                state["pending_trade_id"] = ""
                self._save_state(state)
        return StrategyActions.empty()

    def _sides(self) -> str:
        raw = str(self.config.get("sides") or "").strip().lower()
        if raw in {"long", "short", "both"}:
            return raw
        return "long" if bool(self.config.get("long_only", True)) else "both"

    def _maybe_set_range(self, bar: Bar, dev_atr: float) -> bool:
        fixed = float(self.config.get("fixed_p75_atr") or 0.0)
        if fixed > 0.0:
            p75 = fixed
        elif len(self._leg_peaks) >= int(self.config.get("min_legs") or 10):
            p75 = float(np.quantile(self._leg_peaks, 0.75))
        else:
            return False
        if dev_atr > p75 and float(bar.high) > float(bar.low):
            self._rng_lo = float(bar.low)
            self._rng_hi = float(bar.high)
            self._rng_atr = float(self._atr) if self._atr is not None else None
            self._range_seq += 1
            self._trades_this_range = 0
            self._opportunities_this_range = 0
            self._executed_this_range = 0
            self._submitted_this_range = 0
            self._seq1_side = ""
            self._seq1_failed = False
            self._range_blocked = False
            return True
        return False

    def _reset_for_new_range(self, bar: Bar, context: StrategyContext) -> StrategyActions:
        state = self._state()
        orders: List[OrderIntent] = []
        cancels: List[CancelIntent] = []
        for o in context.strategy_open_orders:
            cancels.append(CancelIntent(self.instance.strategy_id, o.broker_order_id, "new_range_cancel"))
        qty = int(context.position_quantity)
        if qty != 0:
            trade_id = str(state.get("active_trade_id") or state.get("pending_trade_id") or self._next_trade_id(state))
            side = "sell" if qty > 0 else "buy"
            orders.append(
                OrderIntent.create(
                    strategy_id=self.instance.strategy_id,
                    trade_id=trade_id,
                    instrument=self.instance.instrument,
                    account_mode=self.instance.account_mode,
                    side=side,
                    order_type="market",
                    quantity=abs(qty),
                    reason="new_range_flat",
                    requires_verification=False,
                    reduce_only=True,
                    bracket_role="close",
                    live_after_ts=bar.ts,
                )
            )
            state["pending_flatten"] = True
        else:
            state["pending_flatten"] = False
        if self._shadow_runtime_enabled():
            self._shadow_on_new_range(bar)
            state = self._state()
        state["pending_trade_id"] = ""
        state["range_seq"] = self._range_seq
        state["trades_this_range"] = 0
        state["opportunities_this_range"] = 0
        state["executed_this_range"] = 0
        state["submitted_this_range"] = 0
        state["seq1_side"] = ""
        state["seq1_failed"] = False
        state["range_blocked"] = False
        state["rng_atr"] = self._rng_atr
        self._save_shadow_state(state)
        self._save_state(state)
        return StrategyActions(orders, cancels, [], [], [])

    def _maybe_arm_runner_be_from_bar(self, bar: Bar, context: StrategyContext) -> StrategyActions:
        if context.position_quantity == 0:
            return StrategyActions.empty()
        if not bool(self.config.get("runner_be", True)):
            return StrategyActions.empty()
        if int(self.config.get("runner_qty") or 0) <= 0:
            return StrategyActions.empty()
        if int(self.config.get("tp1_qty") or 0) > 0:
            return StrategyActions.empty()
        state = self._state()
        if state.get("runner_be") or state.get("pending_flatten"):
            return StrategyActions.empty()
        tp1_px = float(state.get("tp1_px") or 0.0)
        if tp1_px <= 0:
            return StrategyActions.empty()
        long_pos = context.position_quantity > 0
        tagged = float(bar.high) >= tp1_px if long_pos else float(bar.low) <= tp1_px
        if not tagged:
            return StrategyActions.empty()
        trade_id = str(state.get("active_trade_id") or "")
        if not trade_id:
            return StrategyActions.empty()
        return self._move_runner_to_be(trade_id, bar.ts, context, state)

    def _move_runner_to_be(self, trade_id: str, ts: str, context: StrategyContext, state: Dict[str, Any]) -> StrategyActions:
        entry_px = float(state.get("entry_px") or 0.0)
        runner_qty = int(self.config.get("runner_qty") or 0)
        if entry_px <= 0 or runner_qty <= 0:
            return StrategyActions.empty()
        exit_side = "sell" if context.position_quantity > 0 else "buy"
        u3_oco = f"{trade_id}_u3"
        orders: List[OrderIntent] = []
        cancels: List[CancelIntent] = []
        u3_qty = 0
        for o in context.strategy_open_orders:
            if o.reduce_only and o.order_type == "stop" and o.oco_group == u3_oco:
                u3_qty += int(o.quantity)
                cancels.append(CancelIntent(self.instance.strategy_id, o.broker_order_id, "move_u3_be"))
        if u3_qty <= 0:
            u3_qty = min(runner_qty, abs(int(context.position_quantity)))
        if u3_qty > 0:
            orders.append(
                OrderIntent.create(
                    strategy_id=self.instance.strategy_id,
                    trade_id=trade_id,
                    instrument=self.instance.instrument,
                    account_mode=self.instance.account_mode,
                    side=exit_side,
                    order_type="stop",
                    quantity=u3_qty,
                    stop_price=entry_px,
                    reason="sl_u3_be",
                    requires_verification=False,
                    reduce_only=True,
                    bracket_role="stop",
                    oco_group=u3_oco,
                    live_after_ts=ts,
                )
            )
            state["runner_be"] = True
            self._save_state(state)
        return StrategyActions(orders, cancels, [], [], [])

    def _working_entry(self, context: StrategyContext):
        for o in context.strategy_open_orders:
            if (not o.reduce_only) and o.order_type == "limit" and str(o.bracket_role or "") == "entry":
                return o
        return None

    def _has_working_entry(self, context: StrategyContext) -> bool:
        return self._working_entry(context) is not None

    def _entry_qty(self) -> int:
        qty = int(self.config.get("tp1_qty", 0)) + int(self.config.get("tp2_qty", 0)) + int(self.config.get("runner_qty", 0))
        return max(1, qty)

    def _scaled_qty(self, qty: int, size_mult: float) -> int:
        if qty <= 0 or size_mult <= 0:
            return 0
        scaled = int(round(float(qty) * float(size_mult)))
        return max(1, scaled) if size_mult > 0 else 0

    def _restore_cwatr_state(self) -> None:
        state = dict(self.state or {})
        hist = state.get("cwatr_hist") or []
        out: List[float] = []
        for value in hist:
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(number):
                out.append(number)
        self._width_hist = out
        self._range_blocked = bool(state.get("range_blocked"))
        if state.get("rng_atr") not in (None, ""):
            try:
                self._rng_atr = float(state.get("rng_atr"))
            except (TypeError, ValueError):
                self._rng_atr = None

    def _width_atr(self) -> float:
        if self._rng_hi is None or self._rng_lo is None:
            return float("nan")
        width = float(self._rng_hi) - float(self._rng_lo)
        atr = float(self._rng_atr) if self._rng_atr is not None else float("nan")
        if width <= 0 or not math.isfinite(atr) or atr <= 0:
            return float("nan")
        return width / atr

    def _cwatr_bucket(self, width_atr: float) -> str:
        min_hist = int(self.config.get("cwatr_min_hist") or 40)
        if (not math.isfinite(width_atr)) or len(self._width_hist) < min_hist:
            return "cwatr_warmup"
        cuts = np.quantile(np.asarray(self._width_hist, dtype=float), [0.25, 0.50, 0.75])
        idx = int(np.searchsorted(cuts, float(width_atr), side="right"))
        return "cwatr%d" % (idx + 1)

    def _cwatr_size_map(self) -> Optional[Dict[str, float]]:
        policy = str(self.config.get("cwatr_policy") or "").strip().lower()
        maps = {
            "skip_cwatr1": {"cwatr1": 0.0, "cwatr2": 1.0, "cwatr3": 1.0, "cwatr4": 1.0, "cwatr_warmup": 1.0},
            "baseline": {"cwatr1": 1.0, "cwatr2": 1.0, "cwatr3": 1.0, "cwatr4": 1.0, "cwatr_warmup": 1.0},
            "conservative": {"cwatr1": 0.5, "cwatr2": 1.0, "cwatr3": 1.0, "cwatr4": 1.0, "cwatr_warmup": 1.0},
            "narrow_exclusion": {"cwatr1": 0.0, "cwatr2": 1.0, "cwatr3": 1.0, "cwatr4": 1.0, "cwatr_warmup": 1.0},
            "moderate": {"cwatr1": 0.5, "cwatr2": 1.25, "cwatr3": 1.25, "cwatr4": 1.0, "cwatr_warmup": 1.0},
            "stronger": {"cwatr1": 0.0, "cwatr2": 1.5, "cwatr3": 1.5, "cwatr4": 1.0, "cwatr_warmup": 1.0},
        }
        return maps.get(policy)

    def _cwatr_decision(self) -> Tuple[bool, float, str, float]:
        width_atr = self._width_atr()
        size_map = self._cwatr_size_map()
        if not size_map:
            return True, 1.0, "off", width_atr
        bucket = self._cwatr_bucket(width_atr)
        size_mult = float(size_map.get(bucket, 1.0))
        if size_mult <= 0:
            return False, 0.0, bucket, width_atr
        return True, size_mult, bucket, width_atr

    def _market_close(self, trade_id: str, qty: int, ts: str, reason: str, side: str = "sell") -> OrderIntent:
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

    def _take_seq_set(self) -> List[int]:
        raw = self.config.get("campaign_take_seqs")
        if raw is None or raw == "":
            return []
        if isinstance(raw, (list, tuple)):
            vals = raw
        else:
            vals = str(raw).replace(";", ",").split(",")
        out: List[int] = []
        for item in vals:
            try:
                seq = int(str(item).strip())
            except (TypeError, ValueError):
                continue
            if seq > 0 and seq not in out:
                out.append(seq)
        return out

    def _shifted_enabled(self) -> bool:
        return bool(self.config.get("shifted_campaign2"))

    def _shifted_lifecycle(self) -> str:
        raw = str(self.config.get("shifted_lifecycle") or "independent").strip().lower()
        return raw if raw in {"independent", "matched"} else "independent"

    def _campaign_log_enabled(self) -> bool:
        return bool(self._shadow_enabled() or self._shifted_enabled())

    def _opposite_side(self, side: str) -> str:
        token = str(side or "").strip().lower()
        if token in {"long", "buy"}:
            return "sell"
        if token in {"short", "sell"}:
            return "buy"
        return ""

    def _shifted_campaign2_gate(
        self,
        *,
        bar: Bar,
        next_seq: int,
        side: str,
        want_long: bool,
        want_short: bool,
        width: float,
        stop_r: float,
        size_mult: float,
        width_atr: float,
        bucket: str,
        cancels: List[CancelIntent],
        be_actions: StrategyActions,
    ) -> Optional[StrategyActions]:
        """Return actions when shifted campaign 2 consumes this breakout; else None."""
        if not self._shifted_enabled() or int(next_seq) != 2:
            return None
        orig_side = side
        orig_limit = float(self._rng_hi) if orig_side == "buy" else float(self._rng_lo)
        orig_far = float(self._rng_lo) if orig_side == "buy" else float(self._rng_hi)
        orig_sl = (
            float(self._rng_hi) - stop_r * width if orig_side == "buy" else float(self._rng_lo) + stop_r * width
        )
        seq1_side = str(self._seq1_side or "")
        seq1_failed = bool(self._seq1_failed)
        required = self._opposite_side(seq1_side)
        lifecycle = self._shifted_lifecycle()
        orig_is_opposite = bool(required) and orig_side == required

        def _shadow_original(reason: str) -> StrategyActions:
            self._log_campaign(
                {
                    "event": "shift_skip",
                    "executed": 0,
                    "opportunity_seq": 2,
                    "range_seq": self._range_seq,
                    "side": "long" if orig_side == "buy" else "short",
                    "ts": bar.ts,
                    "price": orig_limit,
                    "limit_px": orig_limit,
                    "sl_px": orig_sl,
                    "reason": reason,
                }
            )
            self._start_shadow(
                bar=bar,
                side=orig_side,
                limit_px=orig_limit,
                sl_px=orig_sl,
                far_sl=orig_far,
                width=width,
                seq=2,
                cancels=cancels,
            )
            return StrategyActions(list(be_actions.order_intents), cancels, [], [], [])

        if not seq1_failed or not required:
            # Monday OR arms the shifted primary only after a failed first leg.
            if lifecycle == "matched" or self._shadow_enabled():
                return _shadow_original("seq1_not_failed" if not seq1_failed else "seq1_side_unknown")
            # Independent: consume the original second opportunity without a fill.
            self._opportunities_this_range = max(self._opportunities_this_range, 2)
            state = self._state()
            state["opportunities_this_range"] = self._opportunities_this_range
            self._save_state(state)
            self._log_campaign(
                {
                    "event": "shift_skip",
                    "executed": 0,
                    "opportunity_seq": 2,
                    "range_seq": self._range_seq,
                    "side": "long" if orig_side == "buy" else "short",
                    "ts": bar.ts,
                    "price": orig_limit,
                    "limit_px": orig_limit,
                    "sl_px": orig_sl,
                    "reason": "seq1_not_failed",
                }
            )
            return StrategyActions(list(be_actions.order_intents), cancels, [], [], [])

        if orig_is_opposite:
            # Same opportunity as the original opposite second campaign; submit shifted
            # resting limit at the opposite P75 edge (identical boundary, inherited side shift).
            return None

        # Same-side repeated break after a failed campaign 1.
        if lifecycle == "matched":
            return _shadow_original("same_side_after_fail")
        # Independent: remain armed for the opposite extreme; do not consume seq 2.
        self._log_campaign(
            {
                "event": "shift_wait",
                "executed": 0,
                "opportunity_seq": 2,
                "range_seq": self._range_seq,
                "side": "long" if orig_side == "buy" else "short",
                "ts": bar.ts,
                "price": orig_limit,
                "limit_px": orig_limit,
                "sl_px": orig_sl,
                "reason": "wait_opposite_extreme",
            }
        )
        return StrategyActions(list(be_actions.order_intents), cancels, [], [], [])

    def _shadow_enabled(self) -> bool:
        return bool(self._take_seq_set())

    def _shadow_runtime_enabled(self) -> bool:
        return bool(self._shadow_enabled() or self._shifted_enabled())

    def _take_seq(self, seq: int) -> bool:
        take = self._take_seq_set()
        if not take:
            return True
        return int(seq) in take

    def _shadow_state(self) -> Dict[str, Any]:
        state = self._state()
        shadow = dict(state.get("shadow") or {})
        return shadow

    def _shadow_busy(self) -> bool:
        if not self._shadow_runtime_enabled():
            return False
        shadow = self._shadow_state()
        return str(shadow.get("phase") or "") in {"working", "in_trade", "pending_flatten"}

    def _restore_campaign_state(self) -> None:
        state = dict(self.state or {})
        try:
            self._opportunities_this_range = int(state.get("opportunities_this_range") or 0)
        except (TypeError, ValueError):
            self._opportunities_this_range = 0
        try:
            self._executed_this_range = int(state.get("executed_this_range") or 0)
        except (TypeError, ValueError):
            self._executed_this_range = 0
        try:
            self._submitted_this_range = int(state.get("submitted_this_range") or 0)
        except (TypeError, ValueError):
            self._submitted_this_range = 0
        self._seq1_side = str(state.get("seq1_side") or "")
        self._seq1_failed = bool(state.get("seq1_failed"))
        if state.get("last_bar_ts"):
            self._last_bar_ts = str(state.get("last_bar_ts"))

    def _save_shadow_state(self, state: Dict[str, Any]) -> None:
        state["opportunities_this_range"] = self._opportunities_this_range
        state["executed_this_range"] = self._executed_this_range
        state["submitted_this_range"] = self._submitted_this_range
        state["seq1_side"] = self._seq1_side
        state["seq1_failed"] = self._seq1_failed
        state["last_bar_ts"] = self._last_bar_ts
        if "shadow" not in state:
            state["shadow"] = {}

    def _shadow_tick(self) -> float:
        return float(self.config.get("shadow_tick_size") or 0.05)

    def _shadow_slip(self) -> float:
        return float(self.config.get("shadow_slippage_ticks") or 1.0)

    def _shadow_point_value(self) -> float:
        return float(self.config.get("shadow_point_value") or 100.0)

    def _start_shadow(
        self,
        *,
        bar: Bar,
        side: str,
        limit_px: float,
        sl_px: float,
        far_sl: float,
        width: float,
        seq: int,
        cancels: List[CancelIntent],
    ) -> None:
        state = self._state()
        shadow = {
            "phase": "working",
            "seq": int(seq),
            "range_seq": int(self._range_seq),
            "side": side,
            "limit_px": float(limit_px),
            "sl_px": float(sl_px),
            "far_sl": float(far_sl),
            "width": float(width),
            "live_after_ts": str(bar.ts),
            "signal_ts": str(bar.ts),
            "entry_px": 0.0,
            "entry_ts": "",
            "tp_px": 0.0,
        }
        state["shadow"] = shadow
        state["pending_opportunity_seq"] = int(seq)
        self._save_shadow_state(state)
        self._save_state(state)
        self._log_campaign(
            {
                "event": "signal",
                "executed": 0,
                "opportunity_seq": int(seq),
                "range_seq": self._range_seq,
                "trade_id": "shadow_%s_%05d" % (self.instance.strategy_id, int(state.get("trade_seq") or 0) + 1),
                "side": "long" if side == "buy" else "short",
                "ts": bar.ts,
                "price": float(limit_px),
                "limit_px": float(limit_px),
                "sl_px": float(sl_px),
                "reason": "shadow_signal",
            }
        )

    def _maybe_cancel_shadow_opposite(self, bar: Bar) -> None:
        shadow = self._shadow_state()
        if str(shadow.get("phase") or "") != "working":
            return
        if self._rng_hi is None or self._rng_lo is None:
            return
        close = float(bar.close)
        long_bo = close > float(self._rng_hi)
        short_bo = close < float(self._rng_lo)
        working_side = str(shadow.get("side") or "")
        opposite = (working_side == "buy" and short_bo) or (working_side == "sell" and long_bo)
        if self._sides() == "both" and opposite:
            self._log_campaign(
                {
                    "event": "cancel",
                    "executed": 0,
                    "opportunity_seq": int(shadow.get("seq") or 0),
                    "range_seq": int(shadow.get("range_seq") or self._range_seq),
                    "trade_id": "",
                    "side": "long" if working_side == "buy" else "short",
                    "ts": bar.ts,
                    "price": float(shadow.get("limit_px") or 0.0),
                    "reason": "opposite_break_cancel",
                }
            )
            state = self._state()
            state["shadow"] = {}
            self._save_shadow_state(state)
            self._save_state(state)

    def _shadow_on_new_range(self, bar: Bar) -> None:
        shadow = self._shadow_state()
        phase = str(shadow.get("phase") or "")
        if phase == "working":
            self._log_campaign(
                {
                    "event": "cancel",
                    "executed": 0,
                    "opportunity_seq": int(shadow.get("seq") or 0),
                    "range_seq": int(shadow.get("range_seq") or 0),
                    "trade_id": "",
                    "side": "long" if str(shadow.get("side") or "") == "buy" else "short",
                    "ts": bar.ts,
                    "price": float(shadow.get("limit_px") or 0.0),
                    "reason": "new_range_cancel",
                }
            )
            state = self._state()
            state["shadow"] = {}
            self._save_state(state)
            return
        if phase == "in_trade":
            shadow["phase"] = "pending_flatten"
            shadow["flatten_live_after_ts"] = str(bar.ts)
            state = self._state()
            state["shadow"] = shadow
            self._save_state(state)

    def _complete_shadow(self, bar: Bar, exit_px: float, reason: str) -> None:
        shadow = self._shadow_state()
        side = str(shadow.get("side") or "buy")
        entry_px = float(shadow.get("entry_px") or 0.0)
        points = (float(exit_px) - entry_px) if side == "buy" else (entry_px - float(exit_px))
        net = points * self._shadow_point_value()
        self._log_campaign(
            {
                "event": "exit",
                "executed": 0,
                "opportunity_seq": int(shadow.get("seq") or 0),
                "range_seq": int(shadow.get("range_seq") or self._range_seq),
                "trade_id": str(shadow.get("trade_id") or ""),
                "side": "long" if side == "buy" else "short",
                "ts": bar.ts,
                "price": float(exit_px),
                "entry_px": entry_px,
                "entry_ts": str(shadow.get("entry_ts") or ""),
                "reason": reason,
                "net_usd": net,
            }
        )
        seq_done = int(shadow.get("seq") or 0)
        side_done = "long" if side == "buy" else "short"
        if seq_done == 1:
            self._seq1_side = side_done
            self._seq1_failed = str(reason) != "tp2"
        state = self._state()
        state["shadow"] = {}
        state["seq1_side"] = self._seq1_side
        state["seq1_failed"] = self._seq1_failed
        self._save_shadow_state(state)
        self._save_state(state)

    def _advance_shadow(self, bar: Bar, prev_ts: str, prev_close: Optional[float]) -> None:
        shadow = self._shadow_state()
        phase = str(shadow.get("phase") or "")
        if not phase:
            return
        tick = self._shadow_tick()
        slip = self._shadow_slip()
        spread = self._shadow_spread
        if phase == "pending_flatten":
            side = "sell" if str(shadow.get("side") or "") == "buy" else "buy"
            px = market_fill(
                side=side,
                live_after_ts=str(shadow.get("flatten_live_after_ts") or ""),
                bar=bar,
                spread=spread,
                slippage_ticks=slip,
                tick=tick,
            )
            if px is not None:
                self._complete_shadow(bar, px, "new_range_flat")
            return
        if phase == "working":
            px = entry_limit_fill(
                side=str(shadow.get("side") or "buy"),
                limit_px=float(shadow.get("limit_px") or 0.0),
                stop_px=float(shadow.get("sl_px") or 0.0),
                live_after_ts=str(shadow.get("live_after_ts") or ""),
                bar=bar,
                prev_ts=prev_ts,
                prev_close=prev_close,
                spread=spread,
            )
            if px is None:
                return
            self._shadow_enter(bar, px)
            self._shadow_same_bar_stop(bar)
            return
        if phase == "in_trade":
            if str(shadow.get("entry_ts") or "") == str(bar.ts):
                return
            hit = protective_exit(
                entry_side=str(shadow.get("side") or "buy"),
                sl_px=float(shadow.get("sl_px") or 0.0),
                tp_px=float(shadow.get("tp_px") or 0.0),
                live_after_ts=str(shadow.get("protect_live_after_ts") or shadow.get("entry_ts") or ""),
                bar=bar,
                spread=spread,
                slippage_ticks=slip,
                tick=tick,
            )
            if hit is not None:
                self._complete_shadow(bar, hit[0], hit[1])

    def _shadow_enter(self, bar: Bar, px: float) -> None:
        shadow = self._shadow_state()
        far_sl = float(shadow.get("far_sl") or shadow.get("sl_px") or 0.0)
        r_pts = (float(px) - far_sl) if str(shadow.get("side")) == "buy" else (far_sl - float(px))
        tp2_r = float(self.config.get("tp2_r") or 1.0)
        sgn = 1.0 if str(shadow.get("side")) == "buy" else -1.0
        shadow["phase"] = "in_trade"
        shadow["entry_px"] = float(px)
        shadow["entry_ts"] = str(bar.ts)
        shadow["protect_live_after_ts"] = str(bar.ts)
        shadow["tp_px"] = float(px) + sgn * tp2_r * r_pts if r_pts > 0 else float(shadow.get("limit_px") or px)
        shadow["trade_id"] = "shadow_%s_%05d" % (self.instance.strategy_id, int(shadow.get("seq") or 0))
        self._opportunities_this_range += 1
        self._log_campaign(
            {
                "event": "entry",
                "executed": 0,
                "opportunity_seq": int(shadow.get("seq") or 0),
                "range_seq": int(shadow.get("range_seq") or self._range_seq),
                "trade_id": shadow["trade_id"],
                "side": "long" if str(shadow.get("side")) == "buy" else "short",
                "ts": bar.ts,
                "price": float(px),
                "limit_px": float(shadow.get("limit_px") or 0.0),
                "sl_px": float(shadow.get("sl_px") or 0.0),
                "reason": "shadow_entry",
            }
        )
        state = self._state()
        state["shadow"] = shadow
        self._save_shadow_state(state)
        self._save_state(state)

    def _shadow_second_pass(self, bar: Bar) -> None:
        shadow = self._shadow_state()
        phase = str(shadow.get("phase") or "")
        if phase == "working":
            px = entry_limit_fill(
                side=str(shadow.get("side") or "buy"),
                limit_px=float(shadow.get("limit_px") or 0.0),
                stop_px=float(shadow.get("sl_px") or 0.0),
                live_after_ts=str(shadow.get("live_after_ts") or ""),
                bar=bar,
                prev_ts=str(bar.ts),
                prev_close=float(bar.close),
                spread=self._shadow_spread,
            )
            if px is not None:
                self._shadow_enter(bar, px)
                self._shadow_same_bar_stop(bar)
                return
        if phase in {"in_trade", "pending_flatten"} and str(shadow.get("entry_ts") or "") == str(bar.ts):
            self._shadow_same_bar_stop(bar)

    def _shadow_same_bar_stop(self, bar: Bar) -> None:
        shadow = self._shadow_state()
        if str(shadow.get("phase") or "") not in {"in_trade", "pending_flatten"}:
            return
        if str(shadow.get("entry_ts") or "") != str(bar.ts):
            return
        exit_side = "sell" if str(shadow.get("side") or "") == "buy" else "buy"
        stop_px = stop_fill(
            side=exit_side,
            stop_px=float(shadow.get("sl_px") or 0.0),
            live_after_ts="",
            bar=bar,
            spread=self._shadow_spread,
            slippage_ticks=self._shadow_slip(),
            tick=self._shadow_tick(),
        )
        if stop_px is not None:
            self._complete_shadow(bar, stop_px, "stop")

    def _log_campaign(self, row: Dict[str, Any]) -> None:
        if not self._campaign_log_enabled():
            return
        path = self.store.root / "campaign_log.csv"
        fieldnames = [
            "event",
            "executed",
            "opportunity_seq",
            "range_seq",
            "trade_id",
            "side",
            "ts",
            "price",
            "limit_px",
            "sl_px",
            "entry_px",
            "entry_ts",
            "reason",
            "net_usd",
        ]
        new_file = not path.exists()
        with path.open("a", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
            if new_file:
                writer.writeheader()
            writer.writerow({k: row.get(k, "") for k in fieldnames})

    def _state(self) -> Dict[str, Any]:
        s = dict(self.state or {})
        s.setdefault("trade_seq", 0)
        s.setdefault("pending_trade_id", "")
        s.setdefault("active_trade_id", "")
        s.setdefault("pending_flatten", False)
        s.setdefault("runner_be", False)
        s.setdefault("pending_side", "buy")
        s.setdefault("pending_far_sl", 0.0)
        return s

    def _save_state(self, s: Dict[str, Any]) -> None:
        self.state = s
        self.save_state()

    def _next_trade_id(self, s: Dict[str, Any]) -> str:
        seq = int(s.get("trade_seq") or 0) + 1
        s["trade_seq"] = seq
        return f"{self.instance.strategy_id}_{seq:05d}"
