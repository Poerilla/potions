"""Long-only and short-only Engine filter for completed futures EMA300 books.

Research only. One-side books are independent Engine+PaperBroker replays,
not a slice of the both-sides fill tape.

  python -m live.mtf_ema300_lag_futures_sides --email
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

import pandas as pd

from .engine import Engine
from .gbpusd_daily_p75_retest_limit import causality_check
from .hourly_p75_retest_limit_futures import UNIVERSE_MAP
from .models import Bar, StrategyInstance, as_row
from .mtf_ema300_lag_futures import FEE, HUB as PARENT_HUB, NY, REFRESH, SYMBOLS, load_futures_m1
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import POINT_VALUES, Bar as AuditBar, audit_units, units_from_live_fills
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .spread_model import SpreadModel
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "mtf_entry_research" / "ema300_lag_futures_sides"
DSR_ID = "TRL-FUTURES-EMA300-LAG-SIDES-20261222"
DSR_PATH = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
BOOKS = ["e0", "lag"]
SIDES = ["long", "short"]


def _ns(net: float, stress: float) -> float:
    return float(net) / abs(float(stress)) if stress else 0.0


def completed_symbols() -> List[str]:
    out = []
    for symbol in SYMBOLS:
        e0 = PARENT_HUB / "states" / ("%s_h1p75_E0_R0_original" % symbol.lower()) / "metrics.json"
        lag = PARENT_HUB / "states" / ("%s_h1p75_E1_R0_ema300_lag" % symbol.lower()) / "metrics.json"
        if e0.exists() and lag.exists():
            out.append(symbol)
    return out


def both_metrics(symbol: str, book: str) -> Dict:
    if book == "e0":
        sid = "%s_h1p75_E0_R0_original" % symbol.lower()
    else:
        sid = "%s_h1p75_E1_R0_ema300_lag" % symbol.lower()
    return json.loads((PARENT_HUB / "states" / sid / "metrics.json").read_text(encoding="utf-8"))


def _sid(symbol: str, book: str, side: str) -> str:
    if book == "e0":
        return "%s_h1p75_E0_R0_original_%s" % (symbol.lower(), side)
    return "%s_h1p75_E1_R0_ema300_lag_%s" % (symbol.lower(), side)


def run_engine(symbol: str, m1: pd.DataFrame, book: str, side: str) -> Dict:
    _sym, tick, src, _min_price = UNIVERSE_MAP[symbol]
    sid = _sid(symbol, book, side)
    if book == "e0":
        pattern_id = ""
        entry_model = "E0"
    else:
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
        "sides": side,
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
        notes="%s hourly P75 M1 %s %s-only" % (symbol, book, side),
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
    yearly_df = pd.DataFrame([{"year": year, "net_usd": yearly[year]} for year in sorted(yearly)])
    yearly_path = HUB / "yearly" / ("%s.csv" % sid)
    yearly_path.parent.mkdir(parents=True, exist_ok=True)
    yearly_df.to_csv(yearly_path, index=False)
    row = {
        "strategy_id": sid,
        "symbol": symbol,
        "book": book,
        "sides": side,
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
        "causality_violations": causal["violations"],
        "causality_checked": causal["checked"],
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
        notes="futures hourly P75 M1 %s %s-only" % (book, side),
        meta=row,
        yearly_csv_path=yearly_path,
    )
    print("done", sid, row["trades"], row["net_usd"], row["ns"], flush=True)
    return row


def _append_dsr(symbols: Sequence[str]) -> None:
    DSR_PATH.parent.mkdir(parents=True, exist_ok=True)
    if DSR_PATH.exists():
        text = DSR_PATH.read_text(encoding="utf-8")
        if DSR_ID in text:
            return
    ts = datetime.now(timezone.utc).isoformat()
    row = [
        DSR_ID,
        ts,
        "mtf_entry_ema300_lag",
        "FUTURES",
        "One-side Engine filter on completed futures hourly P75 M1 E0 and EMA300 lag books: %s; lift only if one-side net and N/S both strictly beat matched both-sides; refresh 2024-01-01"
        % ",".join(symbols),
        "peek_pending",
    ]
    with DSR_PATH.open("a", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerow(row)


def _mark_dsr(status: str) -> None:
    if not DSR_PATH.exists():
        return
    lines = DSR_PATH.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if line.startswith(DSR_ID + ",") and "peek_pending" in line:
            line = line[: line.rfind("peek_pending")] + status
        out.append(line)
    DSR_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")


def write_reports(rows: List[Dict], symbols: Sequence[str]) -> str:
    lifts = []
    lines = [
        "# Futures hourly P75 M1: long-only / short-only filter",
        "",
        "Research only. Independent Engine+PaperBroker one-side replays. Not a slice of both-sides fills.",
        "Lift = one-side net and N/S both strictly beat the matched both-sides book of the same entry model, with 0 causality violations.",
        "",
        "| symbol | book | both trades | both net | both N/S | long trades | long net | long N/S | long lift | short trades | short net | short N/S | short lift |",
        "|---|---|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---|",
    ]
    email_rows = []
    by_key = {(r["symbol"], r["book"], r["sides"]): r for r in rows}
    for symbol in symbols:
        for book in BOOKS:
            both = both_metrics(symbol, book)
            long = by_key[(symbol, book, "long")]
            short = by_key[(symbol, book, "short")]
            long_lift = bool(
                long["net_usd"] > both["net_usd"]
                and long["ns"] > both["ns"]
                and long["causality_violations"] == 0
                and both["causality_violations"] == 0
            )
            short_lift = bool(
                short["net_usd"] > both["net_usd"]
                and short["ns"] > both["ns"]
                and short["causality_violations"] == 0
                and both["causality_violations"] == 0
            )
            lifts.append(
                {
                    "symbol": symbol,
                    "book": book,
                    "long_lift": long_lift,
                    "short_lift": short_lift,
                }
            )
            lines.append(
                "| %s | %s | %d | %.0f | %.2f | %d | %.0f | %.2f | %s | %d | %.0f | %.2f | %s |"
                % (
                    symbol,
                    book,
                    both["trades"],
                    both["net_usd"],
                    both["ns"],
                    long["trades"],
                    long["net_usd"],
                    long["ns"],
                    "yes" if long_lift else "no",
                    short["trades"],
                    short["net_usd"],
                    short["ns"],
                    "yes" if short_lift else "no",
                )
            )
            email_rows.append(
                "%s %s both %d / $%.0f / N/S %.2f | long %d / $%.0f / %.2f lift=%s | short %d / $%.0f / %.2f lift=%s"
                % (
                    symbol,
                    book,
                    both["trades"],
                    both["net_usd"],
                    both["ns"],
                    long["trades"],
                    long["net_usd"],
                    long["ns"],
                    "yes" if long_lift else "no",
                    short["trades"],
                    short["net_usd"],
                    short["ns"],
                    "yes" if short_lift else "no",
                )
            )
    n_lift = sum(1 for row in lifts if row["long_lift"] or row["short_lift"])
    stance = "retain both-sides; no one-side lift" if n_lift == 0 else "one-side lift on %d book(s); research only" % n_lift
    summary = {"rows": rows, "lifts": lifts, "symbols": list(symbols), "stance": stance, "n_lift_books": n_lift}
    (HUB / "SUMMARY.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    lines += ["", "- Lift books: %d / %d" % (n_lift, len(lifts)), "- Stance: %s" % stance, ""]
    (HUB / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    email = (
        "Futures hourly P75 M1 long-only / short-only filter\n\n"
        "Hub: %s\n"
        "Independent Engine replays. Lift only if one-side net and N/S both strictly beat matched both-sides.\n"
        "%s\n"
        "Lift books: %d / %d\n"
        "Stance: %s\n"
        "Research only. No demo change.\n"
        % (HUB, "\n".join(email_rows), n_lift, len(lifts), stance)
    )
    (HUB / "EMAIL.txt").write_text(email, encoding="utf-8")
    return stance


def run() -> Path:
    manifest_path = HUB / "run_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("status") not in {"PREFLIGHT_FROZEN", "REPLAY_PARTIAL"}:
        raise RuntimeError("preflight is not frozen")
    symbols = completed_symbols()
    if not symbols:
        raise RuntimeError("no completed both-sides futures books")
    manifest["symbols"] = symbols
    HUB.mkdir(parents=True, exist_ok=True)
    _append_dsr(symbols)
    rows: List[Dict] = []
    for symbol in symbols:
        print("load", symbol, flush=True)
        m1 = load_futures_m1(symbol)
        print(symbol, "bars", len(m1), "start", m1.index[0], "end", m1.index[-1], flush=True)
        for book in BOOKS:
            for side in SIDES:
                rows.append(run_engine(symbol, m1, book, side))
        del m1
        manifest["status"] = "REPLAY_PARTIAL"
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    write_reports(rows, symbols)
    _mark_dsr("peek_complete")
    manifest["status"] = "REPLAY_COMPLETE"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    (HUB / "RUN_COMPLETE.json").write_text(
        json.dumps({"status": "complete", "symbols": symbols, "books": BOOKS, "sides": SIDES}, indent=2),
        encoding="utf-8",
    )
    return HUB


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    rid = begin_run(
        run_class="broker_like",
        variant_slug="futures_h1p75_ema300_lag_sides",
        instrument="FUTURES",
        hub_path=str(HUB),
        dsr_trial_id=DSR_ID,
        meta={"books": BOOKS, "sides": SIDES},
    )
    try:
        run()
        summary = json.loads((HUB / "SUMMARY.json").read_text())
        complete_run(rid, notes=summary["stance"], trades=sum(int(r["trades"]) for r in summary["rows"]))
        if args.email:
            send_email(subject="potions: futures long/short filter complete", body=(HUB / "EMAIL.txt").read_text())
        print((HUB / "SUMMARY.md").read_text())
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: futures long/short filter crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
