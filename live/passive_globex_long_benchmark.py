"""Passive 1-contract / 1-unit long benchmark over CME Globex hours across
futures (MNQ, NQ, MYM, YM, ES, MES), index CFDs (NAS100, SPX500, US30),
and metals (XAUUSD, XAGUSD), compared against QQQ buy-and-hold and against
the active strategies tracked in mnq/case_studies/STRATEGY_TRACKER.md.

CME Globex hours enforced on intraday bars:
  Sunday 18:00 ET through Friday 16:59 ET, excluding daily maintenance 17:00-17:59 ET.

Outputs written under:
  live/state/passive_globex_long_benchmark/
    globex_intraday_full_vs_qqq.csv
    common_window_2021_2026_vs_qqq.csv
    common_window_2019_2026_vs_qqq.csv
    vs_strategy_tracker.csv
    SUMMARY.md

Run:
  PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src" \
    python3 -m live.passive_globex_long_benchmark --email
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from .notify_email import send_email
from .replay_audit import POINT_VALUES
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "passive_globex_long_benchmark"
CACHE_BARS = REPO / "live" / "state" / "_cache" / "bars"

TICK_SIZES: Dict[str, float] = {
    "MNQ": 0.25,
    "NQ": 0.25,
    "MYM": 1.0,
    "YM": 1.0,
    "ES": 0.25,
    "MES": 0.25,
    "NAS100": 0.25,
    "SPX500": 0.25,
    "US30": 1.0,
    "XAUUSD": 0.05,
    "XAGUSD": 0.005,
}

FEES_PER_UNIT: Dict[str, float] = {
    "MNQ": 1.50,
    "NQ": 1.50,
    "MYM": 1.50,
    "YM": 1.50,
    "ES": 1.50,
    "MES": 1.50,
    "NAS100": 0.0,
    "SPX500": 0.0,
    "US30": 0.0,
    "XAUUSD": 0.0,
    "XAGUSD": 0.0,
}

ASSET_CLASS: Dict[str, str] = {
    "MNQ": "futures",
    "NQ": "futures",
    "MYM": "futures",
    "YM": "futures",
    "ES": "futures",
    "MES": "futures",
    "NAS100": "cfd",
    "SPX500": "cfd",
    "US30": "cfd",
    "XAUUSD": "metal",
    "XAGUSD": "metal",
}

INTRADAY_SOURCES: List[Tuple[str, str, Path]] = [
    ("MNQ", "5m_parquet", CACHE_BARS / "mnq_5m.parquet"),
    ("NQ", "5m_parquet", CACHE_BARS / "nq_5m.parquet"),
    ("MYM", "5m_parquet", CACHE_BARS / "mym_5m.parquet"),
    ("YM", "5m_parquet", CACHE_BARS / "ym_5m.parquet"),
    ("ES", "4h_csv", REPO / "es" / "data" / "es_front_month_4h_from_1m.csv"),
    ("MES", "4h_csv", REPO / "mes" / "data" / "mes_front_month_4h_from_1m.csv"),
    ("NAS100", "5m_parquet", CACHE_BARS / "nas100_5m.parquet"),
    ("SPX500", "4h_csv_fx", REPO / "fx" / "spx500_4h.csv"),
    ("US30", "5m_parquet", CACHE_BARS / "us30_5m.parquet"),
    ("XAUUSD", "5m_parquet", CACHE_BARS / "xauusd_5m.parquet"),
    ("XAGUSD", "5m_parquet", CACHE_BARS / "xagusd_5m.parquet"),
]

DAILY_SOURCES: Dict[str, Path] = {
    "MNQ": REPO / "mnq" / "mnq_daily.csv",
    "NQ": REPO / "nq" / "nq_daily.csv",
    "MYM": REPO / "mym" / "mym_daily.csv",
    "YM": REPO / "ym" / "ym_daily.csv",
    "ES": REPO / "es" / "es_daily.csv",
    "MES": REPO / "mes" / "mes_daily.csv",
    "NAS100": REPO / "fx" / "nas100_daily.csv",
    "SPX500": REPO / "fx" / "spx500_daily.csv",
    "US30": REPO / "fx" / "us30_daily.csv",
    "XAUUSD": REPO / "fx" / "xauusd_daily.csv",
    "XAGUSD": REPO / "fx" / "xagusd_daily.csv",
}


def load_qqq_daily() -> pd.DataFrame:
    """Load stitched QQQ adjusted daily series from 2000-01-03 through 2026-12-07."""
    p_old = REPO / "live" / "state" / "equity_yearly_orb_screen" / "cache" / "QQQ_2000-01-01_2026-11-26_daily.csv"
    p_new = REPO / "live" / "state" / "top1_heikin_ashi_strategy" / "cache" / "QQQ_daily.csv"
    frames = []
    for p in (p_old, p_new):
        if p.exists():
            d = pd.read_csv(p)
            d["date"] = pd.to_datetime(d["date"])
            price_col = "adj_close" if "adj_close" in d.columns else "close"
            # Normalize to adjusted OHLC if adj_close differs from close
            if "adj_close" in d.columns and "close" in d.columns and "open" in d.columns:
                # Check if close is already adjusted (in yahoo caches open/high/low/close are often already adjusted)
                ratio = (d["adj_close"] / d["close"].replace(0, np.nan)).fillna(1.0)
                sub = pd.DataFrame({
                    "date": d["date"],
                    "open": d["open"] * ratio,
                    "high": d["high"] * ratio,
                    "low": d["low"] * ratio,
                    "close": d["adj_close"],
                })
            else:
                sub = pd.DataFrame({
                    "date": d["date"],
                    "open": d["open"],
                    "high": d["high"],
                    "low": d["low"],
                    "close": d[price_col],
                })
            frames.append(sub)
    qqq = pd.concat(frames, ignore_index=True)
    qqq = qqq.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
    return qqq


def filter_cme_globex_hours(df: pd.DataFrame) -> pd.DataFrame:
    """Keep bars strictly inside CME Globex hours:
      - Exclude Saturdays (weekday == 5)
      - On Sundays (weekday == 6), keep hour >= 18
      - On Fridays (weekday == 4), keep hour < 17
      - On Mon-Thu (weekday in 0..3), exclude maintenance hour == 17
    Assumes df['ts'] is tz-aware in America/New_York.
    """
    wd = df["ts"].dt.weekday
    hr = df["ts"].dt.hour
    mask = (
        ((wd == 6) & (hr >= 18))
        | ((wd.isin([0, 1, 2, 3])) & (hr != 17))
        | ((wd == 4) & (hr < 17))
    )
    return df.loc[mask].reset_index(drop=True)


def load_intraday_globex(symbol: str, kind: str, path: Path) -> pd.DataFrame:
    if kind == "5m_parquet":
        df = pd.read_parquet(path, columns=["ts", "open", "high", "low", "close"])
        ts = pd.to_datetime(df["ts"])
        if ts.dt.tz is None:
            ts = ts.dt.tz_localize("America/New_York", ambiguous="NaT", nonexistent="shift_forward")
        else:
            ts = ts.dt.tz_convert("America/New_York")
        df["ts"] = ts
        df = df.dropna(subset=["ts"]).sort_values("ts").reset_index(drop=True)
        return filter_cme_globex_hours(df)

    if kind == "4h_csv":
        df = pd.read_csv(path)
        ts = pd.to_datetime(df["time"], utc=True).dt.tz_convert("America/New_York")
        out = pd.DataFrame({
            "ts": ts,
            "open": df["open"].astype(float),
            "high": df["high"].astype(float),
            "low": df["low"].astype(float),
            "close": df["close"].astype(float),
        }).dropna(subset=["ts"]).sort_values("ts").reset_index(drop=True)
        # 4h bars are already CME front-month Globex bars (16:00, 20:00, 00:00, 04:00, 08:00, 12:00 ET)
        return out

    if kind == "4h_csv_fx":
        df = pd.read_csv(path)
        ts_col = df.columns[0]
        ts = pd.to_datetime(df[ts_col], utc=True).dt.tz_convert("America/New_York")
        out = pd.DataFrame({
            "ts": ts,
            "open": df["open"].astype(float),
            "high": df["high"].astype(float),
            "low": df["low"].astype(float),
            "close": df["close"].astype(float),
        }).dropna(subset=["ts"]).sort_values("ts").reset_index(drop=True)
        return filter_cme_globex_hours(out)

    raise ValueError(f"Unknown kind: {kind}")


def load_daily_globex(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
    return df[["date", "open", "high", "low", "close"]].astype(
        {"open": float, "high": float, "low": float, "close": float}
    )


def evaluate_passive_long(
    symbol: str,
    df: pd.DataFrame,
    qqq_df: pd.DataFrame,
    bar_label: str,
    is_intraday: bool,
) -> Dict:
    pv = float(POINT_VALUES[symbol])
    tick = float(TICK_SIZES[symbol])
    fee = float(FEES_PER_UNIT[symbol])

    opens = df["open"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)
    closes = df["close"].to_numpy(dtype=float)

    # 1-tick adverse slippage on entry and exit + round-trip fee (consistent with PaperBroker defaults)
    entry_px = opens[0] + tick
    exit_px = closes[-1] - tick

    # Vectorized exact replay_audit.py drawdown calculation:
    # close_equity[i] = (closes[i] - entry_px) * pv
    # peak_close_before[i] = max(0.0, max_{j < i} close_equity[j])
    close_eq = (closes - entry_px) * pv
    intra_eq = (lows - entry_px) * pv
    running_peak = np.maximum.accumulate(np.maximum(0.0, close_eq))
    peak_before = np.empty_like(running_peak)
    peak_before[0] = 0.0
    peak_before[1:] = running_peak[:-1]

    close_dd_usd = float(np.min(close_eq - peak_before))
    intrabar_dd_usd = float(np.min(intra_eq - peak_before))
    net_pts = float(exit_px - entry_px)
    net_usd = float(net_pts * pv - fee)
    ns = net_usd / abs(intrabar_dd_usd) if intrabar_dd_usd < 0 else float("inf")

    ref_cap = 3.0 * abs(intrabar_dd_usd)
    init_notional = entry_px * pv

    if is_intraday:
        start_dt = df["ts"].iloc[0].tz_localize(None).normalize()
        end_dt = df["ts"].iloc[-1].tz_localize(None).normalize()
        # Daily close equity series (last bar of each NY calendar date)
        d_series = pd.Series(close_eq, index=df["ts"].dt.tz_localize(None).dt.normalize())
        daily_eq = d_series.groupby(level=0).last()
    else:
        start_dt = pd.Timestamp(df["date"].iloc[0]).normalize()
        end_dt = pd.Timestamp(df["date"].iloc[-1]).normalize()
        daily_eq = pd.Series(close_eq, index=pd.to_datetime(df["date"]).dt.normalize())

    years = max((end_dt - start_dt).days / 365.25, 1e-6)
    end_cap_3x = ref_cap + net_usd
    tot_ret_3x = (net_usd / ref_cap) * 100.0 if ref_cap > 0 else np.nan
    cagr_3x = ((end_cap_3x / ref_cap) ** (1.0 / years) - 1.0) * 100.0 if (ref_cap > 0 and end_cap_3x > 0) else np.nan
    calmar_3x = cagr_3x / 33.33333333333333 if not np.isnan(cagr_3x) else np.nan

    # Unlevered (1x initial notional) return & CAGR
    unlev_ret_pct = ((exit_px / entry_px) - 1.0) * 100.0
    unlev_cagr_pct = ((exit_px / entry_px) ** (1.0 / years) - 1.0) * 100.0 if exit_px > 0 and entry_px > 0 else np.nan
    # True price-level peak-to-trough percentage drawdown (unlevered)
    price_peak = np.maximum.accumulate(closes)
    price_dd_pct = float(np.min((lows - price_peak) / price_peak) * 100.0)

    # Daily equity returns on 3x-stress ref cap
    acct_daily = ref_cap + daily_eq
    daily_rets = acct_daily.pct_change().dropna()
    sharpe = float((daily_rets.mean() / daily_rets.std(ddof=1)) * math.sqrt(252.0)) if len(daily_rets) > 2 and daily_rets.std(ddof=1) > 0 else np.nan
    neg_rets = daily_rets[daily_rets < 0]
    down_std = float(np.sqrt(np.mean(neg_rets ** 2))) if len(neg_rets) > 0 else np.nan
    sortino = float((daily_rets.mean() / down_std) * math.sqrt(252.0)) if down_std and down_std > 0 else np.nan

    # Max close-equity drawdown duration in calendar days
    hwm = acct_daily.cummax()
    in_dd = acct_daily < hwm
    max_dd_days = 0
    if in_dd.any():
        last_hwm_date = acct_daily.index[0]
        for dt, val, h in zip(acct_daily.index, acct_daily.values, hwm.values):
            if val >= h:
                last_hwm_date = dt
            else:
                max_dd_days = max(max_dd_days, (dt - last_hwm_date).days)

    # Same-window QQQ buy-and-hold benchmark
    qsub = qqq_df[(qqq_df["date"] >= start_dt) & (qqq_df["date"] <= end_dt)].reset_index(drop=True)
    if len(qsub) >= 2:
        q0 = float(qsub["open"].iloc[0])
        qT = float(qsub["close"].iloc[-1])
        q_ret_pct = ((qT / q0) - 1.0) * 100.0
        q_cagr_pct = ((qT / q0) ** (1.0 / years) - 1.0) * 100.0
        q_shares_ref = ref_cap / q0
        q_net_same_ref = (qT - q0) * q_shares_ref
        # QQQ peak-to-trough DD in USD on ref_cap (using daily close peak & daily low)
        q_eq_close = (qsub["close"].to_numpy(dtype=float) - q0) * q_shares_ref
        q_eq_low = (qsub["low"].to_numpy(dtype=float) - q0) * q_shares_ref
        q_rpeak = np.maximum.accumulate(np.maximum(0.0, q_eq_close))
        q_pbefore = np.empty_like(q_rpeak)
        q_pbefore[0] = 0.0
        q_pbefore[1:] = q_rpeak[:-1]
        q_intra_dd_usd = float(np.min(q_eq_low - q_pbefore))
        q_ns = q_net_same_ref / abs(q_intra_dd_usd) if q_intra_dd_usd < 0 else np.nan
        q_pct_peak = np.maximum.accumulate(qsub["close"].to_numpy(dtype=float))
        q_max_dd_pct = float(np.min((qsub["low"].to_numpy(dtype=float) - q_pct_peak) / q_pct_peak) * 100.0)
        q_calmar = q_cagr_pct / abs(q_max_dd_pct) if q_max_dd_pct < 0 else np.nan

        q_daily_s = pd.Series(qsub["close"].to_numpy(dtype=float), index=pd.to_datetime(qsub["date"]).dt.normalize())
        q_rets = q_daily_s.pct_change().dropna()
        q_sharpe = float((q_rets.mean() / q_rets.std(ddof=1)) * math.sqrt(252.0)) if len(q_rets) > 2 and q_rets.std(ddof=1) > 0 else np.nan

        aligned = pd.concat([daily_rets.rename("strat"), q_rets.rename("qqq")], axis=1).dropna()
        qqq_corr = float(aligned["strat"].corr(aligned["qqq"])) if len(aligned) > 10 else np.nan
        strat_vs_qqq_net_ratio = net_usd / q_net_same_ref if q_net_same_ref != 0 else np.nan
    else:
        q_ret_pct = q_cagr_pct = q_net_same_ref = q_intra_dd_usd = q_ns = q_max_dd_pct = q_calmar = q_sharpe = qqq_corr = strat_vs_qqq_net_ratio = np.nan

    return {
        "symbol": symbol,
        "asset_class": ASSET_CLASS[symbol],
        "bar_source": bar_label,
        "bars": int(len(df)),
        "start_date": start_dt.strftime("%Y-%m-%d"),
        "end_date": end_dt.strftime("%Y-%m-%d"),
        "years": round(years, 2),
        "point_value": pv,
        "entry_px": round(entry_px, 4),
        "exit_px": round(exit_px, 4),
        "init_notional_usd": round(init_notional, 2),
        "net_usd": round(net_usd, 2),
        "close_dd_usd": round(close_dd_usd, 2),
        "intrabar_stress_dd_usd": round(intrabar_dd_usd, 2),
        "ns": round(ns, 2),
        "ref_cap_3x_stress_usd": round(ref_cap, 2),
        "ret_on_3x_cap_pct": round(tot_ret_3x, 1),
        "cagr_3x_cap_pct": round(cagr_3x, 2),
        "calmar_3x": round(calmar_3x, 2),
        "sharpe_daily": round(sharpe, 2),
        "sortino_daily": round(sortino, 2),
        "max_dd_dur_days": int(max_dd_days),
        "unlev_ret_pct": round(unlev_ret_pct, 1),
        "unlev_cagr_pct": round(unlev_cagr_pct, 2),
        "unlev_max_dd_pct": round(price_dd_pct, 1),
        "qqq_same_win_ret_pct": round(q_ret_pct, 1),
        "qqq_same_win_cagr_pct": round(q_cagr_pct, 2),
        "qqq_same_win_max_dd_pct": round(q_max_dd_pct, 1),
        "qqq_same_win_ns": round(q_ns, 2),
        "qqq_same_win_sharpe": round(q_sharpe, 2),
        "qqq_same_win_calmar": round(q_calmar, 2),
        "qqq_same_refcap_net_usd": round(q_net_same_ref, 2),
        "passive_over_qqq_net": round(strat_vs_qqq_net_ratio, 2),
        "qqq_daily_corr": round(qqq_corr, 3),
    }


def build_tracker_comparison(passive_full: pd.DataFrame, passive_2021: pd.DataFrame) -> pd.DataFrame:
    """Compare passive Globex longs vs active strategies from STRATEGY_TRACKER.md."""
    metrics_path = REPO / "live" / "state" / "institutional_strategy_metrics" / "metrics.csv"
    m = pd.read_csv(metrics_path)

    # Index passive full-history and 2021-2026 lookup
    p_full = passive_full.set_index("symbol")
    p_21 = passive_2021.set_index("symbol")

    # Select canonical strategies from institutional_strategy_metrics + Dec 2026 tracker additions
    selected_rows = []
    # 1. From metrics.csv (exclude legacy fill-stamp where resting-limit exists, keep ES legacy noted)
    keep_names = [
        "NQ prior-opposed v2b resting-limit (hour-complete)",
        "MNQ prior-opposed v2b resting-limit (hour-complete)",
        "ES prior-opposed v2b gate S_1_1_3 (legacy fill stamp)",
        "YM prior-opposed v2b resting-limit (hour-complete)",
        "MYM prior-opposed v2b resting-limit (hour-complete)",
        "ES Yearly ORB scaleout3",
        "NQ Yearly ORB scaleout3",
        "YM Yearly ORB scaleout3",
        "MNQ Yearly ORB scaleout3",
        "MYM Yearly ORB scaleout3",
        "MES Yearly ORB scaleout3",
        "XAUUSD Yearly ORB scaleout3",
        "XAGUSD Yearly ORB scaleout3",
        "NQ ATR daily ladder 1/1/2/2/2 10-max",
        "MNQ ATR daily ladder 1/1/2/2/2 10-max",
        "ES ATR weekly 2-initial / 3-add / 6-max",
        "MES ATR weekly 2-initial / 3-add / 6-max",
        "NQ hourly ST+PMC sl25_tp75_3r",
        "MNQ hourly ST+PMC sl25_tp75_3r",
        "YM hourly ST+PMC ma_bull_prior_only",
        "MYM hourly ST+PMC base_1x_50sl_150tp",
        "ES hourly ST+PMC ma_bull_prior_only",
        "MES hourly ST+PMC close_against_entry_next_open",
    ]
    sub = m[m["name"].isin(keep_names)].copy()
    for _, r in sub.iterrows():
        sym = str(r["instrument"])
        # Match passive window closest to strategy window
        use_21 = str(r["start"]).startswith("2021")
        prow = p_21.loc[sym] if (use_21 and sym in p_21.index) else (p_full.loc[sym] if sym in p_full.index else None)
        p_ns = float(prow["ns"]) if prow is not None else np.nan
        p_cagr = float(prow["cagr_3x_cap_pct"]) if prow is not None else np.nan
        p_sharpe = float(prow["sharpe_daily"]) if prow is not None else np.nan
        q_ns = float(prow["qqq_same_win_ns"]) if prow is not None else np.nan
        selected_rows.append({
            "strategy": r["name"],
            "instrument": sym,
            "window": f"{r['start']}..{r['end']}",
            "strat_net_usd": round(float(r["net_usd"]), 0),
            "strat_stress_dd_usd": round(float(r["intrabar_stress_dd_usd"]), 0),
            "strat_ns": round(float(r["net_over_stress"]), 2),
            "strat_cagr_3x_pct": round(float(r["cagr_pct"]), 1),
            "strat_sharpe": round(float(r["sharpe_daily"]), 2),
            "strat_qqq_corr": round(float(r["qqq_daily_corr"]), 2),
            "passive_globex_ns": round(p_ns, 2),
            "passive_globex_cagr_3x_pct": round(p_cagr, 1),
            "passive_globex_sharpe": round(p_sharpe, 2),
            "qqq_same_win_ns": round(q_ns, 2),
            "delta_ns_vs_passive": round(float(r["net_over_stress"]) - p_ns, 2) if not np.isnan(p_ns) else np.nan,
            "beats_passive_ns": bool(float(r["net_over_stress"]) > p_ns) if not np.isnan(p_ns) else False,
            "source": "institutional_strategy_metrics",
        })

    # 2. Add key recent STRATEGY_TRACKER.md strategies (Dec 2026 & CFD/Metals leaders)
    extras = [
        ("Daily P75 Range V2B es_apr_dec_S_2R", "ES", "2010..2026", 279836, -24116, 11.60),
        ("Daily P75 Range V2B nq_all_year_S_1_2_2", "NQ", "2010..2026", np.nan, np.nan, 7.83),
        ("Daily P75 Range V2B xagusd_apr_dec_S_1_2_2", "XAGUSD", "2003..2026", np.nan, np.nan, 7.81),
        ("Daily P75 Range V2B mes_apr_dec_S_2R", "MES", "2019..2026", np.nan, np.nan, 7.64),
        ("Daily P75 Range V2B spx500_all_year_S_1_1_1", "SPX500", "2015..2026", np.nan, np.nan, 6.20),
        ("Daily P75 Range V2B xauusd_all_year_S_3R", "XAUUSD", "2003..2026", np.nan, np.nan, 5.24),
        ("Weekly 5m P75 NQ GLOBEX_24H LADDER_BE1R (Engine)", "NQ", "2010..2026", 506665, -126265, 4.01),
        ("Weekly 5m P75 MNQ GLOBEX_24H LADDER_BE1R (Engine)", "MNQ", "2021..2026", 37273, -6122, 6.09),
        ("Weekly 5m P75 NQ curr_week_first ALL_3_6R", "NQ", "2010..2026", 1199910, -218362, 5.50),
        ("Weekly 5m P75 SPX500 prev_week_last ALL_3_6R", "SPX500", "2015..2026", np.nan, np.nan, 3.39),
        ("Weekly 5m P75 YM curr_week_first ALL_3_6R", "YM", "2010..2026", np.nan, np.nan, 1.50),
        ("NAS100 Clean Break trail06_m4_e2_out_be (1x unit)", "NAS100", "2016..2025", 12300, -2000, 6.18),
        ("NAS100 RTH First-Hour Follow 3x-body 1-lot", "NAS100", "2016..2025", 7700, -1900, 4.09),
        ("NQ RTH First-Hour Follow 3x-body 1-lot", "NQ", "2010..2026", 177000, -32000, 5.57),
        ("US30 ST+PMC 2R->10R (completed-hour)", "US30", "2016..2025", 13300, -9100, 1.47),
        ("NAS100 ST+PMC 2R->10R (completed-hour)", "NAS100", "2016..2025", 11600, -4800, 2.41),
        ("NQ Monday OR M3_S3_R2 (Jul/Oct+Tue skip)", "NQ", "2010..2026", np.nan, np.nan, 6.42),
        ("MNQ Monday OR M3_S3_R2 (Jul/Oct+Tue skip)", "MNQ", "2021..2026", np.nan, np.nan, 4.54),
        ("XAUUSD Yearly ORB L_4_2_1 (sized)", "XAUUSD", "2003..2026", 1037711, -67742, 15.32),
        ("XAGUSD Yearly ORB L_5_2_1 (sized)", "XAGUSD", "2003..2026", 301376, -35143, 8.58),
    ]
    for name, sym, win, net_u, dd_u, ns_u in extras:
        use_21 = win.startswith("2021")
        prow = p_21.loc[sym] if (use_21 and sym in p_21.index) else (p_full.loc[sym] if sym in p_full.index else None)
        p_ns = float(prow["ns"]) if prow is not None else np.nan
        p_cagr = float(prow["cagr_3x_cap_pct"]) if prow is not None else np.nan
        p_sharpe = float(prow["sharpe_daily"]) if prow is not None else np.nan
        q_ns = float(prow["qqq_same_win_ns"]) if prow is not None else np.nan
        selected_rows.append({
            "strategy": name,
            "instrument": sym,
            "window": win,
            "strat_net_usd": net_u,
            "strat_stress_dd_usd": dd_u,
            "strat_ns": round(ns_u, 2),
            "strat_cagr_3x_pct": np.nan,
            "strat_sharpe": np.nan,
            "strat_qqq_corr": np.nan,
            "passive_globex_ns": round(p_ns, 2),
            "passive_globex_cagr_3x_pct": round(p_cagr, 1),
            "passive_globex_sharpe": round(p_sharpe, 2),
            "qqq_same_win_ns": round(q_ns, 2),
            "delta_ns_vs_passive": round(ns_u - p_ns, 2) if not np.isnan(p_ns) else np.nan,
            "beats_passive_ns": bool(ns_u > p_ns) if not np.isnan(p_ns) else False,
            "source": "STRATEGY_TRACKER.md",
        })

    out_df = pd.DataFrame(selected_rows).sort_values(["instrument", "strat_ns"], ascending=[True, False]).reset_index(drop=True)
    return out_df


def format_md_table(df: pd.DataFrame, cols: List[str]) -> str:
    header = "| " + " | ".join(cols) + " |"
    sep = "| " + " | ".join(["---"] * len(cols)) + " |"
    lines = [header, sep]
    for _, r in df.iterrows():
        vals = []
        for c in cols:
            v = r[c]
            if isinstance(v, float) and np.isnan(v):
                vals.append("—")
            elif isinstance(v, float):
                if "usd" in c:
                    vals.append(f"${v:,.0f}")
                elif "pct" in c:
                    vals.append(f"{v:.1f}%")
                else:
                    vals.append(f"{v:.2f}")
            else:
                vals.append(str(v))
        lines.append("| " + " | ".join(vals) + " |")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true", help="Send summary via Resend")
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    qqq = load_qqq_daily()

    # 1. Full available Globex intraday history (strictly CME Globex hours)
    full_rows = []
    for sym, kind, path in INTRADAY_SOURCES:
        df = load_intraday_globex(sym, kind, path)
        full_rows.append(evaluate_passive_long(sym, df, qqq, kind, is_intraday=True))
    df_full = pd.DataFrame(full_rows)
    df_full.to_csv(OUT / "globex_intraday_full_vs_qqq.csv", index=False)

    # 2. Common 5-year Strategy Tracker window (2021-03-04 .. 2026-03-06) on daily Globex bars (100% overlap across all 11)
    rows_2021 = []
    for sym, path in DAILY_SOURCES.items():
        d = load_daily_globex(path)
        d = d[(d["date"] >= "2021-03-04") & (d["date"] <= "2026-03-06")].reset_index(drop=True)
        rows_2021.append(evaluate_passive_long(sym, d, qqq, "1d_globex_2021_2026", is_intraday=False))
    df_2021 = pd.DataFrame(rows_2021)
    df_2021.to_csv(OUT / "common_window_2021_2026_vs_qqq.csv", index=False)

    # 3. Common 7.6-year full-overlap window (2019-05-05 .. 2026-12-07) on daily Globex bars (100% overlap across all 11)
    rows_2019 = []
    for sym, path in DAILY_SOURCES.items():
        d = load_daily_globex(path)
        d = d[(d["date"] >= "2019-05-05") & (d["date"] <= "2026-12-07")].reset_index(drop=True)
        rows_2019.append(evaluate_passive_long(sym, d, qqq, "1d_globex_2019_2026", is_intraday=False))
    df_2019 = pd.DataFrame(rows_2019)
    df_2019.to_csv(OUT / "common_window_2019_2026_vs_qqq.csv", index=False)

    # 4. Compare to STRATEGY_TRACKER.md strategies
    df_cmp = build_tracker_comparison(df_full, df_2021)
    df_cmp.to_csv(OUT / "vs_strategy_tracker.csv", index=False)

    # 5. Write SUMMARY.md
    md_parts = [
        "# Passive 1-Unit Long Over CME Globex Hours vs QQQ & Strategy Tracker",
        "",
        "Method: Buy 1 contract/unit at the first Globex bar open (+1 tick slippage), hold continuously through the Globex bar tape, mark-to-market intrabar (`low` vs prior `peak_close`, matching `live/replay_audit.py`), and close at the final bar close (-1 tick slippage, -$1.50 fee for futures). Intraday bars are filtered strictly to CME Globex hours (Sun 18:00 ET – Fri 16:59 ET, excluding 17:00–17:59 ET daily maintenance). Reference capital = `3 × |Intrabar Stress DD|` (the potions allocator yardstick). Caveat: futures series are unadjusted continuous front-month quotes (include quarterly roll basis); CFDs/metals exclude overnight financing/swap carry; QQQ uses Yahoo adjusted close.",
        "",
        "## 1. Full Available Globex Intraday History vs Same-Window QQQ",
        "",
        format_md_table(
            df_full,
            [
                "symbol", "bar_source", "start_date", "end_date", "net_usd", "intrabar_stress_dd_usd",
                "ns", "ref_cap_3x_stress_usd", "cagr_3x_cap_pct", "sharpe_daily", "unlev_cagr_pct",
                "qqq_same_win_cagr_pct", "qqq_same_win_ns", "qqq_same_win_sharpe", "passive_over_qqq_net", "qqq_daily_corr",
            ],
        ),
        "",
        "## 2. Common 5-Year Strategy Tracker Window (2021-03-04 to 2026-03-06, Daily Globex) vs QQQ",
        "",
        format_md_table(
            df_2021,
            [
                "symbol", "net_usd", "intrabar_stress_dd_usd", "ns", "ref_cap_3x_stress_usd",
                "cagr_3x_cap_pct", "sharpe_daily", "unlev_ret_pct", "unlev_max_dd_pct",
                "qqq_same_win_ret_pct", "qqq_same_win_ns", "qqq_same_win_sharpe", "passive_over_qqq_net", "qqq_daily_corr",
            ],
        ),
        "",
        "## 3. Common Full-Overlap Window (2019-05-05 to 2026-12-07, Daily Globex) vs QQQ",
        "",
        format_md_table(
            df_2019,
            [
                "symbol", "net_usd", "intrabar_stress_dd_usd", "ns", "ref_cap_3x_stress_usd",
                "cagr_3x_cap_pct", "sharpe_daily", "unlev_ret_pct", "unlev_cagr_pct", "unlev_max_dd_pct",
                "qqq_same_win_ret_pct", "qqq_same_win_cagr_pct", "qqq_same_win_ns", "passive_over_qqq_net",
            ],
        ),
        "",
        "## 4. Strategy Tracker Active Strategies vs Same-Instrument Passive Globex Long",
        "",
        format_md_table(
            df_cmp,
            [
                "instrument", "strategy", "window", "strat_ns", "passive_globex_ns",
                "delta_ns_vs_passive", "beats_passive_ns", "strat_cagr_3x_pct",
                "passive_globex_cagr_3x_pct", "strat_sharpe", "passive_globex_sharpe", "qqq_same_win_ns",
            ],
        ),
    ]
    summary_text = "\n".join(md_parts) + "\n"
    (OUT / "SUMMARY.md").write_text(summary_text, encoding="utf-8")

    # 6. Log to broker_run_ledger.csv
    log_run(
        run_class="pandas",
        variant_slug="passive_globex_long_benchmark_11mkts",
        instrument="MULTI_11",
        hub_path="live/state/passive_globex_long_benchmark",
        net_usd=float(df_full.loc[df_full["symbol"] == "NQ", "net_usd"].iloc[0]),
        stress_dd_usd=float(df_full.loc[df_full["symbol"] == "NQ", "intrabar_stress_dd_usd"].iloc[0]),
        ns=float(df_full.loc[df_full["symbol"] == "NQ", "ns"].iloc[0]),
        trades=11,
        notes="Passive 1-unit Globex long across MNQ/NQ/MYM/YM/ES/MES/NAS100/SPX500/US30/XAUUSD/XAGUSD vs QQQ & STRATEGY_TRACKER",
        meta={
            "markets": list(DAILY_SOURCES.keys()),
            "n_tracker_strategies_compared": int(len(df_cmp)),
            "n_beats_passive_ns": int(df_cmp["beats_passive_ns"].sum()),
        },
    )

    print(summary_text)

    if args.email:
        beats = int(df_cmp["beats_passive_ns"].sum())
        total_s = int(len(df_cmp))
        body = (
            "Passive 1-unit Globex long benchmark completed across 11 markets "
            "(MNQ, NQ, MYM, YM, ES, MES, NAS100, SPX500, US30, XAUUSD, XAGUSD) vs QQQ and STRATEGY_TRACKER.\n\n"
            f"Hub: live/state/passive_globex_long_benchmark/SUMMARY.md\n"
            f"Tracker strategies beating same-instrument passive Globex N/S: {beats}/{total_s}\n\n"
            "Key Full-History Globex Passive N/S (1 contract/unit):\n"
            + "\n".join(
                f"  {r['symbol']:7s} ({r['start_date']}..{r['end_date']}): "
                f"Net ${r['net_usd']:,.0f} | Stress ${r['intrabar_stress_dd_usd']:,.0f} | "
                f"N/S {r['ns']:.2f} | Sharpe {r['sharpe_daily']:.2f} | QQQ N/S {r['qqq_same_win_ns']:.2f}"
                for _, r in df_full.iterrows()
            )
        )
        send_email(
            subject="Potions: Passive Globex Long Benchmark (11 markets vs QQQ & Strategy Tracker)",
            body=body,
        )


if __name__ == "__main__":
    main()
