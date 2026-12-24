"""First-P75 OCO multi-market suite (Engine+PaperBroker) with ledger + charts.

Pipeline per market:
  1. Visual first-P75 day charts (100 RTH days)
  2. Broker variants:
       1_0_0          rr TP@1R  sl_r=1
       0_0_1_eod      runner EOD sl_r=1
       0_0_1_tp6r     runner TP@6R sl_r=1
       *_sl05         same three with sl_r=0.5
       1_0_1          1 lot TP@1R + 1 lot EOD runner (sl_r=1)
  3. Chart packs for 1_0_0, best 0_0_1, and 1_0_1
  4. Every broker replay → begin_run/complete_run (potions-run-ledger)

  PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src \\
    python -m live.first_p75_oco_suite --markets MNQ,NQ,ES,MES --email
"""

from __future__ import annotations

import argparse
import json
import shutil
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .build_nq_1m_10am_open_sample_charts import plot_candles
from .engine import Engine
from .first_p75_oco_data import TICK, load_1m_front_rth
from .mnq_1m_rth_p75_day_charts import attach_st_p75
from .mnq_first_p75_oco_1r_broker import append_dsr_trial, df_to_bars
from .models import StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import POINT_VALUES, Bar as AuditBar, audit_units, units_from_live_fills
from .replay_realism import hardened_replay_engine_kwargs
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
ROOT = REPO / "live" / "state" / "first_p75_oco_suite"
FEE = 1.50
NY = "America/New_York"

# Base books + 0.5 SL mirrors + 1_0_1 combine
VARIANT_SPECS: List[Dict] = [
    {"tag": "1_0_0", "exit_mode": "rr", "tp_r": 1.0, "sl_r": 1.0, "qty": 1, "family": "1_0_0"},
    {"tag": "0_0_1_eod", "exit_mode": "eod", "tp_r": 0.0, "sl_r": 1.0, "qty": 1, "family": "0_0_1"},
    {"tag": "0_0_1_tp6r", "exit_mode": "rr", "tp_r": 6.0, "sl_r": 1.0, "qty": 1, "family": "0_0_1"},
    {"tag": "1_0_0_sl05", "exit_mode": "rr", "tp_r": 1.0, "sl_r": 0.5, "qty": 1, "family": "sl05"},
    {"tag": "0_0_1_eod_sl05", "exit_mode": "eod", "tp_r": 0.0, "sl_r": 0.5, "qty": 1, "family": "sl05"},
    {"tag": "0_0_1_tp6r_sl05", "exit_mode": "rr", "tp_r": 6.0, "sl_r": 0.5, "qty": 1, "family": "sl05"},
    {"tag": "1_0_1", "exit_mode": "scale_1_0_1", "tp_r": 1.0, "sl_r": 1.0, "qty": 2, "family": "1_0_1"},
]


def hub(symbol: str, root: Optional[Path] = None) -> Path:
    return (root or ROOT) / symbol.lower()


