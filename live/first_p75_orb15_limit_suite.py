"""First-P75 + v2b 15m ORB gate (same-direction limit pullback) vs ungated baseline.

For MNQ/NQ/ES/MES on 100d (and optional 300d):
  - baseline: ungated first_p75 stop OCO (best fixed exit from prior suite)
  - orb15_limit: after 09:30–09:45 OR forms + first breakout, arm first
    matching-direction P75 with buy/sell **limit** at the pullback edge
  - orb15_stop: same gate with one-sided stop at the breakout edge of P75

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.first_p75_orb15_limit_suite --email
  python -m live.first_p75_orb15_limit_suite --days 300 --email
"""

from __future__ import annotations

import argparse
import json
import shutil
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import pandas as pd

from .engine import Engine
from .first_p75_oco_data import TICK, load_1m_front_rth
from .mnq_1m_rth_p75_day_charts import attach_st_p75
from .mnq_first_p75_oco_1r_broker import append_dsr_trial, df_to_bars
from .models import StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import POINT_VALUES, Bar as AuditBar, units_from_live_fills
from .replay_realism import hardened_replay_engine_kwargs
from .run_ledger import begin_run, complete_run, fail_run
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
ROOT = REPO / "live" / "state" / "first_p75_orb15_limit"
FEE = 1.50
NY = "America/New_York"

# Exit books to compare (aligned with prior promote / retain tags)
EXITS: List[Dict] = [
    {"tag": "eod_sl05", "exit_mode": "eod", "tp_r": 0.0, "sl_r": 0.5, "qty": 1},
    {"tag": "eod", "exit_mode": "eod", "tp_r": 0.0, "sl_r": 1.0, "qty": 1},
    {"tag": "tp6r_sl05", "exit_mode": "rr", "tp_r": 6.0, "sl_r": 0.5, "qty": 1},
    {"tag": "tp1r", "exit_mode": "rr", "tp_r": 1.0, "sl_r": 1.0, "qty": 1},
]

GATES: List[Dict] = [
    {"gate": "base", "orb_minutes": 0, "entry_mode": "stop_oco"},
    {"gate": "orb15_limit", "orb_minutes": 15, "entry_mode": "limit_pullback"},
    {"gate": "orb15_stop", "orb_minutes": 15, "entry_mode": "stop_one"},
]


def _audit(fills: Path, sid: str, symbol: str, trade_start: str, trade_end: str, bars) -> Dict:
    units = units_from_live_fills(fills, sid)
    pv = float(POINT_VALUES.get(symbol, 2.0))
    kept = []
    for u in units:
        et = pd.Timestamp(u.entry_ts)
        if et.tzinfo is None:
            et = et.tz_localize(NY)
        else:
            et = et.tz_convert(NY)
        day = et.strftime("%Y-%m-%d")
        if trade_start <= day <= trade_end:
            kept.append(u)
    nets = []
    for u in kept:
        long = str(u.direction).lower().startswith("l")
        pts = (float(u.exit_price) - float(u.entry_price)) * (1.0 if long else -1.0)
        nets.append(pts * pv - 2.0 * FEE)
    net = float(sum(nets)) if nets else 0.0
    # simple close equity stress
    eq = 0.0
    peak = 0.0
    dd = 0.0
    for n in nets:
        eq += n
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    stress = float(dd)
    ns = (net / abs(stress)) if abs(stress) > 1e-9 else (99.0 if net > 0 else 0.0)
    wins = sum(1 for n in nets if n > 0)
    return {
        "trades": len(kept),
        "net_usd": net,
        "stress_dd_usd": stress,
        "ns": ns,
        "win_rate": 100.0 * wins / len(kept) if kept else 0.0,
    }


