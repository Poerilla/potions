"""Run top causal HP filter variants (Skip Friday = Mon-Thu, and Tue-Thu only) for
MNQ and NQ GLOBEX_24H LADDER_BE1R through real fixed Engine + PaperBroker (in parallel),
plot equity & drawdown comparison charts, log to broker_run_ledger.csv, and email results.

Run:
  python3 -m live.weekly_p75_5m_causal_filter_engine_verify --email
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

from .notify_email import send_email
from .weekly_p75_5m_four_experiments import load_bars_df, run_one_experiment
from .weekly_p75_5m_globex_mnq_charts_and_nq_hp import reconstruct_trades

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "weekly_p75_5m_exit_sweep_updated" / "engine_causal_filters"
ENGINE_ROOT = REPO / "live" / "state" / "weekly_p75_5m_four_experiments" / "engine_states"

JOBS = [
    ("MNQ", "MNQ", REPO / "live" / "state" / "_cache" / "bars" / "mnq_5m.parquet", 2.0, 0.25, 0.85,
     "GLOBEX_BE1R_SKIP_FRI", {"exit_mode": "ladder_be_tp1", "allowed_days": ["Mon", "Tue", "Wed", "Thu"]}),
    ("MNQ", "MNQ", REPO / "live" / "state" / "_cache" / "bars" / "mnq_5m.parquet", 2.0, 0.25, 0.85,
     "GLOBEX_BE1R_TUE_THU", {"exit_mode": "ladder_be_tp1", "allowed_days": ["Tue", "Wed", "Thu"]}),
    ("NQ", "NQ", REPO / "live" / "state" / "_cache" / "bars" / "nq_5m.parquet", 20.0, 0.25, 2.50,
     "GLOBEX_BE1R_SKIP_FRI", {"exit_mode": "ladder_be_tp1", "allowed_days": ["Mon", "Tue", "Wed", "Thu"]}),
    ("NQ", "NQ", REPO / "live" / "state" / "_cache" / "bars" / "nq_5m.parquet", 20.0, 0.25, 2.50,
     "GLOBEX_BE1R_TUE_THU", {"exit_mode": "ladder_be_tp1", "allowed_days": ["Tue", "Wed", "Thu"]}),
]


def _run_job(job: Tuple) -> Dict:
    sym, inst_name, pq, pv, tick, fee, exp_name, extra_cfg = job
    df = load_bars_df(pq, full_24h=True)
    res = run_one_experiment(sym, inst_name, df, pv, tick, fee, exp_name, extra_cfg)
    print(
        f"[ENGINE {sym:3s}] {exp_name:22s} | tr={res['trades']:4d} | net=${res['net_usd']:10,.0f} | "
        f"DD=${res['closed_dd']:9,.0f} | N/S={res['ns_closed']:5.2f} | WR={res['wr_pct']:5.1f}% | "
        f"PF={res['pf']:5.2f} | errs={res['engine_errors']}",
        flush=True,
    )
    return res


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)

    OUT.mkdir(parents=True, exist_ok=True)
    with ProcessPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(_run_job, JOBS))

    rdf = pd.DataFrame(results)
    rdf.to_csv(OUT / "engine_causal_filter_results.csv", index=False)

    # Plot Engine-verified equity & drawdown curves (Baseline vs Skip Fri vs Tue-Thu) for MNQ and NQ
    fig, axes = plt.subplots(2, 2, figsize=(16, 10))
    specs = [
        ("MNQ", 2.0, 0.85, [
            ("Baseline (Mon-Fri)", ENGINE_ROOT / "mnq_top_globex_24h_ladder_be1r" / "fills.csv", "#7f8c8d"),
            ("Skip Friday (Mon-Thu)", ENGINE_ROOT / "mnq_globex_be1r_skip_fri" / "fills.csv", "#009c5b"),
            ("Tue-Thu Only", ENGINE_ROOT / "mnq_globex_be1r_tue_thu" / "fills.csv", "#2e86c1"),
        ]),
        ("NQ", 20.0, 2.50, [
            ("Baseline (Mon-Fri)", ENGINE_ROOT / "nq_top_globex_24h_ladder_be1r" / "fills.csv", "#7f8c8d"),
            ("Skip Friday (Mon-Thu)", ENGINE_ROOT / "nq_globex_be1r_skip_fri" / "fills.csv", "#009c5b"),
            ("Tue-Thu Only", ENGINE_ROOT / "nq_globex_be1r_tue_thu" / "fills.csv", "#2e86c1"),
        ]),
    ]

    for row_i, (sym, pv, fee, series) in enumerate(specs):
        ax_eq = axes[row_i, 0]
        ax_dd = axes[row_i, 1]
        for lbl, fp, col in series:
            tr = reconstruct_trades(fp, pv=pv, fee=fee).sort_values("exit_ts")
            eq = tr["net_usd"].cumsum()
            dd = eq - eq.cummax()
            ns = float(eq.iloc[-1] / abs(dd.min())) if dd.min() < 0 else 0.0
            ax_eq.plot(tr["exit_ts"], eq, lw=1.7, color=col, label=f"{lbl} ({len(tr)}tr, ${eq.iloc[-1]:,.0f}, N/S {ns:.2f})")
            ax_dd.plot(tr["exit_ts"], dd, lw=1.4, color=col, label=f"{lbl} (DD ${dd.min():,.0f})")
        ax_eq.set_title(f"{sym} GLOBEX_24H LADDER_BE1R — Engine Equity Curves", fontweight="bold")
        ax_eq.set_ylabel("Cumulative Net USD")
        ax_eq.legend(fontsize=8.5)
        ax_eq.grid(True, alpha=0.25)
        ax_dd.set_title(f"{sym} GLOBEX_24H LADDER_BE1R — Closed Drawdown", fontweight="bold")
        ax_dd.set_ylabel("Drawdown USD")
        ax_dd.legend(fontsize=8.5)
        ax_dd.grid(True, alpha=0.25)

    fig.suptitle("Fixed Engine + PaperBroker Verification: Top Causal HP Filters (MNQ & NQ GLOBEX_24H LADDER_BE1R)", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.96])
    png = OUT / "engine_causal_filters_equity_dd.png"
    fig.savefig(png, dpi=150)
    plt.close(fig)

    lines = [
        "# Engine + PaperBroker Verification — Top Causal HP Filters (`GLOBEX_24H` `LADDER_BE1R`)",
        "",
        "| Symbol | Variant | Trades | Net USD | Closed DD | N/S | WR % | PF | Avg Hold (h) | Errors |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in rdf.iterrows():
        lines.append(
            f"| {r['symbol']} | `{r['experiment']}` | {r['trades']} | ${r['net_usd']:,.0f} | ${r['closed_dd']:,.0f} | "
            f"{r['ns_closed']:.2f} | {r['wr_pct']:.1f}% | {r['pf']:.2f} | {r['avg_hold_hrs']:.1f} | {r['engine_errors']} |"
        )
    report = "\n".join(lines) + "\n"
    (OUT / "ENGINE_CAUSAL_FILTERS_REPORT.md").write_text(report, encoding="utf-8")

    if args.email:
        send_email(
            subject="potions ENGINE VERIFIED: MNQ & NQ GLOBEX_24H LADDER_BE1R Causal Filter Variants",
            body=report + f"\nArtifacts: {OUT}\n",
            to=args.to,
            attachments=[str(png)],
        )
        print("Sent Engine causal filter verification email", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
