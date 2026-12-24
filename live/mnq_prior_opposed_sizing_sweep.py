"""MNQ prior-opposed lean sizing sweep on the 2026-11-14 refresh tape.

Banks the charted resting-limit ``S_1_1_3`` refresh
($127,152.50 / -$13,550.50 / N/S 9.38, 493 campaigns) as the promote tape,
then replays the asia-style lean attribution grid on the same ST gate + 1m
window so we can see where the edge sits across TP1 / TP2 / runner.

  python -m live.mnq_prior_opposed_sizing_sweep --email
  python -m live.mnq_prior_opposed_sizing_sweep --email --books S_1_1_3,S_5_0_0
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import traceback
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from .nq_v2b_prior_opposed_replay import (
    BOOK_SPECS,
    LEAN_SIZING_BOOKS,
    Result,
    run as replay_prior_opposed,
)
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .v2b_st_pmc_alignment_study import REPO


HUB = REPO / "live/state/mnq_prior_opposed_sizing_sweep_through_20261114"
PROMOTE_HUB = REPO / "live/state/mnq_v2b_prior_opposed_stpmc_resting_limit_through_20261114"
PROMOTE_BOOK = "S_1_1_3"
MNQ_1M = REPO / "mnq/raw/mnq_1m_20210304_20261114.csv"
MNQ_DAILY = REPO / "mnq/mnq_daily_through_20261114.csv"
ST_HUB = REPO / "live/state/mnq_hourly_st_pmc_sl25_tp75_3r_through_20261114"
ST_FILLS = ST_HUB / "combined_state/fills.csv"
ST_ORDERS = ST_HUB / "combined_state/orders.csv"
START = date(2021, 3, 4)

BOOK_INTENT = {
    "S_5_0_0": "Pure TP1",
    "S_0_5_0": "Pure TP2",
    "S_0_0_5": "Pure runner",
    "S_3_1_1": "TP1-heavy mix",
    "S_1_3_1": "TP2-heavy mix",
    "S_1_1_3": "Runner-heavy (promote / banked)",
    "S_0_2_3": "Skip TP1",
    "S_2_0_3": "Skip TP2",
    "S_2_3_0": "No runner",
    "S_3_1_3": "TP1+runner stretch",
    "S_1_1_1": "Equal small baseline",
    "S_1_0_0": "TP1-only plumbing",
    "S_0_1_1": "Skip TP1 small",
}


def _money(x: float) -> str:
    return "$%s" % ("{:,.2f}".format(float(x)))


def _seed_promote_row() -> Dict[str, object]:
    """Reuse the banked promote tape metrics without replaying S_1_1_3."""
    summary = PROMOTE_HUB / "summary.csv"
    if not summary.exists():
        raise FileNotFoundError("promote tape missing: %s" % summary)
    with summary.open(newline="") as f:
        row = next(csv.DictReader(f))
    entry, tp1, tp2, _, _ = BOOK_SPECS[PROMOTE_BOOK]
    runner = entry - tp1 - tp2
    return {
        "book": PROMOTE_BOOK,
        "intent": BOOK_INTENT.get(PROMOTE_BOOK, ""),
        "entry_qty": entry,
        "tp1_qty": tp1,
        "tp2_qty": tp2,
        "runner_qty": runner,
        "trades": int(float(row["trades"])),
        "units": int(float(row["units"])),
        "net_usd": float(row["net_usd"]),
        "closed_dd_usd": float(row["closed_dd_usd"]),
        "stress_dd_usd": float(row["intrabar_stress_dd_usd"]),
        "net_over_stress": float(row["net_over_stress"]),
        "win_rate_pct": float(row["win_rate_pct"]),
        "profit_factor": float(row["profit_factor"]),
        "causality_violations": int(float(row.get("causality_violations", 0))),
        "prior_opposite_entries": int(float(row.get("prior_opposite_entries", row["trades"]))),
        "regime_days": int(float(row.get("regime_days", 0))),
        "state_root": str(
            PROMOTE_HUB / "states" / "mnq_v2b_prior_opposed_stpmc_only_S_1_1_3"
        ),
        "source": "banked_promote_tape",
        "hub": str(PROMOTE_HUB),
    }


def _row_from_result(book: str, result: Result, *, source: str, hub: Path) -> Dict[str, object]:
    entry, tp1, tp2, _, _ = BOOK_SPECS[book]
    runner = entry - tp1 - tp2
    return {
        "book": book,
        "intent": BOOK_INTENT.get(book, ""),
        "entry_qty": entry,
        "tp1_qty": tp1,
        "tp2_qty": tp2,
        "runner_qty": runner,
        "trades": int(result.trades),
        "units": int(result.units),
        "net_usd": float(result.net_usd),
        "closed_dd_usd": float(result.closed_dd_usd),
        "stress_dd_usd": float(result.stress_dd_usd),
        "net_over_stress": float(result.net_stress),
        "win_rate_pct": float(result.win_rate_pct),
        "profit_factor": float(result.profit_factor),
        "causality_violations": int(result.causality_violations),
        "prior_opposite_entries": int(result.prior_opposite_entries),
        "regime_days": int(result.regime_days),
        "state_root": str(result.state_root),
        "source": source,
        "hub": str(hub),
    }


def _write_reports(hub: Path, rows: Sequence[Dict[str, object]]) -> Path:
    ranked = sorted(rows, key=lambda r: float(r["net_over_stress"]), reverse=True)
    fields = list(ranked[0].keys())
    with (hub / "summary.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(ranked)

    promote = next(r for r in ranked if r["book"] == PROMOTE_BOOK)
    lines = [
        "# MNQ prior-opposed sizing sweep (through 2026-11-14)",
        "",
        "Lean asia-style attribution grid on the resting-limit prior-opposed refresh.",
        "Promote / banked tape remains **`S_1_1_3`** from",
        "`live/state/mnq_v2b_prior_opposed_stpmc_resting_limit_through_20261114/`",
        "(charted fills): **%s / %s / N/S %.2f** (%d campaigns)."
        % (
            _money(promote["net_usd"]),
            _money(promote["stress_dd_usd"]),
            float(promote["net_over_stress"]),
            int(promote["trades"]),
        ),
        "",
        "Ranked by Net / Stress. Realism: 1-tick slip, $1.50/unit, stop gap-through.",
        "",
        "| Rank | Book | Intent | Entry | TP1 | TP2 | Runner | Trades | Units | Net | Stress | N/S | WR % | PF | Causal |",
        "|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for i, r in enumerate(ranked, start=1):
        lines.append(
            "| %d | `%s` | %s | %d | %d | %d | %d | %d | %d | %s | %s | %.2f | %.2f | %.3f | %d |"
            % (
                i,
                r["book"],
                r["intent"],
                int(r["entry_qty"]),
                int(r["tp1_qty"]),
                int(r["tp2_qty"]),
                int(r["runner_qty"]),
                int(r["trades"]),
                int(r["units"]),
                _money(r["net_usd"]),
                _money(r["stress_dd_usd"]),
                float(r["net_over_stress"]),
                float(r["win_rate_pct"]),
                float(r["profit_factor"]),
                int(r["causality_violations"]),
            )
        )
    best = ranked[0]
    lines.extend(
        [
            "",
            "## Promote tape",
            "",
            "- Book: **`S_1_1_3`** (seeded from banked refresh; not re-optimized here).",
            "- Stance: **PROMOTE tape banked** for further HP / paper work.",
            "- Best N/S in this sweep: **`%s`** (%.2f) — compare to promote, do not silently replace."
            % (best["book"], float(best["net_over_stress"])),
            "",
            "## Inputs",
            "",
            "- 1m: `%s`" % MNQ_1M,
            "- Daily: `%s`" % MNQ_DAILY,
            "- ST gate: `%s`" % ST_HUB,
            "- Start: %s" % START.isoformat(),
            "",
            "Per-book hubs under `books/<book>/`.",
        ]
    )
    (hub / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (hub / "PROMOTE_TAPE.md").write_text(
        "\n".join(
            [
                "# Promote tape — MNQ prior-opposed resting-limit `S_1_1_3`",
                "",
                "Banked from the 2026-11-14 refresh (charted fills).",
                "",
                "| Metric | Value |",
                "|---|---:|",
                "| Campaigns | %d |" % int(promote["trades"]),
                "| Units | %d |" % int(promote["units"]),
                "| Net | %s |" % _money(promote["net_usd"]),
                "| Closed DD | %s |" % _money(promote["closed_dd_usd"]),
                "| Intrabar stress | %s |" % _money(promote["stress_dd_usd"]),
                "| N/S | %.2f |" % float(promote["net_over_stress"]),
                "| WR %% | %.2f |" % float(promote["win_rate_pct"]),
                "| PF | %.3f |" % float(promote["profit_factor"]),
                "| Causal violations | %d |" % int(promote["causality_violations"]),
                "",
                "Source hub: `%s`" % PROMOTE_HUB,
                "",
                "Sizing sweep hub: `%s`" % hub,
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    email = [
        "MNQ prior-opposed sizing sweep (through 2026-11-14) complete.",
        "",
        "Hub: %s" % hub,
        "Promote tape: S_1_1_3 %s / %s / N/S %.2f (%d camps)"
        % (
            _money(promote["net_usd"]),
            _money(promote["stress_dd_usd"]),
            float(promote["net_over_stress"]),
            int(promote["trades"]),
        ),
        "Best N/S in sweep: %s %.2f (%s / %s)"
        % (
            best["book"],
            float(best["net_over_stress"]),
            _money(best["net_usd"]),
            _money(best["stress_dd_usd"]),
        ),
        "",
        "Top 5 by N/S:",
    ]
    for r in ranked[:5]:
        email.append(
            "  %s  N/S %.2f  net %s  stress %s  n=%d"
            % (
                r["book"],
                float(r["net_over_stress"]),
                _money(r["net_usd"]),
                _money(r["stress_dd_usd"]),
                int(r["trades"]),
            )
        )
    email.append("")
    email.append("Stance: promote tape remains S_1_1_3; sweep is attribution / research.")
    (hub / "EMAIL.txt").write_text("\n".join(email) + "\n", encoding="utf-8")
    return hub / "EMAIL.txt"


def run_sweep(
    books: Sequence[str],
    *,
    force: bool = False,
    email: bool = False,
) -> Path:
    hub = HUB
    hub.mkdir(parents=True, exist_ok=True)
    (hub / "books").mkdir(parents=True, exist_ok=True)
    (hub / "PROGRESS.log").write_text(
        "start books=%s\n" % ",".join(books), encoding="utf-8"
    )

    run_id = begin_run(
        run_class="sweep",
        variant_slug="mnq_prior_opposed_sizing_sweep_through_20261114",
        instrument="MNQ",
        hub_path=hub,
        engine="engine_paperbroker_1m",
        notes="lean sizing grid on prior-opposed 2026-11-14 refresh; S_1_1_3 promote tape",
        meta={"books": list(books), "promote_book": PROMOTE_BOOK},
    )
    rows: List[Dict[str, object]] = []
    try:
        for book in books:
            if book not in BOOK_SPECS:
                raise ValueError("unknown book %r" % book)
            if book == PROMOTE_BOOK:
                row = _seed_promote_row()
                # Mirror promote state into sweep hub for convenience (symlink-like copy of summary).
                book_hub = hub / "books" / book
                book_hub.mkdir(parents=True, exist_ok=True)
                shutil.copy2(PROMOTE_HUB / "summary.csv", book_hub / "summary.csv")
                shutil.copy2(PROMOTE_HUB / "INDEX.md", book_hub / "INDEX.md")
                (book_hub / "PROMOTE_SOURCE.txt").write_text(str(PROMOTE_HUB) + "\n")
                rows.append(row)
                with (hub / "PROGRESS.log").open("a", encoding="utf-8") as prog:
                    prog.write("seeded promote %s N/S %.2f\n" % (book, float(row["net_over_stress"])))
                print("[%s] seeded from promote tape N/S %.2f" % (book, float(row["net_over_stress"])), flush=True)
                continue

            book_hub = hub / "books" / book
            metrics = book_hub / "summary.csv"
            if (not force) and metrics.exists():
                with metrics.open(newline="") as f:
                    cached = next(csv.DictReader(f))
                entry, tp1, tp2, _, _ = BOOK_SPECS[book]
                rows.append(
                    {
                        "book": book,
                        "intent": BOOK_INTENT.get(book, ""),
                        "entry_qty": entry,
                        "tp1_qty": tp1,
                        "tp2_qty": tp2,
                        "runner_qty": entry - tp1 - tp2,
                        "trades": int(float(cached["trades"])),
                        "units": int(float(cached["units"])),
                        "net_usd": float(cached["net_usd"]),
                        "closed_dd_usd": float(cached["closed_dd_usd"]),
                        "stress_dd_usd": float(cached["intrabar_stress_dd_usd"]),
                        "net_over_stress": float(cached["net_over_stress"]),
                        "win_rate_pct": float(cached["win_rate_pct"]),
                        "profit_factor": float(cached["profit_factor"]),
                        "causality_violations": int(float(cached.get("causality_violations", 0))),
                        "prior_opposite_entries": int(
                            float(cached.get("prior_opposite_entries", cached["trades"]))
                        ),
                        "regime_days": int(float(cached.get("regime_days", 0))),
                        "state_root": str(
                            book_hub / "states" / ("mnq_v2b_prior_opposed_stpmc_only_%s" % book)
                        ),
                        "source": "cached",
                        "hub": str(book_hub),
                    }
                )
                print("[%s] cached N/S %.2f" % (book, float(cached["net_over_stress"])), flush=True)
                continue

            print("[%s] replaying..." % book, flush=True)
            result = replay_prior_opposed(
                output_root=book_hub,
                force=True,
                market="mnq",
                st_fills_path=ST_FILLS,
                st_orders_path=ST_ORDERS,
                start=START,
                dbn_path=MNQ_1M,
                daily_path=MNQ_DAILY,
                gate_mode="resting_limit",
                book=book,
            )
            rows.append(_row_from_result(book, result, source="replay", hub=book_hub))
            with (hub / "PROGRESS.log").open("a", encoding="utf-8") as prog:
                prog.write(
                    "done %s N/S %.2f net %.2f\n"
                    % (book, float(result.net_stress), float(result.net_usd))
                )

        email_path = _write_reports(hub, rows)
        promote = next(r for r in rows if r["book"] == PROMOTE_BOOK)
        best = max(rows, key=lambda r: float(r["net_over_stress"]))
        complete_run(
            run_id,
            hub_path=hub,
            net_usd=float(promote["net_usd"]),
            stress_dd_usd=float(promote["stress_dd_usd"]),
            close_mtm_dd_usd=float(promote["closed_dd_usd"]),
            ns=float(promote["net_over_stress"]),
            trades=int(promote["trades"]),
            units=int(promote["units"]),
            notes="promote S_1_1_3 banked; best_ns_book=%s (%.2f)"
            % (best["book"], float(best["net_over_stress"])),
            meta={
                "promote_book": PROMOTE_BOOK,
                "best_ns_book": best["book"],
                "best_ns": float(best["net_over_stress"]),
                "n_books": len(rows),
            },
        )
        if email:
            send_email(
                subject="potions: MNQ prior-opposed sizing sweep (2026-11-14) complete",
                body=email_path.read_text(encoding="utf-8"),
            )
        print("Wrote %s" % (hub / "SUMMARY.md"), flush=True)
        return hub
    except Exception as exc:
        fail_run(run_id, notes=str(exc))
        err = traceback.format_exc()
        (hub / "FAILED.txt").write_text(err, encoding="utf-8")
        if email:
            send_email(
                subject="potions: MNQ prior-opposed sizing sweep FAILED",
                body=err[-4000:],
            )
        raise


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--books",
        default=",".join(LEAN_SIZING_BOOKS),
        help="Comma-separated book slugs (default: lean asia grid).",
    )
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--no-email", action="store_true")
    args = parser.parse_args(argv)
    books = [b.strip() for b in str(args.books).split(",") if b.strip()]
    if PROMOTE_BOOK not in books:
        books = [PROMOTE_BOOK] + books
    email = bool(args.email) and not bool(args.no_email)
    run_sweep(books, force=bool(args.force), email=email)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
