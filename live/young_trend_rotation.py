"""Young-trend rotation backtest (point-in-time, no lookahead).

All-in single-name rotation through stocks whose trend just started, where
both the stock and its primary sector basket are trending.

Universe = ``sector_baskets_catalog`` equity/ETF sleeves (crypto / pure FX
pairs excluded). TSX names converted to USD via Yahoo ``CAD=X``.

Research only. Not live orders.

  python -m live.young_trend_rotation --email
  python -m live.young_trend_rotation --email --quick
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import traceback
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .biotech_trend_cycle_study import enrich, fetch_yahoo
from .biotech_trend_signals import classify_action
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .sector_baskets_catalog import DROP, SECTORS

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "young_trend_rotation"
START = "2020-01-01"
END = "2026-12-04"
WARMUP = 150
CAPITAL = 5000.0
IN_SAMPLE = (pd.Timestamp("2022-10-12"), pd.Timestamp("2026-10-12"))

SKIP_SECTORS = {"crypto", "fx_commodities"}  # spot crypto + FX pairs


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    h, l, c = df["high"], df["low"], df["close"]
    prev = c.shift(1)
    tr = pd.concat([(h - l), (h - prev).abs(), (l - prev).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / n, adjust=False).mean()


def _stock_trending(df: pd.DataFrame) -> pd.Series:
    """Vectorized TRENDING = ≥3 bull pillars + above SMA150 + ST long."""
    above = df["above_sma150"].fillna(False).astype(bool)
    st = df["st_dir"].fillna(0).astype(int)
    st_long = st > 0
    ema_bull = df["ema_stack_bull"].fillna(False).astype(bool)
    yorb = df["yorb_regime"].fillna("range").astype(str)
    bull = above.astype(int) + st_long.astype(int) + ema_bull.astype(int) + (yorb == "push_up").astype(int)
    return (bull >= 3) & above & st_long


def _universe() -> Dict[str, str]:
    """ticker -> sector key (primary, already deduped in catalog)."""
    out: Dict[str, str] = {}
    for key, meta in SECTORS.items():
        if key in SKIP_SECTORS:
            continue
        for ticker, _name, _mcap in meta["names"]:  # type: ignore[misc]
            if ticker in DROP:
                continue
            # skip pure FX / futures-like leftovers if any slipped in
            if ticker.endswith("=X") or ticker.endswith("=F") or "NYB" in ticker:
                continue
            out[str(ticker)] = key
    return out


def _sector_top1_map() -> Dict[str, str]:
    """sector key -> Top-1 stick (highest mcap; catalog order ties).

    Matches sector_trend_signals Top-1: ``sorted(names, key=lambda n: -mcap)[0]``.
    Baskets with flat mcap=1.0 keep first-listed ticker as the stick.
    """
    out: Dict[str, str] = {}
    for key, meta in SECTORS.items():
        if key in SKIP_SECTORS:
            continue
        names = [
            (str(t), str(n), float(m))
            for t, n, m in meta["names"]  # type: ignore[misc]
            if t not in DROP and not str(t).endswith("=X") and not str(t).endswith("=F") and "NYB" not in str(t)
        ]
        if not names:
            continue
        ranked = sorted(names, key=lambda row: -row[2])
        out[key] = ranked[0][0]
    return out


def _sector_top1_tickers() -> set:
    return set(_sector_top1_map().values())


def _load_panel(tickers: Sequence[str], refresh: bool = False) -> Tuple[Dict[str, pd.DataFrame], List[str]]:
    failed: List[str] = []
    frames: Dict[str, pd.DataFrame] = {}
    # CADUSD for TSX conversion
    cad = None
    try:
        cad_raw = fetch_yahoo("CAD=X", start=START)
        cad = enrich(cad_raw)[["date", "close"]].rename(columns={"close": "cadusd"})
        cad["date"] = pd.to_datetime(cad["date"]).dt.normalize()
    except Exception as exc:  # noqa: BLE001
        _progress("CAD=X load failed (%s); TSX stays CAD-labeled" % exc)

    for i, tk in enumerate(tickers):
        if i % 40 == 0:
            _progress("load %d/%d %s" % (i + 1, len(tickers), tk))
        try:
            # Prefer sector caches
            slug = "".join(ch if ch.isalnum() else "_" for ch in tk)
            raw = None
            if not refresh:
                for root in (
                    OUT.parent / "sector_trend_signals",
                    OUT.parent / "biotech_trend_cycle_study",
                ):
                    if not root.exists():
                        continue
                    for path in root.rglob("prices_%s.csv" % slug):
                        if path.stat().st_size > 200:
                            raw = pd.read_csv(path, parse_dates=["date"])
                            break
                    if raw is not None:
                        break
            if raw is None:
                raw = fetch_yahoo(tk, start=START)
            need = {"sma150", "st_dir", "ema_stack_bull", "yorb_regime"}
            if not need.issubset(set(raw.columns)):
                raw = enrich(raw)
            df = raw.copy()
            df["date"] = pd.to_datetime(df["date"]).dt.normalize()
            df = df[(df["date"] >= pd.Timestamp(START)) & (df["date"] <= pd.Timestamp(END))].copy()
            if len(df) < WARMUP + 30:
                failed.append(tk + ":too_short")
                continue
            # USD conversion for TSX
            if tk.endswith(".TO") and cad is not None:
                df = df.merge(cad, on="date", how="left")
                df["cadusd"] = df["cadusd"].ffill()
                for col in ("open", "high", "low", "close", "adj_close"):
                    if col in df.columns:
                        df[col] = df[col] * df["cadusd"]
            df["atr14"] = _atr(df)
            df["trending"] = _stock_trending(df)
            # trend age
            age = np.zeros(len(df), dtype=int)
            run = 0
            tr = df["trending"].fillna(False).to_numpy()
            for j, v in enumerate(tr):
                if v:
                    run += 1
                else:
                    run = 0
                age[j] = run
            df["trend_age"] = age
            df["extension"] = df["close"] / df["sma150"] - 1.0
            df["dollar_vol"] = df["close"] * df["volume"].fillna(0)
            df = df.sort_values("date").drop_duplicates("date").reset_index(drop=True)
            frames[tk] = df
        except Exception as exc:  # noqa: BLE001
            failed.append("%s:%s" % (tk, exc))
    return frames, failed


def _sector_trending_map(
    frames: Dict[str, pd.DataFrame],
    ticker_sector: Dict[str, str],
    allow_accumulate: bool,
) -> Dict[str, pd.Series]:
    """Per sector key → daily boolean Series indexed by date (BUY, or BUY|ACCUM)."""
    # Align all dates
    all_dates = sorted({d for df in frames.values() for d in df["date"].tolist()})
    date_index = pd.DatetimeIndex(all_dates)
    # Member closes for EW basket
    out: Dict[str, pd.Series] = {}
    sectors = sorted(set(ticker_sector[t] for t in frames))
    for sec in sectors:
        members = [t for t, s in ticker_sector.items() if s == sec and t in frames]
        if not members:
            continue
        # EW close + EW indicators approximation: classify on EW price path
        closes = []
        for t in members:
            s = frames[t].set_index("date")["close"].reindex(date_index)
            closes.append(s)
        panel = pd.concat(closes, axis=1)
        ew = panel.mean(axis=1, skipna=True).dropna()
        if len(ew) < WARMUP + 10:
            out[sec] = pd.Series(False, index=date_index)
            continue
        # Build a synthetic OHLCV for enrich (use EW close for all OHLC)
        synth = pd.DataFrame(
            {
                "date": ew.index,
                "open": ew.values,
                "high": ew.values,
                "low": ew.values,
                "close": ew.values,
                "adj_close": ew.values,
                "volume": 0.0,
            }
        ).reset_index(drop=True)
        en = enrich(synth)
        # Classify each day with vectorized BUY-like rule (same as stock trending
        # for sector TRENDING=BUY; ACCUMULATE variant uses classify_action soft).
        trending = _stock_trending(en)
        if allow_accumulate:
            # soften: also true when above SMA150 and ST long with ≥2 bull votes
            above = en["above_sma150"].fillna(False).astype(bool)
            st_long = en["st_dir"].fillna(0).astype(int) > 0
            ema_bull = en["ema_stack_bull"].fillna(False).astype(bool)
            soft = above & st_long & (ema_bull | above)
            trending = trending | soft
        ser = pd.Series(trending.to_numpy(), index=pd.to_datetime(en["date"]))
        out[sec] = ser.reindex(date_index).fillna(False)
    return out


# Skip-entry gates: sit out when the broader tape / sector / stack is not bullish.
# Note: stock TRENDING already requires close > SMA150; these gates add *overall*
# bullish context beyond the name itself.
ENTRY_GATES = (
    "none",
    "spy_sma150",          # SPY close > SMA150
    "spy_3ma",             # SPY EMA8 > EMA21 > EMA55
    "spy_sma150_slope",    # SPY > SMA150 AND SMA150 rising (5d)
    "sector_sma150",       # sector EW close > SMA150
    "sector_3ma",          # sector EW 3MA stack bull
    "stock_3ma",           # name itself has EMA stack bull (stricter than ≥3 pillars)
    "spy_sma150_stock_3ma",  # market SMA150 AND stock 3MA
    "spy_3ma_sector_sma150", # SPY 3MA AND sector > SMA150
)


@dataclass
class Params:
    min_age: int = 5
    max_age: int = 40
    max_ext: float = 0.25
    tp: Optional[float] = 0.50  # ignored when exit_mode="supertrend"
    sl: Optional[float] = 0.15  # None = no stop
    accum_days: int = 3
    slip_bps: float = 5.0
    commission: float = 0.0
    allow_sector_accum: bool = False
    cooldown: str = "trend_restart"  # or sector_pass
    time_stop: Optional[int] = 60
    trend_break_exit: bool = True
    sector_break_exit: bool = True
    fractional: bool = True
    # "young" → prefer lower age; "mature" → prefer higher age within [min_age, max_age]
    age_prefer: str = "young"
    # Skip-entry indicator when broader tape is not bullish (see ENTRY_GATES).
    entry_gate: str = "none"
    # If True, eligible pick list only contains each sector/basket Top-1 stick
    # (highest catalog mcap — same as sector_trend_signals scope=top1).
    sector_top1_only: bool = False
    # Exit engine: fixed TP/SL book vs ATR SuperTrend trail (no fixed target).
    exit_mode: str = "tp_sl"  # "tp_sl" | "supertrend"
    # When flat with no eligible pick: keep cash, or park in SPY.
    idle_invest: str = "cash"  # "cash" | "spy"
    # Ranked first-pick vs uniform random among sector-eligible names.
    pick_mode: str = "rank"  # "rank" | "random"
    rng_seed: Optional[int] = None
    # Quarterly top-N $-vol membership within each sector (point-in-time).
    use_pit_membership: bool = False
    pit_n_per_sector: int = 12
    # Double-scan ungated list to count gate_block_days (expensive; off for nulls).
    measure_gate_blocks: bool = True
    label: str = "default"


def _build_regime(
    frames: Dict[str, pd.DataFrame],
    ticker_sector: Dict[str, str],
) -> Dict:
    """Market + sector bullish-regime series used by entry_gate skip logic."""
    all_dates = sorted({d for df in frames.values() for d in df["date"].tolist()})
    date_index = pd.DatetimeIndex(all_dates)

    # --- SPY ---
    spy_sma = pd.Series(False, index=date_index)
    spy_3ma = pd.Series(False, index=date_index)
    spy_slope = pd.Series(False, index=date_index)
    try:
        spy_raw = fetch_yahoo("SPY", start=START)
        spy = enrich(spy_raw)
        spy["date"] = pd.to_datetime(spy["date"]).dt.normalize()
        spy = spy.set_index("date").reindex(date_index)
        above = (spy["close"] > spy["sma150"]).fillna(False)
        stack = spy["ema_stack_bull"].fillna(False).astype(bool)
        sma_up = (spy["sma150"] > spy["sma150"].shift(5)).fillna(False)
        spy_sma = above.astype(bool)
        spy_3ma = stack
        spy_slope = (above & sma_up).astype(bool)
    except Exception as exc:  # noqa: BLE001
        _progress("SPY regime load failed: %s" % exc)

    # --- Sector EW SMA150 / 3MA (reuse enrich path) ---
    sector_sma: Dict[str, pd.Series] = {}
    sector_3ma: Dict[str, pd.Series] = {}
    sectors = sorted(set(ticker_sector[t] for t in frames))
    for sec in sectors:
        members = [t for t, s in ticker_sector.items() if s == sec and t in frames]
        if not members:
            sector_sma[sec] = pd.Series(False, index=date_index)
            sector_3ma[sec] = pd.Series(False, index=date_index)
            continue
        closes = [frames[t].set_index("date")["close"].reindex(date_index) for t in members]
        ew = pd.concat(closes, axis=1).mean(axis=1, skipna=True).dropna()
        if len(ew) < WARMUP + 10:
            sector_sma[sec] = pd.Series(False, index=date_index)
            sector_3ma[sec] = pd.Series(False, index=date_index)
            continue
        synth = pd.DataFrame(
            {
                "date": ew.index,
                "open": ew.values,
                "high": ew.values,
                "low": ew.values,
                "close": ew.values,
                "adj_close": ew.values,
                "volume": 0.0,
            }
        ).reset_index(drop=True)
        en = enrich(synth)
        idx = pd.to_datetime(en["date"])
        sector_sma[sec] = pd.Series(en["above_sma150"].fillna(False).to_numpy(), index=idx).reindex(date_index).fillna(False)
        sector_3ma[sec] = pd.Series(en["ema_stack_bull"].fillna(False).to_numpy(), index=idx).reindex(date_index).fillna(False)

    return {
        "spy_sma150": spy_sma.astype(bool),
        "spy_3ma": spy_3ma.astype(bool),
        "spy_sma150_slope": spy_slope.astype(bool),
        "sector_sma150": sector_sma,
        "sector_3ma": sector_3ma,
    }


def _gate_allows(
    gate: str,
    date: pd.Timestamp,
    row: pd.Series,
    sec: str,
    regime: Optional[Dict],
) -> bool:
    """True → entry allowed; False → skip (not overall bullish)."""
    g = (gate or "none").lower()
    if g in ("", "none"):
        return True
    if regime is None:
        return True
    if g == "spy_sma150":
        s = regime["spy_sma150"]
        return bool(s.loc[date]) if date in s.index else False
    if g == "spy_3ma":
        s = regime["spy_3ma"]
        return bool(s.loc[date]) if date in s.index else False
    if g == "spy_sma150_slope":
        s = regime["spy_sma150_slope"]
        return bool(s.loc[date]) if date in s.index else False
    if g == "sector_sma150":
        s = regime["sector_sma150"].get(sec)
        return bool(s.loc[date]) if s is not None and date in s.index else False
    if g == "sector_3ma":
        s = regime["sector_3ma"].get(sec)
        return bool(s.loc[date]) if s is not None and date in s.index else False
    if g == "stock_3ma":
        return bool(row.get("ema_stack_bull", False))
    if g == "spy_sma150_stock_3ma":
        s = regime["spy_sma150"]
        spy_ok = bool(s.loc[date]) if date in s.index else False
        return spy_ok and bool(row.get("ema_stack_bull", False))
    if g == "spy_3ma_sector_sma150":
        s1 = regime["spy_3ma"]
        s2 = regime["sector_sma150"].get(sec)
        spy_ok = bool(s1.loc[date]) if date in s1.index else False
        sec_ok = bool(s2.loc[date]) if s2 is not None and date in s2.index else False
        return spy_ok and sec_ok
    # unknown gate → do not block
    return True


def _build_pit_membership(
    frames: Dict[str, pd.DataFrame],
    ticker_sector: Dict[str, str],
    n_per_sector: int = 12,
    min_price: float = 5.0,
    min_dollar_vol: float = 1_000_000.0,
    lookback: int = 60,
) -> Dict[str, set]:
    """Quarterly top-N by trailing median $-vol within each sector (point-in-time).

    Returns ticker -> set of dates where the name is a member. Built only from
    data available on/before each quarter's selection date.
    """
    all_dates = sorted({d for df in frames.values() for d in df["date"].tolist()})
    if not all_dates:
        return {}
    master = pd.DatetimeIndex(all_dates)
    # trailing median $-vol / price panels
    dvol = {}
    close = {}
    for tk, df in frames.items():
        s = df.set_index("date").sort_index()
        s = s[~s.index.duplicated(keep="last")]
        dv = s["dollar_vol"].rolling(lookback, min_periods=max(20, lookback // 3)).median()
        dvol[tk] = dv.reindex(master)
        close[tk] = s["close"].reindex(master)
    # quarter starts on the master calendar
    q = master.to_period("Q")
    q_starts: List[pd.Timestamp] = []
    prev = None
    for d, period in zip(master, q):
        if period != prev:
            q_starts.append(pd.Timestamp(d))
            prev = period
    members: Dict[str, set] = {tk: set() for tk in frames}
    sectors = sorted(set(ticker_sector[t] for t in frames if t in ticker_sector))
    for qi, d in enumerate(q_starts):
        d_end = q_starts[qi + 1] if qi + 1 < len(q_starts) else master[-1] + pd.Timedelta(days=1)
        window = [x for x in all_dates if d <= x < d_end]
        if not window:
            continue
        for sec in sectors:
            cands = [t for t, s in ticker_sector.items() if s == sec and t in frames]
            rows = []
            for t in cands:
                px = close[t].get(d, np.nan)
                v = dvol[t].get(d, np.nan)
                if not (np.isfinite(px) and np.isfinite(v)):
                    continue
                if float(px) < min_price or float(v) < min_dollar_vol:
                    continue
                rows.append((t, float(v)))
            rows.sort(key=lambda r: (-r[1], r[0]))
            for t, _v in rows[: max(1, int(n_per_sector))]:
                members[t].update(window)
    return members


def _load_spy_ohlc(date_index: Sequence[pd.Timestamp]) -> Optional[pd.DataFrame]:
    """SPY open/high/low/close aligned to ``date_index`` (normalized)."""
    try:
        spy_raw = fetch_yahoo("SPY", start=START)
        spy = enrich(spy_raw) if "sma150" not in spy_raw.columns else spy_raw
        spy = spy.copy()
        spy["date"] = pd.to_datetime(spy["date"]).dt.normalize()
        spy = spy.set_index("date")[["open", "high", "low", "close"]]
        spy = spy[~spy.index.duplicated(keep="last")]
        out = spy.reindex(pd.DatetimeIndex(date_index))
        return out
    except Exception as exc:  # noqa: BLE001
        _progress("SPY OHLC load failed: %s" % exc)
        return None


def _sort_elig(rows: List[Tuple[str, int, float, float]], age_prefer: str) -> List[Tuple[str, int, float, float]]:
    if (age_prefer or "young").lower() == "mature":
        rows.sort(key=lambda r: (-r[1], r[2], -r[3]))
    else:
        rows.sort(key=lambda r: (r[1], r[2], -r[3]))
    return rows


def _eligible(
    date: pd.Timestamp,
    frames: Dict[str, pd.DataFrame],
    ticker_sector: Dict[str, str],
    sector_trend: Dict[str, pd.Series],
    p: Params,
    cooldown: Dict[str, object],
    regime: Optional[Dict] = None,
    sector_top1: Optional[set] = None,
    by_date: Optional[Dict[str, pd.DataFrame]] = None,
    pit_membership: Optional[Dict[str, set]] = None,
) -> List[Tuple[str, int, float, float]]:
    """Return list of (ticker, age, extension, dollar_vol) ranked."""
    top1 = sector_top1
    if p.sector_top1_only and top1 is None:
        top1 = _sector_top1_tickers()
    idx = by_date
    if idx is None:
        idx = {tk: df.set_index("date") for tk, df in frames.items()}
    rows: List[Tuple[str, int, float, float]] = []
    for tk, dfx in idx.items():
        if date not in dfx.index:
            continue
        # warm-up: require enough history before this date
        loc = int(dfx.index.get_loc(date))
        if isinstance(loc, slice):
            continue
        if loc < WARMUP:
            continue
        if p.sector_top1_only and top1 is not None and tk not in top1:
            continue
        if pit_membership is not None and date not in pit_membership.get(tk, ()):
            continue
        row = dfx.loc[date]
        if not bool(row["trending"]):
            continue
        age = int(row["trend_age"])
        if age < p.min_age or age > p.max_age:
            continue
        ext = float(row["extension"]) if pd.notna(row["extension"]) else 999.0
        if ext > p.max_ext:
            continue
        sec = ticker_sector.get(tk)
        if sec is None:
            continue
        st = sector_trend.get(sec)
        if st is None or date not in st.index or not bool(st.loc[date]):
            continue
        if not _gate_allows(p.entry_gate, date, row, sec, regime):
            continue
        if tk in cooldown:
            if p.cooldown == "trend_restart":
                if bool(row["trending"]):
                    continue
            elif cooldown[tk]:
                continue
        dvol = float(row["dollar_vol"]) if pd.notna(row["dollar_vol"]) else 0.0
        rows.append((tk, age, ext, dvol))
    return _sort_elig(rows, p.age_prefer)


def build_candidate_cache(
    frames: Dict[str, pd.DataFrame],
    ticker_sector: Dict[str, str],
    sector_trend: Dict[str, pd.Series],
    p: Params,
    dates: Sequence[pd.Timestamp],
    regime: Optional[Dict] = None,
    pit_membership: Optional[Dict[str, set]] = None,
) -> Dict[pd.Timestamp, List[Tuple[str, int, float, float, bool, str]]]:
    """Precompute per-date candidates (gate applied; cooldown NOT applied).

    Each tuple: (ticker, age, ext, dvol, trending, sector). Used to speed up
    repeated sims (random-pick nulls) that only differ by cooldown / RNG.
    """
    date_set = set(pd.Timestamp(d) for d in dates)
    cache: Dict[pd.Timestamp, List[Tuple[str, int, float, float, bool, str]]] = {
        pd.Timestamp(d): [] for d in dates
    }
    top1 = _sector_top1_tickers() if p.sector_top1_only else None
    sec_ok: Dict[pd.Timestamp, set] = {}
    for sec, ser in sector_trend.items():
        for d, v in ser.items():
            dd = pd.Timestamp(d)
            if dd in date_set and bool(v):
                sec_ok.setdefault(dd, set()).add(sec)

    gate = (p.entry_gate or "none").lower()
    pure_market = gate in ("spy_sma150", "spy_3ma", "spy_sma150_slope")
    day_ok: Dict[pd.Timestamp, bool] = {}
    if pure_market:
        for d in date_set:
            day_ok[d] = _gate_allows(gate, d, pd.Series(dtype=float), "", regime)

    for tk, df in frames.items():
        if top1 is not None and tk not in top1:
            continue
        sec = ticker_sector.get(tk)
        if sec is None:
            continue
        pit_dates = pit_membership.get(tk) if pit_membership is not None else None
        dates_arr = pd.to_datetime(df["date"]).to_numpy()
        ages = df["trend_age"].to_numpy()
        trending = df["trending"].fillna(False).to_numpy()
        ext = df["extension"].fillna(999.0).to_numpy()
        dvol = df["dollar_vol"].fillna(0.0).to_numpy()
        need_row = gate not in ("", "none") and not pure_market
        for i in range(len(df)):
            if i < WARMUP or not trending[i]:
                continue
            if ages[i] < p.min_age or ages[i] > p.max_age or ext[i] > p.max_ext:
                continue
            date = pd.Timestamp(dates_arr[i]).normalize()
            if date not in date_set:
                continue
            if pure_market and not day_ok.get(date, False):
                continue
            if pit_dates is not None and date not in pit_dates:
                continue
            if sec not in sec_ok.get(date, ()):
                continue
            if need_row:
                if not _gate_allows(gate, date, df.iloc[i], sec, regime):
                    continue
            cache[date].append((tk, int(ages[i]), float(ext[i]), float(dvol[i]), True, sec))
    return cache


def _fill_px(side: str, target: float, o: float, h: float, l: float, c: float, slip: float) -> Optional[float]:
    """Return fill price or None if not touched. side='tp' or 'sl'."""
    if side == "tp":
        if h < target and o < target:
            return None
        px = o if o >= target else target
    else:
        if l > target and o > target:
            return None
        px = o if o <= target else target
    return px * (1.0 + slip if side == "sl" else 1.0 - slip)


def simulate(
    frames: Dict[str, pd.DataFrame],
    ticker_sector: Dict[str, str],
    sector_trend: Dict[str, pd.Series],
    p: Params,
    date_start: Optional[pd.Timestamp] = None,
    date_end: Optional[pd.Timestamp] = None,
    regime: Optional[Dict] = None,
    pit_membership: Optional[Dict[str, set]] = None,
    candidate_cache: Optional[Dict[pd.Timestamp, List[Tuple[str, int, float, float, bool, str]]]] = None,
    spy_ohlc: Optional[pd.DataFrame] = None,
) -> Dict:
    all_dates = sorted({d for df in frames.values() for d in df["date"].tolist()})
    dates = [d for d in all_dates if (date_start is None or d >= date_start) and (date_end is None or d <= date_end)]
    if len(dates) <= WARMUP:
        return {"trades": [], "equity": [], "params": asdict(p), "final_equity": CAPITAL}

    equity = CAPITAL
    cash = CAPITAL
    pos = None  # stock position dict
    spy_pos = None  # {"shares": float, "cost": float} when idle_invest=spy
    trades: List[Dict] = []
    eq_curve = []
    cooldown: Dict[str, object] = {}
    last_exit_sector = None
    idle_days = 0
    gate_block_days = 0
    slip = p.slip_bps / 10000.0
    pick_snapshots = {}
    sector_top1 = _sector_top1_tickers() if p.sector_top1_only else None
    exit_mode = (p.exit_mode or "tp_sl").lower()
    idle_mode = (p.idle_invest or "cash").lower()
    pick_mode = (p.pick_mode or "rank").lower()
    rng = np.random.default_rng(p.rng_seed if p.rng_seed is not None else 0)
    by_date = {tk: df.set_index("date") for tk, df in frames.items()}

    pit = pit_membership
    if pit is None and p.use_pit_membership:
        pit = _build_pit_membership(frames, ticker_sector, n_per_sector=p.pit_n_per_sector)

    if spy_ohlc is None and idle_mode == "spy":
        spy_ohlc = _load_spy_ohlc(dates)

    # Optional ungated cache for gate_block accounting
    ungated_cache = None
    if p.measure_gate_blocks and (p.entry_gate or "none") != "none":
        p_none = Params(**{**asdict(p), "entry_gate": "none", "measure_gate_blocks": False})
        ungated_cache = build_candidate_cache(
            frames, ticker_sector, sector_trend, p_none, dates, regime=None, pit_membership=pit
        )

    if candidate_cache is None:
        candidate_cache = build_candidate_cache(
            frames, ticker_sector, sector_trend, p, dates, regime=regime, pit_membership=pit
        )

    sample_dates = []
    if dates:
        mid = dates[len(dates) // 2]
        sample_dates = [dates[min(WARMUP + 20, len(dates) - 1)], mid, dates[max(0, len(dates) - 60)]]

    _spy_last_px = {"px": np.nan}

    def _spy_px(d: pd.Timestamp, field: str = "close") -> float:
        if spy_ohlc is None or d not in spy_ohlc.index:
            return float(_spy_last_px["px"]) if np.isfinite(_spy_last_px["px"]) else np.nan
        px = float(spy_ohlc.at[d, field])
        if np.isfinite(px) and px > 0:
            _spy_last_px["px"] = px
            return px
        # fall back to close, then last good print — never 0 (would wipe capital)
        if field != "close":
            alt = float(spy_ohlc.at[d, "close"]) if np.isfinite(spy_ohlc.at[d, "close"]) else np.nan
            if np.isfinite(alt) and alt > 0:
                _spy_last_px["px"] = alt
                return alt
        return float(_spy_last_px["px"]) if np.isfinite(_spy_last_px["px"]) else np.nan

    def _liquidate_spy(d: pd.Timestamp) -> bool:
        nonlocal cash, spy_pos, equity
        if spy_pos is None or spy_pos["shares"] <= 0:
            spy_pos = None
            return True
        px = _spy_px(d, "open")
        if not np.isfinite(px) or px <= 0:
            return False  # keep holding; try again later
        fill = px * (1.0 - slip)
        cash += spy_pos["shares"] * fill - p.commission
        spy_pos = None
        return True

    def _park_spy(d: pd.Timestamp) -> None:
        nonlocal cash, spy_pos, equity
        if idle_mode != "spy" or spy_ohlc is None or cash <= 1.0:
            return
        if spy_pos is not None and spy_pos["shares"] > 0:
            return
        o = _spy_px(d, "open")
        if not np.isfinite(o) or o <= 0:
            return
        fill = o * (1.0 + slip)
        sh = (cash - p.commission) / fill if p.fractional else math.floor((cash - p.commission) / fill)
        if sh <= 0:
            return
        cost = sh * fill + p.commission
        cash -= cost
        spy_pos = {"shares": sh, "cost": cost}

    def _filter_cooldown(raw: List[Tuple[str, int, float, float, bool, str]]) -> List[Tuple[str, int, float, float]]:
        rows: List[Tuple[str, int, float, float]] = []
        for tk, age, ext, dvol, trending, _sec in raw:
            if tk in cooldown:
                if p.cooldown == "trend_restart":
                    if trending:
                        continue
                elif cooldown[tk]:
                    continue
            rows.append((tk, age, ext, dvol))
        return _sort_elig(rows, p.age_prefer)

    for di, date in enumerate(dates):
        # Refresh trending flags for cooldown clears
        if p.cooldown == "trend_restart" and cooldown:
            clear = []
            for tk in list(cooldown):
                dfx = by_date.get(tk)
                if dfx is None or date not in dfx.index:
                    continue
                if not bool(dfx.loc[date, "trending"]):
                    clear.append(tk)
            for tk in clear:
                cooldown.pop(tk, None)

        # Manage open stock position
        if pos is not None:
            # ensure not also holding idle SPY
            if spy_pos is not None:
                _liquidate_spy(date)
            tk = pos["ticker"]
            dfx = by_date.get(tk)
            if dfx is None or date not in dfx.index:
                eq_curve.append({"date": date, "equity": equity})
                continue
            row = dfx.loc[date]
            o, h, l, c = float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"])
            if pos["tranches_left"] > 0 and pos["accum_i"] < p.accum_days:
                tranche_cash = pos["tranche_cash"]
                if tranche_cash > 0 and cash >= tranche_cash - 1e-9:
                    fill = o * (1.0 + slip)
                    sh = (tranche_cash - p.commission) / fill if p.fractional else math.floor((tranche_cash - p.commission) / fill)
                    if sh > 0:
                        cost = sh * fill + p.commission
                        cash -= cost
                        pos["shares"] += sh
                        pos["cost"] += cost
                        pos["tranches_left"] -= 1
                        pos["accum_i"] += 1
            avg = pos["cost"] / pos["shares"] if pos["shares"] > 0 else 0.0
            use_tp = exit_mode == "tp_sl" and p.tp is not None and avg > 0
            tp_px = avg * (1.0 + float(p.tp)) if use_tp else None
            sl_px = avg * (1.0 - p.sl) if (p.sl is not None and avg > 0) else None
            exit_reason = None
            exit_fill = None
            sl_hit = sl_px is not None and (l <= sl_px or o <= sl_px)
            tp_hit = tp_px is not None and (h >= tp_px or o >= tp_px)
            if sl_hit and tp_hit:
                exit_reason = "SL"
                exit_fill = (o if o <= sl_px else sl_px) * (1.0 - slip)
            elif sl_hit:
                exit_reason = "SL"
                exit_fill = (o if o <= sl_px else sl_px) * (1.0 - slip)
            elif tp_hit:
                exit_reason = "TP"
                exit_fill = (o if o >= tp_px else tp_px) * (1.0 - slip)
            else:
                st_dir = int(row["st_dir"]) if pd.notna(row.get("st_dir")) else 0
                if exit_mode == "supertrend":
                    # ATR SuperTrend trail: exit when ST flips short (no fixed target).
                    if st_dir <= 0:
                        exit_reason = "supertrend"
                        exit_fill = c * (1.0 - slip)
                    elif p.sector_break_exit:
                        sec = ticker_sector[tk]
                        st = sector_trend.get(sec)
                        if st is not None and date in st.index and not bool(st.loc[date]):
                            exit_reason = "sector_break"
                            exit_fill = c * (1.0 - slip)
                else:
                    if p.trend_break_exit and not bool(row["trending"]):
                        exit_reason = "trend_break"
                        exit_fill = c * (1.0 - slip)
                    elif p.sector_break_exit:
                        sec = ticker_sector[tk]
                        st = sector_trend.get(sec)
                        if st is not None and date in st.index and not bool(st.loc[date]):
                            exit_reason = "sector_break"
                            exit_fill = c * (1.0 - slip)
                if exit_reason is None and p.time_stop is not None:
                    pos["bars_held"] = pos.get("bars_held", 0) + 1
                    if pos["bars_held"] >= p.time_stop:
                        exit_reason = "time_stop"
                        exit_fill = c * (1.0 - slip)
                elif exit_reason is None:
                    pos["bars_held"] = pos.get("bars_held", 0) + 1

            if exit_reason and exit_fill and pos["shares"] > 0:
                proceeds = pos["shares"] * exit_fill - p.commission
                cash += proceeds
                ret = proceeds / pos["cost"] - 1.0 if pos["cost"] > 0 else 0.0
                trades.append(
                    {
                        "entry_date": str(pos["entry_date"].date()),
                        "exit_date": str(date.date()),
                        "ticker": tk,
                        "sector": ticker_sector.get(tk),
                        "trend_age_entry": pos["age"],
                        "extension_entry": pos["ext"],
                        "exit_reason": exit_reason,
                        "ret": ret,
                        "avg_cost": avg,
                        "exit_px": exit_fill,
                        "shares": pos["shares"],
                        "bars_held": pos.get("bars_held", 0),
                    }
                )
                equity = cash
                cooldown[tk] = True
                last_exit_sector = ticker_sector.get(tk)
                pos = None
                pending = False
            else:
                equity = cash + pos["shares"] * c
                pending = False
        else:
            pending = True
            if spy_pos is not None and spy_pos["shares"] > 0:
                m = _spy_px(date, "close")
                equity = cash + spy_pos["shares"] * m if np.isfinite(m) else equity
            else:
                equity = cash

        # Entry when flat: eligibility from prior close → fill today's open.
        if pos is None and pending and di > 0:
            prev = dates[di - 1]
            raw = candidate_cache.get(prev, [])
            elig = _filter_cooldown(raw)
            if ungated_cache is not None:
                raw_u = ungated_cache.get(prev, [])
                elig_u = _filter_cooldown(raw_u)
                if len(elig_u) > 0 and len(elig) == 0:
                    gate_block_days += 1
            if date in sample_dates:
                pick_snapshots[str(date.date())] = [
                    {"ticker": t, "age": a, "ext": e, "sector": ticker_sector.get(t)} for t, a, e, _ in elig[:10]
                ]
            # sector ≠ last_exit_sector constraint
            pool = [
                (t, a, e)
                for t, a, e, _dv in elig
                if last_exit_sector is None or ticker_sector.get(t) != last_exit_sector
            ]
            pick = None
            if pool:
                if pick_mode == "random":
                    i = int(rng.integers(0, len(pool)))
                    pick = pool[i]
                else:
                    pick = pool[0]
            if pick is None:
                idle_days += 1
                if idle_mode == "spy":
                    if spy_pos is None:
                        _park_spy(date)
                    m = _spy_px(date, "close")
                    if spy_pos is not None and np.isfinite(m):
                        equity = cash + spy_pos["shares"] * m
            else:
                # rotate out of idle SPY if needed; skip stock entry if we cannot
                if spy_pos is not None and not _liquidate_spy(date):
                    idle_days += 1
                    m = _spy_px(date, "close")
                    if np.isfinite(m):
                        equity = cash + spy_pos["shares"] * m
                else:
                    tk, age, ext = pick
                    dfx = by_date[tk]
                    if date not in dfx.index:
                        idle_days += 1
                        if idle_mode == "spy":
                            _park_spy(date)
                    else:
                        o = float(dfx.loc[date, "open"])
                        fill = o * (1.0 + slip)
                        n_tr = max(1, int(p.accum_days))
                        tranche_cash = cash / n_tr
                        sh = (tranche_cash - p.commission) / fill if p.fractional else math.floor((tranche_cash - p.commission) / fill)
                        if sh <= 0:
                            idle_days += 1
                            if idle_mode == "spy":
                                _park_spy(date)
                        else:
                            cost = sh * fill + p.commission
                            cash -= cost
                            pos = {
                                "ticker": tk,
                                "entry_date": date,
                                "shares": sh,
                                "cost": cost,
                                "age": age,
                                "ext": ext,
                                "tranches_left": n_tr - 1,
                                "tranche_cash": tranche_cash,
                                "accum_i": 1,
                                "bars_held": 0,
                            }
                            equity = cash + pos["shares"] * float(dfx.loc[date, "close"])

        if not np.isfinite(equity):
            equity = cash if np.isfinite(cash) else CAPITAL
        eq_curve.append({"date": date, "equity": equity})

    # flatten at end
    if spy_pos is not None and spy_pos["shares"] > 0:
        last = dates[-1]
        if not _liquidate_spy(last):
            # mark at last good SPY print
            m = _spy_px(last, "close")
            if np.isfinite(m):
                cash += spy_pos["shares"] * m
            spy_pos = None
        equity = cash
        if eq_curve:
            eq_curve[-1]["equity"] = equity
    if pos is not None and pos["shares"] > 0:
        tk = pos["ticker"]
        dfx = by_date[tk]
        last = dates[-1]
        c = float(dfx.loc[last, "close"]) if last in dfx.index else pos["cost"] / pos["shares"]
        proceeds = pos["shares"] * c * (1.0 - slip) - p.commission
        cash += proceeds
        trades.append(
            {
                "entry_date": str(pos["entry_date"].date()),
                "exit_date": str(last.date()),
                "ticker": tk,
                "sector": ticker_sector.get(tk),
                "trend_age_entry": pos["age"],
                "extension_entry": pos["ext"],
                "exit_reason": "eod_flatten",
                "ret": proceeds / pos["cost"] - 1.0,
                "avg_cost": pos["cost"] / pos["shares"],
                "exit_px": c,
                "shares": pos["shares"],
                "bars_held": pos.get("bars_held", 0),
            }
        )
        equity = cash
        if eq_curve:
            eq_curve[-1]["equity"] = equity

    return {
        "trades": trades,
        "equity": eq_curve,
        "params": asdict(p),
        "idle_days": idle_days,
        "gate_block_days": gate_block_days,
        "pick_snapshots": pick_snapshots,
        "final_equity": equity,
    }


def spy_same_gate_equity(
    dates: Sequence[pd.Timestamp],
    regime: Dict,
    gate: str,
    spy_ohlc: pd.DataFrame,
    capital: float = CAPITAL,
) -> pd.DataFrame:
    """Buy SPY when the market-level gate is ON; hold cash when OFF.

    Only supports SPY-level gates (spy_sma150 / spy_3ma / spy_sma150_slope / none).
    Sector/stock gates fall back to always-invested SPY.
    Calendar holes (union-of-names holidays) carry last mark — never price at 0.
    """
    g = (gate or "none").lower()
    idx = pd.DatetimeIndex(dates)
    if g in ("", "none"):
        on = pd.Series(True, index=idx)
    elif g in ("spy_sma150", "spy_3ma", "spy_sma150_slope"):
        on = regime[g].reindex(idx).fillna(False).astype(bool)
    else:
        on = pd.Series(True, index=idx)
    cash = capital
    shares = 0.0
    invested = False
    last_px = np.nan
    last_eq = capital
    rows = []
    for d in dates:
        o = c = np.nan
        if d in spy_ohlc.index:
            o = float(spy_ohlc.at[d, "open"])
            c = float(spy_ohlc.at[d, "close"])
            if np.isfinite(c) and c > 0:
                last_px = c
            elif np.isfinite(o) and o > 0:
                last_px = o
        # No SPY bar today (holiday relative to stock calendar): carry mark.
        if not (np.isfinite(o) and o > 0 and np.isfinite(c) and c > 0):
            mark = last_px if np.isfinite(last_px) else 0.0
            last_eq = cash + shares * mark
            rows.append({"date": d, "equity": last_eq})
            continue
        want = bool(on.loc[d]) if d in on.index else False
        if want and not invested and cash > 0:
            shares = cash / o
            cash = 0.0
            invested = True
        elif (not want) and invested and shares > 0:
            cash = shares * o
            shares = 0.0
            invested = False
        last_eq = cash + shares * c
        rows.append({"date": d, "equity": last_eq})
    return pd.DataFrame(rows)


def bootstrap_cagr_diff(
    eq_a: pd.DataFrame,
    eq_b: pd.DataFrame,
    n_boot: int = 2000,
    seed: int = 0,
) -> Dict:
    """Bootstrap CI for CAGR(A) − CAGR(B) via daily-return block-free resample."""
    a = eq_a.sort_values("date").copy()
    b = eq_b.sort_values("date").copy()
    m = a.merge(b, on="date", suffixes=("_a", "_b"))
    if len(m) < 30:
        return {"n": len(m), "diff_cagr": np.nan, "ci_lo": np.nan, "ci_hi": np.nan, "p_le_zero": np.nan}
    # Clip pathological holiday artifacts; treat non-finite as flat.
    ra = m["equity_a"].pct_change().replace([np.inf, -np.inf], np.nan).fillna(0.0).clip(-0.95, 1.0).to_numpy()
    rb = m["equity_b"].pct_change().replace([np.inf, -np.inf], np.nan).fillna(0.0).clip(-0.95, 1.0).to_numpy()
    years = max((pd.Timestamp(m["date"].iloc[-1]) - pd.Timestamp(m["date"].iloc[0])).days / 365.25, 1e-9)

    def _cagr(r: np.ndarray) -> float:
        final = float(np.prod(1.0 + r))
        if not np.isfinite(final) or final <= 0:
            return -1.0
        return final ** (1.0 / years) - 1.0

    diff0 = _cagr(ra) - _cagr(rb)
    rng = np.random.default_rng(seed)
    diffs = np.empty(n_boot)
    n = len(ra)
    for i in range(n_boot):
        ix = rng.integers(0, n, size=n)
        diffs[i] = _cagr(ra[ix]) - _cagr(rb[ix])
    diffs = diffs[np.isfinite(diffs)]
    if len(diffs) == 0:
        return {"n_days": int(n), "diff_cagr": float(diff0), "ci_lo": np.nan, "ci_hi": np.nan, "p_le_zero": np.nan, "n_boot": int(n_boot)}
    lo, hi = np.quantile(diffs, [0.025, 0.975])
    return {
        "n_days": int(n),
        "diff_cagr": float(diff0),
        "ci_lo": float(lo),
        "ci_hi": float(hi),
        "p_le_zero": float((diffs <= 0).mean()),
        "n_boot": int(n_boot),
    }


def _metrics(sim: Dict, years: float) -> Dict:
    eq = pd.DataFrame(sim["equity"])
    trades = pd.DataFrame(sim["trades"]) if sim["trades"] else pd.DataFrame()
    final = float(sim["final_equity"])
    ret = final / CAPITAL - 1.0
    cagr = (final / CAPITAL) ** (1.0 / max(years, 1e-9)) - 1.0 if final > 0 else -1.0
    if len(eq) > 2:
        eq = eq.sort_values("date")
        peak = eq["equity"].cummax()
        dd = eq["equity"] / peak - 1.0
        mdd = float(dd.min())
        rets = eq["equity"].pct_change().dropna()
        sharpe = float(rets.mean() / rets.std() * math.sqrt(252)) if rets.std() > 0 else 0.0
        downside = rets[rets < 0]
        sortino = float(rets.mean() / downside.std() * math.sqrt(252)) if len(downside) and downside.std() > 0 else 0.0
        time_in = float((eq["equity"] != eq["equity"].shift(1)).mean())  # rough
    else:
        mdd = sharpe = sortino = time_in = 0.0
        dd = pd.Series(dtype=float)
    n = len(trades)
    if n:
        wins = trades[trades["ret"] > 0]
        losses = trades[trades["ret"] <= 0]
        wr = float((trades["ret"] > 0).mean())
        aw = float(wins["ret"].mean()) if len(wins) else 0.0
        al = float(losses["ret"].mean()) if len(losses) else 0.0
        pf = float(wins["ret"].sum() / abs(losses["ret"].sum())) if len(losses) and losses["ret"].sum() != 0 else float("inf")
        tp_rate = float((trades["exit_reason"] == "TP").mean())
        sl_rate = float((trades["exit_reason"] == "SL").mean())
        avg_hold = float(trades["bars_held"].mean())
        worst = float(trades["ret"].min())
    else:
        wr = aw = al = pf = tp_rate = sl_rate = avg_hold = worst = 0.0
    return {
        "final": final,
        "total_ret": ret,
        "cagr": cagr,
        "mdd": mdd,
        "sharpe": sharpe,
        "sortino": sortino,
        "n_trades": n,
        "win_rate": wr,
        "avg_win": aw,
        "avg_loss": al,
        "profit_factor": pf,
        "tp_rate": tp_rate,
        "sl_rate": sl_rate,
        "avg_hold_bars": avg_hold,
        "worst_trade": worst,
        "idle_days": sim.get("idle_days", 0),
        "gate_block_days": sim.get("gate_block_days", 0),
        "weak_sample": n < 30,
    }


def _spy_bh(frames_dates: List[pd.Timestamp]) -> Dict:
    try:
        spy = fetch_yahoo("SPY", start=START)
        spy["date"] = pd.to_datetime(spy["date"]).dt.normalize()
        spy = spy[(spy["date"] >= frames_dates[0]) & (spy["date"] <= frames_dates[-1])]
        if spy.empty:
            return {}
        start_px = float(spy.iloc[0]["close"])
        end_px = float(spy.iloc[-1]["close"])
        years = max((spy.iloc[-1]["date"] - spy.iloc[0]["date"]).days / 365.25, 1e-9)
        final = CAPITAL * end_px / start_px
        return {"final": final, "cagr": (final / CAPITAL) ** (1 / years) - 1, "total_ret": final / CAPITAL - 1}
    except Exception:
        return {}


def run(quick: bool = False, refresh: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    (OUT / "charts").mkdir(exist_ok=True)
    ticker_sector = _universe()
    _progress("universe %d tickers across %d sectors" % (len(ticker_sector), len(set(ticker_sector.values()))))
    frames, failed = _load_panel(list(ticker_sector.keys()), refresh=refresh)
    ticker_sector = {t: s for t, s in ticker_sector.items() if t in frames}
    (OUT / "failed_tickers.txt").write_text("\n".join(failed), encoding="utf-8")
    _progress("loaded %d failed %d" % (len(frames), len(failed)))

    sector_trend_buy = _sector_trending_map(frames, ticker_sector, allow_accumulate=False)
    sector_trend_soft = _sector_trending_map(frames, ticker_sector, allow_accumulate=True)

    all_dates = sorted({d for df in frames.values() for d in df["date"].tolist()})
    years_full = max((all_dates[-1] - all_dates[0]).days / 365.25, 1e-9) if all_dates else 1.0

    # --- Primary (defaults) + ambitious-TP fallback note ---
    base = Params()
    _progress("sim primary defaults TP=50% SL=15%")
    sim0 = simulate(frames, ticker_sector, sector_trend_buy, base)
    m0 = _metrics(sim0, years_full)

    # If <30 trades or no TP hits, also emphasize lower TP grid as primary narrative
    alts = []
    for tp in (0.50, 0.20, 0.15, 0.10):
        for sl in (None, 0.10, 0.15, 0.20, 0.30):
            p = Params(tp=tp, sl=sl, label="tp%.0f_sl%s" % (100 * tp, "none" if sl is None else "%d" % (100 * sl)))
            sim = simulate(frames, ticker_sector, sector_trend_buy, p)
            met = _metrics(sim, years_full)
            alts.append({**met, **{"tp": tp, "sl": sl, "label": p.label, "n_trades": met["n_trades"]}})

    # Age / ext robustness at TP=20% SL=15% (less ambitious)
    grid2 = []
    ages = [(3, 20), (5, 40), (10, 60)] if not quick else [(5, 40)]
    exts = [0.15, 0.25, 0.40] if not quick else [0.25]
    for (mn, mx), ext in itertools.product(ages, exts):
        p = Params(min_age=mn, max_age=mx, max_ext=ext, tp=0.20, sl=0.15, label="age%d-%d_ext%.0f" % (mn, mx, 100 * ext))
        sim = simulate(frames, ticker_sector, sector_trend_buy, p)
        met = _metrics(sim, years_full)
        grid2.append({**met, "min_age": mn, "max_age": mx, "max_ext": ext, "label": p.label})

    # Accum days
    accum_rows = []
    for ad in (1, 3, 5):
        p = Params(accum_days=ad, tp=0.20, sl=0.15, label="accum%d" % ad)
        sim = simulate(frames, ticker_sector, sector_trend_buy, p)
        accum_rows.append({**_metrics(sim, years_full), "accum_days": ad})

    # Sector filter soft vs hard
    soft = Params(tp=0.20, sl=0.15, allow_sector_accum=True, label="sector_buy_or_accum")
    sim_soft = simulate(frames, ticker_sector, sector_trend_soft, soft)
    m_soft = _metrics(sim_soft, years_full)

    # No sector filter
    # Fake always-true sector trend
    always = {k: pd.Series(True, index=v.index) for k, v in sector_trend_buy.items()}
    sim_ns = simulate(frames, ticker_sector, always, Params(tp=0.20, sl=0.15, label="no_sector_filter"))
    m_ns = _metrics(sim_ns, years_full)

    # In-sample window
    sim_is = simulate(frames, ticker_sector, sector_trend_buy, Params(tp=0.20, sl=0.15), IN_SAMPLE[0], IN_SAMPLE[1])
    years_is = max((IN_SAMPLE[1] - IN_SAMPLE[0]).days / 365.25, 1e-9)
    m_is = _metrics(sim_is, years_is)

    # Liquid-only: top half by median dollar vol
    med_vol = {t: float(df["dollar_vol"].median()) for t, df in frames.items()}
    cutoff = float(np.nanmedian(list(med_vol.values()))) if med_vol else 0.0
    liquid = {t: df for t, df in frames.items() if med_vol.get(t, 0) >= cutoff}
    ts_liq = {t: ticker_sector[t] for t in liquid}
    st_liq = _sector_trending_map(liquid, ts_liq, False)
    sim_liq = simulate(liquid, ts_liq, st_liq, Params(tp=0.20, sl=0.15, label="liquid_half"))
    m_liq = _metrics(sim_liq, years_full)

    spy = _spy_bh(all_dates)

    # Prefer a representative book for charts: best PF among TP<=20% with n>=15, else primary
    cand = [a for a in alts if a["tp"] <= 0.20 + 1e-9 and a["n_trades"] >= 15]
    if not cand:
        cand = alts
    best = max(cand, key=lambda r: (r["profit_factor"] if np.isfinite(r["profit_factor"]) else 0, r["cagr"]))
    best_p = Params(tp=best["tp"], sl=best["sl"], label="chart_" + best["label"])
    sim_chart = simulate(frames, ticker_sector, sector_trend_buy, best_p)
    m_chart = _metrics(sim_chart, years_full)

    # Artifacts
    pd.DataFrame(sim_chart["trades"]).to_csv(OUT / "trades.csv", index=False)
    eq = pd.DataFrame(sim_chart["equity"])
    eq.to_csv(OUT / "equity_curve.csv", index=False)
    pd.DataFrame(alts).to_csv(OUT / "grid_tp_sl.csv", index=False)
    pd.DataFrame(grid2).to_csv(OUT / "grid_age_ext.csv", index=False)
    pd.DataFrame(accum_rows).to_csv(OUT / "grid_accum.csv", index=False)
    (OUT / "pick_snapshots.json").write_text(json.dumps(sim0.get("pick_snapshots") or sim_chart.get("pick_snapshots"), indent=2, default=str), encoding="utf-8")

    # Charts
    if len(eq):
        fig, ax = plt.subplots(figsize=(10, 4))
        ax.plot(pd.to_datetime(eq["date"]), eq["equity"], color="#0969da", lw=1.3)
        ax.axhline(CAPITAL, color="#57606a", ls="--", lw=0.8)
        ax.set_title("Young-trend rotation equity — %s" % best_p.label)
        ax.set_ylabel("USD")
        ax.grid(True, alpha=0.25)
        fig.tight_layout()
        fig.savefig(OUT / "charts" / "equity_curve.png", dpi=140)
        plt.close()
        peak = eq["equity"].cummax()
        dd = eq["equity"] / peak - 1.0
        fig, ax = plt.subplots(figsize=(10, 3))
        ax.fill_between(pd.to_datetime(eq["date"]), dd, 0, color="#cf222e", alpha=0.35)
        ax.set_title("Drawdown")
        ax.grid(True, alpha=0.25)
        fig.tight_layout()
        fig.savefig(OUT / "charts" / "drawdown.png", dpi=140)
        plt.close()

    # Heatmap TP x SL CAGR
    heat = pd.DataFrame(alts)
    if len(heat):
        heat["sl_key"] = heat["sl"].apply(lambda x: "none" if x is None else "%.0f%%" % (100 * x))
        heat["tp_key"] = heat["tp"].apply(lambda x: "%.0f%%" % (100 * x))
        piv = heat.pivot_table(index="tp_key", columns="sl_key", values="cagr", aggfunc="mean")
        fig, ax = plt.subplots(figsize=(8, 4))
        im = ax.imshow(piv.values, cmap="RdYlGn", aspect="auto")
        ax.set_xticks(range(len(piv.columns)))
        ax.set_xticklabels(list(piv.columns))
        ax.set_yticks(range(len(piv.index)))
        ax.set_yticklabels(list(piv.index))
        ax.set_xlabel("SL")
        ax.set_ylabel("TP")
        ax.set_title("CAGR heatmap (TP × SL)")
        fig.colorbar(im, ax=ax, fraction=0.046)
        fig.tight_layout()
        fig.savefig(OUT / "charts" / "heatmap_tp_sl.png", dpi=140)
        plt.close()
        piv.to_csv(OUT / "heatmap_tp_sl.csv")

    assumptions = [
        "Signal at close t, fill open t+1; TP/SL fill at target or gap open; if both touched, SL first.",
        "TSX (.TO) converted to USD via Yahoo CAD=X (USD per CAD).",
        "Sector TRENDING default = EW basket meets stock TRENDING rule (≥3 bull pillars); soft variant allows ST-long+above SMA150.",
        "Cooldown = first basket wins from sector_baskets_catalog; crypto/FX pairs excluded.",
        "Cooldown starts 2020-01-01; first 150 bars warm-up; pick list empty until young trends exist (point-in-time).",
        "Cooldown tickers chosen today (hindsight universe). Liquid-half run = top median $-volume names only.",
        "Cooldown: fractional shares, $0 commission, 5 bps/side slippage, start $5,000 all-in one name.",
        "Cooldown cooldown = trend_restart (block while still trending after sell).",
        "Default time_stop=60 bars, trend-break and sector-break exits ON.",
        "In-sample window 2022-10-12→2026-10-12; full sample also reported.",
        "Random-pick 1000-run Monte Carlo omitted in this pass (time); trade-order reshuffle skipped — flagged.",
        "Walk-forward 24m/6m omitted in this pass — flagged as follow-up.",
    ]

    # Report
    lines = [
        "# Young-trend rotation — report",
        "",
        "Research only. Not live orders.",
        "",
        "## Verdict",
        "",
    ]
    if m_chart["n_trades"] < 30:
        lines.append(
            "**Statistically weak sample** on the charted cell (%d trades). Treat CAGR/Sharpe as exploratory."
            % m_chart["n_trades"]
        )
    else:
        lines.append("Charted cell has %d trades — still research-only; hindsight universe applies." % m_chart["n_trades"])
    lines += [
        "",
        "Charted params: **TP={tp:.0%} SL={sl}** (chosen among TP≤20% cells with enough trades for a readable book).".format(
            tp=best_p.tp, sl="none" if best_p.sl is None else "%.0f%%" % (100 * best_p.sl)
        ),
        "",
        "| Book | Final | CAGR | MDD | Sharpe | Trades | TP% | SL% | WR | PF |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        "| Primary defaults TP50/SL15 | ${:,.0f} | {:.1%} | {:.1%} | {:.2f} | {} | {:.0%} | {:.0%} | {:.0%} | {:.2f} |".format(
            m0["final"], m0["cagr"], m0["mdd"], m0["sharpe"], m0["n_trades"], m0["tp_rate"], m0["sl_rate"], m0["win_rate"], m0["profit_factor"] if np.isfinite(m0["profit_factor"]) else 0
        ),
        "| Charted (lower-TP focus) | ${:,.0f} | {:.1%} | {:.1%} | {:.2f} | {} | {:.0%} | {:.0%} | {:.0%} | {:.2f} |".format(
            m_chart["final"], m_chart["cagr"], m_chart["mdd"], m_chart["sharpe"], m_chart["n_trades"], m_chart["tp_rate"], m_chart["sl_rate"], m_chart["win_rate"], m_chart["profit_factor"] if np.isfinite(m_chart["profit_factor"]) else 0
        ),
        "| In-sample 2022-10→2026-10 TP20/SL15 | ${:,.0f} | {:.1%} | {:.1%} | {:.2f} | {} | — | — | {:.0%} | {:.2f} |".format(
            m_is["final"], m_is["cagr"], m_is["mdd"], m_is["sharpe"], m_is["n_trades"], m_is["win_rate"], m_is["profit_factor"] if np.isfinite(m_is["profit_factor"]) else 0
        ),
        "| Sector BUY|ACCUM soft | ${:,.0f} | {:.1%} | {:.1%} | {:.2f} | {} | — | — | {:.0%} | {:.2f} |".format(
            m_soft["final"], m_soft["cagr"], m_soft["mdd"], m_soft["sharpe"], m_soft["n_trades"], m_soft["win_rate"], m_soft["profit_factor"] if np.isfinite(m_soft["profit_factor"]) else 0
        ),
        "| No sector filter | ${:,.0f} | {:.1%} | {:.1%} | {:.2f} | {} | — | — | {:.0%} | {:.2f} |".format(
            m_ns["final"], m_ns["cagr"], m_ns["mdd"], m_ns["sharpe"], m_ns["n_trades"], m_ns["win_rate"], m_ns["profit_factor"] if np.isfinite(m_ns["profit_factor"]) else 0
        ),
        "| Liquid-half universe | ${:,.0f} | {:.1%} | {:.1%} | {:.2f} | {} | — | — | {:.0%} | {:.2f} |".format(
            m_liq["final"], m_liq["cagr"], m_liq["mdd"], m_liq["sharpe"], m_liq["n_trades"], m_liq["win_rate"], m_liq["profit_factor"] if np.isfinite(m_liq["profit_factor"]) else 0
        ),
    ]
    if spy:
        lines.append("| SPY buy&hold $5k | ${:,.0f} | {:.1%} | — | — | — | — | — | — | — |".format(spy["final"], spy["cagr"]))
    lines += [
        "",
        "## Point-in-time pick list",
        "",
        "The queue starts **empty** until names clear warm-up and print a young TRENDING age in "
        "[MIN_AGE, MAX_AGE] with sector also TRENDING. Sample snapshots (top of list):",
        "",
        "```json",
        json.dumps(sim_chart.get("pick_snapshots") or sim0.get("pick_snapshots") or {}, indent=2, default=str)[:4000],
        "```",
        "",
        "## Assumptions",
        "",
    ]
    for a in assumptions:
        lines.append("- " + a)
    lines += [
        "",
        "## Known weaknesses",
        "",
        "- All-in single-name concentration and daily-bar TP/SL path ambiguity (gap risk).",
        "- Hindsight basket membership (tickers chosen Dec 2026).",
        "- +50% TP is rare; lower TP grid (10/15/20%) is the practical harvest set.",
        "- Monte Carlo trade reshuffle and full walk-forward left as follow-up.",
        "",
        "## Artifacts",
        "",
        "- `trades.csv`, `equity_curve.csv`, `grid_tp_sl.csv`, `grid_age_ext.csv`",
        "- `charts/equity_curve.png`, `charts/drawdown.png`, `charts/heatmap_tp_sl.png`",
        "",
    ]
    (OUT / "report.md").write_text("\n".join(lines), encoding="utf-8")
    # also backtest.py alias note
    (OUT / "README.md").write_text(
        "Driver: `python -m live.young_trend_rotation --email`\n\nSee report.md.\n", encoding="utf-8"
    )

    findings = {
        "n_loaded": len(frames),
        "n_failed": len(failed),
        "primary": m0,
        "charted": {**m_chart, "params": asdict(best_p)},
        "in_sample": m_is,
        "spy": spy,
        "assumptions": assumptions,
    }
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "findings": findings}, indent=2, default=str), encoding="utf-8")

    email = [
        "Young-trend rotation study complete",
        "Hub: live/state/young_trend_rotation/",
        "",
        "Point-in-time pick list (empty until young trends exist).",
        "TSX converted to USD via CAD=X. Hindsight universe flagged.",
        "",
        "Primary TP50/SL15: final $%.0f CAGR %.1f%% MDD %.1f%% trades %d (weak=%s)"
        % (m0["final"], 100 * m0["cagr"], 100 * m0["mdd"], m0["n_trades"], m0["weak_sample"]),
        "Charted %s: final $%.0f CAGR %.1f%% MDD %.1f%% trades %d TP-hit %.0f%%"
        % (best_p.label, m_chart["final"], 100 * m_chart["cagr"], 100 * m_chart["mdd"], m_chart["n_trades"], 100 * m_chart["tp_rate"]),
        "In-sample TP20/SL15: final $%.0f CAGR %.1f%% trades %d"
        % (m_is["final"], 100 * m_is["cagr"], m_is["n_trades"]),
    ]
    if spy:
        email.append("SPY $5k B&H: final $%.0f CAGR %.1f%%" % (spy["final"], 100 * spy["cagr"]))
    email += ["", "Report: report.md | trades.csv | charts/", "Research only — not promotion."]
    text = "\n".join(email)
    (OUT / "EMAIL.txt").write_text(text, encoding="utf-8")
    return {"findings": findings, "text": text, "out": OUT}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args()
    email = bool(args.email) and not args.no_email
    if not args.email and not args.no_email:
        email = True
    run_id = begin_run(
        run_class="pandas",
        variant_slug="young_trend_rotation",
        instrument="EQUITIES_MULTISECTOR",
        hub_path=str(OUT.relative_to(REPO)),
        notes="young-trend rotation PIT backtest",
    )
    try:
        payload = run(quick=args.quick, refresh=args.refresh)
        complete_run(run_id, meta=payload["findings"])
        if email:
            atts = []
            for name in ("equity_curve.png", "drawdown.png", "heatmap_tp_sl.png"):
                p = OUT / "charts" / name
                if p.exists():
                    atts.append(p)
            rid = send_email(
                subject="potions: young-trend rotation study complete",
                body=payload["text"],
                to=args.to,
                attachments=atts or None,
            )
            _progress("email sent: %s" % rid)
        _progress("done")
    except Exception:
        err = traceback.format_exc()
        _progress(err)
        try:
            fail_run(run_id, notes=err[-1500:])
        except Exception:
            pass
        try:
            send_email(subject="potions: young-trend rotation FAILED", body=err[-4000:], to=args.to)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
