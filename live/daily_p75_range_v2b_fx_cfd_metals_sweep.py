"""Broker-like sizing sweep + deep-check for Daily P75 Range V2B on FX, CFDs, and Metals.

Instruments (all under ``fx/*_daily.csv``):
  - FX: EURUSD, GBPUSD, USDJPY, AUDJPY, 6J
  - CFDs: NAS100, SPX500, US30
  - Metals: XAUUSD, XAGUSD

Uses ``DailyP75RangeV2bStrategy`` on ``Engine + PaperBroker`` with strictly causal
expanding P75 (``min_legs=10``), ``all_year`` & ``apr_dec``, and 10 ladders
(S_2R, S_3R, S_0_1_0, S_1_1_1, S_1_1_2, S_1_1_3, S_1_2_2, S_2_1_2, S_2_1_3, S_3_1_3).

  python -m live.daily_p75_range_v2b_fx_cfd_metals_sweep --email
"""

from __future__ import annotations

import argparse
import json
import shutil
import traceback
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import numpy as np
import pandas as pd

from .daily_p75_range_v2b_sizing_sweep import LADDERS
from .engine import Engine
from .models import Bar, StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import Bar as AuditBar, audit_units, units_from_live_fills
from .run_ledger import begin_run, complete_run, fail_run
from .spread_model import SpreadModel
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "daily_p75_range_v2b_fx_cfd_metals"

# (symbol, asset_class, csv_path, tick_size, fee_per_unit)
UNIVERSE = [
    ("EURUSD", "fx", REPO / "fx" / "eurusd_daily.csv", 0.0001, 0.0),
    ("GBPUSD", "fx", REPO / "fx" / "gbpusd_daily.csv", 0.0001, 0.0),
    ("USDJPY", "fx", REPO / "fx" / "usdjpy_daily.csv", 0.01, 0.0),
    ("AUDJPY", "fx", REPO / "fx" / "audjpy_daily.csv", 0.01, 0.0),
    ("6J", "fx", REPO / "fx" / "6j_daily.csv", 0.0000005, 1.50),
    ("NAS100", "cfd", REPO / "fx" / "nas100_daily.csv", 0.25, 0.0),
    ("SPX500", "cfd", REPO / "fx" / "spx500_daily.csv", 0.25, 0.0),
    ("US30", "cfd", REPO / "fx" / "us30_daily.csv", 1.0, 0.0),
    ("XAUUSD", "metal", REPO / "fx" / "xauusd_daily.csv", 0.05, 0.0),
    ("XAGUSD", "metal", REPO / "fx" / "xagusd_daily.csv", 0.005, 0.0),
]


