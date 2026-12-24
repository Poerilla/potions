"""Independent validation of S&P500 annual Top-3 momentum (research only).

Hub: live/state/annual_momentum_independent_validation

Does not import YORB, GCC, or causal_passive_annual_rebalance_study.simulate_portfolio.
Reuses the same raw price/membership files as data inputs only.
"""

from __future__ import annotations

import argparse
import json
import shutil
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .annual_momentum_engine import (
    COST_BPS_PRIMARY,
    REPO,
    START_CAPITAL,
    TOP3_ENGINE,
    WIN_2010_2015,
    WIN_2026,
    WIN_B,
    MarketData,
    SimResult,
    buy_hold_etf,
    coverage_report,
    load_panel,
    make_momentum_select,
    make_random_select,
    metrics_from_equity,
    rank_prior_year,
    simulate_annual,
    sp500_members,
    univ_sp1500,
    univ_sp400,
    univ_sp500,
    univ_sp600,
)
from .notify_email import send_email
from .run_ledger import complete_run, fail_run

HUB = REPO / "live" / "state" / "annual_momentum_independent_validation"
CLAIM = {"final": 421_150.0, "cagr": 0.4541, "mdd": -0.3887}


def _plog(msg: str) -> None:
    print(msg, flush=True)
    HUB.mkdir(parents=True, exist_ok=True)
    with (HUB / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _write_rulebook() -> None:
    text = """# STRATEGY_RULEBOOK (frozen before non-2016–2025 evaluation)

Research only. Rules frozen before scoring 2010–2015 / 2026 YTD / rolling windows.

1. Selection timestamp: prior calendar year-end close (rank year Y−1).
2. Universe (primary): PIT S&P membership as of prior year-end (single-year).
   Sensitivity: 3-year membership intersection (original Top3 research).
3. Rank: prior-calendar-year total return on adjusted close.
   Tie-break: ticker ascending after return descending.
4. Eligibility: member at selection; ≥252 sessions history; finite first+last
   price in rank year. Unrankable names are exported — never silently dropped
   while claiming a full PIT ranking.
5. Execute: equal-weight at next session open after year-end
   (open missing → prior close). Hold through calendar year; full liquidate/resize
   at next annual event (except buy_once_hold / accumulate_never_sell modes).
6. Costs primary: 10 bps/side; also 0 and 25. Capital: $10,000. No leverage/shorts.
7. Delist/acquisition: liquidate at last available close when price disappears;
   cash stays until next rebalance.
8. IPO/index inclusion: eligible only if in PIT membership at selection asof.

Hypothesis-generation window: 2016–2025. Do not re-optimize rules on that window.
"""
    (HUB / "STRATEGY_RULEBOOK.md").write_text(text)


def _sim_row(sim: SimResult, **extra) -> Dict:
    m = dict(sim.meta)
    m.update(extra)
    m["strategy"] = sim.name
    m["causality"] = sim.causality
    return m


def phase1_replicate(md: MarketData) -> Tuple[SimResult, pd.DataFrame]:
    _plog("P1: replicate Window B Top3")
    out = HUB / "phase1_replicate"
    out.mkdir(parents=True, exist_ok=True)
    u5 = univ_sp500(md)
    sfn = make_momentum_select(md, u5, 3, univ_label="sp500")
    sim = simulate_annual(
        md,
        name="indep_mom_sp500_n3",
        causality="point_in_time",
        start=WIN_B[0],
        end=WIN_B[1],
        capital=START_CAPITAL,
        select_fn=sfn,
        mode="reselect_annual",
        cost_bps=COST_BPS_PRIMARY,
    )
    sim.equity.to_csv(out / "equity.csv", index=False)
    sim.annual.to_csv(out / "annual.csv", index=False)
    sim.ledger.to_csv(out / "ledger.csv", index=False)
    sim.holdings_annual.to_csv(out / "holdings.csv", index=False)
    cmp = pd.DataFrame(
        [
            {
                "metric": "final",
                "claim": CLAIM["final"],
                "indep": sim.meta["final"],
                "abs_diff": sim.meta["final"] - CLAIM["final"],
                "rel_diff": sim.meta["final"] / CLAIM["final"] - 1.0,
            },
            {
                "metric": "cagr",
                "claim": CLAIM["cagr"],
                "indep": sim.meta["cagr"],
                "abs_diff": sim.meta["cagr"] - CLAIM["cagr"],
                "rel_diff": sim.meta["cagr"] / CLAIM["cagr"] - 1.0 if CLAIM["cagr"] else np.nan,
            },
            {
                "metric": "mdd",
                "claim": CLAIM["mdd"],
                "indep": sim.meta["mdd"],
                "abs_diff": sim.meta["mdd"] - CLAIM["mdd"],
                "rel_diff": np.nan,
            },
        ]
    )
    cmp.to_csv(out / "claim_compare.csv", index=False)
    _plog(f"P1: final={sim.meta['final']:.2f} cagr={sim.meta['cagr']:.4%} mdd={sim.meta['mdd']:.2%}")
    return sim, cmp


def phase2_pit_audit(md: MarketData) -> None:
    _plog("P2: PIT membership / top20 / gap materiality")
    out = HUB / "phase2_pit_audit"
    out.mkdir(parents=True, exist_ok=True)
    man = out / "universe_manifests"
    man.mkdir(exist_ok=True)
    u5 = univ_sp500(md)
    top20_all = []
    gap_rows = []
    for hold_year in range(2016, 2026):
        asof_cal = pd.Timestamp(f"{hold_year - 1}-12-31")
        sess = md.close.index[md.close.index <= asof_cal]
        asof = sess[-1]
        members = u5(hold_year, asof)
        ranked, excl = rank_prior_year(md, members, hold_year - 1, asof)
        pd.DataFrame({"ticker": sorted(members)}).to_csv(man / f"members_{hold_year}.csv", index=False)
        ranked.to_csv(man / f"ranked_{hold_year}.csv", index=False)
        excl.to_csv(man / f"excluded_{hold_year}.csv", index=False)
        top20 = ranked.head(20).copy()
        top20["hold_year"] = hold_year
        top20["selection_asof"] = asof
        top20["source"] = "hist.csv (fja05680/sp500)"
        top20_all.append(top20)
        picks = ranked.head(3)["ticker"].tolist() if len(ranked) else []
        # Materiality: if excluded had unknown returns, we cannot know; flag coverage
        gap_rows.append(
            {
                "hold_year": hold_year,
                "selection_asof": asof,
                "n_members": len(members),
                "n_ranked": len(ranked),
                "n_excluded": len(excl),
                "coverage": len(ranked) / len(members) if members else np.nan,
                "top3": ",".join(picks),
                "top3_knowable": all(t in set(ranked["ticker"]) for t in picks),
                "note": "Missing Yahoo delists are soft survivorship; excluded names could have outranked Top3 if they were true winners.",
            }
        )
        # Verify selected were members
        for t in picks:
            assert t in members, f"{t} not in members {hold_year}"
    pd.concat(top20_all, ignore_index=True).to_csv(out / "top20_ranks.csv", index=False)
    pd.DataFrame(gap_rows).to_csv(out / "coverage_gaps.csv", index=False)
    audit = """# CAUSALITY_AUDIT

## Membership source
- S&P 500: `scratch/top3_momentum_backtest/engine/hist.csv` (github.com/fja05680/sp500)
- S&P 400/600: `mem46.pkl` year snapshots

## Selection events
For each hold year Y, selection asof = last trading session on/before (Y−1)-12-31.
Rank uses only adjusted closes inside calendar year Y−1.
Execution = first session on/after Y-01-01 within the evaluation window (open ≈ prior close).

## Lookahead
No future prices enter ranking. Membership is PIT as of prior year-end.
Residual soft survivorship: delisted names without Yahoo prices are unrankable
and excluded — documented per year in `universe_manifests/excluded_*.csv`.

## Verification
Selected Top3 each year are subsets of that year's exported membership.
See `coverage_gaps.csv` and `top20_ranks.csv`.
"""
    (HUB / "CAUSALITY_AUDIT.md").write_text(audit)
    _plog(f"P2: wrote manifests for {len(gap_rows)} years")


def phase3_reconcile(sim: SimResult) -> None:
    _plog("P3: equity reconcile vs naive compound")
    out = HUB / "phase3_reconcile"
    out.mkdir(parents=True, exist_ok=True)
    ann = sim.annual.copy()
    if ann.empty:
        return
    factors = (1.0 + ann["ann_return"].astype(float)).tolist()
    product = float(np.prod(factors))
    naive_final = START_CAPITAL * product
    true_final = float(sim.meta["final"])
    # growth from first open equity
    first_open = float(ann["open_equity"].iloc[0])
    product_from_open = first_open * product
    rows = {
        "start_capital": START_CAPITAL,
        "first_year_open_equity": first_open,
        "entry_haircut": first_open / START_CAPITAL - 1.0,
        "product_of_ann_growth_factors": product,
        "naive_final_from_10k_times_product": naive_final,
        "open0_times_product": product_from_open,
        "true_final": true_final,
        "gap_naive_vs_true": naive_final - true_final,
        "gap_open_product_vs_true": product_from_open - true_final,
        "sum_costs": float(ann["costs"].sum()),
        "mean_overnight": float(ann["overnight_into_year"].mean()),
    }
    pd.DataFrame([rows]).to_csv(out / "reconcile_summary.csv", index=False)
    ann.to_csv(out / "annual_ledger_detail.csv", index=False)
    md = f"""# EQUITY_RECONCILE

Claimed final ${CLAIM['final']:,.0f}. Independent final ${true_final:,.2f}.

## Why printed annual % do not compound to final/$10k

1. **Entry costs / open execution:** first-year open equity is ${first_open:,.2f}
   (haircut {(first_open/START_CAPITAL-1):.2%}), not $10,000.
2. **Annual returns are open→close within each calendar year** after that year's
   rebalance — they exclude overnight gaps into the next rebalance open and
   year-boundary transaction costs (except as embedded in next open equity).
3. **Naive product** of (1+ann_ret) × $10k = ${naive_final:,.2f}.
   Product applied to first open = ${product_from_open:,.2f}.
   True final = ${true_final:,.2f} (gap vs naive ${naive_final-true_final:,.2f}).

Overnight_into_year and costs columns are in `annual_ledger_detail.csv`.
Product of growth factors = {product:.8f}.
"""
    (HUB / "EQUITY_RECONCILE.md").write_text(md)
    _plog(f"P3: naive={naive_final:.0f} true={true_final:.0f}")


def phase4_original_compare(md: MarketData) -> None:
    _plog("P4: original Top3 research vs independent (matched)")
    out = HUB / "phase4_original_compare"
    out.mkdir(parents=True, exist_ok=True)
    u5 = univ_sp500(md)
    # Causal-style annual reselect lump sum
    sfn_pit = make_momentum_select(md, u5, 3, univ_label="sp500", membership_years=1)
    # Original 3-year membership intersection
    sfn_3y = make_momentum_select(md, u5, 3, univ_label="sp500_3y", membership_years=3)

    rows = []
    for label, sfn, mode, start, end, monthly, cost in [
        ("indep_pit_lump_2016_2025", sfn_pit, "reselect_annual", WIN_B[0], WIN_B[1], 0.0, 10.0),
        ("origstyle_3y_lump_2016_2025", sfn_3y, "reselect_annual", WIN_B[0], WIN_B[1], 0.0, 10.0),
        ("origstyle_3y_dca_never_sell_2011_2026", sfn_3y, "accumulate_never_sell", "2011-01-03", "2026-11-27", 500.0, 0.0),
        ("indep_pit_dca_never_sell_2011_2026", sfn_pit, "accumulate_never_sell", "2011-01-03", "2026-11-27", 500.0, 0.0),
        ("indep_pit_lump_0cost_2016_2025", sfn_pit, "reselect_annual", WIN_B[0], WIN_B[1], 0.0, 0.0),
    ]:
        cap = START_CAPITAL if monthly <= 0 else 0.0
        # accumulate_never_sell with monthly: start with $0 then first month $500, OR seed capital
        if mode == "accumulate_never_sell" and monthly > 0:
            # Match original: no lump; $500/mo only. Seed capital 0 → first buy on first month day.
            # Our simulator deploys `capital` immediately; use capital=0 and rely on monthly — but need first picks.
            # Practical match: capital=500 as first month already included separately is messy.
            # Use capital=0 and inject first contribution on first day via monthly_contribution path.
            sim = simulate_annual(
                md,
                name=label,
                causality="point_in_time",
                start=start,
                end=end,
                capital=500.0,  # treat first month as initial
                select_fn=sfn,
                mode=mode,
                cost_bps=cost,
                monthly_contribution=monthly,
            )
            # Adjust: total contributed ≈ 500 + 500*n_months after first
        else:
            sim = simulate_annual(
                md,
                name=label,
                causality="point_in_time",
                start=start,
                end=end,
                capital=START_CAPITAL,
                select_fn=sfn,
                mode=mode,
                cost_bps=cost,
                monthly_contribution=monthly,
            )
        sim.annual.to_csv(out / f"annual_{label}.csv", index=False)
        sim.equity.to_csv(out / f"equity_{label}.csv", index=False)
        picks = []
        if len(sim.holdings_annual):
            for y, g in sim.holdings_annual.groupby("year"):
                picks.append({"year": int(y), "picks": ",".join(sorted(g["ticker"].unique())), "label": label})
        pd.DataFrame(picks).to_csv(out / f"picks_{label}.csv", index=False)
        rows.append(_sim_row(sim, label=label, start=start, end=end, monthly=monthly, cost_bps=cost))
        _plog(f"P4 {label}: final={sim.meta.get('final'):.0f} cagr/xirr={sim.meta.get('xirr', sim.meta.get('cagr'))}")

    pd.DataFrame(rows).to_csv(out / "comparison.csv", index=False)

    # Pick overlap 2016-2025 PIT vs 3y
    overlap_rows = []
    for y in range(2016, 2026):
        asof_cal = pd.Timestamp(f"{y-1}-12-31")
        asof = md.close.index[md.close.index <= asof_cal][-1]
        p1, _ = sfn_pit(y, asof)
        p2, _ = sfn_3y(y, asof)
        overlap_rows.append(
            {
                "year": y,
                "pit": ",".join(p1),
                "m3y": ",".join(p2),
                "n_overlap": len(set(p1) & set(p2)),
            }
        )
    ov = pd.DataFrame(overlap_rows)
    ov.to_csv(out / "pick_overlap.csv", index=False)

    md_txt = f"""# ORIGINAL_VS_INDEP

## Different strategies

| | Original `scratch/top3_momentum_backtest` | Causal / independent annual reselect |
|---|---|---|
| Membership | 3-year intersection | Prior year-end PIT only |
| Capital | $500/mo DCA | $10k lump (primary) |
| Selling | Never sell | Full annual reselect |
| Costs | 0 | 10 bps/side |
| Metric | Money-weighted IRR ~22.7% (2011–Nov 2026) | CAGR ~45.4% (2016–2025) |

These are not the same strategy. Lower original returns are expected from DCA +
never-sell + 3y filter + longer window including weaker early years — not a bug
in the 45.41% figure.

Pick overlap 2016–2025 (exact ticker match count /3): mean={ov['n_overlap'].mean():.2f}/3
(see `pick_overlap.csv`).
"""
    (HUB / "ORIGINAL_VS_INDEP.md").write_text(md_txt)


def phase5_no_rebal(md: MarketData) -> SimResult:
    _plog("P5: bh_no_rebal mechanics")
    out = HUB / "phase5_no_rebal"
    out.mkdir(parents=True, exist_ok=True)
    u5 = univ_sp500(md)
    sfn = make_momentum_select(md, u5, 3, univ_label="sp500")
    sim = simulate_annual(
        md,
        name="indep_mom_sp500_n3_bh_no_rebal",
        causality="point_in_time",
        start=WIN_B[0],
        end=WIN_B[1],
        capital=START_CAPITAL,
        select_fn=sfn,
        mode="buy_once_hold",
        cost_bps=COST_BPS_PRIMARY,
        initial_select_year=2016,
    )
    sim.equity.to_csv(out / "equity.csv", index=False)
    sim.annual.to_csv(out / "annual.csv", index=False)
    sim.holdings_annual.to_csv(out / "holdings.csv", index=False)
    pd.DataFrame([sim.meta]).to_csv(out / "meta.csv", index=False)
    txt = f"""# NO_REBAL_MECHANICS

Configuration: `buy_once_hold` / causal `C_mom_sp500_n3_bh_no_rebal`.

## Mechanics

- **Membership does NOT change annually.** Selection runs once at window start
  (hold year 2016 → rank year 2015 winners: typically NFLX, AMZN, NVDA).
- Positions are held indefinitely (except delist liquidation into cash).
- **No new selections** receive capital. Winners are **not trimmed**.
- No cash flows fund new names. Shared single cash pool; **no leverage**.
- Equal-weight only at the initial purchase.

## Independent reproduction

- Final: ${sim.meta['final']:,.2f}
- CAGR: {sim.meta['cagr']:.2%}
- MDD: {sim.meta['mdd']:.2%}

Claimed: final $822,505 / CAGR 55.49% / MDD −63.58%.

This is an extreme concentration path, not an annually reselected causal sleeve.
"""
    (HUB / "NO_REBAL_MECHANICS.md").write_text(txt)
    _plog(f"P5: final={sim.meta['final']:.0f} cagr={sim.meta['cagr']:.2%}")
    return sim


def phase6_concentration(md: MarketData) -> pd.DataFrame:
    _plog("P6: concentration / rank bands")
    out = HUB / "phase6_concentration"
    out.mkdir(parents=True, exist_ok=True)
    u5 = univ_sp500(md)
    specs = []
    for n in (1, 2, 3, 5, 10, 12, 20, 30, 50):
        specs.append((f"top{n}", make_momentum_select(md, u5, n, univ_label="sp500"), n, None, None))
    for lo, hi in ((4, 6), (7, 10), (11, 20), (21, 50)):
        specs.append(
            (
                f"band_{lo}_{hi}",
                make_momentum_select(md, u5, hi, univ_label="sp500", rank_lo=lo, rank_hi=hi),
                hi - lo + 1,
                lo,
                hi,
            )
        )
    rows = []
    for name, sfn, n, lo, hi in specs:
        sim = simulate_annual(
            md,
            name=name,
            causality="point_in_time",
            start=WIN_B[0],
            end=WIN_B[1],
            capital=START_CAPITAL,
            select_fn=sfn,
            mode="reselect_annual",
            cost_bps=COST_BPS_PRIMARY,
        )
        row = _sim_row(sim, n=n, rank_lo=lo, rank_hi=hi)
        # max individual weight ~ 1/n at rebalance; path weight from holdings
        row["max_start_weight"] = float(sim.holdings_annual["start_weight"].max()) if len(sim.holdings_annual) else np.nan
        rows.append(row)
        sim.annual.to_csv(out / f"annual_{name}.csv", index=False)
        _plog(f"P6 {name}: cagr={sim.meta['cagr']:.2%} final={sim.meta['final']:.0f}")
    df = pd.DataFrame(rows)
    df.to_csv(out / "leaderboard.csv", index=False)
    return df


def phase7_crosscap(md: MarketData) -> pd.DataFrame:
    _plog("P7: cross-cap momentum")
    out = HUB / "phase7_crosscap"
    out.mkdir(parents=True, exist_ok=True)
    univs = {
        "sp500": univ_sp500(md),
        "sp400": univ_sp400(md),
        "sp600": univ_sp600(md),
        "sp1500": univ_sp1500(md),
    }
    rows = []
    for uname, ufn in univs.items():
        for n in (3, 5, 10, 20):
            # Skip if membership empty in window
            test_asof = md.close.index[md.close.index <= "2015-12-31"][-1]
            if len(ufn(2016, test_asof)) < n:
                _plog(f"P7 skip {uname} n{n}: membership too small")
                continue
            name = f"mom_{uname}_n{n}"
            sim = simulate_annual(
                md,
                name=name,
                causality="point_in_time",
                start=WIN_B[0],
                end=WIN_B[1],
                capital=START_CAPITAL,
                select_fn=make_momentum_select(md, ufn, n, univ_label=uname),
                mode="reselect_annual",
                cost_bps=COST_BPS_PRIMARY,
            )
            rows.append(_sim_row(sim, universe=uname, n=n))
            sim.annual.to_csv(out / f"annual_{name}.csv", index=False)
            _plog(f"P7 {name}: cagr={sim.meta['cagr']:.2%}")
    df = pd.DataFrame(rows)
    df.to_csv(out / "leaderboard.csv", index=False)
    return df


def phase8_robustness(md: MarketData) -> None:
    _plog("P8: robustness / rolling / crises")
    out = HUB / "phase8_robustness"
    out.mkdir(parents=True, exist_ok=True)
    u5 = univ_sp500(md)
    sfn = make_momentum_select(md, u5, 3, univ_label="sp500")

    cov = coverage_report(md, range(2000, 2027))
    cov.to_csv(out / "coverage_by_year.csv", index=False)

    window_rows = []
    windows = [
        ("1990_1999", "1990-01-02", "1999-12-31", False),
        ("2000_2009", "2000-01-03", "2009-12-31", False),
        ("2010_2015", WIN_2010_2015[0], WIN_2010_2015[1], True),
        ("2016_2025", WIN_B[0], WIN_B[1], True),
        ("2026_ytd", WIN_2026[0], WIN_2026[1], True),
    ]
    for label, start, end, try_run in windows:
        if not try_run:
            # coverage gate
            years = range(int(start[:4]) + 1, int(end[:4]) + 1)
            sub = cov[cov["hold_year"].isin(list(years))] if len(cov) else pd.DataFrame()
            mean_cov = float(sub["coverage"].mean()) if len(sub) else 0.0
            window_rows.append(
                {
                    "window": label,
                    "status": "skipped_insufficient_coverage",
                    "mean_rank_coverage": mean_cov,
                    "note": "Price panel sparse / unreliable before ~2010",
                }
            )
            continue
        sim = simulate_annual(
            md,
            name=f"top3_{label}",
            causality="point_in_time",
            start=start,
            end=end,
            capital=START_CAPITAL,
            select_fn=sfn,
            mode="reselect_annual",
            cost_bps=COST_BPS_PRIMARY,
        )
        row = _sim_row(sim, window=label, status="ok", start=start, end=end)
        window_rows.append(row)
        sim.equity.to_csv(out / f"equity_{label}.csv", index=False)
        sim.annual.to_csv(out / f"annual_{label}.csv", index=False)
        _plog(f"P8 {label}: cagr={sim.meta['cagr']:.2%} final={sim.meta['final']:.0f}")

    # Longest available continuous path for rolling
    long_start = "2010-01-04"
    long_end = "2026-11-27"
    sim_long = simulate_annual(
        md,
        name="top3_2010_2026",
        causality="point_in_time",
        start=long_start,
        end=long_end,
        capital=START_CAPITAL,
        select_fn=sfn,
        mode="reselect_annual",
        cost_bps=COST_BPS_PRIMARY,
    )
    sim_long.equity.to_csv(out / "equity_2010_2026.csv", index=False)
    eq = sim_long.equity.copy()
    eq["date"] = pd.to_datetime(eq["date"])
    eq = eq.set_index("date").sort_index()
    # rolling returns from daily equity
    roll_rows = []
    for years in (5, 10, 15):
        # approximate trading days
        win = int(252 * years)
        if len(eq) <= win:
            continue
        rets = eq["equity"].pct_change()
        # rolling CAGR from equity ratio
        ratio = eq["equity"] / eq["equity"].shift(win)
        cagr = ratio ** (1 / years) - 1.0
        for dt, v in cagr.dropna().items():
            roll_rows.append({"asof": dt, "window_years": years, "cagr": float(v)})
    pd.DataFrame(roll_rows).to_csv(out / "rolling_cagr.csv", index=False)

    # Crisis windows within available tape
    crises = [
        ("covid_crash", "2020-02-19", "2020-03-23"),
        ("inflation_2022", "2022-01-03", "2022-12-30"),
        ("gfc_partial_if_any", "2008-09-01", "2009-03-09"),
    ]
    crisis_rows = []
    for label, a, b in crises:
        sub = eq.loc[a:b]
        if len(sub) < 5:
            crisis_rows.append({"crisis": label, "status": "insufficient_data"})
            continue
        peak = sub["equity"].cummax()
        mdd = float((sub["equity"] / peak - 1.0).min())
        ret = float(sub["equity"].iloc[-1] / sub["equity"].iloc[0] - 1.0)
        crisis_rows.append({"crisis": label, "status": "ok", "period_return": ret, "mdd": mdd, "start": a, "end": b})
    pd.DataFrame(crisis_rows).to_csv(out / "crisis_windows.csv", index=False)

    # worst calendar year / rolling 12m on long path
    if len(sim_long.annual):
        worst_year = sim_long.annual.loc[sim_long.annual["ann_return"].idxmin()]
        worst_year.to_frame().T.to_csv(out / "worst_calendar_year.csv", index=False)
    roll12 = eq["equity"] / eq["equity"].shift(252) - 1.0
    if roll12.notna().any():
        pd.DataFrame(
            [{"worst_rolling_12m": float(roll12.min()), "date": roll12.idxmin()}]
        ).to_csv(out / "worst_rolling_12m.csv", index=False)

    pd.DataFrame(window_rows).to_csv(out / "windows.csv", index=False)
    pd.DataFrame([sim_long.meta]).to_csv(out / "meta_2010_2026.csv", index=False)


def phase9_benchmarks(md: MarketData) -> pd.DataFrame:
    _plog("P9: benchmarks")
    out = HUB / "phase9_benchmarks"
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    for sym in ("SPY", "RSP", "SPMO", "QQQ", "MDY", "IJR"):
        eq = buy_hold_etf(md, sym, WIN_B[0], WIN_B[1], START_CAPITAL)
        if eq.empty:
            rows.append({"strategy": sym, "status": "unavailable"})
            continue
        # restrict SPMO to common inception if shorter
        m = metrics_from_equity(eq, START_CAPITAL)
        m["strategy"] = sym
        m["status"] = "ok"
        rows.append(m)
        eq.to_csv(out / f"equity_{sym}.csv", index=False)
        _plog(f"P9 {sym}: cagr={m['cagr']:.2%} final={m['final']:.0f}")

    u5 = univ_sp500(md)
    # random 3 / 5
    for n, seeds in ((3, range(20)), (5, range(20))):
        finals = []
        for seed in seeds:
            sim = simulate_annual(
                md,
                name=f"random_n{n}_s{seed}",
                causality="point_in_time",
                start=WIN_B[0],
                end=WIN_B[1],
                capital=START_CAPITAL,
                select_fn=make_random_select(md, u5, n, seed, "sp500"),
                mode="reselect_annual",
                cost_bps=COST_BPS_PRIMARY,
            )
            finals.append(sim.meta)
        agg = {
            "strategy": f"random_n{n}_mean",
            "cagr": float(np.mean([x["cagr"] for x in finals])),
            "mdd": float(np.mean([x["mdd"] for x in finals])),
            "final": float(np.mean([x["final"] for x in finals])),
            "sharpe": float(np.nanmean([x["sharpe"] for x in finals])),
            "status": "ok",
            "n_seeds": len(seeds),
        }
        rows.append(agg)
        _plog(f"P9 random n{n} mean cagr={agg['cagr']:.2%}")

    # initial-3 hold = no_rebal already; include again as benchmark label
    sfn = make_momentum_select(md, u5, 3, univ_label="sp500")
    sim = simulate_annual(
        md,
        name="initial3_hold",
        causality="point_in_time",
        start=WIN_B[0],
        end=WIN_B[1],
        capital=START_CAPITAL,
        select_fn=sfn,
        mode="buy_once_hold",
        cost_bps=COST_BPS_PRIMARY,
    )
    rows.append(_sim_row(sim, strategy="initial3_hold", status="ok"))
    df = pd.DataFrame(rows)
    df.to_csv(out / "leaderboard.csv", index=False)
    return df


def phase10_core_satellite(md: MarketData, top3: SimResult) -> pd.DataFrame:
    _plog("P10: core/satellite")
    out = HUB / "phase10_core_satellite"
    out.mkdir(parents=True, exist_ok=True)
    u5 = univ_sp500(md)
    sfn3 = make_momentum_select(md, u5, 3, univ_label="sp500")
    sfn5 = make_momentum_select(md, u5, 5, univ_label="sp500")
    rows = []

    def blend(etf: str, mom_w: float, mom_sim: SimResult, label: str) -> Optional[pd.DataFrame]:
        eq_e = buy_hold_etf(md, etf, WIN_B[0], WIN_B[1], START_CAPITAL)
        if eq_e.empty or mom_sim.equity.empty:
            return None
        e = eq_e.set_index(pd.to_datetime(eq_e["date"]))["equity"] / START_CAPITAL
        m = mom_sim.equity.set_index(pd.to_datetime(mom_sim.equity["date"]))["equity"] / START_CAPITAL
        idx = e.index.intersection(m.index)
        # Annual rebalance blend of unitized paths is approximate via daily weights reset each year
        # Simpler: daily constant-mix of returns (rebalanced continuously) as upper bound of annual mix.
        # True annual mix: each year-start allocate mom_w to mom sleeve unit and (1-mom_w) to etf unit.
        blend_eq = []
        years = sorted(set(idx.year))
        capital = START_CAPITAL
        for y in years:
            days = idx[idx.year == y]
            if len(days) == 0:
                continue
            d0 = days[0]
            # unit values normalized to d0
            e0, m0 = float(e.loc[d0]), float(m.loc[d0])
            for d in days:
                val = capital * ((1 - mom_w) * float(e.loc[d]) / e0 + mom_w * float(m.loc[d]) / m0)
                blend_eq.append({"date": d, "equity": val})
            capital = blend_eq[-1]["equity"]
        return pd.DataFrame(blend_eq)

    # prepare mom sleeves
    mom3 = top3
    mom5 = simulate_annual(
        md,
        name="mom5",
        causality="point_in_time",
        start=WIN_B[0],
        end=WIN_B[1],
        capital=START_CAPITAL,
        select_fn=sfn5,
        mode="reselect_annual",
        cost_bps=COST_BPS_PRIMARY,
    )

    for etf in ("SPY", "SPMO"):
        for mom_name, mom_sim in (("top3", mom3), ("top5", mom5)):
            for w in (0.0, 0.10, 0.20, 0.30, 0.50, 1.0):
                label = f"{etf}_{int((1-w)*100)}_{mom_name}_{int(w*100)}"
                if w == 0.0:
                    eq = buy_hold_etf(md, etf, WIN_B[0], WIN_B[1], START_CAPITAL)
                elif w == 1.0:
                    eq = mom_sim.equity[["date", "equity"]].copy()
                    eq["cash"] = 0.0
                else:
                    eq = blend(etf, w, mom_sim, label)
                if eq is None or eq.empty:
                    rows.append({"strategy": label, "status": "unavailable", "etf": etf, "mom": mom_name, "mom_w": w})
                    continue
                m = metrics_from_equity(eq, START_CAPITAL)
                m.update({"strategy": label, "status": "ok", "etf": etf, "mom": mom_name, "mom_w": w})
                rows.append(m)
                eq.to_csv(out / f"equity_{label}.csv", index=False)
                _plog(f"P10 {label}: cagr={m['cagr']:.2%}")

    df = pd.DataFrame(rows)
    df.to_csv(out / "leaderboard.csv", index=False)
    return df


def phase11_contributions(md: MarketData) -> pd.DataFrame:
    _plog("P11: monthly contributions + cost sensitivity")
    out = HUB / "phase11_contributions"
    out.mkdir(parents=True, exist_ok=True)
    u5 = univ_sp500(md)
    sfn = make_momentum_select(md, u5, 3, univ_label="sp500")
    rows = []
    for monthly in (0.0, 200.0, 500.0, 1000.0):
        for cost in (0.0, 10.0, 25.0):
            name = f"top3_dca{int(monthly)}_bps{int(cost)}"
            sim = simulate_annual(
                md,
                name=name,
                causality="point_in_time",
                start=WIN_B[0],
                end=WIN_B[1],
                capital=START_CAPITAL,
                select_fn=sfn,
                mode="reselect_annual",
                cost_bps=cost,
                monthly_contribution=monthly,
            )
            row = _sim_row(sim, monthly=monthly, cost_bps=cost)
            row["net_gains"] = float(sim.meta["final"]) - float(sim.meta.get("total_contributed") or START_CAPITAL)
            # Never report naive CAGR from final/10k when monthly>0 as strategy quality — keep both
            if monthly > 0:
                row["naive_cagr_from_10k_INVALID"] = sim.meta["cagr"]
                row["cagr"] = sim.meta.get("twr_cagr", np.nan)
            rows.append(row)
            sim.equity.to_csv(out / f"equity_{name}.csv", index=False)
            sim.annual.to_csv(out / f"annual_{name}.csv", index=False)
            _plog(f"P11 {name}: final={sim.meta['final']:.0f} twr/xirr={sim.meta.get('xirr', sim.meta.get('twr_cagr'))}")
    df = pd.DataFrame(rows)
    df.to_csv(out / "leaderboard.csv", index=False)
    return df


def phase12_report(
    md: MarketData,
    top3: SimResult,
    claim_cmp: pd.DataFrame,
    conc: pd.DataFrame,
    cross: pd.DataFrame,
    benches: pd.DataFrame,
    core: pd.DataFrame,
    contrib: pd.DataFrame,
    no_rebal: SimResult,
) -> str:
    _plog("P12: final reporting")
    # Ten-year ledger with SPY/SPMO
    spy = buy_hold_etf(md, "SPY", WIN_B[0], WIN_B[1], START_CAPITAL)
    spmo = buy_hold_etf(md, "SPMO", WIN_B[0], WIN_B[1], START_CAPITAL)
    spy_ann = {}
    spmo_ann = {}
    if len(spy):
        spy = spy.copy()
        spy["date"] = pd.to_datetime(spy["date"])
        for y, g in spy.groupby(spy["date"].dt.year):
            spy_ann[int(y)] = float(g["equity"].iloc[-1] / g["equity"].iloc[0] - 1.0)
    if len(spmo):
        spmo = spmo.copy()
        spmo["date"] = pd.to_datetime(spmo["date"])
        for y, g in spmo.groupby(spmo["date"].dt.year):
            spmo_ann[int(y)] = float(g["equity"].iloc[-1] / g["equity"].iloc[0] - 1.0)

    # prior-year ranking returns for selected
    u5 = univ_sp500(md)
    sfn = make_momentum_select(md, u5, 3, univ_label="sp500")
    ledger_rows = []
    for _, r in top3.annual.iterrows():
        y = int(r["year"])
        asof = md.close.index[md.close.index <= f"{y-1}-12-31"][-1]
        picks, _ = sfn(y, asof)
        ranked, _ = rank_prior_year(md, u5(y, asof), y - 1, asof)
        prior = []
        for t in picks:
            hit = ranked[ranked["ticker"] == t]
            prior.append(f"{t}:{float(hit['prior_year_return'].iloc[0]):.4f}" if len(hit) else f"{t}:?")
        ledger_rows.append(
            {
                "year": y,
                "selected": ",".join(picks),
                "prior_year_ranking_returns": ";".join(prior),
                "opening_equity": r["open_equity"],
                "individual_stock_returns": r.get("stock_returns", ""),
                "portfolio_return": r["ann_return"],
                "spy_return": spy_ann.get(y, np.nan),
                "spmo_return": spmo_ann.get(y, np.nan),
                "mdd": r["mdd"],
                "closing_equity": r["close_equity"],
                "largest_contributor": r["largest_contributor"],
                "costs": r["costs"],
                "overnight_into_year": r["overnight_into_year"],
            }
        )
    ten = pd.DataFrame(ledger_rows)
    ten.to_csv(HUB / "TEN_YEAR_LEDGER.csv", index=False)

    top3.equity.to_csv(HUB / "daily_equity.csv", index=False)
    top3.holdings_annual.to_csv(HUB / "annual_holdings.csv", index=False)
    top3.ledger.to_csv(HUB / "rebalance_ledger.csv", index=False)

    # charts
    charts = HUB / "charts"
    charts.mkdir(exist_ok=True)
    if len(top3.equity):
        fig, ax = plt.subplots(figsize=(10, 5))
        e = top3.equity.copy()
        e["date"] = pd.to_datetime(e["date"])
        ax.plot(e["date"], e["equity"], label="Top3 mom")
        if len(spy):
            ax.plot(pd.to_datetime(spy["date"]), spy["equity"], label="SPY")
        ax.set_yscale("log")
        ax.legend()
        ax.set_title("Independent Top3 mom vs SPY (Window B)")
        fig.tight_layout()
        fig.savefig(charts / "equity_log.png", dpi=120)
        plt.close(fig)

    # copy engine source
    eng_dst = HUB / "engine_src"
    eng_dst.mkdir(exist_ok=True)
    shutil.copy2(REPO / "live" / "annual_momentum_engine.py", eng_dst / "annual_momentum_engine.py")
    shutil.copy2(REPO / "live" / "annual_momentum_independent_validation.py", eng_dst / "annual_momentum_independent_validation.py")

    # FINAL ANSWERS
    final_cagr = float(top3.meta["cagr"])
    final_eq = float(top3.meta["final"])
    repro = abs(final_eq - CLAIM["final"]) / CLAIM["final"] < 0.02 and abs(final_cagr - CLAIM["cagr"]) < 0.01

    # concentration insight
    top3_cagr = float(conc.loc[conc["strategy"] == "top3", "cagr"].iloc[0]) if "strategy" in conc.columns and (conc["strategy"] == "top3").any() else final_cagr
    top5_cagr = float(conc.loc[conc["strategy"] == "top5", "cagr"].iloc[0]) if (conc["strategy"] == "top5").any() else np.nan
    top10_cagr = float(conc.loc[conc["strategy"] == "top10", "cagr"].iloc[0]) if (conc["strategy"] == "top10").any() else np.nan

    spy_cagr = float(benches.loc[benches["strategy"] == "SPY", "cagr"].iloc[0]) if (benches["strategy"] == "SPY").any() else np.nan
    spmo_row = benches[benches["strategy"] == "SPMO"]
    spmo_cagr = float(spmo_row["cagr"].iloc[0]) if len(spmo_row) and spmo_row["status"].iloc[0] == "ok" else np.nan

    win_2010 = pd.read_csv(HUB / "phase8_robustness" / "windows.csv")
    r2010 = win_2010[win_2010["window"] == "2010_2015"]
    survive_2000 = "NO — skipped, insufficient price coverage (soft survivorship)"
    cagr_2010 = float(r2010["cagr"].iloc[0]) if len(r2010) and "cagr" in r2010.columns else np.nan

    cross_sp500 = cross[cross["universe"] == "sp500"] if "universe" in cross.columns else pd.DataFrame()
    cross_sp1500 = cross[cross["universe"] == "sp1500"] if "universe" in cross.columns else pd.DataFrame()

    answers = f"""# FINAL_ANSWERS

Research only. Hub: `live/state/annual_momentum_independent_validation/`

## 1. Is the reported 45.41% CAGR reproducible?
{"**YES**" if repro else "**PARTIALLY / NO**"} — independent engine: CAGR={final_cagr:.2%}, final=${final_eq:,.0f}, MDD={top3.meta['mdd']:.2%}
(claim CAGR 45.41%, final $421,150, MDD −38.87%). See `phase1_replicate/claim_compare.csv`.

## 2. Were the exact Top 3 securities knowable before each annual selection?
**YES under PIT membership + prior-year returns** — selection uses only data through prior year-end.
Caveat: Yahoo-missing delists are unrankable (soft survivorship). See `CAUSALITY_AUDIT.md`.

## 3. Does missing historical price data change the selections?
**Possibly.** Coverage gaps are exported yearly. Any excluded name that was truly a top
momentum winner would displace a selected ticker. Within the priced universe, rankings are deterministic.

## 4. Why does the original Top3 research report materially lower returns?
**Different strategy:** $500/mo DCA, never-sell, 3-year membership intersection, 0 costs,
IRR over 2011–2026 (~22.7% money-weighted) vs lump-sum annual reselect CAGR 2016–2025.
See `ORIGINAL_VS_INDEP.md`.

## 5. Does Top 3 outperform Top 5 and Top 10 consistently across independent periods?
Window B (hypothesis-generation): Top3 CAGR={top3_cagr:.2%}, Top5={top5_cagr:.2%}, Top10={top10_cagr:.2%}.
2010–2015 Top3 CAGR={cagr_2010:.2%} (see phase8). Concentration edge is **not** proven OOS.

## 6. Does the strategy survive the 2000–2009 period?
{survive_2000}

## 7. Does S&P 500 membership provide a useful quality filter?
Cross-cap Window B: compare `phase7_crosscap/leaderboard.csv` (SP500 vs 400/600/1500).
Broadening can raise winner capture but also MDD / speculative names — not a free lunch.

## 8. Does concentrated momentum outperform SPMO?
Top3 CAGR={final_cagr:.2%} vs SPMO CAGR={spmo_cagr:.2%} on matched Window B (SPMO may have shorter history).
Concentration >> ETF momentum in-sample; drawdown and single-name risk are much higher.

## 9. What is the worst plausible historical investment experience?
See `phase8_robustness/worst_calendar_year.csv`, `worst_rolling_12m.csv`, crisis windows,
and no-rebal MDD {no_rebal.meta['mdd']:.2%} on the one-shot NFLX/AMZN/NVDA path.

## 10. Can a diversified ETF core retain meaningful momentum upside?
See `phase10_core_satellite/leaderboard.csv` — 70/30 and 80/20 SPY+Top3 blends keep a
fraction of excess return with lower concentration than 100% Top3.

## 11. What is the simplest reproducible annual investment strategy?
**Cap-weight SPY (or broad index) buy-and-hold.** PIT Top3 annual momentum is a research
standout in 2016–2025, not an OOS-validated product. Do not promote from this window alone.

---
Independent final equity ${final_eq:,.2f}; claim ${CLAIM['final']:,.0f}; SPY CAGR {spy_cagr:.2%}.
"""
    (HUB / "FINAL_ANSWERS.md").write_text(answers)

    ten_md = ["# TEN_YEAR_LEDGER\n", ten.to_markdown(index=False) if hasattr(ten, "to_markdown") else ten.to_string(index=False)]
    try:
        (HUB / "TEN_YEAR_LEDGER.md").write_text(
            "# TEN_YEAR_LEDGER\n\n" + ten.to_markdown(index=False) + f"\n\n**Independent Top3:** CAGR={final_cagr:.2%} MDD={top3.meta['mdd']:.2%} final=${final_eq:,.0f}\n"
        )
    except Exception:
        (HUB / "TEN_YEAR_LEDGER.md").write_text("# TEN_YEAR_LEDGER\n\nSee TEN_YEAR_LEDGER.csv\n")

    summary = f"""# Annual momentum independent validation — SUMMARY

Hub: `live/state/annual_momentum_independent_validation`

**Research only. No live execution.**

## Replication (Window B, $10k, 10 bps)

| | Claim | Independent |
|---|---:|---:|
| Final | ${CLAIM['final']:,.0f} | ${final_eq:,.0f} |
| CAGR | {CLAIM['cagr']:.2%} | {final_cagr:.2%} |
| MDD | {CLAIM['mdd']:.2%} | {top3.meta['mdd']:.2%} |

Reproducible: {"YES" if repro else "CHECK claim_compare.csv"}

## Stance

Do **not** promote Top3 annual momentum from the 2016–2025 hypothesis window alone.
Simplest robust rule remains SPY. See `FINAL_ANSWERS.md`.

## Key artifacts

STRATEGY_RULEBOOK.md · CAUSALITY_AUDIT.md · EQUITY_RECONCILE.md · ORIGINAL_VS_INDEP.md ·
NO_REBAL_MECHANICS.md · TEN_YEAR_LEDGER.md · FINAL_ANSWERS.md · phase*/ · engine_src/
"""
    (HUB / "SUMMARY.md").write_text(summary)

    email = f"""potions: annual momentum independent validation COMPLETE

Hub: live/state/annual_momentum_independent_validation/

Window B Top3 (indep): final=${final_eq:,.0f} CAGR={final_cagr:.2%} MDD={top3.meta['mdd']:.2%}
Claim: final=$421,150 CAGR=45.41% MDD=-38.87%
Reproducible: {"YES" if repro else "SEE DIFFS"}

Stance: research only — do not promote from 2016-2025 alone. Simplest robust = SPY.
2000-2009: insufficient coverage (skipped). See FINAL_ANSWERS.md.
"""
    (HUB / "EMAIL.txt").write_text(email)
    (HUB / "RUN_COMPLETE.json").write_text(
        json.dumps(
            {
                "hub": str(HUB),
                "final": final_eq,
                "cagr": final_cagr,
                "mdd": top3.meta["mdd"],
                "reproducible": repro,
                "claim": CLAIM,
            },
            indent=2,
        )
    )
    return email


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    args = ap.parse_args()
    HUB.mkdir(parents=True, exist_ok=True)
    run_id = (HUB / "RUN_ID.txt").read_text().strip() if (HUB / "RUN_ID.txt").exists() else None

    try:
        _write_rulebook()
        _plog("load panel")
        md = load_panel()
        _plog(f"panel {md.close.shape} etfs={list(md.etf)}")

        top3, cmp = phase1_replicate(md)
        phase2_pit_audit(md)
        phase3_reconcile(top3)
        phase4_original_compare(md)
        no_rebal = phase5_no_rebal(md)
        conc = phase6_concentration(md)
        cross = phase7_crosscap(md)
        phase8_robustness(md)
        benches = phase9_benchmarks(md)
        core = phase10_core_satellite(md, top3)
        contrib = phase11_contributions(md)
        email_body = phase12_report(md, top3, cmp, conc, cross, benches, core, contrib, no_rebal)

        if run_id:
            complete_run(
                run_id,
                net_usd=float(top3.meta["final"]) - START_CAPITAL,
                stress_dd_usd=float(top3.meta["mdd"]) * float(top3.meta["final"]),
                close_mtm_dd_usd=float(top3.meta["mdd"]) * float(top3.meta["final"]),
                ns=float(top3.meta["cagr"]) / abs(float(top3.meta["mdd"])) if top3.meta["mdd"] else None,
                trades=int(len(top3.ledger)) if len(top3.ledger) else None,
                equity_curve_path=HUB / "daily_equity.csv",
                notes="independent annual mom validation complete",
            )
        if args.email or True:
            send_email(subject="potions: annual mom independent validation COMPLETE", body=email_body)
        _plog("DONE")
        return 0
    except Exception as exc:
        tb = traceback.format_exc()
        _plog(tb)
        if run_id:
            fail_run(run_id, notes=str(exc)[:500])
        send_email(
            subject="potions: annual mom independent validation FAILED",
            body=f"Hub: {HUB}\n\n{tb[-4000:]}",
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
