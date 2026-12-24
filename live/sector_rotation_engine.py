"""Sector-rotation research engine.

Builds 8 industry baskets from a liquidity-selected, survivorship-safe universe,
scores each member and each basket daily, classifies a regime label per basket,
and emits append-only weekly CSVs + a markdown report + charts.

Design guarantees
-----------------
* No look-ahead: every feature at bar t uses only data through the close of t
  (trailing windows / .shift(+k) only; never .shift(-k)).  The quarterly
  membership snapshot is point-in-time (built from data <= the selection date).
* Deterministic / rerunnable: same inputs -> same outputs.  Stable sorts only.
* All weights & thresholds live in config.yaml; universe in universe.csv.

Data: Yahoo daily adjusted OHLCV (chart API, 24h cache).  Research only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import requests
import yaml

from .build_ym_1m_atr_supertrend_sample import compute_supertrend
from .notify_email import send_email
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "sector_rotation_engine"
CACHE = OUT / "cache"
CHARTS = OUT / "charts"

INDICATOR_VERSIONS = {
    "sma": "rolling_mean_v1",
    "supertrend": "atr_ewm_v1 (build_ym_1m_atr_supertrend_sample.compute_supertrend)",
    "rsi": "wilder_ewm_v1",
    "yorb": "janmar_opening_range_regime_v1",
    "keel": "rsi_washout_sma150_reclaim_st_long_v1",
    "bottom_score": "composite_depth_reclaim_stflip_vol_v1",
    "engine": "sector_rotation_engine_v1",
}

LABELS = ["OVERHEATED", "TRENDING", "EARLY_TURN", "DEAD_BOTTOMING", "DEAD", "NEUTRAL"]
LABEL_COLORS = {
    "OVERHEATED": "#d1495b",
    "TRENDING": "#2a9d8f",
    "EARLY_TURN": "#e9c46a",
    "DEAD_BOTTOMING": "#9d4edd",
    "DEAD": "#6c757d",
    "NEUTRAL": "#dee2e6",
}


# ---------------------------------------------------------------------------
# Logging / config
# ---------------------------------------------------------------------------
def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def load_config() -> Dict:
    with (OUT / "config.yaml").open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def load_universe() -> pd.DataFrame:
    u = pd.read_csv(OUT / "universe.csv")
    u["ticker"] = u["ticker"].astype(str).str.strip().str.upper()
    u["industry"] = u["industry"].astype(str).str.strip()
    return u


# ---------------------------------------------------------------------------
# Loader + indicators
# ---------------------------------------------------------------------------
def rsi_wilder(close: pd.Series, length: int = 14) -> pd.Series:
    delta = close.diff()
    up = delta.clip(lower=0.0)
    down = (-delta).clip(lower=0.0)
    avg_up = up.ewm(alpha=1.0 / length, adjust=False, min_periods=length).mean()
    avg_down = down.ewm(alpha=1.0 / length, adjust=False, min_periods=length).mean()
    rs = avg_up / avg_down.replace(0.0, np.nan)
    return 100.0 - (100.0 / (1.0 + rs))


def load_yahoo_daily(ticker: str, start: str, cache_hours: float) -> pd.DataFrame:
    cache = CACHE / ("%s_%s_daily.csv" % (ticker.replace(".", "_").replace("-", "_"), start[:4]))
    cache.parent.mkdir(parents=True, exist_ok=True)
    if cache.exists():
        age_h = (dt.datetime.now().timestamp() - cache.stat().st_mtime) / 3600.0
        if age_h < cache_hours:
            df = pd.read_csv(cache, parse_dates=["date"])
            return df if len(df) else df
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


def enrich_ticker(df: pd.DataFrame, cfg: Dict) -> pd.DataFrame:
    ind = cfg["indicators"]
    out = df.copy().sort_values("date").reset_index(drop=True)
    close = out["close"].astype(float)
    out["sma_fast"] = close.rolling(ind["sma_fast"], min_periods=ind["sma_fast"]).mean()
    out["sma150"] = close.rolling(ind["sma_trend"], min_periods=ind["sma_trend"]).mean()
    out["rsi14"] = rsi_wilder(close, ind["rsi_len"])
    # weekly RSI reindexed to daily (causal: last completed weekly close)
    wk = out.set_index("date")["close"].resample("W-FRI").last()
    wrsi = rsi_wilder(wk, ind["rsi_len"])
    out["rsi_weekly"] = wrsi.reindex(pd.DatetimeIndex(out["date"]), method="ffill").to_numpy()
    st = compute_supertrend(out, atr_len=ind["atr_len"], multiplier=ind["atr_mult"])
    out["supertrend"] = st["supertrend"]
    out["st_dir"] = st["supertrend_trend"]
    out["above_sma150"] = close > out["sma150"]
    out["dist_sma150"] = close / out["sma150"] - 1.0
    peak = close.cummax()
    out["dd_from_peak"] = close / peak - 1.0
    vol_ma = out["volume"].rolling(50, min_periods=20).mean()
    out["vol_ratio"] = out["volume"] / vol_ma.replace(0, np.nan)
    out["dollar_vol"] = close * out["volume"]
    out["dollar_vol_med"] = out["dollar_vol"].rolling(
        cfg["selection"]["dollar_vol_window"], min_periods=cfg["selection"]["dollar_vol_window"] // 2
    ).median()
    # yearly opening-range (Jan-Mar) regime
    out["year"] = out["date"].dt.year
    out["month"] = out["date"].dt.month
    or_rows = []
    for y, g in out.groupby("year"):
        orb = g[g["month"] <= 3]
        if len(orb) < 20:
            or_rows.append({"year": int(y), "or_high": np.nan, "or_low": np.nan})
        else:
            or_rows.append({"year": int(y), "or_high": float(orb["high"].max()), "or_low": float(orb["low"].min())})
    out = out.merge(pd.DataFrame(or_rows), on="year", how="left")
    yorb = np.where(
        out["month"] <= 3,
        0,
        np.where(close > out["or_high"], 1, np.where(close < out["or_low"], -1, 0)),
    )
    out["yorb_score"] = yorb.astype(float)
    # keel reclaim/trend-stack boolean
    ks = cfg["keel_signal"]
    rsi_min = out["rsi14"].rolling(ks["washout_lookback"], min_periods=1).min()
    out["keel_signal"] = (
        (rsi_min <= ks["rsi_washout"])
        & out["above_sma150"].fillna(False)
        & (out["st_dir"] > 0)
        & (out["yorb_score"] >= 0)
    ).astype(float)
    # bottom_score (0-1) composite
    bw = ind["bottom_weights"]
    depth = (-out["dd_from_peak"] / ind["bottom_dd_ref"]).clip(0, 1)
    rsi_turn = ((out["rsi14"] - 30.0) / 25.0).clip(0, 1)
    was_oversold = (out["rsi14"].rolling(20, min_periods=1).min() < 35).astype(float)
    depth_rsi = (depth * rsi_turn * was_oversold).clip(0, 1)
    reclaim = (close / out["sma_fast"]).clip(0.7, 1.1)
    reclaim = ((reclaim - 0.7) / 0.4).clip(0, 1)
    st_flip_up = ((out["st_dir"] > 0) & (out["st_dir"].rolling(15, min_periods=1).min() < 0)).astype(float)
    vol_dry_pick = ((out["vol_ratio"].rolling(5, min_periods=1).mean() > 1.2)
                    & (out["vol_ratio"].shift(5).rolling(20, min_periods=1).mean() < 1.0)).astype(float)
    in_dd = (out["dd_from_peak"] < -0.20).astype(float)
    out["bottom_score"] = (in_dd * (
        bw["depth_rsi_turn"] * depth_rsi
        + bw["reclaim_fast_ma"] * reclaim
        + bw["supertrend_flip_up"] * st_flip_up
        + bw["volume_dryup_pickup"] * vol_dry_pick
    )).clip(0, 1)
    return out


# ---------------------------------------------------------------------------
# Panels
# ---------------------------------------------------------------------------
def build_panels(stores: Dict[str, pd.DataFrame], master: pd.DatetimeIndex, cols: Sequence[str]) -> Dict[str, pd.DataFrame]:
    panels: Dict[str, pd.DataFrame] = {}
    for c in cols:
        series = {}
        for tk, df in stores.items():
            s = df.set_index("date")[c]
            s = s[~s.index.duplicated(keep="last")]
            series[tk] = s.reindex(master)
        panels[c] = pd.DataFrame(series, index=master)
    return panels


# ---------------------------------------------------------------------------
# Quarterly point-in-time membership selection
# ---------------------------------------------------------------------------
def quarter_starts(master: pd.DatetimeIndex) -> List[pd.Timestamp]:
    df = pd.DataFrame(index=master)
    df["q"] = df.index.to_period("Q")
    return [g.index[0] for _, g in df.groupby("q")]


def select_membership(
    uni: pd.DataFrame, close_p: pd.DataFrame, dvol_p: pd.DataFrame, master: pd.DatetimeIndex, cfg: Dict
) -> Tuple[Dict[str, pd.DataFrame], pd.DataFrame]:
    """Top-N by 60d median $-volume per industry, re-selected quarterly, PIT.

    Returns per-industry boolean membership masks (date x ticker) and a tidy
    membership-snapshot table (one row per selection_date/industry/ticker).
    """
    sel = cfg["selection"]
    n = sel["n_per_basket"]
    qs = quarter_starts(master)
    industries = sorted(uni["industry"].unique())
    masks: Dict[str, pd.DataFrame] = {
        ind: pd.DataFrame(False, index=master, columns=sorted(uni[uni["industry"] == ind]["ticker"]))
        for ind in industries
    }
    snap_rows: List[Dict] = []
    for qi, d in enumerate(qs):
        d_end = qs[qi + 1] if qi + 1 < len(qs) else master[-1] + pd.Timedelta(days=1)
        for ind in industries:
            cands = sorted(uni[uni["industry"] == ind]["ticker"])
            cands = [c for c in cands if c in close_p.columns]
            px = close_p.loc[d, cands] if d in close_p.index else pd.Series(dtype=float)
            dv = dvol_p.loc[d, cands] if d in dvol_p.index else pd.Series(dtype=float)
            rows = []
            for c in cands:
                p = px.get(c, np.nan)
                v = dv.get(c, np.nan)
                if not (np.isfinite(p) and np.isfinite(v)):
                    continue
                if p < sel["min_price"] or v < sel["min_dollar_vol"]:
                    continue
                rows.append((c, float(v), float(p)))
            # stable sort: $-vol desc, then ticker asc
            rows.sort(key=lambda r: (-r[1], r[0]))
            picked = rows[:n]
            for rank, (c, v, p) in enumerate(picked, start=1):
                masks[ind].loc[d:d_end - pd.Timedelta(days=1), c] = True
                snap_rows.append(
                    {"selection_date": d, "industry": ind, "ticker": c, "dollar_vol_med": v, "price": p, "rank": rank}
                )
    snap = pd.DataFrame(snap_rows)
    return masks, snap


# ---------------------------------------------------------------------------
# STEP 1 — member trend score
# ---------------------------------------------------------------------------
def rsi_regime_factor(rsi: pd.DataFrame, cfg: Dict) -> pd.DataFrame:
    rr = cfg["rsi_regime"]
    f = pd.DataFrame(0.0, index=rsi.index, columns=rsi.columns)
    f = f.mask((rsi >= rr["trend_lo"]) & (rsi <= rr["trend_hi"]), 1.0)
    f = f.mask(rsi > rr["trend_hi"], rr["overbought_factor"])
    f = f.mask((rsi >= rr["rebuild_lo"]) & (rsi < rr["trend_lo"]), rr["rebuild_factor"])
    f = f.mask(rsi < rr["dead_below"], 0.0)
    return f.where(rsi.notna(), 0.0)


def member_trend_score(panels: Dict[str, pd.DataFrame], cfg: Dict) -> Dict[str, pd.DataFrame]:
    w = cfg["trend_score_weights"]
    sma_state = panels["above_sma150"].astype(float)
    st_up = (panels["st_dir"] > 0).astype(float).where(panels["st_dir"].notna(), 0.0)
    keel = panels["keel_signal"].fillna(0.0)
    yorb_up = (panels["yorb_score"] > 0).astype(float).where(panels["yorb_score"].notna(), 0.0)
    rsi_fac = rsi_regime_factor(panels["rsi14"], cfg)
    rs_pct = panels["rs_pct"].fillna(0.0)
    comp = {
        "sma150_state": w["sma150_state"] * sma_state,
        "supertrend_up": w["supertrend_up"] * st_up,
        "keel_signal": w["keel_signal"] * keel,
        "yorb_signal": w["yorb_signal"] * yorb_up,
        "rsi_regime": w["rsi_regime"] * rsi_fac,
        "rel_strength": w["rel_strength"] * rs_pct,
    }
    score = sum(comp.values())
    # only score where the ticker has price that day
    valid = panels["close"].notna()
    score = score.where(valid, np.nan)
    comp = {k: v.where(valid, np.nan) for k, v in comp.items()}
    comp["trend_score"] = score
    return comp


# ---------------------------------------------------------------------------
# STEP 2 — basket metrics
# ---------------------------------------------------------------------------
def _index_from_returns(ret: pd.Series) -> pd.Series:
    r = ret.fillna(0.0)
    first = ret.first_valid_index()
    idx = 100.0 * (1.0 + r).cumprod()
    if first is not None:
        idx[idx.index < first] = np.nan
    return idx


def basket_metrics(
    panels: Dict[str, pd.DataFrame],
    masks: Dict[str, pd.DataFrame],
    comp: Dict[str, pd.DataFrame],
    spy: pd.Series,
    cfg: Dict,
) -> Dict[str, pd.DataFrame]:
    ind_cfg = cfg["indicators"]
    tw = ind_cfg["trail_windows"]
    rs_win = ind_cfg["rs_window"]
    ret = panels["ret"]
    close = panels["close"]
    above = panels["above_sma150"]
    stdir = panels["st_dir"]
    rsi = panels["rsi14"]
    bottom = panels["bottom_score"]
    trail = {wn: close / close.shift(wn) - 1.0 for wn in tw}
    spy_rs = spy / spy.shift(rs_win) - 1.0
    master = panels["close"].index

    out: Dict[str, pd.DataFrame] = {}
    for ind, mask in masks.items():
        cols = [c for c in mask.columns if c in close.columns]
        m = mask[cols]
        memb_ret = ret[cols].where(m)
        # equal-weight index
        ew_ret = memb_ret.mean(axis=1, skipna=True)
        ew_idx = _index_from_returns(ew_ret)
        # cap-weight proxy (60d median $-vol as-of, normalized among members)
        wdv = panels["dollar_vol_med"][cols].where(m)
        wsum = wdv.sum(axis=1)
        cw_ret = (memb_ret * wdv).sum(axis=1) / wsum.replace(0, np.nan)
        cw_idx = _index_from_returns(cw_ret)
        n_members = m.sum(axis=1)
        breadth_sma = above[cols].where(m).mean(axis=1, skipna=True)
        breadth_st = (stdir[cols] > 0).where(m & stdir[cols].notna()).mean(axis=1, skipna=True)
        breadth_rsi = (rsi[cols] > 50).where(m & rsi[cols].notna()).mean(axis=1, skipna=True)
        med_score = comp["trend_score"][cols].where(m).median(axis=1, skipna=True)
        med_dist = panels["dist_sma150"][cols].where(m).median(axis=1, skipna=True)
        med_bottom = bottom[cols].where(m).median(axis=1, skipna=True)
        pct_bottom = (bottom[cols] > cfg["indicators"]["bottom_threshold"]).where(m & bottom[cols].notna()).mean(axis=1, skipna=True)
        # basket index RSI + trend state
        bk_rsi = rsi_wilder(ew_idx.ffill(), ind_cfg["rsi_len"])
        bk_sma150 = ew_idx.rolling(ind_cfg["sma_trend"], min_periods=ind_cfg["sma_trend"]).mean()
        bk_above = ew_idx > bk_sma150
        synth = pd.DataFrame({"date": master, "high": ew_idx.ffill(), "low": ew_idx.ffill(), "close": ew_idx.ffill()})
        bk_st = compute_supertrend(synth, atr_len=ind_cfg["atr_len"], multiplier=ind_cfg["atr_mult"])["supertrend_trend"].to_numpy()
        # leader strength
        lead = {}
        for wn in tw:
            tr = trail[wn][cols].where(m)
            ranked = tr.apply(lambda row: row.dropna().sort_values(ascending=False), axis=1) if False else None
            top1 = tr.max(axis=1, skipna=True)
            # top3 mean: use rank
            top3 = tr.apply(lambda r: r.dropna().nlargest(3).mean() if r.notna().any() else np.nan, axis=1)
            lead[wn] = (top1, top3)
        med_perf60 = trail[rs_win][cols].where(m).median(axis=1, skipna=True)
        spread = lead[rs_win][1] - med_perf60
        # relative strength (index vs SPY over rs_win)
        bk_rs = (ew_idx / ew_idx.shift(rs_win) - 1.0) - spy_rs
        df = pd.DataFrame(
            {
                "ew_index": ew_idx,
                "cw_index": cw_idx,
                "n_members": n_members,
                "breadth_sma150": breadth_sma,
                "breadth_st": breadth_st,
                "breadth_rsi50": breadth_rsi,
                "median_trend_score": med_score,
                "median_dist_sma150": med_dist,
                "median_bottom_score": med_bottom,
                "pct_bottoming": pct_bottom,
                "basket_rsi": bk_rsi,
                "basket_above_sma150": bk_above,
                "basket_st_dir": bk_st,
                "top1_perf_20": lead[tw[0]][0],
                "top3_perf_20": lead[tw[0]][1],
                "top1_perf_60": lead[tw[1]][0],
                "top3_perf_60": lead[tw[1]][1],
                "top1_perf_120": lead[tw[2]][0],
                "top3_perf_120": lead[tw[2]][1],
                "leader_spread": spread,
                "rs_vs_spy": bk_rs,
            },
            index=master,
        )
        out[ind] = df

    # RS rank across the 8 baskets (1 = strongest)
    rs_mat = pd.DataFrame({ind: out[ind]["rs_vs_spy"] for ind in out}, index=master)
    rank = rs_mat.rank(axis=1, ascending=False, method="min")
    for ind in out:
        out[ind]["rs_rank"] = rank[ind]
    return out


# ---------------------------------------------------------------------------
# STEP 3 — classification (first-match-wins + debounce)
# ---------------------------------------------------------------------------
def classify_basket(df: pd.DataFrame, dist_p90: float, cfg: Dict) -> pd.DataFrame:
    cl = cfg["classification"]
    n = len(df)
    raw = np.array(["NEUTRAL"] * n, dtype=object)
    breadth = df["breadth_sma150"].to_numpy()
    rsi = df["basket_rsi"].to_numpy()
    med_dist = df["median_dist_sma150"].to_numpy()
    above = df["basket_above_sma150"].to_numpy()
    stdir = df["basket_st_dir"].to_numpy()
    rs_rank = df["rs_rank"].to_numpy()
    med_bottom = df["median_bottom_score"].to_numpy()
    spread = df["leader_spread"].to_numpy()
    idx_vals = df["ew_index"].to_numpy()
    sma_series = df["ew_index"].rolling(cfg["indicators"]["sma_trend"], min_periods=cfg["indicators"]["sma_trend"]).mean().to_numpy()

    lb = cl["early_turn_lookback"]
    narrow = np.zeros(n, dtype=bool)
    for i in range(n):
        b = breadth[i]
        if not np.isfinite(b):
            continue
        overheated = (
            (np.isfinite(rsi[i]) and rsi[i] >= cl["overheated_rsi"])
            or (np.isfinite(med_dist[i]) and np.isfinite(dist_p90) and med_dist[i] > dist_p90)
        ) and b > cl["overheated_breadth"]
        trending = (
            b >= cl["trending_breadth"]
            and bool(above[i])
            and (np.isfinite(stdir[i]) and stdir[i] > 0)
            and (np.isfinite(rs_rank[i]) and rs_rank[i] <= cl["trending_rs_rank_top"])
        )
        # early-turn: bottoming recently + breadth rising from low + reclaim/flip
        bottom_recent = False
        breadth_rise = False
        if i >= lb:
            bottom_recent = np.nanmax(med_bottom[i - lb : i + 1]) > cfg["indicators"]["bottom_threshold"]
            b0 = breadth[i - lb]
            breadth_rise = np.isfinite(b0) and (b0 < cl["early_turn_breadth_floor"]) and (b - b0 >= cl["early_turn_breadth_rise"])
        reclaim = bool(above[i]) or (np.isfinite(stdir[i]) and stdir[i] > 0)
        early = bottom_recent and breadth_rise and reclaim
        dead = (
            b < cl["dead_breadth"]
            and (not bool(above[i]))
            and (np.isfinite(stdir[i]) and stdir[i] < 0)
            and (np.isfinite(rs_rank[i]) and rs_rank[i] >= (8 - cl["dead_rs_rank_bottom"] + 1))
        )
        if overheated:
            raw[i] = "OVERHEATED"
            narrow[i] = np.isfinite(spread[i]) and spread[i] >= cl["narrow_spread"]
        elif trending:
            raw[i] = "TRENDING"
        elif early:
            raw[i] = "EARLY_TURN"
        elif dead:
            raw[i] = "DEAD_BOTTOMING" if (np.isfinite(med_bottom[i]) and med_bottom[i] > cfg["indicators"]["bottom_threshold"]) else "DEAD"
        else:
            raw[i] = "NEUTRAL"

    # debounce: require k consecutive identical raw labels before confirming a change
    k = cl["debounce_closes"]
    confirmed = np.array(["NEUTRAL"] * n, dtype=object)
    cur = "NEUTRAL"
    run_val = None
    run_len = 0
    for i in range(n):
        if raw[i] == run_val:
            run_len += 1
        else:
            run_val = raw[i]
            run_len = 1
        if run_len >= k and run_val != cur:
            cur = run_val
        confirmed[i] = cur
    res = df.copy()
    res["raw_label"] = raw
    res["label"] = confirmed
    res["prior_label"] = pd.Series(confirmed, index=df.index).shift(1)
    res["narrow_flag"] = narrow
    return res


# ---------------------------------------------------------------------------
# STEP 4 — early movers
# ---------------------------------------------------------------------------
def member_up_flip(panels: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Day a member first 'flips up' (ST -1->+1 OR reclaim SMA150 OR keel True)."""
    st = panels["st_dir"]
    above = panels["above_sma150"]
    keel = panels["keel_signal"].fillna(0.0)
    st_flip = (st > 0) & (st.shift(1) <= 0)
    sma_reclaim = above.fillna(False) & (~above.shift(1).fillna(False))
    keel_on = (keel > 0) & (keel.shift(1) <= 0)
    return (st_flip | sma_reclaim | keel_on).fillna(False)


