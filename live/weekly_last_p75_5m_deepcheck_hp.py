"""Deep check, High-Probability analysis, Max-Trades/Week cap & P75-ATR exit study
for Weekly Last-P75 5m Range Breakout on MNQ (primary) & NQ (cross-check).

Answers:
  1. Max trades per week cap: 1, 2, 3, 4 vs unlimited (plus trade-number #1/#2/#3/#4+ edge profile).
  2. All-positions close at 3, 4, 6, 10 × ATR of the P75 trigger candle (both full-close at k*ATR_p75
     and runner-cap at k*ATR_p75, plus comparison vs 3, 4, 6, 10 × R and MFE/money-left-on-table).
  3. Causal High-Probability condition cuts on MNQ & NQ:
     - Side (LONG vs SHORT)
     - Day of week (Mon–Fri)
     - Entry session bucket (09:30–10:30, 10:30–12:00, 12:00–14:00, 14:00–16:00 NY)
     - P75 leg alignment (same side as prior week's P75 ST leg vs opposed)
     - P75 candle width / ATR quartile (tight vs wide range)
     - Trade sequence # within week (1, 2, 3, 4+)
     - Year-by-year breakdown & streaks.

Run:
  python3 -m live.weekly_last_p75_5m_deepcheck_hp --email
"""

from __future__ import annotations

import argparse
import json
import traceback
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
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "weekly_last_p75_5m" / "deep_check_hp"

MARKETS = [
    ("MNQ", REPO / "live" / "state" / "_cache" / "bars" / "mnq_5m.parquet", 2.0, 0.25, 0.85),
    ("NQ", REPO / "live" / "state" / "_cache" / "bars" / "nq_5m.parquet", 20.0, 0.25, 2.50),
]


@dataclass
class OpenUnit:
    trade_id: int
    unit_idx: int
    side: int
    entry_ts: pd.Timestamp
    entry_px: float
    sl: float
    tp: float  # np.nan for EOW runner
    is_runner: bool


def load_5m_with_p75_meta(path: Path, atr_len: int = 14, mult: float = 3.0, min_legs: int = 10) -> pd.DataFrame:
    df = pd.read_parquet(path)
    df["ts"] = pd.to_datetime(df["ts"])
    if df["ts"].dt.tz is None:
        df["ts"] = df["ts"].dt.tz_localize("America/New_York")
    else:
        df["ts"] = df["ts"].dt.tz_convert("America/New_York")

    hm = df["ts"].dt.hour * 60 + df["ts"].dt.minute
    df = df[(hm >= 9 * 60 + 30) & (hm < 16 * 60)].sort_values("ts").reset_index(drop=True)

    st_df = compute_supertrend(df.copy(), atr_len=atr_len, multiplier=mult)
    df["st"] = st_df["supertrend"].values
    df["st_dir"] = st_df["supertrend_trend"].values

    prev_c = df["close"].shift(1)
    tr = pd.concat(
        [df["high"] - df["low"], (df["high"] - prev_c).abs(), (df["low"] - prev_c).abs()],
        axis=1,
    ).max(axis=1)
    df["atr"] = tr.ewm(alpha=1.0 / atr_len, adjust=False).mean()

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
    df["week_start"] = (df["ts"].dt.tz_localize(None) - pd.to_timedelta(df["ts"].dt.weekday, unit="D")).dt.strftime("%Y-%m-%d")

    weeks = list(dict.fromkeys(df["week_start"].values))
    # Map each week -> (lo, hi, atr_of_p75_candle, st_dir_of_p75_candle)
    week_last: Dict[str, Tuple[float, float, float, int]] = {}
    for ws, grp in df[df["p75_trig"]].groupby("week_start"):
        r = grp.iloc[-1]
        week_last[str(ws)] = (float(r["low"]), float(r["high"]), float(r["atr"]), int(r["st_dir"]))

    prev_map: Dict[str, Tuple[float, float, float, int]] = {}
    for idx in range(1, len(weeks)):
        pw = weeks[idx - 1]
        if pw in week_last:
            prev_map[weeks[idx]] = week_last[pw]

    df["rng_lo"] = df["week_start"].map(lambda w: prev_map[w][0] if w in prev_map else np.nan)
    df["rng_hi"] = df["week_start"].map(lambda w: prev_map[w][1] if w in prev_map else np.nan)
    df["p75_atr"] = df["week_start"].map(lambda w: prev_map[w][2] if w in prev_map else np.nan)
    df["p75_dir"] = df["week_start"].map(lambda w: prev_map[w][3] if w in prev_map else 0)
    return df


