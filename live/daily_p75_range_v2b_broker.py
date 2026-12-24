"""Broker-like Engine + PaperBroker replay for Daily P75 Range V2B (StrategyPlugin).

Strictly causal expanding P75 threshold (no lookahead into 2021–2025), OCO brackets,
hardened replay kwargs (slippage_ticks=1.0, spread model, directional adverse path),
and full ``audit_units`` intrabar MTM stress DD across NQ, MNQ, YM, MYM, ES, MES.

  python -m live.daily_p75_range_v2b_broker --email
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import traceback
from pathlib import Path
from typing import Dict, List, Sequence

import pandas as pd

from .daily_st_deviation_study import DAILY_FILES, SYMBOLS
from .engine import Engine
from .models import Bar, StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import Bar as AuditBar, audit_units, units_from_live_fills
from .replay_realism import hardened_replay_engine_kwargs
from .run_ledger import begin_run, complete_run, fail_run
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "daily_p75_range_v2b_broker"
TICK_SIZE = {"NQ": 0.25, "MNQ": 0.25, "YM": 1.0, "MYM": 1.0, "ES": 0.25, "MES": 0.25}
FEE_PER_UNIT = 1.50


def load_daily_bars(symbol: str) -> List[Bar]:
    path = DAILY_FILES[symbol]
    df = pd.read_csv(path)
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").drop_duplicates(subset=["date"], keep="last")
    bars: List[Bar] = []
    for _, r in df.iterrows():
        ts = pd.Timestamp(r["date"]).tz_localize("America/New_York").isoformat()
        bars.append(
            Bar(
                instrument=symbol,
                timeframe="1d",
                ts=ts,
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                close=float(r["close"]),
                volume=float(r.get("volume", 0.0) or 0.0),
                complete=True,
                source=str(path),
            )
        )
    return bars


def run_one(
    symbol: str,
    variant: str,
    bars: List[Bar],
    audit_bars: List[AuditBar],
    *,
    exit_mode: str,
    rr: float,
    after_march: bool,
) -> Dict:
    sid = f"{symbol.lower()}_p75_v2b_{variant}"
    state_root = OUT / "states" / sid
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)

    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    max_c = 3 if exit_mode == "scale_1_1_1" else 1
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="daily_p75_range_v2b",
        version="v1",
        instrument=symbol,
        broker_instrument=symbol,
        account_mode="paper",
        enabled=True,
        timeframes="1d",
        max_contracts=max_c,
        max_open_orders=12,
        config_json=json.dumps(
            {
                "timeframe": "1d",
                "atr_len": 14,
                "atr_mult": 3.0,
                "min_legs": 10,
                "fixed_p75_atr": 0.0,  # strictly causal expanding P75
                "after_march": after_march,
                "exit_mode": exit_mode,
                "rr": rr,
            },
            sort_keys=True,
        ),
    )
    store.write_table("strategy_instances", [as_row(inst)])
    eng_kwargs = hardened_replay_engine_kwargs(slippage_ticks=1.0)
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        tick_size={symbol: TICK_SIZE[symbol]},
        notification_sink=NullNotificationSink(),
        verification_provider=QuietPaperVerificationProvider(),
        emit_order_alerts=False,
        broker_log_events=False,
        broker_persist_modifications=False,
        **eng_kwargs,
    )
    for b in bars:
        engine.process_bar(b)
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    store.flush_tables()

    fills_path = state_root / "fills.csv"
    units = units_from_live_fills(fills_path, sid)
    audit = audit_units(
        name=f"{symbol} Daily P75 V2B {variant} (causal StrategyPlugin)",
        slug=sid,
        source=fills_path,
        bar_source=DAILY_FILES[symbol],
        bars=audit_bars,
        units=units,
        instrument=symbol,
        notes=f"Engine+PaperBroker; causal expanding P75 (min_legs=10); {exit_mode} rr={rr} after_march={after_march}",
        output_root=OUT / "audits" / sid,
        fee_per_unit=FEE_PER_UNIT,
    )
    stress = float(audit.intrabar_mtm_dd_usd)
    ns = float(audit.net_usd) / abs(stress) if stress else 0.0
    wr = 100.0 * audit.win_units / audit.units if audit.units else 0.0
    return {
        "symbol": symbol,
        "variant": variant,
        "strategy_id": sid,
        "trades": int(audit.trades),
        "units": int(audit.units),
        "win_rate": wr,
        "net_usd": float(audit.net_usd),
        "closed_dd_usd": float(audit.close_mtm_dd_usd),
        "stress_dd_usd": stress,
        "ns": ns,
        "max_open_units": int(audit.max_open_units),
    }


def run() -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    variants = [
        ("long_1R", "rr", 1.0, False),
        ("long_2R", "rr", 2.0, False),
        ("long_1_1_1", "scale_1_1_1", 1.0, False),
        ("long_apr_dec_2R", "rr", 2.0, True),
        ("long_apr_dec_1_1_1", "scale_1_1_1", 1.0, True),
    ]
    rows: List[Dict] = []
    for sym in SYMBOLS:
        bars = load_daily_bars(sym)
        abars = [AuditBar(ts=b.ts, open=b.open, high=b.high, low=b.low, close=b.close) for b in bars]
        for vname, emode, rr, am in variants:
            r = run_one(sym, vname, bars, abars, exit_mode=emode, rr=rr, after_march=am)
            rows.append(r)
            print(
                f"  {sym:>3} {vname:<18} trades={r['trades']:>2} net=${r['net_usd']:>10,.0f} "
                f"stress=${r['stress_dd_usd']:>9,.0f} N/S={r['ns']:>5.2f} wr={r['win_rate']:>4.1f}%",
                flush=True,
            )

    df = pd.DataFrame(rows)
    df.to_csv(OUT / "summary.csv", index=False)

    lines = [
        "# Daily P75 Over-Extension Range V2B — Broker-Like Engine + PaperBroker Replay",
        "",
        "Plugin: `daily_p75_range_v2b` (`StrategyPlugin`). **Strictly causal expanding P75** "
        "(computed from completed prior ST legs, `min_legs=10` warmup), OCO brackets, "
        "hardened replay kwargs (`slippage_ticks=1.0`, spread model, adverse path), fee `$1.50/unit`, "
        "and full intrabar MTM stress DD via `audit_units`.",
        "",
        "| Symbol | Variant | Trades | Units | Win % | Net USD | Closed DD | Intrabar Stress DD | N/S |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in df.iterrows():
        lines.append(
            f"| {r['symbol']} | {r['variant']} | {int(r['trades'])} | {int(r['units'])} | {r['win_rate']:.1f}% | "
            f"${r['net_usd']:,.0f} | ${r['closed_dd_usd']:,.0f} | ${r['stress_dd_usd']:,.0f} | **{r['ns']:.2f}** |"
        )
    (OUT / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    body = "\n".join(lines)
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "rows": rows}, indent=2), encoding="utf-8")
    return {"df": df, "body": body}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)
    email = (args.email or not args.no_email) and not args.no_email

    run_id = begin_run(
        run_class="backtest",
        variant_slug="daily_p75_range_v2b_broker",
        instrument="NQ,MNQ,YM,MYM,ES,MES",
        hub_path=str(OUT),
        engine="Engine+PaperBroker(daily_p75_range_v2b)",
    )
    try:
        res = run()
        best = res["df"].sort_values("ns", ascending=False).iloc[0]
        complete_run(
            run_id,
            net_usd=float(best["net_usd"]),
            meta={"best_symbol": best["symbol"], "best_variant": best["variant"], "best_ns": float(best["ns"])},
        )
        if email:
            rid = send_email(
                subject="potions: Daily P75 range V2B — BROKER-LIKE Engine+PaperBroker replay",
                body=res["body"],
                to=args.to,
            )
            print(f"email sent: {rid}", flush=True)
        print("done", flush=True)
        return 0
    except Exception:
        err = traceback.format_exc()
        print(err, flush=True)
        try:
            fail_run(run_id, notes=err[-4000:])
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
