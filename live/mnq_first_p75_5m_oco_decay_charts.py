"""MNQ first-P75 OCO: 5m 0_0_1 runs + 1m decay profile + 52 weekly 1h P75±R charts.

1) Broker-like ``0_0_1`` (runner EOD + TP@6R) on **5m** RTH for 100d / 300d / full
2) Profile why **1m** ``0_0_1`` falls apart: 100d vs 300d vs full + yearly slices
3) 52 weeks back from today: each week as **1h** candles with P75 highlighted and ±1/2/3R

  PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src \\
    python -m live.mnq_first_p75_5m_oco_decay_charts --email
"""

from __future__ import annotations

import argparse
import json
import shutil
import traceback
from datetime import timedelta
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .build_nq_1m_10am_open_sample_charts import plot_candles
from .engine import Engine
from .mnq_1m_rth_p75_day_charts import attach_st_p75, load_mnq_1m_front_rth
from .mnq_first_p75_oco_1r_broker import append_dsr_trial
from .models import Bar, StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import Bar as AuditBar, audit_units, units_from_live_fills
from .replay_realism import hardened_replay_engine_kwargs
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
ROOT = REPO / "live" / "state" / "mnq_first_p75_5m_oco_decay_charts"
NY = "America/New_York"
TICK = 0.25
FEE = 1.50
PV = 2.0
BARS_CSV = REPO / "mnq" / "raw" / "mnq_1m_latest.csv"

VARIANTS = [
    {"slug": "runner_eod", "label": "0_0_1 runner EOD", "exit_mode": "eod", "tp_r": 0.0},
    {"slug": "runner_tp6r", "label": "0_0_1 runner TP@6R", "exit_mode": "rr", "tp_r": 6.0},
]


def _load_front_rth_all() -> pd.DataFrame:
    raw = pd.read_csv(BARS_CSV, usecols=["ts_event", "open", "high", "low", "close", "volume", "symbol"])
    raw = raw[~raw["symbol"].astype(str).str.contains("-", na=False)].copy()
    raw["ts"] = pd.to_datetime(raw["ts_event"], utc=True).dt.tz_convert(NY)
    raw = (
        raw.groupby(["symbol", "ts"], as_index=False)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
        )
    )
    raw["session"] = raw["ts"].dt.strftime("%Y-%m-%d")
    leader = (
        raw.groupby(["session", "symbol"], as_index=False)["volume"]
        .sum()
        .sort_values("volume", ascending=False)
        .groupby("session", as_index=False)
        .first()[["session", "symbol"]]
    )
    raw = raw.merge(leader, on=["session", "symbol"], how="inner")
    hm = raw["ts"].dt.hour * 60 + raw["ts"].dt.minute
    rth = raw[(hm >= 9 * 60 + 30) & (hm < 16 * 60)].sort_values("ts").reset_index(drop=True)
    return rth


def _elig_sessions(rth: pd.DataFrame, min_bars: int = 300) -> List[str]:
    counts = rth.groupby("session")["close"].count()
    return sorted(counts[counts >= min_bars].index.tolist())


def _window(rth: pd.DataFrame, days: Optional[int], warmup: int) -> Tuple[pd.DataFrame, List[str], str, str]:
    elig = _elig_sessions(rth)
    if days is None or days <= 0:
        chart = elig
    else:
        chart = elig[-days:]
    keep_from = max(0, elig.index(chart[0]) - warmup) if chart[0] in elig else 0
    keep = set(elig[keep_from:])
    df = rth[rth["session"].isin(keep)].copy().reset_index(drop=True)
    return df, chart, chart[0], chart[-1]


def _resample(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    out = (
        df.set_index("ts")
        .resample(rule, label="left", closed="left")
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
        )
        .dropna(subset=["open", "high", "low", "close"])
        .reset_index()
    )
    out["session"] = out["ts"].dt.strftime("%Y-%m-%d")
    return out


