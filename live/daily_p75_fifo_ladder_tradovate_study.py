"""Daily P75 FIFO ladder accumulation — Tradovate carrying-cost study.

Instruments: MNQ (NQ/10 splice pre-2019), NQ, ES, YM, NAS100 CFD.
Frozen causal Daily P75 long signal → next-open fill (Engine + PaperBroker).

  python3 -m live.daily_p75_fifo_ladder_tradovate_study --email
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import traceback
import warnings
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .engine import Engine
from .models import Bar, StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_realism import hardened_replay_engine_kwargs
from .run_ledger import begin_run, complete_run, fail_run
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

warnings.filterwarnings("ignore", category=FutureWarning)

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "daily_p75_fifo_ladder_tradovate"
CACHE = REPO / "live" / "state" / "_cache" / "bars"

# ---------------------------------------------------------------------------
# Locked unsupervised assumptions (also written to ASSUMPTIONS.md)
# ---------------------------------------------------------------------------
LOT_LOCK_DAYS = 182
CYCLE_DAYS = 1461  # ~4 calendar years
CAPS = (0, 10, 20)  # 0 = uncapped
ROLL_SLIP_TICKS_CASES = (1, 2)
PRIMARY_ROLL_SLIP = 1
FEE_PLANS = {
    "free": {"per_side": 0.94, "monthly": 0.0, "upfront": 0.0},
    "monthly": {"per_side": 0.84, "monthly": 99.0, "upfront": 0.0},
    "lifetime": {"per_side": 0.64, "monthly": 0.0, "upfront": 1499.0},
}
PRIMARY_FEE_PLAN = "monthly"
MARGIN = {
    "MNQ": 4589.0,
    "NQ": 45890.0,  # 10x MNQ
    "ES": 13200.0,  # ~overnight initial ballpark (Tradovate-like)
    "YM": 8900.0,
    "NAS100": None,  # CFD: 5% notional overnight
}
NAS100_MARGIN_PCT = 0.05
DIV_YIELD_NAS100 = 0.007  # ~0.7% trailing; used only for NAS100 financing
DATA_PLATFORM_FEE = 0.0
NULL_RANDOM_DRAWS = 1000
NULL_SEED = 42
ACCOUNT_EQUITY_SEED = {
    "MNQ": 100_000.0,
    "NQ": 250_000.0,
    "ES": 150_000.0,
    "YM": 100_000.0,
    "NAS100": 50_000.0,
}

POINT_VALUE = {"MNQ": 2.0, "NQ": 20.0, "ES": 50.0, "YM": 5.0, "NAS100": 1.0}
TICK_SIZE = {"MNQ": 0.25, "NQ": 0.25, "ES": 0.25, "YM": 1.0, "NAS100": 0.1}


# ============================= data helpers =================================

def _to_naive(ts) -> pd.Timestamp:
    t = pd.Timestamp(ts)
    if t.tzinfo is not None:
        return t.tz_convert("America/New_York").tz_localize(None)
    return t


def load_daily_csv(symbol: str) -> pd.DataFrame:
    path = REPO / symbol.lower() / f"{symbol.lower()}_daily.csv"
    if symbol == "NAS100":
        pq = CACHE / "nas100_1d.parquet"
        df = pd.read_parquet(pq)
        df = df.rename(columns={"ts": "date"})
        df["date"] = df["date"].map(_to_naive)
    else:
        df = pd.read_csv(path)
        df["date"] = pd.to_datetime(df["date"]).map(_to_naive)
    df = df.sort_values("date").drop_duplicates("date", keep="last")
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)


def load_mnq_extended() -> pd.DataFrame:
    """MNQ history extended with NQ/10 before MNQ listing (~2019-05)."""
    mnq = load_daily_csv("MNQ")
    nq = load_daily_csv("NQ")
    mnq_start = mnq["date"].min()
    pre = nq[nq["date"] < mnq_start].copy()
    for c in ("open", "high", "low", "close"):
        pre[c] = pre[c] / 10.0
    pre["volume"] = pre["volume"]
    pre["source"] = "NQ/10"
    mnq = mnq.copy()
    mnq["source"] = "MNQ"
    out = pd.concat([pre, mnq], ignore_index=True).sort_values("date").drop_duplicates("date", keep="last")
    return out.reset_index(drop=True)


def load_tbill() -> pd.Series:
    p = CACHE / "DTB3_fred.csv"
    if not p.exists():
        p = Path("/tmp/DTB3.csv")
    df = pd.read_csv(p)
    df["date"] = pd.to_datetime(df["observation_date"])
    df["rate"] = pd.to_numeric(df["DTB3"], errors="coerce") / 100.0  # percent → decimal
    s = df.dropna(subset=["rate"]).set_index("date")["rate"].sort_index()
    return s


def load_qqq_prices() -> pd.Series:
    p = REPO / "nq" / "case_studies" / "futures_dca_vs_qqq" / "nq_quarterly_dca_vs_qqq_daily.csv"
    df = pd.read_csv(p)
    df["date"] = pd.to_datetime(df["date"])
    return df.set_index("date")["price_qqq"].sort_index()


def third_friday(year: int, month: int) -> pd.Timestamp:
    d = pd.Timestamp(year=year, month=month, day=1)
    # first Friday
    while d.weekday() != 4:
        d += pd.Timedelta(days=1)
    return d + pd.Timedelta(days=14)


def roll_dates_between(start: pd.Timestamp, end: pd.Timestamp) -> List[pd.Timestamp]:
    """Roll ~8 calendar days before quarterly expiry (3rd Friday Mar/Jun/Sep/Dec)."""
    out = []
    y0, y1 = start.year, end.year
    for y in range(y0, y1 + 1):
        for m in (3, 6, 9, 12):
            exp = third_friday(y, m)
            roll = exp - pd.Timedelta(days=8)
            if start <= roll <= end:
                out.append(roll)
    return out


# ======================= causal P75 signal extraction ========================

def compute_causal_p75_signals(df: pd.DataFrame, min_legs: int = 10) -> pd.DataFrame:
    """Mirror DailyP75FifoLadderStrategy / V2B signal logic on a daily frame.

    Returns df with columns: signal (bool on signal bar), fill_i (next bar index or -1).
    """
    d = df.copy()
    n = len(d)
    o = d["open"].to_numpy(float)
    h = d["high"].to_numpy(float)
    l = d["low"].to_numpy(float)
    c = d["close"].to_numpy(float)

    atr_len, mult = 14, 3.0
    alpha = 1.0 / atr_len
    atr = None
    fu = fl = None
    trend = 1
    prev_c = None
    leg_peaks: List[float] = []
    cur_leg_max = 0.0
    rng_lo = rng_hi = None
    rng_used = False
    signal = np.zeros(n, dtype=bool)

    for i in range(n):
        tr = (h[i] - l[i]) if prev_c is None else max(h[i] - l[i], abs(h[i] - prev_c), abs(l[i] - prev_c))
        atr = tr if atr is None else alpha * tr + (1.0 - alpha) * atr
        hl2 = 0.5 * (h[i] + l[i])
        bu, bl = hl2 + mult * atr, hl2 - mult * atr
        prev_trend = trend
        if fu is None:
            fu, fl, trend = bu, bl, 1
        else:
            if bu < fu or prev_c > fu:
                fu = bu
            if bl > fl or prev_c < fl:
                fl = bl
            if trend == 1 and c[i] < fl:
                trend = -1
            elif trend == -1 and c[i] > fu:
                trend = 1
        st = fl if trend == 1 else fu
        prev_c = c[i]
        if i + 1 < atr_len or atr <= 0:
            continue
        dev = ((c[i] - st) if trend == 1 else (st - c[i])) / atr
        if trend != prev_trend and i + 1 > atr_len:
            if cur_leg_max > 0:
                leg_peaks.append(cur_leg_max)
            cur_leg_max = max(0.0, dev)
        else:
            cur_leg_max = max(cur_leg_max, dev)

        p75 = float(np.quantile(leg_peaks, 0.75)) if len(leg_peaks) >= min_legs else None
        if p75 is not None and dev > p75 and h[i] > l[i]:
            rng_lo, rng_hi, rng_used = l[i], h[i], False
            continue
        if rng_hi is None or rng_used:
            continue
        if c[i] > rng_hi:
            signal[i] = True
            rng_used = True

    d["signal"] = signal
    fill_i = np.full(n, -1, dtype=int)
    sig_idx = np.where(signal)[0]
    for si in sig_idx:
        if si + 1 < n:
            fill_i[si] = si + 1
    d["fill_i"] = fill_i
    return d


# ============================ FIFO ladder sim ================================

@dataclass
class Lot:
    entry_date: pd.Timestamp
    entry_px: float
    lot_id: int


@dataclass
class SimResult:
    symbol: str
    cap: int
    start: pd.Timestamp
    end: pd.Timestamp
    daily: pd.DataFrame
    events: pd.DataFrame
    metrics: Dict[str, Any] = field(default_factory=dict)


def simulate_fifo_ladder(
    df: pd.DataFrame,
    symbol: str,
    *,
    start: Optional[pd.Timestamp] = None,
    end: Optional[pd.Timestamp] = None,
    max_lots: int = 0,
    cycle_days: int = CYCLE_DAYS,
    lock_days: int = LOT_LOCK_DAYS,
    fee_per_side: float = 0.84,
    monthly_fee: float = 99.0,
    upfront_fee: float = 0.0,
    roll_slip_ticks: int = 1,
    cash_earns_tbill: bool = False,
    tbill: Optional[pd.Series] = None,
    apply_nas100_financing: bool = False,
    account_equity: float = 100_000.0,
    margin_per_lot: Optional[float] = None,
    margin_shock_2x: bool = True,
    signal_override: Optional[np.ndarray] = None,
) -> SimResult:
    """Causal FIFO ladder with Tradovate-style carrying costs on continuous futures.

    Back-adjusted continuous prices: roll basis already in P&L — do NOT add
    implied (r-q) financing for futures. NAS100 CFD optionally subtracts (r-q).
    """
    d0 = df.copy()
    if "signal" not in d0.columns:
        d0 = compute_causal_p75_signals(d0)
    if signal_override is not None:
        d0 = d0.copy()
        d0["signal"] = signal_override.astype(bool)
        fill_i = np.full(len(d0), -1, dtype=int)
        for si in np.where(d0["signal"].to_numpy())[0]:
            if si + 1 < len(d0):
                fill_i[si] = si + 1
        d0["fill_i"] = fill_i

    dates = pd.to_datetime(d0["date"])
    if start is None:
        start = dates.iloc[0]
    if end is None:
        end = start + pd.Timedelta(days=cycle_days) - pd.Timedelta(days=1)
    # Need bars through end+a bit for final mark
    mask = (dates >= start) & (dates <= end + pd.Timedelta(days=5))
    d = d0.loc[mask].reset_index(drop=True)
    if len(d) < 10:
        empty = pd.DataFrame()
        return SimResult(symbol, max_lots, start, end, empty, empty, {"error": "short"})

    dates = pd.to_datetime(d["date"])
    o = d["open"].to_numpy(float)
    c = d["close"].to_numpy(float)
    signal = d["signal"].to_numpy(bool)
    fill_i = d["fill_i"].to_numpy(int)

    pv = POINT_VALUE[symbol]
    tick = TICK_SIZE[symbol]
    slip = 1.0 * tick
    roll_slip_pts = float(roll_slip_ticks) * tick

    if margin_per_lot is None:
        if symbol == "NAS100":
            margin_per_lot = 0.0  # dynamic
        else:
            margin_per_lot = float(MARGIN[symbol])

    rolls = set(roll_dates_between(start, end)) if symbol != "NAS100" else set()

    lots: List[Lot] = []
    lot_seq = 0
    cycle_start = pd.Timestamp(start)
    cash = float(account_equity)
    realized = 0.0
    commission_paid = 0.0
    roll_slip_paid = 0.0
    financing_paid = 0.0
    platform_paid = float(upfront_fee)
    cash -= upfront_fee
    monthly_paid = 0.0
    last_month_charged = None
    fifo_closes = 0
    adds = 0
    skips_cap = 0
    cycle_flattens = 0
    margin_call_events = 0
    peak_margin = 0.0
    min_excess = float(account_equity)

    # Pending fills from prior signal bar
    pending_fifo = False
    pending_add = False

    # Vol for margin shock: 20d close-close
    rets = pd.Series(c).pct_change()
    vol20 = rets.rolling(20).std() * math.sqrt(252)
    vol_p90 = vol20.expanding(min_periods=60).quantile(0.90)

    rows = []
    events = []

    def _mtm() -> float:
        return sum((c[i_cur] - lt.entry_px) * pv for lt in lots) if lots else 0.0

    def _notional() -> float:
        return sum(abs(c[i_cur]) * pv for _ in lots)

    def _margin_req() -> float:
        n = len(lots)
        if n == 0:
            return 0.0
        shock = False
        if margin_shock_2x and i_cur > 0 and not np.isnan(vol20.iloc[i_cur]) and not np.isnan(vol_p90.iloc[i_cur]):
            if vol20.iloc[i_cur] >= vol_p90.iloc[i_cur]:
                shock = True
        if symbol == "NAS100":
            base = NAS100_MARGIN_PCT * abs(c[i_cur]) * pv * n
        else:
            base = margin_per_lot * n
        return base * (2.0 if shock else 1.0)

    def _pay_side(n_sides: int = 1) -> None:
        nonlocal cash, commission_paid
        fee = fee_per_side * n_sides
        cash -= fee
        commission_paid += fee

    i_cur = 0
    for i_cur in range(len(d)):
        dt = dates.iloc[i_cur]
        # Stop after cycle end mark (allow flatten on end day)
        if dt > end + pd.Timedelta(days=1):
            break

        # Monthly platform fee
        ym = (dt.year, dt.month)
        if monthly_fee > 0 and ym != last_month_charged and dt >= start and dt <= end:
            cash -= monthly_fee
            monthly_paid += monthly_fee
            platform_paid += monthly_fee
            last_month_charged = ym

        # Idle cash T-bill interest (daily)
        if cash_earns_tbill and tbill is not None and cash > 0:
            # rate is annualized discount approx; use /365
            r = float(tbill.asof(dt)) if len(tbill) else 0.0
            if np.isnan(r):
                r = 0.0
            # Only non-margin cash earns
            mreq = _margin_req()
            idle = max(0.0, cash - mreq)
            cash += idle * r / 365.0

        # NAS100 CFD financing on open lots (r - q)
        if apply_nas100_financing and symbol == "NAS100" and lots and tbill is not None:
            r = float(tbill.asof(dt)) if len(tbill) else 0.0
            if np.isnan(r):
                r = 0.0
            fin = (r - DIV_YIELD_NAS100) * _notional() / 365.0
            cash -= fin
            financing_paid += fin

        # Quarterly rolls (futures only)
        if symbol != "NAS100" and lots:
            # match roll date to nearest session date
            for rd in list(rolls):
                if abs((dt - rd).days) == 0 or (dt >= rd and (i_cur == 0 or dates.iloc[i_cur - 1] < rd)):
                    if start <= rd <= end:
                        n = len(lots)
                        _pay_side(2 * n)  # close+open each lot
                        slip_cost = n * roll_slip_pts * pv
                        cash -= slip_cost
                        roll_slip_paid += slip_cost
                        events.append({"date": dt, "event": "roll", "lots": n, "cost": 2 * n * fee_per_side + slip_cost})
                    rolls.discard(rd)

        # Execute pending fills at today's open
        if pending_fifo and lots:
            lt = lots.pop(0)
            exit_px = o[i_cur] - slip
            pnl = (exit_px - lt.entry_px) * pv
            realized += pnl
            cash += pnl
            _pay_side(1)
            fifo_closes += 1
            events.append({"date": dt, "event": "fifo_close", "px": exit_px, "pnl": pnl, "lot_id": lt.lot_id})
            pending_fifo = False

        if pending_add:
            entry_px = o[i_cur] + slip
            lot_seq += 1
            lots.append(Lot(entry_date=dt, entry_px=entry_px, lot_id=lot_seq))
            _pay_side(1)
            # cash doesn't pay notional for futures (margin only)
            adds += 1
            events.append({"date": dt, "event": "add", "px": entry_px, "lot_id": lot_seq})
            pending_add = False

        # Cycle flatten at/after cycle_days from cycle_start
        if (dt - cycle_start).days >= cycle_days and lots:
            for lt in list(lots):
                exit_px = o[i_cur] - slip
                pnl = (exit_px - lt.entry_px) * pv
                realized += pnl
                cash += pnl
                _pay_side(1)
                events.append({"date": dt, "event": "cycle_flatten", "px": exit_px, "pnl": pnl, "lot_id": lt.lot_id})
            lots = []
            cycle_flattens += 1
            cycle_start = dt
            # If end of study window, don't restart adds after flatten beyond end
            if dt >= end:
                # mark and break after row
                pass

        # New signals (known at close → fill next open)
        if dt <= end and signal[i_cur] and fill_i[i_cur] >= 0:
            cycle_age = (dt - cycle_start).days
            in_lock = cycle_age < lock_days
            fifo_ok = False
            if not in_lock and lots:
                age = (dt - lots[0].entry_date).days
                if age >= lock_days:
                    fifo_ok = True
            will_add = True
            if max_lots > 0 and len(lots) >= max_lots and not fifo_ok:
                will_add = False
                skips_cap += 1
            if fifo_ok:
                pending_fifo = True
            if will_add:
                pending_add = True
            events.append(
                {
                    "date": dt,
                    "event": "signal",
                    "fifo": fifo_ok,
                    "add": will_add,
                    "n_lots": len(lots),
                }
            )

        mtm = _mtm()
        mreq = _margin_req()
        equity = cash + mtm
        excess = equity - mreq
        peak_margin = max(peak_margin, mreq)
        min_excess = min(min_excess, excess)
        if excess < 0:
            margin_call_events += 1

        rows.append(
            {
                "date": dt,
                "n_lots": len(lots),
                "oldest_age_days": (dt - lots[0].entry_date).days if lots else 0,
                "avg_age_days": float(np.mean([(dt - lt.entry_date).days for lt in lots])) if lots else 0.0,
                "close": c[i_cur],
                "mtm": mtm,
                "realized": realized,
                "cash": cash,
                "equity": equity,
                "margin_req": mreq,
                "excess": excess,
                "commission_cum": commission_paid,
                "roll_slip_cum": roll_slip_paid,
                "financing_cum": financing_paid,
                "platform_cum": platform_paid,
            }
        )

        if dt >= end and not lots and not pending_add and not pending_fifo:
            break

    # Final mark-to-market flatten at end if still open
    if lots:
        last_i = len(rows) - 1
        dt = dates.iloc[min(i_cur, len(d) - 1)]
        for lt in list(lots):
            exit_px = c[min(i_cur, len(d) - 1)] - slip
            pnl = (exit_px - lt.entry_px) * pv
            realized += pnl
            cash += pnl
            _pay_side(1)
            events.append({"date": dt, "event": "eod_flatten", "px": exit_px, "pnl": pnl, "lot_id": lt.lot_id})
        lots = []
        if rows:
            rows[-1]["n_lots"] = 0
            rows[-1]["mtm"] = 0.0
            rows[-1]["realized"] = realized
            rows[-1]["cash"] = cash
            rows[-1]["equity"] = cash

    daily = pd.DataFrame(rows)
    ev = pd.DataFrame(events)
    if daily.empty:
        return SimResult(symbol, max_lots, start, end, daily, ev, {"error": "empty"})

    eq = daily["equity"]
    peak = eq.cummax()
    dd = eq - peak
    max_dd = float(dd.min())
    net = float(eq.iloc[-1] - account_equity)
    avg_lots = float(daily["n_lots"].mean())
    max_lots_held = int(daily["n_lots"].max())
    avg_notional = float((daily["n_lots"] * daily["close"] * pv).mean())
    years = max(1e-9, (pd.Timestamp(daily["date"].iloc[-1]) - pd.Timestamp(daily["date"].iloc[0])).days / 365.25)
    carry_total = commission_paid + roll_slip_paid + financing_paid + platform_paid
    metrics = {
        "symbol": symbol,
        "cap": max_lots,
        "start": str(pd.Timestamp(start).date()),
        "end": str(pd.Timestamp(end).date()),
        "net_pnl": round(net, 2),
        "max_dd": round(max_dd, 2),
        "net_dd": round(net / abs(max_dd), 3) if max_dd else 0.0,
        "avg_lots": round(avg_lots, 3),
        "max_lots_held": max_lots_held,
        "fifo_closes": fifo_closes,
        "adds": adds,
        "skips_cap": skips_cap,
        "cycle_flattens": cycle_flattens,
        "turnover_lots": adds + fifo_closes + cycle_flattens,
        "peak_margin": round(peak_margin, 2),
        "margin_calls": int(margin_call_events),
        "min_excess": round(min_excess, 2),
        "commission": round(commission_paid, 2),
        "roll_slip": round(roll_slip_paid, 2),
        "financing": round(financing_paid, 2),
        "platform_fees": round(platform_paid, 2),
        "carry_total": round(carry_total, 2),
        "carry_annual": round(carry_total / years, 2),
        "carry_annual_pct_notional": round(100.0 * (carry_total / years) / avg_notional, 4) if avg_notional else 0.0,
        "avg_notional": round(avg_notional, 2),
        "years": round(years, 3),
        "final_equity": round(float(eq.iloc[-1]), 2),
    }
    return SimResult(symbol, max_lots, pd.Timestamp(start), pd.Timestamp(end), daily, ev, metrics)


def simulate_passive_1lot(df: pd.DataFrame, symbol: str, start, end, **cost_kw) -> Dict[str, Any]:
    d = df[(df["date"] >= start) & (df["date"] <= end)].reset_index(drop=True)
    if d.empty:
        return {"net_pnl": 0.0, "max_dd": 0.0, "net_dd": 0.0, "avg_lots": 1.0}
    # Force one synthetic "always held" by buying first open, sell last close, with rolls
    sig = np.zeros(len(df), dtype=bool)
    # Use a one-shot: manually
    pv = POINT_VALUE[symbol]
    tick = TICK_SIZE[symbol]
    slip = tick
    fee = float(cost_kw.get("fee_per_side", 0.84))
    roll_slip_ticks = int(cost_kw.get("roll_slip_ticks", 1))
    equity0 = float(cost_kw.get("account_equity", ACCOUNT_EQUITY_SEED[symbol]))
    entry = float(d["open"].iloc[0]) + slip
    cash = equity0 - fee
    if symbol != "NAS100":
        for rd in roll_dates_between(d["date"].iloc[0], d["date"].iloc[-1]):
            # pay roll on session
            cash -= 2 * fee + roll_slip_ticks * tick * pv
    exit_px = float(d["close"].iloc[-1]) - slip
    pnl = (exit_px - entry) * pv
    cash += pnl - fee
    # Mark path
    eq = (d["close"] - entry) * pv + (cash - pnl)  # approx
    # simpler: rebuild
    mtm = (d["close"] - entry) * pv
    # platform monthly
    months = (pd.Timestamp(end).year - pd.Timestamp(start).year) * 12 + (pd.Timestamp(end).month - pd.Timestamp(start).month) + 1
    plat = months * float(cost_kw.get("monthly_fee", 0.0)) + float(cost_kw.get("upfront_fee", 0.0))
    final = equity0 + pnl - fee - fee - plat
    if symbol != "NAS100":
        n_rolls = len(roll_dates_between(d["date"].iloc[0], d["date"].iloc[-1]))
        final -= n_rolls * (2 * fee + roll_slip_ticks * tick * pv)
    path = equity0 + (d["close"] - entry) * pv
    dd = float((path - path.cummax()).min())
    net = final - equity0
    return {"net_pnl": round(net, 2), "max_dd": round(dd, 2), "net_dd": round(net / abs(dd), 3) if dd else 0.0, "avg_lots": 1.0}


# ============================ Engine validation ==============================

def df_to_bars(df: pd.DataFrame, instrument: str) -> List[Bar]:
    bars = []
    for _, r in df.iterrows():
        ts = pd.Timestamp(r["date"]).tz_localize("America/New_York").isoformat()
        bars.append(
            Bar(
                instrument=instrument,
                timeframe="1d",
                ts=ts,
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                close=float(r["close"]),
                volume=float(r.get("volume", 0.0) or 0.0),
                complete=True,
                source="fifo_ladder_study",
            )
        )
    return bars


def run_engine_validate(df: pd.DataFrame, symbol: str, max_lots: int, out_dir: Path) -> Dict[str, Any]:
    sid = f"{symbol.lower()}_fifo_cap{max_lots}"
    state_root = out_dir / "engine_states" / sid
    if state_root.exists():
        shutil.rmtree(state_root)
    state_root.mkdir(parents=True, exist_ok=True)
    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="daily_p75_fifo_ladder",
        version="v1",
        instrument=symbol if symbol != "MNQ_EXT" else "MNQ",
        broker_instrument=symbol if symbol != "MNQ_EXT" else "MNQ",
        account_mode="paper",
        enabled=True,
        timeframes="1d",
        max_contracts=max(50, max_lots if max_lots > 0 else 80),
        max_open_orders=20,
        config_json=json.dumps(
            {
                "timeframe": "1d",
                "atr_len": 14,
                "atr_mult": 3.0,
                "min_legs": 10,
                "fixed_p75_atr": 0.0,
                "after_march": False,
                "lot_lock_days": LOT_LOCK_DAYS,
                "cycle_days": CYCLE_DAYS,
                "max_lots": int(max_lots),
            },
            sort_keys=True,
        ),
    )
    store.write_table("strategy_instances", [as_row(inst)])
    eng_kwargs = hardened_replay_engine_kwargs(slippage_ticks=1.0)
    tick = TICK_SIZE["MNQ" if symbol == "MNQ_EXT" else symbol]
    instrument = "MNQ" if symbol == "MNQ_EXT" else symbol
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        tick_size={instrument: tick},
        notification_sink=NullNotificationSink(),
        verification_provider=QuietPaperVerificationProvider(),
        emit_order_alerts=False,
        broker_log_events=False,
        broker_persist_modifications=False,
        **eng_kwargs,
    )
    bars = df_to_bars(df, instrument)
    n_err = 0
    for b in bars:
        engine.process_bar(b)
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    store.flush_tables()

    alerts = state_root / "alerts.csv"
    if alerts.exists():
        adf = pd.read_csv(alerts)
        if "kind" in adf.columns:
            n_err = int((adf["kind"] == "engine_error").sum())
        elif "alert_type" in adf.columns:
            n_err = int(adf["alert_type"].astype(str).str.contains("engine_error").sum())

    fills_path = state_root / "fills.csv"
    n_fills = 0
    if fills_path.exists():
        fdf = pd.read_csv(fills_path)
        n_fills = len(fdf)
    else:
        fdf = pd.DataFrame()

    return {
        "symbol": symbol,
        "cap": max_lots,
        "engine_errors": n_err,
        "fills": n_fills,
        "fills_path": str(fills_path),
        "state_root": str(state_root),
        "fills_df": fdf,
    }


# ================================ charts ====================================

def chart_validation(sim: SimResult, eng_fills: pd.DataFrame, out_png: Path, title: str) -> None:
    if sim.daily.empty:
        return
    fig, axes = plt.subplots(4, 1, figsize=(16, 12), sharex=True, gridspec_kw={"height_ratios": [2.2, 1.4, 1.4, 1.2]})
    d = sim.daily
    ax = axes[0]
    ax.plot(d["date"], d["close"], color="#333333", lw=0.9, label="Close")
    if not sim.events.empty:
        sigs = sim.events[sim.events["event"] == "signal"]
        adds = sim.events[sim.events["event"] == "add"]
        fifos = sim.events[sim.events["event"] == "fifo_close"]
        rolls = sim.events[sim.events["event"] == "roll"]
        if len(sigs):
            ax.scatter(sigs["date"], np.interp(mdates.date2num(sigs["date"]), mdates.date2num(d["date"]), d["close"]),
                       marker="o", s=18, color="#1f77b4", label="Signal", zorder=5)
        if len(adds):
            ax.scatter(adds["date"], adds["px"], marker="^", s=28, color="#009c5b", label="Add fill", zorder=6)
        if len(fifos):
            ax.scatter(fifos["date"], fifos["px"], marker="v", s=28, color="#d62728", label="FIFO close", zorder=6)
        if len(rolls):
            for _, r in rolls.iterrows():
                ax.axvline(r["date"], color="#f39c12", alpha=0.35, lw=0.8)
    ax.set_ylabel("Price")
    ax.legend(loc="upper left", fontsize=8)
    ax.set_title(title, fontweight="bold")
    ax.grid(True, alpha=0.25)

    axes[1].step(d["date"], d["n_lots"], where="post", color="#6c3483", lw=1.3)
    axes[1].fill_between(d["date"], d["n_lots"], step="post", color="#6c3483", alpha=0.2)
    axes[1].plot(d["date"], d["oldest_age_days"] / 30.0, color="#e67e22", lw=1.0, label="Oldest age (months)")
    axes[1].set_ylabel("Lots / age")
    axes[1].legend(fontsize=8)
    axes[1].grid(True, alpha=0.25)

    axes[2].plot(d["date"], d["equity"], color="#1f77b4", lw=1.3, label="Equity")
    axes[2].plot(d["date"], d["equity"].cummax(), color="#999999", lw=0.8, ls="--", label="Peak")
    axes[2].set_ylabel("Equity $")
    axes[2].legend(fontsize=8)
    axes[2].grid(True, alpha=0.25)

    axes[3].plot(d["date"], d["margin_req"], color="#c0392b", lw=1.1, label="Margin req")
    axes[3].plot(d["date"], d["excess"], color="#27ae60", lw=1.0, label="Excess liquidity")
    axes[3].axhline(0, color="#333", lw=0.6)
    axes[3].set_ylabel("Margin $")
    axes[3].legend(fontsize=8)
    axes[3].grid(True, alpha=0.25)
    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=120)
    plt.close(fig)


def chart_distribution(dist: pd.DataFrame, out_png: Path, title: str) -> None:
    fig, axes = plt.subplots(1, 3, figsize=(14, 4.2))
    for ax, col, label in zip(axes, ["net_pnl", "max_dd", "net_dd"], ["Net P&L", "Max DD", "Net/DD"]):
        ax.hist(dist[col].dropna(), bins=24, color="#2e86c1", alpha=0.85, edgecolor="white")
        ax.axvline(dist[col].median(), color="#d62728", lw=1.4, label=f"median={dist[col].median():.1f}")
        ax.set_title(label)
        ax.legend(fontsize=8)
        ax.grid(True, alpha=0.25)
    fig.suptitle(title, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.93])
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=130)
    plt.close(fig)


# ================================ main ======================================

def write_assumptions(path: Path) -> None:
    text = f"""# ASSUMPTIONS (unsupervised locks)

