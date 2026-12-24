"""Broker-like sizing sweep + deep-check + trade charts for Daily P75 Range V2B.

Sweeps scaleout ladders (0.5R / 1R / 3R+BE) + fixed 2R/3R across all 6 futures
(ES, NQ, YM minis; MES, MNQ, MYM micros) on Engine + PaperBroker with strictly
causal expanding P75, then runs a yearly deep-check and generates trade charts
(potions-trade-charting style) for the best mini and best micro.

  python -m live.daily_p75_range_v2b_sizing_sweep --email
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import math
import shutil
import traceback
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .build_nq_1m_10am_open_sample_charts import plot_candles
from .daily_p75_range_v2b_broker import FEE_PER_UNIT, TICK_SIZE, load_daily_bars
from .daily_st_deviation_study import DAILY_FILES, SYMBOLS, load_daily_with_st
from .engine import Engine
from .models import Bar, StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import Bar as AuditBar, audit_units, units_from_live_fills
from .replay_realism import hardened_replay_engine_kwargs
from .run_ledger import begin_run, complete_run, fail_run
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "daily_p75_range_v2b_sizing_sweep"
MINIS = ("ES", "NQ", "YM")
MICROS = ("MES", "MNQ", "MYM")

# (slug, exit_mode, rr, tp1, tp2, runner)
LADDERS = [
    ("S_2R", "rr", 2.0, 0, 0, 0),
    ("S_3R", "rr", 3.0, 0, 0, 0),
    ("S_0_1_0", "ladder", 1.0, 0, 1, 0),
    ("S_1_1_1", "ladder", 1.0, 1, 1, 1),
    ("S_1_1_2", "ladder", 1.0, 1, 1, 2),
    ("S_1_1_3", "ladder", 1.0, 1, 1, 3),
    ("S_1_2_2", "ladder", 1.0, 1, 2, 2),
    ("S_2_1_2", "ladder", 1.0, 2, 1, 2),
    ("S_2_1_3", "ladder", 1.0, 2, 1, 3),
    ("S_3_1_3", "ladder", 1.0, 3, 1, 3),
]


def run_one(
    symbol: str,
    window: str,
    after_march: bool,
    ladder: Tuple[str, str, float, int, int, int],
    bars: List[Bar],
    abars: List[AuditBar],
) -> Dict:
    slug, emode, rr, q1, q2, q3 = ladder
    sid = f"{symbol.lower()}_{window}_{slug}"
    state_root = OUT / "states" / sid
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)

    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    max_c = (q1 + q2 + q3) if emode == "ladder" else 1
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="daily_p75_range_v2b",
        version="v1",
        instrument=symbol,
        broker_instrument=symbol,
        account_mode="paper",
        enabled=True,
        timeframes="1d",
        max_contracts=max(1, max_c),
        max_open_orders=16,
        config_json=json.dumps(
            {
                "timeframe": "1d",
                "atr_len": 14,
                "atr_mult": 3.0,
                "min_legs": 10,
                "fixed_p75_atr": 0.0,
                "after_march": after_march,
                "exit_mode": emode,
                "rr": rr,
                "tp1_qty": q1,
                "tp2_qty": q2,
                "runner_qty": q3,
            },
            sort_keys=True,
        ),
    )
    store.write_table("strategy_instances", [as_row(inst)])
    eng_kwargs = hardened_replay_engine_kwargs(slippage_ticks=1.0)
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        tick_size={symbol: TICK_SIZE[symbol]},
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

    fills_path = state_root / "fills.csv"
    units = units_from_live_fills(fills_path, sid)
    audit = audit_units(
        name=f"{symbol} {window} {slug}",
        slug=sid,
        source=fills_path,
        bar_source=DAILY_FILES[symbol],
        bars=abars,
        units=units,
        instrument=symbol,
        notes=f"Engine+PaperBroker causal expanding P75; {window} {slug}",
        output_root=OUT / "audits" / sid,
        fee_per_unit=FEE_PER_UNIT,
    )
    stress = float(audit.intrabar_mtm_dd_usd)
    ns = float(audit.net_usd) / abs(stress) if stress else 0.0
    wr = 100.0 * audit.win_units / audit.units if audit.units else 0.0
    return {
        "symbol": symbol,
        "tier": "mini" if symbol in MINIS else "micro",
        "window": window,
        "slug": slug,
        "strategy_id": sid,
        "entry_qty": max_c,
        "trades": int(audit.trades),
        "units": int(audit.units),
        "win_rate": wr,
        "net_usd": float(audit.net_usd),
        "closed_dd_usd": float(audit.close_mtm_dd_usd),
        "stress_dd_usd": stress,
        "ns": ns,
    }


def deep_check_and_charts(winner: Dict, label: str) -> Dict:
    sym = winner["symbol"]
    sid = winner["strategy_id"]
    dc_dir = OUT / "deep_check" / f"{label}_{sid}"
    charts_dir = dc_dir / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)

    uf_path = OUT / "audits" / sid / sid / "unit_fills.csv"
    uf = pd.read_csv(uf_path)
    uf["net_usd"] = uf["usd"].astype(float) - FEE_PER_UNIT
    uf["entry_dt"] = pd.to_datetime(uf["entry_ts"], utc=True).dt.tz_convert("America/New_York")
    uf["exit_dt"] = pd.to_datetime(uf["exit_ts"], utc=True).dt.tz_convert("America/New_York")

    # Campaign-level aggregation
    camps = (
        uf.groupby("trade_id", as_index=False)
        .agg(
            entry_dt=("entry_dt", "min"),
            exit_dt=("exit_dt", "max"),
            entry_price=("entry_price", "first"),
            exit_price=("exit_price", "last"),
            net_usd=("net_usd", "sum"),
            units=("unit_id", "count"),
            exit_reasons=("exit_reason", lambda s: "/".join(sorted(set(s.astype(str))))),
            all_sl=("exit_reason", lambda s: all("sl" in str(x) or "stop" in str(x) for x in s)),
        )
        .sort_values("entry_dt")
        .reset_index(drop=True)
    )
    camps["year"] = camps["entry_dt"].dt.year
    camps.to_csv(dc_dir / "campaigns.csv", index=False)

    # Yearly breakdown
    yr_rows = []
    for yr, g in camps.groupby("year"):
        nets = g["net_usd"].to_numpy(float)
        eq = np.cumsum(nets)
        pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
        dd = float((eq - pk).min())
        net = float(nets.sum())
        ns = net / abs(dd) if dd < 0 else (99.0 if net > 0 else 0.0)
        yr_rows.append(
            {
                "year": int(yr),
                "trades": int(len(g)),
                "wins": int((nets > 0).sum()),
                "wr_pct": round(100.0 * float((nets > 0).mean()), 1),
                "full_sl": int(g["all_sl"].sum()),
                "net_usd": round(net, 2),
                "closed_dd_usd": round(dd, 2),
                "ns": round(ns, 2),
            }
        )
    yr_df = pd.DataFrame(yr_rows)
    yr_df.to_csv(dc_dir / "yearly.csv", index=False)

    # Trade charts (potions-trade-charting style: 18x8.5 wide, plot_candles, step ST, volume)
    df_daily = load_daily_with_st(sym)
    idx = df_daily.index
    cards = []
    manifest = []
    for k, row in camps.iterrows():
        edt = pd.Timestamp(row["entry_dt"]).tz_localize(None).normalize()
        xdt = pd.Timestamp(row["exit_dt"]).tz_localize(None).normalize()
        i0 = max(0, int(idx.searchsorted(edt)) - 35)
        i1 = min(len(df_daily), int(idx.searchsorted(xdt)) + 15)
        win = df_daily.iloc[i0:i1]
        if win.empty:
            continue

        fig, (ax, vol_ax) = plt.subplots(
            2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04}
        )
        plot_candles(ax, win, width_days=0.62)
        bull = win["supertrend"].where(win["st_trend"] == 1)
        bear = win["supertrend"].where(win["st_trend"] == -1)
        ax.step(win.index, bull, where="post", color="#009c5b", lw=1.35, label="Daily ST ATR(14)x3 bull")
        ax.step(win.index, bear, where="post", color="#d62728", lw=1.35, label="Daily ST ATR(14)x3 bear")

        color = "#006dce" if row["net_usd"] >= 0 else "#d62728"
        ax.scatter([edt], [row["entry_price"]], color="#006dce", marker="^", s=115, zorder=11, label=f"Entry @ {row['entry_price']:.2f}")
        ax.scatter([xdt], [row["exit_price"]], color=color, marker="x", s=95, zorder=11, label=f"Exit @ {row['exit_price']:.2f}")
        ax.plot([edt, xdt], [row["entry_price"], row["exit_price"]], color=color, lw=1.3, alpha=0.85, zorder=10)
        ax.annotate(
            f"#{k+1} LONG ${row['net_usd']:+,.0f}\n{row['exit_reasons']}",
            xy=(edt, row["entry_price"]),
            xytext=(10, 24),
            textcoords="offset points",
            color=color,
            fontsize=8.5,
            weight="bold",
            arrowprops={"arrowstyle": "->", "color": color, "lw": 0.8},
        )
        ax.set_title(
            f"{sym} {winner['window']} {winner['slug']} — Trade #{k+1} ({edt.date()} → {xdt.date()}) · Net ${row['net_usd']:+,.2f} [{row['exit_reasons']}]",
            fontsize=11,
            weight="bold",
        )
        ax.set_ylabel(sym)
        ax.grid(True, color="#e2e2e2", lw=0.55, alpha=0.75)
        ax.legend(loc="upper left", fontsize=8)

        bar_colors = np.where(win["close"] >= win["open"], "#168a5a", "#c43d3d")
        vol_ax.bar(win.index, win["volume"], width=0.62, color=bar_colors, alpha=0.45)
        vol_ax.xaxis.set_major_locator(mdates.WeekdayLocator(interval=2))
        vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m-%d"))
        vol_ax.set_ylabel("Vol")
        for lbl in vol_ax.get_xticklabels():
            lbl.set_rotation(45)
            lbl.set_fontsize(7.5)

        fname = f"{k+1:03d}_{edt.strftime('%Y-%m-%d')}_{row['trade_id']}.png"
        fig.savefig(charts_dir / fname, dpi=135, bbox_inches="tight")
        plt.close(fig)
        manifest.append({"idx": k + 1, "trade_id": row["trade_id"], "entry_date": str(edt.date()), "net_usd": round(float(row["net_usd"]), 2), "chart": f"charts/{fname}"})
        cards.append(
            f"<div class='card'><div class='cap'><b>#{k+1:02d} {edt.date()} → {xdt.date()}</b> · "
            f"Net ${row['net_usd']:+,.2f} · {html_lib.escape(str(row['exit_reasons']))}</div>"
            f"<a href='charts/{fname}' target='_blank'><img loading='lazy' src='charts/{fname}'/></a></div>"
        )

    pd.DataFrame(manifest).to_csv(dc_dir / "chart_manifest.csv", index=False)
    gallery = f"""<!doctype html><html><head><meta charset="utf-8">
