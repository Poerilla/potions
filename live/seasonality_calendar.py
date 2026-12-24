"""Equity seasonality / calendar overlays + overnight decomposition.

  python -m live.seasonality_calendar --email
"""

from __future__ import annotations

import argparse
import traceback
from pathlib import Path
from typing import Dict

import numpy as np
import pandas as pd

from ._equity_gap_common import (
    START_CAPITAL,
    buy_hold_etf,
    cash_returns,
    equity_to_returns,
    ensure_etf,
    finish_run,
    fmt_num,
    fmt_pct,
    html_table,
    load_md,
    metrics_from_equity,
    plot_equity_log,
    progress,
    returns_to_equity,
    safe_slug,
    sim_topn,
    window_bounds,
    write_summary_md,
)

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "seasonality_calendar"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"


def calendar_masks(index: pd.DatetimeIndex) -> Dict[str, pd.Series]:
    """Causal masks: exposure decided from calendar date known at open (shift not needed for month/dow)."""
    idx = pd.DatetimeIndex(index)
    month = idx.month
    # Halloween: Nov-Apr risk-on
    halloween = pd.Series(((month >= 11) | (month <= 4)).astype(float), index=idx)
    # Turn of month: last trading day of month + first 3 of next
    # build from session list
    tom = pd.Series(0.0, index=idx)
    by_m = pd.Series(np.arange(len(idx)), index=idx).groupby([idx.year, idx.month])
    for _, pos in by_m:
        positions = pos.values
        # last of month
        tom.iloc[positions[-1]] = 1.0
        # first 3
        for j in positions[:3]:
            tom.iloc[j] = 1.0
    # Day of week: Mon=0 .. Fri=4 — historically weekends gap accrues to Mon; also test Fri
    dow = pd.Series(idx.dayofweek, index=idx)
    masks = {
        "halloween": halloween,
        "turn_of_month": tom,
        "mon_only": (dow == 0).astype(float),
        "fri_only": (dow == 4).astype(float),
        "tue_thu": dow.isin([1, 2, 3]).astype(float),
    }
    return masks


def overnight_vs_intraday(md, symbol: str, start, end) -> pd.DataFrame:
    """Requires open+close. Engine open ≈ prior close, so overnight ≈ 0 by construction on panel.
    Prefer ETF with true open from cache/yfinance if available."""
    ensure_etf(md, symbol)
    # try to get true OHLC via yfinance cached
    s_close = md.etf.get(symbol, md.close[symbol]).dropna()
    s_close = s_close.loc[start:end]
    # With panel open=prior close, overnight return is ~0; report that caveat and use close-to-close vs "fake" open.
    # Better: download real open once
    from ._equity_gap_common import download_yf_series, series_from_csv, REPO

    o = None
    for p in (REPO / "live" / "state").glob(f"**/cache/{symbol}_ohlc.csv"):
        try:
            df = pd.read_csv(p, parse_dates=["date"]).set_index("date").sort_index()
            if "open" in df.columns and "close" in df.columns:
                o = df
                break
        except Exception:
            pass
    if o is None:
        try:
            import yfinance as yf

            raw = yf.download(symbol, start="2010-01-01", progress=False, auto_adjust=True)
            if raw is not None and len(raw):
                o = raw.rename(columns=str.lower)
                o.index = pd.to_datetime(o.index)
                cache = OUT / "cache"
                cache.mkdir(parents=True, exist_ok=True)
                o.reset_index().rename(columns={"index": "date", "Date": "date"}).to_csv(cache / f"{symbol}_ohlc.csv", index=False)
        except Exception:
            o = None
    if o is None or "open" not in [c.lower() for c in o.columns]:
        # fallback: overnight=0 artifact
        r = s_close.pct_change().fillna(0.0)
        return pd.DataFrame({"close_to_close": r, "overnight": 0.0, "intraday": r}, index=s_close.index)

    cols = {c.lower(): c for c in o.columns}
    op = o[cols["open"]].astype(float)
    cl = o[cols["close"]].astype(float)
    op, cl = op.align(cl, join="inner")
    op = op.loc[start:end]
    cl = cl.loc[start:end]
    overnight = (op / cl.shift(1) - 1.0).fillna(0.0)
    intraday = (cl / op - 1.0).fillna(0.0)
    ctc = (cl / cl.shift(1) - 1.0).fillna(0.0)
    return pd.DataFrame({"close_to_close": ctc, "overnight": overnight, "intraday": intraday})


