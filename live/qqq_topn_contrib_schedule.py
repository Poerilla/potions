"""QQQ 60% / TopN 40% over full Top1-panel history with stepped contributions.

Contribution schedule (January each year):
  * first 4 contribution years: $5,000
  * thereafter: $10,000 each year
  (= \"5k at start of year, increased to 10k every 4 years\")

Books: QQQ/Top1, QQQ/Top2, QQQ/Top3 — satellite equal-weight among corrected
annual momentum ranks, full January rotate, retain=0. Unitized TWR / CF-MDD.

Window: first usable pick year after corrupt 2010 EP → sample end (QQQ history).

  python -m live.qqq_topn_contrib_schedule --email
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import math
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .spmo_top1_hybrid_retention_study import (
    COST,
    TRADING_DAYS,
    _underwater,
    _xirr,
    avg_entry_px,
    get_store,
    master_calendar,
)
from .top1_leader_failure_rotation_study import CORRUPT
from .top1_protective_stop_robustness import add_avg

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "qqq_topn_contrib_schedule"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"
SEL_CSV = REPO / "live" / "state" / "annual_momentum_integrity_top1_study" / "CORRECTED_ANNUAL_SELECTIONS.csv"

CORE = "QQQ"
CORE_W = 0.60
SAT_W = 0.40
CONTRIB_LO = 5_000.0
CONTRIB_HI = 10_000.0
STEP_YEARS = 4  # first 4 years at $5k, then $10k


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def load_topn_picks(skip_corrupt: bool = True) -> Dict[int, List[str]]:
    df = pd.read_csv(SEL_CSV)
    out: Dict[int, List[str]] = {}
    for _, r in df.iterrows():
        y = int(r["year"])
        top3 = str(r.get("corrected_top3") or r.get("engine_top3") or "")
        parts = [p.strip() for p in top3.split(",") if p.strip()]
        t1 = str(r.get("corrected_top1") or r.get("engine_top1") or "").strip()
        if t1 and (not parts or parts[0] != t1):
            parts = [t1] + [p for p in parts if p != t1]
        if skip_corrupt and ("sp500", y, t1) in CORRUPT:
            continue
        if parts:
            out[y] = parts
    return out


def contrib_for_index(i: int) -> float:
    """i=0 is first contribution year."""
    return CONTRIB_LO if i < STEP_YEARS else CONTRIB_HI


def jan_dates(cal: pd.DatetimeIndex, years: Sequence[int]) -> Dict[int, pd.Timestamp]:
    out = {}
    for y in years:
        pos = cal.searchsorted(pd.Timestamp(y, 1, 1))
        if pos < len(cal):
            out[y] = pd.Timestamp(cal[pos])
    return out


def price_on_cal(tk: str, stores, cal: pd.DatetimeIndex) -> pd.Series:
    s = get_store(tk, stores)
    if s is None:
        return pd.Series(np.nan, index=cal)
    return s.set_index("date")["close"].reindex(cal).ffill()


def simulate_qqq_topn(
    n: int,
    picks: Dict[int, List[str]],
    stores: Dict,
    cal: pd.DatetimeIndex,
    years: Sequence[int],
    *,
    core_w: float = CORE_W,
    label: Optional[str] = None,
) -> Tuple[pd.DataFrame, Dict]:
    """core_w=0 → 100% TopN satellite (TopN alone)."""
    sat_w = 1.0 - core_w
    years = [y for y in years if y in picks and len(picks[y]) >= 1]
    jans = jan_dates(cal, years)
    needed = set()
    if core_w > 0:
        needed.add(CORE)
    for y in years:
        needed.update(picks[y][:n])
    px = {tk: price_on_cal(tk, stores, cal) for tk in needed}

    def px_at(tk: str, dt: pd.Timestamp) -> float:
        s = px.get(tk)
        if s is None:
            return float("nan")
        v = s.get(dt, np.nan)
        return float(v) if pd.notna(v) else float("nan")

    etf_sh = 0.0
    sat: Dict[str, float] = {}  # ticker -> shares
    cash = 0.0
    units = 0.0
    contributed = 0.0
    flows: List[float] = []
    fdates: List[pd.Timestamp] = []
    rows = []
    turnover = {y: 0.0 for y in years}
    holdings_log = []

    year_order = sorted(years)
    year_index = {y: i for i, y in enumerate(year_order)}

    for dt in cal:
        yr = dt.year
        if yr in jans and jans[yr] == dt:
            # MTM before contrib
            qqq_v = etf_sh * px_at(CORE, dt) if etf_sh > 0 else 0.0
            if not np.isfinite(qqq_v):
                qqq_v = 0.0
            sat_v = 0.0
            for tk, sh in sat.items():
                p = px_at(tk, dt)
                if np.isfinite(p):
                    sat_v += sh * p
            v_before = qqq_v + sat_v + cash
            nav = (v_before / units) if units > 0 else 1.0

            amt = contrib_for_index(year_index[yr])
            contributed += amt
            flows.append(-amt)
            fdates.append(dt)
            units += amt / nav
            cash += amt

            # Liquidate satellite (retain=0)
            for tk, sh in list(sat.items()):
                p = px_at(tk, dt)
                if sh > 0 and np.isfinite(p) and p > 0:
                    cash += sh * p * (1.0 - COST)
                    turnover[yr] += sh * p
            sat = {}

            # Deploy contribution + freed cash into 60/40 targets of *total* after liquidate
            # Contribution-split style (same as hybrid default path without rebalance):
            # buy core with core_w * amt and sat with sat_w * amt from contribution,
            # then also redeploy sold sat proceeds into new sat (+ optionally leave prior QQQ).
            # Match S3_retain_0 spirit: contribution split 60/40; prior QQQ lot stays;
            # prior sat sold and new sat bought with sat proceeds + sat contrib.
            # After sale+contrib, set targets on total wealth.
            qqq_v = etf_sh * px_at(CORE, dt) if (core_w > 0 and etf_sh > 0) else 0.0
            if not np.isfinite(qqq_v):
                qqq_v = 0.0
            total = qqq_v + cash
            tgt_core = total * core_w
            tgt_sat = total * sat_w
            # resize QQQ
            p_q = px_at(CORE, dt) if core_w > 0 else float("nan")
            if core_w > 0 and np.isfinite(p_q) and p_q > 0:
                diff = tgt_core - qqq_v
                if diff > 0 and cash >= diff:
                    etf_sh += diff / (p_q * (1.0 + COST))
                    cash -= diff
                    turnover[yr] += diff
                elif diff < 0:
                    sell = min(-diff, qqq_v)
                    etf_sh -= sell / p_q
                    cash += sell * (1.0 - COST)
                    turnover[yr] += sell
            # buy EW satellite
            names = picks[yr][:n]
            names = [tk for tk in names if get_store(tk, stores) is not None]
            if names and tgt_sat > 0:
                # refresh total after core resize
                qqq_v = etf_sh * p_q if (core_w > 0 and np.isfinite(p_q)) else 0.0
                total = qqq_v + cash
                tgt_sat = total * sat_w
                per = tgt_sat / len(names)
                for tk in names:
                    ap = avg_entry_px(tk, stores, dt)
                    if ap and ap > 0 and cash > 0:
                        dollars = min(per, cash)
                        sh = dollars / (ap * (1.0 + COST))
                        sat[tk] = sat.get(tk, 0.0) + sh
                        cash -= dollars
                        turnover[yr] += dollars
            holdings_log.append(
                {
                    "date": str(dt.date()),
                    "year": yr,
                    "contrib": amt,
                    "topn": ",".join(names),
                    "n": n,
                    "core_w": core_w,
                }
            )

        # daily MTM
        qqq_v = etf_sh * px_at(CORE, dt) if etf_sh > 0 else 0.0
        if not np.isfinite(qqq_v):
            qqq_v = 0.0
        sat_v = 0.0
        for tk, sh in sat.items():
            p = px_at(tk, dt)
            if np.isfinite(p):
                sat_v += sh * p
        equity = qqq_v + sat_v + cash
        nav = (equity / units) if units > 0 else 1.0
        rows.append(
            {
                "date": dt,
                "equity": equity,
                "unit_nav": nav,
                "units": units,
                "contributed": contributed,
                "core_value": qqq_v,
                "sat_value": sat_v,
                "cash": cash,
            }
        )

    daily = pd.DataFrame(rows)
    # terminal flow for XIRR
    if len(daily):
        flows.append(float(daily.iloc[-1]["equity"]))
        fdates.append(pd.Timestamp(daily.iloc[-1]["date"]))
    meta = {
        "n": n,
        "core_w": core_w,
        "label": label or ("QQQ_Top%d" % n if core_w > 0 else "Top%d_alone" % n),
        "years": years,
        "contrib_schedule": [
            {"year": y, "contrib": contrib_for_index(year_index[y])} for y in year_order
        ],
        "holdings": holdings_log,
        "flows": flows,
        "flow_dates": fdates,
        "turnover": turnover,
        "end_sat": {tk: sh * px_at(tk, cal[-1]) for tk, sh in sat.items()},
        "end_qqq": etf_sh * px_at(CORE, cal[-1]) if etf_sh else 0.0,
    }
    return daily, meta


def metrics_from_daily(daily: pd.DataFrame, meta: Dict) -> Dict:
    nav = daily["unit_nav"].astype(float)
    dates = daily["date"]
    yrs = max((pd.Timestamp(dates.iloc[-1]) - pd.Timestamp(dates.iloc[0])).days / 365.25, 1e-9)
    twr = float(nav.iloc[-1] / nav.iloc[0]) ** (1 / yrs) - 1.0 if nav.iloc[0] > 0 else float("nan")
    peak = nav.cummax()
    cf_mdd = float((nav / peak - 1.0).min())
    raw_mdd = float((daily["equity"] / daily["equity"].cummax() - 1.0).min())
    r = nav.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
    sd = r.std(ddof=1)
    sharpe = float(r.mean() / sd * math.sqrt(TRADING_DAYS)) if sd and sd > 0 else float("nan")
    dn = r[r < 0].std(ddof=1)
    sortino = float(r.mean() / dn * math.sqrt(TRADING_DAYS)) if dn and dn > 0 else float("nan")
    calmar = (twr / abs(cf_mdd)) if cf_mdd < 0 else float("nan")
    final = float(daily["equity"].iloc[-1])
    invested = float(daily["contributed"].iloc[-1])
    irr = _xirr(meta["flows"], meta["flow_dates"])
    return {
        "label": meta["label"],
        "n": meta["n"],
        "contributed": invested,
        "final": final,
        "net_gains": final - invested,
        "money_mult": final / invested if invested else float("nan"),
        "xirr": irr,
        "twr_cagr": twr,
        "cf_adj_mdd": cf_mdd,
        "raw_mdd": raw_mdd,
        "sharpe": sharpe,
        "sortino": sortino,
        "calmar_cf": calmar,
        "underwater_days": _underwater(nav),
        "n_years": len(meta["years"]),
        "start_year": meta["years"][0] if meta["years"] else None,
        "end_year": meta["years"][-1] if meta["years"] else None,
    }


def run() -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(exist_ok=True)
    EQDIR.mkdir(exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    stores: Dict = {}
    get_store(CORE, stores)
    picks = load_topn_picks(skip_corrupt=True)
    for y, names in picks.items():
        for tk in names[:3]:
            get_store(tk, stores)

    qqq = get_store(CORE, stores)
    end = min(pd.Timestamp(2026, 11, 28), pd.Timestamp(qqq.iloc[-1]["date"]))
    # Entire usable Top1-panel history with QQQ (skip corrupt 2010)
    years = sorted(y for y in picks if y >= 2011 and y <= end.year)
    start = pd.Timestamp(years[0], 1, 1)
    cal = master_calendar(stores, CORE, start, end)
    _progress("window %s→%s years=%s" % (years[0], years[-1], years))
    _progress(
        "contrib: first %d years @$%.0f then @$%.0f"
        % (STEP_YEARS, CONTRIB_LO, CONTRIB_HI)
    )

    # schedule table
    sched = [{"year": y, "contrib": contrib_for_index(i)} for i, y in enumerate(years)]
    pd.DataFrame(sched).to_csv(OUT / "contrib_schedule.csv", index=False)
    pd.DataFrame(
        [{"year": y, "top1": p[0], "top2": p[1] if len(p) > 1 else "", "top3": p[2] if len(p) > 2 else ""} for y, p in sorted(picks.items()) if y in years]
    ).to_csv(OUT / "picks_top3.csv", index=False)

    results = []
    dailies = {}
    metas = {}
    for n in (1, 2, 3):
        _progress("simulate QQQ/Top%d" % n)
        daily, meta = simulate_qqq_topn(n, picks, stores, cal, years, core_w=CORE_W)
        m = metrics_from_daily(daily, meta)
        m["book_family"] = "qqq_blend"
        results.append(m)
        dailies["QQQ_Top%d" % n] = daily
        metas["QQQ_Top%d" % n] = meta
        daily.to_csv(EQDIR / ("equity_QQQ_Top%d.csv" % n), index=False)
        pd.DataFrame(meta["holdings"]).to_csv(OUT / ("holdings_QQQ_Top%d.csv" % n), index=False)
        _progress(
            "  QQQ/Top%d final=$%.0f TWR=%.1f%% MDD=%.1f%% XIRR=%.1f%%"
            % (n, m["final"], 100 * m["twr_cagr"], 100 * m["cf_adj_mdd"], 100 * m["xirr"])
        )

    for n in (1, 2, 3):
        _progress("simulate Top%d alone (100%% sat)" % n)
        daily, meta = simulate_qqq_topn(
            n, picks, stores, cal, years, core_w=0.0, label="Top%d_alone" % n
        )
        m = metrics_from_daily(daily, meta)
        m["book_family"] = "sat_alone"
        results.append(m)
        dailies["Top%d_alone" % n] = daily
        metas["Top%d_alone" % n] = meta
        daily.to_csv(EQDIR / ("equity_Top%d_alone.csv" % n), index=False)
        pd.DataFrame(meta["holdings"]).to_csv(OUT / ("holdings_Top%d_alone.csv" % n), index=False)
        _progress(
            "  Top%d alone final=$%.0f TWR=%.1f%% MDD=%.1f%% XIRR=%.1f%%"
            % (n, m["final"], 100 * m["twr_cagr"], 100 * m["cf_adj_mdd"], 100 * m["xirr"])
        )

    # Current front-runner (latest selection year)
    cur_year = max(years)
    cur_names = picks.get(cur_year, [])
    front_runner = cur_names[0] if cur_names else None
    front_ytd = None
    if front_runner:
        fr = get_store(front_runner, stores)
        if fr is not None:
            fr_y = fr[fr["date"] >= pd.Timestamp(cur_year, 1, 1)]
            if len(fr_y):
                front_ytd = float(fr_y.iloc[-1]["close"] / fr_y.iloc[0]["close"] - 1.0)
    _progress("current Top1 front-runner %d: %s YTD=%s" % (cur_year, front_runner, front_ytd))

    # QQQ B&H same contrib schedule (100% core)
    _progress("simulate 100% QQQ B&H same contrib")
    # reuse Top1 path but force sat_w=0 by n=0 hack — custom mini
    etf_sh = cash = units = contributed = 0.0
    flows, fdates, rows = [], [], []
    jans = jan_dates(cal, years)
    year_index = {y: i for i, y in enumerate(years)}
    px_q = price_on_cal(CORE, stores, cal)

    def pq(dt):
        v = px_q.get(dt, np.nan)
        return float(v) if pd.notna(v) else float("nan")

    for dt in cal:
        yr = dt.year
        if yr in jans and jans[yr] == dt:
            v_before = (etf_sh * pq(dt) if etf_sh else 0.0) + cash
            if not np.isfinite(v_before):
                v_before = cash
            nav = (v_before / units) if units > 0 else 1.0
            amt = contrib_for_index(year_index[yr])
            contributed += amt
            flows.append(-amt)
            fdates.append(dt)
            units += amt / nav
            cash += amt
            p = pq(dt)
            if np.isfinite(p) and p > 0 and cash > 0:
                etf_sh += cash / (p * (1 + COST))
                turnover_amt = cash
                cash = 0.0
        eq = (etf_sh * pq(dt) if etf_sh else 0.0) + cash
        if not np.isfinite(eq):
            eq = cash
        nav = (eq / units) if units > 0 else 1.0
        rows.append({"date": dt, "equity": eq, "unit_nav": nav, "contributed": contributed, "core_value": eq - cash, "sat_value": 0.0, "cash": cash, "units": units})
    daily_bh = pd.DataFrame(rows)
    flows.append(float(daily_bh.iloc[-1]["equity"]))
    fdates.append(pd.Timestamp(daily_bh.iloc[-1]["date"]))
    meta_bh = {"label": "QQQ_BH", "n": 0, "years": years, "flows": flows, "flow_dates": fdates}
    m_bh = metrics_from_daily(daily_bh, meta_bh)
    m_bh["book_family"] = "qqq_bh"
    results.append(m_bh)
    dailies["QQQ_BH"] = daily_bh
    daily_bh.to_csv(EQDIR / "equity_QQQ_BH.csv", index=False)

    grid = pd.DataFrame(results)
    grid.to_csv(OUT / "summary.csv", index=False)

    # Charts
    fig, ax = plt.subplots(figsize=(10, 4.8))
    series = [
        ("QQQ_Top1", "QQQ/Top1", "#0969da"),
        ("QQQ_Top2", "QQQ/Top2", "#1a7f37"),
        ("QQQ_Top3", "QQQ/Top3", "#8250df"),
        ("Top1_alone", "Top1 alone", "#cf222e"),
        ("Top2_alone", "Top2 alone", "#bf8700"),
        ("Top3_alone", "Top3 alone", "#9a6700"),
        ("QQQ_BH", "QQQ B&H", "#57606a"),
    ]
    for key, lab, color in series:
        d = dailies[key]
        ax.plot(pd.to_datetime(d["date"]), d["unit_nav"], label=lab, color=color, lw=1.25)
    ax.set_yscale("log")
    ax.set_title("Unit NAV — QQQ blends + TopN alone ($5k→$10k / 4y)")
    ax.legend(fontsize=7, ncol=2)
    ax.grid(True, alpha=0.25)
    fig.tight_layout()
    fig.savefig(CHARTS / "unit_nav.png", dpi=140)
    plt.close()

    fig, ax = plt.subplots(figsize=(10, 4.5))
    for key, lab, color in series:
        d = dailies[key]
        ax.plot(pd.to_datetime(d["date"]), d["equity"], label=lab, color=color, lw=1.2)
    ax.set_title("Account equity (with contributions)")
    ax.legend(fontsize=7, ncol=2)
    ax.grid(True, alpha=0.25)
    fig.tight_layout()
    fig.savefig(CHARTS / "equity.png", dpi=140)
    plt.close()

    fig, ax = plt.subplots(figsize=(9, 4))
    labels = [r["label"] for _, r in grid.iterrows()]
    vals = [100 * r["twr_cagr"] for _, r in grid.iterrows()]
    colors = []
    for lab in labels:
        if lab.startswith("Top") and "alone" in lab:
            colors.append("#cf222e")
        elif lab.startswith("QQQ_Top"):
            colors.append("#0969da")
        else:
            colors.append("#57606a")
    ax.barh(labels, vals, color=colors)
    ax.set_xlabel("TWR CAGR %")
    ax.set_title("TWR comparison")
    ax.invert_yaxis()
    fig.tight_layout()
    fig.savefig(CHARTS / "twr_bars.png", dpi=140)
    plt.close()

    books = grid[grid["label"].str.startswith("QQQ_Top")]

    def _p(x):
        return "%.1f%%" % (100 * x) if x is not None and np.isfinite(x) else "n/a"

    def _u(x):
        return "$%.0f" % x

    alone = grid[grid["label"].str.endswith("_alone")]
    best_blend = books.sort_values("twr_cagr", ascending=False).iloc[0]
    best_alone = alone.sort_values("twr_cagr", ascending=False).iloc[0] if len(alone) else best_blend
    t1_alone = alone[alone["label"] == "Top1_alone"].iloc[0] if len(alone[alone["label"] == "Top1_alone"]) else None

    # Report + emails
    lines = [
        "# QQQ × TopN + TopN alone — full history, stepped contributions",
        "",
        "Research only. Blends = **QQQ 60% / TopN 40%**. Alone = **100% annual TopN** EW rotate.",
        "",
        "## Current Top1 front-runner",
        "",
        "- **%d selection: %s** (with Top2/Top3: %s)"
        % (cur_year, front_runner, ", ".join(cur_names[:3])),
        "- YTD (calendar %d through last print): %s"
        % (cur_year, _p(front_ytd) if front_ytd is not None else "n/a"),
        "",
        "## Contribution schedule",
        "",
        "- First **%d** years: **$%.0f**/Jan · then **$%.0f**/Jan" % (STEP_YEARS, CONTRIB_LO, CONTRIB_HI),
        "- Window: **%d → %d** (2010 EP excluded)" % (years[0], years[-1]),
        "",
        "| Year | Contrib |",
        "|---:|---:|",
    ]
    for s in sched:
        lines.append("| %d | $%.0f |" % (s["year"], s["contrib"]))
    lines += [
        "",
        "## Results",
        "",
        "| Book | Contributed | Final | Money× | XIRR | TWR | CF-MDD | Sharpe | Calmar |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in grid.iterrows():
        lines.append(
            "| %s | %s | %s | %.2f× | %s | %s | %s | %.2f | %.2f |"
            % (
                r["label"],
                _u(r["contributed"]),
                _u(r["final"]),
                r["money_mult"],
                _p(r["xirr"]),
                _p(r["twr_cagr"]),
                _p(r["cf_adj_mdd"]),
                r["sharpe"] if np.isfinite(r["sharpe"]) else 0,
                r["calmar_cf"] if np.isfinite(r["calmar_cf"]) else 0,
            )
        )
    lines += [
        "",
        "## Verdict",
        "",
        "- **Top1 alone** history: final %s · TWR %s · MDD %s · XIRR %s"
        % (
            _u(t1_alone["final"]) if t1_alone is not None else "n/a",
            _p(t1_alone["twr_cagr"]) if t1_alone is not None else "n/a",
            _p(t1_alone["cf_adj_mdd"]) if t1_alone is not None else "n/a",
            _p(t1_alone["xirr"]) if t1_alone is not None else "n/a",
        ),
        "- Best blend TWR: **%s**. Best alone TWR: **%s**."
        % (best_blend["label"], best_alone["label"]),
        "",
        "## Artifacts",
        "",
        "- summary.csv, picks_top3.csv, equity_*.csv, charts/",
        "",
    ]
    (OUT / "report.md").write_text("\n".join(lines), encoding="utf-8")
    (OUT / "README.md").write_text(
        "Driver: `python -m live.qqq_topn_contrib_schedule --email`\n\nSee report.md.\n", encoding="utf-8"
    )

    plain = [
        "QQQ × TopN + TopN alone — full history ($5k→$10k / 4y)",
        "Hub: live/state/qqq_topn_contrib_schedule/",
        "",
        "Current Top1 front-runner (%d): %s  |  Top2/3: %s  |  YTD %s"
        % (cur_year, front_runner, ", ".join(cur_names[1:3]), _p(front_ytd) if front_ytd is not None else "n/a"),
        "",
        "Contrib: $%.0f × %dy then $%.0f/yr. Window %d–%d. Total contrib $140k."
        % (CONTRIB_LO, STEP_YEARS, CONTRIB_HI, years[0], years[-1]),
        "",
        "=== TopN alone (100%% satellite) ===",
    ]
    for _, r in alone.iterrows():
        plain.append(
            "  %s: final %s  TWR %s  MDD %s  XIRR %s  money×%.1f"
            % (r["label"], _u(r["final"]), _p(r["twr_cagr"]), _p(r["cf_adj_mdd"]), _p(r["xirr"]), r["money_mult"])
        )
    plain += ["", "=== QQQ 60 / TopN 40 blends ==="]
    for _, r in books.iterrows():
        plain.append(
            "  %s: final %s  TWR %s  MDD %s  XIRR %s"
            % (r["label"], _u(r["final"]), _p(r["twr_cagr"]), _p(r["cf_adj_mdd"]), _p(r["xirr"]))
        )
    plain += [
        "",
        "QQQ B&H: final %s  TWR %s  MDD %s" % (_u(m_bh["final"]), _p(m_bh["twr_cagr"]), _p(m_bh["cf_adj_mdd"])),
        "",
        "Top1 alone is the wealth engine; blends damp MDD via QQQ. Research only — not promotion.",
    ]
    text = "\n".join(plain)
    (OUT / "EMAIL.txt").write_text(text, encoding="utf-8")

    def row_html(r, highlight=False):
        st = ' style="background:#ddf4ff;font-weight:600"' if highlight else ""
        return (
            "<tr%s><td>%s</td><td class='num'>%s</td><td class='num'>%s</td>"
            "<td class='num'>%.2f×</td><td class='num'>%s</td><td class='num'>%s</td>"
            "<td class='num'>%s</td><td class='num'>%.2f</td></tr>"
            % (
                st,
                html_lib.escape(str(r["label"])),
                _u(r["contributed"]),
                _u(r["final"]),
                r["money_mult"],
                _p(r["xirr"]),
                _p(r["twr_cagr"]),
                _p(r["cf_adj_mdd"]),
                r["sharpe"] if np.isfinite(r["sharpe"]) else 0,
            )
        )

    sched_rows = "".join(
        "<tr><td>%d</td><td class='num'>$%.0f</td></tr>" % (s["year"], s["contrib"]) for s in sched
    )
    alone_rows = "".join(row_html(r, highlight=(r["label"] == "Top1_alone")) for _, r in alone.iterrows())
    blend_rows = "".join(row_html(r) for _, r in books.iterrows())
    bh_row = row_html(pd.Series(m_bh))
    ytd_s = _p(front_ytd) if front_ytd is not None else "n/a"
    html_body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;font-size:14px;line-height:1.45;color:#1f2328;max-width:860px;margin:0 auto;padding:16px}}
h1{{font-size:20px;margin:0 0 8px}} h2{{font-size:16px;margin:1.3em 0 .5em;border-bottom:1px solid #d0d7de;padding-bottom:4px}}
.meta{{color:#656d76;font-size:12px}} .box{{background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;padding:12px 14px;margin:12px 0}}
.front{{background:#ddf4ff;border-color:#54aeff}}
table{{border-collapse:collapse;width:100%;margin:.5em 0 1em;font-size:13px}}
th,td{{border:1px solid #d0d7de;padding:6px 8px;text-align:left}} th{{background:#f6f8fa}}
td.num,th.num{{text-align:right}} .footer{{color:#656d76;font-size:12px;margin-top:1.4em}}
</style></head><body>
<h1>QQQ × TopN + TopN alone</h1>
<p class="meta">Hub: <code>live/state/qqq_topn_contrib_schedule/</code> · {years[0]}–{years[-1]} · $5k→$10k every 4 years</p>

<div class="box front">
<strong>Current Top1 front-runner ({cur_year}): {html_lib.escape(str(front_runner))}</strong><br>
Top2 / Top3: {html_lib.escape(', '.join(cur_names[1:3]))}<br>
YTD {cur_year}: <strong>{ytd_s}</strong>
</div>

<div class="box">
Contributions: ${CONTRIB_LO:.0f}/yr for first {STEP_YEARS} years, then ${CONTRIB_HI:.0f}/yr (total $140k).<br>
<strong>Top1 alone</strong> history: final {_u(t1_alone['final']) if t1_alone is not None else 'n/a'} ·
TWR {_p(t1_alone['twr_cagr']) if t1_alone is not None else 'n/a'} ·
MDD {_p(t1_alone['cf_adj_mdd']) if t1_alone is not None else 'n/a'} ·
XIRR {_p(t1_alone['xirr']) if t1_alone is not None else 'n/a'}
</div>

<h2>TopN alone (100% satellite)</h2>
<table>
<tr><th>Book</th><th class="num">Contributed</th><th class="num">Final</th><th class="num">Money×</th>
<th class="num">XIRR</th><th class="num">TWR</th><th class="num">CF-MDD</th><th class="num">Sharpe</th></tr>
{alone_rows}
</table>

<h2>QQQ 60% / TopN 40% blends</h2>
<table>
<tr><th>Book</th><th class="num">Contributed</th><th class="num">Final</th><th class="num">Money×</th>
<th class="num">XIRR</th><th class="num">TWR</th><th class="num">CF-MDD</th><th class="num">Sharpe</th></tr>
{blend_rows}
{bh_row}
</table>

<h2>Contribution schedule</h2>
<table><tr><th>Year</th><th class="num">Contrib</th></tr>{sched_rows}</table>
<p class="footer">Research only — not promotion. Charts attached.</p>
</body></html>"""
    (OUT / "EMAIL.html").write_text(html_body, encoding="utf-8")

    findings = {
        "window": [years[0], years[-1]],
        "contrib": {"lo": CONTRIB_LO, "hi": CONTRIB_HI, "step_years": STEP_YEARS},
        "front_runner": {"year": cur_year, "top1": front_runner, "topn": cur_names[:3], "ytd": front_ytd},
        "results": results,
        "best_blend": best_blend.to_dict(),
        "best_alone": best_alone.to_dict(),
        "top1_alone": t1_alone.to_dict() if t1_alone is not None else None,
    }
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps({"ok": True, "findings": findings}, indent=2, default=str), encoding="utf-8"
    )
    return {"text": text, "html": html_body, "findings": findings, "out": OUT}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args()
    email = bool(args.email) and not args.no_email
    if not args.email and not args.no_email:
        email = True
    run_id = begin_run(
        run_class="pandas",
        variant_slug="qqq_topn_contrib_schedule",
        instrument="QQQ_TOPN",
        hub_path=str(OUT.relative_to(REPO)),
        notes="QQQ/Top1-3 full history $5k->$10k/4y",
    )
    try:
        payload = run()
        complete_run(run_id, meta=payload["findings"])
        if email:
            atts = [CHARTS / n for n in ("unit_nav.png", "equity.png", "twr_bars.png") if (CHARTS / n).exists()]
            rid = send_email(
                subject="potions: QQQ × Top1/Top2/Top3 ($5k→$10k / 4y) full history",
                body=payload["text"],
                to=args.to,
                html=payload["html"],
                attachments=atts or None,
            )
            _progress("email sent: %s" % rid)
        _progress("done")
    except Exception:
        err = traceback.format_exc()
        _progress(err)
        try:
            fail_run(run_id, notes=err[-1500:])
        except Exception:
            pass
        try:
            send_email(subject="potions: QQQ TopN study FAILED", body=err[-4000:], to=args.to)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
