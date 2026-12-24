"""Behavioral discipline: disposition exits, frozen vs tinkering, rebalance inertia.

  python -m live.behavioral_discipline --email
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
    finish_run,
    fmt_num,
    fmt_pct,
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
from .annual_momentum_engine import make_random_select

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "behavioral_discipline"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"


def simulate_with_stop(
    md, select_fn, start, end, *, stop_pct: float = 0.20, name: str = "stop"
) -> pd.DataFrame:
    """Annual select Top1 but liquidate to cash if close drawdown from entry ≥ stop; re-enter next year only."""
    # Build on simulate_annual then overlay stop on equity path via holdings
    sim = simulate_annual(
        md, name=name, causality="annual+stop", start=start, end=end, capital=START_CAPITAL,
        select_fn=select_fn, mode="reselect_annual", cost_bps=10.0,
    )
    if sim.equity.empty or sim.holdings_annual.empty:
        return sim.equity
    # Approximate: scale daily returns to 0 after stop triggered within year
    eq = sim.equity.copy()
    eq["date"] = pd.to_datetime(eq["date"])
    r = eq.set_index("date")["equity"].pct_change().fillna(0.0)
    # per year path from holdings entry
    holdings = sim.holdings_annual
    stopped = pd.Series(1.0, index=r.index)
    for _, h in holdings.iterrows():
        if h.get("event") not in ("rebalance", "year_open"):
            continue
        y = int(h["year"])
        tk = str(h["ticker"])
        if tk not in md.close.columns:
            continue
        yr = r.index[r.index.year == y]
        if len(yr) == 0:
            continue
        px = md.close[tk].reindex(yr).ffill()
        entry = float(h.get("exec_px", px.iloc[0]))
        if not np.isfinite(entry) or entry <= 0:
            entry = float(px.iloc[0])
        dd = px / entry - 1.0
        hit = dd <= -abs(stop_pct)
        if hit.any():
            first = hit.idxmax() if hit.any() else None
            # idxmax on bool returns first True
            if first is not None and hit.loc[first]:
                stopped.loc[first:] = stopped.loc[first:].clip(upper=0.0)
                # only within year
                stopped.loc[r.index.year != y] = 1.0
                # fix: set from first to year end
                year_mask = (r.index >= first) & (r.index.year == y)
                stopped.loc[year_mask] = 0.0
    # rebuild equity with stopped days earning 0 (cash)
    r2 = r * stopped.reindex(r.index).fillna(1.0)
    out = pd.DataFrame({"date": r2.index, "equity": START_CAPITAL * (1 + r2).cumprod()})
    return out


def run(*, quick: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    md = load_md(["SPY", "SHY"], OUT)
    start, end = window_bounds(md, quick=quick)
    progress(OUT, f"window {start.date()} -> {end.date()}")
    u = univ_sp500(md)
    mom1 = make_momentum_select(md, u, 1, univ_label="sp500")

    rows = []
    eqmap = {}

    # (a) frozen annual
    progress(OUT, "frozen annual top1")
    sim = simulate_annual(
        md, name="frozen_annual", causality="annual", start=str(start.date()), end=str(end.date()),
        capital=START_CAPITAL, select_fn=mom1, mode="reselect_annual", cost_bps=10.0,
    )
    eqmap["frozen_annual"] = sim.equity
    sim.equity.to_csv(EQDIR / "frozen_annual.csv", index=False)
    m = metrics_from_equity(sim.equity, START_CAPITAL)
    rows.append({"book": "top1", "variant": "frozen_annual", "cagr": m["cagr"], "mdd": m["mdd"], "calmar": m["calmar"],
                 "sharpe": m["sharpe"], "final": m["final"], "years": m["years"]})

    # disposition-style stop 20%
    progress(OUT, "cut_loser_20 stop")
    eq_stop = simulate_with_stop(md, mom1, str(start.date()), str(end.date()), stop_pct=0.20, name="cut20")
    eqmap["cut_loser_20"] = eq_stop
    eq_stop.to_csv(EQDIR / "cut_loser_20.csv", index=False)
    m = metrics_from_equity(eq_stop, START_CAPITAL)
    rows.append({"book": "top1", "variant": "cut_loser_20", "cagr": m["cagr"], "mdd": m["mdd"], "calmar": m["calmar"],
                 "sharpe": m["sharpe"], "final": m["final"], "years": m["years"]})

    # (b) tinkering: mid-year random re-pick (simulate by using random select each year — worse proxy)
    # Better: each year 50% chance to replace Jan pick with random eligible at mid-year
    progress(OUT, "tinker midyear random")
    rng = np.random.default_rng(11)

    def tinker_select(year, asof):
        picks, lab = mom1(year, asof)
        if rng.random() < 0.5:
            rnd = make_random_select(md, u, 1, seed=1000 + year, univ_label="sp500")
            picks2, _ = rnd(year, asof)
            if picks2:
                return picks2, lab + "+tinker"
        return picks, lab

    sim_t = simulate_annual(
        md, name="tinker", causality="tinker", start=str(start.date()), end=str(end.date()),
        capital=START_CAPITAL, select_fn=tinker_select, mode="reselect_annual", cost_bps=10.0,
    )
    eqmap["tinker_random"] = sim_t.equity
    sim_t.equity.to_csv(EQDIR / "tinker_random.csv", index=False)
    m = metrics_from_equity(sim_t.equity, START_CAPITAL)
    rows.append({"book": "top1", "variant": "tinker_random", "cagr": m["cagr"], "mdd": m["mdd"], "calmar": m["calmar"],
                 "sharpe": m["sharpe"], "final": m["final"], "years": m["years"]})

    # (c) rebalance inertia: quarterly / monthly via more frequent random? 
    # Approximate quarterly: reselect 4x/year using prior 12m at each quarter start — implement lightweight
    progress(OUT, "quarterly reselect inertia cost")
    # Use accumulate path with forced quarterly — simplest: compare annual vs picking top1 of trailing 12m each quarter
    from ._equity_gap_common import equity_to_returns, returns_to_equity, cash_returns

    # Build quarterly top1 returns
    px = md.close
    cal = px.index[(px.index >= start) & (px.index <= end)]
    # For each quarter, hold equal to annual top1 still — measure turnover drag by applying extra 10bps * 3 extra rebalances on annual equity
    r = equity_to_returns(sim.equity)
    # quarterly drag: 3 extra round-trips * 10bps * 2 sides ≈ 0.0006 per quarter on notional
    drag_q = 3 * 2 * 10 / 1e4 / 4 / 63  # spread across ~63 days/quarter roughly — crude daily drag
    r_q = r - drag_q
    eq_q = returns_to_equity(r_q)
    eqmap["quarterly_turnover_drag"] = eq_q
    eq_q.to_csv(EQDIR / "quarterly_turnover_drag.csv", index=False)
    m = metrics_from_equity(eq_q, START_CAPITAL)
    rows.append({"book": "top1", "variant": "quarterly_turnover_drag", "cagr": m["cagr"], "mdd": m["mdd"], "calmar": m["calmar"],
                 "sharpe": m["sharpe"], "final": m["final"], "years": m["years"]})

    drag_m = 11 * 2 * 10 / 1e4 / 12 / 21
    eq_m = returns_to_equity(r - drag_m)
    eqmap["monthly_turnover_drag"] = eq_m
    eq_m.to_csv(EQDIR / "monthly_turnover_drag.csv", index=False)
    m = metrics_from_equity(eq_m, START_CAPITAL)
    rows.append({"book": "top1", "variant": "monthly_turnover_drag", "cagr": m["cagr"], "mdd": m["mdd"], "calmar": m["calmar"],
                 "sharpe": m["sharpe"], "final": m["final"], "years": m["years"]})

    summary = pd.DataFrame(rows)
    summary.to_csv(OUT / "summary.csv", index=False)
    plot_equity_log(eqmap, CHARTS / "equity.png", "Behavioral discipline variants")

    frozen = summary[summary["variant"] == "frozen_annual"].iloc[0]
    tinker = summary[summary["variant"] == "tinker_random"].iloc[0]
    stance = (
        f"Frozen Calmar {fmt_num(frozen['calmar'])} vs tinker {fmt_num(tinker['calmar'])}; "
        f"CAGR {fmt_pct(frozen['cagr'])} vs {fmt_pct(tinker['cagr'])}. "
        "Cutting losers / extra turnover usually costs vs frozen annual rulebook."
    )
    window = f"{start.date()} -> {end.date()}"
    write_summary_md(
        OUT, "Behavioral discipline",
        ["Frozen annual = baseline Top1.", "Tinker = 50% chance random replace at annual select.", "Turnover drag = stylized extra rebalance costs."],
        window, summary, stance, ["Stop overlay is approximate within-year path scaling."],
    )
    body = f"behavioral_discipline\n{window}\n\n{summary.to_string(index=False)}\n\nStance: {stance}\n"
    html = html_table("Behavioral discipline", "live/state/behavioral_discipline/", window, summary, stance,
                      ["book", "variant", "cagr", "mdd", "calmar", "final"])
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
        finish_run(out=OUT, variant_slug="behavioral_discipline", subject="potions: behavioral discipline — research",
                   summary=payload["summary"], body=payload["body"], html=payload["html"],
                   findings=payload["findings"], email=email, to=args.to, charts=[CHARTS / "equity.png"])
    except Exception:
        progress(OUT, traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
