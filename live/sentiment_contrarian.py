"""Sentiment-contrarian overlay using breadth-thrust extremes as AAII/put-call proxy.

External AAII/CBOE feeds are often unavailable offline; we use panel breadth extremes
as a documented proxy and label clearly.

  python -m live.sentiment_contrarian --email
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
OUT = REPO / "live" / "state" / "sentiment_contrarian"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"


def breadth_sentiment(md, index: pd.DatetimeIndex) -> pd.DataFrame:
    px = md.close.reindex(index)
    ok = px.columns[px.notna().mean() > 0.7]
    px = px[ok]
    rets = px.pct_change()
    adv = (rets > 0).sum(axis=1)
    dec = (rets < 0).sum(axis=1)
    ratio = (adv / (adv + dec).replace(0, np.nan)).fillna(0.5)
    # 10d thrust
    thr = adv.rolling(10).sum() / (adv.rolling(10).sum() + dec.rolling(10).sum()).replace(0, np.nan)
    # "bullish extreme" = thr high; "bearish extreme" = thr low
    return pd.DataFrame({"adv_ratio": ratio, "thrust10": thr.fillna(0.5)}, index=index)


def run(*, quick: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    md = load_md(["SPY", "SHY"], OUT)
    start, end = window_bounds(md, quick=quick)
    progress(OUT, f"window {start.date()} -> {end.date()}")
    caveats = [
        "AAII / CBOE put-call not loaded (offline / rate limits).",
        "Proxy: panel advance thrust extremes — fade bullish thrust, buy after washout.",
    ]

    base = {
        "top1_raw": sim_topn(md, 1, str(start.date()), str(end.date()), "top1_raw").equity,
        "spy_bh": buy_hold_etf(md, "SPY", str(start.date()), str(end.date())),
    }
    cal = md.close.index[(md.close.index >= start) & (md.close.index <= end)]
    sent = breadth_sentiment(md, cal)
    sent.to_csv(OUT / "sentiment_proxy.csv")

    # contrarian regime: risk-off after extreme bullish thrust; risk-on after extreme bearish
    bull = sent["thrust10"] > 0.70
    bear = sent["thrust10"] < 0.35
    # fade: after bull, cut exposure for 10d; after bear, force risk-on 10d
    fade = pd.Series(1.0, index=sent.index)
    for i in range(len(sent)):
        if bool(bull.iloc[i]):
            fade.iloc[i : min(i + 10, len(fade))] = 0.5
        if bool(bear.iloc[i]):
            fade.iloc[i : min(i + 10, len(fade))] = 1.0
    fade = fade.shift(1).fillna(1.0)  # causal

    rows = []
    eqmap = {}
    for book, eq0 in base.items():
        if eq0 is None or (hasattr(eq0, "empty") and eq0.empty):
            continue
        eq = eq0.copy()
        eq["date"] = pd.to_datetime(eq["date"])
        eq.to_csv(EQDIR / f"{safe_slug(book)}.csv", index=False)
        eqmap[book] = eq
        m = metrics_from_equity(eq, START_CAPITAL)
        rows.append({"book": book, "variant": "raw", "cagr": m["cagr"], "mdd": m["mdd"], "calmar": m["calmar"],
                     "sharpe": m["sharpe"], "final": m["final"], "years": m["years"], "avg_exposure": 1.0})
        r = equity_to_returns(eq)
        r_cash = cash_returns(md, r.index)
        w = fade.reindex(r.index).fillna(1.0)
        r_ov = w * r + (1 - w) * r_cash
        eq_ov = returns_to_equity(r_ov, exposure=w)
        label = f"{book}__fade_thrust"
        eq_ov.to_csv(EQDIR / f"{safe_slug(label)}.csv", index=False)
        eqmap[label] = eq_ov
        mm = metrics_from_equity(eq_ov, START_CAPITAL)
        rows.append({"book": book, "variant": "fade_thrust", "cagr": mm["cagr"], "mdd": mm["mdd"], "calmar": mm["calmar"],
                     "sharpe": mm["sharpe"], "final": mm["final"], "years": mm["years"], "avg_exposure": float(w.mean())})

    summary = pd.DataFrame(rows)
    summary.to_csv(OUT / "summary.csv", index=False)
    plot_equity_log(eqmap, CHARTS / "equity.png", "Sentiment-contrarian proxy overlay")

    t1 = summary[summary["book"] == "top1_raw"]
    raw = t1[t1["variant"] == "raw"].iloc[0]
    fad = t1[t1["variant"] == "fade_thrust"].iloc[0]
    stance = (
        f"Fade-thrust Top1 Calmar {fmt_num(fad['calmar'])} vs raw {fmt_num(raw['calmar'])}; "
        f"MDD {fmt_pct(raw['mdd'])}→{fmt_pct(fad['mdd'])}. Proxy only until AAII/P/C wired."
    )
    window = f"{start.date()} -> {end.date()}"
    write_summary_md(
        OUT, "Sentiment contrarian (breadth proxy)",
        ["Thrust from panel advances; fade applied with 1-day lag.", "Bullish extreme → 50% exposure 10d; washout → full exposure."],
        window, summary, stance, caveats, extra_cols=["avg_exposure"],
    )
    body = f"sentiment_contrarian\n{window}\n\n{summary.to_string(index=False)}\n\nStance: {stance}\n"
    html = html_table("Sentiment contrarian", "live/state/sentiment_contrarian/", window, summary, stance,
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
        finish_run(out=OUT, variant_slug="sentiment_contrarian", subject="potions: sentiment contrarian — research",
                   summary=payload["summary"], body=payload["body"], html=payload["html"],
                   findings=payload["findings"], email=email, to=args.to, charts=[CHARTS / "equity.png"])
    except Exception:
        progress(OUT, traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