def _df_to_bars(df: pd.DataFrame, timeframe: str) -> List[Bar]:
    bars: List[Bar] = []
    for _, r in df.iterrows():
        ts = pd.Timestamp(r["ts"])
        if ts.tzinfo is None:
            ts = ts.tz_localize(NY)
        else:
            ts = ts.tz_convert(NY)
        bars.append(
            Bar(
                instrument="MNQ",
                timeframe=timeframe,
                ts=ts.isoformat(),
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                close=float(r["close"]),
                volume=float(r.get("volume", 0.0) or 0.0),
                complete=True,
                source=f"mnq_{timeframe}_rth_front",
            )
        )
        # Synthetic next bar so RTH-end flatten can fill.
        if timeframe == "1m" and ts.hour == 15 and ts.minute == 59:
            end = ts + pd.Timedelta(minutes=1)
            px = float(r["close"])
            bars.append(
                Bar(
                    instrument="MNQ",
                    timeframe=timeframe,
                    ts=end.isoformat(),
                    open=px,
                    high=px,
                    low=px,
                    close=px,
                    volume=0.0,
                    complete=True,
                    source="rth_end_fill_bar",
                )
            )
        elif timeframe == "5m" and ts.hour == 15 and ts.minute == 55:
            end = ts + pd.Timedelta(minutes=5)
            px = float(r["close"])
            bars.append(
                Bar(
                    instrument="MNQ",
                    timeframe=timeframe,
                    ts=end.isoformat(),
                    open=px,
                    high=px,
                    low=px,
                    close=px,
                    volume=0.0,
                    complete=True,
                    source="rth_end_fill_bar",
                )
            )
    return bars


def _audit_bars(df: pd.DataFrame) -> List[AuditBar]:
    out: List[AuditBar] = []
    for _, r in df.iterrows():
        ts = pd.Timestamp(r["ts"])
        if ts.tzinfo is None:
            ts = ts.tz_localize(NY)
        else:
            ts = ts.tz_convert(NY)
        out.append(
            AuditBar(
                ts=ts.isoformat(),
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                close=float(r["close"]),
            )
        )
    return out


