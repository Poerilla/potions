"""Broker-like replay: 15-minute NY opening range versus the 5-minute SMA150.

One runner (S_0_0_1). If the completed range sits entirely above the average,
buy a touch of that average. If it sits entirely below, sell the touch. The
stop is half the range or the whole range. Hold to the close.

NQ uses the front-month minute file from 2010-06-06. MNQ uses the minute file
from 2021-03-04. NFP days stay inside the full result and are also reported
on their own.

  python -m live.sma150_or_touch_replay --email
  python -m live.sma150_or_touch_replay --market nq --until 2024-01-20
"""

from __future__ import annotations

import argparse
import json
import shutil
from datetime import date, time, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import pandas as pd

from .engine import Engine
from .models import Bar, StrategyInstance, as_row
from .notifications import NullNotificationSink
from .replay_audit import POINT_VALUES
from .replay_realism import hardened_replay_engine_kwargs
from .run_ledger import begin_run, complete_run, fail_run
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider
from .v2b_strategy_replay import AuditBar, fast_intraday_audit, units_from_v2b_fills

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "sma150_or_touch"
CALENDAR = REPO / "data" / "validation" / "us_macro_event_calendar_2010_2026.csv"
DSR = "TRL-2026-00207"
NY = "America/New_York"
MARKETS = {
    "nq": {
        "path": REPO / "nq" / "raw" / "nq_front_1m_20100606_20261114.csv",
        "prefix": "NQ",
        "point": 20.0,
        "start": date(2010, 6, 6),
    },
    "mnq": {
        "path": REPO / "mnq" / "raw" / "mnq_1m_latest.csv",
        "prefix": "MNQ",
        "point": 2.0,
        "start": date(2021, 3, 3),
    },
}
STOPS = (0.5, 1.0)


def _utc_z(ts: pd.Timestamp) -> str:
    t = pd.Timestamp(ts)
    if t.tzinfo is None:
        t = t.tz_localize(NY)
    return t.tz_convert("UTC").isoformat().replace("+00:00", "Z")


def _session_day(ts: pd.Series) -> pd.Series:
    day = ts.dt.normalize()
    return day.where(ts.dt.hour < 18, day + pd.Timedelta(days=1))


def _mark_dsr_complete() -> None:
    path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
    out = []
    for ln in path.read_text().splitlines():
        if ln.startswith(DSR + ",") and ",PENDING," in ln:
            ln = ln.replace(",PENDING,", ",COMPLETE,", 1)
        out.append(ln)
    path.write_text("\n".join(out) + "\n")


def load_front(market: str) -> pd.DataFrame:
    cfg = MARKETS[market]
    raw = pd.read_csv(cfg["path"], usecols=["ts_event", "open", "high", "low", "close", "volume", "symbol"])
    raw = raw.loc[~raw["symbol"].astype(str).str.contains("-", regex=False)].copy()
    raw = raw.loc[raw["symbol"].astype(str).str.startswith(cfg["prefix"])].copy()
    raw["ts"] = pd.to_datetime(raw["ts_event"], utc=True).dt.tz_convert(NY)
    raw["session"] = _session_day(raw["ts"])
    vol = raw.groupby(["session", "symbol"], as_index=False)["volume"].sum()
    leaders = vol.sort_values("volume").groupby("session", as_index=False).tail(1)
    out = raw.merge(leaders[["session", "symbol"]], on=["session", "symbol"], how="inner")
    out = (
        out.groupby("ts", as_index=False)
        .agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"), volume=("volume", "sum"))
        .sort_values("ts")
    )
    return out


def to_5m(minutes: pd.DataFrame, start: date, end: date) -> pd.DataFrame:
    frame = minutes.set_index("ts").sort_index()
    frame = frame.loc[(frame.index.date >= start) & (frame.index.date <= end)]
    five = (
        frame.resample("5min", label="left", closed="left")
        .agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"), volume=("volume", "sum"))
        .dropna(subset=["open"])
    )
    halt = (five.index.time >= time(17, 0)) & (five.index.time < time(18, 0))
    return five.loc[~halt]


