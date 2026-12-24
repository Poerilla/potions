"""Equity-index Monday OR + Monthly ORB transfer matrix.

Applies the Nasdaq Monday OR plan/optimized books (v2b-like base sizings +
``M3_S3_R2`` plan vs Jul/Oct+Tue optimized) and the MNQ/NQ monthly OCO/FBO
variant pack to:

  CFD: SPX500, US30
  Futures: MES, ES, MYM, YM

Also scores campaign-tape filter sit-outs (filter-variety menu) on each
optimized Monday tape. Writes a cross-market repeatability board.

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.equity_index_monday_monthly_orb_matrix --email
  python -m live.equity_index_monday_monthly_orb_matrix --family monday --instruments ES,MES
  python -m live.equity_index_monday_monthly_orb_matrix --family monthly --no-filters
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd

from .broker import DEFAULT_TICK_SIZE
from .broker_like_replays import BrokerReplaySpec, _runtime_config
from .engine import Engine, bars_from_csv
from .fx_data import load_fx_1m_by_ny_date
from .hourly_st_pmc_retest_replay import DEFAULT_FEE_PER_UNIT, DEFAULT_SLIPPAGE_TICKS
from .models import Bar, StrategyInstance, as_row
from .nasdaq_monday_monthly_native_or_width import (
    Book,
    _daily_path,
    _futures_1m_path,
    _resample_15m_rth,
    _score,
)
from .nasdaq_monday_or_filter_variety import _load_campaigns, annotate_book, filter_menu
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import POINT_VALUES, audit_units, read_bars, units_from_live_fills, Bar as AuditBar
from .reporting import generate_market_close_report
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .store import FlatFileStore
from .v2b_strategy_cross_market_replay import load_1m_by_ny_date_any
from .verification import QuietPaperVerificationProvider


REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live/state/equity_index_monday_monthly_orb_matrix"
FEE = DEFAULT_FEE_PER_UNIT
MAX_TRADES = 3
SKIP_MONTHS = [7, 10]
SKIP_WEEKDAYS = [1]
OR_SESSIONS = 3

# Filter-variety leads that transferred on Nasdaq Monday OR books.
FILTER_KEYS = (
    "rsi_le30",
    "rsi_with_side",
    "ext30_counter",
    "fib70_cont",
    "weekly_st_align",
    "monthly_orb_align",
    "yearly_orb_align",
    "skip_every_other_even",
)


@dataclass(frozen=True)
class Instr:
    key: str
    instrument: str
    tick: float
    pv: float
    kind: str  # cfd | futures


INSTRUMENTS: Tuple[Instr, ...] = (
    Instr("spx500", "SPX500", 0.1, 1.0, "cfd"),
    Instr("us30", "US30", 0.1, 1.0, "cfd"),
    Instr("mes", "MES", 0.25, 5.0, "futures"),
    Instr("es", "ES", 0.25, 50.0, "futures"),
    Instr("mym", "MYM", 1.0, 0.5, "futures"),
    Instr("ym", "YM", 1.0, 5.0, "futures"),
)


@dataclass(frozen=True)
class MondayCell:
    tag: str
    entry: int
    dd30: int
    dd50: int
    shifted_entry: int
    shifted_dd30: int
    shifted_dd50: int
    shifted_primary: bool
    calendar_skip: bool
    note: str


MONDAY_CELLS: Tuple[MondayCell, ...] = (
    MondayCell("S_1_0_0", 1, 0, 0, 0, 0, 0, False, False, "plain 1/0/0 target+1R"),
    MondayCell("S_0_1_0", 1, 1, 0, 0, 0, 0, False, False, "plain 0/1/0 all@30%DD"),
    MondayCell("S_0_0_1", 1, 0, 1, 0, 0, 0, False, False, "plain 0/0/1 all@50%DD"),
    MondayCell("S_1_1_1", 3, 1, 1, 0, 0, 0, False, False, "plain 1/1/1 one unit each"),
    MondayCell(
        "M3_S3_R2_plan",
        2,
        1,
        1,
        4,
        2,
        2,
        True,
        False,
        "M3_S3_R2 shifted primary, no calendar skips",
    ),
    MondayCell(
        "M3_S3_R2_opt",
        2,
        1,
        1,
        4,
        2,
        2,
        True,
        True,
        "M3_S3_R2 + Jul/Oct + Tue (Nasdaq optimized transfer)",
    ),
)


@dataclass(frozen=True)
class MonthlySpec:
    tag: str
    entry: int
    tp1: int
    tp2: int
    entry_mode: str
    tp1_r: float
    tp2_r: float
    runner_r: Optional[float]
    be_after: str
    note: str


MONTHLY_SPECS: Tuple[MonthlySpec, ...] = (
    MonthlySpec("oco_S_2_1_2", 5, 2, 1, "oco", 1.0, 2.0, None, "tp1", "OCO 2@1R/1@2R/runner"),
    MonthlySpec("oco_S_1_1_3", 5, 1, 1, "oco", 1.0, 2.0, None, "tp1", "OCO 1@1R/1@2R/runner"),
    MonthlySpec("oco_S_1_1_2", 4, 1, 1, "oco", 1.0, 2.0, None, "tp1", "OCO 1@1R/1@2R/runner"),
    MonthlySpec("oco_S_1_1_1", 3, 1, 1, "oco", 1.0, 2.0, None, "tp1", "OCO 1/1/1"),
    MonthlySpec("oco_S_1_2_2", 5, 1, 2, "oco", 1.0, 2.0, None, "tp1", "OCO 1@1R/2@2R/runner"),
    MonthlySpec("fbo_1_1_3_be1", 5, 1, 1, "first_break_opposite", 0.25, 1.0, 2.0, "tp1", "FBO FX ladder BE@TP1"),
    MonthlySpec("fbo_1_2_3_be1", 6, 1, 2, "first_break_opposite", 0.25, 1.0, 2.0, "tp1", "FBO 1/2/3 BE@TP1"),
    MonthlySpec("fbo_1_1_3_be2", 5, 1, 1, "first_break_opposite", 0.25, 1.0, 2.0, "tp2", "FBO BE@TP2"),
    MonthlySpec("fbo_1_1_1_be1", 3, 1, 1, "first_break_opposite", 0.25, 1.0, 2.0, "tp1", "FBO 1/1/1 BE@TP1"),
)


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _one_m_path(instr: Instr) -> Path:
    if instr.kind == "cfd":
        path = REPO / "fx" / ("%s_1m.csv" % instr.key)
        if not path.exists():
            raise FileNotFoundError(path)
        return path
    return _futures_1m_path(instr.key)


def _load_monday_bars(instr: Instr) -> List[Bar]:
    cache = OUT / "_cache" / ("%s_15m_rth.pkl" % instr.key)
    cache.parent.mkdir(parents=True, exist_ok=True)
    if cache.exists():
        import pickle

        bars = pickle.loads(cache.read_bytes())
        _progress("CACHE_BARS %s n=%d" % (instr.instrument, len(bars)))
        return bars
    one_m = _one_m_path(instr)
    if instr.kind == "cfd":
        gby = load_fx_1m_by_ny_date(one_m, instr.instrument)
    else:
        gby = load_1m_by_ny_date_any(one_m, instr.key)
    bars = _resample_15m_rth(gby, instr.instrument)
    import pickle

    cache.write_bytes(pickle.dumps(bars, protocol=4))
    return bars


def _monday_cfg(instr: Instr, cell: MondayCell) -> str:
    cfg: Dict[str, Any] = {
        "tick_size": instr.tick,
        "entry_qty": cell.entry,
        "dd30_qty": cell.dd30,
        "dd50_qty": cell.dd50,
        "reward_R": 2.0,
        "max_trades_per_week": MAX_TRADES,
        "skip_both_opposed": True,
        "shifted_primary": cell.shifted_primary,
        "obv_ma": 20,
        "skip_entry_months": list(SKIP_MONTHS) if cell.calendar_skip else [],
        "skip_entry_weekdays": list(SKIP_WEEKDAYS) if cell.calendar_skip else [],
    }
    if cell.shifted_primary:
        cfg.update(
            {
                "shifted_entry_qty": cell.shifted_entry,
                "shifted_dd30_qty": cell.shifted_dd30,
                "shifted_dd50_qty": cell.shifted_dd50,
            }
        )
    return json.dumps(cfg, sort_keys=True)


def _metrics_from_audit(audit) -> Dict[str, float]:
    net = float(audit.net_usd)
    stress = float(audit.intrabar_mtm_dd_usd)
    closed = float(audit.close_mtm_dd_usd)
    return {
        "net_usd": net,
        "stress_dd_usd": stress,
        "close_mtm_dd_usd": closed,
        "ns": (net / abs(stress)) if stress else 0.0,
        "trades": int(getattr(audit, "trades", 0) or 0),
        "units": int(getattr(audit, "units", 0) or 0),
    }


def _campaigns_from_fills(fills_path: Path, pv: float) -> pd.DataFrame:
    fills = pd.read_csv(fills_path)
    if fills.empty:
        return pd.DataFrame(columns=["trade_id", "entry_ts", "net_usd", "side", "session_date"])
    fills["ts"] = pd.to_datetime(fills["ts"], utc=True)
    rows = []
    for tid, g in fills.groupby("trade_id"):
        g = g.sort_values("ts")
        e = g[g.reason == "entry"]
        if e.empty:
            continue
        e0 = e.iloc[0]
        side = str(e0.side)
        sign = 1.0 if side == "buy" else -1.0
        net = -FEE * float(e0.quantity)
        for _, r in g[g.reason != "entry"].iterrows():
            pts = (float(r.price) - float(e0.price)) * float(r.quantity) * sign
            net += pts * pv - FEE * float(r.quantity)
        entry_ts = pd.Timestamp(e0.ts).tz_convert("America/New_York")
        week_start = (entry_ts.normalize() - pd.Timedelta(days=entry_ts.dayofweek)).tz_localize(None)
        rows.append(
            {
                "trade_id": tid,
                "entry_ts": e0.ts,
                "net_usd": net,
                "side": "long" if side == "buy" else "short",
                "session_date": str(week_start.date()),
            }
        )
    return pd.DataFrame(rows)


def replay_monday(
    instr: Instr,
    bars: Sequence[Bar],
    cell: MondayCell,
    *,
    force: bool,
) -> Dict[str, Any]:
    POINT_VALUES[instr.instrument] = instr.pv
    DEFAULT_TICK_SIZE[instr.instrument] = instr.tick
    strategy_id = "%s_monday_%s" % (instr.key, cell.tag.lower())
    state_root = OUT / "states" / strategy_id
    metrics_path = state_root / "metrics.json"
    if (not force) and metrics_path.exists():
        _progress("CACHED %s" % strategy_id)
        return json.loads(metrics_path.read_text(encoding="utf-8"))
    if force and state_root.exists():
        shutil.rmtree(state_root)

    rid = begin_run(
        run_class="broker_like",
        variant_slug=strategy_id,
        instrument=instr.instrument,
        hub_path=str(OUT.relative_to(REPO)),
        meta={"family": "monday", "tag": cell.tag, "note": cell.note},
    )
    try:
        store = FlatFileStore(state_root, defer_table_writes=True)
        store.ensure()
        max_c = max(cell.entry, cell.shifted_entry if cell.shifted_primary else 0) + 2
        instance = StrategyInstance(
            strategy_id=strategy_id,
            strategy_type="monday_or_breakout",
            version="v1",
            instrument=instr.instrument,
            broker_instrument=instr.instrument,
            account_mode="paper",
            enabled=True,
            timeframes="15m",
            max_contracts=max_c,
            max_open_orders=32,
            config_json=_monday_cfg(instr, cell),
        )
        store.write_table("strategy_instances", [as_row(instance)])
        engine = Engine(
            store=store,
            persist_bars=False,
            persist_health=False,
            slippage_ticks=DEFAULT_SLIPPAGE_TICKS,
            tick_size={instr.instrument: instr.tick},
            notification_sink=NullNotificationSink(),
            verification_provider=QuietPaperVerificationProvider(),
            emit_order_alerts=False,
            broker_log_events=False,
            broker_persist_modifications=False,
        )
        n = len(bars)
        for idx, bar in enumerate(bars, start=1):
            engine.process_bar(bar)
            if idx % 100000 == 0:
                _progress("  [%s %s] %d/%d" % (instr.instrument, cell.tag, idx, n))
        if hasattr(engine.broker, "flush_state"):
            engine.broker.flush_state()
        store.flush_tables()

        fills_path = state_root / "fills.csv"
        units = units_from_live_fills(fills_path, strategy_id)
        audit_bars = [
            AuditBar(ts=b.ts, open=b.open, high=b.high, low=b.low, close=b.close) for b in bars
        ]
        audit = audit_units(
            name="%s Monday OR %s" % (instr.instrument, cell.tag),
            slug=strategy_id,
            source=fills_path,
            bar_source=_one_m_path(instr),
            bars=audit_bars,
            units=units,
            instrument=instr.instrument,
            notes="%s; fee $1.50; 1-tick slip." % cell.note,
            output_root=OUT / "audits" / strategy_id,
            fee_per_unit=FEE,
        )
        m = _metrics_from_audit(audit)
        camps = _campaigns_from_fills(fills_path, instr.pv)
        if not camps.empty:
            camps.to_csv(state_root / "campaigns.csv", index=False)
            sc = _score(camps)
            m["trades"] = int(sc["trades"])
            m["closed_ns"] = float(sc["closed_ns"])
            m["closed_net"] = float(sc["net_usd"])
        else:
            m["closed_ns"] = m["ns"]
            m["closed_net"] = m["net_usd"]
        m.update(
            {
                "instrument": instr.instrument,
                "family": "monday",
                "tag": cell.tag,
                "strategy_id": strategy_id,
                "state_root": str(state_root.relative_to(REPO)),
                "note": cell.note,
            }
        )
        metrics_path.write_text(json.dumps(m, indent=2), encoding="utf-8")
        complete_run(
            rid,
            net_usd=m["net_usd"],
            stress_dd_usd=m["stress_dd_usd"],
            close_mtm_dd_usd=m["close_mtm_dd_usd"],
            ns=m["ns"],
            trades=m["trades"],
            units=m.get("units"),
        )
        _progress(
            "DONE %s net=$%.0f N/S=%.2f trades=%d"
            % (strategy_id, m["net_usd"], m["ns"], m["trades"])
        )
        return m
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        raise


def _monthly_cfg(spec: MonthlySpec) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "allow_shorts": True,
        "or_sessions": OR_SESSIONS,
        "max_trades_per_month": 2,
        "entry_qty": spec.entry,
        "tp1_qty": spec.tp1,
        "tp2_qty": spec.tp2,
        "tp1_r": spec.tp1_r,
        "tp2_r": spec.tp2_r,
        "be_after": spec.be_after,
        "entry_mode": spec.entry_mode,
        "stop_mode": "close",
        "flip_after_stop": False,
        "eod_stop_to_or_mid": False,
        "record_levels": False,
    }
    if spec.runner_r is not None:
        cfg["runner_r"] = spec.runner_r
    return cfg


def replay_monthly(instr: Instr, spec: MonthlySpec, *, force: bool) -> Dict[str, Any]:
    POINT_VALUES[instr.instrument] = instr.pv
    DEFAULT_TICK_SIZE[instr.instrument] = instr.tick
    strategy_id = "%s_monthly_%s" % (instr.key, spec.tag)
    state_root = OUT / "states" / strategy_id
    metrics_path = state_root / "metrics.json"
    if (not force) and metrics_path.exists():
        _progress("CACHED %s" % strategy_id)
        return json.loads(metrics_path.read_text(encoding="utf-8"))
    if force and state_root.exists():
        shutil.rmtree(state_root)

    daily = _daily_path(instr.instrument)
    bars = bars_from_csv(daily, instr.instrument, "D", source=str(daily))
    rid = begin_run(
        run_class="sweep",
        variant_slug=strategy_id,
        instrument=instr.instrument,
        hub_path=str(OUT.relative_to(REPO)),
        meta={"family": "monthly", "tag": spec.tag, "note": spec.note},
    )
    try:
        store = FlatFileStore(state_root, defer_table_writes=True)
        store.ensure()
        cfg = _monthly_cfg(spec)
        br_spec = BrokerReplaySpec(
            name="%s Monthly %s" % (instr.instrument, spec.tag),
            slug=strategy_id,
            strategy_type="monthly_orb_v2b_oco",
            max_contracts=spec.entry,
            config=cfg,
            notes=spec.note,
        )
        instance = StrategyInstance(
            strategy_id=strategy_id,
            strategy_type=br_spec.strategy_type,
            version="v1",
            instrument=instr.instrument,
            broker_instrument=instr.instrument,
            account_mode="paper",
            enabled=True,
            timeframes="D",
            max_contracts=spec.entry,
            max_open_orders=64,
            config_json=json.dumps(_runtime_config(br_spec, bars), sort_keys=True),
        )
        store.upsert_row("strategy_instances", "strategy_id", as_row(instance))
        Engine(store=store, slippage_ticks=1.0, tick_size={instr.instrument: instr.tick}).replay_bars(bars)
        store.flush_tables()
        generate_market_close_report(store, bars[-1].ts[:10])
        replay_bars = read_bars(state_root / "bars" / ("%s_D.csv" % instr.instrument), "ts")
        units = units_from_live_fills(
            state_root / "fills.csv", strategy_id, replay_bars[-1].ts, replay_bars[-1].close
        )
        audit = audit_units(
            name=br_spec.name,
            slug=strategy_id,
            source=state_root / "fills.csv",
            bar_source=state_root / "bars" / ("%s_D.csv" % instr.instrument),
            bars=replay_bars,
            units=units,
            instrument=instr.instrument,
            notes=spec.note + "; fee $1.50.",
            output_root=OUT / "audits" / strategy_id,
            fee_per_unit=FEE,
        )
        m = _metrics_from_audit(audit)
        camps = _campaigns_from_fills(state_root / "fills.csv", instr.pv)
        if not camps.empty:
            camps.to_csv(state_root / "campaigns.csv", index=False)
            m["win_rate"] = float((camps.net_usd > 0).mean())
            m["closed_ns"] = float(_score(camps)["closed_ns"])
        else:
            m["win_rate"] = None
            m["closed_ns"] = m["ns"]
        m.update(
            {
                "instrument": instr.instrument,
                "family": "monthly",
                "tag": spec.tag,
                "entry_mode": spec.entry_mode,
                "strategy_id": strategy_id,
                "state_root": str(state_root.relative_to(REPO)),
                "note": spec.note,
            }
        )
        metrics_path.write_text(json.dumps(m, indent=2), encoding="utf-8")
        complete_run(
            rid,
            net_usd=m["net_usd"],
            stress_dd_usd=m["stress_dd_usd"],
            close_mtm_dd_usd=m["close_mtm_dd_usd"],
            ns=m["ns"],
            trades=m["trades"],
            units=m.get("units"),
            replay_start=str(bars[0].ts)[:10],
            replay_end=str(bars[-1].ts)[:10],
        )
        _progress(
            "DONE %s net=$%.0f N/S=%.2f trades=%d"
            % (strategy_id, m["net_usd"], m["ns"], m["trades"])
        )
        return m
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        raise


def _filter_sitouts(instr: Instr, metrics: Dict[str, Any]) -> List[Dict[str, Any]]:
    state_root = REPO / metrics["state_root"]
    book = Book(
        "%s_monday_opt" % instr.key,
        "%s Monday OR M3_S3_R2 opt" % instr.instrument,
        "monday",
        instr.instrument,
        state_root,
        instr.pv,
        instr.tick,
        "replay",
    )
    try:
        camps = _load_campaigns(book)
        if camps.empty:
            return []
        annotated = annotate_book(book, camps)
    except Exception as exc:
        _progress("ANNOTATE_FAIL %s: %s" % (book.key, exc))
        return []
    if annotated.empty:
        return []
    ann_path = OUT / "annotated" / ("%s.csv" % book.key)
    ann_path.parent.mkdir(parents=True, exist_ok=True)
    annotated.to_csv(ann_path, index=False)
    base = _score(annotated)
    menu = {f.key: f for f in filter_menu()}
    rows = []
    for key in FILTER_KEYS:
        if key not in menu:
            continue
        mask = menu[key].mask_fn(annotated).fillna(False)
        kept = annotated.loc[mask]
        sc = _score(kept if not kept.empty else annotated.iloc[0:0])
        rows.append(
            {
                "instrument": instr.instrument,
                "tag": metrics["tag"],
                "filter": key,
                "n": int(sc["trades"]),
                "net_usd": float(sc["net_usd"]),
                "closed_ns": float(sc["closed_ns"]),
                "delta_ns": float(sc["closed_ns"] - base["closed_ns"]),
                "base_ns": float(base["closed_ns"]),
                "base_n": int(base["trades"]),
            }
        )
    return rows


def _repeatability(rows: Sequence[Dict[str, Any]], *, family: str) -> List[Dict[str, Any]]:
    """Per-tag: how many markets clear N/S thresholds with positive net."""
    by_tag: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        if r.get("family") != family or "error" in r:
            continue
        by_tag.setdefault(str(r["tag"]), []).append(r)
    out = []
    for tag, cells in sorted(by_tag.items()):
        ns_vals = [float(c.get("ns") or 0) for c in cells]
        nets = [float(c.get("net_usd") or 0) for c in cells]
        pos = sum(1 for n in nets if n > 0)
        out.append(
            {
                "family": family,
                "tag": tag,
                "n_markets": len(cells),
                "n_net_pos": pos,
                "n_ns_ge_1": sum(1 for v, n in zip(ns_vals, nets) if v >= 1.0 and n > 0),
                "n_ns_ge_1_5": sum(1 for v, n in zip(ns_vals, nets) if v >= 1.5 and n > 0),
                "n_ns_ge_2": sum(1 for v, n in zip(ns_vals, nets) if v >= 2.0 and n > 0),
                "n_ns_ge_3": sum(1 for v, n in zip(ns_vals, nets) if v >= 3.0 and n > 0),
                "median_ns": float(pd.Series(ns_vals).median()) if ns_vals else 0.0,
                "mean_ns": float(pd.Series(ns_vals).mean()) if ns_vals else 0.0,
                "instruments_ns_ge_1_5": ",".join(
                    sorted(
                        c["instrument"]
                        for c in cells
                        if float(c.get("ns") or 0) >= 1.5 and float(c.get("net_usd") or 0) > 0
                    )
                ),
            }
        )
    out.sort(key=lambda r: (r["n_ns_ge_2"], r["n_ns_ge_1_5"], r["median_ns"]), reverse=True)
    return out


def _write_outputs(
    monday_rows: Sequence[Dict[str, Any]],
    monthly_rows: Sequence[Dict[str, Any]],
    filter_rows: Sequence[Dict[str, Any]],
) -> str:
    all_rows = list(monday_rows) + list(monthly_rows)
    pd.DataFrame(all_rows).to_csv(OUT / "summary.csv", index=False)
    mon_rep = _repeatability(monday_rows, family="monday")
    mon_monthly = _repeatability(monthly_rows, family="monthly")
    pd.DataFrame(mon_rep + mon_monthly).to_csv(OUT / "repeatability.csv", index=False)
    if filter_rows:
        pd.DataFrame(filter_rows).to_csv(OUT / "filter_sitouts.csv", index=False)

    lines = [
        "# Equity-index Monday OR + Monthly ORB matrix",
        "",
        "Transfer of Nasdaq Monday OR plan/optimized books + MNQ/NQ monthly OCO/FBO",
        "variants onto SPX500 / US30 / MES / ES / MYM / YM.",
        "",
        "Fee $1.50/unit · 1-tick slip · Engine+PaperBroker.",
        "",
        "## Monday OR (broker-like)",
        "",
        "| Instrument | Tag | n | net | N/S | closed N/S | note |",
        "|---|---|---:|---:|---:|---:|---|",
    ]
    for r in sorted(monday_rows, key=lambda x: (x.get("instrument", ""), -float(x.get("ns") or 0))):
        if "error" in r:
            lines.append("| %s | `%s` | — | — | — | — | ERROR: %s |" % (r.get("instrument"), r.get("tag"), r["error"]))
            continue
        lines.append(
            "| %s | `%s` | %d | $%.0f | %.2f | %.2f | %s |"
            % (
                r["instrument"],
                r["tag"],
                int(r.get("trades") or 0),
                float(r.get("net_usd") or 0),
                float(r.get("ns") or 0),
                float(r.get("closed_ns") or r.get("ns") or 0),
                r.get("note") or "",
            )
        )

    lines += [
        "",
        "## Monthly ORB variants",
        "",
        "| Instrument | Tag | Mode | n | net | N/S | WR |",
        "|---|---|---|---:|---:|---:|---:|",
    ]
    for r in sorted(monthly_rows, key=lambda x: (x.get("instrument", ""), -float(x.get("ns") or 0))):
        if "error" in r:
            lines.append(
                "| %s | `%s` | — | — | — | — | ERROR |"
                % (r.get("instrument"), r.get("tag"))
            )
            continue
        wr = r.get("win_rate")
        wr_s = ("%.0f%%" % (100 * float(wr))) if wr is not None else "—"
        lines.append(
            "| %s | `%s` | %s | %d | $%.0f | %.2f | %s |"
            % (
                r["instrument"],
                r["tag"],
                r.get("entry_mode") or "",
                int(r.get("trades") or 0),
                float(r.get("net_usd") or 0),
                float(r.get("ns") or 0),
                wr_s,
            )
        )

    if filter_rows:
        lines += [
            "",
            "## Filter sit-outs on optimized Monday tapes (diagnostic)",
            "",
            "| Instrument | Filter | n | net | closed N/S | ΔN/S |",
            "|---|---|---:|---:|---:|---:|",
        ]
        for r in sorted(filter_rows, key=lambda x: (x["instrument"], -x["delta_ns"])):
            lines.append(
                "| %s | %s | %d | $%.0f | %.2f | %+.2f |"
                % (r["instrument"], r["filter"], r["n"], r["net_usd"], r["closed_ns"], r["delta_ns"])
            )

    lines += [
        "",
        "## Repeatability board (positive-net markets clearing N/S gates)",
        "",
        "| Family | Tag | markets | net>0 | N/S≥1 | ≥1.5 | ≥2 | ≥3 | median N/S | ≥1.5 instruments |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in mon_rep + mon_monthly:
        lines.append(
            "| %s | `%s` | %d | %d | %d | %d | %d | %d | %.2f | %s |"
            % (
                r["family"],
                r["tag"],
                r["n_markets"],
                r["n_net_pos"],
                r["n_ns_ge_1"],
                r["n_ns_ge_1_5"],
                r["n_ns_ge_2"],
                r["n_ns_ge_3"],
                r["median_ns"],
                r["instruments_ns_ge_1_5"] or "—",
            )
        )

    # Stance
    strong_mon = [r for r in mon_rep if r["n_ns_ge_2"] >= 3]
    strong_mo = [r for r in mon_monthly if r["n_ns_ge_2"] >= 3]
    mid_mon = [r for r in mon_rep if r["n_ns_ge_1_5"] >= 3 and r not in strong_mon]
    mid_mo = [r for r in mon_monthly if r["n_ns_ge_1_5"] >= 3 and r not in strong_mo]
    lines += ["", "## Stance", ""]
    if strong_mon or strong_mo:
        lines.append(
            "- **Repeatable leads (N/S≥2 on ≥3 markets):** "
            + ", ".join("`%s/%s`" % (r["family"], r["tag"]) for r in (strong_mon + strong_mo))
        )
    else:
        lines.append("- No cell clears N/S≥2 on ≥3 of the six markets.")
    if mid_mon or mid_mo:
        lines.append(
            "- Soft leads (N/S≥1.5 on ≥3 markets): "
            + ", ".join("`%s/%s`" % (r["family"], r["tag"]) for r in (mid_mon + mid_mo))
        )
    # Plan vs opt delta
    plan = {r["instrument"]: r for r in monday_rows if r.get("tag") == "M3_S3_R2_plan" and "error" not in r}
    opt = {r["instrument"]: r for r in monday_rows if r.get("tag") == "M3_S3_R2_opt" and "error" not in r}
    lifts = []
    for sym, o in opt.items():
        p = plan.get(sym)
        if not p:
            continue
        lifts.append((sym, float(o["ns"]) - float(p["ns"]), float(o["ns"])))
    if lifts:
        lifts.sort(key=lambda x: -x[1])
        lines.append(
            "- Calendar opt vs plan ΔN/S: "
            + ", ".join("%s %+.2f (opt %.2f)" % (s, d, n) for s, d, n in lifts)
        )
    lines += [
        "- Filter rows are campaign sit-outs only (not Engine re-time).",
        "- **No demo/config promote** from this matrix alone — leads need refresh/nulls/deep-check.",
        "- Hub: `live/state/equity_index_monday_monthly_orb_matrix/`",
        "",
    ]
    text = "\n".join(lines)
    (OUT / "SUMMARY.md").write_text(text, encoding="utf-8")
    (OUT / "EMAIL.txt").write_text(text, encoding="utf-8")
    return text


def run(
    *,
    email: bool = False,
    force: bool = False,
    instruments: Optional[Sequence[str]] = None,
    family: str = "all",
    no_filters: bool = False,
) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    want = {x.upper() for x in instruments} if instruments else None
    instrs = [i for i in INSTRUMENTS if want is None or i.instrument in want or i.key.upper() in want]

    preflight = {
        "family": "equity_index_monday_monthly_orb_matrix",
        "instruments": [i.instrument for i in instrs],
        "monday_cells": [c.tag for c in MONDAY_CELLS],
        "monthly_specs": [s.tag for s in MONTHLY_SPECS],
        "filters": list(FILTER_KEYS) if not no_filters else [],
        "run_family": family,
    }
    (OUT / "run_manifest.json").write_text(json.dumps(preflight, indent=2), encoding="utf-8")
    _progress("START instruments=%s family=%s" % ([i.instrument for i in instrs], family))

    monday_rows: List[Dict[str, Any]] = []
    monthly_rows: List[Dict[str, Any]] = []
    filter_rows: List[Dict[str, Any]] = []
    opt_by_instr: Dict[str, Dict[str, Any]] = {}

    try:
        if family in ("all", "monday"):
            for instr in instrs:
                _progress("LOAD_BARS %s" % instr.instrument)
                bars = _load_monday_bars(instr)
                _progress("BARS %s n=%d" % (instr.instrument, len(bars)))
                for cell in MONDAY_CELLS:
                    try:
                        m = replay_monday(instr, bars, cell, force=force)
                        monday_rows.append(m)
                        if cell.tag == "M3_S3_R2_opt":
                            opt_by_instr[instr.instrument] = m
                    except Exception as exc:
                        _progress("FAIL monday %s %s: %s" % (instr.instrument, cell.tag, exc))
                        monday_rows.append(
                            {
                                "instrument": instr.instrument,
                                "family": "monday",
                                "tag": cell.tag,
                                "error": str(exc),
                            }
                        )
                    _write_outputs(monday_rows, monthly_rows, filter_rows)

        if family in ("all", "monthly"):
            for instr in instrs:
                for spec in MONTHLY_SPECS:
                    try:
                        m = replay_monthly(instr, spec, force=force)
                        monthly_rows.append(m)
                    except Exception as exc:
                        _progress("FAIL monthly %s %s: %s" % (instr.instrument, spec.tag, exc))
                        monthly_rows.append(
                            {
                                "instrument": instr.instrument,
                                "family": "monthly",
                                "tag": spec.tag,
                                "error": str(exc),
                            }
                        )
                    _write_outputs(monday_rows, monthly_rows, filter_rows)

        if (not no_filters) and family in ("all", "monday", "filters"):
            for instr in instrs:
                metrics = opt_by_instr.get(instr.instrument)
                if metrics is None:
                    # Load from disk if monday phase was skipped / cached earlier
                    path = OUT / "states" / ("%s_monday_m3_s3_r2_opt" % instr.key) / "metrics.json"
                    if path.exists():
                        metrics = json.loads(path.read_text(encoding="utf-8"))
                if not metrics or "error" in metrics:
                    continue
                _progress("FILTERS %s" % instr.instrument)
                filter_rows.extend(_filter_sitouts(instr, metrics))
                _write_outputs(monday_rows, monthly_rows, filter_rows)

        summary = _write_outputs(monday_rows, monthly_rows, filter_rows)
        (OUT / "RUN_COMPLETE.json").write_text(
            json.dumps(
                {
                    "monday": len([r for r in monday_rows if "error" not in r]),
                    "monthly": len([r for r in monthly_rows if "error" not in r]),
                    "filters": len(filter_rows),
                    "hub": str(OUT.relative_to(REPO)),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        log_run(
            run_class="sweep",
            variant_slug="equity_index_monday_monthly_orb_matrix",
            instrument=",".join(i.instrument for i in instrs),
            hub_path=str(OUT.relative_to(REPO)),
            notes="Monday plan/opt + monthly OCO/FBO transfer matrix",
            meta=preflight,
            trades=sum(int(r.get("trades") or 0) for r in monday_rows + monthly_rows if "error" not in r),
        )
        _progress("COMPLETE")
        if email:
            send_email(
                subject="potions: equity-index Monday/Monthly ORB matrix complete",
                body=summary,
            )
        return 0
    except Exception:
        err = traceback.format_exc()
        _progress("CRASH\n" + err)
        (OUT / "EMAIL.txt").write_text("FAILED\n\n" + err[-4000:], encoding="utf-8")
        if email:
            send_email(
                subject="potions: equity-index Monday/Monthly ORB matrix FAILED",
                body=err[-4000:],
            )
        return 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--instruments", type=str, default="", help="Comma list e.g. ES,MES,US30")
    ap.add_argument(
        "--family",
        choices=("all", "monday", "monthly", "filters"),
        default="all",
    )
    ap.add_argument("--no-filters", action="store_true")
    a = ap.parse_args(list(argv) if argv is not None else None)
    instruments = [x.strip() for x in a.instruments.split(",") if x.strip()] or None
    return run(
        email=a.email,
        force=a.force,
        instruments=instruments,
        family=a.family,
        no_filters=a.no_filters,
    )


if __name__ == "__main__":
    raise SystemExit(main())