def run_broker_variant(
    *,
    symbol: str,
    bars,
    audit_bars,
    trade_start: str,
    trade_end: str,
    days: int,
    spec: Dict,
    root: Optional[Path] = None,
) -> Dict:
    tag = spec["tag"]
    sid = f"{symbol.lower()}_first_p75_oco_{tag}"
    state_root = hub(symbol, root) / "states" / sid
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)

    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    max_c = int(spec["qty"])
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="first_p75_oco_1r",
        version="v1",
        instrument=symbol,
        broker_instrument=symbol,
        account_mode="paper",
        enabled=True,
        timeframes="1m",
        max_contracts=max_c,
        max_open_orders=12,
        config_json=json.dumps(
            {
                "timeframe": "1m",
                "atr_len": 14,
                "atr_mult": 3.0,
                "min_legs": 10,
                "qty": int(spec["qty"]),
                "rth_only": True,
                "trade_start_date": trade_start,
                "flatten_rth_end": True,
                "exit_mode": spec["exit_mode"],
                "tp_r": float(spec["tp_r"]),
                "sl_r": float(spec["sl_r"]),
            },
            sort_keys=True,
        ),
    )
    store.write_table("strategy_instances", [as_row(inst)])

    trial_id = append_dsr_trial(f"{symbol} first-P75 OCO {tag} {trade_start}→{trade_end}")
    run_id = begin_run(
        run_class="broker_like",
        variant_slug=sid,
        instrument=symbol,
        hub_path=str(hub(symbol, root).relative_to(REPO)),
        engine="Engine+PaperBroker(first_p75_oco_1r)",
        dsr_trial_id=trial_id,
        meta={"tag": tag, "family": spec["family"], "exit_mode": spec["exit_mode"], "tp_r": spec["tp_r"], "sl_r": spec["sl_r"]},
    )
    try:
        eng_kwargs = hardened_replay_engine_kwargs(slippage_ticks=1.0)
        engine = Engine(
            store=store,
            persist_bars=False,
            persist_health=False,
            tick_size={symbol: TICK[symbol]},
            notification_sink=NullNotificationSink(),
            verification_provider=QuietPaperVerificationProvider(),
            emit_order_alerts=False,
            broker_log_events=False,
            broker_persist_modifications=False,
            **eng_kwargs,
        )
        for b in bars:
            engine.process_bar(b)
        if hasattr(engine.broker, "flush_state"):
            engine.broker.flush_state()
        store.flush_tables()

        n_err = 0
        alerts = state_root / "alerts.csv"
        if alerts.exists():
            adf = pd.read_csv(alerts)
            col = "kind" if "kind" in adf.columns else ("alert_type" if "alert_type" in adf.columns else None)
            if col:
                n_err = int(adf[col].astype(str).str.contains("engine_error").sum())

        fills_path = state_root / "fills.csv"
        units = units_from_live_fills(fills_path, sid)
        kept = []
        for u in units:
            et = pd.Timestamp(u.entry_ts)
            if et.tzinfo is None:
                try:
                    et = et.tz_localize(NY)
                except Exception:
                    pass
            else:
                et = et.tz_convert(NY)
            day = et.strftime("%Y-%m-%d")
            if trade_start <= day <= trade_end:
                kept.append(u)

        audit = audit_units(
            name=f"{symbol} first-P75 OCO {tag}",
            slug=sid,
            source=fills_path,
            bar_source="suite",
            bars=audit_bars,
            units=kept,
            instrument=symbol,
            notes=f"exit={spec['exit_mode']} tp_r={spec['tp_r']} sl_r={spec['sl_r']}",
            output_root=hub(symbol, root) / "audits" / sid,
            fee_per_unit=FEE,
        )
        stress = float(audit.intrabar_mtm_dd_usd)
        ns = float(audit.net_usd) / abs(stress) if stress else 0.0
        wr = 100.0 * audit.win_units / audit.units if audit.units else 0.0
        fill_reason = {}
        if fills_path.exists():
            fdf = pd.read_csv(fills_path)
            if "reason" in fdf.columns:
                fill_reason = fdf["reason"].astype(str).value_counts().to_dict()

        result = {
            "symbol": symbol,
            "tag": tag,
            "family": spec["family"],
            "strategy_id": sid,
            "exit_mode": spec["exit_mode"],
            "tp_r": float(spec["tp_r"]),
            "sl_r": float(spec["sl_r"]),
            "qty": int(spec["qty"]),
            "trade_start": trade_start,
            "trade_end": trade_end,
            "days": days,
            "engine_errors": n_err,
            "trades": int(audit.trades),
            "units": int(audit.units),
            "win_rate": wr,
            "net_usd": float(audit.net_usd),
            "closed_dd_usd": float(audit.close_mtm_dd_usd),
            "stress_dd_usd": stress,
            "ns": ns,
            "fill_reasons": fill_reason,
            "fills_path": str(fills_path),
            "state_root": str(state_root),
            "dsr_trial_id": trial_id,
            "run_id": run_id,
        }
        complete_run(
            run_id,
            net_usd=result["net_usd"],
            stress_dd_usd=result["stress_dd_usd"],
            close_mtm_dd_usd=result["closed_dd_usd"],
            ns=result["ns"],
            trades=result["trades"],
            units=result["units"],
            replay_start=trade_start,
            replay_end=trade_end,
            notes=f"first_p75_oco {tag}",
            meta={"tag": tag, "family": spec["family"], "sl_r": spec["sl_r"], "tp_r": spec["tp_r"]},
        )
        print(
            f"  [{symbol} {tag}] trades={result['trades']} net=${result['net_usd']:,.0f} "
            f"stress=${result['stress_dd_usd']:,.0f} N/S={result['ns']:.2f} err={n_err}",
            flush=True,
        )
        return result
    except Exception as e:
        fail_run(run_id, notes=str(e)[:500])
        raise