def _append_dsr() -> None:
    path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
    lines = path.read_text().splitlines()
    if any(ln.startswith(DSR + ",") for ln in lines):
        return
    header = next(ln for ln in lines if ln.startswith("trial_id,"))
    fields = header.split(",")
    row = {k: "" for k in fields}
    row.update(
        {
            "trial_id": DSR,
            "entry_date": date.today().isoformat(),
            "analyst": "cursor",
            "trial_class": "FILTER_EXPLORATION",
            "trial_subclass": "sma150_or_touch_s001",
            "is_independent": "TRUE",
            "market": "NQ,MNQ",
            "replay_window_start": "2010-06-06",
            "replay_window_end": "2026-11-14",
            "replay_type": "FULL_HISTORY",
            "is_oos": "FALSE",
            "parameters_json": json.dumps(
                {"book": "S_0_0_1", "entry": "limit_at_sma150_if_or_does_not_overlap", "stop_or_mult": [0.5, 1.0], "sma": "5m_150"}
            ),
            "fixed_parameters_ref": "live/strategies/sma150_or_touch.py",
            "num_params_varied": "1",
            "counts_toward_dsr": "TRUE",
            "counts_toward_permutation_test": "FALSE",
            "dsr_weight": "1.00",
            "status": "PENDING",
            "notes": "OR entirely above or below 5m SMA150, touch entry, runner only, stop 0.5x or 1x OR. NFP reported inside and apart.",
            "disclosure_review": "FALSE",
        }
    )
    import csv
    with path.open("a", newline="") as fh:
        csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore").writerow(row)


def _nfp_dates() -> set:
    cal = pd.read_csv(CALENDAR)
    return set(pd.to_datetime(cal.loc[cal["event_type"] == "NFP", "date"]).dt.date)


def _session_stamp(ts: pd.Timestamp) -> pd.Timestamp:
    day = ts.normalize()
    if ts.hour >= 18:
        return day + pd.Timedelta(days=1)
    return day


def _replay(engine: Engine, five: pd.DataFrame, minutes: pd.DataFrame, instrument: str, label: str) -> List[AuditBar]:
    one = minutes.set_index("ts").sort_index()
    idx = one.index
    audit: List[AuditBar] = []
    cursor: Optional[pd.Timestamp] = None
    rows = list(five.itertuples())
    n = len(rows)

    def replay_until(start: pd.Timestamp, end: pd.Timestamp) -> None:
        lo = int(idx.searchsorted(start, side="left"))
        hi = int(idx.searchsorted(end, side="left"))
        if lo >= hi:
            return
        sl = one.iloc[lo:hi]
        for ts, o, h, l, c, vol in zip(sl.index, sl["open"], sl["high"], sl["low"], sl["close"], sl["volume"]):
            engine.process_bar(
                Bar(
                    instrument=instrument,
                    timeframe="1m",
                    ts=_utc_z(ts),
                    open=float(o),
                    high=float(h),
                    low=float(l),
                    close=float(c),
                    volume=float(vol),
                    complete=True,
                    source=label,
                )
            )

    for i, row in enumerate(rows):
        left = pd.Timestamp(row.Index)
        complete = left + pd.Timedelta(minutes=5)
        nxt = pd.Timestamp(rows[i + 1].Index) if i + 1 < n else None
        session_last = nxt is None or (nxt - complete) > pd.Timedelta(minutes=30) or _session_stamp(left) != _session_stamp(nxt)
        t = left.time()
        # The 09:40 bar arms the limit with live_after 09:45, so the first
        # fill window is the 09:45 bar. Overnight bars only update the average.
        if cursor is not None and time(9, 45) <= t < time(16, 5):
            replay_until(cursor, complete)
        rth = time(9, 30) <= t < time(16, 0)
        source = label + ("|session_last" if session_last and rth else "")
        ts = _utc_z(left)
        engine.process_bar(
            Bar(
                instrument=instrument,
                timeframe="5m",
                ts=ts,
                open=float(row.open),
                high=float(row.high),
                low=float(row.low),
                close=float(row.close),
                volume=float(row.volume),
                complete=True,
                source=source,
            ),
            broker_fills=False,
        )
        if session_last and rth:
            engine.process_bar(
                Bar(
                    instrument=instrument,
                    timeframe="1m",
                    ts=_utc_z(complete),
                    open=float(row.close),
                    high=float(row.close),
                    low=float(row.close),
                    close=float(row.close),
                    volume=0.0,
                    complete=True,
                    source=label + "|halt_fill",
                )
            )
        cursor = complete
        if rth:
            audit.append(AuditBar(ts, float(row.open), float(row.high), float(row.low), float(row.close)))
        if (i + 1) % 20000 == 0 or i + 1 == n:
            print("  %s 5m %d/%d" % (label, i + 1, n), flush=True)
    return audit


def _entry_day(unit) -> date:
    ts = pd.Timestamp(unit.entry_ts)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return ts.tz_convert(NY).date()


def _finite(value: float) -> float:
    if value != value or value == float("inf") or value == float("-inf"):
        return 0.0
    return float(value)


