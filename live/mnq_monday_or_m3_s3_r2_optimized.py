"""MNQ Monday OR ``M3_S3_R2`` optimized book: Jul+Oct + Tuesday sit-outs.

Baseline from Phase-1 sweep (N/S ~2.99). Calendar audit showed Jul/Oct net
negative with high neg-year fraction, and Tuesday the only weekday with large
negative net. This driver:

1. Replays unfiltered ``M3_S3_R2`` (reference)
2. Replays optimized ``M3_S3_R2`` with ``skip_entry_months=[7,10]`` and
   ``skip_entry_weekdays=[1]`` (Tuesday)
3. Writes FILTERS.md + comparison SUMMARY
4. Runs ``instrument_deep_check`` + win/loss charts on the optimized state
5. Emails the package

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.mnq_monday_or_m3_s3_r2_optimized --email
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import traceback
from pathlib import Path
from typing import Dict, List, Optional

from .broker import DEFAULT_TICK_SIZE
from .engine import Engine
from .hourly_st_pmc_retest_replay import DEFAULT_FEE_PER_UNIT, DEFAULT_SLIPPAGE_TICKS
from .mnq_monday_or_broker import (
    INSTRUMENT,
    PV,
    TICK,
    _campaign_nets,
    _one_m_path,
    load_mnq_15m_rth,
    write_calendar,
)
from .models import StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import POINT_VALUES, audit_units, units_from_live_fills, Bar as AuditBar
from .run_ledger import begin_run, complete_run, fail_run
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "mnq_monday_or_m3_s3_r2_optimized"
FEE = DEFAULT_FEE_PER_UNIT

# Phase-1 winner sizing
MAIN = dict(entry_qty=2, dd30_qty=1, dd50_qty=1)  # M3
SIDE = dict(shifted_entry_qty=4, shifted_dd30_qty=2, shifted_dd50_qty=2)  # S3
MAX_TRADES = 3  # R2

BASE_TAG = "M3_S3_R2"
OPT_TAG = "M3_S3_R2_skipJulOct_skipTue"
SKIP_MONTHS = [7, 10]  # Jul, Oct
SKIP_WEEKDAYS = [1]  # Tuesday


def _cfg(*, optimized: bool) -> str:
    cfg = {
        "tick_size": TICK,
        "entry_qty": MAIN["entry_qty"],
        "dd30_qty": MAIN["dd30_qty"],
        "dd50_qty": MAIN["dd50_qty"],
        "shifted_entry_qty": SIDE["shifted_entry_qty"],
        "shifted_dd30_qty": SIDE["shifted_dd30_qty"],
        "shifted_dd50_qty": SIDE["shifted_dd50_qty"],
        "reward_R": 2.0,
        "max_trades_per_week": MAX_TRADES,
        "skip_both_opposed": True,
        "shifted_primary": True,
        "obv_ma": 20,
        "skip_entry_months": SKIP_MONTHS if optimized else [],
        "skip_entry_weekdays": SKIP_WEEKDAYS if optimized else [],
    }
    return json.dumps(cfg, sort_keys=True)


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def replay(bars, *, tag: str, optimized: bool, force: bool) -> dict:
    POINT_VALUES[INSTRUMENT] = PV
    DEFAULT_TICK_SIZE[INSTRUMENT] = TICK
    strategy_id = "mnq_monday_or_%s" % tag.lower()
    state_root = OUT / "states" / strategy_id
    if force and state_root.exists():
        shutil.rmtree(state_root)
    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    max_c = max(MAIN["entry_qty"], SIDE["shifted_entry_qty"]) + 2
    instance = StrategyInstance(
        strategy_id=strategy_id,
        strategy_type="monday_or_breakout",
        version="v1",
        instrument=INSTRUMENT,
        broker_instrument=INSTRUMENT,
        account_mode="paper",
        enabled=True,
        timeframes="15m",
        max_contracts=max_c,
        max_open_orders=24,
        config_json=_cfg(optimized=optimized),
    )
    store.write_table("strategy_instances", [as_row(instance)])
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        slippage_ticks=DEFAULT_SLIPPAGE_TICKS,
        tick_size={INSTRUMENT: TICK},
        notification_sink=NullNotificationSink(),
        verification_provider=QuietPaperVerificationProvider(),
        emit_order_alerts=False,
        broker_log_events=False,
        broker_persist_modifications=False,
    )
    for i, bar in enumerate(bars, 1):
        engine.process_bar(bar)
        if i % 20000 == 0:
            _progress("  %s %d/%d" % (tag, i, len(bars)))
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    store.flush_tables()
    fills_path = state_root / "fills.csv"
    units = units_from_live_fills(fills_path, strategy_id)
    audit_bars = [AuditBar(ts=b.ts, open=b.open, high=b.high, low=b.low, close=b.close) for b in bars]
    audit = audit_units(
        name="MNQ Monday OR %s" % tag,
        slug=strategy_id,
        source=fills_path,
        bar_source=_one_m_path(),
        bars=audit_bars,
        units=units,
        instrument=INSTRUMENT,
        notes="M3_S3_R2 optimized=%s; fee $1.50; 1-tick." % optimized,
        output_root=OUT / "audits" / strategy_id,
        fee_per_unit=FEE,
    )
    ns = audit.net_usd / abs(audit.intrabar_mtm_dd_usd) if audit.intrabar_mtm_dd_usd else 0.0
    camps = _campaign_nets(fills_path)
    if len(camps):
        camps.to_csv(state_root / "campaigns.csv", index=False)
    row = {
        "tag": tag,
        "strategy_id": strategy_id,
        "optimized": optimized,
        "skip_entry_months": SKIP_MONTHS if optimized else [],
        "skip_entry_weekdays": SKIP_WEEKDAYS if optimized else [],
        "trades": audit.trades,
        "units": audit.units,
        "campaigns": len(camps),
        "net_usd": round(audit.net_usd, 2),
        "stress_dd_usd": round(audit.intrabar_mtm_dd_usd, 2),
        "close_dd_usd": round(audit.close_mtm_dd_usd, 2),
        "ns": round(ns, 4),
        "win_rate": round(float((camps.net_usd > 0).mean()), 4) if len(camps) else None,
    }
    (state_root / "metrics.json").write_text(json.dumps(row, indent=2))
    return row


def run(*, force: bool = False, do_email: bool = False, deep_check: bool = True) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    one_m = _one_m_path()
    _progress("Loading 15m from %s" % one_m)
    bars = load_mnq_15m_rth(one_m)
    _progress("Loaded %d bars" % len(bars))

    rows: List[dict] = []
    for tag, opt in ((BASE_TAG, False), (OPT_TAG, True)):
        rid = begin_run(
            run_class="broker_like",
            variant_slug="mnq_monday_or_%s" % tag.lower(),
            instrument=INSTRUMENT,
            hub_path=str(OUT),
            notes="optimized=%s months=%s dow=%s" % (opt, SKIP_MONTHS if opt else [], SKIP_WEEKDAYS if opt else []),
        )
        try:
            _progress("START %s" % tag)
            row = replay(bars, tag=tag, optimized=opt, force=force)
            rows.append(row)
            complete_run(
                rid,
                net_usd=row["net_usd"],
                stress_dd_usd=row["stress_dd_usd"],
                ns=row["ns"],
                trades=row["trades"],
                units=row["units"],
            )
            _progress(
                "DONE %s net=$%.0f stress=$%.0f N/S=%.2f camps=%d"
                % (tag, row["net_usd"], row["stress_dd_usd"], row["ns"], row["campaigns"])
            )
        except Exception as exc:
            fail_run(rid, notes=str(exc))
            _progress("FAIL %s: %s\n%s" % (tag, exc, traceback.format_exc()))
            raise

    base = rows[0]
    opt = rows[1]
    filters_md = "\n".join(
        [
            "# MNQ Monday OR M3_S3_R2 — filter selection",
            "",
            "Source calendar: Phase-1 winner `M3_S3_R2` campaigns "
            "(`live/state/mnq_monday_or_sizing_sweep_broker/CALENDAR.md`).",
            "",
            "## Evidence",
            "",
            "| Sit-out | Why |",
            "|---|---|",
            "| **July + October** (`skip_entry_months=[7,10]`) | Only months with negative net; "
            "Oct neg_frac_years=0.67, Jul mean year-net negative. |",
            "| **Tuesday** (`skip_entry_weekdays=[1]`) | Tue net −$10.9k / WR 23% vs Thu +$49k / WR 43%. |",
            "",
            "## Considered but not wired",
            "",
            "- **May** (neg_frac 0.67) still has positive pooled net — leave in to avoid overfit.",
            "- **Wed** mildly negative — leave in; dual Thu/Fri-only book is too thin / selection-biased.",
            "- **Week-of-month 2 & 5** hurt on tape filter but are not a plugin knob; note only.",
            "",
            "## Selected book",
            "",
            "- Size: **M3_S3_R2** (entry 2 / dd30 1 / dd50 1; shifted 4/2/2; max 3 primary/week).",
            "- Filters: skip Jul+Oct; skip Tuesday entries (NY).",
            "- HTF both-opposed skip + shifted primary unchanged.",
            "",
        ]
    )
    (OUT / "FILTERS.md").write_text(filters_md)

    lines = [
        "# MNQ Monday OR — optimized PROMOTE-CANDIDATE `M3_S3_R2`",
        "",
        "Broker-like Engine+PaperBroker, RTH 15m, fee $1.50, 1-tick slip.",
        "",
        "| Book | Camps | Net | Stress | N/S | WR |",
        "|---|---:|---:|---:|---:|---:|",
        "| Baseline `M3_S3_R2` | %d | $%.0f | $%.0f | **%.2f** | %s |"
        % (
            base["campaigns"],
            base["net_usd"],
            base["stress_dd_usd"],
            base["ns"],
            ("%.0f%%" % (100 * base["win_rate"])) if base.get("win_rate") is not None else "—",
        ),
        "| **Optimized** skip Jul+Oct + Tue | %d | $%.0f | $%.0f | **%.2f** | %s |"
        % (
            opt["campaigns"],
            opt["net_usd"],
            opt["stress_dd_usd"],
            opt["ns"],
            ("%.0f%%" % (100 * opt["win_rate"])) if opt.get("win_rate") is not None else "—",
        ),
        "",
        "## Delta (optimized − baseline)",
        "",
        "- Δnet $%+.0f · Δstress $%+.0f · ΔN/S %+.2f · camps %d → %d"
        % (
            opt["net_usd"] - base["net_usd"],
            opt["stress_dd_usd"] - base["stress_dd_usd"],
            opt["ns"] - base["ns"],
            base["campaigns"],
            opt["campaigns"],
        ),
        "",
        "## Stance",
        "",
        "- **Best fit:** `M3_S3_R2` + skip Jul/Oct + skip Tuesday.",
        "- Deep-check artifacts under `deep_check/` for the optimized state only.",
        "- Filters are in-sample calendar; treat as RESEARCH→promote after OOS/null awareness.",
        "",
        "Hub: `%s`" % OUT,
        "",
    ]
    summary = "\n".join(lines)
    (OUT / "SUMMARY.md").write_text(summary + "\n" + filters_md)
    camps_opt = _campaign_nets(OUT / "states" / ("mnq_monday_or_%s" % OPT_TAG.lower()) / "fills.csv")
    write_calendar(camps_opt, OUT / "CALENDAR_OPTIMIZED.md")

    opt_state = OUT / "states" / ("mnq_monday_or_%s" % OPT_TAG.lower())
    if deep_check:
        _progress("DEEP_CHECK optimized")
        subprocess.run(
            [
                "python3",
                "-m",
                "live.instrument_deep_check",
                "--state-root",
                str(opt_state),
                "--label",
                "MNQ Monday OR M3_S3_R2 optimized (skip Jul/Oct + Tue)",
                "--email",
            ],
            cwd=str(REPO),
            check=False,
        )
        _progress("WINLOSS charts")
        subprocess.run(
            [
                "python3",
                "-m",
                "live.instrument_winloss_charts",
                "--state-root",
                str(opt_state),
                "--wins",
                "50",
                "--losses",
                "50",
                "--email",
            ],
            cwd=str(REPO),
            check=False,
        )

    email_body = (OUT / "SUMMARY.md").read_text()
    if (OUT / "CALENDAR_OPTIMIZED.md").exists():
        email_body += "\n\n" + (OUT / "CALENDAR_OPTIMIZED.md").read_text()
    dc = OUT / "deep_check" / ("mnq_monday_or_%s" % OPT_TAG.lower())
    if (dc / "YEARLY.md").exists():
        email_body += "\n\n## Deep-check YEARLY (excerpt)\n\n" + (dc / "YEARLY.md").read_text()[:3500]
    if (dc / "ROBUSTNESS_AUDIT.md").exists():
        email_body += "\n\n## Robustness (excerpt)\n\n" + (dc / "ROBUSTNESS_AUDIT.md").read_text()[:2500]
    (OUT / "EMAIL.txt").write_text(email_body)
    if do_email:
        send_email(
            subject="potions: MNQ Monday OR M3_S3_R2 OPTIMIZED deep-check (skip Jul/Oct + Tue) N/S %.2f"
            % opt["ns"],
            body=email_body,
        )
    return OUT / "SUMMARY.md"


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-deep-check", action="store_true")
    a = ap.parse_args(argv)
    run(force=a.force, do_email=a.email, deep_check=not a.no_deep_check)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
