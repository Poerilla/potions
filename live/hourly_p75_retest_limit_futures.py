"""Hourly P75 retest-limit sweep on exchange-traded futures.

Completed hourly close outside the causal P75 range, rest a limit at the
broken edge, SL at the opposite end. Book S_0_1_0. Sides long, then both,
then short. Per-range caps unlimited and 1-5.

  python -m live.hourly_p75_retest_limit_futures --email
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
    _clean_ohlc,
    _frame_from_parquet,
    _ns,
    _to_ny_index,
    bars_from_frame,
)
from .models import StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import POINT_VALUES, Bar as AuditBar, audit_units, units_from_live_fills
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .spread_model import SpreadModel
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "hourly_p75_retest_limit_futures"
CACHE = REPO / "live" / "state" / "_cache" / "bars"
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
NY = "America/New_York"
REFRESH_START = "2024-01-01"
BOOK = ("S_0_1_0", 0, 1, 0)
CAPS = [0, 1, 2, 3, 4, 5]
SIDES = ["long", "both", "short"]
FEE = 1.50
CACHE_BUILD = "prior_day_front_v1"

# symbol, tick, 1m source, min plausible outright price
UNIVERSE: List[Tuple[str, float, Path, float]] = [
    ("NQ", 0.25, REPO / "nq" / "raw" / "nq_front_1m_20100606_20261114.csv", 1000.0),
    ("MNQ", 0.25, REPO / "mnq" / "raw" / "mnq_1m_latest.csv", 1000.0),
    ("ES", 0.25, REPO / "es" / "raw" / "es_front_1m_20100606_20261124.csv", 500.0),
    ("MES", 0.25, REPO / "mes" / "raw" / "mes_front_1m_20190505_20261124.csv", 500.0),
    ("YM", 1.0, REPO / "ym" / "raw" / "ym_front_1m_latest.csv", 5000.0),
    ("MYM", 1.0, REPO / "mym" / "raw" / "mym_front_1m_latest.csv", 5000.0),
]
UNIVERSE_MAP = {row[0]: row for row in UNIVERSE}


def _read_1m(path: Path) -> pd.DataFrame:
    header = pd.read_csv(path, nrows=0).columns
    cols = ["ts_event", "open", "high", "low", "close", "volume"]
    if "symbol" in header:
        cols.append("symbol")
    return pd.read_csv(path, usecols=cols)


def _needs_prior_day_front(df: pd.DataFrame) -> bool:
    if "symbol" not in df.columns:
        return False
    symbols = df["symbol"].astype(str)
    return bool(symbols.str.contains("-", na=False).any() or df["ts_event"].duplicated().any())


def _globex_trade_date(ts: pd.DatetimeIndex) -> pd.Index:
    # CME equity-index session: 18:00 NY belongs to the next trade date.
    trade = ts.normalize() + pd.to_timedelta((ts.hour >= 18).astype("int64"), unit="D")
    return pd.Index(trade.date)


def _select_prior_day_front(df: pd.DataFrame) -> pd.DataFrame:
    """Keep one outright per minute using the prior Globex session's volume leader."""
    work = df.copy()
    work["symbol"] = work["symbol"].astype(str)
    work = work.loc[~work["symbol"].str.contains("-", na=False)].copy()
    work = (
        work.groupby(["symbol", "ts"], as_index=False)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
        )
    )
    work["trade_date"] = _globex_trade_date(pd.DatetimeIndex(work["ts"]))
    leaders = (
        work.groupby(["trade_date", "symbol"], as_index=False)["volume"]
        .sum()
        .sort_values(["trade_date", "volume", "symbol"], ascending=[True, False, True])
        .groupby("trade_date", as_index=False)
        .first()
        .sort_values("trade_date")
    )
    leaders["front"] = leaders["symbol"].shift(1)
    front = leaders.dropna(subset=["front"]).set_index("trade_date")["front"]
    work = work.loc[work["symbol"] == work["trade_date"].map(front)].copy()
    return work.drop(columns=["trade_date", "symbol"])