## Signal
- Frozen causal Daily P75 V2B long-only (`min_legs=10`, expanding P75, ATR14×3 ST).
- Signal at daily close; fill next session open; 1 tick slippage/side (Engine hardened kwargs).

## FIFO rules
- Lock: {LOT_LOCK_DAYS} calendar days (cycle lock + per-lot FIFO eligibility).
- Cycle: {CYCLE_DAYS} calendar days (~4y), flatten all, restart.
- Caps: {list(CAPS)} (0 = uncapped). When capped with no eligible FIFO lot → skip add.

## Instruments
- **MNQ_EXT**: MNQ from listing; NQ/10 splice before ~2019-05 (point value $2).
- NQ, ES, YM: native daily continuous (back-adjusted).
- NAS100: OANDA CFD daily; **no futures rolls**; overnight financing `(r - q)` with q={DIV_YIELD_NAS100:.3f}.

## Carrying costs
- Fee plans: {json.dumps(FEE_PLANS)} — **primary = {PRIMARY_FEE_PLAN}**.
- Rolls: 4/year/lot, 8 days before 3rd Friday Mar/Jun/Sep/Dec; cost = 2 sides fees + {{1,2}} tick calendar-spread slip — **primary = {PRIMARY_ROLL_SLIP} tick**.
- Continuous futures: roll basis already in back-adjusted P&L — **do not double-count (r−q)**.
- Margin: MNQ ${MARGIN['MNQ']:,.0f}; NQ ${MARGIN['NQ']:,.0f}; ES ${MARGIN['ES']:,.0f}; YM ${MARGIN['YM']:,.0f}; NAS100 {NAS100_MARGIN_PCT:.0%} notional.
- 2× margin shock when 20d realized vol ≥ expanding 90th percentile.
- Idle cash: 0% (primary) and T-bill (DTB3 FRED) case.
- Data/platform fees: ${DATA_PLATFORM_FEE:.0f}.

