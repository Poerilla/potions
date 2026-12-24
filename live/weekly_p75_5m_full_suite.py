"""Full Broker-Like Suite for Weekly 5m P75 Range Breakout:
  - Both sources: ``prev_week_last`` (prior week's last P75 candle) &
    ``curr_week_first`` (current week's first P75 candle)
  - Full Engine + PaperBroker verification via ``WeeklyP755mStrategy`` across
    NQ, MNQ, YM, MYM, MES, ES (on MES 5m), and SPX500
  - Complete deep-check, trade-cap sweep (1..4, unlimited), 3/4/6/10 P75-ATR & kR
    exit study, and causal HP filter profile for ``curr_week_first`` (MNQ & NQ)
  - Best-of-the-Basket ranking across all 7 markets × both sources
  - All NQ ``ALL_3_6R`` traded-week charts + 50 random charts (stratified across
    years & months) emailed in 5 batches of 10 PNGs (no zips)

Run:
  python3 -m live.weekly_p75_5m_full_suite --email
"""

from __future__ import annotations

import argparse
import json
import shutil
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
import numpy as np
import pandas as pd

from .build_ym_1m_atr_supertrend_sample import compute_supertrend
from .engine import Engine
from .models import Bar, StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import Bar as AuditBar, audit_units, units_from_live_fills
from .run_ledger import begin_run, complete_run, fail_run
from .spread_model import SpreadModel
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider
from .weekly_last_p75_5m_deepcheck_hp import OpenUnit, bucket_stats

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "weekly_p75_5m_broker"

BASKET = [
    ("NQ", "NQ", REPO / "live" / "state" / "_cache" / "bars" / "nq_5m.parquet", 20.0, 0.25, 2.50),
    ("MNQ", "MNQ", REPO / "live" / "state" / "_cache" / "bars" / "mnq_5m.parquet", 2.0, 0.25, 0.85),
    ("YM", "YM", REPO / "live" / "state" / "_cache" / "bars" / "ym_5m.parquet", 5.0, 1.0, 2.50),
    ("MYM", "MYM", REPO / "live" / "state" / "_cache" / "bars" / "mym_5m.parquet", 0.50, 1.0, 0.85),
    ("MES", "MES", REPO / "live" / "state" / "_cache" / "bars" / "mes_5m_rth.parquet", 5.0, 0.25, 0.85),
    ("ES_on_MES5m", "ES", REPO / "live" / "state" / "_cache" / "bars" / "mes_5m_rth.parquet", 50.0, 0.25, 2.50),
    ("SPX500", "SPX500", REPO / "live" / "state" / "_cache" / "bars" / "spx500_5m_rth.parquet", 1.0, 0.25, 0.0),
]


def load_5m_rth(path: Path, atr_len: int = 14, mult: float = 3.0, min_legs: int = 10) -> pd.DataFrame:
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
    df["week_start"] = (
        df["ts"].dt.tz_localize(None) - pd.to_timedelta(df["ts"].dt.weekday, unit="D")
    ).dt.strftime("%Y-%m-%d")

    # prev_week_last mapping
    weeks = list(dict.fromkeys(df["week_start"].values))
    wk_last: Dict[str, Tuple[float, float, float, int]] = {}
    for ws, grp in df[df["p75_trig"]].groupby("week_start"):
        r = grp.iloc[-1]
        wk_last[str(ws)] = (float(r["low"]), float(r["high"]), float(r["atr"]), int(r["st_dir"]))
    prev_map: Dict[str, Tuple[float, float, float, int]] = {}
    for idx in range(1, len(weeks)):
        if weeks[idx - 1] in wk_last:
            prev_map[weeks[idx]] = wk_last[weeks[idx - 1]]

    df["prev_lo"] = df["week_start"].map(lambda w: prev_map[w][0] if w in prev_map else np.nan)
    df["prev_hi"] = df["week_start"].map(lambda w: prev_map[w][1] if w in prev_map else np.nan)
    df["prev_atr"] = df["week_start"].map(lambda w: prev_map[w][2] if w in prev_map else np.nan)
    df["prev_dir"] = df["week_start"].map(lambda w: prev_map[w][3] if w in prev_map else 0)

    # curr_week_first causal arrays (active ONLY strictly AFTER the first P75 trigger bar of the week)
    cf_lo = np.full(n, np.nan)
    cf_hi = np.full(n, np.nan)
    cf_atr = np.full(n, np.nan)
    cf_dir = np.zeros(n, dtype=int)
    cur_w = ""
    got = False
    clo = chi = catr = np.nan
    cdir = 0
    wk_arr = df["week_start"].values
    for i in range(n):
        if wk_arr[i] != cur_w:
            cur_w = wk_arr[i]
            got = False
            clo = chi = catr = np.nan
            cdir = 0
        if got:
            cf_lo[i] = clo
            cf_hi[i] = chi
            cf_atr[i] = catr
            cf_dir[i] = cdir
        elif p75_trig[i] and hi_arr[i] > lo_arr[i] and not np.isnan(atr_arr[i]):
            got = True
            clo = float(lo_arr[i])
            chi = float(hi_arr[i])
            catr = float(atr_arr[i])
            cdir = int(st_dir_arr[i]) if not np.isnan(st_dir_arr[i]) else 0

    df["curr_lo"] = cf_lo
    df["curr_hi"] = cf_hi
    df["curr_atr"] = cf_atr
    df["curr_dir"] = cf_dir
    return df


