"""Engine+PaperBroker: MNQ 1m RTH first-P75 OCO ±1R (last N sessions).

Wait for the first same-day P75 candle → OCO stops on the range boundaries →
SL at the opposing boundary, TP at the grey ±1R lines (high+R / low−R).

  PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src \\
    python -m live.mnq_first_p75_oco_1r_broker --days 100 --email
"""

from __future__ import annotations

import argparse
import json
import shutil
import traceback
from pathlib import Path
from typing import Dict, List, Sequence

import pandas as pd

from .engine import Engine
from .models import Bar, StrategyInstance, as_row
from .mnq_1m_rth_p75_day_charts import load_mnq_1m_front_rth
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import Bar as AuditBar, audit_units, units_from_live_fills
from .replay_realism import hardened_replay_engine_kwargs
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "mnq_first_p75_oco_1r_broker"
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
TICK = 0.25
FEE = 1.50
NY = "America/New_York"


def df_to_bars(df: pd.DataFrame, instrument: str = "MNQ") -> List[Bar]:
    bars: List[Bar] = []
    for _, r in df.iterrows():
        ts = pd.Timestamp(r["ts"])
        if ts.tzinfo is None:
            ts = ts.tz_localize(NY)
        else:
            ts = ts.tz_convert(NY)
        bars.append(
            Bar(
                instrument=instrument,
                timeframe="1m",
                ts=ts.isoformat(),
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                close=float(r["close"]),
                volume=float(r.get("volume", 0.0) or 0.0),
                complete=True,
                source="mnq_1m_rth_front",
            )
        )
        # Synthetic 16:00 bar so RTH-end market flatten (live_after_ts=15:59) can fill.
        if ts.hour == 15 and ts.minute == 59:
            end = ts + pd.Timedelta(minutes=1)
            px = float(r["close"])
            bars.append(
                Bar(
                    instrument=instrument,
                    timeframe="1m",
                    ts=end.isoformat(),
                    open=px,
                    high=px,
                    low=px,
                    close=px,
                    volume=0.0,
                    complete=True,
                    source="rth_end_fill_bar",
                )
            )
    return bars


def append_dsr_trial(note: str) -> str:
    DSR.parent.mkdir(parents=True, exist_ok=True)
    trial_id = f"TRL-MNQ-P75OCO1R-{pd.Timestamp.utcnow().strftime('%Y%m%d%H%M%S')}"
    row = {
        "trial_id": trial_id,
        "ts": pd.Timestamp.utcnow().isoformat(),
        "family": "first_p75_oco_1r",
        "instrument": "MNQ",
        "hypothesis": note,
        "status": "peek_pending",
    }
    try:
        old = pd.read_csv(DSR) if DSR.exists() and DSR.stat().st_size > 0 else pd.DataFrame()
        # Drop comment-only stub rows
        if not old.empty and str(old.columns[0]).startswith("#"):
            old = pd.DataFrame()
    except Exception:
        old = pd.DataFrame()
    new = pd.concat([old, pd.DataFrame([row])], ignore_index=True)
    new.to_csv(DSR, index=False)
    return trial_id