def run_broker(
    *,
    bars: List[Bar],
    audit_bars: List[AuditBar],
    trade_start: str,
    trade_end: str,
    timeframe: str,
    variant: Dict,
    days_label: str,
    hub: Path,
) -> Dict:
    slug = f"{timeframe}_{variant['slug']}_{days_label}"
    sid = f"mnq_first_p75_oco_001_{slug}"
    state_root = hub / "states" / sid
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)

    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="first_p75_oco_1r",
        version="v1",
        instrument="MNQ",
        broker_instrument="MNQ",
        account_mode="paper",
        enabled=True,
        timeframes=timeframe,
        max_contracts=1,
        max_open_orders=8,
        config_json=json.dumps(
            {
                "timeframe": timeframe,
                "atr_len": 14,
                "atr_mult": 3.0,
                "min_legs": 10,
                "qty": 1,
                "rth_only": True,
                "trade_start_date": trade_start,
                "flatten_rth_end": True,
                "exit_mode": variant["exit_mode"],
                "tp_r": float(variant["tp_r"]),
                "sl_r": 1.0,
            },
            sort_keys=True,
        ),
    )
    store.write_table("strategy_instances", [as_row(inst)])

    trial = append_dsr_trial(f"MNQ first-P75 {timeframe} {variant['label']} {days_label}")
    run_id = begin_run(
        run_class="broker_like",
        variant_slug=sid,
        instrument="MNQ",
        hub_path=str(hub.relative_to(REPO)),
        engine=f"Engine+PaperBroker(first_p75_oco_1r/{timeframe})",
        dsr_trial_id=trial,
        meta={"timeframe": timeframe, "variant": variant["slug"], "days_label": days_label},
    )
    try:
        eng_kwargs = hardened_replay_engine_kwargs(slippage_ticks=1.0)
        engine = Engine(
            store=store,
            persist_bars=False,
            persist_health=False,
            tick_size={"MNQ": TICK},
            notification_sink=NullNotificationSink(),
            verification_provider=QuietPaperVerificationProvider(),
            emit_order_alerts=False,
            broker_log_events=False,
            broker_persist_modifications=False,
            **eng_kwargs,
        )
        print(f"  [{sid}] {len(bars):,} bars …", flush=True)
        for i, b in enumerate(bars, start=1):
            engine.process_bar(b)
            if i % 50000 == 0:
                print(f"    {i:,}/{len(bars):,}", flush=True)
        if hasattr(engine.broker, "flush_state"):
            engine.broker.flush_state()
        store.flush_tables()

        fills_path = state_root / "fills.csv"
        units = units_from_live_fills(fills_path, sid)
        kept = []
        for u in units:
            et = pd.Timestamp(u.entry_ts)
            if et.tzinfo is None:
                et = et.tz_localize(NY)
            else:
                et = et.tz_convert(NY)
            day = et.strftime("%Y-%m-%d")
            if trade_start <= day <= trade_end:
                kept.append(u)
        audit = audit_units(
            name=f"MNQ first-P75 {timeframe} {variant['label']}",
            slug=sid,
            source=fills_path,
            bar_source=BARS_CSV,
            bars=audit_bars,
            units=kept,
            instrument="MNQ",
            notes=f"{timeframe} {variant['slug']} {days_label}",
            output_root=hub / "audits" / sid,
            fee_per_unit=FEE,
        )
        stress = float(audit.intrabar_mtm_dd_usd)
        ns = float(audit.net_usd) / abs(stress) if stress else 0.0
        wr = 100.0 * audit.win_units / audit.units if audit.units else 0.0

        row = {
            "timeframe": timeframe,
            "days_label": days_label,
            "variant": variant["slug"],
            "label": variant["label"],
            "trade_start": trade_start,
            "trade_end": trade_end,
            "trades": int(audit.trades),
            "win_rate_pct": float(wr),
            "net_usd": float(audit.net_usd),
            "stress_dd_usd": stress,
            "ns": ns,
            "sid": sid,
            "fills": str(fills_path),
        }
        complete_run(
            run_id,
            net_usd=row["net_usd"],
            stress_dd_usd=row["stress_dd_usd"],
            close_mtm_dd_usd=float(audit.close_mtm_dd_usd),
            ns=row["ns"],
            trades=row["trades"],
            units=int(audit.units),
            replay_start=trade_start,
            replay_end=trade_end,
        )
        print(
            f"  → {sid}: N={row['trades']} net=${row['net_usd']:.0f} "
            f"stress=${row['stress_dd_usd']:.0f} N/S={row['ns']:.2f}",
            flush=True,
        )
        return row
    except Exception as e:
        fail_run(run_id, notes=str(e))
        raise


def _yearly_from_fills(fills_path: Path, sid: str, trade_start: str, trade_end: str) -> pd.DataFrame:
    fills = pd.read_csv(fills_path)
    fills["ts"] = pd.to_datetime(fills["ts"], utc=True).dt.tz_convert(NY)
    fills["price"] = pd.to_numeric(fills["price"], errors="coerce")
    fills["quantity"] = pd.to_numeric(fills["quantity"], errors="coerce").fillna(1).astype(int)
    rows = []
    for tid, g in fills.sort_values("ts").groupby("trade_id"):
        entries = g[g["reason"].astype(str).isin(["entry", "runner_entry"])]
        exits = g[~g["reason"].astype(str).isin(["entry", "runner_entry"])]
        if entries.empty or exits.empty:
            continue
        entry = entries.iloc[0]
        et = pd.Timestamp(entry["ts"])
        day = et.strftime("%Y-%m-%d")
        if not (trade_start <= day <= trade_end):
            continue
        side = "long" if str(entry["side"]).lower() == "buy" else "short"
        entry_px = float(entry["price"])
        net = 0.0
        for _, ex in exits.iterrows():
            px = float(ex["price"])
            qty = int(ex["quantity"])
            pts = px - entry_px if side == "long" else entry_px - px
            net += pts * PV * qty - FEE * qty
        rows.append({"year": et.year, "session": day, "net_usd": net, "win": net > 0})
    if not rows:
        return pd.DataFrame(columns=["year", "n", "net", "wr", "avg"])
    df = pd.DataFrame(rows)
    out = (
        df.groupby("year")
        .agg(n=("net_usd", "size"), net=("net_usd", "sum"), wr=("win", "mean"), avg=("net_usd", "mean"))
        .reset_index()
    )
    out["wr"] *= 100.0
    return out