def _ts(x) -> pd.Timestamp:
    t = pd.Timestamp(x)
    if t.tzinfo is None:
        return t.tz_localize(NY)
    return t.tz_convert(NY)


def load_trades(fills_path: Path, sid: str, symbol: str) -> pd.DataFrame:
    units = units_from_live_fills(fills_path, sid)
    pv = float(POINT_VALUES.get(symbol, 2.0))
    rows = []
    for u in units:
        et, xt = _ts(u.entry_ts), _ts(u.exit_ts)
        long = str(u.direction).lower().startswith("l")
        pts = (float(u.exit_price) - float(u.entry_price)) * (1.0 if long else -1.0)
        net = pts * pv - 2.0 * FEE
        rows.append(
            {
                "trade_id": u.trade_id,
                "unit_id": getattr(u, "unit_id", ""),
                "session": et.strftime("%Y-%m-%d"),
                "side": "long" if long else "short",
                "entry_ts": et,
                "exit_ts": xt,
                "entry": float(u.entry_price),
                "exit": float(u.exit_price),
                "exit_reason": str(u.exit_reason or ""),
                "net_usd": net,
            }
        )
    return pd.DataFrame(rows).sort_values("entry_ts").reset_index(drop=True)


def plot_visual_day(day_df: pd.DataFrame, session: str, symbol: str, out_png: Path) -> None:
    day = day_df.set_index("ts").sort_index()
    fig, (ax, vol_ax) = plt.subplots(
        2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04}
    )
    trigs = day[day["p75_trigger"].astype(bool)]
    first_ts = trigs.index[0] if len(trigs) else None
    if first_ts is not None:
        row = day.loc[first_ts]
        lo, hi = float(row["low"]), float(row["high"])
        r = hi - lo
        after = day.index >= first_ts
        ax.fill_between(day.index, lo, hi, where=after, step="post", color="#f5b041", alpha=0.28, zorder=1, label="First P75")
        ax.axhline(hi, color="#d35400", lw=1.0, ls="--", alpha=0.85)
        ax.axhline(lo, color="#d35400", lw=1.0, ls="--", alpha=0.85)
        if r > 0:
            ax.axhline(hi + r, color="#9a9a9a", lw=1.0, alpha=0.45, label=f"+1R ({hi+r:.2f})")
            ax.axhline(lo - r, color="#9a9a9a", lw=1.0, alpha=0.45, label=f"−1R ({lo-r:.2f})")
        ax.scatter([first_ts], [hi + (day["high"].max() - day["low"].min()) * 0.012], marker="D", s=70, color="#d35400", zorder=10)
    plot_candles(ax, day, width_days=(1 / (24 * 60)) * 0.72)
    ax.step(day.index, day["st"].where(day["st_dir"] == 1), where="post", color="#009c5b", lw=1.35, label="ST bull", zorder=5)
    ax.step(day.index, day["st"].where(day["st_dir"] == -1), where="post", color="#d62728", lw=1.35, label="ST bear", zorder=5)
    colors = np.where(day["close"] >= day["open"], "#168a5a", "#c43d3d")
    vol_ax.bar(day.index, day["volume"], width=(1 / (24 * 60)) * 0.72, color=colors, alpha=0.45)
    vol_ax.xaxis.set_major_locator(mdates.MinuteLocator(byminute=[30, 0], tz=day.index.tz))
    vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=day.index.tz))
    for lab in vol_ax.get_xticklabels():
        lab.set_rotation(90)
        lab.set_fontsize(7)
    ax.set_title(f"{symbol} 1m RTH first P75 — {session}", fontsize=12, fontweight="bold")
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    ax.legend(loc="upper left", fontsize=8)
    ax.set_xlim(day.index[0], day.index[-1])
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=135, bbox_inches="tight")
    plt.close(fig)


