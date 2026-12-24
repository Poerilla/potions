"""Post-earnings-announcement drift via gap-up proxy (exploratory; earnings API optional).

Without reliable PIT earnings surprise, use top-decile overnight/open gaps as PEAD proxy
and compare CAR over 20/60 sessions vs matched non-event days.

  python -m live.pead_earnings_drift --email
"""

from __future__ import annotations

import argparse
import traceback
from pathlib import Path
from typing import Dict, List

import numpy as np
import pandas as pd

from ._equity_gap_common import (
    START_CAPITAL,
    buy_hold_etf,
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
    univ_sp500,
    window_bounds,
    write_summary_md,
)

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "pead_earnings_drift"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"


def event_study(md, tickers: List[str], start, end, *, hold: int, top_q: float = 0.9) -> Dict:
    px = md.close[tickers].loc[start:end]
    # gap proxy: close-to-close return extreme as event (no true open) — use 1d return top decile
    rets = px.pct_change()
    events = []
    for tk in tickers:
        r = rets[tk].dropna()
        if len(r) < 100:
            continue
        thr = float(r.quantile(top_q))
        for dt, val in r[r >= thr].items():
            if dt < start or dt > end:
                continue
            # forward hold return from next day
            idx = px.index.get_indexer([dt], method="pad")[0]
            if idx < 0 or idx + 1 + hold >= len(px.index):
                continue
            entry = px.index[idx + 1]
            exit_ = px.index[min(idx + 1 + hold, len(px.index) - 1)]
            p0 = px.at[entry, tk]
            p1 = px.at[exit_, tk]
            if np.isfinite(p0) and np.isfinite(p1) and p0 > 0:
                events.append({"ticker": tk, "event": dt, "entry": entry, "exit": exit_, "gap": float(val), "ret": float(p1 / p0 - 1.0), "hold": hold})

    ev = pd.DataFrame(events)
    # matched non-events: random same tickers
    rng = np.random.default_rng(0)
    null = []
    if len(ev):
        for _ in range(min(len(ev), 2000)):
            tk = tickers[int(rng.integers(0, len(tickers)))]
            if tk not in px.columns:
                continue
            s = px[tk].dropna()
            if len(s) < hold + 5:
                continue
            i = int(rng.integers(0, len(s) - hold - 1))
            p0, p1 = float(s.iloc[i]), float(s.iloc[i + hold])
            if p0 > 0:
                null.append({"ret": p1 / p0 - 1.0})
    null = pd.DataFrame(null)
    return {"events": ev, "null": null}


def run_portfolio(md, events: pd.DataFrame, start, end, *, max_pos: int = 20) -> pd.DataFrame:
    """Equal-risk hold of event entries until exit date."""
    cal = md.close.index[(md.close.index >= start) & (md.close.index <= end)]
    if events is None or events.empty:
        return pd.DataFrame({"date": cal, "equity": START_CAPITAL})
    events = events.sort_values("entry")
    cash = float(START_CAPITAL)
    pos = []  # {tk, sh, exit}
    eq_rows = []
    ei = 0
    ev_list = events.to_dict("records")
    for dt in cal:
        # exits
        keep = []
        for p in pos:
            if dt >= p["exit"]:
                px = md.close.at[dt, p["tk"]] if p["tk"] in md.close.columns else np.nan
                if np.isfinite(px):
                    cash += p["sh"] * float(px)
            else:
                keep.append(p)
        pos = keep
        # entries
        while ei < len(ev_list) and ev_list[ei]["entry"] <= dt:
            if ev_list[ei]["entry"] == dt and len(pos) < max_pos:
                tk = ev_list[ei]["ticker"]
                px = md.close.at[dt, tk] if tk in md.close.columns else np.nan
                if np.isfinite(px) and px > 0 and cash > 0:
                    notional = cash / max(max_pos - len(pos), 1)
                    sh = notional / float(px)
                    cash -= notional
                    pos.append({"tk": tk, "sh": sh, "exit": ev_list[ei]["exit"]})
            ei += 1
        inv = 0.0
        for p in pos:
            px = md.close.at[dt, p["tk"]] if p["tk"] in md.close.columns else np.nan
            if np.isfinite(px):
                inv += p["sh"] * float(px)
        eq_rows.append({"date": dt, "equity": cash + inv, "n_pos": len(pos)})
    return pd.DataFrame(eq_rows)


