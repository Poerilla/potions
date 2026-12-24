"""Standalone annual-momentum backtester (no YORB / GCC / causal-study imports).

Data inputs only: scratch/top3_momentum_backtest/engine price + membership files,
plus optional ETF daily CSVs from on-disk caches.
"""

from __future__ import annotations

import math
import pickle
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
TOP3_ENGINE = REPO / "scratch" / "top3_momentum_backtest" / "engine"

START_CAPITAL = 10_000.0
COST_BPS_PRIMARY = 10.0
WIN_B = ("2016-01-04", "2025-12-31")
WIN_2010_2015 = ("2010-01-04", "2015-12-31")
WIN_2026 = ("2026-01-02", "2026-11-27")


def _norm_ticker(t: str) -> str:
    return str(t).strip().upper().replace(".", "-")


@dataclass
class MarketData:
    close: pd.DataFrame
    open: pd.DataFrame
    hist500: pd.DataFrame
    mem46: Dict[str, Dict[int, Set[str]]]
    etf: Dict[str, pd.Series]


@dataclass
class SimResult:
    name: str
    causality: str
    equity: pd.DataFrame
    ledger: pd.DataFrame
    annual: pd.DataFrame
    holdings_annual: pd.DataFrame
    meta: Dict = field(default_factory=dict)


SelectFn = Callable[[int, pd.Timestamp], Tuple[List[str], str]]


def load_panel(*, etf_extra: Optional[Sequence[str]] = None) -> MarketData:
    """Load adjusted-close panel + PIT membership. Open ≈ prior close."""
    px_path = TOP3_ENGINE / "prices_adjusted_close.csv.gz"
    close = pd.read_csv(px_path, index_col=0, parse_dates=True).sort_index()
    close.columns = [_norm_ticker(c) for c in close.columns]
    close = close.loc[:, ~close.columns.duplicated()]
    open_px = close.shift(1).fillna(close)

    hist = pd.read_csv(TOP3_ENGINE / "hist.csv")
    hist["date"] = pd.to_datetime(hist["date"])
    hist = hist.sort_values("date").reset_index(drop=True)

    mem46_raw = pickle.load(open(TOP3_ENGINE / "mem46.pkl", "rb"))
    mem46: Dict[str, Dict[int, Set[str]]] = {}
    for u, yd in mem46_raw.items():
        mem46[str(u)] = {int(y): {_norm_ticker(t) for t in v} for y, v in yd.items()}

    etf: Dict[str, pd.Series] = {}
    wanted = list(etf_extra or []) + ["SPY", "QQQ", "MDY", "IJR", "IWM", "RSP", "SPMO"]
    cache_candidates = [
        REPO / "live" / "state" / "causal_passive_annual_rebalance_study" / "cache",
        REPO / "live" / "state" / "yorb_cross_cap_portfolio_study" / "cache",
        REPO / "live" / "state" / "equity_yearly_orb_screen" / "cache",
        REPO / "live" / "state" / "annual_momentum_independent_validation" / "cache",
    ]
    for sym in dict.fromkeys(wanted):
        if sym in close.columns:
            etf[sym] = close[sym].dropna()
            continue
        loaded = None
        for cdir in cache_candidates:
            for pat in (f"{sym}_daily.csv", f"{sym}_*_daily.csv"):
                hits = sorted(cdir.glob(pat)) if "*" in pat else ([cdir / pat] if (cdir / pat).exists() else [])
                if hits:
                    df = pd.read_csv(hits[0])
                    date_col = "date" if "date" in df.columns else df.columns[0]
                    df[date_col] = pd.to_datetime(df[date_col])
                    col = "adj_close" if "adj_close" in df.columns else ("close" if "close" in df.columns else df.columns[-1])
                    s = df.set_index(date_col)[col].astype(float).sort_index()
                    s.name = sym
                    loaded = s
                    break
            if loaded is not None:
                break
        if loaded is None:
            try:
                import yfinance as yf

                raw = yf.download(sym, start="2007-01-01", progress=False, auto_adjust=True)
                if raw is not None and len(raw):
                    col = "Close" if "Close" in raw.columns else raw.columns[0]
                    s = raw[col].astype(float).sort_index()
                    s.name = sym
                    loaded = s
                    out = REPO / "live" / "state" / "annual_momentum_independent_validation" / "cache"
                    out.mkdir(parents=True, exist_ok=True)
                    pd.DataFrame({"date": s.index, "adj_close": s.values}).to_csv(out / f"{sym}_daily.csv", index=False)
            except Exception:
                loaded = None
        if loaded is not None:
            etf[sym] = loaded.dropna()
            if sym not in close.columns:
                close[sym] = loaded.reindex(close.index)
                open_px[sym] = close[sym].shift(1).fillna(close[sym])

    open_px = open_px.reindex(index=close.index, columns=close.columns).fillna(close)
    return MarketData(close=close, open=open_px, hist500=hist, mem46=mem46, etf=etf)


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


