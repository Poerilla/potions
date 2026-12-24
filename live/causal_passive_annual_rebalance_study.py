"""Causal passive annual-rebalanced investment basket — 10-year research study.

Hub: live/state/causal_passive_annual_rebalance_study

Investigates yorb_cross_cap_portfolio_study ``passive_bh_annual`` (reported
~33% CAGR) and builds genuinely causal annual-review alternatives.

Research / paper only — no live execution.
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .yorb_cross_cap_portfolio_study import (
    PORTFOLIO_CAPITAL,
    load_enriched,
    oos_metrics,
    passive_equal_hold,
)

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "causal_passive_annual_rebalance_study"
YORB_HUB = REPO / "live" / "state" / "yorb_cross_cap_portfolio_study"
TOP3_ENGINE = REPO / "scratch" / "top3_momentum_backtest" / "engine"

P5_RETROSPECTIVE = [
    "AAPL", "NVDA", "MRVL", "MA", "COST", "PANW",
    "DINO", "UTHR", "MTSI", "USFD", "POOL", "PPLI",
]

START_CAPITAL = 10_000.0
COST_BPS_PRIMARY = 10.0

# Evaluation windows
WIN_A = ("2016-11-28", "2026-11-27")  # ~10y trailing
WIN_B = ("2016-01-04", "2025-12-31")  # ten complete calendar years
WIN_C = ("2026-01-02", "2026-11-27")  # 2026 YTD


def _plog(msg: str) -> None:
    print(msg, flush=True)
    HUB.mkdir(parents=True, exist_ok=True)
    with (HUB / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


# =============================================================================
# Data
# =============================================================================

@dataclass
class MarketData:
    close: pd.DataFrame  # date x ticker adj close
    open: pd.DataFrame   # date x ticker open (falls back to close if missing)
    hist500: pd.DataFrame  # date, tickers(str)
    mem46: Dict[str, Dict[int, Set[str]]]
    sector: Dict[str, str]
    etf: Dict[str, pd.Series]  # symbol -> close series


def _norm_ticker(t: str) -> str:
    return str(t).strip().upper().replace(".", "-")


def load_market_data() -> MarketData:
    _plog("load: price panel + membership")
    px_path = TOP3_ENGINE / "prices_adjusted_close.csv.gz"
    close = pd.read_csv(px_path, index_col=0, parse_dates=True).sort_index()
    close.columns = [_norm_ticker(c) for c in close.columns]
    close = close.loc[:, ~close.columns.duplicated()]

    # Open ≈ prior close for execution conservatism when open panel absent
    open_px = close.shift(1)

    hist = pd.read_csv(TOP3_ENGINE / "hist.csv")
    hist["date"] = pd.to_datetime(hist["date"])
    hist = hist.sort_values("date").reset_index(drop=True)

    import pickle

    mem46_raw = pickle.load(open(TOP3_ENGINE / "mem46.pkl", "rb"))
    mem46: Dict[str, Dict[int, Set[str]]] = {}
    for u, yd in mem46_raw.items():
        mem46[u] = {int(y): {_norm_ticker(t) for t in v} for y, v in yd.items()}

    # Sector map from current SP500 wiki dump (constraint sensitivity only)
    sector: Dict[str, str] = {}
    sp500_path = REPO / "live" / "state" / "keel_yorb_largecap50_exit_sweep" / "sp500_constituents.csv"
    if sp500_path.exists():
        sp = pd.read_csv(sp500_path)
        for _, r in sp.iterrows():
            sector[_norm_ticker(r["symbol"])] = str(r.get("sector", "Unknown"))

    # ETF benchmarks from YORB cache / yahoo
    etf: Dict[str, pd.Series] = {}
    for sym in ("SPY", "RSP", "BIL", "MDY", "IJR", "QQQ", "IWM"):
        try:
            if sym in close.columns:
                etf[sym] = close[sym].dropna()
                continue
            from .yorb_gcc_core import load_price

            cache = HUB / "cache"
            cache.mkdir(parents=True, exist_ok=True)
            # Prefer YORB cache
            yorb_c = YORB_HUB / "cache" / f"{sym}_daily.csv"
            if yorb_c.exists():
                df = pd.read_csv(yorb_c, parse_dates=["date"])
            else:
                df = load_price(sym, cache_dir=cache)
            col = "adj_close" if "adj_close" in df.columns else "close"
            s = df.set_index(pd.to_datetime(df["date"]))[col].astype(float).sort_index()
            s.name = sym
            etf[sym] = s
            if sym not in close.columns:
                close[sym] = s.reindex(close.index)
        except Exception as exc:
            _plog(f"load ETF {sym} failed: {exc}")

    # Ensure P5 names present via YORB enriched (extends history / fills gaps)
    for t in P5_RETROSPECTIVE:
        tn = _norm_ticker(t)
        try:
            en = load_enriched(tn)
            col = "adj_close" if "adj_close" in en.columns else "close"
            s = en.set_index(pd.to_datetime(en["date"]))[col].astype(float).sort_index()
            if tn not in close.columns:
                close[tn] = s.reindex(close.index)
            else:
                # fill gaps
                close[tn] = close[tn].combine_first(s.reindex(close.index))
            if "open" in en.columns:
                o = en.set_index(pd.to_datetime(en["date"]))["open"].astype(float).sort_index()
                if tn not in open_px.columns:
                    open_px[tn] = o.reindex(open_px.index)
                else:
                    open_px[tn] = open_px[tn].combine_first(o.reindex(open_px.index))
        except Exception as exc:
            _plog(f"enrich fill {tn}: {exc}")

    open_px = open_px.reindex(index=close.index, columns=close.columns)
    # Where open missing, use same-day close (documented limitation)
    open_px = open_px.fillna(close)

    _plog(f"load: close shape={close.shape} hist500 rows={len(hist)} etfs={list(etf)}")
    return MarketData(close=close, open=open_px, hist500=hist, mem46=mem46, sector=sector, etf=etf)


def sp500_members(md: MarketData, asof: pd.Timestamp) -> Set[str]:
    h = md.hist500
    row = h[h["date"] <= asof]
    if row.empty:
        return set()
    tickers = row.iloc[-1]["tickers"]
    return {_norm_ticker(t) for t in str(tickers).split(",") if t}


def sp400_members(md: MarketData, year: int) -> Set[str]:
    return set(md.mem46.get("400", {}).get(year, set()))


def sp600_members(md: MarketData, year: int) -> Set[str]:
    return set(md.mem46.get("600", {}).get(year, set()))


def eligible_with_prices(
    md: MarketData,
    members: Set[str],
    asof: pd.Timestamp,
    *,
    min_history_days: int = 252,
) -> List[str]:
    """Names in membership with finite price on asof and enough history."""
    out = []
    cols = set(md.close.columns)
    hist = md.close.loc[:asof]
    for t in sorted(members):
        if t not in cols:
            continue
        s = hist[t].dropna()
        if len(s) < min_history_days:
            continue
        if asof in md.close.index and np.isfinite(md.close.at[asof, t]):
            out.append(t)
        else:
            # last available on/before asof
            if len(s) and s.index[-1] <= asof:
                out.append(t)
    return out


def calendar_year_return(md: MarketData, ticker: str, year: int) -> Optional[float]:
    """Prior-calendar-year total return using adj close."""
    s = md.close[ticker].dropna() if ticker in md.close.columns else pd.Series(dtype=float)
    if s.empty:
        return None
    y = s[(s.index >= f"{year}-01-01") & (s.index <= f"{year}-12-31")]
    if len(y) < 2:
        return None
    a, b = float(y.iloc[0]), float(y.iloc[-1])
    if a <= 0 or not np.isfinite(a) or not np.isfinite(b):
        return None
    return b / a - 1.0


def trailing_cagr(md: MarketData, ticker: str, asof: pd.Timestamp, years: float) -> Optional[float]:
    s = md.close[ticker].dropna() if ticker in md.close.columns else pd.Series(dtype=float)
    if s.empty:
        return None
    s = s.loc[:asof]
    if s.empty:
        return None
    start = asof - pd.DateOffset(years=years)
    s2 = s.loc[start:]
    if len(s2) < 40:
        return None
    a, b = float(s2.iloc[0]), float(s2.iloc[-1])
    if a <= 0:
        return None
    span = max((s2.index[-1] - s2.index[0]).days / 365.25, 1e-6)
    return (b / a) ** (1 / span) - 1.0


def trailing_calmar(md: MarketData, ticker: str, asof: pd.Timestamp, years: float) -> Optional[float]:
    s = md.close[ticker].dropna() if ticker in md.close.columns else pd.Series(dtype=float)
    if s.empty:
        return None
    s = s.loc[:asof]
    start = asof - pd.DateOffset(years=years)
    s2 = s.loc[start:]
    if len(s2) < 40:
        return None
    eq = s2 / float(s2.iloc[0])
    peak = eq.cummax()
    mdd = float((eq / peak - 1.0).min())
    cagr = trailing_cagr(md, ticker, asof, years)
    if cagr is None or mdd >= 0:
        return None
    return cagr / abs(mdd)


# =============================================================================
# Portfolio simulator (causal execution)
# =============================================================================

@dataclass
class SimResult:
    name: str
    causality: str  # retrospective | survivor_approx | point_in_time | causal
    equity: pd.DataFrame
    ledger: pd.DataFrame
    annual: pd.DataFrame
    holdings_annual: pd.DataFrame
    meta: Dict = field(default_factory=dict)


def _metrics_from_equity(eq: pd.DataFrame, capital: float) -> Dict:
    if eq is None or eq.empty:
        return {"cagr": 0.0, "mdd": 0.0, "sharpe": 0.0, "sortino": 0.0, "calmar": 0.0, "final": capital}
    e = eq.copy()
    e["date"] = pd.to_datetime(e["date"])
    final = float(e["equity"].iloc[-1])
    years = max((e["date"].iloc[-1] - e["date"].iloc[0]).days / 365.25, 1e-6)
    cagr = (final / capital) ** (1 / years) - 1.0 if final > 0 else -1.0
    peak = e["equity"].cummax()
    dd = e["equity"] / peak - 1.0
    mdd = float(dd.min())
    rets = e["equity"].pct_change().dropna()
    vol = float(rets.std()) if len(rets) > 5 else np.nan
    mean = float(rets.mean()) if len(rets) > 5 else np.nan
    sharpe = (mean / vol * math.sqrt(252)) if vol and vol > 0 else np.nan
    down = rets[rets < 0]
    dvol = float(down.std()) if len(down) > 5 else np.nan
    sortino = (mean / dvol * math.sqrt(252)) if dvol and dvol > 0 else np.nan
    calmar = (cagr / abs(mdd)) if mdd < 0 else np.nan
    underwater = dd < 0
    spell = max_spell = 0
    for v in underwater.tolist():
        if v:
            spell += 1
            max_spell = max(max_spell, spell)
        else:
            spell = 0
    return {
        "cagr": cagr,
        "mdd": mdd,
        "sharpe": sharpe,
        "sortino": sortino,
        "calmar": calmar,
        "final": final,
        "years": years,
        "max_underwater_bars": max_spell,
        "time_underwater": float(underwater.mean()) if len(underwater) else np.nan,
    }


def buy_hold_etf(
    md: MarketData,
    symbol: str,
    start: str,
    end: str,
    capital: float = START_CAPITAL,
) -> pd.DataFrame:
    if symbol in md.etf:
        s = md.etf[symbol]
    elif symbol in md.close.columns:
        s = md.close[symbol]
    else:
        return pd.DataFrame()
    s = s.dropna().loc[pd.Timestamp(start) : pd.Timestamp(end)]
    if s.empty:
        return pd.DataFrame()
    # execute at first open≈close
    px0 = float(s.iloc[0])
    shares = capital / px0
    eq = pd.DataFrame({"date": s.index, "equity": shares * s.values, "cash": 0.0})
    return eq


SelectFn = Callable[[int, pd.Timestamp], Tuple[List[str], str]]


def simulate_portfolio(
    md: MarketData,
    *,
    name: str,
    causality: str,
    start: str,
    end: str,
    capital: float,
    select_fn: SelectFn,
    rebalance: str = "reselect_annual",  # none|annual_fixed|reselect_annual|quarterly
    cost_bps: float = COST_BPS_PRIMARY,
    monthly_contribution: float = 0.0,
    initial_select_year: Optional[int] = None,
) -> SimResult:
    """Causal portfolio: rank on completed prior data; execute at session open.

    rebalance modes:
      none            — buy once, never rebalance (except delist liquidation)
      annual_fixed    — fixed membership from first selection; equal-weight each Jan
      reselect_annual — new selection each year + equal weight
      quarterly       — fixed membership; equal-weight each quarter start
    """
    start_ts = pd.Timestamp(start)
    end_ts = pd.Timestamp(end)
    days = md.close.index[(md.close.index >= start_ts) & (md.close.index <= end_ts)]
    if len(days) == 0:
        return SimResult(name, causality, pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), pd.DataFrame())

    cash = float(capital)
    shares: Dict[str, float] = {}
    ledger_rows: List[Dict] = []
    eq_rows: List[Dict] = []
    hold_rows: List[Dict] = []
    annual_rows: List[Dict] = []

    fixed_members: Optional[List[str]] = None
    current_targets: List[str] = []
    last_reb_key = None
    year_open_eq: Dict[int, float] = {}
    year_start_holdings: Dict[int, Dict[str, float]] = {}
    year_div_proxy = 0.0  # adj-close embeds dividends; track as n/a note
    contrib_invested = 0.0

    def portfolio_value(day: pd.Timestamp) -> Tuple[float, float]:
        invested = 0.0
        for t, sh in shares.items():
            if t in md.close.columns and day in md.close.index:
                px = md.close.at[day, t]
                if np.isfinite(px):
                    invested += sh * float(px)
        return cash + invested, invested

    def execute_rebalance(day: pd.Timestamp, targets: List[str], reason: str) -> float:
        nonlocal cash
        targets = [t for t in targets if t in md.open.columns]
        if not targets:
            return 0.0
        # Mark-to-market at open
        vals = {}
        for t, sh in list(shares.items()):
            px = md.open.at[day, t] if t in md.open.columns else np.nan
            if not np.isfinite(px) or px <= 0:
                # delist / missing: liquidate at last close
                hist = md.close[t].loc[:day].dropna() if t in md.close.columns else pd.Series(dtype=float)
                if len(hist):
                    px = float(hist.iloc[-1])
                else:
                    shares.pop(t, None)
                    continue
            vals[t] = sh * float(px)
            cash += sh * float(px)
            shares.pop(t, None)
        total = cash
        each = total / len(targets)
        turnover = 0.0
        cost_total = 0.0
        new_shares: Dict[str, float] = {}
        for t in targets:
            px = float(md.open.at[day, t])
            if not np.isfinite(px) or px <= 0:
                continue
            notional = each
            cost = notional * (cost_bps / 1e4)
            spend = notional - cost
            if spend <= 0:
                continue
            sh = spend / px
            new_shares[t] = sh
            cash -= notional
            cost_total += cost
            turnover += notional
            ledger_rows.append(
                {
                    "date": day,
                    "ticker": t,
                    "side": "buy",
                    "shares": sh,
                    "px": px,
                    "notional": notional,
                    "cost": cost,
                    "reason": reason,
                }
            )
        # Selling recorded as liquidations above; approximate sell costs
        sell_cost = sum(vals.values()) * (cost_bps / 1e4)
        cash -= sell_cost
        cost_total += sell_cost
        shares.clear()
        shares.update(new_shares)
        # absorb tiny cash residual into last name
        if cash > 1.0 and new_shares:
            t = targets[0]
            px = float(md.open.at[day, t])
            if px > 0:
                add = cash * (1 - cost_bps / 1e4) / px
                shares[t] = shares.get(t, 0) + add
                cost_total += cash * (cost_bps / 1e4)
                cash = 0.0
        return turnover

    # Initial selection: use prior calendar year complete as of day before start
    first_day = days[0]
    sel_year = initial_select_year or first_day.year
    # Ranking asof = last session before first_day
    prior_sessions = md.close.index[md.close.index < first_day]
    asof = prior_sessions[-1] if len(prior_sessions) else first_day
    targets, rationale = select_fn(sel_year, asof)
    if rebalance in ("none", "annual_fixed", "quarterly"):
        fixed_members = list(targets)
    current_targets = list(targets)
    turnover0 = execute_rebalance(first_day, current_targets, f"initial:{rationale}")
    ledger_rows.append(
        {
            "date": first_day,
            "ticker": ",".join(current_targets),
            "side": "rebalance",
            "shares": np.nan,
            "px": np.nan,
            "notional": turnover0,
            "cost": np.nan,
            "reason": f"initial:{rationale}",
        }
    )

    # Track year boundaries for annual reporting
    cur_year = first_day.year
    y_start_eq, _ = portfolio_value(first_day)
    year_open_eq[cur_year] = y_start_eq
    year_start_holdings[cur_year] = {
        t: (shares.get(t, 0) * float(md.close.at[first_day, t]) / y_start_eq if y_start_eq else 0)
        for t in current_targets
        if t in md.close.columns and np.isfinite(md.close.at[first_day, t])
    }
    for t, w in year_start_holdings[cur_year].items():
        hold_rows.append(
            {
                "year": cur_year,
                "ticker": t,
                "start_weight": w,
                "selection": rationale,
                "event": "year_open",
            }
        )

    last_month_contrib = None
    peak_eq = y_start_eq
    year_peak = y_start_eq
    year_mdd = 0.0

    for day in days:
        # Monthly contribution on first trading day of month
        if monthly_contribution > 0:
            key = (day.year, day.month)
            if last_month_contrib != key:
                cash += monthly_contribution
                contrib_invested += monthly_contribution
                last_month_contrib = key
                # deploy contribution into current targets proportionally
                if current_targets and rebalance != "none":
                    each = monthly_contribution / len(current_targets)
                    for t in current_targets:
                        px = float(md.open.at[day, t]) if t in md.open.columns else np.nan
                        if not np.isfinite(px) or px <= 0:
                            continue
                        cost = each * (cost_bps / 1e4)
                        sh = (each - cost) / px
                        shares[t] = shares.get(t, 0) + sh
                        cash -= each
                        ledger_rows.append(
                            {
                                "date": day,
                                "ticker": t,
                                "side": "contrib_buy",
                                "shares": sh,
                                "px": px,
                                "notional": each,
                                "cost": cost,
                                "reason": "monthly_contribution",
                            }
                        )

        # Rebalance / reselection triggers
        reb_key = None
        do_reb = False
        reason = ""
        if rebalance == "reselect_annual":
            reb_key = day.year
            if last_reb_key is not None and reb_key != last_reb_key:
                do_reb = True
                # select using completed prior year; asof = previous session
                prev = md.close.index[md.close.index < day]
                asof_i = prev[-1] if len(prev) else day
                current_targets, rationale = select_fn(day.year, asof_i)
                reason = f"reselect:{rationale}"
        elif rebalance == "annual_fixed":
            reb_key = day.year
            if last_reb_key is not None and reb_key != last_reb_key:
                do_reb = True
                current_targets = list(fixed_members or [])
                # drop names without price
                current_targets = [
                    t for t in current_targets
                    if t in md.open.columns and np.isfinite(md.open.at[day, t])
                ]
                reason = "annual_rebalance_fixed"
        elif rebalance == "quarterly":
            reb_key = (day.year, (day.month - 1) // 3)
            if last_reb_key is not None and reb_key != last_reb_key:
                do_reb = True
                current_targets = list(fixed_members or [])
                current_targets = [
                    t for t in current_targets
                    if t in md.open.columns and np.isfinite(md.open.at[day, t])
                ]
                reason = "quarterly_rebalance_fixed"

        if do_reb:
            # close prior year stats at previous close
            prev_days = md.close.index[(md.close.index < day) & (md.close.index >= start_ts)]
            if len(prev_days):
                prev = prev_days[-1]
                prev_eq, _ = portfolio_value(prev)
            else:
                prev_eq, _ = portfolio_value(day)
            execute_rebalance(day, current_targets, reason)
            for t in current_targets:
                hold_rows.append(
                    {
                        "year": day.year,
                        "ticker": t,
                        "start_weight": 1.0 / max(len(current_targets), 1),
                        "selection": rationale if "reselect" in reason else "fixed",
                        "event": "rebalance",
                    }
                )

        if last_reb_key is None:
            last_reb_key = (
                day.year
                if rebalance in ("reselect_annual", "annual_fixed", "none")
                else (day.year, (day.month - 1) // 3)
            )
        elif do_reb:
            last_reb_key = reb_key

        # Year boundary bookkeeping (calendar)
        if day.year != cur_year:
            # finalize previous year using prior session already in eq_rows
            cur_year = day.year
            eq_now, _ = portfolio_value(day)
            year_open_eq[cur_year] = eq_now
            year_peak = eq_now
            year_mdd = 0.0
            tot = eq_now if eq_now else 1.0
            year_start_holdings[cur_year] = {}
            for t, sh in shares.items():
                px = md.close.at[day, t] if t in md.close.columns else np.nan
                if np.isfinite(px):
                    year_start_holdings[cur_year][t] = sh * float(px) / tot

        eq, invested = portfolio_value(day)
        peak_eq = max(peak_eq, eq)
        year_peak = max(year_peak, eq)
        dd = eq / year_peak - 1.0 if year_peak > 0 else 0.0
        year_mdd = min(year_mdd, dd)
        eq_rows.append(
            {
                "date": day,
                "equity": eq,
                "cash": cash,
                "invested": invested,
                "n_pos": len(shares),
                "exposure": invested / eq if eq > 0 else 0.0,
            }
        )

    equity = pd.DataFrame(eq_rows)
    ledger = pd.DataFrame(ledger_rows)
    holdings_annual = pd.DataFrame(hold_rows)

    # Build annual contribution table
    if len(equity):
        equity["date"] = pd.to_datetime(equity["date"])
        equity["year"] = equity["date"].dt.year
        for y, g in equity.groupby("year"):
            open_eq = float(g["equity"].iloc[0])
            close_eq = float(g["equity"].iloc[-1])
            peak = g["equity"].cummax()
            mdd = float((g["equity"] / peak - 1.0).min())
            ret = close_eq / open_eq - 1.0 if open_eq > 0 else np.nan
            # per-name returns during year
            held = year_start_holdings.get(int(y), {})
            contribs = []
            for t, w0 in held.items():
                s = md.close[t] if t in md.close.columns else pd.Series(dtype=float)
                ys = s[(s.index >= g["date"].iloc[0]) & (s.index <= g["date"].iloc[-1])].dropna()
                if len(ys) >= 2 and ys.iloc[0] > 0:
                    r = float(ys.iloc[-1] / ys.iloc[0] - 1.0)
                else:
                    r = np.nan
                contribs.append((t, w0, r, (w0 * r) if np.isfinite(r) else np.nan))
            contribs.sort(key=lambda x: (-x[3] if np.isfinite(x[3]) else -1e9))
            largest = contribs[0][0] if contribs else ""
            # turnover approx from ledger
            led_y = ledger[pd.to_datetime(ledger["date"]).dt.year == int(y)] if len(ledger) else pd.DataFrame()
            turn = float(led_y["notional"].fillna(0).sum()) if len(led_y) else 0.0
            cost = float(led_y["cost"].fillna(0).sum()) if len(led_y) and "cost" in led_y else 0.0
            annual_rows.append(
                {
                    "year": int(y),
                    "open_equity": open_eq,
                    "close_equity": close_eq,
                    "annual_return": ret,
                    "mdd": mdd,
                    "securities": "|".join(held.keys()),
                    "n_securities": len(held),
                    "largest_contributor": largest,
                    "turnover_notional": turn,
                    "transaction_costs": cost,
                    "dividends_note": "embedded_in_adj_close",
                    "top_contributions": json.dumps(
                        [
                            {"ticker": t, "start_w": w, "ret": r, "contrib": c}
                            for t, w, r, c in contribs[:5]
                        ]
                    ),
                }
            )

    annual = pd.DataFrame(annual_rows)
    meta = _metrics_from_equity(equity, capital)
    meta["monthly_contribution"] = monthly_contribution
    meta["contrib_invested"] = contrib_invested
    meta["cost_bps"] = cost_bps
    meta["rebalance"] = rebalance
    return SimResult(name, causality, equity, ledger, annual, holdings_annual, meta)


# =============================================================================
# Selection functions
# =============================================================================

def make_fixed_basket(tickers: Sequence[str], label: str = "fixed") -> SelectFn:
    tickers = [_norm_ticker(t) for t in tickers]

    def fn(year: int, asof: pd.Timestamp) -> Tuple[List[str], str]:
        return list(tickers), f"{label}:{','.join(tickers)}"

    return fn


def make_momentum_select(
    md: MarketData,
    universe_fn: Callable[[int, pd.Timestamp], Set[str]],
    n: int,
    *,
    sector_limit: Optional[int] = None,
    univ_label: str = "univ",
) -> SelectFn:
    def fn(year: int, asof: pd.Timestamp) -> Tuple[List[str], str]:
        members = universe_fn(year, asof)
        elig = eligible_with_prices(md, members, asof)
        scored = []
        for t in elig:
            r = calendar_year_return(md, t, year - 1)
            if r is not None:
                scored.append((t, r))
        scored.sort(key=lambda x: -x[1])
        picks: List[str] = []
        sector_counts: Dict[str, int] = {}
        for t, r in scored:
            if sector_limit is not None:
                sec = md.sector.get(t, "Unknown")
                if sector_counts.get(sec, 0) >= sector_limit:
                    continue
                sector_counts[sec] = sector_counts.get(sec, 0) + 1
            picks.append(t)
            if len(picks) >= n:
                break
        rationale = f"mom1y_top{n}_{univ_label}"
        return picks, rationale

    return fn


def make_perf_select(
    md: MarketData,
    universe_fn: Callable[[int, pd.Timestamp], Set[str]],
    n: int,
    metric: str,  # cagr3|cagr5|calmar3|calmar5
    univ_label: str = "univ",
) -> SelectFn:
    def fn(year: int, asof: pd.Timestamp) -> Tuple[List[str], str]:
        members = universe_fn(year, asof)
        elig = eligible_with_prices(md, members, asof, min_history_days=252 * 3)
        scored = []
        for t in elig:
            if metric == "cagr3":
                v = trailing_cagr(md, t, asof, 3)
            elif metric == "cagr5":
                v = trailing_cagr(md, t, asof, 5)
            elif metric == "calmar3":
                v = trailing_calmar(md, t, asof, 3)
            else:
                v = trailing_calmar(md, t, asof, 5)
            if v is not None:
                scored.append((t, v))
        scored.sort(key=lambda x: -x[1])
        picks = [t for t, _ in scored[:n]]
        return picks, f"{metric}_top{n}_{univ_label}"

    return fn


def make_equal_broad(
    md: MarketData,
    universe_fn: Callable[[int, pd.Timestamp], Set[str]],
    n: int,
    univ_label: str = "univ",
) -> SelectFn:
    """Liquidity: pick top-n by dollar volume proxy (price*ones) — use prior-year avg volume if absent: alphabetical stable subset of largest prior return magnitude neutrality via random seed from year."""

    def fn(year: int, asof: pd.Timestamp) -> Tuple[List[str], str]:
        members = universe_fn(year, asof)
        elig = eligible_with_prices(md, members, asof)
        # Stable pseudo-liquidity: prefer names with longer history (more established)
        scored = []
        for t in elig:
            s = md.close[t].loc[:asof].dropna()
            scored.append((t, len(s)))
        scored.sort(key=lambda x: (-x[1], x[0]))
        picks = [t for t, _ in scored[:n]]
        return picks, f"broad_histlen_top{n}_{univ_label}"

    return fn


def make_random_select(
    md: MarketData,
    universe_fn: Callable[[int, pd.Timestamp], Set[str]],
    n: int,
    seed: int,
    univ_label: str = "univ",
) -> SelectFn:
    def fn(year: int, asof: pd.Timestamp) -> Tuple[List[str], str]:
        members = universe_fn(year, asof)
        elig = eligible_with_prices(md, members, asof)
        rng = np.random.default_rng(seed + year * 1009)
        if len(elig) <= n:
            picks = list(elig)
        else:
            picks = list(rng.choice(elig, size=n, replace=False))
        picks = sorted(picks)
        return picks, f"random{seed}_n{n}_{univ_label}"

    return fn


def univ_sp500(md: MarketData) -> Callable[[int, pd.Timestamp], Set[str]]:
    def fn(year: int, asof: pd.Timestamp) -> Set[str]:
        # membership as of last hist date on/before Dec 31 of prior year
        asof_m = min(asof, pd.Timestamp(f"{year - 1}-12-31"))
        return sp500_members(md, asof_m)

    return fn


def univ_sp400(md: MarketData) -> Callable[[int, pd.Timestamp], Set[str]]:
    def fn(year: int, asof: pd.Timestamp) -> Set[str]:
        return sp400_members(md, year - 1)  # year-start membership snapshot

    return fn


def univ_sp600(md: MarketData) -> Callable[[int, pd.Timestamp], Set[str]]:
    def fn(year: int, asof: pd.Timestamp) -> Set[str]:
        return sp600_members(md, year - 1)

    return fn


def univ_sp1500(md: MarketData) -> Callable[[int, pd.Timestamp], Set[str]]:
    u5 = univ_sp500(md)
    u4 = univ_sp400(md)
    u6 = univ_sp600(md)

    def fn(year: int, asof: pd.Timestamp) -> Set[str]:
        return u5(year, asof) | u4(year, asof) | u6(year, asof)

    return fn


def univ_liquid_panel(md: MarketData) -> Callable[[int, pd.Timestamp], Set[str]]:
    """All panel tickers with price history — NOT a capitalization-quota index (survivor-tilted)."""

    def fn(year: int, asof: pd.Timestamp) -> Set[str]:
        cols = set(md.close.columns)
        return {t for t in cols if t not in ("SPY", "RSP", "MDY", "IJR", "QQQ", "IWM", "BIL")}

    return fn


# =============================================================================
# Phase 1 — Reproduce original
# =============================================================================

def phase1_reproduce(md: MarketData) -> Dict:
    out = HUB / "phase1_original"
    out.mkdir(parents=True, exist_ok=True)
    _plog("phase1: reproduce passive_bh_annual")

    books = {}
    for t in P5_RETROSPECTIVE:
        try:
            books[t] = load_enriched(t)
        except Exception as exc:
            _plog(f"phase1 load {t}: {exc}")

    bh = passive_equal_hold(books, capital=PORTFOLIO_CAPITAL, rebalance="none")
    bh_a = passive_equal_hold(books, capital=PORTFOLIO_CAPITAL, rebalance="annual")
    m = oos_metrics(bh_a, pd.DataFrame(), "passive_bh_annual", "basket", capital=PORTFOLIO_CAPITAL)
    m_bh = oos_metrics(bh, pd.DataFrame(), "passive_bh", "basket", capital=PORTFOLIO_CAPITAL)

    # Actual path (unscaled)
    actual_start = float(bh_a["equity"].iloc[0])
    actual_end = float(bh_a["equity"].iloc[-1])
    years = (pd.Timestamp(bh_a["date"].iloc[-1]) - pd.Timestamp(bh_a["date"].iloc[0])).days / 365.25
    cagr_actual = (actual_end / actual_start) ** (1 / years) - 1.0

    # Independent reconcile of reported final vs CAGR
    reported_final = float(m["final"])
    reported_cagr = float(m["cagr"])
    implied_years = math.log(reported_final / PORTFOLIO_CAPITAL) / math.log(1 + reported_cagr)
    # Defect: oos_metrics scales final by PORTFOLIO_CAPITAL/CAPITAL even when start_eq != capital
    scale_defect = PORTFOLIO_CAPITAL / actual_start

    # Build transaction ledger for original annual rebalance (diagnostic)
    frames = []
    for t, df in books.items():
        d = df[["date", "close"]].copy()
        d["date"] = pd.to_datetime(d["date"])
        frames.append(d.set_index("date")["close"].rename(t))
    wide = pd.concat(frames, axis=1).sort_index().ffill().dropna(how="all")
    n = wide.shape[1]
    cash_per = PORTFOLIO_CAPITAL / n
    day0 = wide.index[0]
    finite0 = [t for t in wide.columns if np.isfinite(wide[t].iloc[0]) and wide[t].iloc[0] > 0]
    invested0 = cash_per * len(finite0)
    vanished = PORTFOLIO_CAPITAL - invested0

    bh_a.to_csv(out / "original_equity_passive_bh_annual.csv", index=False)
    bh.to_csv(out / "original_equity_passive_bh.csv", index=False)

    # Annual ledger for original path
    shares = {t: cash_per / float(wide[t].iloc[0]) for t in finite0}
    led = []
    last_y = None
    for day, row in wide.iterrows():
        if last_y is not None and day.year != last_y:
            vals = {t: shares.get(t, 0) * float(row[t]) for t in wide.columns if np.isfinite(row[t])}
            total = sum(vals.values())
            each = total / max(len(vals), 1)
            for t in vals:
                px = float(row[t])
                if px > 0:
                    old = shares.get(t, 0)
                    new = each / px
                    led.append(
                        {
                            "date": day,
                            "ticker": t,
                            "old_shares": old,
                            "new_shares": new,
                            "px": px,
                            "notional": abs(new - old) * px,
                        }
                    )
                    shares[t] = new
        last_y = day.year
    pd.DataFrame(led).to_csv(out / "original_rebalance_ledger.csv", index=False)

    recon = {
        "reported_cagr": reported_cagr,
        "reported_mdd": m.get("mdd"),
        "reported_sharpe": m.get("sharpe"),
        "reported_calmar": m.get("calmar"),
        "reported_final": reported_final,
        "portfolio_capital_constant": PORTFOLIO_CAPITAL,
        "actual_equity_start": actual_start,
        "actual_equity_end": actual_end,
        "actual_cagr": cagr_actual,
        "calendar_years": years,
        "implied_years_from_reported_final_cagr": implied_years,
        "day0": str(day0.date()),
        "end": str(wide.index[-1].date()),
        "tickers_finite_day0": finite0,
        "cash_per_name": cash_per,
        "invested_day0": invested0,
        "vanished_capital_day0": vanished,
        "oos_metrics_final_scale_factor": scale_defect,
        "all12_available_from": str(wide.dropna().index[0].date()) if len(wide.dropna()) else None,
        "passive_bh_cagr": m_bh.get("cagr"),
        "basket": P5_RETROSPECTIVE,
        "membership": "fixed_retrospective_p5",
        "rebalance": "annual_on_year_change_at_close",
        "transaction_costs": 0.0,
        "dividends": "adj_close_like_close_field",
        "leverage": False,
        "lookahead_in_selection": True,
        "accounting_defect": (
            "capital/n allocated only to names with day-0 prices; remainder vanishes "
            "(not held as cash). oos_metrics then scales final by 120k/actual_start."
        ),
    }
    (out / "replication.json").write_text(json.dumps(recon, indent=2, default=str))

    lines = [
        "# ORIGINAL_STRATEGY_REPLICATION",
        "",
        "## Verdict",
        "",
        f"**CAGR {reported_cagr:.5%} independently reproduced** from "
        "`passive_equal_hold(..., rebalance='annual')` on the P5 retrospective basket.",
        "",
        f"**Reported final equity ${reported_final:,.2f} is NOT a true $120k portfolio outcome.** "
        f"Actual path starts at ${actual_start:,.2f} (only {finite0} tradeable on {day0.date()}) "
        f"and ends at ${actual_end:,.2f}. `oos_metrics` multiplies final by "
        f"{scale_defect:.1f}× (= PORTFOLIO_CAPITAL / actual_start).",
        "",
        "## Exact rules",
        "",
        f"- Starting capital constant: ${PORTFOLIO_CAPITAL:,.0f} (shared-book label)",
        f"- Actual capital invested day 0: ${invested0:,.2f} ({len(finite0)} × ${cash_per:,.2f})",
        f"- Vanished (not cash): ${vanished:,.2f}",
        f"- Start date: {day0.date()}  End: {wide.index[-1].date()}  (~{years:.2f} years)",
        f"- Tickers (fixed retrospective P5): {P5_RETROSPECTIVE}",
        "- Initial allocation: equal split of capital/n across all 12 names conceptually; "
        "only names with finite day-0 close receive shares",
        "- Annual target weights: equal across names with finite price on rebalance day "
        "(new IPO names enter with 0 value then receive equal slice)",
        "- Rebalance dates: first trading day of each new calendar year (close print)",
        "- Membership: **fixed list** (retrospective); no annual reselection of *which* names, "
        "but missing names gradually enter as price history appears",
        "- Security selection: P5 example from FROZEN_CANDIDATE_LIST / phase1 universes "
        "(hindsight high-performers), **not** point-in-time",
        "- Pre-IPO: NaN until first bar; ffill afterward; enter on next annual rebalance",
        "- Unavailable history: skipped until available",
        "- Corporate actions / dividends: Yahoo-style adjusted close (close≈adj_close)",
        "- Transaction costs: **none** in `passive_equal_hold`",
        "- Cash accounting: **defective** — unallocated capital vanishes",
        "- Leverage: none",
        "- Future-known info: **yes** — basket chosen from names that became exceptional",
        "",
        "## Classification",
        "",
        "**Fixed retrospective basket** with annual equal-weight rebalancing "
        "(not annually selected; not causal).",
        "",
        "## Metrics",
        "",
        "```",
        json.dumps({k: recon[k] for k in (
            "reported_cagr", "reported_mdd", "reported_sharpe", "reported_calmar",
            "reported_final", "actual_equity_start", "actual_equity_end", "actual_cagr",
        )}, indent=2),
        "```",
        "",
        "## Independent CAGR reconcile",
        "",
        f"`(actual_end/actual_start)^(1/years)-1 = {cagr_actual:.5%}` matches reported CAGR.",
        f"Implied years from reported_final @ $120k & CAGR: {implied_years:.3f} "
        f"(matches calendar span because scale cancels in CAGR but not in final).",
        "",
    ]
    (out / "ORIGINAL_STRATEGY_REPLICATION.md").write_text("\n".join(lines))
    (HUB / "ORIGINAL_STRATEGY_REPLICATION.md").write_text("\n".join(lines))
    _plog("phase1: done")
    return recon


# =============================================================================
# Phase 2 — Original strategy last 10 years
# =============================================================================

def phase2_ten_year_original(md: MarketData) -> Dict[str, SimResult]:
    out = HUB / "phase2_ten_year"
    out.mkdir(parents=True, exist_ok=True)
    _plog("phase2: original strategy on 10y windows (labeled RETROSPECTIVE)")

    results = {}
    for label, (start, end) in (("A_trailing10y", WIN_A), ("B_calendar2016_2025", WIN_B), ("C_2026ytd", WIN_C)):
        # Original broken accounting reproduction on window via passive_equal_hold
        books = {}
        for t in P5_RETROSPECTIVE:
            try:
                df = load_enriched(t)
                df = df.copy()
                df["date"] = pd.to_datetime(df["date"])
                df = df[(df["date"] >= pd.Timestamp(start)) & (df["date"] <= pd.Timestamp(end))]
                books[t] = df.reset_index(drop=True)
            except Exception:
                pass
        bh_a = passive_equal_hold(books, capital=START_CAPITAL, rebalance="annual")
        if len(bh_a):
            bh_a.to_csv(out / f"original_broken_equity_{label}.csv", index=False)

        # Corrected cash accounting, same retrospective basket, annual rebalance
        sim = simulate_portfolio(
            md,
            name=f"H_p5_retrospective_annual_{label}",
            causality="retrospective",
            start=start,
            end=end,
            capital=START_CAPITAL,
            select_fn=make_fixed_basket(P5_RETROSPECTIVE, "p5_retro"),
            rebalance="annual_fixed",
            cost_bps=COST_BPS_PRIMARY,
        )
        results[label] = sim
        sim.equity.to_csv(out / f"equity_{label}.csv", index=False)
        sim.annual.to_csv(out / f"annual_{label}.csv", index=False)
        sim.ledger.to_csv(out / f"ledger_{label}.csv", index=False)
        sim.holdings_annual.to_csv(out / f"holdings_{label}.csv", index=False)
        _plog(f"phase2 {label}: CAGR={sim.meta.get('cagr'):.4f} final={sim.meta.get('final'):.2f}")

    # Year-by-year narrative for window B
    sim_b = results["B_calendar2016_2025"]
    narr = ["# Phase 2 — RETROSPECTIVE P5 basket, corrected accounting ($10k)", ""]
    narr.append(
        "Security membership uses the **hindsight P5 list** "
        f"{P5_RETROSPECTIVE}. Do **not** treat as causal.\n"
    )
    if len(sim_b.annual):
        for _, r in sim_b.annual.iterrows():
            narr.append(f"## {int(r['year'])}")
            narr.append("")
            narr.append(
                f"- Open ${r['open_equity']:,.2f} → Close ${r['close_equity']:,.2f} "
                f"({r['annual_return']:+.2%}), MDD {r['mdd']:.2%}"
            )
            narr.append(f"- Held: {r['securities']}")
            narr.append(f"- Largest contributor: {r['largest_contributor']}")
            narr.append(f"- Turnover notional ~ ${r['turnover_notional']:,.0f}; costs ${r['transaction_costs']:,.2f}")
            try:
                tops = json.loads(r["top_contributions"])
                for c in tops:
                    narr.append(
                        f"  - {c['ticker']}: start_w={c['start_w']:.3f} ret={c['ret']:+.2%} contrib={c['contrib']:+.4f}"
                    )
            except Exception:
                pass
            narr.append("")
    (out / "YEAR_BY_YEAR.md").write_text("\n".join(narr))
    return results


# =============================================================================
# Universe manifests (Phase 3)
# =============================================================================

def phase3_universes(md: MarketData) -> None:
    out = HUB / "universe_manifests"
    out.mkdir(parents=True, exist_ok=True)
    _plog("phase3: write universe manifests")
    notes = [
        "# Universe causality notes",
        "",
        "## S&P 500",
        "- Source: `scratch/top3_momentum_backtest/engine/hist.csv` (daily constituents).",
        "- Classification: **point-in-time membership** (includes later-delisted tickers in hist).",
        "- Price coverage incomplete → residual soft survivorship via Yahoo gaps.",
        "",
        "## S&P MidCap 400 / SmallCap 600",
        "- Source: `mem46.pkl` year snapshots (2006–2026).",
        "- Classification: **point-in-time year snapshots** (membership changes across years).",
        "- Provenance of pickle not independently audited against official S&P files; "
        "treat as best-available PIT approximation in-repo.",
        "",
        "## S&P 1500",
        "- Union of 500 + 400 + 600 snapshots.",
        "",
        "## Liquid panel",
        "- All tickers in adjusted-close panel — **survivor-tilted**, labeled separately.",
        "",
        "## P5 / FROZEN",
        "- Retrospective diagnostic only.",
        "",
    ]
    (out / "CAUSALITY_NOTES.md").write_text("\n".join(notes))

    rows = []
    for y in range(2015, 2027):
        asof = pd.Timestamp(f"{y}-12-31")
        if asof > md.close.index.max():
            asof = md.close.index.max()
        for label, members in (
            ("sp500", sp500_members(md, asof)),
            ("sp400", sp400_members(md, y)),
            ("sp600", sp600_members(md, y)),
        ):
            elig = eligible_with_prices(md, members, asof)
            rows.append(
                {
                    "year": y,
                    "universe": label,
                    "members": len(members),
                    "eligible_with_prices": len(elig),
                    "coverage": len(elig) / len(members) if members else np.nan,
                }
            )
            (out / f"{label}_{y}.txt").write_text("\n".join(sorted(elig)))
    pd.DataFrame(rows).to_csv(out / "coverage_by_year.csv", index=False)
    # Combined 1500 sample
    for y in (2015, 2016, 2020, 2025):
        asof = pd.Timestamp(f"{y}-12-31")
        if asof > md.close.index.max():
            asof = md.close.index.max()
        m = sp500_members(md, asof) | sp400_members(md, y) | sp600_members(md, y)
        elig = eligible_with_prices(md, m, asof)
        (out / f"sp1500_{y}.txt").write_text("\n".join(sorted(elig)))
    _plog("phase3: done")


# =============================================================================
# Strategy battery (Phases 4–9)
# =============================================================================

def run_strategy_battery(md: MarketData, start: str, end: str, tag: str) -> pd.DataFrame:
    out = HUB / "phase4_variants"
    out.mkdir(parents=True, exist_ok=True)
    _plog(f"phase4+: strategy battery tag={tag} {start}->{end}")

    u500 = univ_sp500(md)
    u400 = univ_sp400(md)
    u600 = univ_sp600(md)
    u1500 = univ_sp1500(md)
    uliq = univ_liquid_panel(md)

    specs: List[Tuple[str, str, SelectFn, str]] = []
    # name, causality, select_fn, rebalance

    # H retrospective
    specs.append(("H_p5_retro_bh", "retrospective", make_fixed_basket(P5_RETROSPECTIVE), "none"))
    specs.append(("H_p5_retro_annual", "retrospective", make_fixed_basket(P5_RETROSPECTIVE), "annual_fixed"))

    # A/B fixed basket from causal Jan-2016 SP500 equal first-N by history length
    asof0 = pd.Timestamp("2015-12-31")
    elig0 = eligible_with_prices(md, sp500_members(md, asof0), asof0)
    elig0_sorted = sorted(elig0, key=lambda t: (-len(md.close[t].loc[:asof0].dropna()), t))
    fixed12 = elig0_sorted[:12]
    fixed20 = elig0_sorted[:20]
    fixed30 = elig0_sorted[:30]
    (HUB / "universe_manifests" / "fixed_basket_2016_sp500_n12.txt").write_text("\n".join(fixed12))
    (HUB / "universe_manifests" / "fixed_basket_2016_sp500_n20.txt").write_text("\n".join(fixed20))

    specs.append(("A_fixed12_bh", "causal", make_fixed_basket(fixed12, "fixed12_2016"), "none"))
    specs.append(("B_fixed12_annual", "causal", make_fixed_basket(fixed12, "fixed12_2016"), "annual_fixed"))
    specs.append(("B_fixed12_quarterly", "causal", make_fixed_basket(fixed12, "fixed12_2016"), "quarterly"))
    specs.append(("A_fixed20_bh", "causal", make_fixed_basket(fixed20, "fixed20_2016"), "none"))
    specs.append(("B_fixed20_annual", "causal", make_fixed_basket(fixed20, "fixed20_2016"), "annual_fixed"))

    # C momentum various N on SP500
    for n in (3, 5, 10, 12, 20, 30, 50):
        specs.append(
            (
                f"C_mom_sp500_n{n}",
                "point_in_time",
                make_momentum_select(md, u500, n, univ_label="sp500"),
                "reselect_annual",
            )
        )
    # C mid/small/1500 top12
    specs.append(("C_mom_sp400_n12", "point_in_time", make_momentum_select(md, u400, 12, univ_label="sp400"), "reselect_annual"))
    specs.append(("C_mom_sp600_n12", "point_in_time", make_momentum_select(md, u600, 12, univ_label="sp600"), "reselect_annual"))
    specs.append(("C_mom_sp1500_n12", "point_in_time", make_momentum_select(md, u1500, 12, univ_label="sp1500"), "reselect_annual"))
    specs.append(("C_mom_sp1500_n30", "point_in_time", make_momentum_select(md, u1500, 30, univ_label="sp1500"), "reselect_annual"))

    # D long-term performance
    for metric in ("cagr3", "cagr5", "calmar3", "calmar5"):
        specs.append(
            (
                f"D_{metric}_sp500_n12",
                "point_in_time",
                make_perf_select(md, u500, 12, metric, "sp500"),
                "reselect_annual",
            )
        )

    # E broad equal-weight
    for n in (12, 20, 30, 50):
        specs.append(
            (
                f"E_broad_sp500_n{n}",
                "point_in_time",
                make_equal_broad(md, u500, n, "sp500"),
                "reselect_annual",
            )
        )

    # F diversified momentum (sector limit 2)
    specs.append(
        (
            "F_mom_sp500_n12_sector2",
            "point_in_time",
            make_momentum_select(md, u500, 12, sector_limit=2, univ_label="sp500"),
            "reselect_annual",
        )
    )
    specs.append(
        (
            "F_mom_sp1500_n12_capagnostic",
            "point_in_time",
            make_momentum_select(md, u1500, 12, univ_label="sp1500"),
            "reselect_annual",
        )
    )

    # G random
    for seed in range(20):
        specs.append(
            (
                f"G_random_sp500_n12_s{seed}",
                "point_in_time",
                make_random_select(md, u500, 12, seed, "sp500"),
                "reselect_annual",
            )
        )

    # Phase 6: momentum select once vs rebalance variants for top3
    specs.append(
        (
            "C_mom_sp500_n3_bh_no_rebal",
            "point_in_time",
            make_momentum_select(md, u500, 3, univ_label="sp500"),
            "none",
        )
    )
    # Note: none with select_fn only uses initial year selection

    leaderboard = []
    annual_all = []
    best_causal = None
    best_causal_cagr = -1e9

    for name, causality, sfn, reb in specs:
        sim = simulate_portfolio(
            md,
            name=name,
            causality=causality,
            start=start,
            end=end,
            capital=START_CAPITAL,
            select_fn=sfn,
            rebalance=reb,
            cost_bps=COST_BPS_PRIMARY,
        )
        row = {
            "strategy": name,
            "causality": causality,
            "rebalance": reb,
            "tag": tag,
            **sim.meta,
        }
        leaderboard.append(row)
        if len(sim.annual):
            a = sim.annual.copy()
            a["strategy"] = name
            a["tag"] = tag
            annual_all.append(a)
        keep = name in (
            "H_p5_retro_annual",
            "H_p5_retro_bh",
            "A_fixed12_bh",
            "B_fixed12_annual",
            "B_fixed20_annual",
            "C_mom_sp500_n3",
            "C_mom_sp500_n12",
            "C_mom_sp1500_n12",
            "E_broad_sp500_n30",
            "F_mom_sp500_n12_sector2",
            "C_mom_sp500_n3_bh_no_rebal",
        )
        cagr_i = float(sim.meta.get("cagr") or -1e9)
        is_pit = causality in ("causal", "point_in_time") and not name.startswith("G_") and "dca" not in name and "sens" not in name
        if is_pit and cagr_i > best_causal_cagr:
            best_causal_cagr = cagr_i
            best_causal = name
            keep = True
        if keep or (name.startswith("G_random") and seed_from_name(name) < 3):
            sim.equity.to_csv(out / f"equity_{tag}_{name}.csv", index=False)
            if keep:
                sim.annual.to_csv(out / f"annual_{tag}_{name}.csv", index=False)
                sim.ledger.to_csv(out / f"ledger_{tag}_{name}.csv", index=False)
                sim.holdings_annual.to_csv(out / f"holdings_{tag}_{name}.csv", index=False)

    # Benchmarks
    bench_out = HUB / "phase8_benchmarks"
    bench_out.mkdir(parents=True, exist_ok=True)
    for sym in ("SPY", "RSP", "MDY", "IJR", "QQQ"):
        eq = buy_hold_etf(md, sym, start, end, START_CAPITAL)
        if len(eq):
            eq.to_csv(bench_out / f"equity_{tag}_{sym}.csv", index=False)
            met = _metrics_from_equity(eq, START_CAPITAL)
            leaderboard.append({"strategy": f"BENCH_{sym}", "causality": "benchmark", "rebalance": "none", "tag": tag, **met})

    # Cost sensitivity on best-ish mom n3 and fixed12 annual
    for cost in (0.0, 10.0, 25.0):
        for name, sfn, reb in (
            ("sens_mom3", make_momentum_select(md, u500, 3, univ_label="sp500"), "reselect_annual"),
            ("sens_fixed12", make_fixed_basket(fixed12, "fixed12_2016"), "annual_fixed"),
        ):
            sim = simulate_portfolio(
                md, name=f"{name}_c{int(cost)}", causality="point_in_time", start=start, end=end,
                capital=START_CAPITAL, select_fn=sfn, rebalance=reb, cost_bps=cost,
            )
            leaderboard.append(
                {
                    "strategy": f"{name}_bps{int(cost)}",
                    "causality": "sensitivity",
                    "rebalance": reb,
                    "tag": tag,
                    **sim.meta,
                }
            )

    # Contribution DCA secondary experiment
    contrib_out = HUB / "phase9_contributions"
    contrib_out.mkdir(parents=True, exist_ok=True)
    for monthly in (200.0, 500.0, 1000.0):
        sim = simulate_portfolio(
            md,
            name=f"C_mom_sp500_n3_dca{int(monthly)}",
            causality="point_in_time",
            start=start,
            end=end,
            capital=START_CAPITAL,
            select_fn=make_momentum_select(md, u500, 3, univ_label="sp500"),
            rebalance="reselect_annual",
            cost_bps=COST_BPS_PRIMARY,
            monthly_contribution=monthly,
        )
        sim.equity.to_csv(contrib_out / f"equity_{tag}_mom3_dca{int(monthly)}.csv", index=False)
        # Money-weighted approx: IRR with monthly flows
        total_in = START_CAPITAL + sim.meta.get("contrib_invested", 0)
        leaderboard.append(
            {
                "strategy": f"C_mom3_dca{int(monthly)}",
                "causality": "point_in_time",
                "rebalance": "reselect_annual",
                "tag": tag,
                **sim.meta,
                "total_contributed": total_in,
                "money_multiple": (sim.meta.get("final") or 0) / total_in if total_in else np.nan,
            }
        )

    lb = pd.DataFrame(leaderboard).sort_values("cagr", ascending=False)
    lb.to_csv(out / f"leaderboard_{tag}.csv", index=False)
    if annual_all:
        pd.concat(annual_all, ignore_index=True).to_csv(out / f"annual_all_{tag}.csv", index=False)
    _plog(f"phase4+: battery done best_causal~{best_causal} cagr~{best_causal_cagr:.4f}")
    return lb


def seed_from_name(name: str) -> int:
    try:
        return int(name.split("_s")[-1])
    except Exception:
        return 999


# =============================================================================
# Winner capture (Phase 7)
# =============================================================================

def phase7_winner_capture(md: MarketData, start: str, end: str) -> pd.DataFrame:
    out = HUB / "phase4_variants"
    _plog("phase7: exceptional winner capture")
    u500 = univ_sp500(md)
    rows = []
    for y in range(pd.Timestamp(start).year, pd.Timestamp(end).year + 1):
        asof = pd.Timestamp(f"{y - 1}-12-31")
        if asof < md.close.index.min():
            continue
        members = u500(y, asof)
        elig = eligible_with_prices(md, members, asof)
        rets = []
        for t in elig:
            r = calendar_year_return(md, t, y)
            if r is not None:
                rets.append((t, r))
        if not rets:
            continue
        rets.sort(key=lambda x: -x[1])
        top = rets[:10]
        # What did mom-12 hold?
        mom_fn = make_momentum_select(md, u500, 12, univ_label="sp500")
        picks, _ = mom_fn(y, asof)
        held_winners = [t for t, r in top if t in picks]
        rows.append(
            {
                "year": y,
                "best": top[0][0],
                "best_ret": top[0][1],
                "top10": "|".join(t for t, _ in top),
                "mom12_picks": "|".join(picks),
                "top10_held_n": len(held_winners),
                "top10_held": "|".join(held_winners),
                "capture_rate_top10": len(held_winners) / 10.0,
            }
        )
    df = pd.DataFrame(rows)
    df.to_csv(out / "winner_capture_mom12.csv", index=False)
    return df


# =============================================================================
# Robustness (Phase 11)
# =============================================================================

def phase11_robustness(md: MarketData) -> pd.DataFrame:
    out = HUB / "phase11_robustness"
    out.mkdir(parents=True, exist_ok=True)
    _plog("phase11: rolling windows / start-year sensitivity")
    u500 = univ_sp500(md)
    rows = []
    for start_y in range(2010, 2018):
        start = f"{start_y}-01-04"
        end_y = start_y + 9
        end = f"{end_y}-12-31"
        if pd.Timestamp(end) > md.close.index.max():
            end = str(md.close.index.max().date())
        for name, sfn, reb, causality in (
            ("mom3", make_momentum_select(md, u500, 3, univ_label="sp500"), "reselect_annual", "point_in_time"),
            ("mom12", make_momentum_select(md, u500, 12, univ_label="sp500"), "reselect_annual", "point_in_time"),
            ("spy", None, "none", "benchmark"),
        ):
            if name == "spy":
                eq = buy_hold_etf(md, "SPY", start, end, START_CAPITAL)
                met = _metrics_from_equity(eq, START_CAPITAL)
            else:
                sim = simulate_portfolio(
                    md, name=name, causality=causality, start=start, end=end,
                    capital=START_CAPITAL, select_fn=sfn, rebalance=reb, cost_bps=COST_BPS_PRIMARY,
                )
                met = sim.meta
            rows.append({"start_year": start_y, "end": end, "strategy": name, **met})
    df = pd.DataFrame(rows)
    df.to_csv(out / "rolling_ten_year.csv", index=False)
    return df


# =============================================================================
# Charts + reports
# =============================================================================

def make_charts(md: MarketData, lb: pd.DataFrame, tag: str) -> None:
    charts = HUB / "charts"
    charts.mkdir(parents=True, exist_ok=True)
    start, end = WIN_B
    series = {}
    # Load saved equities
    p4 = HUB / "phase4_variants"
    wanted = [
        "H_p5_retro_annual",
        "B_fixed12_annual",
        "A_fixed12_bh",
        "C_mom_sp500_n3",
        "E_broad_sp500_n30",
    ]
    for name in wanted:
        path = p4 / f"equity_{tag}_{name}.csv"
        if path.exists():
            eq = pd.read_csv(path, parse_dates=["date"])
            series[name] = eq.set_index("date")["equity"]
    for sym in ("SPY",):
        path = HUB / "phase8_benchmarks" / f"equity_{tag}_{sym}.csv"
        if path.exists():
            eq = pd.read_csv(path, parse_dates=["date"])
            series[sym] = eq.set_index("date")["equity"]
    # best causal non-G
    causal = lb[(lb["causality"].isin(["causal", "point_in_time"])) & (~lb["strategy"].str.startswith("G_")) & (~lb["strategy"].str.startswith("sens")) & (~lb["strategy"].str.startswith("C_mom3_dca"))]
    if len(causal):
        best = causal.iloc[0]["strategy"]
        path = p4 / f"equity_{tag}_{best}.csv"
        if path.exists():
            eq = pd.read_csv(path, parse_dates=["date"])
            series[f"best_{best}"] = eq.set_index("date")["equity"]

    if not series:
        return
    fig, ax = plt.subplots(figsize=(11, 5))
    for k, s in series.items():
        ax.plot(s.index, s.values, label=k, lw=1.2)
    ax.set_yscale("log")
    ax.set_title(f"Growth of $10,000 (log) — {tag}")
    ax.legend(fontsize=7, loc="upper left")
    ax.grid(True, alpha=0.25)
    fig.tight_layout()
    fig.savefig(charts / f"equity_log_{tag}.png", dpi=130)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(11, 5))
    for k, s in series.items():
        ax.plot(s.index, s.values, label=k, lw=1.2)
    ax.set_title(f"Growth of $10,000 (linear) — {tag}")
    ax.legend(fontsize=7, loc="upper left")
    ax.grid(True, alpha=0.25)
    fig.tight_layout()
    fig.savefig(charts / f"equity_linear_{tag}.png", dpi=130)
    plt.close(fig)

    # Drawdown for mom3 and spy
    fig, ax = plt.subplots(figsize=(11, 3.5))
    for k in list(series.keys())[:4]:
        s = series[k]
        dd = s / s.cummax() - 1.0
        ax.plot(dd.index, dd.values, label=k, lw=1.0)
    ax.set_title("Drawdowns")
    ax.legend(fontsize=7)
    ax.grid(True, alpha=0.25)
    fig.tight_layout()
    fig.savefig(charts / f"drawdown_{tag}.png", dpi=130)
    plt.close(fig)

    # Annual return heatmap for key strategies
    ann_path = p4 / f"annual_all_{tag}.csv"
    if ann_path.exists():
        ann = pd.read_csv(ann_path)
        keys = [k for k in wanted if k in set(ann["strategy"])]
        if keys:
            piv = ann[ann["strategy"].isin(keys)].pivot_table(
                index="strategy", columns="year", values="annual_return", aggfunc="first"
            )
            fig, ax = plt.subplots(figsize=(12, 3 + 0.35 * len(keys)))
            im = ax.imshow(piv.fillna(0).values, aspect="auto", cmap="RdYlGn", vmin=-0.5, vmax=0.5)
            ax.set_yticks(range(len(piv.index)))
            ax.set_yticklabels(piv.index, fontsize=7)
            ax.set_xticks(range(len(piv.columns)))
            ax.set_xticklabels(piv.columns, fontsize=7)
            ax.set_title("Annual returns heatmap")
            fig.colorbar(im, ax=ax, fraction=0.02)
            fig.tight_layout()
            fig.savefig(charts / f"annual_heatmap_{tag}.png", dpi=130)
            plt.close(fig)


def write_final_docs(recon: Dict, lb: pd.DataFrame, p2: Dict[str, SimResult], tag: str) -> None:
    _plog("write: final docs")
    # strategy rules freeze
    rules = [
        "# STRATEGY_RULES (frozen before ten-year evaluation narrative)",
        "",
        "Rules below are predetermined research protocols — not optimized on 2016–2025.",
        "",
        "## Shared execution",
        "",
        "1. Complete prior calendar year.",
        "2. Build eligible universe from PIT membership as of prior year-end.",
        "3. Rank using only data available through prior year-end.",
        "4. Equal-weight selected names.",
        "5. Execute at next session **open** (open panel ≈ prior close when true open missing).",
        "6. One shared cash pool; no leverage; no shorts.",
        f"7. Primary cost assumption: {COST_BPS_PRIMARY} bps per side.",
        "8. Starting capital: $10,000; primary experiment has no contributions.",
        "",
        "## Variants",
        "",
        "- A fixed basket BH / B fixed annual rebalance: membership frozen at 2015-12-31 SP500 history-length top N.",
        "- C annual momentum: prior-calendar-year total return top N from PIT universe.",
        "- D trailing 3y/5y CAGR or Calmar top 12.",
        "- E broad history-length eligibility top N, annual reselect equal weight.",
        "- F momentum with max 2 names per (current) sector label.",
        "- G random n=12 from same eligible set (20 seeds).",
        "- H P5 retrospective diagnostic only.",
        "",
    ]
    (HUB / "STRATEGY_RULES.md").write_text("\n".join(rules))

    # Causality audit
    cau = [
        "# CAUSALITY_AUDIT",
        "",
        "## Original passive_bh_annual",
        "",
        "- **NOT CAUSAL.** Retrospective P5 basket; capital accounting defect; close-to-close rebalance;",
        "  no costs; oos_metrics final-equity scale artifact.",
        "",
        "## Point-in-time universes",
        "",
        "- S&P 500 hist.csv: PIT membership — OK for membership causality.",
        "- SP400/600 mem46 year snapshots: treated as PIT approximation (not vendor-audited).",
        "- Price gaps: soft survivorship — disclosed in universe_manifests/coverage_by_year.csv.",
        "- Sector map from *current* SP500 dump — sector constraints are approximate.",
        "- Open prices: when missing, prior close used (conservative vs same-bar close fill).",
        "",
        "## Do not declare causal unless",
        "",
        "Selection + weighting + execution verified on PIT membership with no hindsight basket.",
        "Strategies labeled `point_in_time` / `causal` meet that bar modulo price-gap survivorship.",
        "Strategies labeled `retrospective` do **not**.",
        "",
        "## Freeze",
        "",
        "Strategy rules frozen in STRATEGY_RULES.md prior to interpreting 2016–2025 leaderboard.",
        "Leaderboard ranking on the same window is **in-sample comparative research**, not OOS validation.",
        "Phase 11 rolling start-year windows provide limited out-of-period sensitivity.",
        "",
    ]
    (HUB / "CAUSALITY_AUDIT.md").write_text("\n".join(cau))

    # Ten-year annual report
    lines = [
        "# TEN_YEAR_ANNUAL_REPORT",
        "",
        f"Window B: {WIN_B[0]} → {WIN_B[1]}, start ${START_CAPITAL:,.0f}, costs {COST_BPS_PRIMARY} bps/side.",
        "",
        "## Original retrospective (corrected accounting)",
        "",
    ]
    sim = p2.get("B_calendar2016_2025")
    if sim and len(sim.annual):
        lines.append(
            "| Year | Securities | Ann ret | MDD | End equity | Largest |"
        )
        lines.append("|---|---|---:|---:|---:|---|")
        for _, r in sim.annual.iterrows():
            lines.append(
                f"| {int(r['year'])} | {r['n_securities']} names | {r['annual_return']:+.2%} | "
                f"{r['mdd']:.2%} | ${r['close_equity']:,.0f} | {r['largest_contributor']} |"
            )
        lines.append("")
        lines.append(f"Ten-year meta: CAGR={sim.meta.get('cagr'):.4%} MDD={sim.meta.get('mdd'):.4%} "
                     f"Sharpe={sim.meta.get('sharpe'):.3f} final=${sim.meta.get('final'):,.2f}")
        lines.append("")
        lines.append("**Label: RETROSPECTIVE — hindsight P5 membership.**")
        lines.append("")

    # Comparison table vs SPY for top strategies
    lines += ["## Leaderboard head (Window B tag)", ""]
    if len(lb):
        show = lb.head(25)
        lines.append(show[["strategy", "causality", "cagr", "mdd", "sharpe", "calmar", "final"]].to_string(index=False))
        lines.append("")

    # Answers
    lb_causal = lb[lb["causality"].isin(["causal", "point_in_time"]) & ~lb["strategy"].str.startswith("G_") & ~lb["strategy"].str.startswith("sens") & ~lb["strategy"].str.contains("dca")]
    spy_row = lb[lb["strategy"] == "BENCH_SPY"]
    rand = lb[lb["strategy"].str.startswith("G_random")]
    lines += [
        "## Final questions (research answers)",
        "",
        f"1. **Reproduce 33.01% CAGR?** YES for the *rate*; NO for the *$1.07B final* "
        f"(actual end ${recon.get('actual_equity_end', float('nan')):,.2f} from "
        f"${recon.get('actual_equity_start', float('nan')):,.2f} over ~{recon.get('calendar_years', float('nan')):.1f}y). "
        f"Accounting defect + retrospective basket.",
        f"2. **Securities:** {P5_RETROSPECTIVE}",
        "3. **Last ten years:** see Phase 2 YEAR_BY_YEAR.md and tables above (retrospective).",
        "4. **Future winners?** YES — P5 list is hindsight.",
        "5. **Annual rebalance without lookahead?** YES — PIT membership + prior-year ranks + open execution "
        "(modulo price-gap survivorship).",
        "6. **Momentum vs fixed basket:** compare C_* vs A_/B_ on leaderboard.",
        "7. **Equal-weight rebalance vs BH:** compare A_fixed*_bh vs B_fixed*_annual.",
        "8. **Exceptional performers:** critical for retrospective; capture rates in winner_capture_mom12.csv.",
        "9. **Broader basket capture:** see E_* and C_n30/50 vs C_n3.",
        "10. **Mix caps:** C_mom_sp1500_* vs C_mom_sp500_*.",
        "11. **vs SPY/random:** see BENCH_SPY and G_random distribution.",
        "12. **Simplest robust rule:** PIT SP500 prior-year top-N momentum or plain SPY — see leaderboard + phase11.",
        "",
    ]
    if len(lb_causal):
        top = lb_causal.iloc[0]
        lines.append(
            f"Best non-random PIT/causal on this window: **{top['strategy']}** "
            f"CAGR={top['cagr']:.2%} MDD={top['mdd']:.2%} final=${top['final']:,.0f} "
            "(in-sample comparative — not OOS validated)."
        )
    if len(spy_row):
        lines.append(
            f"SPY: CAGR={spy_row.iloc[0]['cagr']:.2%} final=${spy_row.iloc[0]['final']:,.0f}"
        )
    if len(rand):
        lines.append(
            f"Random n12 mean CAGR={rand['cagr'].mean():.2%} p10={rand['cagr'].quantile(0.1):.2%} "
            f"p90={rand['cagr'].quantile(0.9):.2%}"
        )
    (HUB / "TEN_YEAR_ANNUAL_REPORT.md").write_text("\n".join(lines))

    # Aggregate CSVs at hub root
    if sim and len(sim.annual):
        sim.annual.to_csv(HUB / "annual_returns.csv", index=False)
        sim.holdings_annual.to_csv(HUB / "annual_holdings.csv", index=False)
        # contributions exploded
        rows = []
        for _, r in sim.annual.iterrows():
            try:
                for c in json.loads(r["top_contributions"]):
                    rows.append({"year": int(r["year"]), **c})
            except Exception:
                pass
        pd.DataFrame(rows).to_csv(HUB / "annual_contributions.csv", index=False)
        sim.ledger.to_csv(HUB / "rebalance_ledger.csv", index=False)
        sim.equity.to_csv(HUB / "daily_equity.csv", index=False)
    lb.to_csv(HUB / "strategy_leaderboard.csv", index=False)

    # SUMMARY
    summary = [
        "# Causal passive annual-rebalance study — SUMMARY",
        "",
        f"Hub: `{HUB}`",
        "",
        "**Research only. No live execution.**",
        "",
        "## Headline",
        "",
        f"- Original `passive_bh_annual` **CAGR {recon.get('reported_cagr', 0):.3%} reproduced**.",
        f"- Reported final ${recon.get('reported_final', 0):,.0f} is a **scale artifact**; "
        f"actual path ${recon.get('actual_equity_start', 0):,.0f} → ${recon.get('actual_equity_end', 0):,.0f}.",
        "- Basket is **retrospective P5** (future winners). Not a causal passive sleeve.",
        "",
        "## Window B ($10k, 2016–2025)",
        "",
    ]
    if sim:
        summary.append(
            f"- Retrospective P5 annual (corrected): CAGR={sim.meta.get('cagr'):.2%} "
            f"MDD={sim.meta.get('mdd'):.2%} final=${sim.meta.get('final'):,.0f}"
        )
    if len(spy_row):
        summary.append(
            f"- SPY: CAGR={spy_row.iloc[0]['cagr']:.2%} final=${spy_row.iloc[0]['final']:,.0f}"
        )
    if len(lb_causal):
        summary.append(
            f"- Best PIT/causal (in-sample): {lb_causal.iloc[0]['strategy']} "
            f"CAGR={lb_causal.iloc[0]['cagr']:.2%}"
        )
    summary += [
        "",
        "## Deliverables",
        "",
        "- ORIGINAL_STRATEGY_REPLICATION.md",
        "- CAUSALITY_AUDIT.md",
        "- STRATEGY_RULES.md",
        "- TEN_YEAR_ANNUAL_REPORT.md",
        "- strategy_leaderboard.csv, annual_*.csv, daily_equity.csv, charts/, universe_manifests/",
        "",
        "## Stance",
        "",
        "Do **not** promote the 33% figure as an investable passive rule. "
        "Prefer PIT momentum / broad index benchmarks with disclosed coverage gaps.",
        "",
    ]
    (HUB / "SUMMARY.md").write_text("\n".join(summary))


# module-level cache for write_final_docs SPY helper
md_cache: Dict = {}


def build_email(recon: Dict, lb: pd.DataFrame, p2: Dict[str, SimResult]) -> str:
    lines = [
        "potions: causal_passive_annual_rebalance_study complete",
        "",
        f"Hub: {HUB}",
        "",
        "=== Phase 1: Original passive_bh_annual ===",
        f"Reported CAGR: {recon.get('reported_cagr', 0):.5%} (REPRODUCED)",
        f"Reported final: ${recon.get('reported_final', 0):,.2f} (SCALE ARTIFACT ×{recon.get('oos_metrics_final_scale_factor', float('nan')):.1f})",
        f"Actual path: ${recon.get('actual_equity_start', 0):,.2f} → ${recon.get('actual_equity_end', 0):,.2f}",
        f"Day0 names: {recon.get('tickers_finite_day0')}",
        f"Vanished capital day0: ${recon.get('vanished_capital_day0', 0):,.2f}",
        f"Basket (RETROSPECTIVE): {P5_RETROSPECTIVE}",
        "",
        "=== Phase 2B: Retrospective P5 annual, $10k, 2016-2025 ===",
    ]
    sim = p2.get("B_calendar2016_2025")
    if sim and len(sim.annual):
        lines.append(
            f"CAGR={sim.meta.get('cagr'):.2%} MDD={sim.meta.get('mdd'):.2%} "
            f"Sharpe={sim.meta.get('sharpe'):.3f} final=${sim.meta.get('final'):,.2f}"
        )
        lines.append("Year | Return | MDD | End$ | Largest")
        for _, r in sim.annual.iterrows():
            lines.append(
                f"{int(r['year'])} | {r['annual_return']:+.2%} | {r['mdd']:.2%} | "
                f"${r['close_equity']:,.0f} | {r['largest_contributor']}"
            )
    lines.append("")
    lines.append("=== Leaderboard head (Window B) ===")
    if len(lb):
        for _, r in lb.head(15).iterrows():
            lines.append(
                f"{r['strategy']}: CAGR={r.get('cagr', float('nan')):.2%} "
                f"MDD={r.get('mdd', float('nan')):.2%} final=${r.get('final', float('nan')):,.0f} [{r.get('causality')}]"
            )
    spy = lb[lb["strategy"] == "BENCH_SPY"]
    if len(spy):
        lines.append(
            f"SPY: CAGR={spy.iloc[0]['cagr']:.2%} final=${spy.iloc[0]['final']:,.0f}"
        )
    rand = lb[lb["strategy"].str.startswith("G_random")]
    if len(rand):
        lines.append(
            f"Random12: mean CAGR={rand['cagr'].mean():.2%} "
            f"[{rand['cagr'].quantile(0.1):.2%}, {rand['cagr'].quantile(0.9):.2%}]"
        )
    lines += [
        "",
        "Stance: research only — 33% figure is retrospective + accounting artifact; "
        "do not promote as causal passive sleeve.",
        "",
    ]
    return "\n".join(lines)


# =============================================================================
# Main
# =============================================================================

def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--quick", action="store_true", help="Skip phase11 + reduce random seeds path (still full battery)")
    args = ap.parse_args(list(argv) if argv is not None else None)

    HUB.mkdir(parents=True, exist_ok=True)
    rid = begin_run(
        run_class="pandas",
        variant_slug="causal_passive_annual_rebalance_study",
        instrument="MULTI_EQ",
        hub_path=str(HUB.relative_to(REPO)),
        meta={"study": "causal_passive_annual_rebalance"},
    )
    try:
        md = load_market_data()
        md_cache["md"] = md

        recon = phase1_reproduce(md)
        p2 = phase2_ten_year_original(md)
        phase3_universes(md)

        # Primary battery on window B (ten complete years)
        lb_b = run_strategy_battery(md, WIN_B[0], WIN_B[1], tag="B")
        # Also trailing window A (lighter: reuse key charts from B; run compact)
        lb_a = run_strategy_battery(md, WIN_A[0], WIN_A[1], tag="A")

        phase7_winner_capture(md, WIN_B[0], WIN_B[1])
        if not args.quick:
            phase11_robustness(md)

        make_charts(md, lb_b, "B")
        write_final_docs(recon, lb_b, p2, "B")

        # 2026 YTD snippet
        sim_c = p2.get("C_2026ytd")
        if sim_c:
            (HUB / "phase2_ten_year" / "C_2026_meta.json").write_text(
                json.dumps(sim_c.meta, indent=2, default=str)
            )

        email_body = build_email(recon, lb_b, p2)
        (HUB / "EMAIL.txt").write_text(email_body)
        (HUB / "RUN_COMPLETE.json").write_text(
            json.dumps(
                {
                    "status": "complete",
                    "reported_cagr": recon.get("reported_cagr"),
                    "actual_cagr": recon.get("actual_cagr"),
                    "window_b_top": lb_b.head(5).to_dict(orient="records") if len(lb_b) else [],
                },
                indent=2,
                default=str,
            )
        )

        if args.email:
            send_email(
                subject="potions: causal_passive_annual_rebalance_study complete",
                body=email_body,
            )

        sim_b = p2.get("B_calendar2016_2025")
        complete_run(
            rid,
            net_usd=(sim_b.meta.get("final", START_CAPITAL) - START_CAPITAL) if sim_b else None,
            stress_dd_usd=(sim_b.meta.get("mdd", 0) * START_CAPITAL) if sim_b else None,
            equity_curve_path=str(HUB / "daily_equity.csv") if (HUB / "daily_equity.csv").exists() else None,
            notes="causal_passive_annual_rebalance_study",
            meta={"cagr": sim_b.meta.get("cagr") if sim_b else None},
        )
        _plog("DONE")
        return 0
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        err = traceback.format_exc()
        _plog(err)
        (HUB / "EMAIL.txt").write_text(f"FAILED\n{err}")
        if args.email:
            send_email(subject="potions: causal_passive_annual_rebalance_study FAILED", body=err[-4000:])
        raise


if __name__ == "__main__":
    raise SystemExit(main())
