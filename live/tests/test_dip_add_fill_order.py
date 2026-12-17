"""A dip-add limit rests between the entry and the stop, so it fills first."""

from pathlib import Path
import tempfile

from live.broker import PaperBroker
from live.models import Bar, OrderIntent
from live.store import FlatFileStore


def _store():
    tmp = tempfile.TemporaryDirectory()
    store = FlatFileStore(Path(tmp.name))
    store.ensure()
    return tmp, store


def test_dip_add_fills_before_the_stop_when_the_bar_trades_through_both():
    tmp, store = _store()
    try:
        broker = PaperBroker(store, slippage_ticks=0, tick_size={"NQ": 0.25}, directional_adverse_path=True)
        broker.submit_order_intent(OrderIntent.create(
            "s1", "t1", "NQ", "paper", "buy", "market", 1,
            live_after_ts="2026-01-02T09:30:00-05:00",
            requires_verification=False,
        ))
        broker.process_bar(Bar("NQ", "1m", "2026-01-02T09:31:00-05:00", 100.0, 100.5, 99.75, 100.25))
        broker.submit_order_intent(OrderIntent.create(
            "s1", "t1", "NQ", "paper", "buy", "limit", 1,
            limit_price=99.0, bracket_role="dip_add_1",
            live_after_ts="2026-01-02T09:31:00-05:00",
            requires_verification=False,
        ))
        broker.submit_order_intent(OrderIntent.create(
            "s1", "t1", "NQ", "paper", "sell", "stop", 2,
            stop_price=98.0, reduce_only=True, bracket_role="wide_stop",
            live_after_ts="2026-01-02T09:31:00-05:00",
            requires_verification=False,
        ))
        fills = broker.process_bar(Bar("NQ", "1m", "2026-01-02T09:32:00-05:00", 100.0, 100.25, 97.5, 98.5))
        assert [f.price for f in fills] == [99.0, 98.0]
        assert [f.quantity for f in fills] == [1, 2]
        assert broker._position_qty("s1", "NQ", "paper") == 0
    finally:
        tmp.cleanup()


def test_ordinary_target_still_loses_to_the_stop_on_the_same_bar():
    tmp, store = _store()
    try:
        broker = PaperBroker(store, slippage_ticks=0, tick_size={"NQ": 0.25}, directional_adverse_path=True)
        broker.submit_order_intent(OrderIntent.create(
            "s1", "t1", "NQ", "paper", "buy", "market", 1,
            live_after_ts="2026-01-02T09:30:00-05:00",
            requires_verification=False,
        ))
        broker.process_bar(Bar("NQ", "1m", "2026-01-02T09:31:00-05:00", 100.0, 100.5, 99.75, 100.25))
        broker.submit_order_intent(OrderIntent.create(
            "s1", "t1", "NQ", "paper", "sell", "stop", 1,
            stop_price=98.0, reduce_only=True, bracket_role="wide_stop", oco_group="g",
            live_after_ts="2026-01-02T09:31:00-05:00",
            requires_verification=False,
        ))
        broker.submit_order_intent(OrderIntent.create(
            "s1", "t1", "NQ", "paper", "sell", "limit", 1,
            limit_price=102.0, reduce_only=True, bracket_role="tp1", oco_group="g",
            live_after_ts="2026-01-02T09:31:00-05:00",
            requires_verification=False,
        ))
        fills = broker.process_bar(Bar("NQ", "1m", "2026-01-02T09:32:00-05:00", 100.0, 103.0, 97.5, 101.0))
        assert len(fills) == 1
        assert fills[0].price == 98.0
    finally:
        tmp.cleanup()