def plot_trade_day(
    day_df: pd.DataFrame,
    session: str,
    trades: pd.DataFrame,
    symbol: str,
    out_png: Path,
    *,
    tag: str,
    sl_r: float,
    tp_r: float,
) -> Dict:
    day = day_df.set_index("ts").sort_index()
    fig, (ax, vol_ax) = plt.subplots(
        2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04}
    )
    trigs = day[day["p75_trigger"].astype(bool)]
    first_ts = trigs.index[0] if len(trigs) else None
    if first_ts is not None:
        row = day.loc[first_ts]
        lo, hi = float(row["low"]), float(row["high"])
        r = hi - lo
        after = day.index >= first_ts
        ax.fill_between(day.index, lo, hi, where=after, step="post", color="#f5b041", alpha=0.28, zorder=1, label="First P75")
        ax.axhline(hi, color="#d35400", lw=1.0, ls="--", alpha=0.85)
        ax.axhline(lo, color="#d35400", lw=1.0, ls="--", alpha=0.85)
        if r > 0:
            ax.axhline(hi + r, color="#9a9a9a", lw=0.9, alpha=0.35, label=f"+1R")
            ax.axhline(lo - r, color="#9a9a9a", lw=0.9, alpha=0.35, label=f"−1R")
            if sl_r < 1.0:
                ax.axhline(hi - sl_r * r, color="#c0392b", lw=1.0, ls=":", alpha=0.7, label=f"SL {sl_r:g}R long")
                ax.axhline(lo + sl_r * r, color="#c0392b", lw=1.0, ls=":", alpha=0.7, label=f"SL {sl_r:g}R short")
            if tp_r and tp_r > 1:
                ax.axhline(hi + tp_r * r, color="#555555", lw=1.0, ls=":", alpha=0.55, label=f"+{tp_r:g}R")
                ax.axhline(lo - tp_r * r, color="#555555", lw=1.0, ls=":", alpha=0.55, label=f"−{tp_r:g}R")
        ax.scatter([first_ts], [hi + (day["high"].max() - day["low"].min()) * 0.012], marker="D", s=70, color="#d35400", zorder=10)

    plot_candles(ax, day, width_days=(1 / (24 * 60)) * 0.72)
    ax.step(day.index, day["st"].where(day["st_dir"] == 1), where="post", color="#009c5b", lw=1.35, zorder=5)
    ax.step(day.index, day["st"].where(day["st_dir"] == -1), where="post", color="#d62728", lw=1.35, zorder=5)

    day_net = 0.0
    for _, tr in trades.iterrows():
        long = tr["side"] == "long"
        color = "#006dce" if long else "#7b3fb2"
        et, xt = tr["entry_ts"], tr["exit_ts"]
        ep, xp = float(tr["entry"]), float(tr["exit"])
        ax.scatter([et], [ep], marker="^" if long else "v", s=115, color=color, zorder=11)
        ax.scatter([xt], [xp], marker="x", s=90, color=color, zorder=11)
        ax.plot([et, xt], [ep, xp], color=color, linewidth=1.2, alpha=0.8, zorder=9)
        ax.annotate(
            f"{tr['side']} ${tr['net_usd']:.0f}\n{tr['exit_reason']}",
            xy=(et, ep),
            xytext=(8, 22 if long else -28),
            textcoords="offset points",
            fontsize=8,
            weight="bold",
            color=color,
            arrowprops={"arrowstyle": "->", "color": color, "lw": 0.8},
        )
        day_net += float(tr["net_usd"])

    colors = np.where(day["close"] >= day["open"], "#168a5a", "#c43d3d")
    vol_ax.bar(day.index, day["volume"], width=(1 / (24 * 60)) * 0.72, color=colors, alpha=0.45)
    vol_ax.xaxis.set_major_locator(mdates.MinuteLocator(byminute=[30, 0], tz=day.index.tz))
    vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=day.index.tz))
    for lab in vol_ax.get_xticklabels():
        lab.set_rotation(90)
        lab.set_fontsize(7)
    ax.set_title(
        f"{symbol} first-P75 OCO [{tag}] · {session} · {len(trades)} unit(s) ${day_net:,.0f}",
        fontsize=12,
        fontweight="bold",
    )
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    ax.legend(loc="upper left", fontsize=7)
    ax.set_xlim(day.index[0], day.index[-1])
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=135, bbox_inches="tight")
    plt.close(fig)
    return {"net_usd": day_net, "trades": len(trades)}


