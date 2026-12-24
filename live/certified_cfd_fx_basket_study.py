"""Certified FX / CFD / metals / equities basket study (A1-A8).

Combines frozen broker tapes. Each active sleeve is scaled so $50k capital =
1.5 × that sleeve's native max MTM stress DD, matching the prior three-sleeve
CFD basket. A6 sizes US30 monthly and annually rebalanced S3 to DD50.
A8 runs the A7 top-5 independently profitable pairs, each as its own 2-sleeve basket.

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.certified_cfd_fx_basket_study --email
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

from .notify_email import send_email
from .replay_audit import POINT_VALUES, units_from_live_fills
from .run_ledger import log_run
from .v2b_strategy_replay import AuditBar, fast_intraday_audit, units_from_v2b_fills

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live/state/certified_cfd_fx_basket_study"
CAPITAL = 50_000.0
CAP_TO_DD = 1.5
JPY_USD = 110.0
NY = "America/New_York"


@dataclass(frozen=True)
class Book:
    key: str
    label: str
    asset_class: str
    instrument: str
    quote: str
    equity_path: Path
    certified: str
    native_net: Optional[float] = None
    native_stress: Optional[float] = None
    native_ns: Optional[float] = None


def _books() -> List[Book]:
    return [
        Book(
            "nas100_clean_break",
            "NAS100 clean-break trail06",
            "cfd",
            "NAS100",
            "USD",
            REPO
            / "live/state/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_validation/states"
            / "nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill/equity_curve.csv",
            "live practice / 1m-fill verified N/S 6.18",
        ),
        Book(
            "nas100_clean_break_width",
            "NAS100 clean-break trail06 + OR-width",
            "cfd",
            "NAS100",
            "USD",
            HUB / "a2_clean_break_width/states/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill/equity_curve.csv",
            "A2 full broker width-filter run",
        ),
        Book(
            "nas100_v2b_width",
            "NAS100 v2b normal-width S_1_1_1",
            "cfd",
            "NAS100",
            "USD",
            REPO
            / "live/state/nas100_v2b_normal_width_sizing_sweep/states"
            / "nas100_base_v2b_normal_width_S_1_1_1/equity_curve.csv",
            "paper/research candidate; live demo book",
        ),
        Book(
            "nas100_monday_or",
            "NAS100 Monday OR M3_S3_R2 opt",
            "cfd",
            "NAS100",
            "USD",
            HUB / "audits/nas100_monday_or/equity_curve.csv",
            "best verified NAS100 Monday OR N/S 5.46",
        ),
        Book(
            "nas100_monthly_oco",
            "NAS100 monthly OCO S_1_1_1",
            "cfd",
            "NAS100",
            "USD",
            REPO
            / "live/state/nasdaq_monday_monthly_native_or_width/audits"
            / "nas100_monthly_oco_S_1_1_1/nas100_monthly_oco_S_1_1_1/equity_curve.csv",
            "only verified NAS100 monthly OCO book",
        ),
        Book(
            "us30_monthly_oco_best",
            "US30 monthly OCO S_1_1_3",
            "cfd",
            "US30",
            "USD",
            REPO
            / "live/state/equity_index_monday_monthly_orb_matrix/audits"
            / "us30_monthly_oco_S_1_1_3/us30_monthly_oco_S_1_1_3/equity_curve.csv",
            "best verified US30 monthly N/S 3.57",
        ),
        Book(
            "us30_monday_fib70",
            "US30 Monday fib70 continuation",
            "cfd",
            "US30",
            "USD",
            REPO
            / "live/state/us30_monday_fib70_cont_improvement_20261218/audits"
            / "fib700_touch/fib700_touch/equity_curve.csv",
            "live practice Index Tactical Trend",
        ),
        Book(
            "us30_v2b",
            "US30 NY v2b ungated S_1_1_1",
            "cfd",
            "US30",
            "USD",
            REPO / "live/state/cfd_ny_v2b_ungated_broker/states/us30_ny_v2b_ungated_S_1_1_1/equity_curve.csv",
            "demo book; stopped 2026-08-11 as sleeve loser",
        ),
        Book(
            "spx500_v2b",
            "SPX500 NY v2b ungated S_1_1_1",
            "cfd",
            "SPX500",
            "USD",
            REPO / "live/state/cfd_ny_v2b_ungated_broker/states/spx500_ny_v2b_ungated_S_1_1_1/equity_curve.csv",
            "running paper/OANDA demo book",
        ),
        Book(
            "spx500_daily_p75",
            "SPX500 daily P75 S_1_1_1",
            "cfd",
            "SPX500",
            "USD",
            REPO
            / "live/state/daily_p75_range_v2b_fx_cfd_metals/audits"
            / "spx500_all_year_S_1_1_1/spx500_all_year_S_1_1_1/equity_curve.csv",
            "cross-asset daily P75 standout N/S 6.20",
        ),
        Book(
            "usdjpy_asia_range",
            "USDJPY Asia-range filtered S_3_1_3",
            "fx",
            "USDJPY",
            "JPY",
            REPO
            / "live/state/fx_v2b_asia_range_london_usdjpy_filters/states"
            / "usdjpy_v2b_asia_range_london_S_3_1_3_flt/equity_curve.csv",
            "promoted FX practice sleeve N/S 7.23",
        ),
        Book(
            "usdjpy_monday_or",
            "USDJPY Monday OR M2_S3_R1 Phase 2",
            "fx",
            "USDJPY",
            "JPY",
            REPO
            / "live/state/monday_or_phase2/tuneup_broker/audits"
            / "usdjpy_m2_s3_r1_skip_augsep/usdjpy_m2_s3_r1_skip_augsep/equity_curve.csv",
            "Phase 2 hardened N/S 10.60",
        ),
        Book(
            "eurusd_monthly_fbo",
            "EURUSD monthly FBO atr80 1/1/3",
            "fx",
            "EURUSD",
            "USD",
            REPO
            / "live/state/eurusd_monthly_orb_fbo_filtered_broker/audits"
            / "eurusd_monthly_orb_fbo_filt_atr80only_1_1_3/equity_curve.csv",
            "promoted FX monthly sleeve N/S 1.62",
        ),
        Book(
            "audjpy_monday_or",
            "AUDJPY Monday OR M1_S2_R2 Phase 2",
            "fx",
            "AUDJPY",
            "JPY",
            REPO
            / "live/state/monday_or_phase2/audits"
            / "audjpy_m1_s2_r2_dd35_55/audjpy_m1_s2_r2_dd35_55/equity_curve.csv",
            "Phase 2 sub-period PASS",
        ),
        Book(
            "gbpusd_daily_p75",
            "GBPUSD daily P75 S_0_1_0",
            "fx",
            "GBPUSD",
            "USD",
            REPO
            / "live/state/daily_p75_range_v2b_fx_cfd_metals/audits"
            / "gbpusd_apr_dec_S_0_1_0/gbpusd_apr_dec_S_0_1_0/equity_curve.csv",
            "cross-asset daily P75 N/S 4.23",
        ),
        Book(
            "xauusd_daily_p75",
            "XAUUSD daily P75 S_3R",
            "metals",
            "XAUUSD",
            "USD",
            REPO
            / "live/state/daily_p75_range_v2b_fx_cfd_metals/audits"
            / "xauusd_all_year_S_3R/xauusd_all_year_S_3R/equity_curve.csv",
            "cross-asset daily P75 N/S 5.24",
        ),
        Book(
            "xagusd_daily_p75",
            "XAGUSD daily P75 S_1_2_2",
            "metals",
            "XAGUSD",
            "USD",
            REPO
            / "live/state/daily_p75_range_v2b_fx_cfd_metals/audits"
            / "xagusd_apr_dec_S_1_2_2/xagusd_apr_dec_S_1_2_2/equity_curve.csv",
            "cross-asset daily P75 N/S 7.81",
        ),
        Book(
            "xauusd_monday_or",
            "XAUUSD Monday OR M2_S2_R3 tune-up",
            "metals",
            "XAUUSD",
            "USD",
            REPO
            / "live/state/monday_or_phase2/tuneup_broker/audits"
            / "xauusd_m2_s2_r3_tuneup/xauusd_m2_s2_r3_tuneup/equity_curve.csv",
            "Phase 2 CORE N/S 3.37",
        ),
        Book(
            "s3_retain0",
            "S3 Retain 0",
            "equities",
            "S3",
            "USD",
            REPO / "live/state/spmo_top1_hybrid_retention_study/equity/equity_S3_retain_0_2016_SPMO.csv",
            "passive wealth book",
        ),
        Book(
            "s3_rebalanced",
            "S3 annually rebalanced 60/40",
            "equities",
            "S3",
            "USD",
            REPO
            / "live/state/spmo_top1_hybrid_retention_study/equity"
            / "equity_REF_60_SPMO_40_Top1_rotation_2016_SPMO.csv",
            "fair leveraged benchmark",
        ),
    ]


def _parse_day(series: pd.Series) -> pd.Series:
    ts = pd.to_datetime(series, utc=True, errors="coerce")
    if ts.isna().all():
        ts = pd.to_datetime(series, errors="coerce")
        return ts.dt.tz_localize(None).dt.normalize()
    return ts.dt.tz_convert(NY).dt.tz_localize(None).dt.normalize()


def _usd_from_points(points: pd.Series, instrument: str, quote: str) -> pd.Series:
    pv = float(POINT_VALUES.get(instrument, 1.0))
    usd = points.astype(float) * pv
    if quote == "JPY":
        usd = usd / JPY_USD
    return usd


def _collapse_daily(frame: pd.DataFrame) -> pd.DataFrame:
    ordered = frame.sort_values("ts", kind="mergesort") if "ts" in frame.columns else frame
    daily = ordered.drop_duplicates("day", keep="last").set_index("day")
    peak = daily["close_equity_usd"].cummax()
    daily["close_dd_usd"] = daily["close_equity_usd"] - peak
    daily["intrabar_stress_dd_usd"] = daily["intrabar_stress_equity_usd"] - peak
    return daily


def load_book(book: Book) -> Tuple[pd.DataFrame, Dict[str, float]]:
    if not book.equity_path.exists():
        raise FileNotFoundError("%s missing equity %s" % (book.key, book.equity_path))
    raw = pd.read_csv(book.equity_path)
    if "unit_nav" in raw.columns or ("equity" in raw.columns and "date" in raw.columns):
        day = pd.to_datetime(raw["date"], errors="coerce").dt.normalize()
        nav = pd.to_numeric(raw["unit_nav"] if "unit_nav" in raw.columns else raw["equity"], errors="coerce")
        frame = pd.DataFrame({"day": day, "nav": nav}).dropna().drop_duplicates("day", keep="last")
        frame = frame.sort_values("day").set_index("day")
        rebased = frame["nav"] / float(frame["nav"].iloc[0])
        close = (rebased - 1.0) * CAPITAL
        daily = pd.DataFrame(
            {
                "realized_usd": close,
                "open_units": 1.0,
                "close_equity_usd": close,
                "intrabar_stress_equity_usd": close,
            },
            index=frame.index,
        )
        peak = daily["close_equity_usd"].cummax()
        daily["close_dd_usd"] = daily["close_equity_usd"] - peak
        daily["intrabar_stress_dd_usd"] = daily["intrabar_stress_equity_usd"] - peak
        return daily, _metrics(daily)

    ts_src = raw["ts"] if "ts" in raw.columns else raw["date"]
    ts = pd.to_datetime(ts_src, utc=True, errors="coerce")
    day = _parse_day(ts_src)
    if "close_equity_usd" in raw.columns:
        close = pd.to_numeric(raw["close_equity_usd"], errors="coerce")
        stress = pd.to_numeric(raw["intrabar_stress_equity_usd"], errors="coerce")
        realized = pd.to_numeric(raw.get("realized_usd", close), errors="coerce")
        if book.quote == "JPY":
            close = close / JPY_USD
            stress = stress / JPY_USD
            realized = realized / JPY_USD
    else:
        close = _usd_from_points(pd.to_numeric(raw["close_equity_points"], errors="coerce"), book.instrument, book.quote)
        stress = _usd_from_points(
            pd.to_numeric(raw["intrabar_stress_points"], errors="coerce"), book.instrument, book.quote
        )
        realized = _usd_from_points(pd.to_numeric(raw["realized_points"], errors="coerce"), book.instrument, book.quote)
    units = pd.to_numeric(raw.get("open_units", 0.0), errors="coerce").fillna(0.0)
    frame = pd.DataFrame(
        {
            "ts": ts,
            "day": day,
            "realized_usd": realized,
            "open_units": units,
            "close_equity_usd": close,
            "intrabar_stress_equity_usd": stress,
        }
    ).dropna(subset=["ts", "day", "close_equity_usd"])
    # Preserve timestamp order. Sorting by calendar day alone is unstable and
    # can scramble intraday/hourly bars, which inflates native stress.
    frame = frame.sort_values("ts", kind="mergesort")
    native_1m = _metrics(frame.set_index("day"))
    daily = _collapse_daily(frame)
    native_daily = _metrics(daily)
    native = {
        **native_1m,
        "sharpe": native_daily["sharpe"],
        "cagr": native_daily["cagr"],
        "start": native_daily["start"],
        "end": native_daily["end"],
        "days": native_daily["days"],
    }
    return daily, native


def load_daily(book: Book) -> pd.DataFrame:
    daily, _native = load_book(book)
    return daily


def _metrics(daily: pd.DataFrame) -> Dict[str, float]:
    close = daily["close_equity_usd"]
    stress = daily["intrabar_stress_equity_usd"]
    net = float(close.iloc[-1] - close.iloc[0]) if len(close) else 0.0
    peak = close.cummax()
    stress_dd = float((stress - peak).min()) if len(close) else 0.0
    close_dd = float((close - peak).min()) if len(close) else 0.0
    rets = close.diff().fillna(0.0)
    vol = float(rets.std(ddof=0) * math.sqrt(252)) if len(rets) else 0.0
    sharpe = float((rets.mean() * 252) / vol) if vol else 0.0
    years = max((daily.index[-1] - daily.index[0]).days / 365.25, 1e-9) if len(daily) else 1.0
    start_eq = CAPITAL
    end_eq = CAPITAL + net
    cagr = (end_eq / start_eq) ** (1.0 / years) - 1.0 if start_eq > 0 and end_eq > 0 else float("nan")
    return {
        "net_usd": net,
        "stress_dd_usd": stress_dd,
        "close_dd_usd": close_dd,
        "ns": (net / abs(stress_dd)) if stress_dd else 0.0,
        "sharpe": sharpe,
        "cagr": cagr,
        "start": str(daily.index[0].date()) if len(daily) else "",
        "end": str(daily.index[-1].date()) if len(daily) else "",
        "days": int(len(daily)),
    }


def _scale_to_capital(
    daily: pd.DataFrame,
    capital: float,
    cap_to_dd: float,
    native_stress: Optional[float] = None,
) -> Tuple[pd.DataFrame, float]:
    native = _metrics(daily)
    stress = abs(float(native_stress if native_stress is not None else native["stress_dd_usd"]))
    if stress <= 0:
        return daily.copy(), 1.0
    target = capital / cap_to_dd
    scale = target / stress
    out = daily.copy()
    for col in (
        "realized_usd",
        "close_equity_usd",
        "intrabar_stress_equity_usd",
        "close_dd_usd",
        "intrabar_stress_dd_usd",
    ):
        out[col] = out[col] * scale
    return out, scale


def _overlap(dailies: Dict[str, pd.DataFrame], keys: Sequence[str]) -> Tuple[pd.Timestamp, pd.Timestamp]:
    start = max(dailies[k].index.min() for k in keys)
    end = min(dailies[k].index.max() for k in keys)
    return start, end


def _align(daily: pd.DataFrame, calendar: pd.DatetimeIndex) -> pd.DataFrame:
    out = daily.reindex(calendar).ffill()
    first = daily.index.min()
    out.loc[out.index < first] = 0.0
    return out.fillna(0.0)


def combine_books(
    dailies: Dict[str, pd.DataFrame],
    keys: Sequence[str],
    *,
    capital_each: float,
    cap_to_dd: float,
    natives: Optional[Dict[str, Dict[str, float]]] = None,
) -> Tuple[pd.DataFrame, Dict[str, float], Dict[str, float]]:
    start, end = _overlap(dailies, keys)
    calendar = pd.DatetimeIndex(sorted(set().union(*[set(dailies[k].loc[start:end].index) for k in keys])))
    calendar = calendar[(calendar >= start) & (calendar <= end)]
    scales: Dict[str, float] = {}
    aligned: Dict[str, pd.DataFrame] = {}
    for key in keys:
        native_stress = None if natives is None else natives[key]["stress_dd_usd"]
        scaled, scale = _scale_to_capital(dailies[key], capital_each, cap_to_dd, native_stress)
        scales[key] = scale
        aligned[key] = _align(scaled, calendar)
        base_close = float(aligned[key]["close_equity_usd"].iloc[0])
        base_stress = float(aligned[key]["intrabar_stress_equity_usd"].iloc[0])
        aligned[key]["close_equity_usd"] -= base_close
        aligned[key]["intrabar_stress_equity_usd"] -= base_stress
        aligned[key]["realized_usd"] -= float(aligned[key]["realized_usd"].iloc[0])
    comb = pd.DataFrame(index=calendar)
    for col in ("realized_usd", "close_equity_usd", "intrabar_stress_equity_usd"):
        comb[col] = sum(aligned[k][col] for k in keys)
    peak = comb["close_equity_usd"].cummax()
    comb["close_dd_usd"] = comb["close_equity_usd"] - peak
    comb["intrabar_stress_dd_usd"] = comb["intrabar_stress_equity_usd"] - peak
    for key in keys:
        comb["%s_close" % key] = aligned[key]["close_equity_usd"]
        comb["%s_pnl" % key] = aligned[key]["close_equity_usd"].diff().fillna(0.0)
    metrics = _metrics(comb)
    metrics["capital_usd"] = capital_each * len(keys)
    metrics["n_sleeves"] = float(len(keys))
    return comb, metrics, scales


def _corr_matrix(dailies: Dict[str, pd.DataFrame], keys: Sequence[str]) -> pd.DataFrame:
    start, end = _overlap(dailies, keys)
    calendar = pd.bdate_range(start, end)
    cols = {}
    for key in keys:
        aligned = _align(dailies[key], calendar)
        cols[key] = aligned["close_equity_usd"].diff().fillna(0.0)
    return pd.DataFrame(cols).corr()


def _pair_rows(dailies: Dict[str, pd.DataFrame], profitable: Sequence[str]) -> List[Dict[str, object]]:
    rows: List[Dict[str, object]] = []
    for i, a in enumerate(profitable):
        for b in profitable[i + 1 :]:
            start, end = _overlap(dailies, [a, b])
            if pd.isna(start) or pd.isna(end) or start >= end:
                continue
            calendar = pd.bdate_range(start, end)
            pa = _align(dailies[a], calendar)["close_equity_usd"].diff().fillna(0.0)
            pb = _align(dailies[b], calendar)["close_equity_usd"].diff().fillna(0.0)
            if pa.std() == 0 or pb.std() == 0:
                corr = float("nan")
            else:
                corr = float(pa.corr(pb))
            rows.append(
                {
                    "a": a,
                    "b": b,
                    "corr": corr,
                    "overlap_start": str(start.date()),
                    "overlap_end": str(end.date()),
                    "overlap_days": int(len(calendar)),
                    "a_net": float(_metrics(dailies[a])["net_usd"]),
                    "b_net": float(_metrics(dailies[b])["net_usd"]),
                }
            )
    rows.sort(key=lambda row: (math.inf if math.isnan(float(row["corr"])) else float(row["corr"]), row["a"], row["b"]))
    return rows


def _top_pairs(pair_rows: List[Dict[str, object]], n: int = 5) -> List[Dict[str, object]]:
    return list(pair_rows[:n])


def _audit_nas100_monday() -> Path:
    out = HUB / "audits/nas100_monday_or"
    equity = out / "equity_curve.csv"
    if equity.exists():
        return equity
    state = (
        REPO
        / "live/state/nasdaq_monday_monthly_native_or_width/states"
        / "nas100_monday_or_m3_s3_r2_skipjuloct_skiptue"
    )
    fills = state / "fills.csv"
    units = units_from_v2b_fills(fills, "nas100_monday_or")
    if not units:
        units = units_from_live_fills(fills, "nas100_monday_or")
    bars_1m = REPO / "fx/nas100_1m.csv"
    usecols = ["ts_event", "open", "high", "low", "close"]
    pieces = []
    start = min(unit.entry_ts for unit in units)[:10]
    end = max(unit.exit_ts for unit in units)[:10]
    for chunk in pd.read_csv(bars_1m, usecols=usecols, chunksize=100_000):
        utc = pd.to_datetime(chunk["ts_event"], utc=True, errors="coerce")
        local = utc.dt.tz_convert(NY)
        day = local.dt.strftime("%Y-%m-%d")
        clock = local.dt.strftime("%H:%M")
        keep = day.between(start, end) & clock.between("09:30", "16:00")
        if not keep.any():
            continue
        part = chunk.loc[keep].copy()
        part["ts"] = local.loc[keep]
        pieces.append(part)
    frame = pd.concat(pieces, ignore_index=True).sort_values("ts")
    bars = [
        AuditBar(
            pd.Timestamp(row.ts).isoformat(),
            float(row.open),
            float(row.high),
            float(row.low),
            float(row.close),
        )
        for row in frame.itertuples(index=False)
    ]
    out.mkdir(parents=True, exist_ok=True)
    fast_intraday_audit(
        strategy_id="nas100_monday_or",
        state_root=out,
        bars=bars,
        units=list(units),
        instrument="NAS100",
        fee_per_unit=1.50,
    )
    return equity


def _plot(path: Path, comb: pd.DataFrame, title: str) -> None:
    fig, ax = plt.subplots(figsize=(11, 5.5))
    ax.plot(comb.index, CAPITAL * 0 + comb["close_equity_usd"], label="combined close P&L")
    ax.set_title(title)
    ax.set_ylabel("USD")
    ax.grid(True, alpha=0.3)
    ax.legend()
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=120)
    plt.close(fig)


def _write_csv(path: Path, rows: Iterable[Dict[str, object]]) -> None:
    rows = list(rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _fmt(metrics: Dict[str, float]) -> str:
    return "net $%s / stress $%s / N/S %.2f / Sharpe %.2f / %s → %s" % (
        format(metrics["net_usd"], ",.0f"),
        format(metrics["stress_dd_usd"], ",.0f"),
        metrics["ns"],
        metrics["sharpe"],
        metrics["start"],
        metrics["end"],
    )


def run() -> Dict[str, object]:
    HUB.mkdir(parents=True, exist_ok=True)
    _audit_nas100_monday()
    books = {book.key: book for book in _books()}
    dailies: Dict[str, pd.DataFrame] = {}
    natives: Dict[str, Dict[str, float]] = {}
    native_rows: List[Dict[str, object]] = []
    missing: List[str] = []
    for book in books.values():
        try:
            daily, met = load_book(book)
        except FileNotFoundError:
            missing.append(book.key)
            continue
        dailies[book.key] = daily
        natives[book.key] = met
        native_rows.append(
            {
                "key": book.key,
                "label": book.label,
                "asset_class": book.asset_class,
                "certified": book.certified,
                **met,
                "independently_profitable": bool(met["net_usd"] > 0),
            }
        )
    _write_csv(HUB / "native_books.csv", native_rows)

    baskets = {
        "A1": ["nas100_clean_break", "nas100_v2b_width", "nas100_monday_or"],
        "A3": ["nas100_clean_break", "nas100_monthly_oco"],
        "A4": ["nas100_v2b_width", "us30_v2b", "spx500_v2b"],
        "A5": ["us30_monthly_oco_best", "nas100_clean_break"],
    }
    basket_summaries: Dict[str, Dict[str, float]] = {}
    for name, keys in baskets.items():
        missing_keys = [k for k in keys if k not in dailies]
        if missing_keys:
            basket_summaries[name] = {"error": "missing " + ",".join(missing_keys)}
            continue
        comb, metrics, scales = combine_books(
            dailies, keys, capital_each=CAPITAL, cap_to_dd=CAP_TO_DD, natives=natives
        )
        comb.to_csv(HUB / ("%s_combined_daily.csv" % name.lower()))
        _plot(HUB / ("%s_equity.png" % name.lower()), comb, "%s basket" % name)
        corr = _corr_matrix(dailies, keys)
        corr.to_csv(HUB / ("%s_corr.csv" % name.lower()))
        basket_summaries[name] = {**metrics, "scales": scales, "keys": keys}
        basket_summaries[name]["corr"] = corr.round(4).to_dict()

    # A6: S3 rebalanced + US30 monthly best, each $50k at DD50 (capital = 2 × DD).
    a6_keys = ["s3_rebalanced", "us30_monthly_oco_best"]
    a6_comb, a6_metrics, a6_scales = combine_books(
        dailies, a6_keys, capital_each=CAPITAL, cap_to_dd=2.0, natives=natives
    )
    a6_comb.to_csv(HUB / "a6_combined_daily.csv")
    _plot(HUB / "a6_equity.png", a6_comb, "A6 S3 rebalanced + US30 monthly DD50")
    a6_corr = _corr_matrix(dailies, a6_keys)
    a6_corr.to_csv(HUB / "a6_corr.csv")
    basket_summaries["A6"] = {**a6_metrics, "scales": a6_scales, "keys": a6_keys}

    certified_keys = [
        row["key"]
        for row in native_rows
        if row["key"] in dailies and row["key"] != "nas100_clean_break_width"
    ]
    profitable = [
        row["key"]
        for row in native_rows
        if row["independently_profitable"] and row["key"] in certified_keys
    ]
    pair_rows = _pair_rows(dailies, profitable)
    _write_csv(HUB / "a7_pair_ranking.csv", pair_rows)
    corr_keys = [k for k in certified_keys if k in dailies]
    # Pairwise overlap corr is the ranking source; a full-universe matrix uses the
    # common window of the profitable set when that window is non-empty.
    if len(profitable) >= 2:
        try:
            full_corr = _corr_matrix(dailies, profitable)
            full_corr.to_csv(HUB / "a7_corr_matrix.csv")
        except Exception:
            full_corr = pd.DataFrame()
    else:
        full_corr = pd.DataFrame()

    # A8: top-5 A7 pairs, each as its own 2-sleeve basket.
    a8_pairs = _top_pairs(pair_rows, 5)
    a8_pair_summaries: List[Dict[str, object]] = []
    for i, pair in enumerate(a8_pairs, start=1):
        name = "A8-%d" % i
        keys = [str(pair["a"]), str(pair["b"])]
        missing_keys = [k for k in keys if k not in dailies]
        if missing_keys:
            basket_summaries[name] = {"error": "missing " + ",".join(missing_keys), "pair": pair}
            a8_pair_summaries.append(basket_summaries[name])
            continue
        comb, metrics, scales = combine_books(
            dailies, keys, capital_each=CAPITAL, cap_to_dd=CAP_TO_DD, natives=natives
        )
        slug = name.lower().replace("-", "_")
        comb.to_csv(HUB / ("%s_combined_daily.csv" % slug))
        _plot(HUB / ("%s_equity.png" % slug), comb, "%s %s + %s" % (name, keys[0], keys[1]))
        corr = _corr_matrix(dailies, keys)
        corr.to_csv(HUB / ("%s_corr.csv" % slug))
        basket_summaries[name] = {
            **metrics,
            "scales": scales,
            "keys": keys,
            "corr": float(pair["corr"]),
            "overlap_start": pair["overlap_start"],
            "overlap_end": pair["overlap_end"],
            "a7_rank": i,
        }
        basket_summaries[name]["corr_matrix"] = corr.round(4).to_dict()
        a8_pair_summaries.append(basket_summaries[name])

    # Drop the retired greedy 5-name A8 artifacts if they remain from the first run.
    for stale in ("a8_combined_daily.csv", "a8_equity.png", "a8_corr.csv"):
        stale_path = HUB / stale
        if stale_path.exists():
            stale_path.unlink()

    a2_metrics = natives.get("nas100_clean_break_width")
    base = natives.get("nas100_clean_break")

    summary = {
        "missing": missing,
        "native": native_rows,
        "baskets": basket_summaries,
        "a2": a2_metrics,
        "a2_baseline": base,
        "a7_profitable": profitable,
        "a7_top_pairs": pair_rows[:15],
        "a8_pairs": a8_pair_summaries,
        "a8_keys": [[str(pair["a"]), str(pair["b"])] for pair in a8_pairs],
    }
    (HUB / "SUMMARY.json").write_text(json.dumps(summary, indent=2, default=str) + "\n", encoding="utf-8")
    _write_summary_md(summary, books)
    return summary


def _write_summary_md(summary: Dict[str, object], books: Dict[str, Book]) -> None:
    lines = [
        "# Certified FX / CFD / metals / equities basket study",
        "",
        "Research only. Frozen broker tapes. Sleeve capital $50,000.",
        "A1/A3/A4/A5/A8 size each sleeve so capital = 1.5 × native 1-minute max MTM DD.",
        "A8 is the A7 top-5 independently profitable pairs, each run as its own 2-sleeve basket.",
        "A6 sizes S3 rebalanced and US30 monthly OCO `S_1_1_3` to DD50 (capital = 2 × DD).",
        "JPY books converted at 110, including the USDJPY Asia-range tape whose `close_equity_usd` column is ranking-unit JPY.",
        "Combined stress DD is the additive same-day sleeve stress path after that sizing.",
        "US30 NY v2b pads missing 15:55–16:00 minutes from the last known close because `fx/us30_1m.csv` is usually truncated at 15:54/15:58.",
        "",
        "## A2 NAS100 clean-break + v2b-like width filter",
        "",
        "Full Engine+PaperBroker 1m-fill replay. Causality violations: 0. Live clean-break demo config stays unchanged.",
        "",
    ]
    if summary.get("a2"):
        lines.append("- Filtered full broker: %s" % _fmt(summary["a2"]))  # type: ignore[arg-type]
        if summary.get("a2_baseline"):
            lines.append("- Unfiltered verified baseline: %s" % _fmt(summary["a2_baseline"]))  # type: ignore[arg-type]
        lines.append("- Broker audit tape: 2,277 sessions, 366 trades, 583 units, net $6,157.40, 1m stress $-868.80, N/S 7.09.")
        lines.append("- Stance: research lead confirmed on the broker path; not a demo promotion. Prior null gates did not jointly clear.")
    else:
        lines.append("- A2 equity tape missing.")
    lines += ["", "## Native certified books", ""]
    lines.append("| Book | Class | Net | 1m stress | N/S | Profitable |")
    lines.append("|---|---|---:|---:|---:|---|")
    for row in summary.get("native") or []:  # type: ignore[assignment]
        if row["key"] == "nas100_clean_break_width":
            continue
        lines.append(
            "| %s | %s | $%s | $%s | %.2f | %s |"
            % (
                row["label"],
                row["asset_class"],
                format(row["net_usd"], ",.0f"),
                format(row["stress_dd_usd"], ",.0f"),
                row["ns"],
                "yes" if row["independently_profitable"] else "no",
            )
        )
    lines += ["", "## Baskets", ""]
    for name in ("A1", "A3", "A4", "A5", "A6"):
        row = summary["baskets"][name]  # type: ignore[index]
        lines.append("### %s" % name)
        if "error" in row:
            lines.append("- %s" % row["error"])
        else:
            keys = row.get("keys") or []
            lines.append("- Books: %s" % ", ".join(books[k].label if k in books else k for k in keys))
            lines.append("- Combined: %s" % _fmt(row))
            lines.append("- Capital: $%s" % format(row["capital_usd"], ",.0f"))
            if name == "A4":
                lines.append("- SPX500 NY v2b is independently unprofitable on this tape; US30 NY v2b is only marginally green after the close-minute pad.")
            if name == "A6":
                lines.append("- DD50 shrinks the compounded S3 path so its max dollar drawdown fits a $50k / 50% sleeve; this is not a fully invested S3 wealth comparison.")
        lines.append("")
    lines += ["## A8 top-5 A7 pairs, each as a 2-sleeve basket", ""]
    for i in range(1, 6):
        name = "A8-%d" % i
        row = (summary.get("baskets") or {}).get(name)  # type: ignore[union-attr]
        lines.append("### %s" % name)
        if not row:
            lines.append("- A8 pair missing.")
        elif "error" in row:
            lines.append("- %s" % row["error"])
        else:
            keys = row.get("keys") or []
            lines.append("- Books: %s" % ", ".join(books[k].label if k in books else k for k in keys))
            if row.get("corr") is not None:
                lines.append("- A7 pair corr: %.3f" % float(row["corr"]))
            lines.append("- Combined: %s" % _fmt(row))
            lines.append("- Capital: $%s" % format(row["capital_usd"], ",.0f"))
        lines.append("")
    lines += ["## A7 most uncorrelated independently profitable pairs", ""]
    lines.append("| Rank | A | B | Corr | Overlap |")
    lines.append("|---:|---|---|---:|---|")
    for i, row in enumerate(summary["a7_top_pairs"], start=1):  # type: ignore[arg-type]
        lines.append(
            "| %d | %s | %s | %.3f | %s → %s |"
            % (i, row["a"], row["b"], float(row["corr"]), row["overlap_start"], row["overlap_end"])
        )
    lines.append("")
    a8_pair_labels = []
    for keys in summary.get("a8_keys") or []:  # type: ignore[assignment]
        a8_pair_labels.append("+".join(keys) if isinstance(keys, (list, tuple)) else str(keys))
    lines += ["A8 selected pairs: %s" % "; ".join(a8_pair_labels), ""]
    if summary.get("missing"):
        lines.append("Missing tapes: %s" % ", ".join(summary["missing"]))  # type: ignore[arg-type]
    (HUB / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (HUB / "EMAIL.txt").write_text("\n".join(lines) + "\nHub: %s\n" % HUB, encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    args = ap.parse_args()
    try:
        summary = run()
        baskets = summary.get("baskets") or {}
        a8_1 = baskets.get("A8-1") or {}
        log_run(
            run_class="sidecar",
            variant_slug="certified_cfd_fx_basket_study",
            instrument="MULTI",
            hub_path=str(HUB.relative_to(REPO)),
            notes="A1-A8 certified basket / correlation study; A8 = top-5 A7 pairs as 2-sleeve baskets",
            net_usd=a8_1.get("net_usd"),
            stress_dd_usd=a8_1.get("stress_dd_usd"),
            close_mtm_dd_usd=a8_1.get("close_dd_usd"),
            ns=a8_1.get("ns"),
            sharpe=a8_1.get("sharpe"),
            meta={
                "a8_pairs": summary.get("a8_keys"),
                "a8_ns": {name: (baskets.get(name) or {}).get("ns") for name in ("A8-1", "A8-2", "A8-3", "A8-4", "A8-5")},
                "missing": summary.get("missing"),
                "a1_ns": (baskets.get("A1") or {}).get("ns"),
            },
        )
        print((HUB / "SUMMARY.md").read_text(encoding="utf-8"))
        if args.email:
            send_email(
                subject="potions: certified basket study A1-A8 pair baskets complete",
                body=(HUB / "EMAIL.txt").read_text(encoding="utf-8"),
            )
    except Exception:
        if args.email:
            send_email(
                subject="potions: certified basket study A1-A8 FAILED",
                body=traceback.format_exc(),
            )
        raise


if __name__ == "__main__":
    main()
