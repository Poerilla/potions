from __future__ import annotations

import json
import tempfile
from pathlib import Path

from live.models import Bar, StrategyInstance, as_row
from live.store import FlatFileStore
from live.strategies.base import StrategyContext
from live.strategies.v2b_clean_break import V2BCleanBreakStrategy


def _plugin(**config) -> V2BCleanBreakStrategy:
    temp = tempfile.TemporaryDirectory()
    store = FlatFileStore(Path(temp.name))
    store.ensure()
    instance = StrategyInstance(
        strategy_id="clean_break_width_test",
        strategy_type="v2b_clean_break",
        version="v1",
        instrument="NAS100",
        broker_instrument="NAS100",
        account_mode="paper",
        enabled=True,
        timeframes="5m",
        max_contracts=3,
        max_open_orders=24,
        config_json=json.dumps(config),
    )
    store.write_table("strategy_instances", [as_row(instance)])
    plugin = V2BCleanBreakStrategy(store, instance)
    plugin._test_temp = temp
    return plugin


def _bar(ts: str, high: float, low: float, close: float) -> Bar:
    return Bar(
        instrument="NAS100",
        timeframe="5m",
        ts=ts,
        open=close,
        high=high,
        low=low,
        close=close,
        volume=1.0,
        complete=True,
        source="test",
    )


def _context(plugin: V2BCleanBreakStrategy) -> StrategyContext:
    return StrategyContext(store=plugin.store, instance=plugin.instance, positions=[], open_orders=[])


def _finalize_or(plugin: V2BCleanBreakStrategy, session: str, width: float) -> None:
    ctx = _context(plugin)
    plugin.on_bar_close(_bar("%sT09:30:00-05:00" % session, 100.0 + width, 100.0, 100.0 + width / 2), ctx)
    plugin.on_bar_close(_bar("%sT09:35:00-05:00" % session, 100.0 + width, 100.0, 100.0 + width / 2), ctx)
    plugin.on_bar_close(_bar("%sT09:40:00-05:00" % session, 100.0 + width, 100.0, 100.0 + width / 2), ctx)


def test_width_filter_off_still_arms_after_or() -> None:
    plugin = _plugin(use_or_width_normal_filter=False, tick_size=0.1)
    try:
        _finalize_or(plugin, "2024-01-02", 10.0)
        assert plugin.state["entry_armed"] is True
        assert plugin.state["phase"] == "armed"
    finally:
        plugin._test_temp.cleanup()


def test_width_filter_warmup_fails_closed() -> None:
    plugin = _plugin(use_or_width_normal_filter=True, tick_size=0.1)
    try:
        _finalize_or(plugin, "2024-01-02", 10.0)
        assert plugin.state["entry_armed"] is False
        assert plugin.state["phase"] == "or_width_skip"
        assert plugin.state["or_width_bucket"] == "warmup"
    finally:
        plugin._test_temp.cleanup()


def test_width_filter_takes_middle_third_and_skips_wide() -> None:
    seed = [
        {"session_date": "2023-12-%02d" % day, "width": 8.0 + (day % 5)}
        for day in range(1, 21)
    ]
    plugin = _plugin(
        use_or_width_normal_filter=True,
        tick_size=0.1,
        or_width_history_seed=seed,
        or_width_rank_min_periods=20,
    )
    try:
        _finalize_or(plugin, "2024-01-02", 10.0)
        assert plugin.state["or_width_bucket"] == "normal"
        assert plugin.state["entry_armed"] is True

        _finalize_or(plugin, "2024-01-03", 40.0)
        assert plugin.state["or_width_bucket"] == "wide"
        assert plugin.state["entry_armed"] is False
        assert plugin.state["phase"] == "or_width_skip"
        history_sessions = [row["session_date"] for row in plugin.state["or_width_history"]]
        assert "2024-01-02" in history_sessions
        assert "2024-01-03" in history_sessions
    finally:
        plugin._test_temp.cleanup()
