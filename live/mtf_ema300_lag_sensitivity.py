"""Engine M1 sensitivity: EMA300 lag versus MA200 and EMA400.

Research only. Same lag rule and R0 SL/TP as the banked EMA300 Engine book.

  python -m live.mtf_ema300_lag_sensitivity --email
"""

from __future__ import annotations

import argparse
import json
import shutil
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

from .engine import Engine
from .gbpusd_daily_p75_retest_limit import causality_check
from .hp_catalog.compute import ema, sma
from .models import Bar, StrategyInstance, as_row
from .mtf_entry.cache import load_m1_csv
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import POINT_VALUES, Bar as AuditBar, audit_units, units_from_live_fills
from .run_ledger import begin_run, complete_run, fail_run
from .spread_model import SpreadModel
from .store import FlatFileStore
from .strategies.mtf_parent_entry import MtfParentEntryStrategy
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "mtf_entry_research" / "ema300_lag_sensitivity"
M1_PATH = REPO / "fx" / "xauusd_1m.csv"
NY = "America/New_York"
REFRESH = "2024-01-01"
DSR_ID = "TRL-XAUUSD-EMA300-LAG-SENS-20261222"
EMA300 = {
    "id": "ema300",
    "label": "EMA300",
    "kind": "ema",
    "n": 300,
    "trades": 731,
    "net_usd": 155309.8,
    "stress_dd_usd": -22877.0,
    "ns": 6.788905888009896,
    "refresh_net_usd": 50503.9,
}
CANDIDATES = [
    {"id": "sma200", "label": "MA200", "kind": "sma", "n": 200},
    {"id": "ema400", "label": "EMA400", "kind": "ema", "n": 400},
]


def _ns(net: float, stress: float) -> float:
    return float(net) / abs(float(stress)) if stress else 0.0


def ma_known_answer(m1: pd.DataFrame, kind: str, n: int) -> Dict:
    plugin = MtfParentEntryStrategy.__new__(MtfParentEntryStrategy)
    plugin.config = {"lag_ma_kind": kind, "lag_ma_n": n}
    plugin._ema300 = None
    plugin._ema300_n = 0
    plugin._sma_buf = []
    plugin._sma_sum = 0.0
    online = []
    for close in m1["close"].to_numpy(dtype=float):
        plugin._update_ema300(float(close))
        online.append(plugin._ema300 if plugin._ema300_ready() else np.nan)
    ref = (sma(m1["close"], n) if kind == "sma" else ema(m1["close"], n)).to_numpy(dtype=float)
    online_arr = np.asarray(online, dtype=float)
    both = np.isfinite(online_arr) & np.isfinite(ref)
    max_abs = float(np.max(np.abs(online_arr[both] - ref[both]))) if both.any() else None
    ready_mismatch = int(np.sum(np.isfinite(online_arr) != np.isfinite(ref)))
    return {
        "kind": kind,
        "n": n,
        "compared": int(both.sum()),
        "max_abs_diff": max_abs,
        "ready_mismatch": ready_mismatch,
        "pass": bool(ready_mismatch == 0 and max_abs is not None and max_abs < 1e-8),
    }


