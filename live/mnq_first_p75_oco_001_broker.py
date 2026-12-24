"""Runner-only ``0_0_1`` first-P75 OCO: EOD close vs TP@6R (risk still 1R).

Same entry as ``1_0_0`` (first same-day P75 → OCO @ [L,H], SL opposing boundary).
Two exit variants; chart the better Net/Stress under ``charts_0_0_1/``.

  PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src \\
    python -m live.mnq_first_p75_oco_001_broker --days 100 --email
"""

from __future__ import annotations

import argparse
import json
import shutil
import traceback
from pathlib import Path
from typing import Dict, List, Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .build_nq_1m_10am_open_sample_charts import plot_candles
from .engine import Engine
from .mnq_1m_rth_p75_day_charts import attach_st_p75, load_mnq_1m_front_rth
from .mnq_first_p75_oco_1r_broker import append_dsr_trial, df_to_bars
from .models import StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import Bar as AuditBar, audit_units, units_from_live_fills
from .replay_realism import hardened_replay_engine_kwargs
from .run_ledger import begin_run, complete_run
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "mnq_first_p75_oco_001_broker"
CHARTS = OUT / "charts_0_0_1"
TICK = 0.25
FEE = 1.50
POINT_VALUE = 2.0
NY = "America/New_York"

VARIANTS = [
    {
        "slug": "runner_eod",
        "label": "0_0_1 runner EOD close",
        "exit_mode": "eod",
        "tp_r": 0.0,
        "flatten_rth_end": True,
    },
    {
        "slug": "runner_tp6r",
        "label": "0_0_1 runner TP@6R (risk 1R)",
        "exit_mode": "rr",
        "tp_r": 6.0,
        "flatten_rth_end": True,
    },
]


def run_one(
    *,
    bars,
    audit_bars,
    trade_start: str,
    trade_end: str,
    variant: Dict,
    days: int,
) -> Dict:
    slug = variant["slug"]
    sid = f"mnq_first_p75_oco_001_{slug}"
    state_root = OUT / "states" / sid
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
        timeframes="1m",
        max_contracts=1,
        max_open_orders=8,
        config_json=json.dumps(
            {
                "timeframe": "1m",
                "atr_len": 14,
                "atr_mult": 3.0,
                "min_legs": 10,
                "qty": 1,
                "rth_only": True,
                "trade_start_date": trade_start,
                "flatten_rth_end": bool(variant["flatten_rth_end"]),
                "exit_mode": variant["exit_mode"],
                "tp_r": float(variant["tp_r"]),
            },
            sort_keys=True,
        ),
    )
    store.write_table("strategy_instances", [as_row(inst)])

    trial_id = append_dsr_trial(
        f"MNQ first-P75 OCO {variant['label']} {trade_start}→{trade_end}"
    )
    run_id = begin_run(
        run_class="broker_like",
        variant_slug=sid,
        instrument="MNQ",
        hub_path="live/state/mnq_first_p75_oco_001_broker",
        engine="Engine+PaperBroker(first_p75_oco_1r/0_0_1)",
        dsr_trial_id=trial_id,
        meta={"variant": slug, "exit_mode": variant["exit_mode"], "tp_r": variant["tp_r"]},
    )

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
    print(f"  [{slug}] feeding {len(bars):,} bars …", flush=True)
    for i, b in enumerate(bars, start=1):
        engine.process_bar(b)
        if i % 20000 == 0:
            print(f"    {i:,}/{len(bars):,}", flush=True)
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
    units = kept

    audit = audit_units(
        name=f"MNQ first-P75 OCO {variant['label']}",
        slug=sid,
        source=fills_path,
        bar_source=str(REPO / "mnq/raw/mnq_1m_latest.csv"),
        bars=audit_bars,
        units=units,
        instrument="MNQ",
        notes=f"0_0_1 runner; exit_mode={variant['exit_mode']} tp_r={variant['tp_r']}",
        output_root=OUT / "audits" / sid,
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
        "slug": slug,
        "label": variant["label"],
        "strategy_id": sid,
        "exit_mode": variant["exit_mode"],
        "tp_r": float(variant["tp_r"]),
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
    )
    print(
        f"  [{slug}] trades={result['trades']} net=${result['net_usd']:,.0f} "
        f"stress=${result['stress_dd_usd']:,.0f} N/S={result['ns']:.2f} wr={result['win_rate']:.1f}%",
        flush=True,
    )
    return result


