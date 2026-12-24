from __future__ import annotations

import json
import tempfile
from pathlib import Path

from live.models import Bar, StrategyInstance, as_row
from live.p75_shadow_fill import entry_limit_fill, make_spread, protective_exit
from live.store import FlatFileStore
from live.strategies.daily_p75_retest_limit import DailyP75RetestLimitStrategy


def _bar(ts: str, o: float, h: float, l: float, c: float) -> Bar:
    return Bar(
        instrument="XAUUSD",
        timeframe="1h",
        ts=ts,
        open=o,
        high=h,
        low=l,
        close=c,
        volume=100.0,
        complete=True,
        source="test",
    )


def _plugin(**config) -> DailyP75RetestLimitStrategy:
    temp = tempfile.TemporaryDirectory()
    store = FlatFileStore(Path(temp.name))
    store.ensure()
    instance = StrategyInstance(
        strategy_id="p75_shadow_test",
        strategy_type="daily_p75_retest_limit",
        version="v1",
        instrument="XAUUSD",
        broker_instrument="XAUUSD",
        account_mode="paper",
        enabled=True,
        timeframes="1h",
        max_contracts=1,
        max_open_orders=16,
        config_json=json.dumps(config),
    )
    store.write_table("strategy_instances", [as_row(instance)])
    plugin = DailyP75RetestLimitStrategy(store, instance)
    plugin._test_temp = temp
    return plugin


def test_empty_take_seqs_keeps_shadow_disabled() -> None:
    plugin = _plugin(max_trades_per_range=3, sides="both")
    try:
        assert plugin._shadow_enabled() is False
        assert plugin._shifted_enabled() is False
        assert plugin._take_seq(2) is True
    finally:
        plugin._test_temp.cleanup()


def test_shifted_campaign2_defaults_off() -> None:
    plugin = _plugin(max_trades_per_range=3, sides="both")
    try:
        assert plugin._shifted_enabled() is False
        assert plugin._shadow_runtime_enabled() is False
    finally:
        plugin._test_temp.cleanup()


def test_shifted_campaign2_opposite_side() -> None:
    plugin = _plugin(max_trades_per_range=3, sides="both", shifted_campaign2=True)
    try:
        assert plugin._shifted_enabled() is True
        assert plugin._opposite_side("long") == "sell"
        assert plugin._opposite_side("short") == "buy"
        assert plugin._shadow_runtime_enabled() is True
        assert plugin._shadow_enabled() is False
    finally:
        plugin._test_temp.cleanup()


def test_skip2_take_set() -> None:
    plugin = _plugin(max_trades_per_range=3, sides="both", campaign_take_seqs="1,3")
    try:
        assert plugin._shadow_enabled() is True
        assert plugin._take_seq(1) is True
        assert plugin._take_seq(2) is False
        assert plugin._take_seq(3) is True
    finally:
        plugin._test_temp.cleanup()


def test_shadow_entry_requires_strictly_later_bar() -> None:
    spread = make_spread(0.05)
    bar = _bar("2020-01-02T11:00:00-05:00", 101.0, 101.2, 99.8, 100.4)
    px = entry_limit_fill(
        side="buy",
        limit_px=100.0,
        stop_px=99.0,
        live_after_ts="2020-01-02T11:00:00-05:00",
        bar=bar,
        prev_ts="2020-01-02T10:00:00-05:00",
        prev_close=100.5,
        spread=spread,
    )
    assert px is None
    later = _bar("2020-01-02T12:00:00-05:00", 100.4, 100.6, 99.7, 100.1)
    px2 = entry_limit_fill(
        side="buy",
        limit_px=100.0,
        stop_px=99.0,
        live_after_ts="2020-01-02T11:00:00-05:00",
        bar=later,
        prev_ts="2020-01-02T11:00:00-05:00",
        prev_close=100.4,
        spread=spread,
    )
    assert px2 is not None
    assert abs(px2 - 100.025) < 1e-9


def test_shadow_stop_first_when_stop_and_target_touch() -> None:
    spread = make_spread(0.05)
    bar = _bar("2020-01-02T14:00:00-05:00", 100.2, 101.5, 98.8, 100.0)
    hit = protective_exit(
        entry_side="buy",
        sl_px=99.0,
        tp_px=101.0,
        live_after_ts="2020-01-02T13:00:00-05:00",
        bar=bar,
        spread=spread,
        slippage_ticks=1.0,
        tick=0.05,
    )
    assert hit is not None
    assert hit[1] == "stop"


def test_new_range_resets_opportunity_and_executed_counters() -> None:
    plugin = _plugin(max_trades_per_range=3, sides="both", campaign_take_seqs="1,3")
    try:
        plugin._opportunities_this_range = 2
        plugin._executed_this_range = 1
        plugin._trades_this_range = 1
        plugin._atr = 1.0
        plugin._leg_peaks = [1.0] * 10
        plugin._rng_lo = 10.0
        plugin._rng_hi = 12.0
        bar = _bar("2020-01-03T10:00:00-05:00", 11.0, 13.5, 10.8, 13.2)
        assert plugin._maybe_set_range(bar, 9.0) is True
        assert plugin._opportunities_this_range == 0
        assert plugin._executed_this_range == 0
        assert plugin._trades_this_range == 0
    finally:
        plugin._test_temp.cleanup()
