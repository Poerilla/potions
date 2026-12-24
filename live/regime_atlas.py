"""Causal regime attribution over completed Potions strategy artifacts.

This research driver never invokes Engine or changes a strategy.  It consumes
banked unit/campaign/equity files, freezes a point-in-time label table, and
fails closed to UNKNOWN whenever a causal source is unavailable.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from live.notify_email import send_email
from live.run_ledger import complete_run, fail_run


REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live/state/regime_atlas"
CHARTS = HUB / "charts"
DSR_ID = "TRL-REGIME-ATLAS-PILOT-20261223"
RUN_ID = "brl_4a21f5bb46b3"
REFRESH = pd.Timestamp("2024-01-01", tz="UTC")
RNG = np.random.default_rng(20261223)


@dataclass(frozen=True)
class Book:
    strategy_id: str
    instrument: str
    asset_class: str
    trade_path: str
    trade_kind: str = "units"
    equity_path: str = ""
    pnl_scale: float = 1.0
    mark_scale: float = 1.0
    status: str = "banked"
    note: str = ""


BOOKS: Sequence[Book] = (
    Book("xau_h1p75_e0", "XAUUSD", "metals", "live/state/mtf_entry_research/audits/xauusd_h1p75_E0_R0_original/xauusd_h1p75_E0_R0_original/unit_fills.csv", equity_path="live/state/mtf_entry_research/audits/xauusd_h1p75_E0_R0_original/xauusd_h1p75_E0_R0_original/equity_curve.csv", mark_scale=100.0, status="control"),
    Book("xau_h1p75_ema400", "XAUUSD", "metals", "live/state/mtf_entry_research/ema300_lag_sensitivity/audits/xauusd_h1p75_E1_R0_ema400_lag/xauusd_h1p75_E1_R0_ema400_lag/unit_fills.csv", equity_path="live/state/mtf_entry_research/ema300_lag_sensitivity/audits/xauusd_h1p75_E1_R0_ema400_lag/xauusd_h1p75_E1_R0_ema400_lag/equity_curve.csv", mark_scale=100.0),
    Book("xau_h1p75_bb_squeeze", "XAUUSD", "metals", "live/state/mtf_entry_research/audits/xauusd_h1p75_E1_R0_bb_squeeze/xauusd_h1p75_E1_R0_bb_squeeze/unit_fills.csv", equity_path="live/state/mtf_entry_research/audits/xauusd_h1p75_E1_R0_bb_squeeze/xauusd_h1p75_E1_R0_bb_squeeze/equity_curve.csv", mark_scale=100.0, status="candidate"),
    Book("xau_h1p75_vwap", "XAUUSD", "metals", "live/state/mtf_entry_research/audits/xauusd_h1p75_E1_R0_vwap_reclaim/xauusd_h1p75_E1_R0_vwap_reclaim/unit_fills.csv", equity_path="live/state/mtf_entry_research/audits/xauusd_h1p75_E1_R0_vwap_reclaim/xauusd_h1p75_E1_R0_vwap_reclaim/equity_curve.csv", mark_scale=100.0, status="candidate"),
    Book("xau_daily_p75", "XAUUSD", "metals", "live/state/daily_p75_range_v2b_fx_cfd_metals/audits/xauusd_all_year_S_3R/xauusd_all_year_S_3R/unit_fills.csv", equity_path="live/state/daily_p75_range_v2b_fx_cfd_metals/audits/xauusd_all_year_S_3R/xauusd_all_year_S_3R/equity_curve.csv", mark_scale=100.0),
    Book("usdjpy_monday_or", "USDJPY", "fx", "live/state/monday_or_phase2/tuneup_broker/audits/usdjpy_m2_s3_r1_skip_augsep/usdjpy_m2_s3_r1_skip_augsep/unit_fills.csv", equity_path="live/state/monday_or_phase2/tuneup_broker/audits/usdjpy_m2_s3_r1_skip_augsep/usdjpy_m2_s3_r1_skip_augsep/equity_curve.csv", pnl_scale=1.0 / 110.0, mark_scale=100000.0 / 110.0, note="Certified Phase-2 sitout+3 and skip Aug/Sep; ranking-unit JPY converted at disclosed 110 convention"),
    Book("usdjpy_asia_range", "USDJPY", "fx", "live/state/fx_v2b_asia_range_london_usdjpy_filters/states/usdjpy_v2b_asia_range_london_S_3_1_3_flt/unit_trades.csv", equity_path="live/state/fx_v2b_asia_range_london_usdjpy_filters/states/usdjpy_v2b_asia_range_london_S_3_1_3_flt/equity_curve.csv", pnl_scale=1.0 / 110.0, mark_scale=1.0 / 110.0, note="Certified filtered S_3_1_3; ranking-unit JPY converted at disclosed 110 convention"),
    Book("gbpusd_daily_p75", "GBPUSD", "fx", "live/state/daily_p75_range_v2b_fx_cfd_metals/audits/gbpusd_apr_dec_S_0_1_0/gbpusd_apr_dec_S_0_1_0/unit_fills.csv", equity_path="live/state/daily_p75_range_v2b_fx_cfd_metals/audits/gbpusd_apr_dec_S_0_1_0/gbpusd_apr_dec_S_0_1_0/equity_curve.csv", mark_scale=100000.0),
    Book("gbpusd_retest_cap3", "GBPUSD", "fx", "live/state/gbpusd_daily_p75_retest_limit/audits/gbpusd_apr_dec_S_0_1_0_cap3/gbpusd_apr_dec_S_0_1_0_cap3/unit_fills.csv", equity_path="live/state/gbpusd_daily_p75_retest_limit/audits/gbpusd_apr_dec_S_0_1_0_cap3/gbpusd_apr_dec_S_0_1_0_cap3/equity_curve.csv", mark_scale=100000.0),
    Book("nas100_clean_break", "NAS100", "equity_cfd", "live/state/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_validation/deep_check/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill/campaigns_robustness.csv", trade_kind="campaigns", equity_path="live/state/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_validation/states/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill/equity_curve.csv"),
    Book("nas100_v2b_s111", "NAS100", "equity_cfd", "live/state/nas100_v2b_normal_width_sizing_sweep/states/nas100_base_v2b_normal_width_S_1_1_1/unit_trades.csv", equity_path="live/state/nas100_v2b_normal_width_sizing_sweep/states/nas100_base_v2b_normal_width_S_1_1_1/equity_curve.csv"),
    Book("nas100_monday_or", "NAS100", "equity_cfd", "live/state/nasdaq_monday_monthly_native_or_width/states/nas100_monday_or_m3_s3_r2_skipjuloct_skiptue/campaigns.csv", trade_kind="campaigns", equity_path="live/state/certified_cfd_fx_basket_study/audits/nas100_monday_or/equity_curve.csv"),
    Book("us30_monthly_oco", "US30", "equity_cfd", "live/state/equity_index_monday_monthly_orb_matrix/audits/us30_monthly_oco_S_1_1_1/us30_monthly_oco_S_1_1_1/unit_fills.csv", equity_path="live/state/equity_index_monday_monthly_orb_matrix/audits/us30_monthly_oco_S_1_1_1/us30_monthly_oco_S_1_1_1/equity_curve.csv"),
    Book("mnq_monday_or", "MNQ", "futures", "live/state/mnq_monday_or_m3_s3_r2_optimized/audits/mnq_monday_or_m3_s3_r2_skipjuloct_skiptue/mnq_monday_or_m3_s3_r2_skipjuloct_skiptue/unit_fills.csv", equity_path="live/state/mnq_monday_or_m3_s3_r2_optimized/audits/mnq_monday_or_m3_s3_r2_skipjuloct_skiptue/mnq_monday_or_m3_s3_r2_skipjuloct_skiptue/equity_curve.csv", mark_scale=2.0),
    Book("mym_prior_opposed", "MYM", "futures", "live/state/mym_v2b_prior_opposed_stpmc_resting_limit/states/mym_v2b_prior_opposed_stpmc_only_S_1_1_3/unit_trades.csv", equity_path="live/state/mym_v2b_prior_opposed_stpmc_resting_limit/states/mym_v2b_prior_opposed_stpmc_only_S_1_1_3/equity_curve.csv"),
)


BAR_PATHS = {
    s: f"live/state/trend_momentum_sweep/states/{s.lower()}_1h/bars/{s}_1h.csv"
    for s in ("XAUUSD", "USDJPY", "GBPUSD", "NAS100", "US30", "MNQ", "MYM")
}


REGISTRY_ROWS: Sequence[Tuple[str, str, str, str, str, str]] = (
    ("C01", "Halloween effect", "calendar", "NOV_APR vs MAY_OCT", "calendar-known", "year"),
    ("C02", "Individual month", "calendar", "JAN..DEC", "calendar-known", "year_month"),
    ("C03", "Turn of month", "calendar", "last 4 and first 3 SPY trading sessions", "calendar-known", "year_month"),
    ("C04", "January effect", "calendar", "JAN vs OTHER", "calendar-known", "year"),
    ("C05", "January barometer", "calendar", "previous completed January SPY return; effective February 1", "prior-close", "year"),
    ("C06", "Santa Claus window", "calendar", "last 5 December and first 2 January SPY sessions", "calendar-known", "year"),
    ("C07", "Day of week", "calendar", "entry calendar weekday", "calendar-known", "iso_week"),
    ("C08", "Week of month", "calendar", "ceil(day/7), capped at 5", "calendar-known", "year_month"),
    ("C09", "Options expiration", "calendar", "third-Friday day and Monday-Friday week", "calendar-known", "year_month"),
    ("C10", "Quarter end", "calendar", "last 5 SPY trading sessions of quarter", "calendar-known", "year_quarter"),
    ("C11", "Quarter start", "calendar", "first 5 SPY trading sessions of quarter", "calendar-known", "year_quarter"),
    ("C12", "Earnings season", "calendar", "fixed Jan15-Feb28 Apr15-May31 Jul15-Aug31 Oct15-Nov30 windows", "calendar-known", "year_quarter"),
    ("P01", "Presidential cycle year", "political", "year modulo US presidential term: 1..4", "calendar-known", "presidential_term"),
    ("P02", "Election year", "political", "presidential election year vs other", "calendar-known", "presidential_term"),
    ("P03", "Midterm year", "political", "term year 2", "calendar-known", "presidential_term"),
    ("P04", "Midterm Q4", "political", "term year 2 and Oct-Dec", "calendar-known", "presidential_term"),
    ("P05", "Election May-Oct", "political", "term year 4 and May-Oct", "calendar-known", "presidential_term"),
    ("P06", "Pre/post election", "political", "May-Oct pre-election; Nov-Apr post-election; other", "calendar-known", "presidential_term"),
    ("M01", "Inflation level", "macro", "CPI YoY <2 2-4 >4", "UNKNOWN_NO_ALFRED_VINTAGE", "contiguous_state"),
    ("M02", "Inflation trend", "macro", "3-release CPI YoY change accelerating stable decelerating", "UNKNOWN_NO_ALFRED_VINTAGE", "contiguous_state"),
    ("M03", "Unemployment level", "macro", "causal expanding historical terciles", "UNKNOWN_NO_ALFRED_VINTAGE", "contiguous_state"),
    ("M04", "Unemployment trend", "macro", "3-release rising stable falling", "UNKNOWN_NO_ALFRED_VINTAGE", "contiguous_state"),
    ("M05", "Sahm rule", "macro", "real-time value <0.5 vs >=0.5", "UNKNOWN_NO_ALFRED_VINTAGE", "contiguous_state"),
    ("M06", "Initial claims", "macro", "4-week mean rising vs falling", "UNKNOWN_NO_RELEASE_VINTAGE", "contiguous_state"),
    ("M07", "Federal Reserve cycle", "macro", "hiking holding cutting from decisions", "UNKNOWN_SOURCE_NOT_INSTALLED", "policy_cycle"),
    ("M08", "Nominal Treasury yield", "macro", "causal trailing terciles", "UNKNOWN_SOURCE_NOT_INSTALLED", "contiguous_state"),
    ("M09", "Real Treasury yield", "macro", "negative positive and 20d direction", "UNKNOWN_SOURCE_NOT_INSTALLED", "contiguous_state"),
    ("M10", "Yield curve", "macro", "2s10s inverted vs positive", "UNKNOWN_SOURCE_NOT_INSTALLED", "contiguous_state"),
    ("M11", "Yield curve direction", "macro", "20d steepening vs flattening", "UNKNOWN_SOURCE_NOT_INSTALLED", "contiguous_state"),
    ("M12", "PMI ISM", "macro", "latest released value above below 50", "UNKNOWN_NO_RELEASE_VINTAGE", "contiguous_state"),
    ("M13", "Credit spreads", "macro", "causal trailing terciles", "UNKNOWN_SOURCE_NOT_INSTALLED", "contiguous_state"),
    ("M14", "US dollar", "macro", "prior close above below SMA200 and 20d direction", "UNKNOWN_SOURCE_NOT_INSTALLED", "contiguous_state"),
    ("M15", "Oil", "macro", "prior 20d direction and causal RV tercile", "UNKNOWN_SOURCE_NOT_INSTALLED", "contiguous_state"),
    ("M16", "Recession real-time", "macro", "point-in-time recession information only", "UNKNOWN_NO_REALTIME_SOURCE", "recession_episode"),
    ("M17", "Monetary liquidity", "macro", "Fed balance sheet 4-week direction", "UNKNOWN_SOURCE_NOT_INSTALLED", "contiguous_state"),
    ("S01", "Equity trend", "market", "prior SPY close above below SMA200", "prior-close", "contiguous_state"),
    ("S02", "Equity drawdown", "market", "prior SPY close drawdown 0-10 10-20 20+ percent", "prior-close", "drawdown_episode"),
    ("S03", "VIX level", "market", "prior VIX close <15 15-25 >25", "UNKNOWN_SOURCE_NOT_INSTALLED", "contiguous_state"),
    ("S04", "VIX percentile", "market", "prior VIX close causal trailing-252 tercile", "UNKNOWN_SOURCE_NOT_INSTALLED", "contiguous_state"),
    ("S05", "Instrument realized volatility", "market", "prior 20-session RV vs trailing-252 causal terciles", "prior-close", "contiguous_state"),
    ("S06", "Instrument trend", "market", "prior close and SMA200 slope bullish bearish else ranging", "prior-close", "contiguous_state"),
    ("S07", "ADX", "market", "prior ADX14 <20 20-25 >25", "prior-close", "contiguous_state"),
    ("S08", "Market breadth", "market", "prior breadth weak neutral strong", "UNKNOWN_SOURCE_NOT_INSTALLED", "contiguous_state"),
    ("S09", "ATR", "market", "prior ATR14 vs trailing-252 causal quartiles", "prior-close", "contiguous_state"),
    ("S10", "Gap environment", "market", "prior session open gap >0.25 ATR up/down else neutral", "prior-close", "contiguous_state"),
    ("S11", "Cross-asset stress", "market", "joint equity FX rates commodity stress", "UNKNOWN_SOURCE_NOT_INSTALLED", "contiguous_state"),
    ("S12", "Gold trend", "market", "XAU prior close and SMA200 slope rising falling else ranging", "prior-close", "contiguous_state"),
    ("S13", "Gold volatility", "market", "XAU prior ATR14 causal quartiles", "prior-close", "contiguous_state"),
)


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _progress(msg: str) -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat()
    with (HUB / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(f"{stamp} {msg}\n")
    print(msg, flush=True)


def freeze_registry() -> pd.DataFrame:
    HUB.mkdir(parents=True, exist_ok=True)
    cols = ["regime_id", "regime", "category", "frozen_definition", "availability_rule", "primary_episode_unit"]
    registry = pd.DataFrame(REGISTRY_ROWS, columns=cols)
    path = HUB / "REGIME_REGISTRY.csv"
    if path.exists():
        old = pd.read_csv(path)
        if not old.equals(registry):
            raise RuntimeError("REGIME_REGISTRY.csv exists with different frozen definitions")
    else:
        registry.to_csv(path, index=False)
    return registry


def _read_daily_bars(instrument: str) -> pd.DataFrame:
    p = REPO / BAR_PATHS[instrument]
    d = pd.read_csv(p)
    d["ts"] = pd.to_datetime(d["ts"], utc=True)
    d = d.set_index("ts").sort_index()
    local_date = d.index.tz_convert("America/New_York").tz_localize(None).normalize()
    d["date"] = local_date
    out = d.groupby("date").agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"))
    return out.dropna()


def _read_spy() -> pd.DataFrame:
    p = REPO / "data/benchmarks/SPY_2010-01-01_2026-06-01_daily.csv"
    d = pd.read_csv(p)
    date_col = next(c for c in d.columns if c.lower() in {"date", "timestamp", "ts"})
    d.index = pd.to_datetime(d[date_col]).dt.normalize()
    d.columns = [c.lower() for c in d.columns]
    return d[["open", "high", "low", "close"]].sort_index().loc[~d.index.duplicated(keep="last")]


def _adx(d: pd.DataFrame, n: int = 14) -> pd.Series:
    up = d.high.diff()
    down = -d.low.diff()
    plus_dm = up.where((up > down) & (up > 0), 0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0)
    tr = pd.concat([(d.high - d.low), (d.high - d.close.shift()).abs(), (d.low - d.close.shift()).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    plus = 100 * plus_dm.ewm(alpha=1 / n, adjust=False, min_periods=n).mean() / atr
    minus = 100 * minus_dm.ewm(alpha=1 / n, adjust=False, min_periods=n).mean() / atr
    dx = 100 * (plus - minus).abs() / (plus + minus)
    return dx.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def _state_episode(states: pd.Series, prefix: str) -> pd.Series:
    s = states.fillna("UNKNOWN").astype(str)
    run = s.ne(s.shift()).cumsum()
    return prefix + "_" + run.astype(str).str.zfill(5)


def _label_rows(dates: pd.DatetimeIndex, rid: str, states: pd.Series, scope: str, source: str, availability: str) -> pd.DataFrame:
    idx = pd.DatetimeIndex(dates).normalize()
    st = pd.Series(states.to_numpy() if isinstance(states, pd.Series) else states, index=idx).fillna("UNKNOWN").astype(str)
    effective = pd.to_datetime(idx).tz_localize("America/New_York").tz_convert("UTC")
    obs = effective - pd.Timedelta(minutes=1)
    status = np.where(st.eq("UNKNOWN"), availability if availability.startswith("UNKNOWN") else "UNKNOWN_WARMUP", "AVAILABLE")
    return pd.DataFrame({
        "regime_id": rid,
        "regime_state": st.to_numpy(),
        "observation_timestamp": obs,
        "publication_timestamp": obs,
        "effective_timestamp": effective,
        "source": source,
        "data_vintage": "local_frozen_2026-12-23",
        "episode_id": _state_episode(st, f"{scope}_{rid}").to_numpy(),
        "instrument_scope": scope,
        "availability_status": status,
    })


def _calendar_labels(start: pd.Timestamp, end: pd.Timestamp, spy: pd.DataFrame) -> List[pd.DataFrame]:
    dates = pd.date_range(start.normalize(), end.normalize(), freq="D")
    s = pd.Series(index=dates, dtype="object")
    out: List[pd.DataFrame] = []
    month = dates.month
    year = dates.year
    dow = pd.Series(dates.day_name(), index=dates)
    defs: Dict[str, pd.Series] = {
        "C01": pd.Series(np.where(np.isin(month, [11, 12, 1, 2, 3, 4]), "NOV_APR", "MAY_OCT"), index=dates),
        "C02": pd.Series(dates.strftime("%b").str.upper(), index=dates),
        "C04": pd.Series(np.where(month == 1, "JAN", "OTHER"), index=dates),
        "C07": dow.str.upper(),
        "C08": pd.Series([f"W{min(5, (x.day - 1) // 7 + 1)}" for x in dates], index=dates),
        "C12": pd.Series(["EARNINGS" if ((x.month == 1 and x.day >= 15) or x.month == 2 or (x.month == 4 and x.day >= 15) or x.month == 5 or (x.month == 7 and x.day >= 15) or x.month == 8 or (x.month == 10 and x.day >= 15) or x.month == 11) else "OTHER" for x in dates], index=dates),
    }
    sessions = spy.loc[(spy.index >= dates.min()) & (spy.index <= dates.max())].index
    sess = pd.DataFrame(index=sessions)
    sess["ym"] = sess.index.to_period("M")
    sess["q"] = sess.index.to_period("Q")
    sess["m_pos"] = sess.groupby("ym").cumcount()
    sess["m_rev"] = sess.iloc[::-1].groupby("ym").cumcount().iloc[::-1]
    sess["q_pos"] = sess.groupby("q").cumcount()
    sess["q_rev"] = sess.iloc[::-1].groupby("q").cumcount().iloc[::-1]
    c03 = pd.Series("OTHER", index=dates); c03.loc[sess.index[(sess.m_pos < 3) | (sess.m_rev < 4)]] = "TURN"
    c10 = pd.Series("OTHER", index=dates); c10.loc[sess.index[sess.q_rev < 5]] = "QUARTER_END"
    c11 = pd.Series("OTHER", index=dates); c11.loc[sess.index[sess.q_pos < 5]] = "QUARTER_START"
    c06 = pd.Series("OTHER", index=dates)
    dec = sess[sess.index.month == 12].groupby(sess[sess.index.month == 12].index.year).tail(5).index
    jan = sess[sess.index.month == 1].groupby(sess[sess.index.month == 1].index.year).head(2).index
    c06.loc[dec.union(jan)] = "SANTA"
    # SPY-session windows cannot be inferred past the frozen SPY tape. Formula
    # calendar labels (weekday, month, presidential cycle) remain available.
    beyond_spy = dates > spy.index.max()
    for state in (c03, c06, c10, c11):
        state.loc[beyond_spy] = "UNKNOWN"
    third_fridays = []
    for y in range(dates.min().year, dates.max().year + 1):
        for m in range(1, 13):
            fs = pd.date_range(pd.Timestamp(y, m, 1), pd.Timestamp(y, m, 1) + pd.offsets.MonthEnd(), freq="W-FRI")
            if len(fs) >= 3: third_fridays.append(fs[2])
    c09 = pd.Series("OTHER", index=dates)
    for x in third_fridays:
        if x in c09.index: c09.loc[x] = "EXPIRY_DAY"
        week = pd.date_range(x - pd.Timedelta(days=4), x, freq="D")
        c09.loc[c09.index.intersection(week[:-1])] = "EXPIRY_WEEK"
    january = spy[spy.index.month == 1].close
    jan_ret = january.groupby(january.index.year).apply(lambda x: x.iloc[-1] / x.iloc[0] - 1)
    c05 = pd.Series("UNKNOWN", index=dates)
    for y in range(dates.min().year, dates.max().year + 1):
        if y in jan_ret.index and pd.notna(jan_ret.loc[y]): c05.loc[(c05.index.year == y) & (c05.index.month >= 2)] = "POSITIVE" if jan_ret.loc[y] > 0 else "NEGATIVE"
    defs.update({"C03": c03, "C05": c05, "C06": c06, "C09": c09, "C10": c10, "C11": c11})
    term_year = ((year - 2017) % 4) + 1
    defs.update({
        "P01": pd.Series([f"YEAR_{x}" for x in term_year], index=dates),
        "P02": pd.Series(np.where(term_year == 4, "ELECTION", "NON_ELECTION"), index=dates),
        "P03": pd.Series(np.where(term_year == 2, "MIDTERM", "OTHER"), index=dates),
        "P04": pd.Series(np.where((term_year == 2) & (month >= 10), "MIDTERM_Q4", "OTHER"), index=dates),
        "P05": pd.Series(np.where((term_year == 4) & (month >= 5) & (month <= 10), "ELECTION_MAY_OCT", "OTHER"), index=dates),
        "P06": pd.Series(np.where((term_year == 4) & (month >= 5) & (month <= 10), "PRE_ELECTION", np.where(((term_year == 4) & (month >= 11)) | ((term_year == 1) & (month <= 4)), "POST_ELECTION", "OTHER")), index=dates),
    })
    for rid, states in defs.items(): out.append(_label_rows(dates, rid, states, "ALL", "published_calendar_or_SPY", "AVAILABLE"))
    for rid in [f"M{i:02d}" for i in range(1, 18)] + ["S03", "S04", "S08", "S11"]:
        avail = next(r[4] for r in REGISTRY_ROWS if r[0] == rid)
        out.append(_label_rows(dates, rid, pd.Series("UNKNOWN", index=dates), "ALL", "not_installed", avail))
    return out


def _market_labels(instrument: str, d: pd.DataFrame) -> List[pd.DataFrame]:
    ret = d.close.pct_change()
    rv20 = ret.rolling(20).std() * math.sqrt(252)
    sma200 = d.close.rolling(200).mean()
    tr = pd.concat([(d.high - d.low), (d.high - d.close.shift()).abs(), (d.low - d.close.shift()).abs()], axis=1).max(axis=1)
    atr = tr.rolling(14).mean()
    adx = _adx(d)
    rv_lo = rv20.shift().rolling(252, min_periods=126).quantile(1 / 3)
    rv_hi = rv20.shift().rolling(252, min_periods=126).quantile(2 / 3)
    at_q1 = atr.shift().rolling(252, min_periods=126).quantile(.25)
    at_q2 = atr.shift().rolling(252, min_periods=126).quantile(.50)
    at_q3 = atr.shift().rolling(252, min_periods=126).quantile(.75)
    raw: Dict[str, pd.Series] = {
        "S05": pd.Series(np.select([rv20 < rv_lo, rv20 > rv_hi], ["LOW", "HIGH"], default="MEDIUM"), index=d.index).where(rv20.notna() & rv_lo.notna()),
        "S06": pd.Series(np.select([(d.close > sma200) & (sma200 > sma200.shift(20)), (d.close < sma200) & (sma200 < sma200.shift(20))], ["BULLISH", "BEARISH"], default="RANGING"), index=d.index).where(sma200.shift(20).notna()),
        "S07": pd.Series(np.select([adx < 20, adx <= 25], ["BELOW_20", "20_TO_25"], default="ABOVE_25"), index=d.index).where(adx.notna()),
        "S09": pd.Series(np.select([atr < at_q1, atr < at_q2, atr < at_q3], ["Q1", "Q2", "Q3"], default="Q4"), index=d.index).where(at_q1.notna()),
        "S10": pd.Series(np.select([(d.open - d.close.shift()) > .25 * atr.shift(), (d.open - d.close.shift()) < -.25 * atr.shift()], ["GAP_UP", "GAP_DOWN"], default="NEUTRAL"), index=d.index).where(atr.shift().notna()),
    }
    if instrument == "XAUUSD":
        raw["S12"] = raw["S06"].replace({"BULLISH": "RISING", "BEARISH": "FALLING"})
        raw["S13"] = raw["S09"]
    out = []
    # Every state is shifted one complete daily bar before becoming effective.
    for rid, states in raw.items(): out.append(_label_rows(d.index, rid, states.shift(1), instrument, BAR_PATHS[instrument], "AVAILABLE"))
    return out


def build_labels(calendar_end: Optional[pd.Timestamp] = None) -> Tuple[pd.DataFrame, Dict[str, pd.DataFrame]]:
    spy = _read_spy()
    markets = {k: _read_daily_bars(k) for k in BAR_PATHS}
    start = min([spy.index.min()] + [x.index.min() for x in markets.values()])
    end = max([spy.index.max()] + [x.index.max() for x in markets.values()])
    if calendar_end is not None:
        requested = pd.Timestamp(calendar_end)
        if requested.tzinfo is not None:
            requested = requested.tz_convert("America/New_York").tz_localize(None)
        end = max(end, requested.normalize())
    rows = _calendar_labels(start, end, spy)
    # Common equity labels use only D-1 information.
    sma = spy.close.rolling(200).mean()
    peak = spy.close.cummax()
    dd = spy.close / peak - 1
    s01 = pd.Series(np.where(spy.close >= sma, "ABOVE_200", "BELOW_200"), index=spy.index).where(sma.notna()).shift(1)
    s02 = pd.Series(np.select([dd >= -.10, dd >= -.20], ["DD_0_10", "DD_10_20"], default="DD_20_PLUS"), index=spy.index).shift(1)
    rows += [_label_rows(spy.index, "S01", s01, "ALL", "data/benchmarks/SPY_2010-01-01_2026-06-01_daily.csv", "AVAILABLE"), _label_rows(spy.index, "S02", s02, "ALL", "data/benchmarks/SPY_2010-01-01_2026-06-01_daily.csv", "AVAILABLE")]
    for instrument, d in markets.items(): rows.extend(_market_labels(instrument, d))
    labels = pd.concat(rows, ignore_index=True)
    labels.to_parquet(HUB / "POINT_IN_TIME_LABELS.parquet", index=False, compression="zstd")
    return labels, markets


def _parse_ts(s: pd.Series) -> pd.Series:
    return pd.to_datetime(s, utc=True, errors="coerce")


def load_campaigns(book: Book) -> pd.DataFrame:
    p = REPO / book.trade_path
    d = pd.read_csv(p)
    if book.trade_kind == "campaigns":
        out = d.copy()
        if "exit_ts" not in out: out["exit_ts"] = out["entry_ts"]
        if "side" not in out: out["side"] = "unknown"
        if "entry_price" not in out: out["entry_price"] = np.nan
        if "exit_reasons" not in out: out["exit_reasons"] = "unknown"
        if "full_initial_sl" not in out: out["full_initial_sl"] = out["exit_reasons"].astype(str).str.contains("stop", case=False)
    else:
        pnl_col = "usd" if "usd" in d else "net_usd"
        d["pnl"] = d[pnl_col] * book.pnl_scale
        reason_col = "exit_reason" if "exit_reason" in d else None
        out = d.groupby("trade_id", sort=False).agg(entry_ts=("entry_ts", "min"), exit_ts=("exit_ts", "max"), side=("direction", "first"), entry_price=("entry_price", "first"), net_usd=("pnl", "sum"))
        if reason_col:
            reasons = d.groupby("trade_id")[reason_col].agg(lambda x: "|".join(sorted(set(map(str, x)))))
            out["exit_reasons"] = reasons
        out = out.reset_index()
        out["full_initial_sl"] = out.exit_reasons.str.contains("wide_stop|initial_sl|(?:^|\\|)stop(?:$|\\|)", case=False, regex=True)
    out["entry_ts"] = _parse_ts(out.entry_ts)
    out["exit_ts"] = _parse_ts(out.exit_ts)
    out["net_usd"] = pd.to_numeric(out.net_usd, errors="coerce") * (book.pnl_scale if book.trade_kind == "campaigns" else 1.0)
    out = out.dropna(subset=["entry_ts", "net_usd"]).copy()
    out["strategy_id"] = book.strategy_id
    out["instrument"] = book.instrument
    out["asset_class"] = book.asset_class
    out["holding_days"] = (out.exit_ts - out.entry_ts).dt.total_seconds().clip(lower=0) / 86400
    out["year"] = out.entry_ts.dt.year
    out["initial_risk_usd"] = np.nan
    return out[["strategy_id", "instrument", "asset_class", "trade_id", "entry_ts", "exit_ts", "side", "entry_price", "net_usd", "full_initial_sl", "holding_days", "year", "initial_risk_usd", "exit_reasons"]]


def passive_campaigns(markets: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    spy = _read_spy()
    ret = spy.close.pct_change().dropna()
    ts = pd.to_datetime(ret.index).tz_localize("America/New_York").tz_convert("UTC")
    return pd.DataFrame({"strategy_id": "spx500_passive", "instrument": "SPX500", "asset_class": "benchmark", "trade_id": [f"SPY_{x.date()}" for x in ts], "entry_ts": ts, "exit_ts": ts + pd.Timedelta(days=1), "side": "long", "entry_price": spy.close.shift().reindex(ret.index).to_numpy(), "net_usd": ret.to_numpy() * 100000, "full_initial_sl": False, "holding_days": 1.0, "year": ts.year, "initial_risk_usd": np.nan, "exit_reasons": "daily_mark"})


def load_exposure_days(book: Book) -> pd.DataFrame:
    """Stream existing close marks into one causal daily P/L observation."""
    p = REPO / book.equity_path
    daily_parts: List[pd.DataFrame] = []
    header = pd.read_csv(p, nrows=0).columns
    mark_col = "close_equity_usd" if "close_equity_usd" in header else "close_equity_points"
    for chunk in pd.read_csv(p, usecols=["ts", mark_col], chunksize=500_000):
        chunk["ts"] = pd.to_datetime(chunk.ts, utc=True, errors="coerce")
        chunk = chunk.dropna(subset=["ts"])
        chunk["date"] = chunk.ts.dt.tz_convert("America/New_York").dt.tz_localize(None).dt.normalize()
        daily_parts.append(chunk.sort_values("ts").groupby("date", as_index=False).tail(1))
    d = pd.concat(daily_parts, ignore_index=True).sort_values("ts").groupby("date", as_index=False).tail(1).sort_values("date")
    d["net_usd"] = pd.to_numeric(d[mark_col], errors="coerce").diff() * book.mark_scale
    d = d.dropna(subset=["net_usd"])
    ts = pd.to_datetime(d.date).dt.tz_localize("America/New_York").dt.tz_convert("UTC")
    return pd.DataFrame({"strategy_id": book.strategy_id, "instrument": book.instrument, "asset_class": book.asset_class, "trade_id": [f"{book.strategy_id}_EXPOSURE_{x.date()}" for x in ts], "entry_ts": ts, "exit_ts": ts + pd.Timedelta(days=1), "side": "marked", "entry_price": np.nan, "net_usd": d.net_usd.to_numpy(), "full_initial_sl": False, "holding_days": 1.0, "year": ts.dt.year.to_numpy(), "initial_risk_usd": np.nan, "exit_reasons": "existing_close_mark"})


def _labels_for_entries(campaigns: pd.DataFrame, labels: pd.DataFrame, output_name: str = "TRADE_REGIME_TAGS.parquet") -> pd.DataFrame:
    global_l = labels[labels.instrument_scope.eq("ALL")].copy()
    scoped_l = labels[~labels.instrument_scope.eq("ALL")].copy()
    all_parts = []
    for instrument, c in campaigns.groupby("instrument", sort=False):
        lab = pd.concat([global_l, scoped_l[scoped_l.instrument_scope.eq(instrument)]], ignore_index=True)
        for rid, lr in lab.groupby("regime_id", sort=False):
            lr = lr.sort_values("effective_timestamp")
            m = pd.merge_asof(c.sort_values("entry_ts"), lr[["effective_timestamp", "regime_state", "episode_id", "availability_status"]], left_on="entry_ts", right_on="effective_timestamp", direction="backward")
            m["regime_id"] = rid
            missing = m.effective_timestamp.isna()
            m["causal_ok"] = missing | m.effective_timestamp.le(m.entry_ts)
            m.loc[missing, ["regime_state", "episode_id", "availability_status"]] = ["UNKNOWN", "UNKNOWN", "UNKNOWN_NO_PRIOR_LABEL"]
            m.loc[~m.causal_ok, ["regime_state", "episode_id", "availability_status"]] = ["UNKNOWN", "UNKNOWN", "CAUSALITY_FAIL"]
            all_parts.append(m)
    tags = pd.concat(all_parts, ignore_index=True)
    tags.to_parquet(HUB / output_name, index=False, compression="zstd")
    return tags


def _closed_dd(values: pd.Series) -> float:
    eq = values.cumsum()
    return float((eq - eq.cummax()).min()) if len(eq) else np.nan


def build_metrics(tags: pd.DataFrame, campaigns: pd.DataFrame, attribution_view: str = "entry") -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    known = tags[tags.availability_status.eq("AVAILABLE") & ~tags.regime_state.eq("UNKNOWN")].copy()
    totals = campaigns.groupby("strategy_id").agg(total_campaigns=("trade_id", "nunique"), unconditional_net=("net_usd", "sum"), unconditional_expectancy=("net_usd", "mean"))
    rows, episodes, years, concentration = [], [], [], []
    for key, g in known.groupby(["strategy_id", "regime_id", "regime_state"], sort=False):
        sid, rid, state = key
        vals = g.sort_values("entry_ts")
        wins, losses = vals.net_usd[vals.net_usd > 0], vals.net_usd[vals.net_usd < 0]
        ep = vals.groupby("episode_id").agg(net_usd=("net_usd", "sum"), campaigns=("trade_id", "nunique"), start=("entry_ts", "min"), end=("exit_ts", "max"))
        yr = vals.groupby("year").agg(net_usd=("net_usd", "sum"), campaigns=("trade_id", "nunique"))
        for eid, x in ep.reset_index().iterrows():
            episodes.append({"attribution_view": attribution_view, "strategy_id": sid, "regime_id": rid, "regime_state": state, **x.to_dict()})
        for y, x in yr.reset_index().iterrows(): years.append({"attribution_view": attribution_view, "strategy_id": sid, "regime_id": rid, "regime_state": state, **x.to_dict()})
        dd = _closed_dd(vals.net_usd)
        total = totals.loc[sid]
        pos = ep.net_usd.clip(lower=0)
        top2 = float(pos.nlargest(2).sum() / pos.sum()) if pos.sum() > 0 else np.nan
        hhi = float(((pos / pos.sum()) ** 2).sum()) if pos.sum() > 0 else np.nan
        concentration.append({"attribution_view": attribution_view, "strategy_id": sid, "regime_id": rid, "regime_state": state, "episodes": len(ep), "top2_positive_episode_share": top2, "positive_profit_hhi": hhi})
        rows.append({
            "attribution_view": attribution_view, "strategy_id": sid, "regime_id": rid, "regime_state": state,
            "campaigns": vals.trade_id.nunique(), "unique_parent_opportunities": np.nan, "episodes": len(ep),
            "participation_rate": vals.trade_id.nunique() / total.total_campaigns, "net_usd": vals.net_usd.sum(),
            "avg_expectancy_usd": vals.net_usd.mean(), "median_expectancy_usd": vals.net_usd.median(),
            "avg_r": np.nan, "median_r": np.nan, "win_rate": (vals.net_usd > 0).mean(),
            "profit_factor": wins.sum() / abs(losses.sum()) if losses.sum() else np.nan,
            "full_stop_rate": vals.full_initial_sl.mean(), "average_win": wins.mean(), "average_loss": losses.mean(),
            "expectancy_per_opportunity": np.nan, "profit_per_exposure_day": vals.net_usd.sum() / max(1, vals.holding_days.sum()),
            "closed_equity_dd_usd": dd, "mtm_stress_dd_usd": np.nan, "ns_closed": vals.net_usd.sum() / abs(dd) if dd < 0 else np.nan,
            "pct_total_profit": vals.net_usd.sum() / total.unconditional_net if total.unconditional_net else np.nan,
            "median_initial_risk": np.nan, "median_holding_days": vals.holding_days.median(),
            "positive_episode_share": (ep.net_usd > 0).mean(), "positive_year_share": (yr.net_usd > 0).mean(),
            "expectancy_lift_usd": vals.net_usd.mean() - total.unconditional_expectancy,
            "refresh_campaigns": vals.entry_ts.ge(REFRESH).sum(), "refresh_net_usd": vals.loc[vals.entry_ts.ge(REFRESH), "net_usd"].sum(),
            "refresh_selection_conditioned": True,
        })
    return pd.DataFrame(rows), pd.DataFrame(episodes), pd.DataFrame(years), pd.DataFrame(concentration)


def _bh(p: pd.Series) -> pd.Series:
    out = pd.Series(np.nan, index=p.index)
    good = p.dropna().sort_values()
    if good.empty: return out
    m = len(good); q = (good.to_numpy() * m / np.arange(1, m + 1))[::-1]
    q = np.minimum.accumulate(q)[::-1].clip(max=1)
    out.loc[good.index] = q
    return out


def build_nulls(tags: pd.DataFrame, metrics: pd.DataFrame, iterations: int = 399) -> pd.DataFrame:
    known = tags[tags.availability_status.eq("AVAILABLE") & ~tags.regime_state.eq("UNKNOWN")].copy()
    rows = []
    eligible = metrics[(metrics.campaigns >= 20) & (metrics.episodes >= 5)]
    eligible_keys = {key: x for key, x in eligible.groupby(["strategy_id", "regime_id"])}
    for (sid, rid), g in known.groupby(["strategy_id", "regime_id"], sort=False):
        em = eligible_keys.get((sid, rid))
        if em is None or len(g) < 20:
            continue
        g = g.sort_values("entry_ts").reset_index(drop=True)
        pnl = g.net_usd.to_numpy(float)
        years = np.sort(g.year.unique())
        year_index = {y: np.flatnonzero(g.year.to_numpy() == y) for y in years}
        total_sum = np.array([pnl[ix].sum() for ix in year_index.values()])
        total_count = np.array([len(ix) for ix in year_index.values()], dtype=float)
        draws = RNG.integers(0, len(years), size=(iterations, len(years)))
        for _, m in em.iterrows():
            state = m.regime_state
            mask = g.regime_state.eq(state).to_numpy()
            count = int(mask.sum())
            if count == 0:
                continue
            obs = pnl[mask].mean() - pnl.mean()
            # FFT correlation evaluates every circular shift while preserving
            # the exact state run structure; sample the preregistered count.
            circular_sums = np.fft.ifft(np.fft.fft(pnl) * np.conj(np.fft.fft(mask.astype(float)))).real
            sampled = RNG.integers(1, len(g), size=iterations)
            null = circular_sums[sampled] / count - pnl.mean()
            p_shift = (1 + np.sum(np.abs(null) >= abs(obs))) / (1 + len(null))
            state_sum = np.array([pnl[ix][mask[ix]].sum() for ix in year_index.values()])
            state_count = np.array([mask[ix].sum() for ix in year_index.values()], dtype=float)
            b_state_sum = state_sum[draws].sum(axis=1)
            b_state_count = state_count[draws].sum(axis=1)
            b_total_sum = total_sum[draws].sum(axis=1)
            b_total_count = total_count[draws].sum(axis=1)
            valid = b_state_count > 0
            boots = b_state_sum[valid] / b_state_count[valid] - b_total_sum[valid] / b_total_count[valid]
            p_block = 2 * min((1 + np.sum(boots <= 0)) / (1 + len(boots)), (1 + np.sum(boots >= 0)) / (1 + len(boots))) if len(boots) else np.nan
            ep = g[mask].groupby("episode_id").net_usd.sum()
            state_frame = g[mask]
            loeo = [state_frame.loc[~state_frame.episode_id.eq(e), "net_usd"].mean() - g.net_usd.mean() for e in ep.index] if len(ep) > 1 else []
            rows.append({"strategy_id": sid, "regime_id": rid, "regime_state": state, "campaigns": count, "episodes": int(m.episodes), "observed_expectancy_lift": obs, "shift_p": p_shift, "year_block_p": min(1.0, p_block) if pd.notna(p_block) else np.nan, "bootstrap_ci_low": np.quantile(boots, .025) if len(boots) else np.nan, "bootstrap_ci_high": np.quantile(boots, .975) if len(boots) else np.nan, "loeo_min_lift": np.nanmin(loeo) if loeo else np.nan, "iterations": iterations})
    out = pd.DataFrame(rows)
    if not out.empty:
        out["shift_q_bh"] = _bh(out.shift_p)
        out["year_block_q_bh"] = _bh(out.year_block_p)
        out["evidence_class"] = np.select([out.episodes < 5, out.episodes < 10], ["Insufficient", "Exploratory"], default="Assessable")
    return out


def build_passive(tags: pd.DataFrame, markets: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    rows = []
    base = tags.drop_duplicates(["strategy_id", "trade_id"])
    for _, x in base.iterrows():
        inst = x.instrument
        d = _read_spy() if inst == "SPX500" else markets.get(inst)
        if d is None: continue
        a, b = x.entry_ts.tz_convert("America/New_York").tz_localize(None).normalize(), x.exit_ts.tz_convert("America/New_York").tz_localize(None).normalize()
        before = d.loc[d.index <= a, "close"]
        after = d.loc[d.index <= b, "close"]
        if before.empty or after.empty: continue
        r = after.iloc[-1] / before.iloc[-1] - 1
        if str(x.side).lower().startswith("short"): r = -r
        rows.append({"strategy_id": x.strategy_id, "trade_id": x.trade_id, "passive_underlying_return": r, "passive_100k_pnl": r * 100000, "benchmark_assumption": "entry-direction exposure; prior daily close to exit-date close; no financing/roll"})
    returns = pd.DataFrame(rows)
    if returns.empty: return returns
    raw = tags.loc[tags.availability_status.eq("AVAILABLE"), ["strategy_id", "regime_id", "regime_state", "trade_id", "net_usd"]].merge(returns, on=["strategy_id", "trade_id"], how="inner")
    return raw.groupby(["strategy_id", "regime_id", "regime_state", "benchmark_assumption"], as_index=False).agg(campaigns=("trade_id", "nunique"), strategy_net_usd=("net_usd", "sum"), passive_mean_return=("passive_underlying_return", "mean"), passive_100k_pnl=("passive_100k_pnl", "sum"))


def build_fingerprints(metrics: pd.DataFrame) -> pd.DataFrame:
    f = metrics.copy()
    scale = f.groupby("strategy_id").avg_expectancy_usd.transform(lambda x: max(1.0, x.abs().median()))
    f["standardized_expectancy_lift"] = f.expectancy_lift_usd / scale
    return f[["strategy_id", "regime_id", "regime_state", "campaigns", "episodes", "standardized_expectancy_lift", "pct_total_profit"]]


def build_baskets(tags: pd.DataFrame) -> pd.DataFrame:
    definitions = {
        "H6_VWAP": ["nas100_clean_break", "nas100_v2b_s111", "xau_h1p75_vwap"],
        "Gold_JPY": ["xau_h1p75_ema400", "usdjpy_monday_or"],
        "Gold_GBP": ["xau_h1p75_ema400", "gbpusd_retest_cap3"],
        "H8": ["xau_h1p75_ema400", "xau_daily_p75"],
    }
    rows = []
    for basket, members in definitions.items():
        g = tags[tags.strategy_id.isin(members) & tags.availability_status.eq("AVAILABLE")]
        for key, x in g.groupby(["regime_id", "regime_state"]):
            rows.append({"basket": basket, "members": "|".join(members), "weighting": "existing native units; diagnostic only", "regime_id": key[0], "regime_state": key[1], "campaigns": x.trade_id.nunique(), "net_usd": x.net_usd.sum(), "positive_member_share": (x.groupby("strategy_id").net_usd.sum() > 0).mean(), "members_present": x.strategy_id.nunique()})
    return pd.DataFrame(rows)


def _write_charts(metrics: pd.DataFrame, fingerprints: pd.DataFrame, concentration: pd.DataFrame) -> None:
    CHARTS.mkdir(parents=True, exist_ok=True)
    top_states = metrics.groupby(["regime_id", "regime_state"]).campaigns.sum().nlargest(24).index
    p = fingerprints.set_index(["regime_id", "regime_state"])
    p = p[p.index.isin(top_states)].reset_index().pivot_table(index="strategy_id", columns=["regime_id", "regime_state"], values="standardized_expectancy_lift")
    if not p.empty:
        fig, ax = plt.subplots(figsize=(18, 8)); im = ax.imshow(p.fillna(0), aspect="auto", cmap="RdYlGn", vmin=-2, vmax=2)
        ax.set_yticks(range(len(p))); ax.set_yticklabels(p.index, fontsize=7)
        ax.set_xticks(range(len(p.columns))); ax.set_xticklabels([f"{a}:{b}" for a, b in p.columns], rotation=75, ha="right", fontsize=6)
        ax.set_title("Regime Atlas: standardized entry-expectancy lift (high-support states)"); fig.colorbar(im, ax=ax, label="lift / strategy median absolute expectancy")
        fig.tight_layout(); fig.savefig(CHARTS / "strategy_regime_heatmap.png", dpi=180); plt.close(fig)
    gold = metrics[metrics.attribution_view.eq("entry") & metrics.strategy_id.str.startswith("xau_") & metrics.regime_id.isin(["S01", "S02", "S05", "S06", "S07", "S09", "S12", "S13"])]
    if not gold.empty:
        q = gold.pivot_table(index="strategy_id", columns=["regime_id", "regime_state"], values="pct_total_profit")
        fig, ax = plt.subplots(figsize=(16, 5)); im = ax.imshow(q.fillna(0), aspect="auto", cmap="BrBG", vmin=-1, vmax=1)
        ax.set_yticks(range(len(q))); ax.set_yticklabels(q.index); ax.set_xticks(range(len(q.columns))); ax.set_xticklabels([f"{a}:{b}" for a, b in q.columns], rotation=75, ha="right", fontsize=7)
        ax.set_title("Gold books: share of lifetime profit by causal entry state"); fig.colorbar(im, ax=ax); fig.tight_layout(); fig.savefig(CHARTS / "gold_regime_profit_share.png", dpi=180); plt.close(fig)
    c = concentration[concentration.attribution_view.eq("entry")].sort_values("top2_positive_episode_share", ascending=False).head(30)
    if not c.empty:
        fig, ax = plt.subplots(figsize=(10, 8)); ax.barh(range(len(c)), c.top2_positive_episode_share); ax.set_yticks(range(len(c))); ax.set_yticklabels(c.strategy_id + " | " + c.regime_id + ":" + c.regime_state, fontsize=7); ax.invert_yaxis(); ax.set_xlim(0, 1); ax.set_title("Top-two profitable episode concentration"); fig.tight_layout(); fig.savefig(CHARTS / "episode_concentration.png", dpi=180); plt.close(fig)


def _manifest() -> pd.DataFrame:
    rows = []
    for b in BOOKS:
        for role, rel in [("trades", b.trade_path), ("equity", b.equity_path)]:
            if not rel: continue
            p = REPO / rel
            rows.append({"strategy_id": b.strategy_id, "instrument": b.instrument, "role": role, "path": rel, "exists": p.exists(), "sha256": _sha(p) if p.exists() else "", "status": b.status, "note": b.note})
    for inst, rel in BAR_PATHS.items():
        p = REPO / rel; rows.append({"strategy_id": "", "instrument": inst, "role": "market_labels", "path": rel, "exists": p.exists(), "sha256": _sha(p) if p.exists() else "", "status": "frozen_local", "note": "resampled to daily; D-1 shift"})
    return pd.DataFrame(rows)


def _summarize(metrics: pd.DataFrame, nulls: pd.DataFrame, concentration: pd.DataFrame, campaigns: pd.DataFrame) -> Tuple[pd.DataFrame, str]:
    findings = []
    if not nulls.empty:
        sig = nulls[(nulls.shift_q_bh <= .10) & (nulls.year_block_q_bh <= .10) & (nulls.episodes >= 10)].sort_values("observed_expectancy_lift", ascending=False)
        for _, x in sig.head(20).iterrows(): findings.append({"finding_type": "BH_SUPPORTED_DIAGNOSTIC", "strategy_id": x.strategy_id, "regime_id": x.regime_id, "regime_state": x.regime_state, "value": x.observed_expectancy_lift, "evidence": f"episodes={int(x.episodes)} shift_q={x.shift_q_bh:.3f} year_q={x.year_block_q_bh:.3f}", "stance": "diagnostic only; no gate"})
        leads = nulls[(nulls.shift_p <= .01) & (nulls.year_block_p <= .05) & (nulls.episodes >= 10) & ~((nulls.shift_q_bh <= .10) & (nulls.year_block_q_bh <= .10))].copy()
        leads["rank_abs"] = leads.observed_expectancy_lift.abs()
        for _, x in leads.sort_values("rank_abs", ascending=False).head(12).iterrows(): findings.append({"finding_type": "RAW_LEAD_NOT_FDR", "strategy_id": x.strategy_id, "regime_id": x.regime_id, "regime_state": x.regime_state, "value": x.observed_expectancy_lift, "evidence": f"episodes={int(x.episodes)} raw shift_p={x.shift_p:.4f} year_p={x.year_block_p:.4f}; shift_q={x.shift_q_bh:.3f} year_q={x.year_block_q_bh:.3f}", "stance": "exploratory; no gate"})
    for _, x in concentration[(concentration.episodes >= 5) & (concentration.top2_positive_episode_share >= .75)].sort_values("top2_positive_episode_share", ascending=False).head(20).iterrows(): findings.append({"finding_type": "EPISODE_CONCENTRATION", "strategy_id": x.strategy_id, "regime_id": x.regime_id, "regime_state": x.regime_state, "value": x.top2_positive_episode_share, "evidence": f"top two episodes produce {x.top2_positive_episode_share:.1%} of positive profit", "stance": "fragile/exploratory"})
    f = pd.DataFrame(findings, columns=["finding_type", "strategy_id", "regime_id", "regime_state", "value", "evidence", "stance"])
    totals = campaigns.groupby("strategy_id").agg(campaigns=("trade_id", "nunique"), net_usd=("net_usd", "sum"), start=("entry_ts", "min"), end=("exit_ts", "max"))
    supported = 0 if nulls.empty else int(((nulls.shift_q_bh <= .10) & (nulls.year_block_q_bh <= .10) & (nulls.episodes >= 10)).sum())
    ema = campaigns[campaigns.strategy_id.eq("xau_h1p75_ema400")].groupby("year").net_usd.sum()
    ema_pos = ema.clip(lower=0)
    ema_top2 = ema_pos.nlargest(2).sum() / ema_pos.sum() if ema_pos.sum() else np.nan
    text = f"Pilot loaded {len(totals)} books and {len(campaigns):,} campaigns. {supported} strategy-state findings pass both BH-adjusted shift and year-block diagnostics at q<=0.10; all remain diagnostic. EMA400 is positive in {(ema > 0).sum()}/{len(ema)} calendar years and its top two positive years contribute {ema_top2:.1%} of positive-year profit, so the annual view is broader than a two-year-only story. Macro M01-M17, VIX, breadth and cross-asset stress are UNKNOWN because point-in-time source/vintage data are not installed."
    return f, text


def _write_reports(metrics: pd.DataFrame, nulls: pd.DataFrame, findings: pd.DataFrame, campaigns: pd.DataFrame, summary_text: str) -> None:
    totals = campaigns.groupby(["asset_class", "strategy_id"]).agg(campaigns=("trade_id", "nunique"), net_usd=("net_usd", "sum"), start=("entry_ts", "min"), end=("exit_ts", "max")).reset_index()
    supported = nulls[(nulls.get("shift_q_bh", pd.Series(dtype=float)) <= .10) & (nulls.get("year_block_q_bh", pd.Series(dtype=float)) <= .10)] if not nulls.empty else nulls
    md = ["# Regime Atlas - priority pilot", "", "Research only. Completed artifacts only; no Engine replay, optimization, regime gate, sizing, demo, daemon, account or funding change.", "", "## Executive read", "", summary_text, "", "## Book coverage", "", totals.to_markdown(index=False), "", "## Causality contract", "", "- Every market-state feature is calculated from a completed daily bar and shifted one session before use.", "- Every attached label satisfies `effective_timestamp <= entry_timestamp`; missing history becomes `UNKNOWN`.", "- Calendar and political labels are formula/calendar-known. Revised macro series are not inferred from final history.", "- Entry attribution uses complete campaign outcomes. Exposure attribution uses changes in existing daily close marks, without reconstructing trades.", "- Native dollar results and passive percentage returns remain separate. R-normalized fields remain unavailable where the banked tape does not preserve initial risk.", "", "## Supported diagnostics", ""]
    md.append(supported.head(30).to_markdown(index=False) if not supported.empty else "No comparison passes both BH-adjusted shift and year-block q<=0.10 with the frozen episode requirements.")
    md += ["", "## Exposure view", "", "Exposure attribution is present in `REGIME_METRICS.csv` using changes in the existing daily close marks. It is not an intraday stress reconstruction, and regime-specific MTM stress DD remains unavailable.", "", "## Data limits", "", "See `DATA_GAPS.csv`. Macro findings requested in the objective, including inflation and real-yield attribution for gold, cannot be stated honestly until ALFRED/release-vintage inputs are installed.", "", "## Stance", "", "This atlas is attribution infrastructure, not a trading-rule search. Any gate requires a separate preregistered Engine experiment and prospective validation."]
    (HUB / "SUMMARY.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    html_table = totals.to_html(index=False, float_format=lambda x: f"{x:,.2f}")
    finding_table = findings.head(25).to_html(index=False, float_format=lambda x: f"{x:,.4f}") if not findings.empty else "<p>No dual-BH-supported finding.</p>"
    html = f"<html><body><h1>Potions Regime Atlas: priority pilot</h1><p>{summary_text}</p><h2>Coverage</h2>{html_table}<h2>Highest-signal diagnostics and concentration warnings</h2>{finding_table}<h2>Hard limits</h2><p>M01-M17, VIX, breadth and cross-asset stress remain UNKNOWN pending point-in-time sources. No live or strategy changes were made.</p><p>Hub: live/state/regime_atlas/</p></body></html>"
    text = summary_text + "\n\n" + totals.to_string(index=False) + "\n\nHub: live/state/regime_atlas/\nNo live/demo/funding changes."
    (HUB / "EMAIL.html").write_text(html, encoding="utf-8")
    (HUB / "EMAIL.txt").write_text(text, encoding="utf-8")
    for asset, group in totals.groupby("asset_class"):
        stage = HUB / f"EMAIL_{asset}.txt"
        stage.write_text(f"Regime Atlas {asset} stage complete\n\n" + group.to_string(index=False) + "\n\nDiagnostic only; see consolidated hub.\n", encoding="utf-8")


def run(email: bool = False, iterations: int = 399) -> None:
    freeze_registry(); _progress("registry frozen before conditional outcome calculation")
    manifest = _manifest(); manifest.to_csv(HUB / "DATA_SOURCE_MANIFEST.csv", index=False)
    missing = manifest[~manifest.exists]
    if not missing.empty: raise FileNotFoundError("Missing frozen sources:\n" + missing.path.to_string(index=False))
    strategy_campaigns = pd.concat([load_campaigns(b) for b in BOOKS], ignore_index=True)
    labels, markets = build_labels(calendar_end=strategy_campaigns.entry_ts.max()); _progress(f"point-in-time labels built: {len(labels):,}")
    campaigns = pd.concat([strategy_campaigns, passive_campaigns(markets)], ignore_index=True)
    tags = _labels_for_entries(campaigns, labels); _progress(f"campaigns tagged: {len(campaigns):,}; tag rows: {len(tags):,}")
    metrics, episodes, years, concentration = build_metrics(tags, campaigns, "entry")
    annual_rows = []
    for sid, g in campaigns.groupby("strategy_id"):
        annual = g.groupby("year").net_usd.sum()
        pos = annual.clip(lower=0)
        annual_rows.append({"attribution_view": "entry", "strategy_id": sid, "regime_id": "ALL", "regime_state": "ALL", "episodes": len(annual), "top2_positive_episode_share": pos.nlargest(2).sum() / pos.sum() if pos.sum() else np.nan, "positive_profit_hhi": ((pos / pos.sum()) ** 2).sum() if pos.sum() else np.nan})
    concentration = pd.concat([concentration, pd.DataFrame(annual_rows)], ignore_index=True)
    exposure_cache = HUB / "EXPOSURE_DAYS.parquet"
    if exposure_cache.exists():
        exposure_days = pd.read_parquet(exposure_cache)
    else:
        exposure_days = pd.concat([load_exposure_days(b) for b in BOOKS] + [passive_campaigns(markets)], ignore_index=True)
        exposure_days.to_parquet(exposure_cache, index=False, compression="zstd")
    exposure_tags = _labels_for_entries(exposure_days, labels, "EXPOSURE_REGIME_TAGS.parquet")
    exposure_metrics, exposure_episodes, exposure_years, _exposure_concentration = build_metrics(exposure_tags, exposure_days, "exposure")
    metrics = pd.concat([metrics, exposure_metrics], ignore_index=True)
    episodes = pd.concat([episodes, exposure_episodes], ignore_index=True)
    years = pd.concat([years, exposure_years], ignore_index=True)
    metrics.to_csv(HUB / "REGIME_METRICS.csv", index=False); episodes.to_csv(HUB / "EPISODE_METRICS.csv", index=False); years.to_csv(HUB / "YEAR_BLOCK_RESULTS.csv", index=False); concentration.to_csv(HUB / "REGIME_CONCENTRATION.csv", index=False)
    nulls = build_nulls(tags, metrics[metrics.attribution_view.eq("entry")], iterations=iterations); nulls.to_csv(HUB / "REGIME_NULLS_FDR.csv", index=False); _progress(f"null/FDR comparisons complete: {len(nulls):,}")
    passive = build_passive(tags, markets); passive.to_csv(HUB / "PASSIVE_COMPARISON.csv", index=False)
    pd.DataFrame([{"strategy_id": b.strategy_id, "availability_status": "UNAVAILABLE", "reason": "banked campaign tape does not preserve per-campaign initial risk; no R is manufactured"} for b in BOOKS]).to_csv(HUB / "CONSTANT_R_ATTRIBUTION.csv", index=False)
    fp = build_fingerprints(metrics[metrics.attribution_view.eq("entry")]); fp.to_csv(HUB / "STRATEGY_FINGERPRINTS.csv", index=False)
    build_baskets(tags).to_csv(HUB / "BASKET_REGIME_METRICS.csv", index=False)
    gaps = pd.DataFrame([
        {"gap": "M01-M17 macro states", "severity": "blocking", "reason": "No local ALFRED/release-vintage dataset; final revised history prohibited", "next_step": "Install official observations with publication/effective timestamps"},
        {"gap": "S03/S04 VIX", "severity": "material", "reason": "No frozen local VIX daily source", "next_step": "Add licensed/official historical VIX daily closes"},
        {"gap": "S08 breadth", "severity": "material", "reason": "No point-in-time breadth constituent tape", "next_step": "Add frozen constituent-history breadth series"},
        {"gap": "S11 cross-asset stress", "severity": "material", "reason": "Rates/USD/oil point-in-time sources not installed", "next_step": "Install frozen daily source bundle and preregister composite"},
        {"gap": "R-normalized attribution", "severity": "material", "reason": "Most banked unit tapes omit initial stop/risk", "next_step": "Persist initial risk in future campaign schema; do not infer from realized loss"},
        {"gap": "Exposure-regime intraday MTM", "severity": "partial", "reason": "Daily close marks support exposure P/L but not within-day regime stress attribution", "next_step": "Persist position-level timestamped marks; do not manufacture stress from closes"},
        {"gap": "Gold-silver and S3 basket fingerprints", "severity": "partial", "reason": "Pilot source map excludes XAGUSD and S3 component attribution", "next_step": "Add during certified-universe extension without changing weights"},
    ]); gaps.to_csv(HUB / "DATA_GAPS.csv", index=False)
    findings, summary_text = _summarize(metrics, nulls, concentration, campaigns); findings.to_csv(HUB / "FINDINGS.csv", index=False)
    _write_charts(metrics, fp, concentration); _write_reports(metrics, nulls, findings, campaigns, summary_text)
    run_meta = {"completed_at": datetime.now(timezone.utc).isoformat(), "dsr_trial_id": DSR_ID, "run_id": RUN_ID, "books": len(campaigns.strategy_id.unique()), "campaigns": len(campaigns), "exposure_days": len(exposure_days), "labels": len(labels), "tag_rows": len(tags), "comparisons": len(nulls), "minute_engine_reruns": 0, "live_changes": 0, "registry_sha256": _sha(HUB / "REGIME_REGISTRY.csv")}
    (HUB / "RUN_COMPLETE.json").write_text(json.dumps(run_meta, indent=2) + "\n", encoding="utf-8")
    complete_run(RUN_ID, trades=len(campaigns), replay_start=str(campaigns.entry_ts.min()), replay_end=str(campaigns.exit_ts.max()), hub_path=HUB, notes=summary_text, meta=run_meta)
    if email:
        send_email(subject="potions: Regime Atlas priority pilot complete", body=(HUB / "EMAIL.txt").read_text(), html=(HUB / "EMAIL.html").read_text())
    _progress("Regime Atlas priority pilot complete")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--freeze-only", action="store_true")
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--iterations", type=int, default=399)
    args = ap.parse_args()
    if args.freeze_only:
        freeze_registry(); print(HUB / "REGIME_REGISTRY.csv"); return
    try:
        run(email=args.email, iterations=args.iterations)
    except Exception as exc:
        fail_run(RUN_ID, notes=f"Regime Atlas failed: {exc}")
        raise


if __name__ == "__main__":
    main()
