"""Backtest: Weekly Last-P75 5m Range Breakout on NQ & MNQ.

Rules (strictly causal):
  - 5m RTH (09:30-16:00 NY) SuperTrend(14, 3.0) + ATR(14) + expanding P75 (min_legs=10).
  - Active range for week W = last week's (W-1) LAST P75 trigger candle [low, high].
  - Arming: price must visit inside [rng_lo, rng_hi] (low <= rng_hi and high >= rng_lo).
  - Entry: first 5m close outside the range -> market buy (close > rng_hi) or sell (close < rng_lo),
    filled at close +/- 1 tick slip (0.25). Multiple entries allowed per week.
  - SL: opposite end of the range (rng_lo for long, rng_hi for short). If stopped out on bar i,
    we can re-enter on bar i's close if it meets the entry criteria.
  - Variants:
      * 1_0_0: 1 unit, TP1 = 1R (or EOW close).
      * 1_1_1_be_tp2: 3 units (1R / 3R / EOW runner); runner SL -> BE when TP2 (3R) hits.
      * 1_1_1_be_tp1: 3 units (1R / 3R / EOW runner); remaining SL -> BE when TP1 (1R) hits.

Run:
  python3 -m live.weekly_last_p75_5m_study --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import numpy as np
import pandas as pd

from .build_ym_1m_atr_supertrend_sample import compute_supertrend
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "weekly_last_p75_5m"

MARKETS = [
    ("NQ", REPO / "live" / "state" / "_cache" / "bars" / "nq_5m.parquet", 20.0, 0.25, 2.50),
    ("MNQ", REPO / "live" / "state" / "_cache" / "bars" / "mnq_5m.parquet", 2.0, 0.25, 0.85),
    ("YM", REPO / "live" / "state" / "_cache" / "bars" / "ym_5m.parquet", 5.0, 1.0, 2.50),
    ("MYM", REPO / "live" / "state" / "_cache" / "bars" / "mym_5m.parquet", 0.50, 1.0, 0.85),
    ("MES", REPO / "live" / "state" / "_cache" / "bars" / "mes_5m_rth.parquet", 5.0, 0.25, 0.85),
    ("ES_on_MES5m", REPO / "live" / "state" / "_cache" / "bars" / "mes_5m_rth.parquet", 50.0, 0.25, 2.50),
    ("SPX500", REPO / "live" / "state" / "_cache" / "bars" / "spx500_5m_rth.parquet", 1.0, 0.25, 0.0),
]

VARIANTS = [
    ("1_0_0", False, "none"),
    ("1_1_1_be_tp2", True, "tp2"),
    ("1_1_1_be_tp1", True, "tp1"),
]


@dataclass
class OpenUnit:
    unit_id: int
    side: int  # +1 long, -1 short
    entry_ts: pd.Timestamp
    entry_px: float
    sl: float
    tp: float  # np.nan for runner
    is_runner: bool


def load_5m_rth_with_last_week_p75(path: Path, atr_len: int = 14, mult: float = 3.0, min_legs: int = 10) -> pd.DataFrame:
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

    # Map each week W -> last week's (W-1) LAST P75 trigger candle [low, high]
    weeks = list(dict.fromkeys(df["week_start"].values))
    week_last_p75: Dict[str, Tuple[float, float]] = {}
    for ws, grp in df[df["p75_trig"]].groupby("week_start"):
        last_r = grp.iloc[-1]
        week_last_p75[str(ws)] = (float(last_r["low"]), float(last_r["high"]))

    prev_week_rng: Dict[str, Tuple[float, float]] = {}
    for idx in range(1, len(weeks)):
        prev_w = weeks[idx - 1]
        if prev_w in week_last_p75:
            prev_week_rng[weeks[idx]] = week_last_p75[prev_w]

    df["rng_lo"] = df["week_start"].map(lambda w: prev_week_rng[w][0] if w in prev_week_rng else np.nan)
    df["rng_hi"] = df["week_start"].map(lambda w: prev_week_rng[w][1] if w in prev_week_rng else np.nan)
    return df


def simulate(
    df: pd.DataFrame,
    symbol: str,
    pv: float,
    tick: float,
    fee: float,
    variant: str,
    is_ladder: bool,
    be_mode: str,
) -> Dict:
    ts_arr = df["ts"].values
    hi_arr = df["high"].values
    lo_arr = df["low"].values
    cl_arr = df["close"].values
    wk_arr = df["week_start"].values
    rlo_arr = df["rng_lo"].values
    rhi_arr = df["rng_hi"].values
    n = len(df)

    # Track closed units & equity/MTM stress DD
    closed_rows: List[Dict] = []
    open_units: List[OpenUnit] = []
    cum_realized = 0.0
    peak_eq = 0.0
    max_stress_dd = 0.0
    max_closed_dd = 0.0
    peak_closed = 0.0

    armed = False
    cur_week = ""
    trade_id = 0

    for i in range(n):
        wk = wk_arr[i]
        hi = float(hi_arr[i])
        lo = float(lo_arr[i])
        cl = float(cl_arr[i])
        rlo = rlo_arr[i]
        rhi = rhi_arr[i]
        is_last_bar_of_week = (i == n - 1) or (wk_arr[i + 1] != wk)

        if wk != cur_week:
            cur_week = wk
            armed = False

        # 1. Mark-to-market adverse intrabar stress check for open units
        if open_units:
            adverse_u = 0.0
            for u in open_units:
                adv_px = max(lo, u.sl) if u.side == 1 else min(hi, u.sl)
                adverse_u += (adv_px - u.entry_px) * u.side * pv - fee
            mtm_eq = cum_realized + adverse_u
            if mtm_eq - peak_eq < max_stress_dd:
                max_stress_dd = mtm_eq - peak_eq

        # 2. Evaluate SL / TP on open units (adverse-first: SL before TP on same bar)
        if open_units:
            surviving: List[OpenUnit] = []
            tp1_hit = False
            tp2_hit = False
            for u in open_units:
                sl_hit = (lo <= u.sl) if u.side == 1 else (hi >= u.sl)
                tp_hit = (not np.isnan(u.tp)) and ((hi >= u.tp) if u.side == 1 else (lo <= u.tp))
                if sl_hit:
                    exit_px = u.sl - tick * u.side
                    net = (exit_px - u.entry_px) * u.side * pv - fee
                    cum_realized += net
                    closed_rows.append(
                        {
                            "trade_id": u.unit_id,
                            "side": "LONG" if u.side == 1 else "SHORT",
                            "entry_ts": u.entry_ts,
                            "exit_ts": ts_arr[i],
                            "entry_px": u.entry_px,
                            "exit_px": exit_px,
                            "reason": "SL" if abs(u.sl - u.entry_px) > 1e-9 else "BE",
                            "net_usd": net,
                        }
                    )
                elif tp_hit:
                    exit_px = u.tp
                    net = (exit_px - u.entry_px) * u.side * pv - fee
                    cum_realized += net
                    if not u.is_runner:
                        # Identify TP1 vs TP2 by distance
                        if abs(u.tp - u.entry_px) <= abs(u.entry_px - (rlo if u.side == 1 else rhi)) * 1.5:
                            tp1_hit = True
                        else:
                            tp2_hit = True
                    closed_rows.append(
                        {
                            "trade_id": u.unit_id,
                            "side": "LONG" if u.side == 1 else "SHORT",
                            "entry_ts": u.entry_ts,
                            "exit_ts": ts_arr[i],
                            "entry_px": u.entry_px,
                            "exit_px": exit_px,
                            "reason": "TP",
                            "net_usd": net,
                        }
                    )
                else:
                    surviving.append(u)

            # Move SL to BE if triggered
            if surviving:
                if be_mode == "tp1" and tp1_hit:
                    for u in surviving:
                        u.sl = u.entry_px
                elif be_mode == "tp2" and tp2_hit:
                    for u in surviving:
                        if u.is_runner:
                            u.sl = u.entry_px
            open_units = surviving

            if cum_realized > peak_closed:
                peak_closed = cum_realized
            if cum_realized - peak_closed < max_closed_dd:
                max_closed_dd = cum_realized - peak_closed
            if cum_realized > peak_eq:
                peak_eq = cum_realized

        # 3. End-of-week flatten
        if is_last_bar_of_week and open_units:
            for u in open_units:
                exit_px = cl - tick * u.side
                net = (exit_px - u.entry_px) * u.side * pv - fee
                cum_realized += net
                closed_rows.append(
                    {
                        "trade_id": u.unit_id,
                        "side": "LONG" if u.side == 1 else "SHORT",
                        "entry_ts": u.entry_ts,
                        "exit_ts": ts_arr[i],
                        "entry_px": u.entry_px,
                        "exit_px": exit_px,
                        "reason": "EOW",
                        "net_usd": net,
                    }
                )
            open_units = []
            if cum_realized > peak_closed:
                peak_closed = cum_realized
            if cum_realized - peak_closed < max_closed_dd:
                max_closed_dd = cum_realized - peak_closed
            if cum_realized > peak_eq:
                peak_eq = cum_realized
            continue

        # 4. Arming & Entry (only if flat and valid range and not last bar of week)
        if np.isnan(rlo) or np.isnan(rhi) or rhi <= rlo:
            continue

        # Did price touch/visit inside the range on this bar?
        if lo <= rhi and hi >= rlo:
            armed = True

        # Entry on close outside range when armed & flat
        if armed and not open_units:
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
                armed = False
                if not is_ladder:
                    open_units.append(
                        OpenUnit(trade_id, side, ts_arr[i], entry_px, sl, entry_px + side * R, False)
                    )
                else:
                    open_units.append(
                        OpenUnit(trade_id, side, ts_arr[i], entry_px, sl, entry_px + side * 1.0 * R, False)
                    )
                    open_units.append(
                        OpenUnit(trade_id, side, ts_arr[i], entry_px, sl, entry_px + side * 3.0 * R, False)
                    )
                    open_units.append(
                        OpenUnit(trade_id, side, ts_arr[i], entry_px, sl, np.nan, True)
                    )

    u_df = pd.DataFrame(closed_rows)
    if u_df.empty:
        return {"symbol": symbol, "variant": variant, "trades": 0, "units": 0, "net_usd": 0.0, "stress_dd": 0.0, "closed_dd": 0.0, "ns": 0.0, "calmar": 0.0, "pf": 0.0, "wr": 0.0, "pos_yrs": "0/0"}

    tr_df = (
        u_df.groupby("trade_id", as_index=False)
        .agg(
            side=("side", "first"),
            entry_ts=("entry_ts", "first"),
            exit_ts=("exit_ts", "max"),
            entry_px=("entry_px", "first"),
            exit_px=("exit_px", "mean"),
            net_usd=("net_usd", "sum"),
        )
        .sort_values("trade_id")
    )
    tr_df["year"] = pd.to_datetime(tr_df["entry_ts"]).dt.year
    tr_df["win"] = tr_df["net_usd"] > 0

    gw = float(tr_df.loc[tr_df["net_usd"] > 0, "net_usd"].sum())
    gl = abs(float(tr_df.loc[tr_df["net_usd"] < 0, "net_usd"].sum()))
    pf = gw / gl if gl > 0 else 99.9

    t0 = pd.to_datetime(tr_df["entry_ts"].iloc[0])
    t1 = pd.to_datetime(tr_df["exit_ts"].iloc[-1])
    span_yrs = max(1.0, (t1 - t0).days / 365.25)
    ns = cum_realized / abs(max_stress_dd) if max_stress_dd < 0 else 0.0
    calmar = (cum_realized / span_yrs) / abs(max_stress_dd) if max_stress_dd < 0 else 0.0

    yr_df = (
        tr_df.groupby("year", as_index=False)
        .agg(trades=("net_usd", "count"), net_usd=("net_usd", "sum"), wr=("win", lambda s: 100.0 * s.mean()))
    )
    pos_y = int((yr_df["net_usd"] > 0).sum())
    tot_y = len(yr_df)

    sub = OUT / f"{symbol.lower()}_{variant}"
    sub.mkdir(parents=True, exist_ok=True)
    tr_df.to_csv(sub / "trades.csv", index=False)
    yr_df.to_csv(sub / "yearly.csv", index=False)

    return {
        "symbol": symbol,
        "variant": variant,
        "trades": len(tr_df),
        "units": len(u_df),
        "net_usd": cum_realized,
        "stress_dd": max_stress_dd,
        "closed_dd": max_closed_dd,
        "ns": ns,
        "calmar": calmar,
        "pf": pf,
        "wr": 100.0 * float(tr_df["win"].mean()),
        "pos_yrs": f"{pos_y}/{tot_y}",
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
        variant_slug="weekly_last_p75_5m_nq_mnq",
        instrument="NQ,MNQ",
        hub_path=str(OUT),
        engine="5m_RTH_broker_like",
    )
    try:
        rows: List[Dict] = []
        for sym, path, pv, tick, fee in MARKETS:
            df = load_5m_rth_with_last_week_p75(path)
            for vname, is_lad, be_mode in VARIANTS:
                rows.append(simulate(df, sym, pv, tick, fee, vname, is_lad, be_mode))
            print(f"Finished {sym}", flush=True)

        res_df = pd.DataFrame(rows).sort_values("ns", ascending=False).reset_index(drop=True)
        res_df.to_csv(OUT / "summary.csv", index=False)

        lines = [
            "# Weekly Last-P75 5m Range Breakout — NQ & MNQ Results",
            "",
            "Rules: 5m RTH (`09:30–16:00 NY`), range = last week's last causal P75 trigger candle `[low, high]`, "
            "must visit inside range to arm, market entry on first close outside (`±1 tick` slip + fee), "
            "SL = opposite end of range (re-entry allowed on same bar if stopped out and closes outside), "
            "multiple entries allowed, EOW flatten.",
            "",
            "| Symbol | Variant | Trades | Units | Net USD | Stress DD | Closed DD | **N/S** | **Calmar** | **PF** | Trade WR | Pos Yrs |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for _, r in res_df.iterrows():
            lines.append(
                f"| **{r['symbol']}** | `{r['variant']}` | {int(r['trades'])} | {int(r['units'])} | "
                f"${r['net_usd']:,.0f} | ${r['stress_dd']:,.0f} | ${r['closed_dd']:,.0f} | "
                f"**{r['ns']:.2f}** | {r['calmar']:.2f} | {r['pf']:.2f} | {r['wr']:.1f}% | {r['pos_yrs']} |"
            )

        body = "\n".join(lines) + "\n"
        (OUT / "SUMMARY.md").write_text(body, encoding="utf-8")
        (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
        (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "rows": rows}, indent=2), encoding="utf-8")

        top = res_df.iloc[0]
        complete_run(
            run_id,
            net_usd=float(top["net_usd"]),
            meta={"top_symbol": top["symbol"], "top_variant": top["variant"], "top_ns": float(top["ns"])},
        )
        if do_email:
            rid = send_email(
                subject="potions: Weekly Last-P75 5m Range Breakout — NQ & MNQ",
                body=body,
                to=args.to,
            )
            print(f"Sent email -> {rid}", flush=True)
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
