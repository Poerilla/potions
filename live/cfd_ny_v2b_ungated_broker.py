"""Engine+PaperBroker replay of NY ungated v2b S_1_1_1 on US30 and SPX500 CFDs.

Matches the running demo contract: oco_then_reverse, entry 3 / TP1 1 / TP2 1,
no regime filter, 1m RTH bars, 1-tick slip, $1.50 fee, synthetic half-spread.

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.cfd_ny_v2b_ungated_broker --email
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import pandas as pd

from .engine import Engine
from .models import Bar, StrategyInstance, as_row
from .notify_email import send_email
from .replay_audit import POINT_VALUES
from .run_ledger import begin_run, complete_run, fail_run
from .spread_model import SpreadModel
from .store import FlatFileStore
from .v2b_strategy_replay import AuditBar, fast_intraday_audit, units_from_v2b_fills

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live/state/cfd_ny_v2b_ungated_broker"
NY = "America/New_York"
FEE_PER_UNIT = 1.50
TICK_SIZE = 0.1
SLIPPAGE_TICKS = 1.0
MARKETS = (
    ("US30", REPO / "fx/us30_1m.csv"),
    ("SPX500", REPO / "fx/spx500_1m.csv"),
)


def _write_csv(path: Path, rows: List[Dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _pad_close_minutes(group: pd.DataFrame) -> Tuple[pd.DataFrame, int]:
    """Fill missing 15:55–16:00 minutes from the last cash-session close.

    US30 `fx/us30_1m.csv` is contiguous through 15:54 or 15:58 on most days.
    v2b needs a 15:59 strategy callback and a 16:00 broker pass to flatten.
    The pad uses only the last known close, so it does not import a later print.
    """
    clocks = set(group["clock"].astype(str))
    last_clock = max(clocks)
    if last_clock < "15:54" or ("15:59" in clocks and "16:00" in clocks):
        return group, 0
    last = group.sort_values("ts").iloc[-1]
    last_ts = pd.Timestamp(last.ts)
    pads = []
    for clock in ("15:55", "15:56", "15:57", "15:58", "15:59", "16:00"):
        if clock in clocks or clock <= last_clock:
            continue
        hh, mm = (int(part) for part in clock.split(":"))
        ts = last_ts.replace(hour=hh, minute=mm, second=0, microsecond=0)
        row = last.copy()
        row["ts"] = ts
        row["clock"] = clock
        row["open"] = float(last.close)
        row["high"] = float(last.close)
        row["low"] = float(last.close)
        row["close"] = float(last.close)
        row["volume"] = 0.0
        pads.append(row)
    if not pads:
        return group, 0
    out = pd.concat([group, pd.DataFrame(pads)], ignore_index=True).sort_values("ts")
    return out, len(pads)


def _load_complete_rth(path: Path, instrument: str) -> Tuple[List[AuditBar], List[Bar], List[str], Dict[str, int]]:
    pieces: List[pd.DataFrame] = []
    usecols = ["ts_event", "open", "high", "low", "close", "volume"]
    for chunk in pd.read_csv(path, usecols=usecols, chunksize=100_000):
        utc = pd.to_datetime(chunk["ts_event"], utc=True, errors="coerce")
        local = utc.dt.tz_convert(NY)
        day = local.dt.strftime("%Y-%m-%d")
        clock = local.dt.strftime("%H:%M")
        keep = clock.between("09:30", "16:00")
        if not keep.any():
            continue
        part = chunk.loc[keep].copy()
        part["ts"] = local.loc[keep]
        part["session_date"] = day.loc[keep]
        part["clock"] = clock.loc[keep]
        pieces.append(part)
    if not pieces:
        raise RuntimeError("no RTH bars in %s" % path)
    frame = pd.concat(pieces, ignore_index=True).sort_values("ts")
    for col in ("open", "high", "low", "close", "volume"):
        frame[col] = pd.to_numeric(frame[col], errors="coerce")
    frame = frame.dropna(subset=["ts", "open", "high", "low", "close"])

    eligible: List[str] = []
    padded_sessions = 0
    padded_bars = 0
    kept: List[pd.DataFrame] = []
    for day, group in frame.groupby("session_date", sort=True):
        clocks = set(group["clock"].astype(str))
        or_count = int(group["clock"].between("09:30", "09:44").sum())
        last_clock = max(clocks) if clocks else ""
        complete = or_count == 15 and "09:30" in clocks and last_clock >= "15:54"
        if not complete:
            continue
        padded, n_pad = _pad_close_minutes(group)
        clocks_after = set(padded["clock"].astype(str))
        if "15:59" not in clocks_after or "16:00" not in clocks_after:
            continue
        eligible.append(str(day))
        kept.append(padded)
        if n_pad:
            padded_sessions += 1
            padded_bars += n_pad
    if not kept:
        raise RuntimeError("no complete RTH sessions in %s" % path)
    frame = pd.concat(kept, ignore_index=True).sort_values("ts")

    audit_bars: List[AuditBar] = []
    engine_bars: List[Bar] = []
    for row in frame.itertuples(index=False):
        ts = pd.Timestamp(row.ts).isoformat()
        audit_bars.append(AuditBar(ts, float(row.open), float(row.high), float(row.low), float(row.close)))
        engine_bars.append(
            Bar(
                instrument=instrument,
                timeframe="1m",
                ts=ts,
                open=float(row.open),
                high=float(row.high),
                low=float(row.low),
                close=float(row.close),
                volume=float(row.volume or 0.0),
                complete=True,
                source=str(path),
            )
        )
    coverage = {
        "eligible_sessions": len(eligible),
        "padded_sessions": padded_sessions,
        "padded_bars": padded_bars,
    }
    return audit_bars, engine_bars, eligible, coverage


def replay_market(instrument: str, bar_path: Path, output: Path) -> Dict[str, object]:
    strategy_id = "%s_ny_v2b_ungated_S_1_1_1" % instrument.lower()
    state_root = output / "states" / strategy_id
    if state_root.exists():
        shutil.rmtree(state_root)
    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    config = {
        "mode": "oco_then_reverse",
        "entry_qty": 3,
        "tp1_qty": 1,
        "tp2_qty": 1,
        "tick_size": TICK_SIZE,
        "rth_start": "09:30",
        "or_end": "09:45",
        "or_bars": 15,
        "eod_cutoff": "15:59",
        "eod_order_type": "market",
        "use_regime_filter": False,
        "prior_opposite_only": False,
        "use_or_width_normal_filter": False,
        "record_levels": False,
    }
    instance = StrategyInstance(
        strategy_id=strategy_id,
        strategy_type="v2b_scaleout",
        version="v1",
        instrument=instrument,
        broker_instrument=instrument,
        account_mode="paper",
        enabled=True,
        timeframes="1m",
        max_contracts=3,
        max_open_orders=24,
        config_json=json.dumps(config, sort_keys=True),
    )
    store.write_table("strategy_instances", [as_row(instance)])
    POINT_VALUES.setdefault(instrument, 1.0)
    audit_bars, engine_bars, eligible, coverage = _load_complete_rth(bar_path, instrument)
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        slippage_ticks=SLIPPAGE_TICKS,
        tick_size={instrument: TICK_SIZE},
        spread_model=SpreadModel(tick_size=TICK_SIZE),
        directional_adverse_path=True,
    )
    for bar in engine_bars:
        engine.process_bar(bar)
    store.flush_tables()
    units = units_from_v2b_fills(state_root / "fills.csv", strategy_id)
    audit = fast_intraday_audit(
        strategy_id=strategy_id,
        state_root=state_root,
        bars=list(audit_bars),
        units=list(units),
        instrument=instrument,
        fee_per_unit=FEE_PER_UNIT,
    )
    stress = float(audit["intrabar_stress_dd_usd"])
    net = float(audit["net_usd"])
    return {
        "instrument": instrument,
        "strategy_id": strategy_id,
        "sessions": len(eligible),
        "trades": len({unit.trade_id for unit in units}),
        "units": len(units),
        "net_usd": net,
        "closed_dd_usd": float(audit["closed_dd_usd"]),
        "stress_dd_usd": stress,
        "ns": (net / abs(stress)) if stress else 0.0,
        "win_rate": float(audit["win_rate"]),
        "profit_factor": float(audit["profit_factor"]),
        "replay_start": audit_bars[0].ts if audit_bars else "",
        "replay_end": audit_bars[-1].ts if audit_bars else "",
        "padded_sessions": int(coverage["padded_sessions"]),
        "padded_bars": int(coverage["padded_bars"]),
        "state_root": str(state_root.relative_to(REPO)),
        "equity_curve": str((state_root / "equity_curve.csv").relative_to(REPO)),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--markets", nargs="*", default=["US30", "SPX500"])
    args = ap.parse_args()
    HUB.mkdir(parents=True, exist_ok=True)
    wanted = {name.upper() for name in args.markets}
    rows: List[Dict[str, object]] = []
    try:
        for instrument, path in MARKETS:
            if instrument not in wanted:
                continue
            rid = begin_run(
                run_class="broker_like",
                variant_slug="%s_ny_v2b_ungated_S_1_1_1" % instrument.lower(),
                instrument=instrument,
                hub_path=str(HUB.relative_to(REPO)),
                engine="Engine+PaperBroker",
                notes="NY ungated v2b S_1_1_1 CFD broker replay for basket A4",
            )
            try:
                row = replay_market(instrument, path, HUB)
                complete_run(
                    rid,
                    net_usd=float(row["net_usd"]),
                    stress_dd_usd=float(row["stress_dd_usd"]),
                    close_mtm_dd_usd=float(row["closed_dd_usd"]),
                    ns=float(row["ns"]),
                    trades=int(row["trades"]),
                    units=int(row["units"]),
                    replay_start=str(row["replay_start"]),
                    replay_end=str(row["replay_end"]),
                    equity_curve_path=REPO / str(row["equity_curve"]),
                )
                rows.append(row)
                print(json.dumps(row, indent=2), flush=True)
            except Exception as exc:
                fail_run(rid, notes="%s\n%s" % (exc, traceback.format_exc()))
                raise
        _write_csv(HUB / "summary.csv", rows)
        lines = [
            "# CFD NY ungated v2b S_1_1_1 broker replay",
            "",
            "Demo-contract books for basket A4. Complete RTH sessions only.",
            "",
            "| Instrument | Sessions | Trades | Net | Stress DD | N/S |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for row in rows:
            lines.append(
                "| %s | %d | %d | $%.0f | $%.0f | %.2f |"
                % (
                    row["instrument"],
                    int(row["sessions"]),
                    int(row["trades"]),
                    float(row["net_usd"]),
                    float(row["stress_dd_usd"]),
                    float(row["ns"]),
                )
            )
        (HUB / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (HUB / "RUN_COMPLETE.json").write_text(
            json.dumps(
                {"complete": True, "ts": datetime.now(timezone.utc).isoformat(), "rows": rows},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        if args.email:
            send_email(
                subject="potions: CFD NY v2b ungated broker replay complete",
                body=(HUB / "SUMMARY.md").read_text(encoding="utf-8") + "\nHub: %s\n" % HUB,
            )
    except Exception:
        if args.email:
            send_email(
                subject="potions: CFD NY v2b ungated broker replay FAILED",
                body=traceback.format_exc(),
            )
        raise


if __name__ == "__main__":
    main()
