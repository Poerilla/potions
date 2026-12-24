"""52-week-high / Weinstein Stage-2 / Darvas-box annual selection study.

  python -m live.high52w_stage_breakout --email
"""

from __future__ import annotations

import argparse
import traceback
from pathlib import Path
from typing import Dict, List, Set, Tuple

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
    safe_slug,
    simulate_annual,
    univ_sp500,
    window_bounds,
    write_summary_md,
)

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "high52w_stage_breakout"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"


def _z(s: pd.Series) -> pd.Series:
    mu, sd = s.mean(), s.std()
    if not np.isfinite(sd) or sd == 0:
        return pd.Series(0.0, index=s.index)
    return (s - mu) / sd


def make_stage2_select(md, n: int, mode: str = "stage2"):
    """PIT selection at asof using only prices <= asof."""
    ufn = univ_sp500(md)

    def fn(year: int, asof: pd.Timestamp) -> Tuple[List[str], str]:
        members = ufn(year, asof)
        hist = md.close.loc[:asof]
        rows = []
        for t in members:
            if t not in hist.columns:
                continue
            s = hist[t].dropna()
            if len(s) < 260:
                continue
            px = float(s.iloc[-1])
            if not np.isfinite(px) or px <= 0:
                continue
            hi52 = float(s.iloc[-252:].max())
            near_high = px >= 0.98 * hi52
            sma50 = float(s.iloc[-50:].mean())
            sma150 = float(s.iloc[-150:].mean())
            sma150_prev = float(s.iloc[-170:-20].mean()) if len(s) >= 170 else sma150
            stage2 = (px > sma150) and (sma50 > sma150) and (sma150 > sma150_prev)
            # 12m momentum
            if len(s) < 253:
                continue
            mom = px / float(s.iloc[-253]) - 1.0
            # Darvas: break of 55-day high
            box_hi = float(s.iloc[-56:-1].max()) if len(s) >= 56 else hi52
            darvas = px >= box_hi
            if mode == "stage2" and not (near_high and stage2):
                continue
            if mode == "near_high" and not near_high:
                continue
            if mode == "darvas" and not darvas:
                continue
            if mode == "stage2_or_darvas" and not ((near_high and stage2) or darvas):
                continue
            rows.append({"ticker": t, "mom": mom, "near_high": near_high, "stage2": stage2, "darvas": darvas})
        if not rows:
            # fallback: plain mom top-n so book never empty
            for t in members:
                if t not in hist.columns:
                    continue
                s = hist[t].dropna()
                if len(s) < 253:
                    continue
                mom = float(s.iloc[-1] / s.iloc[-253] - 1.0)
                rows.append({"ticker": t, "mom": mom})
            label = f"{mode}_fallback_mom_top{n}"
        else:
            label = f"{mode}_top{n}"
        df = pd.DataFrame(rows).sort_values(["mom", "ticker"], ascending=[False, True])
        picks = df["ticker"].head(n).tolist()
        return picks, label

    return fn


def run(*, quick: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    md = load_md(["SPY", "SHY", "SPMO"], OUT)
    start, end = window_bounds(md, quick=quick)
    progress(OUT, f"window {start.date()} -> {end.date()}")

    books = {}
    # baseline relative mom
    from ._equity_gap_common import make_momentum_select

    for n, name in ((1, "mom_top1"), (3, "mom_top3")):
        sel = make_momentum_select(md, univ_sp500(md), n, univ_label="sp500")
        sim = simulate_annual(
            md, name=name, causality="prior-year mom", start=str(start.date()), end=str(end.date()),
            capital=START_CAPITAL, select_fn=sel, mode="reselect_annual", cost_bps=10.0,
        )
        books[name] = sim

    modes = ["stage2", "near_high", "darvas"] if not quick else ["stage2"]
    for mode in modes:
        for n in (1, 3):
            name = f"{mode}_top{n}"
            progress(OUT, f"simulate {name}")
            sel = make_stage2_select(md, n, mode=mode)
            sim = simulate_annual(
                md, name=name, causality="PIT price stage/52w/darvas at asof", start=str(start.date()),
                end=str(end.date()), capital=START_CAPITAL, select_fn=sel, mode="reselect_annual", cost_bps=10.0,
            )
            books[name] = sim

    spy = buy_hold_etf(md, "SPY", str(start.date()), str(end.date()))
    rows = []
    eqmap = {}
    for name, sim in books.items():
        if sim.equity.empty:
            continue
        eq = sim.equity.copy()
        eq.to_csv(EQDIR / f"{safe_slug(name)}.csv", index=False)
        eqmap[name] = eq
        m = metrics_from_equity(eq, START_CAPITAL)
        rows.append({"book": name, "variant": name.split("_")[0], "cagr": m["cagr"], "mdd": m["mdd"],
                     "calmar": m["calmar"], "sharpe": m["sharpe"], "final": m["final"], "years": m["years"]})
    if not spy.empty:
        spy.to_csv(EQDIR / "spy_bh.csv", index=False)
        eqmap["spy_bh"] = spy
        m = metrics_from_equity(spy, START_CAPITAL)
        rows.append({"book": "spy_bh", "variant": "bh", "cagr": m["cagr"], "mdd": m["mdd"],
                     "calmar": m["calmar"], "sharpe": m["sharpe"], "final": m["final"], "years": m["years"]})

    summary = pd.DataFrame(rows).sort_values("calmar", ascending=False).reset_index(drop=True)
    summary.to_csv(OUT / "summary.csv", index=False)
    plot_equity_log({k: eqmap[k] for k in list(eqmap)[:8]}, CHARTS / "equity.png", "52w / Stage2 / Darvas vs mom")

    best = summary.iloc[0]
    mom1 = summary[summary["book"] == "mom_top1"]
    stance = (
        f"Best book {best['book']} Calmar {fmt_num(best['calmar'])}; "
        f"mom_top1 Calmar {fmt_num(mom1.iloc[0]['calmar']) if len(mom1) else 'n/a'}. "
        "Stage/52w filters are distinct from plain relative rank — compare Calmar/MDD directly."
    )
    window = f"{start.date()} -> {end.date()}"
    write_summary_md(
        OUT, "52-week-high / Stage-2 / Darvas",
        ["All filters use prices ≤ asof only (PIT).", "Annual reselect at year open; equal-weight Top-N."],
        window, summary, stance, [],
    )
    body = f"high52w_stage_breakout\nHub: live/state/high52w_stage_breakout/\nWindow: {window}\n\n{summary.to_string(index=False)}\n\nStance: {stance}\n"
    html = html_table("52w / Stage2 / Darvas", "live/state/high52w_stage_breakout/", window, summary, stance,
                      ["book", "variant", "cagr", "mdd", "calmar", "sharpe", "final", "years"])
    return {"summary": summary, "body": body, "html": html, "findings": {"stance": stance, "window": window}}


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
        finish_run(
            out=OUT, variant_slug="high52w_stage_breakout",
            subject="potions: 52w / stage2 / darvas — research",
            summary=payload["summary"], body=payload["body"], html=payload["html"],
            findings=payload["findings"], email=email, to=args.to,
            charts=[CHARTS / "equity.png"],
        )
    except Exception:
        err = traceback.format_exc()
        progress(OUT, err)
        raise


if __name__ == "__main__":
    main()
