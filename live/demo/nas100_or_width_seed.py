"""Fetch a point-in-time NAS100 09:30-09:45 OR-width seed from OANDA."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytz

from ..oanda import OandaApiClient, OandaConfig, parse_oanda_ts


NY = pytz.timezone("America/New_York")


def fetch_seed(config: OandaConfig, *, sessions: int = 59, lookback_days: int = 180) -> Dict[str, Any]:
    client = OandaApiClient(config)
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=lookback_days)
    candles: Dict[str, Dict[str, Any]] = {}
    cursor = start
    while cursor < end:
        chunk_end = min(cursor + timedelta(days=25), end)
        body = client.candles(
            config.symbol_for("NAS100"),
            granularity="M15",
            price="M",
            fromTime=cursor.strftime("%Y-%m-%dT%H:%M:%S.000000000Z"),
            toTime=chunk_end.strftime("%Y-%m-%dT%H:%M:%S.000000000Z"),
        )
        for candle in body.get("candles") or []:
            if candle.get("complete"):
                candles[str(candle.get("time") or "")] = candle
        cursor = chunk_end

    rows: List[Dict[str, Any]] = []
    for ts, candle in sorted(candles.items()):
        dt = parse_oanda_ts(ts).astimezone(NY)
        if dt.weekday() >= 5 or (dt.hour, dt.minute) != (9, 30):
            continue
        mid = candle.get("mid") or {}
        try:
            high = float(mid["h"])
            low = float(mid["l"])
        except (KeyError, TypeError, ValueError):
            continue
        if high <= low:
            continue
        rows.append(
            {
                "session_date": dt.date().isoformat(),
                "width": high - low,
                "or_high": high,
                "or_low": low,
                "available_at_ts": (dt + timedelta(minutes=15)).isoformat(),
                "source_ts": ts,
            }
        )
    rows = rows[-int(sessions) :]
    if len(rows) < int(sessions):
        raise RuntimeError("OANDA returned only %d valid NAS100 OR sessions; need %d" % (len(rows), sessions))
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "account_id": config.account_id,
        "instrument": "NAS100",
        "oanda_instrument": config.symbol_for("NAS100"),
        "granularity": "M15",
        "rule": "completed 09:30-09:45 America/New_York range; prior-session seed only",
        "rows": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--oanda-config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sessions", type=int, default=59)
    args = parser.parse_args()
    config = OandaConfig.from_json_file(args.oanda_config)
    payload = fetch_seed(config, sessions=args.sessions)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print("wrote %s rows=%d first=%s last=%s" % (
        args.output,
        len(payload["rows"]),
        payload["rows"][0]["session_date"],
        payload["rows"][-1]["session_date"],
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