def _resample_1m_to_1h(path: Path, min_price: float) -> pd.DataFrame:
    df = _read_1m(path)
    df["ts"] = _to_ny_index(df["ts_event"])
    df = df.dropna(subset=["ts"]).sort_values("ts")
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"])
    # Drop calendar-spread / non-outright prints, then keep one contract per
    # minute when the source tape still contains overlapping listings.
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
    last_1m = df.index.max()
    hourly = df.resample("1h", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    )
    hourly = hourly.dropna(subset=["open", "high", "low", "close"])
    if len(hourly):
        last_hour = hourly.index[-1]
        hour_end = last_hour + pd.Timedelta(hours=1)
        if last_1m < (hour_end - pd.Timedelta(minutes=1)):
            hourly = hourly.iloc[:-1]
    return _clean_ohlc(hourly)


def cache_path(symbol: str) -> Path:
    return CACHE / f"{symbol.lower()}_1h_p75_futures.parquet"


def cache_meta_path(symbol: str) -> Path:
    return CACHE / f"{symbol.lower()}_1h_p75_futures.meta.json"


def _cache_ok(symbol: str, src: Path, min_price: float) -> bool:
    cached = cache_path(symbol)
    if not cached.exists() or cached.stat().st_mtime < src.stat().st_mtime:
        return False
    meta_path = cache_meta_path(symbol)
    if symbol == "MNQ":
        if not meta_path.exists():
            return False
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return False
        if meta.get("build") != CACHE_BUILD:
            return False
    frame = _frame_from_parquet(cached)
    return float(frame["low"].min()) >= min_price


def load_hourly_frame(symbol: str) -> Tuple[pd.DataFrame, str]:
    _sym, _tick, src, min_price = UNIVERSE_MAP[symbol]
    cached = cache_path(symbol)
    if _cache_ok(symbol, src, min_price):
        return _frame_from_parquet(cached), str(cached)
    frame = _resample_1m_to_1h(src, min_price)
    cached.parent.mkdir(parents=True, exist_ok=True)
    dump = frame.reset_index()
    if "ts" not in dump.columns:
        dump = dump.rename(columns={dump.columns[0]: "ts"})
    dump.to_parquet(cached, index=False)
    cache_meta_path(symbol).write_text(
        json.dumps({"build": CACHE_BUILD, "source": str(src), "symbol": symbol}, indent=2),
        encoding="utf-8",
    )
    return frame, str(src)


