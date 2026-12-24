"""Causal H1 P75 + lower-timeframe entry convergence simulator.

H1 range construction, breakout, direction, and campaign lifecycle stay frozen.
Decisions use completed bars only. Fills occur on M1 after live_after.
Missing lower-timeframe minutes are never synthesized.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from .hourly_p75_retest_limit_futures import (
    _needs_prior_day_front,
    _read_1m,
    _select_prior_day_front,
    load_hourly_frame as load_futures_hourly,
)
from .hourly_p75_retest_limit_fx_cfd_metals import load_hourly_frame as load_fx_hourly
from .replay_audit import POINT_VALUES

REPO = Path(__file__).resolve().parents[1]
NY = "America/New_York"
LTF_RULES = {"M5": "5min", "M15": "15min", "M30": "30min"}
LTF_MINUTES = {"M5": 5, "M15": 15, "M30": 30}

SPECS = {
    "XAUUSD": {
        "tick": 0.05,
        "fee": 0.0,
        "sides": "both",
        "cap": 1,
        "qty_step": 1,
        "asset": "metal",
        "hourly": "fx",
        "m1": REPO / "fx" / "xauusd_1m.csv",
        "min_price": 0.0,
        "margin": 0.05,
    },
    "XAGUSD": {
        "tick": 0.005,
        "fee": 0.0,
        "sides": "long",
        "cap": 4,
        "qty_step": 1,
        "asset": "metal",
        "hourly": "fx",
        "m1": REPO / "fx" / "xagusd_1m.csv",
        "min_price": 0.0,
        "margin": 0.05,
    },
    "SPX500": {
        "tick": 0.25,
        "fee": 0.0,
        "sides": "long",
        "cap": 2,
        "qty_step": 1,
        "asset": "cfd",
        "hourly": "fx",
        "m1": REPO / "fx" / "spx500_1m.csv",
        "min_price": 0.0,
        "margin": 0.05,
    },
    "US30": {
        "tick": 1.0,
        "fee": 0.0,
        "sides": "both",
        "cap": 1,
        "qty_step": 1,
        "asset": "cfd",
        "hourly": "fx",
        "m1": REPO / "fx" / "us30_1m.csv",
        "min_price": 0.0,
        "margin": 0.05,
    },
    "YM": {
        "tick": 1.0,
        "fee": 1.50,
        "sides": "both",
        "cap": 2,
        "qty_step": 1,
        "asset": "futures",
        "hourly": "futures",
        "m1": REPO / "ym" / "raw" / "ym_front_1m_latest.csv",
        "min_price": 5000.0,
        "margin": 0.10,
    },
    "MYM": {
        "tick": 1.0,
        "fee": 1.50,
        "sides": "both",
        "cap": 2,
        "qty_step": 1,
        "asset": "futures",
        "hourly": "futures",
        "m1": REPO / "mym" / "raw" / "mym_front_1m_latest.csv",
        "min_price": 5000.0,
        "margin": 0.10,
    },
}


def _ny_index(ts: pd.Series) -> pd.DatetimeIndex:
    parsed = pd.to_datetime(ts, utc=True, errors="coerce")
    return pd.DatetimeIndex(parsed).tz_convert(NY)


def _clean(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    for col in ("open", "high", "low", "close", "volume"):
        if col not in out.columns:
            out[col] = 0.0
        out[col] = pd.to_numeric(out[col], errors="coerce")
    out = out.dropna(subset=["open", "high", "low", "close"])
    ok = (
        (out["open"] > 0)
        & (out["high"] > 0)
        & (out["low"] > 0)
        & (out["close"] > 0)
        & (out["high"] >= out["low"])
    )
    cols = ["open", "high", "low", "close", "volume"]
    return out.loc[ok, cols]


def load_h1(symbol: str) -> Tuple[pd.DataFrame, str]:
    spec = SPECS[symbol]
    if spec["hourly"] == "futures":
        return load_futures_hourly(symbol)
    return load_fx_hourly(symbol)


def load_m1(symbol: str) -> pd.DataFrame:
    spec = SPECS[symbol]
    path = Path(spec["m1"])
    if spec["asset"] == "futures":
        df = _read_1m(path)
        df["ts"] = _ny_index(df["ts_event"])
        df = df.dropna(subset=["ts"]).sort_values("ts")
        for col in ("open", "high", "low", "close", "volume"):
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.dropna(subset=["open", "high", "low", "close"])
        min_price = float(spec["min_price"])
        outright = (
            (df["open"] >= min_price)
            & (df["high"] >= min_price)
            & (df["low"] >= min_price)
            & (df["close"] >= min_price)
        )
        df = df.loc[outright]
        if _needs_prior_day_front(df):
            df = _select_prior_day_front(df)
        df = df.drop_duplicates(subset=["ts"], keep="last").set_index("ts").sort_index()
        return _clean(df)
    df = pd.read_csv(path)
    tscol = "ts_event" if "ts_event" in df.columns else "ts"
    df["ts"] = _ny_index(df[tscol])
    df = df.dropna(subset=["ts"]).sort_values("ts").drop_duplicates(subset=["ts"], keep="last")
    df = df.set_index("ts")
    return _clean(df)


def resample_completed(m1: pd.DataFrame, rule: str) -> pd.DataFrame:
    grouped = m1.resample(rule, label="left", closed="left")
    out = grouped.agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    )
    counts = grouped["close"].count()
    out = out.loc[counts > 0].dropna(subset=["open", "high", "low", "close"])
    return _clean(out)


class P75Book:
    def __init__(self, min_legs: int = 10, atr_len: int = 14, atr_mult: float = 3.0):
        self.min_legs = min_legs
        self.atr_len = atr_len
        self.atr_mult = atr_mult
        self.prev_close: Optional[float] = None
        self.atr: Optional[float] = None
        self.fu: Optional[float] = None
        self.fl: Optional[float] = None
        self.trend = 1
        self.st: Optional[float] = None
        self.bar_count = 0
        self.leg_peaks: List[float] = []
        self.cur_leg_max = 0.0
        self.p75: Optional[float] = None
        self.rng_lo: Optional[float] = None
        self.rng_hi: Optional[float] = None
        self.range_seq = 0

    def update(self, high: float, low: float, close: float) -> Dict[str, object]:
        prev_trend = self.trend
        if self.prev_close is None:
            tr = high - low
        else:
            tr = max(high - low, abs(high - self.prev_close), abs(low - self.prev_close))
        alpha = 1.0 / float(self.atr_len)
        self.atr = tr if self.atr is None else alpha * tr + (1.0 - alpha) * self.atr
        hl2 = 0.5 * (high + low)
        bu = hl2 + self.atr_mult * self.atr
        bl = hl2 - self.atr_mult * self.atr
        if self.fu is None or self.fl is None:
            self.fu = bu
            self.fl = bl
            self.trend = 1
        else:
            pc = float(self.prev_close)
            if bu < self.fu or pc > self.fu:
                self.fu = bu
            if bl > self.fl or pc < self.fl:
                self.fl = bl
            if self.trend == 1 and close < self.fl:
                self.trend = -1
            elif self.trend == -1 and close > self.fu:
                self.trend = 1
        self.prev_close = close
        self.bar_count += 1
        self.st = self.fl if self.trend == 1 else self.fu
        new_range = False
        dev_atr = None
        if self.bar_count >= self.atr_len and self.atr and self.atr > 0:
            dev_pts = (close - self.st) if self.trend == 1 else (self.st - close)
            dev_atr = dev_pts / self.atr
            if self.trend != prev_trend and self.bar_count > self.atr_len:
                if self.cur_leg_max > 0:
                    self.leg_peaks.append(self.cur_leg_max)
                    if len(self.leg_peaks) >= self.min_legs:
                        self.p75 = float(np.quantile(self.leg_peaks, 0.75))
                self.cur_leg_max = max(0.0, dev_atr)
            else:
                self.cur_leg_max = max(self.cur_leg_max, dev_atr)
            if self.p75 is not None:
                p75 = float(self.p75)
                if dev_atr > p75 and high > low:
                    self.rng_lo = float(low)
                    self.rng_hi = float(high)
                    self.range_seq += 1
                    new_range = True
        long_bo = self.rng_hi is not None and close > float(self.rng_hi)
        short_bo = self.rng_lo is not None and close < float(self.rng_lo)
        return {
            "new_range": new_range,
            "rng_lo": self.rng_lo,
            "rng_hi": self.rng_hi,
            "range_seq": self.range_seq,
            "long_bo": bool(long_bo and not new_range),
            "short_bo": bool(short_bo and not new_range),
            "dev_atr": dev_atr,
        }


@dataclass
class Tape:
    symbol: str
    h1: pd.DataFrame
    m1: pd.DataFrame
    h1_feat: pd.DataFrame
    ltf: Dict[str, pd.DataFrame]
    ltf_feat: Dict[str, pd.DataFrame]
    m1_h1_complete: np.ndarray
    m1_ltf_complete: Dict[str, np.ndarray]
    coverage: Dict[str, object]


def _p75_features(frame: pd.DataFrame) -> pd.DataFrame:
    book = P75Book()
    n = len(frame)
    new_range = np.zeros(n, dtype=bool)
    rng_lo = np.full(n, np.nan)
    rng_hi = np.full(n, np.nan)
    range_seq = np.zeros(n, dtype=np.int32)
    long_bo = np.zeros(n, dtype=bool)
    short_bo = np.zeros(n, dtype=bool)
    highs = frame["high"].to_numpy(float)
    lows = frame["low"].to_numpy(float)
    closes = frame["close"].to_numpy(float)
    for i in range(n):
        feat = book.update(float(highs[i]), float(lows[i]), float(closes[i]))
        new_range[i] = bool(feat["new_range"])
        if feat["rng_lo"] is not None:
            rng_lo[i] = float(feat["rng_lo"])
            rng_hi[i] = float(feat["rng_hi"])
        range_seq[i] = int(feat["range_seq"])
        long_bo[i] = bool(feat["long_bo"])
        short_bo[i] = bool(feat["short_bo"])
    return pd.DataFrame(
        {
            "new_range": new_range,
            "rng_lo": rng_lo,
            "rng_hi": rng_hi,
            "range_seq": range_seq,
            "long_bo": long_bo,
            "short_bo": short_bo,
        },
        index=frame.index,
    )


def _complete_index(m1_index: pd.DatetimeIndex, htf_index: pd.DatetimeIndex, minutes: int) -> np.ndarray:
    """Map each completed HTF bar to the last M1 index belonging to that bar."""
    out = np.full(len(htf_index), -1, dtype=np.int32)
    if len(m1_index) == 0 or len(htf_index) == 0:
        return out
    m1_ns = m1_index.asi8
    htf_ns = htf_index.asi8
    width = int(pd.Timedelta(minutes=minutes).value)
    j = 0
    n = len(m1_ns)
    for i, start in enumerate(htf_ns):
        end = start + width
        while j < n and m1_ns[j] < start:
            j += 1
        last = -1
        k = j
        while k < n and m1_ns[k] < end:
            last = k
            k += 1
        out[i] = last
        j = k if last >= 0 else j
    return out


CACHE = REPO / "live" / "state" / "p75_lower_timeframe_convergence_study" / "_cache"


def build_tape(symbol: str, use_cache: bool = True) -> Tape:
    CACHE.mkdir(parents=True, exist_ok=True)
    cache_path = CACHE / ("%s_tape.pkl" % symbol.lower())
    if use_cache and cache_path.exists():
        import pickle

        with cache_path.open("rb") as fh:
            tape = pickle.load(fh)
        if isinstance(tape, Tape) and tape.symbol == symbol:
            return tape
    tape = _build_tape_uncached(symbol)
    if use_cache:
        import pickle

        with cache_path.open("wb") as fh:
            pickle.dump(tape, fh, protocol=pickle.HIGHEST_PROTOCOL)
    return tape


def _build_tape_uncached(symbol: str) -> Tape:
    h1, h1_src = load_h1(symbol)
    m1 = load_m1(symbol)
    start = max(h1.index.min(), m1.index.min().floor("h"))
    end = min(h1.index.max() + pd.Timedelta(hours=1), m1.index.max() + pd.Timedelta(minutes=1))
    h1 = h1.loc[(h1.index >= start.floor("h")) & (h1.index < end)]
    m1 = m1.loc[(m1.index >= start) & (m1.index < end)]
    h1_hours = set(h1.index)
    m1_hours = set(m1.index.floor("h"))
    common_hours = sorted(h1_hours & m1_hours)
    h1 = h1.loc[h1.index.isin(common_hours)]
    m1 = m1.loc[m1.index.floor("h").isin(common_hours)]
    h1_feat = _p75_features(h1)
    ltf = {}
    ltf_feat = {}
    m1_ltf_complete = {}
    for name, rule in LTF_RULES.items():
        frame = resample_completed(m1, rule)
        ltf[name] = frame
        ltf_feat[name] = _p75_features(frame)
        m1_ltf_complete[name] = _complete_index(m1.index, frame.index, LTF_MINUTES[name])
    m1_h1_complete = _complete_index(m1.index, h1.index, 60)
    coverage = {
        "symbol": symbol,
        "h1_source": h1_src,
        "m1_source": str(SPECS[symbol]["m1"]),
        "h1_bars": int(len(h1)),
        "m1_bars": int(len(m1)),
        "start": str(m1.index.min()) if len(m1) else "",
        "end": str(m1.index.max()) if len(m1) else "",
        "h1_hours_missing_m1": int(len(h1_hours - m1_hours)),
        "m1_hours_missing_h1": int(len(m1_hours - h1_hours)),
        "common_hours": int(len(common_hours)),
        "m5_bars": int(len(ltf["M5"])),
        "m15_bars": int(len(ltf["M15"])),
        "m30_bars": int(len(ltf["M30"])),
    }
    return Tape(
        symbol=symbol,
        h1=h1,
        m1=m1,
        h1_feat=h1_feat,
        ltf=ltf,
        ltf_feat=ltf_feat,
        m1_h1_complete=m1_h1_complete,
        m1_ltf_complete=m1_ltf_complete,
        coverage=coverage,
    )


def _half_spread(ts: pd.Timestamp, tick: float) -> float:
    t = ts.tz_convert(NY).time()
    rth = (t.hour > 9 or (t.hour == 9 and t.minute >= 30)) and (t.hour < 16)
    half_ticks = 0.5 if rth else 1.0
    return half_ticks * tick


def _session_gap(prev_ts: Optional[pd.Timestamp], ts: pd.Timestamp) -> bool:
    if prev_ts is None:
        return False
    return (ts - prev_ts).total_seconds() > 45.0 * 60.0


@dataclass
class Opportunity:
    opp_id: str
    range_seq: int
    seq: int
    side: str
    rng_lo: float
    rng_hi: float
    width: float
    h1_stop: float
    h1_target: float
    breakout_ts: pd.Timestamp
    breakout_i: int
    retest_ts: Optional[pd.Timestamp] = None
    confirm_ts: Optional[pd.Timestamp] = None
    submit_ts: Optional[pd.Timestamp] = None
    fill_ts: Optional[pd.Timestamp] = None
    fill_px: Optional[float] = None
    miss_reason: str = ""
    nested_lo: Optional[float] = None
    nested_hi: Optional[float] = None
    confirm_low: Optional[float] = None
    confirm_high: Optional[float] = None
    prev_ltf_high: Optional[float] = None
    prev_ltf_low: Optional[float] = None


@dataclass
class Campaign:
    opp_id: str
    range_seq: int
    seq: int
    side: str
    qty: int
    entry_ts: pd.Timestamp
    entry_px: float
    exit_ts: pd.Timestamp
    exit_px: float
    exit_reason: str
    stop: float
    target: float
    h1_stop: float
    h1_target: float
    rng_lo: float
    rng_hi: float
    width: float
    risk_pts: float
    net_usd: float
    r_mult: float
    mae: float
    mfe: float
    mae_r: float
    mfe_r: float
    confirm_delay_min: float
    hold_min: float
    nested_lo: Optional[float] = None
    nested_hi: Optional[float] = None
    confirm_ts: Optional[pd.Timestamp] = None
    submit_ts: Optional[pd.Timestamp] = None
    retest_ts: Optional[pd.Timestamp] = None
    breakout_ts: Optional[pd.Timestamp] = None


@dataclass
class SimResult:
    campaigns: pd.DataFrame
    opportunities: pd.DataFrame
    equity: pd.DataFrame
    metrics: Dict[str, object]
    causality_violations: int = 0


def _orig_target(side: str, rng_lo: float, rng_hi: float) -> float:
    width = rng_hi - rng_lo
    return rng_hi + width if side == "long" else rng_lo - width


def _orig_stop(side: str, rng_lo: float, rng_hi: float) -> float:
    return rng_lo if side == "long" else rng_hi


def _broken_edge(side: str, rng_lo: float, rng_hi: float) -> float:
    return rng_hi if side == "long" else rng_lo


def simulate(
    tape: Tape,
    *,
    entry: str = "E0",
    ltf: str = "",
    risk: str = "R0",
    lifecycle: str = "independent",
    extra_ticks: float = 0.0,
    stop_first: bool = True,
    shadow_opps: Optional[pd.DataFrame] = None,
) -> SimResult:
    spec = SPECS[tape.symbol]
    tick = float(spec["tick"])
    pv = float(POINT_VALUES[tape.symbol])
    fee = float(spec["fee"])
    sides = str(spec["sides"])
    cap = int(spec["cap"])
    m1 = tape.m1
    n = len(m1)
    idx = m1.index
    o = m1["open"].to_numpy(float)
    h = m1["high"].to_numpy(float)
    l = m1["low"].to_numpy(float)
    c = m1["close"].to_numpy(float)
    hours = idx.tz_convert(NY)
    minutes = hours.hour * 60 + hours.minute
    rth = (minutes >= 9 * 60 + 30) & (minutes < 16 * 60)
    half_arr = np.where(rth, 0.5, 1.0) * tick
    h1_complete_at = {int(mi): hi for hi, mi in enumerate(tape.m1_h1_complete) if mi >= 0}
    ltf_complete_at: Dict[int, List[Tuple[str, int]]] = {}
    use_ltf = ltf if entry != "E0" else ""
    if use_ltf:
        for li, mi in enumerate(tape.m1_ltf_complete[use_ltf]):
            if mi >= 0:
                ltf_complete_at.setdefault(int(mi), []).append((use_ltf, li))

    h1_feat = tape.h1_feat
    h1_index = tape.h1.index
    ltf_frame = tape.ltf.get(use_ltf) if use_ltf else None
    ltf_feat = tape.ltf_feat.get(use_ltf) if use_ltf else None

    opportunities: List[Opportunity] = []
    campaigns: List[Campaign] = []
    violations = 0

    rng_lo = None
    rng_hi = None
    range_seq = 0
    trades_this_range = 0
    opps_this_range = 0
    phase = "idle"  # idle, wait_retest, wait_confirm, working, in_trade, pending_flat
    opp: Optional[Opportunity] = None
    working_side = ""
    working_limit = 0.0
    working_stop = 0.0
    live_after_i = -1
    pos_side = ""
    pos_entry = 0.0
    pos_entry_i = -1
    pos_stop = 0.0
    pos_target = 0.0
    pos_qty = 1
    pos_range_seq = 0
    pos_mae = 0.0
    pos_mfe = 0.0
    pending_flat_i = -1
    prev_ts = None
    prev_close = None
    last_ltf_high = None
    last_ltf_low = None
    last_ltf_close = None
    nested_lo = None
    nested_hi = None
    nested_seq = 0
    shadow_cursor = 0
    shadow_rows = None
    if lifecycle == "shadow" and shadow_opps is not None and not shadow_opps.empty:
        shadow_rows = shadow_opps.reset_index(drop=True)

    equity_rows = []
    realized = 0.0
    peak = 0.0
    stress_dd = 0.0
    close_dd = 0.0

    def current_range_ok() -> bool:
        return rng_lo is not None and rng_hi is not None and float(rng_hi) > float(rng_lo)

    def cancel_opp(reason: str, ts: pd.Timestamp) -> None:
        nonlocal phase, opp, working_side, live_after_i
        if opp is not None and opp.fill_ts is None:
            opp.miss_reason = reason
            opportunities.append(opp)
        phase = "idle"
        opp = None
        working_side = ""
        live_after_i = -1

    def geometry(side: str, entry_px: float, stop: float, target: float) -> bool:
        if side == "long":
            return stop < entry_px < target or (stop < entry_px and target > entry_px)
        return target < entry_px < stop or (stop > entry_px and target < entry_px)

    def assign_risk(side: str, entry_px: float, opportunity: Opportunity) -> Optional[Tuple[float, float]]:
        h1_stop = opportunity.h1_stop
        h1_target = opportunity.h1_target
        ltf_stop = None
        if risk in {"R2", "R3"}:
            if entry in {"E3", "E4"} and opportunity.nested_lo is not None and opportunity.nested_hi is not None:
                ltf_stop = opportunity.nested_lo if side == "long" else opportunity.nested_hi
            elif opportunity.confirm_low is not None and opportunity.confirm_high is not None:
                ltf_stop = opportunity.confirm_low if side == "long" else opportunity.confirm_high
            else:
                return None
        if risk == "R0":
            stop, target = h1_stop, h1_target
        elif risk == "R1":
            stop = h1_stop
            dist = abs(entry_px - stop)
            target = entry_px + dist if side == "long" else entry_px - dist
        elif risk == "R2":
            stop, target = float(ltf_stop), h1_target
        elif risk == "R3":
            stop = float(ltf_stop)
            dist = abs(entry_px - stop)
            target = entry_px + dist if side == "long" else entry_px - dist
        else:
            return None
        if side == "long" and not (stop < entry_px and target > entry_px):
            return None
        if side == "short" and not (stop > entry_px and target < entry_px):
            return None
        return float(stop), float(target)

    def market_px(side: str, i: int) -> float:
        buy = side == "long"
        half = float(half_arr[i])
        px = float(o[i]) + (half if buy else -half)
        slip = (1.0 + extra_ticks) * tick
        return px + slip if buy else px - slip

    def limit_fill(side: str, limit_px: float, stop_px: float, i: int) -> Optional[float]:
        half = float(half_arr[i])
        if _session_gap(prev_ts, idx[i]) and prev_close is not None:
            if side == "long":
                if prev_close > limit_px and o[i] < limit_px:
                    return None
                if o[i] < limit_px:
                    return None
            else:
                if prev_close < limit_px and o[i] > limit_px:
                    return None
                if o[i] > limit_px:
                    return None
            risk_pts = abs(limit_px - stop_px)
            if risk_pts > 0:
                if side == "long" and o[i] <= stop_px:
                    return None
                if side == "short" and o[i] >= stop_px:
                    return None
        if side == "long":
            if l[i] > limit_px - half:
                return None
            return float(limit_px) + half
        if h[i] < limit_px + half:
            return None
        return float(limit_px) - half

    def stop_fill(side: str, stop_px: float, i: int) -> Optional[float]:
        # side is exit side
        half = float(half_arr[i])
        slip = (1.0 + extra_ticks) * tick
        if side == "sell":
            if l[i] > stop_px:
                return None
            base = min(stop_px, o[i])
            return base - half - slip
        if h[i] < stop_px:
            return None
        base = max(stop_px, o[i])
        return base + half + slip

    def target_fill(side: str, target_px: float, stop_px: float, i: int, pos: str) -> Optional[float]:
        half = float(half_arr[i])
        stop_touched = l[i] <= stop_px if pos == "long" else h[i] >= stop_px
        if stop_first and stop_touched:
            return None
        if pos == "long":
            if h[i] < target_px + half:
                return None
            return float(target_px) - half
        if l[i] > target_px - half:
            return None
        return float(target_px) + half

    def close_trade(i: int, px: float, reason: str) -> None:
        nonlocal phase, realized, peak, stress_dd, close_dd, trades_this_range
        nonlocal pos_side, opp, pending_flat_i
        side = pos_side
        risk_pts = abs(pos_entry - pos_stop)
        points = (px - pos_entry) if side == "long" else (pos_entry - px)
        net = points * pv * pos_qty - 2.0 * fee * pos_qty
        r_mult = (points / risk_pts) if risk_pts > 0 else 0.0
        delay = 0.0
        if opp is not None and opp.breakout_ts is not None:
            delay = (idx[pos_entry_i] - opp.breakout_ts).total_seconds() / 60.0
        hold = (idx[i] - idx[pos_entry_i]).total_seconds() / 60.0
        camp = Campaign(
            opp_id=opp.opp_id if opp is not None else "",
            range_seq=opp.range_seq if opp is not None else range_seq,
            seq=opp.seq if opp is not None else 0,
            side=side,
            qty=pos_qty,
            entry_ts=idx[pos_entry_i],
            entry_px=pos_entry,
            exit_ts=idx[i],
            exit_px=float(px),
            exit_reason=reason,
            stop=pos_stop,
            target=pos_target,
            h1_stop=opp.h1_stop if opp is not None else pos_stop,
            h1_target=opp.h1_target if opp is not None else pos_target,
            rng_lo=opp.rng_lo if opp is not None else float(rng_lo or 0.0),
            rng_hi=opp.rng_hi if opp is not None else float(rng_hi or 0.0),
            width=opp.width if opp is not None else 0.0,
            risk_pts=risk_pts,
            net_usd=net,
            r_mult=r_mult,
            mae=pos_mae,
            mfe=pos_mfe,
            mae_r=(pos_mae / risk_pts) if risk_pts > 0 else 0.0,
            mfe_r=(pos_mfe / risk_pts) if risk_pts > 0 else 0.0,
            confirm_delay_min=delay,
            hold_min=hold,
            nested_lo=opp.nested_lo if opp is not None else None,
            nested_hi=opp.nested_hi if opp is not None else None,
            confirm_ts=opp.confirm_ts if opp is not None else None,
            submit_ts=opp.submit_ts if opp is not None else None,
            retest_ts=opp.retest_ts if opp is not None else None,
            breakout_ts=opp.breakout_ts if opp is not None else None,
        )
        campaigns.append(camp)
        if opp is not None:
            opportunities.append(opp)
        realized += net
        peak = max(peak, realized)
        close_dd = min(close_dd, realized - peak)
        stress_dd = min(stress_dd, realized - peak)
        if int(pos_range_seq) == int(range_seq):
            trades_this_range += 1
        phase = "idle"
        opp = None
        pos_side = ""
        pending_flat_i = -1

    def arm_opportunity(side: str, i: int, ts_complete: pd.Timestamp) -> None:
        nonlocal phase, opp, opps_this_range, working_side, working_limit, working_stop, live_after_i
        if not current_range_ok():
            return
        if cap > 0 and trades_this_range >= cap:
            return
        if lifecycle == "shadow" and shadow_rows is not None:
            return
        opps_this_range += 1
        width = float(rng_hi) - float(rng_lo)
        opportunity = Opportunity(
            opp_id="%s_%s_%04d_%02d" % (tape.symbol, entry, range_seq, opps_this_range),
            range_seq=range_seq,
            seq=opps_this_range,
            side=side,
            rng_lo=float(rng_lo),
            rng_hi=float(rng_hi),
            width=width,
            h1_stop=_orig_stop(side, float(rng_lo), float(rng_hi)),
            h1_target=_orig_target(side, float(rng_lo), float(rng_hi)),
            breakout_ts=ts_complete,
            breakout_i=i,
        )
        opp = opportunity
        if entry == "E0":
            phase = "working"
            working_side = side
            working_limit = _broken_edge(side, float(rng_lo), float(rng_hi))
            working_stop = opportunity.h1_stop
            live_after_i = i
            opportunity.submit_ts = ts_complete
        else:
            phase = "wait_retest"

    def maybe_shadow_arm(i: int) -> None:
        nonlocal phase, opp, shadow_cursor, working_side, working_limit, working_stop, live_after_i
        if shadow_rows is None or shadow_cursor >= len(shadow_rows):
            return
        row = shadow_rows.iloc[shadow_cursor]
        if i < int(row["breakout_i"]):
            return
        if phase != "idle":
            return
        if i > int(row["breakout_i"]):
            missed = Opportunity(
                opp_id=str(row["opp_id"]),
                range_seq=int(row["range_seq"]),
                seq=int(row["seq"]),
                side=str(row["side"]),
                rng_lo=float(row["rng_lo"]),
                rng_hi=float(row["rng_hi"]),
                width=float(row["width"]),
                h1_stop=float(row["h1_stop"]),
                h1_target=float(row["h1_target"]),
                breakout_ts=pd.Timestamp(row["breakout_ts"]),
                breakout_i=int(row["breakout_i"]),
                miss_reason="shadow_window_missed",
            )
            opportunities.append(missed)
            shadow_cursor += 1
            return
        side = str(row["side"])
        opportunity = Opportunity(
            opp_id=str(row["opp_id"]).replace("E0", entry) if entry != "E0" else str(row["opp_id"]),
            range_seq=int(row["range_seq"]),
            seq=int(row["seq"]),
            side=side,
            rng_lo=float(row["rng_lo"]),
            rng_hi=float(row["rng_hi"]),
            width=float(row["width"]),
            h1_stop=float(row["h1_stop"]),
            h1_target=float(row["h1_target"]),
            breakout_ts=pd.Timestamp(row["breakout_ts"]),
            breakout_i=int(row["breakout_i"]),
        )
        # keep original opportunity id for matching
        opportunity.opp_id = str(row["opp_id"])
        opp = opportunity
        shadow_cursor += 1
        if entry == "E0":
            phase = "working"
            working_side = side
            working_limit = _broken_edge(side, opportunity.rng_lo, opportunity.rng_hi)
            working_stop = opportunity.h1_stop
            live_after_i = i
            opportunity.submit_ts = idx[i]
        else:
            phase = "wait_retest"

    def invalidation_hit(i: int, opportunity: Opportunity) -> Optional[str]:
        if opportunity.side == "long":
            if l[i] <= opportunity.h1_stop:
                return "h1_invalidation"
            if h[i] >= opportunity.h1_target:
                return "h1_target_before_entry"
        else:
            if h[i] >= opportunity.h1_stop:
                return "h1_invalidation"
            if l[i] <= opportunity.h1_target:
                return "h1_target_before_entry"
        return None

    def retest_hit(i: int, opportunity: Opportunity) -> bool:
        edge = _broken_edge(opportunity.side, opportunity.rng_lo, opportunity.rng_hi)
        if opportunity.side == "long":
            return l[i] <= edge
        return h[i] >= edge

    def try_confirm(ltf_i: int, complete_i: int) -> None:
        nonlocal phase, working_side, working_limit, working_stop, live_after_i
        if opp is None or ltf_frame is None or ltf_feat is None:
            return
        bar = ltf_frame.iloc[ltf_i]
        feat = ltf_feat.iloc[ltf_i]
        close = float(bar["close"])
        high = float(bar["high"])
        low = float(bar["low"])
        confirmed = False
        if entry == "E1":
            if opp.side == "long" and close > opp.rng_hi:
                confirmed = True
            if opp.side == "short" and close < opp.rng_lo:
                confirmed = True
        elif entry == "E2":
            if last_ltf_high is None or last_ltf_low is None:
                return
            if opp.side == "long" and high > float(last_ltf_high) and close > opp.rng_hi:
                confirmed = True
            if opp.side == "short" and low < float(last_ltf_low) and close < opp.rng_lo:
                confirmed = True
        elif entry in {"E3", "E4"}:
            nlo = feat["rng_lo"]
            nhi = feat["rng_hi"]
            if pd.isna(nlo) or pd.isna(nhi):
                return
            # require a breakout completed after retest; ignore if this bar itself created a new range
            if bool(feat["new_range"]):
                return
            if opp.side == "long" and bool(feat["long_bo"]):
                confirmed = True
            if opp.side == "short" and bool(feat["short_bo"]):
                confirmed = True
            if confirmed:
                opp.nested_lo = float(nlo)
                opp.nested_hi = float(nhi)
        if not confirmed:
            return
        opp.confirm_ts = idx[complete_i]
        opp.confirm_low = low
        opp.confirm_high = high
        opp.prev_ltf_high = last_ltf_high
        opp.prev_ltf_low = last_ltf_low
        live_after_i = complete_i
        opp.submit_ts = idx[complete_i]
        if entry == "E4":
            phase = "working"
            working_side = opp.side
            working_limit = float(opp.nested_hi if opp.side == "long" else opp.nested_lo)
            working_stop = opp.h1_stop
        else:
            phase = "pending_market"
            working_side = opp.side

    # pending market uses phase flag
    for i in range(n):
        ts = idx[i]
        # flatten from prior new-range decision
        if phase == "pending_flat" and i > pending_flat_i and pos_side:
            px = market_px("short" if pos_side == "long" else "long", i)
            close_trade(i, px, "new_range_flat")

        # manage open position
        if phase == "in_trade" and pos_side:
            if pos_side == "long":
                pos_mae = max(pos_mae, pos_entry - l[i])
                pos_mfe = max(pos_mfe, h[i] - pos_entry)
                adverse = l[i] if l[i] > pos_stop else pos_stop
                stress_eq = realized + (adverse - pos_entry) * pv * pos_qty
            else:
                pos_mae = max(pos_mae, h[i] - pos_entry)
                pos_mfe = max(pos_mfe, pos_entry - l[i])
                adverse = h[i] if h[i] < pos_stop else pos_stop
                stress_eq = realized + (pos_entry - adverse) * pv * pos_qty
            close_eq = realized + ((c[i] - pos_entry) if pos_side == "long" else (pos_entry - c[i])) * pv * pos_qty
            peak = max(peak, close_eq)
            close_dd = min(close_dd, close_eq - peak)
            stress_dd = min(stress_dd, stress_eq - peak)
            if i > pos_entry_i:
                exit_side = "sell" if pos_side == "long" else "buy"
                sp = stop_fill(exit_side, pos_stop, i)
                tp = None if sp is not None and stop_first else target_fill(exit_side, pos_target, pos_stop, i, pos_side)
                if (not stop_first) and sp is not None and tp is not None:
                    # target-first sensitivity
                    close_trade(i, tp, "tp2")
                elif sp is not None:
                    close_trade(i, sp, "stop")
                elif tp is not None:
                    close_trade(i, tp, "tp2")
            elif i == pos_entry_i:
                # same-bar stop allowed after fill; target on fill bar is ambiguous and skipped
                exit_side = "sell" if pos_side == "long" else "buy"
                sp = stop_fill(exit_side, pos_stop, i)
                if sp is not None:
                    close_trade(i, sp, "stop")

        # working / pending entries
        if phase == "pending_market" and opp is not None and i > live_after_i:
            if opp.side == "long" and (o[i] <= opp.h1_stop or o[i] >= opp.h1_target):
                cancel_opp("h1_invalidation" if o[i] <= opp.h1_stop else "h1_target_before_entry", ts)
            elif opp.side == "short" and (o[i] >= opp.h1_stop or o[i] <= opp.h1_target):
                cancel_opp("h1_invalidation" if o[i] >= opp.h1_stop else "h1_target_before_entry", ts)
            else:
                px = market_px(opp.side, i)
                assigned = assign_risk(opp.side, px, opp)
                if assigned is None:
                    cancel_opp("invalid_geometry", ts)
                else:
                    if live_after_i >= i:
                        violations += 1
                    opp.fill_ts = ts
                    opp.fill_px = px
                    pos_side = opp.side
                    pos_entry = px
                    pos_entry_i = i
                    pos_stop, pos_target = assigned
                    pos_qty = 1
                    pos_range_seq = int(opp.range_seq)
                    pos_mae = 0.0
                    pos_mfe = 0.0
                    phase = "in_trade"
                    exit_side = "sell" if pos_side == "long" else "buy"
                    sp = stop_fill(exit_side, pos_stop, i)
                    if sp is not None:
                        close_trade(i, sp, "stop")

        if phase == "working" and opp is not None and i > live_after_i:
            px = limit_fill(working_side, working_limit, working_stop, i)
            if px is not None:
                assigned = assign_risk(opp.side, px, opp)
                if assigned is None:
                    cancel_opp("invalid_geometry", ts)
                else:
                    opp.fill_ts = ts
                    opp.fill_px = px
                    if entry != "E0" and opp.retest_ts is None:
                        opp.retest_ts = ts
                    pos_side = opp.side
                    pos_entry = px
                    pos_entry_i = i
                    pos_stop, pos_target = assigned
                    pos_qty = 1
                    pos_range_seq = int(opp.range_seq)
                    pos_mae = 0.0
                    pos_mfe = 0.0
                    phase = "in_trade"
                    exit_side = "sell" if pos_side == "long" else "buy"
                    sp = stop_fill(exit_side, pos_stop, i)
                    if sp is not None:
                        close_trade(i, sp, "stop")
            elif entry != "E0":
                reason = invalidation_hit(i, opp)
                if reason:
                    cancel_opp(reason, ts)

        if phase in {"wait_retest", "wait_confirm"} and opp is not None and i > opp.breakout_i:
            if phase == "wait_retest" and retest_hit(i, opp):
                opp.retest_ts = ts
                phase = "wait_confirm"
            reason = invalidation_hit(i, opp) if phase in {"wait_retest", "wait_confirm"} else None
            if reason:
                cancel_opp(reason, ts)

        # LTF completions after this minute
        if use_ltf and i in ltf_complete_at:
            for _name, ltf_i in ltf_complete_at[i]:
                bar = ltf_frame.iloc[ltf_i]
                feat = ltf_feat.iloc[ltf_i]
                if feat["rng_lo"] is not None and not pd.isna(feat["rng_lo"]):
                    nested_lo = float(feat["rng_lo"])
                    nested_hi = float(feat["rng_hi"])
                    nested_seq = int(feat["range_seq"])
                if phase == "wait_confirm" and opp is not None:
                    try_confirm(ltf_i, i)
                last_ltf_high = float(bar["high"])
                last_ltf_low = float(bar["low"])
                last_ltf_close = float(bar["close"])

        # H1 completion after this minute
        if i in h1_complete_at:
            hi = h1_complete_at[i]
            feat = h1_feat.iloc[hi]
            ts_h1 = h1_index[hi]
            complete_ts = ts
            if bool(feat["new_range"]):
                if phase in {"wait_retest", "wait_confirm", "working", "pending_market"}:
                    cancel_opp("range_replaced", complete_ts)
                if phase == "in_trade":
                    phase = "pending_flat"
                    pending_flat_i = i
                rng_lo = float(feat["rng_lo"])
                rng_hi = float(feat["rng_hi"])
                range_seq = int(feat["range_seq"])
                trades_this_range = 0
                opps_this_range = 0
            else:
                if feat["rng_lo"] is not None and not pd.isna(feat["rng_lo"]):
                    rng_lo = float(feat["rng_lo"])
                    rng_hi = float(feat["rng_hi"])
                    range_seq = int(feat["range_seq"])
                if lifecycle == "shadow":
                    maybe_shadow_arm(i)
                elif phase == "idle" and current_range_ok():
                    want_long = bool(feat["long_bo"]) and sides in {"long", "both"}
                    want_short = bool(feat["short_bo"]) and sides in {"short", "both"}
                    if want_long:
                        arm_opportunity("long", i, complete_ts)
                    elif want_short:
                        arm_opportunity("short", i, complete_ts)
                elif phase == "working" and entry == "E0" and sides == "both":
                    # opposite H1 break cancels working E0 limit, matching original plugin
                    if working_side == "long" and bool(feat["short_bo"]):
                        cancel_opp("opposite_break_cancel", complete_ts)
                    elif working_side == "short" and bool(feat["long_bo"]):
                        cancel_opp("opposite_break_cancel", complete_ts)

        if lifecycle == "shadow":
            maybe_shadow_arm(i)

        if i % 60 == 0:
            equity_rows.append(
                {
                    "ts": ts,
                    "realized": realized,
                    "close_equity": realized
                    + (
                        ((c[i] - pos_entry) if pos_side == "long" else (pos_entry - c[i])) * pv
                        if pos_side
                        else 0.0
                    ),
                }
            )
        prev_ts = ts
        prev_close = float(c[i])

    if phase in {"wait_retest", "wait_confirm", "working", "pending_market"} and opp is not None:
        cancel_opp("end_of_sample", idx[-1] if n else pd.Timestamp.utcnow())
    if phase == "in_trade" and pos_side:
        px = float(c[-1])
        close_trade(n - 1, px, "eod_mark")
    if lifecycle == "shadow" and shadow_rows is not None:
        while shadow_cursor < len(shadow_rows):
            row = shadow_rows.iloc[shadow_cursor]
            opportunities.append(
                Opportunity(
                    opp_id=str(row["opp_id"]),
                    range_seq=int(row["range_seq"]),
                    seq=int(row["seq"]),
                    side=str(row["side"]),
                    rng_lo=float(row["rng_lo"]),
                    rng_hi=float(row["rng_hi"]),
                    width=float(row["width"]),
                    h1_stop=float(row["h1_stop"]),
                    h1_target=float(row["h1_target"]),
                    breakout_ts=pd.Timestamp(row["breakout_ts"]),
                    breakout_i=int(row["breakout_i"]),
                    miss_reason="shadow_unprocessed",
                )
            )
            shadow_cursor += 1

    camp_df = pd.DataFrame([c.__dict__ for c in campaigns])
    opp_df = pd.DataFrame([o.__dict__ for o in opportunities])
    eq_df = pd.DataFrame(equity_rows)
    metrics = summarize(camp_df, opp_df, eq_df, stress_dd, close_dd, tape.symbol)
    metrics["causality_violations"] = violations
    metrics["entry"] = entry
    metrics["ltf"] = ltf
    metrics["risk"] = risk
    metrics["lifecycle"] = lifecycle
    return SimResult(camp_df, opp_df, eq_df, metrics, violations)


def summarize(
    camps: pd.DataFrame,
    opps: pd.DataFrame,
    equity: pd.DataFrame,
    stress_dd: float,
    close_dd: float,
    symbol: str,
) -> Dict[str, object]:
    n_opp = int(len(opps))
    n = int(len(camps))
    net = float(camps["net_usd"].sum()) if n else 0.0
    wins = camps.loc[camps["net_usd"] > 0, "net_usd"] if n else pd.Series(dtype=float)
    losses = camps.loc[camps["net_usd"] < 0, "net_usd"] if n else pd.Series(dtype=float)
    pf = float(wins.sum() / (-losses.sum())) if len(losses) and float(-losses.sum()) > 0 else (float("inf") if len(wins) else 0.0)
    wr = 100.0 * float((camps["net_usd"] > 0).mean()) if n else 0.0
    exp_c = net / n if n else 0.0
    # skipped opportunities contribute 0
    filled_ids = set(camps["opp_id"]) if n else set()
    skipped = 0
    if n_opp:
        skipped = int((~opps["opp_id"].isin(filled_ids)).sum()) if "opp_id" in opps.columns else max(0, n_opp - n)
    exp_opp = net / n_opp if n_opp else 0.0
    ns = net / abs(stress_dd) if stress_dd else 0.0
    refresh_net = 0.0
    refresh_n = 0
    if n:
        ts = pd.to_datetime(camps["entry_ts"], utc=True).dt.tz_convert(NY)
        refresh = camps.loc[ts >= pd.Timestamp("2024-01-01", tz=NY)]
        refresh_net = float(refresh["net_usd"].sum()) if len(refresh) else 0.0
        refresh_n = int(len(refresh))
    hold = float(camps["hold_min"].mean()) if n else 0.0
    mae = float(camps["mae"].mean()) if n else 0.0
    risk = float(camps["risk_pts"].mean()) if n else 0.0
    return {
        "symbol": symbol,
        "opportunities": n_opp,
        "trades": n,
        "skipped": skipped,
        "net_usd": net,
        "stress_dd_usd": float(stress_dd),
        "close_dd_usd": float(close_dd),
        "ns": float(ns),
        "profit_factor": float(pf) if np.isfinite(pf) else 999.0,
        "win_rate": wr,
        "expectancy_campaign": exp_c,
        "expectancy_opportunity": exp_opp,
        "refresh_net": refresh_net,
        "refresh_trades": refresh_n,
        "avg_hold_min": hold,
        "avg_mae": mae,
        "avg_risk_pts": risk,
        "avg_r": float(camps["r_mult"].mean()) if n else 0.0,
    }
