from __future__ import annotations

import json
from pathlib import Path

import pytest

from potions.live.demo.monitoring_registry import (
    ADHERENCE_BOOKS,
    PUBLIC_TAB_BY_DEMO,
    active_routing_demos,
    coverage_gaps,
)
from potions.live.public_track_record import export_all as public_export


def test_active_daemons_are_covered_by_private_and_public_surfaces() -> None:
    active = active_routing_demos()

    assert active
    assert active <= set(ADHERENCE_BOOKS)
    assert active <= set(PUBLIC_TAB_BY_DEMO)
    assert set(PUBLIC_TAB_BY_DEMO.values()) == {tab["id"] for tab in public_export.TABS}


def test_coverage_gaps_reports_new_alive_routing_daemon(tmp_path: Path) -> None:
    inventory = tmp_path / "running.json"
    inventory.write_text(
        json.dumps(
            {
                "books": {
                    "known": {"alive": True, "account_id": "practice"},
                    "new_book": {"alive": True, "account_id": "practice"},
                    "stopped": {"alive": False, "account_id": "practice"},
                }
            }
        ),
        encoding="utf-8",
    )

    assert coverage_gaps({"known"}, inventory) == {"new_book"}


@pytest.mark.parametrize(
    "secret",
    ["US30", "fib700", "monday_or_fib_continuation", "normal_width", "101-002"],
)
def test_public_leak_check_rejects_private_terms(secret: str) -> None:
    with pytest.raises(ValueError, match="public payload leak"):
        public_export._leak_check({"note": "private %s detail" % secret})


def test_public_export_contains_five_sanitized_sleeves(tmp_path: Path) -> None:
    summaries = public_export.export_all(tmp_path)
    catalog = json.loads((tmp_path / "catalog.json").read_text(encoding="utf-8"))

    assert len(summaries) == 5
    assert len(catalog["tabs"]) == 5
    assert catalog["tabs"][-1] == {
        "id": "index_tactical_trend",
        "name": "Index Tactical Trend",
        "data": "data/index_tactical_trend.json",
    }
    tactical = json.loads((tmp_path / "index_tactical_trend.json").read_text(encoding="utf-8"))
    assert tactical["backtest"]["kpis"]["n_trades"] == 744
    assert tactical["campaign_net_check_usd_1x"] == pytest.approx(27898.24)
    assert tactical["backtest"]["kpis"]["end_equity"] == pytest.approx(127898.24)
    for tab in catalog["tabs"]:
        payload = json.loads((tmp_path / tab["data"].split("/", 1)[-1]).read_text(encoding="utf-8"))
        public_export._leak_check(payload)
