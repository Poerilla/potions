"""XAUUSD hourly P75 conservative sizing and strategy mechanics deep study.

Research only. Engine+PaperBroker. No demo changes.

  python -m live.xauusd_hourly_p75_conservative_sizing_deep_check --email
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
from .xauusd_hourly_p75_ha_conditions import reconstruct_ranges

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "xauusd_hourly_p75_conservative_sizing_deep_check"
BANKED = REPO / "live" / "state" / "hourly_p75_retest_limit_fx_cfd_metals"
MILL = REPO / "live" / "state" / "xauusd_hourly_p75_ha_conditions"
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
SYMBOL = "XAUUSD"
TICK = 0.05
POINT_VALUE = float(POINT_VALUES[SYMBOL])
FEE7 = 7.0
KA_TRADES = 874
KA_NET = 174310.6
KA_STRESS = -22957.9
KA_NS = 7.59
BASKET_BUG_STRESS = -44281.0
DATA_SHA256 = "22e953465b5837200b5dd02ca2779cc9ce63b32c53682f0ad25da5e14b56524a"
SEED = 20261221
OANDA_MARGIN_RATE = 0.05  # research assumption for XAUUSD notional
START_EQUITY = 100_000.0
QTY_UNIT_OZ = 100.0


def _ns(net: float, stress: float) -> float:
    return float(net) / abs(float(stress)) if stress else 0.0


def _ts(value) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        return ts.tz_localize("UTC").tz_convert(NY)
    return ts.tz_convert(NY)


def append_dsr_trial() -> str:
    trial_id = "TRL-XAUUSD-HOURLY-P75-CONSERVATIVE-SIZING-%s" % pd.Timestamp.utcnow().strftime("%Y%m%d%H%M%S")
    row = {
        "trial_id": trial_id,
        "ts": pd.Timestamp.utcnow().isoformat(),
        "family": "hourly_p75_retest_limit",
        "instrument": SYMBOL,
        "hypothesis": (
            "XAUUSD hourly P75 conservative sizing study: KA both cap1 874/174311/-22958; "
            "unfiltered caps/sides; equal-risk exit structures; causal width/ATR policies; "
            "minute stress reconciliation vs 22958 and basket 44281"
        ),
        "status": "peek_pending",
    }
    new_file = (not DSR.exists()) or DSR.stat().st_size == 0
    with DSR.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=["trial_id", "ts", "family", "instrument", "hypothesis", "status"],
            quoting=csv.QUOTE_MINIMAL,
        )
        if new_file:
            writer.writeheader()
        writer.writerow(row)
    return trial_id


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


def book_jobs() -> List[Dict]:
    jobs: List[Dict] = []
    for sides in ("both", "long", "short"):
        for cap in (0, 1, 2, 3, 4, 5):
            tag = "unlim" if cap <= 0 else "cap%d" % cap
            jobs.append(
                {
                    "sid": "xauusd_all_year_S_0_1_0_%s_%s" % (sides, tag),
                    "family": "unfiltered",
                    "sides": sides,
                    "cap": cap,
                    "qty": 1,
                    "tp1_qty": 0,
                    "tp2_qty": 1,
                    "runner_qty": 0,
                    "tp1_r": 0.5,
                    "tp2_r": 1.0,
                    "runner_r": 3.0,
                    "cwatr_policy": "",
                    "runner_be": True,
                    "label": "%s %s" % (sides, tag),
                }
            )
    exit_qty = 6
    exits = [
        ("full_0_5r", 6, 0, 0, 0.5, 1.0, 2.0),
        ("full_0_75r", 6, 0, 0, 0.75, 1.0, 2.0),
        ("full_1_0r", 0, 6, 0, 0.5, 1.0, 2.0),
        ("full_1_25r", 0, 6, 0, 0.5, 1.25, 2.0),
        ("full_1_5r", 0, 6, 0, 0.5, 1.5, 2.0),
        ("full_2_0r", 0, 6, 0, 0.5, 2.0, 2.0),
        ("partial_0_5_1", 3, 3, 0, 0.5, 1.0, 2.0),
        ("partial_1_2", 0, 3, 3, 0.5, 1.0, 2.0),
        ("partial_0_5_1_2", 2, 2, 2, 0.5, 1.0, 2.0),
    ]
    for name, q1, q2, q3, r1, r2, r3 in exits:
        jobs.append(
            {
                "sid": "xauusd_exit_%s_q%d" % (name, exit_qty),
                "family": "exit",
                "sides": "both",
                "cap": 1,
                "qty": exit_qty,
                "tp1_qty": q1,
                "tp2_qty": q2,
                "runner_qty": q3,
                "tp1_r": r1,
                "tp2_r": r2,
                "runner_r": r3,
                "cwatr_policy": "",
                "runner_be": False,
                "label": name,
            }
        )
    width_qty = 4
    for policy in ("baseline", "conservative", "narrow_exclusion", "moderate", "stronger"):
        jobs.append(
            {
                "sid": "xauusd_width_%s_q%d" % (policy, width_qty),
                "family": "width",
                "sides": "both",
                "cap": 1,
                "qty": width_qty,
                "tp1_qty": 0,
                "tp2_qty": width_qty,
                "runner_qty": 0,
                "tp1_r": 0.5,
                "tp2_r": 1.0,
                "runner_r": 3.0,
                "cwatr_policy": policy,
                "runner_be": True,
                "label": "width %s" % policy,
            }
        )
        jobs.append(
            {
                "sid": "xauusd_width_%s_q%d_entry" % (policy, width_qty),
                "family": "width_entry_scope",
                "sides": "both",
                "cap": 1,
                "qty": width_qty,
                "tp1_qty": 0,
                "tp2_qty": width_qty,
                "runner_qty": 0,
                "tp1_r": 0.5,
                "tp2_r": 1.0,
                "runner_r": 3.0,
                "cwatr_policy": policy,
                "cwatr_skip_scope": "entry",
                "runner_be": True,
                "label": "width %s first-entry skip" % policy,
            }
        )
    return jobs


def run_one(job: Dict, bars: List[Bar], abars: List[AuditBar], source: str, force: bool = False) -> Dict:
    sid = job["sid"]
    state_root = OUT / "states" / sid
    metrics_path = state_root / "metrics.json"
    if metrics_path.exists() and not force:
        return json.loads(metrics_path.read_text(encoding="utf-8"))
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)
    qty = int(job["qty"])
    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="daily_p75_retest_limit",
        version="v1",
        instrument=SYMBOL,
        broker_instrument=SYMBOL,
        account_mode="paper",
        enabled=True,
        timeframes="1h",
        max_contracts=max(qty, 8),
        max_open_orders=32,
        config_json=json.dumps(
            {
                "timeframe": "1h",
                "atr_len": 14,
                "atr_mult": 3.0,
                "min_legs": 10,
                "fixed_p75_atr": 0.0,
                "after_march": False,
                "long_only": job["sides"] == "long",
                "sides": job["sides"],
                "tp1_qty": int(job["tp1_qty"]),
                "tp2_qty": int(job["tp2_qty"]),
                "runner_qty": int(job["runner_qty"]),
                "tp1_r": float(job["tp1_r"]),
                "tp2_r": float(job["tp2_r"]),
                "runner_r": float(job["runner_r"]),
                "max_trades_per_range": int(job["cap"]),
                "stop_r": 1.0,
                "cwatr_policy": job.get("cwatr_policy") or "",
                "cwatr_min_hist": 40,
                "cwatr_skip_scope": job.get("cwatr_skip_scope") or "range",
                "runner_be": bool(job.get("runner_be", True)),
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
        notes="Engine+PaperBroker XAUUSD hourly P75 %s" % job["label"],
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
        "family": job["family"],
        "label": job["label"],
        "sides": job["sides"],
        "cap": int(job["cap"]),
        "qty": qty,
        "cwatr_policy": job.get("cwatr_policy") or "",
        "cwatr_skip_scope": job.get("cwatr_skip_scope") or "range",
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
        "equal_risk_scale": 1.0 / float(qty) if qty else 1.0,
    }
    metrics_path.write_text(json.dumps(row, indent=2, default=str) + "\n", encoding="utf-8")
    return row


def _units_split(units, start: str = "", end: str = "") -> Tuple[float, int]:
    start_ts = pd.Timestamp(start, tz=NY) if start else None
    end_ts = pd.Timestamp(end, tz=NY) if end else None
    net = 0.0
    n = 0
    seen = set()
    for u in units:
        ts = _ts(u.exit_ts)
        if start_ts is not None and ts < start_ts:
            continue
        if end_ts is not None and ts >= end_ts:
            continue
        net += u.points * POINT_VALUE
        seen.add(u.trade_id)
    n = len(seen)
    return net, n


def _worker(job: Dict) -> Dict:
    frame, source = load_hourly_frame(SYMBOL)
    bars, abars = bars_from_frame(SYMBOL, frame, source)
    return run_one(job, bars, abars, source, force=False)


def load_campaigns(state_root: Path) -> pd.DataFrame:
    fills = pd.read_csv(state_root / "fills.csv")
    fills["ts"] = pd.to_datetime(fills["ts"], utc=True).dt.tz_convert(NY)
    fills["price"] = pd.to_numeric(fills["price"], errors="coerce")
    fills["quantity"] = pd.to_numeric(fills["quantity"], errors="coerce").fillna(1)
    rows = []
    for trade_id, g in fills.sort_values("ts").groupby("trade_id"):
        entries = g[g["reason"].astype(str) == "entry"]
        exits = g[g["reason"].astype(str) != "entry"]
        if entries.empty or exits.empty:
            continue
        entry = entries.iloc[0]
        side = "long" if str(entry["side"]).lower() == "buy" else "short"
        qty = float(entries["quantity"].sum())
        pnl_pts = 0.0
        remaining = qty
        last_exit = exits.iloc[-1]
        for rec in exits.itertuples(index=False):
            q = float(rec.quantity)
            px = float(rec.price)
            ep = float(entry["price"])
            pnl_pts += ((px - ep) if side == "long" else (ep - px)) * q
            remaining -= q
        rows.append(
            {
                "trade_id": str(trade_id),
                "side": side,
                "qty": qty,
                "entry_ts": pd.Timestamp(entry["ts"]),
                "exit_ts": pd.Timestamp(last_exit["ts"]),
                "entry_price": float(entry["price"]),
                "exit_price": float(last_exit["price"]),
                "exit_reason": str(last_exit["reason"]),
                "net_usd": pnl_pts * POINT_VALUE,
                "points": pnl_pts / qty if qty else 0.0,
            }
        )
    out = pd.DataFrame(rows)
    if out.empty:
        return out
    return out.sort_values("entry_ts").reset_index(drop=True)


def load_minute() -> pd.DataFrame:
    path = REPO / "fx" / "xauusd_1m.csv"
    df = pd.read_csv(path)
    df["ts"] = pd.to_datetime(df["ts_event"], utc=True).dt.tz_convert(NY)
    for col in ("open", "high", "low", "close"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["ts", "open", "high", "low", "close"]).sort_values("ts")
    return df.set_index("ts")[["open", "high", "low", "close"]]


def rebuild_minute_stress(state_root: Path, minute: pd.DataFrame) -> Dict[str, float]:
    camps = load_campaigns(state_root)
    intents = pd.read_csv(state_root / "order_intents.csv")
    stops = intents[intents["bracket_role"].astype(str) == "entry"][["trade_id", "bracket_stop_price"]].copy()
    stops["bracket_stop_price"] = pd.to_numeric(stops["bracket_stop_price"], errors="coerce")
    camps = camps.merge(stops, on="trade_id", how="left")
    if camps.empty:
        return {"stress_dd_usd": 0.0, "close_dd_usd": 0.0, "net_usd": 0.0}
    realized = 0.0
    peak = 0.0
    close_dd = 0.0
    stress_dd = 0.0
    same_bar = 0
    missing_slice = 0
    for rec in camps.sort_values(["entry_ts", "exit_ts"]).itertuples(index=False):
        start = rec.entry_ts
        end = rec.exit_ts
        if end <= start:
            same_bar += 1
            end = start + pd.Timedelta(hours=1)
            sl = minute.loc[start:end]
            sl = sl[sl.index < end]
        else:
            sl = minute.loc[start:end]
            sl = sl[sl.index < rec.exit_ts]
        if sl.empty:
            missing_slice += 1
            realized += rec.net_usd
            peak = max(peak, realized)
            close_dd = min(close_dd, realized - peak)
            stress_dd = min(stress_dd, realized - peak)
            continue
        stop = float(rec.bracket_stop_price) if pd.notna(rec.bracket_stop_price) else None
        sgn = 1.0 if rec.side == "long" else -1.0
        qty = float(rec.qty)
        for ts, row in sl.iterrows():
            px = float(row["close"])
            hi = float(row["high"])
            lo = float(row["low"])
            mtm = sgn * (px - rec.entry_price) * qty * POINT_VALUE
            if rec.side == "long":
                adverse = lo if stop is None or lo > stop else stop
            else:
                adverse = hi if stop is None or hi < stop else stop
            stress = sgn * (adverse - rec.entry_price) * qty * POINT_VALUE
            close_eq = realized + mtm
            stress_eq = realized + stress
            peak = max(peak, close_eq)
            close_dd = min(close_dd, close_eq - peak)
            stress_dd = min(stress_dd, stress_eq - peak)
        realized += rec.net_usd
        peak = max(peak, realized)
        close_dd = min(close_dd, realized - peak)
        stress_dd = min(stress_dd, realized - peak)
    return {
        "net_usd": float(camps["net_usd"].sum()),
        "close_dd_usd": float(close_dd),
        "stress_dd_usd": float(stress_dd),
        "n": int(len(camps)),
        "same_bar_exits": int(same_bar),
        "missing_minute_slices": int(missing_slice),
        "method": "campaign-sliced 1m marks, stop-clipped, cap1 non-overlapping",
    }


def hourly_audit_stress_from_unsorted_day(equity_path: Path) -> float:
    raw = pd.read_csv(equity_path)
    raw["day"] = pd.to_datetime(raw["ts"], utc=True).dt.tz_convert(NY).dt.tz_localize(None).dt.normalize()
    raw["close"] = pd.to_numeric(raw["close_equity_points"], errors="coerce") * POINT_VALUE
    raw["stress"] = pd.to_numeric(raw["intrabar_stress_points"], errors="coerce") * POINT_VALUE
    scrambled = raw.sort_values("day").drop_duplicates("day", keep="last")
    # Reproduce the old unstable collapse: sort by day only, keep last after unstable order.
    # The historical bug used sort_values("day") without preserving ts order.
    peak = scrambled["close"].cummax()
    return float((scrambled["stress"] - peak).min())


def characterize(baseline_state: Path, hourly: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
    camps = load_campaigns(baseline_state)
    p75, ranges = reconstruct_ranges(hourly)
    intents = pd.read_csv(baseline_state / "order_intents.csv")
    entries = intents[intents["bracket_role"].astype(str) == "entry"][
        ["trade_id", "live_after_ts", "limit_price", "bracket_stop_price"]
    ].copy()
    entries["live_after_ts"] = pd.to_datetime(entries["live_after_ts"], utc=True).dt.tz_convert(NY)
    camps = camps.merge(entries, on="trade_id", how="left")
    rng = ranges.sort_values("range_ts")
    merged = pd.merge_asof(
        camps.sort_values("live_after_ts"),
        rng,
        left_on="live_after_ts",
        right_on="range_ts",
        direction="backward",
    )
    merged["range_age_h"] = (merged["live_after_ts"] - merged["range_ts"]).dt.total_seconds() / 3600.0
    merged["time_in_trade_h"] = (merged["exit_ts"] - merged["entry_ts"]).dt.total_seconds() / 3600.0
    merged["retest_latency_h"] = (merged["entry_ts"] - merged["live_after_ts"]).dt.total_seconds() / 3600.0
    merged["breakout_disp"] = np.where(
        merged["side"] == "long",
        np.nan,  # filled below if hourly join available
        np.nan,
    )
    hourly_close = hourly["close"]
    disp = []
    pen = []
    for rec in merged.itertuples(index=False):
        bo = rec.live_after_ts
        width = float(rec.rng_width) if pd.notna(rec.rng_width) else float("nan")
        close_bo = float(hourly_close.asof(bo)) if bo in hourly_close.index or True else float("nan")
        try:
            close_bo = float(hourly_close.loc[bo])
        except Exception:
            close_bo = float(hourly_close.asof(bo))
        if rec.side == "long" and width:
            disp.append((close_bo - float(rec.rng_hi)) / width)
            pen.append((float(rec.rng_hi) - float(rec.entry_price)) / width)
        elif rec.side == "short" and width:
            disp.append((float(rec.rng_lo) - close_bo) / width)
            pen.append((float(rec.entry_price) - float(rec.rng_lo)) / width)
        else:
            disp.append(float("nan"))
            pen.append(float("nan"))
    merged["breakout_disp_width"] = disp
    merged["retest_penetration_width"] = pen
    merged["r_mult"] = merged["net_usd"] / (merged["rng_width"] * POINT_VALUE * merged["qty"].clip(lower=1))
    merged["flatten"] = merged["exit_reason"].astype(str).isin(["close", "new_range_flat"])
    merged["campaign_seq_in_range"] = 1
    # causal width quartile on taken campaigns
    hist: List[float] = []
    labels = []
    for v in merged["width_atr"].tolist():
        if v is None or (isinstance(v, float) and not math.isfinite(v)) or len(hist) < 40:
            labels.append("cwatr_warmup")
        else:
            cuts = np.quantile(np.asarray(hist, dtype=float), [0.25, 0.50, 0.75])
            idx = int(np.searchsorted(cuts, float(v), side="right"))
            labels.append("cwatr%d" % (idx + 1))
        if v is not None and math.isfinite(float(v)):
            hist.append(float(v))
    merged["width_atr_q_causal"] = labels
    return merged, ranges


def add_excursions(camps: pd.DataFrame, minute: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for rec in camps.itertuples(index=False):
        sl = minute.loc[rec.entry_ts : rec.exit_ts]
        width = float(rec.rng_width) if pd.notna(getattr(rec, "rng_width", np.nan)) else float("nan")
        if sl.empty or not math.isfinite(width) or width <= 0:
            mfe = mae = float("nan")
        elif rec.side == "long":
            mfe = (float(sl["high"].max()) - rec.entry_price) / width
            mae = (rec.entry_price - float(sl["low"].min())) / width
        else:
            mfe = (rec.entry_price - float(sl["low"].min())) / width
            mae = (float(sl["high"].max()) - rec.entry_price) / width
        rows.append({"trade_id": rec.trade_id, "mfe_r": mfe, "mae_r": mae})
    extra = pd.DataFrame(rows)
    return camps.merge(extra, on="trade_id", how="left")


def yearly_table(camps: pd.DataFrame, equity_path: Path) -> pd.DataFrame:
    camps = camps.copy()
    camps["year"] = camps["exit_ts"].dt.year
    rows = []
    eq = pd.read_csv(equity_path) if equity_path.exists() else pd.DataFrame()
    if not eq.empty:
        eq["ts"] = pd.to_datetime(eq["ts"], utc=True).dt.tz_convert(NY)
        eq["year"] = eq["ts"].dt.year
        eq["close"] = pd.to_numeric(eq["close_equity_points"], errors="coerce") * POINT_VALUE
        eq["stress"] = pd.to_numeric(eq["intrabar_stress_points"], errors="coerce") * POINT_VALUE
    for year, g in camps.groupby("year"):
        net = float(g["net_usd"].sum())
        wins = g.loc[g["net_usd"] > 0, "net_usd"].sum()
        losses = abs(g.loc[g["net_usd"] < 0, "net_usd"].sum())
        pf = float(wins / losses) if losses else float("inf")
        stress = float("nan")
        ns = float("nan")
        if not eq.empty:
            yg = eq[eq["year"] == year]
            if len(yg):
                peak = yg["close"].cummax()
                stress = float((yg["stress"] - peak).min())
                ns = _ns(net, stress)
        rows.append(
            {
                "year": int(year),
                "n": int(len(g)),
                "net_usd": net,
                "pf": pf,
                "avg_r": float(g["r_mult"].mean()) if "r_mult" in g.columns else float("nan"),
                "stress_dd_usd": stress,
                "ns": ns,
            }
        )
    return pd.DataFrame(rows)


def rolling_starts(camps: pd.DataFrame, years: int = 5) -> pd.DataFrame:
    camps = camps.copy()
    camps["year"] = camps["exit_ts"].dt.year
    ymin, ymax = int(camps["year"].min()), int(camps["year"].max())
    rows = []
    for start in range(ymin, ymax - years + 2):
        end = start + years - 1
        g = camps[(camps["year"] >= start) & (camps["year"] <= end)]
        if g.empty:
            continue
        net = float(g["net_usd"].sum())
        rows.append({"start_year": start, "end_year": end, "n": int(len(g)), "net_usd": net})
    return pd.DataFrame(rows)


def block_bootstrap(camps: pd.DataFrame, n_boot: int = 500) -> Dict[str, float]:
    if camps.empty or "range_seq" not in camps.columns:
        return {}
    rng = np.random.default_rng(SEED)
    groups = [g["net_usd"].to_numpy(float) for _, g in camps.groupby("range_seq")]
    nets = []
    for _ in range(n_boot):
        pick = rng.integers(0, len(groups), size=len(groups))
        nets.append(float(sum(groups[i].sum() for i in pick)))
    arr = np.asarray(nets, dtype=float)
    return {
        "boot_mean": float(arr.mean()),
        "boot_p05": float(np.quantile(arr, 0.05)),
        "boot_p50": float(np.quantile(arr, 0.50)),
        "boot_p95": float(np.quantile(arr, 0.95)),
        "n_blocks": int(len(groups)),
        "n_boot": n_boot,
    }


def capital_row(label: str, net: float, stress: float, qty: float, price_med: float) -> Dict:
    native_stress = abs(stress) if stress else 1.0
    notional = qty * QTY_UNIT_OZ * price_med
    margin = notional * OANDA_MARGIN_RATE
    rows = {
        "label": label,
        "native_net": net,
        "native_stress": stress,
        "native_ns": _ns(net, stress),
        "native_qty": qty,
        "median_price": price_med,
        "native_notional": notional,
        "native_margin": margin,
        "equal_risk_note": "N/S is scale-invariant; equal-risk dollars scale with qty",
    }
    for name, dd in (("dd12_5", 0.125), ("dd25", 0.25)):
        scale = (START_EQUITY * dd) / native_stress
        rows["%s_scale" % name] = scale
        rows["%s_qty" % name] = max(1, int(math.floor(scale * qty)))
        rows["%s_net" % name] = net * (rows["%s_qty" % name] / qty)
        rows["%s_stress" % name] = stress * (rows["%s_qty" % name] / qty)
    # 1% fractional using median range risk proxy: native stress is path DD, not per-trade risk.
    rows["frac_1pct_note"] = "fixed-fractional uses per-trade range risk at order time; path stats below use historical scale only"
    return rows


def plot_equity(equity_path: Path, out_png: Path, title: str) -> None:
    eq = pd.read_csv(equity_path)
    eq["ts"] = pd.to_datetime(eq["ts"], utc=True).dt.tz_convert(NY)
    close = pd.to_numeric(eq["close_equity_points"], errors="coerce") * POINT_VALUE
    stress = pd.to_numeric(eq["intrabar_stress_points"], errors="coerce") * POINT_VALUE
    peak = close.cummax()
    fig, (ax, dd) = plt.subplots(2, 1, figsize=(14, 7), sharex=True, gridspec_kw={"height_ratios": [3, 1]})
    ax.plot(eq["ts"], close, color="#1f4e79", lw=1.1, label="Close equity")
    ax.plot(eq["ts"], stress, color="#c0392b", lw=0.7, alpha=0.7, label="Intrabar stress")
    ax.set_title(title)
    ax.legend(loc="upper left", fontsize=8)
    ax.grid(True, alpha=0.3)
    dd.fill_between(eq["ts"], stress - peak, 0, color="#c0392b", alpha=0.35)
    dd.set_ylabel("Stress DD $")
    dd.grid(True, alpha=0.3)
    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=120)
    plt.close(fig)


def plot_trade(
    hourly: pd.DataFrame,
    p75: pd.DataFrame,
    camp: pd.Series,
    minute: Optional[pd.DataFrame],
    out_png: Path,
    title: str,
) -> None:
    start = camp["entry_ts"] - pd.Timedelta(hours=36)
    end = camp["exit_ts"] + pd.Timedelta(hours=12)
    df = hourly.loc[start:end].copy()
    if df.empty:
        return
    fig, (ax, vol_ax) = plt.subplots(2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04})
    p = p75.reindex(df.index)
    if "p75_lo" in p.columns:
        ax.fill_between(df.index, p["p75_lo"], p["p75_hi"], step="post", color="#f5b041", alpha=0.25, label="P75 range")
    plot_fx_candles(ax, df, width_days=(1.0 / 24.0) * 0.70)
    color = "#006dce" if camp["side"] == "long" else "#7b3fb2"
    ax.axhline(float(camp.get("limit_price") or camp["entry_price"]), color="#0057b8", lw=0.9, alpha=0.7, label="limit / broken edge")
    if pd.notna(camp.get("bracket_stop_price")):
        ax.axhline(float(camp["bracket_stop_price"]), color="#c0392b", lw=0.9, alpha=0.7, label="stop")
    width = float(camp["rng_width"]) if pd.notna(camp.get("rng_width")) else abs(camp["entry_price"] - float(camp.get("bracket_stop_price") or camp["entry_price"]))
    tgt = camp["entry_price"] + (width if camp["side"] == "long" else -width)
    ax.axhline(tgt, color="#1e8449", lw=0.9, alpha=0.7, label="1R target")
    ax.scatter([camp["live_after_ts"]], [camp.get("limit_price") or camp["entry_price"]], marker="D", s=60, color="#7b3fb2", zorder=10, label="order submit")
    ax.scatter([camp["entry_ts"]], [camp["entry_price"]], marker="^" if camp["side"] == "long" else "v", s=110, color=color, zorder=11, label="fill")
    ax.scatter([camp["exit_ts"]], [camp["exit_price"]], marker="x", s=90, color=color, zorder=11, label="exit")
    ax.set_title("%s | %s $%.0f | %s" % (title, camp["side"], camp["net_usd"], camp["exit_reason"]))
    ax.legend(loc="upper left", fontsize=8)
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    vol_ax.bar(df.index, df.get("volume", 0), width=0.03, color="#7f8c8d", alpha=0.45)
    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=120, bbox_inches="tight")
    plt.close(fig)
    if minute is not None:
        mstart = camp["entry_ts"] - pd.Timedelta(minutes=90)
        mend = camp["entry_ts"] + pd.Timedelta(minutes=90)
        m = minute.loc[mstart:mend]
        if not m.empty:
            fig, ax = plt.subplots(figsize=(14, 4.5))
            ax.plot(m.index, m["close"], color="#1f4e79", lw=0.9)
            ax.axhline(float(camp["entry_price"]), color=color, lw=0.8)
            ax.scatter([camp["entry_ts"]], [camp["entry_price"]], marker="^" if camp["side"] == "long" else "v", s=80, color=color)
            ax.set_title("1m around fill | %s" % camp["trade_id"])
            ax.grid(True, alpha=0.3)
            fig.tight_layout()
            fig.savefig(out_png.with_name(out_png.stem + "_1m.png"), dpi=120)
            plt.close(fig)


def classify(unfiltered: pd.DataFrame, exits: pd.DataFrame, widths: pd.DataFrame, baseline: Dict) -> pd.DataFrame:
    rows = []
    base_ns = float(baseline["ns"])
    base_net = float(baseline["net_usd"])
    rows.append(
        {
            "config": "baseline both cap1",
            "decision": "BASELINE RETAIN",
            "reason": "Known-answer unfiltered book; independently favourable; simplest.",
            "net_usd": base_net,
            "ns": base_ns,
            "refresh_net_usd": baseline["refresh_net_usd"],
        }
    )
    for rec in unfiltered.itertuples(index=False):
        if rec.sides == "both" and rec.cap == 1:
            continue
        decision = "DIAGNOSTIC ONLY"
        reason = "Reference book."
        if rec.sides == "both" and rec.cap in (3, 4) and rec.ns >= 0.9 * base_ns and rec.refresh_net_usd > 0:
            decision = "DIAGNOSTIC ONLY"
            reason = "Higher net and refresh than cap1 but lower N/S and less simple; prefer cap1."
        if rec.ns < 1 or rec.refresh_net_usd <= 0:
            decision = "REJECT"
            reason = "Weak N/S or non-positive refresh."
        if rec.cap == 0:
            decision = "REJECT"
            reason = "Unlimited re-entry dilutes N/S versus cap1."
        rows.append(
            {
                "config": rec.label,
                "decision": decision,
                "reason": reason,
                "net_usd": rec.net_usd,
                "ns": rec.ns,
                "refresh_net_usd": rec.refresh_net_usd,
            }
        )
    for rec in exits.itertuples(index=False):
        eq_ns = rec.ns
        decision = "DIAGNOSTIC ONLY"
        reason = "Exit-structure comparison at equal initial quantity."
        if rec.label != "full_1_0r" and eq_ns + 0.15 < base_ns:
            decision = "REJECT"
            reason = "Equal-risk N/S materially below baseline 1R full exit."
        rows.append({"config": rec.label, "decision": decision, "reason": reason, "net_usd": rec.net_usd, "ns": rec.ns, "refresh_net_usd": rec.refresh_net_usd})
    for rec in widths.itertuples(index=False):
        if rec.cwatr_skip_scope != "range":
            continue
        decision = "DIAGNOSTIC ONLY"
        reason = "Width policy replay."
        if rec.cwatr_policy == "baseline":
            decision = "BASELINE RETAIN"
            reason = "Width baseline at qty 4; economics should match qty-1 baseline after equal-risk scale."
        elif rec.cwatr_policy in {"conservative", "narrow_exclusion"} and rec.refresh_net_usd > 0 and rec.ns >= base_ns:
            decision = "RISK REDUCTION CANDIDATE"
            reason = "Unfiltered-width throttle/exclusion with non-worse N/S. Still post-selection versus the HA mill."
        elif rec.cwatr_policy in {"moderate", "stronger"}:
            decision = "CONDITIONAL SIZE-UP RESEARCH LEAD"
            reason = "Width size-up; do not promote from full-sample N/S alone."
        if rec.refresh_net_usd <= 0:
            decision = "REJECT"
            reason = "Non-positive refresh net."
        rows.append({"config": rec.label, "decision": decision, "reason": reason, "net_usd": rec.net_usd, "ns": rec.ns, "refresh_net_usd": rec.refresh_net_usd})
    return pd.DataFrame(rows)


def write_md(path: Path, lines: Sequence[str]) -> None:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--skip-charts", action="store_true")
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    trial_id = append_dsr_trial()
    run_id = begin_run(
        run_class="sweep",
        variant_slug="xauusd_hourly_p75_conservative_sizing_deep_check",
        instrument=SYMBOL,
        hub_path=str(OUT),
        engine="Engine+PaperBroker(daily_p75_retest_limit@1h)",
        dsr_trial_id=trial_id,
    )
    try:
        jobs = book_jobs()
        # Skip first-entry width diagnostics except policies that can skip (narrow/stronger/skip).
        jobs = [
            j
            for j in jobs
            if not (
                j["family"] == "width_entry_scope"
                and j.get("cwatr_policy") not in {"narrow_exclusion", "stronger"}
            )
        ]
        print("jobs", len(jobs), flush=True)
        rows: List[Dict] = []
        if args.workers <= 1:
            frame, source = load_hourly_frame(SYMBOL)
            bars, abars = bars_from_frame(SYMBOL, frame, source)
            for job in jobs:
                print("replay", job["sid"], flush=True)
                rows.append(run_one(job, bars, abars, source, force=args.force))
        else:
            with ProcessPoolExecutor(max_workers=max(1, args.workers)) as pool:
                futs = {pool.submit(_worker, job): job for job in jobs}
                for fut in as_completed(futs):
                    row = fut.result()
                    rows.append(row)
                    print("done", row["strategy_id"], row["trades"], round(row["net_usd"], 1), round(row["ns"], 2), flush=True)
        df = pd.DataFrame(rows)
        df.to_csv(OUT / "summary.csv", index=False)

        baseline = df[df["strategy_id"] == "xauusd_all_year_S_0_1_0_both_cap1"].iloc[0].to_dict()
        ka_ok = (
            int(baseline["trades"]) == KA_TRADES
            and abs(float(baseline["net_usd"]) - KA_NET) <= 1.0
            and abs(float(baseline["stress_dd_usd"]) - KA_STRESS) <= 1.0
        )
        print("KA", ka_ok, baseline["trades"], baseline["net_usd"], baseline["stress_dd_usd"], flush=True)

        unfiltered = df[df["family"] == "unfiltered"].copy()
        unfiltered.to_csv(OUT / "UNFILTERED_SIZING_MATRIX.csv", index=False)
        exits = df[df["family"] == "exit"].copy()
        exits["equal_risk_net_usd"] = exits["net_usd"] / exits["qty"]
        exits["equal_risk_stress_usd"] = exits["stress_dd_usd"] / exits["qty"]
        exits.to_csv(OUT / "EXIT_STRUCTURE_MATRIX.csv", index=False)
        widths = df[df["family"].isin(["width", "width_entry_scope"])].copy()
        widths["equal_risk_net_usd"] = widths["net_usd"] / widths["qty"]
        widths["equal_risk_stress_usd"] = widths["stress_dd_usd"] / widths["qty"]
        widths.to_csv(OUT / "WIDTH_SIZING_MATRIX.csv", index=False)

        print("load hourly + minute", flush=True)
        hourly, _src = load_hourly_frame(SYMBOL)
        minute = load_minute()
        base_state = OUT / "states" / "xauusd_all_year_S_0_1_0_both_cap1"
        camps, ranges = characterize(base_state, hourly)
        print("excursions", flush=True)
        camps = add_excursions(camps, minute)
        camps.to_csv(OUT / "CAMPAIGN_CHARACTERISTICS.csv", index=False)
        camps[
            [
                "trade_id",
                "side",
                "entry_ts",
                "exit_ts",
                "net_usd",
                "r_mult",
                "mfe_r",
                "mae_r",
                "exit_reason",
                "flatten",
                "width_atr",
                "width_atr_q_causal",
            ]
        ].to_csv(OUT / "EXCURSION_ANALYSIS.csv", index=False)

        warmup_n = int((camps["width_atr_q_causal"] == "cwatr_warmup").sum())
        q_counts = camps["width_atr_q_causal"].value_counts().to_dict()

        print("minute stress rebuild", flush=True)
        minute_stress = rebuild_minute_stress(base_state, minute)
        eq_path = Path(baseline["equity_curve_path"])
        bug_stress = hourly_audit_stress_from_unsorted_day(eq_path)

        yearly = yearly_table(camps, eq_path)
        yearly.to_csv(OUT / "YEARLY.csv", index=False)
        rolling = rolling_starts(camps, 5)
        rolling.to_csv(OUT / "ROLLING_STARTS.csv", index=False)
        boot = block_bootstrap(camps)

        price_med = float(hourly["close"].median())
        margin_rows = []
        for rec in pd.concat([unfiltered, exits, widths], ignore_index=True).itertuples(index=False):
            margin_rows.append(capital_row(rec.label, float(rec.net_usd), float(rec.stress_dd_usd), float(rec.qty), price_med))
        margin = pd.DataFrame(margin_rows)
        # time underwater / recovery from baseline equity
        eq = pd.read_csv(eq_path)
        close = pd.to_numeric(eq["close_equity_points"], errors="coerce") * POINT_VALUE
        peak = close.cummax()
        underwater = close < peak
        margin_extra = {
            "baseline_time_underwater_frac": float(underwater.mean()),
            "baseline_peak_rel_stress": float(baseline["stress_dd_usd"]),
            "oanda_margin_rate_assumption": OANDA_MARGIN_RATE,
            "qty_increment": 1,
            "account_equity_research": START_EQUITY,
            "retirement_household_excluded": True,
        }
        margin.to_csv(OUT / "MARGIN_AUDIT.csv", index=False)
        (OUT / "MARGIN_AUDIT.json").write_text(json.dumps(margin_extra, indent=2) + "\n", encoding="utf-8")

        # cap1 vs cap3 campaign diffs
        cap3_camps = load_campaigns(OUT / "states" / "xauusd_all_year_S_0_1_0_both_cap3")
        cap1_ids_ts = set(camps["entry_ts"].astype(str))
        cap3_only = cap3_camps[~cap3_camps["entry_ts"].astype(str).isin(cap1_ids_ts)]

        decisions = classify(unfiltered, exits, widths[widths["family"] == "width"], baseline)
        decisions.to_csv(OUT / "RESEARCH_CANDIDATES.csv", index=False)

        charts = OUT / "charts"
        charts.mkdir(exist_ok=True)
        plot_equity(eq_path, charts / "baseline_equity_dd.png", "XAUUSD hourly P75 both cap1")
        for sid, title in (
            ("xauusd_all_year_S_0_1_0_both_cap3", "both cap3"),
            ("xauusd_exit_full_1_0r_q6", "full 1R qty6"),
            ("xauusd_width_conservative_q4", "width conservative"),
        ):
            p = OUT / "audits" / sid / sid / "equity_curve.csv"
            if p.exists():
                plot_equity(p, charts / ("%s_equity_dd.png" % sid), title)

        gallery = OUT / "playback"
        gallery.mkdir(exist_ok=True)
        p75 = replay_causal_p75(hourly)
        rng = np.random.default_rng(SEED)
        picks = []
        if not args.skip_charts and not camps.empty:
            idx = camps.index.to_numpy()
            rand_idx = rng.choice(idx, size=min(25, len(idx)), replace=False)
            winners = camps[camps["net_usd"] > 0]
            losers = camps[camps["net_usd"] <= 0]
            win_idx = rng.choice(winners.index.to_numpy(), size=min(25, len(winners)), replace=False) if len(winners) else []
            loss_idx = rng.choice(losers.index.to_numpy(), size=min(25, len(losers)), replace=False) if len(losers) else []
            tagged = []
            if "width_atr_q_causal" in camps.columns:
                for lab, tag in (("cwatr1", "narrow"), ("cwatr3", "moderate"), ("cwatr4", "wide")):
                    sub = camps[camps["width_atr_q_causal"] == lab]
                    if len(sub):
                        tagged.append((sub.iloc[0], tag))
            if "overlapped" in camps.columns:
                ov = camps[camps["overlapped"] == True]
                if len(ov):
                    tagged.append((ov[ov["net_usd"] > 0].iloc[0] if (ov["net_usd"] > 0).any() else ov.iloc[0], "overlap_win_or_any"))
                    tagged.append((ov[ov["net_usd"] <= 0].iloc[0] if (ov["net_usd"] <= 0).any() else ov.iloc[0], "overlap_loss_or_any"))
            mfe = camps[camps["mfe_r"] > 2]
            if len(mfe):
                tagged.append((mfe.iloc[0], "mfe_gt_2r"))
            mae = camps[(camps["mae_r"] > 0.7) & (camps["net_usd"] > 0)]
            if len(mae):
                tagged.append((mae.iloc[0], "mae_then_win"))
            flat = camps[camps["flatten"] == True]
            if len(flat):
                tagged.append((flat.iloc[0], "range_replacement"))
            # largest DD episode: worst campaign
            tagged.append((camps.loc[camps["net_usd"].idxmin()], "largest_loss"))
            # stagnation: longest underwater approximated by longest time in trade loser stretch skip
            tagged.append((camps.loc[camps["time_in_trade_h"].idxmax()], "longest_trade"))
            if len(cap3_only):
                extra = cap3_only.iloc[0]
                extra_row = extra.copy()
                extra_row["live_after_ts"] = extra["entry_ts"]
                extra_row["limit_price"] = extra["entry_price"]
                extra_row["rng_width"] = abs(extra["entry_price"] - extra["exit_price"]) or 1.0
                extra_row["bracket_stop_price"] = extra["entry_price"]
                extra_row["flatten"] = extra["exit_reason"] in {"close", "new_range_flat"}
                tagged.append((extra_row, "cap3_only"))

            manifest = []
            n = 0
            groups = [("random", camps.loc[rand_idx]), ("winner", camps.loc[list(win_idx)]), ("loser", camps.loc[list(loss_idx)])]
            for kind, frame in groups:
                for rec in frame.itertuples(index=False):
                    n += 1
                    png = gallery / ("%03d_%s_%s.png" % (n, kind, rec.trade_id[-5:]))
                    plot_trade(hourly, p75, pd.Series(rec._asdict()), minute, png, kind)
                    manifest.append({"idx": n, "kind": kind, "trade_id": rec.trade_id, "net_usd": rec.net_usd, "chart": png.name})
            for rec, tag in tagged:
                n += 1
                series = rec if isinstance(rec, pd.Series) else pd.Series(rec._asdict() if hasattr(rec, "_asdict") else rec)
                png = gallery / ("%03d_%s_%s.png" % (n, tag, str(series.get("trade_id", "x"))[-5:]))
                plot_trade(hourly, p75, series, minute, png, tag)
                manifest.append({"idx": n, "kind": tag, "trade_id": series.get("trade_id"), "net_usd": series.get("net_usd"), "chart": png.name})
            man = pd.DataFrame(manifest)
            man.to_csv(gallery / "chart_manifest.csv", index=False)
            lines = ["# Playback gallery", "", "Seed `%d`. Engine fills. Hourly P75 range, order, fill, stop, target, exit." % SEED, ""]
            for rec in manifest:
                lines.append("- [%s](%s) %s $%.0f" % (rec["chart"], rec["chart"], rec["kind"], rec["net_usd"] or 0))
            write_md(gallery / "INDEX.md", lines)

        # reports
        stress_lines = [
            "# Stress reconciliation",
            "",
            "Baseline known-answer match: **%s**." % ("yes" if ka_ok else "NO"),
            "",
            "| Path | Stress DD | Note |",
            "|---|---:|---|",
            "| Original Engine hourly audit | $%s | Canonical ranking path |" % format(KA_STRESS, ",.0f"),
            "| This study hourly audit | $%s | Replayed baseline |" % format(float(baseline["stress_dd_usd"]), ",.0f"),
            "| Earlier H1–H8 basket first pass | $%s | Day-sort of hourly bars scrambled timestamp order |" % format(BASKET_BUG_STRESS, ",.0f"),
            "| Day-sort keep-last reconstruction | $%s | Diagnostic of the unstable collapse |" % format(bug_stress, ",.0f"),
            "| Minute-level rebuild from Engine fills | $%s | Stop-clipped adverse 1m marks |" % format(minute_stress["stress_dd_usd"], ",.0f"),
            "",
            "Minute rebuild net $%s on %d campaigns. Close DD $%s."
            % (format(minute_stress["net_usd"], ",.0f"), minute_stress["n"], format(minute_stress["close_dd_usd"], ",.0f")),
            "",
            "## Execution checks",
            "",
            "- Resting-limit fills remain strictly after `live_after_ts` (causality violations on baseline: %d)."
            % int(baseline["causality_violations"]),
            "- Stop/target ordering uses PaperBroker conservative path on hourly OHLC; minute marks clip adverse excursion at the protective stop.",
            "- Range replacement flattens use market close intents with reason `new_range_flat` / fill reason `close`.",
            "- Spread and 1-tick slip are in Engine fills. Ranking fee is 0. Deep-check / cost stress uses $7/side.",
            "- Financing is **not** modeled on this Engine tape.",
            "- The `$44,281` figure was a basket loader artifact, not a second Engine stress. After timestamp-order repair, H1–H8 native XAUUSD stress returned to `$22,958`.",
            "- Capital-sizing conclusions below use the reconciled hourly ranking stress unless the minute rebuild differs materially.",
            "",
        ]
        write_md(OUT / "STRESS_RECONCILIATION.md", stress_lines)

        robust = [
            "# Robustness audit",
            "",
            "Refresh split **%s** was already used in hourly P75 discovery and the HA mill. 2024+ is previously inspected." % REFRESH_START,
            "",
            "## Baseline yearly",
            "",
            yearly.to_string(index=False),
            "",
            "## Five-year rolling",
            "",
            rolling.to_string(index=False) if len(rolling) else "none",
            "",
            "## Block bootstrap by P75 range",
            "",
            json.dumps(boot, indent=2),
            "",
            "## Best-year removal",
            "",
        ]
        if len(yearly):
            best = yearly.sort_values("net_usd", ascending=False).iloc[0]
            rest = float(camps["net_usd"].sum() - best["net_usd"])
            robust.append("Best year %d net $%s. Remainder $%s." % (int(best["year"]), format(best["net_usd"], ",.0f"), format(rest, ",.0f")))
        fee_net = float(camps["net_usd"].sum()) - 2.0 * FEE7 * len(camps)
        robust += [
            "",
            "## Costs",
            "",
            "Native net $%s. After $7/side $%s. Extra 1 tick/side sensitivity ≈ $%s."
            % (
                format(float(camps["net_usd"].sum()), ",.0f"),
                format(fee_net, ",.0f"),
                format(len(camps) * 2 * TICK * POINT_VALUE, ",.0f"),
            ),
            "",
            "## Concentration",
            "",
            "Top 10 winners share of baseline net: %.1f%%."
            % (100.0 * camps.nlargest(10, "net_usd")["net_usd"].sum() / max(camps["net_usd"].sum(), 1e-9)),
            "",
            "## Multiple testing",
            "",
            "Width policies reuse the mill quartile discovered on this same book. Treat overlay lifts as post-selection.",
            "Skip-cwatr1 Engine replay already showed the closed-path mill lift does not survive live quartile recomputation.",
            "",
            "## Warm-up / missing quartile counts",
            "",
            "Causal quartile warm-up campaigns: **%d** (mill published 40)." % warmup_n,
            "Quartile counts: `%s`." % json.dumps(q_counts),
            "874 - (q1+q2+q3+q4) = warmup + any unlabeled.",
            "",
        ]
        write_md(OUT / "ROBUSTNESS_AUDIT.md", robust)

        # later campaigns expectancy
        cap_rows = []
        for cap in (1, 2, 3, 4, 5):
            sid = "xauusd_all_year_S_0_1_0_both_cap%d" % cap
            c = load_campaigns(OUT / "states" / sid)
            if c.empty:
                continue
            # sequence proxy: order within overlapping occupancy is not stored; use trade seq
            cap_rows.append({"cap": cap, "n": len(c), "avg_net": float(c["net_usd"].mean()), "net": float(c["net_usd"].sum())})
        cap_expect = pd.DataFrame(cap_rows)

        final = [
            "# XAUUSD hourly P75 — conservative sizing and mechanics",
            "",
            "Research only. No live or demo configuration changes.",
            "Known-answer: **%s**. Baseline **%d / $%s / $%s / N/S %.2f**."
            % (
                "held" if ka_ok else "FAILED",
                int(baseline["trades"]),
                format(baseline["net_usd"], ",.0f"),
                format(baseline["stress_dd_usd"], ",.0f"),
                float(baseline["ns"]),
            ),
            "Refresh split 2024-01-01 was already used in discovery.",
            "",
            "## Stress",
            "",
            "See `STRESS_RECONCILIATION.md`. Ranking stress remains the hourly Engine audit unless the minute rebuild disagrees.",
            "Minute rebuild stress $%s." % format(minute_stress["stress_dd_usd"], ",.0f"),
            "",
            "## Unfiltered sizing",
            "",
            "| Book | Trades | Net | Stress | N/S | Refresh net |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for rec in unfiltered.sort_values(["sides", "cap"]).itertuples(index=False):
            final.append(
                "| %s | %d | $%s | $%s | %.2f | $%s |"
                % (rec.label, rec.trades, format(rec.net_usd, ",.0f"), format(rec.stress_dd_usd, ",.0f"), rec.ns, format(rec.refresh_net_usd, ",.0f"))
            )
        final += ["", "## Exit structures (qty 6, equal initial risk after /6)", "", "| Exit | Net | Eq-risk net | N/S | Refresh |", "|---|---:|---:|---:|---:|"]
        for rec in exits.itertuples(index=False):
            final.append(
                "| %s | $%s | $%s | %.2f | $%s |"
                % (rec.label, format(rec.net_usd, ",.0f"), format(rec.equal_risk_net_usd, ",.0f"), rec.ns, format(rec.refresh_net_usd, ",.0f"))
            )
        final += ["", "## Width policies (qty 4)", "", "| Policy | Scope | Trades | Net | Eq-risk net | N/S | Refresh |", "|---|---|---:|---:|---:|---:|---:|"]
        for rec in widths.itertuples(index=False):
            final.append(
                "| %s | %s | %d | $%s | $%s | %.2f | $%s |"
                % (
                    rec.cwatr_policy,
                    rec.cwatr_skip_scope,
                    rec.trades,
                    format(rec.net_usd, ",.0f"),
                    format(rec.equal_risk_net_usd, ",.0f"),
                    rec.ns,
                    format(rec.refresh_net_usd, ",.0f"),
                )
            )
        final += [
            "",
            "## Cap sequence expectancy",
            "",
            cap_expect.to_string(index=False) if len(cap_expect) else "n/a",
            "",
            "## Decisions",
            "",
            decisions.to_string(index=False),
            "",
            "## Stance",
            "",
            "Prefer the frozen unfiltered both cap1 baseline unless an unfiltered or width-conditioned replay is simpler and economically similar with better stress.",
            "Do not promote from full-sample N/S alone. Width overlays remain post-selection.",
            "Hub: `live/state/xauusd_hourly_p75_conservative_sizing_deep_check/`.",
            "",
        ]
        write_md(OUT / "FINAL_REPORT.md", final)
        email_body = "\n".join(final[:40] + ["", "Full report: live/state/xauusd_hourly_p75_conservative_sizing_deep_check/FINAL_REPORT.md"])
        (OUT / "EMAIL.txt").write_text(email_body + "\n", encoding="utf-8")
        (OUT / "RUN_COMPLETE.json").write_text(
            json.dumps({"ok": True, "trial_id": trial_id, "ka_ok": ka_ok, "baseline": baseline, "minute_stress": minute_stress}, indent=2, default=str)
            + "\n",
            encoding="utf-8",
        )
        complete_run(
            run_id,
            net_usd=float(baseline["net_usd"]),
            stress_dd_usd=float(baseline["stress_dd_usd"]),
            close_mtm_dd_usd=float(baseline["closed_dd_usd"]),
            ns=float(baseline["ns"]),
            trades=int(baseline["trades"]),
            equity_curve_path=Path(baseline["equity_curve_path"]),
            meta={"trial_id": trial_id, "n_books": int(len(df)), "ka_ok": ka_ok},
        )
        mark_dsr_complete(trial_id)
        if args.email:
            send_email(
                subject="potions: XAUUSD hourly P75 conservative sizing deep study complete",
                body=(OUT / "EMAIL.txt").read_text(encoding="utf-8"),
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
            send_email(subject="potions: XAUUSD hourly P75 conservative sizing study FAILED", body=err[-4000:])
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
