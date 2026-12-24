"""Mature trend rotation restricted to sector/basket Top-1 sticks + gate grid.

Same mature book as ``trend_entry_gates`` (age 60–180, prefer mature, TP/SL 10%),
but the pick list only admits each sector's Top-1 stick (highest catalog mcap —
identical to ``sector_trend_signals`` scope=top1). Re-runs the skip-entry gate
grid to see whether ``spy_sma150_slope`` remains the best sit-out filter.

  python -m live.mature_trend_sector_top1 --email
  python -m live.mature_trend_sector_top1 --email --quick
"""

from __future__ import annotations

import argparse
import json
import traceback
from dataclasses import replace
from pathlib import Path
from typing import Dict, List

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .trend_entry_gates import GATE_BLURBS
from .young_trend_rotation import (
    CAPITAL,
    ENTRY_GATES,
    Params,
    _build_regime,
    _load_panel,
    _metrics,
    _sector_top1_map,
    _sector_trending_map,
    _spy_bh,
    _universe,
    simulate,
)

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "mature_trend_sector_top1"

MATCHED_TP = 0.10
MATCHED_SL = 0.10

# Same mature book used when spy_sma150_slope won the prior gate study.
MATURE_BASE = Params(
    min_age=60,
    max_age=180,
    max_ext=0.40,
    tp=MATCHED_TP,
    sl=MATCHED_SL,
    age_prefer="mature",
    sector_top1_only=True,
    entry_gate="none",
    label="mature_top1",
)