def run_sim(
    df: pd.DataFrame,
    pv: float,
    tick: float,
    fee: float,
    *,
    max_trades_per_week: Optional[int] = None,
    exit_mode: str = "base_1_1_1_be_tp1",  # "base_1_1_1_be_tp1" | "all_close_atr" | "runner_cap_atr" | "all_close_R"
    target_mult: float = 0.0,
    be_at_1r: bool = True,
) -> Tuple[Dict, pd.DataFrame]:
    ts_ny = df["ts"].tolist()
    hi_arr = df["high"].values
    lo_arr = df["low"].values
    cl_arr = df["close"].values
    wk_arr = df["week_start"].values
    rlo_arr = df["rng_lo"].values
    rhi_arr = df["rng_hi"].values
    patr_arr = df["p75_atr"].values
    pdir_arr = df["p75_dir"].values
    n = len(df)

    closed_units: List[Dict] = []
    trade_meta: Dict[int, Dict] = {}
    open_units: List[OpenUnit] = []
    cum_realized = 0.0
    peak_eq = 0.0
    max_stress_dd = 0.0
    peak_closed = 0.0
    max_closed_dd = 0.0

    armed = False
    cur_week = ""
    wk_trades = 0
    trade_id = 0

    # Track per-trade MFE while at least one unit is open (and full-week post-entry MFE)
    active_mfe_pts: Dict[int, float] = {}

    for i in range(n):
        wk = wk_arr[i]
        hi = float(hi_arr[i])
        lo = float(lo_arr[i])
        cl = float(cl_arr[i])
        rlo = rlo_arr[i]
        rhi = rhi_arr[i]
        patr = patr_arr[i]
        pdir = int(pdir_arr[i])
        is_last = (i == n - 1) or (wk_arr[i + 1] != wk)

        if wk != cur_week:
            cur_week = wk
            armed = False
            wk_trades = 0

        if open_units:
            # Update MFE for open trade
            tid0 = open_units[0].trade_id
            fav = (hi - open_units[0].entry_px) if open_units[0].side == 1 else (open_units[0].entry_px - lo)
            if fav > active_mfe_pts.get(tid0, 0.0):
                active_mfe_pts[tid0] = fav

            adverse_u = 0.0
            for u in open_units:
                adv_px = max(lo, u.sl) if u.side == 1 else min(hi, u.sl)
                adverse_u += (adv_px - u.entry_px) * u.side * pv - fee
            mtm_eq = cum_realized + adverse_u
            if mtm_eq - peak_eq < max_stress_dd:
                max_stress_dd = mtm_eq - peak_eq

            surviving: List[OpenUnit] = []
            tp1_hit = False
            for u in open_units:
                sl_hit = (lo <= u.sl) if u.side == 1 else (hi >= u.sl)
                tp_hit = (not np.isnan(u.tp)) and ((hi >= u.tp) if u.side == 1 else (lo <= u.tp))
                if sl_hit:
                    exit_px = u.sl - tick * u.side
                    net = (exit_px - u.entry_px) * u.side * pv - fee
                    cum_realized += net
                    closed_units.append({"trade_id": u.trade_id, "exit_ts": ts_ny[i], "net_usd": net, "reason": "SL" if abs(u.sl - u.entry_px) > 1e-9 else "BE"})
                elif tp_hit:
                    exit_px = u.tp
                    net = (exit_px - u.entry_px) * u.side * pv - fee
                    cum_realized += net
                    if u.unit_idx == 1:
                        tp1_hit = True
                    closed_units.append({"trade_id": u.trade_id, "exit_ts": ts_ny[i], "net_usd": net, "reason": "TP"})
                else:
                    surviving.append(u)

            if surviving and be_at_1r and tp1_hit:
                for u in surviving:
                    u.sl = u.entry_px
            open_units = surviving

            if cum_realized > peak_closed:
                peak_closed = cum_realized
            if cum_realized - peak_closed < max_closed_dd:
                max_closed_dd = cum_realized - peak_closed
            if cum_realized > peak_eq:
                peak_eq = cum_realized

        if is_last and open_units:
            for u in open_units:
                exit_px = cl - tick * u.side
                net = (exit_px - u.entry_px) * u.side * pv - fee
                cum_realized += net
                closed_units.append({"trade_id": u.trade_id, "exit_ts": ts_ny[i], "net_usd": net, "reason": "EOW"})
            open_units = []
            if cum_realized > peak_closed:
                peak_closed = cum_realized
            if cum_realized - peak_closed < max_closed_dd:
                max_closed_dd = cum_realized - peak_closed
            if cum_realized > peak_eq:
                peak_eq = cum_realized
            continue

        if np.isnan(rlo) or np.isnan(rhi) or rhi <= rlo or np.isnan(patr) or patr <= 0:
            continue

        if lo <= rhi and hi >= rlo:
            armed = True

        can_enter = armed and (not open_units) and (max_trades_per_week is None or wk_trades < max_trades_per_week)
        if can_enter:
            if cl > rhi:
                side = 1
                entry_px = cl + tick
                sl = rlo
                R = entry_px - sl
            elif cl < rlo:
                side = -1
                entry_px = cl - tick
                sl = rhi
                R = sl - entry_px
            else:
                side = 0
                R = 0.0

            if side != 0 and R > 0:
                trade_id += 1
                wk_trades += 1
                armed = False
                active_mfe_pts[trade_id] = 0.0
                t_ny = ts_ny[i]
                trade_meta[trade_id] = {
                    "trade_id": trade_id,
                    "week_start": wk,
                    "wk_trade_num": wk_trades,
                    "side": "LONG" if side == 1 else "SHORT",
                    "p75_aligned": int(side == pdir),
                    "entry_ts": t_ny,
                    "year": t_ny.year,
                    "dow": t_ny.day_name()[:3],
                    "hour": t_ny.hour + t_ny.minute / 60.0,
                    "entry_px": entry_px,
                    "R": R,
                    "p75_atr": patr,
                    "rng_width_atr": (rhi - rlo) / patr,
                }

                if exit_mode == "base_1_1_1_be_tp1":
                    open_units = [
                        OpenUnit(trade_id, 1, side, t_ny, entry_px, sl, entry_px + side * 1.0 * R, False),
                        OpenUnit(trade_id, 2, side, t_ny, entry_px, sl, entry_px + side * 3.0 * R, False),
                        OpenUnit(trade_id, 3, side, t_ny, entry_px, sl, np.nan, True),
                    ]
                elif exit_mode == "all_close_atr":
                    tp_all = entry_px + side * target_mult * patr
                    open_units = [
                        OpenUnit(trade_id, k, side, t_ny, entry_px, sl, tp_all, False)
                        for k in (1, 2, 3)
                    ]
                elif exit_mode == "runner_cap_atr":
                    tp_run = entry_px + side * target_mult * patr
                    open_units = [
                        OpenUnit(trade_id, 1, side, t_ny, entry_px, sl, entry_px + side * 1.0 * R, False),
                        OpenUnit(trade_id, 2, side, t_ny, entry_px, sl, entry_px + side * 3.0 * R, False),
                        OpenUnit(trade_id, 3, side, t_ny, entry_px, sl, tp_run, True),
                    ]
                elif exit_mode == "all_close_R":
                    tp_all = entry_px + side * target_mult * R
                    open_units = [
                        OpenUnit(trade_id, k, side, t_ny, entry_px, sl, tp_all, False)
                        for k in (1, 2, 3)
                    ]

    u_df = pd.DataFrame(closed_units)
    if u_df.empty:
        return {"trades": 0, "net_usd": 0.0, "stress_dd": 0.0, "closed_dd": 0.0, "ns": 0.0, "calmar": 0.0, "pf": 0.0, "wr": 0.0, "pos_yrs": "0/0"}, pd.DataFrame()

    tr = u_df.groupby("trade_id", as_index=False).agg(net_usd=("net_usd", "sum"), exit_ts=("exit_ts", "max"))
    meta_df = pd.DataFrame(list(trade_meta.values()))
    tr = meta_df.merge(tr, on="trade_id", how="inner").sort_values("trade_id").reset_index(drop=True)
    tr["mfe_pts"] = tr["trade_id"].map(lambda k: active_mfe_pts.get(k, 0.0))
    tr["mfe_atr"] = tr["mfe_pts"] / tr["p75_atr"]
    tr["mfe_R"] = tr["mfe_pts"] / tr["R"]
    tr["win"] = tr["net_usd"] > 0

    gw = float(tr.loc[tr["net_usd"] > 0, "net_usd"].sum())
    gl = abs(float(tr.loc[tr["net_usd"] < 0, "net_usd"].sum()))
    pf = gw / gl if gl > 0 else 99.9
    span_yrs = max(1.0, (tr["exit_ts"].iloc[-1] - tr["entry_ts"].iloc[0]).days / 365.25)
    ns = cum_realized / abs(max_stress_dd) if max_stress_dd < 0 else 0.0
    calmar = (cum_realized / span_yrs) / abs(max_stress_dd) if max_stress_dd < 0 else 0.0
    yr_net = tr.groupby("year")["net_usd"].sum()
    pos_yrs = f"{int((yr_net > 0).sum())}/{len(yr_net)}"

    metrics = {
        "trades": len(tr),
        "net_usd": cum_realized,
        "stress_dd": max_stress_dd,
        "closed_dd": max_closed_dd,
        "ns": ns,
        "calmar": calmar,
        "pf": pf,
        "wr": 100.0 * float(tr["win"].mean()),
        "pos_yrs": pos_yrs,
    }
    return metrics, tr


