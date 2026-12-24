"""Futures hourly P75 M1 E0 vs EMA300 lag Engine replay.

Research only. Causal prior-day front when the tape has overlapping listings.

  python -m live.mtf_ema300_lag_futures --email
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
from .hourly_p75_retest_limit_futures import (
    UNIVERSE_MAP,
    _needs_prior_day_front,
    _read_1m,
    _select_prior_day_front,
)
from .hourly_p75_retest_limit_fx_cfd_metals import _to_ny_index
from .hp_catalog.compute import ema
from .models import Bar, StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import POINT_VALUES, Bar as AuditBar, audit_units, units_from_live_fills
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .spread_model import SpreadModel
from .store import FlatFileStore
from .strategies.mtf_parent_entry import MtfParentEntryStrategy
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "mtf_entry_research" / "ema300_lag_futures"
NY = "America/New_York"
REFRESH = "2024-01-01"
FEE = 1.50
DSR_ID = "TRL-FUTURES-EMA300-LAG-20261222"
SYMBOLS = ["NQ", "MNQ", "ES", "MES", "YM", "MYM"]


def _ns(net: float, stress: float) -> float:
    return float(net) / abs(float(stress)) if stress else 0.0


def load_futures_m1(symbol: str) -> pd.DataFrame:
    _sym, _tick, src, min_price = UNIVERSE_MAP[symbol]
    df = _read_1m(src)
    df["ts"] = _to_ny_index(df["ts_event"])
    df = df.dropna(subset=["ts"]).sort_values("ts")
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"])
    outright = (
        (df["open"] >= min_price)
        & (df["high"] >= min_price)
        & (df["low"] >= min_price)
        & (df["close"] >= min_price)
    )
    df = df.loc[outright]
    if _needs_prior_day_front(df):
        df = _select_prior_day_front(df)
    df = df.set_index("ts").sort_index()
    df = df[~df.index.duplicated(keep="last")]
    return df[["open", "high", "low", "close", "volume"]]


def ema300_known_answer(m1: pd.DataFrame) -> Dict:
    plugin = MtfParentEntryStrategy.__new__(MtfParentEntryStrategy)
    plugin.config = {"lag_ma_kind": "ema", "lag_ma_n": 300}
    plugin._ema300 = None
    plugin._ema300_n = 0
    plugin._sma_buf = []
    plugin._sma_sum = 0.0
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
        "pass": bool(ready_mismatch == 0 and max_abs is not None and max_abs < 1e-8),
    }


def run_engine(symbol: str, m1: pd.DataFrame, book: str) -> Dict:
    _sym, tick, src, _min_price = UNIVERSE_MAP[symbol]
    if book == "e0":
        sid = "%s_h1p75_E0_R0_original" % symbol.lower()
        pattern_id = ""
        entry_model = "E0"
    else:
        sid = "%s_h1p75_E1_R0_ema300_lag" % symbol.lower()
        pattern_id = "ema300_lag"
        entry_model = "E1"
    state_root = HUB / "states" / sid
    metrics_path = state_root / "metrics.json"
    if metrics_path.exists():
        return json.loads(metrics_path.read_text(encoding="utf-8"))
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)
    opp_log = HUB / "opps" / ("%s.csv" % sid)
    opp_log.parent.mkdir(parents=True, exist_ok=True)
    if opp_log.exists():
        opp_log.unlink()
    config = {
        "parent": "hourly_p75",
        "exec_timeframe": "1m",
        "pattern_id": pattern_id,
        "entry_model": entry_model,
        "risk_model": "R0",
        "sides": "both",
        "max_trades_per_range": 1,
        "qty": 1,
        "tick": float(tick),
        "min_stop_ticks": 2,
        "pattern_cache": "",
        "opportunity_log": str(opp_log),
        "lag_ma_kind": "ema",
        "lag_ma_n": 300,
    }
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
        config_json=json.dumps(config, sort_keys=True),
    )
    store.write_table("strategy_instances", [as_row(inst)])
    spread = SpreadModel(
        rth_half_spread_ticks=0.5,
        eth_half_spread_ticks=1.0,
        open_widen_half_spread_ticks=1.0,
        low_volume_threshold=0.0,
        low_volume_multiplier=1.0,
        tick_size=float(tick),
    )
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        slippage_ticks=1.0,
        spread_model=spread,
        directional_adverse_path=True,
        tick_size={symbol: float(tick)},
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
    source = str(src)
    n = len(m1)
    print("start", sid, "bars", n, flush=True)
    for i in range(n):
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
            print(sid, "engine bars", i, "/", n, flush=True)
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    store.flush_tables()
    fills_path = state_root / "fills.csv"
    units = units_from_live_fills(fills_path, sid, mark_open_ts=last_ts, mark_open_price=last_close)
    audit = audit_units(
        name=sid,
        slug=sid,
        source=fills_path,
        bar_source=src,
        bars=abars,
        units=units,
        instrument=symbol,
        notes="%s hourly P75 M1 %s" % (symbol, book),
        output_root=HUB / "audits" / sid,
        fee_per_unit=FEE,
    )
    causal = causality_check(state_root)
    entries = 0
    wins = 0
    if fills_path.exists():
        fills = pd.read_csv(fills_path)
        if not fills.empty and "reason" in fills.columns:
            entries = int((fills["reason"] == "entry").sum())
    point_value = float(POINT_VALUES[symbol])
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
        usd = float(unit.points) * point_value - FEE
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
    yearly_path = HUB / "yearly" / ("%s.csv" % sid)
    yearly_path.parent.mkdir(parents=True, exist_ok=True)
    yearly_df.to_csv(yearly_path, index=False)
    row = {
        "strategy_id": sid,
        "symbol": symbol,
        "book": book,
        "pattern_id": pattern_id or "original",
        "entry_model": entry_model,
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
        "causality_violations": causal["violations"],
        "causality_checked": causal["checked"],
        "skip_reasons": skip_reasons,
        "n_bars": int(n),
        "fee": FEE,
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
        dsr_trial_id=DSR_ID,
        notes="futures hourly P75 M1 %s" % book,
        meta=row,
        yearly_csv_path=yearly_path,
    )
    print("done", sid, row["trades"], row["net_usd"], row["ns"], flush=True)
    return row


def write_reports(rows: List[Dict], kas: Dict, banked: Dict) -> str:
    by_key = {(r["symbol"], r["book"]): r for r in rows}
    lines = [
        "# Futures hourly P75 M1: E0 vs EMA300 lag",
        "",
        "Research only. Engine+PaperBroker M1. Both sides, cap1, S_0_1_0. Fee $1.50.",
        "Lift = EMA300 lag net and N/S both strictly beat matched M1 E0, with 0 causality violations.",
        "",
        "| symbol | E0 trades | E0 net | E0 N/S | lag trades | lag net | lag N/S | lag refresh | lift | hourly both cap1 N/S |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|---:|",
    ]
    lifts = []
    email_rows = []
    for symbol in SYMBOLS:
        e0 = by_key[(symbol, "e0")]
        lag = by_key[(symbol, "lag")]
        lift = bool(
            lag["net_usd"] > e0["net_usd"]
            and lag["ns"] > e0["ns"]
            and lag["causality_violations"] == 0
            and e0["causality_violations"] == 0
        )
        lifts.append({"symbol": symbol, "lift": lift})
        ref = banked[symbol]
        lines.append(
            "| %s | %d | %.0f | %.2f | %d | %.0f | %.2f | %.0f | %s | %.2f |"
            % (
                symbol,
                e0["trades"],
                e0["net_usd"],
                e0["ns"],
                lag["trades"],
                lag["net_usd"],
                lag["ns"],
                lag["refresh_net_usd"],
                "yes" if lift else "no",
                ref["ns"],
            )
        )
        email_rows.append(
            "%s: E0 %d / $%.0f / N/S %.2f ; lag %d / $%.0f / N/S %.2f / refresh $%.0f ; lift %s"
            % (
                symbol,
                e0["trades"],
                e0["net_usd"],
                e0["ns"],
                lag["trades"],
                lag["net_usd"],
                lag["ns"],
                lag["refresh_net_usd"],
                "yes" if lift else "no",
            )
        )
    n_lift = sum(1 for row in lifts if row["lift"])
    stance = (
        "EMA300 lag lifts %d of %d futures books versus matched M1 E0" % (n_lift, len(SYMBOLS))
    )
    summary = {
        "rows": rows,
        "known_answers": kas,
        "lifts": lifts,
        "n_lift": n_lift,
        "stance": stance,
        "dsr_trial_id": DSR_ID,
        "banked_hourly_both_cap1": banked,
    }
    (HUB / "SUMMARY.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    lines += ["", "- Lift count: %d / %d" % (n_lift, len(SYMBOLS)), "- Stance: %s" % stance, ""]
    (HUB / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    email = (
        "Futures hourly P75 M1 EMA300 lag\n\n"
        "Hub: %s\n"
        "Both cap1 S_0_1_0. Matched M1 E0 baseline. Fee $1.50.\n"
        "%s\n"
        "Lift count: %d / %d\n"
        "Stance: %s\n"
        "Research only. No demo change.\n"
        % (HUB, "\n".join(email_rows), n_lift, len(SYMBOLS), stance)
    )
    (HUB / "EMAIL.txt").write_text(email, encoding="utf-8")
    return stance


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


def run() -> Path:
    manifest_path = HUB / "run_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("status") not in {"PREFLIGHT_FROZEN", "REPLAY_PARTIAL"}:
        raise RuntimeError("preflight is not frozen")
    HUB.mkdir(parents=True, exist_ok=True)
    banked = manifest["banked_hourly_both_cap1"]
    kas: Dict[str, Dict] = {}
    rows: List[Dict] = []
    for symbol in SYMBOLS:
        print("load", symbol, flush=True)
        m1 = load_futures_m1(symbol)
        print(symbol, "bars", len(m1), "start", m1.index[0], "end", m1.index[-1], flush=True)
        ka = ema300_known_answer(m1)
        kas[symbol] = ka
        (HUB / "ema300_known_answer.json").write_text(json.dumps(kas, indent=2), encoding="utf-8")
        if not ka["pass"]:
            raise RuntimeError("EMA300 known-answer failed on %s: %s" % (symbol, ka))
        rows.append(run_engine(symbol, m1, "e0"))
        rows.append(run_engine(symbol, m1, "lag"))
        del m1
        manifest["status"] = "REPLAY_PARTIAL"
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    write_reports(rows, kas, banked)
    _mark_dsr("peek_complete")
    manifest["status"] = "REPLAY_COMPLETE"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return HUB


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    rid = begin_run(
        run_class="broker_like",
        variant_slug="futures_h1p75_ema300_lag",
        instrument="FUTURES",
        hub_path=str(HUB),
        dsr_trial_id=DSR_ID,
        meta={"symbols": SYMBOLS, "books": ["e0", "lag"]},
    )
    try:
        run()
        summary = json.loads((HUB / "SUMMARY.json").read_text())
        complete_run(rid, notes=summary["stance"], trades=sum(int(r["trades"]) for r in summary["rows"]))
        if args.email:
            send_email(subject="potions: futures EMA300 lag complete", body=(HUB / "EMAIL.txt").read_text())
        print((HUB / "SUMMARY.md").read_text())
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: futures EMA300 lag crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
