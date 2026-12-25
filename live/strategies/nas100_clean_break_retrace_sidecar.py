from __future__ import annotations

import csv
import json
from datetime import time
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd

from ..models import CancelIntent, FeatureSnapshot, ModifyIntent, OrderIntent, StrategyActions
from .base import StrategyContext, StrategyPlugin


class Nas100CleanBreakRetraceSidecarStrategy(StrategyPlugin):
    """Research-only sidecar driven by a frozen NAS100 clean-break signal schedule."""

    strategy_type = "nas100_clean_break_retrace_sidecar"
    version = "v1"

    def __init__(self, store, instance):
        super().__init__(store, instance)
        self.config = {
            "schedule_csv": "",
            "eod_cutoff": "15:59",
        }
        try:
            self.config.update(json.loads(instance.config_json or "{}"))
        except json.JSONDecodeError:
            pass
        self.schedule_by_ts: Dict[str, List[Dict[str, Any]]] = {}
        path = Path(str(self.config.get("schedule_csv") or ""))
        if path.exists():
            with path.open(newline="", encoding="utf-8") as fh:
                for row in csv.DictReader(fh):
                    key = pd.Timestamp(row["signal_ts"]).isoformat()
                    self.schedule_by_ts.setdefault(key, []).append(row)

    def on_bar_close(self, bar, context: StrategyContext) -> StrategyActions:
        if bar.timeframe != "1m" or not bar.complete:
            return StrategyActions.empty()
        ts = pd.Timestamp(bar.ts).isoformat()
        state = self._state()
        submitted = set(state.get("submitted") or [])
        active = state.setdefault("active", {})
        orders: List[OrderIntent] = []
        cancels: List[CancelIntent] = []
        modifies: List[ModifyIntent] = []
        features: List[FeatureSnapshot] = []
        changed = False

        # Arm scheduled sidecar entries after the frozen main campaign's first entry.
        for row in self.schedule_by_ts.get(ts, []):
            parent_id = row["trade_id"]
            if parent_id in submitted:
                continue
            submitted.add(parent_id)
            changed = True
            side = "buy" if row.get("direction", "Long").lower().startswith("long") else "sell"
            exit_side = "sell" if side == "buy" else "buy"
            level = float(row["level"])
            stop = float(row["stop"])
            target1 = float(row["target1"])
            target3 = float(row["target3"])
            expiry = row["eod_ts"]
            base_id = f"{parent_id}_base"
            runner_id = f"{parent_id}_runner"
            oco_base = f"{base_id}_oco"
            oco_runner = f"{runner_id}_oco"
            orders.append(
                OrderIntent.create(
                    strategy_id=self.instance.strategy_id,
                    trade_id=base_id,
                    instrument=self.instance.instrument,
                    account_mode=self.instance.account_mode,
                    side=side,
                    order_type="limit",
                    quantity=3,
                    limit_price=level,
                    reason="base_entry",
                    requires_verification=False,
                    bracket_role="base_entry",
                    bracket_stop_price=stop,
                    bracket_target_price=target1,
                    oco_group=oco_base,
                    live_after_ts=bar.ts,
                    expires_after_ts=expiry,
                )
            )
            orders.append(
                OrderIntent.create(
                    strategy_id=self.instance.strategy_id,
                    trade_id=runner_id,
                    instrument=self.instance.instrument,
                    account_mode=self.instance.account_mode,
                    side=side,
                    order_type="limit",
                    quantity=3,
                    limit_price=level,
                    reason="runner_entry",
                    requires_verification=False,
                    bracket_role="runner_entry",
                    bracket_stop_price=stop,
                    bracket_target_price=target3,
                    oco_group=oco_runner,
                    live_after_ts=bar.ts,
                    expires_after_ts=expiry,
                )
            )
            active[base_id] = {"parent": parent_id, "kind": "base", "qty": 3, "status": "armed", "side": side}
            active[runner_id] = {
                "parent": parent_id,
                "kind": "runner",
                "qty": 3,
                "status": "armed",
                "entry": level,
                "trigger": target1,
                "be_armed": False,
                "side": side,
            }
            features.append(
                FeatureSnapshot(
                    feature_name="nas100_clean_break_retrace_sidecar_signal",
                    strategy_id=self.instance.strategy_id,
                    instrument=self.instance.instrument,
                    event_ts=row["signal_ts"],
                    available_at_ts=row["signal_ts"],
                    current_bar_ts=bar.ts,
                    source=str(self.config.get("schedule_csv") or ""),
                    value_ref="70pct_retrace",
                    metadata_json=json.dumps({"parent_trade_id": parent_id, "exit_side": exit_side}, sort_keys=True),
                )
            )

        # Move runner stop to breakeven once a later completed bar touches +1R.
        for trade_id, rec in list(active.items()):
            if rec.get("kind") != "runner" or rec.get("status") != "open" or rec.get("be_armed"):
                continue
            if rec.get("entry_ts") and pd.Timestamp(bar.ts) <= pd.Timestamp(rec["entry_ts"]):
                continue
            side = str(rec.get("side") or "buy")
            trigger = float(rec["trigger"])
            touched = bar.high >= trigger if side == "buy" else bar.low <= trigger
            if not touched:
                continue
            for order in context.strategy_open_orders:
                if order.trade_id == trade_id and order.bracket_role == "runner_stop":
                    modifies.append(
                        ModifyIntent(
                            strategy_id=self.instance.strategy_id,
                            broker_order_id=order.broker_order_id,
                            reason="runner_be_after_1r",
                            stop_price=float(rec["entry"]),
                            bracket_stop_price=float(rec["entry"]),
                            live_after_ts=bar.ts,
                        )
                    )
                    rec["be_armed"] = True
                    rec["be_ts"] = bar.ts
                    changed = True

        # End-of-day flatten for any remaining sidecar units.
        if pd.Timestamp(bar.ts).time() >= self._time("eod_cutoff"):
            for order in context.strategy_open_orders:
                cancels.append(CancelIntent(self.instance.strategy_id, order.broker_order_id, "eod_cancel_rest"))
            for trade_id, rec in list(active.items()):
                if rec.get("status") == "armed":
                    rec["status"] = "expired"
                    changed = True
                    continue
                if rec.get("status") != "open":
                    continue
                side = "sell" if rec.get("side") == "buy" else "buy"
                orders.append(
                    OrderIntent.create(
                        strategy_id=self.instance.strategy_id,
                        trade_id=trade_id,
                        instrument=self.instance.instrument,
                        account_mode=self.instance.account_mode,
                        side=side,
                        order_type="market_close",
                        quantity=int(rec.get("qty") or 0),
                        reason="eod_close",
                        requires_verification=False,
                        reduce_only=True,
                        bracket_role="eod_close",
                        live_after_ts=bar.ts,
                    )
                )
                rec["status"] = "closing"
                changed = True

        if not changed:
            return StrategyActions(orders, cancels, modifies, [], [], features)
        state["submitted"] = sorted(submitted)
        self._commit_state(state)
        return StrategyActions(orders, cancels, modifies, [], [], features)

    def on_fill(self, fill, context: StrategyContext) -> StrategyActions:
        state = self._state()
        active = state.setdefault("active", {})
        rec = active.get(fill.trade_id)
        if rec is None:
            self._commit_state(state)
            return StrategyActions.empty()
        if fill.reason in {"base_entry", "runner_entry"}:
            rec["status"] = "open"
            rec["entry_ts"] = fill.ts
            rec["entry_price"] = fill.price
        elif fill.reason in {"target", "stop", "runner_stop", "eod_close"}:
            rec["status"] = "closed"
            rec["exit_ts"] = fill.ts
            rec["exit_price"] = fill.price
            rec["exit_reason"] = fill.reason
        self._commit_state(state)
        return StrategyActions.empty()

    def _state(self) -> Dict[str, Any]:
        return dict(self.state or {})

    def _commit_state(self, state: Dict[str, Any]) -> None:
        self.state = state
        self.store.put_state(self.instance.strategy_id, state)

    def _time(self, key: str) -> time:
        raw = str(self.config.get(key) or "15:59")
        hh, mm = raw.split(":", 1)
        return time(int(hh), int(mm))
