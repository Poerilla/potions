"""Causal Pass-1 entry-pattern detectors on completed OHLCV bars.

Every event is stamped on the confirming completed bar. Swing-based events
use k=2 confirmation. Volume tools emit no event when volume is missing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd

from ..hp_catalog.compute import (
    atr,
    ema,
    fisher_transform,
    kama,
    rsi,
    sma,
    supertrend,
)
from .p75 import P75Book

PASS1_PATTERNS = [
    "ema_pullback",
    "supertrend_flip",
    "donchian_breakout",
    "rsi_reclaim",
    "rsi2_reversion",
    "stoch_reclaim",
    "willr_reclaim",
    "macd_cross",
    "roc_zero",
    "cci_reclaim",
    "nr7_breakout",
    "inside_bar_breakout",
    "bb_squeeze",
    "ttm_squeeze",
    "bb_rejection",
    "zscore_reversal",
    "ibs_reversion",
    "vwap_reclaim",
    "obv_confirm",
    "mfi_reclaim",
    "cmf_cross",
    "pin_bar",
    "hammer_star",
    "engulfing",
    "morning_evening_star",
    "marubozu",
    "three_soldiers_crows",
    "outside_bar_continuation",
    "failed_breakout",
    "liquidity_sweep",
    "spring_upthrust",
    "one_two_three",
    "bos",
    "flag_pennant",
    "rectangle_breakout",
    "mss",
    "fvg_retest",
    "ob_retest",
    "ote_retest",
    "nested_p75",
    "boundary_reclaim",
    "opening_range_breakout",
    "double_top_bottom",
    "head_shoulders",
    "triangle_breakout",
    "fib_retrace",
    "prior_day_reclaim",
    "kama_flip",
    "fisher_turn",
]


@dataclass
class PatternEvent:
    pattern_id: str
    side: str  # long | short
    stop: float
    retest: float
    trigger: float
    order_hint: str  # market | limit | stop


def _cross_up(x: pd.Series, level: float) -> pd.Series:
    return (x > level) & (x.shift(1) <= level)


def _cross_dn(x: pd.Series, level: float) -> pd.Series:
    return (x < level) & (x.shift(1) >= level)


def confirmed_swings_fast(high: np.ndarray, low: np.ndarray, k: int = 2):
    """Stamp a swing at i+k once the k-bar right window has completed."""
    high = np.asarray(high, dtype=float)
    low = np.asarray(low, dtype=float)
    n = len(high)
    sh = np.full(n, np.nan)
    sl = np.full(n, np.nan)
    if n <= 2 * k:
        return sh, sl
    win = 2 * k + 1
    roll_max = pd.Series(high).rolling(win, min_periods=win).max().to_numpy()
    roll_min = pd.Series(low).rolling(win, min_periods=win).min().to_numpy()
    centres = np.arange(k, n - k)
    stamp = centres + k
    hi = high[centres]
    lo = low[centres]
    sh_hit = np.isfinite(hi) & (hi >= roll_max[stamp])
    sl_hit = np.isfinite(lo) & (lo <= roll_min[stamp])
    sh[stamp[sh_hit]] = hi[sh_hit]
    sl[stamp[sl_hit]] = lo[sl_hit]
    return sh, sl


def _session_vwap(df: pd.DataFrame) -> pd.Series:
    tp = (df["high"] + df["low"] + df["close"]) / 3.0
    vol = df["volume"].fillna(0.0)
    day = df.index.tz_convert("America/New_York").normalize()
    pv = (tp * vol).groupby(day).cumsum()
    vv = vol.groupby(day).cumsum().replace(0.0, np.nan)
    return pv / vv


def _as_bool(sig, n: int) -> np.ndarray:
    if isinstance(sig, np.ndarray) and sig.dtype == bool and sig.shape == (n,):
        return sig
    return np.asarray(pd.Series(sig).fillna(False), dtype=bool)


def _as_float(values, n: int) -> np.ndarray:
    if isinstance(values, np.ndarray) and values.shape == (n,) and np.issubdtype(values.dtype, np.floating):
        return values
    if isinstance(values, pd.Series):
        arr = values.to_numpy(dtype=float, copy=False)
        if arr.shape == (n,):
            return arr
    return np.asarray(values, dtype=float)


def detect_pass1_events(
    df: pd.DataFrame,
    *,
    metal: bool = True,
    sink: Optional[Callable[[str, Dict[str, np.ndarray]], None]] = None,
    progress: Optional[Callable[[str], None]] = None,
) -> Dict[str, Dict[str, np.ndarray]]:
    """Return per-pattern arrays aligned to ``df`` rows.

    Keys: long, short, long_stop, short_stop, long_retest, short_retest,
    long_trigger, short_trigger.

    If ``sink`` is provided, each packed pattern is handed off immediately so a
    full 1-minute tape does not keep every stop array resident.
    """
    o = df["open"].to_numpy(float)
    h = df["high"].to_numpy(float)
    l = df["low"].to_numpy(float)
    c = df["close"].to_numpy(float)
    v = df["volume"].fillna(0.0).to_numpy(float) if "volume" in df.columns else np.zeros(len(df))
    n = len(df)
    idx = df.index
    close = df["close"]
    high = df["high"]
    low = df["low"]
    open_ = df["open"]
    vol = df["volume"].fillna(0.0) if "volume" in df.columns else pd.Series(0.0, index=idx)

    atr14 = atr(high, low, close, 14).to_numpy(float)
    ema20 = ema(close, 20)
    ema50 = ema(close, 50)
    sma20 = sma(close, 20)
    rsi14 = rsi(close, 14)
    rsi2 = rsi(close, 2)
    st, st_dir = supertrend(high, low, close, 10, 3.0)
    kama10 = kama(close, 10)
    fisher = fisher_transform(high, low, 10)

    ll14 = low.rolling(14, min_periods=14).min()
    hh14 = high.rolling(14, min_periods=14).max()
    stoch_k = 100.0 * (close - ll14) / (hh14 - ll14).replace(0.0, np.nan)
    willr = -100.0 * (hh14 - close) / (hh14 - ll14).replace(0.0, np.nan)
    macd = ema(close, 12) - ema(close, 26)
    macd_sig = ema(macd, 9)
    roc = 100.0 * (close / close.shift(10) - 1.0)
    tp = (high + low + close) / 3.0
    tp_sma = sma(tp, 20)
    mad = (tp - tp_sma).abs().rolling(20, min_periods=20).mean()
    cci = (tp - tp_sma) / (0.015 * mad.replace(0.0, np.nan))
    bb_mid = sma20
    bb_sd = close.rolling(20, min_periods=20).std(ddof=0)
    bb_up = bb_mid + 2.0 * bb_sd
    bb_dn = bb_mid - 2.0 * bb_sd
    zscore = (close - bb_mid) / bb_sd.replace(0.0, np.nan)
    ibs = (close - low) / (high - low).replace(0.0, np.nan)
    kel_mid = ema(close, 20)
    kel_atr = atr(high, low, close, 10)
    kel_up = kel_mid + 2.0 * kel_atr
    kel_dn = kel_mid - 2.0 * kel_atr
    ttm = (bb_up < kel_up) & (bb_dn > kel_dn)
    bb_bw = (bb_up - bb_dn) / bb_mid.replace(0.0, np.nan)
    bb_squeeze = bb_bw <= bb_bw.rolling(100, min_periods=50).min()
    don_hh = high.rolling(20, min_periods=20).max().shift(1)
    don_ll = low.rolling(20, min_periods=20).min().shift(1)
    nr7 = (high - low) == (high - low).rolling(7, min_periods=7).min()
    inside = (high < high.shift(1)) & (low > low.shift(1))
    outside = (high > high.shift(1)) & (low < low.shift(1))
    vwap = _session_vwap(df)
    vol_ok = vol.groupby(idx.tz_convert("America/New_York").normalize()).transform("sum") > 0
    direction = np.sign(close.diff().fillna(0.0))
    obv = (direction * vol).cumsum()
    mfi_tp = tp
    raw_mf = mfi_tp * vol
    pos_mf = raw_mf.where(mfi_tp > mfi_tp.shift(1), 0.0).rolling(14, min_periods=14).sum()
    neg_mf = raw_mf.where(mfi_tp < mfi_tp.shift(1), 0.0).rolling(14, min_periods=14).sum()
    mfi = 100.0 - (100.0 / (1.0 + pos_mf / neg_mf.replace(0.0, np.nan)))
    clv = ((close - low) - (high - close)) / (high - low).replace(0.0, np.nan)
    cmf = (clv * vol).rolling(20, min_periods=20).sum() / vol.rolling(20, min_periods=20).sum().replace(0.0, np.nan)

    body = (close - open_).abs()
    rng = (high - low).replace(0.0, np.nan)
    upper = high - np.maximum(open_, close)
    lower = np.minimum(open_, close) - low
    pin_bull = lower >= (2.0 / 3.0) * rng
    pin_bear = upper >= (2.0 / 3.0) * rng
    hammer = (lower >= 2.0 * body) & (upper <= 0.3 * rng) & (close.shift(5) > close)
    star = (upper >= 2.0 * body) & (lower <= 0.3 * rng) & (close.shift(5) < close)
    engulf_bull = (close.shift(1) < open_.shift(1)) & (close > open_) & (close >= open_.shift(1)) & (open_ <= close.shift(1))
    engulf_bear = (close.shift(1) > open_.shift(1)) & (close < open_) & (close <= open_.shift(1)) & (open_ >= close.shift(1))
    morning = (close.shift(2) < open_.shift(2)) & (body.shift(1) <= 0.3 * rng.shift(1)) & (close > open_) & (close > (open_.shift(2) + close.shift(2)) / 2.0)
    evening = (close.shift(2) > open_.shift(2)) & (body.shift(1) <= 0.3 * rng.shift(1)) & (close < open_) & (close < (open_.shift(2) + close.shift(2)) / 2.0)
    maru_bull = ((close - open_) / rng >= 0.95)
    maru_bear = ((open_ - close) / rng >= 0.95)
    soldiers = (close > open_) & (close.shift(1) > open_.shift(1)) & (close.shift(2) > open_.shift(2)) & (close > close.shift(1)) & (close.shift(1) > close.shift(2))
    crows = (close < open_) & (close.shift(1) < open_.shift(1)) & (close.shift(2) < open_.shift(2)) & (close < close.shift(1)) & (close.shift(1) < close.shift(2))

    sh, sl = confirmed_swings_fast(h, l, 2)
    last_sh = pd.Series(sh, index=idx).ffill()
    last_sl = pd.Series(sl, index=idx).ffill()
    sweep_high = (high > last_sh.shift(1)) & (close < last_sh.shift(1))
    sweep_low = (low < last_sl.shift(1)) & (close > last_sl.shift(1))
    bos_up = (close > last_sh.shift(1)) & (close.shift(1) <= last_sh.shift(1))
    bos_dn = (close < last_sl.shift(1)) & (close.shift(1) >= last_sl.shift(1))
    hh = last_sh > last_sh.shift(1)
    hl = last_sl > last_sl.shift(1)
    lh = last_sh < last_sh.shift(1)
    ll_s = last_sl < last_sl.shift(1)
    choch_up = (lh & ll_s) & (close > last_sh)
    choch_dn = (hh & hl) & (close < last_sl)
    displacement = (body >= 1.5 * pd.Series(atr14, index=idx)) & ((body / rng) >= 0.7)
    mss_up = choch_up & displacement & ~(choch_up.shift(1).fillna(False) & displacement.shift(1).fillna(False))
    mss_dn = choch_dn & displacement & ~(choch_dn.shift(1).fillna(False) & displacement.shift(1).fillna(False))
    failed_up = (high > high.rolling(20).max().shift(1)) & (close < high.rolling(20).max().shift(1))
    failed_dn = (low < low.rolling(20).min().shift(1)) & (close > low.rolling(20).min().shift(1))
    range20 = high.rolling(20).max() - low.rolling(20).min()
    spring = failed_dn & (range20 < 4.0 * pd.Series(atr14, index=idx))
    upthrust = failed_up & (range20 < 4.0 * pd.Series(atr14, index=idx))
    fvg_bull = low > high.shift(2)
    fvg_bear = high < low.shift(2)
    fvg_bull_low = pd.Series(np.where(fvg_bull, high.shift(2), np.nan), index=idx).ffill()
    fvg_bull_high = pd.Series(np.where(fvg_bull, low, np.nan), index=idx).ffill()
    fvg_bear_low = pd.Series(np.where(fvg_bear, high, np.nan), index=idx).ffill()
    fvg_bear_high = pd.Series(np.where(fvg_bear, low.shift(2), np.nan), index=idx).ffill()
    bull_ob = (close.shift(1) < open_.shift(1)) & displacement & (close > open_) & bos_up
    bear_ob = (close.shift(1) > open_.shift(1)) & displacement & (close < open_) & bos_dn
    ob_bull_high = pd.Series(np.where(bull_ob, high.shift(1), np.nan), index=idx).ffill()
    ob_bull_low = pd.Series(np.where(bull_ob, low.shift(1), np.nan), index=idx).ffill()
    ob_bear_high = pd.Series(np.where(bear_ob, high.shift(1), np.nan), index=idx).ffill()
    ob_bear_low = pd.Series(np.where(bear_ob, low.shift(1), np.nan), index=idx).ffill()
    dealing_hi = last_sh
    dealing_lo = last_sl
    rng_sw = (dealing_hi - dealing_lo).replace(0.0, np.nan)
    ote_long = (close <= dealing_hi - 0.618 * rng_sw) & (close >= dealing_hi - 0.786 * rng_sw)
    ote_short = (close >= dealing_lo + 0.618 * rng_sw) & (close <= dealing_lo + 0.786 * rng_sw)
    fib_long = (low <= dealing_lo + 0.382 * rng_sw) & (close > dealing_lo + 0.382 * rng_sw) & (close > open_)
    fib_short = (high >= dealing_hi - 0.382 * rng_sw) & (close < dealing_hi - 0.382 * rng_sw) & (close < open_)
    # freeze 61.8 reclaim as the pass-1 fib event
    fib_long = (low <= (dealing_hi - 0.618 * rng_sw)) & (close > (dealing_hi - 0.618 * rng_sw))
    fib_short = (high >= (dealing_lo + 0.618 * rng_sw)) & (close < (dealing_lo + 0.618 * rng_sw))

    prior_day_high = high.groupby(idx.tz_convert("America/New_York").normalize()).transform("max").shift(1)
    # rebuild prior day high/low causally
    day = pd.Series(idx.tz_convert("America/New_York").normalize(), index=idx)
    daily = df.groupby(day).agg(dh=("high", "max"), dl=("low", "min"))
    prior_dh = day.map(daily["dh"].shift(1))
    prior_dl = day.map(daily["dl"].shift(1))
    pd_reclaim_long = (low < prior_dl) & (close > prior_dl)
    pd_reclaim_short = (high > prior_dh) & (close < prior_dh)

    # Nested M1/M5 P75
    p75 = P75Book()
    nested_long = np.zeros(n, dtype=bool)
    nested_short = np.zeros(n, dtype=bool)
    nested_lo = np.full(n, np.nan)
    nested_hi = np.full(n, np.nan)
    prev_long_bo = False
    prev_short_bo = False
    for i in range(n):
        feat = p75.update(h[i], l[i], c[i])
        nested_lo[i] = feat["rng_lo"] if feat["rng_lo"] is not None else np.nan
        nested_hi[i] = feat["rng_hi"] if feat["rng_hi"] is not None else np.nan
        cur_long = bool(feat["long_bo"])
        cur_short = bool(feat["short_bo"])
        nested_long[i] = cur_long and not prev_long_bo
        nested_short[i] = cur_short and not prev_short_bo
        prev_long_bo = cur_long
        prev_short_bo = cur_short
        if feat["new_range"]:
            prev_long_bo = False
            prev_short_bo = False
            nested_long[i] = False
            nested_short[i] = False

    # Opening range
    ny = idx.tz_convert("America/New_York")
    minutes = ny.hour * 60 + ny.minute
    if metal:
        or_start, or_end = 8 * 60 + 20, 8 * 60 + 50
    else:
        or_start, or_end = 9 * 60 + 30, 10 * 60
    or_mask = (minutes >= or_start) & (minutes < or_end)
    day_s = pd.Series(ny.normalize(), index=idx)
    or_hi = high.where(or_mask).groupby(day_s).transform("max")
    or_lo = low.where(or_mask).groupby(day_s).transform("min")
    after_or = minutes >= or_end
    orb_long = after_or & (close > or_hi) & (close.shift(1) <= or_hi)
    orb_short = after_or & (close < or_lo) & (close.shift(1) >= or_lo)

    # Flag: pole then shallow pause then break
    pole_up = (close - close.shift(5)) >= 3.0 * pd.Series(atr14, index=idx)
    pole_dn = (close.shift(5) - close) >= 3.0 * pd.Series(atr14, index=idx)
    pause_hi = high.rolling(8, min_periods=8).max()
    pause_lo = low.rolling(8, min_periods=8).min()
    flag_long = pole_up.shift(8).fillna(False) & ((pause_hi - pause_lo) < 2.0 * pd.Series(atr14, index=idx)) & (close > pause_hi.shift(1))
    flag_short = pole_dn.shift(8).fillna(False) & ((pause_hi - pause_lo) < 2.0 * pd.Series(atr14, index=idx)) & (close < pause_lo.shift(1))
    rect_hi = high.rolling(20).max().shift(1)
    rect_lo = low.rolling(20).min().shift(1)
    rect_long = (range20.shift(1) < 4.0 * pd.Series(atr14, index=idx).shift(1)) & (close > rect_hi) & (close.shift(1) <= rect_hi)
    rect_short = (range20.shift(1) < 4.0 * pd.Series(atr14, index=idx).shift(1)) & (close < rect_lo) & (close.shift(1) >= rect_lo)

    eq_tol = 0.5 * pd.Series(atr14, index=idx)
    double_top = ((last_sh - last_sh.shift(1)).abs() <= eq_tol) & (close < last_sl) & (close.shift(1) >= last_sl.shift(1))
    double_bot = ((last_sl - last_sl.shift(1)).abs() <= eq_tol) & (close > last_sh) & (close.shift(1) <= last_sh.shift(1))
    # H&S proxy: last swing high below prior swing high, close through last swing low
    hs_short = (last_sh < last_sh.shift(1)) & (close < last_sl) & (last_sh.shift(1) > last_sh.shift(2))
    hs_long = (last_sl > last_sl.shift(1)) & (close > last_sh) & (last_sl.shift(1) < last_sl.shift(2))
    # triangle proxy: lower highs and higher lows, then close break
    tri_long = (last_sh < last_sh.shift(1)) & (last_sl > last_sl.shift(1)) & (close > last_sh)
    tri_short = (last_sh < last_sh.shift(1)) & (last_sl > last_sl.shift(1)) & (close < last_sl)
    one23_long = last_sl.notna() & (close > last_sh) & (close.shift(1) <= last_sh.shift(1)) & ~(lh & ll_s)
    one23_short = last_sh.notna() & (close < last_sl) & (close.shift(1) >= last_sl.shift(1)) & ~(hh & hl)

    ema_pb_long = (close > ema50) & (ema20 > ema50) & (low <= ema20) & (close > ema20)
    ema_pb_short = (close < ema50) & (ema20 < ema50) & (high >= ema20) & (close < ema20)
    st_flip_long = (st_dir > 0) & (st_dir.shift(1) < 0)
    st_flip_short = (st_dir < 0) & (st_dir.shift(1) > 0)
    kama_flip_long = (kama10 > kama10.shift(1)) & (kama10.shift(1) <= kama10.shift(2))
    kama_flip_short = (kama10 < kama10.shift(1)) & (kama10.shift(1) >= kama10.shift(2))
    fisher_long = (fisher > fisher.shift(1)) & (fisher.shift(1) < -1.5)
    fisher_short = (fisher < fisher.shift(1)) & (fisher.shift(1) > 1.5)

    def mark(msg: str) -> None:
        if progress is not None:
            progress(msg)

    def pack(long_sig, short_sig, long_stop, short_stop, long_retest=None, short_retest=None, long_trig=None, short_trig=None):
        return {
            "long": _as_bool(long_sig, n),
            "short": _as_bool(short_sig, n),
            "long_stop": _as_float(long_stop, n),
            "short_stop": _as_float(short_stop, n),
            "long_retest": _as_float(long_retest if long_retest is not None else np.full(n, np.nan), n),
            "short_retest": _as_float(short_retest if short_retest is not None else np.full(n, np.nan), n),
            "long_trigger": _as_float(long_trig if long_trig is not None else h, n),
            "short_trigger": _as_float(short_trig if short_trig is not None else l, n),
        }

    nan = np.full(n, np.nan)
    out: Dict[str, Dict[str, np.ndarray]] = {}

    def emit(pid: str, packed: Dict[str, np.ndarray]) -> None:
        mark("pack " + pid)
        if sink is not None:
            sink(pid, packed)
        else:
            out[pid] = packed

    mark("packing patterns")
    emit("ema_pullback", pack(ema_pb_long, ema_pb_short, l, h, ema20, ema20))
    emit("supertrend_flip", pack(st_flip_long, st_flip_short, st, st, st, st))
    don_long = (close > don_hh) & (close.shift(1) <= don_hh.shift(1))
    don_short = (close < don_ll) & (close.shift(1) >= don_ll.shift(1))
    emit("donchian_breakout", pack(don_long, don_short, don_ll, don_hh, don_hh, don_ll, don_hh, don_ll))
    emit("rsi_reclaim", pack(_cross_up(rsi14, 30), _cross_dn(rsi14, 70), l, h))
    emit("rsi2_reversion", pack(rsi2 < 10, rsi2 > 90, l, h))
    emit("stoch_reclaim", pack(_cross_up(stoch_k, 20), _cross_dn(stoch_k, 80), l, h))
    emit("willr_reclaim", pack(_cross_up(willr, -80), _cross_dn(willr, -20), l, h))
    emit("macd_cross", pack((macd > macd_sig) & (macd.shift(1) <= macd_sig.shift(1)), (macd < macd_sig) & (macd.shift(1) >= macd_sig.shift(1)), l, h))
    emit("roc_zero", pack(_cross_up(roc, 0), _cross_dn(roc, 0), l, h))
    emit("cci_reclaim", pack(_cross_up(cci, -100), _cross_dn(cci, 100), l, h))
    # NR7 / inside: event on the NR/inside bar; driver arms a later stop.
    nr7_prev = nr7.shift(1).fillna(False)
    inside_prev = inside.shift(1).fillna(False)
    emit("nr7_breakout", pack(nr7_prev & (close > high.shift(1)), nr7_prev & (close < low.shift(1)), low.shift(1), high.shift(1), nan, nan, high.shift(1), low.shift(1)))
    emit("inside_bar_breakout", pack(inside_prev & (close > high.shift(1)), inside_prev & (close < low.shift(1)), low.shift(2), high.shift(2), nan, nan, high.shift(1), low.shift(1)))
    emit("bb_squeeze", pack(bb_squeeze.shift(1).fillna(False) & (close > bb_up), bb_squeeze.shift(1).fillna(False) & (close < bb_dn), l, h))
    emit("ttm_squeeze", pack(ttm.shift(1).fillna(False) & (~ttm) & (close > kel_up), ttm.shift(1).fillna(False) & (~ttm) & (close < kel_dn), l, h))
    emit("bb_rejection", pack((close.shift(1) < bb_dn.shift(1)) & (close > bb_dn), (close.shift(1) > bb_up.shift(1)) & (close < bb_up), l, h))
    emit("zscore_reversal", pack((zscore.shift(1) < -2) & (zscore >= -2), (zscore.shift(1) > 2) & (zscore <= 2), l, h))
    emit("ibs_reversion", pack(ibs < 0.2, ibs > 0.8, l, h))
    vwap_long = vol_ok & (close > vwap) & (close.shift(1) <= vwap.shift(1))
    vwap_short = vol_ok & (close < vwap) & (close.shift(1) >= vwap.shift(1))
    emit("vwap_reclaim", pack(vwap_long, vwap_short, l, h, vwap, vwap))
    obv_slope = obv - obv.shift(10)
    emit("obv_confirm", pack(vol_ok & (obv_slope > 0) & (close > open_), vol_ok & (obv_slope < 0) & (close < open_), l, h))
    emit("mfi_reclaim", pack(vol_ok & _cross_up(mfi, 20), vol_ok & _cross_dn(mfi, 80), l, h))
    emit("cmf_cross", pack(vol_ok & _cross_up(cmf, 0), vol_ok & _cross_dn(cmf, 0), l, h))
    emit("pin_bar", pack(pin_bull, pin_bear, l, h))
    emit("hammer_star", pack(hammer, star, l, h))
    emit("engulfing", pack(engulf_bull, engulf_bear, l, h))
    star_low = np.minimum(l, np.minimum(low.shift(1).to_numpy(float), low.shift(2).to_numpy(float)))
    star_high = np.maximum(h, np.maximum(high.shift(1).to_numpy(float), high.shift(2).to_numpy(float)))
    emit("morning_evening_star", pack(morning, evening, star_low, star_high))
    emit("marubozu", pack(maru_bull, maru_bear, l, h))
    emit("three_soldiers_crows", pack(soldiers, crows, np.minimum(l, low.shift(2).to_numpy(float)), np.maximum(h, high.shift(2).to_numpy(float))))
    emit("outside_bar_continuation", pack(outside & (close > high.shift(1)), outside & (close < low.shift(1)), l, h))
    emit("failed_breakout", pack(failed_dn, failed_up, l, h))
    emit("liquidity_sweep", pack(sweep_low, sweep_high, l, h))
    emit("spring_upthrust", pack(spring, upthrust, l, h))
    emit("one_two_three", pack(one23_long, one23_short, last_sl, last_sh, last_sh, last_sl))
    emit("bos", pack(bos_up, bos_dn, last_sl, last_sh, last_sh, last_sl))
    emit("flag_pennant", pack(flag_long, flag_short, pause_lo, pause_hi))
    emit("rectangle_breakout", pack(rect_long, rect_short, low.rolling(20).min().shift(1), high.rolling(20).max().shift(1)))
    emit("mss", pack(mss_up, mss_dn, last_sl, last_sh))
    fvg_retest_long = fvg_bull_high.notna() & (low <= fvg_bull_high) & (close > fvg_bull_low) & (~fvg_bull)
    fvg_retest_short = fvg_bear_low.notna() & (high >= fvg_bear_low) & (close < fvg_bear_high) & (~fvg_bear)
    emit("fvg_retest", pack(fvg_retest_long, fvg_retest_short, fvg_bull_low, fvg_bear_high, fvg_bull_high, fvg_bear_low))
    ob_retest_long = ob_bull_low.notna() & (low <= ((ob_bull_high + ob_bull_low) / 2.0)) & (close > ob_bull_low) & (~bull_ob)
    ob_retest_short = ob_bear_high.notna() & (high >= ((ob_bear_high + ob_bear_low) / 2.0)) & (close < ob_bear_high) & (~bear_ob)
    emit("ob_retest", pack(ob_retest_long, ob_retest_short, ob_bull_low, ob_bear_high, (ob_bull_high + ob_bull_low) / 2.0, (ob_bear_high + ob_bear_low) / 2.0))
    emit("ote_retest", pack(ote_long, ote_short, dealing_lo, dealing_hi, dealing_hi - 0.705 * rng_sw, dealing_lo + 0.705 * rng_sw))
    emit("nested_p75", pack(nested_long, nested_short, nested_lo, nested_hi, nested_hi, nested_lo))
    boundary = pack(np.zeros(n, dtype=bool), np.zeros(n, dtype=bool), l, h)
    # boundary_reclaim arrays are parent-dependent; keep bar extremes for stops.
    boundary["long_stop"] = l
    boundary["short_stop"] = h
    emit("boundary_reclaim", boundary)
    emit("opening_range_breakout", pack(orb_long, orb_short, or_lo, or_hi, or_hi, or_lo, or_hi, or_lo))
    emit("double_top_bottom", pack(double_bot, double_top, last_sl, last_sh))
    emit("head_shoulders", pack(hs_long, hs_short, last_sl, last_sh))
    emit("triangle_breakout", pack(tri_long, tri_short, last_sl, last_sh))
    emit("fib_retrace", pack(fib_long, fib_short, dealing_lo, dealing_hi, dealing_hi - 0.618 * rng_sw, dealing_lo + 0.618 * rng_sw))
    emit("prior_day_reclaim", pack(pd_reclaim_long, pd_reclaim_short, l, h, prior_dl, prior_dh))
    emit("kama_flip", pack(kama_flip_long, kama_flip_short, kama10, kama10, kama10, kama10))
    emit("fisher_turn", pack(fisher_long, fisher_short, l, h))
    return out


def detect_long_ma_events(df: pd.DataFrame) -> Dict[str, Dict[str, np.ndarray]]:
    """Longer-period EMA/KAMA entries for daily-parent CFD screens."""
    n = len(df)
    close = df["close"]
    high = df["high"]
    low = df["low"]
    ema100 = ema(close, 100)
    ema400 = ema(close, 400)
    kama50 = kama(close, 50)
    ema_pb_long = (close > ema400) & (ema100 > ema400) & (low <= ema100) & (close > ema100)
    ema_pb_short = (close < ema400) & (ema100 < ema400) & (high >= ema100) & (close < ema100)
    kama_flip_long = (kama50 > kama50.shift(1)) & (kama50.shift(1) <= kama50.shift(2))
    kama_flip_short = (kama50 < kama50.shift(1)) & (kama50.shift(1) >= kama50.shift(2))

    def pack(long_sig, short_sig, long_stop, short_stop, long_retest=None, short_retest=None):
        return {
            "long": _as_bool(long_sig, n),
            "short": _as_bool(short_sig, n),
            "long_stop": _as_float(long_stop, n),
            "short_stop": _as_float(short_stop, n),
            "long_retest": _as_float(long_retest if long_retest is not None else np.full(n, np.nan), n),
            "short_retest": _as_float(short_retest if short_retest is not None else np.full(n, np.nan), n),
            "long_trigger": _as_float(high, n),
            "short_trigger": _as_float(low, n),
        }

    return {
        "ema_pullback_long": pack(ema_pb_long, ema_pb_short, low, high, ema100, ema100),
        "kama_flip_long": pack(kama_flip_long, kama_flip_short, kama50, kama50, kama50, kama50),
    }


def event_at(cache: Dict[str, Dict[str, np.ndarray]], pattern_id: str, i: int, side: str) -> Optional[PatternEvent]:
    block = cache.get(pattern_id)
    if block is None:
        return None
    key = "long" if side == "long" else "short"
    if not bool(block[key][i]):
        return None
    stop = float(block[f"{key}_stop"][i])
    retest = float(block[f"{key}_retest"][i])
    trigger = float(block[f"{key}_trigger"][i])
    hint = "market"
    if pattern_id in {"fvg_retest", "ob_retest", "ote_retest", "fib_retrace", "ema_pullback", "ema_pullback_long", "vwap_reclaim"}:
        hint = "limit"
    if pattern_id in {"nr7_breakout", "inside_bar_breakout", "donchian_breakout", "opening_range_breakout"}:
        hint = "stop"
    return PatternEvent(pattern_id, side, stop, retest, trigger, hint)
