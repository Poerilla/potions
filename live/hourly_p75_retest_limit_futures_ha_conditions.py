"""HA mill for hourly P75 retest-limit futures best and raw books.

Best row per instrument (trades >= 10) plus the both-sides unlimited raw book.
Diagnostic only; not a promotion gate.

  python -m live.hourly_p75_retest_limit_futures_ha_conditions --email
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .daily_p75_gbpusd_year_chart_pack import replay_causal_p75
from .hourly_p75_retest_limit_futures import (
    UNIVERSE_MAP,
    _needs_prior_day_front,
    _read_1m,
    _select_prior_day_front,
    load_hourly_frame,
)
from .hourly_p75_retest_limit_fx_cfd_metals import _to_ny_index
from .intraday_condition_overlay import apply_policy, score_nets
from .intraday_condition_profile import annotate_campaigns, obv, rsi, summarize_bucket
from .notify_email import send_email
from .replay_audit import POINT_VALUES
from .run_ledger import begin_run, complete_run, fail_run
from .xauusd_hourly_p75_ha_conditions import (
    HA_CONDITIONS,
    CAUSAL_LIVE_READY,
    NEEDS_LIVE_PROXY,
    _bucket_board,
    _causal_median_flag,
    _causal_quartile,
    _kruskal,
    _md_board,
    _path_race,
    _quartile_labels,
    _spearman,
    _two_prop_z,
)

REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / "live" / "state" / "hourly_p75_retest_limit_futures"
HUB = REPO / "live" / "state" / "hourly_p75_retest_limit_futures_ha_conditions"
FEAT_CACHE = HUB / "feature_bars"
NY = "America/New_York"
FEE = 1.50
MIN_N = 40
REFRESH_START = pd.Timestamp("2024-01-01", tz=NY)
DSR = "TRL-HOURLY-P75-FUTURES-HA-20261221174523"
DSR_PATH = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
EVENT_CAL = REPO / "data" / "validation" / "us_macro_event_calendar_2010_2026.csv"

BOOKS: List[Tuple[str, str, str, str]] = [
    ("NQ", "best", "long", "cap5"),
    ("NQ", "raw", "both", "unlim"),
    ("MNQ", "best", "long", "cap5"),
    ("MNQ", "raw", "both", "unlim"),
    ("ES", "best", "long", "cap5"),
    ("ES", "raw", "both", "unlim"),
    ("MES", "best", "long", "cap2"),
    ("MES", "raw", "both", "unlim"),
    ("YM", "best", "both", "cap2"),
    ("YM", "raw", "both", "unlim"),
    ("MYM", "best", "both", "cap2"),
    ("MYM", "raw", "both", "unlim"),
]

COND_COL = {title: col for col, title in HA_CONDITIONS}


def _progress(msg: str) -> None:
    line = msg.rstrip() + "\n"
    print(line, end="", flush=True)
    HUB.mkdir(parents=True, exist_ok=True)
    with (HUB / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(line)


def _to_ny(ts) -> pd.Timestamp:
    t = pd.Timestamp(ts)
    if t.tzinfo is None:
        return t.tz_localize(NY)
    return t.tz_convert(NY)


def _fmt_money(x: float) -> str:
    sign = "-" if x < 0 else ""
    return "%s$%s" % (sign, format(abs(x), ",.0f"))


def _sid(symbol: str, sides: str, cap_tag: str) -> str:
    return "%s_all_year_S_0_1_0_%s_%s" % (symbol.lower(), sides, cap_tag)


def _mark_dsr(status: str) -> None:
    if not DSR_PATH.exists():
        return
    lines = DSR_PATH.read_text(encoding="utf-8").splitlines()
    out = []
    for ln in lines:
        if ln.startswith(DSR + ","):
            parts = ln.split(",")
            if parts:
                parts[-1] = status
                ln = ",".join(parts)
        out.append(ln)
    DSR_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")


def _load_1m_front(symbol: str) -> pd.DataFrame:
    _sym, _tick, src, min_price = UNIVERSE_MAP[symbol]
    df = _read_1m(src)
    df["ts"] = _to_ny_index(df["ts_event"])
    df = df.dropna(subset=["ts"]).sort_values("ts")
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"])
    outright = (
        (df["open"] >= min_price)
        & (df["high"] >= min_price)
        & (df["low"] >= min_price)
        & (df["close"] >= min_price)
    )
    df = df.loc[outright]
    if _needs_prior_day_front(df):
        df = _select_prior_day_front(df)
    return df[["ts", "open", "high", "low", "close", "volume"]].drop_duplicates("ts", keep="last")


def _resample(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    g = df.set_index("ts").sort_index()
    ohlc = g.resample(rule, label="left", closed="left").agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
    )
    return ohlc.dropna(subset=["close"]).reset_index()


def load_feature_bars(symbol: str) -> Tuple[pd.DataFrame, pd.DataFrame]:
    FEAT_CACHE.mkdir(parents=True, exist_ok=True)
    p5 = FEAT_CACHE / ("%s_5m.parquet" % symbol.lower())
    p1d = FEAT_CACHE / ("%s_1d.parquet" % symbol.lower())
    if p5.exists() and p1d.exists():
        m5 = pd.read_parquet(p5)
        d1 = pd.read_parquet(p1d)
        m5["ts"] = pd.to_datetime(m5["ts"], utc=True).dt.tz_convert(NY)
        d1["ts"] = pd.to_datetime(d1["ts"], utc=True).dt.tz_convert(NY)
        return m5, d1
    _progress("  rebuild 5m/1d from 1m for %s" % symbol)
    one = _load_1m_front(symbol)
    m5 = _resample(one, "5min")
    d1 = _resample(one, "1D")
    m5.to_parquet(p5, index=False)
    d1.to_parquet(p1d, index=False)
    return m5, d1


def build_feature_frames(symbol: str, hourly: pd.DataFrame) -> Dict[str, pd.DataFrame]:
    h = hourly.reset_index()
    if "ts" not in h.columns:
        h = h.rename(columns={h.columns[0]: "ts"})
    h["rsi14"] = rsi(h["close"], 14)
    h["obv"] = obv(h["close"], h["volume"] if "volume" in h.columns else pd.Series(0.0, index=h.index))
    h["obv_ma20"] = h["obv"].rolling(20).mean()
    h["obv_cross"] = np.where(
        h["obv"] > h["obv_ma20"],
        "obv_above_ma",
        np.where(h["obv"] < h["obv_ma20"], "obv_below_ma", "obv_flat"),
    )
    h["rsi_bucket"] = pd.cut(
        h["rsi14"],
        bins=[-0.1, 30, 45, 55, 70, 100.1],
        labels=["rsi_le30", "rsi_30_45", "rsi_45_55", "rsi_55_70", "rsi_gt70"],
    ).astype(str)
    h_feat = h[["ts", "rsi14", "rsi_bucket", "obv_cross", "close"]].copy()
    h_feat["ts"] = h_feat["ts"] + pd.Timedelta(hours=1)

    m5, d1 = load_feature_bars(symbol)
    d = d1.copy()
    prev = d[["high", "low", "close"]].shift(1)
    d["prev_day_high"] = prev["high"]
    d["prev_day_low"] = prev["low"]
    d["prev_day_mid"] = (prev["high"] + prev["low"]) / 2.0
    tr = pd.concat(
        [
            (d["high"] - d["low"]),
            (d["high"] - d["close"].shift(1)).abs(),
            (d["low"] - d["close"].shift(1)).abs(),
        ],
        axis=1,
    ).max(axis=1)
    d["atr14"] = tr.rolling(14).mean().shift(1)
    d["week"] = d["ts"].dt.to_period("W-SUN")
    d["month"] = d["ts"].dt.to_period("M")
    week_hl = d.groupby("week", sort=False).agg(w_high=("high", "max"), w_low=("low", "min"))
    month_hl = d.groupby("month", sort=False).agg(m_high=("high", "max"), m_low=("low", "min"))
    d = d.join(week_hl.shift(1), on="week")
    d = d.join(month_hl.shift(1), on="month")
    d["prev_week_mid"] = (d["w_high"] + d["w_low"]) / 2.0
    d["prev_month_mid"] = (d["m_high"] + d["m_low"]) / 2.0
    d_feat = d[
        [
            "ts",
            "prev_day_high",
            "prev_day_low",
            "prev_day_mid",
            "prev_week_mid",
            "w_high",
            "w_low",
            "prev_month_mid",
            "m_high",
            "m_low",
            "atr14",
        ]
    ].copy()
    d_feat["ts"] = d_feat["ts"].dt.normalize() + pd.Timedelta(days=1)

    m = m5.copy()
    m["sma9"] = m["close"].rolling(9).mean()
    m["sma21"] = m["close"].rolling(21).mean()
    m["ma_state"] = np.where(m["sma9"] > m["sma21"], "ma_bull", np.where(m["sma9"] < m["sma21"], "ma_bear", "ma_flat"))
    prev_state = m["ma_state"].shift(1)
    m["ma_cross"] = np.where(
        (m["ma_state"] == "ma_bull") & (prev_state != "ma_bull"),
        "ma_cross_up",
        np.where((m["ma_state"] == "ma_bear") & (prev_state != "ma_bear"), "ma_cross_down", "ma_no_cross"),
    )
    m_feat = m[["ts", "ma_state", "ma_cross", "close"]].copy()
    m_feat["ts"] = m_feat["ts"] + pd.Timedelta(minutes=5)
    return {
        "h1": h_feat.sort_values("ts"),
        "d1": d_feat.sort_values("ts"),
        "m5": m_feat.sort_values("ts"),
        "d_raw": d,
    }


def load_campaigns(symbol: str, sid: str) -> pd.DataFrame:
    state = SOURCE / "states" / sid
    unit_fills = SOURCE / "audits" / sid / sid / "unit_fills.csv"
    point_value = float(POINT_VALUES[symbol])
    units = pd.read_csv(unit_fills)
    rows = []
    for rec in units.itertuples(index=False):
        side = "long" if str(rec.direction).lower().startswith("l") else "short"
        pts = float(rec.points)
        rows.append(
            {
                "book": sid,
                "family": "hourly_p75_retest_limit",
                "symbol": symbol,
                "trade_id": str(rec.trade_id),
                "side": side,
                "entry_ts": _to_ny(rec.entry_ts),
                "exit_ts": _to_ny(rec.exit_ts),
                "entry_price": float(rec.entry_price),
                "exit_price": float(rec.exit_price),
                "exit_reason": str(rec.exit_reason),
                "net_usd": pts * point_value - FEE,
                "points": pts,
            }
        )
    out = pd.DataFrame(rows).sort_values("entry_ts").reset_index(drop=True)
    out["win"] = out["net_usd"] > 0
    out["hit_tp"] = out["exit_reason"].astype(str).eq("tp2")
    out["hit_sl"] = out["exit_reason"].astype(str).eq("stop")
    out["flatten"] = out["exit_reason"].astype(str).eq("close")
    out["resolved"] = out["hit_tp"] | out["hit_sl"]
    out["dow"] = out["entry_ts"].dt.day_name()
    out["hour_ny"] = out["entry_ts"].dt.hour
    out["month"] = out["entry_ts"].dt.month
    out["month_name"] = out["entry_ts"].dt.month_name()
    out["year"] = out["entry_ts"].dt.year
    out["week_of_month"] = ((out["entry_ts"].dt.day - 1) // 7 + 1).astype(int)
    hour = out["hour_ny"]
    out["session"] = np.where(
        (hour >= 18) | (hour <= 2),
        "asia",
        np.where(hour <= 7, "london", np.where(hour <= 16, "ny", "late")),
    )
    intents = pd.read_csv(state / "order_intents.csv")
    entries = intents[intents["bracket_role"].astype(str) == "entry"][
        ["trade_id", "live_after_ts", "limit_price", "bracket_stop_price"]
    ].copy()
    entries["live_after_ts"] = pd.to_datetime(entries["live_after_ts"], utc=True).dt.tz_convert(NY)
    entries["limit_price"] = pd.to_numeric(entries["limit_price"], errors="coerce")
    entries["bracket_stop_price"] = pd.to_numeric(entries["bracket_stop_price"], errors="coerce")
    return out.merge(entries, on="trade_id", how="left")


def _overlap_type(lo: float, hi: float, plo: float, phi: float, tick: float) -> Tuple[str, float, bool]:
    if not all(math.isfinite(x) for x in (lo, hi, plo, phi)):
        return "overlap_na", float("nan"), False
    inter = max(0.0, min(hi, phi) - max(lo, plo))
    width = hi - lo
    frac = (inter / width) if width > 0 else float("nan")
    if inter <= 0:
        touch = abs(min(hi, phi) - max(lo, plo)) <= tick
        return ("touch" if touch else "none"), 0.0, False
    nested = lo >= plo - tick and hi <= phi + tick
    contains = lo <= plo + tick and hi >= phi - tick
    if nested and contains:
        kind = "identical"
    elif nested:
        kind = "nested_in_prior"
    elif contains:
        kind = "contains_prior"
    else:
        kind = "partial"
    return kind, float(frac), True


def reconstruct_ranges(hourly: pd.DataFrame, tick: float) -> Tuple[pd.DataFrame, pd.DataFrame]:
    p75 = replay_causal_p75(hourly)
    high = p75["high"].to_numpy(float)
    low = p75["low"].to_numpy(float)
    close = p75["close"].to_numpy(float)
    ts = pd.DatetimeIndex(p75.index)
    n = len(p75)
    trig_idx = np.flatnonzero(p75["is_p75"].to_numpy(bool))
    rows = []
    prev = None
    for k, i in enumerate(trig_idx):
        lo = float(p75["p75_lo"].iloc[i])
        hi = float(p75["p75_hi"].iloc[i])
        width = hi - lo
        atr = float(p75["atr"].iloc[i])
        nxt = int(trig_idx[k + 1]) if k + 1 < len(trig_idx) else n
        first_j = None
        first_side = ""
        for j in range(i + 1, nxt):
            if close[j] > hi:
                first_j = j
                first_side = "long"
                break
            if close[j] < lo:
                first_j = j
                first_side = "short"
                break
        wick_j = None
        wick_side = ""
        for j in range(i + 1, nxt):
            up = high[j] > hi
            dn = low[j] < lo
            if up and dn:
                wick_j = j
                wick_side = "both"
                break
            if up:
                wick_j = j
                wick_side = "long"
                break
            if dn:
                wick_j = j
                wick_side = "short"
                break
        close_race = "no_break"
        wick_race = "no_break"
        if first_j is not None:
            sl = lo if first_side == "long" else hi
            tp = (hi + width) if first_side == "long" else (lo - width)
            close_race = _path_race(high, low, first_j + 1, nxt, first_side, sl, tp)
        if wick_j is not None and wick_side in {"long", "short"}:
            sl = lo if wick_side == "long" else hi
            tp = (hi + width) if wick_side == "long" else (lo - width)
            wick_race = _path_race(high, low, wick_j + 1, nxt, wick_side, sl, tp)
        elif wick_side == "both":
            wick_race = "both_sides"
        otype, ofrac, overlapped = ("overlap_na", float("nan"), False)
        if prev is not None:
            otype, ofrac, overlapped = _overlap_type(lo, hi, prev["rng_lo"], prev["rng_hi"], tick)
        rec = {
            "range_seq": k + 1,
            "range_i": int(i),
            "range_ts": ts[i],
            "next_range_ts": ts[nxt] if nxt < n else pd.NaT,
            "rng_lo": lo,
            "rng_hi": hi,
            "rng_width": width,
            "rng_atr": atr,
            "rng_mid_px": 0.5 * (hi + lo),
            "width_atr": (width / atr) if atr > 0 else float("nan"),
            "width_pct": (width / float(close[i])) if close[i] else float("nan"),
            "st_trend": int(p75["st_trend"].iloc[i]),
            "p75_side": int(p75["p75_side"].iloc[i]) if pd.notna(p75["p75_side"].iloc[i]) else 0,
            "overlap_type": otype,
            "overlap_frac": ofrac,
            "overlapped": overlapped,
            "first_break_i": first_j,
            "first_break_ts": ts[first_j] if first_j is not None else pd.NaT,
            "first_break_side": first_side,
            "hours_to_break": float(first_j - i) if first_j is not None else float("nan"),
            "close_break_race": close_race,
            "wick_break_i": wick_j,
            "wick_break_side": wick_side,
            "wick_break_race": wick_race,
            "next_i": nxt,
        }
        rows.append(rec)
        prev = rec
    return p75, pd.DataFrame(rows)


def join_ranges(
    campaigns: pd.DataFrame,
    ranges: pd.DataFrame,
    p75: pd.DataFrame,
    tick: float,
    point_value: float,
) -> pd.DataFrame:
    df = campaigns.copy()
    rng = ranges.sort_values("range_ts").reset_index(drop=True)
    left = df.sort_values("live_after_ts").copy()
    merged = pd.merge_asof(left, rng, left_on="live_after_ts", right_on="range_ts", direction="backward")
    same_bar = merged["range_ts"].notna() & (merged["range_ts"] >= merged["live_after_ts"])
    if same_bar.any():
        seq = merged["range_seq"].fillna(0).astype(int)
        for idx in merged.index[same_bar]:
            prev_seq = int(seq.loc[idx]) - 1
            if prev_seq >= 1:
                prev = rng[rng["range_seq"] == prev_seq].iloc[0]
                for col in rng.columns:
                    merged.at[idx, col] = prev[col]
            else:
                for col in rng.columns:
                    merged.at[idx, col] = np.nan if col != "overlap_type" else "overlap_na"
    edge = np.where(merged["side"] == "long", merged["rng_hi"], merged["rng_lo"])
    merged["edge_gap"] = (merged["limit_price"] - edge).abs()
    merged["range_matched"] = merged["edge_gap"] <= (2.0 * tick + 1e-9)
    merged["retest_delay_h"] = (merged["entry_ts"] - merged["first_break_ts"]).dt.total_seconds() / 3600.0
    merged["r_mult"] = merged["net_usd"] / (merged["rng_width"] * point_value)
    st = pd.DataFrame(
        {
            "st_asof_ts": pd.DatetimeIndex(p75.index) + pd.Timedelta(hours=1),
            "st_trend_asof": p75["st_trend"].to_numpy(),
        }
    ).sort_values("st_asof_ts")
    merged = merged.sort_values("entry_ts")
    merged = pd.merge_asof(merged, st, left_on="entry_ts", right_on="st_asof_ts", direction="backward")
    merged["st_align"] = np.where(
        merged["st_trend_asof"].isna(),
        "st_na",
        np.where(
            ((merged["side"] == "long") & (merged["st_trend_asof"] == 1))
            | ((merged["side"] == "short") & (merged["st_trend_asof"] == -1)),
            "st_aligned",
            "st_opposed",
        ),
    )
    return merged.sort_values("entry_ts").reset_index(drop=True)


def _load_macro_dates() -> Dict[str, set]:
    out = {"NFP": set(), "CPI": set(), "FOMC": set()}
    if not EVENT_CAL.exists():
        return out
    cal = pd.read_csv(EVENT_CAL)
    for rec in cal.itertuples(index=False):
        et = str(getattr(rec, "event_type", "")).upper()
        if et in out:
            out[et].add(str(getattr(rec, "date")))
    return out


def add_native_features(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["width_usd_q"] = _quartile_labels(out["rng_width"], "wusd")
    out["width_atr_q"] = _quartile_labels(out["width_atr"], "watr")
    out["width_pct_q"] = _quartile_labels(out["width_pct"], "wpct")
    out["width_atr_q_causal"] = _causal_quartile(out["width_atr"].tolist(), "cwatr")
    out["width_vs_med"] = _causal_median_flag(out["width_atr"].tolist())
    out["atr_q_causal"] = _causal_quartile(out["atr14"].tolist(), "catr") if "atr14" in out.columns else "catr_na"
    out["hours_to_break_q"] = _quartile_labels(out["hours_to_break"], "hb")
    out["retest_delay_q"] = _quartile_labels(out["retest_delay_h"], "rd")
    out["overlap_flag"] = np.where(
        out["overlap_type"].isin(["overlap_na"]) | out["overlapped"].isna(),
        "overlap_na",
        np.where(out["overlapped"].astype(bool), "overlap", "no_overlap"),
    )
    prior = out["net_usd"].shift(1)
    out["prior_outcome"] = np.where(prior.isna(), "prior_na", np.where(prior > 0, "prior_win", "prior_loss"))
    macro = _load_macro_dates()
    dates = out["entry_ts"].dt.strftime("%Y-%m-%d")
    is_nfp = dates.isin(macro["NFP"])
    is_cpi = dates.isin(macro["CPI"])
    is_fomc = dates.isin(macro["FOMC"])
    out["macro_day"] = np.where(
        out["year"] < 2010,
        "macro_pre2010",
        np.where(is_nfp | is_cpi | is_fomc, "macro_event", "macro_none"),
    )
    return out


def profile_extended(
    df: pd.DataFrame, min_n: int, sid: str, symbol: str
) -> Tuple[pd.DataFrame, Dict[str, float], List[dict]]:
    baseline = {
        "n": float(len(df)),
        "wr": float((df["net_usd"] > 0).mean()) if len(df) else 0.0,
        "avg_net": float(df["net_usd"].mean()) if len(df) else 0.0,
        "net": float(df["net_usd"].sum()) if len(df) else 0.0,
        "tp_rate": float(df["hit_tp"].mean()) if len(df) else 0.0,
        "sl_rate": float(df["hit_sl"].mean()) if len(df) else 0.0,
    }
    rows = []
    notables = []
    scale = max(abs(baseline["avg_net"]), 1.0)
    for col, title in HA_CONDITIONS:
        if col not in df.columns:
            continue
        for val, g in df.groupby(col, dropna=False):
            stats = summarize_bucket(g, baseline)
            if stats.get("n", 0) < min_n:
                continue
            resolved = g[g["resolved"]]
            tp_before_sl = float(resolved["hit_tp"].mean()) if len(resolved) else float("nan")
            row = {
                "condition": title,
                "bucket": str(val),
                "tp_rate": float(g["hit_tp"].mean()),
                "sl_rate": float(g["hit_sl"].mean()),
                "tp_before_sl": tp_before_sl,
                "avg_r": float(g["r_mult"].mean()) if "r_mult" in g.columns else float("nan"),
                **stats,
            }
            rows.append(row)
            notable = (
                stats["n"] >= min_n
                and stats["avg_lift"] > 0
                and stats["wr_lift_pp"] > 0
                and (abs(stats["z_wr"]) >= 1.64 or abs(stats["avg_lift"]) >= 0.35 * scale)
            )
            if notable:
                notables.append({**row, "book": sid, "symbol": symbol})
    table = pd.DataFrame(rows)
    if not table.empty:
        table = table.sort_values(["avg_lift", "wr_lift_pp"], ascending=False).reset_index(drop=True)
    return table, baseline, notables


def hp_mask(df: pd.DataFrame, condition: str, bucket: str) -> np.ndarray:
    col = COND_COL.get(condition)
    if col is None or col not in df.columns:
        return np.zeros(len(df), dtype=bool)
    return df[col].astype(str) == str(bucket)


def _split_holdout(df: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
    return df[df["entry_ts"] < REFRESH_START].copy(), df[df["entry_ts"] >= REFRESH_START].copy()


def run_width_study(df: pd.DataFrame, hub: Path) -> Dict[str, object]:
    hub.mkdir(parents=True, exist_ok=True)
    boards = {}
    for col in ("width_usd_q", "width_atr_q", "width_pct_q", "width_atr_q_causal", "width_vs_med"):
        board = _bucket_board(df, col)
        board.to_csv(hub / ("%s.csv" % col), index=False)
        boards[col] = board
    pre, post = _split_holdout(df)
    hold_rows = []
    for split_name, split in (("pre_2024", pre), ("holdout_2024", post), ("full", df)):
        if split.empty:
            continue
        for col in ("width_atr_q_causal", "width_vs_med", "width_pct_q"):
            b = _bucket_board(split, col)
            if b.empty:
                continue
            b["split"] = split_name
            b["condition"] = col
            hold_rows.append(b)
    hold = pd.concat(hold_rows, ignore_index=True) if hold_rows else pd.DataFrame()
    hold.to_csv(hub / "holdout_boards.csv", index=False)
    rho_r, n_r = _spearman(df["width_atr"], df["r_mult"])
    groups = [
        df.loc[df["width_atr_q_causal"] == q, "r_mult"].dropna().to_numpy()
        for q in ("cwatr1", "cwatr2", "cwatr3", "cwatr4")
    ]
    h_stat, h_p = _kruskal(groups)
    summary = {
        "spearman_width_atr_vs_r": rho_r,
        "spearman_width_atr_vs_net": _spearman(df["width_atr"], df["net_usd"])[0],
        "spearman_width_atr_vs_win": _spearman(df["width_atr"], df["win"].astype(float))[0],
        "spearman_width_atr_vs_tp": _spearman(df["width_atr"], df["hit_tp"].astype(float))[0],
        "n": n_r,
        "kruskal_r_h": h_stat,
        "kruskal_r_p": h_p,
        "median_width": float(df["rng_width"].median()),
        "median_width_atr": float(df["width_atr"].median()),
    }
    (hub / "stats.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return {"boards": boards, "hold": hold, "stats": summary}


def _race_board(ranges: pd.DataFrame, mask: pd.Series, race_col: str) -> Dict[str, float]:
    g = ranges.loc[mask]
    n = int(len(g))
    tp = int((g[race_col] == "tp").sum())
    sl = int((g[race_col] == "sl").sum())
    timeout = int((g[race_col] == "timeout").sum())
    resolved = tp + sl
    return {
        "n": n,
        "tp": tp,
        "sl": sl,
        "timeout": timeout,
        "resolved": resolved,
        "tp_before_sl": (tp / resolved) if resolved else float("nan"),
    }


def run_overlap_study(df: pd.DataFrame, ranges: pd.DataFrame, hub: Path) -> Dict[str, object]:
    hub.mkdir(parents=True, exist_ok=True)
    for col in ("overlap_flag", "overlap_type"):
        _bucket_board(df, col).to_csv(hub / ("trades_%s.csv" % col), index=False)
    traded_ranges = set(df["range_seq"].dropna().astype(int).tolist())
    rng = ranges.copy()
    rng["traded"] = rng["range_seq"].isin(traded_ranges)
    close_broke = rng["first_break_side"].isin(["long", "short"])
    overlap = rng["overlapped"].fillna(False).astype(bool)
    boards = []
    for label, mask in (
        ("all_close_breaks", close_broke),
        ("overlap_close_breaks", close_broke & overlap),
        ("no_overlap_close_breaks", close_broke & ~overlap & rng["overlap_type"].ne("overlap_na")),
        ("traded_close_breaks", close_broke & rng["traded"]),
        ("overlap_traded", close_broke & overlap & rng["traded"]),
        ("no_overlap_traded", close_broke & ~overlap & rng["traded"]),
    ):
        rec = _race_board(rng, mask, "close_break_race")
        rec["slice"] = label
        boards.append(rec)
    race = pd.DataFrame(boards)
    race.to_csv(hub / "breakout_path_race.csv", index=False)

    def _cmp(a: pd.DataFrame, b: pd.DataFrame) -> Dict[str, float]:
        if a.empty or b.empty:
            return {
                "n_a": int(len(a)),
                "n_b": int(len(b)),
                "tp_before_sl_a": float("nan"),
                "tp_before_sl_b": float("nan"),
                "z": float("nan"),
                "wr_a": float("nan"),
                "wr_b": float("nan"),
                "avg_a": float("nan"),
                "avg_b": float("nan"),
            }
        ra = a[a["resolved"]]
        rb = b[b["resolved"]]
        return {
            "n_a": int(len(a)),
            "n_b": int(len(b)),
            "tp_before_sl_a": float(ra["hit_tp"].mean()) if len(ra) else float("nan"),
            "tp_before_sl_b": float(rb["hit_tp"].mean()) if len(rb) else float("nan"),
            "z": _two_prop_z(int(ra["hit_tp"].sum()), int(len(ra)), int(rb["hit_tp"].sum()), int(len(rb))),
            "wr_a": float((a["net_usd"] > 0).mean()),
            "wr_b": float((b["net_usd"] > 0).mean()),
            "avg_a": float(a["net_usd"].mean()),
            "avg_b": float(b["net_usd"].mean()),
        }

    ov = df[df["overlap_flag"] == "overlap"]
    nov = df[df["overlap_flag"] == "no_overlap"]
    pre, post = _split_holdout(df)
    ov_r = race[race["slice"] == "overlap_close_breaks"].iloc[0]
    nv_r = race[race["slice"] == "no_overlap_close_breaks"].iloc[0]
    stats = {
        "full_trades": _cmp(ov, nov),
        "pre_2024": _cmp(pre[pre["overlap_flag"] == "overlap"], pre[pre["overlap_flag"] == "no_overlap"]),
        "holdout_2024": _cmp(post[post["overlap_flag"] == "overlap"], post[post["overlap_flag"] == "no_overlap"]),
        "overlap_share": float((df["overlap_flag"] == "overlap").mean()) if len(df) else 0.0,
        "n_ranges": int(len(ranges)),
        "path_close": {
            "tp_before_sl_overlap": float(ov_r["tp_before_sl"]),
            "tp_before_sl_no_overlap": float(nv_r["tp_before_sl"]),
            "z": _two_prop_z(int(ov_r["tp"]), int(ov_r["resolved"]), int(nv_r["tp"]), int(nv_r["resolved"])),
        },
    }
    (hub / "stats.json").write_text(json.dumps(stats, indent=2, default=str) + "\n", encoding="utf-8")
    return {"stats": stats, "race": race}


def run_overlay(ann: pd.DataFrame, notables: pd.DataFrame, min_n: int, hub: Path) -> pd.DataFrame:
    hub.mkdir(parents=True, exist_ok=True)
    hits = notables[notables["n"] >= min_n].head(16).reset_index(drop=True) if not notables.empty else notables
    extra = pd.DataFrame(
        [
            {"condition": "Range overlap vs prior P75", "bucket": "overlap", "n": int((ann["overlap_flag"] == "overlap").sum())},
            {"condition": "Range overlap vs prior P75", "bucket": "no_overlap", "n": int((ann["overlap_flag"] == "no_overlap").sum())},
            {"condition": "Range width vs expanding median", "bucket": "width_le_med", "n": int((ann["width_vs_med"] == "width_le_med").sum())},
            {"condition": "Range width vs expanding median", "bucket": "width_gt_med", "n": int((ann["width_vs_med"] == "width_gt_med").sum())},
            {"condition": "Range width/ATR causal quartile", "bucket": "cwatr1", "n": int((ann["width_atr_q_causal"] == "cwatr1").sum())},
            {"condition": "Range width/ATR causal quartile", "bucket": "cwatr4", "n": int((ann["width_atr_q_causal"] == "cwatr4").sum())},
        ]
    )
    hits = pd.concat([hits, extra], ignore_index=True).drop_duplicates(["condition", "bucket"])
    hits.to_csv(hub / "candidates.csv", index=False)
    policies = [("baseline", 1.0), ("filter", 0.0), ("size_1.25", 1.25), ("size_1.5", 1.5)]
    rows = []
    pre, post = _split_holdout(ann)
    splits = [("full", ann), ("pre_2024", pre), ("holdout_2024", post)]
    for _, hit in hits.iterrows():
        cond = str(hit["condition"])
        bucket = str(hit["bucket"])
        causal = (
            "live_ready"
            if cond in CAUSAL_LIVE_READY
            else ("needs_rolling_proxy" if cond in NEEDS_LIVE_PROXY else "unknown")
        )
        for split_name, split_df in splits:
            if split_df.empty:
                continue
            base = score_nets(split_df["net_usd"].to_numpy(float), label="baseline")
            mask = hp_mask(split_df, cond, bucket)
            for policy, mult in policies:
                nets = (
                    split_df["net_usd"].to_numpy(float)
                    if policy == "baseline"
                    else apply_policy(split_df, mask, policy=policy, size_mult=float(mult))
                )
                sc = score_nets(nets, label=policy)
                rows.append(
                    {
                        "condition": cond,
                        "bucket": bucket,
                        "causal": causal,
                        "split": split_name,
                        "policy": policy,
                        "hp_n": int(mask.sum()),
                        "hp_frac": float(mask.mean()) if len(mask) else 0.0,
                        "base_n": base["n"],
                        "base_net": base["net"],
                        "base_ns": base["ns"],
                        "net": sc["net"],
                        "ns": sc["ns"],
                        "stress": sc["stress"],
                        "delta_net": sc["net"] - base["net"],
                        "delta_ns": sc["ns"] - base["ns"],
                    }
                )
    results = pd.DataFrame(rows)
    results.to_csv(hub / "overlay_results.csv", index=False)
    if results.empty:
        return results
    ranked = results[(results["split"] == "full") & (results["policy"] != "baseline")].sort_values(
        ["delta_ns", "delta_net"], ascending=False
    )
    ranked.to_csv(hub / "ranked_full.csv", index=False)
    return ranked


def _policy_delta_ns(df: pd.DataFrame, mask: np.ndarray, policy: str, size_mult: float) -> float:
    base = score_nets(df["net_usd"].to_numpy(float))
    nets = apply_policy(df, mask, policy=policy, size_mult=size_mult)
    return float(score_nets(nets)["ns"] - base["ns"])


def run_nulls(ann: pd.DataFrame, ranked: pd.DataFrame, hub: Path, smoke: bool = False) -> pd.DataFrame:
    hub.mkdir(parents=True, exist_ok=True)
    pairs: List[Tuple[str, str, str, float]] = [
        ("Range overlap vs prior P75", "overlap", "filter", 0.0),
        ("Range overlap vs prior P75", "overlap", "size_1.25", 1.25),
        ("Range width vs expanding median", "width_gt_med", "filter", 0.0),
        ("Range width vs expanding median", "width_le_med", "filter", 0.0),
        ("Range width/ATR causal quartile", "cwatr1", "filter", 0.0),
        ("Range width/ATR causal quartile", "cwatr4", "filter", 0.0),
    ]
    if ranked is not None and not ranked.empty:
        size = ranked[(ranked["policy"].astype(str).str.startswith("size_")) & (ranked["delta_ns"] > 0)]
        size = size.sort_values(["delta_ns", "delta_net"], ascending=False)
        for _, r in size.iterrows():
            key = (str(r["condition"]), str(r["bucket"]), "size_1.25", 1.25)
            if key not in pairs:
                pairs.append(key)
            if len(pairs) >= (8 if smoke else 12):
                break
    n_shift = 99 if smoke else 399
    n_placebo = 200 if smoke else 800
    rng = np.random.default_rng(20261221)
    rows = []
    n = len(ann)
    years = ann["year"].to_numpy()
    for cond, bucket, policy, mult in pairs:
        mask = hp_mask(ann, cond, bucket)
        hp_n = int(mask.sum())
        if hp_n < 12 or hp_n > n - 12:
            continue
        obs = _policy_delta_ns(ann, mask, policy, mult)
        shift_ge = 0
        step = max(1, n // n_shift)
        for k in range(1, n_shift + 1):
            rolled = np.roll(mask, int(k * step))
            if _policy_delta_ns(ann, rolled, policy, mult) >= obs - 1e-12:
                shift_ge += 1
        p_shift = (1.0 + shift_ge) / (1.0 + n_shift)
        placebo_ge = 0
        idx_by_year = {y: np.flatnonzero(years == y) for y in np.unique(years)}
        hp_year_counts = {y: int(mask[years == y].sum()) for y in idx_by_year}
        for _ in range(n_placebo):
            fake = np.zeros(n, dtype=bool)
            for y, ix in idx_by_year.items():
                k = min(hp_year_counts[y], len(ix))
                if k <= 0:
                    continue
                fake[rng.choice(ix, size=k, replace=False)] = True
            if _policy_delta_ns(ann, fake, policy, mult) >= obs - 1e-12:
                placebo_ge += 1
        p_placebo = (1.0 + placebo_ge) / (1.0 + n_placebo)
        decision = "keep_research"
        if obs > 0 and p_shift <= 0.05 and p_placebo <= 0.05:
            decision = "null_pass"
        elif obs <= 0:
            decision = "no_lift"
        rows.append(
            {
                "condition": cond,
                "bucket": bucket,
                "policy": policy,
                "hp_n": hp_n,
                "hp_frac": hp_n / n,
                "delta_ns": obs,
                "p_shift": p_shift,
                "p_placebo": p_placebo,
                "decision": decision,
            }
        )
        _progress(
            "    NULL %s=%s %s ΔN/S=%+.3f p_shift=%.3f p_placebo=%.3f %s"
            % (cond, bucket, policy, obs, p_shift, p_placebo, decision)
        )
    out = pd.DataFrame(rows)
    out.to_csv(hub / "pair_decisions.csv", index=False)
    return out


def _holdout_overlay_ok(overlay: pd.DataFrame, cond: str, bucket: str, policy: str) -> Optional[bool]:
    if overlay is None or overlay.empty:
        return None
    rows = overlay[
        (overlay["condition"] == cond)
        & (overlay["bucket"] == bucket)
        & (overlay["policy"] == policy)
        & (overlay["split"] == "holdout_2024")
    ]
    if rows.empty:
        return None
    return bool(float(rows.iloc[0]["delta_ns"]) > 0 and float(rows.iloc[0]["delta_net"]) > 0)


def write_book_report(
    *,
    hub: Path,
    sid: str,
    role: str,
    symbol: str,
    sides: str,
    cap_tag: str,
    metrics: dict,
    ann: pd.DataFrame,
    notables: pd.DataFrame,
    ranked: pd.DataFrame,
    overlay: pd.DataFrame,
    width: Dict[str, object],
    overlap: Dict[str, object],
    nulls: pd.DataFrame,
    match_rate: float,
) -> Dict[str, object]:
    sc = score_nets(ann["net_usd"].to_numpy(float))
    wstats = width["stats"]
    ostats = overlap["stats"]
    full_cmp = ostats["full_trades"]
    hold_cmp = ostats["holdout_2024"]
    path = ostats["path_close"]
    stance = "retain_baseline"
    lines = [
        "# %s hourly P75 %s %s %s — HA mill" % (symbol, role, sides, cap_tag),
        "",
        "Book `%s`. Engine+PaperBroker campaign tape, fee $1.50/unit." % sid,
        "Features are entry-asof. Range width / overlap come from the causal hourly P75 reconstruction.",
        "Holdout is frozen at **2024-01-01**. Diagnostic only — not a promotion gate.",
        "",
        "## Baseline",
        "",
        "| Tape | n | WR | net | closed N/S | MTM N/S | MTM stress | TP | SL | flatten |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        "| mill | %d | %.1f%% | %s | %.2f | %.2f | %s | %d | %d | %d |"
        % (
            int(len(ann)),
            100.0 * float((ann["net_usd"] > 0).mean()),
            _fmt_money(float(ann["net_usd"].sum())),
            float(sc["ns"]),
            float(metrics.get("ns", float("nan"))),
            _fmt_money(float(metrics.get("stress_dd_usd", float("nan")))),
            int(ann["hit_tp"].sum()),
            int(ann["hit_sl"].sum()),
            int(ann["flatten"].sum()),
        ),
        "",
        "Range join match vs submitted limit: **%.1f%%**." % (100.0 * match_rate),
        "",
        "## Range width vs outcome",
        "",
        "- Spearman width/ATR vs R-multiple: **%.3f** (n=%d)" % (wstats["spearman_width_atr_vs_r"], wstats["n"]),
        "- Kruskal-Wallis causal width/ATR quartiles on R: H=%.2f p≈%.3f" % (wstats["kruskal_r_h"], wstats["kruskal_r_p"]),
        "- Median width %.2f; median width/ATR %.2f" % (wstats["median_width"], wstats["median_width_atr"]),
        "",
        "### Causal width/ATR quartile",
        "",
    ]
    lines += _md_board(width["boards"]["width_atr_q_causal"])
    lines += ["", "### Expanding-median width/ATR split", ""]
    lines += _md_board(width["boards"]["width_vs_med"])
    lines += [
        "",
        "## Overlapping range initial breakouts",
        "",
        "- Overlap share of traded campaigns: **%.1f%%**" % (100.0 * ostats["overlap_share"]),
        "- Traded overlap vs no-overlap TP-before-SL: **%.1f%%** vs **%.1f%%** (z=%.2f)"
        % (
            100.0 * full_cmp["tp_before_sl_a"] if pd.notna(full_cmp["tp_before_sl_a"]) else float("nan"),
            100.0 * full_cmp["tp_before_sl_b"] if pd.notna(full_cmp["tp_before_sl_b"]) else float("nan"),
            full_cmp["z"] if pd.notna(full_cmp["z"]) else float("nan"),
        ),
        "- Holdout 2024+ TP-before-SL overlap vs no-overlap: **%.1f%%** vs **%.1f%%** (z=%.2f)"
        % (
            100.0 * hold_cmp["tp_before_sl_a"] if pd.notna(hold_cmp["tp_before_sl_a"]) else float("nan"),
            100.0 * hold_cmp["tp_before_sl_b"] if pd.notna(hold_cmp["tp_before_sl_b"]) else float("nan"),
            hold_cmp["z"] if pd.notna(hold_cmp["z"]) else float("nan"),
        ),
        "- Close-confirmed path-race overlap vs no-overlap TP-before-SL: **%.1f%%** vs **%.1f%%** (z=%.2f)"
        % (
            100.0 * path["tp_before_sl_overlap"] if pd.notna(path["tp_before_sl_overlap"]) else float("nan"),
            100.0 * path["tp_before_sl_no_overlap"] if pd.notna(path["tp_before_sl_no_overlap"]) else float("nan"),
            path["z"] if pd.notna(path["z"]) else float("nan"),
        ),
        "",
        "## HA notables (dual WR + avg lift)",
        "",
    ]
    if notables.empty:
        lines.append("_None cleared n≥%d, both lifts positive, and |z_WR|≥1.64 or avg lift ≥35%% of |baseline avg|._" % MIN_N)
    else:
        lines += [
            "| condition | bucket | n | WR | WRΔpp | avgΔ | z_WR | TP before SL |",
            "|---|---|---:|---:|---:|---:|---:|---:|",
        ]
        for _, r in notables.head(25).iterrows():
            lines.append(
                "| %s | %s | %d | %.1f%% | %+.1f | %s | %.2f | %s |"
                % (
                    r["condition"],
                    r["bucket"],
                    int(r["n"]),
                    100.0 * float(r["wr"]),
                    float(r["wr_lift_pp"]),
                    _fmt_money(float(r["avg_lift"])),
                    float(r["z_wr"]),
                    ("%.1f%%" % (100.0 * float(r["tp_before_sl"]))) if pd.notna(r.get("tp_before_sl")) else "n/a",
                )
            )
    lines += ["", "## Overlay leaders (full sample, ΔN/S)", ""]
    if ranked is None or ranked.empty:
        lines.append("_No overlay rows._")
    else:
        lines += [
            "| condition=bucket | policy | ΔN/S | Δnet | hp% | causal |",
            "|---|---|---:|---:|---:|---|",
        ]
        for _, r in ranked.head(20).iterrows():
            lines.append(
                "| %s=%s | %s | %+.2f | %s | %.0f%% | %s |"
                % (
                    r["condition"],
                    r["bucket"],
                    r["policy"],
                    float(r["delta_ns"]),
                    _fmt_money(float(r["delta_net"])),
                    100.0 * float(r["hp_frac"]),
                    r["causal"],
                )
            )
    lines += ["", "## Nulls (circular shift + year-matched same-N)", ""]
    null_pass = []
    if nulls is None or nulls.empty:
        lines.append("_No null rows._")
    else:
        lines += [
            "| condition=bucket | policy | ΔN/S | p_shift | p_placebo | decision | holdout Δnet>0 |",
            "|---|---|---:|---:|---:|---|---|",
        ]
        for _, r in nulls.iterrows():
            hold_ok = _holdout_overlay_ok(overlay, str(r["condition"]), str(r["bucket"]), str(r["policy"]))
            hold_txt = "n/a" if hold_ok is None else ("yes" if hold_ok else "no")
            if r["decision"] == "null_pass" and hold_ok:
                null_pass.append("%s=%s %s" % (r["condition"], r["bucket"], r["policy"]))
            lines.append(
                "| %s=%s | %s | %+.2f | %.3f | %.3f | %s | %s |"
                % (
                    r["condition"],
                    r["bucket"],
                    r["policy"],
                    float(r["delta_ns"]),
                    float(r["p_shift"]),
                    float(r["p_placebo"]),
                    r["decision"],
                    hold_txt,
                )
            )
    lines += [
        "",
        "## Stance",
        "",
        "- **%s**. Keep the banked `%s` book. Mill overlays stay diagnostic." % (stance, sid),
        "- Null-pass overlays that also lift 2024+ net and N/S: %s."
        % (", ".join(null_pass) if null_pass else "none"),
        "- Multiple comparisons: treat mill buckets as hypotheses.",
        "",
        "Hub: `%s`" % hub.relative_to(REPO),
        "",
    ]
    (hub / "SUMMARY.md").write_text("\n".join(lines), encoding="utf-8")
    return {
        "sid": sid,
        "role": role,
        "symbol": symbol,
        "sides": sides,
        "cap_tag": cap_tag,
        "n": int(len(ann)),
        "wr": float((ann["net_usd"] > 0).mean()),
        "net": float(ann["net_usd"].sum()),
        "closed_ns": float(sc["ns"]),
        "mtm_ns": float(metrics.get("ns", float("nan"))),
        "mtm_stress": float(metrics.get("stress_dd_usd", float("nan"))),
        "refresh_net": float(metrics.get("refresh_net_usd", float("nan"))),
        "match_rate": match_rate,
        "notables": int(len(notables)),
        "null_pass_holdout": null_pass,
        "width_rho": float(wstats["spearman_width_atr_vs_r"]),
        "overlap_z": float(full_cmp["z"]) if pd.notna(full_cmp["z"]) else float("nan"),
        "overlap_hold_z": float(hold_cmp["z"]) if pd.notna(hold_cmp["z"]) else float("nan"),
        "top_notable": None
        if notables.empty
        else {
            "condition": str(notables.iloc[0]["condition"]),
            "bucket": str(notables.iloc[0]["bucket"]),
            "n": int(notables.iloc[0]["n"]),
            "wr": float(notables.iloc[0]["wr"]),
            "avg_lift": float(notables.iloc[0]["avg_lift"]),
            "z_wr": float(notables.iloc[0]["z_wr"]),
        },
    }


def write_family_report(book_rows: List[dict], notables_all: pd.DataFrame) -> str:
    cross = []
    if not notables_all.empty:
        grp = notables_all.groupby(["condition", "bucket"], as_index=False).agg(
            books=("book", "nunique"),
            n=("n", "sum"),
            mean_wr_lift=("wr_lift_pp", "mean"),
            mean_avg_lift=("avg_lift", "mean"),
        )
        cross = grp[grp["books"] >= 2].sort_values(["books", "mean_avg_lift"], ascending=False)
        cross.to_csv(HUB / "cross_book_notables.csv", index=False)
    lines = [
        "# Hourly P75 retest-limit futures — HA conditions mill",
        "",
        "Best row per instrument plus both-sides unlimited raw books.",
        "Engine+PaperBroker tapes from `live/state/hourly_p75_retest_limit_futures/`.",
        "Fee $1.50/unit. Features entry-asof. Holdout frozen at **2024-01-01**.",
        "DSR `%s`. Diagnostic only — not a promotion gate." % DSR,
        "",
        "## Books",
        "",
        "| Role | Symbol | Sides | Cap | n | WR | net | closed N/S | MTM N/S | Refresh net | match | notables |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in book_rows:
        lines.append(
            "| %s | %s | %s | %s | %d | %.1f%% | %s | %.2f | %.2f | %s | %.1f%% | %d |"
            % (
                r["role"],
                r["symbol"],
                r["sides"],
                r["cap_tag"],
                r["n"],
                100.0 * r["wr"],
                _fmt_money(r["net"]),
                r["closed_ns"],
                r["mtm_ns"],
                _fmt_money(r["refresh_net"]),
                100.0 * r["match_rate"],
                r["notables"],
            )
        )
    lines += ["", "## Cross-book notables (same condition/bucket on ≥2 books)", ""]
    if not isinstance(cross, pd.DataFrame) or cross.empty:
        lines.append("_No condition/bucket cleared the notable bar on two or more books._")
    else:
        lines += [
            "| condition | bucket | books | n | mean WRΔpp | mean avgΔ |",
            "|---|---|---:|---:|---:|---:|",
        ]
        for _, r in cross.head(25).iterrows():
            lines.append(
                "| %s | %s | %d | %d | %+.1f | %s |"
                % (
                    r["condition"],
                    r["bucket"],
                    int(r["books"]),
                    int(r["n"]),
                    float(r["mean_wr_lift"]),
                    _fmt_money(float(r["mean_avg_lift"])),
                )
            )
    lines += ["", "## Per-book top notable and holdout-surviving null passes", ""]
    any_hold = False
    for r in book_rows:
        top = r["top_notable"]
        top_txt = "none"
        if top:
            top_txt = "%s=%s n=%d WR=%.0f%% avgΔ=%s z=%.2f" % (
                top["condition"],
                top["bucket"],
                top["n"],
                100.0 * top["wr"],
                _fmt_money(top["avg_lift"]),
                top["z_wr"],
            )
        passes = r["null_pass_holdout"]
        if passes:
            any_hold = True
        lines.append(
            "- **%s %s %s %s**: top %s. Holdout+null pass: %s. Width/ATR vs R ρ=%.3f. Overlap z full/holdout %.2f / %.2f."
            % (
                r["symbol"],
                r["role"],
                r["sides"],
                r["cap_tag"],
                top_txt,
                ", ".join(passes) if passes else "none",
                r["width_rho"],
                r["overlap_z"],
                r["overlap_hold_z"],
            )
        )
    stance = "retain_baseline"
    lines += [
        "",
        "## Stance",
        "",
        "- **%s**. Keep the banked hourly P75 futures books. Daily P75 futures remain the reference family." % stance,
        "- Holdout-surviving null-pass overlays: %s." % ("present; research candidates only" if any_hold else "none"),
        "- Multiple comparisons: treat mill buckets as hypotheses. Do not promote a filter from this mill alone.",
        "- No demo change.",
        "",
        "Hub: `live/state/hourly_p75_retest_limit_futures_ha_conditions/`",
        "",
    ]
    text = "\n".join(lines)
    (HUB / "SUMMARY.md").write_text(text, encoding="utf-8")
    email = [
        "potions: hourly P75 futures HA mill complete",
        "",
        "Hub: live/state/hourly_p75_retest_limit_futures_ha_conditions/",
        "Books: best + raw (both unlim) on NQ MNQ ES MES YM MYM",
        "DSR: %s" % DSR,
        "Holdout: 2024-01-01",
        "",
    ]
    for r in book_rows:
        email.append(
            "%s %s %s %s: n=%d net=%s closed N/S=%.2f MTM N/S=%.2f notables=%d holdout+null=%s"
            % (
                r["symbol"],
                r["role"],
                r["sides"],
                r["cap_tag"],
                r["n"],
                _fmt_money(r["net"]),
                r["closed_ns"],
                r["mtm_ns"],
                r["notables"],
                ",".join(r["null_pass_holdout"]) if r["null_pass_holdout"] else "none",
            )
        )
    email += [
        "",
        "Stance: retain_baseline. Research only. Daily P75 futures remain the reference.",
        "No demo change.",
    ]
    (HUB / "EMAIL.txt").write_text("\n".join(email) + "\n", encoding="utf-8")
    return stance


def run_book(
    symbol: str,
    role: str,
    sides: str,
    cap_tag: str,
    hourly: pd.DataFrame,
    p75: pd.DataFrame,
    ranges: pd.DataFrame,
    feats: Dict[str, pd.DataFrame],
    tick: float,
    smoke: bool,
    min_n: int,
) -> Tuple[dict, pd.DataFrame]:
    sid = _sid(symbol, sides, cap_tag)
    hub = HUB / "books" / sid
    hub.mkdir(parents=True, exist_ok=True)
    metrics = json.loads((SOURCE / "states" / sid / "metrics.json").read_text(encoding="utf-8"))
    _progress("BOOK %s %s" % (role, sid))
    camp = load_campaigns(symbol, sid)
    joined = join_ranges(camp, ranges, p75, tick, float(POINT_VALUES[symbol]))
    match_rate = float(joined["range_matched"].mean()) if len(joined) else 0.0
    _progress("  campaigns=%d range match=%.1f%%" % (len(joined), 100.0 * match_rate))
    ann = annotate_campaigns(joined, feats)
    ann = add_native_features(ann)
    if smoke:
        ann = ann.iloc[:180].copy()
    ann.to_csv(hub / "campaigns.csv", index=False)
    table, baseline, notables_list = profile_extended(ann, min_n=min_n if not smoke else 12, sid=sid, symbol=symbol)
    table.to_csv(hub / "buckets.csv", index=False)
    notables = pd.DataFrame(notables_list)
    if not notables.empty:
        notables = notables.sort_values(["avg_lift", "wr_lift_pp"], ascending=False).reset_index(drop=True)
    notables.to_csv(hub / "notables.csv", index=False)
    (hub / "baseline.json").write_text(json.dumps(baseline, indent=2) + "\n", encoding="utf-8")
    width = run_width_study(ann, hub / "width")
    overlap = run_overlap_study(ann, ranges, hub / "overlap")
    ranked = run_overlay(ann, notables, min_n=min_n if not smoke else 12, hub=hub / "overlay")
    overlay = pd.read_csv(hub / "overlay" / "overlay_results.csv") if (hub / "overlay" / "overlay_results.csv").exists() else pd.DataFrame()
    nulls = run_nulls(ann, ranked, hub / "nulls", smoke=smoke)
    rec = write_book_report(
        hub=hub,
        sid=sid,
        role=role,
        symbol=symbol,
        sides=sides,
        cap_tag=cap_tag,
        metrics=metrics,
        ann=ann,
        notables=notables,
        ranked=ranked,
        overlay=overlay,
        width=width,
        overlap=overlap,
        nulls=nulls,
        match_rate=match_rate,
    )
    return rec, notables


def run(*, email: bool, smoke: bool, min_n: int, books: Optional[Sequence[str]] = None) -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    rid = begin_run(
        run_class="ha",
        variant_slug="hourly_p75_retest_limit_futures_ha_conditions",
        instrument="FUTURES",
        hub_path=str(HUB.relative_to(REPO)),
        dsr_trial_id=DSR,
        notes="HA mill best+raw hourly P75 futures",
        meta={"min_n": min_n, "refresh": str(REFRESH_START.date()), "smoke": smoke},
    )
    try:
        if email:
            send_email(
                subject="potions: hourly P75 futures HA mill started",
                body="Hub: live/state/hourly_p75_retest_limit_futures_ha_conditions/\nBooks: best+raw\nDSR: %s\n" % DSR,
            )
        selected = BOOKS
        if books:
            want = {b.strip().upper() for b in books}
            selected = [row for row in BOOKS if row[0] in want]
        book_rows = []
        notables_all = []
        cache_sym: Dict[str, tuple] = {}
        for symbol, role, sides, cap_tag in selected:
            if symbol not in cache_sym:
                _progress("LOAD %s hourly P75 + features" % symbol)
                hourly, src = load_hourly_frame(symbol)
                tick = float(UNIVERSE_MAP[symbol][1])
                p75, ranges = reconstruct_ranges(hourly, tick)
                feats = build_feature_frames(symbol, hourly)
                ranges.to_csv(HUB / ("%s_ranges.csv" % symbol.lower()), index=False)
                _progress("  bars=%d ranges=%d source=%s" % (len(hourly), len(ranges), src))
                cache_sym[symbol] = (hourly, p75, ranges, feats, tick)
            hourly, p75, ranges, feats, tick = cache_sym[symbol]
            rec, notables = run_book(
                symbol, role, sides, cap_tag, hourly, p75, ranges, feats, tick, smoke, min_n
            )
            book_rows.append(rec)
            if not notables.empty:
                notables_all.append(notables)
        all_notables = pd.concat(notables_all, ignore_index=True) if notables_all else pd.DataFrame()
        if not all_notables.empty:
            all_notables.to_csv(HUB / "notables.csv", index=False)
        stance = write_family_report(book_rows, all_notables)
        nets = [r["net"] for r in book_rows]
        complete_run(
            rid,
            net_usd=float(sum(nets)) if nets else 0.0,
            trades=int(sum(r["n"] for r in book_rows)),
            notes="HA mill stance=%s books=%d" % (stance, len(book_rows)),
            meta={"stance": stance, "books": [r["sid"] for r in book_rows]},
        )
        _mark_dsr("peek_complete")
        (HUB / "RUN_COMPLETE.json").write_text(
            json.dumps({"stance": stance, "dsr": DSR, "books": book_rows}, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        if email:
            send_email(
                subject="potions: hourly P75 futures HA mill complete",
                body=(HUB / "EMAIL.txt").read_text(encoding="utf-8"),
            )
            _progress("email sent")
        _progress("DONE stance=%s" % stance)
    except Exception:
        tb = traceback.format_exc()
        fail_run(rid, notes=tb[-1500:].replace("\n", " | "))
        _mark_dsr("peek_fail")
        (HUB / "CRASH.txt").write_text(tb, encoding="utf-8")
        if email:
            send_email(
                subject="potions: hourly P75 futures HA mill CRASH",
                body="Hub: live/state/hourly_p75_retest_limit_futures_ha_conditions/\n\n%s" % tb[-2500:],
            )
        raise


def main(argv: Optional[Sequence[str]] = None) -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--email", action="store_true")
    p.add_argument("--smoke", action="store_true")
    p.add_argument("--min-n", type=int, default=MIN_N)
    p.add_argument("--markets", default="", help="Comma-separated symbols")
    args = p.parse_args(argv)
    markets = [s.strip() for s in args.markets.split(",") if s.strip()] or None
    run(email=bool(args.email), smoke=bool(args.smoke), min_n=int(args.min_n), books=markets)


if __name__ == "__main__":
    main()