# Prior unrestricted mature best (from live/state/trend_entry_gates).
PRIOR_BEST_GATE = "spy_sma150_slope"
PRIOR_BEST = {
    "gate": "spy_sma150_slope",
    "final": 11955.0,
    "cagr": 0.1342,
    "mdd": -0.1706,
    "sharpe": 0.8216,
    "n_trades": 98,
    "gate_block_days": 52,
}
PRIOR_NONE = {
    "gate": "none",
    "final": 11165.0,
    "cagr": 0.1231,
    "mdd": -0.2482,
    "sharpe": 0.76,
    "n_trades": 104,
    "gate_block_days": 0,
}


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def run(quick: bool = False, refresh: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    (OUT / "charts").mkdir(exist_ok=True)

    top1_map = _sector_top1_map()
    pd.DataFrame(
        [{"sector": k, "top1_ticker": v} for k, v in sorted(top1_map.items())]
    ).to_csv(OUT / "sector_top1.csv", index=False)
    _progress("sector Top-1 sticks: %d" % len(top1_map))

    ticker_sector = _universe()
    frames, failed = _load_panel(list(ticker_sector.keys()), refresh=refresh)
    ticker_sector = {t: s for t, s in ticker_sector.items() if t in frames}
    # How many Top-1 sticks actually loaded?
    loaded_top1 = sorted(t for t in top1_map.values() if t in frames)
    missing_top1 = sorted(t for t in top1_map.values() if t not in frames)
    _progress("loaded %d failed %d | top1 loaded %d missing %s" % (len(frames), len(failed), len(loaded_top1), missing_top1))
    (OUT / "failed_tickers.txt").write_text("\n".join(failed), encoding="utf-8")
    (OUT / "top1_loaded.json").write_text(
        json.dumps({"loaded": loaded_top1, "missing": missing_top1}, indent=2),
        encoding="utf-8",
    )

    sector_trend = _sector_trending_map(frames, ticker_sector, allow_accumulate=False)
    regime = _build_regime(frames, ticker_sector)
    spy_cov = {
        "spy_sma150_pct": float(regime["spy_sma150"].mean()),
        "spy_3ma_pct": float(regime["spy_3ma"].mean()),
        "spy_sma150_slope_pct": float(regime["spy_sma150_slope"].mean()),
    }
    (OUT / "regime_coverage.json").write_text(json.dumps(spy_cov, indent=2), encoding="utf-8")

    all_dates = sorted({d for df in frames.values() for d in df["date"].tolist()})
    years = max((all_dates[-1] - all_dates[0]).days / 365.25, 1e-9) if all_dates else 1.0
    spy = _spy_bh(all_dates)

    gates = list(ENTRY_GATES) if not quick else ["none", "spy_sma150", "spy_sma150_slope", "spy_3ma", "stock_3ma"]

    rows: List[Dict] = []
    sims: Dict[str, Dict] = {}
    for gate in gates:
        p = replace(MATURE_BASE, entry_gate=gate, label="mature_top1__%s" % gate)
        _progress("sim %s" % p.label)
        sim = simulate(frames, ticker_sector, sector_trend, p, regime=regime)
        met = _metrics(sim, years)
        rows.append(
            {
                **met,
                "book": "mature_top1",
                "gate": gate,
                "gate_blurb": GATE_BLURBS.get(gate, ""),
                "label": p.label,
                "n_trades": met["n_trades"],
                "sector_top1_only": True,
            }
        )
        sims[p.label] = sim
        # Persist trades/equity for none + prior-best + whatever wins later
        pd.DataFrame(sim["trades"]).to_csv(OUT / ("trades_%s.csv" % gate), index=False)
        pd.DataFrame(sim["equity"]).to_csv(OUT / ("equity_%s.csv" % gate), index=False)
        _progress(
            "  final=$%.0f CAGR=%.1f%% MDD=%.1f%% n=%d gate_block_days=%d idle=%d"
            % (
                met["final"],
                100 * met["cagr"],
                100 * met["mdd"],
                met["n_trades"],
                met["gate_block_days"],
                met.get("idle_days", sim.get("idle_days", 0)),
            )
        )

    grid = pd.DataFrame(rows)
    grid.to_csv(OUT / "gate_grid.csv", index=False)

    base_row = grid[grid["gate"] == "none"].iloc[0]
    lifts = []
    for _, r in grid.iterrows():
        lifts.append(
            {
                "gate": r["gate"],
                "delta_cagr_pp": 100 * (r["cagr"] - base_row["cagr"]),
                "delta_mdd_pp": 100 * (r["mdd"] - base_row["mdd"]),
                "delta_sharpe": r["sharpe"] - base_row["sharpe"],
                "delta_n": int(r["n_trades"] - base_row["n_trades"]),
                "final": r["final"],
                "cagr": r["cagr"],
                "mdd": r["mdd"],
                "sharpe": r["sharpe"],
                "n_trades": r["n_trades"],
                "gate_block_days": r["gate_block_days"],
                "idle_days": r.get("idle_days", np.nan),
                "profit_factor": r["profit_factor"],
            }
        )
    lift_df = pd.DataFrame(lifts)
    lift_df.to_csv(OUT / "gate_lift.csv", index=False)

    cand = grid[grid["n_trades"] >= 20]
    if cand.empty:
        cand = grid
    best = cand.sort_values(["sharpe", "cagr", "mdd"], ascending=[False, False, False]).iloc[0]

    # Charts
    fig, ax = plt.subplots(figsize=(10, 4))
    for lab, color, lw in (
        ("mature_top1__none", "#57606a", 1.1),
        ("mature_top1__%s" % PRIOR_BEST_GATE, "#bf8700", 1.2),
        (str(best["label"]), "#1a7f37", 1.4),
    ):
        sim = sims.get(lab)
        if not sim:
            continue
        eq = pd.DataFrame(sim["equity"])
        if eq.empty:
            continue
        ax.plot(pd.to_datetime(eq["date"]), eq["equity"], label=lab, color=color, lw=lw)
    ax.axhline(CAPITAL, color="#8b949e", ls="--", lw=0.8)
    ax.set_title("Mature Top-1 sticks — baseline vs gates")
    ax.legend(fontsize=8)
    ax.grid(True, alpha=0.25)
    fig.tight_layout()
    fig.savefig(OUT / "charts" / "equity_overlay.png", dpi=140)
    plt.close()

    fig, axes = plt.subplots(1, 2, figsize=(11, 4))
    axes[0].barh(grid["gate"], 100 * grid["cagr"], color="#0969da")
    axes[0].axvline(0, color="#57606a", lw=0.8)
    axes[0].set_xlabel("CAGR %")
    axes[0].set_title("Mature Top-1 CAGR by gate")
    axes[1].barh(grid["gate"], 100 * grid["mdd"], color="#cf222e")
    axes[1].set_xlabel("MDD %")
    axes[1].set_title("Mature Top-1 MDD by gate")
    fig.tight_layout()
    fig.savefig(OUT / "charts" / "gates_mature_top1.png", dpi=140)
    plt.close()

    prior_best_still = str(best["gate"]) == PRIOR_BEST_GATE

    # Report
    lines = [
        "# Mature trend — sector/basket Top-1 sticks only",
        "",
        "Research only. Matched TP=10% / SL=10%. Age band 60–180, prefer mature.",
        "",
        "Constraint: every switch from the pick list must be into a **Top-1 stick**",
        "of a sector/basket (highest catalog mcap; same rule as sector_trend_signals",
        "`scope=top1`). Flat-mcap baskets keep the first-listed ticker.",
        "",
        "## Top-1 coverage",
        "",
        "- Catalog sectors with a Top-1: %d" % len(top1_map),
        "- Top-1 tickers loaded: %d" % len(loaded_top1),
        "- Top-1 missing: %s" % (", ".join(missing_top1) if missing_top1 else "(none)"),
        "",
        "## Prior unrestricted mature (for comparison)",
        "",
        "| Gate | Final | CAGR | MDD | Sharpe | N | Block days |",
        "|---|---:|---:|---:|---:|---:|---:|",
        "| none | $%.0f | %.1f%% | %.1f%% | %.2f | %d | %d |"
        % (
            PRIOR_NONE["final"],
            100 * PRIOR_NONE["cagr"],
            100 * PRIOR_NONE["mdd"],
            PRIOR_NONE["sharpe"],
            PRIOR_NONE["n_trades"],
            PRIOR_NONE["gate_block_days"],
        ),
        "| %s (prior best) | $%.0f | %.1f%% | %.1f%% | %.2f | %d | %d |"
        % (
            PRIOR_BEST["gate"],
            PRIOR_BEST["final"],
            100 * PRIOR_BEST["cagr"],
            100 * PRIOR_BEST["mdd"],
            PRIOR_BEST["sharpe"],
            PRIOR_BEST["n_trades"],
            PRIOR_BEST["gate_block_days"],
        ),
        "",
        "## Mature Top-1 gate grid",
        "",
        "| Gate | Final | CAGR | MDD | Sharpe | N | Gate-block days | Idle | PF | ΔCAGR pp | ΔMDD pp |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in lift_df.iterrows():
        idle = r["idle_days"] if pd.notna(r["idle_days"]) else float("nan")
        lines.append(
            "| %s | $%.0f | %.1f%% | %.1f%% | %.2f | %d | %d | %.0f | %.2f | %+.1f | %+.1f |"
            % (
                r["gate"],
                r["final"],
                100 * r["cagr"],
                100 * r["mdd"],
                r["sharpe"],
                r["n_trades"],
                r["gate_block_days"],
                idle if np.isfinite(idle) else -1,
                r["profit_factor"] if np.isfinite(r["profit_factor"]) else 0,
                r["delta_cagr_pp"],
                r["delta_mdd_pp"],
            )
        )
    lines += [
        "",
        "## Best skip-day gate under Top-1 constraint",
        "",
        "- **Best now**: `%s` — final $%.0f CAGR %.1f%% MDD %.1f%% Sharpe %.2f (n=%d, block_days=%d)"
        % (
            best["gate"],
            best["final"],
            100 * best["cagr"],
            100 * best["mdd"],
            best["sharpe"],
            best["n_trades"],
            best["gate_block_days"],
        ),
        "  - %s" % GATE_BLURBS.get(str(best["gate"]), ""),
        "- Prior unrestricted best was `%s` — **%s under Top-1-only**."
        % (PRIOR_BEST_GATE, "still best" if prior_best_still else "NO LONGER best"),
        "",
    ]
    # Highlight spy_sma150_slope row if present
    slope = grid[grid["gate"] == PRIOR_BEST_GATE]
    if len(slope):
        s = slope.iloc[0]
        lines += [
            "### `%s` under Top-1-only" % PRIOR_BEST_GATE,
            "",
            "- Top-1+slope: $%.0f CAGR %.1f%% MDD %.1f%% Sharpe %.2f n=%d block=%d"
            % (s["final"], 100 * s["cagr"], 100 * s["mdd"], s["sharpe"], s["n_trades"], s["gate_block_days"]),
            "- vs unrestricted+slope: $%.0f / %.1f%% / %.1f%% / %.2f / n=%d"
            % (
                PRIOR_BEST["final"],
                100 * PRIOR_BEST["cagr"],
                100 * PRIOR_BEST["mdd"],
                PRIOR_BEST["sharpe"],
                PRIOR_BEST["n_trades"],
            ),
            "- vs Top-1 ungated: $%.0f / %.1f%% / %.1f%% (ΔCAGR %+.1f pp, ΔMDD %+.1f pp)"
            % (
                base_row["final"],
                100 * base_row["cagr"],
                100 * base_row["mdd"],
                100 * (s["cagr"] - base_row["cagr"]),
                100 * (s["mdd"] - base_row["mdd"]),
            ),
            "",
        ]
    if spy:
        lines += ["SPY $5k B&H: $%.0f CAGR %.1f%%" % (spy["final"], 100 * spy["cagr"]), ""]
    lines += [
        "## Assumptions",
        "",
        "- Top-1 stick = max catalog mcap within each sector_baskets_catalog sleeve.",
        "- Point-in-time: pick list empty until a Top-1 name itself is TRENDING in-band.",
        "- Different-sector rotate after exit still applies.",
        "- Hindsight universe (today's baskets) unchanged.",
        "",
        "## Artifacts",
        "",
        "- sector_top1.csv, gate_grid.csv, gate_lift.csv, trades_*.csv, equity_*.csv",
        "- charts/equity_overlay.png, charts/gates_mature_top1.png",
        "",
    ]
    (OUT / "report.md").write_text("\n".join(lines), encoding="utf-8")
    (OUT / "README.md").write_text(
        "Driver: `python -m live.mature_trend_sector_top1 --email`\n\nSee report.md.\n",
        encoding="utf-8",
    )

    findings = {
        "constraint": "sector_top1_only",
        "n_top1": len(top1_map),
        "n_top1_loaded": len(loaded_top1),
        "missing_top1": missing_top1,
        "spy_cov": spy_cov,
        "best_gate": str(best["gate"]),
        "prior_best_gate": PRIOR_BEST_GATE,
        "prior_best_still_wins": prior_best_still,
        "best": {
            k: (float(best[k]) if isinstance(best[k], (int, float, np.floating)) else best[k])
            for k in ("gate", "final", "cagr", "mdd", "sharpe", "n_trades", "gate_block_days", "label")
        },
        "ungated": {
            "final": float(base_row["final"]),
            "cagr": float(base_row["cagr"]),
            "mdd": float(base_row["mdd"]),
            "sharpe": float(base_row["sharpe"]),
            "n_trades": int(base_row["n_trades"]),
        },
        "spy": spy,
        "n_loaded": len(frames),
    }
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "findings": findings}, indent=2, default=str), encoding="utf-8")

    email = [
        "Mature trend — Top-1 sector/basket sticks only",
        "Hub: live/state/mature_trend_sector_top1/",
        "",
        "Pick list restricted to each sector's Top-1 stick (mcap #1).",
        "Top-1 loaded %d / %d (missing %s)."
        % (len(loaded_top1), len(top1_map), ", ".join(missing_top1) if missing_top1 else "none"),
        "",
        "Ungated Top-1 mature: $%.0f CAGR %.1f%% MDD %.1f%% n=%d"
        % (base_row["final"], 100 * base_row["cagr"], 100 * base_row["mdd"], base_row["n_trades"]),
        "Best skip gate now: %s → $%.0f CAGR %.1f%% MDD %.1f%% Sharpe %.2f n=%d block=%d"
        % (
            best["gate"],
            best["final"],
            100 * best["cagr"],
            100 * best["mdd"],
            best["sharpe"],
            best["n_trades"],
            best["gate_block_days"],
        ),
        "  → %s" % GATE_BLURBS.get(str(best["gate"]), ""),
        "Prior unrestricted best (%s) is %s under Top-1-only."
        % (PRIOR_BEST_GATE, "STILL best" if prior_best_still else "NOT best anymore"),
    ]
    if len(slope):
        s = slope.iloc[0]
        email += [
            "",
            "spy_sma150_slope under Top-1: $%.0f / %.1f%% CAGR / %.1f%% MDD (unrestricted was $%.0f / %.1f%% / %.1f%%)"
            % (
                s["final"],
                100 * s["cagr"],
                100 * s["mdd"],
                PRIOR_BEST["final"],
                100 * PRIOR_BEST["cagr"],
                100 * PRIOR_BEST["mdd"],
            ),
        ]
    email += ["", "Full grid: report.md", "Research only — not promotion."]
    text = "\n".join(email)
    (OUT / "EMAIL.txt").write_text(text, encoding="utf-8")
    return {"findings": findings, "text": text, "out": OUT}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args()
    email = bool(args.email) and not args.no_email
    if not args.email and not args.no_email:
        email = True
    run_id = begin_run(
        run_class="pandas",
        variant_slug="mature_trend_sector_top1",
        instrument="EQUITIES_MULTISECTOR",
        hub_path=str(OUT.relative_to(REPO)),
        notes="mature age60-180 Top-1 sticks only; re-test skip-entry gates",
        command="python -m live.mature_trend_sector_top1 --email --to %s%s"
        % (args.to, " --quick" if args.quick else ""),
    )
    try:
        payload = run(quick=args.quick, refresh=args.refresh)
        complete_run(run_id, meta=payload["findings"])
        if email:
            atts = []
            for name in ("equity_overlay.png", "gates_mature_top1.png"):
                p = OUT / "charts" / name
                if p.exists():
                    atts.append(p)
            rid = send_email(
                subject="potions: mature trend Top-1 sticks + skip-day gates",
                body=payload["text"],
                to=args.to,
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
            send_email(subject="potions: mature trend Top-1 FAILED", body=err[-4000:], to=args.to)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
