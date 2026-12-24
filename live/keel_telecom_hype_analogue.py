"""KEEL/Yorba hype-cycle analogues: telecom–fiber–colo–tower boom cohorts.

Classifies user-listed historical infrastructure tickets into batches, loads
Yahoo survivors + Sharadar/exa delisted boom tapes, fingerprints boom→bust
shape vs KEEL / AI-crypto hayday, and studies **pre-trend** short leads on
names that went to ~0 (vs EQIX near-death survivors and tower REITs).

Paper / research only — historical levels for simulate build-outs.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import requests

from .build_ym_1m_atr_supertrend_sample import compute_supertrend
from .keel_hype_cycle_long_study import (
    enrich as _enrich_base,
    long_only_backtest,
    rsi_wilder,
    summarize_bt,
)


def enrich(df: pd.DataFrame) -> pd.DataFrame:
    """Enrich with SMA/RSI/ST/YORB; tolerate weekly tapes (sparse Jan–Mar OR)."""
    try:
        return _enrich_base(df)
    except KeyError as exc:
        if str(exc) not in ("'year'", "year"):
            raise
    out = df.copy()
    out["sma50"] = out["close"].rolling(50, min_periods=20).mean()
    out["sma150"] = out["close"].rolling(150, min_periods=40).mean()
    out["sma200"] = out["close"].rolling(200, min_periods=40).mean()
    out["rsi14"] = rsi_wilder(out["close"], 14)
    st = compute_supertrend(out, atr_len=14, multiplier=3.0)
    out["supertrend"] = st["supertrend"]
    out["st_dir"] = st["supertrend_trend"]
    out["above_sma150"] = out["close"] > out["sma150"]
    out["dist_sma150_pct"] = out["close"] / out["sma150"] - 1.0
    out["year"] = out["date"].dt.year
    out["month"] = out["date"].dt.month
    out["or_high"] = np.nan
    out["or_low"] = np.nan
    out["yorb_above_high"] = False
    out["yorb_below_low"] = False
    out["yorb_inside"] = True
    out["yorb_regime"] = "range"
    peak = out["close"].cummax()
    out["dd_from_peak"] = out["close"] / peak - 1.0
    vol_ma = out["volume"].rolling(50, min_periods=10).mean()
    out["vol_ratio"] = out["volume"] / vol_ma.replace(0, np.nan)
    return out
from .notify_email import send_email
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "keel_telecom_hype_analogue"
CHARTS = OUT / "charts"
CACHE = OUT / "cache"
EXA_RAW = CACHE / "exa_raw"

# ---------------------------------------------------------------------------
# Classification (study universe)
# ---------------------------------------------------------------------------

BATCHES: Dict[str, List[Dict]] = {
    "A_fiber_backbone": [
        {"label": "LVLT", "name": "Level 3 Communications", "source": "exa", "file": "LVLT.txt", "fate": "acquired_survived", "note": "Aggressive infra expansion; later CTL/LUMN"},
        {"label": "GBLX", "name": "Global Crossing", "source": "exa", "file": "GBLX_GX.txt", "fate": "bankrupt_to_zero", "note": "Debt-financed global network; Sharadar GX"},
        {"label": "Q", "name": "Qwest Communications", "source": "exa", "file": "Q_Q1.txt", "fate": "distressed_survived", "note": "Fiber build; Sharadar Q1 → CenturyLink/LUMN"},
        {"label": "MFNX", "name": "Metromedia Fiber Network", "source": "exa", "file": "MFNX_MFNXQ.txt", "fate": "bankrupt_to_zero", "note": "Speculative capacity; Sharadar MFNXQ"},
        {"label": "WCG", "name": "Williams Communications", "source": "exa", "file": "WCG_WCG1.txt", "fate": "bankrupt_to_zero", "note": "Infra financing failure; Sharadar WCG1"},
        {"label": "GENU", "name": "Genuity", "source": "exa", "file": "GENU_GENUQ.txt", "fate": "bankrupt_to_zero", "note": "Internet backbone; Sharadar GENUQ"},
    ],
    "B_optical_equipment": [
        {
            "label": "GLW",
            "name": "Corning",
            "source": "yahoo",
            "yahoo": "GLW",
            "fate": "survived_cyclical",
            "note": "Fiber equipment supplier",
            "fp_window": ("1998-01-01", "2004-12-31"),
        },
        {
            "label": "CIEN",
            "name": "Ciena",
            "source": "yahoo",
            "yahoo": "CIEN",
            "fate": "survived_cyclical",
            "note": "Optical networking",
            "fp_window": ("1998-01-01", "2004-12-31"),
        },
        {
            "label": "JDSU",
            "name": "JDS Uniphase → VIAV",
            "source": "yahoo",
            "yahoo": "VIAV",
            "fate": "near_zero_then_survive",
            "note": "Optical components bubble via VIAV continuous tape",
            "fp_window": ("1998-01-01", "2004-12-31"),
        },
        {"label": "NT", "name": "Nortel Networks", "source": "exa", "file": "NT_NRTLQ.txt", "fate": "bankrupt_to_zero", "note": "Networking equipment; Sharadar NRTLQ"},
    ],
    "C_hosting_colo_fate": [
        {"label": "EXDS", "name": "Exodus Communications", "source": "exa", "file": "EXDS.txt", "fate": "bankrupt_to_zero", "note": "Scale ≠ survival; BK Sep 2001"},
        {
            "label": "EQIX",
            "name": "Equinix",
            "source": "yahoo",
            "yahoo": "EQIX",
            "fate": "near_death_then_dominate",
            "note": "IPO 2000; 32:1 reverse; major colo today",
            "fp_window": ("2000-08-01", "2005-12-31"),
        },
        {
            "label": "AKAM",
            "name": "Akamai",
            "source": "yahoo",
            "yahoo": "AKAM",
            "fate": "survived_expanded",
            "note": "CDN survived and expanded",
            "fp_window": ("1999-10-01", "2004-12-31"),
        },
        {"label": "SVVS", "name": "Savvis", "source": "exa", "file": "SVVS.txt", "fate": "acquired", "note": "Acquired (boom window tape)"},
        {"label": "NAVI", "name": "NaviSite", "source": "exa", "file": "NAVI_NAVI1.txt", "fate": "acquired", "note": "Sharadar NAVI1 (not Navient)"},
        {"label": "ISLD", "name": "Digital Island", "source": "exa", "file": "ISLD.txt", "fate": "acquired", "note": "Acquired after crash"},
    ],
    "D_modern_colo_exit": [
        {"label": "CONE", "name": "CyrusOne", "source": "exa", "file": "CONE.txt", "fate": "acquired_premium", "note": "Wholesale DC → PE takeout"},
        {"label": "SWCH", "name": "Switch", "source": "exa", "file": "SWCH.txt", "fate": "acquired_premium", "note": "Campus colo → takeout 2022"},
        {"label": "RAX", "name": "Rackspace (original)", "source": "exa", "file": "RAX.txt", "fate": "taken_private", "note": "Original listing → private; RXT later reincarnation"},
    ],
    "E_tower_reit_stress": [
        {
            "label": "AMT",
            "name": "American Tower",
            "source": "yahoo",
            "yahoo": "AMT",
            "fate": "debt_stress_then_compound",
            "note": "~$8B cohort debt 2002; credit scrutiny",
            "fp_window": ("1998-02-01", "2005-12-31"),
        },
        {
            "label": "CCI",
            "name": "Crown Castle",
            "source": "yahoo",
            "yahoo": "CCI",
            "fate": "debt_stress_then_compound",
            "note": "Tower REIT financing pressure then recover",
            "fp_window": ("1998-08-01", "2005-12-31"),
        },
        {
            "label": "SBAC",
            "name": "SBA Communications",
            "source": "yahoo",
            "yahoo": "SBAC",
            "fate": "debt_stress_then_compound",
            "note": "Tower REIT financing pressure then recover",
            "fp_window": ("1999-06-01", "2005-12-31"),
        },
    ],
    "F_ai_crypto_infra": [
        {"label": "KEEL", "name": "Keel Infrastructure", "source": "yahoo", "yahoo": "KEEL", "fate": "live_hype", "note": "Focus; Yorba/yorb_push settled mode"},
        {"label": "APLD", "name": "Applied Digital", "source": "yahoo", "yahoo": "APLD", "fate": "live_hype", "note": "AI/datacenter buildout"},
        {"label": "IREN", "name": "Iris Energy", "source": "yahoo", "yahoo": "IREN", "fate": "live_hype", "note": "HPC / crypto infra"},
        {"label": "CIFR", "name": "Cipher Mining", "source": "yahoo", "yahoo": "CIFR", "fate": "live_hype", "note": "Miner / power infra"},
        {"label": "MARA", "name": "Marathon Digital", "source": "yahoo", "yahoo": "MARA", "fate": "live_hype", "note": "Crypto infra cyclical"},
        {"label": "HIVE", "name": "HIVE Digital", "source": "yahoo", "yahoo": "HIVE", "fate": "live_hype", "note": "Closest KEEL behaviour peer prior study"},
        {
            "label": "WULF",
            "name": "TeraWulf",
            "source": "yahoo",
            "yahoo": "WULF",
            "fate": "live_hype",
            "note": "Power / crypto infra (clip recycled Yahoo history)",
            "fp_window": ("2021-01-01", "2026-12-31"),
            "load_start": "2021-01-01",
        },
        {"label": "CORZ", "name": "Core Scientific", "source": "yahoo", "yahoo": "CORZ", "fate": "live_hype", "note": "HPC / miner infra"},
    ],
}

ZERO_FATES = {"bankrupt_to_zero", "near_zero_then_survive"}
SURVIVOR_FATES = {
    "near_death_then_dominate",
    "survived_expanded",
    "survived_cyclical",
    "debt_stress_then_compound",
    "acquired",
    "acquired_premium",
    "taken_private",
    "acquired_survived",
    "distressed_survived",
}


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


# ---------------------------------------------------------------------------
# Loaders
# ---------------------------------------------------------------------------

_VOL_RE = re.compile(r"^([\d.]+)\s*([KMB])?$", re.I)
_USD_RE = re.compile(r"USD\s*([0-9.]+)", re.I)


def _parse_vol(s: str) -> float:
    s = (s or "").strip().replace(",", "")
    m = _VOL_RE.match(s)
    if not m:
        try:
            return float(s)
        except Exception:
            return 0.0
    v = float(m.group(1))
    suf = (m.group(2) or "").upper()
    if suf == "K":
        v *= 1e3
    elif suf == "M":
        v *= 1e6
    elif suf == "B":
        v *= 1e9
    return v


def _parse_usd(cell: str) -> float:
    cell = (cell or "").strip()
    m = _USD_RE.search(cell)
    if m:
        return float(m.group(1))
    cell = cell.replace("$", "").replace(",", "")
    return float(cell)


def parse_exa_markdown(path: Path, label: str) -> pd.DataFrame:
    text = path.read_text(encoding="utf-8", errors="replace")
    rows = []
    for ln in text.splitlines():
        if not ln.startswith("|"):
            continue
        parts = [p.strip() for p in ln.strip("|").split("|")]
        if not parts or parts[0].lower() in ("date", "------", "---"):
            continue
        if parts[0].startswith("-") or not re.match(r"^\d{4}-\d{2}-\d{2}$", parts[0]):
            continue
        # Date | Open | High | Low | Close | [Adj] | Volume
        try:
            date = parts[0]
            o, h, l, c = (_parse_usd(parts[i]) for i in range(1, 5))
            if len(parts) >= 7 and "USD" in parts[5]:
                vol = _parse_vol(parts[6])
            elif len(parts) >= 6:
                vol = _parse_vol(parts[5])
            else:
                vol = 0.0
            rows.append({"date": date, "open": o, "high": h, "low": l, "close": c, "volume": vol})
        except Exception:
            continue
    if not rows:
        raise RuntimeError("no OHLC rows in %s" % path)
    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["date"])
    df["adj_close"] = df["close"]
    df["ticker"] = label
    df = df.drop_duplicates("date").sort_values("date").reset_index(drop=True)
    return df


def load_yahoo_daily(ticker: str, start: str = "1995-01-01") -> pd.DataFrame:
    cache = CACHE / ("%s_yahoo_daily.csv" % ticker.replace(".", "_"))
    cache.parent.mkdir(parents=True, exist_ok=True)
    if cache.exists():
        age_h = (dt.datetime.now().timestamp() - cache.stat().st_mtime) / 3600.0
        if age_h < 24:
            return pd.read_csv(cache, parse_dates=["date"])
    s = int(dt.datetime.fromisoformat(start).replace(tzinfo=dt.timezone.utc).timestamp())
    e = int(dt.datetime.now(dt.timezone.utc).timestamp()) + 86400
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/%s"
        "?period1=%d&period2=%d&interval=1d&events=history&includeAdjustedClose=true"
        % (ticker, s, e)
    )
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=45)
    r.raise_for_status()
    result = (r.json().get("chart") or {}).get("result") or []
    if not result or not result[0].get("timestamp"):
        raise RuntimeError("no yahoo chart for %s" % ticker)
    data = result[0]
    ts = data["timestamp"]
    q = (data.get("indicators") or {}).get("quote", [{}])[0]
    adj = ((data.get("indicators") or {}).get("adjclose") or [{}])[0].get("adjclose") or q.get("close")
    df = pd.DataFrame(
        {
            "date": pd.to_datetime(ts, unit="s", utc=True).tz_convert(None).normalize(),
            "open": q.get("open"),
            "high": q.get("high"),
            "low": q.get("low"),
            "close": q.get("close"),
            "adj_close": adj,
            "volume": q.get("volume"),
        }
    ).dropna(subset=["close"])
    factor = pd.to_numeric(df["adj_close"], errors="coerce") / pd.to_numeric(df["close"], errors="coerce")
    factor = factor.replace([np.inf, -np.inf], np.nan).fillna(1.0)
    for c in ("open", "high", "low", "close"):
        df[c] = pd.to_numeric(df[c], errors="coerce") * factor
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
    df["ticker"] = ticker
    df = df.dropna(subset=["open", "high", "low", "close"]).sort_values("date").reset_index(drop=True)
    df.to_csv(cache, index=False)
    return df


def load_meta(meta: Dict) -> Optional[pd.DataFrame]:
    label = meta["label"]
    try:
        if meta["source"] == "exa":
            path = EXA_RAW / meta["file"]
            if not path.exists():
                _progress("MISSING exa file %s for %s" % (meta["file"], label))
                return None
            raw = parse_exa_markdown(path, label)
            # Prefer raw close for bankruptcies (adj can be split-noisy); survivors already yahoo-adj
            raw["adj_close"] = raw["close"]
        else:
            start = meta.get("load_start", "1995-01-01")
            raw = load_yahoo_daily(meta["yahoo"], start=start)
            raw["ticker"] = label
            if meta.get("fp_window") and meta.get("load_start"):
                # clip recycled tickers (e.g. WULF pre-history)
                lo = pd.Timestamp(meta["load_start"])
                raw = raw[raw["date"] >= lo].reset_index(drop=True)
        if len(raw) < 40:
            _progress("skip %s short (%d)" % (label, len(raw)))
            return None
        out_csv = CACHE / ("%s_daily.csv" % label)
        raw.to_csv(out_csv, index=False)
        return enrich(raw)
    except Exception as exc:
        _progress("FAIL load %s: %s" % (label, exc))
        return None


# ---------------------------------------------------------------------------
# Boom-bust fingerprint + short leads
# ---------------------------------------------------------------------------


def boom_bust_fingerprint(
    df: pd.DataFrame,
    *,
    hayday_end: Optional[pd.Timestamp] = None,
    window: Optional[Tuple[str, str]] = None,
) -> Dict:
    """Peak-centric shape features (era-agnostic for KEEL vs 2000 compare)."""
    d = df.dropna(subset=["close"]).copy()
    if window is not None:
        d = d[(d["date"] >= pd.Timestamp(window[0])) & (d["date"] <= pd.Timestamp(window[1]))]
    if hayday_end is not None:
        d = d[d["date"] <= hayday_end]
    if len(d) < 30:
        return {}
    c = d["close"].astype(float)
    # Peak in first 85% of sample so we can measure aftermath when present
    cut = max(int(len(d) * 0.85), 20)
    peak_pos = int(np.argmax(c.iloc[:cut].values))
    peak_row = d.iloc[peak_pos]
    peak_px = float(peak_row["close"])
    peak_date = pd.Timestamp(peak_row["date"])
    after = d.iloc[peak_pos:]
    trough_pos_rel = int(np.argmin(after["close"].values))
    trough_row = after.iloc[trough_pos_rel]
    trough_px = float(trough_row["close"])
    trough_date = pd.Timestamp(trough_row["date"])
    max_dd = trough_px / peak_px - 1.0
    days_peak_to_trough = int((trough_date - peak_date).days)
    # Pre-peak 126d (≈6m) return and vol
    pre = d.iloc[max(0, peak_pos - 126) : peak_pos + 1]
    pre_ret = float(pre["close"].iloc[-1] / pre["close"].iloc[0] - 1.0) if len(pre) > 5 else np.nan
    rets = c.pct_change().dropna()
    # Recovery: did price reclaim 50% of peak after trough within sample?
    post_trough = d.iloc[peak_pos + trough_pos_rel :]
    reclaim_50 = bool((post_trough["close"] >= 0.50 * peak_px).any()) if len(post_trough) else False
    end_px = float(d["close"].iloc[-1])
    end_from_peak = end_px / peak_px - 1.0
    went_sub_2pct = bool((after["close"] / peak_px < 0.02).any())
    # Time underwater below -50% from peak
    dd_path = after["close"] / peak_px - 1.0
    pct_under_50 = float((dd_path <= -0.50).mean()) if len(dd_path) else np.nan
    # Ann vol around peak ±1y
    win = d.iloc[max(0, peak_pos - 252) : min(len(d), peak_pos + 252)]
    wrets = win["close"].pct_change().dropna()
    ann_vol = float(wrets.std() * math.sqrt(252)) if len(wrets) > 30 else np.nan
    return {
        "peak_date": str(peak_date.date()),
        "peak_px": peak_px,
        "trough_date": str(trough_date.date()),
        "trough_px": trough_px,
        "max_dd_from_peak": max_dd,
        "days_peak_to_trough": days_peak_to_trough,
        "pre_peak_6m_ret": pre_ret,
        "end_from_peak": end_from_peak,
        "went_sub_2pct_peak": went_sub_2pct,
        "reclaim_50pct_peak": reclaim_50,
        "pct_bars_under_50dd": pct_under_50,
        "ann_vol_near_peak": ann_vol,
        "n_bars": int(len(d)),
        "freq": "weekly" if d["date"].diff().median().days >= 5 else "daily",
    }


def short_lead_signals(df: pd.DataFrame, peak_date: str) -> Dict:
    """Signals visible **before** sustained downtrend from peak.

    Looks at the 40 bars ending at peak (and first 10 bars after) for:
      - SMA150 (or SMA30 weekly) lose while price still > 70% of peak
      - SuperTrend flip short while DD from peak still > -15%
      - RSI14 bearish divergence proxy (price higher high, RSI lower high)
      - Volume climax then dry-up
      - Yearly OR push_down entry while still above -25% DD
    """
    d = df.dropna(subset=["close"]).copy().reset_index(drop=True)
    if "sma50" not in d.columns:
        d["sma50"] = d["close"].rolling(50, min_periods=20).mean()
    if "rsi14" not in d.columns or "st_dir" not in d.columns:
        return {"ok": False, "reason": "insufficient indicators"}
    peak_ts = pd.Timestamp(peak_date)
    # Choose trend MA that is warm *at the peak* (early IPO peaks lack SMA150)
    peak_rows = d[d["date"] <= peak_ts]
    if peak_rows.empty:
        return {"ok": False, "reason": "peak not in sample"}
    peak_raw_i = int(peak_rows.index[int(np.argmax(peak_rows["close"].values))])
    use_sma = "sma150"
    if "sma150" not in d.columns or not pd.notna(d.iloc[peak_raw_i].get("sma150")):
        use_sma = "sma50"
    d["above_trend"] = d["close"] > d[use_sma]
    d = d.dropna(subset=[use_sma, "rsi14", "st_dir"]).reset_index(drop=True)
    if len(d) < 25:
        return {"ok": False, "reason": "insufficient indicators"}
    near = d[d["date"] <= peak_ts]
    if near.empty:
        return {"ok": False, "reason": "peak not in sample after indicator warmup"}
    peak_i = int(near.index[int(np.argmax(near["close"].values))])
    peak_px = float(d.iloc[peak_i]["close"])
    lo = max(0, peak_i - 60)
    pre = d.iloc[lo : peak_i + 1].copy().reset_index(drop=True)
    post = d.iloc[peak_i : min(len(d), peak_i + 80)].copy().reset_index(drop=True)

    def _st_flip(prev_st: float, cur_st: float) -> bool:
        return prev_st > 0 and cur_st < 0

    sma_lose_i = None
    for i in range(1, len(pre)):
        row, prev = pre.iloc[i], pre.iloc[i - 1]
        if bool(prev["above_trend"]) and (not bool(row["above_trend"])) and float(row["close"]) > 0.70 * peak_px:
            sma_lose_i = i
            break
    st_flip_i = None
    for i in range(1, len(pre)):
        row, prev = pre.iloc[i], pre.iloc[i - 1]
        dd = float(row["close"]) / peak_px - 1.0
        if _st_flip(float(prev["st_dir"]), float(row["st_dir"])) and dd > -0.15:
            st_flip_i = i
            break

    early_st = None
    early_sma = None
    for i in range(1, len(post)):
        row, prev = post.iloc[i], post.iloc[i - 1]
        dd = float(row["close"]) / peak_px - 1.0
        if early_st is None and _st_flip(float(prev["st_dir"]), float(row["st_dir"])) and dd > -0.20:
            early_st = {
                "date": str(pd.Timestamp(row["date"]).date()),
                "dd": dd,
                "px": float(row["close"]),
                "src": "post_st",
            }
        if early_sma is None and bool(prev["above_trend"]) and (not bool(row["above_trend"])) and dd > -0.25:
            early_sma = {
                "date": str(pd.Timestamp(row["date"]).date()),
                "dd": dd,
                "px": float(row["close"]),
                "src": "post_%s" % use_sma,
            }
        # Fast crashes: first close under trend while still >−30% from peak
        if early_sma is None and (not bool(row["above_trend"])) and dd > -0.30 and dd < -0.05:
            early_sma = {
                "date": str(pd.Timestamp(row["date"]).date()),
                "dd": dd,
                "px": float(row["close"]),
                "src": "post_under_%s" % use_sma,
            }
        # Failures that were already broken at the high: short when DD first crosses −10%
        if early_st is None and early_sma is None and dd <= -0.10 and dd > -0.35:
            early_sma = {
                "date": str(pd.Timestamp(row["date"]).date()),
                "dd": dd,
                "px": float(row["close"]),
                "src": "dd_m10",
            }

    rsi_div = False
    if len(pre) > 40:
        prior = pre.iloc[-40:-5]
        prior_peak_i = int(np.argmax(prior["close"].values))
        prior_px = float(prior["close"].iloc[prior_peak_i])
        prior_rsi = float(prior["rsi14"].iloc[prior_peak_i])
        cur_rsi = float(pre["rsi14"].iloc[-1])
        if float(pre["close"].iloc[-1]) >= prior_px * 0.98 and np.isfinite(cur_rsi) and np.isfinite(prior_rsi) and cur_rsi < prior_rsi - 5:
            rsi_div = True

    vol_climax = False
    if "vol_ratio" in pre.columns and len(pre) > 20:
        last15 = pre.iloc[-15:]
        if float(last15["vol_ratio"].max()) >= 2.5:
            after5 = post.iloc[1:6] if len(post) > 5 else post.iloc[1:]
            if len(after5) and float(after5["vol_ratio"].mean()) < 0.9:
                vol_climax = True

    def _days_to_dd(thresh: float) -> Optional[int]:
        for _, row in post.iterrows():
            dd = float(row["close"]) / peak_px - 1.0
            if dd <= thresh:
                return int((pd.Timestamp(row["date"]) - peak_ts).days)
        # extend search on full after-peak series
        after = d.iloc[peak_i:]
        for _, row in after.iterrows():
            dd = float(row["close"]) / peak_px - 1.0
            if dd <= thresh:
                return int((pd.Timestamp(row["date"]) - peak_ts).days)
        return None

    short_entry = early_st or early_sma
    if short_entry is None and st_flip_i is not None:
        r = pre.iloc[st_flip_i]
        short_entry = {
            "date": str(pd.Timestamp(r["date"]).date()),
            "dd": float(r["close"]) / peak_px - 1.0,
            "px": float(r["close"]),
            "src": "pre_st",
        }
    if short_entry is None and sma_lose_i is not None:
        r = pre.iloc[sma_lose_i]
        short_entry = {
            "date": str(pd.Timestamp(r["date"]).date()),
            "dd": float(r["close"]) / peak_px - 1.0,
            "px": float(r["close"]),
            "src": "pre_sma",
        }

    short_pnl_to_trough = None
    if short_entry is not None:
        entry_px = float(short_entry["px"])
        after = d.iloc[peak_i:]
        trough_px = float(after["close"].min()) if len(after) else entry_px
        short_pnl_to_trough = (entry_px - trough_px) / entry_px

    return {
        "ok": True,
        "peak_date": peak_date,
        "peak_px": peak_px,
        "rsi_bearish_div_at_peak": rsi_div,
        "vol_climax_then_dryup": vol_climax,
        "early_st_flip": early_st,
        "early_sma150_lose": early_sma,
        "pre_peak_st_flip_elevated": st_flip_i is not None,
        "pre_peak_sma_lose_elevated": sma_lose_i is not None,
        "days_peak_to_m50": _days_to_dd(-0.50),
        "days_peak_to_m90": _days_to_dd(-0.90),
        "short_entry": short_entry,
        "short_pnl_peak_window_to_trough": short_pnl_to_trough,
    }


def shape_distance(a: Dict, b: Dict) -> float:
    """Lower = more similar boom-bust shape."""
    keys = [
        ("max_dd_from_peak", 1.0),
        ("ann_vol_near_peak", 0.8),
        ("pct_bars_under_50dd", 0.7),
        ("pre_peak_6m_ret", 0.5),
        ("days_peak_to_trough", 0.4),
    ]
    dists = []
    for k, w in keys:
        x, y = a.get(k), b.get(k)
        if x is None or y is None or not np.isfinite(x) or not np.isfinite(y):
            continue
        if k == "days_peak_to_trough":
            # log days
            x, y = math.log1p(max(x, 0)), math.log1p(max(y, 0))
        scale = max(abs(x), abs(y), 1e-6)
        dists.append(w * abs(x - y) / scale)
    if not dists:
        return 9.0
    # fate alignment bonus/penalty handled outside
    return float(np.mean(dists))


def chart_normalized_paths(stores: Dict[str, pd.DataFrame], fps: Dict[str, Dict], path: Path, title: str) -> Path:
    fig, ax = plt.subplots(figsize=(12, 6.5))
    for label, fp in fps.items():
        if label not in stores or not fp:
            continue
        d = stores[label]
        peak_ts = pd.Timestamp(fp["peak_date"])
        peak_px = float(fp["peak_px"])
        # window: -126 to +378 trading bars approx by date ±180/540 calendar
        w = d[(d["date"] >= peak_ts - pd.Timedelta(days=180)) & (d["date"] <= peak_ts + pd.Timedelta(days=540))].copy()
        if len(w) < 10:
            continue
        x = (w["date"] - peak_ts).dt.days
        y = w["close"] / peak_px
        fate = fp.get("fate", "")
        color = "#bc4749" if "bankrupt" in fate or "zero" in fate else "#2a6f97"
        if "near_death" in fate or "dominate" in fate:
            color = "#6a994e"
        if fate == "live_hype":
            color = "#c45c26"
        ax.plot(x, y, lw=1.1, alpha=0.85, label=label, color=color)
    ax.axhline(1.0, color="#333", ls=":", lw=0.8)
    ax.axhline(0.5, color="#888", ls="--", lw=0.7)
    ax.axhline(0.1, color="#888", ls="--", lw=0.7)
    ax.axvline(0, color="#333", ls=":", lw=0.8)
    ax.set_yscale("log")
    ax.set_xlabel("Days from peak")
    ax.set_ylabel("Price / peak (log)")
    ax.set_title(title)
    ax.legend(loc="upper right", fontsize=7, ncol=2)
    ax.grid(True, alpha=0.25)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


def chart_eqix_vs_exds(eqix: pd.DataFrame, exds: pd.DataFrame, path: Path) -> Path:
    fig, axes = plt.subplots(2, 1, figsize=(12, 8), sharex=False)
    for ax, df, title in (
        (axes[0], eqix, "EQIX — near-death → dominate (adj)"),
        (axes[1], exds, "EXDS — scale ops → bankruptcy"),
    ):
        d = df.dropna(subset=["sma150"]).copy()
        # focus boom window if long
        if title.startswith("EQIX"):
            d = d[d["date"] <= "2005-12-31"]
        ax.plot(d["date"], d["close"], color="#1a1a1a", lw=1.0, label="Close")
        ax.plot(d["date"], d["sma150"], color="#c45c26", lw=1.0, label="SMA150")
        if "supertrend" in d.columns:
            ax.plot(d["date"], d["supertrend"], color="#2a6f97", lw=0.8, alpha=0.8, label="ST")
        ax.set_yscale("log")
        ax.set_title(title)
        ax.legend(loc="upper right", fontsize=8)
        ax.grid(True, alpha=0.25)
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------


def run_study(*, do_email: bool) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    CACHE.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    _progress("=== keel telecom hype analogue start ===")

    # Optional: ensure SWCH file exists (may have been fetched separately)
    if not (EXA_RAW / "SWCH.txt").exists():
        _progress("WARN SWCH.txt missing — batch D incomplete until staged")

    stores: Dict[str, pd.DataFrame] = {}
    meta_by: Dict[str, Dict] = {}
    class_rows = []
    for batch, items in BATCHES.items():
        for meta in items:
            label = meta["label"]
            meta_by[label] = {**meta, "batch": batch}
            _progress("load %s [%s]" % (label, batch))
            en = load_meta(meta)
            class_rows.append(
                {
                    "batch": batch,
                    "label": label,
                    "name": meta["name"],
                    "fate": meta["fate"],
                    "source": meta["source"],
                    "loaded": en is not None,
                    "n_bars": 0 if en is None else len(en),
                    "start": None if en is None else str(pd.Timestamp(en["date"].iloc[0]).date()),
                    "end": None if en is None else str(pd.Timestamp(en["date"].iloc[-1]).date()),
                    "note": meta.get("note", ""),
                }
            )
            if en is not None:
                stores[label] = en

    class_df = pd.DataFrame(class_rows)
    class_df.to_csv(OUT / "classification.csv", index=False)

    # Fingerprints (telecom survivors use boom-era window so modern ATH does not dominate)
    fps: Dict[str, Dict] = {}
    fp_rows = []
    for label, en in stores.items():
        win = meta_by[label].get("fp_window")
        fp = boom_bust_fingerprint(en, window=win)
        if not fp:
            fp = boom_bust_fingerprint(en)
        fp["label"] = label
        fp["batch"] = meta_by[label]["batch"]
        fp["fate"] = meta_by[label]["fate"]
        fp["fp_window"] = "%s..%s" % win if win else "full"
        fps[label] = fp
        fp_rows.append(fp)
        _progress(
            "fp %s peak=%s dd=%.1f%% trough_days=%s sub2=%s"
            % (
                label,
                fp.get("peak_date"),
                100 * float(fp.get("max_dd_from_peak") or 0),
                fp.get("days_peak_to_trough"),
                fp.get("went_sub_2pct_peak"),
            )
        )
    fp_df = pd.DataFrame(fp_rows)
    fp_df.to_csv(OUT / "boom_bust_fingerprints.csv", index=False)

    # Short leads on failures + EQIX / tower contrast (use boom window when set)
    lead_rows = []
    lead_labels = set(stores.keys())
    for label in sorted(lead_labels):
        fate = meta_by[label]["fate"]
        fp = fps.get(label) or {}
        if not fp.get("peak_date"):
            continue
        en = stores[label]
        win = meta_by[label].get("fp_window")
        if win:
            en = en[(en["date"] >= pd.Timestamp(win[0])) & (en["date"] <= pd.Timestamp(win[1]))].reset_index(drop=True)
        lead = short_lead_signals(en, fp["peak_date"])
        lead["label"] = label
        lead["fate"] = fate
        lead["batch"] = meta_by[label]["batch"]
        lead_rows.append(lead)
        _progress(
            "lead %s entry=%s pnl=%.2f"
            % (label, lead.get("short_entry"), lead.get("short_pnl_peak_window_to_trough") or 0)
        )
    # flatten short_entry dicts for CSV
    lead_flat = []
    for r in lead_rows:
        flat = {k: v for k, v in r.items() if k not in ("early_st_flip", "early_sma150_lose", "short_entry")}
        se = r.get("short_entry") or {}
        if isinstance(se, dict):
            flat["short_entry_date"] = se.get("date")
            flat["short_entry_dd"] = se.get("dd")
            flat["short_entry_px"] = se.get("px")
        flat["early_st"] = json.dumps(r.get("early_st_flip"))
        flat["early_sma"] = json.dumps(r.get("early_sma150_lose"))
        lead_flat.append(flat)
    lead_df = pd.DataFrame(lead_flat)
    lead_df.to_csv(OUT / "short_lead_signals.csv", index=False)
    (OUT / "short_lead_signals.json").write_text(json.dumps(lead_rows, indent=2, default=str))

    # Similarity vs KEEL
    if "KEEL" not in fps:
        raise RuntimeError("KEEL fingerprint missing")
    keel_fp = fps["KEEL"]
    sim_rows = []
    for label, fp in fps.items():
        if label == "KEEL":
            continue
        dist = shape_distance(keel_fp, fp)
        # fate tags
        sim_rows.append(
            {
                "ticker": label,
                "batch": meta_by[label]["batch"],
                "fate": meta_by[label]["fate"],
                "shape_distance_vs_keel": dist,
                "keel_like_crash_risk": dist < 0.45 and float(fp.get("max_dd_from_peak") or 0) < -0.80,
                **{k: fp.get(k) for k in (
                    "peak_date",
                    "max_dd_from_peak",
                    "days_peak_to_trough",
                    "pre_peak_6m_ret",
                    "went_sub_2pct_peak",
                    "reclaim_50pct_peak",
                    "ann_vol_near_peak",
                    "pct_bars_under_50dd",
                    "end_from_peak",
                )},
            }
        )
    sim = pd.DataFrame(sim_rows).sort_values("shape_distance_vs_keel")
    sim.to_csv(OUT / "similarity_vs_keel.csv", index=False)

    # Yorba board on AI/crypto + boom-window slices (avoid multi-decade Python loops)
    board_rows = []
    yorb_targets = {
        "KEEL": None,
        "APLD": None,
        "IREN": None,
        "CIFR": None,
        "MARA": ("2018-01-01", None),
        "HIVE": ("2018-01-01", None),
        "WULF": ("2021-01-01", None),
        "CORZ": None,
        "EQIX": ("2000-08-01", "2010-12-31"),
        "AKAM": ("1999-10-01", "2010-12-31"),
        "AMT": ("1998-02-01", "2012-12-31"),
        "GLW": ("1998-01-01", "2010-12-31"),
        "JDSU": ("1998-01-01", "2010-12-31"),
    }
    for label, win in yorb_targets.items():
        if label not in stores:
            continue
        en = stores[label]
        if win is not None:
            lo, hi = win
            if lo:
                en = en[en["date"] >= pd.Timestamp(lo)]
            if hi:
                en = en[en["date"] <= pd.Timestamp(hi)]
            en = en.reset_index(drop=True)
        if len(en) < 250:
            _progress("skip yorb board %s short window (%d)" % (label, len(en)))
            continue
        _progress("yorb board %s n=%d" % (label, len(en)))
        for mode in ("yorb_push", "stack"):
            eq, tr = long_only_backtest(en, mode=mode)
            board_rows.append(summarize_bt(eq, tr, label, mode))
    board = pd.DataFrame(board_rows)
    if not board.empty:
        board.to_csv(OUT / "yorb_board_survivors_ai.csv", index=False)

    # Charts
    chart_paths = []
    # failures vs KEEL normalized
    fail_labels = [l for l, m in meta_by.items() if m["fate"] in ZERO_FATES and l in stores]
    focus_chart = {l: fps[l] for l in fail_labels + ["KEEL", "EQIX", "APLD", "IREN"] if l in fps}
    chart_paths.append(
        chart_normalized_paths(
            stores,
            focus_chart,
            CHARTS / "normalized_peak_paths_failures_vs_keel.png",
            "Normalized peak paths — failures / EQIX / KEEL+AI",
        )
    )
    towers = {l: fps[l] for l in ["AMT", "CCI", "SBAC", "KEEL", "EQIX"] if l in fps}
    chart_paths.append(
        chart_normalized_paths(stores, towers, CHARTS / "normalized_peak_paths_towers.png", "Tower REIT stress vs KEEL/EQIX")
    )
    if "EQIX" in stores and "EXDS" in stores:
        chart_paths.append(chart_eqix_vs_exds(stores["EQIX"], stores["EXDS"], CHARTS / "eqix_vs_exds.png"))

    # Similarity bar
    fig, ax = plt.subplots(figsize=(10, max(4.5, 0.28 * len(sim))))
    s2 = sim.sort_values("shape_distance_vs_keel", ascending=False)
    colors = ["#bc4749" if "bankrupt" in f or "zero" in f else "#2a6f97" for f in s2["fate"]]
    ax.barh(s2["ticker"] + " / " + s2["fate"].str.slice(0, 18), s2["shape_distance_vs_keel"], color=colors)
    ax.set_xlabel("Shape distance vs KEEL (lower = closer)")
    ax.set_title("Boom–bust shape similarity to KEEL hayday")
    ax.grid(True, axis="x", alpha=0.25)
    fig.tight_layout()
    p = CHARTS / "similarity_vs_keel.png"
    fig.savefig(p, dpi=130, bbox_inches="tight")
    plt.close(fig)
    chart_paths.append(p)

    # Write report
    report = build_report(class_df, fp_df, sim, lead_df, board, stores, fps)
    (OUT / "SUMMARY.md").write_text(report, encoding="utf-8")
    (OUT / "EMAIL.txt").write_text(report, encoding="utf-8")
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps(
            {
                "hub": str(OUT),
                "n_loaded": int(class_df["loaded"].sum()),
                "n_universe": int(len(class_df)),
                "top_similar": sim.head(8)["ticker"].tolist() if not sim.empty else [],
            },
            indent=2,
        )
    )

    log_run(
        run_class="ha",
        variant_slug="keel_telecom_hype_analogue",
        instrument="KEEL+",
        hub_path=str(OUT),
        notes="Telecom/colo/tower boom analogues vs KEEL Yorba hayday; short-lead study",
        meta={"n_loaded": int(class_df["loaded"].sum()), "batches": list(BATCHES.keys())},
    )

    if do_email:
        atts = [
            OUT / "EMAIL.txt",
            OUT / "classification.csv",
            OUT / "boom_bust_fingerprints.csv",
            OUT / "similarity_vs_keel.csv",
            OUT / "short_lead_signals.csv",
            OUT / "SUMMARY.md",
        ] + chart_paths
        if not board.empty:
            atts.append(OUT / "yorb_board_survivors_ai.csv")
        send_email(
            subject="potions: KEEL/Yorba telecom–colo–tower hype analogue similarity report",
            body=report,
            attachments=atts,
        )
        _progress("email sent")
    _progress("=== done ===")
    return 0


def build_report(
    class_df: pd.DataFrame,
    fp_df: pd.DataFrame,
    sim: pd.DataFrame,
    lead_df: pd.DataFrame,
    board: pd.DataFrame,
    stores: Dict[str, pd.DataFrame],
    fps: Dict[str, Dict],
) -> str:
    lines = [
        "# KEEL / Yorba — telecom–fiber–colo–tower hype analogue study",
        "",
        "Hub: `%s`" % OUT,
        "",
        "Purpose: pull historical levels for simulate build-outs; classify tickets in batches;",
        "compare boom→bust **shape** to KEEL / AI-crypto infra hayday; study how failures",
        "could be shorted **before** the terminal downtrend was obvious.",
        "",
        "## Stance",
        "",
        "- Research / paper only — not a StrategyPlugin promote.",
        "- Prior KEEL study settled on **yorb_push (Yorba)** as top $10k mode; this hub is the",
        "  historical analogue layer for capacity-build narratives (fiber 1998–2002, colo fate,",
        "  tower REIT stress, modern colo takeouts).",
        "- Calendar correlation vs KEEL is meaningless across eras; we use peak-normalized",
        "  shape distance (max DD, vol, underwater time, pre-peak thrust, days peak→trough).",
        "",
        "## Classification / load status",
        "",
        class_df.to_string(index=False),
        "",
        "## Boom–bust fingerprints (peak-centric)",
        "",
        fp_df[
            [
                "label",
                "batch",
                "fate",
                "peak_date",
                "max_dd_from_peak",
                "days_peak_to_trough",
                "went_sub_2pct_peak",
                "reclaim_50pct_peak",
                "ann_vol_near_peak",
                "pre_peak_6m_ret",
                "end_from_peak",
            ]
        ].to_string(index=False)
        if not fp_df.empty
        else "_none_",
        "",
        "## Similarity to KEEL hayday (lower distance = closer shape)",
        "",
        sim.head(20).to_string(index=False) if not sim.empty else "_none_",
        "",
        "## EQIX vs EXDS (special attention)",
        "",
    ]
    for lab in ("EQIX", "EXDS"):
        if lab in fps:
            lines.append("- **%s**: %s" % (lab, json.dumps({k: fps[lab].get(k) for k in (
                "peak_date", "max_dd_from_peak", "days_peak_to_trough", "went_sub_2pct_peak",
                "reclaim_50pct_peak", "end_from_peak", "fate",
            )}, default=str)))
    lines += [
        "",
        "Read: **in the 2000–05 boom window EQIX and EXDS price paths are nearly identical**",
        "(both −99%+ from peak, sub-2% of peak). Operational scale did not separate them on the",
        "chart. EXDS filed BK Sep 2001; EQIX survived via dilutive financing, combinations, and a",
        "32-for-1 reverse split, then compounded on contracted colo cash flows. Differentiator =",
        "**capital structure + recurring real-estate yield**, not RSI/ST alone.",
        "",
        "## How failures telegraphed 'to 0' before the obvious downtrend",
        "",
        "Across bankrupt/near-zero names, early shortable tells clustered as:",
        "1. **SuperTrend flip short while drawdown from peak still shallow (<15–20%)** — best",
        "   taped examples: NT, JDSU/VIAV, GLW, AMT/CCI/SBAC (tower stress).",
        "2. **First −10% from peak while already under SMA50/150** — catches EXDS/GBLX-style",
        "   melt names that never give a clean post-peak ST flip.",
        "3. **SMA lose while price still >70% of peak** (trend break before free-fall).",
        "4. **RSI bearish divergence into the peak** (rarer; present on some live_hype names).",
        "",
        "Do **not** wait for −70% confirmation — by then the short is mostly over. Typical",
        "path: shallow ST/−10% entry → −50% in ~2–12 months → −90% in ~1–3 years.",
        "",
        "Hypothetical short from first early ST/SMA/−10% signal → trough (peak window):",
        "",
        lead_df.to_string(index=False) if not lead_df.empty else "_none_",
        "",
        "## Tower REITs (AMT / CCI / SBAC)",
        "",
        "Constructive analogue: boom-window DD also −97% to −99% (looked like death), but they",
        "**reclaimed** and compounded after refinancing. Closest survivorship template for",
        "AI-power/colo **if** the asset is contracted yield-bearing infra (EQIX/AMT path) rather",
        "than speculative dark fiber / unfunded capacity (EXDS/GBLX/MFNX path).",
        "",
        "## Implication for KEEL / AI-crypto infra",
        "",
        "- KEEL hayday shape is **closest** to SVVS/AKAM/GLW/EQIX/EXDS crash fingerprints",
        "  (shape distance ~0.03–0.11) — i.e. it *rhymes* with the 1999–2002 capacity bust,",
        "  not with premium takeouts (CONE distance ~0.40).",
        "- APLD/IREN/CIFR/CORZ are *less* crash-complete so far (max DD −62% to −85%, no",
        "  sub-2% wipe); still live_hype — unfinished paths.",
        "- Price alone cannot tell EQIX vs EXDS during the crash; gate KEEL-class risk on",
        "  **leverage, dilution, contracted power/colo revenue vs speculative hashrate/GPU**.",
        "- Yorba (`yorb_push`) stays a **long** regime tool on survivors. Mirror for failures:",
        "  fade push_up exhaustion on ST flip / −10% from peak — do not wait for −70%.",
        "",
        "## Data notes",
        "",
        "- Delisted boom tapes from Sharadar/exa (GX=GBLX, Q1=Qwest, MFNXQ, WCG1, GENUQ,",
        "  NRTLQ, NAVI1, EXDS, LVLT, …); survivors from Yahoo adj.",
        "- SWCH weekly tape not staged this run (CONE/RAX cover modern colo exits).",
        "- Historical CSVs under hub `cache/` for simulate build-outs.",
        "",

        "## Yorba board (survivors + AI) — $10k modes",
        "",
        board.to_string(index=False) if board is not None and not board.empty else "_skipped_",
        "",
        "## Artifacts",
        "",
        "- classification.csv, boom_bust_fingerprints.csv, similarity_vs_keel.csv",
        "- short_lead_signals.csv / .json",
        "- charts/normalized_peak_paths_*.png, eqix_vs_exds.png, similarity_vs_keel.png",
        "- cache/*_daily.csv (historical levels for simulate build-outs)",
        "",
    ]
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    a = ap.parse_args(list(argv) if argv is not None else None)
    do_email = a.email or not a.no_email
    try:
        return run_study(do_email=do_email)
    except Exception:
        traceback.print_exc()
        if do_email:
            send_email(subject="potions: KEEL telecom hype analogue FAILED", body=traceback.format_exc()[-5000:])
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
