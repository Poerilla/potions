"""Exhaustive frozen-book 2- and 3-strategy basket discovery (A9-AP / F9-FP).

Research only. Reuses immutable Engine + PaperBroker tapes. Does not optimize
constituent strategies or change demo, daemon, production, funding, or orders.

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.certified_exhaustive_baskets --universe both --email
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import itertools
import json
import math
import subprocess
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from live.notify_email import send_email
from live.replay_audit import POINT_VALUES
from live.run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
NY = "America/New_York"
JPY_USD = 110.0
SLEEVE_CAPITAL = 50_000.0
DD50_DD = 25_000.0
CAP_TO_DD_A18 = 1.5
EQUAL_TOTAL = 100_000.0
FREE_EQUITY_BUFFER = 0.25
RNG_SEED = 20261220
BOOTSTRAPS = 80
BLOCK = 20
HOLDOUT_START = pd.Timestamp("2023-01-01")
QQQ_PATH = REPO / "data/benchmarks/QQQ_2010-01-01_2026-06-03_daily.csv"

CME_IM = {"NQ": 23000.0, "MNQ": 2300.0, "ES": 14000.0, "MES": 1400.0, "YM": 9900.0, "MYM": 990.0}
CME_MM = {k: v * (20900.0 / 23000.0) for k, v in CME_IM.items()}
TRADOVATE_IM = {"MNQ": 4589.0, "NQ": 45890.0, "ES": 13200.0, "YM": 8900.0, "MES": 1320.0, "MYM": 890.0}

A_STUDY = {
    (2, 1, 1): "AA",
    (2, 1, 2): "AB",
    (2, 2, 1): "AC",
    (2, 2, 2): "AD",
    (3, 1, 1): "AE",
    (3, 1, 2): "AF",
    (3, 1, 3): "AG",
    (3, 2, 1): "AH",
    (3, 2, 2): "AI",
    (3, 2, 3): "AJ",
    (3, 3, 1): "AK",
    (3, 3, 2): "AL",
    (3, 3, 3): "AM",
}
F_STUDY = {k: "F" + v[1:] for k, v in A_STUDY.items()}

SHARED_UNDERLYING = {
    "MNQ": "NASDAQ",
    "NQ": "NASDAQ",
    "NAS100": "NASDAQ",
    "MES": "SPX",
    "ES": "SPX",
    "SPX500": "SPX",
    "MYM": "DOW",
    "YM": "DOW",
    "US30": "DOW",
}


@dataclass
class BookSpec:
    book_id: str
    label: str
    instrument: str
    asset_class: str
    family: str
    config: str
    timeframe: str
    decision_tf: str
    quote: str
    equity_path: Path
    related_variant: bool = False
    universe_hint: str = "diagnostic"
    notes: str = ""


@dataclass
class LoadedBook:
    spec: BookSpec
    daily: pd.DataFrame
    native: Dict[str, float]
    campaigns: int
    fills: int
    profit_factor: float
    sha256: str
    causality: str
    coverage_start: str
    coverage_end: str
    max_open_units: float
    independently_profitable: bool
    sparse: bool
    source_dir: Path


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _git_head() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip()
    except Exception:
        return "unknown"


def _progress(hub: Path, message: str) -> None:
    hub.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat()
    with (hub / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write("%s %s\n" % (stamp, message))
    print(message, flush=True)


def _parse_day(series: pd.Series) -> pd.Series:
    ts = pd.to_datetime(series, utc=True, errors="coerce")
    if ts.isna().all():
        ts = pd.to_datetime(series, errors="coerce")
        return ts.dt.tz_localize(None).dt.normalize()
    hours = ts.dt.hour.fillna(0)
    minutes = ts.dt.minute.fillna(0)
    if bool(((hours == 0) & (minutes == 0)).mean() > 0.95):
        return ts.dt.tz_localize(None).dt.normalize()
    return ts.dt.tz_convert(NY).dt.tz_localize(None).dt.normalize()


def _usd(points: pd.Series, instrument: str, quote: str) -> pd.Series:
    usd = points.astype(float) * float(POINT_VALUES.get(instrument, 1.0))
    if quote == "JPY":
        usd = usd / JPY_USD
    return usd


def _read_equity(spec: BookSpec) -> pd.DataFrame:
    raw = pd.read_csv(spec.equity_path)
    day = _parse_day(raw["ts"] if "ts" in raw.columns else raw["date"])
    if "close_equity_usd" in raw.columns:
        close = pd.to_numeric(raw["close_equity_usd"], errors="coerce")
        stress = pd.to_numeric(raw.get("intrabar_stress_equity_usd", close), errors="coerce")
        realized = pd.to_numeric(raw.get("realized_usd", close), errors="coerce")
        if spec.quote == "JPY":
            close = close / JPY_USD
            stress = stress / JPY_USD
            realized = realized / JPY_USD
    else:
        close = _usd(pd.to_numeric(raw["close_equity_points"], errors="coerce"), spec.instrument, spec.quote)
        stress = _usd(pd.to_numeric(raw["intrabar_stress_points"], errors="coerce"), spec.instrument, spec.quote)
        realized = _usd(pd.to_numeric(raw["realized_points"], errors="coerce"), spec.instrument, spec.quote)
    units = pd.to_numeric(raw.get("open_units", 0.0), errors="coerce").fillna(0.0)
    frame = pd.DataFrame(
        {
            "day": day,
            "realized_usd": realized,
            "open_units": units,
            "close_equity_usd": close,
            "intrabar_stress_equity_usd": stress,
        }
    ).dropna(subset=["day", "close_equity_usd"])
    frame = frame.sort_values("day")
    grouped = frame.groupby("day", sort=True)
    daily = pd.DataFrame(
        {
            "realized_usd": grouped["realized_usd"].last(),
            "open_units": grouped["open_units"].max(),
            "close_equity_usd": grouped["close_equity_usd"].last(),
            "intrabar_stress_equity_usd": grouped["intrabar_stress_equity_usd"].min(),
        }
    )
    return daily


def _campaign_stats(source_dir: Path) -> Tuple[int, int, float]:
    unit_path = source_dir / "unit_trades.csv"
    fills_path = source_dir / "fills.csv"
    unit_fills = source_dir / "unit_fills.csv"
    campaigns = 0
    fills = 0
    nets: List[float] = []
    if unit_path.exists():
        units = pd.read_csv(unit_path)
        fills = int(len(units))
        if "trade_id" in units.columns:
            col = "net_usd" if "net_usd" in units.columns else ("pnl_usd" if "pnl_usd" in units.columns else None)
            grouped = units.groupby("trade_id")
            campaigns = int(grouped.ngroups)
            if col:
                nets = grouped[col].sum().astype(float).tolist()
        else:
            campaigns = fills
    elif unit_fills.exists():
        units = pd.read_csv(unit_fills)
        fills = int(len(units))
        id_col = "trade_id" if "trade_id" in units.columns else None
        col = "net_usd" if "net_usd" in units.columns else ("pnl_usd" if "pnl_usd" in units.columns else None)
        if id_col:
            grouped = units.groupby(id_col)
            campaigns = int(grouped.ngroups)
            if col:
                nets = grouped[col].sum().astype(float).tolist()
        else:
            campaigns = fills
            if col:
                nets = units[col].astype(float).tolist()
    if fills_path.exists():
        fills = int(len(pd.read_csv(fills_path, usecols=[0])))
    wins = sum(x for x in nets if x > 0)
    losses = -sum(x for x in nets if x < 0)
    pf = (wins / losses) if losses > 0 else (float("inf") if wins > 0 else 0.0)
    return campaigns, fills, pf


def _causality_status(source_dir: Path) -> str:
    path = source_dir / "causality_violations.csv"
    if not path.exists():
        return "artifact_absent"
    try:
        frame = pd.read_csv(path)
    except Exception:
        return "unreadable"
    if frame.empty:
        return "clean"
    return "violations_%d" % len(frame)


def _metrics_from_path(
    close: np.ndarray,
    stress: np.ndarray,
    realized: np.ndarray,
    capital: float,
    days_index: pd.DatetimeIndex,
) -> Dict[str, float]:
    if len(close) == 0:
        return {}
    close_pnl = close - close[0]
    realized_pnl = realized - realized[0]
    stress_pnl = stress - stress[0]
    equity = capital + close_pnl
    real_eq = capital + realized_pnl
    peak = np.maximum.accumulate(equity)
    peak_rel = equity - peak
    stress_eq = capital + stress_pnl
    stress_dd = float(np.min(stress_eq - peak))
    close_dd = float(np.min(peak_rel))
    net = float(close_pnl[-1])
    realized_net = float(realized_pnl[-1])
    unrealized = net - realized_net
    rets = np.diff(equity, prepend=equity[0])
    rets[0] = 0.0
    vol = float(np.std(rets, ddof=0) * math.sqrt(252.0)) if len(rets) else 0.0
    sharpe = float((np.mean(rets) * 252.0) / vol) if vol else 0.0
    downside = rets[rets < 0]
    dvol = float(np.std(downside, ddof=0) * math.sqrt(252.0)) if len(downside) else 0.0
    sortino = float((np.mean(rets) * 252.0) / dvol) if dvol else 0.0
    years = max((days_index[-1] - days_index[0]).days / 365.25, 1e-9)
    terminal = float(equity[-1])
    cagr = (terminal / capital) ** (1.0 / years) - 1.0 if capital > 0 and terminal > 0 else float("nan")
    calmar = (cagr / abs(close_dd / capital)) if close_dd < 0 and np.isfinite(cagr) else float("nan")
    underwater = peak_rel < -1e-9
    longest = 0
    run = 0
    recoveries: List[int] = []
    rec = 0
    in_dd = False
    for flag in underwater:
        if flag:
            run += 1
            longest = max(longest, run)
            in_dd = True
            rec += 1
        else:
            if in_dd:
                recoveries.append(rec)
            run = 0
            rec = 0
            in_dd = False
    year_map: Dict[int, float] = {}
    if len(days_index):
        tmp = pd.Series(close_pnl, index=days_index)
        yearly = tmp.groupby(tmp.index.year).agg(["first", "last"])
        for year, row in yearly.iterrows():
            year_map[int(year)] = float(row["last"] - row["first"])
    pos_years = sum(1 for v in year_map.values() if v > 0)
    neg_years = sum(1 for v in year_map.values() if v < 0)
    worst_year = min(year_map.values()) if year_map else 0.0
    def roll(n: int) -> float:
        if len(close_pnl) <= n:
            return float("nan")
        window = close_pnl[n:] - close_pnl[:-n]
        return float(np.min(window))
    ns = (net / abs(stress_dd)) if stress_dd else float("nan")
    return {
        "starting_capital": capital,
        "terminal_equity": terminal,
        "net_usd": net,
        "realized_net_usd": realized_net,
        "unrealized_net_usd": unrealized,
        "cagr": cagr,
        "return_per_dollar": net / capital if capital else float("nan"),
        "max_mtm_stress_dd": stress_dd,
        "stress_dd_usd": stress_dd,
        "max_peak_rel_mtm_dd": close_dd,
        "close_dd_usd": close_dd,
        "max_closed_dd": float(np.min(real_eq - np.maximum.accumulate(real_eq))),
        "ns": ns,
        "sharpe": sharpe,
        "sortino": sortino,
        "calmar": calmar,
        "ann_vol": vol / capital if capital else float("nan"),
        "positive_years": pos_years,
        "negative_years": neg_years,
        "worst_calendar_year": worst_year,
        "worst_roll_63": roll(63),
        "worst_roll_126": roll(126),
        "worst_roll_252": roll(252),
        "longest_underwater": longest,
        "time_underwater_pct": float(np.mean(underwater)) if len(underwater) else 0.0,
        "median_recovery_days": float(np.median(recoveries)) if recoveries else 0.0,
        "years": years,
        "days": int(len(close)),
        "year_map": year_map,
    }


def load_book(spec: BookSpec) -> LoadedBook:
    if not spec.equity_path.exists():
        raise FileNotFoundError(spec.equity_path)
    daily = _read_equity(spec)
    native = _metrics_from_path(
        daily["close_equity_usd"].to_numpy(float),
        daily["intrabar_stress_equity_usd"].to_numpy(float),
        daily["realized_usd"].to_numpy(float),
        SLEEVE_CAPITAL,
        daily.index,
    )
    source_dir = spec.equity_path.parent
    campaigns, fills, pf = _campaign_stats(source_dir)
    causality = _causality_status(source_dir)
    return LoadedBook(
        spec=spec,
        daily=daily,
        native=native,
        campaigns=campaigns,
        fills=fills,
        profit_factor=pf,
        sha256=_sha256(spec.equity_path),
        causality=causality,
        coverage_start=str(daily.index[0].date()),
        coverage_end=str(daily.index[-1].date()),
        max_open_units=float(daily["open_units"].abs().max()) if len(daily) else 0.0,
        independently_profitable=bool(native.get("net_usd", 0.0) > 0),
        sparse=campaigns < 20 or native.get("days", 0) < 252,
        source_dir=source_dir,
    )


def _p(rel: str) -> Path:
    return REPO / rel


def cfd_catalog() -> List[BookSpec]:
    return [
        BookSpec("nas100_clean_break", "NAS100 clean-break trail06_m4_e2_out_be", "NAS100", "cfd", "clean_break", "trail06_m4_e2_out_be", "1m_fill", "5m", "USD", _p("live/state/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_validation/states/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill/equity_curve.csv"), universe_hint="primary"),
        BookSpec("nas100_clean_break_width", "NAS100 clean-break + normal OR-width", "NAS100", "cfd", "clean_break", "trail06_m4_e2_out_be+or_width", "1m_fill", "5m", "USD", _p("live/state/certified_cfd_fx_basket_study/a2_clean_break_width/states/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill/equity_curve.csv"), related_variant=True),
        BookSpec("nas100_v2b_s111", "NAS100 V2B normal-width S_1_1_1", "NAS100", "cfd", "v2b_normal_width", "S_1_1_1", "1m", "15m", "USD", _p("live/state/nas100_v2b_normal_width_sizing_sweep/states/nas100_base_v2b_normal_width_S_1_1_1/equity_curve.csv"), universe_hint="primary"),
        BookSpec("nas100_v2b_s001", "NAS100 V2B normal-width S_0_0_1", "NAS100", "cfd", "v2b_normal_width", "S_0_0_1", "1m", "15m", "USD", _p("live/state/nas100_v2b_normal_width_sizing_sweep/states/nas100_base_v2b_normal_width_S_0_0_1/equity_curve.csv"), related_variant=True),
        BookSpec("nas100_monday_or", "NAS100 Monday OR M3_S3_R2", "NAS100", "cfd", "monday_or", "M3_S3_R2_opt", "1m", "15m", "USD", _p("live/state/certified_cfd_fx_basket_study/audits/nas100_monday_or/equity_curve.csv"), universe_hint="primary"),
        BookSpec("nas100_monthly_oco", "NAS100 Monthly OCO S_1_1_1", "NAS100", "cfd", "monthly_orb_oco", "S_1_1_1", "1m", "monthly", "USD", _p("live/state/nasdaq_monday_monthly_native_or_width/audits/nas100_monthly_oco_S_1_1_1/nas100_monthly_oco_S_1_1_1/equity_curve.csv"), universe_hint="primary"),
        BookSpec("nas100_daily_p75", "NAS100 daily P75 S_0_1_0", "NAS100", "cfd", "daily_p75", "S_0_1_0", "daily", "daily", "USD", _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/nas100_all_year_S_0_1_0/nas100_all_year_S_0_1_0/equity_curve.csv")),
        BookSpec("us30_monday_or", "US30 Monday OR M3_S3_R2 opt", "US30", "cfd", "monday_or", "M3_S3_R2_opt", "1m", "15m", "USD", _p("live/state/equity_index_monday_monthly_orb_matrix/audits/us30_monday_m3_s3_r2_opt/us30_monday_m3_s3_r2_opt/equity_curve.csv"), universe_hint="primary"),
        BookSpec("us30_monday_fib70", "US30 Monday fib70 continuation", "US30", "cfd", "monday_fib70", "fib700_touch", "1m", "15m", "USD", _p("live/state/us30_monday_fib70_cont_improvement_20261218/audits/fib700_touch/fib700_touch/equity_curve.csv"), universe_hint="primary"),
        BookSpec("us30_monthly_oco", "US30 Monthly OCO S_1_1_3", "US30", "cfd", "monthly_orb_oco", "S_1_1_3", "1m", "monthly", "USD", _p("live/state/equity_index_monday_monthly_orb_matrix/audits/us30_monthly_oco_S_1_1_3/us30_monthly_oco_S_1_1_3/equity_curve.csv"), universe_hint="primary"),
        BookSpec("us30_v2b", "US30 NY V2B ungated S_1_1_1", "US30", "cfd", "v2b_ungated", "S_1_1_1", "1m", "15m", "USD", _p("live/state/cfd_ny_v2b_ungated_broker/states/us30_ny_v2b_ungated_S_1_1_1/equity_curve.csv")),
        BookSpec("us30_daily_p75", "US30 daily P75 S_2R", "US30", "cfd", "daily_p75", "apr_dec_S_2R", "daily", "daily", "USD", _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/us30_apr_dec_S_2R/us30_apr_dec_S_2R/equity_curve.csv")),
        BookSpec("spx500_v2b", "SPX500 NY V2B ungated S_1_1_1", "SPX500", "cfd", "v2b_ungated", "S_1_1_1", "1m", "15m", "USD", _p("live/state/cfd_ny_v2b_ungated_broker/states/spx500_ny_v2b_ungated_S_1_1_1/equity_curve.csv")),
        BookSpec("spx500_daily_p75", "SPX500 daily P75 S_1_1_1", "SPX500", "cfd", "daily_p75", "S_1_1_1", "daily", "daily", "USD", _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/spx500_all_year_S_1_1_1/spx500_all_year_S_1_1_1/equity_curve.csv"), universe_hint="primary"),
        BookSpec("spx500_monday_or", "SPX500 Monday OR M3_S3_R2 opt", "SPX500", "cfd", "monday_or", "M3_S3_R2_opt", "1m", "15m", "USD", _p("live/state/equity_index_monday_monthly_orb_matrix/audits/spx500_monday_m3_s3_r2_opt/spx500_monday_m3_s3_r2_opt/equity_curve.csv")),
        BookSpec("spx500_monthly_oco", "SPX500 Monthly OCO S_1_1_1", "SPX500", "cfd", "monthly_orb_oco", "S_1_1_1", "1m", "monthly", "USD", _p("live/state/equity_index_monday_monthly_orb_matrix/audits/spx500_monthly_oco_S_1_1_1/spx500_monthly_oco_S_1_1_1/equity_curve.csv")),
        BookSpec("spx500_weekly_p75", "SPX500 weekly P75 prev_week_last", "SPX500", "cfd", "weekly_p75", "prev_week_last_ALL_3_6R", "5m", "weekly", "USD", _p("live/state/weekly_p75_5m_broker/engine_audits/spx500_prev_week_last_all_6r_long/spx500_prev_week_last_all_6r_long/equity_curve.csv")),
        BookSpec("usdjpy_asia_range", "USDJPY Asia-range filtered S_3_1_3", "USDJPY", "fx", "asia_range", "S_3_1_3_flt", "1m", "15m", "JPY", _p("live/state/fx_v2b_asia_range_london_usdjpy_filters/states/usdjpy_v2b_asia_range_london_S_3_1_3_flt/equity_curve.csv"), universe_hint="primary"),
        BookSpec("usdjpy_monday_or", "USDJPY Monday OR M2_S3_R1 Phase 2", "USDJPY", "fx", "monday_or", "M2_S3_R1_phase2", "1m", "15m", "JPY", _p("live/state/monday_or_phase2/tuneup_broker/audits/usdjpy_m2_s3_r1_skip_augsep/usdjpy_m2_s3_r1_skip_augsep/equity_curve.csv"), universe_hint="primary"),
        BookSpec("usdjpy_daily_p75", "USDJPY daily P75 S_3R", "USDJPY", "fx", "daily_p75", "apr_dec_S_3R", "daily", "daily", "JPY", _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/usdjpy_apr_dec_S_3R/usdjpy_apr_dec_S_3R/equity_curve.csv")),
        BookSpec("eurusd_monthly_fbo", "EURUSD Monthly FBO ATR80 1/1/3", "EURUSD", "fx", "monthly_orb_fbo", "atr80_1_1_3", "1m", "monthly", "USD", _p("live/state/eurusd_monthly_orb_fbo_filtered_broker/audits/eurusd_monthly_orb_fbo_filt_atr80only_1_1_3/equity_curve.csv"), universe_hint="primary"),
        BookSpec("eurusd_monday_or", "EURUSD Monday OR M1_S2_R2", "EURUSD", "fx", "monday_or", "M1_S2_R2", "1m", "15m", "USD", _p("live/state/monday_or_phase2/tuneup_broker/audits/eurusd_m1_s2_r2_tuneup/eurusd_m1_s2_r2_tuneup/equity_curve.csv")),
        BookSpec("eurusd_daily_p75", "EURUSD daily P75 S_0_1_0", "EURUSD", "fx", "daily_p75", "all_year_S_0_1_0", "daily", "daily", "USD", _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/eurusd_all_year_S_0_1_0/eurusd_all_year_S_0_1_0/equity_curve.csv")),
        BookSpec("audjpy_monday_or", "AUDJPY Monday OR M1_S2_R2 Phase 2", "AUDJPY", "fx", "monday_or", "M1_S2_R2", "1m", "15m", "JPY", _p("live/state/monday_or_phase2/audits/audjpy_m1_s2_r2_dd35_55/audjpy_m1_s2_r2_dd35_55/equity_curve.csv"), universe_hint="primary"),
        BookSpec("audjpy_daily_p75", "AUDJPY daily P75 S_0_1_0", "AUDJPY", "fx", "daily_p75", "all_year_S_0_1_0", "daily", "daily", "JPY", _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/audjpy_all_year_S_0_1_0/audjpy_all_year_S_0_1_0/equity_curve.csv")),
        BookSpec("gbpusd_daily_p75", "GBPUSD daily P75 S_0_1_0", "GBPUSD", "fx", "daily_p75", "apr_dec_S_0_1_0", "daily", "daily", "USD", _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/gbpusd_apr_dec_S_0_1_0/gbpusd_apr_dec_S_0_1_0/equity_curve.csv"), universe_hint="primary"),
        BookSpec("gbpusd_monday_or", "GBPUSD Monday OR shifted-primary HTF", "GBPUSD", "fx", "monday_or", "shiftprim_htf", "1m", "15m", "USD", _p("live/state/fx_monday_or_breakout_broker/audits/gbpusd_monday_or_breakout_shiftprim_htf/gbpusd_monday_or_breakout_shiftprim_htf/equity_curve.csv")),
        BookSpec("jpy6_daily_p75", "6J daily P75 S_2R", "6J", "fx", "daily_p75", "all_year_S_2R", "daily", "daily", "USD", _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/6j_all_year_S_2R/6j_all_year_S_2R/equity_curve.csv")),
        BookSpec("xauusd_daily_p75", "XAUUSD daily P75 S_3R", "XAUUSD", "metals", "daily_p75", "all_year_S_3R", "daily", "daily", "USD", _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/xauusd_all_year_S_3R/xauusd_all_year_S_3R/equity_curve.csv"), universe_hint="primary"),
        BookSpec("xagusd_daily_p75", "XAGUSD daily P75 S_1_2_2", "XAGUSD", "metals", "daily_p75", "apr_dec_S_1_2_2", "daily", "daily", "USD", _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/xagusd_apr_dec_S_1_2_2/xagusd_apr_dec_S_1_2_2/equity_curve.csv"), universe_hint="primary"),
        BookSpec("xauusd_monday_or", "XAUUSD Monday OR M2_S2_R3 tune-up", "XAUUSD", "metals", "monday_or", "M2_S2_R3", "1m", "15m", "USD", _p("live/state/monday_or_phase2/tuneup_broker/audits/xauusd_m2_s2_r3_tuneup/xauusd_m2_s2_r3_tuneup/equity_curve.csv"), universe_hint="primary"),
        BookSpec("xagusd_monday_or", "XAGUSD Monday OR shifted-primary HTF", "XAGUSD", "metals", "monday_or", "shiftprim_htf", "1m", "15m", "USD", _p("live/state/fx_monday_or_breakout_broker/audits/xagusd_monday_or_breakout_shiftprim_htf/xagusd_monday_or_breakout_shiftprim_htf/equity_curve.csv")),
    ]


def futures_catalog() -> List[BookSpec]:
    rows = [
        BookSpec("mnq_po_s311", "MNQ prior-opposed S_3_1_1", "MNQ", "futures", "v2b_prior_opposed", "S_3_1_1", "1m", "1h_completed", "USD", _p("live/state/mnq_prior_opposed_sizing_sweep_through_20261114/books/S_3_1_1/states/mnq_v2b_prior_opposed_stpmc_only_S_3_1_1/equity_curve.csv"), universe_hint="primary"),
        BookSpec("nq_po_s313", "NQ prior-opposed S_3_1_3", "NQ", "futures", "v2b_prior_opposed", "S_3_1_3", "1m", "1h_completed", "USD", _p("live/state/v2b_full_history_winners/prior_runs/nq_s_3_1_3/states/nq_v2b_full_history_prior_opposed_s_3_1_3/equity_curve.csv"), universe_hint="primary"),
        BookSpec("mes_po_s050", "MES prior-opposed S_0_5_0", "MES", "futures", "v2b_prior_opposed", "S_0_5_0", "1m", "1h_completed", "USD", _p("live/state/v2b_full_history_winners/prior_runs/mes_s_0_5_0/states/mes_v2b_full_history_prior_opposed_s_0_5_0/equity_curve.csv"), universe_hint="primary"),
        BookSpec("es_po_s050", "ES prior-opposed S_0_5_0", "ES", "futures", "v2b_prior_opposed", "S_0_5_0", "1m", "1h_completed", "USD", _p("live/state/v2b_full_history_winners/prior_runs/es_s_0_5_0/states/es_v2b_full_history_prior_opposed_s_0_5_0/equity_curve.csv"), universe_hint="primary"),
        BookSpec("mym_po_s500", "MYM prior-opposed S_5_0_0", "MYM", "futures", "v2b_prior_opposed", "S_5_0_0", "1m", "1h_completed", "USD", _p("live/state/v2b_full_history_winners/prior_runs/mym_s_5_0_0/states/mym_v2b_full_history_prior_opposed_s_5_0_0/equity_curve.csv"), universe_hint="primary"),
        BookSpec("ym_po_s050", "YM prior-opposed S_0_5_0", "YM", "futures", "v2b_prior_opposed", "S_0_5_0", "1m", "1h_completed", "USD", _p("live/state/v2b_full_history_winners/prior_runs/ym_s_0_5_0/states/ym_v2b_full_history_prior_opposed_s_0_5_0/equity_curve.csv"), universe_hint="primary"),
        BookSpec("mnq_plain_s100", "MNQ plain V2B S_1_0_0 repaired", "MNQ", "futures", "v2b_plain", "S_1_0_0", "1m", "15m", "USD", _p("live/state/mnq_v2b_plain_ablation_review/states/tp1_preopen_market1600_stop_after_tp1/equity_curve.csv")),
        BookSpec("mnq_plain_s010", "MNQ plain V2B S_0_1_0 repaired", "MNQ", "futures", "v2b_plain", "S_0_1_0", "1m", "15m", "USD", _p("live/state/mnq_v2b_plain_ablation_review/states/tp2_preopen_market1600_reverse/equity_curve.csv")),
        BookSpec("nq_plain_s100", "NQ plain V2B S_1_0_0", "NQ", "futures", "v2b_plain", "S_1_0_0", "1m", "15m", "USD", _p("live/state/v2b_full_history_winners/states/nq_v2b_full_history_plain_s_1_0_0/equity_curve.csv")),
        BookSpec("nq_plain_s010", "NQ plain V2B S_0_1_0", "NQ", "futures", "v2b_plain", "S_0_1_0", "1m", "15m", "USD", _p("live/state/v2b_full_history_winners/states/nq_v2b_full_history_plain_s_0_1_0/equity_curve.csv")),
        BookSpec("mes_plain_s100", "MES plain V2B S_1_0_0", "MES", "futures", "v2b_plain", "S_1_0_0", "1m", "15m", "USD", _p("live/state/v2b_full_history_winners/states/mes_v2b_full_history_plain_s_1_0_0/equity_curve.csv")),
        BookSpec("mes_plain_s010", "MES plain V2B S_0_1_0", "MES", "futures", "v2b_plain", "S_0_1_0", "1m", "15m", "USD", _p("live/state/v2b_full_history_winners/states/mes_v2b_full_history_plain_s_0_1_0/equity_curve.csv")),
        BookSpec("es_plain_s100", "ES plain V2B S_1_0_0", "ES", "futures", "v2b_plain", "S_1_0_0", "1m", "15m", "USD", _p("live/state/v2b_full_history_winners/states/es_v2b_full_history_plain_s_1_0_0/equity_curve.csv")),
        BookSpec("es_plain_s010", "ES plain V2B S_0_1_0", "ES", "futures", "v2b_plain", "S_0_1_0", "1m", "15m", "USD", _p("live/state/v2b_full_history_winners/states/es_v2b_full_history_plain_s_0_1_0/equity_curve.csv")),
        BookSpec("mym_plain_s100", "MYM plain V2B S_1_0_0", "MYM", "futures", "v2b_plain", "S_1_0_0", "1m", "15m", "USD", _p("live/state/v2b_full_history_winners/states/mym_v2b_full_history_plain_s_1_0_0/equity_curve.csv")),
        BookSpec("mym_plain_s010", "MYM plain V2B S_0_1_0", "MYM", "futures", "v2b_plain", "S_0_1_0", "1m", "15m", "USD", _p("live/state/v2b_full_history_winners/states/mym_v2b_full_history_plain_s_0_1_0/equity_curve.csv")),
        BookSpec("ym_plain_s100", "YM plain V2B S_1_0_0", "YM", "futures", "v2b_plain", "S_1_0_0", "1m", "15m", "USD", _p("live/state/v2b_full_history_winners/states/ym_v2b_full_history_plain_s_1_0_0/equity_curve.csv")),
        BookSpec("ym_plain_s010", "YM plain V2B S_0_1_0", "YM", "futures", "v2b_plain", "S_0_1_0", "1m", "15m", "USD", _p("live/state/v2b_full_history_winners/states/ym_v2b_full_history_plain_s_0_1_0/equity_curve.csv")),
        BookSpec("mnq_monday_opt", "MNQ Monday OR M3_S3_R2 opt", "MNQ", "futures", "monday_or", "M3_S3_R2_opt", "1m", "15m", "USD", _p("live/state/mnq_monday_or_m3_s3_r2_optimized/audits/mnq_monday_or_m3_s3_r2_skipjuloct_skiptue/mnq_monday_or_m3_s3_r2_skipjuloct_skiptue/equity_curve.csv"), universe_hint="primary"),
        BookSpec("mnq_monday_plan", "MNQ Monday OR M3_S3_R2 planned", "MNQ", "futures", "monday_or", "M3_S3_R2_plan", "1m", "15m", "USD", _p("live/state/mnq_monday_or_m3_s3_r2_optimized/audits/mnq_monday_or_m3_s3_r2/mnq_monday_or_m3_s3_r2/equity_curve.csv"), related_variant=True),
        BookSpec("nq_monday_opt", "NQ Monday OR M3_S3_R2 opt", "NQ", "futures", "monday_or", "M3_S3_R2_opt", "1m", "15m", "USD", _p("live/state/nq_monday_or_m3_s3_r2_optimized/audits/nq_monday_or_m3_s3_r2_skipjuloct_skiptue/nq_monday_or_m3_s3_r2_skipjuloct_skiptue/equity_curve.csv"), universe_hint="primary"),
        BookSpec("nq_monday_plan", "NQ Monday OR M3_S3_R2 planned", "NQ", "futures", "monday_or", "M3_S3_R2_plan", "1m", "15m", "USD", _p("live/state/nq_monday_or_m3_s3_r2_optimized/audits/nq_monday_or_m3_s3_r2/nq_monday_or_m3_s3_r2/equity_curve.csv"), related_variant=True),
        BookSpec("mes_monday_opt", "MES Monday OR M3_S3_R2 opt", "MES", "futures", "monday_or", "M3_S3_R2_opt", "1m", "15m", "USD", _p("live/state/equity_index_monday_monthly_orb_matrix/audits/mes_monday_m3_s3_r2_opt/mes_monday_m3_s3_r2_opt/equity_curve.csv"), universe_hint="primary"),
        BookSpec("mes_monday_plan", "MES Monday OR M3_S3_R2 planned", "MES", "futures", "monday_or", "M3_S3_R2_plan", "1m", "15m", "USD", _p("live/state/equity_index_monday_monthly_orb_matrix/audits/mes_monday_m3_s3_r2_plan/mes_monday_m3_s3_r2_plan/equity_curve.csv"), related_variant=True),
        BookSpec("es_monday_opt", "ES Monday OR M3_S3_R2 opt", "ES", "futures", "monday_or", "M3_S3_R2_opt", "1m", "15m", "USD", _p("live/state/equity_index_monday_monthly_orb_matrix/audits/es_monday_m3_s3_r2_opt/es_monday_m3_s3_r2_opt/equity_curve.csv"), universe_hint="primary"),
        BookSpec("mym_monday_opt", "MYM Monday OR M3_S3_R2 opt", "MYM", "futures", "monday_or", "M3_S3_R2_opt", "1m", "15m", "USD", _p("live/state/equity_index_monday_monthly_orb_matrix/audits/mym_monday_m3_s3_r2_opt/mym_monday_m3_s3_r2_opt/equity_curve.csv")),
        BookSpec("ym_monday_opt", "YM Monday OR M3_S3_R2 opt", "YM", "futures", "monday_or", "M3_S3_R2_opt", "1m", "15m", "USD", _p("live/state/equity_index_monday_monthly_orb_matrix/audits/ym_monday_m3_s3_r2_opt/ym_monday_m3_s3_r2_opt/equity_curve.csv")),
        BookSpec("mnq_monthly_oco", "MNQ Monthly OCO S_1_1_1", "MNQ", "futures", "monthly_orb_oco", "S_1_1_1", "1m", "monthly", "USD", _p("live/state/mnq_monthly_orb_variant_sweep_broker/audits/mnq_monthly_oco_S_1_1_1/mnq_monthly_oco_S_1_1_1/equity_curve.csv")),
        BookSpec("nq_monthly_oco", "NQ Monthly OCO S_1_1_1", "NQ", "futures", "monthly_orb_oco", "S_1_1_1", "1m", "monthly", "USD", _p("live/state/nq_monthly_orb_variant_sweep_broker/audits/nq_monthly_oco_S_1_1_1/nq_monthly_oco_S_1_1_1/equity_curve.csv")),
        BookSpec("mes_monthly_oco", "MES Monthly OCO S_1_1_1", "MES", "futures", "monthly_orb_oco", "S_1_1_1", "1m", "monthly", "USD", _p("live/state/equity_index_monday_monthly_orb_matrix/audits/mes_monthly_oco_S_1_1_1/mes_monthly_oco_S_1_1_1/equity_curve.csv")),
        BookSpec("es_monthly_oco", "ES Monthly OCO S_1_1_1", "ES", "futures", "monthly_orb_oco", "S_1_1_1", "1m", "monthly", "USD", _p("live/state/equity_index_monday_monthly_orb_matrix/audits/es_monthly_oco_S_1_1_1/es_monthly_oco_S_1_1_1/equity_curve.csv")),
        BookSpec("mym_monthly_oco", "MYM Monthly OCO S_1_1_1", "MYM", "futures", "monthly_orb_oco", "S_1_1_1", "1m", "monthly", "USD", _p("live/state/equity_index_monday_monthly_orb_matrix/audits/mym_monthly_oco_S_1_1_1/mym_monthly_oco_S_1_1_1/equity_curve.csv"), universe_hint="primary"),
        BookSpec("ym_monthly_oco", "YM Monthly OCO S_1_1_1", "YM", "futures", "monthly_orb_oco", "S_1_1_1", "1m", "monthly", "USD", _p("live/state/equity_index_monday_monthly_orb_matrix/audits/ym_monthly_oco_S_1_1_1/ym_monthly_oco_S_1_1_1/equity_curve.csv")),
        BookSpec("mnq_daily_p75", "MNQ daily P75 S_2R", "MNQ", "futures", "daily_p75", "all_year_S_2R", "daily", "daily", "USD", _p("live/state/daily_p75_range_v2b_broker/audits/mnq_p75_v2b_long_2R/mnq_p75_v2b_long_2R/equity_curve.csv")),
        BookSpec("nq_daily_p75", "NQ daily P75 S_1_2_2", "NQ", "futures", "daily_p75", "all_year_S_1_2_2", "daily", "daily", "USD", _p("live/state/daily_p75_range_v2b_sizing_sweep/audits/nq_all_year_S_1_2_2/nq_all_year_S_1_2_2/equity_curve.csv"), universe_hint="primary"),
        BookSpec("mes_daily_p75", "MES daily P75 S_2R", "MES", "futures", "daily_p75", "apr_dec_S_2R", "daily", "daily", "USD", _p("live/state/daily_p75_range_v2b_broker/audits/mes_p75_v2b_long_apr_dec_2R/mes_p75_v2b_long_apr_dec_2R/equity_curve.csv"), universe_hint="primary"),
        BookSpec("es_daily_p75", "ES daily P75 S_2R", "ES", "futures", "daily_p75", "apr_dec_S_2R", "daily", "daily", "USD", _p("live/state/daily_p75_range_v2b_broker/audits/es_p75_v2b_long_apr_dec_2R/es_p75_v2b_long_apr_dec_2R/equity_curve.csv"), universe_hint="primary"),
        BookSpec("mym_daily_p75", "MYM daily P75 S_1_1_3", "MYM", "futures", "daily_p75", "apr_dec_S_1_1_3", "daily", "daily", "USD", _p("live/state/daily_p75_range_v2b_sizing_sweep/audits/mym_apr_dec_S_1_1_3/mym_apr_dec_S_1_1_3/equity_curve.csv")),
        BookSpec("ym_daily_p75", "YM daily P75 S_3R", "YM", "futures", "daily_p75", "apr_dec_S_3R", "daily", "daily", "USD", _p("live/state/daily_p75_range_v2b_sizing_sweep/audits/ym_apr_dec_S_3R/ym_apr_dec_S_3R/equity_curve.csv")),
        BookSpec("mnq_weekly_p75", "MNQ weekly P75 prev_week_last", "MNQ", "futures", "weekly_p75", "prev_week_last_ALL_3_6R", "5m", "weekly", "USD", _p("live/state/weekly_p75_5m_broker/engine_audits/mnq_prev_week_last_all_6r_long/mnq_prev_week_last_all_6r_long/equity_curve.csv")),
        BookSpec("nq_weekly_p75", "NQ weekly P75 prev_week_last", "NQ", "futures", "weekly_p75", "prev_week_last_ALL_3_6R", "5m", "weekly", "USD", _p("live/state/weekly_p75_5m_broker/engine_audits/nq_prev_week_last_all_6r_long/nq_prev_week_last_all_6r_long/equity_curve.csv"), universe_hint="primary"),
        BookSpec("mes_weekly_p75", "MES weekly P75 prev_week_last", "MES", "futures", "weekly_p75", "prev_week_last_ALL_3_6R", "5m", "weekly", "USD", _p("live/state/weekly_p75_5m_broker/engine_audits/mes_prev_week_last_all_6r_long/mes_prev_week_last_all_6r_long/equity_curve.csv")),
        BookSpec("ym_weekly_p75", "YM weekly P75 prev_week_last", "YM", "futures", "weekly_p75", "prev_week_last_ALL_3_6R", "5m", "weekly", "USD", _p("live/state/weekly_p75_5m_broker/engine_audits/ym_prev_week_last_all_6r_long/ym_prev_week_last_all_6r_long/equity_curve.csv")),
        BookSpec("mym_weekly_p75", "MYM weekly P75 prev_week_last", "MYM", "futures", "weekly_p75", "prev_week_last_ALL_3_6R", "5m", "weekly", "USD", _p("live/state/weekly_p75_5m_broker/engine_audits/mym_prev_week_last_all_6r_long/mym_prev_week_last_all_6r_long/equity_curve.csv")),
        BookSpec("nq_clean_break", "NQ clean-break trail06_m4_e2_out_be", "NQ", "futures", "clean_break", "trail06_m4_e2_out_be", "1m", "5m", "USD", _p("live/state/v2b_clean_break_pyramid_trail_sizing_v1/states/nq_v2b_clean_break_trail06_m4_e2_out_be/equity_curve.csv")),
        BookSpec("mnq_clean_break", "MNQ clean-break trail06_m4_e2_out_be", "MNQ", "futures", "clean_break", "trail06_m4_e2_out_be", "1m", "5m", "USD", _p("live/state/v2b_clean_break_pyramid_trail_sizing_v1/states/mnq_v2b_clean_break_trail06_m4_e2_out_be/equity_curve.csv")),
    ]
    return rows


def _write_csv(path: Path, rows: Sequence[Dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    fields: List[str] = []
    for row in rows:
        for key in row:
            if key not in fields:
                fields.append(key)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _basket_id(keys: Sequence[str]) -> str:
    return "+".join(sorted(keys))


def _study_id(n: int, n_inst: int, n_fam: int, series: str) -> str:
    table = A_STUDY if series == "A" else F_STUDY
    return table.get((n, n_inst, n_fam), "%s_UNMAPPED" % series)


def _family_mix(families: Sequence[str], timeframes: Sequence[str], assets: Sequence[str], instruments: Sequence[str]) -> str:
    n_inst = len(set(instruments))
    n_fam = len(set(families))
    if n_inst == 1 and n_fam == 1:
        base = "same_instrument_same_family"
    elif n_inst == 1:
        base = "same_instrument_diff_family"
    elif n_fam == 1:
        base = "same_family_diff_instrument"
    else:
        base = "diff_family_diff_instrument"
    tfs = tuple(sorted(set(timeframes)))
    return "%s|tf:%s|ac:%s" % (base, "+".join(tfs), "+".join(sorted(set(assets))))


def _scale_for(native_stress: float, mode: str) -> float:
    stress = abs(float(native_stress))
    if stress <= 0:
        return 1.0
    if mode == "dd50":
        return DD50_DD / stress
    if mode == "a18":
        return (SLEEVE_CAPITAL / CAP_TO_DD_A18) / stress
    return 1.0


def _align_intersection(books: Dict[str, LoadedBook], keys: Sequence[str], start: pd.Timestamp, end: pd.Timestamp) -> pd.DatetimeIndex:
    calendars = [set(books[k].daily.loc[start:end].index) for k in keys]
    common = set.intersection(*calendars) if calendars else set()
    return pd.DatetimeIndex(sorted(common))


def _coverage_window(books: Dict[str, LoadedBook], keys: Sequence[str]) -> Tuple[pd.Timestamp, pd.Timestamp]:
    start = max(pd.Timestamp(books[k].coverage_start) for k in keys)
    end = min(pd.Timestamp(books[k].coverage_end) for k in keys)
    return start, end


def _common_universe_window(books: Dict[str, LoadedBook], keys: Sequence[str]) -> Tuple[pd.Timestamp, pd.Timestamp, str]:
    start = max(pd.Timestamp(books[k].coverage_start) for k in keys)
    end = min(pd.Timestamp(books[k].coverage_end) for k in keys)
    span = (end - start).days
    label = "all_eligible"
    if span < 365:
        label = "short_all_eligible"
    return start, end, label


def _sleeve_arrays(book: LoadedBook, calendar: pd.DatetimeIndex, scale: float) -> Dict[str, np.ndarray]:
    sl = book.daily.reindex(calendar)
    close = sl["close_equity_usd"].to_numpy(float) * scale
    stress = sl["intrabar_stress_equity_usd"].to_numpy(float) * scale
    realized = sl["realized_usd"].to_numpy(float) * scale
    units = sl["open_units"].to_numpy(float) * scale
    return {"close": close, "stress": stress, "realized": realized, "units": units}


def _combine(arrays: Sequence[Dict[str, np.ndarray]]) -> Dict[str, np.ndarray]:
    close = sum(a["close"] - a["close"][0] for a in arrays)
    stress = sum(a["stress"] - a["stress"][0] for a in arrays)
    realized = sum(a["realized"] - a["realized"][0] for a in arrays)
    units = sum(np.abs(a["units"]) for a in arrays)
    return {"close": close, "stress": stress, "realized": realized, "units": units}


def _pair_diag(a_pnl: np.ndarray, b_pnl: np.ndarray, a_units: np.ndarray, b_units: np.ndarray) -> Dict[str, float]:
    def corr(x, y) -> float:
        if np.std(x) == 0 or np.std(y) == 0:
            return float("nan")
        return float(np.corrcoef(x, y)[0, 1])
    both_exposed = (np.abs(a_units) > 1e-9) & (np.abs(b_units) > 1e-9)
    losing = (a_pnl < 0) | (b_pnl < 0)
    joint_neg = (a_pnl < 0) & (b_pnl < 0)
    return {
        "corr_daily_pnl": corr(a_pnl, b_pnl),
        "corr_simultaneous_exposure": corr(a_pnl[both_exposed], b_pnl[both_exposed]) if both_exposed.sum() > 5 else float("nan"),
        "corr_losing_periods": corr(a_pnl[losing], b_pnl[losing]) if losing.sum() > 5 else float("nan"),
        "joint_negative_day_frac": float(np.mean(joint_neg)),
        "overlap_position_frac": float(np.mean(both_exposed)),
        "a_zero_frac": float(np.mean(np.abs(a_pnl) < 1e-12)),
        "b_zero_frac": float(np.mean(np.abs(b_pnl) < 1e-12)),
        "either_zero_frac": float(np.mean((np.abs(a_pnl) < 1e-12) | (np.abs(b_pnl) < 1e-12))),
    }


def _loo(arrays: Sequence[Dict[str, np.ndarray]], capital_each: float, calendar: pd.DatetimeIndex) -> List[Dict[str, float]]:
    rows = []
    full = _combine(arrays)
    full_m = _metrics_from_path(full["close"], full["stress"], full["realized"], capital_each * len(arrays), calendar)
    for i in range(len(arrays)):
        remain = [arrays[j] for j in range(len(arrays)) if j != i]
        comb = _combine(remain)
        met = _metrics_from_path(comb["close"], comb["stress"], comb["realized"], capital_each * len(remain), calendar)
        rows.append(
            {
                "dropped": i,
                "loo_ns": met.get("ns"),
                "loo_sharpe": met.get("sharpe"),
                "loo_calmar": met.get("calmar"),
                "delta_ns": (full_m.get("ns") or 0) - (met.get("ns") or 0),
            }
        )
    return rows


def _regimes() -> pd.DataFrame:
    d = pd.read_csv(QQQ_PATH)
    d["date"] = pd.to_datetime(d["date"], utc=True, errors="coerce").dt.tz_localize(None).dt.normalize()
    d["close"] = pd.to_numeric(d["close"], errors="coerce")
    market = d.dropna().drop_duplicates("date").set_index("date")[["close"]]
    r = market["close"].pct_change()
    rv20 = r.rolling(20).std() * np.sqrt(252)
    rv20_lagged = rv20.shift(1)
    pct = rv20_lagged.rolling(252).apply(lambda x: float(pd.Series(x).rank(pct=True).iloc[-1]), raw=False)
    sma50 = market["close"].rolling(50).mean().shift(1)
    sma150 = market["close"].rolling(150).mean().shift(1)
    prev = market["close"].shift(1)
    vol = pd.Series(np.where(pct <= 1 / 3, "low", np.where(pct >= 2 / 3, "high", "normal")), index=market.index)
    vol[pct.isna()] = "warmup"
    trend = pd.Series(
        np.where((prev > sma50) & (sma50 > sma150), "bullish", np.where((prev < sma50) & (sma50 < sma150), "bearish", "transitional")),
        index=market.index,
    )
    trend[sma150.isna()] = "warmup"
    return pd.DataFrame({"vol_regime": vol, "trend_regime": trend})


def _bootstrap_ns(pnl: np.ndarray, capital: float, rng: np.random.Generator) -> Dict[str, float]:
    n = len(pnl)
    if n < BLOCK * 3:
        return {"boot_ns_p10": float("nan"), "boot_ns_p50": float("nan"), "boot_ns_p90": float("nan")}
    n_blocks = int(math.ceil(n / BLOCK))
    stats = []
    for _ in range(BOOTSTRAPS):
        starts = rng.integers(0, n - BLOCK + 1, size=n_blocks)
        sample = np.concatenate([pnl[s : s + BLOCK] for s in starts])[:n]
        equity = capital + np.cumsum(sample)
        peak = np.maximum.accumulate(equity)
        dd = float(np.min(equity - peak))
        net = float(equity[-1] - capital)
        stats.append(net / abs(dd) if dd else np.nan)
    arr = np.array(stats, dtype=float)
    return {
        "boot_ns_p10": float(np.nanpercentile(arr, 10)),
        "boot_ns_p50": float(np.nanpercentile(arr, 50)),
        "boot_ns_p90": float(np.nanpercentile(arr, 90)),
    }


def _best_year_removal(close_pnl: np.ndarray, index: pd.DatetimeIndex) -> float:
    if len(close_pnl) == 0:
        return float("nan")
    s = pd.Series(close_pnl, index=index)
    yearly = s.groupby(s.index.year).agg(["first", "last"])
    contrib = yearly["last"] - yearly["first"]
    if contrib.empty:
        return float(s.iloc[-1])
    best = contrib.idxmax()
    kept = s[s.index.year != best]
    if kept.empty:
        return 0.0
    return float(kept.iloc[-1] - kept.iloc[0])


def _futures_feasibility(books: Dict[str, LoadedBook], keys: Sequence[str], scales: Dict[str, float]) -> Dict[str, object]:
    native_im = 0.0
    native_mm = 0.0
    max_units = {}
    for key in keys:
        inst = books[key].spec.instrument
        units = max(books[key].max_open_units, 1.0)
        max_units[key] = units
        native_im += units * CME_IM.get(inst, 0.0)
        native_mm += units * CME_MM.get(inst, 0.0)
    min_inception = native_im / (1.0 - FREE_EQUITY_BUFFER) if native_im else float("nan")
    arith_units = {k: books[k].max_open_units * scales[k] for k in keys}
    out = {
        "native_im_cme": native_im,
        "native_mm_cme": native_mm,
        "min_inception_capital_cme": min_inception,
        "arith_max_units": json.dumps({k: round(v, 4) for k, v in arith_units.items()}),
        "integer_copies": 1,
        "margin_schedule": "constant_CME_proxy",
        "buffer": FREE_EQUITY_BUFFER,
    }
    for cap, label in ((100000.0, "cap100k"), (150000.0, "cap150k"), (200000.0, "cap200k")):
        affordable = native_im <= cap * (1.0 - FREE_EQUITY_BUFFER)
        copies = int(math.floor((cap * (1.0 - FREE_EQUITY_BUFFER)) / native_im)) if native_im else 0
        out["%s_feasible" % label] = bool(affordable and copies >= 1)
        out["%s_integer_copies" % label] = copies if affordable else 0
        out["%s_status" % label] = "feasible" if (affordable and copies >= 1) else "infeasible"
    trad_im = sum(max(books[k].max_open_units, 1.0) * TRADOVATE_IM.get(books[k].spec.instrument, 0.0) for k in keys)
    out["native_im_tradovate"] = trad_im
    out["min_inception_capital_tradovate"] = trad_im / (1.0 - FREE_EQUITY_BUFFER) if trad_im else float("nan")
    out["native_im_adverse_1p5"] = native_im * 1.5
    out["min_inception_capital_adverse"] = (native_im * 1.5) / (1.0 - FREE_EQUITY_BUFFER) if native_im else float("nan")
    return out


def _plot_heatmap(path: Path, matrix: pd.DataFrame, title: str) -> None:
    fig, ax = plt.subplots(figsize=(12, 10))
    im = ax.imshow(matrix.to_numpy(float), cmap="coolwarm", vmin=-1, vmax=1)
    ax.set_xticks(range(len(matrix.columns)))
    ax.set_yticks(range(len(matrix.index)))
    ax.set_xticklabels(matrix.columns, rotation=90, fontsize=7)
    ax.set_yticklabels(matrix.index, fontsize=7)
    ax.set_title(title)
    fig.colorbar(im, ax=ax, fraction=0.046)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=120)
    plt.close(fig)


def _plot_series(path: Path, series: pd.Series, title: str, ylabel: str) -> None:
    fig, ax = plt.subplots(figsize=(11, 5))
    ax.plot(series.index, series.values)
    ax.set_title(title)
    ax.set_ylabel(ylabel)
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=120)
    plt.close(fig)


def _plot_hist(path: Path, values: Sequence[float], title: str, xlabel: str) -> None:
    fig, ax = plt.subplots(figsize=(8, 4.5))
    arr = np.array([v for v in values if v is not None and np.isfinite(v)], dtype=float)
    if len(arr):
        ax.hist(arr, bins=30, color="#2b6cb0", alpha=0.85)
    ax.set_title(title)
    ax.set_xlabel(xlabel)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=120)
    plt.close(fig)


def run_universe(series: str, email: bool) -> Dict[str, object]:
    hub = REPO / (
        "live/state/certified_cfd_fx_metals_exhaustive_baskets"
        if series == "A"
        else "live/state/certified_futures_exhaustive_baskets"
    )
    catalog = cfd_catalog() if series == "A" else futures_catalog()
    dsr = (
        "TRL-CERTIFIED-CFD-FX-METALS-EXHAUSTIVE-A9AP-20261220"
        if series == "A"
        else "TRL-CERTIFIED-FUTURES-EXHAUSTIVE-F9FP-20261220"
    )
    run_id = begin_run(
        run_class="sidecar",
        variant_slug="certified_exhaustive_baskets_%s" % series.lower(),
        instrument="MULTI",
        hub_path=hub,
        dsr_trial_id=dsr,
        notes="Exhaustive frozen 2/3 basket discovery %s" % series,
    )
    try:
        _progress(hub, "loading catalog %s n=%d" % (series, len(catalog)))
        loaded: Dict[str, LoadedBook] = {}
        source_rows = []
        excluded = []
        for spec in catalog:
            try:
                book = load_book(spec)
            except Exception as exc:
                excluded.append({"book_id": spec.book_id, "reason": "load_failed:%s" % exc, "path": str(spec.equity_path)})
                source_rows.append(
                    {
                        "book_id": spec.book_id,
                        "path": str(spec.equity_path),
                        "exists": spec.equity_path.exists(),
                        "status": "EXCLUDED",
                        "reason": str(exc),
                    }
                )
                continue
            if book.causality.startswith("violations"):
                excluded.append({"book_id": spec.book_id, "reason": book.causality, "path": str(spec.equity_path)})
                source_rows.append({"book_id": spec.book_id, "path": str(spec.equity_path), "exists": True, "status": "EXCLUDED", "reason": book.causality, "sha256": book.sha256})
                continue
            if abs(book.native.get("stress_dd_usd", 0.0) or 0.0) <= 0 and abs(book.native.get("net_usd", 0.0) or 0.0) == 0:
                excluded.append({"book_id": spec.book_id, "reason": "empty_path", "path": str(spec.equity_path)})
                continue
            loaded[spec.book_id] = book
            source_rows.append(
                {
                    "book_id": spec.book_id,
                    "path": str(spec.equity_path.relative_to(REPO)),
                    "exists": True,
                    "status": "CERTIFIED_MECHANICAL",
                    "sha256": book.sha256,
                    "engine_git": _git_head(),
                    "causality": book.causality,
                    "coverage_start": book.coverage_start,
                    "coverage_end": book.coverage_end,
                    "campaigns": book.campaigns,
                    "fills": book.fills,
                    "native_net": book.native.get("net_usd"),
                    "native_stress": book.native.get("stress_dd_usd"),
                }
            )
        diagnostic_keys = sorted(loaded)
        primary_keys = sorted(k for k, b in loaded.items() if b.independently_profitable)
        n_diag = len(diagnostic_keys)
        n_prim = len(primary_keys)
        expected_pairs = n_diag * (n_diag - 1) // 2
        expected_triples = n_diag * (n_diag - 1) * (n_diag - 2) // 6
        _progress(hub, "certified diagnostic=%d primary=%d expected pairs=%d triples=%d" % (n_diag, n_prim, expected_pairs, expected_triples))

        universe_rows = []
        baseline_rows = []
        campaign_rows = []
        for key, book in loaded.items():
            spec = book.spec
            universe_rows.append(
                {
                    "book_id": spec.book_id,
                    "label": spec.label,
                    "instrument": spec.instrument,
                    "asset_class": spec.asset_class,
                    "family": spec.family,
                    "config": spec.config,
                    "execution_tf": spec.timeframe,
                    "decision_tf": spec.decision_tf,
                    "quote": spec.quote,
                    "related_variant": spec.related_variant,
                    "primary": key in primary_keys,
                    "diagnostic": True,
                    "independently_profitable": book.independently_profitable,
                    "sparse": book.sparse,
                    "shared_underlying": SHARED_UNDERLYING.get(spec.instrument, spec.instrument),
                    "coverage_start": book.coverage_start,
                    "coverage_end": book.coverage_end,
                    "currency_method": "constant_110_JPYUSD" if spec.quote == "JPY" else "native_USD",
                    "spread_commission_slippage": "frozen_tape_native_assumptions",
                    "financing": "as_in_source_tape_or_unavailable",
                    "sizing": spec.config,
                }
            )
            baseline_rows.append(
                {
                    "book_id": spec.book_id,
                    "label": spec.label,
                    "net_usd": book.native.get("net_usd"),
                    "stress_dd_usd": book.native.get("stress_dd_usd"),
                    "close_dd_usd": book.native.get("close_dd_usd"),
                    "ns": book.native.get("ns"),
                    "sharpe": book.native.get("sharpe"),
                    "cagr": book.native.get("cagr"),
                    "start": book.coverage_start,
                    "end": book.coverage_end,
                    "days": book.native.get("days"),
                    "campaigns": book.campaigns,
                    "fills": book.fills,
                    "profit_factor": book.profit_factor,
                    "independently_profitable": book.independently_profitable,
                    "primary": key in primary_keys,
                    "sparse": book.sparse,
                    "dd50_scale": _scale_for(book.native.get("stress_dd_usd") or 0.0, "dd50"),
                    "a18_scale": _scale_for(book.native.get("stress_dd_usd") or 0.0, "a18"),
                }
            )
            campaign_rows.append(
                {
                    "book_id": spec.book_id,
                    "campaigns": book.campaigns,
                    "fills": book.fills,
                    "profit_factor": book.profit_factor,
                    "sparse": book.sparse,
                    "note": "fills_are_not_campaigns",
                }
            )

        common_start, common_end, common_label = _common_universe_window(loaded, diagnostic_keys)
        if (common_end - common_start).days < 365:
            # Predefined coverage cohorts rather than collapsing to the newest instrument.
            if series == "A":
                cohort_keys = [k for k in diagnostic_keys if pd.Timestamp(loaded[k].coverage_start) <= pd.Timestamp("2017-01-01")]
            else:
                cohort_keys = [k for k in diagnostic_keys if pd.Timestamp(loaded[k].coverage_start) <= pd.Timestamp("2019-06-01")]
            if len(cohort_keys) >= 2:
                common_start, common_end, _ = _common_universe_window(loaded, cohort_keys)
                common_label = "coverage_cohort"
        _progress(hub, "common window %s %s -> %s" % (common_label, common_start.date(), common_end.date()))

        regimes = _regimes()
        rng = np.random.default_rng(RNG_SEED)

        # Correlation / overlap matrices on common window intersection of each pair later; also full native overlap.
        corr_rows = []
        overlap_rows = []
        for a, b in itertools.combinations(diagnostic_keys, 2):
            start, end = _coverage_window(loaded, [a, b])
            cal = _align_intersection(loaded, [a, b], start, end)
            if len(cal) < 20:
                continue
            pa = loaded[a].daily.reindex(cal)["close_equity_usd"].diff().fillna(0.0).to_numpy(float)
            pb = loaded[b].daily.reindex(cal)["close_equity_usd"].diff().fillna(0.0).to_numpy(float)
            ua = loaded[a].daily.reindex(cal)["open_units"].to_numpy(float)
            ub = loaded[b].daily.reindex(cal)["open_units"].to_numpy(float)
            diag = _pair_diag(pa, pb, ua, ub)
            corr_rows.append({"a": a, "b": b, "overlap_start": str(cal[0].date()), "overlap_end": str(cal[-1].date()), "days": len(cal), **diag})
            # concurrent drawdown: both sleeves below their own peak
            ca = loaded[a].daily.reindex(cal)["close_equity_usd"]
            cb = loaded[b].daily.reindex(cal)["close_equity_usd"]
            dda = ca - ca.cummax()
            ddb = cb - cb.cummax()
            overlap_rows.append(
                {
                    "a": a,
                    "b": b,
                    "concurrent_dd_frac": float(((dda < 0) & (ddb < 0)).mean()),
                    "overlap_position_frac": diag["overlap_position_frac"],
                    "corr_daily_pnl": diag["corr_daily_pnl"],
                }
            )

        pair_rows = []
        triple_rows = []
        class_rows = []
        joint_rows = []
        yearly_rows = []
        contrib_rows = []
        feas_rows = []
        regime_rows = []
        robust_rows = []
        recon_rows = []
        common_leader_src = []
        max_leader_src = []

        combos = list(itertools.combinations(diagnostic_keys, 2)) + list(itertools.combinations(diagnostic_keys, 3))
        _progress(hub, "enumerating %d baskets" % len(combos))
        for idx, combo in enumerate(combos, 1):
            keys = tuple(sorted(combo))
            bid = _basket_id(keys)
            n = len(keys)
            instruments = [loaded[k].spec.instrument for k in keys]
            families = [loaded[k].spec.family for k in keys]
            assets = [loaded[k].spec.asset_class for k in keys]
            tfs = [loaded[k].spec.timeframe for k in keys]
            study = _study_id(n, len(set(instruments)), len(set(families)), series)
            mix = _family_mix(families, tfs, assets, instruments)
            primary_basket = all(k in primary_keys for k in keys)
            start, end = _coverage_window(loaded, keys)
            cal = _align_intersection(loaded, keys, start, end)
            class_rows.append(
                {
                    "basket_id": bid,
                    "study": study,
                    "members": n,
                    "unique_instruments": len(set(instruments)),
                    "unique_families": len(set(families)),
                    "books": bid,
                    "primary_basket": primary_basket,
                    "mix": mix,
                    "shared_underlyings": "+".join(sorted({SHARED_UNDERLYING.get(i, i) for i in instruments})),
                    "asset_mix": "+".join(sorted(set(assets))),
                    "timeframe_mix": "+".join(sorted(set(tfs))),
                }
            )
            joint_rows.append(
                {
                    "basket_id": bid,
                    "status": "TAPE_ADDITIVE_SHARED_ACCOUNT_UNVERIFIED",
                    "joint_engine_replay": False,
                    "note": "Additive frozen Engine+PaperBroker tapes; shared-account netting, margin reservation, and liquidation unverified",
                }
            )
            if len(cal) < 40:
                row = {
                    "basket_id": bid,
                    "study": study,
                    "books": bid,
                    "members": n,
                    "status": "insufficient_shared_history",
                    "shared_start": str(start.date()) if pd.notna(start) else "",
                    "shared_end": str(end.date()) if pd.notna(end) else "",
                    "days": int(len(cal)),
                    "primary_basket": primary_basket,
                }
                (pair_rows if n == 2 else triple_rows).append(row)
                continue

            scales = {k: _scale_for(loaded[k].native.get("stress_dd_usd") or 0.0, "dd50") for k in keys}
            arrays = [_sleeve_arrays(loaded[k], cal, scales[k]) for k in keys]
            comb = _combine(arrays)
            capital = SLEEVE_CAPITAL * n
            met = _metrics_from_path(comb["close"], comb["stress"], comb["realized"], capital, cal)
            # additive same-day stress envelope
            additive_stress = 0.0
            for arr in arrays:
                peak = np.maximum.accumulate(SLEEVE_CAPITAL + (arr["close"] - arr["close"][0]))
                additive_stress += float(np.min((SLEEVE_CAPITAL + (arr["stress"] - arr["stress"][0])) - peak))
            sleeve_pnls = [(arr["close"] - arr["close"][0]) for arr in arrays]
            contrib = []
            total_net = met["net_usd"] if met else 0.0
            for i, key in enumerate(keys):
                sleeve_net = float(sleeve_pnls[i][-1])
                contrib.append(sleeve_net)
                contrib_rows.append(
                    {
                        "basket_id": bid,
                        "book_id": key,
                        "sleeve_net": sleeve_net,
                        "profit_share": (sleeve_net / total_net) if total_net else float("nan"),
                        "window": "max_shared",
                    }
                )
            abs_contrib = [abs(x) for x in contrib]
            dominance = (max(abs_contrib) / sum(abs_contrib)) if sum(abs_contrib) else float("nan")
            balanced = bool(dominance <= 0.60) if np.isfinite(dominance) else False
            # pairwise diagnostics averaged
            pair_corrs = []
            overlap_fracs = []
            zero_fracs = []
            for i, j in itertools.combinations(range(n), 2):
                pa = np.diff(sleeve_pnls[i], prepend=sleeve_pnls[i][0])
                pb = np.diff(sleeve_pnls[j], prepend=sleeve_pnls[j][0])
                pa[0] = 0.0
                pb[0] = 0.0
                diag = _pair_diag(pa, pb, arrays[i]["units"], arrays[j]["units"])
                pair_corrs.append(diag["corr_daily_pnl"])
                overlap_fracs.append(diag["overlap_position_frac"])
                zero_fracs.append(diag["either_zero_frac"])
            mean_corr = float(np.nanmean(pair_corrs)) if pair_corrs else float("nan")
            sparse_corr_flag = bool(np.nanmean(zero_fracs) > 0.60) if zero_fracs else False
            loo = _loo(arrays, SLEEVE_CAPITAL, cal)
            # A18 and equal-total views
            a18_scales = {k: _scale_for(loaded[k].native.get("stress_dd_usd") or 0.0, "a18") for k in keys}
            a18_arrays = [_sleeve_arrays(loaded[k], cal, a18_scales[k]) for k in keys]
            a18 = _combine(a18_arrays)
            a18_met = _metrics_from_path(a18["close"], a18["stress"], a18["realized"], capital, cal)
            eq_each = EQUAL_TOTAL / n
            # equal total uses native path scaled so each sleeve capital equals eq_each after DD50 shape? User said equal sleeve capital allocations on $100k.
            # Use DD50-normalized sleeve returns rescaled to equal capital.
            eq_arrays = []
            for arr in arrays:
                factor = eq_each / SLEEVE_CAPITAL
                eq_arrays.append({k: v * factor for k, v in arr.items()})
            eq = _combine(eq_arrays)
            eq_met = _metrics_from_path(eq["close"], eq["stress"], eq["realized"], EQUAL_TOTAL, cal)

            # causal 2y warmup
            warmup_end = pd.Timestamp(year=cal[0].year + 2, month=1, day=1) - pd.Timedelta(days=1)
            causal_met = {}
            if cal[-1] > warmup_end:
                warm_cal = cal[cal <= warmup_end]
                oos_cal = cal[cal > warmup_end]
                if len(warm_cal) > 60 and len(oos_cal) > 40:
                    causal_scales = {}
                    for k in keys:
                        warm = loaded[k].daily.reindex(warm_cal)
                        native_warm = _metrics_from_path(
                            warm["close_equity_usd"].to_numpy(float),
                            warm["intrabar_stress_equity_usd"].to_numpy(float),
                            warm["realized_usd"].to_numpy(float),
                            SLEEVE_CAPITAL,
                            warm_cal,
                        )
                        causal_scales[k] = _scale_for(native_warm.get("stress_dd_usd") or 0.0, "dd50")
                    causal_arrays = [_sleeve_arrays(loaded[k], oos_cal, causal_scales[k]) for k in keys]
                    causal = _combine(causal_arrays)
                    causal_met = _metrics_from_path(causal["close"], causal["stress"], causal["realized"], capital, oos_cal)
                    causal_met["warmup_end"] = str(warmup_end.date())
                    causal_met["oos_start"] = str(oos_cal[0].date())

            # common window metrics if basket covers it
            common_met = {}
            if cal[0] <= common_start and cal[-1] >= common_end:
                ccal = cal[(cal >= common_start) & (cal <= common_end)]
                if len(ccal) >= 40:
                    c_arrays = [_sleeve_arrays(loaded[k], ccal, scales[k]) for k in keys]
                    ccomb = _combine(c_arrays)
                    common_met = _metrics_from_path(ccomb["close"], ccomb["stress"], ccomb["realized"], capital, ccal)
                    common_met["common_start"] = str(ccal[0].date())
                    common_met["common_end"] = str(ccal[-1].date())

            hold_met = {}
            hcal = cal[cal >= HOLDOUT_START]
            if len(hcal) >= 40:
                h_arrays = [_sleeve_arrays(loaded[k], hcal, scales[k]) for k in keys]
                hcomb = _combine(h_arrays)
                hold_met = _metrics_from_path(hcomb["close"], hcomb["stress"], hcomb["realized"], capital, hcal)

            pnl = np.diff(SLEEVE_CAPITAL * n + comb["close"], prepend=SLEEVE_CAPITAL * n)
            pnl[0] = 0.0
            boot = _bootstrap_ns(pnl, capital, rng)
            friction_net = float(met["net_usd"]) - 0.10 * float(np.sum(np.abs(pnl)))
            byr = _best_year_removal(comb["close"], cal)

            # regimes
            joined = pd.DataFrame({"pnl": pnl, "date": cal}).set_index("date").join(regimes, how="left")
            for (vol, trend), g in joined.groupby(["vol_regime", "trend_regime"], dropna=False):
                if vol == "warmup" or trend == "warmup" or pd.isna(vol) or pd.isna(trend):
                    continue
                regime_rows.append(
                    {
                        "basket_id": bid,
                        "vol_regime": vol,
                        "trend_regime": trend,
                        "days": int(len(g)),
                        "net_usd": float(g["pnl"].sum()),
                        "neg_day_frac": float((g["pnl"] < 0).mean()),
                    }
                )

            recon_rows.append(
                {
                    "basket_id": bid,
                    "starting_capital": capital,
                    "realized_net": met.get("realized_net_usd"),
                    "unrealized_net": met.get("unrealized_net_usd"),
                    "terminal_equity": met.get("terminal_equity"),
                    "recon_error": (capital + (met.get("realized_net_usd") or 0) + (met.get("unrealized_net_usd") or 0)) - (met.get("terminal_equity") or 0),
                    "open_terminal_mtm": met.get("unrealized_net_usd"),
                }
            )
            if series == "F":
                feas = _futures_feasibility(loaded, keys, scales)
                feas_rows.append({"basket_id": bid, "books": bid, **feas})
            else:
                feas_rows.append(
                    {
                        "basket_id": bid,
                        "books": bid,
                        "status": "cfd_fx_metals_arithmetic_only",
                        "note": "Integer futures feasibility not applicable",
                    }
                )

            row = {
                "basket_id": bid,
                "study": study,
                "books": bid,
                "members": n,
                "unique_instruments": len(set(instruments)),
                "unique_families": len(set(families)),
                "primary_basket": primary_basket,
                "mix": mix,
                "asset_mix": "+".join(sorted(set(assets))),
                "timeframe_mix": "+".join(sorted(set(tfs))),
                "status": "ok",
                "shared_start": str(cal[0].date()),
                "shared_end": str(cal[-1].date()),
                "days": int(len(cal)),
                "coverage_gaps_not_ffilled": True,
                "sizing": "DD50_retrospective",
                "dd50_scales": json.dumps({k: round(scales[k], 6) for k in keys}),
                **{k: met.get(k) for k in met if k != "year_map"},
                "additive_stress_envelope": additive_stress,
                "profit_factor": float(np.nanmean([loaded[k].profit_factor for k in keys if np.isfinite(loaded[k].profit_factor)])) if keys else float("nan"),
                "campaigns": int(sum(loaded[k].campaigns for k in keys)),
                "fills": int(sum(loaded[k].fills for k in keys)),
                "exposure_days": int(np.sum(comb["units"] > 1e-9)),
                "mean_pair_corr": mean_corr,
                "mean_overlap_frac": float(np.nanmean(overlap_fracs)) if overlap_fracs else float("nan"),
                "sparse_zero_flag": sparse_corr_flag,
                "dominance_share": dominance,
                "balanced_contributions": balanced,
                "a18_net": a18_met.get("net_usd"),
                "a18_ns": a18_met.get("ns"),
                "a18_stress": a18_met.get("max_mtm_stress_dd"),
                "eq100k_net": eq_met.get("net_usd"),
                "eq100k_cagr": eq_met.get("cagr"),
                "eq100k_ns": eq_met.get("ns"),
                "eq100k_terminal": eq_met.get("terminal_equity"),
                "common_net": common_met.get("net_usd"),
                "common_ns": common_met.get("ns"),
                "common_cagr": common_met.get("cagr"),
                "common_sharpe": common_met.get("sharpe"),
                "common_calmar": common_met.get("calmar"),
                "common_stress": common_met.get("max_mtm_stress_dd"),
                "common_terminal": common_met.get("terminal_equity"),
                "holdout_net": hold_met.get("net_usd"),
                "holdout_ns": hold_met.get("ns"),
                "causal_oos_net": causal_met.get("net_usd"),
                "causal_oos_ns": causal_met.get("ns"),
                "causal_oos_start": causal_met.get("oos_start"),
                "loo_min_ns": min((r["loo_ns"] for r in loo if r["loo_ns"] is not None), default=float("nan")),
                "joint_broker": "UNVERIFIED",
            }
            (pair_rows if n == 2 else triple_rows).append(row)
            if common_met:
                common_leader_src.append(row)
            max_leader_src.append(row)
            for year, val in (met.get("year_map") or {}).items():
                yearly_rows.append({"basket_id": bid, "year": year, "net_usd": val, "window": "max_shared_dd50"})
            robust_rows.append(
                {
                    "basket_id": bid,
                    **boot,
                    "friction_net_proxy": friction_net,
                    "best_year_removed_net": byr,
                    "loo_min_ns": row["loo_min_ns"],
                    "causal_oos_ns": causal_met.get("ns"),
                    "holdout_ns": hold_met.get("ns"),
                }
            )
            if idx % 250 == 0:
                _progress(hub, "processed %d/%d baskets" % (idx, len(combos)))

        actual_pairs = len(pair_rows)
        actual_triples = len(triple_rows)
        if actual_pairs != expected_pairs or actual_triples != expected_triples:
            raise RuntimeError(
                "enumeration mismatch pairs %d/%d triples %d/%d" % (actual_pairs, expected_pairs, actual_triples, expected_triples)
            )

        def leaders(src: List[Dict[str, object]], field: str, reverse: bool = True, n: int = 25) -> List[Dict[str, object]]:
            ok = [r for r in src if r.get("status") == "ok" and r.get(field) is not None and np.isfinite(r.get(field))]
            # Avoid treating near-zero DD ratios as automatically superior: require |stress| > 1% of capital.
            if field in {"ns", "calmar", "common_ns", "common_calmar"}:
                ok = [r for r in ok if abs(float(r.get("max_mtm_stress_dd") or r.get("common_stress") or 0.0)) > 0.01 * float(r.get("starting_capital") or 1.0)]
            ok.sort(key=lambda r: float(r.get(field) or 0.0), reverse=reverse)
            out = []
            for i, r in enumerate(ok[:n], 1):
                out.append({"rank": i, "metric": field, "basket_id": r["basket_id"], "study": r["study"], "value": r.get(field), "ns": r.get("ns"), "cagr": r.get("cagr"), "terminal_equity": r.get("terminal_equity"), "note": "discovery_conditioned"})
            return out

        common_board = []
        for field, rev in (
            ("common_terminal", True),
            ("common_cagr", True),
            ("common_ns", True),
            ("common_calmar", True),
            ("common_sharpe", True),
            ("common_stress", False),
        ):
            common_board.extend(leaders(common_leader_src, field, rev))
        max_board = []
        for field, rev in (
            ("terminal_equity", True),
            ("cagr", True),
            ("ns", True),
            ("calmar", True),
            ("sharpe", True),
            ("max_mtm_stress_dd", False),
        ):
            max_board.extend(leaders(max_leader_src, field, rev))

        # class distribution
        class_dist = []
        frame = pd.DataFrame([r for r in pair_rows + triple_rows if r.get("status") == "ok"])
        if not frame.empty:
            for study, g in frame.groupby("study"):
                class_dist.append(
                    {
                        "study": study,
                        "n": int(len(g)),
                        "median_ns": float(g["ns"].median()),
                        "median_cagr": float(g["cagr"].median()),
                        "median_corr": float(g["mean_pair_corr"].median()),
                        "median_stress": float(g["max_mtm_stress_dd"].median()),
                        "frac_balanced": float(g["balanced_contributions"].mean()),
                        "frac_sparse_corr": float(g["sparse_zero_flag"].mean()),
                    }
                )
        # empty categories preserved
        expected_studies = (["A9"] if series == "A" else ["F9"]) + [
            (("A" if series == "A" else "F") + code[1:]) for code in ["AA", "AB", "AC", "AD", "AE", "AF", "AG", "AH", "AI", "AJ", "AK", "AL", "AM"]
        ]
        present = {r["study"] for r in class_rows}
        for study in expected_studies:
            if study not in present and study not in {r["study"] for r in class_dist}:
                class_dist.append({"study": study, "n": 0, "median_ns": None, "note": "empty_preserved"})

        _write_csv(hub / "UNIVERSE_MANIFEST.csv", universe_rows)
        _write_csv(hub / "SOURCE_VERIFICATION.csv", source_rows + excluded)
        _write_csv(hub / "STANDALONE_BASELINES.csv", baseline_rows)
        _write_csv(hub / "ALL_PAIRS.csv", pair_rows)
        _write_csv(hub / "ALL_TRIPLES.csv", triple_rows)
        _write_csv(hub / "BASKET_CLASSIFICATION.csv", class_rows)
        _write_csv(hub / "JOINT_BROKER_VERIFICATION.csv", joint_rows)
        _write_csv(hub / "COMMON_WINDOW_LEADERBOARD.csv", common_board)
        _write_csv(hub / "MAX_SHARED_HISTORY_LEADERBOARD.csv", max_board)
        _write_csv(hub / "YEARLY_RETURNS.csv", yearly_rows)
        _write_csv(hub / "CORRELATION_MATRIX.csv", corr_rows)
        _write_csv(hub / "DRAWDOWN_OVERLAP_MATRIX.csv", overlap_rows)
        _write_csv(hub / "SLEEVE_CONTRIBUTIONS.csv", contrib_rows)
        _write_csv(hub / "CAMPAIGN_SAMPLE_COUNTS.csv", campaign_rows)
        _write_csv(hub / "CAPITAL_FEASIBILITY.csv", feas_rows)
        _write_csv(hub / "REGIME_ATTRIBUTION.csv", regime_rows)
        _write_csv(hub / "ROBUSTNESS_SUMMARY.csv", robust_rows)
        _write_csv(hub / "ACCOUNTING_RECONCILIATION.csv", recon_rows)
        _write_csv(hub / "CLASS_DISTRIBUTION.csv", class_dist)
        pd.DataFrame(pair_rows + triple_rows).to_csv(hub / "ALL_BASKETS.csv", index=False)

        charts = hub / "charts"
        charts.mkdir(exist_ok=True)
        if corr_rows:
            keys = diagnostic_keys
            mat = pd.DataFrame(np.eye(len(keys)), index=keys, columns=keys)
            for row in corr_rows:
                mat.loc[row["a"], row["b"]] = row["corr_daily_pnl"]
                mat.loc[row["b"], row["a"]] = row["corr_daily_pnl"]
            mat.to_csv(hub / "CORRELATION_SQUARE.csv")
            _plot_heatmap(charts / "correlation_heatmap.png", mat.fillna(0.0), "%s pairwise daily P&L correlation" % series)
        if overlap_rows:
            keys = diagnostic_keys
            mat = pd.DataFrame(np.zeros((len(keys), len(keys))), index=keys, columns=keys)
            for row in overlap_rows:
                mat.loc[row["a"], row["b"]] = row["concurrent_dd_frac"]
                mat.loc[row["b"], row["a"]] = row["concurrent_dd_frac"]
            _plot_heatmap(charts / "drawdown_overlap_heatmap.png", mat, "%s concurrent drawdown fraction" % series)
        ok_rows = [r for r in pair_rows + triple_rows if r.get("status") == "ok"]
        _plot_hist(charts / "ns_distribution.png", [r.get("ns") for r in ok_rows], "%s basket N/S distribution" % series, "N/S")
        _plot_hist(charts / "cagr_distribution.png", [r.get("cagr") for r in ok_rows], "%s basket CAGR distribution" % series, "CAGR")
        _plot_hist(charts / "corr_distribution.png", [r.get("mean_pair_corr") for r in ok_rows], "%s mean pairwise correlation" % series, "corr")

        # representative equity/dd/nav charts for descriptive leaders only
        for board_name, board in (("max", max_board), ("common", common_board)):
            top = [r for r in board if r.get("metric") in {"ns", "common_ns"}][:3]
            for item in top:
                keys = item["basket_id"].split("+")
                start, end = _coverage_window(loaded, keys)
                cal = _align_intersection(loaded, keys, start, end)
                if len(cal) < 40:
                    continue
                scales = {k: _scale_for(loaded[k].native.get("stress_dd_usd") or 0.0, "dd50") for k in keys}
                arrays = [_sleeve_arrays(loaded[k], cal, scales[k]) for k in keys]
                comb = _combine(arrays)
                equity = pd.Series(SLEEVE_CAPITAL * len(keys) + comb["close"], index=cal)
                peak = equity.cummax()
                dd = equity - peak
                _plot_series(charts / ("%s_%s_equity.png" % (board_name, item["basket_id"].replace("+", "_"))), equity, "%s equity %s" % (series, item["basket_id"]), "USD")
                _plot_series(charts / ("%s_%s_dd.png" % (board_name, item["basket_id"].replace("+", "_"))), dd, "%s drawdown %s" % (series, item["basket_id"]), "USD")
                _plot_series(charts / ("%s_%s_nav.png" % (board_name, item["basket_id"].replace("+", "_"))), equity / (SLEEVE_CAPITAL * len(keys)), "%s per-dollar NAV %s" % (series, item["basket_id"]), "NAV")

        if regime_rows:
            rdf = pd.DataFrame(regime_rows)
            agg = rdf.groupby(["vol_regime", "trend_regime"], as_index=False)["net_usd"].median()
            fig, ax = plt.subplots(figsize=(8, 4.5))
            labels = ["%s/%s" % (a, b) for a, b in zip(agg["vol_regime"], agg["trend_regime"])]
            ax.bar(labels, agg["net_usd"])
            ax.set_title("%s median basket P&L by frozen regime" % series)
            ax.tick_params(axis="x", rotation=45)
            fig.tight_layout()
            fig.savefig(charts / "regime_median_pnl.png", dpi=120)
            plt.close(fig)

        summary = {
            "series": series,
            "hub": str(hub.relative_to(REPO)),
            "diagnostic_n": n_diag,
            "primary_n": n_prim,
            "pairs": actual_pairs,
            "triples": actual_triples,
            "expected_pairs": expected_pairs,
            "expected_triples": expected_triples,
            "common_start": str(common_start.date()),
            "common_end": str(common_end.date()),
            "common_label": common_label,
            "excluded": excluded,
            "median_pair_ns": float(pd.Series([r.get("ns") for r in pair_rows if r.get("status") == "ok"]).median()) if pair_rows else None,
            "median_triple_ns": float(pd.Series([r.get("ns") for r in triple_rows if r.get("status") == "ok"]).median()) if triple_rows else None,
            "median_pair_corr": float(pd.Series([r.get("mean_pair_corr") for r in pair_rows if r.get("status") == "ok"]).median()) if pair_rows else None,
            "median_triple_corr": float(pd.Series([r.get("mean_pair_corr") for r in triple_rows if r.get("status") == "ok"]).median()) if triple_rows else None,
            "joint_broker": "UNVERIFIED",
            "stance": "RESEARCH ONLY / CONTINUE PAPER",
            "class_distribution": class_dist,
            "run_id": run_id,
            "dsr": dsr,
        }
        (hub / "SUMMARY.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
        complete_run(run_id, notes="exhaustive baskets %s complete" % series, meta=summary)
        _progress(hub, "complete pairs=%d triples=%d" % (actual_pairs, actual_triples))
        return summary
    except Exception:
        fail_run(run_id, notes=traceback.format_exc()[-1500:])
        raise


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--universe", choices=["cfd", "futures", "both"], default="both")
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    results = {}
    try:
        if args.universe in {"cfd", "both"}:
            results["A"] = run_universe("A", args.email)
        if args.universe in {"futures", "both"}:
            results["F"] = run_universe("F", args.email)
        if args.email:
            body = ["Exhaustive frozen-book basket discovery complete.", "Research only / continue paper.", ""]
            for key, summary in results.items():
                body.append("%s hub %s: diagnostic %s primary %s pairs %s triples %s" % (
                    key, summary["hub"], summary["diagnostic_n"], summary["primary_n"], summary["pairs"], summary["triples"]
                ))
                body.append("median pair N/S %s; median triple N/S %s; joint broker %s" % (
                    summary.get("median_pair_ns"), summary.get("median_triple_ns"), summary.get("joint_broker")
                ))
            send_email(subject="potions: exhaustive frozen-book basket discovery complete", body="\n".join(body))
        print(json.dumps(results, indent=2, default=str))
        return 0
    except Exception:
        if args.email:
            send_email(subject="potions: exhaustive frozen-book basket discovery crashed", body=traceback.format_exc())
        raise


if __name__ == "__main__":
    raise SystemExit(main())