def early_movers(
    baskets: Dict[str, pd.DataFrame],
    masks: Dict[str, pd.DataFrame],
    flips: pd.DataFrame,
    labels: Dict[str, pd.Series],
    cfg: Dict,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    master = flips.index
    rows: List[Dict] = []
    hit_rows: List[Dict] = []
    for ind, df in baskets.items():
        breadth = df["breadth_sma150"]
        crossed = (breadth >= 0.5) & (breadth.shift(1) < 0.5)
        flip_dates = list(master[crossed.fillna(False).to_numpy()])
        cols = [c for c in masks[ind].columns if c in flips.columns]
        lab = labels[ind]
        for fd in flip_dates:
            lo = fd - pd.Timedelta(days=130)  # ~90 trading days
            win = flips.loc[(flips.index >= lo) & (flips.index < fd), cols]
            mmask = masks[ind].loc[(masks[ind].index >= lo) & (masks[ind].index < fd), cols]
            win = win & mmask
            # first flip date per member in window
            firsts = []
            for c in cols:
                s = win[c]
                hit = s[s].index
                if len(hit):
                    firsts.append((c, hit[0]))
            firsts.sort(key=lambda x: (x[1], x[0]))
            for rank, (c, md) in enumerate(firsts[:3], start=1):
                lead_days = int((fd - md).days)
                # did basket reach TRENDING within 30/60 trading days after member flip?
                fwd = lab.loc[(lab.index > md)]
                fwd30 = fwd.iloc[:30] if len(fwd) else fwd
                fwd60 = fwd.iloc[:60] if len(fwd) else fwd
                t30 = bool((fwd30 == "TRENDING").any())
                t60 = bool((fwd60 == "TRENDING").any())
                rows.append(
                    {
                        "industry": ind,
                        "basket_flip_date": fd.date(),
                        "member": c,
                        "member_flip_date": md.date(),
                        "flip_order": rank,
                        "lead_days": lead_days,
                        "basket_trending_30d": t30,
                        "basket_trending_60d": t60,
                    }
                )
    em = pd.DataFrame(rows)
    if not em.empty:
        for ind, g in em.groupby("industry"):
            hit_rows.append(
                {
                    "industry": ind,
                    "n_early_signals": len(g),
                    "avg_lead_days": float(g["lead_days"].mean()),
                    "hit_rate_30d": float(g["basket_trending_30d"].mean()),
                    "hit_rate_60d": float(g["basket_trending_60d"].mean()),
                }
            )
        hit_rows.append(
            {
                "industry": "ALL",
                "n_early_signals": len(em),
                "avg_lead_days": float(em["lead_days"].mean()),
                "hit_rate_30d": float(em["basket_trending_30d"].mean()),
                "hit_rate_60d": float(em["basket_trending_60d"].mean()),
            }
        )
    return em, pd.DataFrame(hit_rows)


# ---------------------------------------------------------------------------
# STEP 5 — cycles
# ---------------------------------------------------------------------------
def cycle_stats(baskets: Dict[str, pd.DataFrame], labels: Dict[str, pd.Series]) -> pd.DataFrame:
    rows: List[Dict] = []
    for ind, df in baskets.items():
        lab = labels[ind]
        idx = df["ew_index"]
        ret = idx.pct_change()
        years = pd.Series(df.index.year, index=df.index)
        for yr, g in df.groupby(years):
            lseg = lab.loc[g.index]
            rseg = ret.loc[g.index]
            for L in LABELS:
                dmask = (lseg == L)
                ndays = int(dmask.sum())
                if ndays == 0:
                    continue
                # spells
                spells = []
                cur = 0
                for v in dmask.to_numpy():
                    if v:
                        cur += 1
                    elif cur:
                        spells.append(cur); cur = 0
                if cur:
                    spells.append(cur)
                lab_ret = float((1.0 + rseg.where(dmask, 0.0).fillna(0.0)).prod() - 1.0)
                sub = idx.loc[g.index].where(dmask)
                dd = float((sub / sub.cummax() - 1.0).min()) if sub.notna().any() else np.nan
                rows.append(
                    {
                        "industry": ind,
                        "year": int(yr),
                        "label": L,
                        "days": ndays,
                        "n_spells": len(spells),
                        "avg_spell_days": float(np.mean(spells)) if spells else 0.0,
                        "return_in_label": lab_ret,
                        "max_dd_in_label": dd,
                    }
                )
    return pd.DataFrame(rows)


def rotation_sequence(baskets: Dict[str, pd.DataFrame], labels: Dict[str, pd.Series]) -> pd.DataFrame:
    rows: List[Dict] = []
    inds = list(baskets.keys())
    any_df = baskets[inds[0]]
    years = sorted(set(any_df.index.year))
    for yr in years:
        first_trend = {}
        peak_date = {}
        for ind in inds:
            df = baskets[ind]
            g = df[df.index.year == yr]
            if g.empty:
                continue
            lab = labels[ind].loc[g.index]
            tdates = lab.index[lab == "TRENDING"]
            first_trend[ind] = tdates[0] if len(tdates) else pd.NaT
            idx = g["ew_index"]
            if idx.notna().any():
                peak_date[ind] = idx.idxmax()
        order_trend = sorted([(d, i) for i, d in first_trend.items() if pd.notna(d)])
        order_peak = sorted([(d, i) for i, d in peak_date.items() if pd.notna(d)])
        rows.append(
            {
                "year": yr,
                "first_to_trend": ",".join(i for _, i in order_trend[:4]),
                "first_to_peak": ",".join(i for _, i in order_peak[:4]),
            }
        )
    return pd.DataFrame(rows)


def leadlag_corr(baskets: Dict[str, pd.DataFrame]) -> Tuple[pd.DataFrame, pd.DataFrame]:
    inds = list(baskets.keys())
    wk = pd.DataFrame(
        {ind: baskets[ind]["ew_index"].resample("W-FRI").last().pct_change() for ind in inds}
    )
    contemp = wk.corr()
    # lead-lag: corr(A_t, B_{t+1}) -> A leads B if high
    lead = pd.DataFrame(index=inds, columns=inds, dtype=float)
    for a in inds:
        for b in inds:
            x = wk[a]
            y = wk[b].shift(-1)
            aligned = pd.concat([x, y], axis=1).dropna()
            lead.loc[a, b] = float(aligned.iloc[:, 0].corr(aligned.iloc[:, 1])) if len(aligned) > 30 else np.nan
    return contemp, lead


# ---------------------------------------------------------------------------
# Validation gates
# ---------------------------------------------------------------------------
def data_checks(stores: Dict[str, pd.DataFrame], master: pd.DatetimeIndex, cfg: Dict) -> pd.DataFrame:
    rows = []
    v = cfg["validation"]
    for tk, df in stores.items():
        d = df.sort_values("date")
        idx = pd.DatetimeIndex(d["date"])
        in_range = (idx >= master[0]) & (idx <= master[-1])
        covered = int(in_range.sum())
        expected = int(((master >= idx.min()) & (master <= idx.max())).sum()) if len(idx) else 0
        missing = max(expected - covered, 0)
        close = d["close"].astype(float)
        stale = int((close.diff() == 0).rolling(v["stale_price_days"]).sum().ge(v["stale_price_days"]).sum())
        ret = close.pct_change().abs()
        splits = int((ret > v["split_jump"]).sum())
        rows.append(
            {
                "ticker": tk,
                "n_bars": len(d),
                "start": str(idx.min().date()) if len(idx) else "",
                "end": str(idx.max().date()) if len(idx) else "",
                "missing_bars_est": missing,
                "stale_runs": stale,
                "jump_gt_%d%%" % int(v["split_jump"] * 100): splits,
            }
        )
    return pd.DataFrame(rows)


def label_stability(labels: Dict[str, pd.Series], baskets: Dict[str, pd.DataFrame], cfg: Dict) -> pd.DataFrame:
    rows = []
    for ind, lab in labels.items():
        wk = lab.resample("W-FRI").last().dropna()
        changes = int((wk != wk.shift(1)).sum())
        weeks = max(len(wk), 1)
        # average duration (days) per spell
        arr = lab.dropna().to_numpy()
        spells = []
        cur = 1
        for i in range(1, len(arr)):
            if arr[i] == arr[i - 1]:
                cur += 1
            else:
                spells.append(cur); cur = 1
        spells.append(cur)
        rows.append(
            {
                "industry": ind,
                "weekly_flips": changes,
                "weeks": weeks,
                "flip_rate": changes / weeks,
                "avg_label_duration_days": float(np.mean(spells)) if spells else 0.0,
                "pass_flip_gate": (changes / weeks) < cfg["validation"]["max_flip_rate"],
            }
        )
    return pd.DataFrame(rows)


def oos_forward_returns(
    baskets: Dict[str, pd.DataFrame], labels: Dict[str, pd.Series], panels: Dict[str, pd.DataFrame], masks: Dict[str, pd.DataFrame], cfg: Dict
) -> Tuple[pd.DataFrame, str]:
    """Forward basket-index returns by label on the out-of-sample (last 40%) span,
    vs an equal-weight all-universe benchmark."""
    v = cfg["validation"]
    fw = v["forward_weeks"]
    master = panels["close"].index
    split_i = int(len(master) * v["oos_train_frac"])
    oos_start = master[split_i]
    # EW all-universe daily return benchmark
    allret = panels["ret"].mean(axis=1, skipna=True)
    bench_fwd = {w: (1 + allret).rolling(w * 5).apply(np.prod, raw=True).shift(-(w * 5)) - 1 for w in fw}
    rows = []
    for ind, df in baskets.items():
        idx = df["ew_index"]
        lab = labels[ind]
        ret = idx.pct_change()
        fwd = {w: (1 + ret).rolling(w * 5).apply(np.prod, raw=True).shift(-(w * 5)) - 1 for w in fw}
        oos = df.index >= oos_start
        for L in LABELS:
            msk = (lab == L) & oos
            if int(msk.sum()) < 10:
                continue
            row = {"industry": ind, "label": L, "n_days_oos": int(msk.sum())}
            for w in fw:
                row["fwd_%dw" % w] = float(fwd[w][msk].mean())
                row["fwd_%dw_vs_bench" % w] = float((fwd[w][msk] - bench_fwd[w][msk]).mean())
            rows.append(row)
    tab = pd.DataFrame(rows)
    # pooled verdict across baskets (OOS), 4-week horizon
    verdict_lines = []
    if not tab.empty and "fwd_4w_vs_bench" in tab.columns:
        pooled = tab.groupby("label")["fwd_4w_vs_bench"].mean()
        oh = pooled.get("OVERHEATED", np.nan)
        tr = pooled.get("TRENDING", np.nan)
        dd = pooled.get("DEAD", np.nan)
        db = pooled.get("DEAD_BOTTOMING", np.nan)
        verdict_lines.append("OOS forward 4w excess vs EW-all-universe (pooled across baskets):")
        for L in ["TRENDING", "OVERHEATED", "EARLY_TURN", "DEAD_BOTTOMING", "DEAD", "NEUTRAL"]:
            if L in pooled.index:
                verdict_lines.append("  %-15s %+.2f%%" % (L, 100 * pooled[L]))
        oh_pred = (np.isfinite(oh) and np.isfinite(tr) and oh < tr)
        dead_pred = (np.isfinite(dd) and dd < 0)
        verdict_lines.append(
            "VERDICT: OVERHEATED underperforms TRENDING forward? %s. DEAD negative excess? %s."
            % ("YES" if oh_pred else "NO", "YES" if dead_pred else "NO")
        )
        if not oh_pred:
            verdict_lines.append("  -> OVERHEATED does NOT cleanly predict lower forward returns here; stated plainly.")
    return tab, "\n".join(verdict_lines)


# ---------------------------------------------------------------------------
# Append-only output helpers
# ---------------------------------------------------------------------------
def _r(x, n: int = 4):
    """Safe round: coerce to float, NaN on failure (object-dtype rows from iterrows)."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return np.nan
    return round(v, n) if np.isfinite(v) else np.nan


def _ri(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return np.nan
    return int(v) if np.isfinite(v) else np.nan


def append_csv(path: Path, df: pd.DataFrame, run_date: str) -> None:
    df = df.copy()
    df.insert(0, "run_date", run_date)
    if path.exists():
        old = pd.read_csv(path)
        old = old[old["run_date"] != run_date]
        df = pd.concat([old, df], ignore_index=True)
    df.to_csv(path, index=False)


# (charts + report + run wiring continue in part 2 — see sector_rotation_engine_report.py import)
from .sector_rotation_engine_charts import make_charts, build_report  # noqa: E402


def run(*, do_email: bool, quick: bool = False) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    CACHE.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    cfg = load_config()
    uni = load_universe()
    if quick:
        uni = uni.groupby("industry", group_keys=False).head(9).reset_index(drop=True)
        cfg["data"]["start"] = "2019-01-01"
        cfg["selection"]["n_per_basket"] = 6
    _progress("=== sector rotation engine start (quick=%s) ===" % quick)
    _progress("universe: %d candidates / %d industries" % (len(uni), uni["industry"].nunique()))

    # 1) load + enrich benchmark and all candidates
    start = cfg["data"]["start"]
    ch = cfg["data"]["cache_hours"]
    bench = cfg["data"]["bench"]
    _progress("load bench %s" % bench)
    spy_raw = load_yahoo_daily(bench, start, ch)
    spy = spy_raw.set_index("date")["close"].astype(float)

    stores: Dict[str, pd.DataFrame] = {}
    failed: List[str] = []
    for _, r in uni.iterrows():
        tk = r["ticker"]
        try:
            raw = load_yahoo_daily(tk, start, ch)
            if len(raw) < 60:
                failed.append("%s(short)" % tk); continue
            stores[tk] = enrich_ticker(raw, cfg)
        except Exception as exc:
            failed.append("%s(%s)" % (tk, str(exc)[:40]))
            _progress("FAIL load %s: %s" % (tk, exc))
    _progress("loaded %d / %d (failed: %s)" % (len(stores), len(uni), ", ".join(failed) or "none"))

    # 2) master calendar = SPY sessions within range
    master = pd.DatetimeIndex(sorted(spy.index[(spy.index >= pd.Timestamp(start))]))
    master = master[master <= max(df["date"].max() for df in stores.values())]
    spy = spy.reindex(master).ffill()

    feat_cols = [
        "close", "above_sma150", "st_dir", "rsi14", "rsi_weekly", "keel_signal",
        "yorb_score", "bottom_score", "dist_sma150", "dollar_vol_med", "dd_from_peak",
    ]
    panels = build_panels(stores, master, feat_cols)
    panels["ret"] = panels["close"].pct_change()
    panels["ret20"] = panels["close"] / panels["close"].shift(20) - 1.0
    panels["ret60"] = panels["close"] / panels["close"].shift(60) - 1.0
    # relative strength percentile vs universe (RS = ret_rswin - SPY_rswin)
    rs_win = cfg["indicators"]["rs_window"]
    ret_rs = panels["close"] / panels["close"].shift(rs_win) - 1.0
    spy_rs = spy / spy.shift(rs_win) - 1.0
    rel = ret_rs.sub(spy_rs, axis=0)
    panels["rs_pct"] = rel.rank(axis=1, pct=True)

    # 3) membership (PIT quarterly)
    uni_present = uni[uni["ticker"].isin(stores.keys())].copy()
    masks, snap = select_membership(uni_present, panels["close"], panels["dollar_vol_med"], master, cfg)
    append_csv(OUT / "membership_snapshots.csv", snap, str(master[-1].date()))
    _progress("membership snapshots: %d rows across %d quarters" % (len(snap), snap["selection_date"].nunique()))

    # 4) STEP 1 member trend score
    comp = member_trend_score(panels, cfg)

    # 5) STEP 2 basket metrics
    baskets = basket_metrics(panels, masks, comp, spy, cfg)

    # 6) STEP 3 classify (dist P90 from first 60% = in-sample)
    split_i = int(len(master) * cfg["validation"]["oos_train_frac"])
    labels: Dict[str, pd.Series] = {}
    dist_p90s: Dict[str, float] = {}
    for ind, df in baskets.items():
        insample = df["median_dist_sma150"].iloc[:split_i].dropna()
        p90 = float(insample.quantile(cfg["classification"]["overheated_dist_pctile"])) if len(insample) else np.nan
        dist_p90s[ind] = p90
        cl = classify_basket(df, p90, cfg)
        baskets[ind] = cl
        labels[ind] = cl["label"]
    _progress("classification complete; dist P90 (in-sample): %s"
              % {k: round(v, 3) for k, v in dist_p90s.items()})

    # 7) STEP 4 early movers
    flips = member_up_flip(panels)
    em, hit = early_movers(baskets, masks, flips, labels, cfg)

    # 8) STEP 5 cycles
    cyc = cycle_stats(baskets, labels)
    rot = rotation_sequence(baskets, labels)
    contemp, lead = leadlag_corr(baskets)

    # 9) validation gates
    dchk = data_checks(stores, master, cfg)
    stab = label_stability(labels, baskets, cfg)
    oos, oos_verdict = oos_forward_returns(baskets, labels, panels, masks, cfg)
    _progress("OOS verdict:\n%s" % oos_verdict)

    # 10) outputs (append-only, weekly)
    run_date = str(master[-1].date())
    wk_day = cfg["output"]["weekly_day"]
    # basket_weekly
    bw_rows = []
    for ind, df in baskets.items():
        idx = df["ew_index"]
        g = df.resample(wk_day).last()
        gret = idx.resample(wk_day).last()
        ytd = idx.groupby(idx.index.year).transform(lambda s: s / s.dropna().iloc[0] - 1.0 if s.dropna().size else np.nan)
        for d, row in g.iterrows():
            if not np.isfinite(_r(row.get("ew_index", np.nan))):
                continue
            sub = idx.loc[:d]
            r1 = float(sub.iloc[-1] / sub.iloc[-6] - 1.0) if len(sub) > 6 else np.nan
            r4 = float(sub.iloc[-1] / sub.iloc[-21] - 1.0) if len(sub) > 21 else np.nan
            r13 = float(sub.iloc[-1] / sub.iloc[-66] - 1.0) if len(sub) > 66 else np.nan
            bw_rows.append({
                "date": d.date(), "industry": ind, "label": row["label"], "prior_label": row["prior_label"],
                "trend_score": _r(row["median_trend_score"], 2),
                "breadth_sma150": _r(row["breadth_sma150"], 4),
                "breadth_st": _r(row["breadth_st"], 4),
                "rsi": _r(row["basket_rsi"], 2),
                "rs_rank": _ri(row["rs_rank"]),
                "top1_perf": _r(row["top1_perf_60"], 4),
                "top3_perf": _r(row["top3_perf_60"], 4),
                "bottom_score": _r(row["median_bottom_score"], 4),
                "ret_1w": _r(r1, 4),
                "ret_4w": _r(r4, 4),
                "ret_13w": _r(r13, 4),
                "ret_ytd": _r(ytd.loc[d], 4) if d in ytd.index else np.nan,
                # extra fields consumed by the report layer (breaks / health)
                "ew_index": _r(row["ew_index"], 4),
                "basket_st_dir": _ri(row["basket_st_dir"]),
                "basket_above_sma150": bool(row["basket_above_sma150"]) if pd.notna(row["basket_above_sma150"]) else False,
                "leader_spread": _r(row["leader_spread"], 4),
                "pct_bottoming": _r(row["pct_bottoming"], 4),
                "median_dist_sma150": _r(row["median_dist_sma150"], 4),
            })
    basket_weekly = pd.DataFrame(bw_rows)
    append_csv(OUT / "basket_weekly.csv", basket_weekly, run_date)

    # member_weekly (vectorized: weekly-resample panels, mask per industry, stack to long)
    bottom_thr = cfg["indicators"]["bottom_threshold"]
    oh_rsi = cfg["classification"]["overheated_rsi"]
    wk_mats = {
        "trend_score": comp["trend_score"].resample(wk_day).last(),
        "c_sma150_state": comp["sma150_state"].resample(wk_day).last(),
        "c_supertrend_up": comp["supertrend_up"].resample(wk_day).last(),
        "c_keel": comp["keel_signal"].resample(wk_day).last(),
        "c_yorb": comp["yorb_signal"].resample(wk_day).last(),
        "c_rsi_regime": comp["rsi_regime"].resample(wk_day).last(),
        "c_rel_strength": comp["rel_strength"].resample(wk_day).last(),
        "ret_20d": panels["ret20"].resample(wk_day).last(),
        "ret_60d": panels["ret60"].resample(wk_day).last(),
        "rsi14": panels["rsi14"].resample(wk_day).last(),
        "st_dir": panels["st_dir"].resample(wk_day).last(),
        "dist_sma150": panels["dist_sma150"].resample(wk_day).last(),
        "dd_from_peak": panels["dd_from_peak"].resample(wk_day).last(),
        "bottom_score": panels["bottom_score"].resample(wk_day).last(),
    }
    # early-mover flip dates per ticker (for a +/-60d flag)
    em_dates: Dict[str, np.ndarray] = {}
    if not em.empty:
        for c, g in em.groupby("member"):
            em_dates[c] = np.sort(pd.to_datetime(g["member_flip_date"]).values)
    mw_parts = []
    ts_wk = wk_mats["trend_score"]
    for ind, mask in masks.items():
        cols = [c for c in mask.columns if c in ts_wk.columns]
        if not cols:
            continue
        mw_mask = mask.resample(wk_day).last().reindex(ts_wk.index).fillna(False)[cols]
        base = ts_wk[cols].where(mw_mask).stack(dropna=True)
        if base.empty:
            continue
        idx = base.index  # MultiIndex (date, ticker)
        part = pd.DataFrame({"trend_score": base.values}, index=idx)
        for name, mat in wk_mats.items():
            if name == "trend_score":
                continue
            part[name] = mat[cols].stack(dropna=False).reindex(idx).values
        part = part.reset_index().rename(columns={"level_0": "date", "level_1": "ticker"})
        part["industry"] = ind
        mw_parts.append(part)
    member_weekly_full = pd.concat(mw_parts, ignore_index=True) if mw_parts else pd.DataFrame()
    if not member_weekly_full.empty:
        d = member_weekly_full
        d["flag_overheated"] = (d["rsi14"] >= oh_rsi).fillna(False)
        d["flag_bottoming"] = (d["bottom_score"] > bottom_thr).fillna(False)
        dt = pd.to_datetime(d["date"])
        em_flags = np.zeros(len(d), dtype=bool)
        for i, (tk, day) in enumerate(zip(d["ticker"].values, dt.values)):
            arr = em_dates.get(tk)
            if arr is not None and arr.size:
                lo = day - np.timedelta64(60, "D")
                em_flags[i] = bool(((arr > lo) & (arr <= day)).any())
        d["flag_early_mover"] = em_flags
        for col in ("trend_score", "c_sma150_state", "c_supertrend_up", "c_keel", "c_yorb", "c_rsi_regime", "c_rel_strength"):
            d[col] = d[col].round(2)
        for col in ("ret_20d", "ret_60d", "dist_sma150", "dd_from_peak", "bottom_score"):
            d[col] = d[col].round(4)
        d["rsi14"] = d["rsi14"].round(2)
        d["st_dir"] = d["st_dir"].round(0)
        d["date"] = dt.dt.date
        member_weekly = d[[
            "date", "ticker", "industry", "trend_score", "c_sma150_state", "c_supertrend_up",
            "c_keel", "c_yorb", "c_rsi_regime", "c_rel_strength", "flag_early_mover",
            "flag_overheated", "flag_bottoming", "ret_20d", "ret_60d", "rsi14", "st_dir",
            "dist_sma150", "dd_from_peak", "bottom_score",
        ]]
    else:
        member_weekly = pd.DataFrame()
    append_csv(OUT / "member_weekly.csv", member_weekly, run_date)

    # transitions
    tr_rows = []
    for ind, lab in labels.items():
        chg = lab[(lab != lab.shift(1)) & lab.shift(1).notna()]
        for d, to in chg.items():
            tr_rows.append({"date": d.date(), "industry": ind, "from_label": lab.shift(1).loc[d], "to_label": to})
    transitions = pd.DataFrame(tr_rows)
    append_csv(OUT / "transitions.csv", transitions, run_date)

    # basket_daily: daily index + trend state + breadth (for report per-industry charts / as-of)
    bd_rows = []

    def _numf(s):
        return pd.to_numeric(s, errors="coerce")

    for ind, df in baskets.items():
        ewi = _numf(df["ew_index"])
        bsma = ewi.rolling(cfg["indicators"]["sma_trend"], min_periods=cfg["indicators"]["sma_trend"]).mean()
        sub = pd.DataFrame({
            "date": df.index, "industry": ind,
            "ew_index": ewi.round(4), "basket_sma150": bsma.round(4),
            "basket_st_dir": _numf(df["basket_st_dir"]), "basket_above_sma150": df["basket_above_sma150"].astype(bool),
            "breadth_sma150": _numf(df["breadth_sma150"]).round(4), "breadth_st": _numf(df["breadth_st"]).round(4),
            "basket_rsi": _numf(df["basket_rsi"]).round(2), "rs_rank": _numf(df["rs_rank"]),
            "label": labels[ind].values,
        })
        bd_rows.append(sub[sub["ew_index"].notna()])
    pd.concat(bd_rows, ignore_index=True).to_csv(OUT / "basket_daily.csv", index=False)

    # supporting CSVs (overwrite — derived snapshots, not append series)
    cyc.to_csv(OUT / "cycles.csv", index=False)
    rot.to_csv(OUT / "rotation_sequence.csv", index=False)
    contemp.to_csv(OUT / "basket_corr_contemporaneous.csv")
    lead.to_csv(OUT / "basket_corr_leadlag_1w.csv")
    em.to_csv(OUT / "early_movers.csv", index=False)
    hit.to_csv(OUT / "early_mover_hitrate.csv", index=False)
    dchk.to_csv(OUT / "data_checks.csv", index=False)
    stab.to_csv(OUT / "label_stability.csv", index=False)
    oos.to_csv(OUT / "oos_forward_returns.csv", index=False)
    pd.DataFrame([{"ticker": t, **{k: v for k, v in dict(stores[t].iloc[-1][["close"]]).items()}} for t in stores]).to_csv(OUT / "last_bars.csv", index=False)

    # 11) charts + report
    chart_paths = make_charts(baskets, labels, masks, panels, comp, cyc, lead, cfg, CHARTS)
    report = build_report(
        baskets, labels, basket_weekly, transitions, em, hit, cyc, rot, contemp, lead,
        dchk, stab, oos, oos_verdict, dist_p90s, uni_present, failed, INDICATOR_VERSIONS, cfg, run_date,
    )
    (OUT / "SUMMARY.md").write_text(report, encoding="utf-8")
    (OUT / "report.md").write_text(report, encoding="utf-8")
    (OUT / "EMAIL.txt").write_text(report, encoding="utf-8")
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({
        "hub": str(OUT), "status": "complete", "stance": "research_only",
        "run_date": run_date, "n_loaded": len(stores), "n_failed": len(failed),
        "industries": sorted(baskets.keys()),
    }, indent=2))

    log_run(
        run_class="ha", variant_slug="sector_rotation_engine", instrument="8-industry-baskets",
        hub_path=str(OUT), notes="Sector rotation: trend score, regime classification, early movers, cycles, OOS gate",
        meta={"n_loaded": len(stores), "run_date": run_date, "industries": sorted(baskets.keys())},
    )

    if do_email:
        atts = [
            OUT / "EMAIL.txt", OUT / "basket_weekly.csv", OUT / "transitions.csv",
            OUT / "early_mover_hitrate.csv", OUT / "cycles.csv", OUT / "label_stability.csv",
            OUT / "oos_forward_returns.csv", OUT / "data_checks.csv",
        ] + chart_paths
        send_email(
            subject="potions: sector-rotation engine — 8-basket regime map + OOS label test (%s)" % run_date,
            body=report, attachments=[p for p in atts if Path(p).exists()],
        )
        _progress("email sent")
    _progress("=== done ===")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--quick", action="store_true", help="smoke-test subset (fewer tickers, later start)")
    a = ap.parse_args(list(argv) if argv is not None else None)
    do_email = a.email or not a.no_email
    try:
        return run(do_email=do_email, quick=a.quick)
    except Exception:
        traceback.print_exc()
        if do_email:
            send_email(subject="potions: sector-rotation engine FAILED", body=traceback.format_exc()[-5000:])
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
