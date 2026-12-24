"""HA mill for XAUUSD hourly P75 retest-limit both cap1.

Book: ``xauusd_all_year_S_0_1_0_both_cap1``
Source: ``live/state/hourly_p75_retest_limit_fx_cfd_metals``

Pipeline (diagnostic; not a promotion gate):

1. Reconstruct causal hourly P75 ranges on the same 1h tape as the Engine replay
2. Join campaign tape to calendar / HTF / 5m / range-width / overlap features
3. Profile bucket lift, then filter / 1.25× / 1.5× overlays
4. Dedicated width and overlapping-range initial-breakout TP-before-SL studies
5. Holdout (frozen 2024-01-01), circular-shift and same-N placebos

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.xauusd_hourly_p75_ha_conditions --email
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .daily_p75_gbpusd_year_chart_pack import replay_causal_p75
from .hourly_p75_retest_limit_fx_cfd_metals import load_hourly_frame
from .intraday_condition_overlay import apply_policy, score_nets
from .intraday_condition_profile import (
    annotate_campaigns,
    build_feature_frames,
    profile_book,
    summarize_bucket,
)
from .hp_catalog.features import annotate_catalog, extend_condition_cols
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
SID = "xauusd_all_year_S_0_1_0_both_cap1"
SOURCE = REPO / "live" / "state" / "hourly_p75_retest_limit_fx_cfd_metals"
STATE = SOURCE / "states" / SID
UNIT_FILLS = SOURCE / "audits" / SID / SID / "unit_fills.csv"
HUB = REPO / "live" / "state" / "xauusd_hourly_p75_ha_conditions"
PROFILE_HUB = HUB / "profile"
OVERLAY_HUB = HUB / "overlay"
WIDTH_HUB = HUB / "width"
OVERLAP_HUB = HUB / "overlap"
NULLS_HUB = HUB / "nulls"
NY = "America/New_York"
POINT_VALUE = 100.0
FEE_SIDE = 7.0
MIN_N = 40
REFRESH_START = pd.Timestamp("2024-01-01", tz=NY)
DSR = "TRL-XAUUSD-HOURLY-P75-HA-202612210836"
DSR_PATH = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
EVENT_CAL = REPO / "data" / "validation" / "us_macro_event_calendar_2010_2026.csv"
TICK = 0.05

HA_CONDITIONS: List[Tuple[str, str]] = [
    ("dow", "Day of week"),
    ("week_of_month", "Week of month"),
    ("month_name", "Entry month"),
    ("hour_ny", "Entry hour (NY)"),
    ("session", "Session"),
    ("side", "Side"),
    ("ma5_align", "5m MA vs trade"),
    ("ma5_cross_align", "5m MA cross vs trade"),
    ("rsi_bucket", "Hourly RSI bucket"),
    ("rsi_align", "Hourly RSI vs trade"),
    ("obv_align", "Hourly OBV vs trade"),
    ("atr_q", "ATR14 quartile"),
    ("atr_q_causal", "ATR14 causal quartile"),
    ("day_half_align", "Prior-day range half"),
    ("week_half_align", "Prior-week range half"),
    ("month_half_align", "Prior-month range half"),
    ("st_align", "Hourly ST vs trade"),
    ("prior_outcome", "Prior campaign outcome"),
    ("macro_day", "Macro event day"),
    ("width_usd_q", "Range width USD quartile"),
    ("width_atr_q", "Range width/ATR quartile"),
    ("width_pct_q", "Range width/price quartile"),
    ("width_atr_q_causal", "Range width/ATR causal quartile"),
    ("width_vs_med", "Range width vs expanding median"),
    ("overlap_flag", "Range overlap vs prior P75"),
    ("overlap_type", "Range overlap type"),
    ("hours_to_break_q", "Hours range-to-break quartile"),
    ("retest_delay_q", "Hours break-to-fill quartile"),
]
HA_CONDITIONS = extend_condition_cols(HA_CONDITIONS)

COND_COL = {title: col for col, title in HA_CONDITIONS}
CAUSAL_LIVE_READY = {
    "Day of week",
    "Week of month",
    "Entry month",
    "Entry hour (NY)",
    "Session",
    "Side",
    "5m MA vs trade",
    "5m MA cross vs trade",
    "Hourly RSI bucket",
    "Hourly RSI vs trade",
    "Hourly OBV vs trade",
    "Prior-day range half",
    "Prior-week range half",
    "Prior-month range half",
    "Hourly ST vs trade",
    "Prior campaign outcome",
    "Macro event day",
    "Range overlap vs prior P75",
    "Range overlap type",
    "Range width vs expanding median",
    "Range width/ATR causal quartile",
    "ATR14 causal quartile",
    "Hours range-to-break quartile",
    "Hours break-to-fill quartile",
} | {title for _col, title in HA_CONDITIONS if title.startswith("Catalog ") or title.startswith("Entry ")}
NEEDS_LIVE_PROXY = {
    "ATR14 quartile",
    "Range width USD quartile",
    "Range width/ATR quartile",
    "Range width/price quartile",
}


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


def load_campaigns() -> pd.DataFrame:
    if UNIT_FILLS.exists():
        units = pd.read_csv(UNIT_FILLS)
        rows = []
        for rec in units.itertuples(index=False):
            side = "long" if str(rec.direction).lower().startswith("l") else "short"
            rows.append(
                {
                    "book": SID,
                    "family": "hourly_p75_retest_limit",
                    "symbol": "XAUUSD",
                    "trade_id": str(rec.trade_id),
                    "side": side,
                    "entry_ts": _to_ny(rec.entry_ts),
                    "exit_ts": _to_ny(rec.exit_ts),
                    "entry_price": float(rec.entry_price),
                    "exit_price": float(rec.exit_price),
                    "exit_reason": str(rec.exit_reason),
                    "net_usd": float(rec.usd),
                    "points": float(rec.points),
                }
            )
        out = pd.DataFrame(rows)
    else:
        fills = pd.read_csv(STATE / "fills.csv")
        fills["ts"] = pd.to_datetime(fills["ts"], utc=True).dt.tz_convert(NY)
        rows = []
        for trade_id, group in fills.sort_values("ts").groupby("trade_id"):
            entries = group[group["reason"].astype(str) == "entry"]
            exits = group[group["reason"].astype(str) != "entry"]
            if entries.empty or exits.empty:
                continue
            entry = entries.iloc[0]
            exit_row = exits.iloc[-1]
            side = "long" if str(entry["side"]).lower() == "buy" else "short"
            entry_px = float(entry["price"])
            exit_px = float(exit_row["price"])
            pts = (exit_px - entry_px) if side == "long" else (entry_px - exit_px)
            rows.append(
                {
                    "book": SID,
                    "family": "hourly_p75_retest_limit",
                    "symbol": "XAUUSD",
                    "trade_id": str(trade_id),
                    "side": side,
                    "entry_ts": pd.Timestamp(entry["ts"]),
                    "exit_ts": pd.Timestamp(exit_row["ts"]),
                    "entry_price": entry_px,
                    "exit_price": exit_px,
                    "exit_reason": str(exit_row["reason"]),
                    "net_usd": pts * POINT_VALUE,
                    "points": pts,
                }
            )
        out = pd.DataFrame(rows)
    out = out.sort_values("entry_ts").reset_index(drop=True)
    out["win"] = out["net_usd"] > 0
    out["hit_tp"] = out["exit_reason"].astype(str).eq("tp2")
    out["hit_sl"] = out["exit_reason"].astype(str).eq("stop")
    out["flatten"] = out["exit_reason"].astype(str).eq("close")
    out["resolved"] = out["hit_tp"] | out["hit_sl"]
    out["net_fee7"] = out["net_usd"] - (2.0 * FEE_SIDE)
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
    intents = pd.read_csv(STATE / "order_intents.csv")
    entries = intents[intents["bracket_role"].astype(str) == "entry"][
        ["trade_id", "live_after_ts", "limit_price", "bracket_stop_price"]
    ].copy()
    entries["live_after_ts"] = pd.to_datetime(entries["live_after_ts"], utc=True).dt.tz_convert(NY)
    entries["limit_price"] = pd.to_numeric(entries["limit_price"], errors="coerce")
    entries["bracket_stop_price"] = pd.to_numeric(entries["bracket_stop_price"], errors="coerce")
    out = out.merge(entries, on="trade_id", how="left")
    return out


def _quartile_labels(series: pd.Series, prefix: str) -> pd.Series:
    s = pd.to_numeric(series, errors="coerce")
    if s.notna().sum() < 20:
        return pd.Series(["%s_na" % prefix] * len(series), index=series.index)
    try:
        q = pd.qcut(s, 4, labels=["%s1" % prefix, "%s2" % prefix, "%s3" % prefix, "%s4" % prefix], duplicates="drop")
        return q.astype(str).replace("nan", "%s_na" % prefix)
    except ValueError:
        return pd.Series(["%s_na" % prefix] * len(series), index=series.index)


def _causal_quartile(values: Sequence[float], prefix: str, min_hist: int = 40) -> List[str]:
    hist: List[float] = []
    out: List[str] = []
    for v in values:
        if v is None or (isinstance(v, float) and not math.isfinite(v)) or len(hist) < min_hist:
            out.append("%s_warmup" % prefix)
        else:
            cuts = np.quantile(np.asarray(hist, dtype=float), [0.25, 0.50, 0.75])
            idx = int(np.searchsorted(cuts, float(v), side="right"))
            out.append("%s%d" % (prefix, idx + 1))
        if v is not None and math.isfinite(float(v)):
            hist.append(float(v))
    return out


def _causal_median_flag(values: Sequence[float], min_hist: int = 40) -> List[str]:
    hist: List[float] = []
    out: List[str] = []
    for v in values:
        if v is None or (isinstance(v, float) and not math.isfinite(v)) or len(hist) < min_hist:
            out.append("width_med_warmup")
        else:
            med = float(np.median(hist))
            out.append("width_le_med" if float(v) <= med else "width_gt_med")
        if v is not None and math.isfinite(float(v)):
            hist.append(float(v))
    return out


def _overlap_type(lo: float, hi: float, plo: float, phi: float) -> Tuple[str, float, bool]:
    if not all(math.isfinite(x) for x in (lo, hi, plo, phi)):
        return "overlap_na", float("nan"), False
    inter = max(0.0, min(hi, phi) - max(lo, plo))
    width = hi - lo
    frac = (inter / width) if width > 0 else float("nan")
    if inter <= 0:
        touch = abs(min(hi, phi) - max(lo, plo)) <= TICK
        return ("touch" if touch else "none"), 0.0, False
    nested = lo >= plo - TICK and hi <= phi + TICK
    contains = lo <= plo + TICK and hi >= phi - TICK
    if nested and contains:
        kind = "identical"
    elif nested:
        kind = "nested_in_prior"
    elif contains:
        kind = "contains_prior"
    else:
        kind = "partial"
    return kind, float(frac), True


def _path_race(
    high: np.ndarray,
    low: np.ndarray,
    start: int,
    end: int,
    side: str,
    sl: float,
    tp: float,
) -> str:
    """Walk bars [start, end). Same-bar TP+SL counts as SL (stop-first)."""
    if start >= end:
        return "no_path"
    for i in range(start, end):
        h = float(high[i])
        l = float(low[i])
        if side == "long":
            hit_sl = l <= sl
            hit_tp = h >= tp
        else:
            hit_sl = h >= sl
            hit_tp = l <= tp
        if hit_sl and hit_tp:
            return "sl"
        if hit_sl:
            return "sl"
        if hit_tp:
            return "tp"
    return "timeout"


def reconstruct_ranges(hourly: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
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
            otype, ofrac, overlapped = _overlap_type(lo, hi, prev["rng_lo"], prev["rng_hi"])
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
    ranges = pd.DataFrame(rows)
    return p75, ranges


def _session_hours(ts: pd.Series) -> pd.Series:
    return pd.to_datetime(ts)


def join_ranges(campaigns: pd.DataFrame, ranges: pd.DataFrame, p75: pd.DataFrame) -> pd.DataFrame:
    df = campaigns.copy()
    rng = ranges.sort_values("range_ts").reset_index(drop=True)
    left = df.sort_values("live_after_ts").copy()
    merged = pd.merge_asof(
        left,
        rng,
        left_on="live_after_ts",
        right_on="range_ts",
        direction="backward",
    )
    # Range must be strictly before the breakout bar: P75 bar itself does not arm.
    same_bar = merged["range_ts"].notna() & (merged["range_ts"] >= merged["live_after_ts"])
    if same_bar.any():
        # asof backward can land on equal ts; step back one range if needed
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
    # Limit vs broken edge sanity
    edge = np.where(merged["side"] == "long", merged["rng_hi"], merged["rng_lo"])
    merged["edge_gap"] = (merged["limit_price"] - edge).abs()
    merged["range_matched"] = merged["edge_gap"] <= (2.0 * TICK + 1e-9)
    merged["retest_delay_h"] = (
        (merged["entry_ts"] - merged["first_break_ts"]).dt.total_seconds() / 3600.0
    )
    merged["r_mult"] = merged["net_usd"] / (merged["rng_width"] * POINT_VALUE)
    st = pd.DataFrame(
        {
            "st_asof_ts": pd.DatetimeIndex(p75.index) + pd.Timedelta(hours=1),
            "st_trend_asof": p75["st_trend"].to_numpy(),
        }
    ).sort_values("st_asof_ts")
    merged = merged.sort_values("entry_ts")
    merged = pd.merge_asof(
        merged, st, left_on="entry_ts", right_on="st_asof_ts", direction="backward"
    )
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
    streak = []
    run = 0
    last_sign = 0
    for net in out["net_usd"].tolist():
        streak.append(run)
        sign = 1 if net > 0 else -1
        if sign == last_sign:
            run = run + sign
        else:
            run = sign
            last_sign = sign
    out["prior_streak"] = pd.Series(streak).shift(1).fillna(0).astype(int)
    macro = _load_macro_dates()
    dates = out["entry_ts"].dt.strftime("%Y-%m-%d")
    is_nfp = dates.isin(macro["NFP"])
    is_cpi = dates.isin(macro["CPI"])
    is_fomc = dates.isin(macro["FOMC"])
    out["is_nfp"] = is_nfp
    out["is_cpi"] = is_cpi
    out["is_fomc"] = is_fomc
    out["macro_day"] = np.where(
        out["year"] < 2010,
        "macro_pre2010",
        np.where(is_nfp | is_cpi | is_fomc, "macro_event", "macro_none"),
    )
    return out


def profile_extended(df: pd.DataFrame, min_n: int) -> Tuple[pd.DataFrame, Dict[str, float], List[dict]]:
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
                notables.append({**row, "book": SID, "symbol": "XAUUSD"})
    table = pd.DataFrame(rows)
    if not table.empty:
        table = table.sort_values(["avg_lift", "wr_lift_pp"], ascending=False).reset_index(drop=True)
    return table, baseline, notables


def hp_mask(df: pd.DataFrame, condition: str, bucket: str) -> np.ndarray:
    col = COND_COL.get(condition)
    if col is None or col not in df.columns:
        return np.zeros(len(df), dtype=bool)
    series = df[col]
    if col in ("hour_ny", "week_of_month"):
        return series.astype(str) == str(bucket)
    return series.astype(str) == str(bucket)


def _two_prop_z(x1: int, n1: int, x2: int, n2: int) -> float:
    if n1 <= 0 or n2 <= 0:
        return float("nan")
    p1 = x1 / n1
    p2 = x2 / n2
    p = (x1 + x2) / (n1 + n2)
    se = math.sqrt(max(p * (1 - p) * (1 / n1 + 1 / n2), 1e-12))
    return (p1 - p2) / se if se > 0 else 0.0


def _spearman(x: pd.Series, y: pd.Series) -> Tuple[float, int]:
    m = pd.concat([x, y], axis=1).dropna()
    n = int(len(m))
    if n < 8:
        return float("nan"), n
    rx = m.iloc[:, 0].rank()
    ry = m.iloc[:, 1].rank()
    return float(rx.corr(ry)), n


def _kruskal(groups: List[np.ndarray]) -> Tuple[float, float]:
    clean = [np.asarray(g, dtype=float) for g in groups if len(g) >= 5]
    if len(clean) < 2:
        return float("nan"), float("nan")
    allv = np.concatenate(clean)
    n = len(allv)
    ranks = pd.Series(allv).rank().to_numpy()
    start = 0
    h = 0.0
    for g in clean:
        r = ranks[start : start + len(g)]
        h += (r.sum() ** 2) / len(g)
        start += len(g)
    h = 12.0 / (n * (n + 1.0)) * h - 3.0 * (n + 1.0)
    # chi2 survival approx df=k-1 via Wilson-Hilferty
    df = len(clean) - 1
    if h <= 0:
        return float(h), 1.0
    z = ((h / df) ** (1.0 / 3.0) - (1.0 - 2.0 / (9.0 * df))) / math.sqrt(2.0 / (9.0 * df))
    p = 0.5 * math.erfc(z / math.sqrt(2.0))
    return float(h), float(p)


def _bucket_board(df: pd.DataFrame, col: str) -> pd.DataFrame:
    empty_cols = [
        "bucket",
        "n",
        "wr",
        "wr_lift_pp",
        "avg",
        "avg_lift",
        "net",
        "ns",
        "tp_rate",
        "sl_rate",
        "flatten_rate",
        "tp_before_sl",
        "n_resolved",
        "avg_r",
        "median_width",
        "median_width_atr",
    ]
    if df.empty or col not in df.columns:
        return pd.DataFrame(columns=empty_cols)
    rows = []
    base_wr = float((df["net_usd"] > 0).mean())
    base_avg = float(df["net_usd"].mean())
    for val, g in df.groupby(col, dropna=False):
        resolved = g[g["resolved"]]
        sc = score_nets(g["net_usd"].to_numpy(float))
        rows.append(
            {
                "bucket": str(val),
                "n": int(len(g)),
                "wr": float((g["net_usd"] > 0).mean()),
                "wr_lift_pp": 100.0 * (float((g["net_usd"] > 0).mean()) - base_wr),
                "avg": float(g["net_usd"].mean()),
                "avg_lift": float(g["net_usd"].mean()) - base_avg,
                "net": float(g["net_usd"].sum()),
                "ns": sc["ns"],
                "tp_rate": float(g["hit_tp"].mean()),
                "sl_rate": float(g["hit_sl"].mean()),
                "flatten_rate": float(g["flatten"].mean()),
                "tp_before_sl": float(resolved["hit_tp"].mean()) if len(resolved) else float("nan"),
                "n_resolved": int(len(resolved)),
                "avg_r": float(g["r_mult"].mean()),
                "median_width": float(g["rng_width"].median()),
                "median_width_atr": float(g["width_atr"].median()),
            }
        )
    if not rows:
        return pd.DataFrame(columns=empty_cols)
    return pd.DataFrame(rows).sort_values("bucket").reset_index(drop=True)


def _split_holdout(df: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
    pre = df[df["entry_ts"] < REFRESH_START].copy()
    post = df[df["entry_ts"] >= REFRESH_START].copy()
    return pre, post


def run_width_study(df: pd.DataFrame) -> Dict[str, object]:
    WIDTH_HUB.mkdir(parents=True, exist_ok=True)
    boards = {}
    for col in ("width_usd_q", "width_atr_q", "width_pct_q", "width_atr_q_causal", "width_vs_med"):
        board = _bucket_board(df, col)
        board.to_csv(WIDTH_HUB / ("%s.csv" % col), index=False)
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
    hold.to_csv(WIDTH_HUB / "holdout_boards.csv", index=False)

    rho_r, n_r = _spearman(df["width_atr"], df["r_mult"])
    rho_net, n_net = _spearman(df["width_atr"], df["net_usd"])
    rho_win, n_win = _spearman(df["width_atr"], df["win"].astype(float))
    rho_tp, n_tp = _spearman(df["width_atr"], df["hit_tp"].astype(float))
    groups = [
        df.loc[df["width_atr_q_causal"] == q, "r_mult"].dropna().to_numpy()
        for q in ("cwatr1", "cwatr2", "cwatr3", "cwatr4")
    ]
    h_stat, h_p = _kruskal(groups)
    summary = {
        "spearman_width_atr_vs_r": rho_r,
        "spearman_width_atr_vs_net": rho_net,
        "spearman_width_atr_vs_win": rho_win,
        "spearman_width_atr_vs_tp": rho_tp,
        "n": n_r,
        "kruskal_r_h": h_stat,
        "kruskal_r_p": h_p,
        "median_width": float(df["rng_width"].median()),
        "median_width_atr": float(df["width_atr"].median()),
        "p10_width": float(df["rng_width"].quantile(0.10)),
        "p90_width": float(df["rng_width"].quantile(0.90)),
    }
    (WIDTH_HUB / "stats.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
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
        "tp_rate": (tp / n) if n else float("nan"),
        "sl_rate": (sl / n) if n else float("nan"),
    }


def run_overlap_study(df: pd.DataFrame, ranges: pd.DataFrame) -> Dict[str, object]:
    OVERLAP_HUB.mkdir(parents=True, exist_ok=True)
    trade_boards = {}
    for col in ("overlap_flag", "overlap_type"):
        board = _bucket_board(df, col)
        board.to_csv(OVERLAP_HUB / ("trades_%s.csv" % col), index=False)
        trade_boards[col] = board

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
        rec["path"] = "close_break"
        boards.append(rec)
    wick_ok = rng["wick_break_side"].isin(["long", "short"])
    for label, mask in (
        ("all_wick_breaks", wick_ok),
        ("overlap_wick_breaks", wick_ok & overlap),
        ("no_overlap_wick_breaks", wick_ok & ~overlap & rng["overlap_type"].ne("overlap_na")),
    ):
        rec = _race_board(rng, mask, "wick_break_race")
        rec["slice"] = label
        rec["path"] = "wick_break"
        boards.append(rec)
    race = pd.DataFrame(boards)
    race.to_csv(OVERLAP_HUB / "breakout_path_race.csv", index=False)
    rng.to_csv(OVERLAP_HUB / "ranges.csv", index=False)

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
        z = _two_prop_z(int(ra["hit_tp"].sum()), int(len(ra)), int(rb["hit_tp"].sum()), int(len(rb)))
        return {
            "n_a": int(len(a)),
            "n_b": int(len(b)),
            "tp_before_sl_a": float(ra["hit_tp"].mean()) if len(ra) else float("nan"),
            "tp_before_sl_b": float(rb["hit_tp"].mean()) if len(rb) else float("nan"),
            "z": z,
            "wr_a": float((a["net_usd"] > 0).mean()) if len(a) else float("nan"),
            "wr_b": float((b["net_usd"] > 0).mean()) if len(b) else float("nan"),
            "avg_a": float(a["net_usd"].mean()) if len(a) else float("nan"),
            "avg_b": float(b["net_usd"].mean()) if len(b) else float("nan"),
        }

    ov = df[df["overlap_flag"] == "overlap"]
    nov = df[df["overlap_flag"] == "no_overlap"]
    pre, post = _split_holdout(df)
    stats = {
        "full_trades": _cmp(ov, nov),
        "pre_2024": _cmp(pre[pre["overlap_flag"] == "overlap"], pre[pre["overlap_flag"] == "no_overlap"]),
        "holdout_2024": _cmp(post[post["overlap_flag"] == "overlap"], post[post["overlap_flag"] == "no_overlap"]),
        "overlap_share": float((df["overlap_flag"] == "overlap").mean()),
        "n_ranges": int(len(ranges)),
        "n_close_breaks": int(close_broke.sum()),
        "n_overlap_ranges": int(overlap.sum()),
    }
    # path-race two-proportion
    ov_r = race[race["slice"] == "overlap_close_breaks"].iloc[0]
    nv_r = race[race["slice"] == "no_overlap_close_breaks"].iloc[0]
    stats["path_close"] = {
        "tp_before_sl_overlap": float(ov_r["tp_before_sl"]),
        "tp_before_sl_no_overlap": float(nv_r["tp_before_sl"]),
        "z": _two_prop_z(int(ov_r["tp"]), int(ov_r["resolved"]), int(nv_r["tp"]), int(nv_r["resolved"])),
        "overlap_resolved": int(ov_r["resolved"]),
        "no_overlap_resolved": int(nv_r["resolved"]),
    }
    (OVERLAP_HUB / "stats.json").write_text(json.dumps(stats, indent=2, default=str) + "\n", encoding="utf-8")
    return {"trade_boards": trade_boards, "race": race, "stats": stats, "ranges": rng}


def run_overlay(ann: pd.DataFrame, notables: pd.DataFrame, min_n: int) -> pd.DataFrame:
    OVERLAY_HUB.mkdir(parents=True, exist_ok=True)
    hits = notables[notables["n"] >= min_n].head(16).reset_index(drop=True) if not notables.empty else notables
    # Always score the two pre-declared native hypotheses.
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
    hits.to_csv(OVERLAY_HUB / "candidates.csv", index=False)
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
    results.to_csv(OVERLAY_HUB / "overlay_results.csv", index=False)
    ranked = results[(results["split"] == "full") & (results["policy"] != "baseline")].sort_values(
        ["delta_ns", "delta_net"], ascending=False
    )
    ranked.to_csv(OVERLAY_HUB / "ranked_full.csv", index=False)
    return ranked


def _policy_delta_ns(df: pd.DataFrame, mask: np.ndarray, policy: str, size_mult: float) -> float:
    base = score_nets(df["net_usd"].to_numpy(float))
    nets = apply_policy(df, mask, policy=policy, size_mult=size_mult)
    sc = score_nets(nets)
    return float(sc["ns"] - base["ns"])


def run_nulls(ann: pd.DataFrame, ranked: pd.DataFrame, smoke: bool = False) -> pd.DataFrame:
    NULLS_HUB.mkdir(parents=True, exist_ok=True)
    pairs: List[Tuple[str, str, str, float]] = []
    # Pre-declared native hypotheses first.
    for cond, bucket, policy, mult in (
        ("Range overlap vs prior P75", "overlap", "filter", 0.0),
        ("Range overlap vs prior P75", "overlap", "size_1.25", 1.25),
        ("Range width vs expanding median", "width_gt_med", "filter", 0.0),
        ("Range width vs expanding median", "width_le_med", "filter", 0.0),
        ("Range width/ATR causal quartile", "cwatr1", "filter", 0.0),
        ("Range width/ATR causal quartile", "cwatr4", "filter", 0.0),
    ):
        pairs.append((cond, bucket, policy, mult))
    if ranked is not None and not ranked.empty:
        size = ranked[(ranked["policy"].astype(str).str.startswith("size_")) & (ranked["delta_ns"] > 0)]
        size = size.sort_values(["delta_ns", "delta_net"], ascending=False)
        for _, r in size.iterrows():
            key = (str(r["condition"]), str(r["bucket"]), "size_1.25", 1.25)
            if key not in pairs:
                pairs.append(key)
            if len(pairs) >= (8 if smoke else 12):
                break
    n_shift = 200 if smoke else 999
    n_placebo = 400 if smoke else 2000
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
        # circular shifts
        shift_ge = 0
        for k in range(1, n_shift + 1):
            rolled = np.roll(mask, int(k * max(1, n // n_shift)))
            d = _policy_delta_ns(ann, rolled, policy, mult)
            if d >= obs - 1e-12:
                shift_ge += 1
        p_shift = (1.0 + shift_ge) / (1.0 + n_shift)
        # same-N placebo, year counts preserved where possible
        placebo_ge = 0
        idx_by_year = {y: np.flatnonzero(years == y) for y in np.unique(years)}
        hp_year_counts = {y: int(mask[years == y].sum()) for y in idx_by_year}
        for _ in range(n_placebo):
            fake = np.zeros(n, dtype=bool)
            for y, ix in idx_by_year.items():
                k = min(hp_year_counts[y], len(ix))
                if k <= 0:
                    continue
                pick = rng.choice(ix, size=k, replace=False)
                fake[pick] = True
            d = _policy_delta_ns(ann, fake, policy, mult)
            if d >= obs - 1e-12:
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
            "NULL %s=%s %s ΔN/S=%+.3f p_shift=%.3f p_placebo=%.3f %s"
            % (cond, bucket, policy, obs, p_shift, p_placebo, decision)
        )
    out = pd.DataFrame(rows)
    out.to_csv(NULLS_HUB / "pair_decisions.csv", index=False)
    return out


def _md_board(board: pd.DataFrame) -> List[str]:
    lines = [
        "| bucket | n | WR | WRΔpp | avg | avgΔ | net | N/S | TP% | SL% | TP before SL | avg R | med width/ATR |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in board.iterrows():
        lines.append(
            "| %s | %d | %.1f%% | %+.1f | %s | %s | %s | %.2f | %.1f%% | %.1f%% | %s | %.2f | %.2f |"
            % (
                r["bucket"],
                int(r["n"]),
                100.0 * float(r["wr"]),
                float(r["wr_lift_pp"]),
                _fmt_money(float(r["avg"])),
                _fmt_money(float(r["avg_lift"])),
                _fmt_money(float(r["net"])),
                float(r["ns"]),
                100.0 * float(r["tp_rate"]),
                100.0 * float(r["sl_rate"]),
                ("%.1f%%" % (100.0 * float(r["tp_before_sl"]))) if pd.notna(r["tp_before_sl"]) else "n/a",
                float(r["avg_r"]) if pd.notna(r["avg_r"]) else float("nan"),
                float(r["median_width_atr"]) if pd.notna(r["median_width_atr"]) else float("nan"),
            )
        )
    return lines


def write_reports(
    ann: pd.DataFrame,
    table: pd.DataFrame,
    baseline: Dict[str, float],
    notables: pd.DataFrame,
    ranked: pd.DataFrame,
    width: Dict[str, object],
    overlap: Dict[str, object],
    nulls: pd.DataFrame,
    match_rate: float,
) -> str:
    HUB.mkdir(parents=True, exist_ok=True)
    sc = score_nets(ann["net_usd"].to_numpy(float))
    sc_fee = score_nets(ann["net_fee7"].to_numpy(float))
    wstats = width["stats"]
    ostats = overlap["stats"]
    full_cmp = ostats["full_trades"]
    path = ostats["path_close"]

    # Stance stays retain_baseline: mill overlays are diagnostic. A filter that
    # lifts closed N/S while cutting net is not a performance lift.
    stance = "retain_baseline"
    lift_note = (
        "Keep the banked book. Skip causal cwatr1 is a research candidate only "
        "after a frozen Engine replay; overlap TP-before-SL failed the 2024 holdout."
    )

    lines = [
        "# XAUUSD hourly P75 both cap1 — HA conditions mill",
        "",
        "Book `%s`. Engine+PaperBroker campaign tape, native $100/pt, $0 extra fee "
        "(ranking known-answer). Deep-check $7/side is shown as a sensitivity." % SID,
        "Features are entry-asof. Range width / overlap come from the causal hourly P75 reconstruction.",
        "Holdout is frozen at **2024-01-01**. Diagnostic only — not a promotion gate.",
        "",
        "## Baseline",
        "",
        "| Tape | n | WR | net | closed N/S | TP | SL | flatten |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
        "| native | %d | %.1f%% | %s | %.2f | %d | %d | %d |"
        % (
            int(len(ann)),
            100.0 * float((ann["net_usd"] > 0).mean()),
            _fmt_money(float(ann["net_usd"].sum())),
            float(sc["ns"]),
            int(ann["hit_tp"].sum()),
            int(ann["hit_sl"].sum()),
            int(ann["flatten"].sum()),
        ),
        "| $7/side | %d | %.1f%% | %s | %.2f |  |  |  |"
        % (
            int(len(ann)),
            100.0 * float((ann["net_fee7"] > 0).mean()),
            _fmt_money(float(ann["net_fee7"].sum())),
            float(sc_fee["ns"]),
        ),
        "",
        "Range join match vs submitted limit: **%.1f%%**. DSR `%s`." % (100.0 * match_rate, DSR),
        "",
        "## Range width vs outcome",
        "",
        "Absolute USD width mixes 2003 gold (~$350) with 2025 gold (~$2000+). "
        "The comparable cuts are **width / hourly ATR** and **width / price**.",
        "",
        "- Spearman width/ATR vs R-multiple: **%.3f** (n=%d)" % (wstats["spearman_width_atr_vs_r"], wstats["n"]),
        "- Spearman width/ATR vs net $: **%.3f**" % wstats["spearman_width_atr_vs_net"],
        "- Spearman width/ATR vs win: **%.3f**" % wstats["spearman_width_atr_vs_win"],
        "- Spearman width/ATR vs TP: **%.3f**" % wstats["spearman_width_atr_vs_tp"],
        "- Kruskal-Wallis causal width/ATR quartiles on R: H=%.2f p≈%.3f"
        % (wstats["kruskal_r_h"], wstats["kruskal_r_p"]),
        "- Median width $%.2f (p10 $%.2f / p90 $%.2f); median width/ATR %.2f"
        % (wstats["median_width"], wstats["p10_width"], wstats["p90_width"], wstats["median_width_atr"]),
        "",
        "### Causal width/ATR quartile",
        "",
    ]
    lines += _md_board(width["boards"]["width_atr_q_causal"])
    lines += ["", "### Expanding-median width/ATR split", ""]
    lines += _md_board(width["boards"]["width_vs_med"])
    lines += ["", "### Width/price quartile (static diagnostic)", ""]
    lines += _md_board(width["boards"]["width_pct_q"])
    lines += ["", "### USD width quartile (era-confounded)", ""]
    lines += _md_board(width["boards"]["width_usd_q"])

    lines += [
        "",
        "## Overlapping range initial breakouts",
        "",
        "A new P75 range **overlaps** the prior range when the two `[low, high]` intervals share interior. "
        "Cap 1 means every traded campaign is the first (only) trade of its range. "
        "TP-before-SL uses campaigns that resolved at TP2 or stop; new-range flatten is excluded from that rate.",
        "",
        "- Overlap share of traded campaigns: **%.1f%%**" % (100.0 * ostats["overlap_share"]),
        "- Traded overlap vs no-overlap TP-before-SL: **%.1f%%** vs **%.1f%%** (z=%.2f)"
        % (
            100.0 * full_cmp["tp_before_sl_a"],
            100.0 * full_cmp["tp_before_sl_b"],
            full_cmp["z"],
        ),
        "- Traded overlap vs no-overlap WR: **%.1f%%** vs **%.1f%%**; avg %s vs %s"
        % (
            100.0 * full_cmp["wr_a"],
            100.0 * full_cmp["wr_b"],
            _fmt_money(full_cmp["avg_a"]),
            _fmt_money(full_cmp["avg_b"]),
        ),
        "- Holdout 2024+ TP-before-SL overlap vs no-overlap: **%.1f%%** vs **%.1f%%** (z=%.2f)"
        % (
            100.0 * ostats["holdout_2024"]["tp_before_sl_a"]
            if pd.notna(ostats["holdout_2024"]["tp_before_sl_a"])
            else float("nan"),
            100.0 * ostats["holdout_2024"]["tp_before_sl_b"]
            if pd.notna(ostats["holdout_2024"]["tp_before_sl_b"])
            else float("nan"),
            ostats["holdout_2024"]["z"],
        ),
        "",
        "Close-confirmed first-break **path race** (all ranges, fill not required; next-bar walk, stop-first, flatten on next P75):",
        "",
        "- Overlap first close-breaks TP-before-SL: **%.1f%%** (resolved %d)"
        % (100.0 * path["tp_before_sl_overlap"], path["overlap_resolved"]),
        "- No-overlap first close-breaks TP-before-SL: **%.1f%%** (resolved %d)"
        % (100.0 * path["tp_before_sl_no_overlap"], path["no_overlap_resolved"]),
        "- Path-race z (overlap − no-overlap): **%.2f**" % path["z"],
        "",
        "### Traded campaigns by overlap",
        "",
    ]
    lines += _md_board(overlap["trade_boards"]["overlap_flag"])
    lines += ["", "### Traded campaigns by overlap type", ""]
    lines += _md_board(overlap["trade_boards"]["overlap_type"])
    lines += [
        "",
        "### First-break path race",
        "",
        "| slice | path | n | TP | SL | timeout | TP before SL |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for _, r in overlap["race"].iterrows():
        lines.append(
            "| %s | %s | %d | %d | %d | %d | %s |"
            % (
                r["slice"],
                r["path"],
                int(r["n"]),
                int(r["tp"]),
                int(r["sl"]),
                int(r["timeout"]),
                ("%.1f%%" % (100.0 * float(r["tp_before_sl"]))) if pd.notna(r["tp_before_sl"]) else "n/a",
            )
        )

    lines += ["", "## HA notables (dual WR + avg lift)", ""]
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
    if nulls is None or nulls.empty:
        lines.append("_No null rows._")
    else:
        lines += [
            "| condition=bucket | policy | ΔN/S | p_shift | p_placebo | decision |",
            "|---|---|---:|---:|---:|---|",
        ]
        for _, r in nulls.iterrows():
            lines.append(
                "| %s=%s | %s | %+.2f | %.3f | %.3f | %s |"
                % (
                    r["condition"],
                    r["bucket"],
                    r["policy"],
                    float(r["delta_ns"]),
                    float(r["p_shift"]),
                    float(r["p_placebo"]),
                    r["decision"],
                )
            )

    lines += [
        "",
        "## Stance",
        "",
        "- **%s**. %s" % (stance, lift_note),
        "- Keep the banked both cap1 1.0R book unless a later frozen holdout confirms a live-ready gate.",
        "- Multiple comparisons: treat mill buckets as hypotheses.",
        "",
        "Hub: `%s`" % HUB.relative_to(REPO),
        "",
    ]
    text = "\n".join(lines)
    (HUB / "SUMMARY.md").write_text(text, encoding="utf-8")
    (PROFILE_HUB / "SUMMARY.md").write_text(text, encoding="utf-8")

    email = [
        "potions: XAUUSD hourly P75 HA mill complete",
        "",
        "Hub: live/state/xauusd_hourly_p75_ha_conditions/",
        "Book: %s" % SID,
        "campaigns: %d  native net=%s closed N/S=%.2f" % (len(ann), _fmt_money(float(ann["net_usd"].sum())), sc["ns"]),
        "fee $7/side net=%s" % _fmt_money(float(ann["net_fee7"].sum())),
        "range match: %.1f%%" % (100.0 * match_rate),
        "",
        "Width: Spearman width/ATR vs R = %.3f; Kruskal p≈%.3f"
        % (wstats["spearman_width_atr_vs_r"], wstats["kruskal_r_p"]),
        "Overlap traded TP-before-SL: %.1f%% vs no-overlap %.1f%% (z=%.2f)"
        % (100.0 * full_cmp["tp_before_sl_a"], 100.0 * full_cmp["tp_before_sl_b"], full_cmp["z"]),
        "Path-race overlap vs no-overlap TP-before-SL: %.1f%% vs %.1f%% (z=%.2f)"
        % (100.0 * path["tp_before_sl_overlap"], 100.0 * path["tp_before_sl_no_overlap"], path["z"]),
        "",
        "Stance: %s. %s" % (stance, lift_note),
        "No demo change.",
        "DSR: %s" % DSR,
    ]
    if not notables.empty:
        email.append("")
        email.append("Top notables:")
        for _, r in notables.head(8).iterrows():
            email.append(
                "  %s=%s n=%d WR=%.0f%% avgΔ=%s z=%.2f"
                % (r["condition"], r["bucket"], int(r["n"]), 100.0 * float(r["wr"]), _fmt_money(float(r["avg_lift"])), float(r["z_wr"]))
            )
    email_txt = "\n".join(email) + "\n"
    (HUB / "EMAIL.txt").write_text(email_txt, encoding="utf-8")
    return stance


def run(*, email: bool, smoke: bool, min_n: int) -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    PROFILE_HUB.mkdir(parents=True, exist_ok=True)
    rid = begin_run(
        run_class="ha",
        variant_slug="xauusd_hourly_p75_ha_conditions",
        instrument="XAUUSD",
        hub_path=str(HUB.relative_to(REPO)),
        dsr_trial_id=DSR,
        notes="HA mill profile+overlay+width+overlap+nulls",
        meta={"book": SID, "min_n": min_n, "refresh": str(REFRESH_START.date())},
    )
    try:
        if email:
            send_email(
                subject="potions: XAUUSD hourly P75 HA mill started",
                body="Hub: live/state/xauusd_hourly_p75_ha_conditions/\nBook: %s\nDSR: %s\n" % (SID, DSR),
            )
        _progress("LOAD campaigns + hourly P75 reconstruction")
        camp = load_campaigns()
        hourly, src = load_hourly_frame("XAUUSD")
        _progress("  campaigns=%d hourly_bars=%d source=%s" % (len(camp), len(hourly), src))
        p75, ranges = reconstruct_ranges(hourly)
        _progress("  ranges=%d close-breaks=%d" % (len(ranges), int(ranges["first_break_side"].isin(["long", "short"]).sum())))
        joined = join_ranges(camp, ranges, p75)
        match_rate = float(joined["range_matched"].mean()) if len(joined) else 0.0
        _progress("  range match vs limit: %.1f%%" % (100.0 * match_rate))
        _progress("BUILD standard HA features")
        feats = build_feature_frames("XAUUSD")
        ann = annotate_campaigns(joined, feats)
        # annotate_campaigns may drop extra columns? It copies campaigns then adds features.
        ann = add_native_features(ann)
        if smoke:
            ann = ann.iloc[:200].copy()
        ann.to_csv(PROFILE_HUB / "all_campaigns.csv", index=False)
        ranges.to_csv(HUB / "ranges.csv", index=False)

        table, baseline, notables_list = profile_extended(ann, min_n=min_n if not smoke else 12)
        # also keep the default mill table for the shared condition set
        std_table, std_base, std_notables = profile_book(ann, min_n=min_n if not smoke else 12)
        table.to_csv(PROFILE_HUB / "buckets.csv", index=False)
        std_table.to_csv(PROFILE_HUB / "standard_buckets.csv", index=False)
        notables = pd.DataFrame(notables_list)
        if not notables.empty:
            notables = notables.sort_values(["avg_lift", "wr_lift_pp"], ascending=False).reset_index(drop=True)
        notables.to_csv(PROFILE_HUB / "notables.csv", index=False)
        (PROFILE_HUB / "baselines.json").write_text(
            json.dumps({SID: baseline, "standard": std_base, "standard_notables": len(std_notables)}, indent=2) + "\n",
            encoding="utf-8",
        )
        _progress("  notables=%d baseline WR=%.1f%% net=%s" % (len(notables), 100.0 * baseline["wr"], _fmt_money(baseline["net"])))

        _progress("WIDTH study")
        width = run_width_study(ann)
        _progress("OVERLAP study")
        overlap = run_overlap_study(ann, ranges)
        _progress("OVERLAY")
        ranked = run_overlay(ann, notables, min_n=min_n if not smoke else 12)
        _progress("NULLS")
        nulls = run_nulls(ann, ranked, smoke=smoke)
        stance = write_reports(ann, table, baseline, notables, ranked, width, overlap, nulls, match_rate)
        sc = score_nets(ann["net_usd"].to_numpy(float))
        complete_run(
            rid,
            net_usd=float(ann["net_usd"].sum()),
            stress_dd_usd=float(-sc["stress"]),
            ns=float(sc["ns"]),
            trades=int(len(ann)),
            notes="HA mill stance=%s match=%.3f" % (stance, match_rate),
            meta={"stance": stance, "notables": int(len(notables)), "match_rate": match_rate},
        )
        _mark_dsr("peek_complete")
        if email:
            send_email(
                subject="potions: XAUUSD hourly P75 HA mill complete",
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
                subject="potions: XAUUSD hourly P75 HA mill CRASH",
                body="Hub: live/state/xauusd_hourly_p75_ha_conditions/\n\n%s" % tb[-2500:],
            )
        raise


def main(argv: Optional[Sequence[str]] = None) -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--email", action="store_true")
    p.add_argument("--smoke", action="store_true")
    p.add_argument("--min-n", type=int, default=MIN_N)
    args = p.parse_args(argv)
    run(email=bool(args.email), smoke=bool(args.smoke), min_n=int(args.min_n))


if __name__ == "__main__":
    main()
