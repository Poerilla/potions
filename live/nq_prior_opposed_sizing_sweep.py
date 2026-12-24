"""NQ prior-opposed lean sizing sweep on the 2026-11-14 refresh tape.

Mirrors ``mnq_prior_opposed_sizing_sweep`` on the NQ resting-limit promote tape.

  python -m live.nq_prior_opposed_sizing_sweep --email
"""

from __future__ import annotations

import argparse
import csv
import shutil
import traceback
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from .mnq_prior_opposed_sizing_sweep import BOOK_INTENT, _money
from .nq_v2b_prior_opposed_replay import BOOK_SPECS, LEAN_SIZING_BOOKS, run as replay_prior_opposed
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .v2b_st_pmc_alignment_study import REPO


HUB = REPO / "live/state/nq_prior_opposed_sizing_sweep_through_20261114"
PROMOTE_HUB = REPO / "live/state/nq_v2b_prior_opposed_stpmc_resting_limit_through_20261114"
PROMOTE_BOOK = "S_1_1_3"
NQ_1M = REPO / "nq/raw/nq_front_1m_20100606_20261114.csv"
NQ_DAILY = REPO / "nq/nq_daily_through_20261114.csv"
ST_HUB = REPO / "live/state/nq_hourly_st_pmc_sl25_tp75_3r_through_20261114"
ST_FILLS = ST_HUB / "combined_state/fills.csv"
ST_ORDERS = ST_HUB / "combined_state/orders.csv"
START = date(2021, 3, 4)


def _seed_promote_row() -> Dict[str, object]:
    with (PROMOTE_HUB / "summary.csv").open(newline="") as f:
        row = next(csv.DictReader(f))
    entry, tp1, tp2, _, _ = BOOK_SPECS[PROMOTE_BOOK]
    return {
        "book": PROMOTE_BOOK,
        "intent": BOOK_INTENT.get(PROMOTE_BOOK, ""),
        "entry_qty": entry,
        "tp1_qty": tp1,
        "tp2_qty": tp2,
        "runner_qty": entry - tp1 - tp2,
        "trades": int(float(row["trades"])),
        "units": int(float(row["units"])),
        "net_usd": float(row["net_usd"]),
        "closed_dd_usd": float(row["closed_dd_usd"]),
        "stress_dd_usd": float(row["intrabar_stress_dd_usd"]),
        "net_over_stress": float(row["net_over_stress"]),
        "win_rate_pct": float(row["win_rate_pct"]),
        "profit_factor": float(row["profit_factor"]),
        "causality_violations": int(float(row.get("causality_violations", 0))),
        "source": "promote",
        "hub": str(PROMOTE_HUB),
    }


