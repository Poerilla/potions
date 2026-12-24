"""XAUUSD hourly P75 second-campaign shifted-entry study.

Maps the banked Monday OR shifted-primary second chance onto campaign 2 of
the frozen hourly P75 retest-limit book. Campaigns 1 and 3 stay unchanged.

  python -m live.xauusd_hourly_p75_shifted_second_campaign --email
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
from .xauusd_hourly_p75_campaign_sequence_study import (
    attach_range_seq,
    financing_pnl,
    load_shadow_campaigns,
    path_stats,
)
from .xauusd_hourly_p75_conservative_sizing_deep_check import (
    load_campaigns,
    load_minute,
    rebuild_minute_stress,
)
from .xauusd_hourly_p75_ha_conditions import reconstruct_ranges

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "xauusd_hourly_p75_shifted_second_campaign"
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
SYMBOL = "XAUUSD"
TICK = 0.05
POINT_VALUE = float(POINT_VALUES[SYMBOL])
FEE7 = 7.0
KA = {
    "cap1": {"trades": 874, "net": 174310.6, "stress": -22957.9, "ns": 7.59},
    "cap2": {"trades": 1322, "net": 160760.0, "stress": -40362.0, "ns": 3.98},
    "cap3": {"trades": 1562, "net": 193225.0, "stress": -26283.0, "ns": 7.35},
    "skip2": {"trades": 1114, "net": 206775.0, "stress": -22310.0, "ns": 9.27},
}
KA_MINUTE = -38719.0
KA_SEQ2_N = 448
KA_SEQ2_NET = -13550.0
KA_SEQ3_N = 240
KA_SEQ3_NET = 32464.0
SEED = 20261221
N_RANDOM = 400
N_BOOT = 500
QTY_OZ = 100.0
OANDA_MARGIN_RATE = 0.05
START_EQUITY = 100_000.0

CONFIGS: List[Dict] = [
    {"key": "A_cap1", "label": "A Cap1", "cap": 1, "take": "", "shift": False, "life": "", "risk": "", "mode": "engine"},
    {"key": "B_cap2", "label": "B Cap2", "cap": 2, "take": "", "shift": False, "life": "", "risk": "", "mode": "engine"},
    {"key": "C_cap3", "label": "C Cap3", "cap": 3, "take": "", "shift": False, "life": "", "risk": "", "mode": "engine"},
    {"key": "D_skip2", "label": "D Cap3 skip2", "cap": 3, "take": "1,3", "shift": False, "life": "", "risk": "", "mode": "engine"},
]
for life in ("matched", "independent"):
    for risk in ("S1", "S2"):
        CONFIGS.extend(
            [
                {
                    "key": "E_cap2_shift2_%s_%s" % (life, risk),
                    "label": "E Cap2 shift2 %s %s" % (life, risk),
                    "cap": 2,
                    "take": "",
                    "shift": True,
                    "life": life,
                    "risk": risk,
                    "mode": "engine",
                },
                {
                    "key": "F_cap3_shift2_%s_%s" % (life, risk),
                    "label": "F Cap3 shift2 %s %s" % (life, risk),
                    "cap": 3,
                    "take": "",
                    "shift": True,
                    "life": life,
                    "risk": risk,
                    "mode": "engine",
                },
                {
                    "key": "G_shift2_only_%s_%s" % (life, risk),
                    "label": "G Shifted second only %s %s" % (life, risk),
                    "cap": 2,
                    "take": "2",
                    "shift": True,
                    "life": life,
                    "risk": risk,
                    "mode": "engine",
                },
            ]
        )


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


def fmt_money(value: float) -> str:
    return format(float(value), ",.0f")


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


def append_dsr_trial() -> str:
    existing = OUT / "DSR_TRIAL_ID.txt"
    if existing.exists():
        trial_id = existing.read_text(encoding="utf-8").strip()
        if trial_id and DSR.exists() and trial_id in DSR.read_text(encoding="utf-8"):
            return trial_id
    trial_id = "TRL-XAUUSD-HOURLY-P75-SHIFTED-SEQ2-%s" % pd.Timestamp.utcnow().strftime("%Y%m%d%H%M%S")
    row = {
        "trial_id": trial_id,
        "ts": pd.Timestamp.utcnow().isoformat(),
        "family": "hourly_p75_retest_limit",
        "instrument": SYMBOL,
        "hypothesis": (
            "Map Monday OR shifted-primary opposite-extreme second chance onto XAUUSD hourly P75 "
            "campaign 2; keep seq1/seq3 unchanged; S1/S2; matched+independent; KA cap3 1562/193225/-26283"
        ),
        "status": "peek_pending",
    }
    exists = DSR.exists()
    with DSR.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(row.keys()))
        if not exists:
            writer.writeheader()
        writer.writerow(row)
    (OUT / "DSR_TRIAL_ID.txt").write_text(trial_id + "\n", encoding="utf-8")
    return trial_id


def run_one(job: Dict, bars: List[Bar], abars: List[AuditBar], source: str, force: bool = False) -> Dict:
    sid = job["key"]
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
        "shifted_campaign2": bool(job.get("shift")),
        "shifted_lifecycle": job.get("life") or "independent",
        "shifted_risk": job.get("risk") or "S1",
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
        notes="Engine+PaperBroker shifted second campaign %s" % job["label"],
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
        "shifted_campaign2": bool(job.get("shift")),
        "shifted_lifecycle": job.get("life") or "",
        "shifted_risk": job.get("risk") or "",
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


def run_jobs(jobs: List[Dict], workers: int, force: bool) -> pd.DataFrame:
    rows = []
    if workers <= 1:
        for job in jobs:
            print("replay", job["key"], flush=True)
            rows.append(_worker((job, force)))
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_worker, (job, force)): job["key"] for job in jobs}
            for fut in as_completed(futs):
                key = futs[fut]
                row = fut.result()
                print("done", key, "trades", row["trades"], "net", round(row["net_usd"], 1), flush=True)
                rows.append(row)
    return pd.DataFrame(rows)


def campaign_mae_mfe(camps: pd.DataFrame, hourly: pd.DataFrame) -> pd.DataFrame:
    out = camps.copy()
    maes = []
    mfes = []
    for rec in out.itertuples(index=False):
        sl = hourly.loc[rec.entry_ts : rec.exit_ts]
        if sl.empty:
            maes.append(0.0)
            mfes.append(0.0)
            continue
        if rec.side == "long":
            mae = float(rec.entry_price) - float(sl["low"].min())
            mfe = float(sl["high"].max()) - float(rec.entry_price)
        else:
            mae = float(sl["high"].max()) - float(rec.entry_price)
            mfe = float(rec.entry_price) - float(sl["low"].min())
        maes.append(max(0.0, mae))
        mfes.append(max(0.0, mfe))
    out["mae_pts"] = maes
    out["mfe_pts"] = mfes
    return out


def recovery_days(equity_path: Path) -> float:
    if not Path(equity_path).exists():
        return 0.0
    eq = pd.read_csv(equity_path)
    eq["ts"] = pd.to_datetime(eq["ts"], utc=True).dt.tz_convert(NY)
    close = pd.to_numeric(eq["close_equity_points"], errors="coerce") * POINT_VALUE
    peak = close.cummax()
    underwater = close < peak - 1e-9
    longest = 0
    cur = 0
    last_ts = None
    start = None
    for ts, flag in zip(eq["ts"], underwater):
        if flag:
            if start is None:
                start = ts
            cur_days = (ts - start).total_seconds() / 86400.0
            longest = max(longest, cur_days)
        else:
            start = None
        last_ts = ts
    return float(longest)


def classify_match(orig_net: float, shifted_fill: int, shifted_net: float) -> str:
    if shifted_fill and orig_net <= 0 and shifted_net > 0:
        return "loser_to_winner"
    if (not shifted_fill) and orig_net > 0:
        return "missed_winner"
    if (not shifted_fill) and orig_net <= 0:
        return "avoided_loser"
    if shifted_fill and orig_net > 0 and shifted_net > orig_net:
        return "improved_winner"
    if shifted_fill and orig_net <= 0 and shifted_net > orig_net:
        return "improved_loss"
    if shifted_fill and orig_net > 0 and shifted_net <= 0:
        return "new_loss"
    if shifted_fill and orig_net <= 0 and shifted_net <= orig_net:
        return "both_losing_or_worse"
    if shifted_fill:
        return "both_filled"
    return "unfilled_other"


def matched_second(cap3: pd.DataFrame, shifted: pd.DataFrame, shadow: pd.DataFrame) -> pd.DataFrame:
    orig = cap3[cap3["campaign_seq_in_range"] == 2].copy()
    seq1 = cap3[cap3["campaign_seq_in_range"] == 1][
        ["range_seq", "side", "net_usd", "exit_reason"]
    ].rename(columns={"side": "seq1_side", "net_usd": "seq1_net", "exit_reason": "seq1_exit"})
    orig = orig.merge(seq1, on="range_seq", how="left")
    sh = shifted[shifted["campaign_seq_in_range"] == 2].copy() if not shifted.empty else pd.DataFrame()
    rows = []
    sh_by = {int(r.range_seq): r for r in sh.itertuples(index=False)} if not sh.empty else {}
    for rec in orig.itertuples(index=False):
        got = sh_by.get(int(rec.range_seq))
        width = float(rec.rng_width) if pd.notna(rec.rng_width) else 0.0
        shifted_entry = float(got.entry_price) if got is not None else float("nan")
        disp = abs(shifted_entry - float(rec.entry_price)) / width if got is not None and width else float("nan")
        shifted_fill = 1 if got is not None else 0
        shifted_net = float(got.net_usd) if got is not None else 0.0
        klass = classify_match(float(rec.net_usd), shifted_fill, shifted_net)
        rows.append(
            {
                "range_seq": int(rec.range_seq),
                "seq1_side": rec.seq1_side,
                "seq1_net": rec.seq1_net,
                "seq1_exit": rec.seq1_exit,
                "seq1_failed": bool(str(rec.seq1_exit) != "tp2"),
                "orig_side": rec.side,
                "orig_entry": float(rec.entry_price),
                "orig_entry_ts": rec.entry_ts,
                "orig_stop": float(rec.bracket_stop_price) if pd.notna(getattr(rec, "bracket_stop_price", np.nan)) else float("nan"),
                "orig_stop_dist": abs(float(rec.entry_price) - float(rec.bracket_stop_price))
                if pd.notna(getattr(rec, "bracket_stop_price", np.nan))
                else float("nan"),
                "orig_net": float(rec.net_usd),
                "orig_r": float(rec.r_mult) if pd.notna(rec.r_mult) else float("nan"),
                "orig_mae": float(getattr(rec, "mae_pts", 0.0) or 0.0),
                "orig_mfe": float(getattr(rec, "mfe_pts", 0.0) or 0.0),
                "orig_exit": rec.exit_reason,
                "shifted_fill": shifted_fill,
                "shifted_side": got.side if got is not None else "",
                "shifted_entry": shifted_entry,
                "shifted_entry_ts": got.entry_ts if got is not None else pd.NaT,
                "shifted_stop": float(got.bracket_stop_price)
                if got is not None and pd.notna(getattr(got, "bracket_stop_price", np.nan))
                else float("nan"),
                "shifted_stop_dist": abs(float(got.entry_price) - float(got.bracket_stop_price))
                if got is not None and pd.notna(getattr(got, "bracket_stop_price", np.nan))
                else float("nan"),
                "shifted_net": shifted_net,
                "shifted_r": float(got.r_mult) if got is not None and pd.notna(got.r_mult) else 0.0,
                "shifted_mae": float(getattr(got, "mae_pts", 0.0) or 0.0) if got is not None else 0.0,
                "shifted_mfe": float(getattr(got, "mfe_pts", 0.0) or 0.0) if got is not None else 0.0,
                "shifted_exit": got.exit_reason if got is not None else "unfilled",
                "entry_displacement_width": disp,
                "range_width": width,
                "both_fill": int(shifted_fill == 1),
                "class": klass,
                "delta_net": shifted_net - float(rec.net_usd),
            }
        )
    return pd.DataFrame(rows)


def constant_r(camps: pd.DataFrame, target_risk: float) -> pd.DataFrame:
    if camps.empty:
        return camps
    out = camps.copy()
    risk = out["planned_risk_usd"].replace(0, np.nan)
    out["const_qty"] = (target_risk / risk).fillna(1.0)
    out["const_net"] = out["net_usd"] * out["const_qty"]
    return out


def bootstrap_seq(camps: pd.DataFrame, n_boot: int = N_BOOT) -> Dict[str, float]:
    if camps.empty:
        return {"mean_p05": 0.0, "mean_p50": 0.0, "mean_p95": 0.0, "frac_mean_lt_0": 0.0}
    rng = np.random.default_rng(SEED)
    groups = [g["net_usd"].to_numpy() for _, g in camps.groupby("range_seq")]
    means = []
    for _ in range(n_boot):
        pick = rng.integers(0, len(groups), size=len(groups))
        vals = np.concatenate([groups[i] for i in pick]) if groups else np.array([0.0])
        means.append(float(vals.mean()) if len(vals) else 0.0)
    arr = np.asarray(means)
    return {
        "mean_p05": float(np.quantile(arr, 0.05)),
        "mean_p50": float(np.quantile(arr, 0.50)),
        "mean_p95": float(np.quantile(arr, 0.95)),
        "frac_mean_lt_0": float((arr < 0).mean()),
    }


def plot_matched(hourly: pd.DataFrame, p75: pd.DataFrame, row: pd.Series, path: Path, title: str) -> None:
    times = [pd.Timestamp(row["orig_entry_ts"])]
    if pd.notna(row.get("shifted_entry_ts")):
        times.append(pd.Timestamp(row["shifted_entry_ts"]))
    start = min(times) - pd.Timedelta(hours=18)
    end = max(times) + pd.Timedelta(hours=36)
    df = hourly.loc[start:end]
    if df.empty:
        return
    fig, (ax, vol_ax) = plt.subplots(
        2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04}
    )
    p = p75.reindex(df.index)
    if "p75_lo" in p.columns:
        ax.fill_between(df.index, p["p75_lo"], p["p75_hi"], step="post", color="#f5b041", alpha=0.25, label="P75 range")
        ax.axhline(float(p["p75_hi"].dropna().iloc[0]), color="#08519c", lw=0.8, alpha=0.7)
        ax.axhline(float(p["p75_lo"].dropna().iloc[0]), color="#08519c", lw=0.8, alpha=0.7)
    plot_fx_candles(ax, df, width_days=(1.0 / 24.0) * 0.70)
    ax.axhline(float(row["orig_entry"]), color="#6b6b6b", lw=0.9, ls="--", label="normal seq2 limit")
    if float(row.get("range_width") or 0) > 0:
        if str(row["orig_side"]) == "long":
            shifted_limit = float(row["orig_entry"]) - float(row["range_width"])
        else:
            shifted_limit = float(row["orig_entry"]) + float(row["range_width"])
        # inherited shift is opposite extreme of seq1, not a same-side offset
        if str(row.get("seq1_side") or "") == "long":
            shifted_limit = float(row["orig_entry"]) if str(row["orig_side"]) == "short" else (
                float(row["orig_entry"]) - float(row["range_width"]) if str(row["orig_side"]) == "long" else float(row["orig_entry"])
            )
        elif str(row.get("seq1_side") or "") == "short":
            shifted_limit = float(row["orig_entry"]) if str(row["orig_side"]) == "long" else (
                float(row["orig_entry"]) + float(row["range_width"]) if str(row["orig_side"]) == "short" else float(row["orig_entry"])
            )
        ax.axhline(shifted_limit, color="#c0392b", lw=1.0, ls=":", label="shifted seq2 limit")
    if pd.notna(row.get("orig_stop")):
        ax.axhline(float(row["orig_stop"]), color="#c43d3d", lw=0.8, ls="--", label="original stop")
    ax.scatter([row["orig_entry_ts"]], [row["orig_entry"]], marker="^" if row["orig_side"] == "long" else "v", s=115, color="#6b6b6b", zorder=11, label="original fill")
    if int(row.get("shifted_fill") or 0) == 1:
        ax.scatter(
            [row["shifted_entry_ts"]],
            [row["shifted_entry"]],
            marker="^" if row["shifted_side"] == "long" else "v",
            s=130,
            facecolors="none",
            edgecolors="#c0392b",
            linewidths=1.6,
            zorder=12,
            label="shifted fill",
        )
    ax.set_title(title)
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    ax.legend(loc="upper left", fontsize=8)
    if "volume" in df.columns:
        colors = np.where(df["close"] >= df["open"], "#168a5a", "#c43d3d")
        vol_ax.bar(df.index, df["volume"], width=0.03, color=colors, alpha=0.45)
    fig.savefig(path, dpi=135, bbox_inches="tight")
    plt.close(fig)


def write_shift_formula() -> None:
    text = """# SHIFT_FORMULA