## Design / multiple testing
- Signal params **not swept**. Pre-registered books = 5 instruments × 3 caps = **15**.
- Fee×roll×cash cases are cost accounting layers (not alpha searches).
- Nulls: {NULL_RANDOM_DRAWS} same-count random signal draws (seed={NULL_SEED}); calendar spacing null; passive 1-lot; risk-matched passive; QQQ DCA matched cash.
- Bonferroni α=0.05/15 on null percentile claims for primary fee/roll settings.
"""
    path.write_text(text, encoding="utf-8")


def monthly_starts(df: pd.DataFrame, cycle_days: int = CYCLE_DAYS) -> List[pd.Timestamp]:
    dates = pd.to_datetime(df["date"])
    first, last = dates.min(), dates.max()
    # need cycle_days of data after start
    starts = []
    cur = pd.Timestamp(year=first.year, month=first.month, day=1)
    if cur < first:
        if cur.month == 12:
            cur = pd.Timestamp(year=cur.year + 1, month=1, day=1)
        else:
            cur = pd.Timestamp(year=cur.year, month=cur.month + 1, day=1)
    while cur + pd.Timedelta(days=cycle_days) <= last + pd.Timedelta(days=1):
        # align to first available session on/after cur
        sess = dates[dates >= cur]
        if len(sess) == 0:
            break
        s0 = sess.iloc[0]
        if s0 + pd.Timedelta(days=cycle_days) <= last + pd.Timedelta(days=1):
            starts.append(pd.Timestamp(s0))
        if cur.month == 12:
            cur = pd.Timestamp(year=cur.year + 1, month=1, day=1)
        else:
            cur = pd.Timestamp(year=cur.year, month=cur.month + 1, day=1)
    return starts


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    ap.add_argument("--null-draws", type=int, default=NULL_RANDOM_DRAWS)
    ap.add_argument("--skip-engine", action="store_true")
    args = ap.parse_args(argv)

    OUT.mkdir(parents=True, exist_ok=True)
    write_assumptions(OUT / "ASSUMPTIONS.md")
    run_id = begin_run(
        run_class="sweep",
        instrument="MULTI",
        variant_slug="daily_p75_fifo_ladder_tradovate",
        hub_path=OUT,
        notes="FIFO ladder Tradovate carry study MNQ/NQ/ES/YM/NAS100",
        engine="Engine+PaperBroker(daily_p75_fifo_ladder)+carry_sim",
    )
    try:
        tbill = load_tbill()
        qqq = load_qqq_prices()
        fee = FEE_PLANS[PRIMARY_FEE_PLAN]

        datasets = {
            "MNQ": load_mnq_extended(),
            "NQ": load_daily_csv("NQ"),
            "ES": load_daily_csv("ES"),
            "YM": load_daily_csv("YM"),
            "NAS100": load_daily_csv("NAS100"),
        }
        for k, d in datasets.items():
            d["date"] = pd.to_datetime(d["date"]).map(_to_naive)
            d2 = compute_causal_p75_signals(d)
            datasets[k] = d2
            print(
                f"Loaded {k}: {len(d2)} bars {d2['date'].min().date()}..{d2['date'].max().date()} "
                f"signals={int(d2['signal'].sum())}",
                flush=True,
            )

        # ----------------- Phase 0: Engine validation + visual charts --------
        eng_rows = []
        chart_dir = OUT / "validation_charts"
        chart_dir.mkdir(parents=True, exist_ok=True)
        if not args.skip_engine:
            for sym in ("MNQ", "NQ", "ES", "YM", "NAS100"):
                for cap in CAPS:
                    print(f"Engine validate {sym} cap={cap} ...", flush=True)
                    eng = run_engine_validate(datasets[sym], "MNQ_EXT" if sym == "MNQ" else sym, cap, OUT)
                    eng_rows.append({k: v for k, v in eng.items() if k != "fills_df"})
                    # Sim mirror for charts (full history one long multi-cycle path truncated to first cycle from first month)
                    starts = monthly_starts(datasets[sym])
                    s0 = starts[0] if starts else datasets[sym]["date"].iloc[0]
                    e0 = s0 + pd.Timedelta(days=CYCLE_DAYS) - pd.Timedelta(days=1)
                    sim = simulate_fifo_ladder(
                        datasets[sym],
                        sym,
                        start=s0,
                        end=e0,
                        max_lots=cap,
                        fee_per_side=fee["per_side"],
                        monthly_fee=fee["monthly"],
                        upfront_fee=fee["upfront"],
                        roll_slip_ticks=PRIMARY_ROLL_SLIP,
                        cash_earns_tbill=False,
                        tbill=tbill,
                        apply_nas100_financing=(sym == "NAS100"),
                        account_equity=ACCOUNT_EQUITY_SEED[sym],
                    )
                    chart_validation(
                        sim,
                        eng.get("fills_df", pd.DataFrame()),
                        chart_dir / f"{sym.lower()}_cap{cap}_ladder.png",
                        f"{sym} FIFO ladder cap={cap} | Engine errors={eng['engine_errors']} | "
                        f"Net ${sim.metrics.get('net_pnl', 0):,.0f} DD ${sim.metrics.get('max_dd', 0):,.0f}",
                    )
                    print(
                        f"  → errors={eng['engine_errors']} fills={eng['fills']} "
                        f"sim net=${sim.metrics.get('net_pnl', 0):,.0f} lots_avg={sim.metrics.get('avg_lots', 0):.2f}",
                        flush=True,
                    )
            eng_df = pd.DataFrame(eng_rows)
            eng_df.to_csv(OUT / "engine_validation.csv", index=False)
            if eng_df["engine_errors"].sum() > 0:
                print("WARNING: engine_errors > 0 — see engine_validation.csv", flush=True)
        else:
            eng_df = pd.DataFrame()

        # ----------------- Phase 1: monthly-start distributions --------------
        dist_rows = []
        per_cycle_rows = []
        for sym, d in datasets.items():
            starts = monthly_starts(d)
            n_indep = max(0, int((d["date"].max() - d["date"].min()).days // CYCLE_DAYS))
            print(f"Monthly starts {sym}: {len(starts)} overlapping; ~{n_indep} independent 4y windows", flush=True)
            for cap in CAPS:
                for s0 in starts:
                    e0 = s0 + pd.Timedelta(days=CYCLE_DAYS) - pd.Timedelta(days=1)
                    sim = simulate_fifo_ladder(
                        d,
                        sym,
                        start=s0,
                        end=e0,
                        max_lots=cap,
                        fee_per_side=fee["per_side"],
                        monthly_fee=fee["monthly"],
                        upfront_fee=fee["upfront"],
                        roll_slip_ticks=PRIMARY_ROLL_SLIP,
                        tbill=tbill,
                        apply_nas100_financing=(sym == "NAS100"),
                        account_equity=ACCOUNT_EQUITY_SEED[sym],
                    )
                    m = dict(sim.metrics)
                    m["n_indep_cycles_data"] = n_indep
                    m["n_monthly_starts"] = len(starts)
                    dist_rows.append(m)
                    per_cycle_rows.append(m)
                sub = pd.DataFrame([r for r in dist_rows if r["symbol"] == sym and r["cap"] == cap])
                if len(sub):
                    chart_distribution(
                        sub,
                        OUT / "distributions" / f"{sym.lower()}_cap{cap}_monthly_starts.png",
                        f"{sym} cap={cap} — {len(sub)} monthly 4y starts (primary costs)",
                    )

        dist_df = pd.DataFrame(dist_rows)
        dist_df.to_csv(OUT / "monthly_start_distribution.csv", index=False)

        # Summary by symbol×cap
        summary = (
            dist_df.groupby(["symbol", "cap"])
            .agg(
                n_starts=("net_pnl", "count"),
                net_med=("net_pnl", "median"),
                net_p10=("net_pnl", lambda s: s.quantile(0.10)),
                net_p90=("net_pnl", lambda s: s.quantile(0.90)),
                dd_med=("max_dd", "median"),
                ns_med=("net_dd", "median"),
                avg_lots_med=("avg_lots", "median"),
                max_lots_med=("max_lots_held", "median"),
                fifo_med=("fifo_closes", "median"),
                carry_ann_med=("carry_annual", "median"),
                carry_pct_med=("carry_annual_pct_notional", "median"),
                peak_margin_med=("peak_margin", "median"),
                margin_calls_med=("margin_calls", "median"),
            )
            .reset_index()
        )
        summary.to_csv(OUT / "summary_by_symbol_cap.csv", index=False)

        # ----------------- Phase 2: carry split sensitivity ------------------
        carry_rows = []
        for sym, d in datasets.items():
            starts = monthly_starts(d)
            s0 = starts[len(starts) // 2] if starts else d["date"].iloc[0]
            e0 = s0 + pd.Timedelta(days=CYCLE_DAYS) - pd.Timedelta(days=1)
            for cap in CAPS:
                for plan_name, plan in FEE_PLANS.items():
                    for rslip in ROLL_SLIP_TICKS_CASES:
                        for cash_tb in (False, True):
                            sim = simulate_fifo_ladder(
                                d,
                                sym,
                                start=s0,
                                end=e0,
                                max_lots=cap,
                                fee_per_side=plan["per_side"],
                                monthly_fee=plan["monthly"],
                                upfront_fee=plan["upfront"],
                                roll_slip_ticks=rslip,
                                cash_earns_tbill=cash_tb,
                                tbill=tbill,
                                apply_nas100_financing=(sym == "NAS100"),
                                account_equity=ACCOUNT_EQUITY_SEED[sym],
                            )
                            m = dict(sim.metrics)
                            m.update({"fee_plan": plan_name, "roll_slip_ticks": rslip, "cash_tbill": cash_tb})
                            carry_rows.append(m)
        carry_df = pd.DataFrame(carry_rows)
        carry_df.to_csv(OUT / "carry_sensitivity.csv", index=False)

        # ----------------- Phase 3: nulls (primary start, all symbols×caps) --
        null_rows = []
        rng = np.random.default_rng(NULL_SEED)
        for sym, d in datasets.items():
            starts = monthly_starts(d)
            if not starts:
                continue
            s0 = starts[0]
            e0 = s0 + pd.Timedelta(days=CYCLE_DAYS) - pd.Timedelta(days=1)
            window = d[(d["date"] >= s0) & (d["date"] <= e0)].reset_index(drop=True)
            n_sig = int(window["signal"].sum())
            n_bars = len(window)
            # Real
            for cap in CAPS:
                real = simulate_fifo_ladder(
                    d, sym, start=s0, end=e0, max_lots=cap,
                    fee_per_side=fee["per_side"], monthly_fee=fee["monthly"], upfront_fee=fee["upfront"],
                    roll_slip_ticks=PRIMARY_ROLL_SLIP, tbill=tbill,
                    apply_nas100_financing=(sym == "NAS100"),
                    account_equity=ACCOUNT_EQUITY_SEED[sym],
                )
                null_rows.append({"kind": "real", "symbol": sym, "cap": cap, **{k: real.metrics[k] for k in ("net_pnl", "max_dd", "net_dd")}})

                # Random same-count nulls
                nets, dds, nss = [], [], []
                for _ in range(int(args.null_draws)):
                    sig = np.zeros(len(d), dtype=bool)
                    # map window indices back
                    idx_local = rng.choice(n_bars, size=min(n_sig, n_bars), replace=False)
                    # find global positions
                    global_idx = window.index.to_numpy()[idx_local] if hasattr(window.index, "to_numpy") else idx_local
                    # window was reset — use dates
                    pick_dates = set(window["date"].iloc[idx_local])
                    sig_arr = d["date"].isin(pick_dates).to_numpy()
                    # Ensure fillable: only mark as signal if next bar exists — compute_override handles fill_i
                    sim_n = simulate_fifo_ladder(
                        d, sym, start=s0, end=e0, max_lots=cap,
                        fee_per_side=fee["per_side"], monthly_fee=fee["monthly"], upfront_fee=fee["upfront"],
                        roll_slip_ticks=PRIMARY_ROLL_SLIP, tbill=tbill,
                        apply_nas100_financing=(sym == "NAS100"),
                        account_equity=ACCOUNT_EQUITY_SEED[sym],
                        signal_override=sig_arr,
                    )
                    nets.append(sim_n.metrics["net_pnl"])
                    dds.append(sim_n.metrics["max_dd"])
                    nss.append(sim_n.metrics["net_dd"])
                nets_a, dds_a, nss_a = np.array(nets), np.array(dds), np.array(nss)
                def pct_ge(x, arr):
                    return float(100.0 * np.mean(arr <= x)) if len(arr) else np.nan
                null_rows.append({
                    "kind": "random_signal_null",
                    "symbol": sym,
                    "cap": cap,
                    "net_pnl": real.metrics["net_pnl"],
                    "max_dd": real.metrics["max_dd"],
                    "net_dd": real.metrics["net_dd"],
                    "pct_vs_null_net": pct_ge(real.metrics["net_pnl"], nets_a),
                    "pct_vs_null_dd": pct_ge(-abs(real.metrics["max_dd"]), -np.abs(dds_a)),  # less neg DD = better
                    "pct_vs_null_ns": pct_ge(real.metrics["net_dd"], nss_a),
                    "null_net_med": float(np.median(nets_a)),
                    "null_ns_med": float(np.median(nss_a)),
                    "n_draws": int(args.null_draws),
                    "n_signals": n_sig,
                })

                # Calendar null: every N trading days
                if n_sig > 0:
                    n_spacing = max(1, int(round(n_bars / max(1, n_sig))))
                    sig_cal = np.zeros(len(d), dtype=bool)
                    wdates = window["date"].tolist()
                    for i in range(0, len(wdates), n_spacing):
                        sig_cal[d["date"] == wdates[i]] = True
                    sim_c = simulate_fifo_ladder(
                        d, sym, start=s0, end=e0, max_lots=cap,
                        fee_per_side=fee["per_side"], monthly_fee=fee["monthly"], upfront_fee=fee["upfront"],
                        roll_slip_ticks=PRIMARY_ROLL_SLIP, tbill=tbill,
                        apply_nas100_financing=(sym == "NAS100"),
                        account_equity=ACCOUNT_EQUITY_SEED[sym],
                        signal_override=sig_cal,
                    )
                    null_rows.append({
                        "kind": "calendar_null",
                        "symbol": sym,
                        "cap": cap,
                        "net_pnl": sim_c.metrics["net_pnl"],
                        "max_dd": sim_c.metrics["max_dd"],
                        "net_dd": sim_c.metrics["net_dd"],
                        "spacing": n_spacing,
                        "real_net": real.metrics["net_pnl"],
                        "real_ns": real.metrics["net_dd"],
                    })

                # Passive 1-lot
                pas = simulate_passive_1lot(
                    d, sym, s0, e0,
                    fee_per_side=fee["per_side"], monthly_fee=fee["monthly"], upfront_fee=fee["upfront"],
                    roll_slip_ticks=PRIMARY_ROLL_SLIP, account_equity=ACCOUNT_EQUITY_SEED[sym],
                )
                null_rows.append({"kind": "passive_1lot", "symbol": sym, "cap": cap, **pas})

                # Risk-matched passive: hold round(avg_lots) continuously
                avg_l = max(1, int(round(real.metrics["avg_lots"])))
                pas_m = simulate_passive_1lot(
                    d, sym, s0, e0,
                    fee_per_side=fee["per_side"], monthly_fee=fee["monthly"], upfront_fee=fee["upfront"],
                    roll_slip_ticks=PRIMARY_ROLL_SLIP, account_equity=ACCOUNT_EQUITY_SEED[sym],
                )
                # scale net/dd by contracts
                null_rows.append({
                    "kind": "passive_risk_matched",
                    "symbol": sym,
                    "cap": cap,
                    "avg_lots_matched": avg_l,
                    "net_pnl": pas_m["net_pnl"] * avg_l,
                    "max_dd": pas_m["max_dd"] * avg_l,
                    "net_dd": pas_m["net_dd"],
                })

                # QQQ DCA with same cash deployed ≈ margin * avg lots as capital proxy
                # Deploy ACCOUNT equity path: buy QQQ with fee["monthly"]-irrelevant fixed contributions on signal dates
                sig_dates = window.loc[window["signal"], "date"]
                q = qqq.copy()
                contrib = ACCOUNT_EQUITY_SEED[sym] / max(1, len(sig_dates))
                shares = 0.0
                invested = 0.0
                eq_path = []
                for dt, px_row in window.iterrows():
                    dt_ = px_row["date"]
                    if dt_ in set(sig_dates) and dt_ in q.index:
                        px = float(q.loc[dt_])
                        shares += contrib / px
                        invested += contrib
                    if dt_ in q.index:
                        eq_path.append(shares * float(q.loc[dt_]))
                    else:
                        eq_path.append(shares * float(q.asof(dt_)) if len(q) else invested)
                if eq_path:
                    eq_s = pd.Series(eq_path)
                    q_net = float(eq_s.iloc[-1] - invested)
                    q_dd = float((eq_s - eq_s.cummax()).min())
                else:
                    q_net, q_dd = 0.0, 0.0
                null_rows.append({
                    "kind": "qqq_dca_same_signals",
                    "symbol": sym,
                    "cap": cap,
                    "net_pnl": round(q_net, 2),
                    "max_dd": round(q_dd, 2),
                    "net_dd": round(q_net / abs(q_dd), 3) if q_dd else 0.0,
                    "invested": round(invested, 2),
                })
            print(f"Nulls done for {sym}", flush=True)

        null_df = pd.DataFrame(null_rows)
        null_df.to_csv(OUT / "nulls_and_benchmarks.csv", index=False)

        # ----------------- Phase 4: report + email ---------------------------
        n_variants = 5 * 3  # instrument × cap primary books
        lines = [
            "# Daily P75 FIFO Ladder — Tradovate Carrying-Cost Study",
            "",
            f"Hub: `{OUT}`",
            "",
            "## Locked assumptions",
            f"See [`ASSUMPTIONS.md`](ASSUMPTIONS.md). Primary costs: **{PRIMARY_FEE_PLAN}** fee plan, **{PRIMARY_ROLL_SLIP}-tick** roll slip, idle cash **0%**.",
            f"Continuous futures: **roll basis already in back-adjusted P&L** — financing not double-counted.",
            f"NAS100 CFD uses DTB3 − q={DIV_YIELD_NAS100:.2%} overnight financing; no quarterly futures rolls.",
            "",
            "## Engine + PaperBroker validation",
        ]
        if len(eng_df):
            lines.append(f"Total `engine_error` alerts: **{int(eng_df['engine_errors'].sum())}** across {len(eng_df)} runs.")
            lines.append("")
            lines.append("| Symbol | Cap | Engine errors | Fills |")
            lines.append("|---|---:|---:|---:|")
            for _, r in eng_df.iterrows():
                lines.append(f"| {r['symbol']} | {r['cap']} | {r['engine_errors']} | {r['fills']} |")
        lines += [
            "",
            "## Independent 4-year cycle support (do not over-read overlaps)",
            "| Symbol | History | Independent 4y windows (floor) | Overlapping monthly starts |",
            "|---|---|---:|---:|",
        ]
        for sym, d in datasets.items():
            n_indep = int((d["date"].max() - d["date"].min()).days // CYCLE_DAYS)
            lines.append(f"| {sym} | {d['date'].min().date()}→{d['date'].max().date()} | {n_indep} | {len(monthly_starts(d))} |")

        lines += [
            "",
            f"## Monthly-start distribution (primary costs) — {n_variants} pre-registered books",
            "",
            "| Symbol | Cap | N starts | Net med | Net p10/p90 | DD med | Net/DD med | Avg lots | FIFO med | Carry $/yr | Carry % notional |",
            "|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|",
        ]
        for _, r in summary.iterrows():
            lines.append(
                f"| {r['symbol']} | {int(r['cap'])} | {int(r['n_starts'])} | ${r['net_med']:,.0f} | "
                f"${r['net_p10']:,.0f} / ${r['net_p90']:,.0f} | ${r['dd_med']:,.0f} | {r['ns_med']:.2f} | "
                f"{r['avg_lots_med']:.2f} | {r['fifo_med']:.0f} | ${r['carry_ann_med']:,.0f} | {r['carry_pct_med']:.3f}% |"
            )

        lines += [
            "",
            "## Null percentiles (first monthly start, random-signal null)",
            "| Symbol | Cap | Real Net | Real N/S | %ile vs random net | %ile vs random N/S | Calendar null net | Passive 1-lot net | QQQ DCA net |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for sym in datasets:
            for cap in CAPS:
                real = null_df[(null_df["kind"] == "real") & (null_df["symbol"] == sym) & (null_df["cap"] == cap)]
                rnd = null_df[(null_df["kind"] == "random_signal_null") & (null_df["symbol"] == sym) & (null_df["cap"] == cap)]
                cal = null_df[(null_df["kind"] == "calendar_null") & (null_df["symbol"] == sym) & (null_df["cap"] == cap)]
                pas = null_df[(null_df["kind"] == "passive_1lot") & (null_df["symbol"] == sym) & (null_df["cap"] == cap)]
                qq = null_df[(null_df["kind"] == "qqq_dca_same_signals") & (null_df["symbol"] == sym) & (null_df["cap"] == cap)]
                if real.empty or rnd.empty:
                    continue
                lines.append(
                    f"| {sym} | {cap} | ${float(real.iloc[0]['net_pnl']):,.0f} | {float(real.iloc[0]['net_dd']):.2f} | "
                    f"{float(rnd.iloc[0]['pct_vs_null_net']):.1f} | {float(rnd.iloc[0]['pct_vs_null_ns']):.1f} | "
                    f"${float(cal.iloc[0]['net_pnl']):,.0f} | ${float(pas.iloc[0]['net_pnl']):,.0f} | "
                    f"${float(qq.iloc[0]['net_pnl']):,.0f} |"
                )

        lines += [
            "",
            "## Multiple-testing note",
            f"- Pre-registered alpha books: **{n_variants}** (5 symbols × 3 caps). Signal definition frozen (not swept).",
            f"- Cost layers (3 fee × 2 roll-slip × 2 cash) = accounting sensitivity, not discovery.",
            f"- Random null draws: **{args.null_draws}**/book on the first full 4y start.",
            f"- For claims of edge vs random null, use Bonferroni α = 0.05/{n_variants} ≈ {0.05/n_variants:.4f} "
            f"(approx. require %ile ≳ {100*(1-0.05/n_variants):.1f} on a one-sided test).",
            "",
            "## Artifacts",
            f"- Validation charts: `{chart_dir}`",
            f"- Distributions: `{OUT / 'distributions'}`",
            f"- CSVs: `monthly_start_distribution.csv`, `summary_by_symbol_cap.csv`, `carry_sensitivity.csv`, `nulls_and_benchmarks.csv`, `engine_validation.csv`",
            "",
            "## Stance",
            "Research / carrying-cost diagnostic — **not a live promotion**. Limited independent 4y cycles "
            "(especially MNQ native without splice; NAS100 from 2016). Prefer median/p10 across monthly starts over any single path.",
        ]
        report = "\n".join(lines) + "\n"
        (OUT / "SUMMARY.md").write_text(report, encoding="utf-8")
        (OUT / "EMAIL.txt").write_text(report, encoding="utf-8")
        (OUT / "RUN_COMPLETE.json").write_text(
            json.dumps({"ok": True, "hub": str(OUT), "n_variants": n_variants}, indent=2),
            encoding="utf-8",
        )

        # Summary comparison chart
        fig, ax = plt.subplots(figsize=(12, 5.5))
        plot_df = summary.copy()
        plot_df["label"] = plot_df["symbol"] + " c" + plot_df["cap"].astype(int).astype(str)
        ax.bar(range(len(plot_df)), plot_df["ns_med"], color="#2e86c1")
        ax.set_xticks(range(len(plot_df)))
        ax.set_xticklabels(plot_df["label"], rotation=45, ha="right", fontsize=8)
        ax.set_ylabel("Median Net/DD across monthly starts")
        ax.set_title("Daily P75 FIFO Ladder — Median Net/DD by Symbol×Cap (primary Tradovate costs)", fontweight="bold")
        ax.grid(True, axis="y", alpha=0.25)
        fig.tight_layout()
        sum_png = OUT / "summary_netdd_by_book.png"
        fig.savefig(sum_png, dpi=140)
        plt.close(fig)

        complete_run(run_id, notes=f"hub={OUT}; n_variants={n_variants}", meta={"hub": str(OUT), "n_variants": n_variants})
        if args.email:
            atts = [str(sum_png)]
            # attach a few validation charts
            for p in sorted(chart_dir.glob("*_cap10_ladder.png"))[:5]:
                atts.append(str(p))
            send_email(
                subject="potions: Daily P75 FIFO Ladder Tradovate carry study complete (MNQ/NQ/ES/YM/NAS100)",
                body=report,
                to=args.to,
                attachments=atts,
            )
        print(report)
        return 0
    except Exception:
        tb = traceback.format_exc()
        fail_run(run_id, notes=tb[-1500:])
        (OUT / "FAILED.txt").write_text(tb, encoding="utf-8")
        try:
            send_email(
                subject="potions: Daily P75 FIFO Ladder study FAILED",
                body=tb[-4000:],
                to=args.to if argv is None else "tshepok13@gmail.com",
            )
        except Exception:
            pass
        print(tb)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
