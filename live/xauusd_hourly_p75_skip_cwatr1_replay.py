"""XAUUSD hourly P75 skip causal cwatr1 Engine+PaperBroker replay.

Known-answer unfiltered both cap1 first, then skip-cwatr1 as its own book.

  python -m live.xauusd_hourly_p75_skip_cwatr1_replay --email
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import traceback
from pathlib import Path
from typing import Dict, List, Tuple

import pandas as pd

from .engine import Engine
from .gbpusd_daily_p75_retest_limit import causality_check
from .hourly_p75_retest_limit_fx_cfd_metals import (
    NY,
    REFRESH_START,
    bars_from_frame,
    load_hourly_frame,
)
from .models import Bar, StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import POINT_VALUES, Bar as AuditBar, audit_units, units_from_live_fills
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .spread_model import SpreadModel
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "xauusd_hourly_p75_skip_cwatr1"
BANKED = REPO / "live" / "state" / "hourly_p75_retest_limit_fx_cfd_metals"
MILL = REPO / "live" / "state" / "xauusd_hourly_p75_ha_conditions"
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
SYMBOL = "XAUUSD"
TICK = 0.05
FEE = 0.0
POINT_VALUE = float(POINT_VALUES[SYMBOL])
BOOK = "S_0_1_0"
KA_TRADES = 874
KA_NET = 174310.6
KA_STRESS = -22957.9
KA_NS = 7.59
DATA_SHA256 = "22e953465b5837200b5dd02ca2779cc9ce63b32c53682f0ad25da5e14b56524a"
MILL_SKIP_N = 741
MILL_SKIP_NET = 209586.0
MILL_SKIP_NS = 15.19

BOOKS = [
    {
        "sid": "xauusd_all_year_S_0_1_0_both_cap1_ka",
        "cwatr_policy": "",
        "cwatr_skip_scope": "range",
        "label": "unfiltered KA both cap1",
    },
    {
        "sid": "xauusd_all_year_S_0_1_0_both_cap1_skip_cwatr1",
        "cwatr_policy": "skip_cwatr1",
        "cwatr_skip_scope": "range",
        "label": "skip cwatr1 entire range",
    },
    {
        "sid": "xauusd_all_year_S_0_1_0_both_cap1_skip_cwatr1_entry",
        "cwatr_policy": "skip_cwatr1",
        "cwatr_skip_scope": "entry",
        "label": "skip cwatr1 first entry only",
    },
]


def _ns(net: float, stress: float) -> float:
    return float(net) / abs(float(stress)) if stress else 0.0


def _unit_net(units, start: str = "", end: str = "") -> Tuple[float, int]:
    start_ts = pd.Timestamp(start, tz=NY) if start else None
    end_ts = pd.Timestamp(end, tz=NY) if end else None
    net = 0.0
    n = 0
    for u in units:
        ts = pd.Timestamp(u.exit_ts)
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC").tz_convert(NY)
        else:
            ts = ts.tz_convert(NY)
        if start_ts is not None and ts < start_ts:
            continue
        if end_ts is not None and ts >= end_ts:
            continue
        net += (u.points * POINT_VALUE) - FEE
        n += 1
    return net, n


def append_dsr_trial() -> str:
    DSR.parent.mkdir(parents=True, exist_ok=True)
    trial_id = "TRL-XAUUSD-HOURLY-P75-SKIP-CWATR1-%s" % pd.Timestamp.utcnow().strftime("%Y%m%d%H%M%S")
    row = {
        "trial_id": trial_id,
        "ts": pd.Timestamp.utcnow().isoformat(),
        "family": "hourly_p75_retest_limit",
        "instrument": SYMBOL,
        "hypothesis": (
            "XAUUSD hourly P75 retest-limit both cap1 skip causal cwatr1: expanding "
            "width/ATR quartile on prior taken campaigns, 40-campaign warmup, skip entire "
            "range; KA 874 / 174311 / -22958; mill closed-path skip 741 / 209586"
        ),
        "status": "peek_pending",
    }
    new_file = (not DSR.exists()) or DSR.stat().st_size == 0
    with DSR.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=["trial_id", "ts", "family", "instrument", "hypothesis", "status"],
            quoting=csv.QUOTE_MINIMAL,
        )
        if new_file:
            writer.writeheader()
        writer.writerow(row)
    return trial_id


def mark_dsr_complete(trial_id: str) -> None:
    if not DSR.exists() or not trial_id:
        return
    lines = DSR.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if trial_id in line and line.rstrip().endswith("peek_pending"):
            line = line[: line.rfind("peek_pending")] + "peek_complete"
        out.append(line)
    DSR.write_text("\n".join(out) + "\n", encoding="utf-8")


def run_one(
    spec: Dict[str, str],
    bars: List[Bar],
    abars: List[AuditBar],
    source: str,
    force: bool = False,
) -> Dict:
    sid = spec["sid"]
    state_root = OUT / "states" / sid
    metrics_path = state_root / "metrics.json"
    if metrics_path.exists() and not force:
        return json.loads(metrics_path.read_text(encoding="utf-8"))

    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)

    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    qty = 1
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="daily_p75_retest_limit",
        version="v1",
        instrument=SYMBOL,
        broker_instrument=SYMBOL,
        account_mode="paper",
        enabled=True,
        timeframes="1h",
        max_contracts=qty,
        max_open_orders=16,
        config_json=json.dumps(
            {
                "timeframe": "1h",
                "atr_len": 14,
                "atr_mult": 3.0,
                "min_legs": 10,
                "fixed_p75_atr": 0.0,
                "after_march": False,
                "long_only": False,
                "sides": "both",
                "tp1_qty": 0,
                "tp2_qty": qty,
                "runner_qty": 0,
                "tp1_r": 0.5,
                "tp2_r": 1.0,
                "runner_r": 3.0,
                "max_trades_per_range": 1,
                "stop_r": 1.0,
                "cwatr_policy": spec["cwatr_policy"],
                "cwatr_min_hist": 40,
                "cwatr_skip_scope": spec["cwatr_skip_scope"],
                "runner_be": True,
            },
            sort_keys=True,
        ),
    )
    store.write_table("strategy_instances", [as_row(inst)])
    spread = SpreadModel(
        rth_half_spread_ticks=0.5,
        eth_half_spread_ticks=1.0,
        open_widen_half_spread_ticks=1.0,
        low_volume_threshold=0.0,
        low_volume_multiplier=1.0,
        tick_size=TICK,
    )
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        slippage_ticks=1.0,
        spread_model=spread,
        directional_adverse_path=True,
        tick_size={SYMBOL: TICK},
        notification_sink=NullNotificationSink(),
        verification_provider=QuietPaperVerificationProvider(),
        emit_order_alerts=False,
        broker_log_events=False,
        broker_persist_modifications=False,
    )
    for b in bars:
        engine.process_bar(b)
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    store.flush_tables()

    fills_path = state_root / "fills.csv"
    last = bars[-1]
    units = units_from_live_fills(
        fills_path,
        sid,
        mark_open_ts=last.ts,
        mark_open_price=last.close,
    )
    audit = audit_units(
        name="XAUUSD hourly P75 %s" % spec["label"],
        slug=sid,
        source=fills_path,
        bar_source=Path(source),
        bars=abars,
        units=units,
        instrument=SYMBOL,
        notes="Engine+PaperBroker XAUUSD hourly P75; %s" % spec["label"],
        output_root=OUT / "audits" / sid,
        fee_per_unit=FEE,
    )
    stress = float(audit.intrabar_mtm_dd_usd)
    ns = _ns(float(audit.net_usd), stress)
    wr = 100.0 * audit.win_units / audit.units if audit.units else 0.0
    full_net, full_units = _unit_net(units)
    refresh_net, refresh_units = _unit_net(units, start=REFRESH_START)
    hist_net, hist_units = _unit_net(units, end=REFRESH_START)
    causal = causality_check(state_root)
    entries = 0
    stop_exits = 0
    tp_exits = 0
    flatten_exits = 0
    if fills_path.exists():
        fills = pd.read_csv(fills_path)
        if not fills.empty and "reason" in fills.columns:
            entries = int((fills["reason"] == "entry").sum())
            stop_exits = int((fills["reason"] == "stop").sum())
            tp_exits = int(fills["reason"].isin(["tp2", "tp1", "runner"]).sum())
            flatten_exits = int(fills["reason"].isin(["close", "new_range_flat"]).sum())
    row = {
        "strategy_id": sid,
        "label": spec["label"],
        "symbol": SYMBOL,
        "book": BOOK,
        "sides": "both",
        "cap": 1,
        "cwatr_policy": spec["cwatr_policy"],
        "cwatr_skip_scope": spec["cwatr_skip_scope"],
        "entry_qty": qty,
        "trades": entries,
        "units": int(audit.units),
        "win_rate": wr,
        "net_usd": float(audit.net_usd),
        "closed_dd_usd": float(audit.close_mtm_dd_usd),
        "stress_dd_usd": stress,
        "ns": ns,
        "hist_net_usd": hist_net,
        "hist_units": hist_units,
        "refresh_net_usd": refresh_net,
        "refresh_units": refresh_units,
        "full_unit_net_usd": full_net,
        "full_units": full_units,
        "stop_exits": stop_exits,
        "tp_exits": tp_exits,
        "flatten_exits": flatten_exits,
        "causality_checked": causal["checked"],
        "causality_violations": causal["violations"],
        "n_bars": len(bars),
        "replay_start": bars[0].ts if bars else "",
        "replay_end": bars[-1].ts if bars else "",
        "source": source,
        "equity_curve_path": str(OUT / "audits" / sid / sid / "equity_curve.csv"),
        "fee_per_unit": 7.0,
    }
    metrics_path.write_text(json.dumps(row, indent=2, default=str) + "\n", encoding="utf-8")
    return row


def mill_closed_path() -> Dict[str, float]:
    path = MILL / "profile" / "all_campaigns.csv"
    if not path.exists():
        return {}
    df = pd.read_csv(path)
    if "width_atr_q_causal" not in df.columns:
        return {}
    keep = df[df["width_atr_q_causal"] != "cwatr1"].copy()
    net = float(pd.to_numeric(keep["net_usd"], errors="coerce").sum())
    n = int(len(keep))
    # Closed-path N/S is campaign-close, not MTM. Report net and n only here.
    return {"n": n, "net_usd": net, "skipped": int((df["width_atr_q_causal"] == "cwatr1").sum())}


def trade_ids(sid: str) -> List[str]:
    fills_path = OUT / "states" / sid / "fills.csv"
    if not fills_path.exists():
        return []
    fills = pd.read_csv(fills_path)
    if fills.empty:
        return []
    entries = fills[fills["reason"].astype(str) == "entry"]
    return [str(x) for x in entries["trade_id"].tolist()]


def write_reports(rows: List[Dict], trial_id: str, mill: Dict[str, float]) -> str:
    df = pd.DataFrame(rows)
    df.to_csv(OUT / "summary.csv", index=False)
    ka = next(r for r in rows if r["strategy_id"].endswith("_ka"))
    skip = next(r for r in rows if r["strategy_id"].endswith("_skip_cwatr1"))
    entry = next(r for r in rows if r["strategy_id"].endswith("_skip_cwatr1_entry"))
    ka_ok = (
        int(ka["trades"]) == KA_TRADES
        and abs(float(ka["net_usd"]) - KA_NET) <= 1.0
        and abs(float(ka["stress_dd_usd"]) - KA_STRESS) <= 1.0
    )
    stance = "research only / retain baseline pending deep-check"
    if float(skip["ns"]) > float(ka["ns"]) and float(skip["refresh_net_usd"]) > 0:
        stance = "research candidate / skip-cwatr1 Engine lift; no promotion from this pass"

    lines = [
        "# XAUUSD hourly P75 — skip causal cwatr1 Engine replay",
        "",
        "Research only. Frozen expanding width/ATR quartile on prior taken campaigns.",
        "Warm-up: first 40 taken campaigns. Skip scope primary: entire range.",
        "Holdout frozen at **%s**. That split was already used in the HA mill discovery."
        % REFRESH_START,
        "DSR `%s`. Known-answer match: **%s**." % (trial_id, "yes" if ka_ok else "NO"),
        "",
        "## Engine books",
        "",
        "| Book | Trades | Net | Stress DD | N/S | WR % | Refresh n | Refresh net | Viol |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        lines.append(
            "| %s | %d | $%s | $%s | %.2f | %.1f | %d | $%s | %d |"
            % (
                r["label"],
                int(r["trades"]),
                format(r["net_usd"], ",.0f"),
                format(r["stress_dd_usd"], ",.0f"),
                float(r["ns"]),
                float(r["win_rate"]),
                int(r["refresh_units"]),
                format(r["refresh_net_usd"], ",.0f"),
                int(r["causality_violations"]),
            )
        )
    lines += [
        "",
        "## Versus mill closed-path overlay",
        "",
        "The mill overlay labeled the unfiltered 874-campaign tape, then dropped `cwatr1` rows.",
        "This Engine replay recomputes the expanding quartile on taken campaigns after skips.",
        "",
        "| Source | n | Net | N/S | Note |",
        "|---|---:|---:|---:|---|",
        "| Mill closed-path skip | %s | $%s | %.2f | closed N/S, not MTM |"
        % (
            mill.get("n", MILL_SKIP_N),
            format(mill.get("net_usd", MILL_SKIP_NET), ",.0f"),
            MILL_SKIP_NS,
        ),
        "| Engine skip entire range | %d | $%s | %.2f | MTM N/S |"
        % (int(skip["trades"]), format(skip["net_usd"], ",.0f"), float(skip["ns"])),
        "| Engine skip first entry only | %d | $%s | %.2f | MTM N/S |"
        % (int(entry["trades"]), format(entry["net_usd"], ",.0f"), float(entry["ns"])),
        "",
        "## Stance",
        "",
        stance + ".",
        "Hub: `live/state/xauusd_hourly_p75_skip_cwatr1/`.",
        "No demo change.",
        "",
    ]
    body = "\n".join(lines)
    (OUT / "SUMMARY.md").write_text(body, encoding="utf-8")
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps(
            {
                "ok": True,
                "trial_id": trial_id,
                "ka_ok": ka_ok,
                "rows": rows,
                "mill_closed_path": mill,
                "stance": stance,
            },
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    return body


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--to", default=None)
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "run_manifest.json").write_text(
        json.dumps(
            {
                "family": "hourly_p75_retest_limit",
                "instrument": SYMBOL,
                "plugin": "daily_p75_retest_limit",
                "data_sha256": DATA_SHA256,
                "refresh_start": REFRESH_START,
                "preflight": str((OUT / "README.md").relative_to(REPO)),
                "ka": {"trades": KA_TRADES, "net_usd": KA_NET, "stress_dd_usd": KA_STRESS, "ns": KA_NS},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    trial_id = append_dsr_trial()
    run_id = begin_run(
        run_class="broker_like",
        variant_slug="xauusd_hourly_p75_skip_cwatr1",
        instrument=SYMBOL,
        hub_path=str(OUT),
        engine="Engine+PaperBroker(daily_p75_retest_limit@1h)",
        dsr_trial_id=trial_id,
    )
    try:
        if args.email:
            send_email(
                subject="potions: XAUUSD hourly P75 skip-cwatr1 Engine replay running",
                body="Hub: live/state/xauusd_hourly_p75_skip_cwatr1/\nDSR: %s\n" % trial_id,
                to=args.to,
            )
        frame, source = load_hourly_frame(SYMBOL)
        bars, abars = bars_from_frame(SYMBOL, frame, source)
        rows = []
        for spec in BOOKS:
            print("replay", spec["sid"], flush=True)
            row = run_one(spec, bars, abars, source, force=args.force)
            rows.append(row)
            print(
                "  trades=%s net=%.1f stress=%.1f ns=%.2f viol=%s"
                % (row["trades"], row["net_usd"], row["stress_dd_usd"], row["ns"], row["causality_violations"]),
                flush=True,
            )
        mill = mill_closed_path()
        body = write_reports(rows, trial_id, mill)
        skip = next(r for r in rows if r["strategy_id"].endswith("_skip_cwatr1"))
        complete_run(
            run_id,
            net_usd=float(skip["net_usd"]),
            stress_dd_usd=float(skip["stress_dd_usd"]),
            close_mtm_dd_usd=float(skip["closed_dd_usd"]),
            ns=float(skip["ns"]),
            trades=int(skip["trades"]),
            equity_curve_path=Path(skip["equity_curve_path"]),
            meta={"trial_id": trial_id, "books": [r["strategy_id"] for r in rows]},
        )
        log_run(
            run_class="broker_like",
            variant_slug="xauusd_hourly_p75_skip_cwatr1_ka",
            instrument=SYMBOL,
            hub_path=str(OUT / "states" / "xauusd_all_year_S_0_1_0_both_cap1_ka"),
            net_usd=float(rows[0]["net_usd"]),
            stress_dd_usd=float(rows[0]["stress_dd_usd"]),
            ns=float(rows[0]["ns"]),
            trades=int(rows[0]["trades"]),
            notes="KA unfiltered both cap1 before skip-cwatr1",
        )
        mark_dsr_complete(trial_id)
        if args.email:
            send_email(
                subject="potions: XAUUSD hourly P75 skip-cwatr1 Engine replay complete",
                body=body,
                to=args.to,
            )
        print(body, flush=True)
        return 0
    except Exception:
        err = traceback.format_exc()
        print(err, flush=True)
        try:
            fail_run(run_id, notes=err[-4000:])
        except Exception:
            pass
        try:
            send_email(
                subject="potions: XAUUSD hourly P75 skip-cwatr1 Engine replay FAILED",
                body=err[-4000:],
                to=args.to,
            )
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