def _ts(x) -> pd.Timestamp:
    t = pd.Timestamp(x)
    if t.tzinfo is None:
        return t.tz_localize(NY)
    return t.tz_convert(NY)


def load_trades(fills_path: Path, sid: str) -> pd.DataFrame:
    units = units_from_live_fills(fills_path, sid)
    rows = []
    for u in units:
        et, xt = _ts(u.entry_ts), _ts(u.exit_ts)
        long = str(u.direction).lower().startswith("l")
        pts = (float(u.exit_price) - float(u.entry_price)) * (1.0 if long else -1.0)
        net = pts * POINT_VALUE - 2.0 * FEE
        rows.append(
            {
                "trade_id": u.trade_id,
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


def plot_day_with_trades(
    day_df: pd.DataFrame,
    session: str,
    trades: pd.DataFrame,
    out_png: Path,
    *,
    winner: Dict,
) -> Dict:
    day = day_df.set_index("ts").sort_index()
    fig, (ax, vol_ax) = plt.subplots(
        2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04}
    )

    trigs = day[day["p75_trigger"].astype(bool)]
    first_ts = trigs.index[0] if len(trigs) else None
    rng_hi = rng_lo = r_width = None
    tp_r = float(winner.get("tp_r") or 0.0)
    if first_ts is not None:
        row = day.loc[first_ts]
        rng_lo, rng_hi = float(row["low"]), float(row["high"])
        r_width = rng_hi - rng_lo
        after = day.index >= first_ts
        ax.fill_between(
            day.index, rng_lo, rng_hi, where=after, step="post",
            color="#f5b041", alpha=0.28, zorder=1, label="First P75 [L,H]",
        )
        ax.axhline(rng_hi, color="#d35400", lw=1.05, ls="--", alpha=0.85, zorder=2)
        ax.axhline(rng_lo, color="#d35400", lw=1.05, ls="--", alpha=0.85, zorder=2)
        if r_width > 0:
            # Always show 1R risk lines (faint)
            ax.axhline(rng_hi + r_width, color="#9a9a9a", lw=0.9, alpha=0.35, zorder=2, label=f"+1R ({rng_hi + r_width:.2f})")
            ax.axhline(rng_lo - r_width, color="#9a9a9a", lw=0.9, alpha=0.35, zorder=2, label=f"−1R ({rng_lo - r_width:.2f})")
            if winner.get("exit_mode") == "rr" and tp_r > 1:
                ax.axhline(
                    rng_hi + tp_r * r_width, color="#555555", lw=1.1, ls=":", alpha=0.55, zorder=2,
                    label=f"+{tp_r:g}R TP ({rng_hi + tp_r * r_width:.2f})",
                )
                ax.axhline(
                    rng_lo - tp_r * r_width, color="#555555", lw=1.1, ls=":", alpha=0.55, zorder=2,
                    label=f"−{tp_r:g}R TP ({rng_lo - tp_r * r_width:.2f})",
                )
        pad = (day["high"].max() - day["low"].min()) * 0.012
        ax.scatter([first_ts], [rng_hi + pad], marker="D", s=70, color="#d35400", zorder=10, label="First P75")

    plot_candles(ax, day, width_days=(1 / (24 * 60)) * 0.72)
    ax.step(day.index, day["st"].where(day["st_dir"] == 1), where="post", color="#009c5b", lw=1.35, label="ST bull", zorder=5)
    ax.step(day.index, day["st"].where(day["st_dir"] == -1), where="post", color="#d62728", lw=1.35, label="ST bear", zorder=5)

    day_net = 0.0
    n_tr = 0
    for _, tr in trades.iterrows():
        n_tr += 1
        long = tr["side"] == "long"
        color = "#006dce" if long else "#7b3fb2"
        et, xt = tr["entry_ts"], tr["exit_ts"]
        ep, xp = float(tr["entry"]), float(tr["exit"])
        ax.scatter([et], [ep], marker="^" if long else "v", s=115, color=color, zorder=11)
        ax.scatter([xt], [xp], marker="x", s=90, color=color, zorder=11)
        ax.plot([et, xt], [ep, xp], color=color, linewidth=1.2, alpha=0.8, zorder=9)
        ax.annotate(
            f"1 {tr['side']} ${tr['net_usd']:.0f}\n{tr['exit_reason']}",
            xy=(et, ep),
            xytext=(8, 22 if long else -28),
            textcoords="offset points",
            fontsize=8,
            weight="bold",
            color=color,
            arrowprops={"arrowstyle": "->", "color": color, "lw": 0.8},
            zorder=12,
        )
        day_net += float(tr["net_usd"])

    if n_tr:
        ax.scatter([], [], marker="^", s=90, color="#006dce", label="Long entry")
        ax.scatter([], [], marker="v", s=90, color="#7b3fb2", label="Short entry")
        ax.scatter([], [], marker="x", s=70, color="#333333", label="Exit")

    ax.axvline(day.index[0], color="#0057b8", ls="--", lw=0.9, alpha=0.55)
    ax.axvline(day.index[-1], color="#333333", ls="--", lw=0.9, alpha=0.55)
    colors = np.where(day["close"] >= day["open"], "#168a5a", "#c43d3d")
    vol_ax.bar(day.index, day["volume"], width=(1 / (24 * 60)) * 0.72, color=colors, alpha=0.45)
    vol_ax.xaxis.set_major_locator(mdates.MinuteLocator(byminute=[30, 0], tz=day.index.tz))
    vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=day.index.tz))
    for lab in vol_ax.get_xticklabels():
        lab.set_rotation(90)
        lab.set_fontsize(7)

    ax.set_title(
        f"MNQ 1m RTH first-P75 OCO 0_0_1 [{winner['slug']}] · {session} · "
        f"{n_tr} trade(s) ${day_net:,.0f}",
        fontsize=12,
        fontweight="bold",
    )
    ax.set_ylabel("Price")
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    ax.legend(loc="upper left", fontsize=8)
    ax.set_xlim(day.index[0], day.index[-1])
    vol_ax.set_ylabel("Volume")
    vol_ax.grid(True, color="#e2e2e2", linewidth=0.45, alpha=0.6)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=135, bbox_inches="tight")
    plt.close(fig)
    return {"session": session, "trades": n_tr, "net_usd": day_net}