def sim_fast_broker_like(
    df: pd.DataFrame,
    pv: float,
    tick: float,
    fee: float,
    *,
    source: str,  # "prev_week_last" | "curr_week_first"
    exit_mode: str,  # "BASE_1_1_1_BE1R" | "ALL_3_6R" | "ALL_3_ATR" | "RUNNER_CAP_ATR" | "ALL_3_R"
    target_mult: float = 6.0,
    long_only: bool = False,
    days_ok: Sequence[str] = ("Mon", "Tue", "Wed", "Thu", "Fri"),
    skip_1030_1200: bool = False,
    only_1200_1400: bool = False,
    max_trades_per_week: Optional[int] = None,
) -> Tuple[Dict, pd.DataFrame]:
    """Broker-like next-bar-open market fill (matching Engine+PaperBroker live_after_ts)
    with 1 tick slip per side, adverse-first intrabar stop/TP evaluation, and intrabar MTM stress DD."""
    ts_ny = df["ts"].tolist()
    op_arr = df["open"].values
    hi_arr = df["high"].values
    lo_arr = df["low"].values
    cl_arr = df["close"].values
    wk_arr = df["week_start"].values
    rlo_arr = df["prev_lo"].values if source == "prev_week_last" else df["curr_lo"].values
    rhi_arr = df["prev_hi"].values if source == "prev_week_last" else df["curr_hi"].values
    patr_arr = df["prev_atr"].values if source == "prev_week_last" else df["curr_atr"].values
    pdir_arr = df["prev_dir"].values if source == "prev_week_last" else df["curr_dir"].values
    n = len(df)
    days_set = set(days_ok)

    closed_units: List[Dict] = []
    trade_meta: Dict[int, Dict] = {}
    open_units: List[OpenUnit] = []
    pending_entry: Optional[Tuple[int, float, float, int, pd.Timestamp, str, float]] = None
    cum_realized = 0.0
    peak_eq = 0.0
    max_stress_dd = 0.0
    peak_closed = 0.0
    max_closed_dd = 0.0

    armed = False
    cur_week = ""
    wk_trades = 0
    trade_id = 0
    active_mfe: Dict[int, float] = {}

    for i in range(n):
        wk = wk_arr[i]
        op = float(op_arr[i])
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
            pending_entry = None

        # 0. Fill pending market entry at bar open ± 1 tick slip (strict next-bar open causality!)
        if pending_entry is not None and not is_last:
            p_side, p_sl, p_patr, p_pdir, _, p_wk, p_rngw = pending_entry
            pending_entry = None
            if p_wk == wk:
                ep = op + tick * p_side
                R = (ep - p_sl) * p_side
                if R > 0:
                    trade_id += 1
                    wk_trades += 1
                    active_mfe[trade_id] = 0.0
                    t_ny = ts_ny[i]
                    trade_meta[trade_id] = {
                        "trade_id": trade_id,
                        "week_start": wk,
                        "wk_trade_num": wk_trades,
                        "side": "LONG" if p_side == 1 else "SHORT",
                        "p75_aligned": int(p_side == p_pdir),
                        "entry_ts": t_ny,
                        "year": t_ny.year,
                        "dow": t_ny.day_name()[:3],
                        "hour": t_ny.hour + t_ny.minute / 60.0,
                        "entry_px": ep,
                        "sl": p_sl,
                        "R": R,
                        "p75_atr": p_patr,
                        "rng_width_atr": p_rngw,
                    }
                    if exit_mode == "BASE_1_1_1_BE1R":
                        open_units = [
                            OpenUnit(trade_id, 1, p_side, t_ny, ep, p_sl, ep + p_side * 1.0 * R, False),
                            OpenUnit(trade_id, 2, p_side, t_ny, ep, p_sl, ep + p_side * 3.0 * R, False),
                            OpenUnit(trade_id, 3, p_side, t_ny, ep, p_sl, np.nan, True),
                        ]
                    elif exit_mode == "ALL_3_6R":
                        tp6 = ep + p_side * 6.0 * R
                        open_units = [OpenUnit(trade_id, k, p_side, t_ny, ep, p_sl, tp6, False) for k in (1, 2, 3)]
                    elif exit_mode == "ALL_3_R":
                        tpr = ep + p_side * target_mult * R
                        open_units = [OpenUnit(trade_id, k, p_side, t_ny, ep, p_sl, tpr, False) for k in (1, 2, 3)]
                    elif exit_mode == "ALL_3_ATR":
                        tpa = ep + p_side * target_mult * p_patr
                        open_units = [OpenUnit(trade_id, k, p_side, t_ny, ep, p_sl, tpa, False) for k in (1, 2, 3)]
                    elif exit_mode == "RUNNER_CAP_ATR":
                        tpa = ep + p_side * target_mult * p_patr
                        open_units = [
                            OpenUnit(trade_id, 1, p_side, t_ny, ep, p_sl, ep + p_side * 1.0 * R, False),
                            OpenUnit(trade_id, 2, p_side, t_ny, ep, p_sl, ep + p_side * 3.0 * R, False),
                            OpenUnit(trade_id, 3, p_side, t_ny, ep, p_sl, tpa, True),
                        ]

        # 1. Manage open units + intrabar MTM stress DD
        if open_units:
            tid0 = open_units[0].trade_id
            fav = (hi - open_units[0].entry_px) if open_units[0].side == 1 else (open_units[0].entry_px - lo)
            if fav > active_mfe.get(tid0, 0.0):
                active_mfe[tid0] = fav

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
                    closed_units.append({"trade_id": u.trade_id, "exit_ts": ts_ny[i], "exit_px": exit_px, "net_usd": net})
                elif tp_hit:
                    exit_px = u.tp
                    net = (exit_px - u.entry_px) * u.side * pv - fee
                    cum_realized += net
                    if u.unit_idx == 1:
                        tp1_hit = True
                    closed_units.append({"trade_id": u.trade_id, "exit_ts": ts_ny[i], "exit_px": exit_px, "net_usd": net})
                else:
                    surviving.append(u)

            if surviving and exit_mode in ("BASE_1_1_1_BE1R", "RUNNER_CAP_ATR") and tp1_hit:
                for u in surviving:
                    u.sl = u.entry_px
            open_units = surviving

            if cum_realized > peak_closed:
                peak_closed = cum_realized
            if cum_realized - peak_closed < max_closed_dd:
                max_closed_dd = cum_realized - peak_closed
            if cum_realized > peak_eq:
                peak_eq = cum_realized

        # 2. EOW flatten
        if is_last:
            pending_entry = None
            if open_units:
                for u in open_units:
                    exit_px = cl - tick * u.side
                    net = (exit_px - u.entry_px) * u.side * pv - fee
                    cum_realized += net
                    closed_units.append({"trade_id": u.trade_id, "exit_ts": ts_ny[i], "exit_px": exit_px, "net_usd": net})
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

        can_enter = armed and (not open_units) and (pending_entry is None) and (max_trades_per_week is None or wk_trades < max_trades_per_week)
        if can_enter:
            if cl > rhi:
                side = 1
                sl = rlo
            elif cl < rlo:
                side = -1
                sl = rhi
            else:
                side = 0
                sl = 0.0
            if side != 0:
                armed = False
                t_ny = ts_ny[i]
                dow = t_ny.day_name()[:3]
                hr = t_ny.hour + t_ny.minute / 60.0
                if long_only and side != 1:
                    continue
                if dow not in days_set:
                    continue
                if skip_1030_1200 and (10.5 <= hr < 12.0):
                    continue
                if only_1200_1400 and not (12.0 <= hr < 14.0):
                    continue
                pending_entry = (side, sl, patr, pdir, t_ny, wk, (rhi - rlo) / patr)

    u_df = pd.DataFrame(closed_units)
    if u_df.empty:
        return {"trades": 0, "net_usd": 0.0, "stress_dd": 0.0, "closed_dd": 0.0, "ns": 0.0, "calmar": 0.0, "pf": 0.0, "wr": 0.0, "pos_yrs": "0/0"}, pd.DataFrame()

    tr = u_df.groupby("trade_id", as_index=False).agg(
        net_usd=("net_usd", "sum"),
        exit_ts=("exit_ts", "max"),
        exit_px=("exit_px", "mean"),
    )
    meta_df = pd.DataFrame(list(trade_meta.values()))
    tr = meta_df.merge(tr, on="trade_id", how="inner").sort_values("trade_id").reset_index(drop=True)
    tr["mfe_pts"] = tr["trade_id"].map(lambda k: active_mfe.get(k, 0.0))
    tr["mfe_atr"] = tr["mfe_pts"] / tr["p75_atr"]
    tr["win"] = tr["net_usd"] > 0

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
        "wr": 100.0 * float(tr["win"].mean()),
        "pos_yrs": f"{int((yr_net > 0).sum())}/{len(yr_net)}",
    }, tr


