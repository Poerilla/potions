"""Build and persist Pass-1 pattern caches for an execution tape."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Iterable, Optional

import numpy as np
import pandas as pd

from .patterns import PASS1_PATTERNS, detect_long_ma_events, detect_pass1_events

NY = "America/New_York"
CACHE_KEYS = (
    "long",
    "short",
    "long_stop",
    "short_stop",
    "long_retest",
    "short_retest",
    "long_trigger",
    "short_trigger",
)


def load_m1_csv(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    tscol = "ts_event" if "ts_event" in df.columns else "ts"
    ts = pd.to_datetime(df[tscol], utc=True, errors="coerce").dt.tz_convert(NY)
    df = df.assign(ts=ts).dropna(subset=["ts"]).sort_values("ts").drop_duplicates("ts", keep="last")
    for col in ("open", "high", "low", "close", "volume"):
        if col not in df.columns:
            df[col] = 0.0
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"])
    ok = (df["open"] > 0) & (df["high"] > 0) & (df["low"] > 0) & (df["close"] > 0) & (df["high"] >= df["low"])
    return df.loc[ok, ["ts", "open", "high", "low", "close", "volume"]].set_index("ts")


def cache_path(hub: Path, symbol: str, tf: str) -> Path:
    return hub / "pattern_cache" / f"{symbol.lower()}_{tf}_pass1"


def cache_ready(path: Path, n_bars: Optional[int] = None) -> bool:
    meta_path = path / "META.json"
    ts_path = path / "ts.npy"
    if not meta_path.exists() or not ts_path.exists():
        return False
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return False
    n = int(meta.get("n") or 0)
    if n_bars is not None and n != int(n_bars):
        return False
    return all((path / f"{pid}.npz").exists() for pid in PASS1_PATTERNS)


def build_pattern_cache(df: pd.DataFrame, *, metal: bool = True) -> Dict[str, Dict[str, np.ndarray]]:
    return detect_pass1_events(df, metal=metal)


def save_pattern_cache(path: Path, cache: Dict[str, Dict[str, np.ndarray]], index: pd.DatetimeIndex) -> None:
    path.mkdir(parents=True, exist_ok=True)
    np.save(path / "ts.npy", np.asarray(index.asi8, dtype=np.int64))
    for pid in PASS1_PATTERNS:
        save_pattern_block(path, pid, cache[pid])
    _write_meta(path, len(index))


def save_pattern_block(path: Path, pattern_id: str, block: Dict[str, np.ndarray]) -> None:
    path.mkdir(parents=True, exist_ok=True)
    payload = {key: np.asarray(block[key]) for key in CACHE_KEYS}
    np.savez_compressed(path / f"{pattern_id}.npz", **payload)


def write_pattern_cache(
    path: Path,
    df: pd.DataFrame,
    *,
    metal: bool = True,
    progress=None,
) -> None:
    path.mkdir(parents=True, exist_ok=True)
    np.save(path / "ts.npy", np.asarray(df.index.asi8, dtype=np.int64))

    def sink(pid: str, block: Dict[str, np.ndarray]) -> None:
        save_pattern_block(path, pid, block)

    detect_pass1_events(df, metal=metal, sink=sink, progress=progress)
    _write_meta(path, len(df))


LONG_MA_PATTERNS = ("ema_pullback_long", "kama_flip_long")


def long_ma_ready(path: Path) -> bool:
    return all((path / f"{pid}.npz").exists() for pid in LONG_MA_PATTERNS)


def write_long_ma_cache(path: Path, df: pd.DataFrame) -> None:
    path.mkdir(parents=True, exist_ok=True)
    for pid, block in detect_long_ma_events(df).items():
        save_pattern_block(path, pid, block)


def load_pattern_block(path: Path, pattern_id: str) -> Dict[str, np.ndarray]:
    raw = np.load(path / f"{pattern_id}.npz", allow_pickle=False)
    return {key: raw[key] for key in CACHE_KEYS}


def load_pattern_cache(path: Path, pattern_ids: Optional[Iterable[str]] = None) -> Dict[str, Dict[str, np.ndarray]]:
    ids = list(pattern_ids) if pattern_ids is not None else list(PASS1_PATTERNS)
    cache: Dict[str, Dict[str, np.ndarray]] = {}
    for pid in ids:
        cache[pid] = load_pattern_block(path, pid)
    return cache


def _write_meta(path: Path, n: int) -> None:
    (path / "META.json").write_text(json.dumps({"n": int(n), "patterns": PASS1_PATTERNS}, indent=2), encoding="utf-8")
