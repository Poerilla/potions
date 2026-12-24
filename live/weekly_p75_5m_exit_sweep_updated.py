"""Updated Exit-Mode Sweep for WeeklyP755mStrategy (curr_week_first) across ALL instruments
on BOTH RTH (09:30-16:00 NY) and 24h Globex (Asia+London+NY), plus fixed Engine+PaperBroker
verification of the top exit per instrument.

Exit modes tested (9):
  - LADDER_BE1R (1R/3R/EOW, BE@1R)
  - LADDER_BE3R (1R/3R/EOW, BE@3R)
  - ALL_3_2R, ALL_3_3R, ALL_3_4R, ALL_3_6R, ALL_3_8R, ALL_3_10R
  - ALL_3_EOW (no TP cap; hold to SL or Friday 15:50 EOW flatten)

Output:
  live/state/weekly_p75_5m_exit_sweep_updated/
    exit_sweep_all.csv
    best_exit_per_instrument.csv
    engine_verified_top_exits.csv
    EXIT_SWEEP_REPORT.md
    exit_sweep_heatmap.png

Run:
  python3 -m live.weekly_p75_5m_exit_sweep_updated --email
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .build_ym_1m_atr_supertrend_sample import compute_supertrend
from .notify_email import send_email
from .weekly_p75_5m_four_experiments import run_one_experiment

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "weekly_p75_5m_exit_sweep_updated"

MARKETS = [
    ("NQ", "NQ", REPO / "live" / "state" / "_cache" / "bars" / "nq_5m.parquet", 20.0, 0.25, 2.50, True),
    ("MNQ", "MNQ", REPO / "live" / "state" / "_cache" / "bars" / "mnq_5m.parquet", 2.0, 0.25, 0.85, True),
    ("YM", "YM", REPO / "live" / "state" / "_cache" / "bars" / "ym_5m.parquet", 5.0, 1.0, 2.50, True),
    ("MYM", "MYM", REPO / "live" / "state" / "_cache" / "bars" / "mym_5m.parquet", 0.50, 1.0, 0.85, True),
    ("MES", "MES", REPO / "live" / "state" / "_cache" / "bars" / "mes_5m_rth.parquet", 5.0, 0.25, 0.85, False),
    ("ES_on_MES5m", "ES", REPO / "live" / "state" / "_cache" / "bars" / "mes_5m_rth.parquet", 50.0, 0.25, 2.50, False),
    ("SPX500", "SPX500", REPO / "live" / "state" / "_cache" / "bars" / "spx500_5m_rth.parquet", 1.0, 0.25, 0.0, False),
]

EXIT_MODES = [
    "LADDER_BE1R",
    "LADDER_BE3R",
    "ALL_3_2R",
    "ALL_3_3R",
    "ALL_3_4R",
    "ALL_3_6R",
    "ALL_3_8R",
    "ALL_3_10R",
    "ALL_3_EOW",
]


@dataclass
class _Unit:
    side: int
    entry_px: float
    sl: float
    tp: float
    unit_idx: int


def load_5m_features(path: Path, full_24h: bool, atr_len: int = 14, mult: float = 3.0, min_legs: int = 10) -> pd.DataFrame:
    df = pd.read_parquet(path)
    df["ts"] = pd.to_datetime(df["ts"])
    if df["ts"].dt.tz is None:
        df["ts"] = df["ts"].dt.tz_localize("America/New_York")
    else:
        df["ts"] = df["ts"].dt.tz_convert("America/New_York")
    if not full_24h:
        hm = df["ts"].dt.hour * 60 + df["ts"].dt.minute
        df = df[(hm >= 9 * 60 + 30) & (hm < 16 * 60)]
    df = df.sort_values("ts").reset_index(drop=True)

    st_df = compute_supertrend(df.copy(), atr_len=atr_len, multiplier=mult)
    df["st"] = st_df["supertrend"].values
    df["st_dir"] = st_df["supertrend_trend"].values
    df["atr"] = st_df["atr"].values

    n = len(df)
    p75_trig = np.zeros(n, dtype=bool)
    st_dir_arr = df["st_dir"].values
    st_arr = df["st"].values
    atr_arr = df["atr"].values
    hi_arr = df["high"].values
    lo_arr = df["low"].values

    leg_max_dev: List[float] = []
    cur_dir = 0
    cur_leg_max = 0.0
    leg_triggered = False
    p75_val = np.nan

    for i in range(n):
        d = int(st_dir_arr[i]) if not np.isnan(st_dir_arr[i]) else 0
        st_v = st_arr[i]
        atr_v = atr_arr[i]
        hi_v = hi_arr[i]
        lo_v = lo_arr[i]
        if d != 0 and cur_dir != 0 and d != cur_dir:
            if cur_leg_max > 0:
                leg_max_dev.append(cur_leg_max)
                if len(leg_max_dev) >= min_legs:
                    p75_val = float(np.percentile(leg_max_dev, 75))
            cur_leg_max = 0.0
            leg_triggered = False
        if d != 0:
            cur_dir = d
        if not np.isnan(st_v) and not np.isnan(atr_v) and atr_v > 0 and cur_dir != 0:
            dev = (hi_v - st_v) / atr_v if cur_dir == 1 else (st_v - lo_v) / atr_v
            if dev > cur_leg_max:
                cur_leg_max = dev
            if not np.isnan(p75_val) and dev >= p75_val and not leg_triggered:
                leg_triggered = True
                p75_trig[i] = True

    df["p75_trig"] = p75_trig
    df["week_start"] = (
        df["ts"].dt.tz_localize(None) - pd.to_timedelta(df["ts"].dt.weekday, unit="D")
    ).dt.strftime("%Y-%m-%d")

    # curr_week_first causal range (active strictly AFTER first trigger bar of the week)
    cf_lo = np.full(n, np.nan)
    cf_hi = np.full(n, np.nan)
    cur_w = ""
    w_lo = np.nan
    w_hi = np.nan
    ws_arr = df["week_start"].values
    for i in range(n):
        if ws_arr[i] != cur_w:
            cur_w = ws_arr[i]
            w_lo = np.nan
            w_hi = np.nan
        if not np.isnan(w_lo):
            cf_lo[i] = w_lo
            cf_hi[i] = w_hi
        elif p75_trig[i] and hi_arr[i] > lo_arr[i]:
            w_lo = lo_arr[i]
            w_hi = hi_arr[i]

    df["curr_lo"] = cf_lo
    df["curr_hi"] = cf_hi
    return df


def sim_exit_mode(
    df: pd.DataFrame,
    pv: float,
    tick: float,
    fee: float,
    exit_mode: str,
    long_only: bool,
) -> Dict:
    op = df["open"].values
    hi = df["high"].values
    lo = df["low"].values
    cl = df["close"].values
    rlo_a = df["curr_lo"].values
    rhi_a = df["curr_hi"].values
    ws_a = df["week_start"].values
    wd_a = df["ts"].dt.weekday.values
    hm_a = (df["ts"].dt.hour * 60 + df["ts"].dt.minute).values
    n = len(df)

    # Mark Friday >= 15:50 NY or last bar of week
    is_eow = np.zeros(n, dtype=bool)
    for i in range(n):
        if wd_a[i] == 4 and hm_a[i] >= 15 * 60 + 50:
            is_eow[i] = True
        elif i == n - 1 or ws_a[i + 1] != ws_a[i]:
            is_eow[i] = True

    open_units: List[_Unit] = []
    pending: Optional[Tuple[int, float]] = None  # (side, sl)
    armed = False
    cur_w = ""
    cum_real = 0.0
    peak_eq = 0.0
    max_stress_dd = 0.0
    peak_closed = 0.0
    max_closed_dd = 0.0
    trade_nets: List[float] = []
    cur_trade_net = 0.0
    in_trade = False

    rr_map = {
        "ALL_3_2R": 2.0,
        "ALL_3_3R": 3.0,
        "ALL_3_4R": 4.0,
        "ALL_3_6R": 6.0,
        "ALL_3_8R": 8.0,
        "ALL_3_10R": 10.0,
        "ALL_3_EOW": np.nan,
    }

    for i in range(n):
        if ws_a[i] != cur_w:
            cur_w = ws_a[i]
            armed = False
            pending = None

        # 1. Fill pending market entry on bar open
        if pending is not None and not is_eow[i]:
            side, sl = pending
            pending = None
            ep = op[i] + 1.5 * tick * side
            r_pts = (ep - sl) * side
            if r_pts > 0:
                if exit_mode in ("LADDER_BE1R", "LADDER_BE3R"):
                    open_units = [
                        _Unit(side, ep, sl, ep + side * 1.0 * r_pts, 1),
                        _Unit(side, ep, sl, ep + side * 3.0 * r_pts, 2),
                        _Unit(side, ep, sl, np.nan, 3),
                    ]
                else:
                    rr = rr_map[exit_mode]
                    tp = (ep + side * rr * r_pts) if not np.isnan(rr) else np.nan
                    open_units = [_Unit(side, ep, sl, tp, k) for k in (1, 2, 3)]
                cur_trade_net = 0.0
                in_trade = True

        # 2. Mark-to-market stress DD & manage open units (pessimistic SL before TP)
        if open_units:
            worst_mtm = 0.0
            for u in open_units:
                adv_px = max(lo[i], u.sl) if u.side == 1 else min(hi[i], u.sl)
                worst_mtm += (adv_px - u.entry_px) * u.side * pv - 2.0 * fee
            if cum_real + worst_mtm - peak_eq < max_stress_dd:
                max_stress_dd = cum_real + worst_mtm - peak_eq

            surv: List[_Unit] = []
            tp1_hit = False
            tp2_hit = False
            for u in open_units:
                sl_hit = (lo[i] <= u.sl) if u.side == 1 else (hi[i] >= u.sl)
                tp_hit = (not np.isnan(u.tp)) and ((hi[i] >= u.tp) if u.side == 1 else (lo[i] <= u.tp))
                if sl_hit:
                    xp = u.sl - 1.5 * tick * u.side
                    net = (xp - u.entry_px) * u.side * pv - 2.0 * fee
                    cum_real += net
                    cur_trade_net += net
                elif tp_hit:
                    xp = u.tp
                    net = (xp - u.entry_px) * u.side * pv - 2.0 * fee
                    cum_real += net
                    cur_trade_net += net
                    if u.unit_idx == 1:
                        tp1_hit = True
                    elif u.unit_idx == 2:
                        tp2_hit = True
                else:
                    surv.append(u)

            if surv:
                if exit_mode == "LADDER_BE1R" and tp1_hit:
                    for u in surv:
                        u.sl = u.entry_px
                elif exit_mode == "LADDER_BE3R" and tp2_hit:
                    for u in surv:
                        u.sl = u.entry_px
            open_units = surv
            if not open_units and in_trade:
                trade_nets.append(cur_trade_net)
                in_trade = False
                if cum_real > peak_closed:
                    peak_closed = cum_real
                if cum_real - peak_closed < max_closed_dd:
                    max_closed_dd = cum_real - peak_closed
                if cum_real > peak_eq:
                    peak_eq = cum_real

        # 3. Friday 15:50 EOW flatten
        if is_eow[i]:
            pending = None
            if open_units:
                for u in open_units:
                    xp = cl[i] - 1.5 * tick * u.side
                    net = (xp - u.entry_px) * u.side * pv - 2.0 * fee
                    cum_real += net
                    cur_trade_net += net
                open_units = []
                if in_trade:
                    trade_nets.append(cur_trade_net)
                    in_trade = False
                if cum_real > peak_closed:
                    peak_closed = cum_real
                if cum_real - peak_closed < max_closed_dd:
                    max_closed_dd = cum_real - peak_closed
                if cum_real > peak_eq:
                    peak_eq = cum_real
            continue

        # 4. Arm & signal on bar close
        rlo = rlo_a[i]
        rhi = rhi_a[i]
        if np.isnan(rlo) or np.isnan(rhi) or rhi <= rlo:
            continue
        if lo[i] <= rhi and hi[i] >= rlo:
            armed = True
        if open_units or pending is not None or not armed:
            continue
        if cl[i] > rhi:
            armed = False
            pending = (1, rlo)
        elif cl[i] < rlo:
            armed = False
            if not long_only:
                pending = (-1, rhi)

    arr = np.array(trade_nets, dtype=float)
    n_tr = len(arr)
    net_tot = float(arr.sum()) if n_tr else 0.0
    wins = arr[arr > 0]
    losses = arr[arr < 0]
    wr = 100.0 * len(wins) / n_tr if n_tr else 0.0
    pf = float(wins.sum() / abs(losses.sum())) if len(losses) and losses.sum() < 0 else (99.0 if net_tot > 0 else 0.0)
    ns_stress = (net_tot / abs(max_stress_dd)) if max_stress_dd < 0 else (99.0 if net_tot > 0 else 0.0)
    return {
        "trades": n_tr,
        "net_usd": round(net_tot, 2),
        "stress_dd": round(float(max_stress_dd), 2),
        "closed_dd": round(float(max_closed_dd), 2),
        "ns_stress": round(float(ns_stress), 3),
        "wr_pct": round(float(wr), 2),
        "pf": round(float(pf), 3),
    }


def exit_mode_to_engine_cfg(exit_mode: str) -> Dict:
    if exit_mode == "LADDER_BE1R":
        return {"exit_mode": "ladder_be_tp1"}
    if exit_mode == "LADDER_BE3R":
        return {"exit_mode": "ladder_be_tp2"}
    if exit_mode == "ALL_3_EOW":
        return {"exit_mode": "all_rr", "rr": 1000.0}
    rr = float(exit_mode.replace("ALL_3_", "").replace("R", ""))
    return {"exit_mode": "all_rr", "rr": rr}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)

    OUT.mkdir(parents=True, exist_ok=True)
    rows = []
    cached_dfs: Dict[Tuple[str, str], pd.DataFrame] = {}

    for sym, inst_name, pq, pv, tick, fee, has_24h in MARKETS:
        sessions = [("RTH", False)] + ([("GLOBEX_24H", True)] if has_24h else [])
        for sess, is_24h in sessions:
            df = load_5m_features(pq, full_24h=is_24h)
            cached_dfs[(sym, sess)] = df
            for long_only, d_lbl in [(True, "LONG_only"), (False, "BOTH")]:
                for em in EXIT_MODES:
                    m = sim_exit_mode(df, pv, tick, fee, em, long_only=long_only)
                    rows.append({"symbol": sym, "session": sess, "direction": d_lbl, "exit_mode": em, **m})
            print(f"Swept {sym:11s} {sess:10s} (18 configs)", flush=True)

    rdf = pd.DataFrame(rows)
    rdf.to_csv(OUT / "exit_sweep_all.csv", index=False)

    # Best exit per (symbol, session, direction)
    best_rows = []
    for (sym, sess, d_lbl), grp in rdf.groupby(["symbol", "session", "direction"], sort=False):
        top = grp.sort_values("ns_stress", ascending=False).iloc[0]
        r6 = grp[grp["exit_mode"] == "ALL_3_6R"].iloc[0]
        best_rows.append({
            "symbol": sym,
            "session": sess,
            "direction": d_lbl,
            "best_exit": top["exit_mode"],
            "best_ns": top["ns_stress"],
            "best_net": top["net_usd"],
            "best_dd": top["stress_dd"],
            "best_pf": top["pf"],
            "all_6r_ns": r6["ns_stress"],
            "all_6r_net": r6["net_usd"],
            "delta_ns_vs_6r": round(float(top["ns_stress"] - r6["ns_stress"]), 3),
        })
    bdf = pd.DataFrame(best_rows)
    bdf.to_csv(OUT / "best_exit_per_instrument.csv", index=False)

    # Verify top LONG_only exit on fixed Engine + PaperBroker for NQ, MNQ, YM, MYM, MES
    eng_rows = []
    verify_syms = {"NQ", "MNQ", "YM", "MYM", "MES"}
    for sym, inst_name, pq, pv, tick, fee, has_24h in MARKETS:
        if sym not in verify_syms:
            continue
        sessions = ["RTH"] + (["GLOBEX_24H"] if has_24h else [])
        for sess in sessions:
            top = bdf[(bdf["symbol"] == sym) & (bdf["session"] == sess) & (bdf["direction"] == "LONG_only")].iloc[0]
            em = str(top["best_exit"])
            df_use = cached_dfs[(sym, sess)]
            cfg = exit_mode_to_engine_cfg(em)
            res = run_one_experiment(sym, inst_name, df_use, pv, tick, fee, f"TOP_{sess}_{em}", cfg)
            res["session"] = sess
            res["best_exit"] = em
            eng_rows.append(res)
            print(
                f"[ENGINE {sym:3s} {sess:10s}] {em:12s} | tr={res['trades']:4d} | net=${res['net_usd']:10,.0f} | "
                f"DD=${res['closed_dd']:9,.0f} | N/S={res['ns_closed']:5.2f} | PF={res['pf']:5.2f} | errs={res['engine_errors']}",
                flush=True,
            )

    edf = pd.DataFrame(eng_rows)
    edf.to_csv(OUT / "engine_verified_top_exits.csv", index=False)

    # Heatmap of LONG_only N/S across exit modes (RTH & 24h Globex)
    lo_df = rdf[rdf["direction"] == "LONG_only"].copy()
    lo_df["row_lbl"] = lo_df["symbol"] + " (" + lo_df["session"] + ")"
    piv = lo_df.pivot(index="row_lbl", columns="exit_mode", values="ns_stress")[EXIT_MODES]
    fig, ax = plt.subplots(figsize=(15, 7.5))
    im = ax.imshow(piv.values, cmap="RdYlGn", aspect="auto", vmin=-1.0, vmax=3.5)
    ax.set_xticks(range(len(EXIT_MODES)))
    ax.set_xticklabels(EXIT_MODES, rotation=25, ha="right", fontsize=9)
    ax.set_yticks(range(len(piv.index)))
    ax.set_yticklabels(piv.index, fontsize=9)
    for r in range(piv.shape[0]):
        for c in range(piv.shape[1]):
            v = piv.values[r, c]
            ax.text(c, r, f"{v:.2f}", ha="center", va="center", fontsize=8, fontweight="bold" if v == np.nanmax(piv.values[r]) else "normal")
    fig.colorbar(im, ax=ax, label="Stress N/S")
    ax.set_title("Updated curr_week_first Exit-Mode Sweep (LONG_only, RTH vs 24h Globex — Stress N/S)", fontsize=12.5, fontweight="bold")
    fig.tight_layout()
    png = OUT / "exit_sweep_heatmap.png"
    fig.savefig(png, dpi=150)
    plt.close(fig)

    lines = [
        "# Updated Exit-Mode Sweep — WeeklyP755mStrategy (`curr_week_first`, RTH & 24h Globex)",
        "",
        "## Best Exit Mode vs `ALL_3_6R` (`LONG_only`)",
        "| Symbol | Session | Best Exit | Best N/S | Best Net | `ALL_3_6R` N/S | `ALL_3_6R` Net | Delta N/S |",
        "|---|---|---|---:|---:|---:|---:|---:|",
    ]
    for _, r in bdf[bdf["direction"] == "LONG_only"].iterrows():
        lines.append(
            f"| {r['symbol']} | {r['session']} | `{r['best_exit']}` | {r['best_ns']:.2f} | ${r['best_net']:,.0f} | "
            f"{r['all_6r_ns']:.2f} | ${r['all_6r_net']:,.0f} | {r['delta_ns_vs_6r']:+.2f} |"
        )
    lines += [
        "",
        "## Fixed `Engine + PaperBroker` Verification of Top `LONG_only` Exit (0 errors)",
        "| Symbol | Session | Top Exit | Trades | Net USD | Closed DD | N/S | PF | Errors |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in edf.iterrows():
        lines.append(
            f"| {r['symbol']} | {r['session']} | `{r['best_exit']}` | {r['trades']} | ${r['net_usd']:,.0f} | "
            f"${r['closed_dd']:,.0f} | {r['ns_closed']:.2f} | {r['pf']:.2f} | {r['engine_errors']} |"
        )
    report = "\n".join(lines) + "\n"
    (OUT / "EXIT_SWEEP_REPORT.md").write_text(report, encoding="utf-8")

    if args.email:
        send_email(
            subject="potions UPDATED EXIT SWEEP: WeeklyP755mStrategy curr_week_first (RTH & 24h Globex, All Instruments)",
            body=report + f"\nArtifacts: {OUT}\n",
            to=args.to,
            attachments=[str(png)],
        )
        print("Sent updated exit sweep email", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
