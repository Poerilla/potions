"""XAUUSD hourly P75 campaign-sequence study.

Freeze both-direction S_0_1_0 full 1R. Engine+PaperBroker cap1/cap2/cap3 plus
cap3 skip2 and cap3 third-only with virtual skipped-campaign lifecycles.

  python -m live.xauusd_hourly_p75_campaign_sequence_study --email
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import shutil
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .daily_p75_gbpusd_year_chart_pack import plot_fx_candles, replay_causal_p75
from .engine import Engine
from .gbpusd_daily_p75_retest_limit import causality_check
from .hourly_p75_retest_limit_fx_cfd_metals import (
    NY,
    REFRESH_START,
    bars_from_frame,
    load_hourly_frame,
)
from .models import Bar, StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import POINT_VALUES, Bar as AuditBar, audit_units, units_from_live_fills
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .spread_model import SpreadModel
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider
from .xauusd_hourly_p75_conservative_sizing_deep_check import (
    load_campaigns,
    load_minute,
    rebuild_minute_stress,
)
from .xauusd_hourly_p75_ha_conditions import reconstruct_ranges

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "xauusd_hourly_p75_campaign_sequence_study"
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
SYMBOL = "XAUUSD"
TICK = 0.05
POINT_VALUE = float(POINT_VALUES[SYMBOL])
FEE7 = 7.0
KA_TRADES = 874
KA_NET = 174310.6
KA_STRESS = -22957.9
KA_NS = 7.59
DATA_SHA256 = "22e953465b5837200b5dd02ca2779cc9ce63b32c53682f0ad25da5e14b56524a"
SEED = 20261221
N_RANDOM = 400
N_BOOT = 500
QTY_OZ = 100.0

CONFIGS = [
    {"key": "cap1", "sid": "xauusd_both_S_0_1_0_cap1", "cap": 1, "take": "", "label": "Cap1"},
    {"key": "cap2", "sid": "xauusd_both_S_0_1_0_cap2", "cap": 2, "take": "", "label": "Cap2"},
    {"key": "cap3", "sid": "xauusd_both_S_0_1_0_cap3", "cap": 3, "take": "", "label": "Cap3"},
    {"key": "skip2", "sid": "xauusd_both_S_0_1_0_cap3_skip2", "cap": 3, "take": "1,3", "label": "Cap3 skip2"},
    {"key": "third", "sid": "xauusd_both_S_0_1_0_cap3_third_only", "cap": 3, "take": "3", "label": "Cap3 third-only"},
]


def _ns(net: float, stress: float) -> float:
    return float(net) / abs(float(stress)) if stress else 0.0


def _ts(value) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        return ts.tz_localize("UTC").tz_convert(NY)
    return ts.tz_convert(NY)


def _pf(nets: pd.Series) -> float:
    wins = float(nets[nets > 0].sum())
    losses = float((-nets[nets < 0]).sum())
    if losses <= 0:
        return float("inf") if wins > 0 else 0.0
    return wins / losses


def mark_dsr_complete(trial_id: str) -> None:
    if not DSR.exists() or not trial_id:
        return
    lines = DSR.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if trial_id in line and line.rstrip().endswith("peek_pending"):
            line = line[: line.rfind("peek_pending")] + "peek_complete"
        out.append(line)
    DSR.write_text("\n".join(out) + "\n", encoding="utf-8")


def run_one(job: Dict, bars: List[Bar], abars: List[AuditBar], source: str, force: bool = False) -> Dict:
    sid = job["sid"]
    state_root = OUT / "states" / sid
    metrics_path = state_root / "metrics.json"
    if metrics_path.exists() and not force:
        return json.loads(metrics_path.read_text(encoding="utf-8"))
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)
    qty = 1
    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    cfg = {
        "timeframe": "1h",
        "atr_len": 14,
        "atr_mult": 3.0,
        "min_legs": 10,
        "fixed_p75_atr": 0.0,
        "after_march": False,
        "long_only": False,
        "sides": "both",
        "tp1_qty": 0,
        "tp2_qty": qty,
        "runner_qty": 0,
        "tp1_r": 0.5,
        "tp2_r": 1.0,
        "runner_r": 3.0,
        "max_trades_per_range": int(job["cap"]),
        "stop_r": 1.0,
        "cwatr_policy": "",
        "runner_be": True,
        "campaign_take_seqs": job.get("take") or "",
        "shadow_tick_size": TICK,
        "shadow_slippage_ticks": 1.0,
        "shadow_point_value": POINT_VALUE,
    }
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="daily_p75_retest_limit",
        version="v1",
        instrument=SYMBOL,
        broker_instrument=SYMBOL,
        account_mode="paper",
        enabled=True,
        timeframes="1h",
        max_contracts=qty,
        max_open_orders=16,
        config_json=json.dumps(cfg, sort_keys=True),
    )
    store.write_table("strategy_instances", [as_row(inst)])
    spread = SpreadModel(
        rth_half_spread_ticks=0.5,
        eth_half_spread_ticks=1.0,
        open_widen_half_spread_ticks=1.0,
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
        tick_size={SYMBOL: TICK},
        notification_sink=NullNotificationSink(),
        verification_provider=QuietPaperVerificationProvider(),
        emit_order_alerts=False,
        broker_log_events=False,
        broker_persist_modifications=False,
    )
    for b in bars:
        engine.process_bar(b)
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    store.flush_tables()
    fills_path = state_root / "fills.csv"
    last = bars[-1]
    units = units_from_live_fills(fills_path, sid, mark_open_ts=last.ts, mark_open_price=last.close)
    audit = audit_units(
        name="XAUUSD hourly P75 %s" % job["label"],
        slug=sid,
        source=fills_path,
        bar_source=Path(source),
        bars=abars,
        units=units,
        instrument=SYMBOL,
        notes="Engine+PaperBroker campaign-sequence %s" % job["label"],
        output_root=OUT / "audits" / sid,
        fee_per_unit=0.0,
    )
    causal = causality_check(state_root)
    entries = 0
    if fills_path.exists():
        fills = pd.read_csv(fills_path)
        if not fills.empty and "reason" in fills.columns:
            entries = int((fills["reason"] == "entry").sum())
    refresh_net, refresh_n = _units_split(units, start=REFRESH_START)
    hist_net, hist_n = _units_split(units, end=REFRESH_START)
    row = {
        "strategy_id": sid,
        "key": job["key"],
        "label": job["label"],
        "cap": int(job["cap"]),
        "campaign_take_seqs": job.get("take") or "",
        "trades": entries,
        "units": int(audit.units),
        "win_rate": 100.0 * audit.win_units / audit.units if audit.units else 0.0,
        "net_usd": float(audit.net_usd),
        "closed_dd_usd": float(audit.close_mtm_dd_usd),
        "stress_dd_usd": float(audit.intrabar_mtm_dd_usd),
        "ns": _ns(float(audit.net_usd), float(audit.intrabar_mtm_dd_usd)),
        "hist_net_usd": hist_net,
        "hist_units": hist_n,
        "refresh_net_usd": refresh_net,
        "refresh_units": refresh_n,
        "causality_checked": causal["checked"],
        "causality_violations": causal["violations"],
        "equity_curve_path": str(OUT / "audits" / sid / sid / "equity_curve.csv"),
        "engine": "Engine+PaperBroker",
    }
    metrics_path.write_text(json.dumps(row, indent=2, default=str) + "\n", encoding="utf-8")
    return row


def _units_split(units, start: str = "", end: str = "") -> Tuple[float, int]:
    start_ts = pd.Timestamp(start, tz=NY) if start else None
    end_ts = pd.Timestamp(end, tz=NY) if end else None
    net = 0.0
    seen = set()
    for u in units:
        ts = _ts(u.exit_ts)
        if start_ts is not None and ts < start_ts:
            continue
        if end_ts is not None and ts >= end_ts:
            continue
        net += u.points * POINT_VALUE
        seen.add(u.trade_id)
    return net, len(seen)


def _worker(payload: Tuple[Dict, bool]) -> Dict:
    job, force = payload
    frame, source = load_hourly_frame(SYMBOL)
    bars, abars = bars_from_frame(SYMBOL, frame, source)
    return run_one(job, bars, abars, source, force=force)


def attach_range_seq(camps: pd.DataFrame, state_root: Path, ranges: pd.DataFrame) -> pd.DataFrame:
    out = camps.copy()
    intents_path = state_root / "order_intents.csv"
    if intents_path.exists():
        intents = pd.read_csv(intents_path)
        entries = intents[intents["bracket_role"].astype(str) == "entry"][
            ["trade_id", "live_after_ts", "limit_price", "bracket_stop_price"]
        ].copy()
        entries["live_after_ts"] = pd.to_datetime(entries["live_after_ts"], utc=True).dt.tz_convert(NY)
        out = out.merge(entries, on="trade_id", how="left")
    else:
        out["live_after_ts"] = out["entry_ts"]
    rng = ranges.sort_values("range_ts")
    key = "live_after_ts" if "live_after_ts" in out.columns else "entry_ts"
    merged = pd.merge_asof(
        out.sort_values(key),
        rng,
        left_on=key,
        right_on="range_ts",
        direction="backward",
    )
    merged = merged.sort_values(["range_seq", "entry_ts", "trade_id"]).reset_index(drop=True)
    merged["campaign_seq_in_range"] = merged.groupby("range_seq").cumcount() + 1
    merged["planned_risk_usd"] = merged["rng_width"].astype(float) * POINT_VALUE * merged["qty"].astype(float).clip(lower=1)
    merged["r_mult"] = merged["net_usd"] / merged["planned_risk_usd"].replace(0, np.nan)
    merged["year"] = merged["exit_ts"].dt.year
    merged["win"] = merged["net_usd"] > 0
    return merged


def load_shadow_campaigns(state_root: Path) -> pd.DataFrame:
    path = state_root / "campaign_log.csv"
    if not path.exists():
        return pd.DataFrame()
    log = pd.read_csv(path)
    if log.empty:
        return log
    entries = log[(log["event"] == "entry") & (log["executed"].astype(int) == 0)].copy()
    exits = log[(log["event"] == "exit") & (log["executed"].astype(int) == 0)].copy()
    if entries.empty:
        return pd.DataFrame()
    rows = []
    for rec in entries.itertuples(index=False):
        seq = int(rec.opportunity_seq)
        rng = int(rec.range_seq)
        ex = exits[(exits["opportunity_seq"].astype(int) == seq) & (exits["range_seq"].astype(int) == rng)]
        if ex.empty:
            continue
        last = ex.iloc[-1]
        rows.append(
            {
                "opportunity_seq": seq,
                "range_seq": rng,
                "side": rec.side,
                "entry_ts": _ts(rec.ts),
                "exit_ts": _ts(last["ts"]),
                "entry_price": float(rec.price),
                "exit_price": float(last["price"]),
                "exit_reason": str(last["reason"]),
                "net_usd": float(last["net_usd"]) if pd.notna(last.get("net_usd")) else float("nan"),
                "executed": 0,
            }
        )
    return pd.DataFrame(rows)


def load_executed_log(state_root: Path) -> pd.DataFrame:
    path = state_root / "campaign_log.csv"
    if not path.exists():
        return pd.DataFrame()
    log = pd.read_csv(path)
    entries = log[(log["event"] == "entry") & (log["executed"].astype(int) == 1)].copy()
    return entries


def match_signals(ref: pd.DataFrame, got: pd.DataFrame, seq: int) -> Dict:
    a = ref[ref["campaign_seq_in_range"] == seq][["range_seq", "side", "entry_ts", "entry_price", "exit_ts", "net_usd"]].copy()
    b = got.copy()
    if "campaign_seq_in_range" in b.columns:
        b = b[b["campaign_seq_in_range"] == seq]
    elif "opportunity_seq" in b.columns:
        b = b[b["opportunity_seq"] == seq]
    a["entry_ts"] = pd.to_datetime(a["entry_ts"], utc=True)
    if "entry_ts" in b.columns:
        b["entry_ts"] = pd.to_datetime(b["entry_ts"], utc=True)
    merged = a.merge(b, on=["range_seq"], how="outer", suffixes=("_ref", "_got"), indicator=True)
    both = merged[merged["_merge"] == "both"]
    ts_ok = 0
    px_ok = 0
    if len(both):
        ts_ok = int((both["entry_ts_ref"] == both["entry_ts_got"]).sum()) if "entry_ts_got" in both.columns else 0
        if "entry_price_got" in both.columns:
            px_ok = int((np.abs(both["entry_price_ref"] - both["entry_price_got"]) <= 0.051).sum())
        elif "price" in both.columns:
            px_ok = int((np.abs(both["entry_price_ref"] - both["price"]) <= 0.051).sum())
    return {
        "seq": seq,
        "ref_n": int(len(a)),
        "got_n": int(len(b)),
        "range_overlap": int(len(both)),
        "entry_ts_match": ts_ok,
        "entry_px_match": px_ok,
        "missing_in_got": int((merged["_merge"] == "left_only").sum()),
        "extra_in_got": int((merged["_merge"] == "right_only").sum()),
        "identical": bool(len(a) == len(b) == len(both) and ts_ok == len(a) and px_ok == len(a)),
    }


def path_stats(equity_path: Path) -> Dict[str, float]:
    if not equity_path.exists():
        return {}
    eq = pd.read_csv(equity_path)
    eq["ts"] = pd.to_datetime(eq["ts"], utc=True).dt.tz_convert(NY)
    close = pd.to_numeric(eq["close_equity_points"], errors="coerce") * POINT_VALUE
    stress = pd.to_numeric(eq["intrabar_stress_points"], errors="coerce") * POINT_VALUE
    peak = close.cummax()
    underwater = close < peak - 1e-9
    rets = close.diff().fillna(0.0)
    # hourly bars ~ 24*252
    vol = float(rets.std(ddof=1)) if len(rets) > 2 else 0.0
    sharpe = float(rets.mean() / vol * math.sqrt(24 * 252)) if vol > 0 else 0.0
    return {
        "sharpe_hourly": sharpe,
        "time_underwater": float(underwater.mean()) if len(underwater) else 0.0,
        "hourly_close_dd": float((close - peak).min()) if len(close) else 0.0,
        "hourly_stress_dd": float((stress - peak).min()) if len(stress) else 0.0,
        "n_bars": int(len(eq)),
    }


def sequence_expectancy(camps: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for seq, g in camps.groupby("campaign_seq_in_range"):
        rows.append(
            {
                "seq": int(seq),
                "n": int(len(g)),
                "net_usd": float(g["net_usd"].sum()),
                "avg_usd": float(g["net_usd"].mean()),
                "avg_r": float(g["r_mult"].mean()),
                "sum_r": float(g["r_mult"].sum()),
                "wr": float((g["net_usd"] > 0).mean()),
                "pf": _pf(g["net_usd"]),
            }
        )
    return pd.DataFrame(rows)


def yearly_by_seq(camps: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for (year, seq), g in camps.groupby(["year", "campaign_seq_in_range"]):
        rows.append(
            {
                "year": int(year),
                "seq": int(seq),
                "n": int(len(g)),
                "net_usd": float(g["net_usd"].sum()),
                "avg_usd": float(g["net_usd"].mean()),
                "avg_r": float(g["r_mult"].mean()),
                "wr": float((g["net_usd"] > 0).mean()),
            }
        )
    return pd.DataFrame(rows)


def split_metrics(camps: pd.DataFrame, start: Optional[str] = None, end: Optional[str] = None) -> Dict[str, float]:
    g = camps
    if start:
        g = g[g["exit_ts"] >= pd.Timestamp(start, tz=NY)]
    if end:
        g = g[g["exit_ts"] < pd.Timestamp(end, tz=NY)]
    if g.empty:
        return {"n": 0, "net_usd": 0.0, "avg_usd": 0.0, "avg_r": 0.0, "wr": 0.0, "pf": 0.0}
    return {
        "n": int(len(g)),
        "net_usd": float(g["net_usd"].sum()),
        "avg_usd": float(g["net_usd"].mean()),
        "avg_r": float(g["r_mult"].mean()) if "r_mult" in g.columns else float("nan"),
        "wr": float((g["net_usd"] > 0).mean()),
        "pf": _pf(g["net_usd"]),
    }


def clustered_bootstrap(camps: pd.DataFrame, value_col: str = "net_usd") -> Dict[str, float]:
    if camps.empty or "range_seq" not in camps.columns:
        return {}
    rng = np.random.default_rng(SEED)
    groups = [g[value_col].to_numpy(float) for _, g in camps.groupby("range_seq")]
    stats_mean = []
    stats_sum = []
    for _ in range(N_BOOT):
        pick = rng.integers(0, len(groups), size=len(groups))
        vals = np.concatenate([groups[i] for i in pick]) if groups else np.array([0.0])
        stats_mean.append(float(np.mean(vals)) if len(vals) else 0.0)
        stats_sum.append(float(np.sum(vals)))
    mean_arr = np.asarray(stats_mean)
    sum_arr = np.asarray(stats_sum)
    return {
        "n_blocks": int(len(groups)),
        "n_boot": N_BOOT,
        "mean_p05": float(np.quantile(mean_arr, 0.05)),
        "mean_p50": float(np.quantile(mean_arr, 0.50)),
        "mean_p95": float(np.quantile(mean_arr, 0.95)),
        "sum_p05": float(np.quantile(sum_arr, 0.05)),
        "sum_p50": float(np.quantile(sum_arr, 0.50)),
        "sum_p95": float(np.quantile(sum_arr, 0.95)),
        "frac_mean_lt_0": float((mean_arr < 0).mean()),
    }


def constant_r_scale(camps: pd.DataFrame, target_risk: float) -> pd.Series:
    risk = camps["planned_risk_usd"].astype(float).replace(0, np.nan)
    return (target_risk / risk).fillna(1.0)


def apply_costs(camps: pd.DataFrame, fee_side: float = 0.0, extra_ticks: float = 0.0) -> pd.Series:
    extra = extra_ticks * TICK * POINT_VALUE * 2.0
    return camps["net_usd"] - 2.0 * fee_side - extra


def financing_pnl(camps: pd.DataFrame, daily_rate: float, signed: bool = False) -> pd.Series:
    hold_days = (camps["exit_ts"] - camps["entry_ts"]).dt.total_seconds() / 86400.0
    notional = camps["entry_price"].astype(float) * QTY_OZ
    charge = hold_days.clip(lower=0) * notional * float(daily_rate)
    if not signed:
        return camps["net_usd"] - charge
    # longs pay, shorts receive half the long charge
    signed_charge = np.where(camps["side"] == "long", charge, -0.5 * charge)
    return camps["net_usd"] - signed_charge


def random_exclusion_null(cap3: pd.DataFrame, skip_n: int, keep_n: int) -> pd.DataFrame:
    rng = np.random.default_rng(SEED)
    nets = []
    idx = np.arange(len(cap3))
    for i in range(N_RANDOM):
        drop = rng.choice(idx, size=min(skip_n, len(idx)), replace=False)
        keep = np.setdiff1d(idx, drop)
        nets.append(float(cap3.iloc[keep]["net_usd"].sum()))
    arr = np.asarray(nets)
    return pd.DataFrame(
        [
            {
                "null": "random_drop_%d_of_cap3" % skip_n,
                "n_draws": N_RANDOM,
                "mean_net": float(arr.mean()),
                "p05": float(np.quantile(arr, 0.05)),
                "p50": float(np.quantile(arr, 0.50)),
                "p95": float(np.quantile(arr, 0.95)),
            }
        ]
    )


def range_matched_seq_null(cap3: pd.DataFrame) -> Dict[str, float]:
    """For ranges with a second campaign, randomly drop one of seq 1/2/3 if present."""
    rng = np.random.default_rng(SEED + 7)
    ranges_with_2 = set(cap3.loc[cap3["campaign_seq_in_range"] == 2, "range_seq"].tolist())
    nets = []
    for _ in range(N_RANDOM):
        drop_ids = []
        for rseq, g in cap3.groupby("range_seq"):
            if rseq not in ranges_with_2:
                continue
            choice = g.sample(n=1, random_state=int(rng.integers(0, 1_000_000_000)))
            drop_ids.extend(choice.index.tolist())
        keep = cap3.drop(index=drop_ids)
        nets.append(float(keep["net_usd"].sum()))
    arr = np.asarray(nets)
    return {
        "null": "range_matched_drop_one_campaign_when_seq2_exists",
        "n_draws": N_RANDOM,
        "mean_net": float(arr.mean()),
        "p05": float(np.quantile(arr, 0.05)),
        "p50": float(np.quantile(arr, 0.50)),
        "p95": float(np.quantile(arr, 0.95)),
    }


def plot_range_playback(
    hourly: pd.DataFrame,
    p75: pd.DataFrame,
    camps: pd.DataFrame,
    shadow: pd.DataFrame,
    range_seq: int,
    out_png: Path,
    title: str,
) -> None:
    g = camps[camps["range_seq"] == range_seq].sort_values("entry_ts")
    sh = shadow[shadow["range_seq"] == range_seq] if not shadow.empty else pd.DataFrame()
    if g.empty and sh.empty:
        return
    ts_candidates = []
    if not g.empty:
        ts_candidates.extend(g["entry_ts"].tolist() + g["exit_ts"].tolist())
        if "range_ts" in g.columns:
            ts_candidates.append(g["range_ts"].iloc[0])
    if not sh.empty:
        ts_candidates.extend(sh["entry_ts"].tolist() + sh["exit_ts"].tolist())
    start = min(ts_candidates) - pd.Timedelta(hours=18)
    end = max(ts_candidates) + pd.Timedelta(hours=12)
    df = hourly.loc[start:end]
    if df.empty:
        return
    fig, (ax, vol_ax) = plt.subplots(
        2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04}
    )
    p = p75.reindex(df.index)
    if "p75_lo" in p.columns:
        ax.fill_between(df.index, p["p75_lo"], p["p75_hi"], step="post", color="#f5b041", alpha=0.25, label="P75 range")
    plot_fx_candles(ax, df, width_days=(1.0 / 24.0) * 0.70)
    colors = {1: "#006dce", 2: "#c0392b", 3: "#1e8449"}
    for rec in g.itertuples(index=False):
        seq = int(rec.campaign_seq_in_range)
        color = colors.get(seq, "#333333")
        marker = "^" if rec.side == "long" else "v"
        ax.scatter([rec.entry_ts], [rec.entry_price], marker=marker, s=115, color=color, zorder=11, label="seq %d entry" % seq)
        ax.scatter([rec.exit_ts], [rec.exit_price], marker="x", s=90, color=color, zorder=11, label="seq %d exit" % seq)
        ax.plot([rec.entry_ts, rec.exit_ts], [rec.entry_price, rec.exit_price], color=color, lw=1.2, alpha=0.85)
        ax.annotate(
            "C%d $%.0f" % (seq, rec.net_usd),
            xy=(rec.entry_ts, rec.entry_price),
            xytext=(8, 18 if rec.side == "long" else -24),
            textcoords="offset points",
            fontsize=8,
            weight="bold",
            color=color,
        )
    if not sh.empty:
        for rec in sh.itertuples(index=False):
            color = "#c0392b"
            marker = "^" if rec.side == "long" else "v"
            ax.scatter(
                [rec.entry_ts],
                [rec.entry_price],
                marker=marker,
                s=130,
                facecolors="none",
                edgecolors=color,
                linewidths=1.6,
                zorder=12,
                label="virtual seq %d entry" % int(rec.opportunity_seq),
            )
            ax.scatter([rec.exit_ts], [rec.exit_price], marker="x", s=100, color=color, zorder=12, label="virtual seq %d exit" % int(rec.opportunity_seq))
            ax.plot(
                [rec.entry_ts, rec.exit_ts],
                [rec.entry_price, rec.exit_price],
                color=color,
                lw=1.2,
                ls="--",
                alpha=0.9,
            )
            ax.annotate(
                "V%d $%.0f" % (int(rec.opportunity_seq), rec.net_usd if pd.notna(rec.net_usd) else 0.0),
                xy=(rec.entry_ts, rec.entry_price),
                xytext=(8, -28),
                textcoords="offset points",
                fontsize=8,
                weight="bold",
                color=color,
            )
    ax.set_title(title)
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    handles, labels = ax.get_legend_handles_labels()
    uniq = dict(zip(labels, handles))
    ax.legend(uniq.values(), uniq.keys(), loc="upper left", fontsize=8)
    vol_ax.bar(df.index, df.get("volume", 0), width=0.03, color="#7f8c8d", alpha=0.45)
    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=135, bbox_inches="tight")
    plt.close(fig)


def static_tape_exclusion(cap3: pd.DataFrame, take_seqs: Sequence[int]) -> Dict[str, float]:
    g = cap3[cap3["campaign_seq_in_range"].isin(list(take_seqs))]
    return {
        "label": "static_tape_exclusion_diagnostic",
        "take_seqs": ",".join(str(s) for s in take_seqs),
        "n": int(len(g)),
        "net_usd": float(g["net_usd"].sum()) if len(g) else 0.0,
        "note": "diagnostic only; not an Engine skip2/third-only book",
    }


def fmt_money(x: float) -> str:
    return format(float(x), ",.0f")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--workers", type=int, default=5)
    parser.add_argument("--skip-replay", action="store_true")
    args = parser.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    trial_path = OUT / "DSR_TRIAL_ID.txt"
    trial_id = trial_path.read_text(encoding="utf-8").strip() if trial_path.exists() else ""
    run_id = begin_run(
        run_class="broker_like",
        variant_slug="xauusd_hourly_p75_campaign_sequence_study",
        instrument=SYMBOL,
        hub_path=OUT,
        dsr_trial_id=trial_id,
        engine="Engine+PaperBroker",
        notes="XAUUSD hourly P75 campaign sequence study",
    )
    try:
        if args.email:
            send_email(
                subject="potions: XAUUSD hourly P75 campaign-sequence study started",
                body="Hub %s\nDSR %s\nEngine+PaperBroker cap1/2/3 + skip2 + third-only.\nResearch only."
                % (OUT, trial_id),
            )
        rows: List[Dict] = []
        if not args.skip_replay:
            print("replaying configs", flush=True)
            if args.workers <= 1:
                frame, source = load_hourly_frame(SYMBOL)
                bars, abars = bars_from_frame(SYMBOL, frame, source)
                for job in CONFIGS:
                    print("replay", job["sid"], flush=True)
                    rows.append(run_one(job, bars, abars, source, force=args.force))
            else:
                with ProcessPoolExecutor(max_workers=max(1, args.workers)) as pool:
                    futs = {pool.submit(_worker, (job, bool(args.force))): job for job in CONFIGS}
                    for fut in as_completed(futs):
                        row = fut.result()
                        rows.append(row)
                        print("done", row["strategy_id"], row["trades"], round(row["net_usd"], 1), round(row["ns"], 2), flush=True)
        else:
            for job in CONFIGS:
                rows.append(json.loads((OUT / "states" / job["sid"] / "metrics.json").read_text(encoding="utf-8")))
        summary = pd.DataFrame(rows).sort_values("key")
        summary.to_csv(OUT / "summary.csv", index=False)

        cap1 = summary[summary["key"] == "cap1"].iloc[0].to_dict()
        ka_ok = (
            int(cap1["trades"]) == KA_TRADES
            and abs(float(cap1["net_usd"]) - KA_NET) <= 1.0
            and abs(float(cap1["stress_dd_usd"]) - KA_STRESS) <= 1.0
        )
        print("KA", ka_ok, cap1["trades"], cap1["net_usd"], cap1["stress_dd_usd"], flush=True)

        print("load hourly/minute/ranges", flush=True)
        hourly, _src = load_hourly_frame(SYMBOL)
        p75 = replay_causal_p75(hourly)
        _p75b, ranges = reconstruct_ranges(hourly)
        minute = load_minute()

        tapes = {}
        for job in CONFIGS:
            state = OUT / "states" / job["sid"]
            camps = load_campaigns(state)
            tapes[job["key"]] = attach_range_seq(camps, state, ranges)
            tapes[job["key"]].to_csv(OUT / ("CAMPAIGNS_%s.csv" % job["key"]), index=False)

        cap3 = tapes["cap3"]
        skip2 = tapes["skip2"]
        third = tapes["third"]
        skip2_shadow = load_shadow_campaigns(OUT / "states" / "xauusd_both_S_0_1_0_cap3_skip2")
        third_shadow = load_shadow_campaigns(OUT / "states" / "xauusd_both_S_0_1_0_cap3_third_only")
        skip2_exec_log = load_executed_log(OUT / "states" / "xauusd_both_S_0_1_0_cap3_skip2")
        third_exec_log = load_executed_log(OUT / "states" / "xauusd_both_S_0_1_0_cap3_third_only")

        # Label skip2/third executed sequences from campaign_log when present.
        def relabel(camps: pd.DataFrame, log: pd.DataFrame) -> pd.DataFrame:
            if log.empty:
                return camps
            m = camps.merge(
                log[["trade_id", "opportunity_seq", "range_seq"]].rename(columns={"range_seq": "log_range_seq"}),
                on="trade_id",
                how="left",
            )
            if m["opportunity_seq"].notna().any():
                m["campaign_seq_in_range"] = m["opportunity_seq"].fillna(m["campaign_seq_in_range"]).astype(int)
            return m

        skip2 = relabel(skip2, skip2_exec_log)
        third = relabel(third, third_exec_log)
        skip2.to_csv(OUT / "CAMPAIGNS_skip2.csv", index=False)
        third.to_csv(OUT / "CAMPAIGNS_third.csv", index=False)
        if not skip2_shadow.empty:
            skip2_shadow.to_csv(OUT / "SHADOW_skip2.csv", index=False)
        if not third_shadow.empty:
            third_shadow.to_csv(OUT / "SHADOW_third.csv", index=False)

        ver_rows = [
            match_signals(cap3, skip2, 1),
            match_signals(cap3, skip2, 3),
            match_signals(cap3, skip2_shadow, 2) if not skip2_shadow.empty else {"seq": 2, "identical": False, "note": "no skip2 shadow tape"},
            match_signals(cap3, third, 3),
            match_signals(cap3, third_shadow, 1) if not third_shadow.empty else {"seq": 1, "identical": False, "note": "no third shadow tape"},
            match_signals(cap3, third_shadow, 2) if not third_shadow.empty else {"seq": 2, "identical": False, "note": "no third shadow tape"},
        ]
        ver = pd.DataFrame(ver_rows)
        ver.to_csv(OUT / "SHADOW_VERIFICATION.csv", index=False)
        shadow_ok = bool(ver["identical"].fillna(False).all()) if "identical" in ver.columns else False
        print("shadow verification", shadow_ok, flush=True)
        print(ver.to_string(index=False), flush=True)

        seq_exp = sequence_expectancy(cap3)
        seq_exp.to_csv(OUT / "SEQUENCE_EXPECTANCY.csv", index=False)
        yearly = yearly_by_seq(cap3)
        yearly.to_csv(OUT / "YEARLY_BY_SEQUENCE.csv", index=False)

        # config path metrics
        config_rows = []
        for job in CONFIGS:
            rec = summary[summary["key"] == job["key"]].iloc[0].to_dict()
            camps = tapes[job["key"]] if job["key"] not in {"skip2", "third"} else (skip2 if job["key"] == "skip2" else third)
            eq_stats = path_stats(Path(rec["equity_curve_path"]))
            minute_st = rebuild_minute_stress(OUT / "states" / job["sid"], minute)
            fee_net = float(apply_costs(camps, fee_side=FEE7).sum()) if len(camps) else 0.0
            tick_net = float(apply_costs(camps, extra_ticks=1.0).sum()) if len(camps) else 0.0
            rec.update(eq_stats)
            rec["minute_stress_dd_usd"] = minute_st.get("stress_dd_usd")
            rec["minute_close_dd_usd"] = minute_st.get("close_dd_usd")
            rec["pf"] = _pf(camps["net_usd"]) if len(camps) else 0.0
            rec["fee7_net_usd"] = fee_net
            rec["extra_tick_net_usd"] = tick_net
            rec["legacy"] = split_metrics(camps, end=REFRESH_START)
            rec["refresh"] = split_metrics(camps, start=REFRESH_START)
            rec["legacy_net_usd"] = rec["legacy"]["net_usd"]
            rec["refresh_net_usd_campaigns"] = rec["refresh"]["net_usd"]
            config_rows.append(rec)
        config_df = pd.DataFrame(config_rows)
        config_df.to_csv(OUT / "CONFIG_METRICS.csv", index=False)

        # sequence independent books from cap3 tape (diagnostic) AND note
        seq_path_rows = []
        for seq in (1, 2, 3):
            g = cap3[cap3["campaign_seq_in_range"] == seq]
            seq_path_rows.append(
                {
                    "seq": seq,
                    "full": split_metrics(g),
                    "legacy": split_metrics(g, end=REFRESH_START),
                    "refresh": split_metrics(g, start=REFRESH_START),
                    "bootstrap_usd": clustered_bootstrap(g, "net_usd"),
                    "bootstrap_r": clustered_bootstrap(g, "r_mult"),
                    "source": "cap3 Engine tape sequence slice; diagnostic for independent sequence path",
                }
            )
        (OUT / "SEQUENCE_PATH_DIAGNOSTIC.json").write_text(json.dumps(seq_path_rows, indent=2, default=str) + "\n", encoding="utf-8")

        # conditional second / third
        first = cap3[cap3["campaign_seq_in_range"] == 1][["range_seq", "net_usd", "win"]].rename(
            columns={"net_usd": "c1_net", "win": "c1_win"}
        )
        second = cap3[cap3["campaign_seq_in_range"] == 2].merge(first, on="range_seq", how="left")
        cond2_rows = []
        for flag, g in second.groupby(second["c1_win"].map(lambda x: "c1_win" if bool(x) else "c1_loss")):
            cond2_rows.append({"condition": flag, **split_metrics(g), "bootstrap": clustered_bootstrap(g)})
        cond2_out = []
        for r in cond2_rows:
            row = {k: v for k, v in r.items() if k != "bootstrap"}
            row["boot_mean_p05"] = r["bootstrap"].get("mean_p05")
            row["boot_mean_p95"] = r["bootstrap"].get("mean_p95")
            cond2_out.append(row)
        pd.DataFrame(cond2_out).to_csv(OUT / "SEQ2_CONDITIONAL_ON_SEQ1.csv", index=False)

        third_c = cap3[cap3["campaign_seq_in_range"] == 3].copy()
        c2 = cap3[cap3["campaign_seq_in_range"] == 2][["range_seq", "net_usd", "win"]].rename(columns={"net_usd": "c2_net", "win": "c2_win"})
        third_c = third_c.merge(first, on="range_seq", how="left").merge(c2, on="range_seq", how="left")
        cond3_rows = []
        for (w1, w2), g in third_c.groupby([third_c["c1_win"].fillna(False), third_c["c2_win"].fillna(False)]):
            cond3_rows.append(
                {
                    "c1": "win" if bool(w1) else "loss",
                    "c2": "win" if bool(w2) else "loss",
                    **split_metrics(g),
                }
            )
        pd.DataFrame(cond3_rows).to_csv(OUT / "SEQ3_CONDITIONAL_ON_PRIOR.csv", index=False)

        # skip2 third conditional on virtual c2
        if not skip2_shadow.empty:
            sh2 = skip2_shadow.rename(columns={"net_usd": "v2_net"})
            sh2["v2_win"] = sh2["v2_net"] > 0
            s3 = skip2[skip2["campaign_seq_in_range"] == 3].merge(sh2[["range_seq", "v2_net", "v2_win"]], on="range_seq", how="left")
            rows3 = []
            for flag, g in s3.groupby(s3["v2_win"].map(lambda x: "v2_win" if bool(x) else "v2_loss")):
                rows3.append({"condition": flag, **split_metrics(g)})
            pd.DataFrame(rows3).to_csv(OUT / "SKIP2_SEQ3_CONDITIONAL_ON_VIRTUAL2.csv", index=False)

        # constant-R
        target_risk = float(tapes["cap1"]["planned_risk_usd"].median())
        cr_rows = []
        for key, camps in (("cap1", tapes["cap1"]), ("cap2", tapes["cap2"]), ("cap3", cap3), ("skip2", skip2), ("third", third)):
            scale = constant_r_scale(camps, target_risk)
            cr_net = float((camps["net_usd"] * scale).sum())
            cr_rows.append(
                {
                    "book": key,
                    "native_net": float(camps["net_usd"].sum()),
                    "constant_r_target": target_risk,
                    "constant_r_net": cr_net,
                    "native_avg_r": float(camps["r_mult"].mean()),
                    "refresh_native": split_metrics(camps, start=REFRESH_START)["net_usd"],
                    "refresh_constant_r": float((camps.loc[camps["exit_ts"] >= pd.Timestamp(REFRESH_START, tz=NY), "net_usd"] * scale.loc[camps["exit_ts"] >= pd.Timestamp(REFRESH_START, tz=NY)]).sum())
                    if len(camps)
                    else 0.0,
                }
            )
        pd.DataFrame(cr_rows).to_csv(OUT / "CONSTANT_R.csv", index=False)

        # sequence constant-R
        seq_cr = []
        for seq in (1, 2, 3):
            g = cap3[cap3["campaign_seq_in_range"] == seq]
            scale = constant_r_scale(g, target_risk)
            seq_cr.append(
                {
                    "seq": seq,
                    "native_avg_usd": float(g["net_usd"].mean()) if len(g) else 0.0,
                    "native_avg_r": float(g["r_mult"].mean()) if len(g) else 0.0,
                    "constant_r_avg_usd": float((g["net_usd"] * scale).mean()) if len(g) else 0.0,
                    "constant_r_net": float((g["net_usd"] * scale).sum()) if len(g) else 0.0,
                }
            )
        pd.DataFrame(seq_cr).to_csv(OUT / "SEQUENCE_CONSTANT_R.csv", index=False)

        skip_n = int((cap3["campaign_seq_in_range"] == 2).sum())
        keep_n = int(len(skip2))
        null_rand = random_exclusion_null(cap3, skip_n=skip_n, keep_n=keep_n)
        null_range = range_matched_seq_null(cap3)
        skip2_net = float(skip2["net_usd"].sum())
        static_skip2 = static_tape_exclusion(cap3, [1, 3])
        static_third = static_tape_exclusion(cap3, [3])
        null_rand["skip2_engine_net"] = skip2_net
        null_rand["skip2_static_net"] = static_skip2["net_usd"]
        null_rand["pct_random_ge_skip2"] = float((np.linspace(0, 0, 1) * 0).sum())  # placeholder replaced below
        # recompute percentile properly
        rng = np.random.default_rng(SEED)
        rand_nets = []
        idx = np.arange(len(cap3))
        for _ in range(N_RANDOM):
            drop = rng.choice(idx, size=min(skip_n, len(idx)), replace=False)
            keep = np.setdiff1d(idx, drop)
            rand_nets.append(float(cap3.iloc[keep]["net_usd"].sum()))
        rand_arr = np.asarray(rand_nets)
        null_rand = pd.DataFrame(
            [
                {
                    "null": "random_drop_%d_of_cap3" % skip_n,
                    "n_draws": N_RANDOM,
                    "mean_net": float(rand_arr.mean()),
                    "p05": float(np.quantile(rand_arr, 0.05)),
                    "p50": float(np.quantile(rand_arr, 0.50)),
                    "p95": float(np.quantile(rand_arr, 0.95)),
                    "skip2_engine_net": skip2_net,
                    "skip2_static_net": static_skip2["net_usd"],
                    "frac_random_ge_engine_skip2": float((rand_arr >= skip2_net).mean()),
                    "frac_random_ge_static_skip2": float((rand_arr >= static_skip2["net_usd"]).mean()),
                }
            ]
        )
        null_rand.to_csv(OUT / "RANDOM_EXCLUSION_NULL.csv", index=False)
        range_null_row = dict(null_range)
        range_null_row["skip2_engine_net"] = skip2_net
        pd.DataFrame([range_null_row]).to_csv(OUT / "RANGE_MATCHED_EXCLUSION_NULL.csv", index=False)
        pd.DataFrame([static_skip2, static_third]).to_csv(OUT / "STATIC_TAPE_EXCLUSION_DIAGNOSTIC.csv", index=False)

        # costs / financing by sequence and config
        cost_rows = []
        for seq in (1, 2, 3):
            g = cap3[cap3["campaign_seq_in_range"] == seq]
            cost_rows.append(
                {
                    "slice": "seq%d" % seq,
                    "native_net": float(g["net_usd"].sum()),
                    "fee7_net": float(apply_costs(g, fee_side=FEE7).sum()),
                    "extra_tick_net": float(apply_costs(g, extra_ticks=1.0).sum()),
                    "fin_1bp_both_pay": float(financing_pnl(g, 0.0001, signed=False).sum()),
                    "fin_5bp_both_pay": float(financing_pnl(g, 0.0005, signed=False).sum()),
                    "fin_1bp_signed": float(financing_pnl(g, 0.0001, signed=True).sum()),
                }
            )
        for key, camps in (("cap1", tapes["cap1"]), ("skip2", skip2), ("cap3", cap3), ("third", third)):
            cost_rows.append(
                {
                    "slice": key,
                    "native_net": float(camps["net_usd"].sum()),
                    "fee7_net": float(apply_costs(camps, fee_side=FEE7).sum()),
                    "extra_tick_net": float(apply_costs(camps, extra_ticks=1.0).sum()),
                    "fin_1bp_both_pay": float(financing_pnl(camps, 0.0001, signed=False).sum()),
                    "fin_5bp_both_pay": float(financing_pnl(camps, 0.0005, signed=False).sum()),
                    "fin_1bp_signed": float(financing_pnl(camps, 0.0001, signed=True).sum()),
                }
            )
        pd.DataFrame(cost_rows).to_csv(OUT / "COST_FINANCING_SENSITIVITY.csv", index=False)

        # charts
        print("charts", flush=True)
        chart_dir = OUT / "playback"
        chart_dir.mkdir(parents=True, exist_ok=True)
        three = (
            cap3.groupby("range_seq")["campaign_seq_in_range"].max().reset_index()
        )
        three = three[three["campaign_seq_in_range"] >= 3]["range_seq"].tolist()
        rng = np.random.default_rng(SEED)
        pick = list(rng.choice(three, size=min(8, len(three)), replace=False)) if three else []
        # add a seq2 loser and seq2 winner range if available
        seq2 = cap3[cap3["campaign_seq_in_range"] == 2]
        if len(seq2):
            pick.append(int(seq2.sort_values("net_usd").iloc[0]["range_seq"]))
            pick.append(int(seq2.sort_values("net_usd").iloc[-1]["range_seq"]))
        pick = list(dict.fromkeys(pick))
        manifest = []
        skip2_shadow_for_chart = skip2_shadow if not skip2_shadow.empty else pd.DataFrame()
        for i, rseq in enumerate(pick, start=1):
            out_png = chart_dir / ("%02d_range_%s.png" % (i, rseq))
            plot_range_playback(
                hourly,
                p75,
                cap3,
                skip2_shadow_for_chart,
                int(rseq),
                out_png,
                "XAUUSD hourly P75 range %s | cap3 campaigns + virtual seq2" % rseq,
            )
            g = cap3[cap3["range_seq"] == rseq]
            manifest.append(
                {
                    "idx": i,
                    "range_seq": int(rseq),
                    "n_campaigns": int(len(g)),
                    "net_usd": float(g["net_usd"].sum()) if len(g) else 0.0,
                    "chart": str(out_png.relative_to(OUT)),
                }
            )
        pd.DataFrame(manifest).to_csv(chart_dir / "chart_manifest.csv", index=False)
        idx_lines = ["# Playback charts", "", "Cap3 Engine campaigns with virtual second-campaign overlays from the skip2 shadow tape.", ""]
        for rec in manifest:
            idx_lines.append("- [%s](%s) range %s n=%s net $%s" % (rec["chart"], rec["chart"], rec["range_seq"], rec["n_campaigns"], fmt_money(rec["net_usd"])))
        (chart_dir / "INDEX.md").write_text("\n".join(idx_lines) + "\n", encoding="utf-8")

        # equity charts
        fig, ax = plt.subplots(figsize=(14, 5))
        for job in CONFIGS:
            rec = summary[summary["key"] == job["key"]].iloc[0]
            eq = pd.read_csv(rec["equity_curve_path"])
            eq["ts"] = pd.to_datetime(eq["ts"], utc=True).dt.tz_convert(NY)
            close = pd.to_numeric(eq["close_equity_points"], errors="coerce") * POINT_VALUE
            ax.plot(eq["ts"], close, lw=1.0, label=job["label"])
        ax.set_title("XAUUSD hourly P75 campaign-sequence books")
        ax.legend(loc="upper left", fontsize=8)
        ax.grid(True, alpha=0.3)
        fig.tight_layout()
        (OUT / "charts").mkdir(parents=True, exist_ok=True)
        fig.savefig(OUT / "charts" / "config_equity.png", dpi=120)
        plt.close(fig)

        # reports
        seq2_row = seq_exp[seq_exp["seq"] == 2].iloc[0].to_dict() if (seq_exp["seq"] == 2).any() else {}
        seq2_boot = clustered_bootstrap(cap3[cap3["campaign_seq_in_range"] == 2])
        seq2_refresh = split_metrics(cap3[cap3["campaign_seq_in_range"] == 2], start=REFRESH_START)
        seq2_legacy = split_metrics(cap3[cap3["campaign_seq_in_range"] == 2], end=REFRESH_START)
        skip2_rec = summary[summary["key"] == "skip2"].iloc[0].to_dict()
        cap3_rec = summary[summary["key"] == "cap3"].iloc[0].to_dict()
        third_rec = summary[summary["key"] == "third"].iloc[0].to_dict()

        structural = (
            float(seq2_row.get("avg_usd") or 0) < 0
            and float(seq2_boot.get("mean_p95") or 0) < 0
            and float(seq2_legacy.get("avg_usd") or 0) < 0
        )
        refresh_same_sign = float(seq2_refresh.get("avg_usd") or 0) < 0
        if structural and refresh_same_sign:
            stance = "RESEARCH LEAD: second-campaign adverse expectancy is historically repeatable; skip2 remains unpromoted pending the 2024+ selection-conditioning caveat."
        elif float(seq2_row.get("avg_usd") or 0) < 0:
            stance = "WEAK / NOT FULLY STRUCTURAL: second-campaign average is negative, but the range-clustered interval or a split does not confirm a stable adverse edge. Retain cap1."
        else:
            stance = "REJECT structural-weakness claim. Retain cap1."

        lines = [
            "# XAUUSD hourly P75 campaign-sequence study",
            "",
            "Research only. No demo change and no promotion.",
            "Known-answer both cap1: **%s** (%d / $%s / $%s / N/S %.2f)."
            % ("held" if ka_ok else "FAILED", int(cap1["trades"]), fmt_money(cap1["net_usd"]), fmt_money(cap1["stress_dd_usd"]), float(cap1["ns"])),
            "Shadow first/third signal verification versus cap3: **%s**." % ("PASS" if shadow_ok else "FAIL / PARTIAL"),
            "Refresh split 2024-01-01 was already inspected in earlier XAUUSD hourly P75 work. 2024+ is selection-conditioned.",
            "Static tape exclusion is diagnostic only. Ranked books are Engine+PaperBroker.",
            "",
            "## Configurations (Engine+PaperBroker, native 1 unit)",
            "",
            "| Book | Trades | Net | PF | Sharpe | Hourly stress | Minute stress | N/S | Underwater | 2024+ net |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for rec in config_df.itertuples(index=False):
            lines.append(
                "| %s | %d | $%s | %.2f | %.2f | $%s | $%s | %.2f | %.1f%% | $%s |"
                % (
                    rec.label,
                    int(rec.trades),
                    fmt_money(rec.net_usd),
                    float(rec.pf),
                    float(getattr(rec, "sharpe_hourly", 0.0) or 0.0),
                    fmt_money(rec.stress_dd_usd),
                    fmt_money(getattr(rec, "minute_stress_dd_usd", 0.0) or 0.0),
                    float(rec.ns),
                    100.0 * float(getattr(rec, "time_underwater", 0.0) or 0.0),
                    fmt_money(rec.refresh_net_usd),
                )
            )
        lines += [
            "",
            "## Campaign-level expectancy by sequence (cap3 Engine tape)",
            "",
            "| Seq | n | Avg $ | Net $ | Avg R | WR | PF |",
            "|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for rec in seq_exp.itertuples(index=False):
            lines.append(
                "| %d | %d | $%s | $%s | %.3f | %.1f%% | %.2f |"
                % (int(rec.seq), int(rec.n), fmt_money(rec.avg_usd), fmt_money(rec.net_usd), float(rec.avg_r), 100.0 * float(rec.wr), float(rec.pf))
            )
        lines += [
            "",
            "Seq2 range-clustered bootstrap mean USD p05/p50/p95: **%.1f / %.1f / %.1f**. Fraction of draws with mean < 0: **%.1f%%**."
            % (
                float(seq2_boot.get("mean_p05") or 0),
                float(seq2_boot.get("mean_p50") or 0),
                float(seq2_boot.get("mean_p95") or 0),
                100.0 * float(seq2_boot.get("frac_mean_lt_0") or 0),
            ),
            "Seq2 legacy avg $%s (n=%d). Seq2 2024+ avg $%s (n=%d)."
            % (fmt_money(seq2_legacy.get("avg_usd") or 0), int(seq2_legacy.get("n") or 0), fmt_money(seq2_refresh.get("avg_usd") or 0), int(seq2_refresh.get("n") or 0)),
            "",
            "## Shadow verification",
            "",
            ver.to_string(index=False),
            "",
            "## Static tape exclusion (diagnostic only)",
            "",
            "Skip2 static net $%s vs Engine skip2 $%s. Third-only static $%s vs Engine $%s."
            % (fmt_money(static_skip2["net_usd"]), fmt_money(skip2_net), fmt_money(static_third["net_usd"]), fmt_money(third_rec["net_usd"])),
            "",
            "## Random exclusion nulls",
            "",
            null_rand.to_string(index=False),
            "",
            json.dumps(null_range, indent=2),
            "",
            "## Stance",
            "",
            stance,
            "Cap3 skip2 Engine: %d trades, $%s / $%s / N/S %.2f. Cap1 remains the simpler retained book unless skip2 is later frozen as a separate research candidate."
            % (int(skip2_rec["trades"]), fmt_money(skip2_rec["net_usd"]), fmt_money(skip2_rec["stress_dd_usd"]), float(skip2_rec["ns"])),
            "Hub: `live/state/xauusd_hourly_p75_campaign_sequence_study/`.",
            "",
            "See also `YEARLY_BY_SEQUENCE.csv`, `SEQ2_CONDITIONAL_ON_SEQ1.csv`, `SEQ3_CONDITIONAL_ON_PRIOR.csv`, `CONSTANT_R.csv`, `COST_FINANCING_SENSITIVITY.csv`, `playback/INDEX.md`.",
        ]
        (OUT / "FINAL_REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (OUT / "SUMMARY.md").write_text("\n".join(lines[:40]) + "\n", encoding="utf-8")
        email_body = "\n".join(lines)
        (OUT / "EMAIL.txt").write_text(email_body + "\n", encoding="utf-8")
        (OUT / "RUN_COMPLETE.json").write_text(
            json.dumps(
                {
                    "ok": True,
                    "trial_id": trial_id,
                    "ka_ok": ka_ok,
                    "shadow_ok": shadow_ok,
                    "stance": stance,
                    "cap1": cap1,
                    "skip2": skip2_rec,
                    "cap3": cap3_rec,
                },
                indent=2,
                default=str,
            )
            + "\n",
            encoding="utf-8",
        )
        complete_run(
            run_id,
            net_usd=float(cap1["net_usd"]),
            stress_dd_usd=float(cap1["stress_dd_usd"]),
            close_mtm_dd_usd=float(cap1["closed_dd_usd"]),
            ns=float(cap1["ns"]),
            trades=int(cap1["trades"]),
            equity_curve_path=Path(cap1["equity_curve_path"]),
            meta={"trial_id": trial_id, "ka_ok": ka_ok, "shadow_ok": shadow_ok, "skip2_net": skip2_net},
        )
        log_run(
            run_class="broker_like",
            variant_slug="xauusd_hourly_p75_campaign_sequence_skip2",
            instrument=SYMBOL,
            hub_path=OUT,
            net_usd=float(skip2_rec["net_usd"]),
            stress_dd_usd=float(skip2_rec["stress_dd_usd"]),
            ns=float(skip2_rec["ns"]),
            trades=int(skip2_rec["trades"]),
            notes="Engine skip2 book",
        )
        mark_dsr_complete(trial_id)
        if args.email:
            attachments = [OUT / "charts" / "config_equity.png"]
            attachments.extend(sorted(chart_dir.glob("*.png"))[:6])
            send_email(
                subject="potions: XAUUSD hourly P75 campaign-sequence study complete",
                body=email_body,
                attachments=attachments,
            )
        print("done", OUT, flush=True)
        return 0
    except Exception:
        err = traceback.format_exc()
        print(err, flush=True)
        try:
            fail_run(run_id, notes=err[-4000:])
        except Exception:
            pass
        try:
            send_email(subject="potions: XAUUSD hourly P75 campaign-sequence study FAILED", body=err[-4000:])
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
