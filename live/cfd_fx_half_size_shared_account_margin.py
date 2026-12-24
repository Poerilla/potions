"""CFD/FX half-size shared-account margin study.

Named joint book: XAUUSD hourly P75 cap1, XAUUSD half-size-narrow conservative
width throttle, and NAS100 v2b normal-width S_0_0_1. Then the same half-size
margin-sized account protocol for every verified CFD/FX/metals book with
published N/S > 2.5, both standalone and as a pair with gold hourly P75
best (XAUUSD both cap1).

Frozen Engine+PaperBroker tapes. Research only.

  python -m live.cfd_fx_half_size_shared_account_margin --email
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .certified_exhaustive_baskets import JPY_USD, _usd
from .notify_email import send_email
from .replay_audit import POINT_VALUES, units_from_live_fills
from .run_ledger import begin_run, complete_run, fail_run, log_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "cfd_fx_half_size_shared_account_margin"
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
NY = "America/New_York"
HALF = 0.5
NS_MIN = 2.5
GOLD_HOURLY_BEST = "xauusd_hourly_cap1"
MM_FRAC = 0.50
FREE_TIGHT = 0.25
AUDUSD_PROXY = 0.70

MARGIN_RATE = {
    "EURUSD": 0.0333,
    "GBPUSD": 0.0333,
    "USDJPY": 0.0333,
    "AUDJPY": 0.0333,
    "XAUUSD": 0.05,
    "XAGUSD": 0.10,
    "NAS100": 0.05,
    "SPX500": 0.05,
    "US30": 0.05,
}


@dataclass(frozen=True)
class Book:
    book_id: str
    label: str
    instrument: str
    asset_class: str
    quote: str
    equity_path: Path
    units_path: Optional[Path]
    fills_path: Optional[Path]
    native_ns: float
    native_scale: float = 1.0
    named: bool = False


def _p(rel: str) -> Path:
    return REPO / rel


def catalog() -> List[Book]:
    return [
        Book(
            "xauusd_hourly_cap1",
            "XAUUSD hourly P75 both cap1",
            "XAUUSD",
            "metals",
            "USD",
            _p("live/state/hourly_p75_retest_limit_fx_cfd_metals/audits/xauusd_all_year_S_0_1_0_both_cap1/xauusd_all_year_S_0_1_0_both_cap1/equity_curve.csv"),
            None,
            _p("live/state/hourly_p75_retest_limit_fx_cfd_metals/states/xauusd_all_year_S_0_1_0_both_cap1/fills.csv"),
            7.59,
            named=True,
        ),
        Book(
            "xauusd_hourly_half_size_narrow",
            "XAUUSD hourly P75 half-size narrow conservative",
            "XAUUSD",
            "metals",
            "USD",
            _p("live/state/xauusd_hourly_p75_conservative_sizing_deep_check/audits/xauusd_width_conservative_q4/xauusd_width_conservative_q4/equity_curve.csv"),
            _p("live/state/xauusd_hourly_p75_conservative_sizing_deep_check/audits/xauusd_width_conservative_q4/xauusd_width_conservative_q4/unit_fills.csv"),
            _p("live/state/xauusd_hourly_p75_conservative_sizing_deep_check/states/xauusd_width_conservative_q4/fills.csv"),
            10.70,
            native_scale=0.25,
            named=True,
        ),
        Book(
            "nas100_v2b_s001",
            "NAS100 v2b normal-width S_0_0_1",
            "NAS100",
            "cfd",
            "USD",
            _p("live/state/nas100_v2b_normal_width_sizing_sweep/states/nas100_base_v2b_normal_width_S_0_0_1/equity_curve.csv"),
            _p("live/state/nas100_v2b_normal_width_sizing_sweep/states/nas100_base_v2b_normal_width_S_0_0_1/unit_trades.csv"),
            _p("live/state/nas100_v2b_normal_width_sizing_sweep/states/nas100_base_v2b_normal_width_S_0_0_1/fills.csv"),
            6.00,
            named=True,
        ),
        Book("nas100_clean_break", "NAS100 clean-break trail06", "NAS100", "cfd", "USD",
             _p("live/state/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_validation/states/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill/equity_curve.csv"),
             _p("live/state/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_validation/states/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill/unit_trades.csv"),
             _p("live/state/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_validation/states/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill/fills.csv"),
             6.35),
        Book("nas100_clean_break_width", "NAS100 clean-break + normal OR-width", "NAS100", "cfd", "USD",
             _p("live/state/certified_cfd_fx_basket_study/a2_clean_break_width/states/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill/equity_curve.csv"),
             None,
             _p("live/state/certified_cfd_fx_basket_study/a2_clean_break_width/states/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill/fills.csv"),
             7.09),
        Book("nas100_v2b_s111", "NAS100 v2b normal-width S_1_1_1", "NAS100", "cfd", "USD",
             _p("live/state/nas100_v2b_normal_width_sizing_sweep/states/nas100_base_v2b_normal_width_S_1_1_1/equity_curve.csv"),
             _p("live/state/nas100_v2b_normal_width_sizing_sweep/states/nas100_base_v2b_normal_width_S_1_1_1/unit_trades.csv"),
             _p("live/state/nas100_v2b_normal_width_sizing_sweep/states/nas100_base_v2b_normal_width_S_1_1_1/fills.csv"),
             4.74),
        Book("nas100_monday_or", "NAS100 Monday OR M3_S3_R2", "NAS100", "cfd", "USD",
             _p("live/state/certified_cfd_fx_basket_study/audits/nas100_monday_or/equity_curve.csv"),
             _p("live/state/certified_cfd_fx_basket_study/audits/nas100_monday_or/unit_trades.csv"),
             None, 5.78),
        Book("nas100_daily_p75", "NAS100 daily P75 S_0_1_0", "NAS100", "cfd", "USD",
             _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/nas100_all_year_S_0_1_0/nas100_all_year_S_0_1_0/equity_curve.csv"),
             _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/nas100_all_year_S_0_1_0/nas100_all_year_S_0_1_0/unit_fills.csv"),
             None, 2.81),
        Book("us30_monday_or", "US30 Monday OR M3_S3_R2 opt", "US30", "cfd", "USD",
             _p("live/state/equity_index_monday_monthly_orb_matrix/audits/us30_monday_m3_s3_r2_opt/us30_monday_m3_s3_r2_opt/equity_curve.csv"),
             _p("live/state/equity_index_monday_monthly_orb_matrix/audits/us30_monday_m3_s3_r2_opt/us30_monday_m3_s3_r2_opt/unit_fills.csv"),
             None, 3.68),
        Book("us30_monday_fib70", "US30 Monday fib70 continuation", "US30", "cfd", "USD",
             _p("live/state/us30_monday_fib70_cont_improvement_20261218/audits/fib700_touch/fib700_touch/equity_curve.csv"),
             _p("live/state/us30_monday_fib70_cont_improvement_20261218/audits/fib700_touch/fib700_touch/unit_fills.csv"),
             None, 5.58),
        Book("us30_monthly_oco", "US30 monthly OCO S_1_1_3", "US30", "cfd", "USD",
             _p("live/state/equity_index_monday_monthly_orb_matrix/audits/us30_monthly_oco_S_1_1_3/us30_monthly_oco_S_1_1_3/equity_curve.csv"),
             _p("live/state/equity_index_monday_monthly_orb_matrix/audits/us30_monthly_oco_S_1_1_3/us30_monthly_oco_S_1_1_3/unit_fills.csv"),
             None, 3.57),
        Book("spx500_daily_p75", "SPX500 daily P75 S_1_1_1", "SPX500", "cfd", "USD",
             _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/spx500_all_year_S_1_1_1/spx500_all_year_S_1_1_1/equity_curve.csv"),
             _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/spx500_all_year_S_1_1_1/spx500_all_year_S_1_1_1/unit_fills.csv"),
             None, 6.20),
        Book("usdjpy_asia_range", "USDJPY Asia-range filtered S_3_1_3", "USDJPY", "fx", "JPY",
             _p("live/state/fx_v2b_asia_range_london_usdjpy_filters/states/usdjpy_v2b_asia_range_london_S_3_1_3_flt/equity_curve.csv"),
             None,
             _p("live/state/fx_v2b_asia_range_london_usdjpy_filters/states/usdjpy_v2b_asia_range_london_S_3_1_3_flt/fills.csv"),
             8.45),
        Book("usdjpy_monday_or", "USDJPY Monday OR M2_S3_R1 Phase 2", "USDJPY", "fx", "JPY",
             _p("live/state/monday_or_phase2/tuneup_broker/audits/usdjpy_m2_s3_r1_skip_augsep/usdjpy_m2_s3_r1_skip_augsep/equity_curve.csv"),
             _p("live/state/monday_or_phase2/tuneup_broker/audits/usdjpy_m2_s3_r1_skip_augsep/usdjpy_m2_s3_r1_skip_augsep/unit_fills.csv"),
             None, 11.98),
        Book("gbpusd_daily_p75", "GBPUSD daily P75 S_0_1_0", "GBPUSD", "fx", "USD",
             _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/gbpusd_apr_dec_S_0_1_0/gbpusd_apr_dec_S_0_1_0/equity_curve.csv"),
             _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/gbpusd_apr_dec_S_0_1_0/gbpusd_apr_dec_S_0_1_0/unit_fills.csv"),
             None, 4.07),
        Book("xauusd_daily_p75", "XAUUSD daily P75 S_3R", "XAUUSD", "metals", "USD",
             _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/xauusd_all_year_S_3R/xauusd_all_year_S_3R/equity_curve.csv"),
             _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/xauusd_all_year_S_3R/xauusd_all_year_S_3R/unit_fills.csv"),
             None, 4.55),
        Book("xagusd_daily_p75", "XAGUSD daily P75 S_1_2_2", "XAGUSD", "metals", "USD",
             _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/xagusd_apr_dec_S_1_2_2/xagusd_apr_dec_S_1_2_2/equity_curve.csv"),
             _p("live/state/daily_p75_range_v2b_fx_cfd_metals/audits/xagusd_apr_dec_S_1_2_2/xagusd_apr_dec_S_1_2_2/unit_fills.csv"),
             None, 7.81),
        Book("xauusd_monday_or", "XAUUSD Monday OR M2_S2_R3 tune-up", "XAUUSD", "metals", "USD",
             _p("live/state/monday_or_phase2/tuneup_broker/audits/xauusd_m2_s2_r3_tuneup/xauusd_m2_s2_r3_tuneup/equity_curve.csv"),
             _p("live/state/monday_or_phase2/tuneup_broker/audits/xauusd_m2_s2_r3_tuneup/xauusd_m2_s2_r3_tuneup/unit_fills.csv"),
             None, 3.43),
        Book("xauusd_hourly_skip2", "XAUUSD hourly P75 cap3 skip2", "XAUUSD", "metals", "USD",
             _p("live/state/xauusd_hourly_p75_campaign_sequence_study/audits/xauusd_both_S_0_1_0_cap3_skip2/xauusd_both_S_0_1_0_cap3_skip2/equity_curve.csv"),
             None,
             _p("live/state/xauusd_hourly_p75_campaign_sequence_study/states/xauusd_both_S_0_1_0_cap3_skip2/fills.csv"),
             9.27),
        Book("xauusd_hourly_skip_cwatr1", "XAUUSD hourly P75 skip cwatr1", "XAUUSD", "metals", "USD",
             _p("live/state/xauusd_hourly_p75_skip_cwatr1/audits/xauusd_all_year_S_0_1_0_both_cap1_skip_cwatr1/xauusd_all_year_S_0_1_0_both_cap1_skip_cwatr1/equity_curve.csv"),
             None,
             _p("live/state/xauusd_hourly_p75_skip_cwatr1/states/xauusd_all_year_S_0_1_0_both_cap1_skip_cwatr1/fills.csv"),
             9.16),
        Book("spx500_hourly_long_cap2", "SPX500 hourly P75 long cap2", "SPX500", "cfd", "USD",
             _p("live/state/hourly_p75_retest_limit_fx_cfd_metals/audits/spx500_all_year_S_0_1_0_long_cap2/spx500_all_year_S_0_1_0_long_cap2/equity_curve.csv"),
             None,
             _p("live/state/hourly_p75_retest_limit_fx_cfd_metals/states/spx500_all_year_S_0_1_0_long_cap2/fills.csv"),
             3.01),
        Book("us30_hourly_both_cap1", "US30 hourly P75 both cap1", "US30", "cfd", "USD",
             _p("live/state/hourly_p75_retest_limit_fx_cfd_metals/audits/us30_all_year_S_0_1_0_both_cap1/us30_all_year_S_0_1_0_both_cap1/equity_curve.csv"),
             None,
             _p("live/state/hourly_p75_retest_limit_fx_cfd_metals/states/us30_all_year_S_0_1_0_both_cap1/fills.csv"),
             2.91),
        Book("xagusd_hourly_long_cap4", "XAGUSD hourly P75 long cap4", "XAGUSD", "metals", "USD",
             _p("live/state/hourly_p75_retest_limit_fx_cfd_metals/audits/xagusd_all_year_S_0_1_0_long_cap4/xagusd_all_year_S_0_1_0_long_cap4/equity_curve.csv"),
             None,
             _p("live/state/hourly_p75_retest_limit_fx_cfd_metals/states/xagusd_all_year_S_0_1_0_long_cap4/fills.csv"),
             2.53),
        Book("gbpusd_retest_cap3", "GBPUSD daily P75 retest-limit cap3", "GBPUSD", "fx", "USD",
             _p("live/state/gbpusd_daily_p75_retest_limit/audits/gbpusd_apr_dec_S_0_1_0_cap3/gbpusd_apr_dec_S_0_1_0_cap3/equity_curve.csv"),
             None,
             _p("live/state/gbpusd_daily_p75_retest_limit/states/gbpusd_apr_dec_S_0_1_0_cap3/fills.csv"),
             4.37),
        Book("gbpusd_retest_cap3_sl05", "GBPUSD daily P75 retest-limit cap3 SL 0.5R", "GBPUSD", "fx", "USD",
             _p("live/state/gbpusd_daily_p75_retest_limit/audits/gbpusd_apr_dec_S_0_1_0_cap3_sl05/gbpusd_apr_dec_S_0_1_0_cap3_sl05/equity_curve.csv"),
             None,
             _p("live/state/gbpusd_daily_p75_retest_limit/states/gbpusd_apr_dec_S_0_1_0_cap3_sl05/fills.csv"),
             4.74),
    ]


def _ts(value) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        return ts.tz_localize("UTC").tz_convert(NY)
    return ts.tz_convert(NY)


def _ns(net: float, stress: float) -> float:
    return float(net) / abs(float(stress)) if stress else 0.0


def notional_usd(instrument: str, qty: float, price: float) -> float:
    inst = instrument.upper()
    q = abs(float(qty))
    px = float(price)
    if inst in {"EURUSD", "GBPUSD"}:
        return q * 100000.0 * px
    if inst == "USDJPY":
        return q * 100000.0
    if inst == "AUDJPY":
        return q * 100000.0 * AUDUSD_PROXY
    if inst == "XAUUSD":
        return q * 100.0 * px
    if inst == "XAGUSD":
        return q * 1000.0 * px
    if inst in {"NAS100", "SPX500", "US30"}:
        return q * 1.0 * px
    return q * float(POINT_VALUES.get(inst, 1.0)) * px


def margin_rate(instrument: str) -> float:
    return float(MARGIN_RATE.get(instrument.upper(), 0.05))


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


def load_equity(book: Book) -> pd.DataFrame:
    raw = pd.read_csv(book.equity_path)
    ts = raw["ts"] if "ts" in raw.columns else raw["date"]
    if "close_equity_usd" in raw.columns:
        close = pd.to_numeric(raw["close_equity_usd"], errors="coerce")
        stress = pd.to_numeric(raw.get("intrabar_stress_equity_usd", close), errors="coerce")
        if book.quote == "JPY":
            close = close / JPY_USD
            stress = stress / JPY_USD
    else:
        close = _usd(pd.to_numeric(raw["close_equity_points"], errors="coerce"), book.instrument, book.quote)
        stress = _usd(pd.to_numeric(raw["intrabar_stress_points"], errors="coerce"), book.instrument, book.quote)
    frame = pd.DataFrame({"ts": ts.map(_ts), "close": close, "stress": stress}).dropna()
    frame = frame.sort_values("ts")
    frame["close"] *= book.native_scale
    frame["stress"] *= book.native_scale
    return frame.reset_index(drop=True)


def _first_existing(paths: Sequence[Optional[Path]]) -> Optional[Path]:
    for path in paths:
        if path is not None and path.exists():
            return path
    return None


def load_units(book: Book) -> pd.DataFrame:
    units_path = _first_existing(
        [
            book.units_path,
            book.equity_path.parent / "unit_fills.csv",
            book.equity_path.parent / "unit_trades.csv",
        ]
    )
    fills_path = _first_existing(
        [
            book.fills_path,
            book.equity_path.parent / "fills.csv",
        ]
    )
    rows = []
    if units_path is not None:
        raw = pd.read_csv(units_path)
        for rec in raw.itertuples(index=False):
            direction = str(getattr(rec, "direction", "Long"))
            sign = -1.0 if direction.lower().startswith("s") else 1.0
            rows.append(
                {
                    "entry_ts": _ts(rec.entry_ts),
                    "exit_ts": _ts(rec.exit_ts),
                    "entry_price": float(rec.entry_price),
                    "exit_price": float(rec.exit_price),
                    "qty": 1.0 * book.native_scale,
                    "sign": sign,
                }
            )
    elif fills_path is not None:
        fills = pd.read_csv(fills_path)
        sid = str(fills["strategy_id"].iloc[0]) if len(fills) else ""
        units = units_from_live_fills(fills_path, sid, mark_open_ts="", mark_open_price=None)
        for unit in units:
            rows.append(
                {
                    "entry_ts": _ts(unit.entry_ts),
                    "exit_ts": _ts(unit.exit_ts),
                    "entry_price": float(unit.entry_price),
                    "exit_price": float(unit.exit_price),
                    "qty": 1.0 * book.native_scale,
                    "sign": float(unit.sign),
                }
            )
    else:
        raise FileNotFoundError("no units/fills for %s" % book.book_id)
    frame = pd.DataFrame(rows)
    if frame.empty:
        raise RuntimeError("empty unit tape for %s" % book.book_id)
    return frame.sort_values(["entry_ts", "exit_ts"]).reset_index(drop=True)


def margin_events(book: Book, units: pd.DataFrame) -> pd.DataFrame:
    events = []
    for rec in units.itertuples(index=False):
        events.append((rec.entry_ts, 1, rec.qty, rec.entry_price, rec.sign))
        events.append((rec.exit_ts, 0, rec.qty, rec.exit_price, rec.sign))
    events.sort(key=lambda x: (x[0], x[1]))
    open_lots: List[Tuple[float, float]] = []
    rows = []
    peak = 0.0
    rate = margin_rate(book.instrument)
    for ts, is_entry, qty, price, sign in events:
        if is_entry:
            open_lots.append((qty, price))
        else:
            for i, lot in enumerate(open_lots):
                if abs(lot[0] - qty) < 1e-12:
                    open_lots.pop(i)
                    break
            else:
                if open_lots:
                    open_lots.pop(0)
        notional = sum(notional_usd(book.instrument, q, px) for q, px in open_lots)
        im = notional * rate
        peak = max(peak, im)
        rows.append(
            {
                "ts": ts,
                "open_units": sum(q for q, _ in open_lots),
                "notional_usd": notional,
                "im_usd": im,
                "peak_im_usd": peak,
            }
        )
    return pd.DataFrame(rows)


def equity_metrics(eq: pd.DataFrame) -> Dict[str, float]:
    close = eq["close"].astype(float)
    stress = eq["stress"].astype(float)
    net = float(close.iloc[-1] - close.iloc[0]) if len(close) else 0.0
    peak = close.cummax()
    close_dd = float((close - peak).min()) if len(close) else 0.0
    stress_dd = float((stress - peak).min()) if len(stress) else 0.0
    return {
        "net_usd": net,
        "close_dd_usd": close_dd,
        "stress_dd_usd": stress_dd,
        "ns": _ns(net, stress_dd),
        "start": str(eq["ts"].iloc[0]) if len(eq) else "",
        "end": str(eq["ts"].iloc[-1]) if len(eq) else "",
    }


def daily_path(eq: pd.DataFrame, margin: pd.DataFrame) -> pd.DataFrame:
    e = eq.copy()
    e["day"] = e["ts"].dt.tz_convert(NY).dt.tz_localize(None).dt.normalize()
    daily_eq = e.groupby("day", sort=True).agg(close=("close", "last"), stress=("stress", "min"))
    if margin.empty:
        daily_eq["im_usd"] = 0.0
        return daily_eq.reset_index()
    m = margin.copy()
    m["day"] = m["ts"].dt.tz_convert(NY).dt.tz_localize(None).dt.normalize()
    daily_im = m.groupby("day", sort=True)["im_usd"].max()
    out = daily_eq.join(daily_im, how="left")
    out["im_usd"] = out["im_usd"].ffill().fillna(0.0)
    return out.reset_index()


def account_walk(daily: pd.DataFrame, start_capital: float) -> Dict[str, float]:
    equity = start_capital + daily["close"].astype(float)
    stress_eq = start_capital + daily["stress"].astype(float)
    im = daily["im_usd"].astype(float)
    mm = im * MM_FRAC
    free = equity - im
    closeouts = int((stress_eq < mm).sum())
    margin_calls = int((equity < im).sum())
    min_free = float(free.min()) if len(free) else 0.0
    min_equity = float(stress_eq.min()) if len(stress_eq) else start_capital
    peak_im = float(im.max()) if len(im) else 0.0
    max_util = float((im / equity.replace(0, np.nan)).max()) if len(im) else 0.0
    if closeouts:
        label = "CLOSEOUT"
    elif start_capital > 0 and min_free < FREE_TIGHT * start_capital:
        label = "MARGIN_TIGHT"
    else:
        label = "MARGIN_OK"
    return {
        "start_capital": float(start_capital),
        "peak_im_usd": peak_im,
        "min_free_equity_usd": min_free,
        "min_stress_equity_usd": min_equity,
        "margin_call_days": margin_calls,
        "closeout_days": closeouts,
        "max_im_util": max_util if math.isfinite(max_util) else 0.0,
        "label": label,
        "terminal_equity": float(equity.iloc[-1]) if len(equity) else start_capital,
    }


def load_book(book: Book) -> Dict:
    if not book.equity_path.exists():
        raise FileNotFoundError(str(book.equity_path))
    eq = load_equity(book)
    units = load_units(book)
    margin = margin_events(book, units)
    native = equity_metrics(eq)
    daily = daily_path(eq, margin)
    peak_im = float(margin["im_usd"].max()) if len(margin) else 0.0
    half_peak = peak_im * HALF
    half_net = native["net_usd"] * HALF
    half_stress = native["stress_dd_usd"] * HALF
    half_daily = daily.copy()
    half_daily["close"] *= HALF
    half_daily["stress"] *= HALF
    half_daily["im_usd"] *= HALF
    margin_acct = account_walk(half_daily, half_peak if half_peak > 0 else 1.0)
    survival_cap = half_peak + abs(half_stress)
    survival_acct = account_walk(half_daily, survival_cap if survival_cap > 0 else 1.0)
    return {
        "book": book,
        "eq": eq,
        "units": units,
        "margin": margin,
        "daily": daily,
        "half_daily": half_daily,
        "native": native,
        "peak_im_native": peak_im,
        "peak_im_half": half_peak,
        "half_net": half_net,
        "half_stress": half_stress,
        "half_ns": _ns(half_net, half_stress),
        "margin_account": margin_acct,
        "survival_account": survival_acct,
        "campaigns": int(len(units)),
        "peak_open_units": float(margin["open_units"].max()) if len(margin) else 0.0,
    }


def combine_bar_metrics(loaded: Sequence[Dict], start: pd.Timestamp, end: pd.Timestamp) -> Tuple[float, float]:
    """Half-size joint net and stress DD on the aligned native bar path.

    Daily last-close vs daily min-stress pairs an end-of-day recovery with an
    earlier intraday trough and overstates drawdown. Ranking N/S uses this
    bar-aligned path instead.
    """
    idx = None
    frames = []
    for item in loaded:
        eq = item["eq"][["ts", "close", "stress"]].copy()
        eq = eq[(eq["ts"] >= start) & (eq["ts"] <= end)]
        if eq.empty:
            continue
        eq = eq.set_index("ts")
        eq["close"] = eq["close"].astype(float) * HALF
        eq["stress"] = eq["stress"].astype(float) * HALF
        start_close = float(eq["close"].iloc[0])
        eq["close"] = eq["close"] - start_close
        eq["stress"] = eq["stress"] - start_close
        bid = item["book"].book_id
        eq.columns = ["%s_close" % bid, "%s_stress" % bid]
        frames.append(eq)
        idx = eq.index if idx is None else idx.union(eq.index)
    if idx is None or not frames:
        return 0.0, 0.0
    joined = pd.DataFrame(index=idx.sort_values())
    for frame in frames:
        joined = joined.join(frame, how="left")
    joined = joined.ffill().fillna(0.0)
    close = joined[[c for c in joined.columns if c.endswith("_close")]].sum(axis=1)
    stress = joined[[c for c in joined.columns if c.endswith("_stress")]].sum(axis=1)
    peak = close.cummax()
    net = float(close.iloc[-1] - close.iloc[0]) if len(close) else 0.0
    stress_dd = float((stress - peak).min()) if len(stress) else 0.0
    return net, stress_dd


def combine_joint(loaded: Sequence[Dict], net_xau: bool = False) -> Dict:
    starts = [pd.Timestamp(x["native"]["start"]) for x in loaded]
    ends = [pd.Timestamp(x["native"]["end"]) for x in loaded]
    start = max(starts)
    end = min(ends)
    days = None
    frames = []
    for item in loaded:
        d = item["half_daily"].copy()
        d["day"] = pd.to_datetime(d["day"])
        d = d[(d["day"] >= start.tz_convert(NY).tz_localize(None).normalize()) & (d["day"] <= end.tz_convert(NY).tz_localize(None).normalize())]
        d = d.set_index("day")[["close", "stress", "im_usd"]]
        if len(d):
            start_close = float(d["close"].iloc[0])
            d["close"] = d["close"] - start_close
            d["stress"] = d["stress"] - start_close
        d.columns = ["%s_close" % item["book"].book_id, "%s_stress" % item["book"].book_id, "%s_im" % item["book"].book_id]
        frames.append(d)
        days = d.index if days is None else days.union(d.index)
    joined = pd.DataFrame(index=days.sort_values())
    for d in frames:
        joined = joined.join(d, how="left")
    joined = joined.ffill().fillna(0.0)
    close_cols = [c for c in joined.columns if c.endswith("_close")]
    stress_cols = [c for c in joined.columns if c.endswith("_stress")]
    im_cols = [c for c in joined.columns if c.endswith("_im")]
    joined["close"] = joined[close_cols].sum(axis=1)
    joined["stress"] = joined[stress_cols].sum(axis=1)
    if net_xau:
        # Approximate OANDA netting: cap1 and half-size-narrow IM are not fully additive.
        # Use the max of the two gold IMs plus NAS100 IM as a lower-bound netted requirement,
        # and keep independent-lot IM as the conservative research figure separately.
        gold_ids = [x["book"].book_id for x in loaded if x["book"].instrument == "XAUUSD"]
        other = [c for c in im_cols if not any(c.startswith(g) for g in gold_ids)]
        gold_cols = [c for c in im_cols if any(c.startswith(g) for g in gold_ids)]
        gold_im = joined[gold_cols].max(axis=1) if gold_cols else 0.0
        joined["im_usd"] = gold_im + (joined[other].sum(axis=1) if other else 0.0)
    else:
        joined["im_usd"] = joined[im_cols].sum(axis=1)
    net, stress_dd = combine_bar_metrics(loaded, start, end)
    peak_im = float(joined["im_usd"].max()) if len(joined) else 0.0
    daily = joined.reset_index().rename(columns={"index": "day"})
    margin_acct = account_walk(daily, peak_im if peak_im > 0 else 1.0)
    survival_cap = peak_im + abs(stress_dd)
    survival_acct = account_walk(daily, survival_cap if survival_cap > 0 else 1.0)
    return {
        "start": str(start),
        "end": str(end),
        "net_usd": net,
        "stress_dd_usd": stress_dd,
        "ns": _ns(net, stress_dd),
        "peak_im_usd": peak_im,
        "margin_account": margin_acct,
        "survival_account": survival_acct,
        "daily": daily,
        "net_xau": net_xau,
    }


def write_chart(path: Path, daily: pd.DataFrame, title: str, start_capital: float) -> None:
    fig, ax = plt.subplots(figsize=(11, 5.5))
    eq = start_capital + daily["close"].astype(float)
    ax.plot(daily["day"], eq, label="account equity", color="#1d4e89")
    ax.plot(daily["day"], daily["im_usd"], label="initial margin", color="#b85c38")
    ax.set_title(title)
    ax.grid(True, alpha=0.3)
    ax.legend()
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    plt.close(fig)


def money(x: float) -> str:
    sign = "-" if x < 0 else ""
    return "%s$%s" % (sign, format(abs(x), ",.0f"))


def run(email: bool = False) -> Dict:
    HUB.mkdir(parents=True, exist_ok=True)
    (HUB / "charts").mkdir(exist_ok=True)
    trial_id = (HUB / "DSR_TRIAL_ID.txt").read_text(encoding="utf-8").strip()
    rid = begin_run(
        run_class="sidecar",
        variant_slug="cfd_fx_half_size_shared_account_margin",
        instrument="MULTI",
        hub_path=str(HUB.relative_to(REPO)),
        dsr_trial_id=trial_id,
        meta={"half_size": HALF, "ns_min": NS_MIN},
    )
    try:
        books = [b for b in catalog() if b.native_ns > NS_MIN]
        loaded = []
        missing = []
        for book in books:
            try:
                item = load_book(book)
                tape_ns = float(item["native"]["ns"])
                if tape_ns <= NS_MIN:
                    missing.append({"book_id": book.book_id, "error": "tape N/S %.2f <= %.2f" % (tape_ns, NS_MIN)})
                    print("INELIGIBLE", book.book_id, "tapeNS", round(tape_ns, 2))
                    continue
                loaded.append(item)
                print("loaded", book.book_id, "peakIM", round(item["peak_im_native"], 2), "halfNS", round(item["half_ns"], 2))
            except Exception as exc:
                missing.append({"book_id": book.book_id, "error": str(exc)})
                print("MISSING", book.book_id, exc)
        by_id = {x["book"].book_id: x for x in loaded}
        named_ids = ["xauusd_hourly_cap1", "xauusd_hourly_half_size_narrow", "nas100_v2b_s001"]
        named = [by_id[i] for i in named_ids if i in by_id]
        if len(named) != 3:
            raise RuntimeError("named trio incomplete: %s" % [x["book"].book_id for x in named])
        trio = combine_joint(named, net_xau=False)
        trio_netted = combine_joint(named, net_xau=True)
        pair_cap1 = combine_joint([by_id["xauusd_hourly_cap1"], by_id["nas100_v2b_s001"]])
        pair_narrow = combine_joint([by_id["xauusd_hourly_half_size_narrow"], by_id["nas100_v2b_s001"]])

        standalone_rows = []
        for item in loaded:
            book = item["book"]
            standalone_rows.append(
                {
                    "book_id": book.book_id,
                    "label": book.label,
                    "instrument": book.instrument,
                    "asset_class": book.asset_class,
                    "published_ns": book.native_ns,
                    "native_net": item["native"]["net_usd"],
                    "native_stress": item["native"]["stress_dd_usd"],
                    "native_ns": item["native"]["ns"],
                    "peak_im_native": item["peak_im_native"],
                    "peak_open_units": item["peak_open_units"],
                    "half_net": item["half_net"],
                    "half_stress": item["half_stress"],
                    "half_ns": item["half_ns"],
                    "half_peak_im": item["peak_im_half"],
                    "margin_account_capital": item["margin_account"]["start_capital"],
                    "margin_account_label": item["margin_account"]["label"],
                    "margin_account_closeout_days": item["margin_account"]["closeout_days"],
                    "margin_account_min_free": item["margin_account"]["min_free_equity_usd"],
                    "survival_capital": item["survival_account"]["start_capital"],
                    "survival_label": item["survival_account"]["label"],
                    "campaigns": item["campaigns"],
                    "start": item["native"]["start"],
                    "end": item["native"]["end"],
                }
            )
        standalone = pd.DataFrame(standalone_rows).sort_values("published_ns", ascending=False)
        standalone.to_csv(HUB / "STANDALONE_HALF_SIZE.csv", index=False)

        def joint_row(name: str, result: Dict, members: Sequence[str]) -> Dict:
            return {
                "account_id": name,
                "members": "+".join(members),
                "start": result["start"],
                "end": result["end"],
                "half_net": result["net_usd"],
                "half_stress": result["stress_dd_usd"],
                "half_ns": result["ns"],
                "peak_im": result["peak_im_usd"],
                "margin_capital": result["margin_account"]["start_capital"],
                "margin_label": result["margin_account"]["label"],
                "margin_closeout_days": result["margin_account"]["closeout_days"],
                "margin_min_free": result["margin_account"]["min_free_equity_usd"],
                "survival_capital": result["survival_account"]["start_capital"],
                "survival_label": result["survival_account"]["label"],
                "net_xau": result["net_xau"],
            }

        joints = pd.DataFrame(
            [
                joint_row("named_trio_independent_lots", trio, named_ids),
                joint_row("named_trio_xau_netted", trio_netted, named_ids),
                joint_row("cap1_plus_nas100_s001", pair_cap1, ["xauusd_hourly_cap1", "nas100_v2b_s001"]),
                joint_row("half_size_narrow_plus_nas100_s001", pair_narrow, ["xauusd_hourly_half_size_narrow", "nas100_v2b_s001"]),
            ]
        )
        joints.to_csv(HUB / "JOINT_ACCOUNTS.csv", index=False)
        trio["daily"].to_csv(HUB / "named_trio_daily.csv", index=False)

        gold = by_id[GOLD_HOURLY_BEST]
        pair_rows = []
        pair_daily_dir = HUB / "pairs"
        pair_daily_dir.mkdir(exist_ok=True)
        for item in loaded:
            partner_id = item["book"].book_id
            if partner_id == GOLD_HOURLY_BEST:
                continue
            members = [GOLD_HOURLY_BEST, partner_id]
            independent = combine_joint([gold, item], net_xau=False)
            row = joint_row("cap1_plus_%s" % partner_id, independent, members)
            row["partner_id"] = partner_id
            row["partner_instrument"] = item["book"].instrument
            row["partner_published_ns"] = item["book"].native_ns
            row["xau_overlap"] = item["book"].instrument == "XAUUSD"
            if item["book"].instrument == "XAUUSD":
                netted = combine_joint([gold, item], net_xau=True)
                row["netted_peak_im"] = netted["peak_im_usd"]
                row["netted_margin_capital"] = netted["margin_account"]["start_capital"]
                row["netted_margin_label"] = netted["margin_account"]["label"]
                row["netted_margin_min_free"] = netted["margin_account"]["min_free_equity_usd"]
                row["netted_survival_capital"] = netted["survival_account"]["start_capital"]
                row["netted_survival_label"] = netted["survival_account"]["label"]
            else:
                row["netted_peak_im"] = independent["peak_im_usd"]
                row["netted_margin_capital"] = independent["margin_account"]["start_capital"]
                row["netted_margin_label"] = independent["margin_account"]["label"]
                row["netted_margin_min_free"] = independent["margin_account"]["min_free_equity_usd"]
                row["netted_survival_capital"] = independent["survival_account"]["start_capital"]
                row["netted_survival_label"] = independent["survival_account"]["label"]
            pair_rows.append(row)
            independent["daily"].to_csv(pair_daily_dir / ("%s_daily.csv" % partner_id), index=False)
            print(
                "pair",
                partner_id,
                "ns",
                round(independent["ns"], 2),
                "peakIM",
                round(independent["peak_im_usd"], 2),
                independent["margin_account"]["label"],
            )
        pairs = pd.DataFrame(pair_rows).sort_values(["half_ns", "half_net"], ascending=False)
        pairs.to_csv(HUB / "PAIRS_WITH_GOLD_HOURLY_CAP1.csv", index=False)
        write_chart(
            HUB / "charts" / "named_trio_margin_account.png",
            trio["daily"],
            "Named trio half-size shared account",
            trio["margin_account"]["start_capital"],
        )
        write_chart(
            HUB / "charts" / "named_trio_survival_account.png",
            trio["daily"],
            "Named trio half-size survival account",
            trio["survival_account"]["start_capital"],
        )

        missing_df = pd.DataFrame(missing)
        if len(missing_df):
            missing_df.to_csv(HUB / "MISSING.csv", index=False)

        closeout_n = int((standalone["margin_account_label"] == "CLOSEOUT").sum())
        tight_n = int((standalone["margin_account_label"] == "MARGIN_TIGHT").sum())
        ok_n = int((standalone["margin_account_label"] == "MARGIN_OK").sum())
        pair_closeout_n = int((pairs["margin_label"] == "CLOSEOUT").sum())
        pair_tight_n = int((pairs["margin_label"] == "MARGIN_TIGHT").sum())
        pair_ok_n = int((pairs["margin_label"] == "MARGIN_OK").sum())
        pair_trial = ""
        pair_trial_path = HUB / "PAIR_DSR_TRIAL_ID.txt"
        if pair_trial_path.exists():
            pair_trial = pair_trial_path.read_text(encoding="utf-8").strip()

        lines = [
            "# CFD / FX half-size shared-account margin study",
            "",
            "Research only. Frozen Engine+PaperBroker tapes, half research size, constant margin-rate proxies.",
            "Joint N/S and stress DD use the aligned native bar path. Daily last-close vs daily min-stress is used only for the margin walk.",
            "DSR `%s`. Missing books: %d." % (trial_id, len(missing)),
            "",
            "## Named joint account",
            "",
            "Members: Cap1, half-size-narrow conservative, NAS100 v2b `S_0_0_1`. Common window %s → %s."
            % (trio["start"][:10], trio["end"][:10]),
            "",
            "| Account | Half net | Half stress | N/S | Peak IM | Margin capital | Min free | Margin label | Survival capital | Survival label |",
            "|---|---:|---:|---:|---:|---:|---:|---|---:|---|",
        ]
        for rec in joints.itertuples(index=False):
            lines.append(
                "| %s | %s | %s | %.2f | %s | %s | %s | %s | %s | %s |"
                % (
                    rec.account_id,
                    money(rec.half_net),
                    money(rec.half_stress),
                    rec.half_ns,
                    money(rec.peak_im),
                    money(rec.margin_capital),
                    money(rec.margin_min_free),
                    rec.margin_label,
                    money(rec.survival_capital),
                    rec.survival_label,
                )
            )
        lines += [
            "",
            "Joint equity is rebased to 0 at the common-window start. Cap1 and half-size-narrow both trade XAUUSD. Independent-lot IM is the conservative research figure. The netted row is an OANDA-style sensitivity.",
            "",
            "Charts: `charts/named_trio_margin_account.png`, `charts/named_trio_survival_account.png`.",
            "",
            "## Pairs with gold hourly P75 best (Cap1)",
            "",
            "Gold hourly P75 best is XAUUSD both cap1. Each other eligible book shares a half-size account with Cap1.",
            "Pair DSR `%s`. Pairs: **%d**. Margin-sized labels: MARGIN_OK %d, MARGIN_TIGHT %d, CLOSEOUT %d."
            % (pair_trial or "n/a", len(pairs), pair_ok_n, pair_tight_n, pair_closeout_n),
            "",
            "| Partner | Half net | Half stress | N/S | Peak IM | Margin capital | Min free | Margin label | Survival capital | Survival label | XAU netted IM |",
            "|---|---:|---:|---:|---:|---:|---:|---|---:|---|---:|",
        ]
        for rec in pairs.itertuples(index=False):
            lines.append(
                "| %s | %s | %s | %.2f | %s | %s | %s | %s | %s | %s | %s |"
                % (
                    rec.partner_id,
                    money(rec.half_net),
                    money(rec.half_stress),
                    rec.half_ns,
                    money(rec.peak_im),
                    money(rec.margin_capital),
                    money(rec.margin_min_free),
                    rec.margin_label,
                    money(rec.survival_capital),
                    rec.survival_label,
                    money(rec.netted_peak_im),
                )
            )
        lines += [
            "",
            "Independent-lot IM is the conservative figure. XAU netted IM equals independent-lot IM unless the partner also trades XAUUSD.",
            "Standalone half-size accounts remain below as a diagnostic. The requested experiment is the Cap1 pair.",
            "",
            "## Standalone half-size accounts, N/S > 2.5",
            "",
            "Eligible loaded books: **%d**. Margin-sized labels: MARGIN_OK %d, MARGIN_TIGHT %d, CLOSEOUT %d."
            % (len(standalone), ok_n, tight_n, closeout_n),
            "",
            "| Book | N/S | Half net | Half stress | Peak IM half | Min free | Margin label | Survival capital | Survival label |",
            "|---|---:|---:|---:|---:|---:|---|---:|---|",
        ]
        for rec in standalone.itertuples(index=False):
            lines.append(
                "| %s | %.2f | %s | %s | %s | %s | %s | %s | %s |"
                % (
                    rec.book_id,
                    rec.half_ns,
                    money(rec.half_net),
                    money(rec.half_stress),
                    money(rec.half_peak_im),
                    money(rec.margin_account_min_free),
                    rec.margin_account_label,
                    money(rec.survival_capital),
                    rec.survival_label,
                )
            )
        lines += [
            "",
            "## Catalog notes",
            "",
            "Included: certified CFD/FX/metals primary books with published N/S > 2.5; hourly P75 sweep-bests; named extras; later Engine-verified XAUUSD/GBPUSD research books.",
            "Excluded: certified books with N/S ≤ 2.5 (AUDJPY Monday OR 2.35, GBPUSD Monday OR 1.98, EURUSD books, USDJPY daily P75, NAS100 monthly OCO); completed-hour ST+PMC CFD/FX books after the left-label invalidation (all remaining N/S ≤ 2.41); daily/hourly sweep-duplicate cells of an already included family; SPX500 weekly P75 Engine verification tapes (MTM N/S 1.29 / 0.82); NAS100 weekly P75 CFD Engine books, which publish closed-DD N/S but have no frozen MTM equity tape.",
            "",
            "## Stance",
            "",
            "Research only. Shared-account overlay on frozen tapes. No demo or production change.",
            "Margin rates are constant proxies. Point-in-time OANDA schedules are unavailable.",
            "",
        ]
        summary = "\n".join(lines)
        (HUB / "SUMMARY.md").write_text(summary, encoding="utf-8")
        (HUB / "EMAIL.txt").write_text(summary, encoding="utf-8")
        manifest = {
            "trial_id": trial_id,
            "half_size": HALF,
            "ns_min": NS_MIN,
            "named_trio": named_ids,
            "gold_hourly_best": GOLD_HOURLY_BEST,
            "pair_trial_id": pair_trial,
            "n_pairs": int(len(pairs)),
            "loaded": [x["book"].book_id for x in loaded],
            "missing": missing,
            "margin_rates": MARGIN_RATE,
            "mm_frac": MM_FRAC,
        }
        (HUB / "run_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        (HUB / "RUN_COMPLETE.json").write_text(
            json.dumps({"complete": True, "ts": datetime.now(timezone.utc).isoformat(), "loaded": len(loaded)}, indent=2),
            encoding="utf-8",
        )
        complete_run(
            rid,
            net_usd=trio["net_usd"],
            stress_dd_usd=trio["stress_dd_usd"],
            ns=trio["ns"],
            trades=sum(x["campaigns"] for x in named),
            notes="named trio half-size shared-account margin overlay",
        )
        log_run(
            run_class="sidecar",
            variant_slug="cfd_fx_half_size_standalone_ns_gt_2p5",
            instrument="MULTI",
            hub_path=str(HUB.relative_to(REPO)),
            notes="standalone half-size margin accounts for verified CFD/FX N/S>2.5; n=%d" % len(standalone),
            meta={"ok": ok_n, "tight": tight_n, "closeout": closeout_n},
        )
        best_pair = pairs.iloc[0] if len(pairs) else None
        log_run(
            run_class="sidecar",
            variant_slug="cfd_fx_half_size_cap1_pairs",
            instrument="MULTI",
            hub_path=str(HUB.relative_to(REPO)),
            net_usd=None if best_pair is None else float(best_pair["half_net"]),
            stress_dd_usd=None if best_pair is None else float(best_pair["half_stress"]),
            ns=None if best_pair is None else float(best_pair["half_ns"]),
            notes="half-size shared-account pairs of eligible CFD/FX books with XAUUSD hourly P75 cap1; n=%d" % len(pairs),
            dsr_trial_id=pair_trial or None,
            meta={
                "ok": pair_ok_n,
                "tight": pair_tight_n,
                "closeout": pair_closeout_n,
                "best_partner": None if best_pair is None else str(best_pair["partner_id"]),
            },
        )
        mark_dsr_complete(trial_id)
        if pair_trial:
            mark_dsr_complete(pair_trial)
        if email:
            send_email(
                subject="potions: CFD/FX half-size Cap1 pair shared-account study complete",
                body=(HUB / "EMAIL.txt").read_text(encoding="utf-8"),
            )
        print(summary)
        return {"trio": trio, "standalone": standalone, "pairs": pairs, "missing": missing}
    except Exception:
        fail_run(rid, notes=traceback.format_exc())
        if email:
            send_email(
                subject="potions: CFD/FX half-size shared-account margin study CRASH",
                body=traceback.format_exc(),
            )
        raise


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    args = ap.parse_args()
    run(email=args.email)


if __name__ == "__main__":
    main()
