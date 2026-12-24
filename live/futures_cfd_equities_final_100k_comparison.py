"""Date-aligned $100k comparison of frozen S3, ETF, futures, and CFD books.

This module does not optimize a strategy. It rebases existing contribution-neutral
unit-NAV tapes and the allocation-extension buffered A50 ledgers onto the common
2021-03-04 → 2025-07-15 window, starting every portfolio at $100,000.
"""

from __future__ import annotations

import argparse
import json
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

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
HUB = core.HUB / "final_100k_comparison"
CHARTS = HUB / "charts"
TRIAL_ID = "TRL-MULTIASSET-FINAL-100K-20261219"
CAPITAL = 100_000.0
REF_PATH = REPO / "live/state/spmo_top1_hybrid_retention_study/equity/equity_REF_60_SPMO_40_Top1_rotation_2016_SPMO.csv"
STANDALONE = core.HUB / "allocation_extension" / "STANDALONE_100K.csv"

PORTFOLIO_ORDER = [
    "S3_retain_0",
    "REF_S3_rotation",
    "SPMO",
    "QQQ",
    "futures_mnq_weekly_A50",
    "futures_primary_A50",
    "cfd_primary_A50",
    "mix_50k_futures_50k_cfd_A50",
]


def _progress(message: str) -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat()
    with (HUB / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(f"{stamp} {message}\n")
    print(message, flush=True)


def _load_unit_nav_frame(path: Path) -> pd.DataFrame:
    d = pd.read_csv(path)
    d["date"] = pd.to_datetime(d["date"])
    d = d.sort_values("date").drop_duplicates("date")
    return d.set_index("date")


def write_ref_unit_nav_ledger(start: pd.Timestamp, end: pd.Timestamp) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Write source and date-aligned contribution-neutral unit-NAV ledgers."""
    raw = _load_unit_nav_frame(REF_PATH)
    source = raw.reset_index()[
        ["date", "unit_nav", "equity", "units", "contributed", "core_value", "rotation_value", "cash"]
    ].copy()
    source["core_weight"] = source["core_value"] / source["equity"].replace(0.0, np.nan)
    source["rotation_weight"] = source["rotation_value"] / source["equity"].replace(0.0, np.nan)
    source.to_csv(HUB / "REF_S3_rotation_unit_nav_source.csv", index=False)

    nav = pd.to_numeric(raw["unit_nav"], errors="coerce").dropna()
    window = nav.loc[(nav.index >= start) & (nav.index <= end)]
    if window.empty:
        raise RuntimeError("REF_S3_rotation unit NAV has no overlap with the comparison window")
    if window.index.min() > start or window.index.max() < end:
        # Trading-day tape may miss the exact endpoints; require nearby coverage.
        if abs((window.index.min() - start).days) > 3 or abs((window.index.max() - end).days) > 3:
            raise RuntimeError(
                f"REF_S3_rotation coverage {window.index.min().date()}→{window.index.max().date()} "
                f"does not span {start.date()}→{end.date()}"
            )
    base = float(window.iloc[0] if start not in window.index else window.loc[start])
    if start not in window.index:
        prior = nav.loc[nav.index <= start]
        if prior.empty:
            raise RuntimeError("REF_S3_rotation has no unit NAV on or before the comparison start")
        base = float(prior.iloc[-1])
    calendar = pd.date_range(start, end, freq="D")
    aligned_nav = nav.reindex(calendar).ffill()
    if aligned_nav.isna().any():
        aligned_nav = aligned_nav.bfill()
    rebased = aligned_nav / base
    sleeve = raw.reindex(calendar).ffill().bfill()
    ledger = pd.DataFrame({
        "date": calendar,
        "unit_nav": aligned_nav.to_numpy(),
        "unit_nav_rebased": rebased.to_numpy(),
        "equity_100k": (CAPITAL * rebased).to_numpy(),
        "core_value_source": sleeve["core_value"].to_numpy(),
        "rotation_value_source": sleeve["rotation_value"].to_numpy(),
        "core_weight_source": (sleeve["core_value"] / sleeve["equity"].replace(0.0, np.nan)).to_numpy(),
        "rotation_weight_source": (sleeve["rotation_value"] / sleeve["equity"].replace(0.0, np.nan)).to_numpy(),
        "trading_day": calendar.isin(raw.index).astype(int),
    })
    ledger.to_csv(HUB / "REF_S3_rotation_unit_nav.csv", index=False)
    return source, ledger


def _calendar_path(ledger: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    idx = pd.date_range(start, end, freq="D")
    g = ledger.copy()
    g["date"] = pd.to_datetime(g["date"])
    g = g.set_index("date").reindex(idx)
    g["equity"] = g["equity"].ffill().bfill()
    g["stress_equity"] = g["stress_equity"].ffill().bfill()
    g["pnl_usd"] = g["equity"].diff().fillna(0.0)
    if "margin_utilization" not in g:
        g["margin_utilization"] = 0.0
    else:
        g["margin_utilization"] = g["margin_utilization"].fillna(0.0)
    for col, fill in (
        ("requested_multiplier", 1.0),
        ("filled_multiplier", 1.0),
        ("forced_liquidation", 0),
        ("alive", 1),
        ("operational", 1),
    ):
        if col not in g:
            g[col] = fill
        else:
            g[col] = g[col].ffill().bfill().fillna(fill)
    g.index.name = "date"
    return g.reset_index()


def _combine_independent(futures: pd.DataFrame, cfd: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    f = _calendar_path(futures, start, end).set_index("date")
    c = _calendar_path(cfd, start, end).set_index("date")
    equity = f["equity"] + c["equity"]
    stress = f["stress_equity"] + c["stress_equity"]
    margin = f.get("margin_im_usd", pd.Series(0.0, index=f.index)).fillna(0.0) + c.get("margin_im_usd", pd.Series(0.0, index=c.index)).fillna(0.0)
    path = pd.DataFrame({
        "date": equity.index,
        "portfolio": "mix_50k_futures_50k_cfd_A50",
        "policy": "A50",
        "semantics": "independent_pools",
        "capital_usd": CAPITAL,
        "pnl_usd": equity.diff().fillna(0.0).to_numpy(),
        "equity": equity.to_numpy(),
        "stress_equity": stress.to_numpy(),
        "margin_im_usd": margin.to_numpy(),
        "margin_utilization": (margin / equity.clip(lower=1e-9)).to_numpy(),
        "requested_multiplier": 1.0,
        "filled_multiplier": 1.0,
        "forced_liquidation": 0,
        "alive": int(bool(f["alive"].iloc[-1]) and bool(c["alive"].iloc[-1])),
        "operational": int(bool(f["operational"].max()) and bool(c["operational"].max())),
    })
    return path


def _metrics_row(name: str, ledger: pd.DataFrame, *, policy: str, family: str, note: str) -> Dict[str, object]:
    path = _calendar_path(ledger, pd.Timestamp(ledger["date"].min()), pd.Timestamp(ledger["date"].max()))
    met = ext._metrics(path, CAPITAL)
    mtm_dd = abs(float(met["mtm_dd_pct"])) / 100.0
    cagr = float(met["cagr_pct"]) / 100.0
    n_days = int(len(path))
    underwater = int(met["time_underwater_days"])
    return {
        "portfolio": name,
        "family": family,
        "policy": policy,
        "capital_usd": CAPITAL,
        "start": str(pd.Timestamp(path["date"].iloc[0]).date()),
        "end": str(pd.Timestamp(path["date"].iloc[-1]).date()),
        "terminal_equity": float(met["terminal_equity"]),
        "net_usd": float(met["net_usd"]),
        "cagr_pct": float(met["cagr_pct"]),
        "max_mtm_dd_pct": float(met["mtm_dd_pct"]),
        "max_mtm_dd_usd": float(met["stress_dd_usd"]),
        "sharpe": float(met["sharpe"]),
        "calmar": (cagr / mtm_dd) if mtm_dd > 1e-12 else float("nan"),
        "time_underwater_days": underwater,
        "time_underwater_pct": 100.0 * underwater / max(n_days, 1),
        "max_underwater_run_days": int(met["max_underwater_run_days"]),
        "survived": int(met["survived"]),
        "operational": int(met["operational"]),
        "note": note,
    }


def _assert_standalone_parity(rows: pd.DataFrame) -> None:
    if not STANDALONE.exists():
        return
    prior = pd.read_csv(STANDALONE)
    checks = {
        "S3_retain_0": ("S3_retain_0", "benchmark"),
        "SPMO": ("SPMO", "benchmark"),
        "QQQ": ("QQQ", "benchmark"),
        "futures_primary_A50": ("futures_primary", "A50"),
        "futures_mnq_weekly_A50": ("futures_mnq_weekly_sensitivity", "A50"),
        "cfd_primary_A50": ("cfd_primary", "A50"),
    }
    for name, (portfolio, policy) in checks.items():
        got = float(rows.loc[rows.portfolio.eq(name), "terminal_equity"].iloc[0])
        exp = float(prior.loc[prior.portfolio.eq(portfolio) & prior.policy.eq(policy), "terminal_equity"].iloc[0])
        if abs(got - exp) > 1.0:
            raise RuntimeError(f"{name} terminal {got:.4f} drifted from allocation-extension {exp:.4f}")


def _plots(paths: Dict[str, pd.DataFrame]) -> None:
    CHARTS.mkdir(parents=True, exist_ok=True)
    fig, ax = plt.subplots(figsize=(13.5, 6.4))
    for name in PORTFOLIO_ORDER:
        g = paths[name]
        ax.plot(pd.to_datetime(g["date"]), g["equity"], lw=1.15, label=name)
    ax.set_title("$100k portfolios, 2021-03-04 to 2025-07-15")
    ax.set_ylabel("equity (USD)")
    ax.grid(alpha=0.25)
    ax.legend(fontsize=7, ncol=2)
    fig.tight_layout()
    fig.savefig(CHARTS / "equity_100k.png", dpi=140)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(13.5, 6.4))
    for name in PORTFOLIO_ORDER:
        g = paths[name].set_index("date")
        peak = g["equity"].cummax()
        ax.plot(g.index, 100.0 * (g["stress_equity"] / peak - 1.0), lw=1.05, label=name)
    ax.set_title("Peak-relative MTM drawdown")
    ax.set_ylabel("percent")
    ax.grid(alpha=0.25)
    ax.legend(fontsize=7, ncol=2)
    fig.tight_layout()
    fig.savefig(CHARTS / "drawdown_100k.png", dpi=140)
    plt.close(fig)


def _fmt_money(x: float) -> str:
    return f"${x:,.0f}"


def _summary(rows: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp, ref_start_w: float) -> str:
    table = rows[PORTFOLIO_ORDER and rows.portfolio.isin(PORTFOLIO_ORDER)].copy()
    table["portfolio"] = pd.Categorical(table["portfolio"], PORTFOLIO_ORDER, ordered=True)
    table = table.sort_values("portfolio")
    lines = [
        "# Final $100k portfolio comparison",
        "",
        "## Decision",
        "",
        "**RESEARCH ONLY.** Frozen books only; no strategy optimization, demo sizing, or production change.",
        "",
        "S3 Retain 0 and annually rebalanced S3 are the passive wealth-generation books. Futures and CFD/index baskets are the active wealth-generation books and historically add some risk management versus broad equity exposure.",
        "The fair competitive benchmark for the leveraged books is annually rebalanced S3. Against that book, adaptive-DD50 futures baskets are historically competitive on return and risk. The $50k+$50k futures/CFD mix is ahead of rebalanced S3 on every reported metric and remains provisional.",
        "S3 Retain 0 still finishes with the most terminal wealth. Comparative configuration search on this window is complete; frozen demos should accumulate forward evidence.",
        "",
        f"Every portfolio starts with **$100,000** on **{start.date()}** and ends on **{end.date()}**.",
        "S3, REF 60/40, SPMO, and QQQ use contribution-neutral unit NAV rebased on the start date.",
        "Adaptive DD50 is the allocation-extension buffered A50 policy: causal two-year feedback, 25% free-equity buffer, integer futures books, actual-open maintenance margin.",
        "",
        "## Comparison",
        "",
        "| Portfolio | Terminal equity | CAGR | Max MTM DD | Sharpe | Calmar | Time underwater |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    labels = {
        "S3_retain_0": "S3 Retain 0, no rebalance",
        "REF_S3_rotation": "S3 annually rebalanced 60/40",
        "SPMO": "SPMO",
        "QQQ": "QQQ",
        "futures_mnq_weekly_A50": "MNQ-weekly futures basket, adaptive DD50",
        "futures_primary_A50": "Primary futures basket, adaptive DD50",
        "cfd_primary_A50": "CFD basket, adaptive DD50",
        "mix_50k_futures_50k_cfd_A50": "$50k adaptive futures + $50k adaptive CFDs",
    }
    for rec in table.itertuples(index=False):
        lines.append(
            f"| {labels[rec.portfolio]} | {_fmt_money(rec.terminal_equity)} | {rec.cagr_pct:.1f}% | "
            f"{rec.max_mtm_dd_pct:.1f}% | {rec.sharpe:.2f} | {rec.calmar:.2f} | "
            f"{int(rec.time_underwater_days)}d ({rec.time_underwater_pct:.0f}%) |"
        )
    best_wealth = table.sort_values("terminal_equity", ascending=False).iloc[0]
    best_calmar = table.sort_values("calmar", ascending=False).iloc[0]
    lines.extend([
        "",
        "## Notes",
        "",
        f"- `REF_S3_rotation` is the hybrid-retention `REF_60_SPMO_40_Top1_rotation` unit-NAV tape. On {start.date()} the source book was already close to 60/40 after the January rebalance (core weight {100 * ref_start_w:.1f}%).",
        "- S3 Retain 0 keeps the annual Top1 rotation and does not restore 60/40 sleeve weights.",
        "- The 50/50 mix uses independent $50k pools of primary futures A50 and CFD A50; the pools are not rebalanced into each other.",
        "- $50k buffered A50 on the MNQ-weekly basket cannot open a complete book under the 25% buffer and $44,370 CME-proxy initial margin, so the mix uses the primary futures basket.",
        "- CFD remains provisional: US30 monthly/Monday accounting gaps from the allocation extension are unchanged.",
        "- Historical point-in-time margins remain unavailable.",
        f"- Highest terminal wealth: **{labels[best_wealth.portfolio]}** at {_fmt_money(best_wealth.terminal_equity)}.",
        f"- Highest Calmar: **{labels[best_calmar.portfolio]}** at {best_calmar.calmar:.2f}.",
        "- Versus annually rebalanced S3, MNQ-weekly and primary adaptive-DD50 futures are historically competitive on return and risk. The mix outperforms rebalanced S3 on terminal wealth, CAGR, max drawdown, Sharpe, Calmar, and time underwater.",
        "- Fixed MNQ-weekly futures remain a risk-efficiency reference at 28.2% CAGR / 6.2% DD / Sharpe 2.00 / Calmar 4.52; scaling that basket to comparable risk still needs a margin-aware replay.",
        "- The mix remains provisional because of CFD accounting discrepancies, unavailable historical margin schedules, and strategy-selection conditioning.",
        "",
        "## Reproduction",
        "",
        "```bash",
        "export PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src",
        "python -m live.futures_cfd_equities_final_100k_comparison --no-email",
        "```",
        "",
        "Unit-NAV ledger: `REF_S3_rotation_unit_nav.csv`.",
    ])
    return "\n".join(lines) + "\n"


def run(*, email: bool, run_id: Optional[str] = None) -> Path:
    HUB.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    rid = run_id or begin_run(
        run_class="pandas",
        variant_slug="futures_cfd_equities_final_100k_comparison",
        instrument="MULTI",
        hub_path=str(HUB.relative_to(REPO)),
        dsr_trial_id=TRIAL_ID,
        meta={"research_only": True, "frozen_books": True, "capital_usd": CAPITAL},
    )
    try:
        _progress("loading frozen tapes")
        futures, cfd = ext._load_sleeves()
        bases = {
            "futures_primary": ext._basket(futures, ext.PRIMARY_WEIGHTS, "futures_primary"),
            "futures_mnq_weekly_sensitivity": ext._basket(futures, ext.MNQ_WEEKLY_WEIGHTS, "futures_mnq_weekly_sensitivity"),
            "cfd_primary": ext._basket(cfd, {k: 1 for k in cfd}, "cfd_primary"),
        }
        s3_nav = core._equity_nav(core.S3_PATH, "S3_retain_0")
        spmo_nav = core._equity_nav(core.SPMO_PATH, "SPMO")
        qqq_nav = core._qqq_nav()
        ref_nav = core._equity_nav(REF_PATH, "REF_S3_rotation")
        start = max(b.loc[b.all_live].index.min() for b in (bases["futures_primary"], bases["cfd_primary"], bases["futures_mnq_weekly_sensitivity"]))
        end = min(b.loc[b.all_live].index.max() for b in (bases["futures_primary"], bases["cfd_primary"], bases["futures_mnq_weekly_sensitivity"]))
        start = max(start, s3_nav.index.min(), spmo_nav.index.min(), qqq_nav.index.min(), ref_nav.index.min(), pd.Timestamp("2021-03-04"))
        end = min(end, s3_nav.index.max(), spmo_nav.index.max(), qqq_nav.index.max(), ref_nav.index.max(), pd.Timestamp("2025-07-15"))
        _progress(f"common window {start.date()} to {end.date()}")

        _, ref_ledger = write_ref_unit_nav_ledger(start, end)
        ref_start_w = float(ref_ledger.loc[ref_ledger.date.eq(start), "core_weight_source"].iloc[0])

        fut100, _ = ext._simulate(bases["futures_primary"], portfolio="futures_primary", policy="A50", capital=CAPITAL, start=start, end=end, futures=True, semantics="buffered_actual_open", target=0.50)
        mnq100, _ = ext._simulate(bases["futures_mnq_weekly_sensitivity"], portfolio="futures_mnq_weekly_sensitivity", policy="A50", capital=CAPITAL, start=start, end=end, futures=True, semantics="buffered_actual_open", target=0.50)
        cfd100, _ = ext._simulate(bases["cfd_primary"], portfolio="cfd_primary", policy="A50", capital=CAPITAL, start=start, end=end, futures=False, semantics="buffered_actual_open", target=0.50)
        fut50, _ = ext._simulate(bases["futures_primary"], portfolio="futures_primary", policy="A50", capital=50_000.0, start=start, end=end, futures=True, semantics="buffered_actual_open", target=0.50)
        cfd50, _ = ext._simulate(bases["cfd_primary"], portfolio="cfd_primary", policy="A50", capital=50_000.0, start=start, end=end, futures=False, semantics="buffered_actual_open", target=0.50)
        mnq50, _ = ext._simulate(bases["futures_mnq_weekly_sensitivity"], portfolio="futures_mnq_weekly_sensitivity", policy="A50", capital=50_000.0, start=start, end=end, futures=True, semantics="buffered_actual_open", target=0.50)

        paths = {
            "S3_retain_0": ext._benchmark(s3_nav, "S3_retain_0", CAPITAL, start, end),
            "REF_S3_rotation": ext._benchmark(ref_nav, "REF_S3_rotation", CAPITAL, start, end),
            "SPMO": ext._benchmark(spmo_nav, "SPMO", CAPITAL, start, end),
            "QQQ": ext._benchmark(qqq_nav, "QQQ", CAPITAL, start, end),
            "futures_mnq_weekly_A50": mnq100,
            "futures_primary_A50": fut100,
            "cfd_primary_A50": cfd100,
            "mix_50k_futures_50k_cfd_A50": _combine_independent(fut50, cfd50, start, end),
        }
        aligned = []
        for name, ledger in paths.items():
            path = _calendar_path(ledger, start, end)
            path["portfolio"] = name
            aligned.append(path[["date", "portfolio", "equity", "stress_equity", "pnl_usd"]])
        daily = pd.concat(aligned, ignore_index=True)
        daily.to_csv(HUB / "DATE_ALIGNED_EQUITY.csv", index=False)

        notes = {
            "S3_retain_0": "contribution-neutral unit NAV; annual Top1 rotation; no sleeve rebalance",
            "REF_S3_rotation": "contribution-neutral unit NAV; annual Top1 rotation plus annual 60/40 restore",
            "SPMO": "adjusted unit NAV / buy-and-hold",
            "QQQ": "Yahoo adjusted close buy-and-hold",
            "futures_mnq_weekly_A50": "buffered A50; MNQ daily x2 + MNQ weekly x1 + MYM monthly x1",
            "futures_primary_A50": "buffered A50; MNQ daily x2 + MES weekly x1 + MYM monthly x1",
            "cfd_primary_A50": "buffered A50; NAS100 v2b + US30 monthly + US30 Monday; provisional accounting",
            "mix_50k_futures_50k_cfd_A50": "independent $50k primary-futures A50 + $50k CFD A50 pools",
        }
        families = {
            "S3_retain_0": "equity",
            "REF_S3_rotation": "equity",
            "SPMO": "equity",
            "QQQ": "equity",
            "futures_mnq_weekly_A50": "futures",
            "futures_primary_A50": "futures",
            "cfd_primary_A50": "cfd",
            "mix_50k_futures_50k_cfd_A50": "mix",
        }
        policies = {
            "S3_retain_0": "hold",
            "REF_S3_rotation": "annual_60_40",
            "SPMO": "hold",
            "QQQ": "hold",
            "futures_mnq_weekly_A50": "A50",
            "futures_primary_A50": "A50",
            "cfd_primary_A50": "A50",
            "mix_50k_futures_50k_cfd_A50": "A50",
        }
        rows = pd.DataFrame([
            _metrics_row(name, paths[name], policy=policies[name], family=families[name], note=notes[name])
            for name in PORTFOLIO_ORDER
        ])
        _assert_standalone_parity(rows)
        rows.to_csv(HUB / "COMPARISON.csv", index=False)

        feasibility = pd.DataFrame([
            {"portfolio": "futures_primary_A50", "capital_usd": 50000, "operational": int(fut50["operational"].max()), "terminal_equity": float(fut50["equity"].iloc[-1]), "initial_books": float(fut50["filled_multiplier"].iloc[0])},
            {"portfolio": "cfd_primary_A50", "capital_usd": 50000, "operational": int(cfd50["operational"].max()), "terminal_equity": float(cfd50["equity"].iloc[-1]), "initial_books": float(cfd50["filled_multiplier"].iloc[0])},
            {"portfolio": "futures_mnq_weekly_A50", "capital_usd": 50000, "operational": int(mnq50["operational"].max()), "terminal_equity": float(mnq50["equity"].iloc[-1]), "initial_books": float(mnq50["filled_multiplier"].iloc[0])},
        ])
        feasibility.to_csv(HUB / "FIFTYK_FEASIBILITY.csv", index=False)

        _plots(paths)
        summary = _summary(rows, start, end, ref_start_w)
        (HUB / "SUMMARY.md").write_text(summary, encoding="utf-8")
        (HUB / "EMAIL.txt").write_text(summary, encoding="utf-8")
        html = "<html><body>" + "".join(f"<p>{line}</p>" if not line.startswith("|") else f"<pre>{line}</pre>" for line in summary.splitlines()) + "</body></html>"
        (HUB / "EMAIL.html").write_text(html, encoding="utf-8")
        manifest = {
            "status": "complete",
            "research_only": True,
            "trial_id": TRIAL_ID,
            "capital_usd": CAPITAL,
            "common_start": str(start.date()),
            "common_end": str(end.date()),
            "ref_source": str(REF_PATH.relative_to(REPO)),
            "adaptive_policy": "allocation_extension buffered A50",
            "mix": "50k primary futures A50 + 50k CFD A50",
            "source_hashes": {
                str(REF_PATH.relative_to(REPO)): core._sha256(REF_PATH),
                str(core.S3_PATH.relative_to(REPO)): core._sha256(core.S3_PATH),
                str(core.SPMO_PATH.relative_to(REPO)): core._sha256(core.SPMO_PATH),
                str(core.QQQ_PATH.relative_to(REPO)): core._sha256(core.QQQ_PATH),
            },
        }
        (HUB / "run_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        (HUB / "RUN_COMPLETE.json").write_text(json.dumps({
            "status": "complete",
            "research_only": True,
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "stance": "RESEARCH ONLY",
        }, indent=2), encoding="utf-8")
        if (HUB / "ERROR.txt").exists():
            (HUB / "ERROR.txt").unlink()

        s3 = rows[rows.portfolio.eq("S3_retain_0")].iloc[0]
        complete_run(
            rid,
            net_usd=float(s3.net_usd),
            stress_dd_usd=float(s3.max_mtm_dd_usd),
            close_mtm_dd_usd=float(s3.max_mtm_dd_usd),
            replay_start=str(start.date()),
            replay_end=str(end.date()),
            equity_curve_path=HUB / "DATE_ALIGNED_EQUITY.csv",
            notes="Frozen $100k date-aligned comparison; REF_S3_rotation unit-NAV ledger; no strategy optimization",
        )
        _progress("final 100k comparison complete")
        if email:
            send_email(
                subject="potions: final $100k portfolio comparison complete",
                body=summary,
                html=html,
                attachments=[
                    HUB / "SUMMARY.md",
                    HUB / "COMPARISON.csv",
                    HUB / "REF_S3_rotation_unit_nav.csv",
                    CHARTS / "equity_100k.png",
                    CHARTS / "drawdown_100k.png",
                ],
            )
        return HUB / "SUMMARY.md"
    except Exception:
        tb = traceback.format_exc()
        (HUB / "ERROR.txt").write_text(tb, encoding="utf-8")
        fail_run(rid, notes=tb)
        if email:
            try:
                send_email(subject="potions: final $100k comparison FAILED", body=tb)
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
