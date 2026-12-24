from live.nas100_v2b_normal_width_sizing_sweep import (
    SIZINGS,
    _anchor_for,
    _expand_anchor_units,
)
from live.replay_audit import Unit


def _unit(unit_id: str, exit_price: float, reason: str) -> Unit:
    return Unit(
        candidate="anchor",
        trade_id="trade_1",
        unit_id=unit_id,
        direction="Long",
        entry_ts="2025-01-02T10:00:00-05:00",
        entry_price=100.0,
        exit_ts="2025-01-02T11:00:00-05:00",
        exit_price=exit_price,
        exit_reason=reason,
    )


def test_every_preregistered_sizing_maps_to_one_state_support_anchor() -> None:
    for sizing in SIZINGS:
        assert _anchor_for(sizing) == tuple(int(value > 0) for value in sizing)


def test_anchor_expansion_preserves_bucket_paths_and_changes_only_quantity() -> None:
    anchor = [_unit("1", 110.0, "tp1"), _unit("2", 120.0, "tp2"), _unit("3", 105.0, "eod_close")]
    expanded = _expand_anchor_units(anchor, (1, 1, 1), (2, 3, 1), "candidate")

    assert len(expanded) == 6
    assert [unit.exit_price for unit in expanded] == [110.0, 110.0, 120.0, 120.0, 120.0, 105.0]
    assert [unit.exit_reason for unit in expanded] == ["tp1", "tp1", "tp2", "tp2", "tp2", "eod_close"]
    assert len({unit.unit_id for unit in expanded}) == 6