Research only. Inherited from banked `monday_or_breakout` and the optimized shifted-primary books. No new Fibonacci level and no optimized XAUUSD shift magnitude.

## Banked Monday OR shifted-primary

Reference range: Monday high `H`, Monday low `L`, `R = H - L`.

Primary:
- Long when a completed 15m close `> H`; market entry.
- Short when a completed 15m close `< L`; market entry.

Shifted primary (sidecar):
- Arms only after the primary flats at the 50% drawdown bucket (`dd50`).
- Failed long primary → arm Short; trigger on completed 15m close `< L`.
- Failed short primary → arm Long; trigger on completed 15m close `> H`.
- Directional symmetry: the second chance is always the opposite Monday extreme.
- Shift magnitude: the full range width `R` (from one extreme to the other). There is no intra-range fractional offset.
- Stop / target: same structure as the primary, measured from the new fill. Stop distance `1R`. Target `reward_R * R` (optimized books use `2.0`). DD cuts at `0.30R` / `0.50R` are Monday OR management and are **not** inherited.
- Arming: `pending_shift_side` after primary `dd50`. Does not count toward `max_trades_per_week`.
- Cancellation: week-end flatten, calendar/HTF/sit-out blocks. Opposite extreme is reserved while armed.
- Entry order: market, `live_after_ts` = signal bar. P75 study keeps resting-limit execution instead.

