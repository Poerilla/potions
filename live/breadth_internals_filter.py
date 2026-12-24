"""Breadth internals overlay (% > 200DMA, A/D, NH-NL, Zweig thrust).

  python -m live.breadth_internals_filter --email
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
OUT = REPO / "live" / "state" / "breadth_internals_filter"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"


def panel_breadth(md, index: pd.DatetimeIndex) -> pd.DataFrame:
    """Daily breadth metrics over S&P panel columns present in md.close."""
    # restrict to liquid columns with enough history
    px = md.close.reindex(index).copy()
    # drop sparse cols
    ok = px.columns[px.notna().mean() > 0.7]
    px = px[ok]
    sma200 = px.rolling(200, min_periods=150).mean()
    above = (px > sma200).astype(float)
    pct_above = above.mean(axis=1)
    rets = px.pct_change()
    adv = (rets > 0).sum(axis=1)
    dec = (rets < 0).sum(axis=1)
    ad_ratio = (adv / (adv + dec).replace(0, np.nan)).fillna(0.5)
    hi252 = px.rolling(252, min_periods=200).max()
    lo252 = px.rolling(252, min_periods=200).min()
    nh = (px >= hi252).sum(axis=1)
    nl = (px <= lo252).sum(axis=1)
    nhnl = (nh - nl) / (nh + nl).replace(0, np.nan)
    # Zweig-like thrust proxy: 10d advance ratio high
    thrust10 = adv.rolling(10).sum() / (adv.rolling(10).sum() + dec.rolling(10).sum()).replace(0, np.nan)
    return pd.DataFrame(
        {
            "pct_above_200": pct_above,
            "ad_ratio": ad_ratio,
            "nhnl": nhnl.fillna(0.0),
            "thrust10": thrust10.fillna(0.5),
        },
        index=index,
    )


def make_regimes(br: pd.DataFrame) -> Dict[str, pd.Series]:
    # all lagged 1 day
    pct = br["pct_above_200"]
    rising = pct.diff(5) > 0
    regs = {
        "pct200_gt40": (pct > 0.40).astype(float).shift(1).fillna(0.0),
        "pct200_gt50": (pct > 0.50).astype(float).shift(1).fillna(0.0),
        "pct200_gt40_rising": ((pct > 0.40) & rising).astype(float).shift(1).fillna(0.0),
        "ad_gt55": (br["ad_ratio"] > 0.55).astype(float).shift(1).fillna(0.0),
        "zweig_thrust": (br["thrust10"] > 0.615).astype(float).shift(1).fillna(0.0),  # sticky once fired: use as risk-on pulse → expand to 20d hold
    }
    # Zweig pulse → hold risk-on for 20 sessions after thrust
    z = (br["thrust10"] > 0.615).astype(float)
    hold = z.copy()
    for i in range(1, 20):
        hold = np.maximum(hold, z.shift(i).fillna(0.0))
    regs["zweig_thrust_hold20"] = pd.Series(hold, index=br.index).shift(1).fillna(0.0)
    return regs


def run(*, quick: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    md = load_md(["SPY", "SHY"], OUT)
    start, end = window_bounds(md, quick=quick)
    progress(OUT, f"window {start.date()} -> {end.date()}")

    base = {}
    for n, name in ((1, "top1_raw"), (3, "top3_raw")):
        progress(OUT, f"simulate {name}")
        sim = sim_topn(md, n, str(start.date()), str(end.date()), name)
        base[name] = sim.equity

    spy = buy_hold_etf(md, "SPY", str(start.date()), str(end.date()))
    if not spy.empty:
        base["spy_bh"] = spy

    # breadth on full close calendar then restrict
    cal = md.close.index[(md.close.index >= start) & (md.close.index <= end)]
    progress(OUT, "computing breadth panel…")
    br = panel_breadth(md, cal)
    br.to_csv(OUT / "breadth_daily.csv")
    regimes = make_regimes(br)

    rows = []
    eqmap = {}
    for book, eq0 in base.items():
        eq = eq0.copy()
        eq["date"] = pd.to_datetime(eq["date"])
        eq.to_csv(EQDIR / f"{safe_slug(book)}.csv", index=False)
        eqmap[book] = eq
        m = metrics_from_equity(eq, START_CAPITAL)
        rows.append({"book": book, "variant": "raw", "cagr": m["cagr"], "mdd": m["mdd"], "calmar": m["calmar"],
                     "sharpe": m["sharpe"], "final": m["final"], "years": m["years"], "avg_exposure": 1.0})
        if book not in ("top1_raw", "top3_raw", "spy_bh"):
            continue
        r_strat = equity_to_returns(eq)
        r_cash = cash_returns(md, r_strat.index)
        for vname, reg in regimes.items():
            regime = reg.reindex(r_strat.index).fillna(0.0)
            r_ov = regime * r_strat + (1.0 - regime) * r_cash
            eq_ov = returns_to_equity(r_ov, exposure=regime)
            label = f"{book}__{vname}"
            eq_ov.to_csv(EQDIR / f"{safe_slug(label)}.csv", index=False)
            eqmap[label] = eq_ov
            mm = metrics_from_equity(eq_ov, START_CAPITAL)
            rows.append({"book": book, "variant": vname, "cagr": mm["cagr"], "mdd": mm["mdd"], "calmar": mm["calmar"],
                         "sharpe": mm["sharpe"], "final": mm["final"], "years": mm["years"],
                         "avg_exposure": float(regime.mean())})

    summary = pd.DataFrame(rows).sort_values(["book", "variant"]).reset_index(drop=True)
    summary.to_csv(OUT / "summary.csv", index=False)
    plot_equity_log(
        {k: eqmap[k] for k in ("top1_raw", "top1_raw__pct200_gt40", "top1_raw__sma_like" if False else "top1_raw__pct200_gt50", "spy_bh") if k in eqmap},
        CHARTS / "equity.png",
        "Breadth-gated equity",
    )

    # breadth chart
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(figsize=(11.5, 4.2))
    ax.plot(br.index, br["pct_above_200"], lw=1.0, label="% > SMA200")
    ax.axhline(0.4, color="#cf222e", ls="--", lw=0.8)
    ax.axhline(0.5, color="#bf8700", ls="--", lw=0.8)
    ax.set_ylim(0, 1)
    ax.set_title("S&P panel breadth % above 200DMA")
    ax.legend(fontsize=8)
    ax.grid(True, alpha=0.25)
    fig.tight_layout()
    fig.savefig(CHARTS / "breadth.png", dpi=140)
    plt.close(fig)

    t1 = summary[summary["book"] == "top1_raw"]
    raw = t1[t1["variant"] == "raw"].iloc[0]
    best = t1[t1["variant"] != "raw"].sort_values("calmar", ascending=False).iloc[0]
    stance = (
        f"Best Top1 breadth gate {best['variant']}: Calmar {fmt_num(best['calmar'])} vs raw {fmt_num(raw['calmar'])}; "
        f"MDD {fmt_pct(raw['mdd'])}→{fmt_pct(best['mdd'])}; avg exp {fmt_pct(best['avg_exposure'])}."
    )
    window = f"{start.date()} -> {end.date()}"
    write_summary_md(
        OUT, "Breadth internals filter",
        ["Breadth from panel prices ≤ t; regime lagged 1 day.", "Zweig hold20 expands thrust pulse without lookahead."],
        window, summary, stance, [], extra_cols=["avg_exposure"],
    )
    body = f"breadth_internals_filter\nHub: live/state/breadth_internals_filter/\n{window}\n\n{summary.to_string(index=False)}\n\nStance: {stance}\n"
    html = html_table("Breadth internals", "live/state/breadth_internals_filter/", window, summary, stance,
                      ["book", "variant", "cagr", "mdd", "calmar", "avg_exposure", "final", "years"])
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
            out=OUT, variant_slug="breadth_internals_filter",
            subject="potions: breadth internals filter — research",
            summary=payload["summary"], body=payload["body"], html=payload["html"],
            findings=payload["findings"], email=email, to=args.to,
            charts=[CHARTS / "equity.png", CHARTS / "breadth.png"],
        )
    except Exception:
        progress(OUT, traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
