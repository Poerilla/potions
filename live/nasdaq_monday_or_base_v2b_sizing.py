"""Base Monday OR (v2b-like scaleouts) vs optimized M3_S3_R2.

Plain Monday OR books — no Jul/Oct/Tue sit-outs by default, no shifted primary —
with v2b-style sizing labels mapped onto Monday OR entry/dd30/dd50 (+ 1R stop
remainder when entry > dd30+dd50):

  S_1_0_0 → 1/0/0  (target + 1R stop)
  S_0_1_0 → 0/1/0  (all size cuts at 30% DD; target OCO)
  S_0_0_1 → 0/0/1  (all size cuts at 50% DD; target OCO)
  S_1_1_1 → 1/1/1  (entry 3: 1@30%, 1@50%, 1@target/1R)

Also scores campaign-tape sit-outs of the best filter-variety leads on each
base tape (diagnostic). Best cells are candidates for a follow-up PIT
Engine gate run.

Optional ``--calendar-skip`` (Jul/Oct + Tuesday) replays the same plain
sizings with ``skip_entry_months=[7,10]`` / ``skip_entry_weekdays=[1]`` into
``live/state/nasdaq_monday_or_base_juloct_tue/`` and compares to banked plain
baselines.

Instruments: MNQ, NQ, NAS100.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import shutil
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .broker import DEFAULT_TICK_SIZE
from .engine import Engine
from .fx_data import load_fx_1m_by_ny_date
from .hourly_st_pmc_retest_replay import DEFAULT_FEE_PER_UNIT, DEFAULT_SLIPPAGE_TICKS
from .models import Bar, StrategyInstance, as_row
from .mnq_monday_or_broker import load_mnq_15m_rth, _one_m_path as mnq_1m
from .nasdaq_monday_or_filter_variety import _load_campaigns, annotate_book, filter_menu
from .nasdaq_monday_monthly_native_or_width import Book, _score
from .notifications import NullNotificationSink
from .notify_email import send_email
from .nq_monday_or_broker import load_or_build_15m as load_nq_15m
from .replay_audit import POINT_VALUES, audit_units, units_from_live_fills, Bar as AuditBar
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider
from .ym_hourly_st_pmc_retest_replay import concat_all_1m


REPO = Path(__file__).resolve().parents[1]
OUT_BASE = REPO / "live/state/nasdaq_monday_or_base_v2b_sizing"
OUT_CAL = REPO / "live/state/nasdaq_monday_or_base_juloct_tue"
OUT = OUT_BASE  # mutated by run() when --calendar-skip
FEE = DEFAULT_FEE_PER_UNIT
MAX_TRADES = 3
SKIP_MONTHS = [7, 10]  # Jul, Oct (same transfer as M3_S3_R2 optimized)
SKIP_WEEKDAYS = [1]  # Tuesday
CAL_TAG = "skipjuloct_skiptue"

# Best filter-variety leads (diagnostic sit-outs on base tapes).
BEST_FILTERS = {
    "MNQ": ("rsi_le30", "rsi_with_side", "ext30_counter"),
    "NQ": ("rsi_le30", "rsi_with_side", "ext30_counter"),
    "NAS100": ("ext30_counter", "rsi_with_side", "fib70_cont"),
}


@dataclass(frozen=True)
class SizeCell:
    tag: str
    entry: int
    dd30: int
    dd50: int
    note: str


SIZINGS: Tuple[SizeCell, ...] = (
    SizeCell("S_1_0_0", 1, 0, 0, "1/0/0 target + 1R stop"),
    SizeCell("S_0_1_0", 1, 1, 0, "0/1/0 all @ 30% DD"),
    SizeCell("S_0_0_1", 1, 0, 1, "0/0/1 all @ 50% DD"),
    SizeCell("S_1_1_1", 3, 1, 1, "1/1/1 one unit each tranche"),
)


@dataclass(frozen=True)
class Instr:
    key: str
    instrument: str
    tick: float
    pv: float
    kind: str  # mnq | nq | fx


INSTRUMENTS: Tuple[Instr, ...] = (
    Instr("mnq", "MNQ", 0.25, 2.0, "mnq"),
    Instr("nq", "NQ", 0.25, 20.0, "nq"),
    Instr("nas100", "NAS100", 0.1, 1.0, "fx"),
)

OPTIMIZED_REFS = {
    "MNQ": (
        REPO
        / "live/state/mnq_monday_or_m3_s3_r2_optimized/states/mnq_monday_or_m3_s3_r2_skipjuloct_skiptue",
        "M3_S3_R2 + Jul/Oct + Tue",
    ),
    "NQ": (
        REPO
        / "live/state/nq_monday_or_m3_s3_r2_optimized/states/nq_monday_or_m3_s3_r2_skipjuloct_skiptue",
        "M3_S3_R2 + Jul/Oct + Tue",
    ),
    "NAS100": (
        REPO
        / "live/state/nasdaq_monday_monthly_native_or_width/states/nas100_monday_or_m3_s3_r2_skipjuloct_skiptue",
        "M3_S3_R2 + Jul/Oct + Tue",
    ),
}


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _cfg(
    instr: Instr,
    cell: SizeCell,
    *,
    entry_rsi_max: Optional[float] = None,
    entry_rsi_with_side: bool = False,
    calendar_skip: bool = False,
) -> str:
    cfg: Dict[str, Any] = {
        "tick_size": instr.tick,
        "entry_qty": cell.entry,
        "dd30_qty": cell.dd30,
        "dd50_qty": cell.dd50,
        "reward_R": 2.0,
        "max_trades_per_week": MAX_TRADES,
        "skip_both_opposed": True,
        "shifted_primary": False,
        "obv_ma": 20,
        "skip_entry_months": list(SKIP_MONTHS) if calendar_skip else [],
        "skip_entry_weekdays": list(SKIP_WEEKDAYS) if calendar_skip else [],
        "entry_rsi_with_side": bool(entry_rsi_with_side),
    }
    if entry_rsi_max is not None:
        cfg["entry_rsi_max"] = float(entry_rsi_max)
    return json.dumps(cfg, sort_keys=True)


def _load_bars(instr: Instr) -> List[Bar]:
    if instr.kind == "mnq":
        return load_mnq_15m_rth(mnq_1m())
    if instr.kind == "nq":
        hub = REPO / "live/state/nq_monday_or_sizing_sweep_broker"
        return load_nq_15m(hub)
    # NAS100 CFD — reuse FX Monday OR loader shape via local 1m.
    one_m = REPO / "fx" / "nas100_1m.csv"
    if not one_m.exists():
        raise FileNotFoundError(one_m)
    # load_15m_bars expects PAIRS key; NAS100 not in PAIRS — build locally.
    bars_by_day = load_fx_1m_by_ny_date(one_m, "NAS100")
    m15 = (
        concat_all_1m(bars_by_day)
        .resample("15min", label="left", closed="left")
        .agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"), volume=("volume", "sum"))
        .dropna(subset=["open"])
    )
    out: List[Bar] = []
    for ts, row in m15.iterrows():
        out.append(
            Bar(
                instrument="NAS100",
                timeframe="15m",
                ts=ts.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ") if hasattr(ts, "tz_convert") else str(ts),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row.get("volume") or 0.0),
                complete=True,
                source=str(one_m),
            )
        )
    return out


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


def _metrics_from_audit(audit) -> Dict[str, float]:
    net = float(audit.net_usd)
    stress = float(audit.intrabar_mtm_dd_usd)
    closed = float(audit.close_mtm_dd_usd)
    ns = net / abs(stress) if stress else 0.0
    return {
        "net_usd": net,
        "stress_dd_usd": stress,
        "close_mtm_dd_usd": closed,
        "ns": ns,
        "trades": int(getattr(audit, "trades", 0) or 0),
    }


def replay_cell(
    instr: Instr,
    bars: Sequence[Bar],
    cell: SizeCell,
    *,
    force: bool,
    tag_suffix: str = "",
    entry_rsi_max: Optional[float] = None,
    entry_rsi_with_side: bool = False,
    calendar_skip: bool = False,
) -> Dict[str, Any]:
    POINT_VALUES[instr.instrument] = instr.pv
    DEFAULT_TICK_SIZE[instr.instrument] = instr.tick
    parts = [instr.key, "monday_or_base", cell.tag.lower()]
    if tag_suffix:
        parts.append(tag_suffix)
    if calendar_skip:
        parts.append(CAL_TAG)
    strategy_id = "_".join(parts)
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
        meta={
            "sizing": cell.tag,
            "note": cell.note,
            "shifted_primary": False,
            "entry_rsi_max": entry_rsi_max,
            "entry_rsi_with_side": entry_rsi_with_side,
            "tag_suffix": tag_suffix,
            "calendar_skip": calendar_skip,
            "skip_entry_months": list(SKIP_MONTHS) if calendar_skip else [],
            "skip_entry_weekdays": list(SKIP_WEEKDAYS) if calendar_skip else [],
        },
    )
    try:
        store = FlatFileStore(state_root, defer_table_writes=True)
        store.ensure()
        instance = StrategyInstance(
            strategy_id=strategy_id,
            strategy_type="monday_or_breakout",
            version="v1",
            instrument=instr.instrument,
            broker_instrument=instr.instrument,
            account_mode="paper",
            enabled=True,
            timeframes="15m",
            max_contracts=cell.entry + 2,
            max_open_orders=24,
            config_json=_cfg(
                instr,
                cell,
                entry_rsi_max=entry_rsi_max,
                entry_rsi_with_side=entry_rsi_with_side,
                calendar_skip=calendar_skip,
            ),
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
        one_m = {
            "MNQ": mnq_1m(),
            "NQ": REPO / "nq/raw/nq_front_1m_20100606_20261114.csv",
            "NAS100": REPO / "fx/nas100_1m.csv",
        }[instr.instrument]
        if not one_m.exists() and instr.instrument == "NQ":
            one_m = REPO / "nq/raw/nq_front_1m_20100606_20261011.csv"
        cal_note = (
            "Jul/Oct + Tue skips; "
            if calendar_skip
            else "no calendar skips; "
        )
        audit = audit_units(
            name="%s Monday OR base %s%s"
            % (instr.instrument, cell.tag, ("+" + CAL_TAG) if calendar_skip else ""),
            slug=strategy_id,
            source=fills_path,
            bar_source=one_m,
            bars=audit_bars,
            units=units,
            instrument=instr.instrument,
            notes="Base Monday OR v2b-like; fee $1.50; 1-tick slip; %sno shifted." % cal_note,
            output_root=OUT / "audits" / strategy_id,
            fee_per_unit=FEE,
        )
        m = _metrics_from_audit(audit)
        # Prefer campaign count from fills when audit lacks n_trades
        camps = _campaigns_from_fills(fills_path, instr.pv)
        if not camps.empty:
            m["trades"] = int(len(camps))
            m["closed_ns"] = float(_score(camps)["closed_ns"])
            m["closed_net"] = float(_score(camps)["net_usd"])
        else:
            m["closed_ns"] = m["ns"]
            m["closed_net"] = m["net_usd"]
        display_tag = cell.tag
        if tag_suffix:
            display_tag += "+" + tag_suffix
        if calendar_skip:
            display_tag += "+JulOctTue"
        note = cell.note
        if calendar_skip:
            note = "%s; skip Jul/Oct + Tue" % note
        if tag_suffix:
            note = "%s; PIT %s" % (note, tag_suffix)
        m.update(
            {
                "instrument": instr.instrument,
                "tag": display_tag,
                "strategy_id": strategy_id,
                "state_root": str(state_root.relative_to(REPO)),
                "note": note,
                "pit_filter": tag_suffix or "none",
                "calendar_skip": calendar_skip,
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
        )
        _progress(
            "DONE %s net=$%.0f N/S=%.2f trades=%d"
            % (strategy_id, m["net_usd"], m["ns"], m["trades"])
        )
        return m
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        raise


def _load_plain_baseline(instr: Instr, cell: SizeCell) -> Optional[Dict[str, Any]]:
    """Banked plain (no calendar) metrics from the base hub."""
    strategy_id = "%s_monday_or_base_%s" % (instr.key, cell.tag.lower())
    metrics_path = OUT_BASE / "states" / strategy_id / "metrics.json"
    if not metrics_path.exists():
        return None
    m = json.loads(metrics_path.read_text(encoding="utf-8"))
    m.setdefault("instrument", instr.instrument)
    m.setdefault("tag", cell.tag)
    return m


def _write_calendar_summary(
    filtered: Sequence[Dict[str, Any]],
    baselines: Sequence[Dict[str, Any]],
    refs: Sequence[Dict[str, Any]],
) -> str:
    base_by = {(r["instrument"], r["tag"].split("+")[0]): r for r in baselines}
    lines = [
        "# Plain Monday OR + Jul/Oct + Tuesday sit-outs",
        "",
        "Same plain v2b-like sizings as `nasdaq_monday_or_base_v2b_sizing`, with Engine",
        "`skip_entry_months=[7,10]` and `skip_entry_weekdays=[1]` (NY). No shifted primary.",
        "",
        "## Plain baseline → +Jul/Oct/Tue (broker-like)",
        "",
        "| Instrument | Tag | n₀ | net₀ | N/S₀ | n₁ | net₁ | N/S₁ | ΔN/S | Δnet |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    compare_rows: List[Dict[str, Any]] = []
    for r in sorted(filtered, key=lambda x: (x["instrument"], -float(x.get("ns") or 0))):
        base_tag = str(r["tag"]).split("+")[0]
        b = base_by.get((r["instrument"], base_tag), {})
        n0 = int(b.get("trades") or 0)
        net0 = float(b.get("net_usd") or 0)
        ns0 = float(b.get("ns") or 0)
        n1 = int(r.get("trades") or 0)
        net1 = float(r.get("net_usd") or 0)
        ns1 = float(r.get("ns") or 0)
        dns = ns1 - ns0
        dnet = net1 - net0
        lines.append(
            "| %s | `%s` | %d | $%.0f | %.2f | %d | $%.0f | %.2f | %+.2f | $%+.0f |"
            % (r["instrument"], base_tag, n0, net0, ns0, n1, net1, ns1, dns, dnet)
        )
        compare_rows.append(
            {
                "instrument": r["instrument"],
                "tag": base_tag,
                "n0": n0,
                "net0": net0,
                "ns0": ns0,
                "n1": n1,
                "net1": net1,
                "ns1": ns1,
                "delta_ns": dns,
                "delta_net": dnet,
                "state_root": r.get("state_root"),
            }
        )
    lines += ["", "## Optimized references (banked M3_S3_R2 + same calendar)", ""]
    lines += [
        "| Instrument | Tag | n | net | N/S | note |",
        "|---|---|---:|---:|---:|---|",
    ]
    for r in refs:
        lines.append(
            "| %s | `%s` | %d | $%.0f | %.2f | %s |"
            % (
                r["instrument"],
                r["tag"],
                int(r.get("trades") or 0),
                float(r.get("net_usd") or r.get("closed_net") or 0),
                float(r.get("ns") or r.get("closed_ns") or 0),
                r.get("note") or "",
            )
        )
    # Stance from deltas
    lifts = [c for c in compare_rows if c["delta_ns"] > 0.05]
    drops = [c for c in compare_rows if c["delta_ns"] < -0.05]
    best = max(compare_rows, key=lambda c: c["ns1"]) if compare_rows else None
    lines += ["", "## Stance", ""]
    if best:
        lines.append(
            "- Best filtered plain cell: **%s `%s`** N/S **%.2f** (ΔN/S **%+.2f**, Δnet **$%+.0f**)."
            % (best["instrument"], best["tag"], best["ns1"], best["delta_ns"], best["delta_net"])
        )
    lines.append(
        "- Calendar lift on %d/%d cells; drop on %d/%d."
        % (len(lifts), len(compare_rows), len(drops), len(compare_rows))
    )
    if best and best["ns1"] < 3.0:
        lines.append(
            "- Still well below optimized M3_S3_R2 + Jul/Oct+Tue (MNQ 4.54 / NQ 6.42 / NAS100 5.46)."
        )
    lines += [
        "- Diagnostic / risk-throttle lead only until refresh+nulls; **no demo promote** from this alone.",
        "- Hub: `live/state/nasdaq_monday_or_base_juloct_tue/`",
        "",
        "## Filters",
        "",
        "| Gate | Config |",
        "|---|---|",
        "| July + October | `skip_entry_months=[7,10]` |",
        "| Tuesday | `skip_entry_weekdays=[1]` |",
        "",
    ]
    text = "\n".join(lines)
    (OUT / "SUMMARY.md").write_text(text, encoding="utf-8")
    (OUT / "FILTERS.md").write_text(
        "\n".join(
            [
                "# Jul/Oct + Tuesday on plain Monday OR",
                "",
                "| Gate | Config |",
                "|---|---|",
                "| July + October | `skip_entry_months=[7,10]` |",
                "| Tuesday | `skip_entry_weekdays=[1]` |",
                "",
                "Same calendar contract as MNQ/NQ `M3_S3_R2` optimized books.",
                "",
            ]
        ),
        encoding="utf-8",
    )
    if compare_rows:
        pd.DataFrame(compare_rows).to_csv(OUT / "compare.csv", index=False)
    return text


def _ref_metrics(instrument: str) -> Optional[Dict[str, Any]]:
    path, label = OPTIMIZED_REFS[instrument]
    metrics = path / "metrics.json"
    fills = path / "fills.csv"
    if metrics.exists():
        m = json.loads(metrics.read_text(encoding="utf-8"))
        m["tag"] = "OPT_M3_S3_R2"
        m["note"] = label
        m["instrument"] = instrument
        return m
    if not fills.exists():
        return None
    pv = {"MNQ": 2.0, "NQ": 20.0, "NAS100": 1.0}[instrument]
    camps = _campaigns_from_fills(fills, pv)
    sc = _score(camps) if not camps.empty else {"net_usd": 0.0, "closed_ns": 0.0, "trades": 0}
    return {
        "instrument": instrument,
        "tag": "OPT_M3_S3_R2",
        "note": label,
        "net_usd": float(sc["net_usd"]),
        "ns": float(sc["closed_ns"]),
        "closed_ns": float(sc["closed_ns"]),
        "trades": int(sc["trades"]),
        "state_root": str(path.relative_to(REPO)),
    }


def _filter_sitouts(instr: Instr, cell: SizeCell, metrics: Dict[str, Any]) -> List[Dict[str, Any]]:
    state_root = REPO / metrics["state_root"]
    book = Book(
        "%s_base_%s" % (instr.key, cell.tag.lower()),
        "%s base %s" % (instr.instrument, cell.tag),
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
        # Persist campaigns for annotate / later PIT work
        camps_out = camps[["trade_id", "entry_ts", "net_usd", "side"]].copy()
        camps_out.to_csv(state_root / "campaigns.csv", index=False)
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
    rows = []
    menu = {f.key: f for f in filter_menu()}
    for key in BEST_FILTERS[instr.instrument]:
        spec = menu[key]
        mask = spec.mask_fn(annotated).fillna(False)
        kept = annotated.loc[mask]
        sc = _score(kept if not kept.empty else annotated.iloc[0:0])
        rows.append(
            {
                "instrument": instr.instrument,
                "tag": cell.tag,
                "filter": key,
                "n": int(sc["trades"]),
                "net_usd": float(sc["net_usd"]),
                "closed_ns": float(sc["closed_ns"]),
                "delta_ns": float(sc["closed_ns"] - base["closed_ns"]),
                "base_ns": float(base["closed_ns"]),
                "base_net": float(base["net_usd"]),
                "base_n": int(base["trades"]),
            }
        )
    return rows


def _write_summary(
    rows: Sequence[Dict[str, Any]],
    filter_rows: Sequence[Dict[str, Any]],
    refs: Sequence[Dict[str, Any]],
) -> str:
    lines = [
        "# Base Monday OR (v2b-like sizing) vs optimized",
        "",
        "Plain Monday OR: no Jul/Oct/Tue skips, **no shifted primary**, HTF both-opposed on,",
        "`max_trades_per_week=3`. Sizings map to entry/dd30/dd50 (+ 1R stop remainder).",
        "",
        "## Broker-like base books",
        "",
        "| Instrument | Tag | n | net | N/S (MTM) | closed N/S | note |",
        "|---|---|---:|---:|---:|---:|---|",
    ]
    for r in sorted(rows, key=lambda x: (x["instrument"], -float(x.get("ns") or 0))):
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
    lines += ["", "## Optimized references (banked)", ""]
    lines += [
        "| Instrument | Tag | n | net | N/S | note |",
        "|---|---|---:|---:|---:|---|",
    ]
    for r in refs:
        lines.append(
            "| %s | `%s` | %d | $%.0f | %.2f | %s |"
            % (
                r["instrument"],
                r["tag"],
                int(r.get("trades") or 0),
                float(r.get("net_usd") or r.get("closed_net") or 0),
                float(r.get("ns") or r.get("closed_ns") or 0),
                r.get("note") or "",
            )
        )
    if filter_rows:
        lines += [
            "",
            "## Filter sit-outs on base tapes (diagnostic; not Engine re-time)",
            "",
            "| Instrument | Tag | Filter | n | net | closed N/S | ΔN/S vs base |",
            "|---|---|---|---:|---:|---:|---:|",
        ]
        for r in sorted(filter_rows, key=lambda x: (x["instrument"], x["tag"], -x["delta_ns"])):
            lines.append(
                "| %s | `%s` | %s | %d | $%.0f | %.2f | %+.2f |"
                % (
                    r["instrument"],
                    r["tag"],
                    r["filter"],
                    r["n"],
                    r["net_usd"],
                    r["closed_ns"],
                    r["delta_ns"],
                )
            )
    lines += [
        "",
        "## Stance",
        "",
        "- Base `S_*` books are plain Monday OR (v2b-like scaleouts), not the optimized M3/S3/R2 ladder.",
        "- Filter rows are campaign sit-outs; PIT Engine gates are a follow-up on the best cells.",
        "- Hub: `live/state/nasdaq_monday_or_base_v2b_sizing/`",
        "",
    ]
    text = "\n".join(lines)
    (OUT / "SUMMARY.md").write_text(text, encoding="utf-8")
    return text


def run(
    *,
    email: bool = False,
    force: bool = False,
    instruments: Optional[Sequence[str]] = None,
    calendar_skip: bool = False,
) -> int:
    global OUT
    OUT = OUT_CAL if calendar_skip else OUT_BASE
    OUT.mkdir(parents=True, exist_ok=True)
    if not calendar_skip:
        (OUT / "annotated").mkdir(parents=True, exist_ok=True)
    want = {x.upper() for x in instruments} if instruments else None
    instrs = [i for i in INSTRUMENTS if want is None or i.instrument in want or i.key.upper() in want]

    preflight = {
        "family": (
            "nasdaq_monday_or_base_juloct_tue"
            if calendar_skip
            else "nasdaq_monday_or_base_v2b_sizing"
        ),
        "sizings": [s.tag for s in SIZINGS],
        "shifted_primary": False,
        "calendar_skips": calendar_skip,
        "skip_entry_months": list(SKIP_MONTHS) if calendar_skip else [],
        "skip_entry_weekdays": list(SKIP_WEEKDAYS) if calendar_skip else [],
        "max_trades_per_week": MAX_TRADES,
        "instruments": [i.instrument for i in instrs],
        "filters_diagnostic": None if calendar_skip else BEST_FILTERS,
        "baseline_hub": str(OUT_BASE.relative_to(REPO)) if calendar_skip else None,
    }
    (OUT / "run_manifest.json").write_text(json.dumps(preflight, indent=2), encoding="utf-8")

    all_rows: List[Dict[str, Any]] = []
    filter_rows: List[Dict[str, Any]] = []
    refs: List[Dict[str, Any]] = []
    baselines: List[Dict[str, Any]] = []

    for instr in instrs:
        _progress("LOAD_BARS %s" % instr.instrument)
        bars = _load_bars(instr)
        _progress("BARS %s n=%d" % (instr.instrument, len(bars)))
        ref = _ref_metrics(instr.instrument)
        if ref:
            refs.append(ref)
        for cell in SIZINGS:
            if calendar_skip:
                base = _load_plain_baseline(instr, cell)
                if base:
                    baselines.append(base)
                _progress("START %s %s +Jul/Oct/Tue" % (instr.instrument, cell.tag))
                m = replay_cell(instr, bars, cell, force=force, calendar_skip=True)
                all_rows.append(m)
                continue
            _progress("START %s %s" % (instr.instrument, cell.tag))
            m = replay_cell(instr, bars, cell, force=force)
            all_rows.append(m)
            filter_rows.extend(_filter_sitouts(instr, cell, m))

        if calendar_skip:
            continue
        # PIT Engine gates on best plain sizing (S_1_1_1) — causal RSI, not sit-out.
        best = next(s for s in SIZINGS if s.tag == "S_1_1_1")
        for suffix, kwargs in (
            ("rsi_le30", {"entry_rsi_max": 30.0}),
            ("rsi_with_side", {"entry_rsi_with_side": True}),
        ):
            _progress("START %s %s PIT %s" % (instr.instrument, best.tag, suffix))
            m = replay_cell(
                instr,
                bars,
                best,
                force=force,
                tag_suffix=suffix,
                **kwargs,
            )
            all_rows.append(m)

    # CSV dumps
    pd.DataFrame(all_rows).to_csv(OUT / "summary.csv", index=False)
    if calendar_skip:
        text = _write_calendar_summary(all_rows, baselines, refs)
        subject = "potions: Plain Monday OR + Jul/Oct/Tue complete"
        attachments = [OUT / "summary.csv"]
        if (OUT / "compare.csv").exists():
            attachments.append(OUT / "compare.csv")
    else:
        if filter_rows:
            pd.DataFrame(filter_rows).to_csv(OUT / "filter_sitouts.csv", index=False)
        text = _write_summary(all_rows, filter_rows, refs)
        subject = "potions: Monday OR base v2b-like sizing complete"
        attachments = [OUT / "summary.csv"] + (
            [OUT / "filter_sitouts.csv"] if (OUT / "filter_sitouts.csv").exists() else []
        )
    (OUT / "EMAIL.txt").write_text(text, encoding="utf-8")
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps(
            {
                "ok": True,
                "n_cells": len(all_rows),
                "calendar_skip": calendar_skip,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    if email:
        send_email(
            subject=subject,
            body=text,
            html="<html><body><pre style='white-space:pre-wrap'>%s</pre></body></html>"
            % html.escape(text),
            attachments=attachments,
        )
    _progress("COMPLETE")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--email", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument(
        "--calendar-skip",
        action="store_true",
        help="Replay plain S_* with Jul/Oct + Tuesday skips → nasdaq_monday_or_base_juloct_tue",
    )
    p.add_argument("--instruments", nargs="*", default=None, help="MNQ NQ NAS100")
    args = p.parse_args(argv)
    out = OUT_CAL if args.calendar_skip else OUT_BASE
    try:
        return run(
            email=args.email,
            force=args.force,
            instruments=args.instruments,
            calendar_skip=args.calendar_skip,
        )
    except Exception:
        err = traceback.format_exc()
        out.mkdir(parents=True, exist_ok=True)
        (out / "FAILURE.txt").write_text(err, encoding="utf-8")
        try:
            send_email(
                subject="potions: Plain Monday OR + Jul/Oct/Tue FAILED"
                if args.calendar_skip
                else "potions: Monday OR base v2b-like sizing FAILED",
                body=err[-4000:],
            )
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
