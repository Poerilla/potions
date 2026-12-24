"""Private registry for active OANDA adherence and public sleeve coverage."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Iterable, Set


DEMO_ROOT = Path(__file__).resolve().parent
RUNNING_DAEMONS_PATH = DEMO_ROOT / "RUNNING_DAEMONS.json"

# Private labels are allowed in adherence reports and must never be copied to
# public payloads. Dict order controls the daily report order.
ADHERENCE_BOOKS: Dict[str, str] = {
    "nas100_v2b_clean_break_trail06_m4_e2_out_be_oanda": "NAS100 clean-break",
    "nas100_v2b_normal_width_oanda": "NAS100 normal-width",
    "us30_monday_fib70_cont_oanda": "US30 weekly fib70",
    "usdjpy_asia_range_london_oanda": "USDJPY Asia-range",
    "usdjpy_monday_or_ungated_oanda": "USDJPY Monday OR",
}

# Only generic public ids cross the disclosure boundary.
PUBLIC_TAB_BY_DEMO: Dict[str, str] = {
    "nas100_v2b_clean_break_trail06_m4_e2_out_be_oanda": "index_momentum",
    "nas100_v2b_normal_width_oanda": "index_intraday_trend",
    "us30_monday_fib70_cont_oanda": "index_tactical_trend",
    "usdjpy_asia_range_london_oanda": "fx_momentum",
    "usdjpy_monday_or_ungated_oanda": "fx_intraday_trend",
}


def active_routing_demos(path: Path = RUNNING_DAEMONS_PATH) -> Set[str]:
    """Return daemon directories currently marked alive by PID synchronization."""

    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    books = payload.get("books") or {}
    return {
        str(name)
        for name, row in books.items()
        if isinstance(row, dict) and bool(row.get("alive")) and row.get("account_id")
    }


def coverage_gaps(monitored: Iterable[str], path: Path = RUNNING_DAEMONS_PATH) -> Set[str]:
    """Return active routing daemons omitted from a monitoring surface."""

    return active_routing_demos(path) - set(monitored)