Optimized shifted-primary configuration (sizing only; not inherited):
- Nasdaq / US30: `M3_S3_R2` main `2/1/1`, shifted `4/2/2`, `shifted_primary=True`.
- USDJPY Phase-2 core: `M2_S3_R1`.
- This study keeps one native P75 unit per campaign.

S3 is omitted. Monday OR does not define a distinct shifted structural stop beyond the same `1R`-from-fill / opposite-extreme geometry used by the primary.

## Mapped hourly P75 formula

P75 range `[L, H]`, width `W = H - L`.

Campaign 1: unchanged completed-hour breakout + resting limit at the broken edge. Stop at the far edge. Native TP2 uses fill-to-far-edge `1R`.

Campaign 2 shifted, after campaign 1 fails to reach TP2:
- Required side = opposite of campaign 1.
- Long: completed hourly close `> H`, buy limit at `H`, stop at `L`.
- Short: completed hourly close `< L`, sell limit at `L`, stop at `H`.
- Shift magnitude vs a same-side repeated break: `W` (side and boundary both change).
- If campaign 1 reaches TP2, shifted campaign 2 is not armed.

S1: original P75 stop; original planned 1R target from the broken edge (`H+W` / `L-W`).
S2: original P75 stop; recalculated 1R from actual fill to the far edge.

