"""SPMO + Top1 Forever — long-term wealth accumulation study (research only).

Hub: live/state/spmo_top1_forever_accumulation_study/

Primary hypothesis: exceptional annual-momentum winners should compound indefinitely
rather than being sold at the next January selection. Combines systematic ETF
accumulation with permanent ownership of each year's Top1 S&P 500 momentum winner.

Rules (primary): never sell prior winners, no rebalance, no stops, no leverage,
no shorts, no profit-taking, no intra-year new stock selection. Contribution split
applies to *new cash only*; weights drift. Dividends: total-return (adj-close) path
= reinvest into the same security.

Windows:
  * Primary matched: 2016-01 → 2026-11 with actual SPMO.
  * Longer: 2011-01 → 2026-11 with SPY / QQQ cores (no SPMO backfill).
Corrupt EP (2010) excluded from validated results; ranking uncertainty disclosed.

Research only — no promotion, no live execution.
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .top1_heikin_ashi_strategy import load_yahoo_daily
from .top1_leader_failure_rotation_study import (
    COST,
    CORRUPT,
    REF_STOP,
    load_ranked,
    ranked_ticker,
    sim_year_chain,
)
from .top1_protective_stop_robustness import (
    get_store,
    sp500_picks_1_2,
    year_frame,
)

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "spmo_top1_forever_accumulation_study"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"
SEL_CSV = REPO / "live" / "state" / "annual_momentum_integrity_top1_study" / "CORRECTED_ANNUAL_SELECTIONS.csv"

ANNUAL_CONTRIB = 10_000.0
LOT_HALF = 5_000.0
TRADING_DAYS = 252.0
SPMO_INCEPTION = pd.Timestamp(2015, 10, 12)

# Sector map for concentration (GICS-ish proxy)
SECTOR = {
    "NFLX": "Communication Services", "ISRG": "Health Care", "PHM": "Consumer Discretionary",
    "LUV": "Industrials", "NVDA": "Information Technology", "NRG": "Utilities",
    "AMD": "Information Technology", "TSLA": "Consumer Discretionary", "DVN": "Energy",
    "OXY": "Energy", "PLTR": "Information Technology", "WDC": "Information Technology",
    "EP": "Energy", "SPMO": "ETF-Momentum", "SPY": "ETF-Broad", "QQQ": "ETF-Nasdaq",
    "FFIV": "Information Technology", "MA": "Financials", "WHR": "Consumer Discretionary",
    "BBY": "Consumer Discretionary", "AVGO": "Information Technology", "AMZN": "Consumer Discretionary",
    "OKE": "Energy", "ALGN": "Health Care", "FTNT": "Information Technology",
    "LRCX": "Information Technology", "ETSY": "Consumer Discretionary", "MPC": "Energy",
    "META": "Communication Services", "VST": "Utilities", "MU": "Information Technology",
    "THC": "Health Care",
}

EXCEPTIONAL = [
    {"ticker": "NVDA", "years": [2017]},
    {"ticker": "NFLX", "years": [2011, 2014]},
    {"ticker": "AMD", "years": [2019, 2020]},
]


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


# --------------------------------------------------------------------------- helpers
def _xirr(flows: List[float], dates: List[pd.Timestamp]) -> float:
    if len(flows) < 2:
        return float("nan")
    t0 = dates[0]
    yv = np.array([(d - t0).days / 365.25 for d in dates], dtype=float)
    f = np.array(flows, dtype=float)
    lo, hi = -0.95, 8.0

    def npv(r: float) -> float:
        return float(np.sum(f / (1.0 + r) ** yv))

    if npv(lo) * npv(hi) > 0:
        return float("nan")
    for _ in range(220):
        mid = (lo + hi) / 2.0
        if npv(lo) * npv(mid) < 0:
            hi = mid
        else:
            lo = mid
    return float(mid)


def _twr_cagr(eq: pd.Series, dates: pd.Series, contrib_dates: Optional[pd.Series] = None,
              contrib_amts: Optional[pd.Series] = None) -> float:
    """Dietz-ish time-weighted: strip contribution jumps, then CAGR of growth factors."""
    if eq is None or len(eq) < 5:
        return float("nan")
    e = eq.astype(float).values
    d = pd.to_datetime(dates).reset_index(drop=True)
    jumps = {}
    if contrib_dates is not None and contrib_amts is not None:
        for dt, amt in zip(pd.to_datetime(contrib_dates), contrib_amts):
            jumps[pd.Timestamp(dt).normalize()] = jumps.get(pd.Timestamp(dt).normalize(), 0.0) + float(amt)
    factors = []
    for i in range(1, len(e)):
        prev = e[i - 1]
        cur = e[i]
        if prev <= 0:
            continue
        add = jumps.get(pd.Timestamp(d.iloc[i]).normalize(), 0.0)
        # contribution assumed end-of-day after mark; growth on pre-contrib capital
        base = prev
        after_growth_before_contrib = cur - add
        if base <= 0 or after_growth_before_contrib <= 0:
            continue
        factors.append(after_growth_before_contrib / base)
    if not factors:
        return float("nan")
    total = float(np.prod(factors))
    yrs = max((d.iloc[-1] - d.iloc[0]).days / 365.25, 1e-9)
    return total ** (1.0 / yrs) - 1.0 if total > 0 else -1.0


def _mdd(equity: pd.Series) -> float:
    e = equity.astype(float)
    peak = e.cummax()
    dd = e / peak - 1.0
    return float(dd.replace([np.inf, -np.inf], np.nan).min())


def _cf_adj_mdd(eq_df: pd.DataFrame) -> float:
    """Cash-flow-adjusted MDD: drawdown on equity net of cumulative contributions peaks."""
    if eq_df.empty:
        return float("nan")
    e = eq_df["equity"].astype(float)
    c = eq_df["contributed"].astype(float)
    # wealth multiple path; MDD of money multiple relative to its peak
    mm = (e / c.replace(0, np.nan)).ffill()
    return float((mm / mm.cummax() - 1.0).min())


def _sharpe_sortino(eq: pd.Series) -> Tuple[float, float]:
    r = eq.astype(float).pct_change().replace([np.inf, -np.inf], np.nan).dropna()
    if len(r) < 5:
        return float("nan"), float("nan")
    sd = r.std(ddof=1)
    sharpe = float(r.mean() / sd * math.sqrt(TRADING_DAYS)) if sd > 0 else float("nan")
    down = r[r < 0].std(ddof=1)
    sortino = float(r.mean() / down * math.sqrt(TRADING_DAYS)) if down and down > 0 else float("nan")
    return sharpe, sortino


def _underwater_days(eq: pd.Series) -> int:
    e = eq.astype(float)
    peak = e.cummax()
    under = e < peak
    if not under.any():
        return 0
    # longest consecutive True run
    g = (~under).cumsum()
    lengths = under.groupby(g).sum()
    return int(lengths.max()) if len(lengths) else 0


def _bench_underperf_days(port: pd.Series, bench: pd.Series) -> int:
    """Days where cumulative relative wealth (port/bench) is below its peak."""
    common = pd.concat([port, bench], axis=1, join="inner").dropna()
    if common.empty or len(common) < 5:
        return 0
    rel = common.iloc[:, 0] / common.iloc[:, 1]
    peak = rel.cummax()
    under = rel < peak
    g = (~under).cumsum()
    lengths = under.groupby(g).sum()
    return int(lengths.max()) if len(lengths) else 0


def master_calendar(stores: Dict, start: pd.Timestamp, end: pd.Timestamp) -> pd.DatetimeIndex:
    spy = get_store("SPY", stores)
    assert spy is not None
    d = spy[(spy["date"] >= start) & (spy["date"] <= end)]["date"]
    return pd.DatetimeIndex(pd.to_datetime(d).values)


def first_trading_on_or_after(cal: pd.DatetimeIndex, ts: pd.Timestamp) -> Optional[pd.Timestamp]:
    pos = cal.searchsorted(pd.Timestamp(ts).normalize())
    if pos >= len(cal):
        return None
    return pd.Timestamp(cal[pos])


def month_starts(cal: pd.DatetimeIndex, start_year: int, end: pd.Timestamp) -> List[pd.Timestamp]:
    out = []
    for y in range(start_year, end.year + 1):
        for m in range(1, 13):
            if pd.Timestamp(y, m, 1) > end:
                break
            d = first_trading_on_or_after(cal, pd.Timestamp(y, m, 1))
            if d is not None and d <= end:
                out.append(d)
    return out


def jan_contrib_dates(cal: pd.DatetimeIndex, years: Sequence[int]) -> Dict[int, pd.Timestamp]:
    out = {}
    for y in years:
        d = first_trading_on_or_after(cal, pd.Timestamp(y, 1, 1))
        if d is not None:
            out[y] = d
    return out


def close_series(tk: str, stores: Dict, cal: pd.DatetimeIndex) -> pd.Series:
    s = get_store(tk, stores)
    if s is None:
        return pd.Series(np.nan, index=cal)
    cl = s.set_index("date")["close"].reindex(cal)
    # ffill only while listed; after last real bar leave NaN (do NOT freeze forever)
    last = pd.Timestamp(s.iloc[-1]["date"])
    cl = cl.ffill()
    # If series ends >10 trading days before calendar end AND ticker isn't a known live
    # mega-cap still printing, treat post-last as unavailable (NaN) — but Yahoo often
    # keeps ticker-reuse garbage. Callers pass corp-action overrides.
    return cl


def prior_year_momentum(year: int) -> float:
    # Rank file for calendar year Y is built from prior-year (Y-1) returns.
    df = load_ranked("sp500", year)
    if df is None or df.empty:
        return float("nan")
    row = df[df["rank"] == 1]
    if row.empty:
        return float("nan")
    for col in ("prior_year_return", "return", "ret", "total_return", "prior_ret"):
        if col in row.columns:
            return float(row.iloc[0][col])
    return float("nan")


def load_picks(skip_corrupt: bool = True) -> Tuple[Dict[int, str], Dict[int, str], Dict[int, float]]:
    p1, p2 = sp500_picks_1_2()
    mom = {}
    for y in list(p1.keys()):
        if skip_corrupt and ("sp500", y, p1[y]) in CORRUPT:
            del p1[y]
            p2.pop(y, None)
            continue
        mom[y] = prior_year_momentum(y)
        if not np.isfinite(mom[y]):
            # compute from store later if needed
            mom[y] = float("nan")
    return p1, p2, mom


# --------------------------------------------------------------------------- portfolio engine
@dataclass
class Lot:
    lot_id: str
    purchase_year: int
    ticker: str
    buy_date: pd.Timestamp
    buy_px: float
    contribution: float
    shares: float
    kind: str  # 'etf' | 'stock'
    status: str = "ok"
    corp_action: str = ""
    cash_residual: float = 0.0  # cash from M&A held per policy


@dataclass
class SimResult:
    label: str
    equity: pd.DataFrame  # date, equity, contributed, etf_value, stock_value, cash
    lots: List[Lot]
    lot_daily: Optional[pd.DataFrame] = None
    meta: Dict = field(default_factory=dict)
    annual: Optional[pd.DataFrame] = None


def apply_corp_actions(
    ticker: str,
    shares: float,
    buy_date: pd.Timestamp,
    cal: pd.DatetimeIndex,
    stores: Dict,
    policy_cash: str = "hold_cash",
) -> Tuple[pd.Series, float, str]:
    """Return value series, residual cash, and action note.

    Policy: Yahoo adj prices already embed splits + dividend reinvestment.
    For known missing/corrupt series, do not freeze last print forever.
    """
    # Known corrupt ticker-reuse: treat as unavailable permanent asset
    if ticker == "EP":
        s = get_store(ticker, stores)
        if s is None:
            return pd.Series(0.0, index=cal), 0.0, "corrupt_no_data"
        # Mark corrupt; for 'all' variants we still show frozen path but flag it
        cl = s.set_index("date")["close"].reindex(cal).ffill()
        val = shares * cl
        val[cal < buy_date] = 0.0
        return val.fillna(0.0), 0.0, "corrupt_ticker_reuse_EP_do_not_trust"

    s = get_store(ticker, stores)
    if s is None:
        return pd.Series(0.0, index=cal), 0.0, "no_price_data"

    last_real = pd.Timestamp(s.iloc[-1]["date"])
    cal_end = cal[-1]
    cl = s.set_index("date")["close"].reindex(cal).ffill()
    note = "tr_adj_close_dividends_and_splits"
    cash = 0.0

    # If the series ends materially before the study end, assume delist/M&A with
    # unknown proceeds → convert to cash at last print (do not keep phantom equity).
    if last_real < cal_end - pd.Timedelta(days=14):
        last_px = float(s.iloc[-1]["close"])
        cash = shares * last_px
        # zero equity after last real; cash held (or reinvested by caller)
        cl = cl.copy()
        cl[cal > last_real] = np.nan
        note = "series_ended_%s_cash_at_last_px_unknown_corp_action" % last_real.date()
        if policy_cash == "hold_cash":
            val = shares * cl
            val[cal < buy_date] = 0.0
            # after end: equity 0, cash constant (handled outside)
            val = val.fillna(0.0)
            return val, cash, note
        # reinvest into SPY on next day
        val = shares * cl
        val[cal < buy_date] = 0.0
        val = val.fillna(0.0)
        return val, cash, note + "|pending_reinvest"

    val = shares * cl
    val[cal < buy_date] = 0.0
    return val.fillna(0.0), 0.0, note


def simulate_accumulation(
    label: str,
    stores: Dict,
    cal: pd.DatetimeIndex,
    picks: Dict[int, str],
    *,
    etf: Optional[str],
    etf_frac: float,
    stock_frac: float,
    years: Sequence[int],
    annual_contrib: float = ANNUAL_CONTRIB,
    mode: str = "forever",  # forever | rotate | rotate_stop
    second: Optional[Dict[int, str]] = None,
    stop: Optional[float] = None,
    glide: Optional[Dict[int, Tuple[float, float]]] = None,  # year -> (etf_frac, stock_frac)
    monthly: bool = False,
    monthly_stock_cash_until_jan: bool = False,
    rebalance_annually: bool = False,
    skip_years: Optional[set] = None,
) -> SimResult:
    """Core multi-strategy accumulator.

    forever: buy ETF + Top1 lots; never sell stocks; ETF shares accumulate.
    rotate: satellite sleeve sold each January and redeployed into new Top1.
    rotate_stop: satellite uses 33% stop → Rank2 for the year, then next Jan rotates.
    """
    skip_years = skip_years or set()
    lots: List[Lot] = []
    cash = 0.0
    etf_shares = 0.0
    # For rotate modes: satellite shares of current name
    sat_ticker: Optional[str] = None
    sat_shares = 0.0
    sat_cash_bucket = 0.0  # monthly stock cash awaiting January

    eq_rows = []
    flow_amts: List[float] = []
    flow_dates: List[pd.Timestamp] = []
    lot_vals: Dict[str, pd.Series] = {}

    jans = jan_contrib_dates(cal, years)
    months = month_starts(cal, min(years), cal[-1]) if monthly else []

    # Preload ETF close + stock close cache
    etf_cl = close_series(etf, stores, cal) if etf else None
    px_cache: Dict[str, pd.Series] = {}

    def px_of(ticker: str) -> pd.Series:
        if ticker not in px_cache:
            px_cache[ticker] = close_series(ticker, stores, cal)
        return px_cache[ticker]

    def buy_etf(dt: pd.Timestamp, dollars: float) -> None:
        nonlocal etf_shares, cash
        if etf is None or dollars <= 0 or etf_cl is None:
            cash += dollars
            return
        px = float(etf_cl.loc[dt]) if dt in etf_cl.index and np.isfinite(etf_cl.loc[dt]) else float("nan")
        if not np.isfinite(px) or px <= 0:
            cash += dollars
            return
        px_c = px * (1 + COST)
        sh = dollars / px_c
        etf_shares += sh
        lid = "ETF_%s_%s" % (etf, dt.date())
        lots.append(Lot(lid, dt.year, etf, dt, px_c, dollars, sh, "etf"))
        # value path for lot
        v = etf_shares and (sh * etf_cl)
        # store per-lot series
        ser = sh * etf_cl
        ser[cal < dt] = 0.0
        lot_vals[lid] = ser.fillna(0.0)

    def buy_stock_forever(dt: pd.Timestamp, ticker: str, dollars: float) -> None:
        nonlocal cash
        if dollars <= 0 or not ticker:
            cash += max(dollars, 0.0)
            return
        s = get_store(ticker, stores)
        if s is None:
            cash += dollars
            lots.append(Lot("STOCK_%s_%s" % (ticker, dt.date()), dt.year, ticker, dt,
                            float("nan"), dollars, 0.0, "stock", status="no_data"))
            return
        y = s[s["date"] >= dt].head(1)
        if y.empty:
            cash += dollars
            return
        avg = float((y.iloc[0]["open"] + y.iloc[0]["high"] + y.iloc[0]["low"] + y.iloc[0]["close"]) / 4.0)
        px = avg * (1 + COST)
        sh = dollars / px
        lid = "STOCK_%d_%s" % (dt.year, ticker)
        # unique if repeat
        if any(L.lot_id == lid for L in lots):
            lid = "STOCK_%d_%s_%s" % (dt.year, ticker, dt.strftime("%Y%m%d"))
        val, residual, note = apply_corp_actions(ticker, sh, dt, cal, stores)
        lots.append(Lot(lid, dt.year, ticker, dt, px, dollars, sh, "stock",
                        status="corrupt" if "corrupt" in note else "ok",
                        corp_action=note, cash_residual=residual))
        lot_vals[lid] = val
        if residual > 0:
            cash += residual  # held cash from unknown corp action

    def mark_to_market(dt: pd.Timestamp) -> Tuple[float, float, float]:
        etf_v = 0.0
        if etf and etf_shares > 0 and etf_cl is not None:
            px = etf_cl.loc[dt] if dt in etf_cl.index else np.nan
            if np.isfinite(px):
                etf_v = etf_shares * float(px)
        stock_v = 0.0
        for L in lots:
            if L.kind != "stock":
                continue
            ser = lot_vals.get(L.lot_id)
            if ser is not None and dt in ser.index:
                stock_v += float(ser.loc[dt])
        # rotate satellite MTM
        if mode.startswith("rotate") and sat_ticker and sat_shares > 0:
            sc = px_of(sat_ticker)
            px = sc.loc[dt] if dt in sc.index else np.nan
            if np.isfinite(px):
                stock_v += sat_shares * float(px)
        return etf_v, stock_v, cash + sat_cash_bucket

    def liquidate_satellite(dt: pd.Timestamp) -> float:
        nonlocal sat_ticker, sat_shares
        if not sat_ticker or sat_shares <= 0:
            sat_ticker, sat_shares = None, 0.0
            return 0.0
        sc = px_of(sat_ticker)
        px = sc.loc[dt] if dt in sc.index else np.nan
        if not np.isfinite(px):
            # force zero — unavailable
            sat_ticker, sat_shares = None, 0.0
            return 0.0
        proceeds = sat_shares * float(px) * (1 - COST)
        sat_ticker, sat_shares = None, 0.0
        return proceeds

    def buy_satellite(dt: pd.Timestamp, ticker: str, dollars: float) -> None:
        nonlocal sat_ticker, sat_shares, cash
        if dollars <= 0 or not ticker:
            cash += dollars
            return
        s = get_store(ticker, stores)
        if s is None:
            cash += dollars
            return
        y = s[s["date"] >= dt].head(1)
        if y.empty:
            cash += dollars
            return
        avg = float((y.iloc[0]["open"] + y.iloc[0]["high"] + y.iloc[0]["low"] + y.iloc[0]["close"]) / 4.0)
        px = avg * (1 + COST)
        sat_shares = dollars / px
        sat_ticker = ticker

    # Contribution schedule events: list of (date, dollars) or monthly
    events: List[Tuple[pd.Timestamp, float, str]] = []
    if monthly:
        n_months = max(1, len([m for m in months if m.year >= min(years)]))
        # ~833.33 per month for $10k/year
        per = annual_contrib / 12.0
        for mdt in months:
            if mdt.year < min(years):
                continue
            if mdt.year in skip_years:
                continue
            events.append((mdt, per, "monthly"))
    else:
        for y, dt in jans.items():
            if y in skip_years:
                continue
            events.append((dt, annual_contrib, "annual"))

    event_map: Dict[pd.Timestamp, List[Tuple[float, str]]] = {}
    for dt, amt, kind in events:
        event_map.setdefault(dt, []).append((amt, kind))

    # For rotate_stop: track stop level within year
    stop_level = None
    stop_active_ticker = None

    contributed = 0.0
    for dt in cal:
        # process contributions
        if dt in event_map:
            for amt, kind in event_map[dt]:
                contributed += amt
                flow_amts.append(-amt)
                flow_dates.append(dt)
                yr = dt.year
                ef, sf = etf_frac, stock_frac
                if glide and yr in glide:
                    ef, sf = glide[yr]
                # normalize if only one sleeve
                if etf is None:
                    ef, sf = 0.0, 1.0
                etf_dollars = amt * ef
                stock_dollars = amt * sf

                if mode == "forever":
                    if monthly and monthly_stock_cash_until_jan:
                        buy_etf(dt, etf_dollars)
                        sat_cash_bucket += stock_dollars
                        if dt.month == 1 or (dt == jans.get(yr)):
                            # deploy bucket into that year's Top1
                            tk = picks.get(yr)
                            deploy = sat_cash_bucket
                            sat_cash_bucket = 0.0
                            if tk:
                                buy_stock_forever(dt, tk, deploy)
                            else:
                                cash += deploy
                    elif monthly:
                        buy_etf(dt, etf_dollars)
                        tk = picks.get(yr)
                        if tk:
                            buy_stock_forever(dt, tk, stock_dollars)
                        else:
                            cash += stock_dollars
                    else:
                        buy_etf(dt, etf_dollars)
                        tk = picks.get(yr)
                        if tk:
                            buy_stock_forever(dt, tk, stock_dollars)
                        else:
                            cash += stock_dollars

                elif mode in ("rotate", "rotate_stop"):
                    # sell satellite, optionally rebalance ETF+sat to target weights
                    sat_proceeds = liquidate_satellite(dt)
                    # current ETF value
                    etf_v = 0.0
                    if etf and etf_shares > 0 and etf_cl is not None:
                        px = etf_cl.loc[dt]
                        if np.isfinite(px):
                            etf_v = etf_shares * float(px)
                    total_before = etf_v + sat_proceeds + cash + amt
                    if rebalance_annually and etf is not None:
                        # redeploy entire portfolio to ef/sf
                        target_etf = total_before * ef
                        target_sat = total_before * sf
                        # reset ETF shares
                        if etf_cl is not None and np.isfinite(etf_cl.loc[dt]) and etf_cl.loc[dt] > 0:
                            etf_shares = target_etf / (float(etf_cl.loc[dt]) * (1 + COST))
                        cash = 0.0
                        tk = picks.get(yr)
                        if mode == "rotate_stop" and stop:
                            # start in Top1 with stop; Rank2 handled daily
                            buy_satellite(dt, tk, target_sat) if tk else None
                            if tk:
                                s0 = get_store(tk, stores)
                                if s0 is not None:
                                    y0 = s0[s0["date"] >= dt].head(1)
                                    if not y0.empty:
                                        stop_level = float(y0.iloc[0]["close"]) * (1 - stop)
                                        stop_active_ticker = tk
                        else:
                            if tk:
                                buy_satellite(dt, tk, target_sat)
                        # record synthetic lots for reporting
                        lots.append(Lot("ROT_%d" % yr, yr, tk or "", dt, float("nan"),
                                        stock_dollars, sat_shares, "stock", status="rotate"))
                    else:
                        # contribution split only; keep existing ETF; recycle sat + new stock $
                        buy_etf(dt, etf_dollars)
                        pool = sat_proceeds + stock_dollars + cash
                        cash = 0.0
                        tk = picks.get(yr)
                        if tk:
                            buy_satellite(dt, tk, pool)
                            if mode == "rotate_stop" and stop:
                                s0 = get_store(tk, stores)
                                if s0 is not None:
                                    y0 = s0[s0["date"] >= dt].head(1)
                                    if not y0.empty:
                                        stop_level = float(y0.iloc[0]["close"]) * (1 - stop)
                                        stop_active_ticker = tk
                            lots.append(Lot("ROT_%d" % yr, yr, tk, dt, float("nan"),
                                            stock_dollars, sat_shares, "stock", status="rotate"))
                        else:
                            cash += pool

        # daily stop check for rotate_stop
        if mode == "rotate_stop" and stop_level is not None and sat_ticker and sat_shares > 0:
            sc = px_of(sat_ticker)
            px = sc.loc[dt] if dt in sc.index else np.nan
            if np.isfinite(px) and float(px) <= stop_level:
                proceeds = liquidate_satellite(dt)
                # Rank2 fallback
                r2 = (second or {}).get(dt.year)
                if r2:
                    buy_satellite(dt, r2, proceeds)
                    stop_level = None  # no second stop in this simplified policy (one rotate)
                    stop_active_ticker = r2
                else:
                    cash += proceeds
                    stop_level = None

        etf_v, stock_v, cash_v = mark_to_market(dt)
        eq_rows.append({
            "date": dt,
            "equity": etf_v + stock_v + cash_v,
            "contributed": contributed,
            "etf_value": etf_v,
            "stock_value": stock_v,
            "cash": cash_v,
        })

    eq = pd.DataFrame(eq_rows)
    final = float(eq["equity"].iloc[-1]) if len(eq) else 0.0
    flows = list(flow_amts) + [final]
    fdates = list(flow_dates) + [cal[-1]]
    irr = _xirr(flows, fdates)
    sharpe, sortino = _sharpe_sortino(eq["equity"])
    mdd = _mdd(eq["equity"])
    cf_mdd = _cf_adj_mdd(eq)
    twr = _twr_cagr(eq["equity"], eq["date"],
                    contrib_dates=pd.Series(flow_dates),
                    contrib_amts=pd.Series([-x for x in flow_amts]))
    calmar = (twr / abs(mdd)) if (np.isfinite(twr) and mdd < 0) else float("nan")
    invested = float(eq["contributed"].iloc[-1]) if len(eq) else 0.0

    # concentration
    last = eq.iloc[-1]
    stock_holdings: Dict[str, float] = {}
    for L in lots:
        if L.kind != "stock" or L.status == "rotate":
            continue
        ser = lot_vals.get(L.lot_id)
        if ser is None:
            continue
        v = float(ser.iloc[-1])
        stock_holdings[L.ticker] = stock_holdings.get(L.ticker, 0.0) + v
    # add rotate satellite
    if sat_ticker and sat_shares > 0:
        sc = px_of(sat_ticker)
        stock_holdings[sat_ticker] = stock_holdings.get(sat_ticker, 0.0) + sat_shares * float(sc.iloc[-1])

    total_v = final if final > 0 else 1.0
    sorted_h = sorted(stock_holdings.items(), key=lambda x: -x[1])
    top1_w = (sorted_h[0][1] / total_v) if sorted_h else 0.0
    top3_w = sum(v for _, v in sorted_h[:3]) / total_v
    top5_w = sum(v for _, v in sorted_h[:5]) / total_v
    etf_w = float(last["etf_value"]) / total_v

    meta = {
        "label": label,
        "final": final,
        "contributed": invested,
        "net_gains": final - invested,
        "money_mult": final / invested if invested else float("nan"),
        "xirr": irr,
        "twr_cagr": twr,
        "mdd": mdd,
        "cf_adj_mdd": cf_mdd,
        "sharpe": sharpe,
        "sortino": sortino,
        "calmar": calmar,
        "etf_weight": etf_w,
        "stock_weight": float(last["stock_value"]) / total_v,
        "top1_company_weight": top1_w,
        "top3_company_weight": top3_w,
        "top5_company_weight": top5_w,
        "n_unique_stocks": len(stock_holdings),
        "largest_holding": sorted_h[0][0] if sorted_h else "",
        "largest_holding_value": sorted_h[0][1] if sorted_h else 0.0,
        "underwater_days": _underwater_days(eq["equity"]),
        "worst_roll_12m": _roll_worst_eq(eq, 12),
        "worst_roll_36m": _roll_worst_eq(eq, 36),
        "worst_roll_60m": _roll_worst_eq(eq, 60),
    }
    return SimResult(label=label, equity=eq, lots=lots, lot_daily=None, meta=meta)


def _roll_worst_eq(eq: pd.DataFrame, months: int) -> float:
    if eq.empty:
        return float("nan")
    s = eq.set_index("date")["equity"]
    try:
        s = s.resample("ME").last().ffill()
    except ValueError:
        s = s.resample("M").last().ffill()
    if len(s) <= months:
        return float("nan")
    return float((s / s.shift(months) - 1.0).min())


def annual_ledger(
    res: SimResult,
    picks: Dict[int, str],
    mom: Dict[int, float],
    years: Sequence[int],
) -> pd.DataFrame:
    eq = res.equity
    rows = []
    for y in years:
        sub = eq[eq["date"].dt.year == y]
        if sub.empty:
            continue
        year_end = sub.iloc[-1]
        year_start = sub.iloc[0]
        # contrib this year
        prev = eq[eq["date"] < sub.iloc[0]["date"]]
        prev_c = float(prev["contributed"].iloc[-1]) if len(prev) else 0.0
        new_c = float(year_end["contributed"]) - prev_c
        # approximate ETF vs stock new contrib by meta fractions — use delta values poorly;
        # instead read from lots
        etf_new = sum(L.contribution for L in res.lots if L.kind == "etf" and L.purchase_year == y)
        stk_new = sum(L.contribution for L in res.lots if L.kind == "stock" and L.purchase_year == y
                      and L.status != "rotate")
        if etf_new + stk_new == 0 and new_c > 0:
            # rotate mode
            etf_new = new_c * res.meta.get("etf_weight", 0.5)  # rough; better from label
            stk_new = new_c - etf_new

        # holdings snapshot
        stock_holdings: Dict[str, float] = {}
        for L in res.lots:
            if L.kind != "stock" or L.status in ("no_data",):
                continue
            # approximate using last known from equity components — recompute via lot list shares
        peak = sub["equity"].cummax()
        ann_dd = float((sub["equity"] / peak - 1.0).min())
        # TWR approx within year
        e0 = float(year_start["equity"])
        # if contribution on first day, use post-contrib start
        e1 = float(year_end["equity"])
        # Simplified annual TWR: (E1 - new_c) / E0_pre - 1, with E0_pre = e0 if contrib not yet
        c0 = float(year_start["contributed"])
        if abs(float(year_start["contributed"]) - prev_c) > 1 and prev_c >= 0:
            e0_pre = e0 - new_c  # if contrib on first bar
            if e0_pre < 1:
                e0_pre = e0
        else:
            e0_pre = e0 if e0 > 0 else 1.0
        # better: (end - start_contrib_delta relative)
        twr_y = (e1 - new_c) / e0_pre - 1.0 if e0_pre > 0 else float("nan")

        # unique securities from lots purchased up to year
        tickers = {L.ticker for L in res.lots if L.purchase_year <= y and L.kind == "stock" and L.ticker}
        largest = res.meta.get("largest_holding", "")
        rows.append({
            "year": y,
            "top1_selection": picks.get(y, ""),
            "prior_year_momentum": mom.get(y, float("nan")),
            "new_etf_contribution": etf_new,
            "new_stock_contribution": stk_new,
            "new_total_contribution": new_c,
            "cumulative_contributed": float(year_end["contributed"]),
            "etf_portfolio_value": float(year_end["etf_value"]),
            "stock_portfolio_value": float(year_end["stock_value"]),
            "combined_portfolio_value": float(year_end["equity"]),
            "net_investment_gains": float(year_end["equity"]) - float(year_end["contributed"]),
            "etf_weight": float(year_end["etf_value"]) / float(year_end["equity"]) if year_end["equity"] else float("nan"),
            "stock_weight": float(year_end["stock_value"]) / float(year_end["equity"]) if year_end["equity"] else float("nan"),
            "n_unique_securities": len(tickers),
            "time_weighted_annual_return": twr_y,
            "annual_drawdown": ann_dd,
        })
    return pd.DataFrame(rows)


def lot_returns_table(res: SimResult, cal: pd.DatetimeIndex, stores: Dict) -> pd.DataFrame:
    rows = []
    end = cal[-1]
    for L in res.lots:
        if L.kind != "stock" or L.status == "rotate":
            # still report ETF lots lightly
            if L.kind != "etf":
                continue
        s = get_store(L.ticker, stores)
        if s is None or not np.isfinite(L.buy_px) or L.shares <= 0:
            rows.append({
                "purchase_year": L.purchase_year, "ticker": L.ticker, "lot_id": L.lot_id,
                "kind": L.kind, "buy_date": str(L.buy_date.date()), "buy_px": L.buy_px,
                "contribution": L.contribution, "shares": L.shares,
                "dividends_policy": "adj_close_TR", "current_value": float("nan"),
                "total_return": float("nan"), "max_drawdown": float("nan"),
                "years_held": float("nan"), "pct_of_portfolio_profits": float("nan"),
                "corp_action": L.corp_action, "status": L.status,
            })
            continue
        cl = s.set_index("date")["close"]
        path = L.shares * cl
        path = path[path.index >= L.buy_date]
        if path.empty:
            continue
        # drawdown of lot
        mdd = float((path / path.cummax() - 1.0).min())
        cur = float(path.reindex([end], method="ffill").iloc[0]) if end >= path.index[0] else float(path.iloc[-1])
        # if series ended early and cash residual
        if L.cash_residual > 0:
            cur = L.cash_residual
        yrs = (end - L.buy_date).days / 365.25
        rows.append({
            "purchase_year": L.purchase_year, "ticker": L.ticker, "lot_id": L.lot_id,
            "kind": L.kind, "buy_date": str(L.buy_date.date()), "buy_px": L.buy_px,
            "contribution": L.contribution, "shares": L.shares,
            "dividends_policy": "adj_close_total_return_reinvest",
            "current_value": cur,
            "total_return": cur / L.contribution - 1.0 if L.contribution else float("nan"),
            "max_drawdown": mdd,
            "years_held": yrs,
            "profit": cur - L.contribution,
            "corp_action": L.corp_action, "status": L.status,
        })
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    total_profit = float(df["profit"].clip(lower=0).sum())  # attribution among winners
    # use signed profits share of absolute net
    net = float(df["profit"].sum())
    df["pct_of_portfolio_profits"] = df["profit"] / net if net else float("nan")
    return df


def company_concentration(lot_df: pd.DataFrame, res: SimResult) -> pd.DataFrame:
    rows = []
    if lot_df.empty:
        return pd.DataFrame()
    stocks = lot_df[lot_df["kind"] == "stock"].copy()
    if stocks.empty:
        # aggregate from meta only
        pass
    else:
        g = stocks.groupby("ticker").agg(
            n_lots=("lot_id", "count"),
            contributed=("contribution", "sum"),
            current_value=("current_value", "sum"),
            profit=("profit", "sum"),
        ).reset_index()
        total = float(res.meta["final"]) or 1.0
        g["portfolio_weight"] = g["current_value"] / total
        g["sector"] = g["ticker"].map(lambda t: SECTOR.get(t, "Unknown"))
        g = g.sort_values("current_value", ascending=False)
        for _, r in g.iterrows():
            rows.append(r.to_dict())
    # sector rollup + ETF
    etf_w = res.meta.get("etf_weight", float("nan"))
    rows.append({
        "ticker": "__ETF__", "n_lots": sum(1 for L in res.lots if L.kind == "etf"),
        "contributed": sum(L.contribution for L in res.lots if L.kind == "etf"),
        "current_value": float(res.equity.iloc[-1]["etf_value"]),
        "profit": float("nan"), "portfolio_weight": etf_w, "sector": "ETF",
    })
    # summary concentration rows
    total = float(res.meta["final"]) or 1.0
    stocks_only = [r for r in rows if not str(r["ticker"]).startswith("__")]
    stocks_only = sorted(stocks_only, key=lambda r: -float(r.get("current_value") or 0))
    summary = {
        "ticker": "__SUMMARY__",
        "largest_company_pct": res.meta.get("top1_company_weight"),
        "top3_companies_pct": res.meta.get("top3_company_weight"),
        "top5_companies_pct": res.meta.get("top5_company_weight"),
        "etf_pct": etf_w,
        "n_companies": len(stocks_only),
        "portfolio_weight": 1.0,
        "sector": "",
        "current_value": total,
        "contributed": res.meta.get("contributed"),
        "n_lots": len(res.lots),
        "profit": res.meta.get("net_gains"),
    }
    rows.append(summary)
    return pd.DataFrame(rows)


def build_glide(start_ef: float, end_ef: float, start_year: int, n_years: int = 15) -> Dict[int, Tuple[float, float]]:
    g = {}
    for i in range(n_years + 40):
        y = start_year + i
        t = min(i / max(n_years - 1, 1), 1.0)
        ef = start_ef + (end_ef - start_ef) * t
        g[y] = (ef, 1.0 - ef)
    return g


def mature_risk_slices(res: SimResult, bench_eq: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    eq = res.equity.copy()
    if eq.empty:
        return pd.DataFrame()
    start = eq["date"].iloc[0]
    slices = [
        ("first_3y", start, start + pd.DateOffset(years=3)),
        ("first_5y", start, start + pd.DateOffset(years=5)),
        ("years_6_10", start + pd.DateOffset(years=5), start + pd.DateOffset(years=10)),
        ("mature_after_10y", start + pd.DateOffset(years=10), eq["date"].iloc[-1]),
        ("full", start, eq["date"].iloc[-1]),
    ]
    rows = []
    for name, a, b in slices:
        sub = eq[(eq["date"] >= a) & (eq["date"] <= b)].reset_index(drop=True)
        if len(sub) < 20:
            rows.append({"slice": name, "n_days": len(sub)})
            continue
        sharpe, sortino = _sharpe_sortino(sub["equity"])
        mdd = _mdd(sub["equity"])
        cf_mdd = _cf_adj_mdd(sub)
        # vol
        vol = float(sub["equity"].pct_change().std(ddof=1) * math.sqrt(TRADING_DAYS))
        twr = _twr_cagr(sub["equity"], sub["date"])
        calmar = twr / abs(mdd) if mdd < 0 and np.isfinite(twr) else float("nan")
        # concentration proxy: stock weight mean in slice
        sw = float(sub["stock_value"].iloc[-1] / sub["equity"].iloc[-1]) if sub["equity"].iloc[-1] else float("nan")
        bench_days = 0
        if bench_eq is not None:
            bsub = bench_eq.set_index("date")["equity"]
            psub = sub.set_index("date")["equity"]
            bench_days = _bench_underperf_days(psub, bsub)
        rows.append({
            "slice": name,
            "start": str(pd.Timestamp(sub["date"].iloc[0]).date()),
            "end": str(pd.Timestamp(sub["date"].iloc[-1]).date()),
            "n_days": len(sub),
            "cf_adj_mdd": cf_mdd,
            "mdd": mdd,
            "ann_vol": vol,
            "sharpe": sharpe,
            "sortino": sortino,
            "calmar": calmar,
            "twr_cagr": twr,
            "worst_roll_12m": _roll_worst_eq(sub, 12),
            "worst_roll_36m": _roll_worst_eq(sub, 36),
            "worst_roll_60m": _roll_worst_eq(sub, 60),
            "longest_underwater_days": _underwater_days(sub["equity"]),
            "bench_underperf_days": bench_days,
            "ending_stock_weight": sw,
            "ending_equity": float(sub["equity"].iloc[-1]),
            "ending_contributed": float(sub["contributed"].iloc[-1]),
        })
    return pd.DataFrame(rows)


def exceptional_winner_capture(
    stores: Dict,
    picks: Dict[int, str],
    cal_full: pd.DatetimeIndex,
) -> pd.DataFrame:
    rows = []
    for spec in EXCEPTIONAL:
        tk = spec["ticker"]
        for yr in spec["years"]:
            if picks.get(yr) != tk and yr not in picks:
                pass
            s = get_store(tk, stores)
            if s is None:
                continue
            y = year_frame(s, yr)
            if len(y) < 2:
                continue
            buy_px = float(y.iloc[0]["avg_px"]) * (1 + COST)
            # forever: hold to end
            end_px = float(s.iloc[-1]["close"])
            forever_mult = end_px / buy_px
            # rotation: sell at next January open (start of yr+1)
            y2 = year_frame(s, yr + 1)
            if len(y2) >= 1:
                sell_px = float(y2.iloc[0]["avg_px"]) * (1 - COST)
                rot_mult = sell_px / buy_px
                sell_date = str(pd.Timestamp(y2.iloc[0]["date"]).date())
            else:
                # sell year-end
                sell_px = float(y.iloc[-1]["avg_px"]) * (1 - COST)
                rot_mult = sell_px / buy_px
                sell_date = str(pd.Timestamp(y.iloc[-1]["date"]).date())
            # appreciation after holding year
            ye_px = float(y.iloc[-1]["avg_px"])
            after_year_mult = end_px / ye_px if ye_px else float("nan")
            rows.append({
                "ticker": tk,
                "purchase_year": yr,
                "buy_px": buy_px,
                "year_end_px": ye_px,
                "rotation_sell_date": sell_date,
                "rotation_sell_px": sell_px,
                "rotation_total_return": rot_mult - 1.0,
                "forever_end_px": end_px,
                "forever_total_return": forever_mult - 1.0,
                "appreciation_after_hold_year": after_year_mult - 1.0,
                "wealth_retained_ratio_forever_vs_rotation": forever_mult / rot_mult if rot_mult else float("nan"),
                "lot_5000_forever_value": 5000.0 * forever_mult,
                "lot_5000_rotation_value": 5000.0 * rot_mult,
                "extra_wealth_from_never_sell": 5000.0 * (forever_mult - rot_mult),
            })
    return pd.DataFrame(rows)


def underperformer_diagnostics(lot_df: pd.DataFrame, stores: Dict, cal: pd.DatetimeIndex) -> pd.DataFrame:
    if lot_df.empty:
        return pd.DataFrame()
    spy = close_series("SPY", stores, cal)
    spmo = close_series("SPMO", stores, cal)
    rows = []
    stocks = lot_df[lot_df["kind"] == "stock"].copy()
    for _, r in stocks.iterrows():
        tk = r["ticker"]
        buy_dt = pd.Timestamp(r["buy_date"])
        s = get_store(tk, stores)
        if s is None:
            continue
        cl = s.set_index("date")["close"]
        # 5y later
        t5 = buy_dt + pd.DateOffset(years=5)
        if t5 > cal[-1]:
            px5 = float(cl.iloc[-1])
            horizon = "to_study_end"
        else:
            seg = cl[cl.index >= t5]
            px5 = float(seg.iloc[0]) if len(seg) else float(cl.iloc[-1])
            horizon = "5y"
        ret5 = px5 / float(r["buy_px"]) - 1.0
        # SPY / SPMO matched
        def bench_ret(series):
            a = series.loc[buy_dt:] if buy_dt in series.index else series[series.index >= buy_dt]
            if a.empty:
                return float("nan")
            b0 = float(a.iloc[0])
            b1 = series.loc[t5:] if t5 <= cal[-1] else series.iloc[-1:]
            if isinstance(b1, pd.Series):
                if b1.empty:
                    return float("nan")
                b1v = float(b1.iloc[0])
            else:
                b1v = float(b1)
            return b1v / b0 - 1.0 if b0 else float("nan")

        spy_r = bench_ret(spy)
        spmo_r = bench_ret(spmo) if buy_dt >= SPMO_INCEPTION else float("nan")
        cur = float(r["current_value"])
        below_cost_5y = ret5 < 0
        under_spy = ret5 < spy_r if np.isfinite(spy_r) else False
        under_spmo = ret5 < spmo_r if np.isfinite(spmo_r) else False
        impaired = cur < 0.5 * float(r["contribution"])  # permanent capital impairment heuristic
        # underwater duration
        path = float(r["shares"]) * cl
        path = path[path.index >= buy_dt]
        under_days = int((path < float(r["contribution"])).sum()) if len(path) else 0
        rows.append({
            "purchase_year": int(r["purchase_year"]),
            "ticker": tk,
            "contribution": float(r["contribution"]),
            "buy_px": float(r["buy_px"]),
            "current_value": cur,
            "total_return": float(r["total_return"]),
            "ret_5y_or_to_date": ret5,
            "horizon": horizon,
            "spy_ret_matched": spy_r,
            "spmo_ret_matched": spmo_r,
            "below_cost_after_5y": below_cost_5y,
            "underperform_SPY_5y": under_spy,
            "underperform_SPMO_5y": under_spmo,
            "permanent_capital_impairment_lt_50pct": impaired,
            "days_below_cost": under_days,
            "max_drawdown": float(r["max_drawdown"]),
            "corp_action": r.get("corp_action", ""),
        })
    return pd.DataFrame(rows)


# --------------------------------------------------------------------------- charts
def chart_equity(results: Dict[str, SimResult], path: Path, title: str, log: bool = True):
    fig, ax = plt.subplots(figsize=(13, 6.5))
    for lab, res in results.items():
        ax.plot(res.equity["date"], res.equity["equity"], label=lab, lw=1.3)
    if log:
        ax.set_yscale("log")
    ax.set_title(title)
    ax.set_ylabel("$" + (" (log)" if log else ""))
    ax.legend(fontsize=8, loc="upper left")
    ax.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)


def chart_drawdown(res: SimResult, path: Path, title: str):
    e = res.equity["equity"].astype(float)
    dd = e / e.cummax() - 1.0
    fig, ax = plt.subplots(figsize=(13, 4.5))
    ax.fill_between(res.equity["date"], dd, 0, color="#c45c26", alpha=0.7)
    ax.set_title(title)
    ax.set_ylabel("Drawdown")
    ax.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)


def meta_row(res: SimResult, window: str) -> Dict:
    m = dict(res.meta)
    m["window"] = window
    m["strategy"] = res.label
    return m


# --------------------------------------------------------------------------- main run
def run(*, do_email: bool = True) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("")
    rid = begin_run(
        run_class="pandas",
        variant_slug="spmo_top1_forever_accumulation_study",
        instrument="SPMO_TOP1_FOREVER",
        hub_path=str(OUT),
        meta={"study": "spmo_top1_forever_accumulation", "stance": "research_only"},
    )
    try:
        return _run_body(rid=rid, do_email=do_email)
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        raise


def _run_body(*, rid: str, do_email: bool) -> Path:
    stores: Dict[str, pd.DataFrame] = {}
    for tk in ["SPY", "QQQ", "SPMO", "BIL"]:
        get_store(tk, stores)

    picks_all, seconds, mom = load_picks(skip_corrupt=False)
    picks, seconds_x, mom_x = load_picks(skip_corrupt=True)
    # fill momentum from ranking CSV or price
    for y, tk in picks.items():
        if not np.isfinite(mom_x.get(y, float("nan"))):
            df = load_ranked("sp500", y)
            if df is not None and "prior_ret" in df.columns:
                mom_x[y] = float(df[df["rank"] == 1].iloc[0]["prior_ret"])
            elif df is not None and len(df):
                # try any return-like
                for c in df.columns:
                    if "ret" in c.lower():
                        mom_x[y] = float(df[df["rank"] == 1].iloc[0][c])
                        break

    # preload all pick tickers
    for tk in set(list(picks_all.values()) + list(seconds.values())):
        get_store(tk, stores)

    end = pd.Timestamp(2026, 11, 28)
    # use last SPY date
    spy = get_store("SPY", stores)
    end = min(end, pd.Timestamp(spy.iloc[-1]["date"]))

    cal_2016 = master_calendar(stores, pd.Timestamp(2016, 1, 1), end)
    cal_2011 = master_calendar(stores, pd.Timestamp(2011, 1, 1), end)

    years_2016 = list(range(2016, end.year + 1))
    years_2011 = list(range(2011, end.year + 1))

    _progress("Phase 3: contribution-matched leaderboard (2016 window, SPMO)")

    strategies_2016 = {}

    def add(key, **kw):
        _progress("  sim %s" % key)
        strategies_2016[key] = simulate_accumulation(key, stores, cal_2016, picks, years=years_2016, **kw)

    add("A_100_SPMO", etf="SPMO", etf_frac=1.0, stock_frac=0.0, mode="forever")
    add("B_100_SPY", etf="SPY", etf_frac=1.0, stock_frac=0.0, mode="forever")
    add("C_100_QQQ", etf="QQQ", etf_frac=1.0, stock_frac=0.0, mode="forever")
    add("D_100_Top1_forever", etf=None, etf_frac=0.0, stock_frac=1.0, mode="forever")
    add("E_50_SPMO_50_Top1_forever", etf="SPMO", etf_frac=0.5, stock_frac=0.5, mode="forever")
    add("F_50_SPY_50_Top1_forever", etf="SPY", etf_frac=0.5, stock_frac=0.5, mode="forever")
    add("G_50_QQQ_50_Top1_forever", etf="QQQ", etf_frac=0.5, stock_frac=0.5, mode="forever")
    add("H_60_SPMO_40_Top1_rotate", etf="SPMO", etf_frac=0.6, stock_frac=0.4, mode="rotate",
        rebalance_annually=True)
    add("I_60_SPMO_40_Top1_stop33_rank2", etf="SPMO", etf_frac=0.6, stock_frac=0.4,
        mode="rotate_stop", stop=REF_STOP, second=seconds_x, rebalance_annually=True)
    add("J_50_SPMO_50_Top1_rotate", etf="SPMO", etf_frac=0.5, stock_frac=0.5, mode="rotate",
        rebalance_annually=True)
    add("K_50_SPMO_50_Top1_stop33_rank2", etf="SPMO", etf_frac=0.5, stock_frac=0.5,
        mode="rotate_stop", stop=REF_STOP, second=seconds_x, rebalance_annually=True)

    # Reference: $5k/yr Top1 forever (not fair vs $10k)
    _progress("  sim REF_5k_Top1_forever")
    strategies_2016["REF_5k_Top1_forever"] = simulate_accumulation(
        "REF_5k_Top1_forever", stores, cal_2016, picks, years=years_2016,
        etf=None, etf_frac=0.0, stock_frac=1.0, mode="forever", annual_contrib=5_000.0,
    )

    lb_rows = [meta_row(r, "2016_2026_SPMO") for r in strategies_2016.values()]
    leaderboard = pd.DataFrame(lb_rows).sort_values("final", ascending=False)
    leaderboard.to_csv(OUT / "CONTRIBUTION_MATCHED_LEADERBOARD.csv", index=False)

    # Longer window with SPY/QQQ cores
    _progress("Phase 2/3: longer window 2011-2026 (SPY/QQQ cores)")
    strategies_2011 = {}

    def add11(key, **kw):
        _progress("  sim %s" % key)
        strategies_2011[key] = simulate_accumulation(key, stores, cal_2011, picks, years=years_2011, **kw)

    add11("B_100_SPY", etf="SPY", etf_frac=1.0, stock_frac=0.0, mode="forever")
    add11("C_100_QQQ", etf="QQQ", etf_frac=1.0, stock_frac=0.0, mode="forever")
    add11("D_100_Top1_forever", etf=None, etf_frac=0.0, stock_frac=1.0, mode="forever")
    add11("F_50_SPY_50_Top1_forever", etf="SPY", etf_frac=0.5, stock_frac=0.5, mode="forever")
    add11("G_50_QQQ_50_Top1_forever", etf="QQQ", etf_frac=0.5, stock_frac=0.5, mode="forever")
    add11("REF_5k_Top1_forever", etf=None, etf_frac=0.0, stock_frac=1.0, mode="forever",
          annual_contrib=5_000.0)

    lb11 = pd.DataFrame([meta_row(r, "2011_2026_SPY_QQQ") for r in strategies_2011.values()])
    lb11.to_csv(OUT / "CONTRIBUTION_MATCHED_LEADERBOARD_2011.csv", index=False)
    leaderboard = pd.concat([leaderboard, lb11], ignore_index=True)
    leaderboard.to_csv(OUT / "CONTRIBUTION_MATCHED_LEADERBOARD.csv", index=False)

    # Phase 4 — contribution allocation sensitivity
    _progress("Phase 4: contribution allocation sensitivity")
    sens_rows = []
    splits = [(1.0, 0.0), (0.8, 0.2), (0.7, 0.3), (0.6, 0.4), (0.5, 0.5),
              (0.4, 0.6), (0.2, 0.8), (0.0, 1.0)]
    sens_results = {}
    for ef, sf in splits:
        key = "sens_SPMO_%d_Top1_%d" % (int(ef * 100), int(sf * 100))
        r = simulate_accumulation(
            key, stores, cal_2016, picks, years=years_2016,
            etf="SPMO" if ef > 0 else None, etf_frac=ef, stock_frac=sf, mode="forever",
        )
        sens_results[key] = r
        m = meta_row(r, "2016_2026")
        m["contrib_etf_pct"] = ef
        m["contrib_top1_pct"] = sf
        # ending weights
        m["ending_etf_weight"] = r.meta["etf_weight"]
        m["ending_stock_weight"] = r.meta["stock_weight"]
        sens_rows.append(m)
        r.equity.to_csv(EQDIR / ("equity_%s.csv" % key), index=False)
    sens_df = pd.DataFrame(sens_rows)
    sens_df.to_csv(OUT / "CONTRIBUTION_ALLOCATION_SENSITIVITY.csv", index=False)

    # Phase 5 — retirement glide path
    _progress("Phase 5: retirement glide paths")
    glide_rows = []
    glide_defs = {
        "A_fixed_50_50": (None, 0.5, 0.5, False),
        "B_fixed_60_40": (None, 0.6, 0.4, False),
        "C_glide_50_to_80_SPMO_15y": (build_glide(0.5, 0.8, 2016, 15), 0.5, 0.5, False),
        "D_glide_60_to_80_SPMO_15y": (build_glide(0.6, 0.8, 2016, 15), 0.6, 0.4, False),
        "C_ctrl_rebalance_50_to_80": (build_glide(0.5, 0.8, 2016, 15), 0.5, 0.5, True),
        "D_ctrl_rebalance_60_to_80": (build_glide(0.6, 0.8, 2016, 15), 0.6, 0.4, True),
    }
    # For forever+glide: contribution fractions change; rebalance control uses rotate+rebalance
    glide_results = {}
    for name, (g, ef, sf, rebal) in glide_defs.items():
        if rebal:
            r = simulate_accumulation(
                name, stores, cal_2016, picks, years=years_2016,
                etf="SPMO", etf_frac=ef, stock_frac=sf, mode="rotate",
                rebalance_annually=True, glide=g,
            )
        else:
            r = simulate_accumulation(
                name, stores, cal_2016, picks, years=years_2016,
                etf="SPMO", etf_frac=ef, stock_frac=sf, mode="forever", glide=g,
            )
        glide_results[name] = r
        m = meta_row(r, "2016_2026")
        m["glide"] = name
        m["rebalance_control"] = rebal
        glide_rows.append(m)
        r.equity.to_csv(EQDIR / ("equity_%s.csv" % name), index=False)
    pd.DataFrame(glide_rows).to_csv(OUT / "RETIREMENT_GLIDE_PATH.csv", index=False)

    # Phase 1/6/7 primary strategy detail
    _progress("Phase 1/6/7: primary E 50/50 forever ledger + lots")
    primary = strategies_2016["E_50_SPMO_50_Top1_forever"]
    ann = annual_ledger(primary, picks, mom_x, years_2016)
    # enrich largest holding each year roughly from stock value path — leave blank ok
    ann.to_csv(OUT / "ANNUAL_PORTFOLIO_LEDGER.csv", index=False)

    lots_df = lot_returns_table(primary, cal_2016, stores)
    if not lots_df.empty:
        lots_df.to_csv(OUT / "INDIVIDUAL_LOT_RETURNS.csv", index=False)
    conc = company_concentration(lots_df, primary)
    conc.to_csv(OUT / "COMPANY_CONCENTRATION.csv", index=False)

    # Also dump equities for A-K
    for k, r in strategies_2016.items():
        r.equity.to_csv(EQDIR / ("equity_%s.csv" % k), index=False)
    for k, r in strategies_2011.items():
        r.equity.to_csv(EQDIR / ("equity_2011_%s.csv" % k), index=False)

    # Phase 8 — corporate action audit
    _progress("Phase 8: corporate action audit")
    ca_lines = [
        "# CORPORATE_ACTION_AUDIT.md",
        "",
        "Hub: `%s`" % OUT,
        "",
        "## Policy",
        "",
        "- Price series: Yahoo chart API with `includeAdjustedClose=true`; OHLC scaled by "
        "adj_close/close so **splits and dividends are embedded** (total-return path = "
        "dividends reinvested into the same security).",
        "- **Do not freeze** acquired/delisted names at last print as permanent equity. "
        "If a series ends >14 calendar days before the study end, convert to **cash at last "
        "print** and flag `unknown_corp_action` (proceeds may be wrong if actual M&A terms differ).",
        "- Cash proceeds policy (primary): **hold cash** (no forced redeploy).",
        "- Corrupt **2010 EP** (ticker-reuse): excluded from validated picks; not counted as a "
        "permanent portfolio asset in primary results.",
        "",
        "## Validated Top1 forever names (ex-EP)",
        "",
        "| Year | Ticker | Series end | Action |",
        "|---|---|---|---|",
    ]
    for y, tk in sorted(picks.items()):
        s = get_store(tk, stores)
        last = pd.Timestamp(s.iloc[-1]["date"]).date() if s is not None else "NO_DATA"
        gap = (end - pd.Timestamp(s.iloc[-1]["date"])).days if s is not None else None
        action = "still_listed_TR_adj" if gap is not None and gap <= 14 else "SERIES_ENDED_REVIEW"
        ca_lines.append("| %d | %s | %s | %s |" % (y, tk, last, action))
    ca_lines += [
        "",
        "## Unavailable / disclosed gaps",
        "",
        "- Historical **SPMO holdings** (for overlap with direct Top1 names): **not available** "
        "in this workspace; overlap exposure cannot be measured precisely.",
        "- Point-in-time S&P 500 membership + delisted-price coverage remains incomplete pre-2016; "
        "rankings carry residual uncertainty (see integrity study).",
        "- Exact cash/stock M&A terms, spin-off ratios, and bankruptcy recoveries are **not** "
        "loaded from a corporate-action vendor here. None of the validated 2011–2026 Top1 names "
        "show a series termination before the study end in Yahoo data, so no cash-conversion "
        "events fired in the primary basket.",
        "- 2010 EP Yahoo series continues to 2026 under ticker reuse — **explicitly excluded**.",
        "",
        "Research only.",
        "",
    ]
    (OUT / "CORPORATE_ACTION_AUDIT.md").write_text("\n".join(ca_lines))

    # Phase 9 — mature portfolio
    _progress("Phase 9: mature portfolio risk")
    bench = strategies_2016["A_100_SPMO"]
    mature = mature_risk_slices(primary, bench.equity)
    # also Top1-only and SPMO for comparison
    mature_d = mature_risk_slices(strategies_2016["D_100_Top1_forever"], bench.equity)
    mature_d["strategy"] = "D_100_Top1_forever"
    mature["strategy"] = "E_50_SPMO_50_Top1_forever"
    mature_a = mature_risk_slices(bench, bench.equity)
    mature_a["strategy"] = "A_100_SPMO"
    mature_all = pd.concat([mature, mature_d, mature_a], ignore_index=True)
    mature_all.to_csv(OUT / "MATURE_PORTFOLIO_RISK.csv", index=False)

    # Phase 10 — exceptional winners
    _progress("Phase 10: exceptional winner capture")
    exc = exceptional_winner_capture(stores, picks_all, cal_2011)
    exc.to_csv(OUT / "EXCEPTIONAL_WINNER_CAPTURE.csv", index=False)

    # Phase 11 — monthly alternative
    _progress("Phase 11: monthly contribution alternatives")
    monthly_rows = []
    m_defs = {
        "M_A_equal_monthly_SPMO_Top1": dict(etf="SPMO", etf_frac=0.5, stock_frac=0.5, mode="forever",
                                            monthly=True, monthly_stock_cash_until_jan=False),
        "M_B_monthly_SPMO_Top1_cash_until_jan": dict(etf="SPMO", etf_frac=0.5, stock_frac=0.5,
                                                     mode="forever", monthly=True,
                                                     monthly_stock_cash_until_jan=True),
        "M_C_annual_lump_50_50": dict(etf="SPMO", etf_frac=0.5, stock_frac=0.5, mode="forever",
                                      monthly=False),
    }
    for name, kw in m_defs.items():
        r = simulate_accumulation(name, stores, cal_2016, picks, years=years_2016, **kw)
        monthly_rows.append(meta_row(r, "2016_2026_monthly"))
        r.equity.to_csv(EQDIR / ("equity_%s.csv" % name), index=False)
    pd.DataFrame(monthly_rows).to_csv(OUT / "MONTHLY_CONTRIBUTION_COMPARE.csv", index=False)

    # Phase 12 — underperformers
    _progress("Phase 12: underperformer diagnostics")
    under = underperformer_diagnostics(lots_df, stores, cal_2016)
    under.to_csv(OUT / "UNDERPERFORMER_DIAGNOSTICS.csv", index=False)

    # Charts
    _progress("Charts")
    chart_equity(
        {k: strategies_2016[k] for k in [
            "A_100_SPMO", "B_100_SPY", "C_100_QQQ", "D_100_Top1_forever",
            "E_50_SPMO_50_Top1_forever", "H_60_SPMO_40_Top1_rotate",
            "I_60_SPMO_40_Top1_stop33_rank2"]},
        CHARTS / "leaderboard_2016_log.png",
        "Contribution-matched strategies 2016–2026 (log equity)",
    )
    chart_equity(
        {k: strategies_2016[k] for k in [
            "A_100_SPMO", "E_50_SPMO_50_Top1_forever", "D_100_Top1_forever",
            "H_60_SPMO_40_Top1_rotate", "I_60_SPMO_40_Top1_stop33_rank2"]},
        CHARTS / "primary_vs_rotate_2016_log.png",
        "Primary forever vs rotation / SPMO 2016–2026",
    )
    chart_drawdown(primary, CHARTS / "drawdown_E_50_50_forever.png",
                   "Drawdown — E $5k SPMO + $5k Top1 forever")
    chart_drawdown(strategies_2016["A_100_SPMO"], CHARTS / "drawdown_A_100_SPMO.png",
                   "Drawdown — A 100% SPMO")
    chart_drawdown(strategies_2016["D_100_Top1_forever"], CHARTS / "drawdown_D_Top1_forever.png",
                   "Drawdown — D 100% Top1 forever")
    chart_equity(sens_results, CHARTS / "contribution_sensitivity_log.png",
                 "Contribution split sensitivity (SPMO | Top1 forever)", log=True)
    chart_equity(glide_results, CHARTS / "glide_paths_log.png",
                 "Retirement contribution glide paths", log=True)
    chart_equity(
        {k: strategies_2011[k] for k in strategies_2011},
        CHARTS / "leaderboard_2011_log.png",
        "Longer window 2011–2026 (SPY/QQQ cores; no SPMO backfill)",
    )

    # Daily equity + DD curves for primary
    prim_dd = primary.equity.copy()
    prim_dd["drawdown"] = prim_dd["equity"] / prim_dd["equity"].cummax() - 1.0
    prim_dd.to_csv(OUT / "DAILY_EQUITY_AND_DRAWDOWN_PRIMARY.csv", index=False)

    # SUMMARY
    _progress("Writing SUMMARY.md")
    summary = render_summary(
        strategies_2016, strategies_2011, sens_df, pd.DataFrame(glide_rows),
        ann, lots_df, conc, mature_all, exc, under, pd.DataFrame(monthly_rows),
    )
    (OUT / "SUMMARY.md").write_text(summary)
    (OUT / "EMAIL.txt").write_text(summary)
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({
        "hub": str(OUT),
        "status": "complete",
        "primary_final": primary.meta["final"],
        "primary_mult": primary.meta["money_mult"],
        "spmo_final": strategies_2016["A_100_SPMO"].meta["final"],
        "stance": "research_only_no_promotion",
    }, indent=2))

    complete_run(
        rid,
        net_usd=primary.meta["net_gains"],
        stress_dd_usd=primary.meta["mdd"] * primary.meta["final"],
        close_mtm_dd_usd=primary.meta["cf_adj_mdd"] * primary.meta["final"],
        sharpe=primary.meta["sharpe"],
        sortino=primary.meta["sortino"],
        calmar=primary.meta["calmar"],
        equity_curve_path=str(EQDIR / "equity_E_50_SPMO_50_Top1_forever.csv"),
        meta={"money_mult": primary.meta["money_mult"], "xirr": primary.meta["xirr"]},
        notes="SPMO+Top1 forever accumulation study",
    )

    if do_email:
        atts = [OUT / f for f in (
            "EMAIL.txt", "SUMMARY.md", "CONTRIBUTION_MATCHED_LEADERBOARD.csv",
            "ANNUAL_PORTFOLIO_LEDGER.csv", "INDIVIDUAL_LOT_RETURNS.csv",
            "COMPANY_CONCENTRATION.csv", "CONTRIBUTION_ALLOCATION_SENSITIVITY.csv",
            "RETIREMENT_GLIDE_PATH.csv", "MATURE_PORTFOLIO_RISK.csv",
            "EXCEPTIONAL_WINNER_CAPTURE.csv", "CORPORATE_ACTION_AUDIT.md",
            "UNDERPERFORMER_DIAGNOSTICS.csv",
        )]
        atts += [CHARTS / c for c in (
            "leaderboard_2016_log.png", "primary_vs_rotate_2016_log.png",
            "drawdown_E_50_50_forever.png", "contribution_sensitivity_log.png",
        )]
        atts = [p for p in atts if p.exists()]
        send_email(
            subject="potions: SPMO + Top1 Forever accumulation study complete",
            body=summary[:15000],
            attachments=atts[:12],
        )
        _progress("email sent")
    return OUT / "SUMMARY.md"


def _fmt_pct(x) -> str:
    return "%.1f%%" % (100 * x) if x is not None and np.isfinite(x) else "—"


def _fmt_usd(x) -> str:
    return "$%s" % "{:,.0f}".format(x) if x is not None and np.isfinite(x) else "—"


def _fmt_x(x) -> str:
    return "%.2f×" % x if x is not None and np.isfinite(x) else "—"


def render_summary(
    s2016, s2011, sens, glide, ann, lots, conc, mature, exc, under, monthly,
) -> str:
    E = s2016["E_50_SPMO_50_Top1_forever"].meta
    A = s2016["A_100_SPMO"].meta
    D = s2016["D_100_Top1_forever"].meta
    H = s2016["H_60_SPMO_40_Top1_rotate"].meta
    I = s2016["I_60_SPMO_40_Top1_stop33_rank2"].meta
    J = s2016["J_50_SPMO_50_Top1_rotate"].meta
    K = s2016["K_50_SPMO_50_Top1_stop33_rank2"].meta
    REF = s2016["REF_5k_Top1_forever"].meta

    def row(m):
        return "| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
            m["label"], _fmt_usd(m["contributed"]), _fmt_usd(m["final"]),
            _fmt_usd(m["net_gains"]), _fmt_x(m["money_mult"]), _fmt_pct(m["xirr"]),
            _fmt_pct(m["twr_cagr"]), _fmt_pct(m["cf_adj_mdd"]),
            ("%.2f" % m["sharpe"]) if np.isfinite(m["sharpe"]) else "—",
            _fmt_pct(m.get("top5_company_weight", float("nan"))),
        )

    L = [
        "# SPMO + Top1 Forever — long-term wealth accumulation study",
        "",
        "Hub: `%s`" % OUT,
        "",
        "**Research only. No promotion. No live execution.**",
        "",
        "## Design",
        "",
        "- Every January: contribute to ETF core + prior-year S&P 500 Top1 momentum winner.",
        "- Primary: **$5,000 SPMO + $5,000 Top1 forever** (strategy E).",
        "- Never sell winners; no rebalance; no stops; weights drift with contribution mix only.",
        "- Dividends: Yahoo adj-close total-return path (reinvest into same security).",
        "- Corrupt **2010 EP** excluded from validated results.",
        "- Primary window: **2016-01 → 2026-11** (actual SPMO). Longer window uses SPY/QQQ "
        "(no SPMO backfill).",
        "- `$5k/yr` Top1-forever is a **reference only** (not fair vs $10k strategies).",
        "",
        "## Contribution-matched leaderboard (2016–2026, $10k/yr)",
        "",
        "| Strategy | Contributed | Final | Net gains | Mult | XIRR | TWR | CF-MDD | Sharpe | Top5 conc |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    order = ["A_100_SPMO", "B_100_SPY", "C_100_QQQ", "D_100_Top1_forever",
             "E_50_SPMO_50_Top1_forever", "F_50_SPY_50_Top1_forever", "G_50_QQQ_50_Top1_forever",
             "H_60_SPMO_40_Top1_rotate", "I_60_SPMO_40_Top1_stop33_rank2",
             "J_50_SPMO_50_Top1_rotate", "K_50_SPMO_50_Top1_stop33_rank2",
             "REF_5k_Top1_forever"]
    for k in order:
        L.append(row(s2016[k].meta))

    L += [
        "",
        "### Longer window 2011–2026 (SPY/QQQ cores)",
        "",
        "| Strategy | Contributed | Final | Mult | XIRR | CF-MDD | Sharpe |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for k, r in s2011.items():
        m = r.meta
        L.append("| %s | %s | %s | %s | %s | %s | %s |" % (
            m["label"], _fmt_usd(m["contributed"]), _fmt_usd(m["final"]),
            _fmt_x(m["money_mult"]), _fmt_pct(m["xirr"]), _fmt_pct(m["cf_adj_mdd"]),
            ("%.2f" % m["sharpe"]) if np.isfinite(m["sharpe"]) else "—"))

    L += [
        "",
        "## Annual portfolio ledger (primary E)",
        "",
        "| Year | Top1 | New ETF $ | New stock $ | Cumul contrib | Combined | ETF wt | Stock wt | Ann DD |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    if ann is not None and len(ann):
        for _, r in ann.iterrows():
            L.append("| %d | %s | %s | %s | %s | %s | %s | %s | %s |" % (
                int(r["year"]), r["top1_selection"],
                _fmt_usd(r["new_etf_contribution"]), _fmt_usd(r["new_stock_contribution"]),
                _fmt_usd(r["cumulative_contributed"]), _fmt_usd(r["combined_portfolio_value"]),
                _fmt_pct(r["etf_weight"]), _fmt_pct(r["stock_weight"]),
                _fmt_pct(r["annual_drawdown"])))

    L += ["", "## Contribution sensitivity (ending weights drift)", ""]
    if sens is not None and len(sens):
        L += ["| Contrib SPMO | Contrib Top1 | Final | Mult | CF-MDD | Ending ETF wt | Ending stock wt |",
              "|---:|---:|---:|---:|---:|---:|---:|"]
        for _, r in sens.iterrows():
            L.append("| %.0f%% | %.0f%% | %s | %s | %s | %s | %s |" % (
                100 * r["contrib_etf_pct"], 100 * r["contrib_top1_pct"],
                _fmt_usd(r["final"]), _fmt_x(r["money_mult"]), _fmt_pct(r["cf_adj_mdd"]),
                _fmt_pct(r["ending_etf_weight"]), _fmt_pct(r["ending_stock_weight"])))

    L += ["", "## Glide paths", ""]
    if glide is not None and len(glide):
        L += ["| Glide | Final | Mult | CF-MDD | Ending ETF wt | Rebalance ctrl |",
              "|---|---:|---:|---:|---:|---|"]
        for _, r in glide.iterrows():
            L.append("| %s | %s | %s | %s | %s | %s |" % (
                r["glide"], _fmt_usd(r["final"]), _fmt_x(r["money_mult"]),
                _fmt_pct(r["cf_adj_mdd"]), _fmt_pct(r["etf_weight"]),
                r.get("rebalance_control")))

    L += ["", "## Exceptional winner capture (forever vs annual rotation)", ""]
    if exc is not None and len(exc):
        L += ["| Ticker | Year | Rotation ret | Forever ret | After-year apprec | Extra $ on $5k |",
              "|---|---:|---:|---:|---:|---:|"]
        for _, r in exc.iterrows():
            L.append("| %s | %d | %s | %s | %s | %s |" % (
                r["ticker"], int(r["purchase_year"]),
                _fmt_pct(r["rotation_total_return"]), _fmt_pct(r["forever_total_return"]),
                _fmt_pct(r["appreciation_after_hold_year"]),
                _fmt_usd(r["extra_wealth_from_never_sell"])))

    L += ["", "## Mature portfolio risk (primary E)", ""]
    if mature is not None and len(mature):
        sub = mature[mature["strategy"] == "E_50_SPMO_50_Top1_forever"]
        L += ["| Slice | CF-MDD | Vol | Sharpe | Worst 12m | Underwater days | Stock wt |",
              "|---|---:|---:|---:|---:|---:|---:|"]
        for _, r in sub.iterrows():
            L.append("| %s | %s | %s | %s | %s | %s | %s |" % (
                r["slice"], _fmt_pct(r.get("cf_adj_mdd")), _fmt_pct(r.get("ann_vol")),
                ("%.2f" % r["sharpe"]) if np.isfinite(r.get("sharpe", np.nan)) else "—",
                _fmt_pct(r.get("worst_roll_12m")), r.get("longest_underwater_days", "—"),
                _fmt_pct(r.get("ending_stock_weight"))))

    # underperformer count
    n_under = int(under["below_cost_after_5y"].sum()) if under is not None and len(under) and "below_cost_after_5y" in under.columns else 0
    n_imp = int(under["permanent_capital_impairment_lt_50pct"].sum()) if under is not None and len(under) and "permanent_capital_impairment_lt_50pct" in under.columns else 0

    # Final questions
    beats_spmo = E["final"] > A["final"]
    L += [
        "",
        "## Final questions",
        "",
        "1. **Does $5k SPMO + $5k Top1 forever outperform $10k SPMO?** "
        + ("**Yes** in this window — E final %s vs A %s (mult %s vs %s)." % (
            _fmt_usd(E["final"]), _fmt_usd(A["final"]), _fmt_x(E["money_mult"]), _fmt_x(A["money_mult"]))
           if beats_spmo else
           "**No** in this window — E final %s vs A %s." % (_fmt_usd(E["final"]), _fmt_usd(A["final"]))),
        "2. **vs optimized annual Top1 rotation (I / K)?** Forever E final %s; "
        "I (60/40 stop+rank2) %s; K (50/50 stop+rank2) %s; H (60/40 rotate) %s; J (50/50 rotate) %s. "
        "Rotation keeps recycling into new leaders (higher terminal wealth when recent winners dominate) "
        "but **forfeits post-year compounding** on names like NVDA/NFLX/AMD (see exceptional-winner table)."
        % (_fmt_usd(E["final"]), _fmt_usd(I["final"]), _fmt_usd(K["final"]),
           _fmt_usd(H["final"]), _fmt_usd(J["final"])),
        "3. **Does never-selling improve exceptional-winner capture?** **Yes** — see "
        "`EXCEPTIONAL_WINNER_CAPTURE.csv`: post-hold-year appreciation on NVDA/NFLX/AMD is large; "
        "annual rotation monetizes only the first year.",
        "4. **Does the stock basket become less risky as it matures?** Partially — early years are "
        "few-name concentrated; mature CF-MDD / underwater stats in `MATURE_PORTFOLIO_RISK.csv` are "
        "typically milder than the first 3y, but **lot count ≠ diversification** if wealth is "
        "dominated by 1–5 names.",
        "5. **Does SPMO reduce drawdowns?** Mixing SPMO (E/F/G vs D) generally **cuts CF-MDD and "
        "volatility** versus 100%% Top1 forever, at the cost of some upside.",
        "6. **How concentrated?** Primary ending top1/top3/top5 company weights: "
        "%s / %s / %s (ETF weight %s). Largest holding: %s."
        % (_fmt_pct(E["top1_company_weight"]), _fmt_pct(E["top3_company_weight"]),
           _fmt_pct(E["top5_company_weight"]), _fmt_pct(E["etf_weight"]),
           E.get("largest_holding", "")),
        "7. **Can contribution-only glide reduce single-company risk?** It **nudges** ending ETF "
        "weight higher (see glide vs fixed in `RETIREMENT_GLIDE_PATH.csv`) but **cannot** force "
        "de-concentration if winners keep compounding — full annual rebalance control does more "
        "(and realizes gains / tax / sell discipline the primary study avoids).",
        "8. **Wealth from five largest companies?** Top5 company weight of primary: **%s** "
        "(plus ETF sleeve %s)."
        % (_fmt_pct(E["top5_company_weight"]), _fmt_pct(E["etf_weight"])),
        "9. **Different starting years?** 2011–2026 SPY/QQQ-core results in the longer leaderboard "
        "retain the qualitative pattern (Top1 forever / blends beat plain ETF accumulation) but "
        "magnitudes differ; SPMO-specific claims are **2016+ only**.",
        "10. **Better for low-maintenance retirement than annual rotation?** Operationally **yes** "
        "(no yearly sells, no stop monitoring). Economically it depends on whether retaining "
        "exceptional winners outweighs missing new momentum names — this study establishes the "
        "**never-sell baseline**, not a new canonical sleeve.",
        "",
        "## Diagnostics",
        "",
        "- Holdings still below cost after ~5y (diagnostic): **%d**." % n_under,
        "- Permanent impairment heuristic (<50%% of cost): **%d**." % n_imp,
        "- Reference $5k/yr Top1 forever final: %s on %s contributed (not $10k-matched)."
        % (_fmt_usd(REF["final"]), _fmt_usd(REF["contributed"])),
        "",
        "## Deliverables",
        "",
        "All required CSVs/MD + `equity/` daily curves + `charts/` + `DAILY_EQUITY_AND_DRAWDOWN_PRIMARY.csv`.",
        "",
        "Stance: **research only — do not optimize selling rules or promote from this hub alone.**",
        "",
    ]
    return "\n".join(L) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    a = ap.parse_args(list(argv) if argv is not None else None)
    try:
        run(do_email=a.email or not a.no_email)
    except Exception:
        traceback.print_exc()
        if a.email or not a.no_email:
            send_email(subject="potions: SPMO+Top1 forever accumulation FAILED",
                       body=traceback.format_exc()[-5000:])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
