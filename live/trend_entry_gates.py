"""Skip-entry regime gates for young/mature trend rotation.

Stock TRENDING already requires close > SMA150. These gates add an
*overall-bullish* sit-out indicator so we skip entries when the broader
tape (SPY) or sector structure is not bullish — or when the name itself
lacks a clean 3MA stack.

  python -m live.trend_entry_gates --email
  python -m live.trend_entry_gates --email --quick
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
from .young_trend_rotation import (
    CAPITAL,
    ENTRY_GATES,
    Params,
    _build_regime,
    _load_panel,
    _metrics,
    _sector_trending_map,
    _spy_bh,
    _universe,
    simulate,
)

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "trend_entry_gates"

MATCHED_TP = 0.10
MATCHED_SL = 0.10

BOOKS = {
    "young": Params(
        min_age=5,
        max_age=40,
        max_ext=0.25,
        tp=MATCHED_TP,
        sl=MATCHED_SL,
        age_prefer="young",
        entry_gate="none",
        label="young",
    ),
    "mature": Params(
        min_age=60,
        max_age=180,
        max_ext=0.40,
        tp=MATCHED_TP,
        sl=MATCHED_SL,
        age_prefer="mature",
        entry_gate="none",
        label="mature",
    ),
}

GATE_BLURBS = {
    "none": "baseline — no extra sit-out",
    "spy_sma150": "skip when SPY close ≤ SMA150",
    "spy_3ma": "skip when SPY EMA8≰EMA21≰EMA55",
    "spy_sma150_slope": "skip unless SPY > SMA150 and SMA150 rising (5d)",
    "sector_sma150": "skip when sector EW ≤ SMA150",
    "sector_3ma": "skip when sector EW 3MA stack not bull",
    "stock_3ma": "skip unless name has EMA8>21>55 (stricter than TRENDING)",
    "spy_sma150_stock_3ma": "SPY > SMA150 AND stock 3MA stack",
    "spy_3ma_sector_sma150": "SPY 3MA stack AND sector EW > SMA150",
}


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _gate_doc() -> str:
    lines = [
        "SKIP-ENTRY INDICATOR (overall bullish gate)",
        "==========================================",
        "",
        "Stock TRENDING already requires: close > SMA150 + SuperTrend long + ≥3 bull pillars.",
        "That does NOT guarantee the *market* or *sector* is overall bullish — false starts",
        "still fire in bear tapes. The entry_gate is evaluated at signal close t:",
        "",
        "  IF gate says NOT overall bullish → remove ticker from eligible list (sit out).",
        "",
        "Gates:",
    ]
    for g in ENTRY_GATES:
        lines.append("  %-24s  %s" % (g, GATE_BLURBS.get(g, "")))
    lines += [
        "",
        "Pseudocode:",
        "  elig ← TRENDING ∧ age_band ∧ ext ∧ sector_TRENDING ∧ ¬cooldown",
        "  elig ← filter(elig, gate_allows(entry_gate, SPY/sector/stock regime @ close t))",
        "  pick ← rank(elig); fill open t+1",
        "",
    ]
    return "\n".join(lines)


def run(quick: bool = False, refresh: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    (OUT / "charts").mkdir(exist_ok=True)
    (OUT / "GATE.txt").write_text(_gate_doc(), encoding="utf-8")

    ticker_sector = _universe()
    frames, failed = _load_panel(list(ticker_sector.keys()), refresh=refresh)
    ticker_sector = {t: s for t, s in ticker_sector.items() if t in frames}
    _progress("loaded %d failed %d" % (len(frames), len(failed)))

    sector_trend = _sector_trending_map(frames, ticker_sector, allow_accumulate=False)
    regime = _build_regime(frames, ticker_sector)
    # Persist regime coverage for inspection
    spy_cov = {
        "spy_sma150_pct": float(regime["spy_sma150"].mean()),
        "spy_3ma_pct": float(regime["spy_3ma"].mean()),
        "spy_sma150_slope_pct": float(regime["spy_sma150_slope"].mean()),
    }
    (OUT / "regime_coverage.json").write_text(json.dumps(spy_cov, indent=2), encoding="utf-8")
    _progress("regime coverage: %s" % spy_cov)

    all_dates = sorted({d for df in frames.values() for d in df["date"].tolist()})
    years = max((all_dates[-1] - all_dates[0]).days / 365.25, 1e-9) if all_dates else 1.0
    spy = _spy_bh(all_dates)

    gates = list(ENTRY_GATES) if not quick else ["none", "spy_sma150", "spy_3ma", "stock_3ma", "spy_sma150_stock_3ma"]
    books = list(BOOKS.keys()) if not quick else ["young", "mature"]

    rows: List[Dict] = []
    sims: Dict[str, Dict] = {}
    for book in books:
        base = BOOKS[book]
        for gate in gates:
            p = replace(base, entry_gate=gate, label="%s__%s" % (book, gate))
            _progress("sim %s" % p.label)
            sim = simulate(frames, ticker_sector, sector_trend, p, regime=regime)
            met = _metrics(sim, years)
            row = {
                **met,
                "book": book,
                "gate": gate,
                "gate_blurb": GATE_BLURBS.get(gate, ""),
                "label": p.label,
                "n_trades": met["n_trades"],
            }
            rows.append(row)
            sims[p.label] = sim
            _progress(
                "  final=$%.0f CAGR=%.1f%% MDD=%.1f%% n=%d gate_block_days=%d"
                % (met["final"], 100 * met["cagr"], 100 * met["mdd"], met["n_trades"], met["gate_block_days"])
            )

    grid = pd.DataFrame(rows)
    grid.to_csv(OUT / "gate_grid.csv", index=False)

    # Lift vs none per book
    lifts = []
    for book in books:
        base_row = grid[(grid["book"] == book) & (grid["gate"] == "none")].iloc[0]
        for _, r in grid[grid["book"] == book].iterrows():
            lifts.append(
                {
                    "book": book,
                    "gate": r["gate"],
                    "delta_cagr_pp": 100 * (r["cagr"] - base_row["cagr"]),
                    "delta_mdd_pp": 100 * (r["mdd"] - base_row["mdd"]),  # less negative = better
                    "delta_sharpe": r["sharpe"] - base_row["sharpe"],
                    "delta_n": int(r["n_trades"] - base_row["n_trades"]),
                    "final": r["final"],
                    "cagr": r["cagr"],
                    "mdd": r["mdd"],
                    "sharpe": r["sharpe"],
                    "n_trades": r["n_trades"],
                    "gate_block_days": r["gate_block_days"],
                    "profit_factor": r["profit_factor"],
                }
            )
    lift_df = pd.DataFrame(lifts)
    lift_df.to_csv(OUT / "gate_lift.csv", index=False)

    # Best gate per book: maximize (sharpe, then cagr) among n>=20 (or best available)
    best = {}
    for book in books:
        sub = grid[grid["book"] == book]
        cand = sub[sub["n_trades"] >= 20]
        if cand.empty:
            cand = sub
        # Prefer improved MDD with non-worse CAGR, else best sharpe
        pick = cand.sort_values(["sharpe", "cagr", "mdd"], ascending=[False, False, False]).iloc[0]
        best[book] = pick.to_dict()

    # Charts: equity overlay none vs best gate per book
    for book in books:
        none_lab = "%s__none" % book
        best_lab = best[book]["label"]
        fig, ax = plt.subplots(figsize=(10, 4))
        for lab, color, lw in ((none_lab, "#57606a", 1.1), (best_lab, "#0969da" if book == "young" else "#1a7f37", 1.4)):
            sim = sims.get(lab)
            if not sim:
                continue
            eq = pd.DataFrame(sim["equity"])
            if eq.empty:
                continue
            ax.plot(pd.to_datetime(eq["date"]), eq["equity"], label=lab, color=color, lw=lw)
        ax.axhline(CAPITAL, color="#8b949e", ls="--", lw=0.8)
        ax.set_title("%s book — baseline vs best entry gate" % book)
        ax.legend(fontsize=8)
        ax.grid(True, alpha=0.25)
        fig.tight_layout()
        fig.savefig(OUT / "charts" / ("equity_%s.png" % book), dpi=140)
        plt.close()

    # Gate comparison bars (CAGR / MDD)
    for book in books:
        sub = grid[grid["book"] == book].copy()
        fig, axes = plt.subplots(1, 2, figsize=(11, 4))
        axes[0].barh(sub["gate"], 100 * sub["cagr"], color="#0969da")
        axes[0].axvline(0, color="#57606a", lw=0.8)
        axes[0].set_xlabel("CAGR %")
        axes[0].set_title("%s CAGR by gate" % book)
        axes[1].barh(sub["gate"], 100 * sub["mdd"], color="#cf222e")
        axes[1].set_xlabel("MDD %")
        axes[1].set_title("%s MDD by gate" % book)
        fig.tight_layout()
        fig.savefig(OUT / "charts" / ("gates_%s.png" % book), dpi=140)
        plt.close()

    # Report
    lines = [
        "# Trend entry gates — sit out when not overall bullish",
        "",
        "Research only. Matched TP=10% / SL=10%.",
        "",
        "Stock TRENDING already requires close > SMA150. These gates add a **skip-entry**",
        "indicator so we sit out when SPY / sector / 3MA structure is not overall bullish.",
        "",
        "## Regime coverage (share of days gate is ON / bullish)",
        "",
        "| Series | %% days bullish |",
        "|---|---:|",
        "| SPY > SMA150 | %.0f%% |" % (100 * spy_cov["spy_sma150_pct"]),
        "| SPY 3MA stack | %.0f%% |" % (100 * spy_cov["spy_3ma_pct"]),
        "| SPY > SMA150 & rising | %.0f%% |" % (100 * spy_cov["spy_sma150_slope_pct"]),
        "",
        "## Results grid",
        "",
        "| Book | Gate | Final | CAGR | MDD | Sharpe | N | Gate-block days | PF | ΔCAGR pp | ΔMDD pp |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in lift_df.iterrows():
        lines.append(
            "| %s | %s | $%.0f | %.1f%% | %.1f%% | %.2f | %d | %d | %.2f | %+.1f | %+.1f |"
            % (
                r["book"],
                r["gate"],
                r["final"],
                100 * r["cagr"],
                100 * r["mdd"],
                r["sharpe"],
                r["n_trades"],
                r["gate_block_days"],
                r["profit_factor"] if np.isfinite(r["profit_factor"]) else 0,
                r["delta_cagr_pp"],
                r["delta_mdd_pp"],
            )
        )
    lines += ["", "## Best gate per book", ""]
    for book, b in best.items():
        lines.append(
            "- **%s**: `%s` — final $%.0f CAGR %.1f%% MDD %.1f%% Sharpe %.2f (n=%d, gate_block_days=%d)"
            % (
                book,
                b["gate"],
                b["final"],
                100 * b["cagr"],
                100 * b["mdd"],
                b["sharpe"],
                b["n_trades"],
                b["gate_block_days"],
            )
        )
        lines.append("  - %s" % GATE_BLURBS.get(b["gate"], ""))
    if spy:
        lines += ["", "SPY $5k B&H: $%.0f CAGR %.1f%%" % (spy["final"], 100 * spy["cagr"])]
    lines += [
        "",
        "## How to read gate_block_days",
        "",
        "Days flat where an ungated eligible list existed but the gate emptied it —",
        "pure sit-outs from the overall-bullish indicator.",
        "",
        "## Gate definitions",
        "",
        "```",
        _gate_doc().rstrip(),
        "```",
        "",
        "## Artifacts",
        "",
        "- gate_grid.csv, gate_lift.csv, GATE.txt, regime_coverage.json",
        "- charts/equity_young.png, equity_mature.png, gates_*.png",
        "",
    ]
    (OUT / "report.md").write_text("\n".join(lines), encoding="utf-8")
    (OUT / "README.md").write_text(
        "Driver: `python -m live.trend_entry_gates --email`\n\nSee report.md / GATE.txt.\n",
        encoding="utf-8",
    )

    findings = {
        "spy_cov": spy_cov,
        "best": {k: {kk: vv for kk, vv in v.items() if kk in ("gate", "final", "cagr", "mdd", "sharpe", "n_trades", "gate_block_days", "label")} for k, v in best.items()},
        "spy": spy,
        "n_loaded": len(frames),
    }
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "findings": findings}, indent=2, default=str), encoding="utf-8")

    email = [
        "Trend entry gates (sit-out when not overall bullish)",
        "Hub: live/state/trend_entry_gates/",
        "",
        "Stock TRENDING already needs >SMA150; these gates skip entries when SPY/sector/3MA is weak.",
        "SPY >SMA150 %.0f%% of days · SPY 3MA %.0f%% · SMA150 rising %.0f%%"
        % (100 * spy_cov["spy_sma150_pct"], 100 * spy_cov["spy_3ma_pct"], 100 * spy_cov["spy_sma150_slope_pct"]),
        "",
    ]
    for book, b in best.items():
        base = grid[(grid["book"] == book) & (grid["gate"] == "none")].iloc[0]
        email.append(
            "%s best gate=%s: $%.0f CAGR %.1f%% MDD %.1f%% (vs none $%.0f / %.1f%% / %.1f%%) n=%d block_days=%d"
            % (
                book,
                b["gate"],
                b["final"],
                100 * b["cagr"],
                100 * b["mdd"],
                base["final"],
                100 * base["cagr"],
                100 * base["mdd"],
                b["n_trades"],
                b["gate_block_days"],
            )
        )
        email.append("  → %s" % GATE_BLURBS.get(b["gate"], ""))
    email += ["", "Full grid: report.md | GATE.txt", "Research only — not promotion."]
    text = "\n".join(email)
    (OUT / "EMAIL.txt").write_text(text, encoding="utf-8")
    return {"findings": findings, "text": text, "out": OUT, "gate_doc": _gate_doc()}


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
        variant_slug="trend_entry_gates",
        instrument="EQUITIES_MULTISECTOR",
        hub_path=str(OUT.relative_to(REPO)),
        notes="skip-entry SMA150/3MA overall-bullish gates",
    )
    try:
        payload = run(quick=args.quick, refresh=args.refresh)
        complete_run(run_id, meta=payload["findings"])
        if email:
            atts = []
            for name in (
                "equity_young.png",
                "equity_mature.png",
                "gates_young.png",
                "gates_mature.png",
            ):
                p = OUT / "charts" / name
                if p.exists():
                    atts.append(p)
            body = payload["text"] + "\n\n" + ("=" * 60) + "\n\n" + payload["gate_doc"]
            rid = send_email(
                subject="potions: trend entry gates (sit-out indicator)",
                body=body,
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
            send_email(subject="potions: trend entry gates FAILED", body=err[-4000:], to=args.to)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