def bucket_stats(tr: pd.DataFrame, col: str) -> pd.DataFrame:
    rows = []
    for val, grp in tr.groupby(col):
        net = float(grp["net_usd"].sum())
        gw = float(grp.loc[grp["net_usd"] > 0, "net_usd"].sum())
        gl = abs(float(grp.loc[grp["net_usd"] < 0, "net_usd"].sum()))
        pf = gw / gl if gl > 0 else (99.9 if gw > 0 else 0.0)
        c = grp["net_usd"].cumsum()
        dd = float((c - c.cummax()).min())
        rows.append(
            {
                "bucket": str(val),
                "trades": len(grp),
                "net_usd": net,
                "avg_usd": net / len(grp),
                "closed_dd": dd,
                "pf": pf,
                "wr": 100.0 * float(grp["win"].mean()),
            }
        )
    return pd.DataFrame(rows)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)
    do_email = (args.email or not args.no_email) and not args.no_email

    OUT.mkdir(parents=True, exist_ok=True)
    run_id = begin_run(
        run_class="deep_check",
        variant_slug="weekly_last_p75_5m_deepcheck_hp",
        instrument="MNQ,NQ",
        hub_path=str(OUT),
        engine="5m_RTH_broker_like",
    )
    try:
        cap_rows: List[Dict] = []
        exit_rows: List[Dict] = []
        base_trades: Dict[str, pd.DataFrame] = {}

        for sym, path, pv, tick, fee in MARKETS:
            df = load_5m_with_p75_meta(path)

            # 1. Max-trades-per-week cap sweep (1, 2, 3, 4, unlimited)
            for cap in (1, 2, 3, 4, None):
                m, tr = run_sim(df, pv, tick, fee, max_trades_per_week=cap, exit_mode="base_1_1_1_be_tp1", be_at_1r=True)
                cap_rows.append({"symbol": sym, "cap": "unlimited" if cap is None else str(cap), **m})
                if cap is None:
                    base_trades[sym] = tr

            # 2. ATR-of-P75-candle & R-multiple exit study (3, 4, 6, 10)
            m_base, _ = run_sim(df, pv, tick, fee, exit_mode="base_1_1_1_be_tp1", be_at_1r=True)
            exit_rows.append({"symbol": sym, "exit_rule": "BASE (1R / 3R / EOW, BE@1R)", **m_base})

            for k in (3, 4, 6, 10):
                m_all, _ = run_sim(df, pv, tick, fee, exit_mode="all_close_atr", target_mult=float(k), be_at_1r=False)
                exit_rows.append({"symbol": sym, "exit_rule": f"ALL 3 close @ {k}x P75_ATR", **m_all})

            for k in (3, 4, 6, 10):
                m_rc, _ = run_sim(df, pv, tick, fee, exit_mode="runner_cap_atr", target_mult=float(k), be_at_1r=True)
                exit_rows.append({"symbol": sym, "exit_rule": f"1R / 3R / Runner @ {k}x P75_ATR", **m_rc})

            for k in (3, 4, 6, 10):
                m_allr, _ = run_sim(df, pv, tick, fee, exit_mode="all_close_R", target_mult=float(k), be_at_1r=False)
                exit_rows.append({"symbol": sym, "exit_rule": f"ALL 3 close @ {k}R", **m_allr})

            print(f"Finished sweeps for {sym}", flush=True)

        cap_df = pd.DataFrame(cap_rows)
        exit_df = pd.DataFrame(exit_rows)
        cap_df.to_csv(OUT / "trade_cap_sweep.csv", index=False)
        exit_df.to_csv(OUT / "atr_exit_sweep.csv", index=False)

        # 3. High-Probability condition cuts on MNQ & NQ base trades
        hp_sections: List[str] = []
        for sym in ("MNQ", "NQ"):
            tr = base_trades[sym].copy()
            tr["seq_bucket"] = tr["wk_trade_num"].apply(lambda k: str(k) if k <= 3 else "4+")
            tr["session"] = pd.cut(
                tr["hour"],
                bins=[9.0, 10.5, 12.0, 14.0, 16.5],
                labels=["09:30-10:30", "10:30-12:00", "12:00-14:00", "14:00-16:00"],
            )
            tr["rng_q"] = pd.qcut(tr["rng_width_atr"], 4, labels=["Q1_tight", "Q2", "Q3", "Q4_wide"])
            tr["align_lbl"] = tr["p75_aligned"].map({1: "Aligned_w_P75_ST", 0: "Opposed_to_P75_ST"})

            hp_sections.append(f"## {sym} High-Probability Condition Profile (Base `1_1_1_be_tp1`, {len(tr)} trades)\n")
            # MFE / Money left on the table stats
            med_mfe_atr = float(tr["mfe_atr"].median())
            p75_mfe_atr = float(tr["mfe_atr"].quantile(0.75))
            p90_mfe_atr = float(tr["mfe_atr"].quantile(0.90))
            pct_hit_3atr = 100.0 * float((tr["mfe_atr"] >= 3.0).mean())
            pct_hit_4atr = 100.0 * float((tr["mfe_atr"] >= 4.0).mean())
            pct_hit_6atr = 100.0 * float((tr["mfe_atr"] >= 6.0).mean())
            pct_hit_10atr = 100.0 * float((tr["mfe_atr"] >= 10.0).mean())
            hp_sections.append(
                f"- **MFE in P75-ATR multiples:** Median `{med_mfe_atr:.2f}x`, P75 `{p75_mfe_atr:.2f}x`, P90 `{p90_mfe_atr:.2f}x` | "
                f"Reach ≥3×ATR: `{pct_hit_3atr:.1f}%`, ≥4×ATR: `{pct_hit_4atr:.1f}%`, ≥6×ATR: `{pct_hit_6atr:.1f}%`, ≥10×ATR: `{pct_hit_10atr:.1f}%`\n"
            )

            for title, col in (
                ("Trade # Within Week", "seq_bucket"),
                ("Side", "side"),
                ("P75 Trend Alignment", "align_lbl"),
                ("Day of Week", "dow"),
                ("Session Window (NY)", "session"),
                ("P75 Range Width / ATR Quartile", "rng_q"),
                ("Year-by-Year", "year"),
            ):
                bs = bucket_stats(tr, col)
                hp_sections.append(f"### {sym} — {title}\n")
                hp_sections.append("| Bucket | Trades | Net USD | Avg/Trade | Closed DD | PF | WR % |")
                hp_sections.append("|---|---:|---:|---:|---:|---:|---:|")
                for _, r in bs.iterrows():
                    hp_sections.append(
                        f"| {r['bucket']} | {int(r['trades'])} | ${r['net_usd']:,.0f} | ${r['avg_usd']:,.1f} | "
                        f"${r['closed_dd']:,.0f} | {r['pf']:.2f} | {r['wr']:.1f}% |"
                    )
                hp_sections.append("")

        # 4. Summary charts (MNQ Cap Comparison + MNQ Exit Comparison)
        fig, axes = plt.subplots(1, 2, figsize=(16, 6))
        mnq_cap = cap_df[cap_df["symbol"] == "MNQ"]
        axes[0].bar(mnq_cap["cap"], mnq_cap["ns"], color="#2e86c1")
        axes[0].set_title("MNQ — N/S by Max Trades/Week Cap", fontweight="bold")
        axes[0].set_ylabel("N/S")
        axes[0].grid(True, axis="y", alpha=0.3)

        mnq_ex = exit_df[exit_df["symbol"] == "MNQ"]
        axes[1].barh(mnq_ex["exit_rule"], mnq_ex["ns"], color="#1e8449")
        axes[1].set_title("MNQ — N/S by Exit Rule (P75 ATR & R Multiples)", fontweight="bold")
        axes[1].set_xlabel("N/S")
        axes[1].grid(True, axis="x", alpha=0.3)
        fig.tight_layout()
        summary_png = OUT / "mnq_cap_and_atr_exit_comparison.png"
        fig.savefig(summary_png, dpi=130)
        plt.close(fig)

        # Build Markdown report
        lines = [
            "# Weekly Last-P75 5m Breakout — Deep Check, Trade-Cap & P75-ATR Exit Analysis (MNQ & NQ)",
            "",
            "## 1. Max Trades per Week Cap Sweep (1, 2, 3, 4 vs Unlimited)",
            "",
            "| Symbol | Cap/Week | Trades | Net USD | Stress DD | Closed DD | **N/S** | **Calmar** | **PF** | WR % | Pos Yrs |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for _, r in cap_df.iterrows():
            lines.append(
                f"| **{r['symbol']}** | `{r['cap']}` | {int(r['trades'])} | ${r['net_usd']:,.0f} | "
                f"${r['stress_dd']:,.0f} | ${r['closed_dd']:,.0f} | **{r['ns']:.2f}** | "
                f"{r['calmar']:.2f} | {r['pf']:.2f} | {r['wr']:.1f}% | {r['pos_yrs']} |"
            )

        lines += [
            "",
            "## 2. All-Positions Close at 3, 4, 6, 10 × ATR of P75 Candle (vs Base & kR)",
            "",
            "| Symbol | Exit Rule | Trades | Net USD | Stress DD | **N/S** | **Calmar** | **PF** | WR % | Pos Yrs |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for _, r in exit_df.iterrows():
            lines.append(
                f"| **{r['symbol']}** | {r['exit_rule']} | {int(r['trades'])} | ${r['net_usd']:,.0f} | "
                f"${r['stress_dd']:,.0f} | **{r['ns']:.2f}** | {r['calmar']:.2f} | "
                f"{r['pf']:.2f} | {r['wr']:.1f}% | {r['pos_yrs']} |"
            )

        lines += ["", "---", ""] + hp_sections

        report = "\n".join(lines) + "\n"
        (OUT / "REPORT.md").write_text(report, encoding="utf-8")
        (OUT / "EMAIL.txt").write_text(report, encoding="utf-8")
        (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True}, indent=2), encoding="utf-8")

        best_mnq = exit_df[exit_df["symbol"] == "MNQ"].sort_values("ns", ascending=False).iloc[0]
        complete_run(
            run_id,
            net_usd=float(best_mnq["net_usd"]),
            meta={"best_mnq_exit": best_mnq["exit_rule"], "best_mnq_ns": float(best_mnq["ns"])},
        )
        if do_email:
            rid = send_email(
                subject="potions deep-check + HP: Weekly Last-P75 5m (Trade Caps & 3/4/6/10 ATR Exits)",
                body=report,
                to=args.to,
                attachments=[str(summary_png)],
            )
            print(f"Sent deep-check email -> {rid}", flush=True)
        print("DEEP CHECK + HP COMPLETE", flush=True)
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
