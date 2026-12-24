"""Engine+PaperBroker M1 replay: hourly P75 parent + Donchian-20 close-cross.

Research only. Dedicated verification of the Pass-1 Donchian book on the same
MTF parent plugin and M1 Engine path.

  python -m live.mtf_donchian_engine --email
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

from .engine import Engine
from .gbpusd_daily_p75_retest_limit import causality_check
from .models import Bar, StrategyInstance, as_row
from .mtf_entry.cache import cache_path, load_m1_csv, load_pattern_block
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import POINT_VALUES, Bar as AuditBar, audit_units, units_from_live_fills
from .run_ledger import begin_run, complete_run, fail_run
from .spread_model import SpreadModel
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "mtf_entry_research" / "donchian_engine"
PASS1_HUB = REPO / "live" / "state" / "mtf_entry_research"
M1_PATH = REPO / "fx" / "xauusd_1m.csv"
NY = "America/New_York"
REFRESH = "2024-01-01"
SID = "xauusd_h1p75_E1_R0_donchian_breakout_engine"
DSR_ID = "TRL-XAUUSD-DONCHIAN-ENGINE-20261222"
DON_N = 20
PASS1 = {
    "trades": 846,
    "net_usd": 123848.6,
    "stress_dd_usd": -40253.5,
    "ns": 3.08,
    "refresh_net_usd": 43313.5,
}
EMA400 = {
    "trades": 716,
    "net_usd": 172347.7,
    "stress_dd_usd": -21392.0,
    "ns": 8.06,
    "refresh_net_usd": 61380.0,
}
HOURLY_BEST = {
    "trades": 874,
    "net_usd": 174310.6,
    "stress_dd_usd": -22957.9,
    "ns": 7.59,
    "refresh_net_usd": 51615.7,
}


def _ns(net: float, stress: float) -> float:
    return float(net) / abs(float(stress)) if stress else 0.0


def donchian_known_answer(m1: pd.DataFrame, cache: Path) -> Dict:
    block = load_pattern_block(cache, "donchian_breakout")
    close = m1["close"]
    high = m1["high"]
    low = m1["low"]
    don_hh = high.rolling(DON_N, min_periods=DON_N).max().shift(1)
    don_ll = low.rolling(DON_N, min_periods=DON_N).min().shift(1)
    long_sig = ((close > don_hh) & (close.shift(1) <= don_hh.shift(1))).fillna(False).to_numpy(dtype=bool)
    short_sig = ((close < don_ll) & (close.shift(1) >= don_ll.shift(1))).fillna(False).to_numpy(dtype=bool)
    cache_long = np.asarray(block["long"], dtype=bool)
    cache_short = np.asarray(block["short"], dtype=bool)
    n = int(len(m1))
    long_mismatch = int(np.sum(cache_long != long_sig)) if len(cache_long) == n else -1
    short_mismatch = int(np.sum(cache_short != short_sig)) if len(cache_short) == n else -1
    return {
        "n": n,
        "cache_n": int(len(cache_long)),
        "long_mismatch": long_mismatch,
        "short_mismatch": short_mismatch,
        "pass": bool(long_mismatch == 0 and short_mismatch == 0),
    }


def append_dsr() -> None:
    path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
    rows = path.read_text(encoding="utf-8").splitlines()
    if any(line.startswith(DSR_ID + ",") for line in rows):
        return
    ts = datetime.now(timezone.utc).isoformat()
    hyp = (
        "Dedicated Engine M1 Donchian-20 close-cross on frozen XAUUSD hourly P75 both cap1; "
        "known-answer vs Pass-1 846/123849; compare vs EMA400 lag strongest M1 book; refresh 2024-01-01"
    )
    with path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["trial_id", "ts", "family", "instrument", "hypothesis", "status"])
        writer.writerow(
            {
                "trial_id": DSR_ID,
                "ts": ts,
                "family": "mtf_entry_donchian",
                "instrument": "XAUUSD",
                "hypothesis": hyp,
                "status": "peek_pending",
            }
        )


def mark_dsr(status: str) -> None:
    path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
    lines = path.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if line.startswith(DSR_ID + ",") and "peek_pending" in line:
            line = line[: line.rfind("peek_pending")] + status
        out.append(line)
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def run_engine() -> Dict:
    state_root = HUB / "state" / SID
    metrics_path = state_root / "metrics.json"
    if metrics_path.exists():
        return json.loads(metrics_path.read_text(encoding="utf-8"))
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)
    opp_log = HUB / "opps" / f"{SID}.csv"
    opp_log.parent.mkdir(parents=True, exist_ok=True)
    if opp_log.exists():
        opp_log.unlink()
    cache = cache_path(PASS1_HUB, "XAUUSD", "1m")
    config = {
        "parent": "hourly_p75",
        "exec_timeframe": "1m",
        "pattern_id": "donchian_breakout",
        "entry_model": "E1",
        "risk_model": "R0",
        "sides": "both",
        "max_trades_per_range": 1,
        "qty": 1,
        "tick": 0.05,
        "min_stop_ticks": 2,
        "pattern_cache": str(cache),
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
    print("start", SID, "bars", n, flush=True)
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
        abars.append(
            AuditBar(
                ts=iso,
                open=float(opens[i]),
                high=float(highs[i]),
                low=float(lows[i]),
                close=float(closes[i]),
            )
        )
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
        notes="Donchian MTF parent Engine+PaperBroker M1",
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
    yearly_df.to_csv(HUB / "yearly_breakdown.csv", index=False)
    row = {
        "strategy_id": SID,
        "symbol": "XAUUSD",
        "pattern_id": "donchian_breakout",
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
    metrics_path.write_text(json.dumps(row, indent=2), encoding="utf-8")
    (HUB / "metrics.json").write_text(json.dumps(row, indent=2), encoding="utf-8")
    print("done", SID, row["trades"], row["net_usd"], row["ns"], flush=True)
    return row


def write_reports(metrics: Dict, ka: Dict) -> str:
    ka_book = bool(
        metrics["trades"] == PASS1["trades"]
        and abs(metrics["net_usd"] - PASS1["net_usd"]) <= 1.0
        and metrics["causality_violations"] == 0
    )
    beat_ema400 = bool(
        metrics["net_usd"] > EMA400["net_usd"]
        and metrics["ns"] > EMA400["ns"]
        and metrics["causality_violations"] == 0
    )
    stance = (
        "Donchian Engine M1 matches Pass-1 and remains below EMA400 lag, the strongest Engine-verified M1 gold entry"
        if ka_book and not beat_ema400
        else (
            "Donchian Engine M1 beat EMA400 lag; ranking needs review"
            if beat_ema400
            else "Donchian Engine M1 did not match the Pass-1 known-answer book"
        )
    )
    summary = {
        **metrics,
        "donchian_known_answer": ka,
        "pass1": PASS1,
        "ema400_lag": EMA400,
        "hourly_best": HOURLY_BEST,
        "pass1_match": ka_book,
        "beat_ema400": beat_ema400,
        "stance": stance,
        "dsr_trial_id": DSR_ID,
    }
    (HUB / "SUMMARY.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    lines = [
        "# XAUUSD hourly P75 Engine M1: Donchian-20 close-cross",
        "",
        "Research only. Engine+PaperBroker M1. Same R0 stop and 1R target.",
        "After the hourly P75 arm, wait for the first M1 close through the prior 20-bar Donchian channel, then market-enter.",
        "",
        "- Donchian Engine: %d trades, %d wins, net $%.0f, stress $%.0f, N/S %.2f"
        % (metrics["trades"], metrics["wins"], metrics["net_usd"], metrics["stress_dd_usd"], metrics["ns"]),
        "- Close MTM DD: $%.0f" % metrics["close_mtm_dd_usd"],
        "- 2024+ refresh: %d units, net $%.0f" % (metrics["refresh_units"], metrics["refresh_net_usd"]),
        "- Parent opportunities: %s; skips %s" % (metrics["parent_opportunities"], metrics["skip_reasons"]),
        "- Causality violations: %d / checked %d" % (metrics["causality_violations"], metrics["causality_checked"]),
        "- Pass-1 Donchian known-answer: %s" % ka_book,
        "- EMA400 lag strongest M1: %d / $%.0f / N/S %.2f" % (EMA400["trades"], EMA400["net_usd"], EMA400["ns"]),
        "- Hourly P75 both cap1: %d / $%.0f / N/S %.2f" % (HOURLY_BEST["trades"], HOURLY_BEST["net_usd"], HOURLY_BEST["ns"]),
        "- Stance: %s" % stance,
        "",
        "| year | Engine Donchian net |",
        "|---|---:|",
    ]
    yearly = pd.read_csv(HUB / "yearly_breakdown.csv")
    for rec in yearly.itertuples(index=False):
        lines.append("| %d | %.0f |" % (int(rec.year), float(rec.net_usd)))
    (HUB / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    email = (
        "XAUUSD Donchian Engine M1 replay\n\n"
        "Hub: %s\n"
        "Engine+PaperBroker M1. Hourly P75 arm, Donchian-20 close-cross, market entry.\n"
        "Same R0 SL/TP. Cap1. Both sides.\n"
        "Engine: %d trades, net $%.0f, stress $%.0f, N/S %.2f, refresh $%.0f.\n"
        "Pass-1 known-answer match: %s.\n"
        "EMA400 lag strongest M1: 716 / $172348 / N/S 8.06.\n"
        "Hourly P75 both cap1: 874 / $174311 / N/S 7.59.\n"
        "Causality violations: %d.\n"
        "Stance: %s.\n"
        "Research only. No demo change.\n"
        % (
            HUB,
            metrics["trades"],
            metrics["net_usd"],
            metrics["stress_dd_usd"],
            metrics["ns"],
            metrics["refresh_net_usd"],
            ka_book,
            metrics["causality_violations"],
            stance,
        )
    )
    (HUB / "EMAIL.txt").write_text(email, encoding="utf-8")
    return stance


def run() -> Path:
    manifest_path = HUB / "run_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("status") not in {"PREFLIGHT_FROZEN", "REPLAY_PARTIAL"}:
        raise RuntimeError("preflight is not frozen")
    append_dsr()
    HUB.mkdir(parents=True, exist_ok=True)
    cache = cache_path(PASS1_HUB, "XAUUSD", "1m")
    m1 = load_m1_csv(M1_PATH)
    ka = donchian_known_answer(m1, cache)
    (HUB / "donchian_known_answer.json").write_text(json.dumps(ka, indent=2), encoding="utf-8")
    if not ka["pass"]:
        raise RuntimeError("Donchian cache known-answer failed: %s" % ka)
    del m1
    metrics = run_engine()
    write_reports(metrics, ka)
    mark_dsr("peek_complete")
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
        meta={"pattern_id": "donchian_breakout", "entry_model": "E1", "risk_model": "R0"},
    )
    try:
        run()
        metrics = json.loads((HUB / "metrics.json").read_text())
        complete_run(
            rid,
            notes="Donchian Engine M1",
            trades=metrics["trades"],
            net_usd=metrics["net_usd"],
            stress_dd_usd=metrics["stress_dd_usd"],
            close_mtm_dd_usd=metrics["close_mtm_dd_usd"],
            ns=metrics["ns"],
            yearly_csv_path=HUB / "yearly_breakdown.csv",
            hub_path=str(HUB),
        )
        if args.email:
            send_email(subject="potions: XAUUSD Donchian Engine M1 complete", body=(HUB / "EMAIL.txt").read_text())
        print((HUB / "SUMMARY.md").read_text())
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: Donchian Engine M1 crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
