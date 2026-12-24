"""Kelly / fractional-Kelly sizing vs all-in Top1; DD-budget allocations.

  python -m live.sizing_for_drawdown --email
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
OUT = REPO / "live" / "state" / "sizing_for_drawdown"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"


def kelly_weights(r: pd.Series, win: int = 60) -> pd.Series:
    mu = r.rolling(win).mean()
    var = r.rolling(win).var()
    # full Kelly for excess over 0: mu/var (daily) — clip
    k = (mu / var.replace(0, np.nan)).replace([np.inf, -np.inf], np.nan)
    return k.clip(lower=0.0, upper=1.0).shift(1).fillna(0.0)


def run(*, quick: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    md = load_md(["SHY", "SPY"], OUT)
    start, end = window_bounds(md, quick=quick)
    progress(OUT, f"window {start.date()} -> {end.date()}")

    top1 = sim_topn(md, 1, str(start.date()), str(end.date()), "top1_raw").equity
    r = equity_to_returns(top1)
    r_cash = cash_returns(md, r.index)
    k = kelly_weights(r, 60 if not quick else 40)

    rows = []
    eqmap = {"top1_raw": top1}
    top1.to_csv(EQDIR / "top1_raw.csv", index=False)
    m0 = metrics_from_equity(top1, START_CAPITAL)
    rows.append({"book": "top1", "variant": "all_in", "cagr": m0["cagr"], "mdd": m0["mdd"], "calmar": m0["calmar"],
                 "sharpe": m0["sharpe"], "final": m0["final"], "years": m0["years"], "avg_exposure": 1.0})

    for frac, name in ((1.0, "full_kelly"), (0.5, "half_kelly"), (0.25, "quarter_kelly")):
        w = (frac * k).clip(0, 1)
        r_ov = w * r + (1 - w) * r_cash
        eq = returns_to_equity(r_ov, exposure=w)
        eq.to_csv(EQDIR / f"{safe_slug(name)}.csv", index=False)
        eqmap[name] = eq
        mm = metrics_from_equity(eq, START_CAPITAL)
        rows.append({"book": "top1", "variant": name, "cagr": mm["cagr"], "mdd": mm["mdd"], "calmar": mm["calmar"],
                     "sharpe": mm["sharpe"], "final": mm["final"], "years": mm["years"], "avg_exposure": float(w.mean())})

    # DD budget: fixed exposure levels that historically kept MDD under budget (grid search)
    budgets = [0.25, 0.35, 0.50] if not quick else [0.35]
    for budget in budgets:
        best = None
        for exp in np.linspace(0.05, 1.0, 20):
            w = pd.Series(float(exp), index=r.index)
            eq = returns_to_equity(exp * r + (1 - exp) * r_cash, exposure=w)
            mm = metrics_from_equity(eq, START_CAPITAL)
            if abs(mm["mdd"]) <= budget + 1e-9:
                if best is None or mm["cagr"] > best["cagr"]:
                    best = {**mm, "exp": exp, "eq": eq}
        if best is None:
            # take lowest MDD config
            exp = 0.05
            eq = returns_to_equity(exp * r + (1 - exp) * r_cash)
            mm = metrics_from_equity(eq, START_CAPITAL)
            best = {**mm, "exp": exp, "eq": eq}
        name = f"dd_budget_{int(budget*100)}"
        best["eq"].to_csv(EQDIR / f"{safe_slug(name)}.csv", index=False)
        eqmap[name] = best["eq"]
        rows.append({"book": "top1", "variant": name, "cagr": best["cagr"], "mdd": best["mdd"], "calmar": best["calmar"],
                     "sharpe": best["sharpe"], "final": best["final"], "years": best["years"], "avg_exposure": best["exp"]})

    summary = pd.DataFrame(rows)
    summary.to_csv(OUT / "summary.csv", index=False)
    plot_equity_log(eqmap, CHARTS / "equity.png", "Kelly / DD-budget sizing on Top1")

    half = summary[summary["variant"] == "half_kelly"].iloc[0]
    stance = (
        f"Half-Kelly MDD {fmt_pct(half['mdd'])} vs all-in {fmt_pct(m0['mdd'])}; "
        f"CAGR {fmt_pct(half['cagr'])} vs {fmt_pct(m0['cagr'])}; avg exp {fmt_pct(half['avg_exposure'])}. "
        "Fractional Kelly / DD budgets make Top1 holdable."
    )
    window = f"{start.date()} -> {end.date()}"
    write_summary_md(
        OUT, "Sizing for drawdown (Kelly)",
        ["Kelly from rolling 60d mean/var, lagged 1 day, clipped to [0,1].", "DD-budget = constant exposure maximizing CAGR s.t. |MDD|≤budget."],
        window, summary, stance, [], extra_cols=["avg_exposure"],
    )
    body = f"sizing_for_drawdown\n{window}\n\n{summary.to_string(index=False)}\n\nStance: {stance}\n"
    html = html_table("Sizing for DD", "live/state/sizing_for_drawdown/", window, summary, stance,
                      ["book", "variant", "cagr", "mdd", "calmar", "avg_exposure", "final"])
    return {"summary": summary, "body": body, "html": html, "findings": {"stance": stance}}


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
        finish_run(out=OUT, variant_slug="sizing_for_drawdown", subject="potions: sizing for drawdown — research",
                   summary=payload["summary"], body=payload["body"], html=payload["html"],
                   findings=payload["findings"], email=email, to=args.to, charts=[CHARTS / "equity.png"])
    except Exception:
        progress(OUT, traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