Matched mode evaluates this rule against the original cap3 second opportunity and shadows skipped original seq2 so seq3 stays aligned.
Independent mode waits for the opposite extreme after a failed campaign 1 and does not relabel a missed second opportunity as campaign 1.
"""
    (OUT / "SHIFT_FORMULA.md").write_text(text, encoding="utf-8")


def decide(matrix: pd.DataFrame, matched: pd.DataFrame) -> str:
    f = matrix[matrix["key"] == "F_cap3_shift2_independent_S1"]
    cap1 = matrix[matrix["key"] == "A_cap1"]
    cap3 = matrix[matrix["key"] == "C_cap3"]
    skip2 = matrix[matrix["key"] == "D_skip2"]
    if f.empty or cap1.empty or cap3.empty or skip2.empty:
        return "REJECT"
    f = f.iloc[0]
    cap1 = cap1.iloc[0]
    cap3 = cap3.iloc[0]
    skip2 = skip2.iloc[0]
    seq2_exp = float(matched["shifted_net"].mean()) if not matched.empty else 0.0
    orig_exp = float(matched["orig_net"].mean()) if not matched.empty else 0.0
    minute_ok = float(f.minute_stress_dd_usd) >= float(cap3.minute_stress_dd_usd) - 1500.0
    refresh_ok = float(f.refresh_net_usd) > 0
    beat_cap3 = float(f.ns) > float(cap3.ns) + 0.15 and float(f.net_usd) > float(cap3.net_usd)
    compete = float(f.ns) >= min(float(cap1.ns), float(skip2.ns)) - 0.25
    if seq2_exp > orig_exp and beat_cap3 and compete and minute_ok and refresh_ok:
        if float(f.minute_stress_dd_usd) > float(cap1.minute_stress_dd_usd) and float(f.ns) < float(skip2.ns):
            return "RISK REDUCTION LEAD"
        return "SHIFTED ENTRY RESEARCH LEAD"
    if float(skip2.ns) >= float(cap1.ns) and float(skip2.ns) >= float(f.ns):
        return "RETAIN SKIP2"
    if float(cap1.ns) >= float(f.ns):
        return "RETAIN CAP1"
    if float(cap3.ns) >= float(f.ns):
        return "RETAIN NORMAL CAP3"
    return "REJECT"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--skip-replay", action="store_true")
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "charts").mkdir(exist_ok=True)
    (OUT / "playback").mkdir(exist_ok=True)
    write_shift_formula()
    preflight = {
        "study": "xauusd_hourly_p75_shifted_second_campaign",
        "research_only": True,
        "demo_change": False,
        "instrument": SYMBOL,
        "book": "both S_0_1_0 cap3",
        "refresh_start": REFRESH_START,
        "refresh_status": "selection_conditioned",
        "shift": "Monday OR opposite-extreme after failed campaign 1",
        "s3": "omitted; no distinct shifted structural stop",
        "known_answer": KA,
        "minute_stress_reference": KA_MINUTE,
    }
    (OUT / "run_manifest.json").write_text(json.dumps(preflight, indent=2) + "\n", encoding="utf-8")
    trial_id = append_dsr_trial()
    run_id = begin_run(
        run_class="broker_like",
        variant_slug="xauusd_hourly_p75_shifted_second_campaign",
        instrument=SYMBOL,
        hub_path=str(OUT.relative_to(REPO)),
        dsr_trial_id=trial_id,
        meta={"research_only": True},
    )
    try:
        if not args.skip_replay:
            print("replaying configs", flush=True)
            matrix = run_jobs(CONFIGS, workers=args.workers, force=args.force)
        else:
            print("loading completed replays", flush=True)
            rows = []
            for job in CONFIGS:
                rows.append(json.loads((OUT / "states" / job["key"] / "metrics.json").read_text(encoding="utf-8")))
            matrix = pd.DataFrame(rows)
        hourly, source = load_hourly_frame(SYMBOL)
        _, ranges = reconstruct_ranges(hourly)
        p75 = replay_causal_p75(hourly)
        minute = load_minute()
        camps_by = {}
        extra_rows = []
        minute_rows = []
        yearly_frames = []
        const_rows = []
        seq_frames = []
        target_risk = None
        for rec in matrix.itertuples(index=False):
            state = OUT / "states" / rec.key
            camps = attach_range_seq(load_campaigns(state), state, ranges)
            camps = campaign_mae_mfe(camps, hourly)
            camps["config"] = rec.key
            camps_by[rec.key] = camps
            camps.to_csv(OUT / ("CAMPAIGNS_%s.csv" % rec.key), index=False)
            if rec.key == "A_cap1" and not camps.empty:
                target_risk = float(camps["planned_risk_usd"].median())
            stats = path_stats(Path(rec.equity_curve_path))
            minute_m = rebuild_minute_stress(state, minute)
            rec_days = recovery_days(Path(rec.equity_curve_path))
            fee_net = float((camps["net_usd"] - 2.0 * FEE7).sum()) if not camps.empty else 0.0
            extra_rows.append(
                {
                    **rec._asdict(),
                    "pf": _pf(camps["net_usd"]) if not camps.empty else 0.0,
                    "expectancy_usd": float(camps["net_usd"].mean()) if not camps.empty else 0.0,
                    "expectancy_r": float(camps["r_mult"].mean()) if not camps.empty else 0.0,
                    "sharpe_hourly": stats.get("sharpe_hourly", 0.0),
                    "calmar": _ns(float(rec.net_usd), float(stats.get("hourly_close_dd") or rec.closed_dd_usd)),
                    "time_underwater": stats.get("time_underwater", 0.0),
                    "longest_recovery_days": rec_days,
                    "minute_stress_dd_usd": minute_m["stress_dd_usd"],
                    "minute_close_dd_usd": minute_m["close_dd_usd"],
                    "fee7_net": fee_net,
                    "seq1": int((camps["campaign_seq_in_range"] == 1).sum()) if not camps.empty else 0,
                    "seq2": int((camps["campaign_seq_in_range"] == 2).sum()) if not camps.empty else 0,
                    "seq3": int((camps["campaign_seq_in_range"] == 3).sum()) if not camps.empty else 0,
                    "fin_1bp_both_pay": float(financing_pnl(camps, 0.0001, signed=False).sum()) if not camps.empty else 0.0,
                    "margin_util": (QTY_OZ * float(camps["entry_price"].median()) * OANDA_MARGIN_RATE / START_EQUITY)
                    if not camps.empty
                    else 0.0,
                }
            )
            minute_rows.append({"key": rec.key, **minute_m})
            if not camps.empty:
                y = camps.groupby(camps["exit_ts"].dt.year).agg(n=("net_usd", "size"), net_usd=("net_usd", "sum")).reset_index()
                y = y.rename(columns={"exit_ts": "year"})
                y["key"] = rec.key
                yearly_frames.append(y)
                seq = camps.groupby("campaign_seq_in_range").agg(n=("net_usd", "size"), net_usd=("net_usd", "sum"), avg_r=("r_mult", "mean")).reset_index()
                seq["key"] = rec.key
                seq_frames.append(seq)
        matrix = pd.DataFrame(extra_rows)
        if target_risk is None:
            target_risk = 1269.0
        for rec in matrix.itertuples(index=False):
            cr = constant_r(camps_by[rec.key], target_risk)
            const_rows.append(
                {
                    "key": rec.key,
                    "native_net": rec.net_usd,
                    "target_risk_usd": target_risk,
                    "const_net": float(cr["const_net"].sum()) if not cr.empty else 0.0,
                    "const_trades": int(len(cr)),
                }
            )
        cap1 = matrix[matrix.key == "A_cap1"].iloc[0]
        cap3 = matrix[matrix.key == "C_cap3"].iloc[0]
        skip2 = matrix[matrix.key == "D_skip2"].iloc[0]
        ka_ok = (
            int(cap1.trades) == KA["cap1"]["trades"]
            and abs(float(cap1.net_usd) - KA["cap1"]["net"]) < 1.0
            and abs(float(cap1.stress_dd_usd) - KA["cap1"]["stress"]) < 1.0
        )
        cap3_camps = camps_by["C_cap3"]
        seq2_ref = cap3_camps[cap3_camps.campaign_seq_in_range == 2]
        seq3_ref = cap3_camps[cap3_camps.campaign_seq_in_range == 3]
        matched = matched_second(
            cap3_camps,
            camps_by.get("F_cap3_shift2_matched_S1", pd.DataFrame()),
            load_shadow_campaigns(OUT / "states" / "F_cap3_shift2_matched_S1"),
        )
        matched.to_csv(OUT / "SECOND_CAMPAIGN_MATCHED.csv", index=False)
        missed = matched[matched["class"].isin(["missed_winner", "avoided_loser"]) | (matched["shifted_fill"] == 0)]
        missed.to_csv(OUT / "MISSED_OPPORTUNITIES.csv", index=False)
        seq_attr = pd.concat(seq_frames, ignore_index=True) if seq_frames else pd.DataFrame()
        seq_attr.to_csv(OUT / "CAMPAIGN_SEQUENCE_ATTRIBUTION.csv", index=False)
        pd.DataFrame(const_rows).to_csv(OUT / "CONSTANT_R_COMPARISON.csv", index=False)
        yearly = pd.concat(yearly_frames, ignore_index=True) if yearly_frames else pd.DataFrame()
        yearly.to_csv(OUT / "YEARLY.csv", index=False)
        pd.DataFrame(minute_rows).to_csv(OUT / "MINUTE_MTM_AUDIT.csv", index=False)
        matrix.to_csv(OUT / "CONFIGURATION_MATRIX.csv", index=False)
        matrix.to_csv(OUT / "summary.csv", index=False)

        # playback
        picks = []
        wanted = [
            "loser_to_winner",
            "missed_winner",
            "both_losing_or_worse",
            "improved_loss",
            "avoided_loser",
        ]
        for name in wanted:
            sub = matched[matched["class"] == name]
            if not sub.empty:
                picks.append(sub.head(8))
        # MAE / risk improvement among both fills
        both = matched[matched.both_fill == 1]
        if not both.empty:
            picks.append(both[both.shifted_mae < both.orig_mae].head(8))
            picks.append(both[both.shifted_stop_dist < both.orig_stop_dist].head(8))
        unfilled = matched[matched.shifted_fill == 0]
        if not unfilled.empty:
            picks.append(unfilled.head(10))
        gallery = pd.concat(picks, ignore_index=True).drop_duplicates("range_seq") if picks else matched.head(50)
        if len(gallery) < 50:
            extra = matched[~matched.range_seq.isin(gallery.range_seq)].head(50 - len(gallery))
            gallery = pd.concat([gallery, extra], ignore_index=True)
        gallery = gallery.head(max(50, len(gallery)))
        manifest = []
        # pandas itertuples renames the reserved column "class" to "_29".
        for i, rec in enumerate(gallery.to_dict("records"), start=1):
            fname = "matched_%03d_r%s.png" % (i, int(rec["range_seq"]))
            plot_matched(
                hourly,
                p75,
                pd.Series(rec),
                OUT / "playback" / fname,
                "%s range %s" % (rec["class"], int(rec["range_seq"])),
            )
            manifest.append(
                {
                    "idx": i,
                    "class": rec["class"],
                    "range_seq": int(rec["range_seq"]),
                    "chart": fname,
                    "delta_net": rec["delta_net"],
                }
            )
        pd.DataFrame(manifest).to_csv(OUT / "playback" / "chart_manifest.csv", index=False)
        (OUT / "playback" / "INDEX.md").write_text(
            "# Matched second-campaign playback\n\n"
            + "\n".join("- [%s](%s) %s range %s" % (r["chart"], r["chart"], r["class"], r["range_seq"]) for r in manifest)
            + "\n",
            encoding="utf-8",
        )

        fig, ax = plt.subplots(figsize=(12, 5))
        for key, color in (
            ("A_cap1", "#1f4e79"),
            ("C_cap3", "#c0392b"),
            ("D_skip2", "#1e8449"),
            ("F_cap3_shift2_independent_S1", "#8e44ad"),
        ):
            path = Path(matrix[matrix.key == key].iloc[0].equity_curve_path)
            if path.exists():
                eq = pd.read_csv(path)
                eq["ts"] = pd.to_datetime(eq["ts"], utc=True).dt.tz_convert(NY)
                ax.plot(eq["ts"], pd.to_numeric(eq["close_equity_points"], errors="coerce") * POINT_VALUE, label=key, color=color)
        ax.legend()
        ax.set_title("Hourly close equity")
        fig.savefig(OUT / "charts" / "config_equity.png", dpi=135, bbox_inches="tight")
        plt.close(fig)
        fig, ax = plt.subplots(figsize=(12, 5))
        for key, color in (
            ("A_cap1", "#1f4e79"),
            ("C_cap3", "#c0392b"),
            ("D_skip2", "#1e8449"),
            ("F_cap3_shift2_independent_S1", "#8e44ad"),
        ):
            path = Path(matrix[matrix.key == key].iloc[0].equity_curve_path)
            if path.exists():
                eq = pd.read_csv(path)
                eq["ts"] = pd.to_datetime(eq["ts"], utc=True).dt.tz_convert(NY)
                close = pd.to_numeric(eq["close_equity_points"], errors="coerce") * POINT_VALUE
                ax.plot(eq["ts"], close - close.cummax(), label=key, color=color)
        ax.legend()
        ax.set_title("Hourly close drawdown")
        fig.savefig(OUT / "charts" / "config_drawdown.png", dpi=135, bbox_inches="tight")
        plt.close(fig)

        boot = bootstrap_seq(seq2_ref)
        stance = decide(matrix, matched)
        frow = matrix[matrix.key == "F_cap3_shift2_independent_S1"].iloc[0]
        ka_lines = [
            "# KNOWN_ANSWER_RECONCILIATION",
            "",
            "Cap1 held: **%s** (%s / $%s / $%s / N/S %.2f)."
            % (ka_ok, int(cap1.trades), fmt_money(cap1.net_usd), fmt_money(cap1.stress_dd_usd), float(cap1.ns)),
            "Cap2: %s / $%s / $%s / N/S %.2f."
            % (int(matrix[matrix.key == "B_cap2"].iloc[0].trades), fmt_money(matrix[matrix.key == "B_cap2"].iloc[0].net_usd), fmt_money(matrix[matrix.key == "B_cap2"].iloc[0].stress_dd_usd), float(matrix[matrix.key == "B_cap2"].iloc[0].ns)),
            "Cap3: %s / $%s / $%s / N/S %.2f."
            % (int(cap3.trades), fmt_money(cap3.net_usd), fmt_money(cap3.stress_dd_usd), float(cap3.ns)),
            "Skip2: %s / $%s / $%s / N/S %.2f."
            % (int(skip2.trades), fmt_money(skip2.net_usd), fmt_money(skip2.stress_dd_usd), float(skip2.ns)),
            "Cap3 seq2: n=%d net $%s (reference 448 / −$13,550)." % (len(seq2_ref), fmt_money(seq2_ref.net_usd.sum()) if len(seq2_ref) else 0),
            "Cap3 seq3: n=%d net $%s (reference 240 / $32,464)." % (len(seq3_ref), fmt_money(seq3_ref.net_usd.sum()) if len(seq3_ref) else 0),
            "Cap1 minute stress: $%s (reference −$38,719)." % fmt_money(cap1.minute_stress_dd_usd),
            "",
        ]
        (OUT / "KNOWN_ANSWER_RECONCILIATION.md").write_text("\n".join(ka_lines) + "\n", encoding="utf-8")

        class_counts = matched["class"].value_counts().to_dict() if not matched.empty else {}
        robust = [
            "# ROBUSTNESS_AUDIT",
            "",
            "2024+ is selection-conditioned and is not untouched validation.",
            "Inherited Monday OR shift remained frozen. No XAUUSD shift-magnitude optimization.",
            "",
            "Cap3 seq2 bootstrap mean p05/p50/p95: %.1f / %.1f / %.1f. Fraction mean<0: %.1f%%."
            % (boot["mean_p05"], boot["mean_p50"], boot["mean_p95"], 100.0 * boot["frac_mean_lt_0"]),
            "Matched shifted seq2 classes: %s" % class_counts,
            "F independent S1 refresh net $%s. Cap1 refresh $%s. Skip2 refresh $%s."
            % (fmt_money(frow.refresh_net_usd), fmt_money(cap1.refresh_net_usd), fmt_money(skip2.refresh_net_usd)),
            "Fee $7/side F net $%s. Financing 1bp both-pay F $%s."
            % (fmt_money(frow.fee7_net), fmt_money(frow.fin_1bp_both_pay)),
            "",
        ]
        (OUT / "ROBUSTNESS_AUDIT.md").write_text("\n".join(robust) + "\n", encoding="utf-8")

        report = [
            "# FINAL_REPORT",
            "",
            "Research only. No demo or production change.",
            "Known-answer cap1 held: **%s**." % ka_ok,
            "Inherited shift: Monday OR opposite-extreme second chance after a failed campaign 1. See `SHIFT_FORMULA.md`.",
            "S3 omitted: Monday OR has no distinct shifted structural stop.",
            "",
            "## Configuration matrix",
            "",
            "| Book | Trades | Seq2 | Net | Hourly stress | Minute stress | N/S | 2024+ |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for rec in matrix.itertuples(index=False):
            report.append(
                "| %s | %d | %d | $%s | $%s | $%s | %.2f | $%s |"
                % (
                    rec.label,
                    int(rec.trades),
                    int(rec.seq2),
                    fmt_money(rec.net_usd),
                    fmt_money(rec.stress_dd_usd),
                    fmt_money(rec.minute_stress_dd_usd),
                    float(rec.ns),
                    fmt_money(rec.refresh_net_usd),
                )
            )
        report += [
            "",
            "## Matched original second campaigns",
            "",
            "Original seq2 n=%d expectancy $%.1f. Shifted matched expectancy per original opportunity $%.1f."
            % (
                len(matched),
                float(matched.orig_net.mean()) if len(matched) else 0.0,
                float(matched.shifted_net.mean()) if len(matched) else 0.0,
            ),
            "Classes: %s" % class_counts,
            "",
            "## Decision",
            "",
            "**%s**" % stance,
            "",
            "Do not promote on historical net or N/S alone. 2024+ remains selection-conditioned.",
            "Hub: `live/state/xauusd_hourly_p75_shifted_second_campaign/`.",
        ]
        (OUT / "FINAL_REPORT.md").write_text("\n".join(report) + "\n", encoding="utf-8")
        (OUT / "SUMMARY.md").write_text("\n".join(report) + "\n", encoding="utf-8")
        email = "\n".join(
            [
                "XAUUSD hourly P75 shifted second-campaign study complete.",
                "Hub: live/state/xauusd_hourly_p75_shifted_second_campaign/",
                "KA cap1 held: %s / $%s / $%s / N/S %.2f" % (int(cap1.trades), fmt_money(cap1.net_usd), fmt_money(cap1.stress_dd_usd), float(cap1.ns)),
                "F independent S1: %s / $%s / hourly $%s / minute $%s / N/S %.2f"
                % (int(frow.trades), fmt_money(frow.net_usd), fmt_money(frow.stress_dd_usd), fmt_money(frow.minute_stress_dd_usd), float(frow.ns)),
                "Stance: %s" % stance,
                "Research only. No demo change.",
            ]
        )
        (OUT / "EMAIL.txt").write_text(email + "\n", encoding="utf-8")
        (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "stance": stance, "ka_ok": ka_ok}, indent=2) + "\n", encoding="utf-8")
        complete_run(
            run_id,
            net_usd=float(frow.net_usd),
            stress_dd_usd=float(frow.stress_dd_usd),
            ns=float(frow.ns),
            trades=int(frow.trades),
            equity_curve_path=Path(frow.equity_curve_path),
            meta={"trial_id": trial_id, "stance": stance, "ka_ok": ka_ok},
        )
        log_run(
            run_class="broker_like",
            variant_slug="xauusd_hourly_p75_shifted_seq2_F_S1",
            instrument=SYMBOL,
            hub_path=str(OUT.relative_to(REPO)),
            net_usd=float(frow.net_usd),
            stress_dd_usd=float(frow.stress_dd_usd),
            ns=float(frow.ns),
            trades=int(frow.trades),
            notes="principal F cap3 shift2 independent S1",
        )
        mark_dsr_complete(trial_id)
        if args.email:
            send_email(
                subject="potions: XAUUSD hourly P75 shifted second-campaign study complete",
                body=email,
                attachments=[OUT / "charts" / "config_equity.png"],
            )
        print(email, flush=True)
        return 0
    except Exception:
        err = traceback.format_exc()
        print(err, flush=True)
        try:
            fail_run(run_id, notes=err[-4000:])
        except Exception:
            pass
        try:
            send_email(subject="potions: XAUUSD hourly P75 shifted second-campaign study FAILED", body=err[-4000:])
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
