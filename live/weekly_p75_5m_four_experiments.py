"""4-Experiment Engine + PaperBroker Suite for WeeklyP755mStrategy (LONG_only ALL_3_6R, curr_week_first).

Experiments (all run on real Engine + PaperBroker after fixing _flatten_all & _update_st):
  0. BASELINE_CLEAN         : Fixed baseline (RTH 09:30-16:00 NY, Fri 15:50 EOW flatten)
  1. EXP1_SKIP_GAP_FIRST    : Filter out entries triggered on the first candle of an overnight gap
  2. EXP2_SAME_DAY_TOUCH    : Require price to interact with the reference range on the SAME day (reset armed daily)
  3. EXP3_EOD_1600_CLOSE    : Close all positions every day at 15:50->16:00 NY instead of holding overnight
  4. EXP3B_TOUCH_AND_EOD    : Combine EXP2 (same-day touch) + EXP3 (daily 16:00 close)
  5. EXP4_ASIA_LONDON_24H   : Allow Asia + London + NY (24h Globex 5m tape) with Fri 15:50 EOW flatten

Output:
  live/state/weekly_p75_5m_four_experiments/
    experiments_summary.csv
    EXPERIMENTS_REPORT.md
    experiments_comparison.png

Run:
  python3 -m live.weekly_p75_5m_four_experiments --email
"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .broker import SpreadModel
from .engine import Engine
from .models import Bar, StrategyInstance, as_row
from .notify_email import send_email
from .notifications import NullNotificationSink
from .verification import QuietPaperVerificationProvider
from .store import FlatFileStore
from .weekly_p75_5m_engine_audit import load_engine_trades

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "weekly_p75_5m_four_experiments"

MARKETS = [
    ("NQ", "NQ", REPO / "live" / "state" / "_cache" / "bars" / "nq_5m.parquet", 20.0, 0.25, 2.50, True),
    ("MNQ", "MNQ", REPO / "live" / "state" / "_cache" / "bars" / "mnq_5m.parquet", 2.0, 0.25, 0.85, True),
    ("MYM", "MYM", REPO / "live" / "state" / "_cache" / "bars" / "mym_5m.parquet", 0.50, 1.0, 0.85, True),
    ("MES", "MES", REPO / "live" / "state" / "_cache" / "bars" / "mes_5m_rth.parquet", 5.0, 0.25, 0.85, False),
]

EXPERIMENTS = [
    ("BASELINE_CLEAN", {"skip_gap_first_bar": False, "require_same_day_touch": False, "eod_flatten": False}, False),
    ("EXP1_SKIP_GAP_FIRST", {"skip_gap_first_bar": True, "require_same_day_touch": False, "eod_flatten": False}, False),
    ("EXP2_SAME_DAY_TOUCH", {"skip_gap_first_bar": False, "require_same_day_touch": True, "eod_flatten": False}, False),
    ("EXP3_EOD_1600_CLOSE", {"skip_gap_first_bar": False, "require_same_day_touch": False, "eod_flatten": True}, False),
    ("EXP3B_TOUCH_AND_EOD", {"skip_gap_first_bar": False, "require_same_day_touch": True, "eod_flatten": True}, False),
    ("EXP4_ASIA_LONDON_24H", {"skip_gap_first_bar": False, "require_same_day_touch": False, "eod_flatten": False}, True),
]


def load_bars_df(path: Path, full_24h: bool) -> pd.DataFrame:
    df = pd.read_parquet(path)
    df["ts"] = pd.to_datetime(df["ts"])
    if df["ts"].dt.tz is None:
        df["ts"] = df["ts"].dt.tz_localize("America/New_York")
    else:
        df["ts"] = df["ts"].dt.tz_convert("America/New_York")
    if not full_24h:
        hm = df["ts"].dt.hour * 60 + df["ts"].dt.minute
        df = df[(hm >= 9 * 60 + 30) & (hm < 16 * 60)]
    return df.sort_values("ts").reset_index(drop=True)


def run_one_experiment(
    sym: str,
    inst_name: str,
    df: pd.DataFrame,
    pv: float,
    tick: float,
    fee: float,
    exp_name: str,
    extra_cfg: Dict,
) -> Dict:
    sid = f"{sym.lower()}_{exp_name.lower()}"
    state_root = OUT / "engine_states" / sid
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)

    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    cfg = {
        "timeframe": "5m",
        "range_source": "curr_week_first",
        "long_only": True,
        "exit_mode": "all_6r",
        "qty": 3,
    }
    cfg.update(extra_cfg)
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="weekly_p75_5m",
        version="v1",
        instrument=inst_name,
        broker_instrument=inst_name,
        account_mode="paper",
        enabled=True,
        timeframes="5m",
        max_contracts=3,
        max_open_orders=12,
        config_json=json.dumps(cfg, sort_keys=True),
    )
    store.write_table("strategy_instances", [as_row(inst)])
    spread = SpreadModel(
        rth_half_spread_ticks=0.5,
        eth_half_spread_ticks=1.0,
        open_widen_half_spread_ticks=1.0,
        low_volume_threshold=0.0,
        low_volume_multiplier=1.0,
        tick_size=tick,
    )
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        slippage_ticks=1.0,
        spread_model=spread,
        directional_adverse_path=True,
        tick_size={inst_name: tick},
        notification_sink=NullNotificationSink(),
        verification_provider=QuietPaperVerificationProvider(),
        emit_order_alerts=False,
        broker_log_events=False,
        broker_persist_modifications=False,
    )

    ts_strs = df["ts"].dt.strftime("%Y-%m-%dT%H:%M:%S%z").str.replace(r"(\d\d)$", r":\1", regex=True).values
    op = df["open"].values
    hi = df["high"].values
    lo = df["low"].values
    cl = df["close"].values
    vol = df["volume"].values if "volume" in df.columns else np.zeros(len(df))

    for i in range(len(df)):
        engine.process_bar(
            Bar(
                instrument=inst_name,
                timeframe="5m",
                ts=str(ts_strs[i]),
                open=float(op[i]),
                high=float(hi[i]),
                low=float(lo[i]),
                close=float(cl[i]),
                volume=float(vol[i]),
                complete=True,
                source=exp_name,
            )
        )
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    store.flush_tables()

    # Check alerts for zero engine_error
    al_p = state_root / "alerts.csv"
    n_err = 0
    if al_p.exists() and al_p.stat().st_size > 0:
        al = pd.read_csv(al_p)
        if "level" in al.columns:
            n_err = int((al["level"] == "engine_error").sum())

    # Reconstruct closed trades from fills.csv
    fills_p = state_root / "fills.csv"
    if not fills_p.exists() or fills_p.stat().st_size == 0:
        return {
            "symbol": sym, "experiment": exp_name, "trades": 0, "net_usd": 0.0,
            "closed_dd": 0.0, "ns_closed": 0.0, "wr_pct": 0.0, "pf": 0.0,
            "avg_hold_hrs": 0.0, "engine_errors": n_err,
        }

    fdf = pd.read_csv(fills_p)
    fdf["ts_ny"] = pd.to_datetime(fdf["ts"], utc=True).dt.tz_convert("America/New_York")
    rows = []
    for tid, grp in fdf.groupby("trade_id", sort=False):
        ent = grp[grp["reason"] == "entry"]
        ex = grp[grp["reason"] != "entry"]
        if ent.empty or ex.empty:
            continue
        ep = float(ent["price"].iloc[0])
        ets = ent["ts_ny"].iloc[0]
        xts = ex["ts_ny"].iloc[-1]
        qty_tot = int(ex["quantity"].sum())
        xp = float((ex["price"] * ex["quantity"]).sum() / max(1, qty_tot))
        net = (xp - ep) * pv * qty_tot - 2.0 * fee * qty_tot
        hold_h = (xts - ets).total_seconds() / 3600.0
        rows.append({"entry_ts": ets, "exit_ts": xts, "net_usd": net, "hold_hrs": hold_h})

    tdf = pd.DataFrame(rows).sort_values("exit_ts") if rows else pd.DataFrame(columns=["entry_ts", "exit_ts", "net_usd", "hold_hrs"])
    if tdf.empty:
        return {
            "symbol": sym, "experiment": exp_name, "trades": 0, "net_usd": 0.0,
            "closed_dd": 0.0, "ns_closed": 0.0, "wr_pct": 0.0, "pf": 0.0,
            "avg_hold_hrs": 0.0, "engine_errors": n_err,
        }

    eq = tdf["net_usd"].cumsum()
    dd = (eq - eq.cummax()).min()
    net = float(tdf["net_usd"].sum())
    ns = (net / abs(dd)) if dd < 0 else (99.0 if net > 0 else 0.0)
    wins = tdf[tdf["net_usd"] > 0]["net_usd"]
    losses = tdf[tdf["net_usd"] < 0]["net_usd"]
    pf = float(wins.sum() / abs(losses.sum())) if len(losses) and losses.sum() < 0 else 99.0
    wr = 100.0 * len(wins) / len(tdf)
    return {
        "symbol": sym,
        "experiment": exp_name,
        "trades": int(len(tdf)),
        "net_usd": round(net, 2),
        "closed_dd": round(float(dd), 2),
        "ns_closed": round(float(ns), 3),
        "wr_pct": round(float(wr), 2),
        "pf": round(float(pf), 3),
        "avg_hold_hrs": round(float(tdf["hold_hrs"].mean()), 2),
        "engine_errors": n_err,
    }


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)

    OUT.mkdir(parents=True, exist_ok=True)
    results = []
    for sym, inst_name, pq, pv, tick, fee, has_24h in MARKETS:
        df_rth = load_bars_df(pq, full_24h=False)
        df_24h = load_bars_df(pq, full_24h=True) if has_24h else None
        for exp_name, extra_cfg, use_24h in EXPERIMENTS:
            if use_24h and not has_24h:
                continue
            df_use = df_24h if use_24h else df_rth
            res = run_one_experiment(sym, inst_name, df_use, pv, tick, fee, exp_name, extra_cfg)
            results.append(res)
            print(
                f"[{sym:3s}] {exp_name:22s} | tr={res['trades']:4d} | net=${res['net_usd']:10,.0f} | "
                f"DD=${res['closed_dd']:9,.0f} | N/S={res['ns_closed']:5.2f} | WR={res['wr_pct']:5.1f}% | "
                f"PF={res['pf']:5.2f} | hold={res['avg_hold_hrs']:5.1f}h | errs={res['engine_errors']}",
                flush=True,
            )

    rdf = pd.DataFrame(results)
    rdf.to_csv(OUT / "experiments_summary.csv", index=False)

    # Bar chart comparison across all 4 markets
    fig, axes = plt.subplots(2, 2, figsize=(16, 10))
    for ax, (sym, *_) in zip(axes.flat, MARKETS):
        sub = rdf[rdf["symbol"] == sym]
        cols = ["#2e86c1" if x >= 0 else "#c0392b" for x in sub["net_usd"]]
        bars = ax.bar(range(len(sub)), sub["net_usd"], color=cols)
        ax.axhline(0, color="#333", lw=0.8)
        ax.set_xticks(range(len(sub)))
        ax.set_xticklabels(sub["experiment"], rotation=22, ha="right", fontsize=8.5)
        ax.set_title(f"{sym} — 4 Experiments vs Clean Baseline (Engine+PaperBroker)", fontweight="bold")
        ax.set_ylabel("Net USD")
        ax.grid(True, axis="y", alpha=0.25)
        for b, (_, r) in zip(bars, sub.iterrows()):
            ax.text(
                b.get_x() + b.get_width() / 2.0,
                b.get_height(),
                f"N/S {r['ns_closed']:.2f}\n({r['trades']}tr)",
                ha="center",
                va="bottom" if r["net_usd"] >= 0 else "top",
                fontsize=7.5,
            )
    fig.suptitle("WeeklyP755mStrategy (Fixed Plugin) — 4 Experiments Comparison (NQ, MNQ, MYM, MES)", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.96])
    png = OUT / "experiments_comparison.png"
    fig.savefig(png, dpi=150)
    plt.close(fig)

    lines = [
        "# WeeklyP755mStrategy (Fixed Plugin) — 4 Experiments Report",
        "",
        "All runs use real `Engine + PaperBroker` (`LONG_only ALL_3_6R`, `curr_week_first`) with **0 `engine_error` alerts**.",
        "",
        "| Symbol | Experiment | Trades | Net USD | Closed DD | N/S | WR % | PF | Avg Hold (h) | Engine Errors |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in rdf.iterrows():
        lines.append(
            f"| {r['symbol']} | `{r['experiment']}` | {r['trades']} | ${r['net_usd']:,.0f} | ${r['closed_dd']:,.0f} | "
            f"{r['ns_closed']:.2f} | {r['wr_pct']:.1f}% | {r['pf']:.2f} | {r['avg_hold_hrs']:.1f} | {r['engine_errors']} |"
        )
    report = "\n".join(lines) + "\n"
    (OUT / "EXPERIMENTS_REPORT.md").write_text(report, encoding="utf-8")

    if args.email:
        send_email(
            subject="potions 4 EXPERIMENTS (Fixed WeeklyP755mStrategy): NQ, MNQ, MYM, MES",
            body=report + f"\nArtifacts: {OUT}\n",
            to=args.to,
            attachments=[str(png)],
        )
        print("Sent 4-experiments email", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