def run_engine_verification(
    sym_label: str,
    audit_inst: str,
    path: Path,
    tick: float,
    fee: float,
    source: str,
    exit_mode: str,
    long_only: bool,
    df_rth: pd.DataFrame,
) -> Dict:
    """True Engine + PaperBroker + WeeklyP755mStrategy replay verification."""
    sid = f"{sym_label.lower()}_{source}_{exit_mode}_{'long' if long_only else 'both'}"
    state_root = OUT / "engine_states" / sid
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)

    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="weekly_p75_5m",
        version="v1",
        instrument=audit_inst,
        broker_instrument=audit_inst,
        account_mode="paper",
        enabled=True,
        timeframes="5m",
        max_contracts=3,
        max_open_orders=12,
        config_json=json.dumps(
            {
                "timeframe": "5m",
                "range_source": source,
                "long_only": long_only,
                "exit_mode": exit_mode,
                "qty": 3,
            },
            sort_keys=True,
        ),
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
        tick_size={audit_inst: tick},
        notification_sink=NullNotificationSink(),
        verification_provider=QuietPaperVerificationProvider(),
        emit_order_alerts=False,
        broker_log_events=False,
        broker_persist_modifications=False,
    )

    bars: List[Bar] = []
    abars: List[AuditBar] = []
    for row in df_rth.itertuples(index=False):
        ts_iso = row.ts.isoformat()
        bars.append(
            Bar(
                instrument=audit_inst,
                timeframe="5m",
                ts=ts_iso,
                open=float(row.open),
                high=float(row.high),
                low=float(row.low),
                close=float(row.close),
                volume=float(row.volume),
                complete=True,
                source=str(path),
            )
        )
        abars.append(AuditBar(ts=ts_iso, open=float(row.open), high=float(row.high), low=float(row.low), close=float(row.close)))

    for b in bars:
        engine.process_bar(b)
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    store.flush_tables()

    fills_path = state_root / "fills.csv"
    units = units_from_live_fills(fills_path, sid)
    audit = audit_units(
        name=sid,
        slug=sid,
        source=fills_path,
        bar_source=path,
        bars=abars,
        units=units,
        instrument=audit_inst,
        notes=f"Engine+PaperBroker weekly_p75_5m {source} {exit_mode}",
        output_root=OUT / "engine_audits" / sid,
        fee_per_unit=fee,
    )
    stress = float(audit.intrabar_mtm_dd_usd)
    ns = float(audit.net_usd) / abs(stress) if stress else 0.0
    wr = 100.0 * audit.win_units / audit.units if audit.units else 0.0
    return {
        "strategy_id": sid,
        "symbol": sym_label,
        "source": source,
        "exit_mode": exit_mode,
        "long_only": long_only,
        "trades": int(audit.trades),
        "units": int(audit.units),
        "net_usd": float(audit.net_usd),
        "stress_dd": stress,
        "closed_dd": float(audit.close_mtm_dd_usd),
        "ns": ns,
        "unit_wr": wr,
    }


