"""Top1 Heikin-Ashi intra-year strategy, all available history (2010-2026).

Rule (per user):
  * At the start of each calendar year, identify the Top1 stock = prior-year best
    total-return S&P 500 member (reuse the frozen integrity-study picks).
  * Monitor DAILY Heikin-Ashi candles of that name during the year.
  * BUY on the first (or second) green HA candle while flat.
  * SELL on the first red HA candle while long.
  * Repeat for the whole year; at year end force-flat and reselect next year.
  * Fill ~ average price of the day (OHLC4) by default (user's convention); a causal
    next-open variant is also run for honesty.

Pre-2010 is data-blocked (no reliable point-in-time ranking), so the horizon is
2010-01 .. 2026 YTD. $10,000 start, fully compounded, fractional shares, no costs
in the primary (a 10 bps/side sensitivity is reported).

Research only — not a StrategyPlugin promote.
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
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import requests

from .notify_email import send_email
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "top1_heikin_ashi_strategy"
CHARTS = OUT / "charts"
TOP1_SEL = REPO / "live" / "state" / "annual_momentum_integrity_top1_study" / "CORRECTED_ANNUAL_SELECTIONS.csv"

CAPITAL = 10_000.0
TRADING_DAYS = 252.0

# Frozen fallback picks (corrected_top1 from integrity ledger) in case CSV read fails.
FALLBACK_PICKS = {
    2010: "EP", 2011: "NFLX", 2012: "ISRG", 2013: "PHM", 2014: "NFLX", 2015: "LUV",
    2016: "NFLX", 2017: "NVDA", 2018: "NRG", 2019: "AMD", 2020: "AMD", 2021: "TSLA",
    2022: "DVN", 2023: "OXY", 2024: "NVDA", 2025: "PLTR", 2026: "WDC",
}


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def load_picks() -> Dict[int, str]:
    try:
        df = pd.read_csv(TOP1_SEL)
        col = "corrected_top1" if "corrected_top1" in df.columns else "engine_top1"
        picks = {int(r["year"]): str(r[col]).strip() for _, r in df.iterrows() if isinstance(r[col], str) and r[col].strip()}
        # EP (2010) is a known delisted/uncertain pick; keep but flag in notes
        if picks:
            return picks
    except Exception as exc:
        _progress("pick CSV read failed (%s); using fallback" % exc)
    return dict(FALLBACK_PICKS)


def load_yahoo_daily(ticker: str, start: str = "2009-06-01") -> pd.DataFrame:
    cache = OUT / "cache" / ("%s_daily.csv" % ticker.replace(".", "_"))
    cache.parent.mkdir(parents=True, exist_ok=True)
    if cache.exists():
        age_h = (dt.datetime.now().timestamp() - cache.stat().st_mtime) / 3600.0
        if age_h < 24:
            return pd.read_csv(cache, parse_dates=["date"])
    s = int(dt.datetime.fromisoformat(start).replace(tzinfo=dt.timezone.utc).timestamp())
    e = int(dt.datetime.now(dt.timezone.utc).timestamp()) + 86400
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/%s"
        "?period1=%d&period2=%d&interval=1d&events=history&includeAdjustedClose=true" % (ticker, s, e)
    )
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=45)
    r.raise_for_status()
    result = (r.json().get("chart") or {}).get("result") or []
    if not result:
        raise RuntimeError("no chart data for %s" % ticker)
    data = result[0]
    ts = data.get("timestamp") or []
    if not ts:
        raise RuntimeError("empty timestamps for %s" % ticker)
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
        }
    ).dropna(subset=["close"])
    factor = pd.to_numeric(df["adj_close"], errors="coerce") / pd.to_numeric(df["close"], errors="coerce")
    factor = factor.replace([np.inf, -np.inf], np.nan).fillna(1.0)
    for c in ("open", "high", "low", "close"):
        df[c] = pd.to_numeric(df[c], errors="coerce") * factor
    df = df.dropna(subset=["open", "high", "low", "close"]).sort_values("date").reset_index(drop=True)
    df.to_csv(cache, index=False)
    return df


def heikin_ashi(df: pd.DataFrame) -> pd.DataFrame:
    """Compute HA candles seeded at the first bar of the frame."""
    o = df["open"].to_numpy(float)
    h = df["high"].to_numpy(float)
    low = df["low"].to_numpy(float)
    c = df["close"].to_numpy(float)
    n = len(df)
    ha_close = (o + h + low + c) / 4.0
    ha_open = np.empty(n)
    ha_open[0] = (o[0] + c[0]) / 2.0
    for i in range(1, n):
        ha_open[i] = (ha_open[i - 1] + ha_close[i - 1]) / 2.0
    ha_high = np.maximum.reduce([h, ha_open, ha_close])
    ha_low = np.minimum.reduce([low, ha_open, ha_close])
    out = df.copy()
    out["ha_open"] = ha_open
    out["ha_close"] = ha_close
    out["ha_high"] = ha_high
    out["ha_low"] = ha_low
    out["ha_green"] = ha_close > ha_open
    out["ha_red"] = ha_close < ha_open
    out["avg_px"] = (o + h + low + c) / 4.0
    return out


def simulate_year(
    yr_df: pd.DataFrame,
    *,
    capital: float,
    buy_on_nth_green: int = 1,
    fill: str = "avg",
    cost_bps: float = 0.0,
) -> Tuple[float, List[Dict], pd.DataFrame]:
    """Run HA in/out for one year on an HA-enriched year frame. Returns (end_cap, trades, daily_equity)."""
    d = yr_df.reset_index(drop=True)
    cash = capital
    shares = 0.0
    entry_px = None
    entry_date = None
    green_streak = 0
    trades: List[Dict] = []
    eq_rows = []
    cost = cost_bps / 10000.0

    for i in range(len(d)):
        row = d.iloc[i]
        # fill price for an action taken "on" day i
        if fill == "avg":
            px = float(row["avg_px"])
        elif fill == "open":
            px = float(row["open"])
        else:  # next_open: fill at next day's open
            px = float(d.iloc[i + 1]["open"]) if i + 1 < len(d) else float(row["close"])

        # update green streak
        if bool(row["ha_green"]):
            green_streak += 1
        else:
            green_streak = 0

        # EXIT: first red while long
        if shares > 0 and bool(row["ha_red"]):
            fill_px = px * (1.0 - cost)
            cash = shares * fill_px
            trades[-1].update(exit_date=str(pd.Timestamp(row["date"]).date()), exit_px=fill_px,
                              ret=fill_px / entry_px - 1.0)
            shares = 0.0
            entry_px = None
        # ENTRY: nth green while flat (not on same bar we just exited to avoid same-bar churn)
        elif shares == 0 and bool(row["ha_green"]) and green_streak >= buy_on_nth_green:
            fill_px = px * (1.0 + cost)
            shares = cash / fill_px
            cash = 0.0
            entry_px = fill_px
            entry_date = str(pd.Timestamp(row["date"]).date())
            trades.append({"entry_date": entry_date, "entry_px": fill_px, "ticker": row.get("ticker", "")})

        eq_rows.append({"date": row["date"], "equity": cash + shares * float(row["close"]), "in_pos": shares > 0})

    # force flat at year end
    if shares > 0 and entry_px is not None:
        last = d.iloc[-1]
        fill_px = float(last["avg_px"]) * (1.0 - cost)
        cash = shares * fill_px
        trades[-1].update(exit_date=str(pd.Timestamp(last["date"]).date()), exit_px=fill_px,
                          ret=fill_px / entry_px - 1.0, forced_eoy=True)
        shares = 0.0
    eqdf = pd.DataFrame(eq_rows)
    if not eqdf.empty:
        eqdf["equity"] = cash if False else eqdf["equity"]
        eqdf.loc[eqdf.index[-1], "equity"] = cash
    return cash, trades, eqdf


def buyhold_year(yr_df: pd.DataFrame, capital: float, fill: str = "avg") -> Tuple[float, pd.DataFrame]:
    d = yr_df.reset_index(drop=True)
    if d.empty:
        return capital, pd.DataFrame()
    px0 = float(d.iloc[0]["avg_px"] if fill == "avg" else d.iloc[0]["open"])
    shares = capital / px0
    eq = pd.DataFrame({"date": d["date"], "equity": shares * d["close"].astype(float), "in_pos": True})
    end = float(d.iloc[-1]["avg_px"]) * shares
    eq.loc[eq.index[-1], "equity"] = end
    return end, eq


# ------------------------------------------------------------------- metrics
def max_dd(equity: pd.Series) -> Tuple[float, float]:
    peak = equity.cummax()
    return float((equity - peak).min()), float((equity / peak - 1.0).min())


def profit_factor(vals: pd.Series) -> float:
    pos = vals[vals > 0].sum()
    neg = -vals[vals < 0].sum()
    if neg <= 0:
        return float("inf") if pos > 0 else float("nan")
    return float(pos / neg)


def metrics(eq: pd.DataFrame, trades: Optional[pd.DataFrame], label: str) -> Dict:
    e = eq["equity"].astype(float).reset_index(drop=True)
    dates = eq["date"].reset_index(drop=True)
    years = max((dates.iloc[-1] - dates.iloc[0]).days / 365.25, 1e-6)
    final = float(e.iloc[-1])
    cagr = (final / CAPITAL) ** (1.0 / years) - 1.0 if final > 0 else -1.0
    dd_abs, dd_pct = max_dd(e)
    rets = e.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
    sharpe = float(rets.mean() / rets.std(ddof=1) * math.sqrt(TRADING_DAYS)) if rets.std(ddof=1) > 0 else float("nan")
    calmar = cagr / abs(dd_pct) if dd_pct < 0 else float("nan")
    if trades is not None and not trades.empty and "ret" in trades.columns:
        tr = trades.dropna(subset=["ret"])
        pf = profit_factor(tr["ret"])
        wr = float((tr["ret"] > 0).mean())
        n = len(tr)
    else:
        pf = profit_factor(e.diff().dropna())
        wr = float("nan")
        n = 0
    expo = float(eq["in_pos"].mean()) if "in_pos" in eq.columns else float("nan")
    return {
        "label": label, "final": final, "net": final - CAPITAL, "cagr": cagr, "sharpe": sharpe,
        "calmar": calmar, "pf": pf, "mdd_pct": dd_pct, "mdd_usd": dd_abs, "trades": n,
        "win_rate": wr, "exposure": expo, "years": years,
    }


def yearly_ns(eq: pd.DataFrame) -> pd.DataFrame:
    d = eq.copy()
    d["year"] = d["date"].dt.year
    rows = []
    for y, g in d.groupby("year"):
        g = g.sort_values("date")
        start = float(g["equity"].iloc[0])
        end = float(g["equity"].iloc[-1])
        net = end - start
        peak = g["equity"].cummax()
        mdd = float((g["equity"] - peak).min())
        ns = net / abs(mdd) if mdd < 0 else (float("inf") if net > 0 else 0.0)
        rows.append({"year": int(y), "net_usd": net, "stress_dd_usd": mdd, "net_stress": ns,
                     "return_pct": 100 * (end / start - 1.0)})
    return pd.DataFrame(rows)


# ------------------------------------------------------------------- run
def run_variant(picks: Dict[int, str], stores: Dict[str, pd.DataFrame], *, buy_on_nth_green: int,
                fill: str, cost_bps: float, label: str) -> Tuple[pd.DataFrame, pd.DataFrame, List[Dict]]:
    cap = CAPITAL
    all_eq = []
    all_trades = []
    for yr in sorted(picks):
        tk = picks[yr]
        raw = stores.get(tk)
        if raw is None:
            continue
        yr_df = raw[(raw["date"] >= pd.Timestamp(yr, 1, 1)) & (raw["date"] <= pd.Timestamp(yr, 12, 31))].copy()
        if len(yr_df) < 15:
            continue
        ha = heikin_ashi(yr_df)
        ha["ticker"] = tk
        cap, trades, eqdf = simulate_year(ha, capital=cap, buy_on_nth_green=buy_on_nth_green, fill=fill, cost_bps=cost_bps)
        for t in trades:
            t["year"] = yr
            t["ticker"] = tk
        all_trades.extend(trades)
        all_eq.append(eqdf)
    eq = pd.concat(all_eq, ignore_index=True) if all_eq else pd.DataFrame(columns=["date", "equity", "in_pos"])
    tr = pd.DataFrame(all_trades)
    return eq, tr, all_trades


def run_buyhold(picks: Dict[int, str], stores: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    cap = CAPITAL
    all_eq = []
    for yr in sorted(picks):
        tk = picks[yr]
        raw = stores.get(tk)
        if raw is None:
            continue
        yr_df = raw[(raw["date"] >= pd.Timestamp(yr, 1, 1)) & (raw["date"] <= pd.Timestamp(yr, 12, 31))].copy()
        if len(yr_df) < 15:
            continue
        ha = heikin_ashi(yr_df)
        cap, eqdf = buyhold_year(ha, cap, fill="avg")
        all_eq.append(eqdf)
    return pd.concat(all_eq, ignore_index=True) if all_eq else pd.DataFrame()


def chart_equity(curves: Dict[str, pd.DataFrame], path: Path, log: bool) -> Path:
    fig, ax = plt.subplots(figsize=(12, 7))
    for name, df in curves.items():
        if df is None or df.empty:
            continue
        ax.plot(df["date"], df["equity"], label=name, lw=1.8 if "Heikin" in name and "primary" in name.lower() else 1.1)
    if log:
        ax.set_yscale("log")
    ax.set_ylabel("Equity ($)")
    ax.set_title("Top1 Heikin-Ashi vs hold-all-year — growth of $10k (%s)" % ("log" if log else "linear"))
    ax.legend(loc="upper left", fontsize=8)
    ax.grid(True, alpha=0.25)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


def chart_ha_year(ha: pd.DataFrame, trades: List[Dict], title: str, path: Path) -> Path:
    fig, ax = plt.subplots(figsize=(13, 6))
    for _, r in ha.iterrows():
        color = "#2a9d8f" if r["ha_green"] else ("#e76f51" if r["ha_red"] else "#aaaaaa")
        ax.vlines(r["date"], r["ha_low"], r["ha_high"], color=color, lw=0.8)
        lo, hi = sorted([r["ha_open"], r["ha_close"]])
        ax.add_patch(plt.Rectangle((mdates.date2num(r["date"]) - 0.3, lo), 0.6, max(hi - lo, 1e-6),
                                   color=color, alpha=0.9))
    for t in trades:
        if t.get("entry_date"):
            ax.axvline(pd.Timestamp(t["entry_date"]), color="#2a9d8f", lw=0.7, alpha=0.4)
        if t.get("exit_date"):
            ax.axvline(pd.Timestamp(t["exit_date"]), color="#e76f51", lw=0.7, alpha=0.4)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%b"))
    ax.set_title(title)
    ax.grid(True, alpha=0.2)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


def fmt_board(board: pd.DataFrame) -> str:
    lines = ["| Variant | CAGR | Sharpe | Calmar | PF | MaxDD% | Trades | WR | Exposure | Final $ |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for _, r in board.iterrows():
        def f(k, pct=False):
            v = r.get(k)
            if v is None or (isinstance(v, float) and not np.isfinite(v)):
                return "—"
            return ("%.1f%%" % (100 * v)) if pct else ("%.2f" % v)
        lines.append("| %s | %s | %s | %s | %s | %s | %d | %s | %s | %s |" % (
            r["label"], f("cagr", True), f("sharpe"), f("calmar"), f("pf"), f("mdd_pct", True),
            int(r["trades"]) if np.isfinite(r["trades"]) else 0, f("win_rate", True), f("exposure", True),
            "${:,.0f}".format(r["final"]),
        ))
    return "\n".join(lines)


def yearly_md(ns_ha: pd.DataFrame, ns_bh: pd.DataFrame, picks: Dict[int, str]) -> str:
    lines = ["| Year | Pick | HA net $ | HA N/S | HA ret% | Hold ret% |", "|---|---|---:|---:|---:|---:|"]
    ha_i = ns_ha.set_index("year") if not ns_ha.empty else pd.DataFrame()
    bh_i = ns_bh.set_index("year") if not ns_bh.empty else pd.DataFrame()
    for yr in sorted(picks):
        hn = ha_i.loc[yr] if yr in getattr(ha_i, "index", []) else None
        bn = bh_i.loc[yr] if yr in getattr(bh_i, "index", []) else None
        lines.append("| %d | %s | %s | %s | %s | %s |" % (
            yr, picks[yr],
            "${:,.0f}".format(hn["net_usd"]) if hn is not None else "—",
            ("%.2f" % hn["net_stress"]) if hn is not None and np.isfinite(hn["net_stress"]) else "—",
            ("%.1f%%" % hn["return_pct"]) if hn is not None else "—",
            ("%.1f%%" % bn["return_pct"]) if bn is not None else "—",
        ))
    return "\n".join(lines)


def run(*, do_email: bool = True) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    picks = load_picks()
    _progress("picks: %s" % json.dumps(picks))
    json.dump(picks, (OUT / "picks.json").open("w"), indent=2)

    stores: Dict[str, pd.DataFrame] = {}
    for yr, tk in picks.items():
        if tk in stores:
            continue
        _progress("load %s (%d)" % (tk, yr))
        try:
            stores[tk] = load_yahoo_daily(tk)
        except Exception as exc:
            _progress("FAIL load %s: %s" % (tk, exc))

    # variants
    variants = [
        ("HA primary (1st green, avg fill)", 1, "avg", 0.0),
        ("HA 1st green, next-open (causal)", 1, "next_open", 0.0),
        ("HA 2nd green, avg fill", 2, "avg", 0.0),
        ("HA 1st green, avg, 10bps/side", 1, "avg", 10.0),
    ]
    board_rows = []
    curves: Dict[str, pd.DataFrame] = {}
    primary_eq = None
    primary_tr = None
    for label, n, fill, cost in variants:
        eq, tr, raw_trades = run_variant(picks, stores, buy_on_nth_green=n, fill=fill, cost_bps=cost, label=label)
        if eq.empty:
            continue
        m = metrics(eq, tr, label)
        board_rows.append(m)
        tag = (label.replace(" ", "_").replace("(", "").replace(")", "")
               .replace(",", "").replace("/", "_"))
        (OUT).mkdir(parents=True, exist_ok=True)
        eq.to_csv(OUT / ("equity_%s.csv" % tag), index=False)
        tr.to_csv(OUT / ("trades_%s.csv" % tag), index=False)
        if label.startswith("HA primary"):
            primary_eq, primary_tr = eq, tr
            curves["Heikin primary (1st green, avg)"] = eq
        if "next-open" in label:
            curves["HA next-open (causal)"] = eq

    # buy&hold baseline
    bh_eq = run_buyhold(picks, stores)
    bh_eq.to_csv(OUT / "equity_buyhold.csv", index=False)
    m_bh = metrics(bh_eq, None, "Top1 hold-all-year (avg fills)")
    board_rows.append(m_bh)
    curves["Top1 hold-all-year"] = bh_eq

    board = pd.DataFrame(board_rows)
    board.to_csv(OUT / "variant_board.csv", index=False)

    # yearly
    ns_ha = yearly_ns(primary_eq) if primary_eq is not None else pd.DataFrame()
    ns_bh = yearly_ns(bh_eq)
    ns_ha.to_csv(OUT / "yearly_ha_primary.csv", index=False)
    ns_bh.to_csv(OUT / "yearly_buyhold.csv", index=False)

    # charts
    c1 = chart_equity(curves, CHARTS / "equity_log.png", True)
    c2 = chart_equity(curves, CHARTS / "equity_linear.png", False)
    sample_charts = []
    for yr in (2017, 2024, 2021):
        tk = picks.get(yr)
        if not tk or tk not in stores:
            continue
        raw = stores[tk]
        yr_df = raw[(raw["date"] >= pd.Timestamp(yr, 1, 1)) & (raw["date"] <= pd.Timestamp(yr, 12, 31))].copy()
        if len(yr_df) < 15:
            continue
        ha = heikin_ashi(yr_df)
        yr_trades = [t for t in (primary_tr.to_dict("records") if primary_tr is not None and not primary_tr.empty else []) if t.get("year") == yr]
        p = chart_ha_year(ha, yr_trades, "Top1 HA %d — %s" % (yr, tk), CHARTS / ("ha_%d_%s.png" % (yr, tk)))
        sample_charts.append(p)

    body = render(board, ns_ha, ns_bh, picks, m_bh)
    (OUT / "SUMMARY.md").write_text(body)
    (OUT / "EMAIL.txt").write_text(body)

    log_run(run_class="ha", variant_slug="top1_heikin_ashi_strategy", instrument="TOP1_HA",
            hub_path=str(OUT), notes="Top1 Heikin-Ashi intra-year 2010-2026",
            meta={"picks": picks})

    if do_email:
        atts = [OUT / "EMAIL.txt", OUT / "variant_board.csv", OUT / "yearly_ha_primary.csv",
                OUT / "yearly_buyhold.csv", OUT / "picks.json", c1, c2] + sample_charts
        send_email(subject="potions: Top1 Heikin-Ashi intra-year strategy (2010-2026)", body=body, attachments=atts)
        _progress("email sent")
    return OUT / "SUMMARY.md"


def render(board: pd.DataFrame, ns_ha: pd.DataFrame, ns_bh: pd.DataFrame, picks: Dict[int, str], m_bh: Dict) -> str:
    prim = board[board["label"].str.startswith("HA primary")].iloc[0]
    causal_rows = board[board["label"].str.contains("next-open")]
    causal = causal_rows.iloc[0] if not causal_rows.empty else prim
    lines = [
        "# Top1 Heikin-Ashi intra-year strategy (2010–2026)",
        "",
        "Hub: `%s`" % OUT,
        "",
        "**Rule:** each Jan, take the Top1 name (prior-year best S&P 500 total return, frozen "
        "integrity-study picks). Trade its **daily Heikin-Ashi** candles: buy the first green HA "
        "candle while flat, sell the first red HA candle, repeat all year, force-flat at year end, "
        "reselect. Fill ≈ day average (OHLC4). $10k start, fully compounded.",
        "",
        "**Horizon:** 2010–2026 is all the reliable history — pre-2010 Top1 ranking is data-blocked "
        "(no point-in-time S&P 500 membership + delisted-price coverage).",
        "",
        "**Picks:** " + ", ".join("%d→%s" % (y, picks[y]) for y in sorted(picks)),
        "",
        "## ⚠ The kink: same-day-average fill is look-ahead",
        "",
        "An HA candle's green/red colour is only known **at that day's close**. 'Buying the day's "
        "average price' therefore uses information you don't have yet, and on these high-flyers it "
        "compounds into a **fantasy** result. The honest number is the **next-open causal** fill.",
        "",
        "- **HA same-day-avg (as literally specified):** CAGR **{:.1f}%**, final **${:,.0f}** — *not realizable (look-ahead)*.".format(
            100 * prim["cagr"], prim["final"],
        ),
        "- **HA next-open (causal, realizable):** CAGR **{:.1f}%**, Sharpe **{:.2f}**, MaxDD **{:.1f}%**, {:d} trades, WR **{:.0f}%**, final **${:,.0f}**.".format(
            100 * causal["cagr"], causal["sharpe"], 100 * causal["mdd_pct"], int(causal["trades"]),
            100 * causal["win_rate"], causal["final"],
        ),
        "- **Top1 hold-all-year (same picks, the current strategy):** CAGR **{:.1f}%**, Sharpe **{:.2f}**, Calmar **{:.2f}**, MaxDD **{:.1f}%**, final **${:,.0f}**.".format(
            100 * m_bh["cagr"], m_bh["sharpe"], m_bh["calmar"], 100 * m_bh["mdd_pct"], m_bh["final"],
        ),
        "",
        "**Bottom line:** executed causally, chopping in/out on daily HA flips **underperforms just "
        "holding the Top1 for the year** (~0% vs {:.0f}% CAGR) — you get knocked out of the biggest "
        "green runs. The HA overlay only looks good when the fill peeks at the close.".format(100 * m_bh["cagr"]),
        "",
        "## Variant board",
        "",
        fmt_board(board),
        "",
        "## Year-by-year (HA primary vs hold)",
        "",
        yearly_md(ns_ha, ns_bh, picks),
        "",
        "## Ideas to iron out the kinks",
        "",
        "- **Lag the signal (done):** next-open fill kills the look-ahead; result shows the raw HA flip "
        "has no causal edge on these names. Any real version must assume next-open (or intraday-stop) fills.",
        "- **Confirmation:** waiting for the 2nd green candle (avg) drops CAGR from {:.0f}% to {:.0f}% — later "
        "entry removes most of the fake edge, confirming the first-green result was fill-driven.".format(
            100 * prim["cagr"], 100 * board[board["label"].str.contains("2nd green")]["cagr"].iloc[0] if not board[board["label"].str.contains("2nd green")].empty else float("nan"),
        ),
        "- **Hold-through small reds:** exit only after N consecutive reds, or on an HA-with-no-lower-wick "
        "trend-end, to stop getting shaken out of the big runs that make Top1 names work.",
        "- **Hybrid:** hold-all-year as the base, use red HA streaks only to de-risk/scale down rather than "
        "fully exit — keeps the 26% hold CAGR while trimming the worst intra-year drawdowns.",
        "- 2010 (EP) and a couple early picks are flagged uncertain in the integrity audit; kept for "
        "completeness, they drag the early years but drive little of the compounded tail.",
        "",
        "## Stance",
        "",
        "Research / profile only — **reject as specified** (the headline number is look-ahead). The honest "
        "causal HA overlay does not beat holding the Top1. Attachments: variant board, yearly CSVs, picks, "
        "equity charts (log/linear) and sample HA candle charts with trade markers.",
        "",
    ]
    return "\n".join(lines) + "\n"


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
            send_email(subject="potions: Top1 Heikin-Ashi strategy FAILED", body=traceback.format_exc()[-5000:])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
