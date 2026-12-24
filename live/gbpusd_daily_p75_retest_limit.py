"""GBPUSD daily P75 retest-limit Engine+PaperBroker sweep.

Breakout of the causal daily P75 range, rest a limit at the broken edge,
SL at the opposite end. Family ladder 0.5R / 1.0R / 3.0R. New P75 ranges
cancel working orders and flatten. Sweeps books and per-range trade caps.

  python -m live.gbpusd_daily_p75_retest_limit --email
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import pandas as pd

from .engine import Engine
from .models import Bar, StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import Bar as AuditBar, audit_units, units_from_live_fills
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .spread_model import SpreadModel
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "gbpusd_daily_p75_retest_limit"
CSV_PATH = REPO / "fx" / "gbpusd_daily.csv"
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
TICK = 0.0001
FEE = 0.0
POINT_VALUE = 100_000.0
REFRESH_START = "2024-01-01"
SYMBOL = "GBPUSD"

# slug, tp1, tp2, runner
BOOKS: List[Tuple[str, int, int, int]] = [
    ("S_0_1_0", 0, 1, 0),
    ("S_1_0_0", 1, 0, 0),
    ("S_0_0_1", 0, 0, 1),
    ("S_0_1_1", 0, 1, 1),
    ("S_1_0_1", 1, 0, 1),
]
CAPS = [0, 1, 2, 3, 4, 5]
WINDOWS = [("all_year", False), ("apr_dec", True)]


def load_bars() -> Tuple[List[Bar], List[AuditBar], int]:
    df = pd.read_csv(CSV_PATH)
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").drop_duplicates(subset=["date"], keep="last")
    skipped = 0
    bars: List[Bar] = []
    for _, r in df.iterrows():
        o, h, l, c = float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])
        if h <= 0 or l <= 0 or h < l:
            skipped += 1
            continue
        ts = pd.Timestamp(r["date"]).tz_localize("America/New_York").isoformat()
        bars.append(
            Bar(
                instrument=SYMBOL,
                timeframe="1d",
                ts=ts,
                open=o,
                high=h,
                low=l,
                close=c,
                volume=float(r.get("volume", 0.0) or 0.0),
                complete=True,
                source=str(CSV_PATH),
            )
        )
    abars = [AuditBar(ts=b.ts, open=b.open, high=b.high, low=b.low, close=b.close) for b in bars]
    return bars, abars, skipped


def append_dsr_trial() -> str:
    DSR.parent.mkdir(parents=True, exist_ok=True)
    trial_id = f"TRL-GBPUSD-P75-RETEST-{pd.Timestamp.utcnow().strftime('%Y%m%d%H%M%S')}"
    row = {
        "trial_id": trial_id,
        "ts": pd.Timestamp.utcnow().isoformat(),
        "family": "daily_p75_retest_limit",
        "instrument": "GBPUSD",
        "hypothesis": (
            "GBPUSD daily P75 retest-limit close breakout then buy limit at range high "
            "SL at range low 0.5/1.0/3.0R ladder flatten on new range books "
            "S_0_1_0/S_1_0_0/S_0_0_1/S_0_1_1/S_1_0_1 per-range caps 0-5 all_year+apr_dec"
        ),
        "status": "peek_pending",
    }
    new_file = (not DSR.exists()) or DSR.stat().st_size == 0
    with DSR.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=["trial_id", "ts", "family", "instrument", "hypothesis", "status"],
            quoting=csv.QUOTE_MINIMAL,
        )
        if new_file:
            writer.writeheader()
        writer.writerow(row)
    return trial_id


def _ns(net: float, stress: float) -> float:
    return float(net) / abs(float(stress)) if stress else 0.0


def _unit_net(units, start: str = "", end: str = "") -> Tuple[float, int]:
    net = 0.0
    n = 0
    start_ts = pd.Timestamp(start).tz_localize("America/New_York") if start else None
    end_ts = pd.Timestamp(end).tz_localize("America/New_York") if end else None
    for u in units:
        ts = pd.Timestamp(u.entry_ts)
        if ts.tzinfo is None:
            ts = ts.tz_localize("America/New_York")
        else:
            ts = ts.tz_convert("America/New_York")
        if start_ts is not None and ts < start_ts:
            continue
        if end_ts is not None and ts >= end_ts:
            continue
        net += (u.points * POINT_VALUE) - FEE
        n += 1
    return net, n


def causality_check(state_root: Path) -> Dict[str, int]:
    fills_path = state_root / "fills.csv"
    orders_path = state_root / "orders.csv"
    violations = 0
    checked = 0
    if not fills_path.exists() or not orders_path.exists():
        return {"checked": 0, "violations": 0}
    fills = pd.read_csv(fills_path)
    orders = pd.read_csv(orders_path)
    if fills.empty or orders.empty:
        return {"checked": 0, "violations": 0}
    live_after = {}
    if "intent_id" in orders.columns and "live_after_ts" in orders.columns:
        for _, r in orders.iterrows():
            live_after[str(r.get("intent_id") or "")] = str(r.get("live_after_ts") or "")
    for _, f in fills.iterrows():
        intent_id = str(f.get("intent_id") or "")
        lat = live_after.get(intent_id, "")
        if not lat:
            continue
        checked += 1
        fill_ts = pd.Timestamp(f["ts"])
        after_ts = pd.Timestamp(lat)
        if fill_ts <= after_ts:
            violations += 1
    return {"checked": checked, "violations": violations}


def run_one(
    window: str,
    after_march: bool,
    book: Tuple[str, int, int, int],
    cap: int,
    bars: List[Bar],
    abars: List[AuditBar],
    sides: str = "long",
    sid: str = "",
    out_root: Optional[Path] = None,
    stop_r: float = 1.0,
) -> Dict:
    slug, q1, q2, q3 = book
    cap_tag = "unlim" if cap <= 0 else f"cap{cap}"
    sides = str(sides or "long").strip().lower()
    if not sid:
        sid = f"gbpusd_{window}_{slug}_{cap_tag}"
        if sides != "long":
            sid = f"{sid}_{sides}"
    dest = Path(out_root) if out_root is not None else OUT
    state_root = dest / "states" / sid
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)

    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    qty = max(1, q1 + q2 + q3)
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="daily_p75_retest_limit",
        version="v1",
        instrument=SYMBOL,
        broker_instrument=SYMBOL,
        account_mode="paper",
        enabled=True,
        timeframes="1d",
        max_contracts=qty,
        max_open_orders=16,
        config_json=json.dumps(
            {
                "timeframe": "1d",
                "atr_len": 14,
                "atr_mult": 3.0,
                "min_legs": 10,
                "fixed_p75_atr": 0.0,
                "after_march": after_march,
                "long_only": sides == "long",
                "sides": sides,
                "tp1_qty": q1,
                "tp2_qty": q2,
                "runner_qty": q3,
                "tp1_r": 0.5,
                "tp2_r": 1.0,
                "runner_r": 3.0,
                "max_trades_per_range": cap,
                "stop_r": float(stop_r),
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
        tick_size=TICK,
    )
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        slippage_ticks=1.0,
        spread_model=spread,
        directional_adverse_path=True,
        tick_size={SYMBOL: TICK},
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
    last = bars[-1]
    units = units_from_live_fills(
        fills_path,
        sid,
        mark_open_ts=last.ts,
        mark_open_price=last.close,
    )
    audit = audit_units(
        name=f"GBPUSD {window} {slug} {cap_tag}",
        slug=sid,
        source=fills_path,
        bar_source=CSV_PATH,
        bars=abars,
        units=units,
        instrument=SYMBOL,
        notes=f"Engine+PaperBroker daily P75 retest-limit; {window} {slug} {cap_tag}",
        output_root=dest / "audits" / sid,
        fee_per_unit=FEE,
    )
    stress = float(audit.intrabar_mtm_dd_usd)
    ns = _ns(float(audit.net_usd), stress)
    wr = 100.0 * audit.win_units / audit.units if audit.units else 0.0
    full_net, full_units = _unit_net(units)
    refresh_net, refresh_units = _unit_net(units, start=REFRESH_START)
    hist_net, hist_units = _unit_net(units, end=REFRESH_START)
    causal = causality_check(state_root)
    entries = 0
    if fills_path.exists():
        fills = pd.read_csv(fills_path)
        if not fills.empty and "reason" in fills.columns:
            entries = int((fills["reason"] == "entry").sum())
    return {
        "strategy_id": sid,
        "window": window,
        "book": slug,
        "cap": cap,
        "cap_tag": cap_tag,
        "sides": sides,
        "stop_r": float(stop_r),
        "entry_qty": qty,
        "trades": entries,
        "units": int(audit.units),
        "win_rate": wr,
        "net_usd": float(audit.net_usd),
        "closed_dd_usd": float(audit.close_mtm_dd_usd),
        "stress_dd_usd": stress,
        "ns": ns,
        "hist_net_usd": hist_net,
        "hist_units": hist_units,
        "refresh_net_usd": refresh_net,
        "refresh_units": refresh_units,
        "full_unit_net_usd": full_net,
        "full_units": full_units,
        "causality_checked": causal["checked"],
        "causality_violations": causal["violations"],
        "equity_curve_path": str(dest / "audits" / sid / sid / "equity_curve.csv"),
    }


def cap_recommendation(df: pd.DataFrame, window: str, book: str) -> str:
    sub = df[(df["window"] == window) & (df["book"] == book)].copy()
    if sub.empty:
        return "no rows"
    unlim = sub[sub["cap"] == 0]
    if unlim.empty:
        return "missing unlimited book"
    base_ns = float(unlim.iloc[0]["ns"])
    best = sub.sort_values(["ns", "net_usd"], ascending=False).iloc[0]
    chosen = unlim.iloc[0]
    for cap in [1, 2, 3, 4, 5]:
        row = sub[sub["cap"] == cap]
        if row.empty:
            continue
        ns = float(row.iloc[0]["ns"])
        if base_ns > 0 and ns >= 0.9 * base_ns:
            chosen = row.iloc[0]
            break
        if base_ns <= 0 and ns > float(chosen["ns"]):
            chosen = row.iloc[0]
    return (
        f"{window} {book}: unlimited N/S {base_ns:.2f} ({int(unlim.iloc[0]['trades'])} trades); "
        f"best {best['cap_tag']} N/S {float(best['ns']):.2f} ({int(best['trades'])} trades); "
        f"smallest cap within 10% of unlimited: {chosen['cap_tag']}"
    )


def write_reports(df: pd.DataFrame, skipped: int, trial_id: str) -> str:
    df = df.sort_values(["window", "book", "cap"]).reset_index(drop=True)
    df.to_csv(OUT / "summary.csv", index=False)
    headline = df[(df["window"] == "all_year") & (df["book"] == "S_0_1_0") & (df["cap"] == 0)]
    best = df.sort_values(["ns", "net_usd"], ascending=False).iloc[0]
    causal_bad = int(df["causality_violations"].sum())
    recs = [cap_recommendation(df, w, b) for w, _ in WINDOWS for b, *_ in BOOKS]

    lines = [
        "# GBPUSD daily P75 retest-limit",
        "",
        "Engine+PaperBroker. Causal expanding P75 (`min_legs=10`). Long-only.",
        "Breakout = daily close above range high. Entry = resting buy limit at range high.",
        "SL = range low. Ladder TP1 0.5R / TP2 1.0R / runner 3.0R. Runner SL to BE when TP1 is hit.",
        "New P75 range cancels working orders and flattens on the next bar.",
        f"Skipped corrupt OHLC rows: {skipped}. DSR `{trial_id}`. Refresh split `{REFRESH_START}`.",
        f"Causality fill-after-`live_after_ts` violations: {causal_bad}.",
        "",
        "## Headline 1R book (`all_year S_0_1_0`, unlimited)",
        "",
    ]
    if len(headline):
        h = headline.iloc[0]
        lines.append(
            f"- Trades {int(h['trades'])} | net ${h['net_usd']:,.0f} | stress ${h['stress_dd_usd']:,.0f} | "
            f"**N/S {h['ns']:.2f}** | WR {h['win_rate']:.1f}% | refresh net ${h['refresh_net_usd']:,.0f} "
            f"({int(h['refresh_units'])} units)"
        )
    lines += [
        "",
        f"## Best row by N/S: `{best['strategy_id']}`",
        "",
        f"- Trades {int(best['trades'])} | net ${best['net_usd']:,.0f} | stress ${best['stress_dd_usd']:,.0f} | "
        f"**N/S {best['ns']:.2f}** | WR {best['win_rate']:.1f}%",
        "",
        "## Unlimited books",
        "",
        "| Window | Book | Trades | Net | Stress DD | **N/S** | WR % | Refresh net | Causality viol |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    unlim = df[df["cap"] == 0].sort_values("ns", ascending=False)
    for _, r in unlim.iterrows():
        lines.append(
            f"| {r['window']} | {r['book']} | {int(r['trades'])} | ${r['net_usd']:,.0f} | "
            f"${r['stress_dd_usd']:,.0f} | **{r['ns']:.2f}** | {r['win_rate']:.1f}% | "
            f"${r['refresh_net_usd']:,.0f} | {int(r['causality_violations'])} |"
        )
    lines += [
        "",
        "## Trade-cap sweep",
        "",
        "| Window | Book | Cap | Trades | Net | Stress DD | **N/S** | WR % |",
        "|---|---|---|---:|---:|---:|---:|---:|",
    ]
    for _, r in df.sort_values(["window", "book", "cap"]).iterrows():
        lines.append(
            f"| {r['window']} | {r['book']} | {r['cap_tag']} | {int(r['trades'])} | "
            f"${r['net_usd']:,.0f} | ${r['stress_dd_usd']:,.0f} | **{r['ns']:.2f}** | {r['win_rate']:.1f}% |"
        )
    lines += ["", "## Cap recommendation", ""]
    lines.extend(f"- {x}" for x in recs)
    interesting = df[(df["net_usd"] > 0) & (df["ns"] > 1) & (df["trades"] >= 10)]
    stance = "research only / reject for promotion"
    if len(interesting):
        stance = "research only / interesting but not promoted"
    lines += [
        "",
        "## Stance",
        "",
        f"{stance}. Banked close-entry GBPUSD daily P75 `apr_dec S_0_1_0` remains the reference FX P75 book.",
        "Hub: `live/state/gbpusd_daily_p75_retest_limit/`.",
        "",
    ]
    body = "\n".join(lines)
    (OUT / "SUMMARY.md").write_text(body, encoding="utf-8")
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps(
            {
                "ok": True,
                "trial_id": trial_id,
                "best": best.to_dict(),
                "headline": headline.iloc[0].to_dict() if len(headline) else {},
                "causality_violations": causal_bad,
                "stance": stance,
            },
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    return body


def run() -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    trial_id = append_dsr_trial()
    (OUT / "run_manifest.json").write_text(
        json.dumps(
            {
                "trial_id": trial_id,
                "instrument": SYMBOL,
                "plugin": "daily_p75_retest_limit",
                "refresh_start": REFRESH_START,
                "books": [b[0] for b in BOOKS],
                "caps": CAPS,
                "windows": [w for w, _ in WINDOWS],
                "preflight": "live/state/gbpusd_daily_p75_retest_limit/README.md",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    bars, abars, skipped = load_bars()
    rows: List[Dict] = []
    # Baseline first: all_year S_0_1_0 unlimited
    ordered = []
    ordered.append(("all_year", False, BOOKS[0], 0))
    for window, am in WINDOWS:
        for book in BOOKS:
            for cap in CAPS:
                item = (window, am, book, cap)
                if item not in ordered:
                    ordered.append(item)
    for window, am, book, cap in ordered:
        row = run_one(window, am, book, cap, bars, abars)
        rows.append(row)
        print(
            f"{row['strategy_id']}: trades={row['trades']} net={row['net_usd']:.0f} "
            f"ns={row['ns']:.2f} viol={row['causality_violations']}",
            flush=True,
        )
        log_run(
            run_class="broker_like",
            variant_slug=row["strategy_id"],
            instrument=SYMBOL,
            hub_path=str(OUT / "states" / row["strategy_id"]),
            net_usd=row["net_usd"],
            stress_dd_usd=row["stress_dd_usd"],
            close_mtm_dd_usd=row["closed_dd_usd"],
            ns=row["ns"],
            trades=row["trades"],
            dsr_trial_id=trial_id,
            notes="GBPUSD daily P75 retest-limit",
            meta={"window": row["window"], "book": row["book"], "cap": row["cap"]},
        )
    df = pd.DataFrame(rows)
    body = write_reports(df, skipped, trial_id)
    return {"df": df, "body": body, "trial_id": trial_id, "skipped": skipped}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)
    email = not args.no_email

    run_id = begin_run(
        run_class="sweep",
        variant_slug="gbpusd_daily_p75_retest_limit",
        instrument=SYMBOL,
        hub_path=str(OUT),
        engine="Engine+PaperBroker(daily_p75_retest_limit)",
    )
    try:
        res = run()
        best = res["df"].sort_values(["ns", "net_usd"], ascending=False).iloc[0]
        complete_run(
            run_id,
            net_usd=float(best["net_usd"]),
            stress_dd_usd=float(best["stress_dd_usd"]),
            close_mtm_dd_usd=float(best["closed_dd_usd"]),
            ns=float(best["ns"]),
            trades=int(best["trades"]),
            meta={"best": best["strategy_id"], "n_books": int(len(res["df"])), "dsr_trial_id": res["trial_id"]},
        )
        if email:
            rid = send_email(
                subject="potions: GBPUSD daily P75 retest-limit sweep complete",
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
        try:
            send_email(
                subject="potions: GBPUSD daily P75 retest-limit sweep FAILED",
                body=err[-4000:],
                to=args.to,
            )
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