def write_visual_charts(
    symbol: str, df: pd.DataFrame, sessions: List[str], root: Optional[Path] = None
) -> Path:
    out = hub(symbol, root) / "charts_visual"
    out.mkdir(parents=True, exist_ok=True)
    for i, sess in enumerate(sessions, start=1):
        plot_visual_day(df[df["session"] == sess], sess, symbol, out / f"{i:03d}_{sess}_{symbol.lower()}_p75.png")
        if i % 20 == 0:
            print(f"  visual {i}/{len(sessions)}", flush=True)
    (out / "INDEX.md").write_text(
        f"# {symbol} first-P75 visual charts\n\n{len(sessions)} RTH days\n", encoding="utf-8"
    )
    log_run(
        run_class="other",
        variant_slug=f"{symbol.lower()}_first_p75_visual_charts",
        instrument=symbol,
        hub_path=str(out.relative_to(REPO)),
        units=len(sessions),
        notes="visual first-P75 day charts",
    )
    return out


def write_trade_charts(
    symbol: str,
    df: pd.DataFrame,
    chart_sessions: List[str],
    result: Dict,
    folder: str,
    root: Optional[Path] = None,
) -> Path:
    out = hub(symbol, root) / folder
    out.mkdir(parents=True, exist_ok=True)
    trades = load_trades(Path(result["fills_path"]), result["strategy_id"], symbol)
    trade_sessions = set(trades["session"].tolist())
    sessions = [s for s in chart_sessions if s in trade_sessions]
    manifest = []
    for i, sess in enumerate(sessions, start=1):
        day_tr = trades[trades["session"] == sess]
        png = out / f"{i:03d}_{sess}_{symbol.lower()}_{result['tag']}.png"
        stats = plot_trade_day(
            df[df["session"] == sess],
            sess,
            day_tr,
            symbol,
            png,
            tag=result["tag"],
            sl_r=float(result["sl_r"]),
            tp_r=float(result["tp_r"]),
        )
        manifest.append(
            {
                "idx": i,
                "session": sess,
                "trades": int(stats["trades"]),
                "net_usd": float(stats["net_usd"]),
                "chart": png.name,
            }
        )
        if i % 20 == 0 or i == len(sessions):
            print(f"  {folder} {i}/{len(sessions)}", flush=True)
    man = pd.DataFrame(manifest)
    man.to_csv(out / "chart_manifest.csv", index=False)
    total = float(man["net_usd"].sum()) if len(man) else 0.0
    lines = [
        f"# {symbol} first-P75 OCO `{result['tag']}` — `{folder}`",
        "",
        f"- N/S **{result['ns']:.2f}** · net ${result['net_usd']:,.0f} · stress ${result['stress_dd_usd']:,.0f}",
        f"- exit={result['exit_mode']} tp_r={result['tp_r']} sl_r={result['sl_r']}",
        f"- Days charted: {len(sessions)} · pack day-net ${total:,.0f}",
        "",
        "| idx | session | units | net | chart |",
        "|---:|---|---:|---:|---|",
    ]
    for m in manifest:
        lines.append(f"| {m['idx']} | {m['session']} | {m['trades']} | ${m['net_usd']:.0f} | [{m['chart']}]({m['chart']}) |")
    (out / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    log_run(
        run_class="other",
        variant_slug=f"{symbol.lower()}_first_p75_oco_{result['tag']}_charts",
        instrument=symbol,
        hub_path=str(out.relative_to(REPO)),
        net_usd=total,
        trades=int(result["trades"]),
        ns=float(result["ns"]),
        notes=f"trade charts {folder}",
    )
    return out


def run_market(
    symbol: str,
    days: int,
    warmup: int,
    email: bool,
    to: str,
    *,
    tags: Optional[Sequence[str]] = None,
    root: Optional[Path] = None,
    charts: bool = True,
) -> Dict:
    root = root or ROOT
    h = hub(symbol, root)
    h.mkdir(parents=True, exist_ok=True)
    print(f"\n===== {symbol} =====", flush=True)
    df, chart_sessions = load_1m_front_rth(symbol, warmup, days)
    trade_start, trade_end = chart_sessions[0], chart_sessions[-1]
    print(f"  window {trade_start}→{trade_end} bars={len(df):,}", flush=True)

    specs = list(VARIANT_SPECS)
    if tags:
        want = {t.strip() for t in tags if t.strip()}
        specs = [s for s in VARIANT_SPECS if s["tag"] in want]
        if not specs:
            raise ValueError(f"no VARIANT_SPECS match tags={sorted(want)}")

    print("  ST/P75 …", flush=True)
    df = attach_st_p75(df)
    if charts:
        print("  visual charts …", flush=True)
        write_visual_charts(symbol, df, chart_sessions, root=root)

    bars = df_to_bars(df, symbol)
    audit_bars = [AuditBar(ts=b.ts, open=b.open, high=b.high, low=b.low, close=b.close) for b in bars]

    results: List[Dict] = []
    for spec in specs:
        results.append(
            run_broker_variant(
                symbol=symbol,
                bars=bars,
                audit_bars=audit_bars,
                trade_start=trade_start,
                trade_end=trade_end,
                days=days,
                spec=spec,
                root=root,
            )
        )

    summary = pd.DataFrame([{k: r[k] for k in r if k != "fill_reasons"} for r in results])
    summary = summary.sort_values("ns", ascending=False).reset_index(drop=True)
    summary.to_csv(h / "summary.csv", index=False)

    by_tag = {r["tag"]: r for r in results}
    fam_001 = [r for r in results if r["family"] == "0_0_1"]
    best_001 = max(fam_001, key=lambda r: r["ns"]) if fam_001 else summary.iloc[0].to_dict()

    if charts:
        print("  trade charts …", flush=True)
        if "1_0_0" in by_tag:
            write_trade_charts(symbol, df, chart_sessions, by_tag["1_0_0"], "charts_1_0_0", root=root)
        if fam_001:
            write_trade_charts(symbol, df, chart_sessions, best_001, "charts_0_0_1", root=root)
        if "1_0_1" in by_tag:
            write_trade_charts(symbol, df, chart_sessions, by_tag["1_0_1"], "charts_1_0_1", root=root)

    # SL0.5 comparison table (only when both sides present)
    sl_rows = []
    for base in ("1_0_0", "0_0_1_eod", "0_0_1_tp6r"):
        if base in by_tag and f"{base}_sl05" in by_tag:
            a = by_tag[base]
            b = by_tag[f"{base}_sl05"]
            sl_rows.append(
                {
                    "base": base,
                    "ns_sl1": a["ns"],
                    "net_sl1": a["net_usd"],
                    "ns_sl05": b["ns"],
                    "net_sl05": b["net_usd"],
                    "delta_ns": b["ns"] - a["ns"],
                    "sl05_helps": b["ns"] > a["ns"],
                }
            )
    if sl_rows:
        pd.DataFrame(sl_rows).to_csv(h / "sl05_comparison.csv", index=False)

    md = [
        f"# {symbol} first-P75 OCO suite",
        "",
        f"- Window: **{trade_start} → {trade_end}** ({days} RTH days)",
        f"- Best overall N/S: **{summary.iloc[0]['tag']}** = {summary.iloc[0]['ns']:.2f}",
    ]
    if fam_001:
        md.append(f"- Best 0_0_1: **{best_001['tag']}** = {best_001['ns']:.2f}")
    md += [
        "",
        "## All variants",
        "",
        "| Tag | Exit | SL_R | Trades | WR | Net | Stress | N/S |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for r in summary.to_dict("records"):
        md.append(
            f"| {r['tag']} | {r['exit_mode']}/tp={r['tp_r']} | {r['sl_r']} | {r['trades']} | "
            f"{r['win_rate']:.1f}% | ${r['net_usd']:,.0f} | ${r['stress_dd_usd']:,.0f} | **{r['ns']:.2f}** |"
        )
    if sl_rows:
        md += [
            "",
            "## Does 0.5 SL help?",
            "",
            "| Base | N/S@1R | N/S@0.5R | ΔN/S | Helps? |",
            "|---|---:|---:|---:|---|",
        ]
        for r in sl_rows:
            md.append(
                f"| {r['base']} | {r['ns_sl1']:.2f} | {r['ns_sl05']:.2f} | {r['delta_ns']:+.2f} | "
                f"{'YES' if r['sl05_helps'] else 'no'} |"
            )
    if charts:
        md += [
            "",
            "## Chart packs",
            "",
            f"- Visual: `charts_visual/`",
            f"- Best overall (`{summary.iloc[0]['tag']}`)",
            "",
        ]
    md += ["_Research only._", ""]
    (h / "SUMMARY.md").write_text("\n".join(md), encoding="utf-8")

    body = (
        f"{symbol} first-P75 OCO suite complete\n\n"
        f"Window: {trade_start} → {trade_end} ({days}d)\n"
        f"Best N/S: {summary.iloc[0]['tag']} = {summary.iloc[0]['ns']:.2f}\n"
        f"Hub: {h}\n"
    )
    (h / "EMAIL.txt").write_text(body, encoding="utf-8")
    if email:
        send_email(
            subject=f"potions: {symbol} first-P75 OCO ({days}d) — best {summary.iloc[0]['tag']} N/S {summary.iloc[0]['ns']:.2f}",
            body=body,
            to=to,
        )
    print("\n".join(md), flush=True)
    return {"symbol": symbol, "summary": summary, "best_001": best_001, "sl05": sl_rows}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--markets", default="MNQ,NQ,ES,MES")
    ap.add_argument("--days", type=int, default=100)
    ap.add_argument("--warmup-days", type=int, default=60)
    ap.add_argument("--tags", default="", help="Comma tags to run (default: all VARIANT_SPECS)")
    ap.add_argument("--root", default="", help="Hub root override (default: first_p75_oco_suite)")
    ap.add_argument("--no-charts", action="store_true")
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)

    root = Path(args.root) if args.root else ROOT
    if not root.is_absolute():
        root = REPO / root
    root.mkdir(parents=True, exist_ok=True)
    markets = [m.strip().upper() for m in args.markets.split(",") if m.strip()]
    tags = [t.strip() for t in args.tags.split(",") if t.strip()] or None
    all_out = []
    failures = []
    for sym in markets:
        try:
            all_out.append(
                run_market(
                    sym,
                    args.days,
                    args.warmup_days,
                    args.email,
                    args.to,
                    tags=tags,
                    root=root,
                    charts=not args.no_charts,
                )
            )
        except Exception:
            err = traceback.format_exc()
            failures.append((sym, err))
            (root / f"FAILED_{sym}.txt").write_text(err, encoding="utf-8")
            print(err, flush=True)
            if args.email:
                try:
                    send_email(subject=f"potions: {sym} first-P75 OCO suite FAILED", body=err[-4000:], to=args.to)
                except Exception:
                    pass

    if all_out:
        lines = [f"# First-P75 OCO suite — cross-market ({args.days}d)", ""]
        for o in all_out:
            s = o["summary"]
            lines.append(f"## {o['symbol']}")
            lines.append(f"- Best: `{s.iloc[0]['tag']}` N/S **{s.iloc[0]['ns']:.2f}**")
            if o.get("sl05"):
                lines.append(
                    f"- 0.5SL helps on: "
                    + (", ".join(r["base"] for r in o["sl05"] if r["sl05_helps"]) or "none")
                )
            lines.append("")
        (root / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        if args.email:
            send_email(
                subject=f"potions: first-P75 OCO rollup {args.days}d ({','.join(o['symbol'] for o in all_out)})",
                body="\n".join(lines) + f"\nHub root: {root}\n",
                to=args.to,
            )

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