<title>{label}: {sid} Deep-Check Trade Charts</title>
<style>body{{font-family:system-ui,sans-serif;margin:18px;background:#fafafa}}.card{{background:#fff;border:1px solid #ddd;border-radius:6px;padding:10px;margin-bottom:16px}}.cap{{font-size:13px;margin-bottom:6px}}img{{width:100%;height:auto;display:block}}</style>
</head><body><h2>{label.upper()}: {sid} — {len(manifest)} Trade Charts</h2>{''.join(cards)}</body></html>"""
    (dc_dir / "index.html").write_text(gallery, encoding="utf-8")

    # Deep-check markdown
    md_lines = [
        f"# Deep-Check — {label.upper()}: `{sid}`",
        "",
        f"- **Net USD:** ${winner['net_usd']:,.0f} · **Intrabar Stress DD:** ${winner['stress_dd_usd']:,.0f} · **N/S:** **{winner['ns']:.2f}**",
        f"- **Trades:** {winner['trades']} · **Units:** {winner['units']} · **Unit WR:** {winner['win_rate']:.1f}%",
        f"- **Positive years:** {int((yr_df['net_usd'] > 0).sum())}/{len(yr_df)} · **Total full-SL trades:** {int(yr_df['full_sl'].sum())}",
        "",
        "## Year-by-Year",
        "",
        "| Year | Trades | Wins | WR % | Full SL | Net USD | Closed DD | N/S |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in yr_df.iterrows():
        md_lines.append(
            f"| {int(r['year'])} | {int(r['trades'])} | {int(r['wins'])} | {r['wr_pct']:.1f}% | "
            f"{int(r['full_sl'])} | ${r['net_usd']:,.0f} | ${r['closed_dd_usd']:,.0f} | {r['ns']:.2f} |"
        )
    (dc_dir / "INDEX.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return {"dir": str(dc_dir), "yearly": yr_df, "n_charts": len(manifest), "first_chart": charts_dir / manifest[0]["chart"].split("/")[-1] if manifest else None}


def run() -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    rows: List[Dict] = []

    for sym in SYMBOLS:
        bars = load_daily_bars(sym)
        abars = [AuditBar(ts=b.ts, open=b.open, high=b.high, low=b.low, close=b.close) for b in bars]
        for window, am in (("all_year", False), ("apr_dec", True)):
            for ladder in LADDERS:
                r = run_one(sym, window, am, ladder, bars, abars)
                rows.append(r)
        print(f"Finished sizing sweep for {sym}", flush=True)

    df = pd.DataFrame(rows).sort_values("ns", ascending=False).reset_index(drop=True)
    df.to_csv(OUT / "summary.csv", index=False)

    # Pick best mini and best micro with trades >= 10
    minis_ok = df[(df["tier"] == "mini") & (df["trades"] >= 10)]
    micros_ok = df[(df["tier"] == "micro") & (df["trades"] >= 10)]
    best_mini = minis_ok.iloc[0].to_dict() if len(minis_ok) else df[df["tier"] == "mini"].iloc[0].to_dict()
    best_micro = micros_ok.iloc[0].to_dict() if len(micros_ok) else df[df["tier"] == "micro"].iloc[0].to_dict()

    dc_mini = deep_check_and_charts(best_mini, "best_mini")
    dc_micro = deep_check_and_charts(best_micro, "best_micro")

    lines = [
        "# Daily P75 Range V2B — Broker-Like Sizing Sweep + Deep-Check",
        "",
        "Strictly causal expanding P75 (`min_legs=10`), `Engine + PaperBroker`, `hardened_replay_engine_kwargs(slippage_ticks=1.0)`, `$1.50/unit` fee.",
        "",
        f"- **Best Mini (trades≥10):** `{best_mini['strategy_id']}` — Net `${best_mini['net_usd']:,.0f}`, Stress `${best_mini['stress_dd_usd']:,.0f}`, **N/S {best_mini['ns']:.2f}** ({best_mini['trades']} trades, {dc_mini['n_charts']} charts)",
        f"- **Best Micro (trades≥10):** `{best_micro['strategy_id']}` — Net `${best_micro['net_usd']:,.0f}`, Stress `${best_micro['stress_dd_usd']:,.0f}`, **N/S {best_micro['ns']:.2f}** ({best_micro['trades']} trades, {dc_micro['n_charts']} charts)",
        "",
        "## Top 15 Overall by N/S (trades ≥ 10)",
        "",
        "| Rank | Symbol | Tier | Window | Ladder | Qty | Trades | Net USD | Stress DD | N/S | WR % |",
        "|---:|---|---|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    top = df[df["trades"] >= 10].head(15)
    for rk, (_, r) in enumerate(top.iterrows(), start=1):
        lines.append(
            f"| {rk} | {r['symbol']} | {r['tier']} | {r['window']} | {r['slug']} | {int(r['entry_qty'])} | "
            f"{int(r['trades'])} | ${r['net_usd']:,.0f} | ${r['stress_dd_usd']:,.0f} | **{r['ns']:.2f}** | {r['win_rate']:.1f}% |"
        )
    (OUT / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    body = "\n".join(lines)
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps({"ok": True, "best_mini": best_mini, "best_micro": best_micro}, indent=2, default=str),
        encoding="utf-8",
    )
    return {"df": df, "best_mini": best_mini, "best_micro": best_micro, "dc_mini": dc_mini, "dc_micro": dc_micro, "body": body}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)
    email = (args.email or not args.no_email) and not args.no_email

    run_id = begin_run(
        run_class="backtest",
        variant_slug="daily_p75_range_v2b_sizing_sweep",
        instrument="ES,NQ,YM,MES,MNQ,MYM",
        hub_path=str(OUT),
        engine="Engine+PaperBroker(daily_p75_range_v2b)",
    )
    try:
        res = run()
        bm = res["best_mini"]
        complete_run(
            run_id,
            net_usd=float(bm["net_usd"]),
            meta={"best_mini": bm["strategy_id"], "best_mini_ns": float(bm["ns"]), "best_micro": res["best_micro"]["strategy_id"], "best_micro_ns": float(res["best_micro"]["ns"])},
        )
        if email:
            atts = [p for p in (res["dc_mini"]["first_chart"], res["dc_micro"]["first_chart"]) if p and Path(p).exists()]
            rid = send_email(
                subject="potions: Daily P75 V2B sizing sweep + best mini/micro deep-check",
                body=res["body"],
                to=args.to,
                attachments=atts,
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
        raise


if __name__ == "__main__":
    raise SystemExit(main())
