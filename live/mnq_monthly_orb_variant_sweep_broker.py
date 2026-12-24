"""Broker-like MNQ monthly ORB variant sweep (OCO + FBO ladders) + calendar + deep-check.

Uses ``mnq/mnq_daily_latest.csv`` when present, else ``mnq_daily_through_*`` / canonical.
Ranks by Net/Stress; emails SUMMARY; runs instrument_deep_check on the winner;
writes MONTH_AUDIT.md (calendar-month profitability).
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd

from .broker import DEFAULT_TICK_SIZE
from .broker_like_replays import BrokerReplaySpec, _runtime_config
from .engine import Engine, bars_from_csv
from .models import StrategyInstance, as_row
from .notify_email import send_email
from .replay_audit import POINT_VALUES, audit_units, read_bars, units_from_live_fills
from .replay_manifest import write_run_manifest
from .reporting import generate_market_close_report
from .run_ledger import begin_run, complete_run, fail_run
from .store import FlatFileStore

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "mnq_monthly_orb_variant_sweep_broker"
INSTRUMENT = "MNQ"
TICK = 0.25
FEE = 1.50
PV = 2.0


def _daily_path() -> Path:
    for p in (
        REPO / "mnq" / "mnq_daily_latest.csv",
        REPO / "mnq" / "mnq_daily_through_20261114.csv",
        REPO / "mnq" / "mnq_daily.csv",
    ):
        if p.exists():
            return p
    raise FileNotFoundError("no MNQ daily CSV found")


def _specs() -> List[BrokerReplaySpec]:
    out: List[BrokerReplaySpec] = []
    # OCO pack (TP1=1R, TP2=2R, BE@TP1, close-SL)
    for label, entry, tp1, tp2 in (
        ("oco_S_2_1_2", 5, 2, 1),
        ("oco_S_1_1_3", 5, 1, 1),
        ("oco_S_1_1_2", 4, 1, 1),
        ("oco_S_1_1_1", 3, 1, 1),
        ("oco_S_1_2_2", 5, 1, 2),
    ):
        runner = entry - tp1 - tp2
        cfg = {
            "allow_shorts": True,
            "or_sessions": 3,
            "max_trades_per_month": 2,
            "entry_qty": entry,
            "tp1_qty": tp1,
            "tp2_qty": tp2,
            "tp1_r": 1.0,
            "tp2_r": 2.0,
            "be_after": "tp1",
            "entry_mode": "oco",
            "stop_mode": "close",
            "flip_after_stop": False,
            "eod_stop_to_or_mid": False,
            "record_levels": False,
        }
        out.append(
            BrokerReplaySpec(
                name="MNQ Monthly OCO %s" % label,
                slug="mnq_monthly_%s" % label,
                strategy_type="monthly_orb_v2b_oco",
                max_contracts=entry,
                config=cfg,
                notes="OCO; %d@1R / %d@2R / %d runner; BE@TP1; close-SL." % (tp1, tp2, runner),
            )
        )
    # FBO pack (promoted FX ladder shape)
    for label, entry, tp1, tp2, be in (
        ("fbo_1_1_3_be1", 5, 1, 1, "tp1"),
        ("fbo_1_2_3_be1", 6, 1, 2, "tp1"),
        ("fbo_1_1_3_be2", 5, 1, 1, "tp2"),
        ("fbo_1_1_1_be1", 3, 1, 1, "tp1"),
    ):
        runner = entry - tp1 - tp2
        cfg = {
            "allow_shorts": True,
            "or_sessions": 3,
            "max_trades_per_month": 2,
            "entry_qty": entry,
            "tp1_qty": tp1,
            "tp2_qty": tp2,
            "tp1_r": 0.25,
            "tp2_r": 1.0,
            "runner_r": 2.0,
            "be_after": be,
            "entry_mode": "first_break_opposite",
            "stop_mode": "close",
            "flip_after_stop": False,
            "eod_stop_to_or_mid": False,
            "record_levels": False,
        }
        out.append(
            BrokerReplaySpec(
                name="MNQ Monthly FBO %s" % label,
                slug="mnq_monthly_%s" % label,
                strategy_type="monthly_orb_v2b_oco",
                max_contracts=entry,
                config=cfg,
                notes="FBO; 0.25R/1R/2R; BE@%s; close-SL; runner=%d." % (be, runner),
            )
        )
    return out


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
        qty_sign = 1.0 if side == "buy" else -1.0
        net = -FEE * float(e0.quantity)
        for _, r in g[g.reason != "entry"].iterrows():
            pts = (float(r.price) - float(e0.price)) * float(r.quantity) * qty_sign
            net += pts * PV - FEE * float(r.quantity)
        rows.append(
            {
                "trade_id": tid,
                "entry_ts": e0.ts,
                "net_usd": net,
                "side": side,
            }
        )
    return pd.DataFrame(rows)


def write_month_audit(camps: pd.DataFrame, path: Path) -> None:
    if camps.empty:
        path.write_text("# Month audit\n\nNo campaigns.\n")
        return
    c = camps.copy()
    c["entry_ts"] = pd.to_datetime(c["entry_ts"], utc=True).dt.tz_convert("America/New_York")
    c["month"] = c["entry_ts"].dt.month
    c["year"] = c["entry_ts"].dt.year
    c["week_of_month"] = ((c["entry_ts"].dt.day - 1) // 7) + 1
    c["dow"] = c["entry_ts"].dt.day_name()
    lines = ["# Calendar profitability (campaign net USD)", ""]
    by_m = c.groupby("month").agg(n=("net_usd", "count"), net=("net_usd", "sum"), avg=("net_usd", "mean"), wr=("net_usd", lambda s: (s > 0).mean()))
    month_names = {i: n for i, n in enumerate(["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}
    lines += ["## By calendar month", "", "| Month | n | Net | Avg | WR |", "|---|---:|---:|---:|---:|"]
    for m, r in by_m.sort_index().iterrows():
        lines.append("| %s | %d | $%.0f | $%.0f | %.0f%% |" % (month_names[int(m)], r.n, r.net, r.avg, 100 * r.wr))
    # year×month heat for skip heuristics
    ym = c.groupby(["year", "month"])["net_usd"].sum().unstack(fill_value=0)
    neg_frac = (ym < 0).mean()
    lines += ["", "## Neg-year fraction by month (skip heuristic)", "", "| Month | neg_frac_years | mean year-net |", "|---|---:|---:|"]
    for m in sorted(neg_frac.index):
        lines.append("| %s | %.2f | $%.0f |" % (month_names[int(m)], neg_frac[m], ym[m].mean()))
    wom = c.groupby("week_of_month").agg(n=("net_usd", "count"), net=("net_usd", "sum"), avg=("net_usd", "mean"), wr=("net_usd", lambda s: (s > 0).mean()))
    lines += ["", "## By week-of-month (entry)", "", "| WoM | n | Net | Avg | WR |", "|---|---:|---:|---:|---:|"]
    for w, r in wom.sort_index().iterrows():
        lines.append("| %d | %d | $%.0f | $%.0f | %.0f%% |" % (w, r.n, r.net, r.avg, 100 * r.wr))
    dow = c.groupby("dow").agg(n=("net_usd", "count"), net=("net_usd", "sum"), avg=("net_usd", "mean"), wr=("net_usd", lambda s: (s > 0).mean()))
    order = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
    lines += ["", "## By entry weekday", "", "| DOW | n | Net | Avg | WR |", "|---|---:|---:|---:|---:|"]
    for d in order:
        if d in dow.index:
            r = dow.loc[d]
            lines.append("| %s | %d | $%.0f | $%.0f | %.0f%% |" % (d, r.n, r.net, r.avg, 100 * r.wr))
    path.write_text("\n".join(lines) + "\n")


def _progress(msg: str, hub: Path) -> None:
    print(msg, flush=True)
    with (hub / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def run(output_root: Path, force: bool = False, do_email: bool = False, deep_check: bool = True) -> Path:
    output_root.mkdir(parents=True, exist_ok=True)
    (output_root / "PROGRESS.log").write_text("", encoding="utf-8")
    daily = _daily_path()
    POINT_VALUES[INSTRUMENT] = PV
    DEFAULT_TICK_SIZE[INSTRUMENT] = TICK
    bars = bars_from_csv(daily, INSTRUMENT, "D", source=str(daily))
    _progress("Loaded %d MNQ daily bars from %s" % (len(bars), daily), output_root)

    rows: List[dict] = []
    for spec in _specs():
        strategy_id = spec.slug
        state_root = output_root / "states" / strategy_id
        rid = begin_run(
            run_class="sweep",
            variant_slug=strategy_id,
            instrument=INSTRUMENT,
            hub_path=str(output_root),
            notes=spec.notes,
        )
        _progress("START %s" % strategy_id, output_root)
        try:
            if force and state_root.exists():
                shutil.rmtree(state_root)
            if (state_root / "metrics.json").exists() and not force:
                m = json.loads((state_root / "metrics.json").read_text())
                rows.append(m)
                complete_run(rid, notes="cached", net_usd=m.get("net_usd"), ns=m.get("ns"), trades=m.get("trades"))
                _progress("CACHED %s N/S=%.2f" % (strategy_id, float(m.get("ns") or 0)), output_root)
                continue
            store = FlatFileStore(state_root, defer_table_writes=True)
            store.ensure()
            instance = StrategyInstance(
                strategy_id=strategy_id,
                strategy_type=spec.strategy_type,
                version="v1",
                instrument=INSTRUMENT,
                broker_instrument=INSTRUMENT,
                account_mode="paper",
                enabled=True,
                timeframes="D",
                max_contracts=spec.max_contracts,
                max_open_orders=64,
                config_json=json.dumps(_runtime_config(spec, bars), sort_keys=True),
            )
            store.upsert_row("strategy_instances", "strategy_id", as_row(instance))
            Engine(store=store, slippage_ticks=1.0, tick_size={INSTRUMENT: TICK}).replay_bars(bars)
            store.flush_tables()
            generate_market_close_report(store, bars[-1].ts[:10])
            replay_bars = read_bars(state_root / "bars" / ("%s_D.csv" % INSTRUMENT), "ts")
            units = units_from_live_fills(
                state_root / "fills.csv", strategy_id, replay_bars[-1].ts, replay_bars[-1].close
            )
            audit = audit_units(
                name=spec.name,
                slug=strategy_id,
                source=state_root / "fills.csv",
                bar_source=state_root / "bars" / ("%s_D.csv" % INSTRUMENT),
                bars=replay_bars,
                units=units,
                instrument=INSTRUMENT,
                notes=spec.notes + " fee=$1.50.",
                output_root=output_root / "audits" / strategy_id,
                fee_per_unit=FEE,
            )
            ns = audit.net_usd / abs(audit.intrabar_mtm_dd_usd) if audit.intrabar_mtm_dd_usd else 0.0
            row = {
                "slug": strategy_id,
                "name": spec.name,
                "entry_mode": spec.config.get("entry_mode"),
                "trades": audit.trades,
                "units": audit.units,
                "net_usd": round(audit.net_usd, 2),
                "stress_dd_usd": round(audit.intrabar_mtm_dd_usd, 2),
                "close_dd_usd": round(audit.close_mtm_dd_usd, 2),
                "ns": round(ns, 4),
                "win_rate": None,
            }
            camps = _campaign_nets(state_root / "fills.csv")
            if len(camps):
                row["win_rate"] = round(float((camps.net_usd > 0).mean()), 4)
                camps.to_csv(state_root / "campaigns.csv", index=False)
            (state_root / "metrics.json").write_text(json.dumps(row, indent=2))
            rows.append(row)
            complete_run(
                rid,
                net_usd=row["net_usd"],
                stress_dd_usd=row["stress_dd_usd"],
                close_mtm_dd_usd=row["close_dd_usd"],
                ns=ns,
                trades=audit.trades,
                units=audit.units,
                replay_start=str(bars[0].ts)[:10],
                replay_end=str(bars[-1].ts)[:10],
            )
            _progress("DONE %s net=$%.0f stress=$%.0f N/S=%.2f trades=%d" % (
                strategy_id, row["net_usd"], row["stress_dd_usd"], ns, audit.trades), output_root)
        except Exception as exc:
            fail_run(rid, notes=str(exc))
            _progress("FAIL %s: %s\n%s" % (strategy_id, exc, traceback.format_exc()), output_root)
            rows.append({"slug": strategy_id, "error": str(exc)})

    ok = [r for r in rows if "error" not in r]
    ok.sort(key=lambda r: (float(r.get("ns") or -999), float(r.get("net_usd") or -1e18)), reverse=True)
    with (output_root / "summary.csv").open("w", newline="", encoding="utf-8") as fh:
        if ok:
            w = csv.DictWriter(fh, fieldnames=list(ok[0].keys()))
            w.writeheader()
            w.writerows(ok + [r for r in rows if "error" in r])

    lines = [
        "# MNQ monthly ORB variant sweep (broker-like)",
        "",
        "Daily Engine+PaperBroker, fee $1.50, 1-tick slip. Data: `%s`." % daily,
        "",
        "| Rank | Variant | Mode | Trades | Net | Stress | N/S | WR |",
        "|---:|---|---|---:|---:|---:|---:|---:|",
    ]
    for i, r in enumerate(ok, 1):
        lines.append(
            "| %d | `%s` | %s | %s | $%.0f | $%.0f | **%.2f** | %s |"
            % (
                i,
                r["slug"],
                r.get("entry_mode"),
                r.get("trades"),
                float(r.get("net_usd") or 0),
                float(r.get("stress_dd_usd") or 0),
                float(r.get("ns") or 0),
                ("%.0f%%" % (100 * float(r["win_rate"]))) if r.get("win_rate") is not None else "—",
            )
        )
    best = ok[0] if ok else None
    stance = "no successful variants"
    if best:
        ns = float(best["ns"])
        if ns >= 2.0 and float(best["net_usd"]) > 0:
            stance = "PROMOTE-CANDIDATE `%s` N/S %.2f — deep-check next" % (best["slug"], ns)
        elif ns >= 1.0 and float(best["net_usd"]) > 0:
            stance = "RESEARCH/RETAIN `%s` N/S %.2f" % (best["slug"], ns)
        elif float(best["net_usd"]) > 0:
            stance = "WEAK `%s` N/S %.2f — reject promote" % (best["slug"], ns)
        else:
            stance = "REJECT family (best net ≤ 0); FBO transfer failure consistent with NQ/ES/YM"
    lines += ["", "## Stance", "", "- " + stance, "", "Hub: `%s`" % output_root, ""]
    summary = "\n".join(lines)
    (output_root / "SUMMARY.md").write_text(summary)
    (output_root / "EMAIL.txt").write_text(summary)

    if best:
        camps = _campaign_nets(output_root / "states" / best["slug"] / "fills.csv")
        write_month_audit(camps, output_root / "MONTH_AUDIT.md")
        summary += "\n\n" + (output_root / "MONTH_AUDIT.md").read_text()
        (output_root / "EMAIL.txt").write_text(summary)
        if deep_check:
            import subprocess

            cmd = [
                "python3",
                "-m",
                "live.instrument_deep_check",
                "--state-root",
                str(output_root / "states" / best["slug"]),
                "--label",
                "MNQ %s" % best["slug"],
                "--email",
            ]
            _progress("DEEP_CHECK %s" % " ".join(cmd), output_root)
            subprocess.run(cmd, cwd=str(REPO), check=False)

    write_run_manifest(
        output_root,
        data_inputs=[daily],
        output_paths=[output_root / "summary.csv", output_root / "SUMMARY.md"],
        broker_realism_config={"slippage_ticks": 1.0, "fee": FEE},
        causality_mode="audit",
        extra={"driver": "mnq_monthly_orb_variant_sweep_broker", "best": best},
    )
    if do_email:
        send_email(subject="potions: MNQ monthly ORB variant sweep — %s" % stance[:80], body=summary)
    return output_root / "SUMMARY.md"


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--output-root", type=Path, default=OUT)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-deep-check", action="store_true")
    a = ap.parse_args(argv)
    run(a.output_root, force=a.force, do_email=a.email, deep_check=not a.no_deep_check)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