def _subset_metrics(units, audit, instrument: str, keep_dates: Optional[set], out_dir: Path) -> dict:
    chosen = units
    if keep_dates is not None:
        chosen = [unit for unit in units if _entry_day(unit) in keep_dates]
    if not chosen:
        return {"trades": 0, "net_usd": 0.0, "stress_dd_usd": 0.0, "close_dd_usd": 0.0, "ns": 0.0, "win_rate": 0.0, "profit_factor": 0.0}
    audit_out = fast_intraday_audit(
        strategy_id="sma150_or_touch",
        state_root=out_dir,
        bars=audit,
        units=chosen,
        instrument=instrument,
        fee_per_unit=1.50,
    )
    net = float(audit_out.get("net_usd") or 0.0)
    stress = float(audit_out.get("intrabar_stress_dd_usd") or 0.0)
    return {
        "trades": len(chosen),
        "net_usd": net,
        "stress_dd_usd": stress,
        "close_dd_usd": float(audit_out.get("closed_dd_usd") or 0.0),
        "ns": (net / abs(stress)) if stress else 0.0,
        "win_rate": float(audit_out.get("win_rate") or 0.0),
        "profit_factor": _finite(float(audit_out.get("profit_factor") or 0.0)),
    }


def _relation_counts(path: Path) -> dict:
    counts = {"above": 0, "below": 0, "overlap": 0, "not_ready": 0, "incomplete_or": 0}
    if not path.exists() or path.stat().st_size == 0:
        return counts
    frame = pd.read_csv(path)
    if "metadata_json" not in frame.columns:
        return counts
    for raw in frame["metadata_json"].dropna():
        try:
            relation = json.loads(raw).get("relation", "")
        except (TypeError, ValueError):
            continue
        if relation in counts:
            counts[relation] += 1
    return counts


def run_one(market: str, stop_mult: float, minutes: pd.DataFrame, start: date, end: date, nfp: set, ledger: bool = True) -> dict:
    instrument = market.upper()
    POINT_VALUES[instrument] = MARKETS[market]["point"]
    slug = "%s_s001_stop_%s" % (market, ("0_5" if stop_mult == 0.5 else "1"))
    state_root = HUB / "states" / slug
    if state_root.exists():
        shutil.rmtree(state_root)
    rid = ""
    if ledger:
        rid = begin_run(
            run_class="broker_like",
            variant_slug=slug,
            instrument=instrument,
            hub_path=str(HUB.relative_to(REPO)),
            dsr_trial_id=DSR,
            meta={"book": "S_0_0_1", "stop_or_mult": stop_mult, "market": market},
        )
    try:
        five = to_5m(minutes, start, end)
        print("%s stop %s 5m bars %d" % (instrument, stop_mult, len(five)), flush=True)
        store = FlatFileStore(state_root, defer_table_writes=True)
        store.ensure()
        payload = {"tick_size": 0.25, "entry_qty": 1, "stop_or_mult": stop_mult, "sma_period": 150}
        store.write_table(
            "strategy_instances",
            [
                as_row(
                    StrategyInstance(
                        strategy_id=slug,
                        strategy_type="sma150_or_touch",
                        version="v1",
                        instrument=instrument,
                        broker_instrument=instrument,
                        account_mode="paper",
                        enabled=True,
                        timeframes="5m",
                        max_contracts=2,
                        max_open_orders=8,
                        config_json=json.dumps(payload, sort_keys=True),
                    )
                )
            ],
        )
        engine = Engine(
            store=store,
            persist_bars=False,
            persist_health=False,
            tick_size={instrument: 0.25},
            notification_sink=NullNotificationSink(),
            verification_provider=QuietPaperVerificationProvider(),
            emit_order_alerts=False,
            broker_log_events=False,
            broker_persist_modifications=False,
            causality_mode="strict",
            **hardened_replay_engine_kwargs(slippage_ticks=1.0),
        )
        window = minutes.loc[(minutes["ts"].dt.date >= start - timedelta(days=1)) & (minutes["ts"].dt.date <= end)]
        audit = _replay(engine, five, window, instrument, slug)
        store.flush_tables()
        units = units_from_v2b_fills(state_root / "fills.csv", slug)
        full = _subset_metrics(units, audit, instrument, None, state_root)
        nfp_m = _subset_metrics(units, audit, instrument, nfp, state_root / "nfp")
        other_dates = {_entry_day(unit) for unit in units} - nfp
        other = _subset_metrics(units, audit, instrument, other_dates, state_root / "other")
        relations = _relation_counts(state_root / "feature_snapshots.csv")
        result = {
            "market": instrument,
            "book": "S_0_0_1",
            "stop_or_mult": stop_mult,
            "window_start": str(start),
            "window_end": str(end),
            **{"all_%s" % k: v for k, v in full.items()},
            **{"nfp_%s" % k: v for k, v in nfp_m.items()},
            **{"other_%s" % k: v for k, v in other.items()},
            **relations,
        }
        (state_root / "metrics.json").write_text(json.dumps(result, indent=2, default=str) + "\n")
        if ledger:
            complete_run(
                rid,
                net_usd=full["net_usd"],
                stress_dd_usd=full["stress_dd_usd"],
                close_mtm_dd_usd=full["close_dd_usd"],
                ns=full["ns"],
                trades=full["trades"],
                replay_start=str(start),
                replay_end=str(end),
                meta=result,
            )
        print("%s stop %s net %.0f trades %d" % (instrument, stop_mult, full["net_usd"], full["trades"]), flush=True)
        return result
    except Exception as exc:
        if ledger and rid:
            fail_run(rid, notes=str(exc))
        raise