def run_sweep(books: Sequence[str], *, force: bool = False, email: bool = False) -> Path:
    HUB.mkdir(parents=True, exist_ok=True)
    (HUB / "books").mkdir(parents=True, exist_ok=True)
    rid = begin_run(
        run_class="sweep",
        variant_slug="nq_prior_opposed_sizing_sweep_through_20261114",
        instrument="NQ",
        hub_path=HUB,
        notes="lean sizing grid on NQ prior-opposed 2026-11-14 refresh",
        meta={"books": list(books), "promote_book": PROMOTE_BOOK},
    )
    rows: List[Dict[str, object]] = []
    try:
        for book in books:
            if book == PROMOTE_BOOK:
                row = _seed_promote_row()
                book_hub = HUB / "books" / book
                book_hub.mkdir(parents=True, exist_ok=True)
                shutil.copy2(PROMOTE_HUB / "summary.csv", book_hub / "summary.csv")
                if (PROMOTE_HUB / "INDEX.md").exists():
                    shutil.copy2(PROMOTE_HUB / "INDEX.md", book_hub / "INDEX.md")
                rows.append(row)
                print("[%s] seeded promote N/S %.2f" % (book, float(row["net_over_stress"])), flush=True)
                continue
            book_hub = HUB / "books" / book
            metrics = book_hub / "summary.csv"
            if metrics.exists() and not force:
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
                        "source": "cached",
                        "hub": str(book_hub),
                    }
                )
                print("[%s] cached N/S %.2f" % (book, float(cached["net_over_stress"])), flush=True)
                continue
            print("[%s] replaying…" % book, flush=True)
            result = replay_prior_opposed(
                output_root=book_hub,
                force=True,
                market="nq",
                st_fills_path=ST_FILLS,
                st_orders_path=ST_ORDERS,
                start=START,
                dbn_path=NQ_1M,
                daily_path=NQ_DAILY,
                gate_mode="resting_limit",
                book=book,
            )
            entry, tp1, tp2, _, _ = BOOK_SPECS[book]
            rows.append(
                {
                    "book": book,
                    "intent": BOOK_INTENT.get(book, ""),
                    "entry_qty": entry,
                    "tp1_qty": tp1,
                    "tp2_qty": tp2,
                    "runner_qty": entry - tp1 - tp2,
                    "trades": int(result.trades),
                    "units": int(result.units),
                    "net_usd": float(result.net_usd),
                    "closed_dd_usd": float(result.closed_dd_usd),
                    "stress_dd_usd": float(result.stress_dd_usd),
                    "net_over_stress": float(result.net_stress),
                    "win_rate_pct": float(result.win_rate_pct),
                    "profit_factor": float(result.profit_factor),
                    "causality_violations": int(result.causality_violations),
                    "source": "replay",
                    "hub": str(book_hub),
                }
            )

        ranked = sorted(rows, key=lambda r: float(r["net_over_stress"]), reverse=True)
        fields = list(ranked[0].keys())
        with (HUB / "summary.csv").open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(ranked)
        promote = next(r for r in ranked if r["book"] == PROMOTE_BOOK)
        best = ranked[0]
        lines = [
            "# NQ prior-opposed sizing sweep (through 2026-11-14)",
            "",
            "Promote / banked tape remains **`S_1_1_3`**. Ranked by Net / Stress.",
            "",
            "| Rank | Book | Intent | Trades | Net | Stress | N/S | WR % | PF |",
            "|---:|---|---|---:|---:|---:|---:|---:|---:|",
        ]
        for i, r in enumerate(ranked, start=1):
            lines.append(
                "| %d | `%s` | %s | %d | %s | %s | %.2f | %.2f | %.3f |"
                % (
                    i,
                    r["book"],
                    r["intent"],
                    int(r["trades"]),
                    _money(float(r["net_usd"])),
                    _money(float(r["stress_dd_usd"])),
                    float(r["net_over_stress"]),
                    float(r["win_rate_pct"]),
                    float(r["profit_factor"]),
                )
            )
        lines.extend(
            [
                "",
                "- Promote `%s`: N/S **%.2f**" % (PROMOTE_BOOK, float(promote["net_over_stress"])),
                "- Best N/S: **`%s`** (%.2f)" % (best["book"], float(best["net_over_stress"])),
                "",
            ]
        )
        (HUB / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (HUB / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        email_body = "\n".join(
            [
                "NQ prior-opposed sizing sweep complete.",
                "Hub: %s" % HUB,
                "Promote S_1_1_3 N/S %.2f" % float(promote["net_over_stress"]),
                "Best N/S: %s %.2f" % (best["book"], float(best["net_over_stress"])),
            ]
        )
        (HUB / "EMAIL.txt").write_text(email_body + "\n", encoding="utf-8")
        complete_run(
            rid,
            hub_path=HUB,
            net_usd=float(promote["net_usd"]),
            stress_dd_usd=float(promote["stress_dd_usd"]),
            ns=float(promote["net_over_stress"]),
            trades=int(promote["trades"]),
            notes="best_ns_book=%s (%.2f)" % (best["book"], float(best["net_over_stress"])),
            meta={"best_ns_book": best["book"], "best_ns": float(best["net_over_stress"])},
        )
        if email:
            send_email(subject="potions: NQ prior-opposed sizing sweep complete", body=email_body + "\n")
        return HUB
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        err = traceback.format_exc()
        (HUB / "FAILED.txt").write_text(err, encoding="utf-8")
        if email:
            send_email(subject="potions: NQ prior-opposed sizing sweep FAILED", body=err[-4000:])
        raise


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--books", default=",".join(LEAN_SIZING_BOOKS))
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--email", action="store_true")
    args = ap.parse_args(argv)
    books = [b.strip() for b in str(args.books).split(",") if b.strip()]
    if PROMOTE_BOOK not in books:
        books = [PROMOTE_BOOK] + books
    run_sweep(books, force=bool(args.force), email=bool(args.email))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
