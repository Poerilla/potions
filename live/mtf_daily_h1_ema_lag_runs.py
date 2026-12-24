"""Standalone daily-P75 completed-hour EMA lag variants.

Research only. Runs outside the long-lived ``live.mtf_entry_research`` worker
so the active programme is not restarted or duplicated.
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import pandas as pd

from .engine import Engine
from .gbpusd_daily_p75_retest_limit import causality_check
from .models import Bar, StrategyInstance, as_row
from .mtf_entry.cache import load_m1_csv
from .mtf_entry_research import DAILY_HUB, UNIVERSE, _ns, append_dsr, mark_dsr, send_job_email
from .notifications import NullNotificationSink
from .replay_audit import (
    POINT_VALUES,
    AuditResult,
    Bar as AuditBar,
    _candidate_report,
    _reachable_intrabar_points,
    _write_csv,
    units_from_live_fills,
)
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .spread_model import SpreadModel
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

PERIODS = (100, 200, 300)


def _baseline_metrics() -> Dict:
    path = DAILY_HUB / "states" / "xauusd_d1p75_E0_R0_original" / "metrics.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def _payload(period: int) -> Dict:
    spec = UNIVERSE[0]
    sid = f"xauusd_d1p75_E1_R0_h1_ema{period}_lag"
    cfg = {
        "parent": "daily_p75",
        "exec_timeframe": "1m",
        "sides": "both",
        "max_trades_per_range": 1,
        "qty": 1,
        "tick": float(spec["tick"]),
        "pattern_id": "h1_ema_lag",
        "entry_model": "E1",
        "risk_model": "R0",
        "h1_ema_n": int(period),
        "opportunity_log": str(DAILY_HUB / "opps" / f"{sid}.csv"),
    }
    return {
        "symbol": "XAUUSD",
        "sid": sid,
        "state_root": str(DAILY_HUB / "states" / sid),
        "m1": str(spec["m1"]),
        "tick": float(spec["tick"]),
        "fee": float(spec["fee"]),
        "config": cfg,
        "audit_root": str(DAILY_HUB / "audits"),
    }


def _write_unit_fills(path: Path, units, point_value: float) -> None:
    _write_csv(
        path,
        [
            {
                "candidate": u.candidate,
                "trade_id": u.trade_id,
                "unit_id": u.unit_id,
                "direction": u.direction,
                "entry_ts": u.entry_ts,
                "entry_price": "%.6f" % u.entry_price,
                "exit_ts": u.exit_ts,
                "exit_price": "%.6f" % u.exit_price,
                "exit_reason": u.exit_reason,
                "entry_reason": u.entry_reason,
                "hard_stop_price": "" if u.hard_stop_price is None else "%.6f" % u.hard_stop_price,
                "be_after_ts": u.be_after_ts,
                "points": "%.6f" % u.points,
                "usd": "%.2f" % (u.points * point_value),
            }
            for u in units
        ],
    )


def _audit_units_streaming(*, sid: str, fills_path: Path, m1: pd.DataFrame, units, output_root: Path, fee_per_unit: float) -> AuditResult:
    point_value = POINT_VALUES["XAUUSD"]
    fee_pts = float(fee_per_unit) / point_value if point_value else 0.0
    units = sorted(units, key=lambda u: (u.entry_ts, u.exit_ts, u.unit_id))
    units_by_entry = sorted(units, key=lambda u: (u.entry_ts, u.exit_ts, u.unit_id))
    units_by_exit = sorted(units, key=lambda u: (u.exit_ts, u.entry_ts, u.unit_id))
    active_units = []
    entry_idx = 0
    exit_idx = 0
    realized = 0.0
    peak_close = 0.0
    close_dd = 0.0
    intrabar_dd = 0.0
    max_open = 0
    out_dir = output_root / sid
    reports = out_dir / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    _write_unit_fills(out_dir / "unit_fills.csv", units, point_value)
    equity_path = out_dir / "equity_curve.csv"
    opens = m1["open"].to_numpy(float)
    highs = m1["high"].to_numpy(float)
    lows = m1["low"].to_numpy(float)
    closes = m1["close"].to_numpy(float)
    index = m1.index
    with equity_path.open("w", newline="", encoding="utf-8") as fh:
        fieldnames = [
            "ts",
            "realized_points",
            "open_units",
            "close_equity_points",
            "intrabar_stress_points",
            "peak_close_points",
            "close_dd_usd",
            "intrabar_dd_usd",
        ]
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for i, ts_raw in enumerate(index):
            ts = pd.Timestamp(ts_raw).isoformat()
            while entry_idx < len(units_by_entry) and units_by_entry[entry_idx].entry_ts <= ts:
                active_units.append(units_by_entry[entry_idx])
                entry_idx += 1
            while exit_idx < len(units_by_exit) and units_by_exit[exit_idx].exit_ts < ts:
                unit = units_by_exit[exit_idx]
                realized += unit.points - fee_pts
                try:
                    active_units.remove(unit)
                except ValueError:
                    pass
                exit_idx += 1
            bar = AuditBar(ts=ts, open=float(opens[i]), high=float(highs[i]), low=float(lows[i]), close=float(closes[i]))
            close_equity = realized + sum((bar.close - u.entry_price) * u.sign for u in active_units)
            intrabar_equity = realized + sum(_reachable_intrabar_points(u, bar) for u in active_units)
            max_open = max(max_open, len(active_units))
            close_dd = min(close_dd, (close_equity - peak_close) * point_value)
            intrabar_dd = min(intrabar_dd, (intrabar_equity - peak_close) * point_value)
            peak_close = max(peak_close, close_equity)
            writer.writerow(
                {
                    "ts": ts,
                    "realized_points": "%.6f" % realized,
                    "open_units": str(len(active_units)),
                    "close_equity_points": "%.6f" % close_equity,
                    "intrabar_stress_points": "%.6f" % intrabar_equity,
                    "peak_close_points": "%.6f" % peak_close,
                    "close_dd_usd": "%.2f" % ((close_equity - peak_close) * point_value),
                    "intrabar_dd_usd": "%.2f" % ((intrabar_equity - peak_close) * point_value),
                }
            )
    net_points = sum(u.points for u in units)
    total_fees_usd = len(units) * float(fee_per_unit)
    result = AuditResult(
        name=sid,
        slug=sid,
        source=str(fills_path),
        bar_source=str(UNIVERSE[0]["m1"]),
        instrument="XAUUSD",
        point_value=point_value,
        units=len(units),
        trades=len({u.trade_id for u in units}),
        net_points=net_points,
        net_usd=net_points * point_value - total_fees_usd,
        win_units=len([u for u in units if u.points > 0]),
        loss_units=len([u for u in units if u.points < 0]),
        close_mtm_dd_usd=close_dd,
        intrabar_mtm_dd_usd=intrabar_dd,
        max_open_units=max_open,
        start_ts=pd.Timestamp(index[0]).isoformat(),
        end_ts=pd.Timestamp(index[-1]).isoformat(),
        notes="MTF daily P75 completed-hour H1 EMA lag Engine+PaperBroker M1",
    )
    (reports / "MTM_AUDIT.md").write_text(_candidate_report(result), encoding="utf-8")
    return result


def _run_engine_payload_lowmem(payload: Dict) -> Dict:
    sid = payload["sid"]
    symbol = payload["symbol"]
    state_root = Path(payload["state_root"])
    metrics_path = state_root / "metrics.json"
    if metrics_path.exists():
        return json.loads(metrics_path.read_text(encoding="utf-8"))
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)
    m1 = load_m1_csv(Path(payload["m1"]))
    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="mtf_parent_entry",
        version="v1",
        instrument=symbol,
        broker_instrument=symbol,
        account_mode="paper",
        enabled=True,
        timeframes="1m",
        max_contracts=1,
        max_open_orders=16,
        config_json=json.dumps(payload["config"], sort_keys=True),
    )
    store.write_table("strategy_instances", [as_row(inst)])
    tick = float(payload["tick"])
    spread = SpreadModel(
        rth_half_spread_ticks=0.5,
        eth_half_spread_ticks=1.0,
        open_widen_half_spread_ticks=1.0,
        low_volume_threshold=0.0,
        low_volume_multiplier=1.0,
        tick_size=tick,
    )
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        slippage_ticks=1.0,
        spread_model=spread,
        directional_adverse_path=True,
        tick_size={symbol: tick},
        notification_sink=NullNotificationSink(),
        verification_provider=QuietPaperVerificationProvider(),
        emit_order_alerts=False,
        broker_log_events=False,
        broker_persist_modifications=False,
    )
    opens = m1["open"].to_numpy(float)
    highs = m1["high"].to_numpy(float)
    lows = m1["low"].to_numpy(float)
    closes = m1["close"].to_numpy(float)
    volumes = m1["volume"].to_numpy(float)
    index = m1.index
    source = str(payload["m1"])
    last_ts = ""
    last_close = 0.0
    for i in range(len(m1)):
        iso = pd.Timestamp(index[i]).isoformat()
        engine.process_bar(
            Bar(
                instrument=symbol,
                timeframe="1m",
                ts=iso,
                open=float(opens[i]),
                high=float(highs[i]),
                low=float(lows[i]),
                close=float(closes[i]),
                volume=float(volumes[i] or 0.0),
                complete=True,
                source=source,
            )
        )
        last_ts = iso
        last_close = float(closes[i])
        if i and i % 1_000_000 == 0:
            print("progress", sid, i, "of", len(m1), flush=True)
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    store.flush_tables()
    fills_path = state_root / "fills.csv"
    units = units_from_live_fills(fills_path, sid, mark_open_ts=last_ts, mark_open_price=last_close)
    audit = _audit_units_streaming(
        sid=sid,
        fills_path=fills_path,
        m1=m1,
        units=units,
        output_root=Path(payload.get("audit_root") or (DAILY_HUB / "audits")) / sid,
        fee_per_unit=float(payload["fee"]),
    )
    causal = causality_check(state_root)
    fills = pd.read_csv(fills_path) if fills_path.exists() else pd.DataFrame()
    entries = int((fills["reason"] == "entry").sum()) if not fills.empty and "reason" in fills.columns else 0
    refresh_net = 0.0
    refresh_units = 0
    point_value = float(POINT_VALUES[symbol])
    start_ts = pd.Timestamp("2024-01-01").tz_localize("America/New_York")
    for unit in units:
        ts = pd.Timestamp(unit.entry_ts)
        ts = ts.tz_localize("America/New_York") if ts.tzinfo is None else ts.tz_convert("America/New_York")
        if ts >= start_ts:
            refresh_net += unit.points * point_value - float(payload["fee"])
            refresh_units += 1
    opp_log = Path(payload["config"].get("opportunity_log") or "")
    n_arm = 0
    if opp_log.exists():
        log = pd.read_csv(opp_log)
        n_arm = int((log["event"] == "arm").sum()) if not log.empty else 0
    row = {
        "strategy_id": sid,
        "symbol": symbol,
        "pattern_id": payload["config"].get("pattern_id"),
        "entry_model": payload["config"].get("entry_model"),
        "risk_model": payload["config"].get("risk_model"),
        "h1_ema_n": payload["config"].get("h1_ema_n"),
        "trades": entries,
        "units": int(audit.units),
        "net_usd": float(audit.net_usd),
        "stress_dd_usd": float(audit.intrabar_mtm_dd_usd),
        "close_mtm_dd_usd": float(audit.close_mtm_dd_usd),
        "ns": _ns(float(audit.net_usd), float(audit.intrabar_mtm_dd_usd)),
        "refresh_net_usd": refresh_net,
        "refresh_units": refresh_units,
        "parent_opportunities": n_arm,
        "exp_per_opp": (float(audit.net_usd) / n_arm) if n_arm else 0.0,
        "causality_violations": causal["violations"],
        "n_bars": int(len(m1)),
        "status": "complete",
    }
    metrics_path.write_text(json.dumps(row, indent=2), encoding="utf-8")
    log_run(
        run_class="broker_like",
        variant_slug=sid,
        instrument=symbol,
        hub_path=str(state_root),
        net_usd=row["net_usd"],
        stress_dd_usd=row["stress_dd_usd"],
        close_mtm_dd_usd=row["close_mtm_dd_usd"],
        ns=row["ns"],
        trades=row["trades"],
        notes="daily P75 completed-hour H1 EMA lag Engine",
        meta=row,
    )
    return row


def _write_summary(results: List[Dict], trial_id: str) -> str:
    baseline = _baseline_metrics()
    rows = [r for r in results if r.get("status") == "complete"]
    rows = sorted(rows, key=lambda r: int(r.get("h1_ema_n") or 0))
    pd.DataFrame(results).to_csv(DAILY_HUB / "H1_EMA_LAG_RESULTS.csv", index=False)
    lines = [
        "# XAUUSD daily P75 completed-hour H1 EMA lag entries",
        "",
        "Research only. Engine+PaperBroker on the M1 execution tape. No demo/live/funding change.",
        "",
        "Frozen question: after a daily P75 parent breakout, wait for the last completed H1 close to lag to the opposite side of an H1 EMA, then enter at market with original R0 stop/target.",
        "The H1 EMA signal is updated only from completed hourly bars.",
        "",
    ]
    if baseline:
        lines.extend(
            [
                "Matched M1 E0 reference:",
                "- `%s`: trades %s, net $%.1f, stress $%.1f, N/S %.2f, opps %s, refresh $%.1f"
                % (
                    baseline.get("strategy_id"),
                    baseline.get("trades"),
                    float(baseline.get("net_usd") or 0.0),
                    float(baseline.get("stress_dd_usd") or 0.0),
                    float(baseline.get("ns") or 0.0),
                    baseline.get("parent_opportunities"),
                    float(baseline.get("refresh_net_usd") or 0.0),
                ),
                "",
            ]
        )
    lines.extend(
        [
            "| Config | H1 EMA | Trades | Opps | Net | Stress | N/S | Exp/opp | Refresh | Causality |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for r in rows:
        lines.append(
            "| {strategy_id} | {h1_ema_n} | {trades} | {parent_opportunities} | {net_usd:.1f} | {stress_dd_usd:.1f} | {ns:.2f} | {exp_per_opp:.2f} | {refresh_net_usd:.1f} | {causality_violations} |".format(
                **{k: (r.get(k) if r.get(k) is not None else "") for k in r}
            )
        )
    stance = "RESEARCH ONLY. Add to the daily-P75 MTF result board; no promotion or demo change."
    lines.extend(["", f"Stance: {stance}", f"DSR {trial_id}", f"Hub: {DAILY_HUB}"])
    body = "\n".join(lines) + "\n"
    (DAILY_HUB / "H1_EMA_LAG_SUMMARY.md").write_text(body, encoding="utf-8")
    (DAILY_HUB / "EMAIL_H1_EMA_LAG.txt").write_text(body, encoding="utf-8")
    return body


def run(periods: Sequence[int], *, email: bool = False) -> List[Dict]:
    DAILY_HUB.mkdir(parents=True, exist_ok=True)
    trial_id = f"TRL-MTF-D1P75-H1-EMA-LAG-{pd.Timestamp.utcnow().strftime('%Y%m%d%H%M%S')}"
    append_dsr(
        trial_id,
        "XAUUSD daily P75 H1 EMA lag entries; preregistered periods 100/200/300; completed-hour H1 signal; original R0 stop/target; Engine+PaperBroker M1 execution.",
    )
    rid = begin_run(
        run_class="sweep",
        variant_slug="mtf_xauusd_daily_p75_h1_ema_lag",
        instrument="XAUUSD",
        hub_path=str(DAILY_HUB),
        dsr_trial_id=trial_id,
        meta={"periods": list(periods), "parent": "daily_p75", "entry": "completed_hour_h1_ema_lag"},
    )
    results: List[Dict] = []
    try:
        for period in periods:
            payload = _payload(int(period))
            row = _run_engine_payload_lowmem(payload)
            row["h1_ema_n"] = int(period)
            results.append(row)
            print(
                "done",
                payload["sid"],
                row.get("trades"),
                row.get("net_usd"),
                row.get("stress_dd_usd"),
                row.get("ns"),
                flush=True,
            )
        body = _write_summary(results, trial_id)
        mark_dsr(trial_id)
        best = max(results, key=lambda r: float(r.get("ns") or -1e18)) if results else {}
        complete_run(
            rid,
            net_usd=float(best.get("net_usd") or 0.0),
            stress_dd_usd=float(best.get("stress_dd_usd") or 0.0),
            close_mtm_dd_usd=float(best.get("close_mtm_dd_usd") or 0.0),
            ns=float(best.get("ns") or 0.0),
            trades=int(best.get("trades") or 0),
            notes="best H1 EMA lag row by N/S",
        )
        (DAILY_HUB / "RUN_COMPLETE_H1_EMA_LAG.json").write_text(
            json.dumps({"complete": True, "n": len(results), "trial_id": trial_id, "periods": list(periods)}, indent=2),
            encoding="utf-8",
        )
        if email:
            send_job_email("potions: XAUUSD daily P75 H1 EMA lag results", body)
        return results
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        if email:
            send_job_email("potions: XAUUSD daily P75 H1 EMA lag crashed", traceback.format_exc()[-2500:])
        raise


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--periods", default=",".join(str(x) for x in PERIODS))
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    periods = [int(x.strip()) for x in str(args.periods).split(",") if x.strip()]
    run(periods, email=args.email)


if __name__ == "__main__":
    main()
