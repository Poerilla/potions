from __future__ import annotations

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

from live.models import StrategyInstance, as_row
from live.store import FlatFileStore
from live.strategies.monday_or_breakout import MondayOrBreakoutStrategy, NY


def _plugin(**config) -> MondayOrBreakoutStrategy:
    temp = tempfile.TemporaryDirectory()
    store = FlatFileStore(Path(temp.name))
    store.ensure()
    instance = StrategyInstance(
        strategy_id="monday_shadow_test",
        strategy_type="monday_or_breakout",
        version="v1",
        instrument="MNQ",
        broker_instrument="MNQ",
        account_mode="paper",
        enabled=True,
        timeframes="15m",
        max_contracts=8,
        max_open_orders=24,
        config_json=json.dumps(config),
    )
    store.write_table("strategy_instances", [as_row(instance)])
    plugin = MondayOrBreakoutStrategy(store, instance)
    plugin._test_temp = temp
    return plugin


def _bar(ts: str, o: float, h: float, l: float, c: float):
    return SimpleNamespace(ts=ts, open=o, high=h, low=l, close=c)


def test_wednesday_first_treatment_only_targets_campaign_one() -> None:
    plugin = _plugin(research_wednesday_first_treatment="shift")
    try:
        wed = NY.localize(__import__("datetime").datetime(2026, 8, 12, 10, 0))
        assert plugin._research_campaign_treatment(wed, 0) == "shift"
        assert plugin._research_campaign_treatment(wed, 1) == "original"
    finally:
        plugin._test_temp.cleanup()


def test_shadow_failure_arms_opposite_shift_only_after_completed_bar() -> None:
    plugin = _plugin(research_wednesday_first_treatment="shift", reward_R=2.0)
    try:
        state = {
            "shadow_primary": {
                "status": "pending_fill",
                "treatment": "shift",
                "direction": "Long",
                "signal_ts": "2026-08-12T10:00:00-04:00",
                "R": 10.0,
                "campaign_number": 1,
            },
            "pending_shift_side": "",
        }
        assert plugin._advance_shadow_primary(
            _bar("2026-08-12T10:00:00-04:00", 101, 102, 94, 95), state
        ) == []
        features = plugin._advance_shadow_primary(
            _bar("2026-08-12T10:15:00-04:00", 100, 101, 94, 95), state
        )
        assert features and state["shadow_primary"] == {}
        assert state["pending_shift_side"] == "Short"
        assert features[0].available_at_ts == "2026-08-12T10:15:00-04:00"
    finally:
        plugin._test_temp.cleanup()


def test_shadow_target_does_not_arm_shift() -> None:
    plugin = _plugin(research_wednesday_first_treatment="shift", reward_R=2.0)
    try:
        state = {
            "shadow_primary": {
                "status": "open",
                "treatment": "shift",
                "direction": "Short",
                "signal_ts": "2026-08-12T10:00:00-04:00",
                "entry_ts": "2026-08-12T10:15:00-04:00",
                "entry_price": 100.0,
                "R": 10.0,
                "campaign_number": 1,
            },
            "pending_shift_side": "",
        }
        features = plugin._advance_shadow_primary(
            _bar("2026-08-12T10:30:00-04:00", 99, 100, 79, 80), state
        )
        assert features and state["pending_shift_side"] == ""
        assert "target" in features[0].value_ref
    finally:
        plugin._test_temp.cleanup()