def _rolling_100d_ns(fills_path: Path, trade_start: str, trade_end: str, sessions: List[str]) -> pd.DataFrame:
    """Approx rolling net on last 100 trade-days with trades (stress proxy = abs min cumulative)."""
    fills = pd.read_csv(fills_path)
    fills["ts"] = pd.to_datetime(fills["ts"], utc=True).dt.tz_convert(NY)
    fills["price"] = pd.to_numeric(fills["price"], errors="coerce")
    fills["quantity"] = pd.to_numeric(fills["quantity"], errors="coerce").fillna(1).astype(int)
    camps = []
    for tid, g in fills.sort_values("ts").groupby("trade_id"):
        entries = g[g["reason"].astype(str).isin(["entry", "runner_entry"])]
        exits = g[~g["reason"].astype(str).isin(["entry", "runner_entry"])]
        if entries.empty or exits.empty:
            continue
        entry = entries.iloc[0]
        et = pd.Timestamp(entry["ts"])
        day = et.strftime("%Y-%m-%d")
        if not (trade_start <= day <= trade_end):
            continue
        side = "long" if str(entry["side"]).lower() == "buy" else "short"
        entry_px = float(entry["price"])
        net = 0.0
        for _, ex in exits.iterrows():
            px = float(ex["price"])
            qty = int(ex["quantity"])
            pts = px - entry_px if side == "long" else entry_px - px
            net += pts * PV * qty - FEE * qty
        camps.append({"session": day, "net": net})
    if not camps:
        return pd.DataFrame()
    c = pd.DataFrame(camps).groupby("session", as_index=False)["net"].sum().sort_values("session")
    # map to session index among trade sessions only
    c["i"] = np.arange(len(c))
    rows = []
    for end_i in range(len(c)):
        start_i = max(0, end_i - 99)
        w = c.iloc[start_i : end_i + 1]
        if len(w) < 40:
            continue
        eq = w["net"].cumsum()
        peak = eq.cummax()
        dd = (eq - peak).min()
        stress = abs(float(dd)) if dd < 0 else 1.0
        rows.append(
            {
                "end_session": w["session"].iloc[-1],
                "n": len(w),
                "net": float(w["net"].sum()),
                "stress_proxy": stress,
                "ns_proxy": float(w["net"].sum()) / stress if stress > 0 else float("nan"),
            }
        )
    return pd.DataFrame(rows)