def append_dsr_trial() -> str:
    DSR.parent.mkdir(parents=True, exist_ok=True)
    trial_id = f"TRL-HOURLY-P75-RETEST-FUTURES-{pd.Timestamp.utcnow().strftime('%Y%m%d%H%M%S')}"
    row = {
        "trial_id": trial_id,
        "ts": pd.Timestamp.utcnow().isoformat(),
        "family": "hourly_p75_retest_limit",
        "instrument": "FUTURES",
        "hypothesis": (
            "Hourly P75 retest-limit futures base: completed 1h close outside causal P75 range, "
            "rest limit at broken edge, SL opposite end, book S_0_1_0, sides long/both/short, "
            "per-range caps 0-5, all_year, universe NQ MNQ ES MES YM MYM"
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


def run_one(symbol: str, sides: str, cap: int, bars: List, abars: List[AuditBar], source: str) -> Dict:
    _sym, tick, _src, _min_price = UNIVERSE_MAP[symbol]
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
        notes=f"Engine+PaperBroker hourly P75 retest-limit futures; {sides} {slug} {cap_tag}",
        output_root=OUT / "audits" / sid,
        fee_per_unit=FEE,
    )
    point_value = float(POINT_VALUES[symbol])
    stress = float(audit.intrabar_mtm_dd_usd)
    ns = _ns(float(audit.net_usd), stress)
    wr = 100.0 * audit.win_units / audit.units if audit.units else 0.0
    full_net, full_units = _unit_net(units, point_value, FEE)
    refresh_net, refresh_units = _unit_net(units, point_value, FEE, start=REFRESH_START)
    hist_net, hist_units = _unit_net(units, point_value, FEE, end=REFRESH_START)
    causal = causality_check(state_root)
    entries = 0
    if fills_path.exists():
        fills = pd.read_csv(fills_path)
        if not fills.empty and "reason" in fills.columns:
            entries = int((fills["reason"] == "entry").sum())
    row = {
        "strategy_id": sid,
        "symbol": symbol,
        "asset_class": "futures",
        "quote": "USD",
        "window": "all_year",
        "book": slug,
        "sides": sides,
        "cap": cap,
        "cap_tag": cap_tag,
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
        f"{symbol} {sides}: unlimited N/S {base_ns:.2f} ({int(unlim.iloc[0]['trades'])} trades); "
        f"best {best['cap_tag']} N/S {float(best['ns']):.2f} ({int(best['trades'])} trades); "
        f"smallest cap within 10% of unlimited: {chosen['cap_tag']}"
    )


def _fmt_money(value: float) -> str:
    return f"${value:,.0f}"


def write_reports(df: pd.DataFrame, trial_id: str, coverage: Dict[str, Dict]) -> str:
    df = df.sort_values(["symbol", "sides", "cap"]).reset_index(drop=True)
    df.to_csv(OUT / "summary.csv", index=False)
    causal_bad = int(df["causality_violations"].sum())
    interesting = df[(df["net_usd"] > 0) & (df["ns"] > 1) & (df["trades"] >= 10)]
    stance = "research only / reject for promotion"
    if len(interesting):
        stance = "research only / interesting but not promoted"

    lines = [
        "# Hourly P75 retest-limit — futures",
        "",
        "Engine+PaperBroker on completed hourly bars. Causal expanding P75 (`min_legs=10`).",
        "Breakout = hourly close outside the range. Entry = resting limit at the broken edge.",
        "SL = opposite range end. Book `S_0_1_0` (1 contract, TP 1.0R). New P75 range cancels and flattens on the next bar.",
        f"DSR `{trial_id}`. Refresh split `{REFRESH_START}`. Causality fill-after-`live_after_ts` violations: {causal_bad}.",
        "Fee $1.50/unit. Hourly-on-hourly fills; stress is hourly OHLC MTM, coarser than 1m.",
        "MNQ hourly bars use prior-day front-outright selection; overlapping MNQ listings are not mixed into the hour.",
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
        "| Symbol | Sides | Cap | Trades | Net | Stress DD | **N/S** | WR % | Refresh net |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for symbol, *_rest in UNIVERSE:
        sub = df[(df["symbol"] == symbol) & (df["trades"] >= 10)]
        if sub.empty:
            sub = df[df["symbol"] == symbol]
        if sub.empty:
            continue
        best = sub.sort_values(["ns", "net_usd"], ascending=False).iloc[0]
        lines.append(
            f"| {best['symbol']} | {best['sides']} | {best['cap_tag']} | "
            f"{int(best['trades'])} | {_fmt_money(best['net_usd'])} | "
            f"{_fmt_money(best['stress_dd_usd'])} | **{best['ns']:.2f}** | "
            f"{best['win_rate']:.1f}% | {_fmt_money(best['refresh_net_usd'])} |"
        )

    lines += [
        "",
        "## NQ first pass",
        "",
        "| Sides | Cap | Trades | Net | Stress DD | **N/S** | WR % | Refresh net | Causality viol |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    nq = df[df["symbol"] == "NQ"].sort_values(["sides", "cap"])
    for _, r in nq.iterrows():
        lines.append(
            f"| {r['sides']} | {r['cap_tag']} | {int(r['trades'])} | {_fmt_money(r['net_usd'])} | "
            f"{_fmt_money(r['stress_dd_usd'])} | **{r['ns']:.2f}** | {r['win_rate']:.1f}% | "
            f"{_fmt_money(r['refresh_net_usd'])} | {int(r['causality_violations'])} |"
        )

    lines += [
        "",
        "## Full sweep",
        "",
        "| Symbol | Sides | Cap | Trades | Net | Stress DD | **N/S** | WR % | Refresh net | Viol |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in df.sort_values(["symbol", "sides", "cap"]).iterrows():
        lines.append(
            f"| {r['symbol']} | {r['sides']} | {r['cap_tag']} | {int(r['trades'])} | "
            f"{_fmt_money(r['net_usd'])} | {_fmt_money(r['stress_dd_usd'])} | "
            f"**{r['ns']:.2f}** | {r['win_rate']:.1f}% | {_fmt_money(r['refresh_net_usd'])} | "
            f"{int(r['causality_violations'])} |"
        )

    lines += ["", "## Cap recommendation", ""]
    recs = [cap_recommendation(df, symbol, sides) for symbol, *_ in UNIVERSE for sides in SIDES]
    lines.extend(f"- {x}" for x in recs if not x.endswith("no rows"))

    if len(interesting):
        top = interesting.sort_values(["ns", "net_usd"], ascending=False).head(10)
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
                f"**{r['ns']:.2f}** | {_fmt_money(r['refresh_net_usd'])} |"
            )

    lines += [
        "",
        "## Stance",
        "",
        f"{stance}. Banked daily P75 futures books remain the reference P75 family unless an hourly retest row clearly dominates.",
        "Hub: `live/state/hourly_p75_retest_limit_futures/`.",
        "",
    ]
    body = "\n".join(lines)
    (OUT / "SUMMARY.md").write_text(body, encoding="utf-8")
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    best = df.sort_values(["ns", "net_usd"], ascending=False).iloc[0] if len(df) else None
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
        f"{row['strategy_id']}: trades={row['trades']} net={row['net_usd']:.0f} "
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
        net_usd=row["net_usd"],
        stress_dd_usd=row["stress_dd_usd"],
        close_mtm_dd_usd=row["closed_dd_usd"],
        ns=row["ns"],
        trades=row["trades"],
        dsr_trial_id=trial_id,
        notes="hourly P75 retest-limit futures",
        meta={
            "sides": row["sides"],
            "cap": row["cap"],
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
                "preflight": "live/state/hourly_p75_retest_limit_futures/README.md",
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    run_id = begin_run(
        run_class="sweep",
        variant_slug="hourly_p75_retest_limit_futures",
        instrument="NQ,MNQ,ES,MES,YM,MYM",
        hub_path=str(OUT),
        engine="Engine+PaperBroker(daily_p75_retest_limit@1h)",
        dsr_trial_id=trial_id,
    )
    try:
        if email:
            try:
                send_email(
                    subject="potions: hourly P75 retest-limit futures sweep started",
                    body=(
                        "Starting broker-like hourly P75 retest-limit sweep on NQ, MNQ, ES, MES, YM, MYM.\n"
                        f"Hub: {OUT}\nDSR: {trial_id}\n"
                        "Book S_0_1_0; sides long/both/short; caps unlim+1-5; all_year.\n"
                    ),
                    to=args.to,
                )
            except Exception as mail_exc:
                print(f"start email failed: {mail_exc}", flush=True)
        res = run(symbols, sides, caps, max(1, int(args.workers)), trial_id)
        df = res["df"]
        best = df.sort_values(["ns", "net_usd"], ascending=False).iloc[0]
        complete_run(
            run_id,
            net_usd=float(best["net_usd"]),
            stress_dd_usd=float(best["stress_dd_usd"]),
            ns=float(best["ns"]),
            trades=int(best["trades"]),
            meta={"best": best["strategy_id"], "n_books": int(len(df)), "dsr_trial_id": trial_id},
        )
        mark_dsr_complete(trial_id)
        if email:
            rid = send_email(
                subject="potions: hourly P75 retest-limit futures sweep complete",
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
                subject="potions: hourly P75 retest-limit futures sweep FAILED",
                body=err[-4000:],
                to=args.to,
            )
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