def run_one(
    *,
    symbol: str,
    bars,
    trade_start: str,
    trade_end: str,
    days: int,
    exit_spec: Dict,
    gate: Dict,
    root: Path,
) -> Dict:
    tag = f"{gate['gate']}_{exit_spec['tag']}"
    sid = f"{symbol.lower()}_fp75_{tag}"
    state_root = root / symbol.lower() / "states" / sid
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)
    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    cfg = {
        "timeframe": "1m",
        "atr_len": 14,
        "atr_mult": 3.0,
        "min_legs": 10,
        "qty": int(exit_spec["qty"]),
        "rth_only": True,
        "trade_start_date": trade_start,
        "flatten_rth_end": True,
        "exit_mode": exit_spec["exit_mode"],
        "tp_r": float(exit_spec["tp_r"]),
        "sl_r": float(exit_spec["sl_r"]),
        "orb_minutes": int(gate["orb_minutes"]),
        "orb_end": "09:45",
        "entry_mode": gate["entry_mode"],
    }
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="first_p75_oco_1r",
        version="v1",
        instrument=symbol,
        broker_instrument=symbol,
        account_mode="paper",
        enabled=True,
        timeframes="1m",
        max_contracts=int(exit_spec["qty"]),
        max_open_orders=12,
        config_json=json.dumps(cfg, sort_keys=True),
    )
    store.write_table("strategy_instances", [as_row(inst)])
    trial = append_dsr_trial(f"{symbol} fp75 {tag} {trade_start}→{trade_end}")
    rid = begin_run(
        run_class="broker_like",
        variant_slug=sid,
        instrument=symbol,
        hub_path=str((root / symbol.lower()).relative_to(REPO)),
        engine="Engine+PaperBroker(first_p75_orb15)",
        dsr_trial_id=trial,
        meta={"tag": tag, **gate, **{k: exit_spec[k] for k in ("exit_mode", "tp_r", "sl_r")}},
    )
    try:
        eng_kwargs = hardened_replay_engine_kwargs(slippage_ticks=1.0)
        engine = Engine(
            store=store,
            persist_bars=False,
            persist_health=False,
            tick_size={symbol: TICK[symbol]},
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
        stats = _audit(state_root / "fills.csv", sid, symbol, trade_start, trade_end, bars)
        result = {
            "symbol": symbol,
            "tag": tag,
            "gate": gate["gate"],
            "entry_mode": gate["entry_mode"],
            "exit_tag": exit_spec["tag"],
            "strategy_id": sid,
            "fills_path": str(state_root / "fills.csv"),
            "days": days,
            "trade_start": trade_start,
            "trade_end": trade_end,
            **stats,
        }
        complete_run(
            rid,
            net_usd=stats["net_usd"],
            stress_dd_usd=stats["stress_dd_usd"],
            ns=stats["ns"],
            trades=stats["trades"],
            replay_start=trade_start,
            replay_end=trade_end,
            notes=f"fp75 orb15 {tag}",
        )
        print(
            f"  [{symbol} {tag}] N={stats['trades']} net=${stats['net_usd']:,.0f} "
            f"stress=${stats['stress_dd_usd']:,.0f} N/S={stats['ns']:.2f}",
            flush=True,
        )
        return result
    except Exception as e:
        fail_run(rid, notes=str(e)[:500])
        raise


def run_market(symbol: str, days: int, email: bool, to: str) -> pd.DataFrame:
    h = ROOT / symbol.lower()
    h.mkdir(parents=True, exist_ok=True)
    print(f"\n===== {symbol} {days}d ORB15 =====", flush=True)
    df, sessions = load_1m_front_rth(symbol, 60, days)
    trade_start, trade_end = sessions[0], sessions[-1]
    df = attach_st_p75(df)
    bars = df_to_bars(df, symbol)
    rows = []
    for gate in GATES:
        for ex in EXITS:
            rows.append(
                run_one(
                    symbol=symbol,
                    bars=bars,
                    trade_start=trade_start,
                    trade_end=trade_end,
                    days=days,
                    exit_spec=ex,
                    gate=gate,
                    root=ROOT,
                )
            )
    summary = pd.DataFrame(rows).sort_values("ns", ascending=False).reset_index(drop=True)
    summary.to_csv(h / "summary.csv", index=False)

    # Pairwise: orb15_limit vs base for each exit
    lines = [
        f"# {symbol} first-P75 × 15m ORB gate ({days}d)",
        "",
        f"Window **{trade_start} → {trade_end}**",
        "",
        "Gate: build 09:30–09:45 OR → first breakout → first matching-ST P75 extension.",
        "`orb15_limit` = pullback limit @ P75 edge; `orb15_stop` = one-sided stop; `base` = ungated OCO.",
        "",
        "| Tag | Gate | Entry | N | WR | Net | Stress | N/S |",
        "|---|---|---|---:|---:|---:|---:|---:|",
    ]
    for r in summary.to_dict("records"):
        lines.append(
            f"| `{r['tag']}` | {r['gate']} | {r['entry_mode']} | {r['trades']} | "
            f"{r['win_rate']:.1f}% | ${r['net_usd']:,.0f} | ${r['stress_dd_usd']:,.0f} | **{r['ns']:.2f}** |"
        )
    by = {(r["gate"], r["exit_tag"]): r for r in summary.to_dict("records")}
    lines += [
        "",
        "## Δ vs ungated base (same exit)",
        "",
        "| Exit | base N/S | orb15_limit | Δlimit | orb15_stop | Δstop |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for ex in EXITS:
        b = by.get(("base", ex["tag"]))
        lim = by.get(("orb15_limit", ex["tag"]))
        st = by.get(("orb15_stop", ex["tag"]))
        if not b:
            continue
        lim_ns = lim["ns"] if lim else float("nan")
        st_ns = st["ns"] if st else float("nan")
        dlim = (lim_ns - b["ns"]) if lim else float("nan")
        dst = (st_ns - b["ns"]) if st else float("nan")
        lines.append(
            f"| {ex['tag']} | {b['ns']:.2f} | {lim_ns:.2f} | {dlim:+.2f} | {st_ns:.2f} | {dst:+.2f} |"
        )
    best = summary.iloc[0]
    stance = "helps" if any(
        (by.get(("orb15_limit", ex["tag"])) or {}).get("ns", -999) > (by.get(("base", ex["tag"])) or {}).get("ns", 0)
        for ex in EXITS
    ) else "no lift"
    lines += ["", f"Best overall: `{best['tag']}` N/S **{best['ns']:.2f}** · ORB gate **{stance}**", "", f"Hub: `{h.relative_to(REPO)}`", ""]
    md = "\n".join(lines) + "\n"
    (h / "SUMMARY.md").write_text(md, encoding="utf-8")
    (h / "EMAIL.txt").write_text(md, encoding="utf-8")
    if email:
        send_email(
            subject=f"potions: {symbol} first-P75×ORB15 ({days}d) best {best['tag']} N/S {best['ns']:.2f}",
            body=md,
            to=to,
        )
    print(md, flush=True)
    return summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--markets", default="MNQ,NQ,ES,MES")
    ap.add_argument("--days", type=int, default=100)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)
    ROOT.mkdir(parents=True, exist_ok=True)
    markets = [m.strip().upper() for m in args.markets.split(",") if m.strip()]
    fails = []
    all_sum = []
    for sym in markets:
        try:
            all_sum.append(run_market(sym, args.days, args.email, args.to))
        except Exception:
            err = traceback.format_exc()
            fails.append(sym)
            (ROOT / f"FAILED_{sym}.txt").write_text(err, encoding="utf-8")
            print(err, flush=True)
            if args.email:
                try:
                    send_email(subject=f"potions: {sym} fp75×ORB15 FAILED", body=err[-4000:], to=args.to)
                except Exception:
                    pass
    if all_sum:
        roll = ["# First-P75 × 15m ORB — rollup", ""]
        for sym, s in zip([m for m in markets if m not in fails], all_sum):
            roll.append(f"## {sym}")
            roll.append(f"- Best `{s.iloc[0]['tag']}` N/S **{s.iloc[0]['ns']:.2f}**")
            roll.append("")
        (ROOT / "SUMMARY.md").write_text("\n".join(roll) + "\n", encoding="utf-8")
        if args.email:
            send_email(
                subject=f"potions: first-P75×ORB15 rollup {args.days}d",
                body="\n".join(roll) + f"\nHub: {ROOT}\n",
                to=args.to,
            )
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
