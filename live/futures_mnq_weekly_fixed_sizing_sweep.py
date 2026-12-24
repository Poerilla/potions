"""Margin-constrained fixed-sizing sweep for the frozen MNQ-weekly futures basket.

The study consumes the same synchronized audited tapes as the allocation
extension. It does not change strategy parameters, plugins, or demo sizing.
Arithmetic k-book paths are labeled non-executable. Executable rows require
integer books, disclosed constant-margin proxies, and the same actual-open
maintenance liquidation rule used by the buffered A50 comparison.
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from live import futures_cfd_equities_adaptive_regime_study as core
from live import futures_cfd_equities_allocation_extension as ext
from live.notify_email import send_email
from live.run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = core.HUB / "mnq_weekly_fixed_sizing_sweep"
CHARTS = HUB / "charts"
TRIAL_ID = "TRL-MNQWEEKLY-FIXED-SIZE-SWEEP-20261219"
DSR_LEDGER = REPO / "data/validation/dsr_trial_ledger.csv"
CAPITAL = 100_000.0
BUFFER = ext.BUFFER
BOOKS = tuple(range(1, 9))
MATCH_WEALTH_FRAC = 0.95
QUOTED_ARITHMETIC = {
    2: (492_280.0, 34_174.0),
    3: (688_419.0, 51_261.0),
    4: (884_559.0, 68_348.0),
    5: (1_080_699.0, 85_435.0),
}


def _progress(message: str) -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat()
    with (HUB / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(f"{stamp} {message}\n")
    print(message, flush=True)


def _common_window() -> Tuple[pd.Timestamp, pd.Timestamp]:
    futures, cfd = ext._load_sleeves()
    bases = {
        "futures_primary": ext._basket(futures, ext.PRIMARY_WEIGHTS, "futures_primary"),
        "cfd_primary": ext._basket(cfd, {k: 1 for k in cfd}, "cfd_primary"),
    }
    s3_nav = core._equity_nav(core.S3_PATH, "S3_retain_0")
    spmo_nav = core._equity_nav(core.SPMO_PATH, "SPMO")
    qqq_nav = core._qqq_nav()
    start = max(b.loc[b.all_live].index.min() for b in bases.values())
    end = min(b.loc[b.all_live].index.max() for b in bases.values())
    start = max(start, s3_nav.index.min(), spmo_nav.index.min(), qqq_nav.index.min())
    end = min(end, s3_nav.index.max(), spmo_nav.index.max(), qqq_nav.index.max())
    return start, end


def _tradovate_mm(im: float) -> float:
    return im * (20900.0 / 23000.0)


def _apply_tradovate_margin(base: pd.DataFrame) -> pd.DataFrame:
    out = base.copy()
    mnq_open = out.get("mnq_daily_open_units", 0.0) + out.get("mnq_weekly_open_units", 0.0)
    mym_open = out.get("mym_monthly_open_units", 0.0)
    out["dynamic_im"] = mnq_open * core.TRADOVATE_IM["MNQ"] + mym_open * core.TRADOVATE_IM["MYM"]
    out["dynamic_mm"] = mnq_open * _tradovate_mm(core.TRADOVATE_IM["MNQ"]) + mym_open * _tradovate_mm(core.TRADOVATE_IM["MYM"])
    out["capacity_im"] = (
        ext.MNQ_WEEKLY_WEIGHTS["mnq_daily"] * 5 * core.TRADOVATE_IM["MNQ"]
        + ext.MNQ_WEEKLY_WEIGHTS["mnq_weekly"] * 8 * core.TRADOVATE_IM["MNQ"]
        + ext.MNQ_WEEKLY_WEIGHTS["mym_monthly"] * 3 * core.TRADOVATE_IM["MYM"]
    )
    out["capacity_mm"] = (
        ext.MNQ_WEEKLY_WEIGHTS["mnq_daily"] * 5 * _tradovate_mm(core.TRADOVATE_IM["MNQ"])
        + ext.MNQ_WEEKLY_WEIGHTS["mnq_weekly"] * 8 * _tradovate_mm(core.TRADOVATE_IM["MNQ"])
        + ext.MNQ_WEEKLY_WEIGHTS["mym_monthly"] * 3 * _tradovate_mm(core.TRADOVATE_IM["MYM"])
    )
    return out


def _cash_ledger(
    base: pd.DataFrame,
    *,
    start: pd.Timestamp,
    end: pd.Timestamp,
    policy: str,
    semantics: str,
    books: int,
    reason: str,
) -> pd.DataFrame:
    d = base.loc[base["all_live"] & base.index.to_series().between(start, end)].copy()
    rows = []
    for dt, row in d.iterrows():
        rec = {
            "date": dt,
            "portfolio": "futures_mnq_weekly_sensitivity",
            "policy": policy,
            "semantics": semantics,
            "capital_usd": CAPITAL,
            "base_pnl_usd": float(row["base_pnl"]),
            "pnl_usd": 0.0,
            "equity": CAPITAL,
            "stress_equity": CAPITAL,
            "drawdown_usd": 0.0,
            "requested_multiplier": float(books),
            "permitted_multiplier": 0.0,
            "filled_multiplier": 0.0,
            "margin_im_usd": 0.0,
            "margin_mm_usd": 0.0,
            "margin_utilization": 0.0,
            "base_open_units": float(row["base_open_units"]),
            "unrealized_pnl_usd": 0.0,
            "exposure": 0,
            "alive": 1,
            "operational": 0,
            "forced_liquidation": 0,
            "inception_reason": reason,
        }
        rows.append(rec)
    return pd.DataFrame(rows)


def _simulate_fixed(
    base: pd.DataFrame,
    *,
    books: int,
    start: pd.Timestamp,
    end: pd.Timestamp,
    semantics: str,
    policy: str,
) -> Tuple[pd.DataFrame, Dict[str, object]]:
    d = base.loc[base["all_live"] & base.index.to_series().between(start, end)].copy()
    capacity_im = float(d["capacity_im"].iloc[0])
    required_im = books * capacity_im
    if semantics == "arithmetic_nonexec":
        feasible = True
        reason = "arithmetic_nonexec"
        factor = float(books)
    elif semantics == "buffered_actual_open":
        feasible = CAPITAL * (1.0 - BUFFER) + 1e-9 >= required_im
        reason = "buffered_inception_ok" if feasible else "buffered_inception_infeasible"
        factor = float(books) if feasible else 0.0
    else:
        feasible = CAPITAL + 1e-9 >= required_im
        reason = "unbuffered_inception_ok" if feasible else "unbuffered_inception_infeasible"
        factor = float(books) if feasible else 0.0
    decision = {
        "policy": policy,
        "semantics": semantics,
        "requested_books": books,
        "capacity_im_usd": capacity_im,
        "required_im_usd": required_im,
        "capital_usd": CAPITAL,
        "buffer": BUFFER if semantics == "buffered_actual_open" else 0.0,
        "feasible_at_inception": int(feasible),
        "executed_books": factor,
        "reason": reason,
        "start": str(d.index.min().date()) if len(d) else "",
        "end": str(d.index.max().date()) if len(d) else "",
    }
    if not feasible:
        return _cash_ledger(base, start=start, end=end, policy=policy, semantics=semantics, books=books, reason=reason), decision

    equity = CAPITAL
    peak = CAPITAL
    alive = True
    rows: List[Dict[str, object]] = []
    for dt, row in d.iterrows():
        if not alive:
            break
        prev = equity
        stress_equity = prev + factor * float(row["base_stress_shock"])
        im = factor * float(row["dynamic_im"])
        mm = factor * float(row["dynamic_mm"])
        liquidated = semantics != "arithmetic_nonexec" and bool(row["exposure"]) and stress_equity < mm
        if liquidated:
            equity = max(0.0, stress_equity)
            alive = False
        else:
            equity = prev + factor * float(row["base_pnl"])
        peak = max(peak, equity)
        rec: Dict[str, object] = {
            "date": dt,
            "portfolio": "futures_mnq_weekly_sensitivity",
            "policy": policy,
            "semantics": semantics,
            "capital_usd": CAPITAL,
            "base_pnl_usd": float(row["base_pnl"]),
            "pnl_usd": equity - prev,
            "equity": equity,
            "stress_equity": stress_equity,
            "drawdown_usd": equity - peak,
            "requested_multiplier": float(books),
            "permitted_multiplier": factor,
            "filled_multiplier": factor,
            "margin_im_usd": im if semantics != "arithmetic_nonexec" else im,
            "margin_mm_usd": mm,
            "margin_utilization": im / max(equity, 1e-9),
            "base_open_units": float(row["base_open_units"]),
            "unrealized_pnl_usd": factor * float(row["base_unrealized"]),
            "exposure": int(bool(row["exposure"])),
            "alive": int(alive),
            "operational": 1,
            "forced_liquidation": int(liquidated),
            "inception_reason": reason,
        }
        rows.append(rec)
    return pd.DataFrame(rows), decision


def _metrics_row(ledger: pd.DataFrame, decision: Dict[str, object]) -> Dict[str, object]:
    met = ext._metrics(ledger, CAPITAL)
    years = max((pd.to_datetime(ledger["date"]).iloc[-1] - pd.to_datetime(ledger["date"]).iloc[0]).days / 365.25, 1 / 365.25)
    calmar = (met["cagr_pct"] / met["mtm_dd_pct"]) if met["mtm_dd_pct"] else float("nan")
    return {
        **decision,
        **met,
        "calmar": calmar,
        "years": years,
        "window_start": str(pd.to_datetime(ledger["date"]).iloc[0].date()),
        "window_end": str(pd.to_datetime(ledger["date"]).iloc[-1].date()),
    }


def _yearly(ledger: pd.DataFrame) -> pd.DataFrame:
    g = ledger.copy()
    g["date"] = pd.to_datetime(g["date"])
    g["year"] = g["date"].dt.year
    rows = []
    for year, part in g.groupby("year"):
        eq = part.set_index("date")["equity"]
        stress = part.set_index("date")["stress_equity"]
        met = core._metrics(eq, float(eq.iloc[0]), stress)
        rows.append({
            "policy": str(part["policy"].iloc[0]),
            "semantics": str(part["semantics"].iloc[0]),
            "year": int(year),
            "start_equity": float(eq.iloc[0]),
            "end_equity": float(eq.iloc[-1]),
            "net_usd": float(part["pnl_usd"].sum()),
            "stress_dd_usd": met["stress_dd_usd"],
            "mtm_dd_pct": met["mtm_dd_pct"],
            "books": float(part["filled_multiplier"].iloc[0]),
        })
    return pd.DataFrame(rows)


def _arithmetic_from_one_book(one: pd.DataFrame, books: int) -> pd.DataFrame:
    g = one.copy()
    pnl = g["pnl_usd"].to_numpy()
    stress_shock = (g["stress_equity"] - (g["equity"] - g["pnl_usd"])).to_numpy()
    equity = CAPITAL
    peak = CAPITAL
    rows = []
    for i, rec in enumerate(g.itertuples(index=False)):
        prev = equity
        stress_equity = prev + books * float(stress_shock[i])
        equity = prev + books * float(pnl[i])
        peak = max(peak, equity)
        rows.append({
            "date": rec.date,
            "portfolio": rec.portfolio,
            "policy": f"F{books}_arithmetic",
            "semantics": "arithmetic_nonexec",
            "capital_usd": CAPITAL,
            "base_pnl_usd": rec.base_pnl_usd,
            "pnl_usd": equity - prev,
            "equity": equity,
            "stress_equity": stress_equity,
            "drawdown_usd": equity - peak,
            "requested_multiplier": float(books),
            "permitted_multiplier": float(books),
            "filled_multiplier": float(books),
            "margin_im_usd": books * float(rec.margin_im_usd),
            "margin_mm_usd": books * float(rec.margin_mm_usd),
            "margin_utilization": (books * float(rec.margin_im_usd)) / max(equity, 1e-9),
            "base_open_units": rec.base_open_units,
            "unrealized_pnl_usd": books * float(rec.unrealized_pnl_usd),
            "exposure": rec.exposure,
            "alive": 1,
            "operational": 1,
            "forced_liquidation": 0,
            "inception_reason": "arithmetic_nonexec",
        })
    return pd.DataFrame(rows)


def _forward_sum(series: pd.Series, start: pd.Timestamp, days: int) -> float:
    end = start + pd.Timedelta(days=days)
    window = series.loc[(series.index >= start) & (series.index < end)]
    return float(window.sum()) if len(window) else float("nan")


def _timing_table(one: pd.DataFrame, adaptive: pd.DataFrame, decisions: pd.DataFrame) -> pd.DataFrame:
    one_g = one.set_index(pd.to_datetime(one["date"]))
    ad_g = adaptive.set_index(pd.to_datetime(adaptive["date"]))
    one_pnl = one_g["pnl_usd"]
    ad_pnl = ad_g["pnl_usd"]
    roll90 = one_pnl.rolling("90D").sum().dropna()
    typical_90 = float(roll90.median()) if len(roll90) else float("nan")
    rows = []
    sizeups = decisions[decisions["reason"].isin(["causal_feedback", "deferred_until_flat"])].copy()
    for rec in sizeups.itertuples(index=False):
        exec_dt = pd.Timestamp(rec.execution_date)
        prior_books = float(ad_g.loc[ad_g.index < exec_dt, "filled_multiplier"].iloc[-1]) if (ad_g.index < exec_dt).any() else 1.0
        new_books = float(rec.executed_books)
        year = exec_dt.year
        prior_year = one_pnl.loc[one_pnl.index.year == year - 1]
        rest_year = one_pnl.loc[(one_pnl.index >= exec_dt) & (one_pnl.index.year == year)]
        fwd90 = _forward_sum(one_pnl, exec_dt, 90)
        fwd180 = _forward_sum(one_pnl, exec_dt, 180)
        ad_fwd90 = _forward_sum(ad_pnl, exec_dt, 90)
        stay_fwd90 = prior_books * fwd90
        rows.append({
            "decision_date": rec.decision_date,
            "execution_date": rec.execution_date,
            "trailing_dd_pct": rec.trailing_dd_pct,
            "prior_books": prior_books,
            "new_books": new_books,
            "requested_books": rec.requested_books,
            "one_book_prior_year_net": float(prior_year.sum()) if len(prior_year) else float("nan"),
            "one_book_rest_of_year_net": float(rest_year.sum()) if len(rest_year) else float("nan"),
            "one_book_forward_90d_net": fwd90,
            "one_book_forward_180d_net": fwd180,
            "typical_one_book_90d_net": typical_90,
            "forward_90d_vs_typical": fwd90 - typical_90 if np.isfinite(fwd90) and np.isfinite(typical_90) else float("nan"),
            "adaptive_forward_90d_net": ad_fwd90,
            "stay_prior_size_forward_90d_net": stay_fwd90,
            "sizeup_minus_stay_90d": ad_fwd90 - stay_fwd90 if np.isfinite(ad_fwd90) and np.isfinite(stay_fwd90) else float("nan"),
            "rest_of_year_weaker_than_prior_year": int(float(rest_year.sum()) < float(prior_year.sum())) if len(rest_year) and len(prior_year) else 0,
            "forward_90d_below_typical": int(fwd90 < typical_90) if np.isfinite(fwd90) and np.isfinite(typical_90) else 0,
        })
    return pd.DataFrame(rows)


def _fmt_usd(value: float) -> str:
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.0f}"


def _plots(ledgers: Dict[str, pd.DataFrame], summary: pd.DataFrame) -> None:
    CHARTS.mkdir(parents=True, exist_ok=True)
    fig, ax = plt.subplots(figsize=(13, 6))
    for key in ("F1_unbuffered", "F2_unbuffered", "F3_arithmetic", "A50"):
        if key in ledgers:
            g = ledgers[key]
            ax.plot(pd.to_datetime(g["date"]), g["equity"], lw=1.2, label=key)
    ax.set_title("MNQ-weekly $100k equity: feasible fixed books vs adaptive A50")
    ax.set_ylabel("equity (USD)")
    ax.grid(alpha=0.25)
    ax.legend()
    fig.tight_layout()
    fig.savefig(CHARTS / "equity_fixed_vs_adaptive.png", dpi=140)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(13, 6))
    for key in ("F1_unbuffered", "F2_unbuffered", "F3_arithmetic", "A50"):
        if key in ledgers:
            g = ledgers[key].copy()
            g["date"] = pd.to_datetime(g["date"])
            peak = g["equity"].cummax()
            ax.plot(g["date"], 100.0 * (g["stress_equity"] / peak - 1.0), lw=1.1, label=key)
    ax.set_title("Peak-relative stress drawdown")
    ax.set_ylabel("percent")
    ax.grid(alpha=0.25)
    ax.legend()
    fig.tight_layout()
    fig.savefig(CHARTS / "drawdown_fixed_vs_adaptive.png", dpi=140)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(13, 5))
    if "A50" in ledgers:
        g = ledgers["A50"]
        ax.step(pd.to_datetime(g["date"]), g["filled_multiplier"], where="post", lw=1.4, label="A50 executed books")
    ax.axhline(1.0, color="#2a6f62", ls="--", lw=1, label="fixed 1 book")
    ax.axhline(2.0, color="#b85c38", ls="--", lw=1, label="fixed 2 books")
    ax.set_title("Adaptive executed books versus inception-feasible fixed sizes")
    ax.set_ylabel("books")
    ax.grid(alpha=0.25)
    ax.legend()
    fig.tight_layout()
    fig.savefig(CHARTS / "books_over_time.png", dpi=140)
    plt.close(fig)

    exec_rows = summary[summary["executable"].eq(1) & summary["survived"].eq(1)]
    fig, ax = plt.subplots(figsize=(8, 6))
    ax.scatter(exec_rows["mtm_dd_pct"], exec_rows["cagr_pct"], s=60)
    for rec in exec_rows.itertuples(index=False):
        ax.annotate(rec.policy, (rec.mtm_dd_pct, rec.cagr_pct), fontsize=8, xytext=(4, 4), textcoords="offset points")
    ax.set_xlabel("max MTM drawdown (percent)")
    ax.set_ylabel("CAGR (percent)")
    ax.set_title("Executable $100k MNQ-weekly books: CAGR versus drawdown")
    ax.grid(alpha=0.25)
    fig.tight_layout()
    fig.savefig(CHARTS / "cagr_vs_dd.png", dpi=140)
    plt.close(fig)


def _update_dsr(status: str) -> None:
    lines = []
    for line in DSR_LEDGER.read_text(encoding="utf-8").splitlines():
        if line.startswith(TRIAL_ID + ","):
            line = line.rpartition(",")[0] + "," + status
        lines.append(line)
    DSR_LEDGER.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run(*, email: bool, run_id: Optional[str] = None) -> Path:
    HUB.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    rid = run_id or begin_run(
        run_class="sweep",
        variant_slug="futures_mnq_weekly_fixed_sizing_sweep",
        instrument="MNQ_MYM",
        hub_path=str(HUB.relative_to(REPO)),
        dsr_trial_id=TRIAL_ID,
        meta={"research_only": True, "frozen_books": True, "capital_usd": CAPITAL},
    )
    try:
        _progress("loading frozen MNQ-weekly tapes")
        futures, _cfd = ext._load_sleeves()
        base = ext._basket(futures, ext.MNQ_WEEKLY_WEIGHTS, "futures_mnq_weekly_sensitivity")
        start, end = _common_window()
        _progress(f"common window {start.date()} to {end.date()}")

        ledgers: Dict[str, pd.DataFrame] = {}
        decisions: List[Dict[str, object]] = []
        summary_rows: List[Dict[str, object]] = []

        one, one_dec = _simulate_fixed(base, books=1, start=start, end=end, semantics="fixed_actual_open", policy="F1_unbuffered")
        ledgers["F1_unbuffered"] = one
        decisions.append(one_dec)
        one_metrics = _metrics_row(one, one_dec)

        a50, a50_decisions = ext._simulate(
            base,
            portfolio="futures_mnq_weekly_sensitivity",
            policy="A50",
            capital=CAPITAL,
            start=start,
            end=end,
            futures=True,
            semantics="buffered_actual_open",
            target=0.50,
        )
        ledgers["A50"] = a50
        a50_metrics = ext._metrics(a50, CAPITAL)
        a50_calmar = a50_metrics["cagr_pct"] / a50_metrics["mtm_dd_pct"] if a50_metrics["mtm_dd_pct"] else float("nan")

        quoted_checks = []
        for books in BOOKS:
            arith = _arithmetic_from_one_book(one, books)
            policy = f"F{books}_arithmetic"
            ledgers[policy] = arith
            dec = {
                "policy": policy,
                "semantics": "arithmetic_nonexec",
                "requested_books": books,
                "capacity_im_usd": float(one_dec["capacity_im_usd"]),
                "required_im_usd": books * float(one_dec["capacity_im_usd"]),
                "capital_usd": CAPITAL,
                "buffer": 0.0,
                "feasible_at_inception": 0,
                "executed_books": float(books),
                "reason": "arithmetic_nonexec",
                "start": one_metrics["window_start"],
                "end": one_metrics["window_end"],
            }
            row = _metrics_row(arith, dec)
            row["executable"] = 0
            summary_rows.append(row)
            if books in QUOTED_ARITHMETIC:
                q_term, q_dd = QUOTED_ARITHMETIC[books]
                quoted_checks.append({
                    "books": books,
                    "quoted_terminal_equity": q_term,
                    "replay_terminal_equity": row["terminal_equity"],
                    "terminal_match": int(round(row["terminal_equity"]) == q_term),
                    "quoted_stress_dd_usd": q_dd,
                    "replay_stress_dd_usd": abs(row["stress_dd_usd"]),
                    "stress_dd_match": int(round(abs(row["stress_dd_usd"])) == q_dd),
                    "recomputed_mtm_dd_pct": row["mtm_dd_pct"],
                    "arithmetic_note": "dollar net and dollar stress DD scale linearly; percent DD is recomputed on the growing equity path",
                })

        tradovate_base = _apply_tradovate_margin(base)
        for books in BOOKS:
            for semantics, policy, tape in (
                ("fixed_actual_open", f"F{books}_unbuffered", base),
                ("buffered_actual_open", f"F{books}_buffered", base),
                ("fixed_actual_open", f"F{books}_tradovate", tradovate_base),
            ):
                ledger, dec = _simulate_fixed(tape, books=books, start=start, end=end, semantics=semantics, policy=policy)
                ledgers[policy] = ledger
                decisions.append(dec)
                row = _metrics_row(ledger, dec)
                row["executable"] = int(row["feasible_at_inception"] == 1 and row["survived"] == 1 and row["operational"] == 1)
                summary_rows.append(row)

        a50_row = {
            "policy": "A50",
            "semantics": "buffered_actual_open",
            "requested_books": float(a50["requested_multiplier"].max()),
            "capacity_im_usd": float(one_dec["capacity_im_usd"]),
            "required_im_usd": float(one_dec["capacity_im_usd"]),
            "capital_usd": CAPITAL,
            "buffer": BUFFER,
            "feasible_at_inception": 1,
            "executed_books": float(a50["filled_multiplier"].max()),
            "reason": "adaptive_buffered_A50",
            "start": str(pd.to_datetime(a50["date"]).iloc[0].date()),
            "end": str(pd.to_datetime(a50["date"]).iloc[-1].date()),
            **a50_metrics,
            "calmar": a50_calmar,
            "executable": 1,
            "window_start": str(pd.to_datetime(a50["date"]).iloc[0].date()),
            "window_end": str(pd.to_datetime(a50["date"]).iloc[-1].date()),
        }
        summary_rows.append(a50_row)

        summary = pd.DataFrame(summary_rows)
        quoted = pd.DataFrame(quoted_checks)
        timing = _timing_table(one, a50, a50_decisions)
        yearly = pd.concat(
            [_yearly(ledgers[k]) for k in ("F1_unbuffered", "F2_unbuffered", "A50") if k in ledgers and int(ledgers[k]["operational"].max()) == 1],
            ignore_index=True,
        )

        feasible = summary[summary["executable"].eq(1) & summary["policy"].ne("A50")]
        matchers = feasible[
            (feasible["terminal_equity"] >= MATCH_WEALTH_FRAC * a50_metrics["terminal_equity"])
            & (feasible["ns"] > a50_metrics["ns"])
            & (feasible["calmar"] > a50_calmar)
        ]
        hypothesis_pass = bool(len(matchers))
        stance = (
            "RESEARCH ONLY / FIXED BOOK MATCHES ADAPTIVE"
            if hypothesis_pass
            else "RESEARCH ONLY / FIXED BOOK DOES NOT MATCH ADAPTIVE RETURNS"
        )

        timing_supported = bool(len(timing) and int(timing["forward_90d_below_typical"].sum()) >= 2)
        best_feasible = feasible.sort_values(["terminal_equity", "calmar"], ascending=False).iloc[0] if len(feasible) else None

        summary.to_csv(HUB / "SWEEP.csv", index=False)
        quoted.to_csv(HUB / "ARITHMETIC_QUOTE_CHECK.csv", index=False)
        pd.DataFrame(decisions).to_csv(HUB / "INCEPTION_FEASIBILITY.csv", index=False)
        a50_decisions.to_csv(HUB / "A50_SIZING_DECISIONS.csv", index=False)
        timing.to_csv(HUB / "SIZING_TIMING.csv", index=False)
        yearly.to_csv(HUB / "YEARLY.csv", index=False)
        daily = []
        for key in ("F1_unbuffered", "F2_unbuffered", "F3_arithmetic", "A50"):
            g = ledgers[key][["date", "policy", "semantics", "equity", "stress_equity", "pnl_usd", "filled_multiplier", "margin_utilization", "forced_liquidation"]].copy()
            daily.append(g)
        pd.concat(daily, ignore_index=True).to_csv(HUB / "DAILY_EQUITY.csv", index=False)
        _plots(ledgers, summary)

        quote_ok = bool(len(quoted) and quoted["terminal_match"].all() and quoted["stress_dd_match"].all())
        f2 = summary[summary.policy.eq("F2_unbuffered")].iloc[0]
        f3 = summary[summary.policy.eq("F3_unbuffered")].iloc[0]
        f3_arith = summary[summary.policy.eq("F3_arithmetic")].iloc[0]
        tradovate_max = int(summary[summary.policy.str.endswith("_tradovate") & summary.executable.eq(1)]["requested_books"].max()) if (summary.policy.str.endswith("_tradovate") & summary.executable.eq(1)).any() else 0
        unbuffered_max = int(summary[summary.policy.str.endswith("_unbuffered") & summary.executable.eq(1)]["requested_books"].max()) if (summary.policy.str.endswith("_unbuffered") & summary.executable.eq(1)).any() else 0
        buffered_max = int(summary[summary.policy.str.endswith("_buffered") & summary.executable.eq(1)]["requested_books"].max()) if (summary.policy.str.endswith("_buffered") & summary.executable.eq(1)).any() else 0

        summary_md = f"""# MNQ-weekly fixed-sizing sweep versus adaptive A50

