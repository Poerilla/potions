"""Monday OR M3_S3_R2 opt — causal filter variety screen (NAS100 / MNQ / NQ).

Campaign-tape screening only: keep banked fill nets; sit-out or keep by
features known at ``entry_ts``. Diagnostic ranking — no demo/config changes.

Filter menu (single filters, pre-registered; no stacking in v1):
  baseline, skip_every_other_{odd,even},
  weekly_st_{align,oppose}, monthly_orb_{align,oppose}, yearly_orb_{align,oppose},
  rsi_{le30,30_45,45_55,55_70,gt70,with_side,against_side},
  post_sma50_retest, small_daily_{bull,bear}_pullback,
  fib70_cont, ext30_counter

Primary metric: closed-path N/S. Holdout = final 30% chronology.
Leads (full+holdout beat baseline) get matched/shift nulls + BH q.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .build_ym_1m_atr_supertrend_sample import compute_supertrend
from .fx_data import load_fx_1m_by_ny_date
from .intraday_condition_profile import rsi
from .mnq_v2b_plain_or_width_filter import _bh, null_tests
from .nasdaq_monday_monthly_native_or_width import (
    Book,
    _campaigns_from_state,
    _daily_path,
    _futures_1m_path,
    _monday_banked,
    _score,
)
from .notify_email import send_email
from .run_ledger import log_run
from .v2b_strategy_cross_market_replay import load_1m_by_ny_date_any


REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live/state/nasdaq_monday_or_filter_variety"
DSR_LEDGER = REPO / "data/validation/dsr_trial_ledger.csv"
CACHE = REPO / "live/state/_cache/bars"
NY = "America/New_York"
OR_SESSIONS = 3
ST_ATR = 14
ST_MULT = 3.0
HOLDOUT_FRAC = 0.30
FAMILY = "FILTER_EXPLORATION"


@dataclass(frozen=True)
class FilterSpec:
    key: str
    label: str
    mask_fn: Callable[[pd.DataFrame], pd.Series]


def _books() -> Tuple[Book, ...]:
    mnq, nq = _monday_banked()
    nas = Book(
        "nas100_monday_or",
        "NAS100 Monday OR M3_S3_R2 opt",
        "monday",
        "NAS100",
        REPO
        / "live/state/nasdaq_monday_monthly_native_or_width/states/nas100_monday_or_m3_s3_r2_skipjuloct_skiptue",
        1.0,
        0.1,
        "replay",
    )
    return (mnq, nq, nas)


def _trial_id(book: Book, filt: str) -> str:
    return "TRL-%s-MONOR-FILT-%s-20261217" % (
        book.key.upper().replace("_", "-"),
        filt.upper().replace("_", "-")[:40],
    )


def _append_dsr(book: Book, filt: str, hypothesis: str) -> str:
    tid = _trial_id(book, filt)
    existing = set()
    if DSR_LEDGER.exists():
        with DSR_LEDGER.open(encoding="utf-8", newline="") as handle:
            existing = {row.get("trial_id", "") for row in csv.DictReader(handle)}
    if tid not in existing:
        write_header = not DSR_LEDGER.exists() or DSR_LEDGER.stat().st_size == 0
        with DSR_LEDGER.open("a", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=["trial_id", "ts", "family", "instrument", "hypothesis", "status"],
            )
            if write_header:
                writer.writeheader()
            writer.writerow(
                {
                    "trial_id": tid,
                    "ts": datetime.now().astimezone().isoformat(),
                    "family": FAMILY,
                    "instrument": book.instrument,
                    "hypothesis": hypothesis,
                    "status": "peek_pending",
                }
            )
    return tid


def _mark_dsr(tid: str, status: str) -> None:
    if not DSR_LEDGER.exists():
        return
    rows = list(csv.DictReader(DSR_LEDGER.open(encoding="utf-8", newline="")))
    if not rows:
        return
    for row in rows:
        if row.get("trial_id") == tid:
            row["status"] = status
    with DSR_LEDGER.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def _load_campaigns(book: Book) -> pd.DataFrame:
    camps = _campaigns_from_state(book)
    if camps.empty:
        return camps
    if "side" not in camps.columns or camps["side"].isna().all():
        fills = pd.read_csv(book.state_root / "fills.csv")
        fills = fills[fills["reason"].astype(str) == "entry"][["trade_id", "side", "price"]].copy()
        fills["side"] = fills["side"].map(lambda s: "long" if str(s).lower() == "buy" else "short")
        fills = fills.rename(columns={"price": "entry_price"})
        camps = camps.drop(columns=[c for c in ("side", "entry_price") if c in camps.columns], errors="ignore")
        camps = camps.merge(fills, on="trade_id", how="left")
    else:
        camps["side"] = camps["side"].map(
            lambda s: "long" if str(s).lower() in {"buy", "long"} else "short"
        )
        if "entry_price" not in camps.columns:
            fills = pd.read_csv(book.state_root / "fills.csv")
            fills = fills[fills["reason"].astype(str) == "entry"][["trade_id", "price"]].rename(
                columns={"price": "entry_price"}
            )
            camps = camps.merge(fills, on="trade_id", how="left")
    camps["entry_ts"] = pd.to_datetime(camps["entry_ts"], utc=True).dt.tz_convert(NY)
    camps = camps.dropna(subset=["net_usd", "side"]).sort_values("entry_ts").reset_index(drop=True)
    camps["chrono_idx"] = np.arange(len(camps))
    camps["week_start"] = (
        camps["entry_ts"].dt.normalize() - pd.to_timedelta(camps["entry_ts"].dt.dayofweek, unit="D")
    ).dt.tz_localize(None)
    camps["session_date"] = camps["week_start"].dt.date.astype(str)
    return camps


def _load_daily(instrument: str) -> pd.DataFrame:
    path = _daily_path(instrument)
    df = pd.read_csv(path)
    df["date"] = pd.to_datetime(df["date"]).dt.date
    for col in ("open", "high", "low", "close"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    if "volume" not in df.columns:
        df["volume"] = 0.0
    else:
        df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
    return df.dropna(subset=["date", "close"]).sort_values("date").drop_duplicates("date").reset_index(drop=True)


def _ensure_hourly(instrument: str) -> pd.DataFrame:
    """NY-tz left-labeled 1h OHLCV; cache parquet."""
    CACHE.mkdir(parents=True, exist_ok=True)
    cache = CACHE / ("%s_1h_filter_variety.parquet" % instrument.lower())
    if cache.exists():
        df = pd.read_parquet(cache)
        df["ts"] = pd.to_datetime(df["ts"], utc=True).dt.tz_convert(NY)
        if len(df) >= 500:
            return df
    cfd_1h = {
        "NAS100": REPO / "fx/nas100_1h.csv",
        "US30": REPO / "fx/us30_1h.csv",
        "SPX500": REPO / "fx/spx500_1h.csv",
    }
    cfd_1m = {
        "NAS100": REPO / "fx/nas100_1m.csv",
        "US30": REPO / "fx/us30_1m.csv",
        "SPX500": REPO / "fx/spx500_1m.csv",
    }
    if instrument in cfd_1h and cfd_1h[instrument].exists():
        native = cfd_1h[instrument]
        raw = pd.read_csv(native)
        ts = pd.to_datetime(raw["ts_event"] if "ts_event" in raw.columns else raw["date"], utc=True)
        if ts.dt.tz is None:
            ts = ts.dt.tz_localize("UTC")
        df = pd.DataFrame(
            {
                "ts": ts.dt.tz_convert(NY),
                "open": pd.to_numeric(raw["open"], errors="coerce"),
                "high": pd.to_numeric(raw["high"], errors="coerce"),
                "low": pd.to_numeric(raw["low"], errors="coerce"),
                "close": pd.to_numeric(raw["close"], errors="coerce"),
                "volume": pd.to_numeric(raw.get("volume", 0), errors="coerce").fillna(0.0),
            }
        ).dropna(subset=["ts", "close"])
    else:
        print("  resampling %s 1m → 1h ..." % instrument, flush=True)
        if instrument in cfd_1m:
            gby = load_fx_1m_by_ny_date(cfd_1m[instrument], instrument)
        else:
            gby = load_1m_by_ny_date_any(_futures_1m_path(instrument.lower()), instrument.lower())
        frames = []
        for day, part in sorted(gby.items()):
            p = part.copy()
            if not isinstance(p.index, pd.DatetimeIndex):
                if "ts_event" in p.columns:
                    p.index = pd.to_datetime(p["ts_event"], utc=True)
                elif "ts" in p.columns:
                    p.index = pd.to_datetime(p["ts"], utc=True)
            if p.index.tz is None:
                p.index = p.index.tz_localize("UTC")
            p.index = p.index.tz_convert(NY)
            frames.append(p[["open", "high", "low", "close"] + (["volume"] if "volume" in p.columns else [])])
        m1 = pd.concat(frames).sort_index()
        if "volume" not in m1.columns:
            m1["volume"] = 0.0
        ohlc = (
            m1.resample("1h", label="left", closed="left")
            .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
            .dropna(subset=["open", "high", "low", "close"])
        )
        df = ohlc.reset_index().rename(columns={"index": "ts"})
        if "ts" not in df.columns:
            df = ohlc.reset_index()
            df = df.rename(columns={df.columns[0]: "ts"})
    df = df.sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    df.to_parquet(cache, index=False)
    return df


def _build_or_table(daily: pd.DataFrame, *, period: str) -> pd.DataFrame:
    """period in {month, year}. OR = first OR_SESSIONS daily bars; available after day-N close."""
    rows = []
    if period == "month":
        keys = daily["date"].map(lambda d: (d.year, d.month))
    else:
        keys = daily["date"].map(lambda d: d.year)
    for key, group in daily.groupby(keys):
        part = group.head(OR_SESSIONS)
        if len(part) < OR_SESSIONS:
            continue
        hi = float(part["high"].max())
        lo = float(part["low"].min())
        if hi <= lo:
            continue
        last = part.iloc[-1]["date"]
        open0 = float(part.iloc[0]["open"])
        mid = 0.5 * (hi + lo)
        # Break bias from OR open: close of day-3 vs mid (proxy for OR break side).
        close_n = float(part.iloc[-1]["close"])
        break_side = "long" if close_n >= mid else "short"
        rows.append(
            {
                "or_key": key if period == "year" else "%04d-%02d" % key,
                "or_high": hi,
                "or_low": lo,
                "or_mid": mid,
                "or_open": open0,
                "or_break_side": break_side,
                "available_at": pd.Timestamp(datetime.combine(last, time(16, 0)), tz=NY),
            }
        )
    return pd.DataFrame(rows)


def _build_weekly_st(daily: pd.DataFrame) -> pd.DataFrame:
    d = daily.copy()
    d["ts"] = pd.to_datetime(d["date"]).dt.tz_localize(NY)
    d = d.set_index("ts").sort_index()
    weekly = (
        d.resample("W-FRI", label="right", closed="right")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .dropna(subset=["close"])
    )
    if weekly.empty:
        return pd.DataFrame(columns=["available_at", "st_trend", "st_side", "w_high", "w_low", "w_mid", "w_range"])
    st = compute_supertrend(weekly.reset_index(drop=True), atr_len=ST_ATR, multiplier=ST_MULT)
    out = weekly.reset_index().rename(columns={"ts": "week_end"})
    out["st_trend"] = st["supertrend_trend"].to_numpy()
    out["st_side"] = np.where(out["st_trend"] == 1, "long", "short")
    out["w_high"] = out["high"]
    out["w_low"] = out["low"]
    out["w_mid"] = 0.5 * (out["w_high"] + out["w_low"])
    out["w_range"] = out["w_high"] - out["w_low"]
    # Completed Friday week is known at Friday 16:00 NY (or next session open); use week_end 16:00.
    out["available_at"] = out["week_end"].apply(
        lambda ts: pd.Timestamp(ts).tz_convert(NY).normalize() + pd.Timedelta(hours=16)
    )
    return out[["available_at", "st_trend", "st_side", "w_high", "w_low", "w_mid", "w_range"]].dropna()


def _build_daily_features(daily: pd.DataFrame) -> pd.DataFrame:
    d = daily.copy()
    d["width"] = d["high"] - d["low"]
    d["width_rank_60"] = (
        d["width"]
        .rolling(60, min_periods=20)
        .apply(lambda values: pd.Series(values).rank(pct=True).iloc[-1], raw=False)
    )
    d["width_bucket"] = pd.cut(
        d["width_rank_60"],
        bins=[-0.01, 0.33, 0.66, 1.01],
        labels=["narrow", "normal", "wide"],
    ).astype(str)
    d.loc[d["width_rank_60"].isna(), "width_bucket"] = "warmup"
    d["sma50"] = d["close"].rolling(50, min_periods=50).mean()
    d["sma150"] = d["close"].rolling(150, min_periods=150).mean()
    # Causal: features of day D available at D close → usable from next session.
    prev = d.shift(1)
    bull_retest = (
        (prev["close"] >= prev["sma50"])
        & (prev["low"] <= prev["sma50"])
        & (prev["close"] >= prev["sma50"])
        & prev["sma50"].notna()
    )
    bear_retest = (
        (prev["close"] <= prev["sma50"])
        & (prev["high"] >= prev["sma50"])
        & (prev["close"] <= prev["sma50"])
        & prev["sma50"].notna()
    )
    d["sma50_retest_side"] = np.where(
        bull_retest,
        "long",
        np.where(bear_retest, "short", "none"),
    )
    d["prev_width_bucket"] = prev["width_bucket"]
    d["prev_bullish"] = prev["close"] > prev["open"]
    d["prev_bearish"] = prev["close"] < prev["open"]
    d["prev_close"] = prev["close"]
    d["prev_sma50"] = prev["sma50"]
    d["available_at"] = pd.to_datetime(d["date"]).dt.tz_localize(NY) + pd.Timedelta(hours=16)
    # Shift so row for calendar day D carries prior-day features available at D-1 close
    # (merge_asof on entry_ts uses available_at <= entry).
    feat = d[
        [
            "available_at",
            "sma50_retest_side",
            "prev_width_bucket",
            "prev_bullish",
            "prev_bearish",
            "prev_close",
            "prev_sma50",
        ]
    ].copy()
    # Actually: after shift(1) above, row date D already holds prior-day stats; available at D-1 16:00
    # is one day before D's date. Fix available_at to prior calendar day close.
    feat["available_at"] = pd.to_datetime(d["date"]).dt.tz_localize(NY) - pd.Timedelta(hours=8)
    # Use (date - 1 day) 16:00 NY as available_at for the prior-day feature row attached to date D.
    feat["available_at"] = [
        pd.Timestamp(datetime.combine(dd - timedelta(days=1), time(16, 0)), tz=NY) for dd in d["date"]
    ]
    return feat.dropna(subset=["available_at"]).reset_index(drop=True)


def _build_hourly_rsi(hourly: pd.DataFrame) -> pd.DataFrame:
    h = hourly.copy().sort_values("ts")
    h["rsi14"] = rsi(h["close"], 14)
    h["rsi_bucket"] = pd.cut(
        h["rsi14"],
        bins=[-0.1, 30, 45, 55, 70, 100.1],
        labels=["rsi_le30", "rsi_30_45", "rsi_45_55", "rsi_55_70", "rsi_gt70"],
    ).astype(str)
    # Left-labeled hour completes at ts+1h.
    feat = h[["ts", "rsi14", "rsi_bucket", "high", "low", "close"]].copy()
    feat["available_at"] = feat["ts"] + pd.Timedelta(hours=1)
    return feat.dropna(subset=["rsi14"]).reset_index(drop=True)


def _week_to_date_hl(hourly: pd.DataFrame) -> pd.DataFrame:
    """Causal week-to-date high/low at each completed hour (available_at = bar end)."""
    h = hourly.copy().sort_values("ts")
    h["week_start"] = (h["ts"].dt.normalize() - pd.to_timedelta(h["ts"].dt.dayofweek, unit="D")).dt.tz_localize(
        None
    )
    h["wtd_high"] = h.groupby("week_start")["high"].cummax()
    h["wtd_low"] = h.groupby("week_start")["low"].cummin()
    out = h[["ts", "week_start", "wtd_high", "wtd_low", "close"]].copy()
    out["available_at"] = out["ts"] + pd.Timedelta(hours=1)
    return out


def _asof(left: pd.DataFrame, right: pd.DataFrame, cols: Sequence[str], on_right: str = "available_at") -> pd.DataFrame:
    l = left.sort_values("entry_ts").copy()
    r = right.sort_values(on_right).copy()
    merged = pd.merge_asof(l, r, left_on="entry_ts", right_on=on_right, direction="backward")
    out = left.copy()
    for col in cols:
        if col in merged.columns:
            out[col] = merged[col].to_numpy()
    return out


def annotate_book(book: Book, camps: pd.DataFrame) -> pd.DataFrame:
    print("[%s] loading daily/hourly features..." % book.instrument, flush=True)
    daily = _load_daily(book.instrument)
    hourly = _ensure_hourly(book.instrument)
    weekly_st = _build_weekly_st(daily)
    monthly_or = _build_or_table(daily, period="month")
    yearly_or = _build_or_table(daily, period="year")
    daily_feat = _build_daily_features(daily)
    rsi_feat = _build_hourly_rsi(hourly)
    wtd = _week_to_date_hl(hourly)

    df = camps.copy()
    df = _asof(df, weekly_st, ["st_side", "w_high", "w_low", "w_mid", "w_range"])
    # Monthly OR: map by entry month key via asof on available_at
    mor = monthly_or.rename(
        columns={
            "or_high": "m_or_high",
            "or_low": "m_or_low",
            "or_mid": "m_or_mid",
            "or_break_side": "m_or_break_side",
        }
    )
    df = _asof(df, mor, ["m_or_high", "m_or_low", "m_or_mid", "m_or_break_side"])
    yor = yearly_or.rename(
        columns={
            "or_high": "y_or_high",
            "or_low": "y_or_low",
            "or_mid": "y_or_mid",
            "or_break_side": "y_or_break_side",
        }
    )
    df = _asof(df, yor, ["y_or_high", "y_or_low", "y_or_mid", "y_or_break_side"])
    df = _asof(
        df,
        daily_feat,
        ["sma50_retest_side", "prev_width_bucket", "prev_bullish", "prev_bearish", "prev_close", "prev_sma50"],
    )
    df = _asof(df, rsi_feat, ["rsi14", "rsi_bucket"])
    df = _asof(df, wtd, ["wtd_high", "wtd_low"])

    # Prior-week levels come from last completed weekly ST row (already asof'd).
    df["fib70_long"] = df["w_low"] + 0.70 * df["w_range"]
    df["fib70_short"] = df["w_high"] - 0.70 * df["w_range"]
    df["ext30_up"] = df["w_mid"] + 0.30 * df["w_range"]
    df["ext30_dn"] = df["w_mid"] - 0.30 * df["w_range"]

    # Alignment helpers
    df["weekly_st_align"] = df["side"] == df["st_side"]
    df["weekly_st_oppose"] = df["st_side"].notna() & (df["side"] != df["st_side"])
    df["monthly_orb_align"] = df["side"] == df["m_or_break_side"]
    df["monthly_orb_oppose"] = df["m_or_break_side"].notna() & (df["side"] != df["m_or_break_side"])
    df["yearly_orb_align"] = df["side"] == df["y_or_break_side"]
    df["yearly_orb_oppose"] = df["y_or_break_side"].notna() & (df["side"] != df["y_or_break_side"])

    df["rsi_with_side"] = ((df["side"] == "long") & (df["rsi14"] >= 55)) | (
        (df["side"] == "short") & (df["rsi14"] <= 45)
    )
    df["rsi_against_side"] = ((df["side"] == "long") & (df["rsi14"] <= 45)) | (
        (df["side"] == "short") & (df["rsi14"] >= 55)
    )

    df["post_sma50_retest"] = df["sma50_retest_side"] == df["side"]
    df["small_daily_bull_pullback"] = (
        (df["side"] == "long")
        & (df["prev_width_bucket"] == "narrow")
        & (df["prev_bullish"].fillna(False))
    )
    df["small_daily_bear_pullback"] = (
        (df["side"] == "short")
        & (df["prev_width_bucket"] == "narrow")
        & (df["prev_bearish"].fillna(False))
    )

    # Fib70 continuation: long swept up to fib70 (wtd_high >= fib70); short swept down.
    df["fib70_cont"] = (
        ((df["side"] == "long") & (df["wtd_high"] >= df["fib70_long"]))
        | ((df["side"] == "short") & (df["wtd_low"] <= df["fib70_short"]))
    )
    # Counter to weekly ST: require 30% extension beyond mid; aligned always allowed.
    counter = df["weekly_st_oppose"].fillna(False)
    extended = (
        ((df["side"] == "long") & (df["wtd_high"] >= df["ext30_up"]))
        | ((df["side"] == "short") & (df["wtd_low"] <= df["ext30_dn"]))
    )
    df["ext30_counter"] = (~counter) | extended.fillna(False)

    df["skip_every_other_odd"] = (df["chrono_idx"] % 2) == 0
    df["skip_every_other_even"] = (df["chrono_idx"] % 2) == 1
    return df


def filter_menu() -> List[FilterSpec]:
    def col(name: str) -> Callable[[pd.DataFrame], pd.Series]:
        return lambda frame: frame[name].fillna(False).astype(bool)

    def rsi_bucket(label: str) -> Callable[[pd.DataFrame], pd.Series]:
        return lambda frame: frame["rsi_bucket"].eq(label).fillna(False)

    return [
        FilterSpec("baseline", "baseline (all trades)", lambda frame: pd.Series(True, index=frame.index)),
        FilterSpec("skip_every_other_odd", "keep odd chrono index", col("skip_every_other_odd")),
        FilterSpec("skip_every_other_even", "keep even chrono index", col("skip_every_other_even")),
        FilterSpec("weekly_st_align", "weekly SuperTrend align", col("weekly_st_align")),
        FilterSpec("weekly_st_oppose", "weekly SuperTrend oppose", col("weekly_st_oppose")),
        FilterSpec("monthly_orb_align", "monthly OR break align", col("monthly_orb_align")),
        FilterSpec("monthly_orb_oppose", "monthly OR break oppose", col("monthly_orb_oppose")),
        FilterSpec("yearly_orb_align", "yearly OR break align", col("yearly_orb_align")),
        FilterSpec("yearly_orb_oppose", "yearly OR break oppose", col("yearly_orb_oppose")),
        FilterSpec("rsi_le30", "hourly RSI ≤30", rsi_bucket("rsi_le30")),
        FilterSpec("rsi_30_45", "hourly RSI 30–45", rsi_bucket("rsi_30_45")),
        FilterSpec("rsi_45_55", "hourly RSI 45–55", rsi_bucket("rsi_45_55")),
        FilterSpec("rsi_55_70", "hourly RSI 55–70", rsi_bucket("rsi_55_70")),
        FilterSpec("rsi_gt70", "hourly RSI >70", rsi_bucket("rsi_gt70")),
        FilterSpec("rsi_with_side", "hourly RSI with side", col("rsi_with_side")),
        FilterSpec("rsi_against_side", "hourly RSI against side", col("rsi_against_side")),
        FilterSpec("post_sma50_retest", "prior-day SMA50 retest with side", col("post_sma50_retest")),
        FilterSpec("small_daily_bull_pullback", "narrow prior bull day → long", col("small_daily_bull_pullback")),
        FilterSpec("small_daily_bear_pullback", "narrow prior bear day → short", col("small_daily_bear_pullback")),
        FilterSpec("fib70_cont", "prior-week fib0.70 continuation sweep", col("fib70_cont")),
        FilterSpec("ext30_counter", "counter-ST needs 30% week-range extension", col("ext30_counter")),
    ]


def _sessionize(frame: pd.DataFrame, mask: np.ndarray) -> pd.DataFrame:
    part = frame.loc[mask].copy()
    if part.empty:
        return pd.DataFrame(columns=["session_date", "net_usd", "trades"])
    return (
        part.groupby("session_date", as_index=False)
        .agg(net_usd=("net_usd", "sum"), trades=("trade_id", "nunique"))
        .sort_values("session_date")
        .reset_index(drop=True)
    )


def _decision(
    base_all: Mapping[str, float],
    filt_all: Mapping[str, float],
    base_hold: Mapping[str, float],
    filt_hold: Mapping[str, float],
    *,
    matched_q: Optional[float],
    shift_q: Optional[float],
    ran_nulls: bool,
) -> str:
    if filt_all["trades"] < 20:
        return "REJECT_THIN"
    lift = filt_all["closed_ns"] > base_all["closed_ns"] and filt_all["net_usd"] >= 0.5 * base_all["net_usd"]
    hold_lift = filt_hold["closed_ns"] > base_hold["closed_ns"]
    if not lift:
        return "REJECT"
    if lift and not hold_lift:
        return "RISK_THROTTLE"
    if ran_nulls and matched_q is not None and shift_q is not None:
        if matched_q <= 0.10 and shift_q <= 0.10:
            return "RESEARCH_LEAD"
        return "RISK_THROTTLE"
    return "RESEARCH_LEAD"


def analyze_book(book: Book, annotated: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
    menu = filter_menu()
    n = len(annotated)
    cut_i = max(0, int(n * (1.0 - HOLDOUT_FRAC)) - 1)
    cutoff_ts = annotated.iloc[cut_i]["entry_ts"] if n else None
    rows: List[Dict[str, Any]] = []
    lead_masks: Dict[str, np.ndarray] = {}

    for spec in menu:
        mask = spec.mask_fn(annotated).fillna(False).to_numpy(dtype=bool)
        for period, period_mask in (
            ("all", np.ones(n, dtype=bool)),
            ("pre", annotated["entry_ts"].le(cutoff_ts).to_numpy() if cutoff_ts is not None else np.ones(n, dtype=bool)),
            (
                "holdout",
                annotated["entry_ts"].gt(cutoff_ts).to_numpy() if cutoff_ts is not None else np.zeros(n, dtype=bool),
            ),
        ):
            selected = annotated.loc[period_mask & mask]
            score = _score(selected if not selected.empty else annotated.iloc[0:0])
            rows.append(
                {
                    "book": book.key,
                    "label": book.label,
                    "instrument": book.instrument,
                    "filter": spec.key,
                    "filter_label": spec.label,
                    "period": period,
                    "cutoff_ts": str(cutoff_ts) if cutoff_ts is not None else "",
                    **score,
                }
            )
        # Candidate for nulls if full+holdout beat baseline (computed later)
        lead_masks[spec.key] = mask

    summary = pd.DataFrame(rows)
    base_all = summary[(summary["filter"] == "baseline") & (summary.period == "all")].iloc[0]
    base_hold = summary[(summary["filter"] == "baseline") & (summary.period == "holdout")].iloc[0]

    null_rows: List[Dict[str, Any]] = []
    decisions: Dict[str, str] = {}
    for spec in menu:
        if spec.key == "baseline":
            continue
        filt_all = summary[(summary["filter"] == spec.key) & (summary.period == "all")].iloc[0]
        filt_hold = summary[(summary["filter"] == spec.key) & (summary.period == "holdout")].iloc[0]
        lift = filt_all.closed_ns > base_all.closed_ns and filt_hold.closed_ns > base_hold.closed_ns
        matched_q = shift_q = None
        ran = False
        tid = _append_dsr(
            book,
            spec.key,
            "Monday OR filter %s improves closed-path N/S on %s" % (spec.key, book.instrument),
        )
        if lift and filt_all.trades >= 20:
            # Session-level matched/shift nulls on weekly campaign nets.
            sess_base = _sessionize(annotated, np.ones(n, dtype=bool))
            # Rebuild taken mask at session level: session kept if any kept trade? Use session net of kept trades.
            kept = annotated.loc[lead_masks[spec.key]]
            sess_kept = (
                kept.groupby("session_date", as_index=False)
                .agg(net_usd=("net_usd", "sum"), trades=("trade_id", "nunique"))
                if not kept.empty
                else pd.DataFrame(columns=["session_date", "net_usd", "trades"])
            )
            frame = sess_base[["session_date"]].merge(
                sess_kept.rename(columns={"net_usd": "kept_net", "trades": "kept_trades"}),
                on="session_date",
                how="left",
            )
            frame = frame.merge(sess_base.rename(columns={"net_usd": "base_net", "trades": "base_trades"}), on="session_date")
            # null_tests permutes which weeks are kept against unfiltered week nets.
            # Observed filtered ΔN/S uses kept-trade session nets so trade-level
            # filters are not credited with sit-out fills from the same week
            # (see live/state/nasdaq_monday_or_filter_variety/RECONCILE_DELTA_NS.md).
            taken = frame["kept_trades"].fillna(0).to_numpy(float) > 0
            base_nets = frame["base_net"].fillna(0.0).to_numpy(float)
            kept_nets = frame["kept_net"].fillna(0.0).to_numpy(float)
            null_frame = pd.DataFrame(
                {
                    "session_date": frame["session_date"],
                    "net_usd": base_nets,
                    "trades": frame["base_trades"].fillna(0).astype(int),
                }
            )
            test = null_tests(
                null_frame,
                taken,
                seed=20261217 + abs(hash(book.key + spec.key)) % 10_000,
                n_matched=2000,
                n_shift=1000,
            )
            from .mnq_v2b_plain_or_width_filter import _score as _score_arr

            kept_obs = _score_arr(np.where(taken, kept_nets, 0.0))["ns"] - _score_arr(base_nets)["ns"]
            fullweek_obs = float(test["observed_delta_closed_ns"])
            # BH applied later across leads; store raw p for now
            matched_q = float(test["matched_p"])
            shift_q = float(test["shift_p"])
            ran = True
            null_rows.append(
                {
                    "book": book.key,
                    "instrument": book.instrument,
                    "filter": spec.key,
                    "observed_delta_closed_ns": kept_obs,
                    "observed_delta_closed_ns_fullweek": fullweek_obs,
                    "matched_p": test["matched_p"],
                    "shift_p": test["shift_p"],
                    "matched_median": test["matched_median"],
                    "shift_median": test["shift_median"],
                    "dsr_trial_id": tid,
                    "note": "observed uses kept-trade session nets; p-values still from full-week null",
                }
            )

        decision = _decision(
            base_all,
            filt_all,
            base_hold,
            filt_hold,
            matched_q=matched_q,
            shift_q=shift_q,
            ran_nulls=ran,
        )
        # Temporary: mark RESEARCH_LEAD only after BH; here use provisional
        if lift and filt_all.trades >= 20:
            provisional = "PENDING_NULL" if ran else "RESEARCH_LEAD"
            if not ran:
                provisional = "RESEARCH_LEAD"
            decisions[spec.key] = provisional if decision != "REJECT_THIN" else decision
        else:
            decisions[spec.key] = decision
        summary.loc[summary["filter"] == spec.key, "decision_provisional"] = decisions[spec.key]
        _mark_dsr(tid, "peek_fail" if decisions[spec.key].startswith("REJECT") else "peek_pending")

    nulls = pd.DataFrame(null_rows)
    if not nulls.empty:
        nulls["matched_q"] = _bh(nulls["matched_p"].to_numpy(float))
        nulls["shift_q"] = _bh(nulls["shift_p"].to_numpy(float))
        for _, row in nulls.iterrows():
            gated = row.matched_q <= 0.10 and row.shift_q <= 0.10
            decision = "RESEARCH_LEAD" if gated else "RISK_THROTTLE"
            nulls.loc[nulls["filter"] == row["filter"], "decision"] = decision
            summary.loc[summary["filter"] == row["filter"], "decision"] = decision
            _mark_dsr(str(row["dsr_trial_id"]), "peek_pass" if gated else "peek_fail")
            filt_all = summary[(summary["filter"] == row["filter"]) & (summary.period == "all")].iloc[0]
            log_run(
                run_class="ha",
                variant_slug="%s_%s" % (book.key, row["filter"]),
                instrument=book.instrument,
                hub_path=str(OUT.relative_to(REPO)),
                dsr_trial_id=str(row["dsr_trial_id"]),
                net_usd=float(filt_all.net_usd),
                close_mtm_dd_usd=float(filt_all.closed_dd_usd),
                ns=float(filt_all.closed_ns),
                trades=int(filt_all.trades),
                notes="Monday OR filter variety campaign sit-out; closed-path DD",
                meta={"decision": decision, "baseline_closed_ns": float(base_all.closed_ns)},
            )
    # Fill decision for non-null filters
    if "decision" not in summary.columns:
        summary["decision"] = ""
    for spec in menu:
        if spec.key == "baseline":
            summary.loc[summary["filter"] == "baseline", "decision"] = "BASELINE"
            continue
        subset = summary["filter"] == spec.key
        if summary.loc[subset, "decision"].fillna("").eq("").all() or summary.loc[subset, "decision"].isna().all():
            summary.loc[subset, "decision"] = decisions.get(spec.key, "REJECT")
            if decisions.get(spec.key, "").startswith("REJECT"):
                continue
            if decisions.get(spec.key) in {"RESEARCH_LEAD", "RISK_THROTTLE"} and (
                nulls.empty or (nulls["filter"] != spec.key).all()
            ):
                filt_all = summary[(summary["filter"] == spec.key) & (summary.period == "all")].iloc[0]
                log_run(
                    run_class="ha",
                    variant_slug="%s_%s" % (book.key, spec.key),
                    instrument=book.instrument,
                    hub_path=str(OUT.relative_to(REPO)),
                    dsr_trial_id=_trial_id(book, spec.key),
                    net_usd=float(filt_all.net_usd),
                    close_mtm_dd_usd=float(filt_all.closed_dd_usd),
                    ns=float(filt_all.closed_ns),
                    trades=int(filt_all.trades),
                    notes="Monday OR filter variety; no nulls (failed holdout or thin)",
                    meta={"decision": decisions.get(spec.key)},
                )

    return summary, nulls


def _phone_summary(summary: pd.DataFrame, nulls: pd.DataFrame, books: Sequence[Book]) -> str:
    lines = [
        "# Monday OR Nasdaq filter variety",
        "",
        "Books: MNQ / NQ / NAS100 Monday OR `M3_S3_R2` + Jul/Oct + Tue skip.",
        "Campaign-tape sit-outs only (no Engine re-time). Closed-path N/S; holdout = final 30%.",
        "Context: NAS100 Monthly OCO normal_only RESEARCH_LEAD runs ~3–4 campaigns/yr (~5 trades/yr).",
        "",
    ]
    for book in books:
        base = summary[(summary.book == book.key) & (summary["filter"] == "baseline") & (summary.period == "all")]
        if base.empty:
            continue
        b = base.iloc[0]
        lines.append("## %s  (baseline N/S %.2f, net $%.0f, n=%d)" % (book.label, b.closed_ns, b.net_usd, b.trades))
        book_sum = summary[(summary.book == book.key) & (summary.period == "all") & (summary["filter"] != "baseline")]
        book_sum = book_sum.sort_values("closed_ns", ascending=False)
        top = book_sum.head(8)
        lines.append("| Filter | n | net | N/S | ΔN/S | hold N/S | decision |")
        lines.append("|---|---:|---:|---:|---:|---:|---|")
        hold = summary[(summary.book == book.key) & (summary.period == "holdout")]
        hold_base = hold[hold["filter"] == "baseline"]
        hb = float(hold_base.iloc[0].closed_ns) if not hold_base.empty else 0.0
        for _, row in top.iterrows():
            hh = hold[hold["filter"] == row["filter"]]
            hns = float(hh.iloc[0].closed_ns) if not hh.empty else float("nan")
            dec = str(row.get("decision") or "")
            lines.append(
                "| %s | %d | $%.0f | %.2f | %+.2f | %.2f | %s |"
                % (
                    row["filter"],
                    row.trades,
                    row.net_usd,
                    row.closed_ns,
                    row.closed_ns - b.closed_ns,
                    hns,
                    dec,
                )
            )
        leads = book_sum[book_sum["decision"].isin(["RESEARCH_LEAD", "RISK_THROTTLE"])]
        if leads.empty:
            lines.append("No holdout-replicating lifts. Stance: **REJECT** overlays for this book.")
        else:
            lines.append(
                "Leads: "
                + ", ".join(
                    "%s (%s)" % (r["filter"], r["decision"]) for _, r in leads.iterrows()
                )
            )
        lines.append("")

    if not nulls.empty:
        lines.extend(
            [
                "## Nulls (leads only)",
                "",
                "| Book | Filter | ΔN/S | matched q | shift q | decision |",
                "|---|---|---:|---:|---:|---|",
            ]
        )
        for _, row in nulls.iterrows():
            lines.append(
                "| %s | %s | %+.2f | %.3f | %.3f | %s |"
                % (
                    row.book,
                    row["filter"],
                    row.observed_delta_closed_ns,
                    row.matched_q,
                    row.shift_q,
                    row.decision,
                )
            )
        lines.append("")

    lines.extend(
        [
            "## Stance",
            "",
            "- Diagnostic only — **no demo / plugin changes** from this pass.",
            "- Fib/extension winners that need different arm timing still need Engine confirm.",
            "- Hub: `live/state/nasdaq_monday_or_filter_variety/`",
            "",
        ]
    )
    return "\n".join(lines)


def run(*, email: bool = False, books_filter: Optional[Sequence[str]] = None) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "annotated").mkdir(parents=True, exist_ok=True)
    books = list(_books())
    if books_filter:
        want = {x.lower() for x in books_filter}
        books = [b for b in books if b.instrument.lower() in want or b.key.lower() in want]
    if not books:
        raise SystemExit("no books selected")

    preflight = {
        "family": "nasdaq_monday_or_filter_variety",
        "dsr_family": FAMILY,
        "books": [b.key for b in books],
        "baseline": "monday_or_m3_s3_r2_skipjuloct_skiptue",
        "primary_metric": "closed_path_ns",
        "holdout": "final_30pct_chronological_trades",
        "filters": [f.key for f in filter_menu()],
        "causality": "event_ts <= available_at_ts <= entry_ts",
        "weekly_st": {"atr": ST_ATR, "mult": ST_MULT, "resample": "W-FRI"},
        "monthly_yearly_or": {"sessions": OR_SESSIONS, "break_side": "dayN_close_vs_or_mid"},
        "sma_retest": "prior_day_touch_sma50_close_back_through",
        "small_candle": "prior_day_raw_width_trailing60_lower_third",
        "fib70": "prior_week_HL_fib070_swept_in_current_week_before_entry (hourly WTD)",
        "ext30": "counter_weekly_ST_requires_30pct_prior_week_range_beyond_mid",
        "pass_rule": "filter>baseline N/S on full+holdout; matched/shift BH q<=0.10 → RESEARCH_LEAD",
        "no_demo_changes": True,
    }
    (OUT / "run_manifest.json").write_text(json.dumps(preflight, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    all_summary: List[pd.DataFrame] = []
    all_nulls: List[pd.DataFrame] = []
    for book in books:
        print("=== %s ===" % book.label, flush=True)
        camps = _load_campaigns(book)
        print("  campaigns=%d" % len(camps), flush=True)
        annotated = annotate_book(book, camps)
        annotated.to_csv(OUT / "annotated" / ("%s.csv" % book.key), index=False)
        summary, nulls = analyze_book(book, annotated)
        all_summary.append(summary)
        if not nulls.empty:
            all_nulls.append(nulls)

    summary = pd.concat(all_summary, ignore_index=True)
    nulls = pd.concat(all_nulls, ignore_index=True) if all_nulls else pd.DataFrame()
    # Re-BH across all lead nulls (family-wide)
    if not nulls.empty:
        nulls["matched_q"] = _bh(nulls["matched_p"].to_numpy(float))
        nulls["shift_q"] = _bh(nulls["shift_p"].to_numpy(float))
        for idx, row in nulls.iterrows():
            gated = row.matched_q <= 0.10 and row.shift_q <= 0.10
            nulls.at[idx, "decision"] = "RESEARCH_LEAD" if gated else "RISK_THROTTLE"
            summary.loc[
                (summary.book == row.book) & (summary["filter"] == row["filter"]),
                "decision",
            ] = nulls.at[idx, "decision"]

    text = _phone_summary(summary, nulls, books)
    summary.to_csv(OUT / "summary.csv", index=False)
    if not nulls.empty:
        nulls.to_csv(OUT / "null_summary.csv", index=False)
    (OUT / "SUMMARY.md").write_text(text + "\n", encoding="utf-8")
    (OUT / "EMAIL.txt").write_text(text + "\n", encoding="utf-8")
    (OUT / "EMAIL.html").write_text(
        "<html><body><pre style='white-space:pre-wrap'>%s</pre></body></html>" % html.escape(text),
        encoding="utf-8",
    )
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps(
            {
                "completed_at": datetime.now().astimezone().isoformat(),
                "books": [b.key for b in books],
                "n_filters": len(filter_menu()) - 1,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(text, flush=True)
    if email:
        attachments = [OUT / "summary.csv"]
        if (OUT / "null_summary.csv").exists():
            attachments.append(OUT / "null_summary.csv")
        send_email(
            subject="potions: Monday OR Nasdaq filter variety complete",
            body=text,
            html="<html><body><pre style='white-space:pre-wrap'>%s</pre></body></html>" % html.escape(text),
            attachments=attachments,
        )
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", action="store_true")
    parser.add_argument(
        "--books",
        nargs="*",
        default=None,
        help="Optional subset: MNQ NQ NAS100",
    )
    args = parser.parse_args(argv)
    return run(email=args.email, books_filter=args.books)


if __name__ == "__main__":
    raise SystemExit(main())
