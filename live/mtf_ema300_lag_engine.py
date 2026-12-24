"""Engine+PaperBroker M1 replay: hourly P75 parent + EMA300 lag market entry.

Research only. Same lag rule as the pandas diagnostic, executed through the
MTF parent plugin and the Pass-1 M1 Engine path.

  python -m live.mtf_ema300_lag_engine --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

from .engine import Engine
from .gbpusd_daily_p75_retest_limit import causality_check
from .hp_catalog.compute import ema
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
HUB = REPO / "live" / "state" / "mtf_entry_research" / "ema300_lag_engine"
M1_PATH = REPO / "fx" / "xauusd_1m.csv"
NY = "America/New_York"
REFRESH = "2024-01-01"
SID = "xauusd_h1p75_E1_R0_ema300_lag"
DSR_ID = "TRL-XAUUSD-EMA300-LAG-ENGINE-20261222"
HOURLY_BEST = {
    "trades": 874,
    "net_usd": 174310.6,
    "stress_dd_usd": -22957.9,
    "ns": 7.59,
    "refresh_net_usd": 51615.7,
}
EMA_PULLBACK = {
    "trades": 845,
    "net_usd": 110816.2,
    "stress_dd_usd": -40489.2,
    "ns": 2.74,
    "refresh_net_usd": 36059.2,
}


def _ns(net: float, stress: float) -> float:
    return float(net) / abs(float(stress)) if stress else 0.0


def ema300_known_answer(m1: pd.DataFrame) -> Dict:
    plugin = MtfParentEntryStrategy.__new__(MtfParentEntryStrategy)
    plugin._ema300 = None
    plugin._ema300_n = 0
    online = []
    for close in m1["close"].to_numpy(dtype=float):
        plugin._update_ema300(float(close))
        online.append(plugin._ema300 if plugin._ema300_ready() else np.nan)
    pandas_ema = ema(m1["close"], 300).to_numpy(dtype=float)
    online_arr = np.asarray(online, dtype=float)
    both = np.isfinite(online_arr) & np.isfinite(pandas_ema)
    max_abs = float(np.max(np.abs(online_arr[both] - pandas_ema[both]))) if both.any() else None
    ready_mismatch = int(np.sum(np.isfinite(online_arr) != np.isfinite(pandas_ema)))
    return {
        "n": int(len(m1)),
        "compared": int(both.sum()),
        "max_abs_diff": max_abs,
        "ready_mismatch": ready_mismatch,
        "pass": bool(ready_mismatch == 0 and max_abs is not None and max_abs < 1e-9),
    }


def run_engine() -> Dict:
    state_root = HUB / "state" / SID
    if state_root.exists():
        import shutil

        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)
    opp_log = HUB / "opps" / f"{SID}.csv"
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
    }
    m1 = load_m1_csv(M1_PATH)
    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    inst = StrategyInstance(
        strategy_id=SID,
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
    n = len(m1)
    for i in range(n):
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
            print("engine bars", i, "/", n, flush=True)
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    store.flush_tables()
    fills_path = state_root / "fills.csv"
    units = units_from_live_fills(fills_path, SID, mark_open_ts=last_ts, mark_open_price=last_close)
    audit = audit_units(
        name=SID,
        slug=SID,
        source=fills_path,
        bar_source=M1_PATH,
        bars=abars,
        units=units,
        instrument="XAUUSD",
        notes="EMA300 lag MTF parent Engine+PaperBroker M1",
        output_root=HUB / "audits" / SID,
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
    unit_rows = []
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
        unit_rows.append({"entry_ts": str(ts), "year": int(ts.year), "usd": usd, "points": float(unit.points)})
    n_arm = 0
    skip_reasons: Dict[str, int] = {}
    if opp_log.exists():
        log = pd.read_csv(opp_log)
        if not log.empty:
            n_arm = int((log["event"] == "arm").sum())
            skips = log[log["event"] == "skip"]
            if not skips.empty:
                skip_reasons = skips["reason"].value_counts().to_dict()
    yearly_df = pd.DataFrame(
        [{"year": year, "net_usd": yearly[year]} for year in sorted(yearly)]
    )
    yearly_df.to_csv(HUB / "yearly_breakdown.csv", index=False)
    pd.DataFrame(unit_rows).to_csv(HUB / "unit_nets.csv", index=False)
    row = {
        "strategy_id": SID,
        "symbol": "XAUUSD",
        "pattern_id": "ema300_lag",
        "entry_model": "E1",
        "risk_model": "R0",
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
        "exp_per_opp": (float(audit.net_usd) / n_arm) if n_arm else 0.0,
        "causality_violations": causal["violations"],
        "causality_checked": causal["checked"],
        "skip_reasons": skip_reasons,
        "n_bars": int(n),
        "status": "complete",
    }
    (state_root / "metrics.json").write_text(json.dumps(row, indent=2), encoding="utf-8")
    (HUB / "metrics.json").write_text(json.dumps(row, indent=2), encoding="utf-8")
    return row


def write_reports(metrics: Dict, ka: Dict) -> str:
    beat = bool(
        metrics["ns"] > HOURLY_BEST["ns"]
        and metrics["net_usd"] > HOURLY_BEST["net_usd"]
        and metrics["refresh_net_usd"] >= HOURLY_BEST["refresh_net_usd"]
        and metrics["causality_violations"] == 0
    )
    stance = (
        "research candidate versus original hourly best; still not a promotion without further gates"
        if beat
        else "retain original hourly P75 both cap1; EMA300 lag Engine book does not beat the banked best"
    )
    summary = {
        **metrics,
        "ema_known_answer": ka,
        "hourly_best": HOURLY_BEST,
        "ema_pullback_m1": EMA_PULLBACK,
        "delta_vs_hourly_best_net": metrics["net_usd"] - HOURLY_BEST["net_usd"],
        "delta_vs_ema_pullback_net": metrics["net_usd"] - EMA_PULLBACK["net_usd"],
        "beat_original_best": beat,
        "stance": stance,
        "dsr_trial_id": DSR_ID,
        "pandas_diagnostic_net_usd": 167640.4,
    }
    (HUB / "SUMMARY.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    lines = [
        "# XAUUSD hourly P75 Engine M1: EMA300 lag market entry",
        "",
        "Research only. Engine+PaperBroker M1. Same R0 stop and 1R target.",
        "Wait for the first completed M1 close through EMA300, then market-enter on a later bar.",
        "",
        f"- EMA300 lag Engine: {metrics['trades']} trades, {metrics['wins']} wins, net ${metrics['net_usd']:.0f}, stress ${metrics['stress_dd_usd']:.0f}, N/S {metrics['ns']:.2f}",
        f"- Close MTM DD: ${metrics['close_mtm_dd_usd']:.0f}",
        f"- 2024+ refresh: {metrics['refresh_units']} units, net ${metrics['refresh_net_usd']:.0f}",
        f"- Parent opportunities: {metrics['parent_opportunities']}; skips {metrics['skip_reasons']}",
        f"- Causality violations: {metrics['causality_violations']} / checked {metrics['causality_checked']}",
        f"- Original hourly best: {HOURLY_BEST['trades']} / ${HOURLY_BEST['net_usd']:.0f} / ${HOURLY_BEST['stress_dd_usd']:.0f} / N/S {HOURLY_BEST['ns']:.2f} / refresh ${HOURLY_BEST['refresh_net_usd']:.0f}",
        f"- EMA20/50 M1 Engine: {EMA_PULLBACK['trades']} / ${EMA_PULLBACK['net_usd']:.0f} / ${EMA_PULLBACK['stress_dd_usd']:.0f} / N/S {EMA_PULLBACK['ns']:.2f}",
        f"- Delta vs hourly best net: ${summary['delta_vs_hourly_best_net']:.0f}",
        f"- Delta vs ema_pullback net: ${summary['delta_vs_ema_pullback_net']:.0f}",
        f"- Beat original best: {beat}",
        f"- Stance: {stance}",
        "",
    ]
    yearly = pd.read_csv(HUB / "yearly_breakdown.csv")
    lines += ["| year | Engine lag net |", "|---|---:|"]
    for rec in yearly.itertuples(index=False):
        lines.append("| %d | %.0f |" % (int(rec.year), float(rec.net_usd)))
    (HUB / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    email = (
        "XAUUSD EMA300 lag Engine M1 replay\n\n"
        "Hub: %s\n"
        "Engine+PaperBroker M1. Hourly P75 arm, wait for M1 close through EMA300, market entry.\n"
        "Same R0 SL/TP. Cap1. Both sides.\n"
        "Engine: %d trades, net $%.0f, stress $%.0f, N/S %.2f, refresh $%.0f.\n"
        "Original hourly best: 874 / $174311 / -$22958 / N/S 7.59 / refresh $51616.\n"
        "EMA20/50 M1 Engine: 845 / $110816 / -$40489 / N/S 2.74.\n"
        "Causality violations: %d.\n"
        "Beat original best: %s.\n"
        "Stance: %s.\n"
        "Research only. No demo change.\n"
        % (
            HUB,
            metrics["trades"],
            metrics["net_usd"],
            metrics["stress_dd_usd"],
            metrics["ns"],
            metrics["refresh_net_usd"],
            metrics["causality_violations"],
            beat,
            stance,
        )
    )
    (HUB / "EMAIL.txt").write_text(email, encoding="utf-8")
    return stance


def run() -> Path:
    manifest_path = HUB / "run_manifest.json"
    if not manifest_path.exists():
        raise RuntimeError("preflight manifest missing")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("status") != "PREFLIGHT_FROZEN":
        raise RuntimeError("preflight is not frozen")
    HUB.mkdir(parents=True, exist_ok=True)
    m1 = load_m1_csv(M1_PATH)
    ka = ema300_known_answer(m1)
    (HUB / "ema300_known_answer.json").write_text(json.dumps(ka, indent=2), encoding="utf-8")
    if not ka["pass"]:
        raise RuntimeError("EMA300 online known-answer failed: %s" % ka)
    del m1
    metrics = run_engine()
    write_reports(metrics, ka)
    manifest["status"] = "REPLAY_COMPLETE"
    manifest["metrics"] = {
        "trades": metrics["trades"],
        "net_usd": metrics["net_usd"],
        "stress_dd_usd": metrics["stress_dd_usd"],
        "ns": metrics["ns"],
        "refresh_net_usd": metrics["refresh_net_usd"],
        "causality_violations": metrics["causality_violations"],
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return HUB


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    rid = begin_run(
        run_class="broker_like",
        variant_slug=SID,
        instrument="XAUUSD",
        hub_path=str(HUB),
        dsr_trial_id=DSR_ID,
        meta={"pattern_id": "ema300_lag", "entry_model": "E1", "risk_model": "R0"},
    )
    try:
        run()
        metrics = json.loads((HUB / "metrics.json").read_text())
        complete_run(
            rid,
            notes="EMA300 lag Engine M1",
            trades=metrics["trades"],
            net_usd=metrics["net_usd"],
            stress_dd_usd=metrics["stress_dd_usd"],
            close_mtm_dd_usd=metrics["close_mtm_dd_usd"],
            ns=metrics["ns"],
            yearly_csv_path=HUB / "yearly_breakdown.csv",
            hub_path=str(HUB),
        )
        if args.email:
            send_email(subject="potions: XAUUSD EMA300 lag Engine M1 complete", body=(HUB / "EMAIL.txt").read_text())
        print((HUB / "SUMMARY.md").read_text())
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: EMA300 lag Engine M1 crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
