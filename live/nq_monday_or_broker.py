"""Broker-like NQ Monday OR — Phase-1 M×S×R sizing sweep on RTH 15m bars.

Mirrors ``mnq_monday_or_broker`` on full NQ front history (PV $20).
Caches 15m RTH bars under the hub for reuse by the optimized driver.
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import traceback
from pathlib import Path
from typing import List, Optional, Sequence

import pandas as pd

from .bars import rth_bars
from .broker import DEFAULT_TICK_SIZE
from .engine import Engine
from .hourly_st_pmc_retest_replay import DEFAULT_FEE_PER_UNIT, DEFAULT_SLIPPAGE_TICKS
from .models import Bar, StrategyInstance, as_row
from .monday_or_sizing_sweep import MAIN_PHASE1, REENTRY_PHASE1, SIDE_PHASE1, SizeScenario
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import POINT_VALUES, audit_units, units_from_live_fills, Bar as AuditBar
from .run_ledger import begin_run, complete_run, fail_run
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider
from .v2b_strategy_cross_market_replay import load_1m_by_ny_date_any

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "nq_monday_or_sizing_sweep_broker"
INSTRUMENT = "NQ"
TICK = 0.25
PV = 20.0
FEE = DEFAULT_FEE_PER_UNIT


def _one_m_path() -> Path:
    for p in (
        REPO / "nq" / "raw" / "nq_front_1m_20100606_20261114.csv",
        REPO / "nq" / "raw" / "nq_front_1m_20100606_20261011.csv",
    ):
        if p.exists():
            return p
    raise FileNotFoundError("no NQ 1m CSV")


def bars_cache_path(hub: Path) -> Path:
    return hub / "cache" / "nq_rth_15m_bars.parquet"


def load_nq_15m_rth(path: Path, *, from_date: Optional[str] = None) -> List[Bar]:
    gby = load_1m_by_ny_date_any(path, "nq")
    frames = []
    for day, df in sorted(gby.items()):
        if from_date and str(day) < from_date:
            continue
        rth = rth_bars(df, day, dense=True)
        if rth is None or rth.empty:
            continue
        frames.append(rth)
    if not frames:
        raise RuntimeError("no RTH 1m frames for NQ")
    m1 = pd.concat(frames).sort_index()
    if m1.index.tz is None:
        m1.index = m1.index.tz_localize("America/New_York")
    else:
        m1.index = m1.index.tz_convert("America/New_York")
    ohlc = m1.resample("15min", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    ).dropna(subset=["open", "high", "low", "close"])
    bars: List[Bar] = []
    for ts, row in ohlc.iterrows():
        bars.append(
            Bar(
                instrument=INSTRUMENT,
                timeframe="15m",
                ts=ts.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ"),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row.get("volume") or 0.0),
                complete=True,
                source="nq_rth_1m_resample_15m",
            )
        )
    return bars


def load_or_build_15m(
    hub: Path,
    *,
    force_rebuild: bool = False,
    from_date: Optional[str] = None,
) -> List[Bar]:
    cache = bars_cache_path(hub)
    tag = cache.with_suffix(".from_date.txt")
    if (
        cache.exists()
        and not force_rebuild
        and (not from_date or (tag.exists() and tag.read_text().strip() == (from_date or "")))
    ):
        df = pd.read_parquet(cache)
        bars = []
        for row in df.itertuples(index=False):
            bars.append(
                Bar(
                    instrument=INSTRUMENT,
                    timeframe="15m",
                    ts=str(row.ts),
                    open=float(row.open),
                    high=float(row.high),
                    low=float(row.low),
                    close=float(row.close),
                    volume=float(row.volume),
                    complete=True,
                    source="nq_rth_1m_resample_15m",
                )
            )
        return bars
    one_m = _one_m_path()
    bars = load_nq_15m_rth(one_m, from_date=from_date)
    cache.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        [
            {
                "ts": b.ts,
                "open": b.open,
                "high": b.high,
                "low": b.low,
                "close": b.close,
                "volume": b.volume,
            }
            for b in bars
        ]
    ).to_parquet(cache, index=False)
    tag.write_text(from_date or "")
    return bars


def _cfg(main: SizeScenario, side: SizeScenario, max_trades: int) -> str:
    return json.dumps(
        {
            "tick_size": TICK,
            "entry_qty": main.entry,
            "dd30_qty": main.dd30,
            "dd50_qty": main.dd50,
            "shifted_entry_qty": side.entry,
            "shifted_dd30_qty": side.dd30,
            "shifted_dd50_qty": side.dd50,
            "reward_R": 2.0,
            "max_trades_per_week": max_trades,
            "skip_both_opposed": True,
            "shifted_primary": True,
            "obv_ma": 20,
        },
        sort_keys=True,
    )


def _campaign_nets(fills_path: Path) -> pd.DataFrame:
    fills = pd.read_csv(fills_path)
    if fills.empty:
        return pd.DataFrame(columns=["trade_id", "entry_ts", "net_usd", "side"])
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
            net += pts * PV - FEE * float(r.quantity)
        rows.append({"trade_id": tid, "entry_ts": e0.ts, "net_usd": net, "side": side})
    return pd.DataFrame(rows)


def write_calendar(camps: pd.DataFrame, path: Path) -> None:
    if camps.empty:
        path.write_text("# Calendar\n\nNo campaigns.\n")
        return
    c = camps.copy()
    c["entry_ts"] = pd.to_datetime(c["entry_ts"], utc=True).dt.tz_convert("America/New_York")
    c["month"] = c["entry_ts"].dt.month
    c["year"] = c["entry_ts"].dt.year
    c["week_of_month"] = ((c["entry_ts"].dt.day - 1) // 7) + 1
    c["dow"] = c["entry_ts"].dt.day_name()
    names = {
        i: n
        for i, n in enumerate(
            ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        )
    }
    lines = ["# NQ Monday OR calendar profitability", ""]
    by_m = c.groupby("month").agg(
        n=("net_usd", "count"),
        net=("net_usd", "sum"),
        avg=("net_usd", "mean"),
        wr=("net_usd", lambda s: (s > 0).mean()),
    )
    lines += ["## By entry month", "", "| Month | n | Net | Avg | WR |", "|---|---:|---:|---:|---:|"]
    for m, r in by_m.sort_index().iterrows():
        lines.append("| %s | %d | $%.0f | $%.0f | %.0f%% |" % (names[int(m)], r.n, r.net, r.avg, 100 * r.wr))
    ym = c.groupby(["year", "month"])["net_usd"].sum().unstack(fill_value=0)
    neg = (ym < 0).mean()
    lines += ["", "## Neg-year fraction by month", "", "| Month | neg_frac | mean year-net |", "|---|---:|---:|"]
    for m in sorted(neg.index):
        lines.append("| %s | %.2f | $%.0f |" % (names[int(m)], neg[m], ym[m].mean()))
    wom = c.groupby("week_of_month").agg(
        n=("net_usd", "count"),
        net=("net_usd", "sum"),
        avg=("net_usd", "mean"),
        wr=("net_usd", lambda s: (s > 0).mean()),
    )
    lines += ["", "## By week-of-month", "", "| WoM | n | Net | Avg | WR |", "|---|---:|---:|---:|---:|"]
    for w, r in wom.sort_index().iterrows():
        lines.append("| %d | %d | $%.0f | $%.0f | %.0f%% |" % (w, r.n, r.net, r.avg, 100 * r.wr))
    lines += ["", "## By entry weekday (Tue–Fri expected)", "", "| DOW | n | Net | Avg | WR |", "|---|---:|---:|---:|---:|"]
    dow = c.groupby("dow").agg(
        n=("net_usd", "count"),
        net=("net_usd", "sum"),
        avg=("net_usd", "mean"),
        wr=("net_usd", lambda s: (s > 0).mean()),
    )
    for d in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
        if d in dow.index:
            r = dow.loc[d]
            lines.append("| %s | %d | $%.0f | $%.0f | %.0f%% |" % (d, r.n, r.net, r.avg, 100 * r.wr))
    path.write_text("\n".join(lines) + "\n")


def _progress(msg: str, hub: Path) -> None:
    print(msg, flush=True)
    with (hub / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def run_cell(
    bars: Sequence[Bar],
    *,
    tag: str,
    main: SizeScenario,
    side: SizeScenario,
    max_trades: int,
    out: Path,
    force: bool,
) -> dict:
    POINT_VALUES[INSTRUMENT] = PV
    DEFAULT_TICK_SIZE[INSTRUMENT] = TICK
    strategy_id = "nq_monday_or_%s" % tag.lower()
    state_root = out / "states" / strategy_id
    metrics_path = state_root / "metrics.json"
    if (not force) and metrics_path.exists():
        return json.loads(metrics_path.read_text())
    if force and state_root.exists():
        shutil.rmtree(state_root)
    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    max_c = max(main.entry, side.entry) + 2
    instance = StrategyInstance(
        strategy_id=strategy_id,
        strategy_type="monday_or_breakout",
        version="v1",
        instrument=INSTRUMENT,
        broker_instrument=INSTRUMENT,
        account_mode="paper",
        enabled=True,
        timeframes="15m",
        max_contracts=max_c,
        max_open_orders=24,
        config_json=_cfg(main, side, max_trades),
    )
    store.write_table("strategy_instances", [as_row(instance)])
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        slippage_ticks=DEFAULT_SLIPPAGE_TICKS,
        tick_size={INSTRUMENT: TICK},
        notification_sink=NullNotificationSink(),
        verification_provider=QuietPaperVerificationProvider(),
        emit_order_alerts=False,
        broker_log_events=False,
        broker_persist_modifications=False,
    )
    for bar in bars:
        engine.process_bar(bar)
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    store.flush_tables()
    fills_path = state_root / "fills.csv"
    units = units_from_live_fills(fills_path, strategy_id)
    audit_bars = [AuditBar(ts=b.ts, open=b.open, high=b.high, low=b.low, close=b.close) for b in bars]
    audit = audit_units(
        name="NQ Monday OR %s" % tag,
        slug=strategy_id,
        source=fills_path,
        bar_source=_one_m_path(),
        bars=audit_bars,
        units=units,
        instrument=INSTRUMENT,
        notes="NQ RTH Monday OR Phase-1; fee $1.50; 1-tick slip.",
        output_root=out / "audits" / strategy_id,
        fee_per_unit=FEE,
    )
    ns = audit.net_usd / abs(audit.intrabar_mtm_dd_usd) if audit.intrabar_mtm_dd_usd else 0.0
    camps = _campaign_nets(fills_path)
    row = {
        "tag": tag,
        "strategy_id": strategy_id,
        "trades": audit.trades,
        "units": audit.units,
        "net_usd": round(audit.net_usd, 2),
        "stress_dd_usd": round(audit.intrabar_mtm_dd_usd, 2),
        "close_dd_usd": round(audit.close_mtm_dd_usd, 2),
        "ns": round(ns, 4),
        "win_rate": round(float((camps.net_usd > 0).mean()), 4) if len(camps) else None,
        "campaigns": len(camps),
    }
    if len(camps):
        camps.to_csv(state_root / "campaigns.csv", index=False)
    metrics_path.write_text(json.dumps(row, indent=2))
    return row


def run(
    output_root: Path,
    force: bool = False,
    do_email: bool = False,
    deep_check: bool = True,
    smoke: bool = False,
    from_date: Optional[str] = None,
) -> Path:
    output_root.mkdir(parents=True, exist_ok=True)
    (output_root / "PROGRESS.log").write_text("", encoding="utf-8")
    _progress("Loading NQ 15m (from_date=%s) ..." % (from_date or "full"), output_root)
    bars = load_or_build_15m(output_root, force_rebuild=force, from_date=from_date)
    _progress("Loaded %d 15m RTH bars" % len(bars), output_root)

    cells = []
    for main in MAIN_PHASE1:
        for side in SIDE_PHASE1:
            for rslug, max_tr, _note in REENTRY_PHASE1:
                cells.append((main, side, rslug, max_tr))
    if smoke:
        cells = cells[:3]

    rows: List[dict] = []
    for main, side, rslug, max_tr in cells:
        tag = "%s_%s_%s" % (main.slug, side.slug, rslug)
        rid = begin_run(
            run_class="sweep",
            variant_slug="nq_monday_or_%s" % tag.lower(),
            instrument=INSTRUMENT,
            hub_path=str(output_root),
            notes=tag,
        )
        _progress("START %s" % tag, output_root)
        try:
            row = run_cell(
                bars, tag=tag, main=main, side=side, max_trades=max_tr, out=output_root, force=force
            )
            rows.append(row)
            complete_run(
                rid,
                net_usd=row["net_usd"],
                stress_dd_usd=row["stress_dd_usd"],
                ns=row["ns"],
                trades=row["trades"],
                units=row["units"],
            )
            _progress(
                "DONE %s net=$%.0f N/S=%.2f trades=%d"
                % (tag, row["net_usd"], row["ns"], row["trades"]),
                output_root,
            )
        except Exception as exc:
            fail_run(rid, notes=str(exc))
            _progress("FAIL %s: %s\n%s" % (tag, exc, traceback.format_exc()), output_root)
            rows.append({"tag": tag, "error": str(exc)})

    ok = [r for r in rows if "error" not in r]
    ok.sort(key=lambda r: (float(r.get("ns") or -999), float(r.get("net_usd") or -1e18)), reverse=True)
    with (output_root / "summary.csv").open("w", newline="", encoding="utf-8") as fh:
        if ok:
            w = csv.DictWriter(fh, fieldnames=list(ok[0].keys()))
            w.writeheader()
            w.writerows(ok)

    lines = [
        "# NQ Monday OR Phase-1 sizing sweep (broker-like)",
        "",
        "RTH 09:30–16:00 NY, 1m→15m resample. Plugin `monday_or_breakout`, fee $1.50, 1-tick slip.",
        "Grid: M1–M3 × S1–S3 × R1–R3 (%d cells). from_date=%s"
        % (len(cells), from_date or "full"),
        "",
        "| Rank | Tag | Trades | Camps | Net | Stress | N/S | WR |",
        "|---:|---|---:|---:|---:|---:|---:|---:|",
    ]
    for i, r in enumerate(ok[:15], 1):
        lines.append(
            "| %d | `%s` | %s | %s | $%.0f | $%.0f | **%.2f** | %s |"
            % (
                i,
                r["tag"],
                r.get("trades"),
                r.get("campaigns"),
                float(r["net_usd"]),
                float(r["stress_dd_usd"]),
                float(r["ns"]),
                ("%.0f%%" % (100 * float(r["win_rate"]))) if r.get("win_rate") is not None else "—",
            )
        )
    best = ok[0] if ok else None
    if best:
        ns = float(best["ns"])
        if ns >= 2.0 and float(best["net_usd"]) > 0:
            stance = "PROMOTE-CANDIDATE `%s` N/S %.2f" % (best["tag"], ns)
        elif ns >= 1.0 and float(best["net_usd"]) > 0:
            stance = "RESEARCH/RETAIN `%s` N/S %.2f" % (best["tag"], ns)
        elif float(best["net_usd"]) > 0:
            stance = "WEAK `%s` N/S %.2f — reject promote" % (best["tag"], ns)
        else:
            stance = "REJECT NQ Monday OR Phase-1 (best net ≤ 0)"
    else:
        stance = "no successful cells"
    lines += ["", "## Stance", "", "- " + stance, "", "Hub: `%s`" % output_root, ""]
    summary = "\n".join(lines)
    (output_root / "SUMMARY.md").write_text(summary)

    if best:
        camps = _campaign_nets(output_root / "states" / best["strategy_id"] / "fills.csv")
        write_calendar(camps, output_root / "CALENDAR.md")
        summary += "\n\n" + (output_root / "CALENDAR.md").read_text()
        if deep_check:
            import subprocess

            cmd = [
                "python3",
                "-m",
                "live.instrument_deep_check",
                "--state-root",
                str(output_root / "states" / best["strategy_id"]),
                "--label",
                "NQ Monday OR %s" % best["tag"],
                "--email",
            ]
            _progress("DEEP_CHECK %s" % " ".join(cmd), output_root)
            subprocess.run(cmd, cwd=str(REPO), check=False)

    (output_root / "EMAIL.txt").write_text(summary)
    if do_email:
        send_email(subject="potions: NQ Monday OR Phase-1 sweep — %s" % stance[:80], body=summary)
    return output_root / "SUMMARY.md"


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--output-root", type=Path, default=OUT)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-deep-check", action="store_true")
    ap.add_argument("--smoke", action="store_true", help="first 3 cells only")
    ap.add_argument("--from-date", type=str, default=None, help="NY date YYYY-MM-DD to start bars")
    a = ap.parse_args(argv)
    run(
        a.output_root,
        force=a.force,
        do_email=a.email,
        deep_check=not a.no_deep_check,
        smoke=a.smoke,
        from_date=a.from_date,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