def run(*, quick: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    md = load_md(["SPY", "QQQ", "SHY"], OUT)
    start, end = window_bounds(md, quick=quick)
    progress(OUT, f"window {start.date()} -> {end.date()}")

    base = {}
    for n, name in ((1, "top1_raw"),):
        base[name] = sim_topn(md, n, str(start.date()), str(end.date()), name).equity
    for sym in ("SPY", "QQQ"):
        eq = buy_hold_etf(md, sym, str(start.date()), str(end.date()))
        if not eq.empty:
            base[f"{sym.lower()}_bh"] = eq

    rows = []
    eqmap = {}
    null_rows = []
    for book, eq0 in base.items():
        eq = eq0.copy()
        eq["date"] = pd.to_datetime(eq["date"])
        eq.to_csv(EQDIR / f"{safe_slug(book)}.csv", index=False)
        eqmap[book] = eq
        m = metrics_from_equity(eq, START_CAPITAL)
        rows.append({"book": book, "variant": "raw", "cagr": m["cagr"], "mdd": m["mdd"], "calmar": m["calmar"],
                     "sharpe": m["sharpe"], "final": m["final"], "years": m["years"], "avg_exposure": 1.0})
        r_strat = equity_to_returns(eq)
        r_cash = cash_returns(md, r_strat.index)
        masks = calendar_masks(r_strat.index)
        for vname, mask in masks.items():
            # exposure known at session start from calendar → apply same day
            r_ov = mask * r_strat + (1.0 - mask) * r_cash
            eq_ov = returns_to_equity(r_ov, exposure=mask)
            label = f"{book}__{vname}"
            eq_ov.to_csv(EQDIR / f"{safe_slug(label)}.csv", index=False)
            eqmap[label] = eq_ov
            mm = metrics_from_equity(eq_ov, START_CAPITAL)
            rows.append({"book": book, "variant": vname, "cagr": mm["cagr"], "mdd": mm["mdd"], "calmar": mm["calmar"],
                         "sharpe": mm["sharpe"], "final": mm["final"], "years": mm["years"],
                         "avg_exposure": float(mask.mean())})
        # null: shuffle halloween months assignment by year permutation
        rng = np.random.default_rng(42)
        years = sorted(set(r_strat.index.year))
        perm = list(years)
        rng.shuffle(perm)
        ymap = dict(zip(years, perm))
        fake_month = pd.Series([ymap[y] % 12 + 1 for y in r_strat.index.year], index=r_strat.index)
        # crude null: risk-on when mapped month in halloween set
        null_mask = ((fake_month >= 11) | (fake_month <= 4)).astype(float)
        r_n = null_mask * r_strat + (1.0 - null_mask) * r_cash
        mn = metrics_from_equity(returns_to_equity(r_n), START_CAPITAL)
        null_rows.append({"book": book, "null": "shuffled_halloween", "cagr": mn["cagr"], "mdd": mn["mdd"], "calmar": mn["calmar"]})

    # overnight study for SPY
    caveats = []
    try:
        decomp = overnight_vs_intraday(md, "SPY", start, end)
        decomp.to_csv(OUT / "spy_overnight_intraday.csv")
        for col in ("close_to_close", "overnight", "intraday"):
            eq = returns_to_equity(decomp[col].fillna(0.0))
            m = metrics_from_equity(eq, START_CAPITAL)
            rows.append({"book": "spy_decomp", "variant": col, "cagr": m["cagr"], "mdd": m["mdd"], "calmar": m["calmar"],
                         "sharpe": m["sharpe"], "final": m["final"], "years": m["years"], "avg_exposure": 1.0})
    except Exception as exc:
        caveats.append(f"overnight decomp failed: {exc}")

    summary = pd.DataFrame(rows).sort_values(["book", "variant"]).reset_index(drop=True)
    summary.to_csv(OUT / "summary.csv", index=False)
    pd.DataFrame(null_rows).to_csv(OUT / "nulls.csv", index=False)
    plot_equity_log(
        {k: eqmap[k] for k in eqmap if k in ("spy_bh", "spy_bh__halloween", "spy_bh__turn_of_month", "top1_raw", "top1_raw__halloween")},
        CHARTS / "equity.png",
        "Seasonality overlays",
    )

    spy_h = summary[(summary["book"] == "spy_bh") & (summary["variant"] == "halloween")]
    spy_r = summary[(summary["book"] == "spy_bh") & (summary["variant"] == "raw")]
    stance = "Seasonality overlays change exposure/MDD; compare Halloween & turn-of-month vs shuffled nulls."
    if len(spy_h) and len(spy_r):
        stance = (
            f"SPY Halloween Calmar {fmt_num(spy_h.iloc[0]['calmar'])} vs raw {fmt_num(spy_r.iloc[0]['calmar'])}; "
            f"CAGR {fmt_pct(spy_h.iloc[0]['cagr'])} vs {fmt_pct(spy_r.iloc[0]['cagr'])}."
        )
    window = f"{start.date()} -> {end.date()}"
    write_summary_md(
        OUT, "Seasonality / calendar",
        ["Calendar masks use known session dates (no price lookahead).", "Null: year-shuffled Halloween months."],
        window, summary, stance, caveats, extra_cols=["avg_exposure"],
    )
    body = f"seasonality_calendar\n{window}\n\n{summary.to_string(index=False)}\n\nStance: {stance}\n"
    html = html_table("Seasonality", "live/state/seasonality_calendar/", window, summary, stance,
                      ["book", "variant", "cagr", "mdd", "calmar", "avg_exposure", "final"])
    return {"summary": summary, "body": body, "html": html, "findings": {"stance": stance, "caveats": caveats}}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    ap.add_argument("--quick", action="store_true")
    args = ap.parse_args()
    email = (args.email or not args.no_email) and not args.no_email
    try:
        payload = run(quick=args.quick)
        finish_run(out=OUT, variant_slug="seasonality_calendar", subject="potions: seasonality calendar — research",
                   summary=payload["summary"], body=payload["body"], html=payload["html"],
                   findings=payload["findings"], email=email, to=args.to, charts=[CHARTS / "equity.png"])
    except Exception:
        progress(OUT, traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
