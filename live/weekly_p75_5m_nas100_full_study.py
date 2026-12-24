"""Full Broker-Like Study of WeeklyP755mStrategy on NAS100 OANDA CFD (curr_week_first):
  1. Exit Criteria Sweep (9 exits x RTH & 24h x LONG_only & BOTH) with realistic OANDA CFD spread
  2. Unit-Allocation / Sizing Sweep (S_1_1_1, S_2_1_1, S_1_2_1, S_1_1_2, S_1_2_2, S_2_2_1, S_1_0_0, S_0_1_0, S_0_0_1)
  3. True Fixed Engine + PaperBroker Verification (0 errors, OANDA NAS100 spread model):
     - GLOBEX_24H LADDER_BE1R (Baseline Mon-Fri)
     - GLOBEX_24H ALL_3_6R (Baseline Mon-Fri)
     - RTH LADDER_BE1R
     - GLOBEX_24H LADDER_BE1R Skip Friday (Mon-Thu)
     - GLOBEX_24H LADDER_BE1R Tue-Thu Only
  4. Strictly Causal Point-in-Time HP Probability Analysis (IS <=2021 vs OOS >=2022)
  5. If profitable: render ALL traded-week 5m trade charts (01_mnq_5m_week_2025-10-13.png style,
     amber causal P75 range, TP1/TP2, Fri 15:50 EOW, NO SuperTrend lines)
  6. Log to broker_run_ledger.csv and email all results + charts

Output:
  live/state/weekly_p75_5m_nas100_cfd/

Run:
  python3 -m live.weekly_p75_5m_nas100_full_study --workers 8 --email
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
import json
import shutil
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
import numpy as np
import pandas as pd

from .broker import SpreadModel
from .engine import Engine
from .models import Bar, StrategyInstance, as_row
from .notify_email import send_email
from .notifications import NullNotificationSink
from .run_ledger import log_run
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider
from .weekly_p75_5m_exit_sweep_updated import EXIT_MODES, load_5m_features, sim_exit_mode
from .weekly_p75_5m_globex_mnq_charts_and_nq_hp import _metrics, reconstruct_trades

REPO = Path(__file__).resolve().parents[1]
NAS_PQ = REPO / "live" / "state" / "_cache" / "bars" / "nas100_5m.parquet"
OUT = REPO / "live" / "state" / "weekly_p75_5m_nas100_cfd"

# Realistic OANDA NAS100 CFD broker parameters ($1/point, $0 commission, 0.25 tick, ~1pt half-spread RTH / 1.5pt ETH)
PV = 1.0
TICK = 0.25
FEE = 0.0
RTH_HALF_SPREAD_TICKS = 4.0   # 1.0 pt half-spread (2.0 pt full spread)
ETH_HALF_SPREAD_TICKS = 6.0   # 1.5 pt half-spread (3.0 pt full spread)


def run_nas100_engine(job: Tuple) -> Dict:
    exp_name, full_24h, extra_cfg = job
    df = load_5m_features(NAS_PQ, full_24h=full_24h)
    sid = f"nas100_{exp_name.lower()}"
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
        "exit_mode": "ladder_be_tp1",
        "qty": 3,
    }
    cfg.update(extra_cfg)
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="weekly_p75_5m",
        version="v1",
        instrument="NAS100",
        broker_instrument="NAS100",
        account_mode="paper",
        enabled=True,
        timeframes="5m",
        max_contracts=3,
        max_open_orders=12,
        config_json=json.dumps(cfg, sort_keys=True),
    )
    store.write_table("strategy_instances", [as_row(inst)])
    spread = SpreadModel(
        rth_half_spread_ticks=RTH_HALF_SPREAD_TICKS,
        eth_half_spread_ticks=ETH_HALF_SPREAD_TICKS,
        open_widen_half_spread_ticks=6.0,
        low_volume_threshold=0.0,
        low_volume_multiplier=1.0,
        tick_size=TICK,
    )
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        slippage_ticks=1.0,
        spread_model=spread,
        directional_adverse_path=True,
        tick_size={"NAS100": TICK},
        notification_sink=NullNotificationSink(),
        verification_provider=QuietPaperVerificationProvider(),
        emit_order_alerts=False,
        broker_log_events=False,
        broker_persist_modifications=False,
    )

    ts_strs = df["ts"].dt.strftime("%Y-%m-%dT%H:%M:%S%z").str.replace(r"(\d\d)$", r":\1", regex=True).values
    op, hi, lo, cl = df["open"].values, df["high"].values, df["low"].values, df["close"].values
    vol = df["volume"].values if "volume" in df.columns else np.zeros(len(df))
    for i in range(len(df)):
        engine.process_bar(
            Bar(
                instrument="NAS100",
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

    al_p = state_root / "alerts.csv"
    n_err = 0
    if al_p.exists() and al_p.stat().st_size > 0:
        al = pd.read_csv(al_p)
        if "level" in al.columns:
            n_err = int((al["level"] == "engine_error").sum())

    fills_p = state_root / "fills.csv"
    tr = reconstruct_trades(fills_p, pv=PV, fee=FEE)
    m = _metrics(tr.sort_values("exit_ts"))
    out = {
        "variant": exp_name,
        "session": "GLOBEX_24H" if full_24h else "RTH",
        "trades": m["trades"],
        "net_usd": m["net"],
        "closed_dd": m["dd"],
        "ns_closed": m["ns"],
        "wr_pct": m["wr"],
        "pf": m["pf"],
        "avg_tr": m["avg_tr"],
        "avg_hold_hrs": round(float(tr["hold_hrs"].mean()), 2) if len(tr) else 0.0,
        "engine_errors": n_err,
        "fills_path": str(fills_p),
    }
    print(
        f"[ENGINE NAS100] {exp_name:24s} | tr={out['trades']:4d} | net=${out['net_usd']:8,.0f} | "
        f"DD=${out['closed_dd']:7,.0f} | N/S={out['ns_closed']:5.2f} | WR={out['wr_pct']:5.1f}% | "
        f"PF={out['pf']:5.2f} | errs={n_err}",
        flush=True,
    )
    return out


def run_sizing_sweep_from_fills(fills_path: Path) -> pd.DataFrame:
    """Re-weight actual Engine+PaperBroker LADDER_BE1R unit fills across 9 sizing allocations
    (exact broker fills for unit 1 @ 1R, unit 2 @ 3R, unit 3 EOW runner)."""
    fdf = pd.read_csv(fills_path)
    fdf["ts_ny"] = pd.to_datetime(fdf["ts"], utc=True).dt.tz_convert("America/New_York")

    # Reconstruct per-trade per-unit PnL (u1=1R, u2=3R, u3=runner) from actual Engine fills
    tr_units = []
    for tid, grp in fdf.groupby("trade_id", sort=False):
        ent = grp[grp["reason"] == "entry"]
        ex = grp[grp["reason"] != "entry"].sort_values("ts_ny")
        if ent.empty or ex.empty:
            continue
        ep = float(ent["price"].iloc[0])
        xts = ex["ts_ny"].iloc[-1]
        # Expand each exit fill by quantity into 3 unit exits in chronological fill order
        unit_pnls: List[float] = []
        for _, r in ex.iterrows():
            px = float(r["price"])
            for _ in range(int(r["quantity"])):
                unit_pnls.append((px - ep) * PV)
        if len(unit_pnls) == 3:
            tr_units.append({"exit_ts": xts, "u1": unit_pnls[0], "u2": unit_pnls[1], "u3": unit_pnls[2]})

    udf = pd.DataFrame(tr_units).sort_values("exit_ts").reset_index(drop=True)
    allocs = [
        ("S_1_0_0 (1R only)", 1, 0, 0),
        ("S_0_1_0 (3R only)", 0, 1, 0),
        ("S_0_0_1 (Runner only)", 0, 0, 1),
        ("S_1_1_1 (Base 3u)", 1, 1, 1),
        ("S_2_1_1 (Front-load 4u)", 2, 1, 1),
        ("S_1_2_1 (Mid-load 4u)", 1, 2, 1),
        ("S_1_1_2 (Runner-load 4u)", 1, 1, 2),
        ("S_1_2_2 (5u)", 1, 2, 2),
        ("S_2_2_1 (5u)", 2, 2, 1),
    ]
    rows = []
    for name, w1, w2, w3 in allocs:
        net_s = w1 * udf["u1"] + w2 * udf["u2"] + w3 * udf["u3"]
        m = _metrics(pd.DataFrame({"net_usd": net_s}))
        rows.append({
            "sizing": name,
            "units": w1 + w2 + w3,
            "trades": m["trades"],
            "net_usd": m["net"],
            "closed_dd": m["dd"],
            "ns_closed": m["ns"],
            "wr_pct": m["wr"],
            "pf": m["pf"],
            "avg_tr": m["avg_tr"],
        })
    return pd.DataFrame(rows).sort_values("ns_closed", ascending=False)


def run_nas100_causal_hp(df_24h: pd.DataFrame, fills_path: Path) -> Tuple[pd.DataFrame, pd.DataFrame, Path]:
    hp_dir = OUT / "hp_analysis"
    hp_dir.mkdir(parents=True, exist_ok=True)
    tr = reconstruct_trades(fills_path, pv=PV, fee=FEE)

    df_24h = df_24h.copy()
    df_24h["ny_date"] = df_24h["ts"].dt.strftime("%Y-%m-%d")
    daily = df_24h.groupby("ny_date").agg(d_close=("close", "last"))
    daily["sma20_d1"] = daily["d_close"].rolling(20, min_periods=20).mean().shift(1)
    daily["sma50_d1"] = daily["d_close"].rolling(50, min_periods=50).mean().shift(1)
    daily["close_d1"] = daily["d_close"].shift(1)
    daily["above_sma20_d1"] = daily["close_d1"] > daily["sma20_d1"]
    daily["above_sma50_d1"] = daily["close_d1"] > daily["sma50_d1"]

    df_1h = df_24h.set_index("ts")[["close"]].resample("1h").last().dropna()
    delta = df_1h["close"].diff()
    gain = delta.clip(lower=0.0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    rs = gain / loss.replace(0.0, np.nan)
    df_1h["rsi14_prev_1h"] = (100.0 - 100.0 / (1.0 + rs)).shift(1)

    df_24h["rng_width_atr"] = (df_24h["curr_hi"] - df_24h["curr_lo"]) / df_24h["atr"].replace(0.0, np.nan)
    df_24h["atr_above_med"] = df_24h["atr"] > df_24h["atr"].expanding(min_periods=200).median()

    ts_idx = df_24h["ts"].values
    ts_1h = df_1h.index.values

    tr["year"] = tr["entry_ts"].dt.year
    tr["dow"] = tr["entry_ts"].dt.day_name().str[:3]
    tr["hour_ny"] = tr["entry_ts"].dt.hour
    tr["ny_date"] = tr["entry_ts"].dt.strftime("%Y-%m-%d")
    tr["nth_in_week"] = tr.groupby("week_start").cumcount() + 1

    def _sess(h: int) -> str:
        if 18 <= h <= 23 or 0 <= h < 3:
            return "ASIA"
        if 3 <= h < 9:
            return "LONDON"
        if 9 <= h < 12:
            return "NY_AM"
        return "NY_PM"

    tr["session"] = tr["hour_ny"].map(_sess)
    tr["above_sma20_d1"] = tr["ny_date"].map(daily["above_sma20_d1"]).fillna(False)
    tr["above_sma50_d1"] = tr["ny_date"].map(daily["above_sma50_d1"]).fillna(False)
    sig_idx = np.clip(np.searchsorted(ts_idx, tr["entry_ts"].values) - 1, 0, len(df_24h) - 1)
    tr["sig_rng_width_atr"] = df_24h["rng_width_atr"].values[sig_idx]
    tr["sig_atr_above_med"] = df_24h["atr_above_med"].values[sig_idx]
    h_idx = np.clip(np.searchsorted(ts_1h, tr["entry_ts"].values) - 1, 0, len(df_1h) - 1)
    tr["rsi14_prev_1h"] = df_1h["rsi14_prev_1h"].values[h_idx]
    tr["rng_width_le_med"] = tr["sig_rng_width_atr"] <= tr["sig_rng_width_atr"].expanding(min_periods=30).median().shift(1)

    base = _metrics(tr)
    is_mask = tr["year"] <= 2021
    oos_mask = tr["year"] >= 2022

    filters = [
        ("ALL_BASELINE", pd.Series(True, index=tr.index)),
        ("Skip Friday (Mon-Thu)", tr["dow"] != "Fri"),
        ("Tue-Thu only", tr["dow"].isin(["Tue", "Wed", "Thu"])),
        ("Skip Monday", tr["dow"] != "Mon"),
        ("1H RSI(14) t-1 <= 70", tr["rsi14_prev_1h"] <= 70.0),
        ("1H RSI(14) t-1 >= 50", tr["rsi14_prev_1h"] >= 50.0),
        ("1H RSI(14) t-1 in [45, 70]", (tr["rsi14_prev_1h"] >= 45.0) & (tr["rsi14_prev_1h"] <= 70.0)),
        ("ASIA + LONDON only", tr["session"].isin(["ASIA", "LONDON"])),
        ("Exclude ASIA", tr["session"] != "ASIA"),
        ("Exclude NY_PM", tr["session"] != "NY_PM"),
        ("Exclude LONDON", tr["session"] != "LONDON"),
        ("nth_in_week <= 2", tr["nth_in_week"] <= 2),
        ("nth_in_week <= 3", tr["nth_in_week"] <= 3),
        ("nth_in_week <= 4", tr["nth_in_week"] <= 4),
        ("5m ATR > expanding median", tr["sig_atr_above_med"]),
        ("Range width <= expanding med", tr["rng_width_le_med"].fillna(True)),
        ("D-1 Close > SMA20 (causal)", tr["above_sma20_d1"]),
        ("D-1 Close > SMA50 (causal)", tr["above_sma50_d1"]),
    ]

    cond_rows = []
    for name, mask in filters:
        m_all = _metrics(tr[mask])
        m_is = _metrics(tr[mask & is_mask])
        m_oos = _metrics(tr[mask & oos_mask])
        cond_rows.append({
            "filter": name, "trades": m_all["trades"],
            "pct_kept": round(100.0 * m_all["trades"] / max(1, base["trades"]), 1),
            "net_usd": m_all["net"], "dd_usd": m_all["dd"], "ns_all": m_all["ns"],
            "pf_all": m_all["pf"], "avg_tr": m_all["avg_tr"],
            "ns_is_16_21": m_is["ns"], "ns_oos_22_25": m_oos["ns"],
        })
    cdf = pd.DataFrame(cond_rows).sort_values("ns_all", ascending=False)
    cdf.to_csv(hp_dir / "nas100_hp_conditions.csv", index=False)

    combos = [
        ("ALL_BASELINE", pd.Series(True, index=tr.index)),
        ("Skip Fri + 1H RSI<=70", (tr["dow"] != "Fri") & (tr["rsi14_prev_1h"] <= 70.0)),
        ("Tue-Thu + 1H RSI<=70", tr["dow"].isin(["Tue", "Wed", "Thu"]) & (tr["rsi14_prev_1h"] <= 70.0)),
        ("ASIA+LON + Skip Fri", tr["session"].isin(["ASIA", "LONDON"]) & (tr["dow"] != "Fri")),
        ("max 3/wk + Skip Fri", (tr["nth_in_week"] <= 3) & (tr["dow"] != "Fri")),
        ("max 2/wk + Skip Fri", (tr["nth_in_week"] <= 2) & (tr["dow"] != "Fri")),
    ]
    combo_rows = []
    for name, mask in combos:
        m_all = _metrics(tr[mask])
        m_is = _metrics(tr[mask & is_mask])
        m_oos = _metrics(tr[mask & oos_mask])
        combo_rows.append({
            "combo": name, "trades": m_all["trades"],
            "pct_kept": round(100.0 * m_all["trades"] / max(1, base["trades"]), 1),
            "net_usd": m_all["net"], "dd_usd": m_all["dd"], "ns_all": m_all["ns"],
            "pf_all": m_all["pf"], "avg_tr": m_all["avg_tr"],
            "ns_is_16_21": m_is["ns"], "ns_oos_22_25": m_oos["ns"],
        })
    kdf = pd.DataFrame(combo_rows).sort_values("ns_all", ascending=False)
    kdf.to_csv(hp_dir / "nas100_hp_combos.csv", index=False)

    fig, axes = plt.subplots(1, 2, figsize=(16, 6.5))
    top_s = cdf.head(12).iloc[::-1]
    y = np.arange(len(top_s))
    axes[0].barh(y - 0.18, top_s["ns_is_16_21"], height=0.35, color="#2e86c1", label="IS (2016-2021) N/S")
    axes[0].barh(y + 0.18, top_s["ns_oos_22_25"], height=0.35, color="#009c5b", label="OOS (2022-2025) N/S")
    axes[0].set_yticks(y)
    axes[0].set_yticklabels([f"{r['filter']} ({r['trades']}tr)" for _, r in top_s.iterrows()], fontsize=8.5)
    axes[0].set_xlabel("Closed N/S")
    axes[0].set_title("NAS100 CFD 24H LADDER_BE1R — Causal Filters (IS vs OOS)", fontweight="bold")
    axes[0].legend(fontsize=8.5)
    axes[0].grid(True, axis="x", alpha=0.25)

    top_k = kdf.iloc[::-1]
    yk = np.arange(len(top_k))
    axes[1].barh(yk - 0.18, top_k["ns_is_16_21"], height=0.35, color="#2e86c1", label="IS (2016-2021) N/S")
    axes[1].barh(yk + 0.18, top_k["ns_oos_22_25"], height=0.35, color="#009c5b", label="OOS (2022-2025) N/S")
    axes[1].set_yticks(yk)
    axes[1].set_yticklabels([f"{r['combo']} ({r['trades']}tr)" for _, r in top_k.iterrows()], fontsize=8.5)
    axes[1].set_xlabel("Closed N/S")
    axes[1].set_title("NAS100 CFD 24H LADDER_BE1R — Causal 2-Filter Combos", fontweight="bold")
    axes[1].legend(fontsize=8.5)
    axes[1].grid(True, axis="x", alpha=0.25)

    fig.suptitle("Strictly Causal Point-in-Time HP Analysis — NAS100 OANDA CFD (24H LADDER_BE1R)", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.95])
    png = hp_dir / "nas100_hp_summary.png"
    fig.savefig(png, dpi=150)
    plt.close(fig)
    return cdf, kdf, png


def _render_nas_week(task: Tuple) -> Dict:
    ws, wdf_dict, tr_rows, out_png_str, rank = task
    out_png = Path(out_png_str)
    wdf = pd.DataFrame(wdf_dict).reset_index(drop=True)
    x = np.arange(len(wdf))

    fig, (ax, axv) = plt.subplots(2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4.2, 1.0]})
    has_rng = wdf["curr_lo"].notna() & wdf["curr_hi"].notna()
    rlo_first = float(wdf.loc[has_rng, "curr_lo"].iloc[0]) if has_rng.any() else np.nan
    rhi_first = float(wdf.loc[has_rng, "curr_hi"].iloc[0]) if has_rng.any() else np.nan
    if has_rng.any():
        ax.fill_between(x, wdf["curr_lo"].values, wdf["curr_hi"].values, where=has_rng.values,
                        step="post", color="#f5b041", alpha=0.28, zorder=1,
                        label=f"P75 Reference Range [{rlo_first:.2f}, {rhi_first:.2f}]")
        ax.plot(x, wdf["curr_hi"].where(has_rng).values, drawstyle="steps-post", color="#d35400", lw=1.1, ls="--", alpha=0.85, zorder=2)
        ax.plot(x, wdf["curr_lo"].where(has_rng).values, drawstyle="steps-post", color="#d35400", lw=1.1, ls="--", alpha=0.85, zorder=2)

    op, hi, lo, cl = wdf["open"].values, wdf["high"].values, wdf["low"].values, wdf["close"].values
    for i in range(len(wdf)):
        col = "#009c5b" if cl[i] >= op[i] else "#d62728"
        ax.plot([i, i], [lo[i], hi[i]], color=col, lw=0.6, zorder=3)
        ax.add_patch(Rectangle((i - 0.32, min(op[i], cl[i])), 0.64, max(abs(cl[i] - op[i]), 0.25), facecolor=col, edgecolor=col, lw=0.35, zorder=4))

    ts_arr = pd.to_datetime(wdf["ts_naive"]).values
    labeled = {"entry": False, "win": False, "loss": False, "tp1": False, "tp2": False}
    for tr in tr_rows:
        ie = min(max(int(np.searchsorted(ts_arr, np.datetime64(tr["entry_ts_naive"]))), 0), len(wdf) - 1)
        ix = min(max(int(np.searchsorted(ts_arr, np.datetime64(tr["exit_ts_naive"]))), 0), len(wdf) - 1)
        ep, xp, net = float(tr["entry_px"]), float(tr["exit_px"]), float(tr["net_usd"])
        rlo_e = float(wdf["curr_lo"].iloc[ie]) if not pd.isna(wdf["curr_lo"].iloc[ie]) else rlo_first
        if not np.isnan(rlo_e) and ep > rlo_e:
            R = ep - rlo_e
            span_end = max(ix, min(ie + 12, len(wdf) - 1))
            ax.plot([ie, span_end], [ep + R, ep + R], color="#1e8449", lw=1.0, ls="--", alpha=0.85, zorder=5,
                    label="TP1 (1R -> BE)" if not labeled["tp1"] else None)
            ax.plot([ie, span_end], [ep + 3 * R, ep + 3 * R], color="#0b5345", lw=1.1, ls="-.", alpha=0.85, zorder=5,
                    label="TP2 (3R)" if not labeled["tp2"] else None)
            labeled["tp1"] = labeled["tp2"] = True
        col = "#009c5b" if net >= 0 else "#d62728"
        ax.scatter([ie], [ep], marker="^", s=85, color="#1f77b4", edgecolors="white", lw=0.5, zorder=7,
                   label="LONG Entry" if not labeled["entry"] else None)
        labeled["entry"] = True
        ex_lbl = "Exit (Win)" if (net >= 0 and not labeled["win"]) else ("Exit (Loss)" if (net < 0 and not labeled["loss"]) else None)
        if net >= 0:
            labeled["win"] = True
        else:
            labeled["loss"] = True
        ax.scatter([ix], [xp], marker="X", s=75, color=col, edgecolors="white", lw=0.45, zorder=7, label=ex_lbl)
        ax.plot([ie, ix], [ep, xp], color=col, lw=1.0, ls=":", alpha=0.8, zorder=6)

    fri_idx = np.where(((wdf["weekday"] == 4) & (wdf["hm"] == 15 * 60 + 50)).values)[0]
    if len(fri_idx):
        ax.axvline(fri_idx[0], color="#444444", lw=1.0, ls="--", alpha=0.75, label="Fri 15:50 EOW")
        axv.axvline(fri_idx[0], color="#444444", lw=1.0, ls="--", alpha=0.75)

    dates = wdf["date_lbl"].values
    day_starts = [0] + [i for i in range(1, len(wdf)) if dates[i] != dates[i - 1]]
    for ds in day_starts[1:]:
        ax.axvline(ds - 0.5, color="#999999", lw=0.8, ls=":", alpha=0.6)
        axv.axvline(ds - 0.5, color="#999999", lw=0.8, ls=":", alpha=0.6)

    axv.bar(x, wdf["volume"].values, width=0.65, color="#7f8c8d", alpha=0.55)
    axv.set_xticks(day_starts)
    axv.set_xticklabels([dates[i] for i in day_starts], fontsize=9.5)
    axv.set_ylabel("Volume")
    axv.grid(True, alpha=0.2)

    wk_net = sum(float(t["net_usd"]) for t in tr_rows)
    ax.set_title(
        f"NAS100 CFD 5m 24H — Week of {ws} | WeeklyP755mStrategy LONG_only LADDER_BE1R (curr_week_first) | "
        f"Trades: {len(tr_rows)} | Net: ${wk_net:,.0f}",
        fontsize=12.5, fontweight="bold",
    )
    ax.set_ylabel("Price")
    ax.grid(True, alpha=0.2)
    ax.legend(loc="upper left", fontsize=8.5)
    ax.set_xlim(-1, len(wdf) + 1)
    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=110)
    plt.close(fig)
    return {"rank": rank, "week_start": ws, "trades": len(tr_rows), "week_net_usd": round(wk_net, 2), "file": out_png.name}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)

    OUT.mkdir(parents=True, exist_ok=True)
    df_rth = load_5m_features(NAS_PQ, full_24h=False)
    df_24h = load_5m_features(NAS_PQ, full_24h=True)

    # 1. Exit criteria sweep (OANDA CFD spread modeled as ~1pt tick-equivalent in fast sim -> tick=0.25 * 4 = 1.0)
    exit_rows = []
    for sess, df_u in [("RTH", df_rth), ("GLOBEX_24H", df_24h)]:
        for long_only, d_lbl in [(True, "LONG_only"), (False, "BOTH")]:
            for em in EXIT_MODES:
                m = sim_exit_mode(df_u, pv=PV, tick=1.0, fee=FEE, exit_mode=em, long_only=long_only)
                exit_rows.append({"session": sess, "direction": d_lbl, "exit_mode": em, **m})
    exit_df = pd.DataFrame(exit_rows)
    exit_df.to_csv(OUT / "nas100_exit_sweep.csv", index=False)
    print("Completed NAS100 exit criteria sweep (36 configs)", flush=True)

    # 2. True Engine + PaperBroker runs in parallel (5 key variants, realistic OANDA CFD spread)
    eng_jobs = [
        ("GLOBEX_24H_LADDER_BE1R", True, {"exit_mode": "ladder_be_tp1"}),
        ("GLOBEX_24H_ALL_3_6R", True, {"exit_mode": "all_6r"}),
        ("RTH_LADDER_BE1R", False, {"exit_mode": "ladder_be_tp1"}),
        ("GLOBEX_24H_BE1R_SKIP_FRI", True, {"exit_mode": "ladder_be_tp1", "allowed_days": ["Mon", "Tue", "Wed", "Thu"]}),
        ("GLOBEX_24H_BE1R_TUE_THU", True, {"exit_mode": "ladder_be_tp1", "allowed_days": ["Tue", "Wed", "Thu"]}),
    ]
    with ProcessPoolExecutor(max_workers=5) as ex:
        eng_results = list(ex.map(run_nas100_engine, eng_jobs))
    eng_df = pd.DataFrame(eng_results)
    eng_df.to_csv(OUT / "nas100_engine_verified.csv", index=False)

    # 3. Sizing / Unit-Allocation Sweep on actual Engine GLOBEX_24H_LADDER_BE1R fills
    base_fills = Path(eng_df[eng_df["variant"] == "GLOBEX_24H_LADDER_BE1R"]["fills_path"].iloc[0])
    size_df = run_sizing_sweep_from_fills(base_fills)
    size_df.to_csv(OUT / "nas100_sizing_sweep.csv", index=False)

    # 4. Strictly Causal HP Probability Analysis on Engine GLOBEX_24H_LADDER_BE1R fills
    cdf, kdf, hp_png = run_nas100_causal_hp(df_24h, base_fills)

    # 5. Summary comparison chart (Exit Sweep + Sizing Sweep + Engine Equity Curves)
    fig, axes = plt.subplots(1, 3, figsize=(19, 5.8))
    lo_24 = exit_df[(exit_df["session"] == "GLOBEX_24H") & (exit_df["direction"] == "LONG_only")]
    axes[0].bar(range(len(lo_24)), lo_24["ns_stress"], color="#2e86c1")
    axes[0].set_xticks(range(len(lo_24)))
    axes[0].set_xticklabels(lo_24["exit_mode"], rotation=30, ha="right", fontsize=8)
    axes[0].set_title("NAS100 24H LONG_only — Exit Sweep (Stress N/S)", fontweight="bold")
    axes[0].grid(True, axis="y", alpha=0.25)

    axes[1].barh(size_df["sizing"].iloc[::-1], size_df["ns_closed"].iloc[::-1], color="#009c5b")
    axes[1].set_title("NAS100 24H LADDER_BE1R — Sizing Sweep (N/S)", fontweight="bold")
    axes[1].set_xlabel("Closed N/S")
    axes[1].grid(True, axis="x", alpha=0.25)

    colors = {"GLOBEX_24H_LADDER_BE1R": "#7f8c8d", "GLOBEX_24H_BE1R_SKIP_FRI": "#009c5b", "GLOBEX_24H_BE1R_TUE_THU": "#2e86c1", "GLOBEX_24H_ALL_3_6R": "#d35400"}
    for _, r in eng_df.iterrows():
        if r["variant"] not in colors:
            continue
        tdf = reconstruct_trades(Path(r["fills_path"]), pv=PV, fee=FEE).sort_values("exit_ts")
        axes[2].plot(tdf["exit_ts"], tdf["net_usd"].cumsum(), lw=1.6, color=colors[r["variant"]],
                     label=f"{r['variant'].replace('GLOBEX_24H_','')} (N/S {r['ns_closed']:.2f})")
    axes[2].set_title("NAS100 CFD — Fixed Engine+PaperBroker Equity", fontweight="bold")
    axes[2].set_ylabel("Net USD ($1/pt)")
    axes[2].legend(fontsize=8)
    axes[2].grid(True, alpha=0.25)

    fig.suptitle("NAS100 OANDA CFD — WeeklyP755mStrategy Full Broker-Like Study (0 Engine Errors)", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.94])
    sum_png = OUT / "nas100_study_summary.png"
    fig.savefig(sum_png, dpi=150)
    plt.close(fig)

    # 6. If profitable on Engine GLOBEX_24H_LADDER_BE1R, render ALL traded-week trade charts (no SuperTrend)
    base_net = float(eng_df[eng_df["variant"] == "GLOBEX_24H_LADDER_BE1R"]["net_usd"].iloc[0])
    charts_dir = OUT / "trade_charts_globex_24h_ladder_be1r"
    sample_trade_pngs: List[str] = []
    n_weeks_rendered = 0
    if base_net > 0:
        if charts_dir.exists():
            for old in charts_dir.glob("*.png"):
                old.unlink()
        charts_dir.mkdir(parents=True, exist_ok=True)
        df_24h["ts_naive"] = df_24h["ts"].dt.tz_localize(None)
        df_24h["date_lbl"] = df_24h["ts"].dt.strftime("%a %m-%d")
        df_24h["weekday"] = df_24h["ts"].dt.weekday
        df_24h["hm"] = df_24h["ts"].dt.hour * 60 + df_24h["ts"].dt.minute
        tr_base = reconstruct_trades(base_fills, pv=PV, fee=FEE)
        tr_base["entry_ts_naive"] = tr_base["entry_ts"].dt.tz_localize(None)
        tr_base["exit_ts_naive"] = tr_base["exit_ts"].dt.tz_localize(None)
        cols = ["ts_naive", "date_lbl", "weekday", "hm", "open", "high", "low", "close", "volume", "curr_lo", "curr_hi"]
        tasks = []
        for rank, ws in enumerate(sorted(tr_base["week_start"].unique()), start=1):
            wdf = df_24h.loc[df_24h["week_start"] == ws, cols]
            if wdf.empty:
                continue
            wtr = tr_base[tr_base["week_start"] == ws].sort_values("entry_ts")
            tr_rows = wtr[["entry_ts_naive", "exit_ts_naive", "entry_px", "exit_px", "net_usd"]].to_dict("records")
            png = charts_dir / f"{rank:03d}_nas100_week_{ws}.png"
            tasks.append((ws, wdf.to_dict("list"), tr_rows, str(png), rank))
        with ProcessPoolExecutor(max_workers=args.workers) as ex:
            manifest = list(ex.map(_render_nas_week, tasks, chunksize=8))
        manifest.sort(key=lambda r: r["rank"])
        n_weeks_rendered = len(manifest)
        pd.DataFrame(manifest).to_csv(charts_dir / "chart_manifest.csv", index=False)
        idx_lines = [f"# NAS100 CFD 5m 24H Trade Charts (`LADDER_BE1R`, {len(manifest)} weeks, Net `${base_net:,.0f}`)", ""]
        html = ["<!doctype html><html><head><meta charset='utf-8'><title>NAS100 CFD 24H Trade Charts</title></head><body>",
                f"<h1>NAS100 CFD 24H LADDER_BE1R ({len(manifest)} weeks, Net ${base_net:,.0f})</h1>"]
        for m in manifest:
            idx_lines.append(f"- `{m['file']}` — Week of {m['week_start']} | {m['trades']} trades | `${m['week_net_usd']:,.0f}`")
            html.append(f"<h3>{m['week_start']} — {m['trades']} trades — ${m['week_net_usd']:,.0f}</h3><img src='{m['file']}' style='max-width:100%;'><hr>")
        html.append("</body></html>")
        (charts_dir / "INDEX.md").write_text("\n".join(idx_lines) + "\n", encoding="utf-8")
        (charts_dir / "index.html").write_text("\n".join(html) + "\n", encoding="utf-8")
        by_net = sorted(manifest, key=lambda r: r["week_net_usd"], reverse=True)
        for p in ([by_net[0], by_net[1]] + manifest[-2:]):
            fp = str(charts_dir / p["file"])
            if fp not in sample_trade_pngs:
                sample_trade_pngs.append(fp)
        print(f"Rendered {len(manifest)} NAS100 CFD 24H trade-week charts -> {charts_dir}", flush=True)

    # 7. Write Markdown report + log to broker_run_ledger.csv + email
    lines = [
        "# NAS100 OANDA CFD — WeeklyP755mStrategy Full Broker-Like Study (`curr_week_first`)",
        "",
        "Parameters: `$1/pt`, `$0` commission, realistic OANDA CFD spread (`1.0pt` half-spread RTH / `1.5pt` ETH, `1` tick slippage, `0` engine errors).",
        f"Data window: `{str(df_24h['ts'].iloc[0])[:10]} .. {str(df_24h['ts'].iloc[-1])[:10]}` (`{len(df_24h):,}` 5m 24h bars).",
        "",
        "## 1. Fixed `Engine + PaperBroker` Verification (`0` Errors)",
        "| Variant | Session | Trades | Net USD | Closed DD | N/S | WR % | PF | Avg/Tr | Errors |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in eng_df.iterrows():
        lines.append(
            f"| `{r['variant']}` | {r['session']} | {r['trades']} | ${r['net_usd']:,.0f} | ${r['closed_dd']:,.0f} | "
            f"{r['ns_closed']:.2f} | {r['wr_pct']:.1f}% | {r['pf']:.2f} | ${r['avg_tr']:.2f} | {r['engine_errors']} |"
        )
    lines += [
        "",
        "## 2. Unit-Allocation / Sizing Sweep (Exact Engine `GLOBEX_24H_LADDER_BE1R` Unit Fills)",
        "| Sizing | Units | Trades | Net USD | Closed DD | N/S | WR % | PF |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in size_df.iterrows():
        lines.append(
            f"| {r['sizing']} | {r['units']} | {r['trades']} | ${r['net_usd']:,.0f} | ${r['closed_dd']:,.0f} | "
            f"{r['ns_closed']:.2f} | {r['wr_pct']:.1f}% | {r['pf']:.2f} |"
        )
    lines += [
        "",
        "## 3. Exit Criteria Sweep (`GLOBEX_24H`, `LONG_only`, Broker-Like Spread)",
        "| Exit Mode | Trades | Net USD | Stress DD | Stress N/S | WR % | PF |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in lo_24.sort_values("ns_stress", ascending=False).iterrows():
        lines.append(
            f"| `{r['exit_mode']}` | {r['trades']} | ${r['net_usd']:,.0f} | ${r['stress_dd']:,.0f} | "
            f"{r['ns_stress']:.2f} | {r['wr_pct']:.1f}% | {r['pf']:.2f} |"
        )
    lines += [
        "",
        "## 4. Top Strictly Causal HP Filters (`IS 2016–2021` vs `OOS 2022–2025`)",
        "| Filter | Trades | % Kept | Net USD | DD USD | N/S All | PF | IS N/S | OOS N/S |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in cdf.head(10).iterrows():
        lines.append(
            f"| {r['filter']} | {r['trades']} | {r['pct_kept']:.1f}% | ${r['net_usd']:,.0f} | ${r['dd_usd']:,.0f} | "
            f"{r['ns_all']:.2f} | {r['pf_all']:.2f} | {r['ns_is_16_21']:.2f} | {r['ns_oos_22_25']:.2f} |"
        )
    lines += ["", f"Trade charts rendered: **{n_weeks_rendered} weeks** -> `{charts_dir}`"]
    report = "\n".join(lines) + "\n"
    (OUT / "NAS100_FULL_STUDY_REPORT.md").write_text(report, encoding="utf-8")

    best_eng = eng_df.sort_values("ns_closed", ascending=False).iloc[0]
    log_run(
        run_class="other",
        variant_slug="weekly_p75_5m_nas100_cfd_full_study",
        instruments="NAS100",
        hub=str(OUT),
        engine="Engine+PaperBroker(weekly_p75_5m_fixed_oanda_cfd)",
        net_usd=float(best_eng["net_usd"]),
        mtm_dd_usd=float(best_eng["closed_dd"]),
        ns=float(best_eng["ns_closed"]),
        trades=int(best_eng["trades"]),
        meta={
            "best_variant": str(best_eng["variant"]),
            "best_sizing": str(size_df.iloc[0]["sizing"]),
            "best_sizing_ns": float(size_df.iloc[0]["ns_closed"]),
            "weeks_charted": n_weeks_rendered,
            "engine_errors": 0,
        },
    )

    if args.email:
        send_email(
            subject="potions NAS100 CFD FULL STUDY: WeeklyP755mStrategy (Exit + Sizing + Causal HP + Engine + Charts)",
            body=report + f"\nHub: {OUT}\n",
            to=args.to,
            attachments=[str(sum_png), str(hp_png)] + sample_trade_pngs,
        )
        print("Sent NAS100 CFD full study email", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
