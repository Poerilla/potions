from __future__ import annotations

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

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


def test_oco_long_runner_only_is_explicit_and_does_not_change_single_arm() -> None:
    plugin = _plugin(
        use_regime_filter=False,
        entry_qty=7,
        tp1_qty=3,
        tp2_qty=1,
        oco_long_runner_only=True,
    )
    try:
        oco_state = {
            "session_date": "2026-11-25",
            "or_high": 159.0,
            "or_low": 158.0,
            "entry_armed": [],
            "trades": {},
            "trade_seq": 0,
        }
        orders = plugin._entry_orders(
            "2026-11-25T03:00:00-05:00",
            oco_state,
            ["Long", "Short"],
            price=158.5,
        )
        trade = oco_state["trades"][orders[0].trade_id]
        assert trade["sizing_by_direction"]["Long"] == {
            "entry_qty": 7,
            "tp1_qty": 0,
            "tp2_qty": 0,
        }
        assert trade["sizing_by_direction"]["Short"] == {
            "entry_qty": 7,
            "tp1_qty": 3,
            "tp2_qty": 1,
        }

        single_state = {
            "session_date": "2026-11-26",
            "or_high": 159.0,
            "or_low": 158.0,
            "entry_armed": [],
            "trades": {},
            "trade_seq": 0,
        }
        single = plugin._entry_orders(
            "2026-11-26T03:00:00-05:00",
            single_state,
            ["Long"],
            price=158.5,
        )
        single_trade = single_state["trades"][single[0].trade_id]
        assert single_trade["sizing_by_direction"]["Long"] == {
            "entry_qty": 7,
            "tp1_qty": 3,
            "tp2_qty": 1,
        }
    finally:
        plugin._test_temp.cleanup()


def test_or_width_normal_gate_uses_only_completed_prior_history() -> None:
    seed = [
        {
            "session_date": "2026-01-%02d" % day,
            "width": float(day),
            "available_at_ts": "2026-01-%02dT09:44:00-05:00" % day,
        }
        for day in range(1, 20)
    ]
    seed.append(
        {
            "session_date": "2026-03-01",
            "width": 1000.0,
            "available_at_ts": "2026-03-01T09:44:00-05:00",
        }
    )
    plugin = _plugin(
        use_regime_filter=False,
        use_or_width_normal_filter=True,
        or_width_history_seed=seed,
    )
    try:
        state = plugin._fresh_session_state("2026-02-01")
        state["or_high"] = 110.0
        state["or_low"] = 100.0
        plugin._record_or_width("2026-02-01", "2026-02-01T09:44:00-05:00", state)

        decision = plugin.session_gate_decision("2026-02-01", state)
        assert decision["decision"] == "take"
        assert decision["or_width_bucket"] == "normal"
        assert decision["or_width_n"] == 20
        assert abs(decision["or_width_rank"] - 0.525) < 1e-12
        assert all(row["session_date"] <= "2026-02-01" for row in state["or_width_history"])
    finally:
        plugin._test_temp.cleanup()


def test_or_width_gate_fails_closed_for_warmup_and_non_normal_width() -> None:
    plugin = _plugin(
        use_regime_filter=False,
        use_or_width_normal_filter=True,
        or_width_history_seed=[
            {"session_date": "2026-01-%02d" % day, "width": float(day)}
            for day in range(1, 19)
        ],
    )
    try:
        warmup = plugin._fresh_session_state("2026-01-20")
        warmup["or_high"] = 102.0
        warmup["or_low"] = 100.0
        plugin._record_or_width("2026-01-20", "2026-01-20T09:44:00-05:00", warmup)
        # Eighteen prior observations plus the current range is still warmup.
        assert plugin.session_gate_decision("2026-01-20", warmup)["reason"] == "or_width_warmup"

        wide = plugin._fresh_session_state("2026-02-01")
        wide["or_width_history"] = plugin._or_width_seed() + [
            {"session_date": "2026-01-19", "width": 19.0}
        ]
        wide["or_high"] = 200.0
        wide["or_low"] = 100.0
        plugin._record_or_width("2026-02-01", "2026-02-01T09:44:00-05:00", wide)
        decision = plugin.session_gate_decision("2026-02-01", wide)
        assert decision["decision"] == "skip"
        assert decision["reason"] == "or_width_wide"
        assert decision["or_width_bucket"] == "wide"
    finally:
        plugin._test_temp.cleanup()


def test_or_width_live_formula_matches_every_banked_nas100_row() -> None:
    widths_path = (
        Path(__file__).resolve().parents[1]
        / "state/intraday_native_or_width_filter/nas_rth_widths.csv"
    )
    rows = pd.read_csv(widths_path).sort_values("session_date")
    plugin = _plugin(
        use_regime_filter=False,
        use_or_width_normal_filter=True,
    )
    try:
        state = plugin._fresh_session_state(str(rows.iloc[0]["session_date"]))
        checked = 0
        for row in rows.itertuples(index=False):
            state["or_high"] = 1000.0 + float(row.width)
            state["or_low"] = 1000.0
            plugin._record_or_width(str(row.session_date), str(row.available_at_ts), state)
            expected_rank = row.width_rank_60
            if pd.isna(expected_rank):
                assert state["or_width_rank"] is None
                assert state["or_width_bucket"] == "warmup"
                continue
            assert abs(float(state["or_width_rank"]) - float(expected_rank)) < 1e-12
            assert state["or_width_bucket"] == row.width_bucket
            checked += 1
        assert checked > 2000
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
