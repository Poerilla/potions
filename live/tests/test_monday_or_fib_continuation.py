from __future__ import annotations

import json
from typing import Optional

from potions.live.models import Bar, StrategyInstance
from potions.live.store import FlatFileStore
from potions.live.strategies.base import StrategyContext
from potions.live.strategies.monday_or_fib_continuation import MondayOrFibContinuationStrategy, _bar_end_iso


def _bar(ts: str, high: float, low: float, close: Optional[float] = None) -> Bar:
    return Bar(
        instrument="US30",
        timeframe="15m",
        ts=ts,
        open=float(close if close is not None else low),
        high=float(high),
        low=float(low),
        close=float(close if close is not None else high),
        complete=True,
    )


def _plugin(tmp_path) -> MondayOrFibContinuationStrategy:
    store = FlatFileStore(tmp_path)
    store.ensure()
    instance = StrategyInstance(
        strategy_id="fib70_test",
        strategy_type="monday_or_fib_continuation",
        version="v1",
        instrument="US30",
        broker_instrument="US30",
        account_mode="paper",
        enabled=True,
        timeframes="15m",
        max_contracts=6,
        max_open_orders=32,
        config_json=json.dumps({"fib_fraction": 0.70}),
    )
    return MondayOrFibContinuationStrategy(store, instance)


def test_gate_fails_closed_until_prior_week_exists(tmp_path):
    plugin = _plugin(tmp_path)
    assert plugin._weekly_gate_passes({}, "long") is False
    assert plugin._weekly_gate_passes({}, "short") is False


def test_bar_end_accepts_oanda_nanoseconds():
    assert _bar_end_iso("2026-11-30T14:30:00.000000000Z").endswith("09:45:00-05:00")


def test_side_specific_fib70_touch(tmp_path):
    plugin = _plugin(tmp_path)
    state = {
        "fib_prior_high": 200.0,
        "fib_prior_low": 100.0,
        "fib_week_high": 171.0,
        "fib_week_low": 131.0,
    }
    assert plugin._weekly_gate_passes(state, "long") is True
    assert plugin._weekly_gate_passes(state, "short") is False
    state["fib_week_high"] = 160.0
    state["fib_week_low"] = 129.0
    assert plugin._weekly_gate_passes(state, "long") is False
    assert plugin._weekly_gate_passes(state, "short") is True


def test_non_rth_bar_updates_week_features_not_monday_or(tmp_path):
    plugin = _plugin(tmp_path)
    context = StrategyContext(plugin.store, plugin.instance, [], [])
    plugin.on_bar_close(_bar("2026-12-14T05:00:00Z", 50.0, 40.0), context)
    state = plugin.store.get_state(plugin.instance.strategy_id)
    assert state["fib_week_high"] == 50.0
    assert state["fib_week_low"] == 40.0
    assert state.get("mon_high") is None
    assert state.get("mon_low") is None


def test_seed_history_warms_prior_week_and_sits_out_current_week(tmp_path):
    plugin = _plugin(tmp_path)
    bars = [
        _bar("2026-12-07T05:00:00Z", 200.0, 100.0),
        _bar("2026-12-14T05:00:00Z", 171.0, 131.0),
        _bar("2026-12-14T14:30:00Z", 165.0, 140.0),
        _bar("2026-12-14T14:45:00Z", 168.0, 138.0),
    ]
    result = plugin.seed_history(bars)
    state = result["state"]
    assert state["fib_prior_high"] == 200.0
    assert state["fib_prior_low"] == 100.0
    assert state["fib_week_high"] == 171.0
    assert state["fib_week_low"] == 131.0
    assert state["mon_high"] == 168.0
    assert state["mon_low"] == 138.0
    assert state["done_week"] is True
    assert state["trades"] == {}