def run_engine(kind: str, n: int, sid: str) -> Dict:
    state_root = HUB / "state" / sid
    metrics_path = state_root / "metrics.json"
    if metrics_path.exists():
        return json.loads(metrics_path.read_text(encoding="utf-8"))
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)
    opp_log = HUB / "opps" / f"{sid}.csv"
    opp_log.parent.mkdir(parents=True, exist_ok=True)
    if opp_log.exists():
        opp_log.unlink()
    config = {
        "parent": "hourly_p75",
        "exec_timeframe": "1m",
        "pattern_id": "ema300_lag",
        "entry_model": "E1",
        "risk_model": "R0",
        "sides": "both",
        "max_trades_per_range": 1,
        "qty": 1,
        "tick": 0.05,
        "min_stop_ticks": 2,
        "pattern_cache": "",
        "opportunity_log": str(opp_log),
        "lag_ma_kind": kind,
        "lag_ma_n": n,
    }
    m1 = load_m1_csv(M1_PATH)
    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="mtf_parent_entry",
        version="v1",
        instrument="XAUUSD",
        broker_instrument="XAUUSD",
        account_mode="paper",
        enabled=True,
        timeframes="1m",
        max_contracts=1,
        max_open_orders=16,
        config_json=json.dumps(config, sort_keys=True),
    )
    store.write_table("strategy_instances", [as_row(inst)])
    tick = 0.05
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
        tick_size={"XAUUSD": tick},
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
    abars: List[AuditBar] = []
    last_ts = ""
    last_close = 0.0
    source = str(M1_PATH)
    n_bars = len(m1)
    print("start", sid, flush=True)
    for i in range(n_bars):
        iso = pd.Timestamp(index[i]).isoformat()
        engine.process_bar(
            Bar(
                instrument="XAUUSD",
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
        abars.append(AuditBar(ts=iso, open=float(opens[i]), high=float(highs[i]), low=float(lows[i]), close=float(closes[i])))
        last_ts = iso
        last_close = float(closes[i])
        if i and i % 500000 == 0:
            print(sid, "engine bars", i, "/", n_bars, flush=True)
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    store.flush_tables()
    fills_path = state_root / "fills.csv"
    units = units_from_live_fills(fills_path, sid, mark_open_ts=last_ts, mark_open_price=last_close)
    audit = audit_units(
        name=sid,
        slug=sid,
        source=fills_path,
        bar_source=M1_PATH,
        bars=abars,
        units=units,
        instrument="XAUUSD",
        notes="%s lag MTF parent Engine+PaperBroker M1" % sid,
        output_root=HUB / "audits" / sid,
        fee_per_unit=0.0,
    )
    causal = causality_check(state_root)
    entries = 0
    wins = 0
    if fills_path.exists():
        fills = pd.read_csv(fills_path)
        if not fills.empty and "reason" in fills.columns:
            entries = int((fills["reason"] == "entry").sum())
    point_value = float(POINT_VALUES["XAUUSD"])
    start_ts = pd.Timestamp(REFRESH).tz_localize(NY)
    refresh_net = 0.0
    refresh_units = 0
    yearly: Dict[int, float] = {}
    for unit in units:
        ts = pd.Timestamp(unit.entry_ts)
        if ts.tzinfo is None:
            ts = ts.tz_localize(NY)
        else:
            ts = ts.tz_convert(NY)
        usd = float(unit.points) * point_value
        yearly[int(ts.year)] = yearly.get(int(ts.year), 0.0) + usd
        if usd >= 0:
            wins += 1
        if ts >= start_ts:
            refresh_net += usd
            refresh_units += 1
    n_arm = 0
    skip_reasons: Dict[str, int] = {}
    if opp_log.exists():
        log = pd.read_csv(opp_log)
        if not log.empty:
            n_arm = int((log["event"] == "arm").sum())
            skips = log[log["event"] == "skip"]
            if not skips.empty:
                skip_reasons = {str(k): int(v) for k, v in skips["reason"].value_counts().to_dict().items()}
    yearly_df = pd.DataFrame([{"year": year, "net_usd": yearly[year]} for year in sorted(yearly)])
    yearly_df.to_csv(HUB / ("%s_yearly.csv" % sid), index=False)
    row = {
        "strategy_id": sid,
        "kind": kind,
        "n": n,
        "trades": entries,
        "units": int(audit.units),
        "wins": wins,
        "net_usd": float(audit.net_usd),
        "stress_dd_usd": float(audit.intrabar_mtm_dd_usd),
        "close_mtm_dd_usd": float(audit.close_mtm_dd_usd),
        "ns": _ns(float(audit.net_usd), float(audit.intrabar_mtm_dd_usd)),
        "refresh_net_usd": refresh_net,
        "refresh_units": refresh_units,
        "parent_opportunities": n_arm,
        "causality_violations": causal["violations"],
        "causality_checked": causal["checked"],
        "skip_reasons": skip_reasons,
        "n_bars": int(n_bars),
        "status": "complete",
    }
    metrics_path.write_text(json.dumps(row, indent=2), encoding="utf-8")
    print("done", sid, row["trades"], row["net_usd"], row["ns"], flush=True)
    return row


def _mark_dsr(status: str) -> None:
    path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
    if not path.exists():
        return
    lines = path.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if line.startswith(DSR_ID + ",") and "peek_pending" in line:
            line = line[: line.rfind("peek_pending")] + status
        out.append(line)
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def write_reports(rows: List[Dict], kas: Dict) -> str:
    sma200 = next(r for r in rows if r["kind"] == "sma" and int(r["n"]) == 200)
    ema400 = next(r for r in rows if r["kind"] == "ema" and int(r["n"]) == 400)
    isolated = bool(
        EMA300["ns"] > sma200["ns"]
        and EMA300["ns"] > ema400["ns"]
        and EMA300["net_usd"] > sma200["net_usd"]
        and EMA300["net_usd"] > ema400["net_usd"]
        and sma200["causality_violations"] == 0
        and ema400["causality_violations"] == 0
    )
    stance = (
        "EMA300 is an isolated optimum versus MA200 and EMA400 on Engine N/S and net"
        if isolated
        else "EMA300 is not an isolated optimum versus MA200 and EMA400"
    )
    summary = {
        "ema300": EMA300,
        "sma200": sma200,
        "ema400": ema400,
        "known_answers": kas,
        "isolated_optimum": isolated,
        "stance": stance,
        "dsr_trial_id": DSR_ID,
    }
    (HUB / "SUMMARY.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    lines = [
        "# XAUUSD EMA300 lag sensitivity: MA200 and EMA400",
        "",
        "Research only. Engine+PaperBroker M1. Same lag rule and R0 SL/TP.",
        "",
        "| book | trades | net | stress | N/S | refresh |",
        "|---|---:|---:|---:|---:|---:|",
        "| EMA300 | %d | %.0f | %.0f | %.2f | %.0f |"
        % (EMA300["trades"], EMA300["net_usd"], EMA300["stress_dd_usd"], EMA300["ns"], EMA300["refresh_net_usd"]),
        "| MA200 | %d | %.0f | %.0f | %.2f | %.0f |"
        % (sma200["trades"], sma200["net_usd"], sma200["stress_dd_usd"], sma200["ns"], sma200["refresh_net_usd"]),
        "| EMA400 | %d | %.0f | %.0f | %.2f | %.0f |"
        % (ema400["trades"], ema400["net_usd"], ema400["stress_dd_usd"], ema400["ns"], ema400["refresh_net_usd"]),
        "",
        "- Isolated EMA300 optimum: %s" % isolated,
        "- Stance: %s" % stance,
        "",
    ]
    (HUB / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    email = (
        "XAUUSD EMA300 lag sensitivity\n\n"
        "Hub: %s\n"
        "Engine M1. Same lag rule and R0 SL/TP.\n"
        "EMA300: %d / $%.0f / $%.0f / N/S %.2f / refresh $%.0f\n"
        "MA200: %d / $%.0f / $%.0f / N/S %.2f / refresh $%.0f\n"
        "EMA400: %d / $%.0f / $%.0f / N/S %.2f / refresh $%.0f\n"
        "Isolated EMA300 optimum: %s\n"
        "Stance: %s\n"
        "Research only. No demo change.\n"
        % (
            HUB,
            EMA300["trades"],
            EMA300["net_usd"],
            EMA300["stress_dd_usd"],
            EMA300["ns"],
            EMA300["refresh_net_usd"],
            sma200["trades"],
            sma200["net_usd"],
            sma200["stress_dd_usd"],
            sma200["ns"],
            sma200["refresh_net_usd"],
            ema400["trades"],
            ema400["net_usd"],
            ema400["stress_dd_usd"],
            ema400["ns"],
            ema400["refresh_net_usd"],
            isolated,
            stance,
        )
    )
    (HUB / "EMAIL.txt").write_text(email, encoding="utf-8")
    _mark_dsr("peek_complete")
    return stance


def run() -> Path:
    manifest_path = HUB / "run_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("status") not in {"PREFLIGHT_FROZEN", "REPLAY_PARTIAL"}:
        raise RuntimeError("preflight is not frozen")
    HUB.mkdir(parents=True, exist_ok=True)
    m1 = load_m1_csv(M1_PATH)
    kas = {}
    for cand in CANDIDATES:
        ka = ma_known_answer(m1, cand["kind"], int(cand["n"]))
        kas[cand["id"]] = ka
        if not ka["pass"]:
            raise RuntimeError("MA known-answer failed: %s" % ka)
    (HUB / "ma_known_answer.json").write_text(json.dumps(kas, indent=2), encoding="utf-8")
    del m1
    rows = []
    for cand in CANDIDATES:
        sid = "xauusd_h1p75_E1_R0_%s_lag" % cand["id"]
        rows.append(run_engine(cand["kind"], int(cand["n"]), sid))
        manifest["status"] = "REPLAY_PARTIAL"
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    write_reports(rows, kas)
    manifest["status"] = "REPLAY_COMPLETE"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return HUB


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    rid = begin_run(
        run_class="broker_like",
        variant_slug="xauusd_h1p75_ema300_lag_sensitivity",
        instrument="XAUUSD",
        hub_path=str(HUB),
        dsr_trial_id=DSR_ID,
        meta={"candidates": ["sma200", "ema400"], "baseline": "ema300"},
    )
    try:
        run()
        summary = json.loads((HUB / "SUMMARY.json").read_text())
        complete_run(
            rid,
            notes="EMA300 lag sensitivity MA200/EMA400",
            trades=int(summary["sma200"]["trades"]) + int(summary["ema400"]["trades"]),
            net_usd=summary["ema300"]["net_usd"],
            ns=summary["ema300"]["ns"],
        )
        if args.email:
            send_email(subject="potions: XAUUSD EMA300 lag sensitivity complete", body=(HUB / "EMAIL.txt").read_text())
        print((HUB / "SUMMARY.md").read_text())
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: EMA300 lag sensitivity crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
