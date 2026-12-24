"""Shared 1m RTH front-month / CFD loaders for first-P75 suite."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
NY = "America/New_York"

MARKET_PATHS: Dict[str, Path] = {
    "MNQ": REPO / "mnq" / "raw" / "mnq_1m_latest.csv",
    "NQ": REPO / "nq" / "raw" / "nq_front_1m_20100606_20261114.csv",
    "ES": REPO / "es" / "raw" / "es_front_1m_latest.csv",
    "MES": REPO / "mes" / "raw" / "mes_front_1m_latest.csv",
    "YM": REPO / "ym" / "raw" / "ym_front_1m_latest.csv",
    "MYM": REPO / "mym" / "raw" / "mym_front_1m_latest.csv",
    "NAS100": REPO / "fx" / "nas100_1m.csv",
    "SPX500": REPO / "fx" / "spx500_1m.csv",
}

# Local DBN sources used to materialize YM/MYM front CSVs (DBN v3 → python3.10+).
DBN_SOURCES: Dict[str, Path] = {
    "YM": REPO / "ym" / "raw" / "glbx-mdp3-20100606-20260506.ohlcv-1m.dbn.zst",
    "MYM": REPO / "mym" / "raw" / "glbx-mdp3-20100606-20260308.ohlcv-1m (mym).dbn.zst",
}

TICK = {
    "MNQ": 0.25,
    "NQ": 0.25,
    "ES": 0.25,
    "MES": 0.25,
    "YM": 1.0,
    "MYM": 1.0,
    "NAS100": 0.1,
    "SPX500": 0.1,
}
PREFIX = {
    "MNQ": "MNQ",
    "NQ": "NQ",
    "ES": "ES",
    "MES": "MES",
    "YM": "YM",
    "MYM": "MYM",
    "NAS100": "NAS100",
    "SPX500": "SPX500",
}
DB_PARENT = {
    "MNQ": "MNQ.FUT",
    "NQ": "NQ.FUT",
    "ES": "ES.FUT",
    "MES": "MES.FUT",
    "YM": "YM.FUT",
    "MYM": "MYM.FUT",
}
CFD_SYMBOLS = {"NAS100", "SPX500"}
# CFD tapes can be thinner than futures RTH; 200 bars ≈ usable day.
MIN_RTH_BARS = {"NAS100": 200, "SPX500": 200}


def _load_databento_key() -> str:
    key = os.environ.get("DATABENTO_API_KEY") or os.environ.get("DATABENTO_KEY") or ""
    if key:
        return key.strip()
    env_path = REPO / ".env.databento"
    if env_path.exists():
        for ln in env_path.read_text().splitlines():
            ln = ln.strip()
            if not ln or ln.startswith("#") or "=" not in ln:
                continue
            k, v = ln.split("=", 1)
            if k.strip() in {"DATABENTO_API_KEY", "DATABENTO_KEY", "DB_API_KEY", "API_KEY", "API_KET"}:
                return v.strip().strip('"').strip("'")
    raise RuntimeError("No DATABENTO_API_KEY in env or .env.databento")


def _dbn_to_front_csv(dbn_path: Path, out_csv: Path, prefix: str) -> Path:
    """Decode local DBN → front-month CSV (DBN v3 needs a modern databento)."""
    print(f"  decode DBN {dbn_path.name} → {out_csv.name} …", flush=True)
    try:
        import databento as db

        store = db.DBNStore.from_file(dbn_path)
        df = store.to_df().reset_index()
    except Exception as e:
        # Fall back to system python3.10 (DBN v3) when local interpreter is older.
        import subprocess
        import sys

        print(f"  local decode failed ({e}); trying python3.10 …", flush=True)
        helper = REPO / "live" / "_tmp_dbn_to_csv.py"
        helper.write_text(
            "import sys\n"
            "from pathlib import Path\n"
            "import databento as db\n"
            "import pandas as pd\n"
            "dbn, out, prefix, ny = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4]\n"
            "store = db.DBNStore.from_file(dbn)\n"
            "df = store.to_df().reset_index()\n"
            "df['symbol'] = df['symbol'].astype(str)\n"
            "df = df.loc[~df['symbol'].str.contains('-', na=False), "
            "['ts_event','open','high','low','close','volume','symbol']]\n"
            "df = df[df['symbol'].str.startswith(prefix)].copy()\n"
            "df['ts_event'] = pd.to_datetime(df['ts_event'], utc=True)\n"
            "df['d'] = df['ts_event'].dt.tz_convert(ny).dt.date\n"
            "vol = df.groupby(['d','symbol'], sort=False)['volume'].sum()\n"
            "front = vol.groupby(level='d').idxmax().map(lambda x: x[1]).rename('front')\n"
            "df = df.merge(front, left_on='d', right_index=True, how='left')\n"
            "df = df.loc[df['symbol']==df['front']].drop(columns=['front','d']).sort_values('ts_event')\n"
            "out.parent.mkdir(parents=True, exist_ok=True)\n"
            "df = df.copy()\n"
            "df['ts_event'] = df['ts_event'].dt.strftime('%Y-%m-%dT%H:%M:%SZ')\n"
            "df.to_csv(out, index=False)\n"
            "print('wrote', out, 'rows', len(df))\n",
            encoding="utf-8",
        )
        subprocess.check_call(
            ["python3.10", str(helper), str(dbn_path), str(out_csv), prefix, NY],
            cwd=str(REPO),
        )
        try:
            helper.unlink()
        except OSError:
            pass
        print(f"  wrote {out_csv} via python3.10", flush=True)
        return out_csv

    df["symbol"] = df["symbol"].astype(str)
    df = df.loc[~df["symbol"].str.contains("-", na=False), ["ts_event", "open", "high", "low", "close", "volume", "symbol"]]
    df = df[df["symbol"].str.startswith(prefix)].copy()
    df["ts_event"] = pd.to_datetime(df["ts_event"], utc=True)
    ny = df["ts_event"].dt.tz_convert(NY)
    df["d"] = ny.dt.date
    vol = df.groupby(["d", "symbol"], sort=False)["volume"].sum()
    front = vol.groupby(level="d").idxmax().map(lambda x: x[1]).rename("front")
    df = df.merge(front, left_on="d", right_index=True, how="left")
    df = df.loc[df["symbol"] == df["front"]].drop(columns=["front", "d"]).sort_values("ts_event")
    out = df.copy()
    out["ts_event"] = out["ts_event"].dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    out.to_csv(out_csv, index=False)
    print(f"  wrote {out_csv} rows={len(out):,}", flush=True)
    return out_csv


def fetch_front_1m_csv(
    symbol: str,
    out_csv: Path,
    *,
    start: str = "2025-08-01",
    end: str = "2026-11-24",
) -> Path:
    """Download parent OHLCV-1m via Databento and write a front-month CSV."""
    import databento as db

    key = _load_databento_key()
    parent = DB_PARENT[symbol]
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    dbn_out = out_csv.with_suffix(".ohlcv-1m.dbn.zst")
    if dbn_out.exists():
        dbn_out.unlink()
    print(f"  Databento fetch {parent} {start}→{end} …", flush=True)
    client = db.Historical(key=key)
    client.timeseries.get_range(
        dataset="GLBX.MDP3",
        symbols=parent,
        schema="ohlcv-1m",
        start=start,
        end=end,
        stype_in="parent",
        path=str(dbn_out),
    )
    return _dbn_to_front_csv(dbn_out, out_csv, PREFIX[symbol])


def ensure_market_csv(symbol: str) -> Path:
    sym = symbol.upper()
    if sym not in MARKET_PATHS:
        raise KeyError(f"Unknown first-P75 market: {sym}")
    path = MARKET_PATHS[sym]
    if path.exists() and path.stat().st_size > 1_000_000:
        return path
    if sym in CFD_SYMBOLS:
        raise FileNotFoundError(f"Missing CFD 1m tape for {sym}: {path}")
    if sym in DBN_SOURCES and DBN_SOURCES[sym].exists():
        return _dbn_to_front_csv(DBN_SOURCES[sym], path, PREFIX[sym])
    if sym in DB_PARENT:
        return fetch_front_1m_csv(sym, path)
    raise FileNotFoundError(f"Missing 1m tape for {sym}: {path}")


def load_1m_front_rth(symbol: str, warmup_days: int, chart_days: int) -> Tuple[pd.DataFrame, List[str]]:
    sym = symbol.upper()
    path = ensure_market_csv(sym)
    prefix = PREFIX[sym]
    raw = pd.read_csv(path, usecols=["ts_event", "open", "high", "low", "close", "volume", "symbol"])
    raw = raw[~raw["symbol"].astype(str).str.contains("-", na=False)].copy()
    raw = raw[raw["symbol"].astype(str).str.startswith(prefix)].copy()
    raw["ts"] = pd.to_datetime(raw["ts_event"], utc=True).dt.tz_convert(NY)
    raw = (
        raw.groupby(["symbol", "ts"], as_index=False)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
        )
    )
    raw["session"] = raw["ts"].dt.strftime("%Y-%m-%d")
    if sym in CFD_SYMBOLS:
        # Single continuous CFD symbol — no front roll.
        pass
    else:
        leader = (
            raw.groupby(["session", "symbol"], as_index=False)["volume"]
            .sum()
            .sort_values("volume", ascending=False)
            .groupby("session", as_index=False)
            .first()[["session", "symbol"]]
        )
        raw = raw.merge(leader, on=["session", "symbol"], how="inner")
    hm = raw["ts"].dt.hour * 60 + raw["ts"].dt.minute
    rth = raw[(hm >= 9 * 60 + 30) & (hm < 16 * 60)].sort_values("ts").reset_index(drop=True)
    day_counts = rth.groupby("session")["close"].count()
    min_bars = int(MIN_RTH_BARS.get(sym, 300))
    elig = day_counts[day_counts >= min_bars].index.tolist()
    elig.sort()
    if len(elig) < chart_days:
        raise RuntimeError(
            f"{sym}: only {len(elig)} RTH days with >={min_bars} bars; need {chart_days}"
        )
    chart_sessions = elig[-chart_days:]
    keep_from = max(0, len(elig) - chart_days - warmup_days)
    keep = set(elig[keep_from:])
    df = rth[rth["session"].isin(keep)].copy().reset_index(drop=True)
    return df, chart_sessions
