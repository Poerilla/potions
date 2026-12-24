"""Corrected prior-opposed (resting_limit + completed-hour ST) for ES/MES/YM/MYM.

Steps per market:
  1. Ensure 1m tape (ES/MES Databento fetch if missing).
  2. Build completed-hour ``sl25_tp75_3r`` ST gate tape (1m fills, +60m stamp).
  3. Replay resting_limit prior-opposed ``S_1_1_3``.
  4. Lean asia-style sizing sweep on that promote tape.

YM/MYM already have banked resting_limit hubs — those are reused unless ``--force``.

  PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src \\
    python -m live.prior_opposed_index_markets_pipeline --email
"""

from __future__ import annotations

import argparse
import csv
import shutil
import traceback
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from .hourly_st_pmc_loss_research import VariantConfig
from .hourly_st_pmc_strategyplugin_variants import (
    MARKET_CONFIGS,
    load_hourly_bars,
    run_variant,
)
from .mnq_prior_opposed_sizing_sweep import BOOK_INTENT, _money
from .notify_email import send_email
from .nq_v2b_prior_opposed_replay import (
    BOOK_SPECS,
    LEAN_SIZING_BOOKS,
    run as replay_prior_opposed,
)
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .v2b_st_pmc_alignment_study import REPO
from .ym_hourly_st_pmc_retest_replay import concat_all_1m, load_1m_by_ny_date_any


MARKETS = ("es", "mes", "ym", "mym")
START = date(2021, 3, 4)
PROMOTE_BOOK = "S_1_1_3"
PIPELINE_HUB = REPO / "live/state/prior_opposed_index_markets_pipeline"

# Prefer completed-hour ST + stamp=completed_hour. MYM's banked resting_limit
# used left-label cross-market ST + resting_limit (+1h) — keep that pairing for
# sizing so promote S_1_1_3 is not silently re-cut.
ST_GATE = {
    "es": {
        "mode": "completed_hour",
        "stamp": "completed_hour",
        "fills": REPO
        / "live/state/hourly_st_pmc_sl25_completed_hour/es/states/es_hourly_st_pmc_sl25_tp75_3r/fills.csv",
    },
    "mes": {
        "mode": "completed_hour",
        "stamp": "completed_hour",
        "fills": REPO
        / "live/state/hourly_st_pmc_sl25_completed_hour/mes/states/mes_hourly_st_pmc_sl25_tp75_3r/fills.csv",
    },
    "ym": {
        "mode": "completed_hour",
        "stamp": "completed_hour",
        "fills": REPO
        / "live/state/hourly_st_pmc_sl25_completed_hour/ym/states/ym_hourly_st_pmc_sl25_tp75_3r/fills.csv",
    },
    "mym": {
        "mode": "banked_left_label",
        "stamp": "left_label",
        "fills": REPO
        / "live/state/hourly_st_pmc_strategyplugin_variants_cross_market/mym/combined_state/fills.csv",
    },
}


def _st_hub(market: str) -> Path:
    return REPO / "live/state/hourly_st_pmc_sl25_completed_hour" / market


def _st_state(market: str) -> Path:
    return _st_hub(market) / "states" / ("%s_hourly_st_pmc_sl25_tp75_3r" % market)


def _st_fills(market: str) -> Path:
    return Path(ST_GATE[market]["fills"])


def _st_orders(market: str) -> Path:
    return _st_fills(market).with_name("orders.csv")


def _st_stamp(market: str) -> str:
    return str(ST_GATE[market]["stamp"])


def _po_hub(market: str) -> Path:
    return REPO / "live/state" / ("%s_v2b_prior_opposed_stpmc_resting_limit" % market)


def _sweep_hub(market: str) -> Path:
    return REPO / "live/state" / ("%s_prior_opposed_sizing_sweep" % market)


def _dbn(market: str) -> Path:
    return Path(MARKET_CONFIGS[market]["dbn"])


def _daily(market: str) -> Path:
    return Path(MARKET_CONFIGS[market]["daily"])


def _instrument(market: str) -> str:
    return str(MARKET_CONFIGS[market]["instrument"])