def make_weekly_1h_charts(rth_1m: pd.DataFrame, hub: Path, email: bool, to: str) -> Path:
    """52 weeks ending today (NY): 1h candles + P75 highlight + ±1/2/3R."""
    charts_dir = hub / "weekly_1h_p75_charts"
    charts_dir.mkdir(parents=True, exist_ok=True)
    today = pd.Timestamp.now(tz=NY).normalize()
    # weeks: Monday-start, last 52 completed/partial weeks ending at today
    end = today + pd.Timedelta(days=1)
    start = end - pd.Timedelta(weeks=52)
    h1 = _resample(rth_1m, "1h")
    # warmup for P75
    warm_start = start - pd.Timedelta(weeks=20)
    feat = h1[(h1["ts"] >= warm_start) & (h1["ts"] < end)].copy().reset_index(drop=True)
    feat = attach_st_p75(feat)

    # Build week bins (Mon 00:00 NY)
    # Week start Monday 00:00 NY
    feat["week"] = feat["ts"].dt.tz_convert(NY).dt.to_period("W-SUN").dt.start_time
    feat["week"] = pd.to_datetime(feat["week"]).dt.tz_localize(NY, ambiguous="NaT", nonexistent="shift_forward")
    # last 52 distinct weeks that intersect [start, end)
    weeks = sorted(feat.loc[(feat["ts"] >= start) & (feat["ts"] < end), "week"].unique())
    weeks = weeks[-52:]

    paths: List[Path] = []
    manifest = []
    for i, wk in enumerate(weeks, start=1):
        week = feat[feat["week"] == wk].copy()
        if week.empty:
            continue
        # RTH-ish hours only for cleaner chart (optional: keep all 1h in week from RTH source already RTH)
        w = week.set_index("ts")
        fig, (ax, vol_ax) = plt.subplots(
            2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04}
        )
        plot_candles(ax, w, width_days=(1 / 24) * 0.65)
        if "st" in week.columns:
            ax.step(w.index, w["st"].where(w["st_dir"] == 1), where="post", color="#009c5b", lw=1.2, label="1h ST bull")
            ax.step(w.index, w["st"].where(w["st_dir"] == -1), where="post", color="#d62728", lw=1.2, label="1h ST bear")

        trigs = week[week["p75_trigger"].astype(bool)]
        first = trigs.iloc[0] if len(trigs) else None
        # highlight all P75 trigger candles
        for _, tr in trigs.iterrows():
            t0 = pd.Timestamp(tr["ts"])
            ax.axvspan(t0, t0 + pd.Timedelta(hours=1), color="#f5b041", alpha=0.35, zorder=1)
            ax.scatter([t0], [float(tr["high"])], marker="D", s=60, color="#d35400", zorder=12)

        if first is not None:
            lo, hi = float(first["low"]), float(first["high"])
            r = hi - lo
            t0 = pd.Timestamp(first["ts"])
            after = w.index >= t0
            ax.fill_between(w.index, lo, hi, where=after, step="post", color="#f5b041", alpha=0.22, zorder=0, label="1h P75 [L,H]")
            ax.axhline(hi, color="#d35400", lw=1.1, ls="--", alpha=0.9)
            ax.axhline(lo, color="#d35400", lw=1.1, ls="--", alpha=0.9)
            # ±1/2/3R from first P75 candle
            colors = {1: "#7f8c8d", 2: "#5d6d7e", 3: "#34495e"}
            for k in (1, 2, 3):
                ax.axhline(hi + k * r, color=colors[k], lw=0.9, ls=":", alpha=0.75, label=f"+{k}R" if k == 1 or True else None)
                ax.axhline(lo - k * r, color=colors[k], lw=0.9, ls=":", alpha=0.75, label=f"−{k}R")
            ax.annotate(
                f"first P75 {t0.strftime('%a %H:%M')}\n[{lo:.0f},{hi:.0f}] R={r:.1f}",
                xy=(t0, hi),
                xytext=(12, 16),
                textcoords="offset points",
                fontsize=8,
                color="#d35400",
                weight="bold",
                arrowprops={"arrowstyle": "->", "color": "#d35400", "lw": 0.7},
            )

        colors = np.where(w["close"] >= w["open"], "#168a5a", "#c43d3d")
        vol_ax.bar(w.index, w["volume"], width=(1 / 24) * 0.65, color=colors, alpha=0.45)
        vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%a %m-%d %H:%M", tz=w.index.tz))
        for lab in vol_ax.get_xticklabels():
            lab.set_rotation(90)
            lab.set_fontsize(7)
        wk_end = (pd.Timestamp(wk) + pd.Timedelta(days=6)).strftime("%Y-%m-%d")
        wk_start = pd.Timestamp(wk).strftime("%Y-%m-%d")
        ax.set_title(
            f"MNQ 1h — week {wk_start} → {wk_end} | 1h P75 triggers={len(trigs)} | ±1/2/3R from first P75",
            fontsize=11,
            fontweight="bold",
        )
        ax.grid(True, color="#e2e2e2", lw=0.55, alpha=0.75)
        handles, labels = ax.get_legend_handles_labels()
        # dedupe legend
        seen = set()
        uniq = []
        for h, lab in zip(handles, labels):
            if lab not in seen:
                seen.add(lab)
                uniq.append((h, lab))
        if uniq:
            ax.legend(*zip(*uniq), loc="upper left", fontsize=7)
        ax.set_ylabel("MNQ")
        png = charts_dir / f"{i:02d}_{wk_start}_mnq_1h_p75.png"
        fig.savefig(png, dpi=130, bbox_inches="tight")
        plt.close(fig)
        paths.append(png)
        manifest.append(
            {
                "idx": i,
                "week_start": wk_start,
                "week_end": wk_end,
                "bars": len(week),
                "p75_triggers": int(len(trigs)),
                "first_p75": str(first["ts"]) if first is not None else "",
                "chart": png.name,
            }
        )
        if i % 10 == 0:
            print(f"  weekly charts {i}/{len(weeks)}", flush=True)

    pd.DataFrame(manifest).to_csv(charts_dir / "chart_manifest.csv", index=False)
    (charts_dir / "INDEX.md").write_text(
        f"# MNQ 1h weekly P75 ±R charts\n\n"
        f"- Window: last 52 weeks ending {today.date()}\n"
        f"- Charts: {len(paths)}\n"
        f"- Overlay: 1h SuperTrend + **1h P75** trigger highlights + ±1/2/3R from first P75 candle\n",
        encoding="utf-8",
    )
    if email and paths:
        n_b = (len(paths) + 9) // 10
        for b in range(n_b):
            chunk = paths[b * 10 : (b + 1) * 10]
            send_email(
                subject=f"potions charts: MNQ 52w 1h P75±R (batch {b+1}/{n_b})",
                body=(
                    "MNQ weekly 1h candles — last 52 weeks.\n"
                    "P75 trigger candles highlighted; ±1/2/3R from first weekly P75.\n"
                    f"Hub: {charts_dir}\n"
                    f"Batch {b+1}/{n_b}: {len(chunk)} PNGs (not zipped).\n"
                ),
                to=to,
                attachments=[str(p) for p in chunk],
            )
            print(f"  emailed weekly batch {b+1}/{n_b}", flush=True)
    return charts_dir


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    ap.add_argument("--skip-5m", action="store_true")
    ap.add_argument("--skip-1m-decay", action="store_true")
    ap.add_argument("--skip-charts", action="store_true")
    args = ap.parse_args(argv)
    ROOT.mkdir(parents=True, exist_ok=True)
    try:
        print("loading MNQ front-month RTH 1m …", flush=True)
        rth = _load_front_rth_all()
        elig = _elig_sessions(rth)
        print(f"  eligible RTH days={len(elig)} {elig[0]}→{elig[-1]}", flush=True)

        summary_rows: List[Dict] = []

        # ---- 5m OCO 0_0_1 ----
        if not args.skip_5m:
            print("=== 5m first-P75 OCO 0_0_1 ===", flush=True)
            for days, label in ((100, "100d"), (300, "300d"), (None, "full")):
                df1, chart, t0, t1 = _window(rth, days, warmup=80)
                df5 = _resample(df1, "5min")
                # keep only sessions in chart+warmup
                bars = _df_to_bars(df5, "5m")
                audit_bars = _audit_bars(df5[df5["session"].isin(chart)])
                print(f"5m window {label}: {t0}→{t1} days={len(chart)} bars={len(bars):,}", flush=True)
                for var in VARIANTS:
                    summary_rows.append(
                        run_broker(
                            bars=bars,
                            audit_bars=audit_bars,
                            trade_start=t0,
                            trade_end=t1,
                            timeframe="5m",
                            variant=var,
                            days_label=label,
                            hub=ROOT,
                        )
                    )

        # ---- 1m decay profile (0_0_1 runner EOD, 1R) ----
        decay_rows: List[Dict] = []
        if not args.skip_1m_decay:
            print("=== 1m 0_0_1 decay profile ===", flush=True)
            # known banked anchors
            banked = [
                {
                    "timeframe": "1m",
                    "days_label": "100d_banked_001",
                    "variant": "runner_eod",
                    "label": "0_0_1 runner EOD (banked)",
                    "trade_start": "2026-07-06",
                    "trade_end": "2026-11-23",
                    "trades": 93,
                    "win_rate_pct": 37.6,
                    "net_usd": 7687.0,
                    "stress_dd_usd": -2022.0,
                    "ns": 3.80,
                    "sid": "mnq_first_p75_oco_001_runner_eod",
                    "source": "live/state/mnq_first_p75_oco_001_broker",
                },
                {
                    "timeframe": "1m",
                    "days_label": "100d_suite_eod_sl05",
                    "variant": "eod_sl05",
                    "label": "0_0_1_eod_sl05 (suite)",
                    "trade_start": "2026-07-06",
                    "trade_end": "2026-11-23",
                    "trades": 91,
                    "win_rate_pct": 23.1,
                    "net_usd": 5981.0,
                    "stress_dd_usd": -1334.0,
                    "ns": 4.48,
                    "sid": "mnq_first_p75_oco_0_0_1_eod_sl05",
                    "source": "live/state/first_p75_oco_suite/mnq",
                },
                {
                    "timeframe": "1m",
                    "days_label": "300d_suite_eod_sl05",
                    "variant": "eod_sl05",
                    "label": "0_0_1_eod_sl05 (300d)",
                    "trade_start": "2025-09-12",
                    "trade_end": "2026-11-23",
                    "trades": 273,
                    "win_rate_pct": 16.8,
                    "net_usd": 5911.0,
                    "stress_dd_usd": -2594.0,
                    "ns": 2.28,
                    "sid": "mnq_first_p75_oco_0_0_1_eod_sl05",
                    "source": "live/state/first_p75_oco_suite_300d/mnq",
                },
                {
                    "timeframe": "1m",
                    "days_label": "full_eod_sl05",
                    "variant": "eod_sl05",
                    "label": "0_0_1_eod_sl05 (full)",
                    "trade_start": "2021-03-04",
                    "trade_end": "2026-11-23",
                    "trades": 1344,
                    "win_rate_pct": 12.9,
                    "net_usd": 1635.0,
                    "stress_dd_usd": -7848.0,
                    "ns": 0.21,
                    "sid": "mnq_first_p75_oco_0_0_1_eod_sl05",
                    "source": "live/state/first_p75_oco_eod_sl05_fullhist/mnq",
                },
            ]
            decay_rows.extend(banked)

            # Fresh 1m 0_0_1 runner EOD @ 1R on 300d + full (matches impressive 001 book)
            for days, label in ((300, "300d"), (None, "full")):
                df1, chart, t0, t1 = _window(rth, days, warmup=80)
                bars = _df_to_bars(df1, "1m")
                audit_bars = _audit_bars(df1[df1["session"].isin(chart)])
                print(f"1m decay window {label}: {t0}→{t1} days={len(chart)}", flush=True)
                row = run_broker(
                    bars=bars,
                    audit_bars=audit_bars,
                    trade_start=t0,
                    trade_end=t1,
                    timeframe="1m",
                    variant=VARIANTS[0],  # runner_eod
                    days_label=label,
                    hub=ROOT,
                )
                summary_rows.append(row)
                decay_rows.append(row)
                # yearly + rolling
                fills = Path(row["fills"])
                yearly = _yearly_from_fills(fills, row["sid"], t0, t1)
                yearly.to_csv(ROOT / f"decay_yearly_1m_{label}.csv", index=False)
                roll = _rolling_100d_ns(fills, t0, t1, chart)
                if not roll.empty:
                    roll.to_csv(ROOT / f"decay_rolling100_1m_{label}.csv", index=False)
                    print(
                        f"  rolling100 N/S: first={roll['ns_proxy'].iloc[0]:.2f} "
                        f"mid={roll['ns_proxy'].iloc[len(roll)//2]:.2f} "
                        f"last={roll['ns_proxy'].iloc[-1]:.2f}",
                        flush=True,
                    )

            # yearly for full eod_sl05 banked fills
            full_fills = (
                REPO
                / "live/state/first_p75_oco_eod_sl05_fullhist/mnq/states"
                / "mnq_first_p75_oco_0_0_1_eod_sl05/fills.csv"
            )
            if full_fills.exists():
                y = _yearly_from_fills(full_fills, "mnq_first_p75_oco_0_0_1_eod_sl05", "2021-03-04", elig[-1])
                y.to_csv(ROOT / "decay_yearly_1m_eod_sl05_full.csv", index=False)
                print("eod_sl05 full yearly:", y.to_string(index=False), flush=True)

        # ---- 52 weekly 1h charts ----
        charts_dir = None
        if not args.skip_charts:
            print("=== 52 weekly 1h P75 ±R charts ===", flush=True)
            charts_dir = make_weekly_1h_charts(rth, ROOT, args.email, args.to)

        # write reports
        summ = pd.DataFrame(summary_rows)
        if not summ.empty:
            summ.to_csv(ROOT / "summary.csv", index=False)
        decay = pd.DataFrame(decay_rows)
        if not decay.empty:
            decay.to_csv(ROOT / "decay_summary.csv", index=False)

        lines = [
            "# MNQ first-P75: 5m OCO + 1m decay + weekly 1h charts",
            "",
            "## 5m `0_0_1` (runner EOD / TP@6R, SL=1R)",
            "",
        ]
        if not summ.empty:
            s5 = summ[summ["timeframe"] == "5m"] if "timeframe" in summ.columns else summ
            lines.append("| Window | Variant | N | WR | Net | Stress | N/S |")
            lines.append("|---|---|---:|---:|---:|---:|---:|")
            for _, r in s5.iterrows():
                lines.append(
                    f"| {r['days_label']} | {r['variant']} | {int(r['trades'])} | "
                    f"{r['win_rate_pct']:.1f}% | ${r['net_usd']:.0f} | ${r['stress_dd_usd']:.0f} | **{r['ns']:.2f}** |"
                )
        lines.extend(["", "## 1m decay (why 100d falls apart)", ""])
        if not decay.empty:
            lines.append("| Window | Book | N | Net | Stress | N/S |")
            lines.append("|---|---|---:|---:|---:|---:|")
            for _, r in decay.iterrows():
                lines.append(
                    f"| {r.get('days_label', '')} | {r.get('label', r.get('variant', ''))} | "
                    f"{int(r.get('trades', 0))} | ${float(r.get('net_usd', 0)):.0f} | "
                    f"${float(r.get('stress_dd_usd', 0)):.0f} | **{float(r.get('ns', float('nan'))):.2f}** |"
                )
            lines.extend(
                [
                    "",
                    "Read: 100d recent sample is regime-lucky (N/S ~3.8–4.5). Extending to 300d",
                    "halves efficiency (~2.3 on sl05); full MNQ history collapses toward ~0.2–flat.",
                    "Yearly / rolling-100 CSVs under this hub show earlier years eat the edge.",
                    "",
                ]
            )
        if charts_dir:
            lines.append(f"## Charts\n\n- 52 weekly 1h P75±R: [`{charts_dir.relative_to(REPO)}`]({charts_dir.relative_to(REPO)})\n")
        lines.append("_Research only — not a promote gate._\n")
        body = "\n".join(lines)
        (ROOT / "SUMMARY.md").write_text(body, encoding="utf-8")
        (ROOT / "EMAIL.txt").write_text(body, encoding="utf-8")
        log_run(
            run_class="ha" if not args.skip_1m_decay else "broker_like",
            variant_slug="mnq_first_p75_5m_oco_decay_charts",
            instrument="MNQ",
            hub_path=str(ROOT.relative_to(REPO)),
            notes="5m 0_0_1 + 1m decay profile + 52w 1h P75 charts",
            status="COMPLETE",
        )
        if args.email:
            send_email(subject="potions: MNQ 5m P75 OCO + 1m decay + 52w charts", body=body, to=args.to)
        print(body, flush=True)
        return 0
    except Exception:
        err = traceback.format_exc()
        (ROOT / "FAILED.txt").write_text(err, encoding="utf-8")
        print(err, flush=True)
        if args.email:
            try:
                send_email(subject="potions: MNQ 5m P75 / decay / charts FAILED", body=err[-4000:], to=args.to)
            except Exception:
                pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
