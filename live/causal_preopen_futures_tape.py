"""Materialize a causal one-contract-per-session futures tape.

The selected outright is the volume leader from the prior Globex open through
09:29:59 America/New_York. Current-session RTH volume is never consulted.
Run DBN v3 inputs with Python 3.10 or newer.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from datetime import timedelta
from pathlib import Path
from typing import Dict, Iterable, Iterator, Tuple

import pandas as pd


NY = "America/New_York"
CHUNK = 250_000


def _chunks(path: Path) -> Iterator[pd.DataFrame]:
    if path.suffix.lower() == ".csv":
        for frame in pd.read_csv(path, chunksize=CHUNK):
            yield frame
        return
    import databento as db

    frames = db.DBNStore.from_file(path).to_df(count=CHUNK)
    for frame in frames:
        yield frame.reset_index()


def _normalized(frame: pd.DataFrame, prefix: str) -> pd.DataFrame:
    if "ts_event" not in frame.columns:
        frame = frame.reset_index()
    keep = ["ts_event", "open", "high", "low", "close", "volume", "symbol"]
    out = frame[keep].copy()
    out["symbol"] = out["symbol"].astype(str)
    out = out[
        out["symbol"].str.upper().str.startswith(prefix.upper())
        & ~out["symbol"].str.contains("-", regex=False, na=False)
    ].copy()
    out["ts_event"] = pd.to_datetime(out["ts_event"], utc=True)
    return out


def _preopen_volumes(path: Path, prefix: str) -> Dict[Tuple[str, str], float]:
    volumes: Dict[Tuple[str, str], float] = defaultdict(float)
    for idx, raw in enumerate(_chunks(path), start=1):
        frame = _normalized(raw, prefix)
        ny = frame["ts_event"].dt.tz_convert(NY)
        minute = ny.dt.hour * 60 + ny.dt.minute
        mask = (minute >= 18 * 60) | (minute < 9 * 60 + 30)
        pre = frame.loc[mask, ["symbol", "volume"]].copy()
        pre_ny = ny.loc[mask]
        pre["trade_date"] = [
            (stamp.date() + timedelta(days=1)).isoformat()
            if stamp.hour >= 18
            else stamp.date().isoformat()
            for stamp in pre_ny
        ]
        grouped = pre.groupby(["trade_date", "symbol"])["volume"].sum()
        for key, value in grouped.items():
            volumes[(str(key[0]), str(key[1]))] += float(value)
        if idx % 25 == 0:
            print("  preopen pass chunks=%d" % idx, flush=True)
    return volumes


def materialize(source: Path, output: Path, selections: Path, prefix: str) -> None:
    volumes = _preopen_volumes(source, prefix)
    by_date: Dict[str, Tuple[str, float]] = {}
    for (session, symbol), volume in volumes.items():
        current = by_date.get(session)
        if current is None or volume > current[1] or (
            volume == current[1] and symbol < current[0]
        ):
            by_date[session] = (symbol, volume)

    selection_frame = pd.DataFrame(
        [
            {
                "session_date": session,
                "preopen_symbol": symbol,
                "preopen_volume": volume,
                "available_at_ts": session + "T09:30:00 America/New_York",
            }
            for session, (symbol, volume) in sorted(by_date.items())
        ]
    )
    selections.parent.mkdir(parents=True, exist_ok=True)
    selection_frame.to_csv(selections, index=False)

    output.parent.mkdir(parents=True, exist_ok=True)
    wrote_header = False
    rows = 0
    for idx, raw in enumerate(_chunks(source), start=1):
        frame = _normalized(raw, prefix)
        ny = frame["ts_event"].dt.tz_convert(NY)
        minute = ny.dt.hour * 60 + ny.dt.minute
        rth = (minute >= 9 * 60 + 30) & (minute <= 16 * 60)
        frame = frame.loc[rth].copy()
        sessions = ny.loc[rth].dt.strftime("%Y-%m-%d")
        wanted = sessions.map(lambda value: by_date.get(value, ("", 0.0))[0])
        frame = frame[frame["symbol"].to_numpy() == wanted.to_numpy()].copy()
        if frame.empty:
            continue
        frame["ts_event"] = frame["ts_event"].dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        frame.to_csv(output, mode="w" if not wrote_header else "a", header=not wrote_header, index=False)
        wrote_header = True
        rows += len(frame)
        if idx % 25 == 0:
            print("  RTH pass chunks=%d rows=%d" % (idx, rows), flush=True)
    if not wrote_header:
        raise RuntimeError("causal tape contains no rows")

    digest = hashlib.sha256()
    with source.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    manifest = {
        "source": str(source.resolve()),
        "source_sha256": digest.hexdigest(),
        "prefix": prefix.upper(),
        "selector": "preopen_volume_prior_globex_open_through_092959_ny",
        "selection_sessions": len(selection_frame),
        "rth_rows": rows,
        "output": str(output.resolve()),
        "selections": str(selections.resolve()),
    }
    output.with_suffix(output.suffix + ".manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print("wrote %s rows=%d sessions=%d" % (output, rows, len(selection_frame)), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--selections", required=True, type=Path)
    parser.add_argument("--prefix", required=True)
    args = parser.parse_args()
    materialize(args.source, args.output, args.selections, args.prefix)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