def run_replay(days: int, warmup_days: int) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    print("Loading MNQ 1m front-month RTH …", flush=True)
    df, chart_sessions = load_mnq_1m_front_rth(warmup_days=warmup_days, chart_days=days)
    trade_start = chart_sessions[0]
    trade_end = chart_sessions[-1]
    print(
        f"  bars={len(df):,}  sessions warmup+chart  trade_window={trade_start}→{trade_end}",
        flush=True,
    )

    trial_id = append_dsr_trial(
        f"MNQ 1m RTH first-P75 OCO ±1R Engine+PaperBroker last {days} sessions {trade_start}→{trade_end}"
    )
    print(f"  DSR trial {trial_id} (pre-peek)", flush=True)

    sid = "mnq_first_p75_oco_1r"
    state_root = OUT / "states" / sid
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)

    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="first_p75_oco_1r",
        version="v1",
        instrument="MNQ",
        broker_instrument="MNQ",
        account_mode="paper",
        enabled=True,
        timeframes="1m",
        max_contracts=1,
        max_open_orders=8,
        config_json=json.dumps(
            {
                "timeframe": "1m",
                "atr_len": 14,
                "atr_mult": 3.0,
                "min_legs": 10,
                "qty": 1,
                "rth_only": True,
                "trade_start_date": trade_start,
                "flatten_rth_end": True,
                "exit_mode": "rr",
                "tp_r": 1.0,
            },
            sort_keys=True,
        ),
    )
    store.write_table("strategy_instances", [as_row(inst)])

    run_id = begin_run(
        run_class="broker_like",
        variant_slug=sid,
        instrument="MNQ",
        hub_path="live/state/mnq_first_p75_oco_1r_broker",
        engine="Engine+PaperBroker(first_p75_oco_1r)",
        dsr_trial_id=trial_id,
        meta={"days": days, "trade_start": trade_start, "trade_end": trade_end},
    )

    eng_kwargs = hardened_replay_engine_kwargs(slippage_ticks=1.0)
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        tick_size={"MNQ": TICK},
        notification_sink=NullNotificationSink(),
        verification_provider=QuietPaperVerificationProvider(),
        emit_order_alerts=False,
        broker_log_events=False,
        broker_persist_modifications=False,
        **eng_kwargs,
    )

    bars = df_to_bars(df, "MNQ")
    print(f"  feeding {len(bars):,} bars through Engine …", flush=True)
    n_err = 0
    for i, b in enumerate(bars, start=1):
        engine.process_bar(b)
        if i % 10000 == 0:
            print(f"    {i:,}/{len(bars):,}", flush=True)
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    store.flush_tables()

    alerts = state_root / "alerts.csv"
    if alerts.exists():
        adf = pd.read_csv(alerts)
        col = "kind" if "kind" in adf.columns else ("alert_type" if "alert_type" in adf.columns else None)
        if col:
            n_err = int(adf[col].astype(str).str.contains("engine_error").sum())

    fills_path = state_root / "fills.csv"
    audit_bars = [AuditBar(ts=b.ts, open=b.open, high=b.high, low=b.low, close=b.close) for b in bars]
    units = units_from_live_fills(fills_path, sid)
    # Restrict to campaigns whose entry falls inside the chart window
    if units:
        kept = []
        for u in units:
            et = pd.Timestamp(getattr(u, "entry_ts", None) or getattr(u, "entry_time", None) or "")
            if et.tzinfo is None:
                try:
                    et = et.tz_localize(NY)
                except Exception:
                    pass
            else:
                et = et.tz_convert(NY)
            day = et.strftime("%Y-%m-%d") if pd.notna(et) else ""
            if day >= trade_start and day <= trade_end:
                kept.append(u)
        units = kept

    audit = audit_units(
        name="MNQ 1m RTH first-P75 OCO ±1R",
        slug=sid,
        source=fills_path,
        bar_source=str(REPO / "mnq/raw/mnq_1m_latest.csv"),
        bars=audit_bars,
        units=units,
        instrument="MNQ",
        notes=(
            f"Engine+PaperBroker; first same-day P75 → OCO @ [L,H]; "
            f"SL opposing boundary; TP grey ±1R; RTH flatten; window {trade_start}→{trade_end}"
        ),
        output_root=OUT / "audits" / sid,
        fee_per_unit=FEE,
    )
    stress = float(audit.intrabar_mtm_dd_usd)
    ns = float(audit.net_usd) / abs(stress) if stress else 0.0
    wr = 100.0 * audit.win_units / audit.units if audit.units else 0.0

    # Fills summary by reason
    fill_reason = {}
    if fills_path.exists():
        fdf = pd.read_csv(fills_path)
        if "reason" in fdf.columns:
            fill_reason = fdf["reason"].astype(str).value_counts().to_dict()

    result = {
        "strategy_id": sid,
        "trade_start": trade_start,
        "trade_end": trade_end,
        "days": days,
        "engine_errors": n_err,
        "trades": int(audit.trades),
        "units": int(audit.units),
        "win_rate": wr,
        "net_usd": float(audit.net_usd),
        "closed_dd_usd": float(audit.close_mtm_dd_usd),
        "stress_dd_usd": stress,
        "ns": ns,
        "max_open_units": int(audit.max_open_units),
        "fill_reasons": fill_reason,
        "state_root": str(state_root),
        "dsr_trial_id": trial_id,
        "run_id": run_id,
    }
    pd.DataFrame([{k: v for k, v in result.items() if k != "fill_reasons"}]).to_csv(
        OUT / "summary.csv", index=False
    )
    (OUT / "fill_reasons.json").write_text(json.dumps(fill_reason, indent=2), encoding="utf-8")

    complete_run(
        run_id,
        net_usd=result["net_usd"],
        stress_dd_usd=result["stress_dd_usd"],
        close_mtm_dd_usd=result["closed_dd_usd"],
        ns=result["ns"],
        trades=result["trades"],
        units=result["units"],
        replay_start=trade_start,
        replay_end=trade_end,
    )
    return result


