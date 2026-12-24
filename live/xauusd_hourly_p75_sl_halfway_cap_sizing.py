"""XAUUSD hourly P75 retest-limit: halfway SL vs banked far-edge stop.

Sweeps sides both/long/short, per-range caps 0-5, and sizes qty=1 / qty=2.
TP stays 1.0 original R. Known-answer both cap1 stop_r=1.0 qty=1 first.

  python -m live.xauusd_hourly_p75_sl_halfway_cap_sizing --email
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import pandas as pd

from .engine import Engine
from .gbpusd_daily_p75_retest_limit import causality_check
from .hourly_p75_retest_limit_fx_cfd_metals import (
    NY,
    REFRESH_START,
    bars_from_frame,
    load_hourly_frame,
)
from .models import Bar, StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import POINT_VALUES, Bar as AuditBar, audit_units, units_from_live_fills
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .spread_model import SpreadModel
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "xauusd_hourly_p75_sl_halfway_cap_sizing"
BANKED = REPO / "live" / "state" / "hourly_p75_retest_limit_fx_cfd_metals"
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
SYMBOL = "XAUUSD"
TICK = 0.05
FEE = 0.0
POINT_VALUE = float(POINT_VALUES[SYMBOL])
BOOK = "S_0_1_0"
CAPS = [0, 1, 2, 3, 4, 5]
SIDES = ["both", "long", "short"]
QTYS = [1, 2]
KA_TRADES = 874
KA_NET = 174310.6
KA_STRESS = -22957.9
KA_NS = 7.59
DATA_SHA256 = "22e953465b5837200b5dd02ca2779cc9ce63b32c53682f0ad25da5e14b56524a"


def cap_tag(cap: int) -> str:
    return "unlim" if cap <= 0 else f"cap{cap}"


def sid_for(sides: str, cap: int, stop_r: float, qty: int, ka: bool = False) -> str:
    sl = "sl10" if abs(stop_r - 1.0) < 1e-12 else "sl05"
    base = f"xauusd_all_year_{BOOK}_{sides}_{cap_tag(cap)}_{sl}_q{qty}"
    return f"{base}_ka" if ka else base


def _ns(net: float, stress: float) -> float:
    return float(net) / abs(float(stress)) if stress else 0.0


def _unit_net(units, start: str = "", end: str = "") -> Tuple[float, int]:
    start_ts = pd.Timestamp(start, tz=NY) if start else None
    end_ts = pd.Timestamp(end, tz=NY) if end else None
    net = 0.0
    n = 0
    for u in units:
        ts = pd.Timestamp(u.exit_ts)
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC").tz_convert(NY)
        else:
            ts = ts.tz_convert(NY)
        if start_ts is not None and ts < start_ts:
            continue
        if end_ts is not None and ts >= end_ts:
            continue
        net += (u.points * POINT_VALUE) - FEE
        n += 1
    return net, n


def append_dsr_trial() -> str:
    DSR.parent.mkdir(parents=True, exist_ok=True)
    trial_id = f"TRL-XAUUSD-HOURLY-P75-SL05-{pd.Timestamp.utcnow().strftime('%Y%m%d%H%M%S')}"
    row = {
        "trial_id": trial_id,
        "ts": pd.Timestamp.utcnow().isoformat(),
        "family": "hourly_p75_retest_limit",
        "instrument": SYMBOL,
        "hypothesis": (
            "XAUUSD hourly P75 retest-limit S_0_1_0 with SL moved to 0.5 original R "
            "(range midpoint); TP stays 1.0 original R; sides both/long/short; "
            "per-range caps 0-5; qty 1 and risk-matched qty 2; KA both cap1 874 / 174311 / -22958"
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


def mark_dsr_complete(trial_id: str) -> None:
    if not DSR.exists() or not trial_id:
        return
    lines = DSR.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if trial_id in line and line.rstrip().endswith("peek_pending"):
            line = line[: line.rfind("peek_pending")] + "peek_complete"
        out.append(line)
    DSR.write_text("\n".join(out) + "\n", encoding="utf-8")


def run_one(
    sides: str,
    cap: int,
    stop_r: float,
    qty: int,
    bars: List[Bar],
    abars: List[AuditBar],
    source: str,
    sid: str = "",
) -> Dict:
    sid = sid or sid_for(sides, cap, stop_r, qty)
    state_root = OUT / "states" / sid
    metrics_path = state_root / "metrics.json"
    if metrics_path.exists():
        return json.loads(metrics_path.read_text(encoding="utf-8"))

    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)

    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="daily_p75_retest_limit",
        version="v1",
        instrument=SYMBOL,
        broker_instrument=SYMBOL,
        account_mode="paper",
        enabled=True,
        timeframes="1h",
        max_contracts=qty,
        max_open_orders=16,
        config_json=json.dumps(
            {
                "timeframe": "1h",
                "atr_len": 14,
                "atr_mult": 3.0,
                "min_legs": 10,
                "fixed_p75_atr": 0.0,
                "after_march": False,
                "long_only": sides == "long",
                "sides": sides,
                "tp1_qty": 0,
                "tp2_qty": qty,
                "runner_qty": 0,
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
        name=f"{SYMBOL} hourly P75 {sides} {cap_tag(cap)} sl{stop_r:g} q{qty}",
        slug=sid,
        source=fills_path,
        bar_source=Path(source),
        bars=abars,
        units=units,
        instrument=SYMBOL,
        notes=(
            f"Engine+PaperBroker XAUUSD hourly P75 retest-limit; "
            f"{sides} {BOOK} {cap_tag(cap)} stop_r={stop_r:g} qty={qty}"
        ),
        output_root=OUT / "audits" / sid,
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
    stop_exits = 0
    tp_exits = 0
    if fills_path.exists():
        fills = pd.read_csv(fills_path)
        if not fills.empty and "reason" in fills.columns:
            entries = int((fills["reason"] == "entry").sum())
            stop_exits = int((fills["reason"] == "stop").sum())
            tp_exits = int(fills["reason"].isin(["tp2", "tp1", "runner"]).sum())
    row = {
        "strategy_id": sid,
        "symbol": SYMBOL,
        "book": BOOK,
        "sides": sides,
        "cap": cap,
        "cap_tag": cap_tag(cap),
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
        "stop_exits": stop_exits,
        "tp_exits": tp_exits,
        "causality_checked": causal["checked"],
        "causality_violations": causal["violations"],
        "n_bars": len(bars),
        "replay_start": bars[0].ts if bars else "",
        "replay_end": bars[-1].ts if bars else "",
        "source": source,
        "equity_curve_path": str(OUT / "audits" / sid / sid / "equity_curve.csv"),
    }
    metrics_path.write_text(json.dumps(row, indent=2, default=str), encoding="utf-8")
    write_deep_metrics(state_root, row)
    return row


def write_deep_metrics(state_root: Path, row: Dict) -> None:
    (state_root / "metrics.json").write_text(json.dumps(row, indent=2, default=str) + "\n", encoding="utf-8")


def _worker(job: Tuple[str, int, float, int]) -> Dict:
    sides, cap, stop_r, qty = job
    frame, source = load_hourly_frame(SYMBOL)
    bars, abars = bars_from_frame(SYMBOL, frame, source)
    return run_one(sides, cap, stop_r, qty, bars, abars, source)


def job_list() -> List[Tuple[str, int, float, int]]:
    jobs: List[Tuple[str, int, float, int]] = []
    for qty in QTYS:
        for sides in SIDES:
            for cap in CAPS:
                jobs.append((sides, cap, 0.5, qty))
    return jobs


def load_banked() -> pd.DataFrame:
    path = BANKED / "summary.csv"
    df = pd.read_csv(path)
    return df[df["symbol"] == SYMBOL].copy()


def banked_row(banked: pd.DataFrame, sides: str, cap: int) -> Dict:
    sub = banked[(banked["sides"] == sides) & (banked["cap"] == cap)]
    if sub.empty:
        return {}
    r = sub.iloc[0]
    return {
        "strategy_id": r["strategy_id"],
        "trades": int(r["trades"]),
        "net_usd": float(r["net_usd_approx"]),
        "stress_dd_usd": float(r["stress_dd_usd_approx"]),
        "ns": float(r["ns"]),
        "win_rate": float(r["win_rate"]),
        "refresh_net_usd": float(r["refresh_net_quote"]),
    }


def yearly_from_equity(sid: str) -> pd.DataFrame:
    eq_path = OUT / "audits" / sid / sid / "equity_curve.csv"
    if not eq_path.exists():
        return pd.DataFrame()
    eq = pd.read_csv(eq_path)
    if eq.empty:
        return pd.DataFrame()
    ts_col = "ts" if "ts" in eq.columns else eq.columns[0]
    eq["ts"] = pd.to_datetime(eq[ts_col], utc=True, errors="coerce")
    eq = eq.dropna(subset=["ts"]).sort_values("ts")
    eq["year"] = eq["ts"].dt.tz_convert(NY).dt.year
    close_col = "close_equity_usd" if "close_equity_usd" in eq.columns else None
    stress_col = "intrabar_stress_equity_usd" if "intrabar_stress_equity_usd" in eq.columns else close_col
    if close_col is None:
        return pd.DataFrame()
    rows = []
    for year, g in eq.groupby("year"):
        close = pd.to_numeric(g[close_col], errors="coerce")
        stress = pd.to_numeric(g[stress_col], errors="coerce")
        net = float(close.iloc[-1] - close.iloc[0]) if len(close) else 0.0
        peak = stress.cummax()
        dd = float((stress - peak).min()) if len(stress) else 0.0
        rows.append(
            {
                "year": int(year),
                "net_usd": net,
                "stress_dd_usd": dd,
                "ns": _ns(net, dd),
            }
        )
    return pd.DataFrame(rows)


def write_yearly_boards(df: pd.DataFrame) -> None:
    ydir = OUT / "yearly"
    ydir.mkdir(parents=True, exist_ok=True)
    both = df[(df["sides"] == "both") & (df["entry_qty"] == 1) & (df["stop_r"] == 0.5)]
    for _, r in both.sort_values("cap").iterrows():
        y = yearly_from_equity(str(r["strategy_id"]))
        if y.empty:
            continue
        y.to_csv(ydir / f"{r['strategy_id']}.csv", index=False)
        lines = [
            f"# {r['strategy_id']} — year-by-year",
            "",
            "Close-equity year net and year-local intrabar stress DD from the Engine audit tape.",
            "",
            "| year | net | stress | N/S |",
            "|---:|---:|---:|---:|",
        ]
        for _, yr in y.iterrows():
            lines.append(
                f"| {int(yr['year'])} | ${yr['net_usd']:,.0f} | ${yr['stress_dd_usd']:,.0f} | {yr['ns']:.2f} |"
            )
        (ydir / f"{r['strategy_id']}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def fmt_money(x: float) -> str:
    return f"${x:,.0f}"


def write_reports(df: pd.DataFrame, ka: Dict, trial_id: str, banked: pd.DataFrame) -> str:
    df = df.sort_values(["entry_qty", "sides", "cap"]).reset_index(drop=True)
    df.to_csv(OUT / "summary.csv", index=False)
    both_q1 = df[(df["sides"] == "both") & (df["entry_qty"] == 1)]
    best = df.sort_values(["ns", "net_usd"], ascending=False).iloc[0]
    banked_best = banked.sort_values(["ns", "net_usd_approx"], ascending=False).iloc[0]
    lines = [
        "# XAUUSD hourly P75 — halfway SL vs far-edge stop",
        "",
        "Engine+PaperBroker on completed hourly bars. Causal expanding P75 (`min_legs=10`).",
        "Breakout = hourly close outside the range. Entry = resting limit at the broken edge.",
        "Banked SL = opposite range end (`stop_r = 1.0`). Candidate SL = range midpoint (`stop_r = 0.5`).",
        "Book `S_0_1_0` (TP 1.0 original R). Original R is fill-to-far-edge. New P75 range cancels and flattens on the next bar.",
        f"DSR `{trial_id}`. Refresh split `{REFRESH_START}`. Data SHA256 `{DATA_SHA256}`.",
        "Preflight: `README.md`. Research only. No demo change.",
        "",
        "## Known answer (banked 1.0R both cap1)",
        "",
        (
            f"- Replayed `{ka['strategy_id']}`: trades {int(ka['trades'])} | "
            f"net {fmt_money(ka['net_usd'])} | stress {fmt_money(ka['stress_dd_usd'])} | "
            f"**N/S {ka['ns']:.2f}** | causality viol {int(ka['causality_violations'])}"
        ),
        f"- Banked both cap1 remains {KA_TRADES} trades, $174,311 / −$22,958 / N/S 7.59.",
        "",
        "## Both-side cap board (`qty=1`)",
        "",
        "| Cap | SL | Trades | Net | Stress DD | **N/S** | WR % | Refresh net | Δ N/S vs 1.0R |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for cap in CAPS:
        b = banked_row(banked, "both", cap)
        if b:
            lines.append(
                f"| {cap_tag(cap)} | 1.0R | {b['trades']} | {fmt_money(b['net_usd'])} | "
                f"{fmt_money(b['stress_dd_usd'])} | **{b['ns']:.2f}** | {b['win_rate']:.1f}% | "
                f"{fmt_money(b['refresh_net_usd'])} | — |"
            )
        sub = both_q1[both_q1["cap"] == cap]
        if not sub.empty:
            r = sub.iloc[0]
            delta = float(r["ns"]) - float(b["ns"]) if b else 0.0
            lines.append(
                f"| {cap_tag(cap)} | 0.5R | {int(r['trades'])} | {fmt_money(r['net_usd'])} | "
                f"{fmt_money(r['stress_dd_usd'])} | **{r['ns']:.2f}** | {r['win_rate']:.1f}% | "
                f"{fmt_money(r['refresh_net_usd'])} | {delta:+.2f} |"
            )
    lines += [
        "",
        "## Full 0.5R sweep",
        "",
        "| Qty | Sides | Cap | Trades | Net | Stress DD | **N/S** | WR % | Refresh net | Stop exits | TP exits | Viol |",
        "|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in df.iterrows():
        lines.append(
            f"| {int(r['entry_qty'])} | {r['sides']} | {r['cap_tag']} | {int(r['trades'])} | "
            f"{fmt_money(r['net_usd'])} | {fmt_money(r['stress_dd_usd'])} | **{r['ns']:.2f}** | "
            f"{r['win_rate']:.1f}% | {fmt_money(r['refresh_net_usd'])} | {int(r['stop_exits'])} | "
            f"{int(r['tp_exits'])} | {int(r['causality_violations'])} |"
        )

    lines += [
        "",
        "## Sizing: 1 unit vs risk-matched 2 units",
        "",
        "Halfway stop distance is about half the banked stop, so `qty=2` restores about the banked dollar risk per full stop.",
        "N/S is scale-invariant when fee is 0. Dollar net and stress should be about 2× the `qty=1` tape if fills are otherwise identical.",
        "",
        "| Sides | Cap | qty1 net | qty1 stress | qty1 N/S | qty2 net | qty2 stress | qty2 N/S | qty2 / qty1 net |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    q1 = df[df["entry_qty"] == 1]
    q2 = df[df["entry_qty"] == 2]
    for sides in SIDES:
        for cap in CAPS:
            a = q1[(q1["sides"] == sides) & (q1["cap"] == cap)]
            b = q2[(q2["sides"] == sides) & (q2["cap"] == cap)]
            if a.empty or b.empty:
                continue
            ra, rb = a.iloc[0], b.iloc[0]
            ratio = float(rb["net_usd"]) / float(ra["net_usd"]) if float(ra["net_usd"]) else 0.0
            lines.append(
                f"| {sides} | {cap_tag(cap)} | {fmt_money(ra['net_usd'])} | {fmt_money(ra['stress_dd_usd'])} | "
                f"{ra['ns']:.2f} | {fmt_money(rb['net_usd'])} | {fmt_money(rb['stress_dd_usd'])} | "
                f"{rb['ns']:.2f} | {ratio:.2f} |"
            )

    lines += [
        "",
        "## Stress-matched dollars vs banked 1.0R",
        "",
        "Each 0.5R `qty=1` book is scaled so `|stress DD|` equals the matched banked 1.0R `|stress DD|`.",
        "Scaled net = 0.5R N/S × banked `|stress|`. This is the dollar view of the N/S comparison.",
        "",
        "| Sides | Cap | Banked 1.0R net | 0.5R native net | 0.5R stress-matched net | Δ matched net |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for sides in SIDES:
        for cap in CAPS:
            b = banked_row(banked, sides, cap)
            sub = q1[(q1["sides"] == sides) & (q1["cap"] == cap)]
            if not b or sub.empty:
                continue
            r = sub.iloc[0]
            matched = float(r["ns"]) * abs(float(b["stress_dd_usd"]))
            delta = matched - float(b["net_usd"])
            lines.append(
                f"| {sides} | {cap_tag(cap)} | {fmt_money(b['net_usd'])} | {fmt_money(r['net_usd'])} | "
                f"{fmt_money(matched)} | {delta:+,.0f} |"
            )

    both_q1_best = both_q1.sort_values(["ns", "net_usd"], ascending=False).iloc[0] if len(both_q1) else None
    cap1 = both_q1[both_q1["cap"] == 1]
    cap1_row = cap1.iloc[0] if not cap1.empty else None
    stance = "research only"
    if cap1_row is not None:
        banked_cap1 = banked_row(banked, "both", 1)
        if float(cap1_row["ns"]) > float(banked_cap1["ns"]) and float(cap1_row["refresh_net_usd"]) > 0:
            stance = "research only / halfway SL improved both cap1 N/S on this pass, not promoted"
        elif float(cap1_row["net_usd"]) > 0 and float(cap1_row["ns"]) > 1:
            stance = "research only / halfway SL remains interesting on both cap1 but did not beat the banked 1.0R N/S"
        else:
            stance = "research only / halfway SL did not keep both cap1 interesting"
    lines += [
        "",
        "## Stance",
        "",
        f"{stance}.",
        (
            f"Best 0.5R book: `{best['strategy_id']}` {int(best['trades'])} trades, "
            f"{fmt_money(best['net_usd'])} / {fmt_money(best['stress_dd_usd'])} / N/S {best['ns']:.2f}."
        ),
        (
            f"Banked best remains `{banked_best['strategy_id']}` "
            f"{int(banked_best['trades'])} trades, "
            f"{fmt_money(float(banked_best['net_usd_approx']))} / "
            f"{fmt_money(float(banked_best['stress_dd_usd_approx']))} / N/S {float(banked_best['ns']):.2f}."
        ),
    ]
    if both_q1_best is not None:
        lines.append(
            f"Best both-side 0.5R `qty=1` book: `{both_q1_best['strategy_id']}` "
            f"N/S {both_q1_best['ns']:.2f}."
        )
    lines += [
        "Banked XAUUSD hourly P75 both cap1 1.0R remains the hourly gold lead unless a later pass promotes otherwise.",
        f"Hub: `{OUT.relative_to(REPO)}/`.",
        "",
    ]
    body = "\n".join(lines)
    (OUT / "SUMMARY.md").write_text(body, encoding="utf-8")
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    causal_bad = int((df["causality_violations"] > 0).sum()) if len(df) else 0
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps(
            {
                "ok": True,
                "trial_id": trial_id,
                "n_rows": int(len(df)),
                "best": best.to_dict(),
                "ka": ka,
                "causality_violations_books": causal_bad,
                "stance": stance,
            },
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    return body


def log_row(row: Dict, trial_id: str, progress: Path) -> None:
    line = (
        f"{row['strategy_id']}: trades={row['trades']} net={row['net_usd']:.0f} "
        f"ns={row['ns']:.2f} viol={row['causality_violations']}"
    )
    print(line, flush=True)
    with progress.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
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
        notes="XAUUSD hourly P75 halfway SL cap/sizing",
        meta={
            "sides": row["sides"],
            "cap": row["cap"],
            "stop_r": row["stop_r"],
            "qty": row["entry_qty"],
            "book": row["book"],
        },
        equity_curve_path=row.get("equity_curve_path"),
    )


def run(workers: int, trial_id: str) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    frame, source = load_hourly_frame(SYMBOL)
    bars, abars = bars_from_frame(SYMBOL, frame, source)
    coverage = {
        "n_bars": int(len(frame)),
        "start": str(frame.index[0]) if len(frame) else "",
        "end": str(frame.index[-1]) if len(frame) else "",
        "source": source,
        "sha256": DATA_SHA256,
    }
    (OUT / "coverage.json").write_text(json.dumps(coverage, indent=2) + "\n", encoding="utf-8")
    print(
        f"coverage {SYMBOL}: bars={coverage['n_bars']} {coverage['start']} -> {coverage['end']}",
        flush=True,
    )
    ka = run_one("both", 1, 1.0, 1, bars, abars, source, sid=sid_for("both", 1, 1.0, 1, ka=True))
    print(
        f"{ka['strategy_id']}: trades={ka['trades']} net={ka['net_usd']:.0f} "
        f"ns={ka['ns']:.2f} viol={ka['causality_violations']}",
        flush=True,
    )
    if (
        int(ka["trades"]) != KA_TRADES
        or abs(float(ka["net_usd"]) - KA_NET) > 1.0
        or abs(float(ka["stress_dd_usd"]) - KA_STRESS) > 1.0
        or int(ka["causality_violations"]) != 0
    ):
        raise RuntimeError(
            "known answer failed: trades=%s net=%s stress=%s viol=%s"
            % (ka["trades"], ka["net_usd"], ka["stress_dd_usd"], ka["causality_violations"])
        )

    jobs = job_list()
    rows: List[Dict] = []
    progress = OUT / "PROGRESS.log"
    if workers <= 1:
        for job in jobs:
            row = run_one(job[0], job[1], job[2], job[3], bars, abars, source)
            rows.append(row)
            log_row(row, trial_id, progress)
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_worker, job): job for job in jobs}
            for fut in as_completed(futs):
                row = fut.result()
                rows.append(row)
                log_row(row, trial_id, progress)
    df = pd.DataFrame(rows)
    write_yearly_boards(df)
    banked = load_banked()
    body = write_reports(df, ka, trial_id, banked)
    return {"df": df, "ka": ka, "body": body, "trial_id": trial_id, "coverage": coverage}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    ap.add_argument("--workers", type=int, default=3)
    args = ap.parse_args(argv)
    email = not args.no_email

    OUT.mkdir(parents=True, exist_ok=True)
    trial_path = OUT / "trial_id.txt"
    if trial_path.exists():
        trial_id = trial_path.read_text(encoding="utf-8").strip()
    else:
        trial_id = append_dsr_trial()
        trial_path.write_text(trial_id + "\n", encoding="utf-8")
    (OUT / "run_manifest.json").write_text(
        json.dumps(
            {
                "trial_id": trial_id,
                "plugin": "daily_p75_retest_limit",
                "timeframe": "1h",
                "symbol": SYMBOL,
                "book": BOOK,
                "sides": SIDES,
                "caps": CAPS,
                "qtys": QTYS,
                "stop_r_candidate": 0.5,
                "stop_r_banked": 1.0,
                "refresh_start": REFRESH_START,
                "data_sha256": DATA_SHA256,
                "preflight": str((OUT / "README.md").relative_to(REPO)),
                "ka": {
                    "trades": KA_TRADES,
                    "net_usd": KA_NET,
                    "stress_dd_usd": KA_STRESS,
                    "ns": KA_NS,
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    run_id = begin_run(
        run_class="sweep",
        variant_slug="xauusd_hourly_p75_sl_halfway_cap_sizing",
        instrument=SYMBOL,
        hub_path=str(OUT),
        engine="Engine+PaperBroker(daily_p75_retest_limit@1h)",
        dsr_trial_id=trial_id,
    )
    try:
        res = run(max(1, int(args.workers)), trial_id)
        df = res["df"]
        best = df.sort_values(["ns", "net_usd"], ascending=False).iloc[0]
        complete_run(
            run_id,
            net_usd=float(best["net_usd"]),
            stress_dd_usd=float(best["stress_dd_usd"]),
            close_mtm_dd_usd=float(best["closed_dd_usd"]),
            ns=float(best["ns"]),
            trades=int(best["trades"]),
            meta={"best": best["strategy_id"], "n_books": int(len(df)), "dsr_trial_id": trial_id},
        )
        mark_dsr_complete(trial_id)
        if email:
            rid = send_email(
                subject="potions: XAUUSD hourly P75 halfway SL cap/sizing sweep complete",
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
                subject="potions: XAUUSD hourly P75 halfway SL cap/sizing sweep FAILED",
                body=err[-4000:],
                to=args.to,
            )
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