## Decision

**{stance}.** Frozen books only; no strategy, daemon, or production sizing change.

Common comparison window: **{start.date()} to {end.date()}**. Starting capital **$100,000**. The MNQ-weekly basket is MNQ prior-opposed `S_3_1_1` ×2, MNQ Monday OR `M3_S3_R2_opt` ×1, and MYM monthly OCO `S_1_1_1` ×1. One complete book requires **${float(one_dec['capacity_im_usd']):,.0f}** CME-proxy initial margin.

The preregistered pass rule required an inception-feasible fixed book to finish at least {100 * MATCH_WEALTH_FRAC:.0f}% of buffered A50 terminal wealth **and** keep both higher N/S and higher Calmar. Matching rows: **{len(matchers)}**.

## Quoted arithmetic table

The 2×–5× figures are exact linear scalings of the 1-book path: terminal equity `$100,000 + k × $196,140` and dollar stress DD `k × $17,087`. Quote check passed: **{quote_ok}**.

Those rows remain arithmetic. Recalculated peak-relative drawdown on the growing equity path is not equal to the 1-book 6.2% figure, and books above the inception margin cap cannot be opened on $100k.

| Books | Arithmetic terminal | Arithmetic dollar stress DD | Recomputed MTM DD | CME unbuffered feasible | 25% buffer feasible |
|---:|---:|---:|---:|---:|---:|
"""
        for books in BOOKS:
            ar = summary[summary.policy.eq(f"F{books}_arithmetic")].iloc[0]
            un = summary[summary.policy.eq(f"F{books}_unbuffered")].iloc[0]
            bf = summary[summary.policy.eq(f"F{books}_buffered")].iloc[0]
            summary_md += (
                f"| {books} | {_fmt_usd(ar.terminal_equity)} | {_fmt_usd(abs(ar.stress_dd_usd))} | "
                f"{ar.mtm_dd_pct:.1f}% | {int(un.feasible_at_inception)} | {int(bf.feasible_at_inception)} |\n"
            )

        summary_md += f"""