def ensure_tapes(markets: Sequence[str], *, email: bool = False) -> None:
    import os
    import subprocess
    import sys

    need = [m for m in markets if m in {"es", "mes"} and not _dbn(m).exists()]
    if not need:
        return
    print("Missing full 1m tapes for %s — fetching via Databento…" % ",".join(need), flush=True)
    script = REPO / "scripts" / "fetch_es_mes_1m_databento.py"
    cmd = [
        sys.executable,
        str(script),
        "--markets",
        *need,
    ]
    if email:
        cmd.append("--email")
    env = dict(os.environ)
    env["PYTHONPATH"] = "/home/tester/hsm:/home/tester/hsm/potions/v20-python/src:" + str(REPO)
    subprocess.check_call(cmd, cwd=str(REPO), env=env)
    for m in need:
        if not _dbn(m).exists():
            raise FileNotFoundError(_dbn(m))


def build_completed_hour_st(market: str, *, force: bool = False) -> Path:
    if ST_GATE[market]["mode"] != "completed_hour":
        fills = _st_fills(market)
        if not fills.exists():
            raise FileNotFoundError("banked ST fills missing for %s: %s" % (market, fills))
        print("[%s] using banked ST gate %s (stamp=%s)" % (market, fills, _st_stamp(market)), flush=True)
        return fills

    hub = _st_hub(market)
    fills = _st_state(market) / "fills.csv"
    orders = _st_state(market) / "orders.csv"
    if fills.exists() and orders.exists() and not force:
        print("[%s] keep completed-hour ST gate %s" % (market, fills), flush=True)
        return fills

    dbn = _dbn(market)
    daily = _daily(market)
    inst = _instrument(market)
    hub.mkdir(parents=True, exist_ok=True)
    print("[%s] building completed-hour sl25_tp75_3r from %s …" % (market, dbn), flush=True)
    bars = load_hourly_bars(dbn, inst)
    gby = load_1m_by_ny_date_any(dbn.resolve(), market)
    one_m = concat_all_1m(gby)
    cfg = VariantConfig(
        "sl25_tp75_3r",
        stop_pts=25.0,
        tp1_pts=75.0,
        notes="Completed-hour gate for prior-opposed resting_limit.",
    )
    result = run_variant(
        cfg=cfg,
        bars=bars,
        output_root=hub,
        dbn=dbn,
        daily_path=daily,
        instrument=inst,
        market=market,
        force=True,
        quiet=True,
        one_m=one_m,
        signal_offset_minutes=60,
    )
    summary = hub / "SUMMARY.md"
    summary.write_text(
        "\n".join(
            [
                "# %s ST+PMC sl25_tp75_3r (completed-hour causal)" % inst,
                "",
                "Gate tape for prior-opposed resting-limit. Signal bars shifted to hour-complete; fills on 1m.",
                "",
                "| Units | Net | Stress | N/S |",
                "|---:|---:|---:|---:|",
                "| %d | $%.2f | $%.2f | %.2f |"
                % (
                    int(result.audit.units),
                    float(result.audit.net_usd),
                    float(result.audit.intrabar_mtm_dd_usd or 0.0),
                    float(result.net_over_stress),
                ),
                "",
                "- State: `states/%s_hourly_st_pmc_sl25_tp75_3r/`" % market,
                "- Driver: completed-hour via `_replay_hourly_with_1m`",
                "",
            ]
        ),
        encoding="utf-8",
    )
    log_run(
        run_class="broker_like",
        variant_slug="%s_hourly_st_pmc_sl25_tp75_3r_completed_hour" % market,
        instrument=inst,
        hub_path=str(hub),
        net_usd=float(result.audit.net_usd),
        stress_dd_usd=float(result.audit.intrabar_mtm_dd_usd or 0.0),
        ns=float(result.net_over_stress),
        trades=int(result.audit.trades),
        units=int(result.audit.units),
        notes="completed-hour ST gate tape for prior-opposed",
        meta={"causality": "completed_hour", "purpose": "prior_opposed_gate_tape"},
    )
    if not fills.exists():
        raise FileNotFoundError(fills)
    return fills