def load_bars(symbol: str, path: Path) -> List[Bar]:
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
    asset_class: str,
    csv_path: Path,
    tick_size: float,
    fee: float,
    window: str,
    after_march: bool,
    ladder: Tuple[str, str, float, int, int, int],
    bars: List[Bar],
    abars: List[AuditBar],
) -> Dict:
    slug, emode, rr, q1, q2, q3 = ladder
    sid = f"{symbol.lower()}_{window}_{slug}"
    state_root = OUT / "states" / sid
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)

    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    max_c = (q1 + q2 + q3) if emode == "ladder" else 1
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="daily_p75_range_v2b",
        version="v1",
        instrument=symbol,
        broker_instrument=symbol,
        account_mode="paper",
        enabled=True,
        timeframes="1d",
        max_contracts=max(1, max_c),
        max_open_orders=16,
        config_json=json.dumps(
            {
                "timeframe": "1d",
                "atr_len": 14,
                "atr_mult": 3.0,
                "min_legs": 10,
                "fixed_p75_atr": 0.0,
                "after_march": after_march,
                "exit_mode": emode,
                "rr": rr,
                "tp1_qty": q1,
                "tp2_qty": q2,
                "runner_qty": q3,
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
        tick_size=tick_size,
    )
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        slippage_ticks=1.0,
        spread_model=spread,
        directional_adverse_path=True,
        tick_size={symbol: tick_size},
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
    units = units_from_live_fills(fills_path, sid)
    audit = audit_units(
        name=f"{symbol} {window} {slug}",
        slug=sid,
        source=fills_path,
        bar_source=csv_path,
        bars=abars,
        units=units,
        instrument=symbol,
        notes=f"Engine+PaperBroker causal expanding P75; {window} {slug}",
        output_root=OUT / "audits" / sid,
        fee_per_unit=fee,
    )
    stress = float(audit.intrabar_mtm_dd_usd)
    ns = float(audit.net_usd) / abs(stress) if stress else 0.0
    wr = 100.0 * audit.win_units / audit.units if audit.units else 0.0
    return {
        "symbol": symbol,
        "asset_class": asset_class,
        "window": window,
        "slug": slug,
        "strategy_id": sid,
        "entry_qty": max_c,
        "trades": int(audit.trades),
        "units": int(audit.units),
        "win_rate": wr,
        "net_usd": float(audit.net_usd),
        "closed_dd_usd": float(audit.close_mtm_dd_usd),
        "stress_dd_usd": stress,
        "ns": ns,
    }


def run() -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    rows: List[Dict] = []
    for sym, aclass, path, tick, fee in UNIVERSE:
        if not path.exists():
            print(f"SKIP missing {path}", flush=True)
            continue
        bars = load_bars(sym, path)
        abars = [AuditBar(ts=b.ts, open=b.open, high=b.high, low=b.low, close=b.close) for b in bars]
        for window, am in (("all_year", False), ("apr_dec", True)):
            for ladder in LADDERS:
                rows.append(run_one(sym, aclass, path, tick, fee, window, am, ladder, bars, abars))
        print(f"Finished {sym} ({aclass})", flush=True)

    df = pd.DataFrame(rows).sort_values("ns", ascending=False).reset_index(drop=True)
    df.to_csv(OUT / "summary.csv", index=False)

    # Best per asset class (trades >= 10)
    best_by_class: Dict[str, Dict] = {}
    for aclass in ("fx", "cfd", "metal"):
        sub = df[(df["asset_class"] == aclass) & (df["trades"] >= 10)]
        if len(sub):
            best_by_class[aclass] = sub.iloc[0].to_dict()

    # Best per symbol (trades >= 10)
    best_by_sym = (
        df[df["trades"] >= 10]
        .sort_values("ns", ascending=False)
        .groupby("symbol", as_index=False)
        .first()
        .sort_values("ns", ascending=False)
    )

    lines = [
        "# Daily P75 Range V2B — FX, CFDs & Metals Broker-Like Sizing Sweep",
        "",
        "Plugin: `daily_p75_range_v2b` (`Engine + PaperBroker`, causal expanding P75, `min_legs=10`, "
        "1 tick slip + spread model + directional adverse path, intrabar MTM stress DD).",
        "",
        "## Best per Asset Class (trades ≥ 10)",
        "",
    ]
    for aclass in ("fx", "cfd", "metal"):
        if aclass in best_by_class:
            b = best_by_class[aclass]
            lines.append(
                f"- **Best {aclass.upper()}:** `{b['strategy_id']}` — Trades {b['trades']}, "
                f"Net `${b['net_usd']:,.0f}`, Stress `${b['stress_dd_usd']:,.0f}`, **N/S {b['ns']:.2f}** (WR {b['win_rate']:.1f}%)"
            )

    lines += [
        "",
        "## Best Variant per Instrument (trades ≥ 10)",
        "",
        "| Symbol | Class | Window | Ladder | Qty | Trades | Net | Stress DD | **N/S** | WR % |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in best_by_sym.iterrows():
        lines.append(
            f"| {r['symbol']} | {r['asset_class']} | {r['window']} | {r['slug']} | {int(r['entry_qty'])} | "
            f"{int(r['trades'])} | ${r['net_usd']:,.0f} | ${r['stress_dd_usd']:,.0f} | **{r['ns']:.2f}** | {r['win_rate']:.1f}% |"
        )

    lines += [
        "",
        "## Top 15 Overall by N/S (trades ≥ 10)",
        "",
        "| Rank | Symbol | Class | Window | Ladder | Trades | Net | Stress DD | **N/S** | WR % |",
        "|---:|---|---|---|---|---:|---:|---:|---:|---:|",
    ]
    for rk, (_, r) in enumerate(df[df["trades"] >= 10].head(15).iterrows(), start=1):
        lines.append(
            f"| {rk} | {r['symbol']} | {r['asset_class']} | {r['window']} | {r['slug']} | "
            f"{int(r['trades'])} | ${r['net_usd']:,.0f} | ${r['stress_dd_usd']:,.0f} | **{r['ns']:.2f}** | {r['win_rate']:.1f}% |"
        )

    (OUT / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    body = "\n".join(lines)
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps({"ok": True, "best_by_class": best_by_class}, indent=2, default=str),
        encoding="utf-8",
    )
    return {"df": df, "best_by_class": best_by_class, "body": body}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)
    email = (args.email or not args.no_email) and not args.no_email

    run_id = begin_run(
        run_class="backtest",
        variant_slug="daily_p75_range_v2b_fx_cfd_metals",
        instrument="FX,CFD,METALS",
        hub_path=str(OUT),
        engine="Engine+PaperBroker(daily_p75_range_v2b)",
    )
    try:
        res = run()
        top = res["df"][res["df"]["trades"] >= 10].iloc[0]
        complete_run(
            run_id,
            net_usd=float(top["net_usd"]),
            meta={"top_book": top["strategy_id"], "top_ns": float(top["ns"]), "best_by_class": res["best_by_class"]},
        )
        if email:
            rid = send_email(
                subject="potions: Daily P75 V2B sizing sweep — FX, CFDs & Metals",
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