def run(*, quick: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    md = load_md(["SPY"], OUT)
    start, end = window_bounds(md, quick=quick)
    progress(OUT, f"window {start.date()} -> {end.date()}")
    caveats = [
        "No PIT earnings-surprise feed — using top-decile 1d return gaps as PEAD *proxy*.",
        "Exploratory only; not a substitute for true PEAD with SUE.",
    ]

    members = sorted(univ_sp500(md)(int(start.year) + 1, start))
    dens = [(t, float(md.close[t].notna().mean())) for t in members if t in md.close.columns]
    dens.sort(key=lambda x: -x[1])
    tickers = [t for t, d in dens[: (40 if quick else 100)] if d > 0.85]

    rows = []
    eqmap = {}
    for hold in ([20] if quick else [20, 60]):
        progress(OUT, f"event study hold={hold}")
        es = event_study(md, tickers, start, end, hold=hold)
        es["events"].to_csv(OUT / f"events_h{hold}.csv", index=False)
        mean_ev = float(es["events"]["ret"].mean()) if len(es["events"]) else np.nan
        mean_null = float(es["null"]["ret"].mean()) if len(es["null"]) else np.nan
        eq = run_portfolio(md, es["events"], start, end)
        eq.to_csv(EQDIR / f"pead_proxy_h{hold}.csv", index=False)
        eqmap[f"pead_h{hold}"] = eq
        m = metrics_from_equity(eq, START_CAPITAL)
        rows.append({"book": f"pead_proxy_h{hold}", "variant": f"gap_topdecile_h{hold}", "cagr": m["cagr"], "mdd": m["mdd"],
                     "calmar": m["calmar"], "sharpe": m["sharpe"], "final": m["final"], "years": m["years"],
                     "mean_event_ret": mean_ev, "mean_null_ret": mean_null, "n_events": len(es["events"])})

    spy = buy_hold_etf(md, "SPY", str(start.date()), str(end.date()))
    if not spy.empty:
        eqmap["spy_bh"] = spy
        spy.to_csv(EQDIR / "spy_bh.csv", index=False)
        ms = metrics_from_equity(spy, START_CAPITAL)
        rows.append({"book": "spy_bh", "variant": "bh", "cagr": ms["cagr"], "mdd": ms["mdd"], "calmar": ms["calmar"],
                     "sharpe": ms["sharpe"], "final": ms["final"], "years": ms["years"],
                     "mean_event_ret": np.nan, "mean_null_ret": np.nan, "n_events": 0})

    summary = pd.DataFrame(rows)
    summary.to_csv(OUT / "summary.csv", index=False)
    plot_equity_log(eqmap, CHARTS / "equity.png", "PEAD proxy portfolios")

    r0 = summary.iloc[0]
    stance = (
        f"Gap-proxy PEAD mean event {fmt_pct(r0.get('mean_event_ret'))} vs null {fmt_pct(r0.get('mean_null_ret'))}; "
        f"book CAGR {fmt_pct(r0['cagr'])}. Needs true SUE feed before any promotion."
    )
    window = f"{start.date()} -> {end.date()}"
    write_summary_md(
        OUT, "PEAD earnings drift (gap proxy)",
        ["Events = top-decile 1d returns; enter next session; hold N days.", "Null = random matched holds."],
        window, summary, stance, caveats, extra_cols=["mean_event_ret", "mean_null_ret", "n_events"],
    )
    body = f"pead_earnings_drift\n{window}\n\n{summary.to_string(index=False)}\n\nStance: {stance}\n"
    html = html_table("PEAD proxy", "live/state/pead_earnings_drift/", window, summary, stance,
                      ["book", "variant", "cagr", "mdd", "mean_event_ret", "mean_null_ret", "n_events"])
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
        finish_run(out=OUT, variant_slug="pead_earnings_drift", subject="potions: PEAD gap proxy — research",
                   summary=payload["summary"], body=payload["body"], html=payload["html"],
                   findings=payload["findings"], email=email, to=args.to, charts=[CHARTS / "equity.png"])
    except Exception:
        progress(OUT, traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