def run_prior_opposed_base(market: str, *, force: bool = False, email: bool = False) -> Dict[str, object]:
    hub = _po_hub(market)
    summary = hub / "summary.csv"
    if summary.exists() and not force:
        with summary.open(newline="") as f:
            row = next(csv.DictReader(f))
        print(
            "[%s] keep resting_limit S_1_1_3 N/S %.2f (%s trades)"
            % (market, float(row["net_over_stress"]), row["trades"]),
            flush=True,
        )
        return dict(row)

    st_fills = _st_fills(market)
    st_orders = _st_orders(market)
    stamp = _st_stamp(market)
    print("[%s] replaying resting_limit S_1_1_3 (st_stamp=%s) …" % (market, stamp), flush=True)
    result = replay_prior_opposed(
        output_root=hub,
        force=True,
        market=market,
        st_fills_path=st_fills,
        st_orders_path=st_orders,
        start=START,
        dbn_path=_dbn(market),
        daily_path=_daily(market),
        gate_mode="resting_limit",
        st_signal_stamp=stamp,
        book=PROMOTE_BOOK,
    )
    email_lines = [
        "%s prior-opposed resting_limit S_1_1_3 complete." % market.upper(),
        "",
        "Hub: %s" % hub,
        "Gate: resting_limit + ST stamp=%s" % stamp,
        "Trades: %d" % int(result.trades),
        "Net: $%.2f" % float(result.net_usd),
        "Stress: $%.2f" % float(result.stress_dd_usd),
        "Net/Stress: %.2f" % float(result.net_stress),
        "Win%%: %.2f" % float(result.win_rate_pct),
        "PF: %.3f" % float(result.profit_factor),
        "Causal violations: %d" % int(result.causality_violations),
    ]
    (hub / "EMAIL.txt").write_text("\n".join(email_lines) + "\n", encoding="utf-8")
    log_run(
        run_class="broker_like",
        variant_slug="%s_v2b_prior_opposed_stpmc_resting_limit" % market,
        instrument=_instrument(market),
        hub_path=str(hub),
        net_usd=float(result.net_usd),
        stress_dd_usd=float(result.stress_dd_usd),
        close_mtm_dd_usd=float(result.closed_dd_usd),
        ns=float(result.net_stress),
        trades=int(result.trades),
        units=int(result.units),
        notes="resting_limit S_1_1_3 st_stamp=%s" % stamp,
        meta={"book": PROMOTE_BOOK, "gate": "resting_limit", "st_signal_stamp": stamp},
    )
    if email:
        send_email(
            subject="potions: %s prior-opposed resting_limit S_1_1_3 complete (N/S %.2f)"
            % (market, result.net_stress),
            body="\n".join(email_lines) + "\n",
        )
    return {
        "strategy_id": result.strategy_id,
        "trades": str(result.trades),
        "units": str(result.units),
        "net_usd": "%.2f" % result.net_usd,
        "closed_dd_usd": "%.2f" % result.closed_dd_usd,
        "intrabar_stress_dd_usd": "%.2f" % result.stress_dd_usd,
        "win_rate_pct": "%.2f" % result.win_rate_pct,
        "profit_factor": "%.3f" % result.profit_factor,
        "net_over_stress": "%.2f" % result.net_stress,
        "causality_violations": str(result.causality_violations),
    }


def _row_from_summary(book: str, summary: Path, hub: Path, market: str, source: str) -> Dict[str, object]:
    with summary.open(newline="") as f:
        cached = next(csv.DictReader(f))
    entry, tp1, tp2, _, _ = BOOK_SPECS[book]
    return {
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
        "prior_opposite_entries": int(float(cached.get("prior_opposite_entries", cached["trades"]))),
        "state_root": str(hub / "states" / ("%s_v2b_prior_opposed_stpmc_only_%s" % (market, book))),
        "source": source,
        "hub": str(hub),
    }


