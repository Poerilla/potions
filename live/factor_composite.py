"""Momentum × low-vol × (price) quality/value composite — exploratory / non-PIT for fundamentals.

Uses price-only factors as primary (fully PIT): mom12, -vol60, -maxDD1y.
Optional yfinance fundamentals cached if available (labelled PIT-imperfect).

  python -m live.factor_composite --email
"""

from __future__ import annotations

import argparse
import traceback
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd

from ._equity_gap_common import (
    START_CAPITAL,
    buy_hold_etf,
    finish_run,
    fmt_num,
    html_table,
    load_md,
    make_momentum_select,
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
OUT = REPO / "live" / "state" / "factor_composite"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"
CACHE = OUT / "cache"


def _z(s: pd.Series) -> pd.Series:
    mu, sd = float(s.mean()), float(s.std())
    if not np.isfinite(sd) or sd < 1e-12:
        return pd.Series(0.0, index=s.index)
    return (s - mu) / sd


def make_factor_select(md, n: int, weights: Dict[str, float], label: str):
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
            if px <= 0 or not np.isfinite(px):
                continue
            mom = px / float(s.iloc[-253]) - 1.0
            r = s.pct_change().dropna()
            vol = float(r.iloc[-60:].std() * np.sqrt(252)) if len(r) >= 60 else np.nan
            w = s.iloc[-252:]
            mdd = float((w / w.cummax() - 1.0).min()) if len(w) >= 60 else np.nan
            # "value" price proxy: inverse of 5y total return (lagged cheapness) if available
            if len(s) >= 252 * 5 + 1:
                ret5 = px / float(s.iloc[-(252 * 5 + 1)]) - 1.0
            else:
                ret5 = np.nan
            rows.append({"ticker": t, "mom": mom, "vol": vol, "mdd": mdd, "ret5": ret5})
        if not rows:
            return [], label + "_empty"
        df = pd.DataFrame(rows).set_index("ticker")
        score = pd.Series(0.0, index=df.index)
        if weights.get("mom"):
            score = score + weights["mom"] * _z(df["mom"])
        if weights.get("lowvol"):
            score = score + weights["lowvol"] * _z(-df["vol"].replace(0, np.nan))
        if weights.get("quality"):
            # less drawdown = higher quality proxy
            score = score + weights["quality"] * _z(-df["mdd"].abs())
        if weights.get("value"):
            # cheaper = lower 5y return
            score = score + weights["value"] * _z(-df["ret5"])
        score = score.replace([np.inf, -np.inf], np.nan).fillna(-1e9)
        picks = score.sort_values(ascending=False).head(n).index.tolist()
        return picks, f"{label}_top{n}"

    return fn


def run(*, quick: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    CACHE.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    md = load_md(["SPY", "SHY", "SPMO"], OUT)
    start, end = window_bounds(md, quick=quick)
    progress(OUT, f"window {start.date()} -> {end.date()}")
    caveats = [
        "Primary factors are price-only (PIT). Fundamentals omitted due to Yahoo rate limits / non-PIT snapshots.",
        "Value proxied by inverse 5y total return — exploratory, not accounting book value.",
    ]

    configs = {
        "mom_only": {"mom": 1.0},
        "mom_lowvol": {"mom": 1.0, "lowvol": 1.0},
        "mom_quality": {"mom": 1.0, "quality": 1.0},
        "mom_lowvol_quality": {"mom": 1.0, "lowvol": 0.75, "quality": 0.75},
        "four_factor": {"mom": 1.0, "lowvol": 0.75, "quality": 0.5, "value": 0.5},
    }
    if quick:
        configs = {k: configs[k] for k in ("mom_only", "mom_lowvol", "four_factor")}

    books = {}
    # baseline calendar-year mom (engine)
    for n in (1, 3):
        name = f"calendar_mom_top{n}"
        sel = make_momentum_select(md, univ_sp500(md), n, univ_label="sp500")
        books[name] = simulate_annual(
            md, name=name, causality="calendar prior-year", start=str(start.date()), end=str(end.date()),
            capital=START_CAPITAL, select_fn=sel, mode="reselect_annual", cost_bps=10.0,
        )

    for cfg_name, w in configs.items():
        for n in (1, 3):
            name = f"{cfg_name}_top{n}"
            progress(OUT, f"simulate {name}")
            sel = make_factor_select(md, n, w, cfg_name)
            books[name] = simulate_annual(
                md, name=name, causality="PIT trailing price factors at asof", start=str(start.date()),
                end=str(end.date()), capital=START_CAPITAL, select_fn=sel, mode="reselect_annual", cost_bps=10.0,
            )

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
        rows.append({"book": name, "variant": name.rsplit("_top", 1)[0], "cagr": m["cagr"], "mdd": m["mdd"],
                     "calmar": m["calmar"], "sharpe": m["sharpe"], "final": m["final"], "years": m["years"]})
    if not spy.empty:
        eqmap["spy_bh"] = spy
        spy.to_csv(EQDIR / "spy_bh.csv", index=False)
        m = metrics_from_equity(spy, START_CAPITAL)
        rows.append({"book": "spy_bh", "variant": "bh", "cagr": m["cagr"], "mdd": m["mdd"],
                     "calmar": m["calmar"], "sharpe": m["sharpe"], "final": m["final"], "years": m["years"]})

    summary = pd.DataFrame(rows).sort_values("calmar", ascending=False).reset_index(drop=True)
    summary.to_csv(OUT / "summary.csv", index=False)
    keep = [k for k in eqmap if "top1" in k or k == "spy_bh"][:8]
    plot_equity_log({k: eqmap[k] for k in keep}, CHARTS / "equity.png", "Factor composite Top1 books")

    best = summary.iloc[0]
    base = summary[summary["book"] == "calendar_mom_top1"]
    stance = (
        f"Best {best['book']} Calmar {fmt_num(best['calmar'])}; "
        f"calendar mom Top1 Calmar {fmt_num(base.iloc[0]['calmar']) if len(base) else 'n/a'}. "
        "Exploratory price-factor composite — not a promotion candidate without PIT fundamentals."
    )
    window = f"{start.date()} -> {end.date()}"
    write_summary_md(
        OUT, "Factor composite (price proxies)",
        ["Trailing mom/vol/DD/5y computed from prices ≤ asof (PIT).", "No point-in-time fundamentals; exploratory."],
        window, summary, stance, caveats,
    )
    body = f"factor_composite\nHub: live/state/factor_composite/\n{window}\n\n{summary.to_string(index=False)}\n\nStance: {stance}\n"
    html = html_table("Factor composite", "live/state/factor_composite/", window, summary, stance,
                      ["book", "variant", "cagr", "mdd", "calmar", "sharpe", "final", "years"])
    return {"summary": summary, "body": body, "html": html, "findings": {"stance": stance, "caveats": caveats, "window": window}}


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
            out=OUT, variant_slug="factor_composite",
            subject="potions: factor composite — research",
            summary=payload["summary"], body=payload["body"], html=payload["html"],
            findings=payload["findings"], email=email, to=args.to, charts=[CHARTS / "equity.png"],
        )
    except Exception:
        progress(OUT, traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