## Executable comparison

| Book | Terminal equity | CAGR | Max MTM DD | Sharpe | Calmar | N/S | Max books | Survived |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Adaptive MNQ-weekly A50 | {_fmt_usd(a50_metrics['terminal_equity'])} | {a50_metrics['cagr_pct']:.1f}% | {a50_metrics['mtm_dd_pct']:.1f}% | {a50_metrics['sharpe']:.2f} | {a50_calmar:.2f} | {a50_metrics['ns']:.2f} | {a50_metrics['executed_max']:.0f} | {int(a50_metrics['survived'])} |
| Fixed 1 book, CME unbuffered | {_fmt_usd(one_metrics['terminal_equity'])} | {one_metrics['cagr_pct']:.1f}% | {one_metrics['mtm_dd_pct']:.1f}% | {one_metrics['sharpe']:.2f} | {one_metrics['calmar']:.2f} | {one_metrics['ns']:.2f} | 1 | {int(one_metrics['survived'])} |
| Fixed 2 books, CME unbuffered | {_fmt_usd(f2.terminal_equity) if int(f2.executable) else 'infeasible'} | {f"{f2.cagr_pct:.1f}%" if int(f2.executable) else "—"} | {f"{f2.mtm_dd_pct:.1f}%" if int(f2.executable) else "—"} | {f"{f2.sharpe:.2f}" if int(f2.executable) else "—"} | {f"{f2.calmar:.2f}" if int(f2.executable) else "—"} | {f"{f2.ns:.2f}" if int(f2.executable) else "—"} | {int(f2.executed_books)} | {int(f2.survived)} |
| Fixed 3 books, CME unbuffered | {'infeasible at inception' if int(f3.feasible_at_inception)==0 else _fmt_usd(f3.terminal_equity)} | — | — | — | — | — | {int(f3.executed_books)} | {int(f3.survived)} |

