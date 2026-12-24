"""Exact causal replay of the HP filter (LONG-only, Mon+Thu, optimal session windows)
for Weekly Last-P75 5m Breakout on MNQ & NQ.

Tests:
  - Baseline (all sides, all days, all RTH)
  - LONG-only
  - LONG + Mon & Thu (all RTH)
  - LONG + Mon & Thu + Skip 10:30-12:00
  - LONG + Mon & Thu + 09:30-10:30 & 12:00-14:00
  - LONG + Mon & Thu + 12:00-14:00 only
Across both exit structures:
  - BASE_1_1_1_BE1R (1R / 3R / EOW, BE @ 1R)
  - ALL_3_6R (all 3 units close @ 6R)

Run:
  python3 -m live.weekly_last_p75_5m_hp_filter_test --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Sequence, Tuple

import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .weekly_last_p75_5m_deepcheck_hp import MARKETS, OpenUnit, load_5m_with_p75_meta

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "weekly_last_p75_5m" / "hp_filter_test"


def sim_filtered(
    df: pd.DataFrame,
    pv: float,
    tick: float,
    fee: float,
    *,
    long_only: bool,
    days_ok: Sequence[str],
    hour_ok: Callable[[float], bool],
    exit_mode: str,
) -> Dict:
    ts_ny = df["ts"].tolist()
    hi_arr = df["high"].values
    lo_arr = df["low"].values
    cl_arr = df["close"].values
    wk_arr = df["week_start"].values
    rlo_arr = df["rng_lo"].values
    rhi_arr = df["rng_hi"].values
    n = len(df)
    days_set = set(days_ok)

    closed_units: List[Dict] = []
    open_units: List[OpenUnit] = []
    cum_realized = 0.0
    peak_eq = 0.0
    max_stress_dd = 0.0
    peak_closed = 0.0
    max_closed_dd = 0.0

    armed = False
    cur_week = ""
    trade_id = 0
    trade_year: Dict[int, int] = {}

    for i in range(n):
        wk = wk_arr[i]
        hi = float(hi_arr[i])
        lo = float(lo_arr[i])
        cl = float(cl_arr[i])
        rlo = rlo_arr[i]
        rhi = rhi_arr[i]
        is_last = (i == n - 1) or (wk_arr[i + 1] != wk)

        if wk != cur_week:
            cur_week = wk
            armed = False

        if open_units:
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
                    closed_units.append({"trade_id": u.trade_id, "exit_ts": ts_ny[i], "net_usd": net})
                elif tp_hit:
                    exit_px = u.tp
                    net = (exit_px - u.entry_px) * u.side * pv - fee
                    cum_realized += net
                    if u.unit_idx == 1:
                        tp1_hit = True
                    closed_units.append({"trade_id": u.trade_id, "exit_ts": ts_ny[i], "net_usd": net})
                else:
                    surviving.append(u)

            if surviving and exit_mode == "BASE_1_1_1_BE1R" and tp1_hit:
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
                closed_units.append({"trade_id": u.trade_id, "exit_ts": ts_ny[i], "net_usd": net})
            open_units = []
            if cum_realized > peak_closed:
                peak_closed = cum_realized
            if cum_realized - peak_closed < max_closed_dd:
                max_closed_dd = cum_realized - peak_closed
            if cum_realized > peak_eq:
                peak_eq = cum_realized
            continue

        if np.isnan(rlo) or np.isnan(rhi) or rhi <= rlo:
            continue

        if lo <= rhi and hi >= rlo:
            armed = True

        if armed and not open_units:
            t_ny = ts_ny[i]
            dow = t_ny.day_name()[:3]
            hr = t_ny.hour + t_ny.minute / 60.0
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
                # Always disarm on close outside range; only enter if filter passes
                armed = False
                if long_only and side != 1:
                    continue
                if dow not in days_set:
                    continue
                if not hour_ok(hr):
                    continue

                trade_id += 1
                trade_year[trade_id] = t_ny.year
                if exit_mode == "BASE_1_1_1_BE1R":
                    open_units = [
                        OpenUnit(trade_id, 1, side, t_ny, entry_px, sl, entry_px + side * 1.0 * R, False),
                        OpenUnit(trade_id, 2, side, t_ny, entry_px, sl, entry_px + side * 3.0 * R, False),
                        OpenUnit(trade_id, 3, side, t_ny, entry_px, sl, np.nan, True),
                    ]
                else:  # ALL_3_6R
                    tp6 = entry_px + side * 6.0 * R
                    open_units = [
                        OpenUnit(trade_id, k, side, t_ny, entry_px, sl, tp6, False)
                        for k in (1, 2, 3)
                    ]

    u_df = pd.DataFrame(closed_units)
    if u_df.empty:
        return {"trades": 0, "net_usd": 0.0, "stress_dd": 0.0, "closed_dd": 0.0, "ns": 0.0, "calmar": 0.0, "pf": 0.0, "wr": 0.0, "pos_yrs": "0/0"}

    tr = u_df.groupby("trade_id", as_index=False).agg(net_usd=("net_usd", "sum"), exit_ts=("exit_ts", "max"))
    tr["year"] = tr["trade_id"].map(trade_year)
    gw = float(tr.loc[tr["net_usd"] > 0, "net_usd"].sum())
    gl = abs(float(tr.loc[tr["net_usd"] < 0, "net_usd"].sum()))
    pf = gw / gl if gl > 0 else 99.9
    span_yrs = max(1.0, (tr["exit_ts"].iloc[-1] - ts_ny[0]).days / 365.25)
    ns = cum_realized / abs(max_stress_dd) if max_stress_dd < 0 else 0.0
    calmar = (cum_realized / span_yrs) / abs(max_stress_dd) if max_stress_dd < 0 else 0.0
    yr_net = tr.groupby("year")["net_usd"].sum()
    return {
        "trades": len(tr),
        "net_usd": cum_realized,
        "stress_dd": max_stress_dd,
        "closed_dd": max_closed_dd,
        "ns": ns,
        "calmar": calmar,
        "pf": pf,
        "wr": 100.0 * float((tr["net_usd"] > 0).mean()),
        "pos_yrs": f"{int((yr_net > 0).sum())}/{len(yr_net)}",
    }


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)
    do_email = (args.email or not args.no_email) and not args.no_email

    OUT.mkdir(parents=True, exist_ok=True)
    run_id = begin_run(
        run_class="backtest",
        variant_slug="weekly_last_p75_5m_hp_filter_mon_thu",
        instrument="MNQ,NQ",
        hub_path=str(OUT),
        engine="5m_RTH_broker_like",
    )

    ALL_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri")
    MON_THU = ("Mon", "Thu")
    CONFIGS = [
        ("0_BASE_all", False, ALL_DAYS, lambda h: True),
        ("1_LONG_only_all_days", True, ALL_DAYS, lambda h: True),
        ("2_LONG_MonThu_all_RTH", True, MON_THU, lambda h: True),
        ("3_LONG_MonThu_skip_1030_1200", True, MON_THU, lambda h: not (10.5 <= h < 12.0)),
        ("4_LONG_MonThu_0930_1030_and_1200_1400", True, MON_THU, lambda h: (9.5 <= h < 10.5) or (12.0 <= h < 14.0)),
        ("5_LONG_MonThu_1200_1400_only", True, MON_THU, lambda h: 12.0 <= h < 14.0),
    ]

    try:
        rows: List[Dict] = []
        for sym, path, pv, tick, fee in MARKETS:
            df = load_5m_with_p75_meta(path)
            for emode in ("BASE_1_1_1_BE1R", "ALL_3_6R"):
                for cname, l_only, d_ok, h_ok in CONFIGS:
                    m = sim_filtered(df, pv, tick, fee, long_only=l_only, days_ok=d_ok, hour_ok=h_ok, exit_mode=emode)
                    rows.append({"symbol": sym, "exit_mode": emode, "filter": cname, **m})

        res = pd.DataFrame(rows)
        res.to_csv(OUT / "summary.csv", index=False)

        lines = [
            "# Weekly Last-P75 5m — LONG-Only + Mon/Thu + Session Window Test (MNQ & NQ)",
            "",
            "| Symbol | Exit Mode | Filter | Trades | Net USD | Stress DD | **N/S** | **Calmar** | **PF** | WR % | Pos Yrs |",
            "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for _, r in res.iterrows():
            lines.append(
                f"| **{r['symbol']}** | `{r['exit_mode']}` | `{r['filter']}` | {int(r['trades'])} | "
                f"${r['net_usd']:,.0f} | ${r['stress_dd']:,.0f} | **{r['ns']:.2f}** | "
                f"{r['calmar']:.2f} | {r['pf']:.2f} | {r['wr']:.1f}% | {r['pos_yrs']} |"
            )

        body = "\n".join(lines) + "\n"
        (OUT / "SUMMARY.md").write_text(body, encoding="utf-8")
        (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
        best = res.sort_values("ns", ascending=False).iloc[0]
        complete_run(
            run_id,
            net_usd=float(best["net_usd"]),
            meta={"best": f"{best['symbol']} {best['exit_mode']} {best['filter']}", "best_ns": float(best["ns"])},
        )
        if do_email:
            send_email(
                subject="potions: Weekly Last-P75 5m — LONG + Mon/Thu + Session Filter (MNQ & NQ)",
                body=body,
                to=args.to,
            )
        print(body, flush=True)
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