def calendar_year_return(md: MarketData, ticker: str, year: int) -> Optional[float]:
    if ticker not in md.close.columns:
        return None
    s = md.close[ticker].dropna()
    y = s[(s.index >= f"{year}-01-01") & (s.index <= f"{year}-12-31")]
    if len(y) < 2:
        return None
    a, b = float(y.iloc[0]), float(y.iloc[-1])
    if a <= 0 or not np.isfinite(a) or not np.isfinite(b):
        return None
    return b / a - 1.0


def rank_prior_year(
    md: MarketData,
    members: Set[str],
    rank_year: int,
    asof: pd.Timestamp,
    *,
    min_history_days: int = 252,
    require_first_last: bool = True,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Full ranked table + excluded/unrankable table for a selection event.

    Tie-break: ticker ascending after return descending.
    """
    cols = set(md.close.columns)
    hist = md.close.loc[:asof]
    ranked_rows: List[Dict] = []
    excl_rows: List[Dict] = []

    for t in sorted(members):
        if t not in cols:
            excl_rows.append({"ticker": t, "reason": "no_price_column"})
            continue
        s = hist[t].dropna()
        if len(s) < min_history_days:
            excl_rows.append({"ticker": t, "reason": f"history_lt_{min_history_days}", "n_bars": len(s)})
            continue
        if asof in md.close.index:
            px = md.close.at[asof, t]
            if not (np.isfinite(px) and float(px) > 0) and not (len(s) and s.index[-1] <= asof):
                excl_rows.append({"ticker": t, "reason": "missing_asof_price"})
                continue
        elif not (len(s) and s.index[-1] <= asof):
            excl_rows.append({"ticker": t, "reason": "missing_asof_price"})
            continue

        y = md.close[t].dropna()
        y = y[(y.index >= f"{rank_year}-01-01") & (y.index <= f"{rank_year}-12-31")]
        if require_first_last and (len(y) < 2 or not np.isfinite(y.iloc[0]) or not np.isfinite(y.iloc[-1])):
            excl_rows.append({"ticker": t, "reason": "unrankable_prior_year", "n_rank_bars": len(y)})
            continue
        a, b = float(y.iloc[0]), float(y.iloc[-1])
        if a <= 0:
            excl_rows.append({"ticker": t, "reason": "nonpositive_start_px"})
            continue
        r = b / a - 1.0
        ranked_rows.append(
            {
                "ticker": t,
                "prior_year_return": r,
                "rank_year": rank_year,
                "asof": asof,
                "first_px": a,
                "last_px": b,
                "n_rank_bars": len(y),
            }
        )

    ranked = pd.DataFrame(ranked_rows)
    if len(ranked):
        ranked = ranked.sort_values(["prior_year_return", "ticker"], ascending=[False, True]).reset_index(drop=True)
        ranked["rank"] = np.arange(1, len(ranked) + 1)
    excluded = pd.DataFrame(excl_rows)
    return ranked, excluded


def metrics_from_equity(eq: pd.DataFrame, capital: float) -> Dict:
    if eq is None or eq.empty:
        return {"cagr": 0.0, "mdd": 0.0, "sharpe": 0.0, "sortino": 0.0, "calmar": 0.0, "final": capital, "years": 0.0}
    e = eq.copy()
    e["date"] = pd.to_datetime(e["date"])
    final = float(e["equity"].iloc[-1])
    years = max((e["date"].iloc[-1] - e["date"].iloc[0]).days / 365.25, 1e-6)
    cagr = (final / capital) ** (1 / years) - 1.0 if final > 0 and capital > 0 else -1.0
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
        "n_pos_years": int(((e.groupby(e["date"].dt.year)["equity"].last().pct_change().dropna()) > 0).sum())
        if len(e) > 1
        else 0,
    }


def buy_hold_etf(md: MarketData, symbol: str, start: str, end: str, capital: float = START_CAPITAL) -> pd.DataFrame:
    if symbol in md.etf:
        s = md.etf[symbol]
    elif symbol in md.close.columns:
        s = md.close[symbol]
    else:
        return pd.DataFrame()
    s = s.dropna().loc[pd.Timestamp(start) : pd.Timestamp(end)]
    if s.empty:
        return pd.DataFrame()
    px0 = float(s.iloc[0])
    shares = capital / px0
    return pd.DataFrame({"date": s.index, "equity": shares * s.values, "cash": 0.0})


def xirr(cashflows: List[Tuple[pd.Timestamp, float]], guess: float = 0.1) -> Optional[float]:
    """Newton XIRR on (date, amount) with amounts signed (+invest / -withdraw / +final)."""
    if len(cashflows) < 2:
        return None
    t0 = cashflows[0][0]
    times = np.array([(d - t0).days / 365.25 for d, _ in cashflows], dtype=float)
    amts = np.array([a for _, a in cashflows], dtype=float)
    r = guess
    for _ in range(80):
        disc = (1.0 + r) ** times
        npv = float(np.sum(amts / disc))
        dnpv = float(np.sum(-times * amts / (disc * (1.0 + r))))
        if abs(dnpv) < 1e-12:
            break
        step = npv / dnpv
        r -= step
        if abs(step) < 1e-10:
            break
        if r <= -0.999:
            r = -0.999
    return float(r)


def simulate_annual(
    md: MarketData,
    *,
    name: str,
    causality: str,
    start: str,
    end: str,
    capital: float,
    select_fn: SelectFn,
    mode: str = "reselect_annual",  # reselect_annual | buy_once_hold | accumulate_never_sell
    cost_bps: float = COST_BPS_PRIMARY,
    monthly_contribution: float = 0.0,
    initial_select_year: Optional[int] = None,
) -> SimResult:
    """Causal annual portfolio simulator.

    Modes:
      reselect_annual      — new Top-N each year, equal-weight at session open
      buy_once_hold        — select once at start, never rebalance (delist liqudiate only)
      accumulate_never_sell — original Top3 style: monthly contrib into year's picks, never sell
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
    contrib_invested = 0.0
    fixed_members: Optional[List[str]] = None
    current_targets: List[str] = []
    last_reb_key = None
    year_open_eq: Dict[int, float] = {}
    year_start_holdings: Dict[int, Dict[str, float]] = {}
    year_costs: Dict[int, float] = {}
    year_overnight: Dict[int, float] = {}
    rationale = ""

    def portfolio_value(day: pd.Timestamp) -> Tuple[float, float]:
        invested = 0.0
        dead = []
        for t, sh in shares.items():
            if t not in md.close.columns or day not in md.close.index:
                dead.append(t)
                continue
            px = md.close.at[day, t]
            if np.isfinite(px) and px > 0:
                invested += sh * float(px)
            else:
                # try last available close for MTM; liquidate later
                hist = md.close[t].loc[:day].dropna()
                if len(hist):
                    invested += sh * float(hist.iloc[-1])
                else:
                    dead.append(t)
        return cash + invested, invested

    def liquidate_dead(day: pd.Timestamp) -> None:
        nonlocal cash
        for t in list(shares.keys()):
            px = md.close.at[day, t] if t in md.close.columns and day in md.close.index else np.nan
            if np.isfinite(px) and px > 0:
                continue
            hist = md.close[t].loc[:day].dropna() if t in md.close.columns else pd.Series(dtype=float)
            if not len(hist):
                shares.pop(t, None)
                continue
            # price disappeared today → liquidate at last close
            if day in md.close.index and t in md.close.columns and not (np.isfinite(md.close.at[day, t]) and md.close.at[day, t] > 0):
                last_px = float(hist.iloc[-1])
                sh = shares.pop(t)
                proceeds = sh * last_px
                cost = proceeds * (cost_bps / 1e4)
                cash += proceeds - cost
                ledger_rows.append(
                    {
                        "date": day,
                        "ticker": t,
                        "side": "delist_sell",
                        "shares": sh,
                        "px": last_px,
                        "notional": proceeds,
                        "cost": cost,
                        "reason": "price_disappeared",
                    }
                )
                year_costs[day.year] = year_costs.get(day.year, 0.0) + cost

    def execute_rebalance(day: pd.Timestamp, targets: List[str], reason: str) -> float:
        nonlocal cash
        targets = [t for t in targets if t in md.open.columns]
        if not targets:
            return 0.0
        vals = {}
        for t, sh in list(shares.items()):
            px = md.open.at[day, t] if t in md.open.columns else np.nan
            if not np.isfinite(px) or px <= 0:
                hist = md.close[t].loc[:day].dropna() if t in md.close.columns else pd.Series(dtype=float)
                if len(hist):
                    px = float(hist.iloc[-1])
                else:
                    shares.pop(t, None)
                    continue
            vals[t] = sh * float(px)
            cash += sh * float(px)
            shares.pop(t, None)
            ledger_rows.append(
                {
                    "date": day,
                    "ticker": t,
                    "side": "sell",
                    "shares": sh,
                    "px": float(px),
                    "notional": vals[t],
                    "cost": 0.0,
                    "reason": reason,
                }
            )
        sell_cost = sum(vals.values()) * (cost_bps / 1e4)
        cash -= sell_cost
        year_costs[day.year] = year_costs.get(day.year, 0.0) + sell_cost
        total = cash
        each = total / len(targets)
        turnover = 0.0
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
            year_costs[day.year] = year_costs.get(day.year, 0.0) + cost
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
        shares.clear()
        shares.update(new_shares)
        if cash > 1.0 and new_shares:
            t = targets[0]
            px = float(md.open.at[day, t])
            if px > 0:
                add_cost = cash * (cost_bps / 1e4)
                add = (cash - add_cost) / px
                shares[t] = shares.get(t, 0) + add
                year_costs[day.year] = year_costs.get(day.year, 0.0) + add_cost
                cash = 0.0
        return turnover

    def buy_contrib(day: pd.Timestamp, targets: List[str], amount: float, reason: str) -> None:
        nonlocal cash
        if amount <= 0 or not targets:
            cash += amount
            return
        cash += amount
        each = amount / len(targets)
        for t in targets:
            if t not in md.open.columns:
                continue
            px = float(md.open.at[day, t])
            if not np.isfinite(px) or px <= 0:
                continue
            cost = each * (cost_bps / 1e4)
            sh = (each - cost) / px
            shares[t] = shares.get(t, 0) + sh
            cash -= each
            year_costs[day.year] = year_costs.get(day.year, 0.0) + cost
            ledger_rows.append(
                {
                    "date": day,
                    "ticker": t,
                    "side": "contrib_buy",
                    "shares": sh,
                    "px": px,
                    "notional": each,
                    "cost": cost,
                    "reason": reason,
                }
            )

    first_day = days[0]
    sel_year = initial_select_year or int(first_day.year)
    prior_sessions = md.close.index[md.close.index < first_day]
    asof = prior_sessions[-1] if len(prior_sessions) else first_day
    targets, rationale = select_fn(sel_year, asof)
    if mode in ("buy_once_hold",):
        fixed_members = list(targets)
    current_targets = list(targets)

    last_month_contrib = None
    if mode == "accumulate_never_sell":
        # initial capital deployed as first "contribution" into year's picks
        if capital > 0:
            buy_contrib(first_day, current_targets, capital, f"initial:{rationale}")
            # Prevent same-day monthly double-count when initial capital already deployed.
            last_month_contrib = (first_day.year, first_day.month)
        cash = max(cash, 0.0)
    else:
        execute_rebalance(first_day, current_targets, f"initial:{rationale}")

    y_start_eq, _ = portfolio_value(first_day)
    # overnight from pre-start close capital to first open equity after costs
    year_overnight[int(first_day.year)] = y_start_eq / capital - 1.0 if capital else 0.0
    year_open_eq[int(first_day.year)] = y_start_eq
    tot = y_start_eq if y_start_eq else 1.0
    year_start_holdings[int(first_day.year)] = {}
    for t, sh in shares.items():
        px = md.close.at[first_day, t] if t in md.close.columns else np.nan
        if np.isfinite(px):
            w = sh * float(px) / tot
            year_start_holdings[int(first_day.year)][t] = w
            hold_rows.append(
                {
                    "year": int(first_day.year),
                    "ticker": t,
                    "start_weight": w,
                    "selection": rationale,
                    "event": "year_open",
                    "exec_px": float(md.open.at[first_day, t]) if t in md.open.columns else np.nan,
                }
            )

    cur_year = int(first_day.year)
    first_of_month = set(md.close.groupby(md.close.index.to_period("M")).apply(lambda d: d.index[0]))
    year_peak = y_start_eq
    year_mdd = 0.0
    last_reb_key = int(first_day.year)

    for day in days:
        liquidate_dead(day)

        if monthly_contribution > 0:
            key = (day.year, day.month)
            if last_month_contrib != key and day in first_of_month:
                contrib_invested += monthly_contribution
                last_month_contrib = key
                if mode == "accumulate_never_sell":
                    # re-pick once per calendar year for new buys only
                    if day.year != cur_year or not current_targets:
                        prev = md.close.index[md.close.index < day]
                        asof_i = prev[-1] if len(prev) else day
                        current_targets, rationale = select_fn(day.year, asof_i)
                    buy_contrib(day, current_targets, monthly_contribution, "monthly_contribution")
                elif mode != "buy_once_hold":
                    buy_contrib(day, current_targets, monthly_contribution, "monthly_contribution")
                else:
                    cash += monthly_contribution

        do_reb = False
        reason = ""
        if mode == "reselect_annual":
            if int(day.year) != last_reb_key:
                do_reb = True
                prev = md.close.index[md.close.index < day]
                asof_i = prev[-1] if len(prev) else day
                current_targets, rationale = select_fn(int(day.year), asof_i)
                reason = f"reselect:{rationale}"
        elif mode == "accumulate_never_sell":
            if int(day.year) != last_reb_key:
                prev = md.close.index[md.close.index < day]
                asof_i = prev[-1] if len(prev) else day
                current_targets, rationale = select_fn(int(day.year), asof_i)
                last_reb_key = int(day.year)
                # no forced sell

        if do_reb:
            prev_days = md.close.index[(md.close.index < day) & (md.close.index >= start_ts)]
            if len(prev_days):
                prev = prev_days[-1]
                prev_eq, _ = portfolio_value(prev)
                # overnight gap into rebalance open
                open_eq_pre, _ = portfolio_value(day)  # before reb, using close MTM; refine below
                # use open marks for overnight
                invested_open = 0.0
                for t, sh in shares.items():
                    px = md.open.at[day, t] if t in md.open.columns else np.nan
                    if np.isfinite(px) and px > 0:
                        invested_open += sh * float(px)
                    else:
                        hist = md.close[t].loc[:day].dropna() if t in md.close.columns else pd.Series(dtype=float)
                        if len(hist):
                            invested_open += sh * float(hist.iloc[-1])
                open_eq_pre = cash + invested_open
                year_overnight[int(day.year)] = open_eq_pre / prev_eq - 1.0 if prev_eq else 0.0
            execute_rebalance(day, current_targets, reason)
            last_reb_key = int(day.year)
            for t in current_targets:
                hold_rows.append(
                    {
                        "year": int(day.year),
                        "ticker": t,
                        "start_weight": 1.0 / max(len(current_targets), 1),
                        "selection": rationale,
                        "event": "rebalance",
                        "exec_px": float(md.open.at[day, t]) if t in md.open.columns else np.nan,
                    }
                )

        if int(day.year) != cur_year:
            cur_year = int(day.year)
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

    if len(equity):
        equity["date"] = pd.to_datetime(equity["date"])
        equity["year"] = equity["date"].dt.year
        for y, g in equity.groupby("year"):
            open_eq = float(g["equity"].iloc[0])
            close_eq = float(g["equity"].iloc[-1])
            peak = g["equity"].cummax()
            mdd = float((g["equity"] / peak - 1.0).min())
            ret = close_eq / open_eq - 1.0 if open_eq > 0 else np.nan
            held = year_start_holdings.get(int(y), {})
            stock_rets = {}
            contribs = []
            for t, w0 in held.items():
                s = md.close[t] if t in md.close.columns else pd.Series(dtype=float)
                ys = s[(s.index >= g["date"].iloc[0]) & (s.index <= g["date"].iloc[-1])].dropna()
                if len(ys) >= 2 and ys.iloc[0] > 0:
                    r = float(ys.iloc[-1] / ys.iloc[0] - 1.0)
                else:
                    r = np.nan
                stock_rets[t] = r
                contribs.append((t, w0, r, (w0 * r) if np.isfinite(r) else np.nan))
            contribs.sort(key=lambda x: (-x[3] if np.isfinite(x[3]) else -1e9))
            largest = contribs[0][0] if contribs else ""
            led_y = ledger[pd.to_datetime(ledger["date"]).dt.year == int(y)] if len(ledger) else pd.DataFrame()
            turn = float(led_y["notional"].fillna(0).sum()) if len(led_y) else 0.0
            cost = float(year_costs.get(int(y), 0.0))
            annual_rows.append(
                {
                    "year": int(y),
                    "selected": ",".join(sorted(held.keys())),
                    "open_equity": open_eq,
                    "close_equity": close_eq,
                    "ann_return": ret,
                    "mdd": mdd,
                    "turnover_notional": turn,
                    "costs": cost,
                    "overnight_into_year": year_overnight.get(int(y), np.nan),
                    "largest_contributor": largest,
                    "stock_returns": ";".join(f"{t}:{stock_rets[t]:.6f}" for t in sorted(stock_rets) if np.isfinite(stock_rets[t])),
                    "n_holdings": len(held),
                }
            )

    annual = pd.DataFrame(annual_rows)
    meta = metrics_from_equity(equity, capital if monthly_contribution <= 0 else capital)
    meta["contrib_invested"] = contrib_invested
    meta["total_contributed"] = capital + contrib_invested
    meta["mode"] = mode
    meta["cost_bps"] = cost_bps
    meta["name"] = name
    if monthly_contribution > 0 and len(equity):
        # unitized / TWR from daily equity with contribution adjustments is approximate via NAV path
        # Build simple TWR: strip contrib days by dividing growth excluding cash add
        twr_nav = [1.0]
        prev_eq = float(equity["equity"].iloc[0])
        for i in range(1, len(equity)):
            # detect contrib from ledger
            d = equity["date"].iloc[i]
            eq_i = float(equity["equity"].iloc[i])
            led = ledger[(pd.to_datetime(ledger["date"]) == d) & (ledger["side"] == "contrib_buy")] if len(ledger) else pd.DataFrame()
            flow = float(led["notional"].sum()) if len(led) else 0.0
            # equity before flow ≈ eq_i - flow (buys consume cash already in eq)
            # For same-day contrib deployed, growth from prev to (eq_i - flow)
            denom = prev_eq
            numer = eq_i - flow
            if denom > 0 and numer > 0:
                twr_nav.append(twr_nav[-1] * (numer / denom))
            else:
                twr_nav.append(twr_nav[-1])
            prev_eq = eq_i
        meta["twr_final_multiple"] = twr_nav[-1]
        years = max(meta.get("years") or 1e-6, 1e-6)
        meta["twr_cagr"] = twr_nav[-1] ** (1 / years) - 1.0 if twr_nav[-1] > 0 else np.nan
        # XIRR: -capital at start, -monthly on contrib days, +final
        flows: List[Tuple[pd.Timestamp, float]] = [(pd.Timestamp(equity["date"].iloc[0]), -float(capital))]
        if len(ledger):
            for d, g in ledger[ledger["side"] == "contrib_buy"].groupby(pd.to_datetime(ledger["date"])):
                flows.append((pd.Timestamp(d), -float(g["notional"].sum())))
        flows.append((pd.Timestamp(equity["date"].iloc[-1]), float(equity["equity"].iloc[-1])))
        meta["xirr"] = xirr(flows)
        # unitized MDD from twr_nav
        nav = pd.Series(twr_nav, index=pd.to_datetime(equity["date"]))
        meta["unitized_mdd"] = float((nav / nav.cummax() - 1.0).min())

    return SimResult(
        name=name,
        causality=causality,
        equity=equity.drop(columns=["year"], errors="ignore") if len(equity) else equity,
        ledger=ledger,
        annual=annual,
        holdings_annual=holdings_annual,
        meta=meta,
    )


def make_momentum_select(
    md: MarketData,
    universe_fn: Callable[[int, pd.Timestamp], Set[str]],
    n: int,
    *,
    univ_label: str = "univ",
    rank_lo: Optional[int] = None,
    rank_hi: Optional[int] = None,
    membership_years: int = 1,
) -> SelectFn:
    """rank_lo/rank_hi are 1-based inclusive band filters (e.g. 4–6)."""

    def fn(year: int, asof: pd.Timestamp) -> Tuple[List[str], str]:
        if membership_years <= 1:
            members = universe_fn(year, asof)
        else:
            members = universe_fn(year, asof)
            for k in range(1, membership_years):
                # intersect with membership as of prior year-ends
                asof_k = min(asof, pd.Timestamp(f"{year - 1 - k}-12-31"))
                members = members & universe_fn(year - k, asof_k)
        ranked, _ = rank_prior_year(md, members, year - 1, asof)
        if ranked.empty:
            return [], f"mom1y_empty_{univ_label}"
        if rank_lo is not None and rank_hi is not None:
            band = ranked[(ranked["rank"] >= rank_lo) & (ranked["rank"] <= rank_hi)]
            picks = band["ticker"].tolist()
            label = f"mom1y_r{rank_lo}-{rank_hi}_{univ_label}"
        else:
            picks = ranked["ticker"].head(n).tolist()
            label = f"mom1y_top{n}_{univ_label}"
        return picks, label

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
        ranked, _ = rank_prior_year(md, members, year - 1, asof)
        elig = ranked["ticker"].tolist() if len(ranked) else []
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
        asof_m = min(asof, pd.Timestamp(f"{year - 1}-12-31"))
        return sp500_members(md, asof_m)

    return fn


def univ_sp400(md: MarketData) -> Callable[[int, pd.Timestamp], Set[str]]:
    def fn(year: int, asof: pd.Timestamp) -> Set[str]:
        return sp400_members(md, year - 1)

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


def coverage_report(md: MarketData, years: Iterable[int]) -> pd.DataFrame:
    rows = []
    u5 = univ_sp500(md)
    for y in years:
        asof = pd.Timestamp(f"{y - 1}-12-31")
        # last session on/before asof
        sess = md.close.index[md.close.index <= asof]
        if len(sess) == 0:
            continue
        asof_s = sess[-1]
        members = u5(y, asof_s)
        ranked, excl = rank_prior_year(md, members, y - 1, asof_s)
        rows.append(
            {
                "hold_year": y,
                "asof": asof_s,
                "n_members": len(members),
                "n_ranked": len(ranked),
                "n_excluded": len(excl),
                "coverage": len(ranked) / len(members) if members else np.nan,
            }
        )
    return pd.DataFrame(rows)
