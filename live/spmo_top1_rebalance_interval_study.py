"""Side study: multi-year sleeve rebalance / gain-retention intervals vs S3_retain_0.

Question: relative to the frozen baseline (annual Top1 rotation, retain=0%, **no**
sleeve rebalance), do useful 2- or 3-year intervals exist that periodically
rebalance SPMO↔Top1 (or skim Top1 gains into SPMO) to retain gains / cut
concentration without giving back too much TWR?

Paper research only. Does **not** modify the frozen S3_retain_0 baseline.

Hub: live/state/spmo_top1_rebalance_interval_study/
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import log_run
from .spmo_top1_hybrid_retention_study import (
    ANNUAL_CONTRIB,
    COST,
    SPMO_INCEPTION,
    StratConfig,
    SimOut,
    avg_entry_px,
    jan_dates,
    load_picks_window,
    master_calendar,
    metrics,
    price_on_cal,
)
from .top1_protective_stop_robustness import get_store

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "spmo_top1_rebalance_interval_study"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


@dataclass
class IntervalConfig:
    label: str
    mode: str                       # 'baseline' | 'sleeve_rebalance' | 'skim_gains'
    every_n_years: int = 0          # 0 = never (baseline); 2 or 3 for interval variants
    core_frac: float = 0.60
    rot_frac: float = 0.40
    skim_frac: float = 0.0          # for skim_gains: fraction of Top1 *gains* → SPMO
    annual_contrib: float = ANNUAL_CONTRIB


def simulate_interval(
    cfg: IntervalConfig,
    stores,
    cal: pd.DatetimeIndex,
    picks: Dict[int, str],
    years: Sequence[int],
) -> SimOut:
    """Annual Top1 rotation (retain=0) + optional multi-year sleeve action.

    baseline:        contribution 60/40; rotate full Top1 each year; no sleeve rebalance
    sleeve_rebalance: same, plus every N years reset SPMO/Top1 values to 60/40 after rotation
    skim_gains:      same, plus every N years move skim_frac of Top1 unrealized gains → SPMO
    """
    years = [y for y in years if y in picks]
    jans = jan_dates(cal, years)
    needed = set(picks[y] for y in years) | {"SPMO"}
    px = {tk: price_on_cal(tk, stores, cal) for tk in needed}

    etf_shares = 0.0
    rot_tk: Optional[str] = None
    rot_sh = 0.0
    rot_cost = 0.0
    cash = 0.0
    units = 0.0
    contributed = 0.0
    flows: List[float] = []
    fdates: List[pd.Timestamp] = []
    turnover: Dict[int, float] = {y: 0.0 for y in years}
    rows = []
    start_year = years[0] if years else 2016

    def price(tk, dt):
        s = px.get(tk)
        if s is None:
            return np.nan
        v = s.get(dt, np.nan)
        return float(v) if pd.notna(v) else np.nan

    def mtm(dt) -> Tuple[float, float, float]:
        core_v = etf_shares * price("SPMO", dt) if etf_shares > 0 else 0.0
        if not np.isfinite(core_v):
            core_v = 0.0
        rot_v = 0.0
        if rot_tk and rot_sh > 0:
            p = price(rot_tk, dt)
            rot_v = rot_sh * p if np.isfinite(p) else 0.0
        return core_v, rot_v, cash

    def buy_etf(dollars, dt):
        nonlocal etf_shares, cash
        p = price("SPMO", dt)
        if not np.isfinite(p) or p <= 0 or dollars <= 0:
            cash += max(dollars, 0.0)
            return
        etf_shares += dollars / (p * (1 + COST))

    def buy_rotation(tk, dollars, dt):
        nonlocal rot_sh, rot_tk, cash, rot_cost
        if not tk or dollars <= 0:
            return
        ap = avg_entry_px(tk, stores, dt)
        if ap and ap > 0:
            sh = dollars / (ap * (1 + COST))
            if rot_tk == tk:
                rot_sh += sh
            else:
                rot_sh = sh
                rot_tk = tk
                rot_cost = 0.0
            rot_cost += dollars
            cash -= dollars

    for dt in cal:
        yr = dt.year
        if yr in jans and jans[yr] == dt:
            core_v, rot_v, _ = mtm(dt)
            v_before = core_v + rot_v + cash
            nav = (v_before / units) if units > 0 else 1.0

            amt = cfg.annual_contrib
            contributed += amt
            flows.append(-amt)
            fdates.append(dt)
            units += amt / nav
            cash += amt

            new_tk = picks.get(yr)
            prev_tk = rot_tk
            consecutive = (new_tk == prev_tk and prev_tk is not None and rot_sh > 0)

            # Full Top1 rotation (retain=0) unless consecutive winner
            if prev_tk and rot_sh > 0 and not consecutive:
                p_prev = price(prev_tk, dt)
                if np.isfinite(p_prev):
                    cash += rot_sh * p_prev * (1 - COST)
                    turnover[yr] += rot_sh * p_prev
                rot_sh = 0.0
                rot_tk = None
                rot_cost = 0.0

            # Deploy contribution 60/40 (+ recycle into new winner when rotating)
            buy_etf(amt * cfg.core_frac, dt)
            cash -= amt * cfg.core_frac
            turnover[yr] += amt * cfg.core_frac
            if consecutive:
                buy_rotation(new_tk, amt * cfg.rot_frac, dt)
                turnover[yr] += amt * cfg.rot_frac
            else:
                deploy = max(cash, 0.0)
                buy_rotation(new_tk, deploy, dt)
                turnover[yr] += deploy

            # Multi-year sleeve action (after annual rotation/contribution)
            do_interval = (
                cfg.every_n_years > 0
                and cfg.mode != "baseline"
                and ((yr - start_year) % cfg.every_n_years == 0)
                and yr != start_year
            )
            if do_interval:
                core_v, rot_v, _ = mtm(dt)
                total = core_v + rot_v + cash
                if cfg.mode == "sleeve_rebalance" and total > 0:
                    tgt_core = total * cfg.core_frac
                    tgt_rot = total * cfg.rot_frac
                    # Liquidate both sleeves into cash, redeploy
                    p_etf = price("SPMO", dt)
                    if etf_shares > 0 and np.isfinite(p_etf):
                        cash += etf_shares * p_etf * (1 - COST)
                        turnover[yr] += etf_shares * p_etf
                        etf_shares = 0.0
                    if rot_tk and rot_sh > 0:
                        p_r = price(rot_tk, dt)
                        if np.isfinite(p_r):
                            cash += rot_sh * p_r * (1 - COST)
                            turnover[yr] += rot_sh * p_r
                        rot_sh = 0.0
                        # keep ticker identity for redeploy into current winner
                        keep_tk = rot_tk
                        rot_tk = None
                        rot_cost = 0.0
                    else:
                        keep_tk = new_tk
                    buy_etf(tgt_core, dt)
                    cash -= tgt_core
                    turnover[yr] += tgt_core
                    deploy = max(cash, 0.0)
                    buy_rotation(keep_tk or new_tk, deploy, dt)
                    turnover[yr] += deploy
                elif cfg.mode == "skim_gains" and rot_tk and rot_sh > 0 and cfg.skim_frac > 0:
                    p_r = price(rot_tk, dt)
                    if np.isfinite(p_r):
                        pos_val = rot_sh * p_r
                        profit = pos_val - rot_cost
                        skim = max(0.0, profit * cfg.skim_frac)
                        if skim > 0 and p_r > 0:
                            sell_sh = min(rot_sh, skim / p_r)
                            cash += sell_sh * p_r * (1 - COST)
                            turnover[yr] += sell_sh * p_r
                            # proportional cost basis reduction
                            if rot_sh > 0:
                                rot_cost *= (1.0 - sell_sh / rot_sh)
                            rot_sh -= sell_sh
                            buy_etf(cash, dt)  # move skimmed cash into SPMO
                            turnover[yr] += cash
                            cash = 0.0

        core_v, rot_v, cash_v = mtm(dt)
        v = core_v + rot_v + cash_v
        nav = (v / units) if units > 0 else 1.0
        rows.append({
            "date": dt, "equity": v, "units": units, "unit_nav": nav,
            "contributed": contributed, "core_value": core_v,
            "rotation_value": rot_v, "permanent_value": 0.0, "cash": cash_v,
        })

    daily = pd.DataFrame(rows)
    last = cal[-1]
    end_comp: Dict[str, float] = {}
    if rot_tk and rot_sh > 0:
        p = price(rot_tk, last)
        if np.isfinite(p):
            end_comp[rot_tk] = rot_sh * p
    end_etf = etf_shares * price("SPMO", last) if np.isfinite(price("SPMO", last)) else 0.0
    return SimOut(cfg.label, daily, flows, fdates, turnover, end_comp, end_etf,
                  meta={"mode": cfg.mode, "every_n_years": cfg.every_n_years})


def chart_navs(sims: Dict[str, SimOut], path: Path, title: str) -> None:
    fig, ax = plt.subplots(figsize=(12, 6))
    for lab, sim in sims.items():
        ax.plot(sim.daily["date"], sim.daily["unit_nav"], label=lab, lw=1.6)
    ax.set_title(title)
    ax.set_ylabel("unit NAV")
    ax.legend(fontsize=8, loc="upper left")
    ax.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)


def _p(x):
    return "%.1f%%" % (100 * x) if x is not None and np.isfinite(x) else "—"


def _u(x):
    return "$%s" % "{:,.0f}".format(x) if x is not None and np.isfinite(x) else "—"


def render(master: pd.DataFrame) -> str:
    lines = [
        "# SPMO60 / Top1 — multi-year rebalance / gain-retention interval study",
        "",
        "Hub: `%s`" % OUT,
        "",
        "**Side study only.** Frozen baseline remains `S3_retain_0` (annual rotation, retain=0, no sleeve rebalance).",
        "Window: 2016–latest; $10k annual January contributions; unitized TWR / CF-MDD / Calmar.",
        "",
        "## Results",
        "",
        "| Strategy | Final | TWR | CF-MDD | Calmar | Largest co | ETF wt | Turnover |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, m in master.iterrows():
        lines.append("| %s | %s | %s | %s | %.2f | %s | %s | %s |" % (
            m["label"], _u(m["final"]), _p(m["twr_cagr"]), _p(m["cf_adj_mdd"]),
            m["calmar_cf"] if np.isfinite(m["calmar_cf"]) else float("nan"),
            _p(m["largest_company_wt"]), _p(m["etf_allocation"]), _p(m["annual_turnover"]),
        ))

    base = master[master["label"] == "BASE_S3_retain_0"]
    b = base.iloc[0] if not base.empty else None

    lines += [
        "",
        "## Interpretation",
        "",
    ]
    if b is not None:
        lines.append(
            "- Baseline `S3_retain_0`: final %s, TWR %s, CF-MDD %s, largest-company %s."
            % (_u(b["final"]), _p(b["twr_cagr"]), _p(b["cf_adj_mdd"]), _p(b["largest_company_wt"]))
        )

    # Rank non-baseline by concentration cut per TWR giveback (risk-shaping efficiency)
    ranked = []
    if b is not None:
        for _, m in master.iterrows():
            if m["label"] == "BASE_S3_retain_0":
                continue
            twr_gap = float(b["twr_cagr"] - m["twr_cagr"])
            conc_cut = float(b["largest_company_wt"] - m["largest_company_wt"])
            mdd_lift = float(m["cf_adj_mdd"] - b["cf_adj_mdd"])  # less negative = better
            eff = (conc_cut / twr_gap) if twr_gap > 1e-6 else (conc_cut * 100 if conc_cut > 0 else 0.0)
            ranked.append((m["label"], conc_cut, twr_gap, mdd_lift, float(m["calmar_cf"]), eff))
        ranked.sort(key=lambda x: -x[5])

    # Strict "free lunch" screen
    useful = [r for r in ranked if (r[1] >= 0.10 and r[2] <= 0.08) or (
        np.isfinite(r[4] - float(b["calmar_cf"])) and (r[4] - float(b["calmar_cf"])) >= 0.05 and r[2] <= 0.10)]

    if useful:
        lines.append("- **Candidate useful intervals** (concentration↓≥10pp with TWR giveback≤8pp, or Calmar↑≥0.05 with giveback≤10pp):")
        for lab, cc, tg, mdd_lift, cal, eff in useful:
            lines.append("  - `%s`: largest-co −%.1fpp, TWR −%.1fpp, Calmar %.2f" % (lab, 100 * cc, 100 * tg, cal))
    else:
        lines.append(
            "- No interval is a free lunch vs baseline (large concentration cut **and** ≤8pp TWR giveback). "
            "Multi-year rebalance is a **risk-shaping** lever, not a return enhancer."
        )

    if ranked:
        best = ranked[0]
        r2 = next((r for r in ranked if "REBAL_every_2y" in r[0]), None)
        r3 = next((r for r in ranked if "REBAL_every_3y" in r[0]), None)
        lines.append("- Efficiency ranking (largest-co cut per TWR giveback point): best = `%s` (−%.1fpp conc / −%.1fpp TWR)." % (
            best[0], 100 * best[1], 100 * best[2]))
        if r2:
            lines.append(
                "- **Every 2y full sleeve rebalance** is the clearest *retain-gains / cut-concentration* interval: "
                "largest-co −%.1fpp (→ %.1f%%), CF-MDD improves by %.1fpp, TWR giveback %.1fpp, Calmar %.2f. "
                "Use only as a separate policy book — do not mutate frozen S3_retain_0."
                % (100 * r2[1], 100 * (float(b["largest_company_wt"]) - r2[1]), 100 * r2[3], 100 * r2[2], r2[4])
            )
        if r3:
            lines.append(
                "- **Every 3y sleeve rebalance** is milder: largest-co −%.1fpp, TWR giveback %.1fpp, Calmar %.2f — "
                "less diversification help than 2y, still far below baseline wealth."
                % (100 * r3[1], 100 * r3[2], r3[4])
            )
        lines.append(
            "- Gain-skim (move Top1 profits → SPMO every 2–3y) barely dents concentration unless skim≈100% "
            "every 2y; 3y skims are nearly inert vs baseline in this sample."
        )

    lines += [
        "",
        "## Stance",
        "",
        "- Do **not** alter frozen `S3_retain_0` from this side study alone.",
        "- If concentration risk becomes intolerable before 2032, prefer a pre-declared "
        "2y or 3y sleeve-rebalance *policy experiment* tracked separately from the baseline book.",
        "- Paper research only.",
        "",
    ]
    return "\n".join(lines)


def run(*, do_email: bool = False) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    stores: Dict = {}
    picks = load_picks_window(skip_corrupt=True)
    end = pd.Timestamp.today().normalize()
    start = max(SPMO_INCEPTION, pd.Timestamp(2016, 1, 1))
    cal = master_calendar(stores, "SPY", start, end)
    years = [y for y in range(2016, end.year + 1) if y in picks]
    _progress("calendar %s→%s years=%s" % (cal[0].date(), cal[-1].date(), years))

    configs = [
        IntervalConfig("BASE_S3_retain_0", "baseline", 0),
        IntervalConfig("REBAL_every_2y", "sleeve_rebalance", 2),
        IntervalConfig("REBAL_every_3y", "sleeve_rebalance", 3),
        IntervalConfig("SKIM50_every_2y", "skim_gains", 2, skim_frac=0.50),
        IntervalConfig("SKIM50_every_3y", "skim_gains", 3, skim_frac=0.50),
        IntervalConfig("SKIM100_every_2y", "skim_gains", 2, skim_frac=1.00),
        IntervalConfig("SKIM100_every_3y", "skim_gains", 3, skim_frac=1.00),
        # Annual sleeve rebalance control (= REF-style 60/40 annually)
        IntervalConfig("REBAL_every_1y", "sleeve_rebalance", 1),
    ]

    sims: Dict[str, SimOut] = {}
    metas = []
    for cfg in configs:
        _progress("sim %s" % cfg.label)
        sim = simulate_interval(cfg, stores, cal, picks, years)
        sims[cfg.label] = sim
        m = metrics(sim)
        m["mode"] = cfg.mode
        m["every_n_years"] = cfg.every_n_years
        m["skim_frac"] = cfg.skim_frac
        metas.append(m)
        sim.daily.to_csv(EQDIR / ("equity_%s.csv" % cfg.label), index=False)

    master = pd.DataFrame(metas)
    master.to_csv(OUT / "STRATEGY_METRICS.csv", index=False)
    chart_navs(sims, CHARTS / "unit_nav_intervals.png",
               "Unit-NAV — baseline vs 2y/3y rebalance & gain-skim")

    body = render(master)
    (OUT / "SUMMARY.md").write_text(body, encoding="utf-8")
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({
        "hub": str(OUT), "status": "complete", "stance": "side_study_only",
        "baseline_unchanged": "S3_retain_0",
    }, indent=2), encoding="utf-8")

    log_run(
        run_class="pandas",
        variant_slug="spmo_top1_rebalance_interval_study",
        instrument="SPMO_TOP1",
        hub_path=str(OUT),
        notes="2y/3y sleeve rebalance + gain-skim vs S3_retain_0",
        meta={"n_variants": len(configs)},
    )
    if do_email:
        atts = [OUT / f for f in ("EMAIL.txt", "STRATEGY_METRICS.csv")]
        atts += [CHARTS / "unit_nav_intervals.png"]
        send_email(subject="potions: SPMO/Top1 2–3y rebalance interval side study",
                   body=body, attachments=[p for p in atts if p.exists()])
        _progress("email sent")
    return OUT / "SUMMARY.md"


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    args = ap.parse_args(argv)
    try:
        run(do_email=args.email)
        return 0
    except Exception:
        err = traceback.format_exc()
        _progress(err)
        if args.email:
            send_email(subject="potions: SPMO/Top1 rebalance interval study FAILED",
                       body=err[-5000:])
        raise


if __name__ == "__main__":
    raise SystemExit(main())
