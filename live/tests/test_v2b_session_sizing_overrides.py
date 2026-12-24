from __future__ import annotations

import json
import tempfile
from datetime import datetime
from pathlib import Path

import pytz

from live.models import StrategyInstance, as_row
from live.store import FlatFileStore
from live.strategies.v2b_scaleout import V2BScaleoutStrategy


NY = pytz.timezone("America/New_York")
SESSION = "2026-08-12"
ARM_TS = NY.localize(datetime(2026, 8, 12, 10, 0)).isoformat()
PRIOR_EVENT = {
    SESSION: [
        {
            "ts": "2026-08-12T09:45:00-04:00",
            "available_at_ts": "2026-08-12T09:45:00-04:00",
            "side": "short",
        }
    ]
}


def _plugin(overrides, events=PRIOR_EVENT) -> V2BScaleoutStrategy:
    temp = tempfile.TemporaryDirectory()
    store = FlatFileStore(Path(temp.name))
    store.ensure()
    config = {
        "entry_qty": 5,
        "tp1_qty": 1,
        "tp2_qty": 1,
        "prior_opposite_only": True,
        "prior_opposite_entry_qty": 5,
        "prior_opposite_tp1_qty": 1,
        "prior_opposite_tp2_qty": 1,
        "dynamic_sizing_events": events,
        "session_sizing_overrides": overrides,
    }
    instance = StrategyInstance(
        strategy_id="test_session_sizeup",
        strategy_type="v2b_scaleout",
        version="v1",
        instrument="MNQ",
        broker_instrument="MNQ",
        account_mode="paper",
        enabled=True,
        timeframes="1m",
        max_contracts=16,
        max_open_orders=64,
        config_json=json.dumps(config),
    )
    store.write_table("strategy_instances", [as_row(instance)])
    plugin = V2BScaleoutStrategy(store, instance)
    plugin._test_temp = temp
    return plugin


def _override(available_at_ts: str = "2026-08-11T16:00:00-04:00"):
    return {
        SESSION: {
            "entry_qty": 16,
            "tp1_qty": 3,
            "tp2_qty": 3,
            "available_at_ts": available_at_ts,
            "feature_session_date": "2026-08-11",
        }
    }


def test_known_session_override_applies_after_prior_opposed_gate() -> None:
    plugin = _plugin(_override())
    try:
        assert plugin._sizing_for_entry(ARM_TS, "Long") == {
            "entry_qty": 16,
            "tp1_qty": 3,
            "tp2_qty": 3,
        }
        assert plugin._sizing_for_entry(ARM_TS, "Short") is None
    finally:
        plugin._test_temp.cleanup()


def test_future_session_override_fails_safe_to_base_size() -> None:
    plugin = _plugin(_override("2026-08-12T10:01:00-04:00"))
    try:
        assert plugin._sizing_for_entry(ARM_TS, "Long") == {
            "entry_qty": 5,
            "tp1_qty": 1,
            "tp2_qty": 1,
        }
    finally:
        plugin._test_temp.cleanup()


def test_malformed_session_override_fails_safe_to_base_size() -> None:
    malformed = _override()
    malformed[SESSION]["tp1_qty"] = 12
    malformed[SESSION]["tp2_qty"] = 12
    plugin = _plugin(malformed)
    try:
        assert plugin._sizing_for_entry(ARM_TS, "Long") == {
            "entry_qty": 5,
            "tp1_qty": 1,
            "tp2_qty": 1,
        }
    finally:
        plugin._test_temp.cleanup()


def test_size_override_cannot_bypass_missing_prior_event() -> None:
    plugin = _plugin(_override(), events={})
    try:
        assert plugin._sizing_for_entry(ARM_TS, "Long") is None
    finally:
        plugin._test_temp.cleanup()


def test_entry_snapshot_uses_latest_prerequisite_and_retains_sizing_metadata() -> None:
    available_at = "2026-08-12T09:50:00-04:00"
    plugin = _plugin(_override(available_at))
    try:
        snapshots = plugin._entry_gate_features(
            ARM_TS,
            {
                "session_date": SESSION,
                "entry_armed": [],
                "or_high": 101.0,
                "or_low": 99.0,
                "last_bar_close": 100.0,
            },
            ["Long"],
            price=100.0,
        )
        metadata = json.loads(snapshots[0].metadata_json)

        assert snapshots[0].event_ts == available_at
        assert snapshots[0].available_at_ts == available_at
        assert metadata["session_sizing_override"]["entry_qty"] == 16
        assert metadata["session_sizing_override"]["available_at_ts"] == available_at
    finally:
        plugin._test_temp.cleanup()


def test_direction_override_disables_short_without_false_oco() -> None:
    plugin = _plugin({}, events=PRIOR_EVENT)
    try:
        plugin.config["prior_opposite_only"] = False
        plugin.config["session_direction_sizing_overrides"] = {
            SESSION: {
                "Short": {
                    "enabled": False,
                    "available_at_ts": "2026-08-11T16:00:00-04:00",
                    "feature": "adx_d1",
                }
            }
        }
        state = {
            "session_date": SESSION,
            "or_high": 101.0,
            "or_low": 99.0,
            "entry_armed": [],
            "trades": {},
            "trade_seq": 0,
        }
        orders = plugin._entry_orders(ARM_TS, state, ["Long", "Short"], price=100.0)
        assert len(orders) == 1
        assert orders[0].side == "buy"
        assert orders[0].oco_group == ""
    finally:
        plugin._test_temp.cleanup()


def test_future_direction_override_fails_closed_for_explicit_side() -> None:
    plugin = _plugin({}, events=PRIOR_EVENT)
    try:
        plugin.config["prior_opposite_only"] = False
        plugin.config["session_direction_sizing_overrides"] = {
            SESSION: {
                "Short": {
                    "enabled": True,
                    "entry_qty": 4,
                    "tp1_qty": 2,
                    "tp2_qty": 0,
                    "available_at_ts": "2026-08-12T10:01:00-04:00",
                }
            }
        }
        assert plugin._sizing_for_entry(ARM_TS, "Short") is None
        assert plugin._sizing_for_entry(ARM_TS, "Long") == {
            "entry_qty": 5,
            "tp1_qty": 1,
            "tp2_qty": 1,
        }
    finally:
        plugin._test_temp.cleanup()