def _write_summary(rows: List[dict]) -> str:
    lines = [
        "# SMA150 opening-range touch",
        "",
        "Book S_0_0_1: one runner, no targets, flat at the close. The 09:30–09:45 range must sit entirely above the 5-minute SMA150 for a long, or entirely below it for a short. The entry is a limit at that average. The stop is the opening-range width times the multiple, measured from the fill. NFP days are inside the full result and also shown alone.",
        "",
        "| Market | Stop | Book | Trades | Net | Stress | N/S | Win% | PF | NFP trades | NFP net | Other trades | Other net |",
        "|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        lines.append(
            "| %s | %.1f OR | %s | %d | %.0f | %.0f | %.2f | %.1f%% | %.2f | %d | %.0f | %d | %.0f |"
            % (
                row["market"],
                row["stop_or_mult"],
                row["book"],
                row["all_trades"],
                row["all_net_usd"],
                row["all_stress_dd_usd"],
                row["all_ns"],
                row["all_win_rate"],
                row["all_profit_factor"],
                row["nfp_trades"],
                row["nfp_net_usd"],
                row["other_trades"],
                row["other_net_usd"],
            )
        )
    lines.append("")
    lines.append("| Market | Stop | Above | Below | Overlap skip | Not ready | Incomplete OR |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|")
    for row in rows:
        lines.append(
            "| %s | %.1f OR | %d | %d | %d | %d | %d |"
            % (
                row["market"],
                row["stop_or_mult"],
                row.get("above", 0),
                row.get("below", 0),
                row.get("overlap", 0),
                row.get("not_ready", 0),
                row.get("incomplete_or", 0),
            )
        )
    lines.append("")
    lines.append("The full net includes NFP days. The NFP column is those days alone. The other column is every fill whose entry day is not an NFP day. Hub: `live/state/sma150_or_touch`. Research only. Both stop multiples are reported. Neither is a selected live size.")
    lines.append("")
    text = "\n".join(lines) + "\n"
    (HUB / "SUMMARY.md").write_text(text)
    pd.DataFrame(rows).to_csv(HUB / "summary.csv", index=False)
    return text


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="SMA150 opening-range touch, broker-like.")
    parser.add_argument("--market", choices=["nq", "mnq", "both"], default="both")
    parser.add_argument("--since", default="", help="Optional inclusive start date. Defaults to the file start.")
    parser.add_argument("--until", default="", help="Optional inclusive end date for a short pass.")
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    HUB.mkdir(parents=True, exist_ok=True)
    full = not args.until and not args.since
    if full:
        _append_dsr()
    markets = ["nq", "mnq"] if args.market == "both" else [args.market]
    nfp = _nfp_dates()
    rows = []
    for market in markets:
        print("loading", market, flush=True)
        minutes = load_front(market)
        start = pd.Timestamp(args.since).date() if args.since else MARKETS[market]["start"]
        end = pd.Timestamp(args.until).date() if args.until else minutes["ts"].max().date()
        for mult in STOPS:
            rows.append(run_one(market, mult, minutes, start, end, nfp, ledger=full))
        del minutes
    text = _write_summary(rows)
    (HUB / "EMAIL.txt").write_text(text)
    if full:
        _mark_dsr_complete()
    print(text)
    if args.email:
        from .notify_email import send_email
        send_email(subject="potions: SMA150 opening-range touch, NQ and MNQ", body=text)


if __name__ == "__main__":
    main()
