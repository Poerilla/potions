"""Point-in-time large-cap cohort return study (no look-ahead).

Hub: live/state/largecap_cohort_return_study/

For a start date, rank the US-listed universe as it stood then by market cap,
buy top N, hold without rebalancing to the study end. Primary horizons 5y/10y;
universe modes A (all US-listed), B (tech/SaaS), C (2021 IPO class).

Ranking source: TradeFomo Jan-1 historical US market-cap rankings (2010+),
price-scaled to intra-year start dates via split-adjusted closes (implied
share counts frozen at the prior vintage — no current share counts).

Prices: Yahoo chart adj-close (total-return proxy: dividends reinvested /
splits adjusted). Delists: exit at last traded adj-close (or 0 if empty).

Research only — not a StrategyPlugin promote.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import time
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import requests

from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "largecap_cohort_return_study"
CACHE = OUT / "cache"
CHARTS = OUT / "charts"
TRADING_DAYS = 252.0

# Yahoo symbol remaps (TradeFomo / common aliases → Yahoo chart symbol)
YAHOO_MAP = {
    "BRK.B": "BRK-B",
    "BRK.A": "BRK-A",
    "BF.B": "BF-B",
    "BF.A": "BF-A",
}

# Documented current-ticker remaps applied retroactively by ranking source
SYMBOL_HISTORY = [
    {"from": "FB", "to": "META", "note": "TradeFomo ranks META for all vintages; Yahoo META series includes FB history"},
    {"from": "GOOGL", "to": "GOOG", "note": "TradeFomo uses GOOG (Class C) in rankings"},
]

TECH_INDUSTRY_RE = re.compile(
    r"(Software|Semiconductor|Consumer Electronics|Internet Content|Internet Retail|"
    r"Information Technology|Computer Hardware|Communication Equipment|"
    r"Electronics|IT Services|Solar|Interactive Media|Data Processing|"
    r"Computer Hardware|Scientific \& Technical)",
    re.I,
)

# Curated 2021 IPO / direct-listing class (largest by debut valuation / deal size).
# ipo_date = first trade date (approx). Used for Mode C seasoning.
IPO_2021: List[Dict[str, str]] = [
    {"ticker": "COIN", "name": "Coinbase", "ipo_date": "2021-04-14", "sector": "Financials/Crypto"},
    {"ticker": "RIVN", "name": "Rivian", "ipo_date": "2021-11-10", "sector": "Consumer Discretionary"},
    {"ticker": "DIDI", "name": "DiDi Global", "ipo_date": "2021-06-30", "sector": "Technology"},
    {"ticker": "CPNG", "name": "Coupang", "ipo_date": "2021-03-11", "sector": "Consumer Discretionary"},
    {"ticker": "RBLX", "name": "Roblox", "ipo_date": "2021-03-10", "sector": "Technology"},
    {"ticker": "NU", "name": "Nu Holdings", "ipo_date": "2021-12-09", "sector": "Financials"},
    {"ticker": "HOOD", "name": "Robinhood", "ipo_date": "2021-07-29", "sector": "Financials"},
    {"ticker": "PATH", "name": "UiPath", "ipo_date": "2021-04-21", "sector": "Technology"},
    {"ticker": "APP", "name": "AppLovin", "ipo_date": "2021-04-15", "sector": "Technology"},
    {"ticker": "TOST", "name": "Toast", "ipo_date": "2021-09-22", "sector": "Technology"},
    {"ticker": "GFS", "name": "GlobalFoundries", "ipo_date": "2021-10-28", "sector": "Technology"},
    {"ticker": "YMM", "name": "Full Truck Alliance", "ipo_date": "2021-06-22", "sector": "Technology"},
    {"ticker": "AFRM", "name": "Affirm", "ipo_date": "2021-01-13", "sector": "Financials"},
    {"ticker": "XM", "name": "Qualtrics", "ipo_date": "2021-01-28", "sector": "Technology"},
    {"ticker": "PLTK", "name": "Playtika", "ipo_date": "2021-01-15", "sector": "Technology"},
    {"ticker": "MQ", "name": "Marqeta", "ipo_date": "2021-06-09", "sector": "Technology"},
    {"ticker": "HCP", "name": "HashiCorp", "ipo_date": "2021-12-09", "sector": "Technology"},
    {"ticker": "IOT", "name": "Samsara", "ipo_date": "2021-12-15", "sector": "Technology"},
    {"ticker": "GTLB", "name": "GitLab", "ipo_date": "2021-10-14", "sector": "Technology"},
    {"ticker": "OLPX", "name": "Olaplex", "ipo_date": "2021-09-30", "sector": "Consumer"},
    {"ticker": "MNDY", "name": "monday.com", "ipo_date": "2021-06-10", "sector": "Technology"},
    {"ticker": "DOCN", "name": "DigitalOcean", "ipo_date": "2021-03-24", "sector": "Technology"},
    {"ticker": "DUOL", "name": "Duolingo", "ipo_date": "2021-07-28", "sector": "Technology"},
    {"ticker": "BMBL", "name": "Bumble", "ipo_date": "2021-02-11", "sector": "Technology"},
    {"ticker": "OSCR", "name": "Oscar Health", "ipo_date": "2021-03-03", "sector": "Health Care"},
    {"ticker": "RELY", "name": "Remitly", "ipo_date": "2021-09-23", "sector": "Financials"},
    {"ticker": "BRZE", "name": "Braze", "ipo_date": "2021-11-17", "sector": "Technology"},
    {"ticker": "FLNC", "name": "Fluence Energy", "ipo_date": "2021-10-28", "sector": "Industrials"},
    {"ticker": "LCID", "name": "Lucid Group", "ipo_date": "2021-07-26", "sector": "Consumer Discretionary"},
    {"ticker": "SOFI", "name": "SoFi", "ipo_date": "2021-06-01", "sector": "Financials"},
    {"ticker": "WRBY", "name": "Warby Parker", "ipo_date": "2021-09-29", "sector": "Consumer"},
    {"ticker": "OWL", "name": "Blue Owl Capital", "ipo_date": "2021-05-20", "sector": "Financials"},
]

# Drop non-2021 from IPO class (safety)
IPO_2021 = [x for x in IPO_2021 if str(x["ipo_date"])[:4] == "2021"]


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def yahoo_symbol(ticker: str) -> str:
    t = ticker.strip().upper()
    return YAHOO_MAP.get(t, t.replace(".", "-"))


# --------------------------------------------------------------------------- data
def load_yahoo_daily(ticker: str, start: str = "2005-01-01") -> pd.DataFrame:
    """Adj-close total-return proxy via Yahoo chart API (cached)."""
    ytk = yahoo_symbol(ticker)
    cache = CACHE / "prices" / ("%s_daily.csv" % ytk.replace(".", "_"))
    cache.parent.mkdir(parents=True, exist_ok=True)
    if cache.exists():
        age_h = (dt.datetime.now().timestamp() - cache.stat().st_mtime) / 3600.0
        if age_h < 36:
            return pd.read_csv(cache, parse_dates=["date"])
    s = int(dt.datetime.fromisoformat(start).replace(tzinfo=dt.timezone.utc).timestamp())
    e = int(dt.datetime.now(dt.timezone.utc).timestamp()) + 86400
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/%s"
        "?period1=%d&period2=%d&interval=1d&events=history&includeAdjustedClose=true"
        % (ytk, s, e)
    )
    last_err: Optional[Exception] = None
    for attempt in range(4):
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=45)
            r.raise_for_status()
            result = (r.json().get("chart") or {}).get("result") or []
            if not result:
                raise RuntimeError("no chart data for %s" % ytk)
            data = result[0]
            ts = data.get("timestamp") or []
            if not ts:
                raise RuntimeError("empty timestamps for %s" % ytk)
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
            )
            df = df.dropna(subset=["adj_close"]).sort_values("date").reset_index(drop=True)
            df.to_csv(cache, index=False)
            return df
        except Exception as exc:
            last_err = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("yahoo fail %s: %s" % (ytk, last_err))


def fetch_tradefomo_ranking(year: int) -> pd.DataFrame:
    cache = CACHE / "rankings" / ("tradefomo_%d.csv" % year)
    cache.parent.mkdir(parents=True, exist_ok=True)
    if cache.exists():
        return pd.read_csv(cache)
    url = "https://tradefomo.ai/marketcap-ranking/%d" % year
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=60)
    r.raise_for_status()
    pushes = re.findall(r"self\.__next_f\.push\(\[1,\"(.*?)\"\]\)", r.text)
    raw = "".join(pushes).encode("utf-8").decode("unicode_escape")
    tickers = re.findall(r'\["\$","\$1","([A-Z0-9.]+)"', raw)
    caps = re.findall(r"\$([0-9]+(?:\.[0-9]+)?)\s*([TB])", raw)
    # name/industry interleaved after each ticker in children strings
    children = re.findall(r'"children":"([^"]+)"', raw)
    name_map: Dict[str, str] = {}
    ind_map: Dict[str, str] = {}
    for i, c in enumerate(children):
        if c in tickers and i + 4 < len(children) and children[i + 1] == "Name":
            name_map[c] = children[i + 2]
            if children[i + 3] == "Industry":
                ind_map[c] = children[i + 4]
    mult = {"T": 1e12, "B": 1e9}
    rows = []
    for rank, (tk, (v, u)) in enumerate(zip(tickers, caps), 1):
        rows.append(
            {
                "rank": rank,
                "ticker": tk,
                "name": name_map.get(tk, tk),
                "industry": ind_map.get(tk, ""),
                "mkt_cap": float(v) * mult[u],
                "vintage_year": year,
                "vintage_date": "%d-01-01" % year,
            }
        )
    df = pd.DataFrame(rows)
    if df.empty:
        raise RuntimeError("empty TradeFomo ranking for %d" % year)
    df.to_csv(cache, index=False)
    time.sleep(0.4)
    return df


def load_all_rankings(years: Sequence[int]) -> Dict[int, pd.DataFrame]:
    out = {}
    for y in years:
        try:
            out[y] = fetch_tradefomo_ranking(y)
            _progress("ranking %d: n=%d top=%s" % (y, len(out[y]), ",".join(out[y]["ticker"].head(5))))
        except Exception as exc:
            _progress("ranking %d FAIL: %s" % (y, exc))
    return out


# --------------------------------------------------------------------------- calendar / pricing helpers
def prior_trading_day(cal: pd.DatetimeIndex, asof: pd.Timestamp) -> pd.Timestamp:
    asof = pd.Timestamp(asof).normalize()
    eligible = cal[cal <= asof]
    if len(eligible) == 0:
        raise RuntimeError("no trading day on/before %s" % asof.date())
    return pd.Timestamp(eligible[-1]).normalize()


def next_open_date(cal: pd.DatetimeIndex, after: pd.Timestamp) -> pd.Timestamp:
    after = pd.Timestamp(after).normalize()
    eligible = cal[cal > after]
    if len(eligible) == 0:
        # If as-of is the last bar, enter that day (no forward tape).
        eligible = cal[cal >= after]
    if len(eligible) == 0:
        raise RuntimeError("no trading day after %s" % after.date())
    return pd.Timestamp(eligible[0]).normalize()


def px_on(df: pd.DataFrame, date: pd.Timestamp, col: str = "adj_close") -> Optional[float]:
    sub = df[df["date"] <= pd.Timestamp(date).normalize()]
    if sub.empty:
        return None
    v = float(sub.iloc[-1][col])
    return v if np.isfinite(v) else None


def px_on_or_after(df: pd.DataFrame, date: pd.Timestamp, col: str = "adj_close") -> Tuple[Optional[float], Optional[pd.Timestamp]]:
    sub = df[df["date"] >= pd.Timestamp(date).normalize()]
    if sub.empty:
        return None, None
    return float(sub.iloc[0][col]), pd.Timestamp(sub.iloc[0]["date"]).normalize()


def last_px(df: pd.DataFrame, col: str = "adj_close") -> Tuple[float, pd.Timestamp]:
    return float(df.iloc[-1][col]), pd.Timestamp(df.iloc[-1]["date"]).normalize()


def max_drawdown(equity: pd.Series) -> float:
    if equity.empty:
        return float("nan")
    peak = equity.cummax()
    dd = equity / peak - 1.0
    return float(dd.min() * 100.0)


def cagr(total_return: float, years: float) -> float:
    if years <= 0 or not np.isfinite(total_return) or (1.0 + total_return) <= 0:
        return float("nan")
    return float(((1.0 + total_return) ** (1.0 / years) - 1.0) * 100.0)


# --------------------------------------------------------------------------- universe construction
def nearest_vintage(rankings: Dict[int, pd.DataFrame], start_date: pd.Timestamp) -> Tuple[int, pd.DataFrame]:
    years = sorted(y for y in rankings if pd.Timestamp("%d-01-01" % y) <= start_date)
    if not years:
        y = min(rankings)
        return y, rankings[y]
    y = years[-1]
    return y, rankings[y]


def price_scaled_universe(
    vintage: pd.DataFrame,
    vintage_date: pd.Timestamp,
    asof: pd.Timestamp,
    stores: Dict[str, Optional[pd.DataFrame]],
    tech_only: bool = False,
) -> pd.DataFrame:
    rows = []
    for _, r in vintage.iterrows():
        ind = str(r.get("industry") or "")
        if tech_only and not TECH_INDUSTRY_RE.search(ind):
            continue
        tk = str(r["ticker"])
        df = stores.get(tk)
        if df is None:
            continue
        p0 = px_on(df, vintage_date, "adj_close")
        p1 = px_on(df, asof, "adj_close")
        if p0 is None or p1 is None or p0 <= 0:
            continue
        # Freeze implied shares at vintage: mkt_cap_asof = vintage_cap * price_ratio
        mcap = float(r["mkt_cap"]) * (p1 / p0)
        rows.append(
            {
                "ticker": tk,
                "name": r.get("name", tk),
                "sector": ind,
                "mkt_cap_at_start": mcap,
                "vintage_rank": int(r["rank"]),
                "vintage_mkt_cap": float(r["mkt_cap"]),
                "vintage_year": int(r["vintage_year"]),
            }
        )
    uni = pd.DataFrame(rows)
    if uni.empty:
        return uni
    uni = uni.sort_values("mkt_cap_at_start", ascending=False).reset_index(drop=True)
    uni["rank_at_start"] = np.arange(1, len(uni) + 1)
    return uni


# Static IPO-day market caps (USD bn) — point-in-time debut valuations
IPO_DEBUT_CAP_BN = {
    "COIN": 85.8, "RIVN": 67.1, "DIDI": 67.5, "CPNG": 60.0, "RBLX": 45.3,
    "NU": 41.5, "HOOD": 32.0, "PATH": 29.1, "APP": 28.6, "TOST": 20.0,
    "YMM": 20.6, "GFS": 25.0, "OLPX": 13.6, "AFRM": 11.9, "PLTK": 11.1,
    "GTLB": 11.0, "IOT": 11.5, "HCP": 14.3, "MQ": 14.3, "XM": 15.1,
    "MNDY": 6.8, "DOCN": 5.0, "DUOL": 3.7, "BMBL": 7.9, "OSCR": 7.9,
    "RELY": 6.9, "BRZE": 5.9, "FLNC": 4.7, "LCID": 60.0, "SOFI": 20.0,
    "WRBY": 6.0, "OWL": 12.0,
}


def _ipo_tape_ok(df: pd.DataFrame, ipo_date: pd.Timestamp) -> bool:
    """Reject ticker-reuse / near-empty Yahoo tapes for 2021 IPOs."""
    if df is None or len(df) < 200:
        return False
    first = pd.Timestamp(df.iloc[0]["date"]).normalize()
    # First bar should be within ~1y of IPO (SPACs may start earlier)
    if first > ipo_date + pd.Timedelta(days=45):
        return False
    if first < ipo_date - pd.Timedelta(days=400):
        # allow SPAC pre-history but require post-IPO bars
        post = df[df["date"] >= ipo_date]
        if len(post) < 200:
            return False
    return True


def ipo_2021_universe(stores: Dict[str, Optional[pd.DataFrame]], asof: pd.Timestamp) -> pd.DataFrame:
    """Rank 2021 IPO class by debut-cap × price ratio (shares frozen at IPO)."""
    rows = []
    for meta in IPO_2021:
        tk = meta["ticker"]
        df = stores.get(tk)
        ipo = pd.Timestamp(meta["ipo_date"])
        if not _ipo_tape_ok(df, ipo):
            continue
        p_ipo = px_on_or_after(df, ipo, "adj_close")[0]
        p_asof = px_on(df, asof, "adj_close")
        if p_ipo is None or p_asof is None or p_ipo <= 0:
            continue
        base = IPO_DEBUT_CAP_BN.get(tk)
        if base is None:
            continue
        mcap = base * 1e9 * (p_asof / p_ipo)
        rows.append(
            {
                "ticker": tk,
                "name": meta["name"],
                "sector": meta["sector"],
                "mkt_cap_at_start": mcap,
                "ipo_date": meta["ipo_date"],
                "debut_mkt_cap": base * 1e9,
            }
        )
    uni = pd.DataFrame(rows)
    if uni.empty:
        return uni
    uni = uni.sort_values("mkt_cap_at_start", ascending=False).reset_index(drop=True)
    uni["rank_at_start"] = np.arange(1, len(uni) + 1)
    return uni


def ipo_seasoning_date(stores: Dict[str, Optional[pd.DataFrame]]) -> pd.Timestamp:
    """First date when all usable 2021 IPOs have ≥12 months since IPO date."""
    usable_ipos = []
    for meta in IPO_2021:
        tk = meta["ticker"]
        ipo = pd.Timestamp(meta["ipo_date"])
        df = stores.get(tk)
        if not _ipo_tape_ok(df, ipo):
            continue
        usable_ipos.append(ipo)
    if not usable_ipos:
        raise RuntimeError("no usable IPO price data")
    return max(usable_ipos) + pd.DateOffset(years=1)


# --------------------------------------------------------------------------- cohort simulation
def stock_path_return(
    df: pd.DataFrame,
    entry_date: pd.Timestamp,
    exit_date: pd.Timestamp,
) -> Dict[str, object]:
    entry_px, entry_used = px_on_or_after(df, entry_date, "adj_close")
    if entry_px is None or entry_px <= 0:
        return {"ok": False, "reason": "no_entry"}
    sub = df[(df["date"] >= entry_used) & (df["date"] <= exit_date)].copy()
    if sub.empty:
        return {"ok": False, "reason": "empty_path"}
    # Delist / early end: last available bar
    last_date = pd.Timestamp(sub.iloc[-1]["date"]).normalize()
    exit_px = float(sub.iloc[-1]["adj_close"])
    status = "active"
    if last_date < pd.Timestamp(exit_date) - pd.Timedelta(days=14):
        status = "delisted"
    # Detect acquisition-like: abrupt end — still use last print (deal terms unknown)
    if status == "delisted":
        # Heuristic note only; cash/stock deal value unavailable on Yahoo
        pass
    eq = sub["adj_close"] / entry_px
    tr = float(eq.iloc[-1] - 1.0)
    years = max((last_date - entry_used).days / 365.25, 1e-6)
    return {
        "ok": True,
        "entry_price": entry_px,
        "exit_price": exit_px,
        "entry_date": entry_used,
        "exit_date_used": last_date,
        "status": status,
        "total_return": tr,
        "total_return_pct": tr * 100.0,
        "cagr_pct": cagr(tr, years),
        "max_drawdown_pct": max_drawdown(eq),
        "years": years,
        "equity": eq.set_axis(pd.to_datetime(sub["date"])),
    }


def bench_return(df: pd.DataFrame, entry_date: pd.Timestamp, exit_date: pd.Timestamp) -> float:
    r = stock_path_return(df, entry_date, exit_date)
    return float(r["total_return"]) if r.get("ok") else float("nan")


def run_cohort(
    picks: pd.DataFrame,
    n: int,
    stores: Dict[str, Optional[pd.DataFrame]],
    entry_date: pd.Timestamp,
    exit_date: pd.Timestamp,
    today_ranks: Optional[Dict[str, int]],
    spy_tr: float,
    qqq_tr: float,
) -> Tuple[pd.DataFrame, Dict[str, float], pd.DataFrame]:
    top = picks.head(n).copy()
    rows = []
    eq_paths = {}
    for _, r in top.iterrows():
        tk = str(r["ticker"])
        df = stores.get(tk)
        if df is None:
            rows.append(
                {
                    "rank_at_start": int(r["rank_at_start"]),
                    "ticker": tk,
                    "name": r.get("name", tk),
                    "sector": r.get("sector", ""),
                    "mkt_cap_at_start": float(r["mkt_cap_at_start"]),
                    "entry_price": float("nan"),
                    "exit_price": float("nan"),
                    "status": "missing",
                    "total_return_pct": float("nan"),
                    "cagr_pct": float("nan"),
                    "max_drawdown_pct": float("nan"),
                    "vs_SPY_excess_pct": float("nan"),
                    "vs_QQQ_excess_pct": float("nan"),
                    "rank_today": today_ranks.get(tk, "n/a") if today_ranks else "n/a",
                    "still_top10": False,
                }
            )
            continue
        path = stock_path_return(df, entry_date, exit_date)
        if not path.get("ok"):
            rows.append(
                {
                    "rank_at_start": int(r["rank_at_start"]),
                    "ticker": tk,
                    "name": r.get("name", tk),
                    "sector": r.get("sector", ""),
                    "mkt_cap_at_start": float(r["mkt_cap_at_start"]),
                    "entry_price": float("nan"),
                    "exit_price": float("nan"),
                    "status": "missing",
                    "total_return_pct": float("nan"),
                    "cagr_pct": float("nan"),
                    "max_drawdown_pct": float("nan"),
                    "vs_SPY_excess_pct": float("nan"),
                    "vs_QQQ_excess_pct": float("nan"),
                    "rank_today": today_ranks.get(tk, "n/a") if today_ranks else "n/a",
                    "still_top10": bool(today_ranks and today_ranks.get(tk, 999) <= 10),
                }
            )
            continue
        tr_pct = float(path["total_return_pct"])
        rank_today = today_ranks.get(tk) if today_ranks else None
        rows.append(
            {
                "rank_at_start": int(r["rank_at_start"]),
                "ticker": tk,
                "name": r.get("name", tk),
                "sector": r.get("sector", ""),
                "mkt_cap_at_start": float(r["mkt_cap_at_start"]),
                "entry_price": float(path["entry_price"]),
                "exit_price": float(path["exit_price"]),
                "status": path["status"],
                "total_return_pct": tr_pct,
                "cagr_pct": float(path["cagr_pct"]),
                "max_drawdown_pct": float(path["max_drawdown_pct"]),
                "vs_SPY_excess_pct": tr_pct - spy_tr * 100.0,
                "vs_QQQ_excess_pct": tr_pct - qqq_tr * 100.0,
                "rank_today": rank_today if rank_today is not None else "n/a",
                "still_top10": bool(rank_today is not None and rank_today <= 10),
            }
        )
        eq_paths[tk] = path["equity"]

    per = pd.DataFrame(rows)
    ok = per.dropna(subset=["total_return_pct"])
    rets = ok["total_return_pct"].values / 100.0 if len(ok) else np.array([])
    years = max((pd.Timestamp(exit_date) - pd.Timestamp(entry_date)).days / 365.25, 1e-6)

    # Equal-weight / cap-weight portfolio returns (buy-hold, no rebalance)
    if len(ok) == 0:
        summary = {"n": 0}
        equity = pd.DataFrame()
        return per, summary, equity

    ew_tr = float(np.mean(rets))
    caps = ok["mkt_cap_at_start"].values.astype(float)
    caps = np.where(np.isfinite(caps) & (caps > 0), caps, 0.0)
    if caps.sum() <= 0:
        cw_tr = ew_tr
        w = np.ones(len(ok)) / len(ok)
    else:
        w = caps / caps.sum()
        cw_tr = float(np.dot(w, rets))

    # Equity curves
    if eq_paths:
        panel = pd.DataFrame(eq_paths).sort_index().ffill()
        # align entry to 1.0
        panel = panel / panel.iloc[0]
        ew_eq = panel.mean(axis=1)
        # cap weights from start mkt caps for names present
        wmap = {tk: float(ww) for tk, ww in zip(ok["ticker"], w)}
        cw_eq = sum(panel[c] * wmap.get(c, 0.0) for c in panel.columns if c in wmap)
        equity = pd.DataFrame({"ew": ew_eq, "cw": cw_eq})
        cohort_mdd = max_drawdown(ew_eq)
    else:
        equity = pd.DataFrame()
        cohort_mdd = float("nan")

    gains = np.maximum(rets, 0.0)
    total_gain = float(gains.sum())
    order = np.argsort(-rets)
    best1_share = float(gains[order[0]] / total_gain) if total_gain > 0 else float("nan")
    best3_share = float(gains[order[:3]].sum() / total_gain) if total_gain > 0 else float("nan")

    spy_pct = spy_tr * 100.0
    beat_spy = ok["total_return_pct"] > spy_pct
    winners_gt_spy = ok.loc[beat_spy, "total_return_pct"]
    top3 = ok.nsmallest(3, "rank_at_start") if False else ok.nlargest(3, "total_return_pct")

    summary = {
        "n": int(len(ok)),
        "ew_return_pct": ew_tr * 100.0,
        "ew_cagr_pct": cagr(ew_tr, years),
        "cw_return_pct": cw_tr * 100.0,
        "cw_cagr_pct": cagr(cw_tr, years),
        "median_return_pct": float(np.median(rets) * 100.0),
        "top3_avg_return_pct": float(top3["total_return_pct"].mean()) if len(top3) else float("nan"),
        "winners_gt_spy_avg_return_pct": float(winners_gt_spy.mean()) if len(winners_gt_spy) else float("nan"),
        "n_winners_gt_spy": int(beat_spy.sum()),
        "hit_rate_beat_spy_pct": float(beat_spy.mean() * 100.0),
        "hit_rate_positive_pct": float((ok["total_return_pct"] > 0).mean() * 100.0),
        "hit_rate_lose_gt50_pct": float((ok["total_return_pct"] < -50).mean() * 100.0),
        "contrib_best1_share": best1_share,
        "contrib_best3_share": best3_share,
        "best_return_pct": float(np.max(rets) * 100.0),
        "worst_return_pct": float(np.min(rets) * 100.0),
        "stdev_return_pct": float(np.std(rets, ddof=1) * 100.0) if len(rets) > 1 else 0.0,
        "cohort_max_drawdown_pct": cohort_mdd,
        "turnover_still_top10": int(ok["still_top10"].sum()) if "still_top10" in ok else 0,
        "years": years,
        "spy_return_pct": spy_pct,
        "qqq_return_pct": qqq_tr * 100.0,
        "ew_excess_vs_spy_pct": ew_tr * 100.0 - spy_pct,
        "cw_excess_vs_spy_pct": cw_tr * 100.0 - spy_pct,
    }
    return per, summary, equity


# --------------------------------------------------------------------------- charts
def chart_bar_returns(per: pd.DataFrame, spy_pct: float, path: Path, title: str) -> None:
    fig, ax = plt.subplots(figsize=(11, 5.5))
    colors = {"active": "#2c7fb8", "delisted": "#d95f0e", "acquired": "#31a354", "missing": "#999999"}
    xs = np.arange(len(per))
    cols = [colors.get(str(s), "#999999") for s in per["status"]]
    ax.bar(xs, per["total_return_pct"].fillna(0), color=cols)
    ax.axhline(spy_pct, color="black", ls="--", lw=1.2, label="SPY %.1f%%" % spy_pct)
    ax.set_xticks(xs)
    ax.set_xticklabels(per["ticker"].tolist(), rotation=45, ha="right")
    ax.set_ylabel("Total return %")
    ax.set_title(title)
    ax.legend(loc="best")
    ax.grid(True, axis="y", alpha=0.3)
    fig.tight_layout()
    fig.savefig(path, dpi=140)
    plt.close(fig)


def chart_equity(equity: pd.DataFrame, benches: Dict[str, pd.Series], path: Path, title: str) -> None:
    fig, ax = plt.subplots(figsize=(11, 5.5))
    if not equity.empty:
        ax.plot(equity.index, equity["ew"], label="Cohort EW", lw=2)
        ax.plot(equity.index, equity["cw"], label="Cohort CW", lw=2)
    for name, s in benches.items():
        if s is not None and len(s):
            ax.plot(s.index, s.values, label=name, lw=1.3, alpha=0.85)
    ax.set_yscale("log")
    ax.set_title(title)
    ax.set_ylabel("Growth of $1 (log)")
    ax.legend(loc="best", fontsize=8)
    ax.grid(True, which="both", alpha=0.3)
    fig.tight_layout()
    fig.savefig(path, dpi=140)
    plt.close(fig)


def chart_rank_scatter(per: pd.DataFrame, path: Path, title: str) -> None:
    fig, ax = plt.subplots(figsize=(8, 5))
    ax.scatter(per["rank_at_start"], per["total_return_pct"], c="#2c7fb8", s=60)
    for _, r in per.iterrows():
        ax.annotate(str(r["ticker"]), (r["rank_at_start"], r["total_return_pct"]), fontsize=8, xytext=(4, 4), textcoords="offset points")
    ax.set_xlabel("Rank at start")
    ax.set_ylabel("Total return %")
    ax.set_title(title)
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(path, dpi=140)
    plt.close(fig)


def chart_overlap_dist(ov: pd.DataFrame, path: Path, title: str) -> None:
    fig, ax = plt.subplots(figsize=(11, 5.5))
    if ov.empty:
        ax.text(0.5, 0.5, "no data", ha="center")
    else:
        years = sorted(ov["start_year"].unique())
        data = [ov.loc[ov["start_year"] == y, "ew_excess_vs_spy_pct"].dropna().values for y in years]
        ax.boxplot(data, labels=years, showfliers=True)
        ax.axhline(0, color="black", lw=1)
    ax.set_xlabel("Cohort start year")
    ax.set_ylabel("EW excess vs SPY (pp)")
    ax.set_title(title)
    ax.tick_params(axis="x", rotation=45)
    fig.tight_layout()
    fig.savefig(path, dpi=140)
    plt.close(fig)


def chart_winner_concentration(per: pd.DataFrame, path: Path, title: str) -> None:
    fig, ax = plt.subplots(figsize=(8, 5))
    ok = per.dropna(subset=["total_return_pct"]).sort_values("total_return_pct", ascending=False)
    gains = np.maximum(ok["total_return_pct"].values, 0.0)
    if gains.sum() <= 0:
        ax.text(0.5, 0.5, "no positive gains", ha="center", transform=ax.transAxes)
    else:
        share = np.cumsum(gains) / gains.sum()
        ax.plot(np.arange(1, len(share) + 1), share * 100.0, marker="o")
        ax.set_ylim(0, 105)
    ax.set_xlabel("Number of stocks (best-first)")
    ax.set_ylabel("Cumulative share of positive gains %")
    ax.set_title(title)
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(path, dpi=140)
    plt.close(fig)


# --------------------------------------------------------------------------- orchestration
def ensure_prices(tickers: Sequence[str], stores: Dict[str, Optional[pd.DataFrame]], start: str = "2005-01-01") -> None:
    for i, tk in enumerate(tickers):
        if tk in stores:
            continue
        try:
            stores[tk] = load_yahoo_daily(tk, start=start)
            if (i + 1) % 10 == 0:
                _progress("prices loaded %d/%d" % (i + 1, len(tickers)))
        except Exception as exc:
            _progress("price FAIL %s: %s" % (tk, exc))
            stores[tk] = None


def today_rank_map(rankings: Dict[int, pd.DataFrame], stores: Dict[str, Optional[pd.DataFrame]], asof: pd.Timestamp) -> Dict[str, int]:
    y, vint = nearest_vintage(rankings, asof)
    uni = price_scaled_universe(vint, pd.Timestamp("%d-01-01" % y), asof, stores, tech_only=False)
    return {str(r["ticker"]): int(r["rank_at_start"]) for _, r in uni.iterrows()}


def write_summary_csv(summary: Dict[str, float], benches: Dict[str, float], path: Path) -> None:
    rows = [{"metric": k, "value": v} for k, v in summary.items()]
    for k, v in benches.items():
        rows.append({"metric": k, "value": v})
    pd.DataFrame(rows).to_csv(path, index=False)


def build_bench_equity(df: pd.DataFrame, entry: pd.Timestamp, exit: pd.Timestamp) -> pd.Series:
    sub = df[(df["date"] >= entry) & (df["date"] <= exit)].copy()
    if sub.empty:
        return pd.Series(dtype=float)
    s = sub.set_index("date")["adj_close"]
    # entry may be next day — normalize to first available
    return s / float(s.iloc[0])


def run_primary_mode(
    mode: str,
    horizon_years: int,
    n: int,
    rankings: Dict[int, pd.DataFrame],
    stores: Dict[str, Optional[pd.DataFrame]],
    cal: pd.DatetimeIndex,
    spy: pd.DataFrame,
    qqq: pd.DataFrame,
    rsp: pd.DataFrame,
    sector_etf: pd.DataFrame,
    today_ranks: Dict[str, int],
    out_dir: Path,
) -> Dict[str, object]:
    out_dir.mkdir(parents=True, exist_ok=True)
    charts = out_dir / "charts"
    charts.mkdir(parents=True, exist_ok=True)

    end = pd.Timestamp(cal[-1]).normalize()
    raw_start = end - pd.DateOffset(years=horizon_years)
    start_date = prior_trading_day(cal, raw_start)
    entry = next_open_date(cal, start_date)
    exit_date = end

    if mode == "C":
        season = ipo_seasoning_date(stores)
        start_date = prior_trading_day(cal, season)
        entry = next_open_date(cal, start_date)
        # 5y horizon from seasoning, capped at today
        exit_date = min(end, prior_trading_day(cal, entry + pd.DateOffset(years=5)))
        uni = ipo_2021_universe(stores, start_date)
        sector_name = "IPO_2021_no_sector_index"
    else:
        y, vint = nearest_vintage(rankings, start_date)
        uni = price_scaled_universe(
            vint,
            pd.Timestamp("%d-01-01" % y),
            start_date,
            stores,
            tech_only=(mode == "B"),
        )
        sector_name = "XLK"

    spy_tr = bench_return(spy, entry, exit_date)
    qqq_tr = bench_return(qqq, entry, exit_date)
    rsp_tr = bench_return(rsp, entry, exit_date)
    sec_tr = bench_return(sector_etf, entry, exit_date) if sector_etf is not None else float("nan")

    per, summary, equity = run_cohort(uni, n, stores, entry, exit_date, today_ranks, spy_tr, qqq_tr)
    per_path = out_dir / ("top%d_%dy.csv" % (n, horizon_years))
    per.to_csv(per_path, index=False)
    # Also publish Mode A primary tables at hub root with the requested names.
    if mode == "A" and n == 10:
        per.to_csv(OUT / ("top10_%dy.csv" % horizon_years), index=False)

    benches = {
        "bench_SPY_return_pct": spy_tr * 100.0,
        "bench_QQQ_return_pct": qqq_tr * 100.0,
        "bench_RSP_return_pct": rsp_tr * 100.0,
        "bench_%s_return_pct" % sector_name: sec_tr * 100.0 if np.isfinite(sec_tr) else float("nan"),
        "start_date": str(start_date.date()),
        "entry_date": str(entry.date()),
        "exit_date": str(exit_date.date()),
        "mode": mode,
        "n": n,
        "horizon_years": horizon_years,
        "return_type": "yahoo_adj_close_total_return_proxy",
    }
    write_summary_csv(summary, benches, out_dir / ("summary_%dy.csv" % horizon_years))
    if mode == "A" and n == 10:
        write_summary_csv(summary, benches, OUT / ("summary_%dy.csv" % horizon_years))

    # charts
    chart_bar_returns(
        per,
        spy_tr * 100.0,
        charts / ("bar_returns_%dy.png" % horizon_years),
        "Mode %s top-%d %dy total returns" % (mode, n, horizon_years),
    )
    be = {
        "SPY": build_bench_equity(spy, entry, exit_date),
        "QQQ": build_bench_equity(qqq, entry, exit_date),
    }
    chart_equity(equity, be, charts / ("equity_%dy.png" % horizon_years), "Mode %s cohort equity %dy" % (mode, horizon_years))
    chart_rank_scatter(per, charts / ("rank_vs_return_%dy.png" % horizon_years), "Mode %s rank vs return %dy" % (mode, horizon_years))
    chart_winner_concentration(per, charts / ("winner_concentration_%dy.png" % horizon_years), "Mode %s winner concentration %dy" % (mode, horizon_years))

    meta = {
        "mode": mode,
        "horizon_years": horizon_years,
        "start_date": str(start_date.date()),
        "entry_date": str(entry.date()),
        "exit_date": str(exit_date.date()),
        "summary": summary,
        "benches": benches,
        "per": per,
        "equity": equity,
    }
    _progress(
        "MODE %s %dy: EW %.1f%% (CAGR %.1f%%) vs SPY %.1f%% | still_top10=%s"
        % (
            mode,
            horizon_years,
            summary.get("ew_return_pct", float("nan")),
            summary.get("ew_cagr_pct", float("nan")),
            summary.get("spy_return_pct", float("nan")),
            summary.get("turnover_still_top10"),
        )
    )
    return meta


def run_robustness(
    rankings: Dict[int, pd.DataFrame],
    stores: Dict[str, Optional[pd.DataFrame]],
    cal: pd.DatetimeIndex,
    spy: pd.DataFrame,
    mode: str,
    horizon_years: int,
    ns: Sequence[int],
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    end = pd.Timestamp(cal[-1]).normalize()
    # Quarterly starts over past 20y, clipped to ranking coverage (TradeFomo ≥2010)
    # and price calendar, requiring a full horizon of subsequent history.
    latest_start = end - pd.DateOffset(years=horizon_years)
    earliest_rank = pd.Timestamp(min(rankings.keys()), 1, 1)
    earliest_cal = pd.Timestamp(cal[0]).normalize() + pd.Timedelta(days=5)
    q0 = max(earliest_rank, earliest_cal, latest_start - pd.DateOffset(years=20))
    q_starts = pd.date_range(start=q0, end=latest_start, freq="QS")
    rows = []
    sens = []
    for qs in q_starts:
        try:
            start_date = prior_trading_day(cal, qs)
            entry = next_open_date(cal, start_date)
        except RuntimeError:
            continue
        exit_target = entry + pd.DateOffset(years=horizon_years)
        if exit_target > end + pd.Timedelta(days=5):
            continue
        exit_date = prior_trading_day(cal, min(exit_target, end))
        y, vint = nearest_vintage(rankings, start_date)
        if pd.Timestamp("%d-01-01" % y) > start_date:
            continue
        uni = price_scaled_universe(
            vint,
            pd.Timestamp("%d-01-01" % y),
            start_date,
            stores,
            tech_only=(mode == "B"),
        )
        if uni.empty or len(uni) < min(ns):
            continue
        spy_tr = bench_return(spy, entry, exit_date)
        last_n10 = None
        for n in ns:
            if len(uni) < n:
                continue
            per, summary, _ = run_cohort(uni, n, stores, entry, exit_date, None, spy_tr, float("nan"))
            if not summary or summary.get("n", 0) <= 0:
                continue
            row = {
                "mode": mode,
                "horizon_years": horizon_years,
                "n": n,
                "start_date": str(start_date.date()),
                "start_year": int(start_date.year),
                "entry_date": str(entry.date()),
                "exit_date": str(exit_date.date()),
                "ew_return_pct": summary.get("ew_return_pct"),
                "cw_return_pct": summary.get("cw_return_pct"),
                "ew_excess_vs_spy_pct": summary.get("ew_excess_vs_spy_pct"),
                "cw_excess_vs_spy_pct": summary.get("cw_excess_vs_spy_pct"),
                "median_return_pct": summary.get("median_return_pct"),
                "hit_rate_beat_spy_pct": summary.get("hit_rate_beat_spy_pct"),
                "spy_return_pct": summary.get("spy_return_pct"),
            }
            if n == 10:
                rows.append(row)
                last_n10 = row
            sens.append(row)
        if last_n10 is not None:
            _progress(
                "robustness %s %dy start=%s EW_exSPY=%.1f"
                % (mode, horizon_years, start_date.date(), last_n10["ew_excess_vs_spy_pct"])
            )
    ov = pd.DataFrame(rows)
    sens_df = pd.DataFrame(sens)
    return ov, sens_df


def summarize_dist(ov: pd.DataFrame, col: str = "ew_excess_vs_spy_pct") -> Dict[str, float]:
    if ov is None or ov.empty or col not in ov.columns:
        return {}
    s = ov[col].dropna()
    if s.empty:
        return {}
    return {
        "mean": float(s.mean()),
        "median": float(s.median()),
        "p10": float(s.quantile(0.10)),
        "p90": float(s.quantile(0.90)),
        "n_cohorts": int(len(s)),
    }


def write_report(results: Dict[str, object], ov_stats: Dict[str, dict], path: Path) -> str:
    lines = []
    lines.append("# Large-cap cohort return study")
    lines.append("")
    lines.append("Point-in-time top-N by market cap, buy and hold, no rebalance. "
                 "Returns use Yahoo adjusted close (total-return proxy: dividends reinvested, splits adjusted).")
    lines.append("")
    lines.append("## Primary results")
    lines.append("")
    for key, meta in results.items():
        s = meta["summary"]
        b = meta["benches"]
        lines.append(
            "- **%s**: EW return **%.1f%%** (CAGR %.1f%%) vs SPY %.1f%% / QQQ %.1f%% / RSP %.1f%%; "
            "CW %.1f%%; median %.1f%%; hit-rate beat SPY %.0f%%; still in today's top10: %d/%d; "
            "best1 gain share %.0f%%, best3 %.0f%%."
            % (
                key,
                s.get("ew_return_pct", float("nan")),
                s.get("ew_cagr_pct", float("nan")),
                b.get("bench_SPY_return_pct", float("nan")),
                b.get("bench_QQQ_return_pct", float("nan")),
                b.get("bench_RSP_return_pct", float("nan")),
                s.get("cw_return_pct", float("nan")),
                s.get("median_return_pct", float("nan")),
                s.get("hit_rate_beat_spy_pct", float("nan")),
                s.get("turnover_still_top10", 0),
                s.get("n", 0),
                (s.get("contrib_best1_share") or 0) * 100,
                (s.get("contrib_best3_share") or 0) * 100,
            )
        )
    lines.append("")
    lines.append("## Did winners drive the average?")
    lines.append("")
    for key, meta in results.items():
        s = meta["summary"]
        lines.append(
            "- %s: best name contributed **%.0f%%** of cohort positive gains; best 3 contributed **%.0f%%**. "
            "Top-3 average return %.1f%% vs cohort EW %.1f%%."
            % (
                key,
                (s.get("contrib_best1_share") or 0) * 100,
                (s.get("contrib_best3_share") or 0) * 100,
                s.get("top3_avg_return_pct", float("nan")),
                s.get("ew_return_pct", float("nan")),
            )
        )
    lines.append("")
    lines.append("## Robustness (overlapping quarterly cohorts)")
    lines.append("")
    for k, st in ov_stats.items():
        if not st:
            continue
        lines.append(
            "- **%s** EW excess vs SPY: mean %.1f pp, median %.1f, p10 %.1f, p90 %.1f (n=%d cohorts)."
            % (k, st["mean"], st["median"], st["p10"], st["p90"], st["n_cohorts"])
        )
    lines.append("")
    lines.append("## Symbol / corporate-action mapping")
    lines.append("")
    for m in SYMBOL_HISTORY:
        lines.append("- %s → %s: %s" % (m["from"], m["to"], m["note"]))
    lines.append("- BRK.B → BRK-B for Yahoo chart download.")
    lines.append("- Delisted / acquired names: exited at last Yahoo adj-close (deal cash/stock terms not applied — Yahoo lacks reliable M&A settlement feeds).")
    lines.append("")
    lines.append("## Caveats")
    lines.append("")
    lines.append("- **Ranking source:** TradeFomo Jan-1 US market-cap rankings (2010+). Intra-year start dates "
                 "re-rank the prior vintage top-50 by price-scaled market caps (implied shares frozen at vintage). "
                 "This is not CRSP/Compustat point-in-time shares.")
    lines.append("- **Universe A** is TradeFomo's US-listed ranking panel (top ~50), not the exhaustive CRSP universe; "
                 "for N≤20 the mega-cap top ranks are typically recovered.")
    lines.append("- **Survivorship:** mega-cap top-10 cohorts rarely delist; Mode C (2021 IPOs) uses last print on "
                 "tape ends (e.g. DIDI/XM/HCP-type outcomes) and does not model deal consideration.")
    lines.append("- **Dividends:** Yahoo `adjclose` total-return proxy; not a formal index total-return methodology.")
    lines.append("- **Mode C** ranks a curated large 2021 IPO set at the first date all loadable names have ≥12 months "
                 "of trading; hold capped at today when 5y has not fully elapsed.")
    lines.append("- Research only — not investment advice.")
    lines.append("")
    text = "\n".join(lines) + "\n"
    path.write_text(text, encoding="utf-8")
    return text


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--skip-robustness", action="store_true")
    ap.add_argument("--n", type=int, default=10)
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    CACHE.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    run_id = begin_run(
        run_class="research_study",
        variant_slug="largecap_cohort_return_study",
        instrument="US_LARGECAP",
        hub_path=str(OUT.relative_to(REPO)),
        engine="pandas_pit_cohort",
    )
    try:
        _progress("=== largecap cohort return study start ===")
        years = list(range(2010, dt.datetime.now().year + 1))
        rankings = load_all_rankings(years)
        if not rankings:
            raise RuntimeError("no rankings loaded")

        # tickers to load
        tickers = set()
        for df in rankings.values():
            tickers.update(df["ticker"].astype(str).tolist())
        for meta in IPO_2021:
            tickers.add(meta["ticker"])
        for b in ["SPY", "QQQ", "RSP", "XLK"]:
            tickers.add(b)

        stores: Dict[str, Optional[pd.DataFrame]] = {}
        ensure_prices(sorted(tickers), stores)

        spy = stores["SPY"]
        qqq = stores["QQQ"]
        rsp = stores["RSP"]
        xlk = stores["XLK"]
        if spy is None:
            raise RuntimeError("SPY missing")
        cal = pd.DatetimeIndex(pd.to_datetime(spy["date"])).normalize().unique().sort_values()
        asof = pd.Timestamp(cal[-1]).normalize()
        today_ranks = today_rank_map(rankings, stores, asof)

        results: Dict[str, object] = {}
        # Mode A: 5y + 10y
        for hz in (5, 10):
            meta = run_primary_mode("A", hz, args.n, rankings, stores, cal, spy, qqq, rsp, xlk, today_ranks, OUT / "mode_A_all_us")
            results["A_%dy" % hz] = meta
        # Mode B
        for hz in (5, 10):
            meta = run_primary_mode("B", hz, args.n, rankings, stores, cal, spy, qqq, rsp, xlk, today_ranks, OUT / "mode_B_tech_saas")
            results["B_%dy" % hz] = meta
        # Mode C: 5y only
        # ensure IPO prices
        ensure_prices([m["ticker"] for m in IPO_2021], stores, start="2020-01-01")
        meta = run_primary_mode("C", 5, args.n, rankings, stores, cal, spy, qqq, rsp, xlk, today_ranks, OUT / "mode_C_2021_ipo")
        results["C_5y"] = meta

        ov_stats = {}
        if not args.skip_robustness:
            rob_dir = OUT / "robustness"
            rob_dir.mkdir(parents=True, exist_ok=True)
            for mode in ("A", "B"):
                for hz in (5, 10):
                    ov, sens = run_robustness(rankings, stores, cal, spy, mode, hz, ns=(5, 10, 20))
                    ov.to_csv(rob_dir / ("overlapping_%s_%dy_n10.csv" % (mode, hz)), index=False)
                    sens.to_csv(rob_dir / ("n_sensitivity_%s_%dy.csv" % (mode, hz)), index=False)
                    st = summarize_dist(ov, "ew_excess_vs_spy_pct")
                    ov_stats["%s_%dy_EW" % (mode, hz)] = st
                    st_cw = summarize_dist(ov, "cw_excess_vs_spy_pct")
                    ov_stats["%s_%dy_CW" % (mode, hz)] = st_cw
                    # N sensitivity summary
                    sens_sum = []
                    for n in (5, 10, 20):
                        sub = sens[sens["n"] == n]
                        sens_sum.append({"n": n, **summarize_dist(sub, "ew_excess_vs_spy_pct"), "weighting": "EW"})
                        sens_sum.append({"n": n, **summarize_dist(sub, "cw_excess_vs_spy_pct"), "weighting": "CW"})
                    pd.DataFrame(sens_sum).to_csv(rob_dir / ("n_sensitivity_summary_%s_%dy.csv" % (mode, hz)), index=False)
                    if not ov.empty:
                        chart_overlap_dist(
                            ov,
                            CHARTS / ("overlap_excess_%s_%dy.png" % (mode, hz)),
                            "Mode %s %dy overlapping EW excess vs SPY" % (mode, hz),
                        )
                        # also copy under mode folder
                        chart_overlap_dist(
                            ov,
                            (OUT / ("mode_%s_%s" % (mode, "all_us" if mode == "A" else "tech_saas")) / "charts" / ("overlap_excess_%dy.png" % hz)),
                            "Mode %s %dy overlapping EW excess vs SPY" % (mode, hz),
                        )

        report = write_report(results, ov_stats, OUT / "report.md")
        (OUT / "SYMBOL_MAP.md").write_text(
            "\n".join("- %s → %s: %s" % (m["from"], m["to"], m["note"]) for m in SYMBOL_HISTORY) + "\n",
            encoding="utf-8",
        )

        # EMAIL
        a5 = results["A_5y"]["summary"]
        a10 = results["A_10y"]["summary"]
        body_lines = [
            "Large-cap point-in-time cohort study complete",
            "Hub: %s" % OUT,
            "",
            "Mode A (US-listed top10) 5y: EW %.1f%% vs SPY %.1f%% (excess %+.1f pp); still top10 %d/%d"
            % (
                a5.get("ew_return_pct", float("nan")),
                a5.get("spy_return_pct", float("nan")),
                a5.get("ew_excess_vs_spy_pct", float("nan")),
                a5.get("turnover_still_top10", 0),
                a5.get("n", 0),
            ),
            "Mode A 10y: EW %.1f%% vs SPY %.1f%% (excess %+.1f pp)"
            % (
                a10.get("ew_return_pct", float("nan")),
                a10.get("spy_return_pct", float("nan")),
                a10.get("ew_excess_vs_spy_pct", float("nan")),
            ),
        ]
        if "B_5y" in results:
            b5 = results["B_5y"]["summary"]
            body_lines.append(
                "Mode B tech/SaaS 5y: EW %.1f%% vs SPY %.1f%%"
                % (b5.get("ew_return_pct", float("nan")), b5.get("spy_return_pct", float("nan")))
            )
        if "C_5y" in results:
            c5 = results["C_5y"]["summary"]
            body_lines.append(
                "Mode C 2021 IPO 5y: EW %.1f%% vs SPY %.1f%%; lose>50%% rate %.0f%%"
                % (
                    c5.get("ew_return_pct", float("nan")),
                    c5.get("spy_return_pct", float("nan")),
                    c5.get("hit_rate_lose_gt50_pct", float("nan")),
                )
            )
        for k, st in ov_stats.items():
            if st:
                body_lines.append(
                    "Robustness %s excess vs SPY: mean %.1f / median %.1f / p10 %.1f / p90 %.1f (n=%d)"
                    % (k, st["mean"], st["median"], st["p10"], st["p90"], st["n_cohorts"])
                )
        body_lines += ["", "See report.md for caveats (TradeFomo rankings, Yahoo adj-close TR proxy).", "Stance: research diagnostic — not a promotion."]
        email_body = "\n".join(body_lines) + "\n"
        (OUT / "EMAIL.txt").write_text(email_body, encoding="utf-8")
        (OUT / "RUN_COMPLETE.json").write_text(
            json.dumps(
                {
                    "ok": True,
                    "hub": str(OUT),
                    "results": {k: {"summary": v["summary"], "benches": v["benches"]} for k, v in results.items()},
                    "robustness": ov_stats,
                },
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )

        if args.email:
            send_email(subject="potions: largecap cohort return study complete", body=email_body)

        complete_run(
            run_id,
            net_usd=a5.get("ew_return_pct"),
            meta={
                "a5_ew": a5.get("ew_return_pct"),
                "a5_vs_spy": a5.get("ew_excess_vs_spy_pct"),
                "a10_ew": a10.get("ew_return_pct"),
            },
        )
        _progress("=== done ===")
        print(report)
        return 0
    except Exception as exc:
        tb = traceback.format_exc()
        _progress("FAIL: %s\n%s" % (exc, tb))
        (OUT / "EMAIL.txt").write_text("largecap cohort study FAILED\n\n%s\n" % tb, encoding="utf-8")
        try:
            send_email(subject="potions: largecap cohort return study FAILED", body=open(OUT / "EMAIL.txt").read())
        except Exception:
            pass
        fail_run(run_id, notes=str(exc))
        raise


if __name__ == "__main__":
    raise SystemExit(main())
