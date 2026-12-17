from __future__ import annotations

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

from live.models import Fill, StrategyInstance, as_row
from live.store import FlatFileStore
from live.strategies.v2b_scaleout import V2BScaleoutStrategy


def _plugin(**config) -> V2BScaleoutStrategy:
    temp = tempfile.TemporaryDirectory()
    store = FlatFileStore(Path(temp.name))
    store.ensure()
    instance = StrategyInstance(
        strategy_id="fixed_v2b_test",
        strategy_type="v2b_scaleout",
        version="v2-fixed",
        instrument="MNQ",
        broker_instrument="MNQ",
        account_mode="paper",
        enabled=True,
        timeframes="1m",
        max_contracts=8,
        max_open_orders=32,
        config_json=json.dumps(config),
    )
    store.write_table("strategy_instances", [as_row(instance)])
    plugin = V2BScaleoutStrategy(store, instance)
    plugin._test_temp = temp
    return plugin


def test_initial_oco_preserves_direction_specific_sizing() -> None:
    plugin = _plugin(use_regime_filter=False)
    try:
        plugin._sizing_for_entry = lambda _ts, direction: (
            {"entry_qty": 1, "tp1_qty": 1, "tp2_qty": 0}
            if direction == "Long"
            else {"entry_qty": 2, "tp1_qty": 0, "tp2_qty": 2}
        )
        state = {
            "session_date": "2026-08-12",
            "or_high": 101.0,
            "or_low": 99.0,
            "entry_armed": [],
            "trades": {},
            "trade_seq": 0,
        }
        orders = plugin._entry_orders(
            "2026-08-12T09:44:00-04:00",
            state,
            ["Long", "Short"],
            price=100.0,
        )

        assert len(orders) == 2
        trade = state["trades"][orders[0].trade_id]
        assert trade["sizing_by_direction"] == {
            "Long": {"entry_qty": 1, "tp1_qty": 1, "tp2_qty": 0},
            "Short": {"entry_qty": 2, "tp1_qty": 0, "tp2_qty": 2},
        }
    finally:
        plugin._test_temp.cleanup()


def test_full_position_tp1_closes_state_and_finishes_campaign() -> None:
    plugin = _plugin(full_tp1_policy="stop_after_tp1", max_campaigns=1)
    try:
        plugin.state = {
            "session_date": "2026-08-12",
            "current_leg_open": True,
            "legs_done": 0,
            "campaigns_done": 0,
            "active_trade_id": "trade-1",
            "active_direction": "Long",
            "trades": {"trade-1": {"direction": "Long", "status": "open"}},
        }
        fill = Fill(
            fill_id="fill-1",
            broker_order_id="order-1",
            intent_id="intent-1",
            strategy_id=plugin.instance.strategy_id,
            trade_id="trade-1",
            instrument="MNQ",
            account_mode="paper",
            side="sell",
            quantity=1,
            price=102.0,
            ts="2026-08-12T10:00:00-04:00",
            reason="tp1",
        )
        context = SimpleNamespace(position_quantity=0, strategy_open_orders=[])

        actions = plugin.on_fill(fill, context)

        assert actions.order_intents == []
        assert plugin.state["trades"]["trade-1"]["status"] == "closed"
        assert plugin.state["current_leg_open"] is False
        assert plugin.state["legs_done"] == 1
        assert plugin.state["campaigns_done"] == 1
        assert plugin.state["done"] is True
        assert plugin.state["active_trade_id"] == ""
        assert plugin.state["active_direction"] == ""
    finally:
        plugin._test_temp.cleanup()