def render_nq_all_3_6r_charts(df_nq: pd.DataFrame, tr_nq: pd.DataFrame, email: bool, to: str) -> int:
    charts_dir = OUT / "nq_all_3_6r_charts"
    charts_dir.mkdir(parents=True, exist_ok=True)
    for old in charts_dir.glob("*.png"):
        old.unlink()

    weeks = sorted(tr_nq["week_start"].unique())
    manifest = []
    for idx, ws in enumerate(weeks, start=1):
        wdf = df_nq[df_nq["week_start"] == ws].reset_index(drop=True)
        if wdf.empty or wdf["prev_lo"].isna().all():
            continue
        wtr = tr_nq[tr_nq["week_start"] == ws]
        rlo = float(wdf["prev_lo"].dropna().iloc[0])
        rhi = float(wdf["prev_hi"].dropna().iloc[0])
        x = np.arange(len(wdf))

        fig, (ax, axv) = plt.subplots(2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4.2, 1.0]})
        ax.axhspan(rlo, rhi, color="#f5b041", alpha=0.25, zorder=1, label=f"Prev-Week Last P75 [{rlo:.2f}, {rhi:.2f}]")
        ax.axhline(rhi, color="#d35400", lw=1.2, ls="--", alpha=0.85, zorder=2)
        ax.axhline(rlo, color="#d35400", lw=1.2, ls="--", alpha=0.85, zorder=2)

        op = wdf["open"].values
        hi = wdf["high"].values
        lo = wdf["low"].values
        cl = wdf["close"].values
        for i in range(len(wdf)):
            up = cl[i] >= op[i]
            col = "#009c5b" if up else "#d62728"
            ax.plot([i, i], [lo[i], hi[i]], color=col, lw=0.7, zorder=3)
            ax.add_patch(Rectangle((i - 0.32, min(op[i], cl[i])), 0.64, max(abs(cl[i] - op[i]), 0.25), facecolor=col, edgecolor=col, lw=0.4, zorder=4))

        ts_idx = pd.to_datetime(wdf["ts"]).dt.tz_localize(None).values
        lbl_tp = False
        for _, tr in wtr.iterrows():
            ets = pd.Timestamp(tr["entry_ts"]).tz_convert("America/New_York").tz_localize(None).to_datetime64()
            xts = pd.Timestamp(tr["exit_ts"]).tz_convert("America/New_York").tz_localize(None).to_datetime64()
            ie = min(max(int(np.searchsorted(ts_idx, ets)), 0), len(wdf) - 1)
            ix = min(max(int(np.searchsorted(ts_idx, xts)), 0), len(wdf) - 1)
            ep = float(tr["entry_px"])
            xp = float(tr["exit_px"])
            net = float(tr["net_usd"])
            tp6 = ep + 6.0 * float(tr["R"])
            col = "#009c5b" if net >= 0 else "#d62728"
            ax.plot([ie, max(ix, min(ie + 8, len(wdf) - 1))], [tp6, tp6], color="#0b5345", lw=1.2, ls="--", alpha=0.9, zorder=5, label="TP (6R)" if not lbl_tp else None)
            lbl_tp = True
            ax.scatter([ie], [ep], marker="^", s=95, color="#1f77b4", zorder=6)
            ax.scatter([ix], [xp], marker="x", s=80, color=col, lw=1.8, zorder=6)
            ax.plot([ie, ix], [ep, xp], color=col, lw=1.1, ls=":", alpha=0.8, zorder=5)

        dates = wdf["ts"].dt.strftime("%a %m-%d").values
        day_starts = [0] + [i for i in range(1, len(wdf)) if dates[i] != dates[i - 1]]
        for ds in day_starts[1:]:
            ax.axvline(ds - 0.5, color="#999999", lw=0.8, ls=":", alpha=0.6)
            axv.axvline(ds - 0.5, color="#999999", lw=0.8, ls=":", alpha=0.6)

        axv.bar(x, wdf["volume"].values, width=0.65, color="#7f8c8d", alpha=0.55)
        axv.set_xticks(day_starts)
        axv.set_xticklabels([dates[i] for i in day_starts], fontsize=10)
        axv.set_ylabel("Volume")
        axv.grid(True, alpha=0.2)

        wk_net = float(wtr["net_usd"].sum())
        ax.set_title(
            f"NQ 5m RTH — Week of {ws} | LONG ALL_3_6R | Trades: {len(wtr)} | Week Net: ${wk_net:,.0f}",
            fontsize=13,
            fontweight="bold",
        )
        ax.set_ylabel("Price")
        ax.grid(True, alpha=0.2)
        ax.legend(loc="upper left", fontsize=9)
        ax.set_xlim(-1, len(wdf) + 1)
        fig.tight_layout()

        png = charts_dir / f"{idx:03d}_nq_week_{ws}.png"
        fig.savefig(png, dpi=105)
        plt.close(fig)
        manifest.append(
            {
                "rank": idx,
                "week_start": ws,
                "year": int(ws[:4]),
                "month": int(ws[5:7]),
                "trades": len(wtr),
                "week_net_usd": round(wk_net, 2),
                "file": png.name,
            }
        )
        if idx % 100 == 0:
            print(f"Rendered NQ ALL_3_6R charts: {idx}/{len(weeks)}", flush=True)

    mdf = pd.DataFrame(manifest)
    mdf.to_csv(charts_dir / "chart_manifest.csv", index=False)
    idx_lines = [f"# NQ 5m LONG ALL_3_6R Traded-Week Charts ({len(mdf)} weeks)", ""]
    for _, m in mdf.iterrows():
        idx_lines.append(f"- `{m['file']}` — {m['week_start']} | {int(m['trades'])} trades | `${m['week_net_usd']:,.0f}`")
    (charts_dir / "INDEX.md").write_text("\n".join(idx_lines) + "\n", encoding="utf-8")

    # Sample 50 random charts stratified across different years & months
    if email and len(mdf) > 0:
        rng = np.random.default_rng(42)
        chosen: List[str] = []
        # Round-robin pick 1 random chart from each year-month group until 50
        ym_groups = [g["file"].tolist() for _, g in mdf.groupby(["year", "month"])]
        order = rng.permutation(len(ym_groups))
        for g_idx in order:
            if len(chosen) >= 50:
                break
            g_files = ym_groups[g_idx]
            chosen.append(str(rng.choice(g_files)))
        chosen = sorted(chosen)
        batch_sz = 10
        n_b = (len(chosen) + batch_sz - 1) // batch_sz
        for b in range(n_b):
            chunk = chosen[b * batch_sz : (b + 1) * batch_sz]
            send_email(
                subject=f"potions charts: NQ ALL_3_6R Random Stratified Sample (Batch {b+1}/{n_b}, {len(chunk)} PNGs)",
                body=(
                    f"NQ 5m LONG ALL_3_6R traded-week charts (prev_week_last P75 range + dashed 6R TP).\n"
                    f"Random sample of 50 charts stratified across different years & months — Batch {b+1}/{n_b} ({len(chunk)} PNGs, no zips).\n"
                    f"All {len(mdf)} charts saved in: {charts_dir}\n"
                ),
                to=to,
                attachments=[str(charts_dir / f) for f in chunk],
            )
            print(f"Sent NQ ALL_3_6R batch {b+1}/{n_b} ({len(chunk)} PNGs)", flush=True)
    return len(mdf)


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
        variant_slug="weekly_p75_5m_full_basket_both_sources",
        instrument="NQ,MNQ,YM,MYM,MES,ES,SPX500",
        hub_path=str(OUT),
        engine="Engine+PaperBroker(weekly_p75_5m)",
    )
    try:
        loaded: Dict[str, pd.DataFrame] = {}
        for sym, _, path, _, _, _ in BASKET:
            loaded[sym] = load_5m_rth(path)
        print("Loaded all 7 5m RTH markets", flush=True)

        # 1. Full cross-market basket sweep (both sources × key configs)
        basket_rows: List[Dict] = []
        nq_long_6r_trades = pd.DataFrame()
        for sym, _, _, pv, tick, fee in BASKET:
            df = loaded[sym]
            for src in ("prev_week_last", "curr_week_first"):
                for cname, emode, l_only, d_ok, skip_m in (
                    ("BASE_both", "BASE_1_1_1_BE1R", False, ("Mon", "Tue", "Wed", "Thu", "Fri"), False),
                    ("BASE_long", "BASE_1_1_1_BE1R", True, ("Mon", "Tue", "Wed", "Thu", "Fri"), False),
                    ("ALL_3_6R_both", "ALL_3_6R", False, ("Mon", "Tue", "Wed", "Thu", "Fri"), False),
                    ("ALL_3_6R_long", "ALL_3_6R", True, ("Mon", "Tue", "Wed", "Thu", "Fri"), False),
                    ("ALL_3_6R_long_skip1030", "ALL_3_6R", True, ("Mon", "Tue", "Wed", "Thu", "Fri"), True),
                    ("ALL_3_6R_long_MonThu", "ALL_3_6R", True, ("Mon", "Thu"), True),
                ):
                    m, tr = sim_fast_broker_like(
                        df, pv, tick, fee,
                        source=src, exit_mode=emode, long_only=l_only, days_ok=d_ok, skip_1030_1200=skip_m,
                    )
                    basket_rows.append({"symbol": sym, "source": src, "config": cname, **m})
                    if sym == "NQ" and src == "prev_week_last" and cname == "ALL_3_6R_long":
                        nq_long_6r_trades = tr
        basket_df = pd.DataFrame(basket_rows).sort_values("ns", ascending=False).reset_index(drop=True)
        basket_df.to_csv(OUT / "basket_summary.csv", index=False)
        print("Finished basket sweep (84 configs)", flush=True)

        # 2. Complete curr_week_first Deep-Check + Caps (1..4) + P75-ATR Exits + HP Profile (MNQ & NQ)
        cwf_cap_rows: List[Dict] = []
        cwf_exit_rows: List[Dict] = []
        cwf_hp_lines: List[str] = []
        for sym, _, _, pv, tick, fee in BASKET[:2]:  # NQ, MNQ
            df = loaded[sym]
            base_tr = pd.DataFrame()
            for cap in (1, 2, 3, 4, None):
                m, tr = sim_fast_broker_like(df, pv, tick, fee, source="curr_week_first", exit_mode="BASE_1_1_1_BE1R", max_trades_per_week=cap)
                cwf_cap_rows.append({"symbol": sym, "cap": "unlimited" if cap is None else str(cap), **m})
                if cap is None:
                    base_tr = tr
            m0, _ = sim_fast_broker_like(df, pv, tick, fee, source="curr_week_first", exit_mode="BASE_1_1_1_BE1R")
            cwf_exit_rows.append({"symbol": sym, "exit_rule": "BASE (1R/3R/EOW, BE@1R)", **m0})
            for k in (3, 4, 6, 10):
                m1, _ = sim_fast_broker_like(df, pv, tick, fee, source="curr_week_first", exit_mode="ALL_3_ATR", target_mult=float(k))
                cwf_exit_rows.append({"symbol": sym, "exit_rule": f"ALL 3 @ {k}x P75_ATR", **m1})
            for k in (3, 4, 6, 10):
                m2, _ = sim_fast_broker_like(df, pv, tick, fee, source="curr_week_first", exit_mode="ALL_3_R", target_mult=float(k))
                cwf_exit_rows.append({"symbol": sym, "exit_rule": f"ALL 3 @ {k}R", **m2})

            if not base_tr.empty:
                base_tr["session"] = pd.cut(base_tr["hour"], bins=[9.0, 10.5, 12.0, 14.0, 16.5], labels=["09:30-10:30", "10:30-12:00", "12:00-14:00", "14:00-16:00"])
                cwf_hp_lines.append(f"### curr_week_first — {sym} HP Profile ({len(base_tr)} trades)\n")
                for ttl, col in (("Side", "side"), ("Day of Week", "dow"), ("Session (NY)", "session")):
                    bs = bucket_stats(base_tr, col)
                    cwf_hp_lines.append(f"**{ttl}:** " + " | ".join(f"{r['bucket']}: {int(r['trades'])}tr, ${r['net_usd']:,.0f}, PF {r['pf']:.2f}" for _, r in bs.iterrows()))
                cwf_hp_lines.append("")

        cwf_cap_df = pd.DataFrame(cwf_cap_rows)
        cwf_exit_df = pd.DataFrame(cwf_exit_rows)
        cwf_cap_df.to_csv(OUT / "curr_week_first_caps.csv", index=False)
        cwf_exit_df.to_csv(OUT / "curr_week_first_exits.csv", index=False)
        print("Finished curr_week_first deep-check & HP sweeps", flush=True)

        # 3. True Engine + PaperBroker verification on WeeklyP755mStrategy for top book per market (both sources)
        eng_rows: List[Dict] = []
        for sym, audit_inst, path, _, tick, fee in BASKET:
            df = loaded[sym]
            for src in ("prev_week_last", "curr_week_first"):
                eng_rows.append(run_engine_verification(sym, audit_inst, path, tick, fee, src, "all_6r", True, df))
            print(f"Engine+PaperBroker verified {sym} (both sources)", flush=True)
        eng_df = pd.DataFrame(eng_rows).sort_values("ns", ascending=False).reset_index(drop=True)
        eng_df.to_csv(OUT / "engine_verification.csv", index=False)

        # 4. Generate ALL NQ ALL_3_6R charts + email 50 stratified random charts
        n_nq_charts = render_nq_all_3_6r_charts(loaded["NQ"], nq_long_6r_trades, email=do_email, to=args.to)

        # 5. Build comprehensive Best-of-the-Basket + curr_week_first Markdown Report
        best_per_sym = (
            basket_df.sort_values("ns", ascending=False)
            .groupby(["symbol", "source"], as_index=False)
            .first()
            .sort_values("ns", ascending=False)
        )
        lines = [
            "# Weekly 5m P75 Range Breakout — Best of the Basket (`prev_week_last` vs `curr_week_first`)",
            "",
            "All runs use strictly causal 5m RTH (`09:30–16:00 NY`) next-bar-open fills, 1-tick slip + commission, and intrabar MTM stress DD.",
            "",
            "## 1. Engine + PaperBroker (`WeeklyP755mStrategy` Plugin) Verification — `LONG_only ALL_3_6R`",
            "",
            "| Symbol | Source | Trades | Units | Net USD | Stress DD | Closed DD | **N/S** | Unit WR |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for _, r in eng_df.iterrows():
            lines.append(
                f"| **{r['symbol']}** | `{r['source']}` | {int(r['trades'])} | {int(r['units'])} | "
                f"${r['net_usd']:,.0f} | ${r['stress_dd']:,.0f} | ${r['closed_dd']:,.0f} | **{r['ns']:.2f}** | {r['unit_wr']:.1f}% |"
            )

        lines += [
            "",
            "## 2. Best Configuration per Market × Source (Full 7-Market Basket)",
            "",
            "| Rank | Symbol | Source | Best Config | Trades | Net USD | Stress DD | **N/S** | **Calmar** | **PF** | WR % | Pos Yrs |",
            "|---:|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for rk, (_, r) in enumerate(best_per_sym.iterrows(), start=1):
            lines.append(
                f"| {rk} | **{r['symbol']}** | `{r['source']}` | `{r['config']}` | {int(r['trades'])} | "
                f"${r['net_usd']:,.0f} | ${r['stress_dd']:,.0f} | **{r['ns']:.2f}** | "
                f"{r['calmar']:.2f} | {r['pf']:.2f} | {r['wr']:.1f}% | {r['pos_yrs']} |"
            )

        lines += [
            "",
            "## 3. `curr_week_first` Deep-Check — Trade Caps (1–4) & Exits (MNQ & NQ)",
            "",
            "### Trade-Cap Sweep (`curr_week_first`, BASE 1R/3R/EOW BE@1R)",
            "",
            "| Symbol | Cap/Wk | Trades | Net USD | Stress DD | **N/S** | PF | WR % | Pos Yrs |",
            "|---|---|---:|---:|---:|---:|---:|---:|---|",
        ]
        for _, r in cwf_cap_df.iterrows():
            lines.append(
                f"| **{r['symbol']}** | `{r['cap']}` | {int(r['trades'])} | ${r['net_usd']:,.0f} | "
                f"${r['stress_dd']:,.0f} | **{r['ns']:.2f}** | {r['pf']:.2f} | {r['wr']:.1f}% | {r['pos_yrs']} |"
            )

        lines += [
            "",
            "### Exit Sweep (`curr_week_first`, 3/4/6/10 × P75_ATR & kR)",
            "",
            "| Symbol | Exit Rule | Trades | Net USD | Stress DD | **N/S** | PF | Pos Yrs |",
            "|---|---|---:|---:|---:|---:|---:|---|",
        ]
        for _, r in cwf_exit_df.iterrows():
            lines.append(
                f"| **{r['symbol']}** | {r['exit_rule']} | {int(r['trades'])} | ${r['net_usd']:,.0f} | "
                f"${r['stress_dd']:,.0f} | **{r['ns']:.2f}** | {r['pf']:.2f} | {r['pos_yrs']} |"
            )

        lines += ["", "## 4. `curr_week_first` High-Probability Profile (MNQ & NQ)", ""] + cwf_hp_lines
        lines += [
            f"## 5. NQ `ALL_3_6R` Trade Charts",
            f"- Generated **{n_nq_charts}** traded-week 5m charts in `{OUT / 'nq_all_3_6r_charts'}` (50 random charts stratified across years & months emailed in 5 batches of 10).",
        ]

        report = "\n".join(lines) + "\n"
        (OUT / "SUMMARY.md").write_text(report, encoding="utf-8")
        (OUT / "EMAIL.txt").write_text(report, encoding="utf-8")
        (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "nq_charts": n_nq_charts}, indent=2), encoding="utf-8")

        top = eng_df.iloc[0]
        complete_run(
            run_id,
            net_usd=float(top["net_usd"]),
            meta={"top_engine_book": top["strategy_id"], "top_ns": float(top["ns"]), "nq_charts": n_nq_charts},
        )
        if do_email:
            send_email(
                subject="potions: Best of the Basket — Weekly 5m P75 (prev_week_last vs curr_week_first, Engine+PaperBroker)",
                body=report,
                to=args.to,
            )
            print("Sent Best-of-the-Basket summary email", flush=True)
        print("FULL SUITE COMPLETE", flush=True)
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
