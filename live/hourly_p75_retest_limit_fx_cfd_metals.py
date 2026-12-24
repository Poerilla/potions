"""Hourly P75 retest-limit sweep on FX, CFDs, and metals.

Completed hourly close outside the causal P75 range, rest a limit at the
broken edge, SL at the opposite end. Book S_0_1_0. Sides long, then both,
then short. Per-range caps unlimited and 1-5.

  python -m live.hourly_p75_retest_limit_fx_cfd_metals --email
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
from .models import Bar, StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import POINT_VALUES, Bar as AuditBar, audit_units, units_from_live_fills
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .spread_model import SpreadModel
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "hourly_p75_retest_limit_fx_cfd_metals"
CACHE = REPO / "live" / "state" / "_cache" / "bars"
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
NY = "America/New_York"
REFRESH_START = "2024-01-01"
JPY_USD = 110.0
BOOK = ("S_0_1_0", 0, 1, 0)
CAPS = [0, 1, 2, 3, 4, 5]
SIDES = ["long", "both", "short"]

# symbol, asset_class, tick, fee, quote
UNIVERSE: List[Tuple[str, str, float, float, str]] = [
    ("GBPUSD", "fx", 0.0001, 0.0, "USD"),
    ("EURUSD", "fx", 0.0001, 0.0, "USD"),
    ("USDJPY", "fx", 0.01, 0.0, "JPY"),
    ("AUDJPY", "fx", 0.01, 0.0, "JPY"),
    ("6J", "fx", 0.0000005, 1.50, "USD"),
    ("NAS100", "cfd", 0.25, 0.0, "USD"),
    ("SPX500", "cfd", 0.25, 0.0, "USD"),
    ("US30", "cfd", 1.0, 0.0, "USD"),
    ("XAUUSD", "metal", 0.05, 0.0, "USD"),
    ("XAGUSD", "metal", 0.005, 0.0, "USD"),
]
UNIVERSE_MAP = {row[0]: row for row in UNIVERSE}


def _to_ny_index(ts: pd.Series) -> pd.DatetimeIndex:
    parsed = pd.to_datetime(ts, utc=True, errors="coerce")
    return pd.DatetimeIndex(parsed).tz_convert(NY)


def _clean_ohlc(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    for col in ("open", "high", "low", "close", "volume"):
        if col not in out.columns:
            out[col] = 0.0
        out[col] = pd.to_numeric(out[col], errors="coerce")
    out = out.dropna(subset=["open", "high", "low", "close"])
    ok = (
        (out["open"] > 0)
        & (out["high"] > 0)
        & (out["low"] > 0)
        & (out["close"] > 0)
        & (out["high"] >= out["low"])
    )
    return out.loc[ok, ["open", "high", "low", "close", "volume"]]


def _frame_from_csv(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    if "ts_event" in df.columns:
        df["ts"] = _to_ny_index(df["ts_event"])
    elif "ts" in df.columns:
        df["ts"] = _to_ny_index(df["ts"])
    else:
        raise ValueError(f"no timestamp column in {path}")
    df = df.dropna(subset=["ts"]).sort_values("ts").drop_duplicates(subset=["ts"], keep="last")
    df = df.set_index("ts")
    return _clean_ohlc(df)


def _frame_from_parquet(path: Path) -> pd.DataFrame:
    df = pd.read_parquet(path)
    df["ts"] = pd.to_datetime(df["ts"])
    if df["ts"].dt.tz is None:
        df["ts"] = df["ts"].dt.tz_localize(NY, ambiguous="NaT", nonexistent="shift_forward")
    else:
        df["ts"] = df["ts"].dt.tz_convert(NY)
    df = df.dropna(subset=["ts"]).sort_values("ts").drop_duplicates(subset=["ts"], keep="last")
    df = df.set_index("ts")
    return _clean_ohlc(df)


def _resample_1m_to_1h(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    df["ts"] = _to_ny_index(df["ts_event"])
    df = df.dropna(subset=["ts"]).sort_values("ts")
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"]).set_index("ts")
    hourly = df.resample("1h", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    )
    hourly = hourly.dropna(subset=["open", "high", "low", "close"])
    return _clean_ohlc(hourly)


def load_hourly_frame(symbol: str) -> Tuple[pd.DataFrame, str]:
    if symbol == "EURUSD":
        path = CACHE / "eurusd_1h.parquet"
        return _frame_from_parquet(path), str(path)
    if symbol == "SPX500":
        path = CACHE / "spx500_1h.parquet"
        return _frame_from_parquet(path), str(path)
    if symbol == "6J":
        cached = CACHE / "6j_1h.parquet"
        src = REPO / "fx" / "6j_1m.csv"
        if cached.exists() and cached.stat().st_mtime >= src.stat().st_mtime:
            return _frame_from_parquet(cached), str(cached)
        frame = _resample_1m_to_1h(src)
        cached.parent.mkdir(parents=True, exist_ok=True)
        dump = frame.reset_index().rename(columns={"index": "ts"})
        dump.to_parquet(cached, index=False)
        return frame, str(src)
    path = REPO / "fx" / f"{symbol.lower()}_1h.csv"
    return _frame_from_csv(path), str(path)


def bars_from_frame(symbol: str, frame: pd.DataFrame, source: str) -> Tuple[List[Bar], List[AuditBar]]:
    bars: List[Bar] = []
    for ts, row in frame.iterrows():
        bars.append(
            Bar(
                instrument=symbol,
                timeframe="1h",
                ts=pd.Timestamp(ts).isoformat(),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row.get("volume", 0.0) or 0.0),
                complete=True,
                source=source,
            )
        )
    abars = [AuditBar(ts=b.ts, open=b.open, high=b.high, low=b.low, close=b.close) for b in bars]
    return bars, abars


def append_dsr_trial() -> str:
    DSR.parent.mkdir(parents=True, exist_ok=True)
    trial_id = f"TRL-HOURLY-P75-RETEST-{pd.Timestamp.utcnow().strftime('%Y%m%d%H%M%S')}"
    row = {
        "trial_id": trial_id,
        "ts": pd.Timestamp.utcnow().isoformat(),
        "family": "hourly_p75_retest_limit",
        "instrument": "FX_CFD_METALS",
        "hypothesis": (
            "Hourly P75 retest-limit: completed 1h close outside causal P75 range, "
            "rest limit at broken edge, SL opposite end, book S_0_1_0, sides long/both/short, "
            "per-range caps 0-5, all_year, universe GBPUSD EURUSD USDJPY AUDJPY 6J NAS100 "
            "SPX500 US30 XAUUSD XAGUSD"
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


def _unit_net(units, point_value: float, fee: float, start: str = "", end: str = "") -> Tuple[float, int]:
    net = 0.0
    n = 0
    start_ts = pd.Timestamp(start).tz_localize(NY) if start else None
    end_ts = pd.Timestamp(end).tz_localize(NY) if end else None
    for u in units:
        ts = pd.Timestamp(u.entry_ts)
        if ts.tzinfo is None:
            ts = ts.tz_localize(NY)
        else:
            ts = ts.tz_convert(NY)
        if start_ts is not None and ts < start_ts:
            continue
        if end_ts is not None and ts >= end_ts:
            continue
        net += (u.points * point_value) - fee
        n += 1
    return net, n


def sid_for(symbol: str, sides: str, cap: int) -> str:
    cap_tag = "unlim" if cap <= 0 else f"cap{cap}"
    return f"{symbol.lower()}_all_year_{BOOK[0]}_{sides}_{cap_tag}"


def run_one(symbol: str, sides: str, cap: int, bars: List[Bar], abars: List[AuditBar], source: str) -> Dict:
    _sym, asset_class, tick, fee, quote = UNIVERSE_MAP[symbol]
    slug, q1, q2, q3 = BOOK
    cap_tag = "unlim" if cap <= 0 else f"cap{cap}"
    sid = sid_for(symbol, sides, cap)
    state_root = OUT / "states" / sid
    metrics_path = state_root / "metrics.json"
    if metrics_path.exists():
        return json.loads(metrics_path.read_text(encoding="utf-8"))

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
        instrument=symbol,
        broker_instrument=symbol,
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
                "tp1_qty": q1,
                "tp2_qty": q2,
                "runner_qty": q3,
                "tp1_r": 0.5,
                "tp2_r": 1.0,
                "runner_r": 3.0,
                "max_trades_per_range": cap,
                "stop_r": 1.0,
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
        tick_size=tick,
    )
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        slippage_ticks=1.0,
        spread_model=spread,
        directional_adverse_path=True,
        tick_size={symbol: tick},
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
        name=f"{symbol} hourly P75 retest {sides} {cap_tag}",
        slug=sid,
        source=fills_path,
        bar_source=Path(source),
        bars=abars,
        units=units,
        instrument=symbol,
        notes=f"Engine+PaperBroker hourly P75 retest-limit; {sides} {slug} {cap_tag}",
        output_root=OUT / "audits" / sid,
        fee_per_unit=fee,
    )
    point_value = float(POINT_VALUES[symbol])
    stress = float(audit.intrabar_mtm_dd_usd)
    ns = _ns(float(audit.net_usd), stress)
    wr = 100.0 * audit.win_units / audit.units if audit.units else 0.0
    full_net, full_units = _unit_net(units, point_value, fee)
    refresh_net, refresh_units = _unit_net(units, point_value, fee, start=REFRESH_START)
    hist_net, hist_units = _unit_net(units, point_value, fee, end=REFRESH_START)
    causal = causality_check(state_root)
    entries = 0
    if fills_path.exists():
        fills = pd.read_csv(fills_path)
        if not fills.empty and "reason" in fills.columns:
            entries = int((fills["reason"] == "entry").sum())
    fx = JPY_USD if quote == "JPY" else 1.0
    row = {
        "strategy_id": sid,
        "symbol": symbol,
        "asset_class": asset_class,
        "quote": quote,
        "window": "all_year",
        "book": slug,
        "sides": sides,
        "cap": cap,
        "cap_tag": cap_tag,
        "entry_qty": qty,
        "trades": entries,
        "units": int(audit.units),
        "win_rate": wr,
        "net_quote": float(audit.net_usd),
        "closed_dd_quote": float(audit.close_mtm_dd_usd),
        "stress_dd_quote": stress,
        "net_usd_approx": float(audit.net_usd) / fx,
        "stress_dd_usd_approx": stress / fx,
        "ns": ns,
        "hist_net_quote": hist_net,
        "hist_units": hist_units,
        "refresh_net_quote": refresh_net,
        "refresh_units": refresh_units,
        "full_unit_net_quote": full_net,
        "full_units": full_units,
        "causality_checked": causal["checked"],
        "causality_violations": causal["violations"],
        "n_bars": len(bars),
        "replay_start": bars[0].ts if bars else "",
        "replay_end": bars[-1].ts if bars else "",
        "source": source,
        "equity_curve_path": str(OUT / "audits" / sid / sid / "equity_curve.csv"),
    }
    metrics_path.write_text(json.dumps(row, indent=2, default=str), encoding="utf-8")
    return row


def _worker(job: Tuple[str, str, int]) -> Dict:
    symbol, sides, cap = job
    frame, source = load_hourly_frame(symbol)
    bars, abars = bars_from_frame(symbol, frame, source)
    return run_one(symbol, sides, cap, bars, abars, source)


def job_list(symbols: Sequence[str], sides: Sequence[str], caps: Sequence[int]) -> List[Tuple[str, str, int]]:
    jobs: List[Tuple[str, str, int]] = []
    for symbol in symbols:
        for side in sides:
            for cap in caps:
                jobs.append((symbol, side, cap))
    return jobs


def cap_recommendation(df: pd.DataFrame, symbol: str, sides: str) -> str:
    sub = df[(df["symbol"] == symbol) & (df["sides"] == sides)].copy()
    if sub.empty:
        return f"{symbol} {sides}: no rows"
    unlim = sub[sub["cap"] == 0]
    if unlim.empty:
        return f"{symbol} {sides}: missing unlimited book"
    base_ns = float(unlim.iloc[0]["ns"])
    best = sub.sort_values(["ns", "net_quote"], ascending=False).iloc[0]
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
        f"{symbol} {sides}: unlimited N/S {base_ns:.2f} ({int(unlim.iloc[0]['trades'])} trades); "
        f"best {best['cap_tag']} N/S {float(best['ns']):.2f} ({int(best['trades'])} trades); "
        f"smallest cap within 10% of unlimited: {chosen['cap_tag']}"
    )


def _fmt_money(value: float, quote: str) -> str:
    if quote == "JPY":
        return f"¥{value:,.0f}"
    return f"${value:,.0f}"


def write_reports(df: pd.DataFrame, trial_id: str, coverage: Dict[str, Dict]) -> str:
    df = df.sort_values(["symbol", "sides", "cap"]).reset_index(drop=True)
    df.to_csv(OUT / "summary.csv", index=False)
    causal_bad = int(df["causality_violations"].sum())
    interesting = df[(df["net_quote"] > 0) & (df["ns"] > 1) & (df["trades"] >= 10)]
    stance = "research only / reject for promotion"
    if len(interesting):
        stance = "research only / interesting but not promoted"

    lines = [
        "# Hourly P75 retest-limit — FX, CFDs, metals",
        "",
        "Engine+PaperBroker on completed hourly bars. Causal expanding P75 (`min_legs=10`).",
        "Breakout = hourly close outside the range. Entry = resting limit at the broken edge.",
        "SL = opposite range end. Book `S_0_1_0` (1 unit, TP 1.0R). New P75 range cancels and flattens on the next bar.",
        f"DSR `{trial_id}`. Refresh split `{REFRESH_START}`. Causality fill-after-`live_after_ts` violations: {causal_bad}.",
        "JPY nets are native quote units. N/S is scale-invariant. USD approx uses 110 JPY/USD and is diagnostic only.",
        "",
        "## Coverage",
        "",
        "| Symbol | Bars | Start | End | Source |",
        "|---|---:|---|---|---|",
    ]
    for symbol, meta in coverage.items():
        lines.append(
            f"| {symbol} | {meta['n_bars']} | {meta['start']} | {meta['end']} | `{meta['source']}` |"
        )

    lines += [
        "",
        "## Best row per instrument (trades ≥ 10)",
        "",
        "| Symbol | Class | Sides | Cap | Trades | Net | Stress DD | **N/S** | WR % | Refresh net |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for symbol, *_rest in UNIVERSE:
        sub = df[(df["symbol"] == symbol) & (df["trades"] >= 10)]
        if sub.empty:
            sub = df[df["symbol"] == symbol]
        if sub.empty:
            continue
        best = sub.sort_values(["ns", "net_quote"], ascending=False).iloc[0]
        q = str(best["quote"])
        lines.append(
            f"| {best['symbol']} | {best['asset_class']} | {best['sides']} | {best['cap_tag']} | "
            f"{int(best['trades'])} | {_fmt_money(best['net_quote'], q)} | "
            f"{_fmt_money(best['stress_dd_quote'], q)} | **{best['ns']:.2f}** | "
            f"{best['win_rate']:.1f}% | {_fmt_money(best['refresh_net_quote'], q)} |"
        )

    lines += [
        "",
        "## GBPUSD first pass",
        "",
        "| Sides | Cap | Trades | Net | Stress DD | **N/S** | WR % | Refresh net | Causality viol |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    gbp = df[df["symbol"] == "GBPUSD"].sort_values(["sides", "cap"])
    for _, r in gbp.iterrows():
        lines.append(
            f"| {r['sides']} | {r['cap_tag']} | {int(r['trades'])} | {_fmt_money(r['net_quote'], 'USD')} | "
            f"{_fmt_money(r['stress_dd_quote'], 'USD')} | **{r['ns']:.2f}** | {r['win_rate']:.1f}% | "
            f"{_fmt_money(r['refresh_net_quote'], 'USD')} | {int(r['causality_violations'])} |"
        )

    lines += [
        "",
        "## Full sweep",
        "",
        "| Symbol | Sides | Cap | Trades | Net | Stress DD | **N/S** | WR % | Refresh net | Viol |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in df.sort_values(["asset_class", "symbol", "sides", "cap"]).iterrows():
        q = str(r["quote"])
        lines.append(
            f"| {r['symbol']} | {r['sides']} | {r['cap_tag']} | {int(r['trades'])} | "
            f"{_fmt_money(r['net_quote'], q)} | {_fmt_money(r['stress_dd_quote'], q)} | "
            f"**{r['ns']:.2f}** | {r['win_rate']:.1f}% | {_fmt_money(r['refresh_net_quote'], q)} | "
            f"{int(r['causality_violations'])} |"
        )

    lines += ["", "## Cap recommendation", ""]
    recs = [cap_recommendation(df, symbol, sides) for symbol, *_ in UNIVERSE for sides in SIDES]
    lines.extend(f"- {x}" for x in recs if not x.endswith("no rows"))

    if len(interesting):
        top = interesting.sort_values(["ns", "net_usd_approx"], ascending=False).head(10)
        lines += [
            "",
            "## Interesting rows (net > 0, N/S > 1, trades ≥ 10)",
            "",
            "| Symbol | Sides | Cap | Trades | N/S | Refresh net |",
            "|---|---|---|---:|---:|---:|",
        ]
        for _, r in top.iterrows():
            lines.append(
                f"| {r['symbol']} | {r['sides']} | {r['cap_tag']} | {int(r['trades'])} | "
                f"**{r['ns']:.2f}** | {_fmt_money(r['refresh_net_quote'], str(r['quote']))} |"
            )

    lines += [
        "",
        "## Stance",
        "",
        f"{stance}. Banked daily P75 books remain the reference P75 family unless an hourly retest row clearly dominates.",
        "Hub: `live/state/hourly_p75_retest_limit_fx_cfd_metals/`.",
        "",
    ]
    body = "\n".join(lines)
    (OUT / "SUMMARY.md").write_text(body, encoding="utf-8")
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    best = df.sort_values(["ns", "net_usd_approx"], ascending=False).iloc[0] if len(df) else None
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps(
            {
                "ok": True,
                "trial_id": trial_id,
                "n_rows": int(len(df)),
                "best": None if best is None else best.to_dict(),
                "causality_violations": causal_bad,
                "stance": stance,
            },
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    return body


def coverage_snapshot(symbols: Sequence[str]) -> Dict[str, Dict]:
    out: Dict[str, Dict] = {}
    for symbol in symbols:
        frame, source = load_hourly_frame(symbol)
        out[symbol] = {
            "n_bars": int(len(frame)),
            "start": str(frame.index[0]) if len(frame) else "",
            "end": str(frame.index[-1]) if len(frame) else "",
            "source": source,
        }
        print(
            f"coverage {symbol}: bars={out[symbol]['n_bars']} "
            f"{out[symbol]['start']} -> {out[symbol]['end']}",
            flush=True,
        )
    return out


def run(
    symbols: Sequence[str],
    sides: Sequence[str],
    caps: Sequence[int],
    workers: int,
    trial_id: str,
) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    coverage = coverage_snapshot(symbols)
    (OUT / "coverage.json").write_text(json.dumps(coverage, indent=2), encoding="utf-8")
    jobs = job_list(symbols, sides, caps)
    rows: List[Dict] = []
    progress = OUT / "PROGRESS.log"
    if workers <= 1:
        for job in jobs:
            row = _worker(job)
            rows.append(row)
            _log_row(row, trial_id, progress)
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_worker, job): job for job in jobs}
            for fut in as_completed(futs):
                row = fut.result()
                rows.append(row)
                _log_row(row, trial_id, progress)
    df = pd.DataFrame(rows)
    body = write_reports(df, trial_id, coverage)
    return {"df": df, "body": body, "trial_id": trial_id, "coverage": coverage}


def _log_row(row: Dict, trial_id: str, progress: Path) -> None:
    line = (
        f"{row['strategy_id']}: trades={row['trades']} net={row['net_quote']:.0f} "
        f"ns={row['ns']:.2f} viol={row['causality_violations']}"
    )
    print(line, flush=True)
    with progress.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    log_run(
        run_class="broker_like",
        variant_slug=row["strategy_id"],
        instrument=row["symbol"],
        hub_path=str(OUT / "states" / row["strategy_id"]),
        net_usd=row["net_usd_approx"],
        stress_dd_usd=row["stress_dd_usd_approx"],
        close_mtm_dd_usd=row["closed_dd_quote"] / (JPY_USD if row["quote"] == "JPY" else 1.0),
        ns=row["ns"],
        trades=row["trades"],
        dsr_trial_id=trial_id,
        notes="hourly P75 retest-limit",
        meta={
            "sides": row["sides"],
            "cap": row["cap"],
            "quote": row["quote"],
            "net_quote": row["net_quote"],
            "book": row["book"],
        },
        equity_curve_path=row.get("equity_curve_path"),
    )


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


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    ap.add_argument("--markets", default="", help="Comma-separated symbols; default = full universe")
    ap.add_argument("--sides", default="", help="Comma-separated sides; default = long,both,short")
    ap.add_argument("--caps", default="", help="Comma-separated caps; default = 0,1,2,3,4,5")
    ap.add_argument("--workers", type=int, default=3)
    args = ap.parse_args(argv)
    email = not args.no_email

    symbols = [s.strip().upper() for s in args.markets.split(",") if s.strip()] or [r[0] for r in UNIVERSE]
    sides = [s.strip().lower() for s in args.sides.split(",") if s.strip()] or list(SIDES)
    caps = [int(x) for x in args.caps.split(",") if x.strip()] if args.caps else list(CAPS)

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
                "book": BOOK[0],
                "sides": sides,
                "caps": caps,
                "symbols": symbols,
                "refresh_start": REFRESH_START,
                "preflight": "live/state/hourly_p75_retest_limit_fx_cfd_metals/README.md",
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    run_id = begin_run(
        run_class="sweep",
        variant_slug="hourly_p75_retest_limit_fx_cfd_metals",
        instrument="FX_CFD_METALS",
        hub_path=str(OUT),
        engine="Engine+PaperBroker(daily_p75_retest_limit@1h)",
        dsr_trial_id=trial_id,
    )
    try:
        res = run(symbols, sides, caps, max(1, int(args.workers)), trial_id)
        df = res["df"]
        best = df.sort_values(["ns", "net_usd_approx"], ascending=False).iloc[0]
        complete_run(
            run_id,
            net_usd=float(best["net_usd_approx"]),
            stress_dd_usd=float(best["stress_dd_usd_approx"]),
            ns=float(best["ns"]),
            trades=int(best["trades"]),
            meta={"best": best["strategy_id"], "n_books": int(len(df)), "dsr_trial_id": trial_id},
        )
        mark_dsr_complete(trial_id)
        if email:
            rid = send_email(
                subject="potions: hourly P75 retest-limit FX/CFD/metals sweep complete",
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
                subject="potions: hourly P75 retest-limit FX/CFD/metals sweep FAILED",
                body=err[-4000:],
                to=args.to,
            )
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
