"""Rank morning TopN/QQQ books + best gap overlays on flat $5k/yr contributions.

  python -m live.equity_approach_rank_flat5k --email
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import math
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

import live.qqq_topn_contrib_schedule as qqq
from .annual_momentum_engine import load_panel
from ._equity_gap_common import cash_returns, ensure_etf, load_md
from .index_regime_200dma_gate import regime_sma_daily, regime_sma_10mo
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .spmo_top1_hybrid_retention_study import TRADING_DAYS, _underwater, _xirr, get_store, master_calendar
from .vol_target_overlay import _vol_target_overlay

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "equity_approach_rank_flat5k"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"

FLAT_CONTRIB = 5_000.0


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _fmt_pct(x) -> str:
    return "n/a" if x is None or (not np.isfinite(x)) else f"{100.0 * float(x):.1f}%"


def _fmt_num(x) -> str:
    return "n/a" if x is None or (not np.isfinite(x)) else f"{float(x):.2f}"


def _fmt_money(x) -> str:
    return "n/a" if x is None or (not np.isfinite(x)) else f"${float(x):,.0f}"


def simulate_flat5k(
    n: int,
    picks: Dict[int, List[str]],
    stores: Dict,
    cal: pd.DatetimeIndex,
    years: List[int],
    *,
    core_w: float,
    label: str,
) -> Tuple[pd.DataFrame, Dict]:
    """Same as qqq.simulate_qqq_topn but every Jan contrib = FLAT_CONTRIB."""
    # temporarily patch contrib_for_index
    orig = qqq.contrib_for_index
    qqq.contrib_for_index = lambda i: FLAT_CONTRIB  # noqa: E731
    try:
        daily, meta = qqq.simulate_qqq_topn(n, picks, stores, cal, years, core_w=core_w, label=label)
    finally:
        qqq.contrib_for_index = orig
    meta["label"] = label
    meta["contrib_flat"] = FLAT_CONTRIB
    return daily, meta


def metrics_unitized(daily: pd.DataFrame, meta: Dict, label: Optional[str] = None) -> Dict:
    m = qqq.metrics_from_daily(daily, meta)
    if label:
        m["label"] = label
    return m


def apply_overlay_unitized(
    base_daily: pd.DataFrame,
    base_meta: Dict,
    exposure: pd.Series,
    r_cash: pd.Series,
    *,
    label: str,
) -> Tuple[pd.DataFrame, Dict]:
    """Rebuild unitized equity with flat $5k contrib under a causal exposure overlay."""
    d = base_daily.copy()
    d["date"] = pd.to_datetime(d["date"])
    d = d.sort_values("date").reset_index(drop=True)
    idx = pd.DatetimeIndex(d["date"])
    r_strat = d["unit_nav"].astype(float).pct_change().fillna(0.0)
    r_strat.index = idx
    w = exposure.reindex(idx).ffill().fillna(0.0)
    rc = r_cash.reindex(idx).fillna(0.0)
    r_ov = w * r_strat.values + (1.0 - w.values) * rc.values

    # contrib dates from meta
    contrib_years = {int(h["year"]): pd.Timestamp(h["date"]) for h in base_meta.get("holdings", [])}
    # also include any year in schedule
    for c in base_meta.get("contrib_schedule", []):
        y = int(c["year"])
        if y not in contrib_years:
            # first session of that year on idx
            hits = idx[idx.year == y]
            if len(hits):
                contrib_years[y] = pd.Timestamp(hits[0])

    units = 0.0
    nav = 1.0
    contributed = 0.0
    flows: List[float] = []
    fdates: List[pd.Timestamp] = []
    rows = []
    for i, dt in enumerate(idx):
        # grow nav by overnight/day return first (except very first bar)
        if i > 0:
            nav *= 1.0 + float(r_ov[i])
        # contribution at open of Jan dates (same as base holdings dates)
        if dt.year in contrib_years and pd.Timestamp(contrib_years[dt.year]) == pd.Timestamp(dt):
            amt = FLAT_CONTRIB
            contributed += amt
            flows.append(-amt)
            fdates.append(pd.Timestamp(dt))
            units += amt / nav if nav > 0 else 0.0
        equity = units * nav
        rows.append(
            {
                "date": dt,
                "equity": equity,
                "unit_nav": nav,
                "units": units,
                "contributed": contributed,
                "exposure": float(w.iloc[i]),
            }
        )
    daily = pd.DataFrame(rows)
    if len(daily):
        flows.append(float(daily.iloc[-1]["equity"]))
        fdates.append(pd.Timestamp(daily.iloc[-1]["date"]))
    meta = {
        "label": label,
        "n": base_meta.get("n"),
        "years": base_meta.get("years"),
        "flows": flows,
        "flow_dates": fdates,
        "holdings": base_meta.get("holdings", []),
        "contrib_schedule": [{"year": y, "contrib": FLAT_CONTRIB} for y in base_meta.get("years", [])],
    }
    return daily, meta


def breadth_pct_above_200(md, index: pd.DatetimeIndex) -> pd.Series:
    px = md.close.reindex(index)
    ok = px.columns[px.notna().mean() > 0.7]
    px = px[ok]
    sma = px.rolling(200, min_periods=150).mean()
    return (px > sma).astype(float).mean(axis=1)


def kelly_exposure(r: pd.Series, win: int = 60, frac: float = 0.5) -> pd.Series:
    mu = r.rolling(win).mean()
    var = r.rolling(win).var()
    k = (mu / var.replace(0, np.nan)).replace([np.inf, -np.inf], np.nan)
    return (frac * k.clip(0, 1)).shift(1).fillna(0.0)


def run() -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    stores: Dict = {}
    get_store(qqq.CORE, stores)
    picks = qqq.load_topn_picks(skip_corrupt=True)
    for y, names in picks.items():
        for tk in names[:3]:
            get_store(tk, stores)

    qqq_px = get_store(qqq.CORE, stores)
    end = min(pd.Timestamp(2026, 11, 28), pd.Timestamp(qqq_px.iloc[-1]["date"]))
    years = sorted(y for y in picks if y >= 2011 and y <= end.year)
    start = pd.Timestamp(years[0], 1, 1)
    cal = master_calendar(stores, qqq.CORE, start, end)
    _progress(f"window {years[0]}→{years[-1]} flat ${FLAT_CONTRIB:.0f}/yr")

    # panel for overlays
    md = load_md(["SPY", "SHY", "QQQ"], OUT)
    ensure_etf(md, "SPY")
    ensure_etf(md, "SHY")
    spy = md.etf.get("SPY", md.close["SPY"]).dropna().sort_index()

    books: Dict[str, Tuple[pd.DataFrame, Dict]] = {}

    # --- baselines ---
    for n in (1, 2, 3):
        lab = f"Top{n}_alone"
        _progress(f"simulate {lab}")
        books[lab] = simulate_flat5k(n, picks, stores, cal, years, core_w=0.0, label=lab)
    for n in (1, 2, 3):
        lab = f"QQQ_Top{n}"
        _progress(f"simulate {lab}")
        books[lab] = simulate_flat5k(n, picks, stores, cal, years, core_w=0.60, label=lab)
    _progress("simulate QQQ_BH")
    books["QQQ_BH"] = simulate_flat5k(0, picks, stores, cal, years, core_w=1.0, label="QQQ_BH")
    # QQQ_BH with n=0: need picks still for years — simulate_qqq_topn filters years with picks
    # For pure QQQ, core_w=1 works with empty sat.

    # cash returns on calendar
    r_cash = cash_returns(md, cal)

    # --- overlays on Top1_alone, Top3_alone, QQQ_Top1 ---
    overlay_bases = ["Top1_alone", "Top3_alone", "QQQ_Top1"]
    for base_lab in overlay_bases:
        daily0, meta0 = books[base_lab]
        idx = pd.to_datetime(daily0["date"])
        r_strat = daily0["unit_nav"].astype(float).pct_change().fillna(0.0)
        r_strat.index = pd.DatetimeIndex(idx)

        # SMA200 / SMA150 / 10mo
        for name, reg in (
            ("sma200", regime_sma_daily(spy, 200, r_strat.index)),
            ("sma150", regime_sma_daily(spy, 150, r_strat.index)),
            ("sma10mo", regime_sma_10mo(spy, r_strat.index)),
        ):
            lab = f"{base_lab}__{name}"
            _progress(f"overlay {lab}")
            books[lab] = apply_overlay_unitized(daily0, meta0, reg, r_cash, label=lab)

        # breadth > 50%
        br = breadth_pct_above_200(md, r_strat.index)
        reg_b = (br > 0.50).astype(float).shift(1).fillna(0.0)
        lab = f"{base_lab}__breadth50"
        _progress(f"overlay {lab}")
        books[lab] = apply_overlay_unitized(daily0, meta0, reg_b, r_cash, label=lab)

        # vol targets
        for tv, win in ((0.10, 20), (0.15, 20), (0.20, 20), (0.15, 60)):
            r_ov, w = _vol_target_overlay(r_strat, r_cash.reindex(r_strat.index).fillna(0.0), target_vol=tv, win=win)
            lab = f"{base_lab}__vt{int(tv*100)}_w{win}"
            _progress(f"overlay {lab}")
            books[lab] = apply_overlay_unitized(daily0, meta0, w, r_cash, label=lab)

        # half kelly
        w_k = kelly_exposure(r_strat, 60, 0.5)
        lab = f"{base_lab}__half_kelly"
        _progress(f"overlay {lab}")
        books[lab] = apply_overlay_unitized(daily0, meta0, w_k, r_cash, label=lab)

        # fixed DD-budget-like exposures (constant)
        for exp, tag in ((0.45, "exp45"), (0.30, "exp30")):
            w = pd.Series(exp, index=r_strat.index)
            lab = f"{base_lab}__{tag}"
            books[lab] = apply_overlay_unitized(daily0, meta0, w, r_cash, label=lab)

    # metrics + family tags
    rows = []
    for lab, (daily, meta) in books.items():
        daily.to_csv(EQDIR / f"{lab}.csv", index=False)
        m = metrics_unitized(daily, meta, label=lab)
        if lab.startswith("Top") and "__" not in lab:
            fam = "alone"
        elif lab.startswith("QQQ_Top") and "__" not in lab:
            fam = "qqq_blend"
        elif lab == "QQQ_BH":
            fam = "benchmark"
        elif "__sma" in lab or "__breadth" in lab:
            fam = "regime_overlay"
        elif "__vt" in lab:
            fam = "vol_overlay"
        elif "__half_kelly" in lab or "__exp" in lab:
            fam = "sizing_overlay"
        else:
            fam = "other"
        m["family"] = fam
        if "exposure" in daily.columns:
            m["avg_exposure"] = float(daily["exposure"].mean())
        else:
            m["avg_exposure"] = 1.0
        rows.append(m)

    summary = pd.DataFrame(rows)
    # rank score: prioritize calmar_cf, then twr, then money_mult, penalize severe mdd
    summary["rank_score"] = (
        summary["calmar_cf"].fillna(0) * 2.0
        + summary["twr_cagr"].fillna(0) * 1.0
        + np.log1p(summary["money_mult"].clip(lower=0)).fillna(0) * 0.15
        + summary["sharpe"].fillna(0) * 0.25
    )
    summary = summary.sort_values("rank_score", ascending=False).reset_index(drop=True)
    summary["rank"] = np.arange(1, len(summary) + 1)
    summary.to_csv(OUT / "summary.csv", index=False)

    # top charts
    top_labels = summary.head(8)["label"].tolist()
    # always include raw Top1_alone and QQQ_BH
    for must in ("Top1_alone", "QQQ_BH", "Top1_alone__sma200", "Top1_alone__vt10_w20"):
        if must in books and must not in top_labels:
            top_labels.append(must)

    fig, ax = plt.subplots(figsize=(12, 6))
    for lab in top_labels:
        if lab not in books:
            continue
        d = books[lab][0]
        ax.plot(pd.to_datetime(d["date"]), d["equity"], lw=1.2, label=lab)
    ax.set_yscale("log")
    ax.set_title(f"Approach rank — flat ${FLAT_CONTRIB:.0f}/yr")
    ax.grid(True, alpha=0.25)
    ax.legend(fontsize=7, ncol=2)
    fig.tight_layout()
    fig.savefig(CHARTS / "equity.png", dpi=140)
    plt.close(fig)

    # bar of rank_score top 15
    top15 = summary.head(15)
    fig, ax = plt.subplots(figsize=(11, 6))
    ax.barh(top15["label"][::-1], top15["rank_score"][::-1], color="#0969da")
    ax.set_xlabel("rank_score")
    ax.set_title("Top 15 approaches (flat $5k/yr)")
    fig.tight_layout()
    fig.savefig(CHARTS / "rank_bars.png", dpi=140)
    plt.close(fig)

    # stance: best overall + best wealth + best calmar
    best = summary.iloc[0]
    best_wealth = summary.sort_values("final", ascending=False).iloc[0]
    best_calmar = summary.sort_values("calmar_cf", ascending=False).iloc[0]
    raw_t1 = summary[summary["label"] == "Top1_alone"].iloc[0]

    stance = (
        f"Best rank_score: {best['label']} (TWR {_fmt_pct(best['twr_cagr'])}, "
        f"CF-MDD {_fmt_pct(best['cf_adj_mdd'])}, final {_fmt_money(best['final'])}). "
        f"Wealth king still {best_wealth['label']} ({_fmt_money(best_wealth['final'])}). "
        f"Raw Top1_alone: TWR {_fmt_pct(raw_t1['twr_cagr'])} MDD {_fmt_pct(raw_t1['cf_adj_mdd'])}."
    )

    # markdown
    cols = ["rank", "label", "family", "contributed", "final", "money_mult", "xirr", "twr_cagr", "cf_adj_mdd", "sharpe", "calmar_cf", "avg_exposure"]
    lines = [
        "# Equity approach rank — flat $5k/yr",
        "",
        "Research only. Same corrected annual TopN picks as morning study; **every January = $5,000** (no step-up).",
        "",
        f"Window: {years[0]} → {years[-1]}. Total contrib = ${_fmt_num(FLAT_CONTRIB * len(years)).lstrip()} wait",
        f"Total contrib = ${FLAT_CONTRIB * len(years):,.0f}.",
        "",
        "## Stance",
        "",
        f"- {stance}",
        "",
        "## Full ranking",
        "",
        "| Rank | Book | Family | Contrib | Final | Money× | XIRR | TWR | CF-MDD | Sharpe | Calmar | AvgExp |",
        "|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    # fix botched line
    lines[5] = f"Total contrib = ${FLAT_CONTRIB * len(years):,.0f}."
    for _, r in summary.iterrows():
        lines.append(
            "| %d | %s | %s | %s | %s | %.2f× | %s | %s | %s | %s | %s | %s |"
            % (
                int(r["rank"]),
                r["label"],
                r["family"],
                _fmt_money(r["contributed"]),
                _fmt_money(r["final"]),
                float(r["money_mult"]),
                _fmt_pct(r["xirr"]),
                _fmt_pct(r["twr_cagr"]),
                _fmt_pct(r["cf_adj_mdd"]),
                _fmt_num(r["sharpe"]),
                _fmt_num(r["calmar_cf"]),
                _fmt_pct(r["avg_exposure"]),
            )
        )
    lines += ["", "## Artifacts", "", "- summary.csv, charts/equity.png, charts/rank_bars.png, equity/*.csv", ""]
    (OUT / "SUMMARY.md").write_text("\n".join(lines), encoding="utf-8")

    # email tables: top 12 + baselines
    show = summary.head(12)
    base_labs = ["Top1_alone", "Top2_alone", "Top3_alone", "QQQ_Top1", "QQQ_Top2", "QQQ_Top3", "QQQ_BH"]
    bases = summary[summary["label"].isin(base_labs)].sort_values("rank")

    def _tbl(df: pd.DataFrame) -> str:
        lines2 = ["Rank  Book                          Final         TWR    CF-MDD  Sharpe  Calmar  Exp"]
        for _, r in df.iterrows():
            lines2.append(
                f"{int(r['rank']):4d}  {str(r['label']):28s}  {_fmt_money(r['final']):>12s}  "
                f"{_fmt_pct(r['twr_cagr']):>6s}  {_fmt_pct(r['cf_adj_mdd']):>7s}  {_fmt_num(r['sharpe']):>5s}  "
                f"{_fmt_num(r['calmar_cf']):>5s}  {_fmt_pct(r['avg_exposure']):>5s}"
            )
        return "\n".join(lines2)

    body = "\n".join(
        [
            "Equity approach rank — flat $5k/yr (no step-up)",
            f"Hub: live/state/equity_approach_rank_flat5k/",
            f"Window {years[0]}–{years[-1]} · total contrib ${FLAT_CONTRIB * len(years):,.0f}",
            "",
            f"Stance: {stance}",
            "",
            "=== TOP 12 by rank_score (Calmar×2 + TWR + log(money×) + Sharpe) ===",
            _tbl(show),
            "",
            "=== Morning baselines (same flat $5k) ===",
            _tbl(bases),
            "",
            "Overlays applied to Top1_alone / Top3_alone / QQQ_Top1: SMA150/200/10mo, breadth50, vol-target, half-Kelly, fixed exp.",
        ]
    )
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")

    # html
    def _html_rows(df):
        out = []
        for _, r in df.iterrows():
            out.append(
                "<tr>"
                f"<td>{int(r['rank'])}</td><td>{html_lib.escape(str(r['label']))}</td>"
                f"<td>{html_lib.escape(str(r['family']))}</td>"
                f"<td>{_fmt_money(r['final'])}</td><td>{_fmt_pct(r['xirr'])}</td>"
                f"<td>{_fmt_pct(r['twr_cagr'])}</td><td>{_fmt_pct(r['cf_adj_mdd'])}</td>"
                f"<td>{_fmt_num(r['sharpe'])}</td><td>{_fmt_num(r['calmar_cf'])}</td>"
                f"<td>{_fmt_pct(r['avg_exposure'])}</td></tr>"
            )
        return "".join(out)

    html = f"""<!doctype html><html><body>
    <h2>Approach rank — flat $5k/yr</h2>
    <p>Hub <code>live/state/equity_approach_rank_flat5k/</code> · {years[0]}–{years[-1]} · contrib ${FLAT_CONTRIB * len(years):,.0f}</p>
    <p><b>Stance:</b> {html_lib.escape(stance)}</p>
    <h3>Top 12</h3>
    <table border="1" cellpadding="4" cellspacing="0">
    <tr><th>#</th><th>Book</th><th>Family</th><th>Final</th><th>XIRR</th><th>TWR</th><th>CF-MDD</th><th>Sharpe</th><th>Calmar</th><th>Exp</th></tr>
    {_html_rows(show)}
    </table>
    <h3>Morning baselines (flat $5k)</h3>
    <table border="1" cellpadding="4" cellspacing="0">
    <tr><th>#</th><th>Book</th><th>Family</th><th>Final</th><th>XIRR</th><th>TWR</th><th>CF-MDD</th><th>Sharpe</th><th>Calmar</th><th>Exp</th></tr>
    {_html_rows(bases)}
    </table>
    </body></html>"""
    (OUT / "EMAIL.html").write_text(html, encoding="utf-8")

    findings = {
        "stance": stance,
        "best": best.to_dict(),
        "best_wealth": best_wealth.to_dict(),
        "best_calmar": best_calmar.to_dict(),
        "flat_contrib": FLAT_CONTRIB,
        "years": years,
    }
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "findings": findings}, indent=2, default=str), encoding="utf-8")
    return {"summary": summary, "body": body, "html": html, "findings": findings}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args()
    email = (args.email or not args.no_email) and not args.no_email

    run_id = begin_run(
        run_class="backtest",
        variant_slug="equity_approach_rank_flat5k",
        instrument="EQUITIES_US",
        hub_path=str(OUT),
        engine="qqq_topn_contrib_schedule+overlays",
    )
    try:
        payload = run()
        s = payload["summary"]
        top = s.iloc[0]
        complete_run(
            run_id,
            net_usd=float(top["final"]) - float(top["contributed"]),
            sharpe=float(top["sharpe"]) if np.isfinite(top["sharpe"]) else None,
            calmar=float(top["calmar_cf"]) if np.isfinite(top["calmar_cf"]) else None,
            n_years=float(top["n_years"]) if np.isfinite(top.get("n_years", np.nan)) else None,
            meta=payload["findings"],
        )
        if email:
            rid = send_email(
                subject="potions: approach rank flat $5k/yr — research",
                body=payload["body"],
                html=payload["html"],
                to=args.to,
                attachments=[CHARTS / "equity.png", CHARTS / "rank_bars.png"],
            )
            _progress(f"email sent: {rid}")
        _progress("done")
    except Exception:
        err = traceback.format_exc()
        _progress(err)
        try:
            fail_run(run_id, notes=err[-4000:])
        except Exception:
            pass
        try:
            send_email(subject="potions: approach rank flat $5k FAILED", body=err[-4000:], to=args.to)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