def write_summary(result: Dict) -> str:
    lines = [
        "# MNQ 1m RTH — First P75 OCO ±1R (Engine + PaperBroker)",
        "",
        f"- Window: **{result['trade_start']} → {result['trade_end']}** ({result['days']} RTH sessions)",
        "- Rule: wait for first same-day P75 candle → OCO buy-stop @ high / sell-stop @ low",
        "- On fill: SL = opposing boundary; TP = grey ±1R (`high+R` / `low−R`)",
        "- Realism: `slippage_ticks=1`, hardened spread model, directional adverse path, $1.50/side",
        "- RTH flatten at 15:59 if still open; resting entry OCO cancelled at session end",
        f"- Engine errors: **{result['engine_errors']}**",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Trades / units | {result['trades']} / {result['units']} |",
        f"| Win rate | {result['win_rate']:.1f}% |",
        f"| Net | ${result['net_usd']:,.2f} |",
        f"| Close MTM DD | ${result['closed_dd_usd']:,.2f} |",
        f"| Intrabar stress DD | ${result['stress_dd_usd']:,.2f} |",
        f"| Net / Stress | **{result['ns']:.2f}** |",
        "",
        "## Fill reasons",
        "",
        "```",
        json.dumps(result.get("fill_reasons") or {}, indent=2),
        "```",
        "",
        f"- State: `{result['state_root']}`",
        f"- Audit: `live/state/mnq_first_p75_oco_1r_broker/audits/{result['strategy_id']}/`",
        f"- DSR: `{result['dsr_trial_id']}`",
        "",
        "## Stance",
        "",
        "_Research only — 100-session sample, 1m first-P75 OCO. Do not promote from this pass alone._",
        "",
    ]
    text = "\n".join(lines)
    (OUT / "SUMMARY.md").write_text(text, encoding="utf-8")
    return text


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=100)
    ap.add_argument("--warmup-days", type=int, default=60)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)

    try:
        result = run_replay(args.days, args.warmup_days)
        summary = write_summary(result)
        body = (
            f"MNQ 1m RTH first-P75 OCO ±1R — Engine+PaperBroker\n\n"
            f"Window: {result['trade_start']} → {result['trade_end']} ({result['days']} days)\n"
            f"Trades/units: {result['trades']} / {result['units']}\n"
            f"Win rate: {result['win_rate']:.1f}%\n"
            f"Net: ${result['net_usd']:,.2f}\n"
            f"Stress DD: ${result['stress_dd_usd']:,.2f}\n"
            f"N/S: {result['ns']:.2f}\n"
            f"Engine errors: {result['engine_errors']}\n\n"
            f"Rule: first P75 [L,H] → OCO stops; SL opposing boundary; TP grey ±1R; RTH flatten.\n"
            f"Hub: {OUT}\n"
            f"SUMMARY: {OUT / 'SUMMARY.md'}\n"
            f"DSR: {result['dsr_trial_id']}\n"
            f"Stance: research only.\n"
        )
        (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
        print(summary, flush=True)
        if args.email:
            send_email(
                subject=(
                    f"potions: MNQ first-P75 OCO ±1R — "
                    f"N/S {result['ns']:.2f} net ${result['net_usd']:,.0f}"
                ),
                body=body,
                to=args.to,
            )
            print("Emailed summary", flush=True)
        return 0
    except Exception:
        err = traceback.format_exc()
        (OUT / "FAILED.txt").write_text(err, encoding="utf-8")
        try:
            send_email(
                subject="potions: MNQ first-P75 OCO ±1R FAILED",
                body=err[-4000:],
                to=args.to if args.email else "tshepok13@gmail.com",
            )
        except Exception:
            pass
        print(err, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