def chart_winner(winner: Dict, chart_sessions: List[str], df: pd.DataFrame, attach: int, email: bool, to: str) -> None:
    CHARTS.mkdir(parents=True, exist_ok=True)
    trades = load_trades(Path(winner["fills_path"]), winner["strategy_id"])
    trade_sessions = set(trades["session"].tolist())
    sessions = [s for s in chart_sessions if s in trade_sessions]
    manifest = []
    chart_paths: List[Path] = []
    for i, sess in enumerate(sessions, start=1):
        day = df[df["session"] == sess]
        day_tr = trades[trades["session"] == sess]
        png = CHARTS / f"{i:03d}_{sess}_mnq_first_p75_oco_001.png"
        stats = plot_day_with_trades(day, sess, day_tr, png, winner=winner)
        manifest.append(
            {
                "idx": i,
                "session": sess,
                "trades": int(stats["trades"]),
                "net_usd": float(stats["net_usd"]),
                "side": ",".join(day_tr["side"].tolist()),
                "exit_reason": ",".join(day_tr["exit_reason"].tolist()),
                "chart": png.name,
            }
        )
        chart_paths.append(png)
        if i % 10 == 0 or i == len(sessions):
            print(f"  charted {i}/{len(sessions)}", flush=True)

    man = pd.DataFrame(manifest)
    man.to_csv(CHARTS / "chart_manifest.csv", index=False)
    total_net = float(man["net_usd"].sum()) if len(man) else 0.0
    lines = [
        f"# MNQ first-P75 OCO **0_0_1** trade charts — winner `{winner['slug']}`",
        "",
        f"- Winner: **{winner['label']}** (N/S **{winner['ns']:.2f}**, net ${winner['net_usd']:,.0f})",
        f"- Exit: `exit_mode={winner['exit_mode']}` `tp_r={winner['tp_r']}` · risk always 1R (opposing boundary)",
        f"- Traded days charted: **{len(sessions)}**",
        f"- Pack day-net sum: **${total_net:,.2f}**",
        "",
        "| idx | session | side | exit | net | chart |",
        "|---:|---|---|---|---:|---|",
    ]
    for m in manifest:
        lines.append(
            f"| {m['idx']} | {m['session']} | {m['side']} | {m['exit_reason']} | "
            f"${m['net_usd']:.0f} | [{m['chart']}]({m['chart']}) |"
        )
    (CHARTS / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    html = [
        "<!doctype html><html><head><meta charset='utf-8'><title>MNQ 0_0_1</title>",
        "<style>body{font-family:system-ui,sans-serif;margin:1.5rem} img{max-width:100%;margin:0 0 1.5rem;border:1px solid #ddd}</style>",
        "</head><body>",
        f"<h1>MNQ first-P75 OCO 0_0_1 — {winner['slug']}</h1>",
        f"<p>{winner['label']} · N/S {winner['ns']:.2f} · {len(sessions)} traded days</p>",
    ]
    for m in reversed(manifest):
        html.append(f"<h3>{m['session']} — {m['side']} ${m['net_usd']:.0f}</h3>")
        html.append(f"<img src='{m['chart']}' loading='lazy'/>")
    html.append("</body></html>")
    (CHARTS / "index.html").write_text("\n".join(html), encoding="utf-8")

    if email and chart_paths:
        ranked = man.sort_values("net_usd")
        pick = set(list(ranked.head(3)["idx"]) + list(ranked.tail(3)["idx"]) + list(man.tail(6)["idx"]))
        attach_paths = [CHARTS / m["chart"] for m in manifest if m["idx"] in pick][:attach]
        body = (
            f"MNQ first-P75 OCO 0_0_1 winner charts\n\n"
            f"Winner: {winner['label']} ({winner['slug']})\n"
            f"N/S {winner['ns']:.2f} · net ${winner['net_usd']:,.2f} · stress ${winner['stress_dd_usd']:,.2f}\n"
            f"Charts: {CHARTS} ({len(sessions)} days)\n"
        )
        send_email(
            subject=f"potions charts: MNQ 0_0_1 {winner['slug']} N/S {winner['ns']:.2f} (+{len(attach_paths)} PNGs)",
            body=body,
            to=to,
            attachments=[str(p) for p in attach_paths],
        )


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=100)
    ap.add_argument("--warmup-days", type=int, default=60)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--attach", type=int, default=12)
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)

    OUT.mkdir(parents=True, exist_ok=True)
    try:
        print("Loading MNQ 1m front-month RTH …", flush=True)
        df, chart_sessions = load_mnq_1m_front_rth(warmup_days=args.warmup_days, chart_days=args.days)
        trade_start, trade_end = chart_sessions[0], chart_sessions[-1]
        bars = df_to_bars(df, "MNQ")
        audit_bars = [AuditBar(ts=b.ts, open=b.open, high=b.high, low=b.low, close=b.close) for b in bars]

        rows = []
        for v in VARIANTS:
            rows.append(
                run_one(
                    bars=bars,
                    audit_bars=audit_bars,
                    trade_start=trade_start,
                    trade_end=trade_end,
                    variant=v,
                    days=args.days,
                )
            )

        summary = pd.DataFrame([{k: r[k] for k in r if k != "fill_reasons"} for r in rows])
        summary = summary.sort_values("ns", ascending=False).reset_index(drop=True)
        summary.to_csv(OUT / "summary.csv", index=False)
        winner = max(rows, key=lambda r: r["ns"])
        (OUT / "winner.json").write_text(json.dumps(winner, indent=2, default=str), encoding="utf-8")

        md = [
            "# MNQ first-P75 OCO **0_0_1** runner — EOD vs TP@6R",
            "",
            f"- Window: **{trade_start} → {trade_end}** ({args.days} RTH sessions)",
            "- Entry: first same-day P75 → OCO @ [L,H]; **SL = opposing boundary (1R risk)**",
            "- Variants: runner EOD flatten vs runner TP at **6R** (still 1R stop)",
            f"- **Winner by N/S:** `{winner['slug']}` — **{winner['ns']:.2f}** "
            f"(net ${winner['net_usd']:,.0f} / stress ${winner['stress_dd_usd']:,.0f})",
            "",
            "| Rank | Variant | Exit | Trades | WR | Net | Stress | N/S |",
            "|---:|---|---|---:|---:|---:|---:|---:|",
        ]
        for i, r in enumerate(summary.to_dict("records"), start=1):
            md.append(
                f"| {i} | {r['label']} | {r['exit_mode']}/tp_r={r['tp_r']} | {r['trades']} | "
                f"{r['win_rate']:.1f}% | ${r['net_usd']:,.0f} | ${r['stress_dd_usd']:,.0f} | **{r['ns']:.2f}** |"
            )
        md += [
            "",
            f"- Charts (winner only): [`charts_0_0_1/`](charts_0_0_1/)",
            "",
            "## Stance",
            "",
            "_Research only — 100-session sample. Do not promote from this pass alone._",
            "",
        ]
        (OUT / "SUMMARY.md").write_text("\n".join(md), encoding="utf-8")

        print("Computing ST/P75 for charts …", flush=True)
        df_p75 = attach_st_p75(df)
        print(f"Charting winner `{winner['slug']}` → {CHARTS}", flush=True)
        chart_winner(winner, chart_sessions, df_p75, args.attach, False, args.to)

        body = (
            f"MNQ first-P75 OCO 0_0_1 runner — EOD vs TP@6R\n\n"
            f"Window: {trade_start} → {trade_end}\n\n"
            + "\n".join(
                f"  {r['slug']}: N/S {r['ns']:.2f}  net ${r['net_usd']:,.0f}  "
                f"stress ${r['stress_dd_usd']:,.0f}  trades {r['trades']}  WR {r['win_rate']:.1f}%"
                for r in rows
            )
            + f"\n\nWinner: {winner['slug']} (N/S {winner['ns']:.2f})\n"
            f"Charts: {CHARTS}\n"
            f"Hub: {OUT}\n"
            f"Stance: research only.\n"
        )
        (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")

        if args.email:
            # Attach winner chart samples
            man = pd.read_csv(CHARTS / "chart_manifest.csv") if (CHARTS / "chart_manifest.csv").exists() else pd.DataFrame()
            attach_paths = []
            if len(man):
                ranked = man.sort_values("net_usd")
                pick = set(list(ranked.head(3)["idx"]) + list(ranked.tail(3)["idx"]) + list(man.tail(6)["idx"]))
                attach_paths = [CHARTS / r["chart"] for _, r in man.iterrows() if int(r["idx"]) in pick][: args.attach]
            send_email(
                subject=(
                    f"potions: MNQ 0_0_1 winner {winner['slug']} N/S {winner['ns']:.2f} "
                    f"(vs EOD/6R)"
                ),
                body=body + f"\nAttached {len(attach_paths)} winner charts.\n",
                to=args.to,
                attachments=[str(p) for p in attach_paths] if attach_paths else None,
            )
            print("Emailed summary + charts", flush=True)

        print("\n".join(md), flush=True)
        return 0
    except Exception:
        err = traceback.format_exc()
        (OUT / "FAILED.txt").write_text(err, encoding="utf-8")
        try:
            send_email(subject="potions: MNQ 0_0_1 runner FAILED", body=err[-4000:], to=args.to)
        except Exception:
            pass
        print(err, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