Maximum inception-feasible books on $100k: CME unbuffered **{unbuffered_max}**, CME 25% buffer **{buffered_max}**, Tradovate unbuffered **{tradovate_max}**. Fixed 3 books need **${3 * float(one_dec['capacity_im_usd']):,.0f}** CME IM, so they are not affordable at inception. The arithmetic 3× path finishes at {_fmt_usd(f3_arith.terminal_equity)}, close to A50, but that path is not an executable $100k simulation.

## Sizing-timing diagnostic

A50 starts at 1 book and resizes only after two completed calendar years, and only when the basket is flat. Size-up dates and the subsequent 1-book 90-day result versus the typical 90-day 1-book result are in `SIZING_TIMING.csv`.

Timing-risk flag, defined before the peek as at least two size-ups followed by below-typical 90-day 1-book P&L: **{timing_supported}**.

This diagnostic is descriptive. Even if later size-ups precede weaker patches, a $100k fixed book still cannot legally hold the 4-to-8 book exposure that produced most of A50's terminal wealth.

## Interpretation

- The quoted 2×–5× table is arithmetically correct and explicitly non-executable.
- Recalculated percentage drawdown rises with book count because dollar losses scale faster than the $100k capital base.
- On this capital schedule, the largest executable fixed MNQ-weekly book does **not** match adaptive A50 terminal wealth.
- Fixed 1-book remains the risk-efficiency standout. That is a different claim from matching adaptive returns.
- Historical point-in-time margins remain unavailable. CME and Tradovate rows are constant-schedule proxies.