def run_sizing_sweep(
    market: str,
    books: Sequence[str],
    *,
    force: bool = False,
    email: bool = False,
) -> Path:
    hub = _sweep_hub(market)
    hub.mkdir(parents=True, exist_ok=True)
    (hub / "books").mkdir(parents=True, exist_ok=True)
    promote_hub = _po_hub(market)
    st_fills = _st_fills(market)
    st_orders = _st_orders(market)
    stamp = _st_stamp(market)
    run_id = begin_run(
        run_class="sweep",
        variant_slug="%s_prior_opposed_sizing_sweep" % market,
        instrument=_instrument(market),
        hub_path=hub,
        engine="engine_paperbroker_1m",
        notes="lean sizing grid on resting_limit prior-opposed (st_stamp=%s)" % stamp,
        meta={"books": list(books), "promote_book": PROMOTE_BOOK, "st_signal_stamp": stamp},
    )
    rows: List[Dict[str, object]] = []
    try:
        for book in books:
            if book == PROMOTE_BOOK:
                book_hub = hub / "books" / book
                book_hub.mkdir(parents=True, exist_ok=True)
                shutil.copy2(promote_hub / "summary.csv", book_hub / "summary.csv")
                if (promote_hub / "INDEX.md").exists():
                    shutil.copy2(promote_hub / "INDEX.md", book_hub / "INDEX.md")
                (book_hub / "PROMOTE_SOURCE.txt").write_text(str(promote_hub) + "\n")
                rows.append(_row_from_summary(book, promote_hub / "summary.csv", promote_hub, market, "promote"))
                print("[%s/%s] seeded promote" % (market, book), flush=True)
                continue

            book_hub = hub / "books" / book
            metrics = book_hub / "summary.csv"
            if metrics.exists() and not force:
                rows.append(_row_from_summary(book, metrics, book_hub, market, "cached"))
                print("[%s/%s] cached" % (market, book), flush=True)
                continue

            print("[%s/%s] replaying…" % (market, book), flush=True)
            result = replay_prior_opposed(
                output_root=book_hub,
                force=True,
                market=market,
                st_fills_path=st_fills,
                st_orders_path=st_orders,
                start=START,
                dbn_path=_dbn(market),
                daily_path=_daily(market),
                gate_mode="resting_limit",
                st_signal_stamp=stamp,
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
                    "prior_opposite_entries": int(result.prior_opposite_entries),
                    "state_root": str(result.state_root),
                    "source": "replay",
                    "hub": str(book_hub),
                }
            )

        ranked = sorted(rows, key=lambda r: float(r["net_over_stress"]), reverse=True)
        fields = list(ranked[0].keys())
        with (hub / "summary.csv").open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(ranked)

        promote = next(r for r in ranked if r["book"] == PROMOTE_BOOK)
        best = ranked[0]
        lines = [
            "# %s prior-opposed lean sizing sweep" % market.upper(),
            "",
            "Resting-limit + completed-hour ST gate. Promote book stays **`S_1_1_3`**.",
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
                "- Promote `%s`: N/S **%.2f** (%s / %s, n=%d)"
                % (
                    PROMOTE_BOOK,
                    float(promote["net_over_stress"]),
                    _money(float(promote["net_usd"])),
                    _money(float(promote["stress_dd_usd"])),
                    int(promote["trades"]),
                ),
                "- Best N/S in sweep: **`%s`** (%.2f) — attribution only; do not silently replace promote."
                % (best["book"], float(best["net_over_stress"])),
                "",
            ]
        )
        (hub / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (hub / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        email_body = "\n".join(
            [
                "%s prior-opposed sizing sweep complete." % market.upper(),
                "",
                "Hub: %s" % hub,
                "Promote S_1_1_3: N/S %.2f (%s / %s, n=%d)"
                % (
                    float(promote["net_over_stress"]),
                    _money(float(promote["net_usd"])),
                    _money(float(promote["stress_dd_usd"])),
                    int(promote["trades"]),
                ),
                "Best N/S: %s %.2f" % (best["book"], float(best["net_over_stress"])),
                "",
                "Stance: promote tape remains S_1_1_3; sweep is attribution / research.",
            ]
        )
        (hub / "EMAIL.txt").write_text(email_body + "\n", encoding="utf-8")
        complete_run(
            run_id,
            hub_path=hub,
            net_usd=float(promote["net_usd"]),
            stress_dd_usd=float(promote["stress_dd_usd"]),
            close_mtm_dd_usd=float(promote["closed_dd_usd"]),
            ns=float(promote["net_over_stress"]),
            trades=int(promote["trades"]),
            units=int(promote["units"]),
            notes="promote S_1_1_3; best_ns_book=%s (%.2f)"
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
                subject="potions: %s prior-opposed sizing sweep complete (promote N/S %.2f)"
                % (market, float(promote["net_over_stress"])),
                body=email_body + "\n",
            )
        print("Wrote %s" % (hub / "SUMMARY.md"), flush=True)
        return hub
    except Exception as exc:
        fail_run(run_id, notes=str(exc))
        err = traceback.format_exc()
        (hub / "FAILED.txt").write_text(err, encoding="utf-8")
        if email:
            send_email(
                subject="potions: %s prior-opposed sizing sweep FAILED" % market,
                body=err[-4000:],
            )
        raise


def run_pipeline(
    markets: Sequence[str],
    books: Sequence[str],
    *,
    force: bool = False,
    force_st: bool = False,
    skip_sweep: bool = False,
    email: bool = False,
) -> Path:
    PIPELINE_HUB.mkdir(parents=True, exist_ok=True)
    ensure_tapes(markets, email=email)
    base_rows: List[Dict[str, object]] = []
    for market in markets:
        if market not in MARKET_CONFIGS:
            raise SystemExit("unknown market %s" % market)
        if not _dbn(market).exists():
            raise FileNotFoundError(_dbn(market))
        build_completed_hour_st(market, force=force_st or (force and market in {"es", "mes"}))
        row = run_prior_opposed_base(market, force=force and market in {"es", "mes"}, email=email)
        row = dict(row)
        row["market"] = market
        base_rows.append(row)
        if not skip_sweep:
            run_sizing_sweep(market, books, force=force, email=email)

    lines = [
        "# Prior-opposed index markets (resting_limit + completed-hour)",
        "",
        "| Market | Trades | Net | Stress | N/S | WR % | PF |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for r in base_rows:
        lines.append(
            "| %s | %s | $%s | $%s | %s | %s | %s |"
            % (
                str(r["market"]).upper(),
                r.get("trades"),
                r.get("net_usd"),
                r.get("intrabar_stress_dd_usd"),
                r.get("net_over_stress"),
                r.get("win_rate_pct"),
                r.get("profit_factor"),
            )
        )
    lines.extend(["", "Promote book: `S_1_1_3`. Sizing hubs: `live/state/<m>_prior_opposed_sizing_sweep/`.", ""])
    body = "\n".join(lines) + "\n"
    (PIPELINE_HUB / "SUMMARY.md").write_text(body, encoding="utf-8")
    (PIPELINE_HUB / "EMAIL.txt").write_text(body, encoding="utf-8")
    if email:
        send_email(subject="potions: prior-opposed ES/MES/YM/MYM pipeline complete", body=body)
    return PIPELINE_HUB


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--markets", nargs="+", default=list(MARKETS), choices=list(MARKETS) + ["nq", "mnq"])
    ap.add_argument("--books", default=",".join(LEAN_SIZING_BOOKS))
    ap.add_argument("--force", action="store_true", help="Re-run ES/MES base + all sweeps.")
    ap.add_argument("--force-st", action="store_true", help="Rebuild completed-hour ST gates.")
    ap.add_argument("--skip-sweep", action="store_true")
    ap.add_argument("--email", action="store_true")
    args = ap.parse_args(argv)
    books = [b.strip() for b in str(args.books).split(",") if b.strip()]
    run_pipeline(
        args.markets,
        books,
        force=bool(args.force),
        force_st=bool(args.force_st),
        skip_sweep=bool(args.skip_sweep),
        email=bool(args.email),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