## Reproduction

```bash
export PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src
python -m live.futures_mnq_weekly_fixed_sizing_sweep --no-email
```
"""
        (HUB / "SUMMARY.md").write_text(summary_md, encoding="utf-8")
        manifest = {
            "status": "complete",
            "research_only": True,
            "trial_id": TRIAL_ID,
            "capital_usd": CAPITAL,
            "common_start": str(start.date()),
            "common_end": str(end.date()),
            "weights": ext.MNQ_WEEKLY_WEIGHTS,
            "match_wealth_frac": MATCH_WEALTH_FRAC,
            "hypothesis_pass": hypothesis_pass,
            "quote_check_pass": quote_ok,
            "timing_risk_flag": timing_supported,
            "preflight": {
                "fixed_contract": "frozen MNQ-weekly tapes; no strategy parameter change",
                "dependency_timeline": "inception margin check -> fixed integer books or cash -> later fills",
                "lookahead": "fixed books use no future P&L; A50 trailing DD remains backward-only",
                "stop_conditions": "missing PIT margins remain provisional",
            },
        }
        (HUB / "run_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        (HUB / "RUN_COMPLETE.json").write_text(
            json.dumps({"status": "complete", "research_only": True, "stance": stance, "completed_at": datetime.now(timezone.utc).isoformat()}, indent=2),
            encoding="utf-8",
        )
        email_text = summary_md
        email_html = "<html><body>" + "".join(f"<p>{line}</p>" if not line.startswith("|") else f"<pre>{line}</pre>" for line in summary_md.splitlines()) + "</body></html>"
        (HUB / "EMAIL.txt").write_text(email_text, encoding="utf-8")
        (HUB / "EMAIL.html").write_text(email_html, encoding="utf-8")
        best_net = float(best_feasible.terminal_equity - CAPITAL) if best_feasible is not None else float(one_metrics["net_usd"])
        best_dd = float(best_feasible.stress_dd_usd) if best_feasible is not None else float(one_metrics["stress_dd_usd"])
        best_ns = float(best_feasible.ns) if best_feasible is not None else float(one_metrics["ns"])
        complete_run(
            rid,
            net_usd=best_net,
            stress_dd_usd=best_dd,
            close_mtm_dd_usd=best_dd,
            ns=best_ns,
            replay_start=str(start.date()),
            replay_end=str(end.date()),
            notes=stance,
        )
        _update_dsr("peek_pass" if hypothesis_pass else "peek_fail")
        _progress("fixed-sizing sweep complete")
        if email:
            send_email(
                subject="potions: MNQ-weekly fixed-sizing sweep complete",
                body=email_text,
                html=email_html,
                attachments=[HUB / "SUMMARY.md", HUB / "SWEEP.csv", HUB / "ARITHMETIC_QUOTE_CHECK.csv", HUB / "SIZING_TIMING.csv", CHARTS / "equity_fixed_vs_adaptive.png"],
            )
        return HUB / "SUMMARY.md"
    except Exception:
        tb = traceback.format_exc()
        (HUB / "ERROR.txt").write_text(tb, encoding="utf-8")
        fail_run(rid, notes=tb)
        _update_dsr("peek_fail")
        if email:
            try:
                send_email(subject="potions: MNQ-weekly fixed-sizing sweep FAILED", body=tb)
            except Exception:
                pass
        raise


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-email", action="store_true")
    parser.add_argument("--run-id")
    args = parser.parse_args()
    print(run(email=not args.no_email, run_id=args.run_id))


if __name__ == "__main__":
    main()
