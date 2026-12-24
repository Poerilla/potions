"""Equity-adapted high-probability analysis for SPMO + Top1 (S3_retain_0).

Futures/FX HP looks at campaign win-rate / size-up gates. Equities here are a
contribution sleeve, so the analogue is:

1. Year-over-year holding returns of Rank1 (Top1) and Rank2 (runner)
2. What happens if the runner is sized up inside the satellite sleeve
3. Contribution / entry timing as the equity HP surface:
   - annual Jan lump vs monthly DCA vs other calendar months
   - wait for Rank1 year-ORB (Jan–Mar range) break before Top1 buy
   - SMA150 submerged → park Top1 contribution in SPMO (or sit out size-up)
   - conditional Top1 sleeve size-up when Rank1 starts above SMA150 / after ORB

Research only. Yahoo daily. Unitized TWR / CF-MDD. Not a promotion gate.

Usage::

  python -m live.equity_top1_hp_analysis --email
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import log_run
from .top1_leader_failure_rotation_study import CORRUPT
from .top1_protective_stop_robustness import get_store, sp500_picks_1_2

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "spmo_top1_s3_retain0_hp_analysis"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"

ANNUAL = 10_000.0
COST = 0.0015
# YoY Rank1/Rank2 holding board can use full picks history (SP500 annual leaders).
YOY_START_Y = 2010
# Portfolio / SPMO sleeve sims stay on actual SPMO history.
PORTFOLIO_START_Y = 2016
START_Y = PORTFOLIO_START_Y  # backward-compat alias
CORE = "SPMO"


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def pct(v: float) -> str:
    if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
        return "n/a"
    return "%+.1f%%" % (100.0 * v)


def money(v: float) -> str:
    return "$%s%.0f" % ("-" if v < 0 else "", abs(v))


def load_picks(*, exclude_corrupt: bool = True) -> Tuple[Dict[int, str], Dict[int, str]]:
    p1, p2 = sp500_picks_1_2()
    out1, out2 = {}, {}
    for y, tk in p1.items():
        if exclude_corrupt and ("sp500", y, tk) in CORRUPT:
            continue
        if tk:
            out1[int(y)] = tk
            out2[int(y)] = p2.get(int(y), "") or ""
    return out1, out2


def is_corrupt_year(y: int, tk: str) -> bool:
    return ("sp500", int(y), tk) in CORRUPT


def master_cal(stores, start: pd.Timestamp, end: pd.Timestamp) -> pd.DatetimeIndex:
    s = get_store(CORE, stores)
    d = s[(s["date"] >= start) & (s["date"] <= end)]["date"]
    return pd.DatetimeIndex(pd.to_datetime(d).values)


def px_series(tk: str, stores, cal: pd.DatetimeIndex) -> pd.Series:
    s = get_store(tk, stores)
    if s is None:
        return pd.Series(np.nan, index=cal)
    return s.set_index("date")["close"].reindex(cal).ffill()


def avg_px(tk: str, stores, dt: pd.Timestamp) -> Optional[float]:
    s = get_store(tk, stores)
    if s is None:
        return None
    y = s[s["date"] >= dt].head(1)
    if y.empty:
        return None
    r = y.iloc[0]
    return float((r["open"] + r["high"] + r["low"] + r["close"]) / 4.0)


def first_session(cal: pd.DatetimeIndex, y: int, month: int = 1) -> Optional[pd.Timestamp]:
    pos = cal.searchsorted(pd.Timestamp(y, month, 1))
    if pos >= len(cal):
        return None
    dt = pd.Timestamp(cal[pos])
    if dt.year != y:
        return None
    return dt


def hold_twr(tk: str, stores, y: int, start_dt: Optional[pd.Timestamp] = None) -> float:
    if not tk:
        return float("nan")
    s = get_store(tk, stores)
    if s is None or s.empty:
        return float("nan")
    d = s.copy()
    d["date"] = pd.to_datetime(d["date"])
    lo = start_dt if start_dt is not None else pd.Timestamp(y, 1, 1)
    hi = pd.Timestamp(y, 12, 31)
    sub = d[(d["date"] >= lo) & (d["date"] <= hi)]
    if len(sub) < 2:
        return float("nan")
    p0 = float(sub.iloc[0]["close"])
    p1 = float(sub.iloc[-1]["close"])
    return (p1 / p0 - 1.0) if p0 > 0 else float("nan")


def year_orb_break_date(tk: str, stores, y: int) -> Optional[pd.Timestamp]:
    """First close above Jan–Mar high after Mar (close-confirmed ORB break)."""
    s = get_store(tk, stores)
    if s is None:
        return None
    d = s.copy()
    d["date"] = pd.to_datetime(d["date"])
    orb = d[(d["date"] >= pd.Timestamp(y, 1, 1)) & (d["date"] <= pd.Timestamp(y, 3, 31))]
    if len(orb) < 5:
        return None
    hi = float(orb["high"].max())
    post = d[(d["date"] > pd.Timestamp(y, 3, 31)) & (d["date"] <= pd.Timestamp(y, 12, 31))]
    hit = post[post["close"] > hi]
    if hit.empty:
        return None
    return pd.Timestamp(hit.iloc[0]["date"])


def sma_state_at(tk: str, stores, dt: pd.Timestamp, window: int = 150) -> Dict[str, float]:
    s = get_store(tk, stores)
    if s is None:
        return {"above": float("nan"), "sma": float("nan"), "px": float("nan"), "submerged": float("nan")}
    d = s[s["date"] <= dt].tail(window + 5)
    if len(d) < window:
        return {"above": float("nan"), "sma": float("nan"), "px": float("nan"), "submerged": float("nan")}
    sma = float(d["close"].tail(window).mean())
    px = float(d.iloc[-1]["close"])
    above = 1.0 if px >= sma else 0.0
    return {"above": above, "sma": sma, "px": px, "submerged": 1.0 - above}


# --------------------------------------------------------------------------- portfolio sim
@dataclass
class SleeveSpec:
    """Contribution split at each funding event."""

    label: str
    core_frac: float
    r1_frac: float
    r2_frac: float = 0.0
    # timing
    schedule: str = "annual_jan"  # annual_jan|annual_month|monthly_dca|orb_break|sma_gate
    month: int = 1
    # gates / size-up
    top1_gate: str = "none"  # none|sma150_above|orb_break_only
    sizeup_when: str = "none"  # none|sma150_above|orb_formed
    sizeup_r1: float = 0.6  # Top1 frac when size-up fires (core takes residual)


def metrics_from_daily(daily: pd.DataFrame) -> Dict[str, float]:
    start_nav = float(daily.iloc[0]["unit_nav"])
    end_nav = float(daily.iloc[-1]["unit_nav"])
    years = max((daily.iloc[-1]["date"] - daily.iloc[0]["date"]).days / 365.25, 1e-9)
    twr = (end_nav / start_nav) ** (1.0 / years) - 1.0 if start_nav > 0 else float("nan")
    mdd = float((daily["unit_nav"] / daily["unit_nav"].cummax() - 1.0).min())
    r = daily["unit_nav"].pct_change().dropna()
    sharpe = float(r.mean() / r.std() * math.sqrt(252)) if len(r) > 5 and r.std() > 0 else float("nan")
    return {
        "final_equity": float(daily.iloc[-1]["equity"]),
        "contributed": float(daily.iloc[-1]["contributed"]),
        "net_gains": float(daily.iloc[-1]["equity"] - daily.iloc[-1]["contributed"]),
        "twr_cagr": twr,
        "cf_mdd": mdd,
        "calmar": (twr / abs(mdd)) if mdd and abs(mdd) > 1e-12 else float("nan"),
        "sharpe": sharpe,
        "r1_wt_end": float(daily.iloc[-1]["r1_value"] / daily.iloc[-1]["equity"])
        if float(daily.iloc[-1]["equity"]) > 0
        else float("nan"),
        "r2_wt_end": float(daily.iloc[-1]["r2_value"] / daily.iloc[-1]["equity"])
        if float(daily.iloc[-1]["equity"]) > 0
        else float("nan"),
        "core_wt_end": float(daily.iloc[-1]["core_value"] / daily.iloc[-1]["equity"])
        if float(daily.iloc[-1]["equity"]) > 0
        else float("nan"),
    }


def yearly_twr(daily: pd.DataFrame) -> pd.DataFrame:
    d = daily.copy()
    d["year"] = d["date"].dt.year
    ye = d.groupby("year").tail(1).set_index("year")
    ys = d.groupby("year").head(1).set_index("year")
    years = sorted(ye.index.astype(int))
    rows = []
    for i, y in enumerate(years):
        if i == 0:
            sn = float(ys.loc[y]["unit_nav"])
        else:
            sn = float(ye.loc[years[i - 1]]["unit_nav"])
        en = float(ye.loc[y]["unit_nav"])
        rows.append({"year": y, "twr": en / sn - 1.0 if sn > 0 else float("nan")})
    return pd.DataFrame(rows)


def simulate(
    spec: SleeveSpec,
    stores,
    cal: pd.DatetimeIndex,
    p1: Dict[int, str],
    p2: Dict[int, str],
    years: Sequence[int],
) -> Tuple[pd.DataFrame, Dict[str, float]]:
    needed = {CORE} | {p1[y] for y in years if y in p1} | {p2[y] for y in years if y in p2 and p2[y]}
    px = {tk: px_series(tk, stores, cal) for tk in needed if tk}

    core_sh = 0.0
    r1_tk: Optional[str] = None
    r1_sh = 0.0
    r2_tk: Optional[str] = None
    r2_sh = 0.0
    cash = 0.0
    units = 0.0
    contributed = 0.0
    pending_top1 = 0.0  # cash reserved for delayed Top1 entry
    pending_year: Optional[int] = None
    rows = []

    # precompute event dates
    annual_events: Dict[int, pd.Timestamp] = {}
    for y in years:
        if spec.schedule == "annual_month":
            dt = first_session(cal, y, spec.month)
        else:
            dt = first_session(cal, y, 1)
        if dt is not None:
            annual_events[y] = dt

    monthly_events: Dict[Tuple[int, int], pd.Timestamp] = {}
    if spec.schedule == "monthly_dca":
        for y in years:
            for m in range(1, 13):
                dt = first_session(cal, y, m)
                if dt is not None:
                    monthly_events[(y, m)] = dt

    orb_dates = {y: year_orb_break_date(p1.get(y, ""), stores, y) for y in years}

    def price(tk, dt):
        s = px.get(tk)
        if s is None:
            return np.nan
        v = s.get(dt, np.nan)
        return float(v) if pd.notna(v) else np.nan

    def mtm(dt):
        cv = core_sh * price(CORE, dt) if core_sh > 0 else 0.0
        if not np.isfinite(cv):
            cv = 0.0
        v1 = r1_sh * price(r1_tk, dt) if (r1_tk and r1_sh > 0) else 0.0
        if not np.isfinite(v1):
            v1 = 0.0
        v2 = r2_sh * price(r2_tk, dt) if (r2_tk and r2_sh > 0) else 0.0
        if not np.isfinite(v2):
            v2 = 0.0
        return cv, v1, v2, cash + pending_top1

    def buy_core(dollars, dt):
        nonlocal core_sh, cash
        p = price(CORE, dt)
        if not np.isfinite(p) or p <= 0 or dollars <= 0:
            cash += max(dollars, 0.0)
            return
        core_sh += dollars / (p * (1 + COST))
        cash -= dollars

    def buy_name(tk: str, dollars: float, dt: pd.Timestamp, which: str):
        nonlocal r1_sh, r1_tk, r2_sh, r2_tk, cash
        if not tk or dollars <= 0:
            return
        ap = avg_px(tk, stores, dt)
        if not ap or ap <= 0:
            cash += dollars
            return
        sh = dollars / (ap * (1 + COST))
        if which == "r1":
            if r1_tk == tk:
                r1_sh += sh
            else:
                # rotate: sell old into cash already handled by caller
                r1_tk = tk
                r1_sh = sh
            cash -= dollars
        else:
            if r2_tk == tk:
                r2_sh += sh
            else:
                r2_tk = tk
                r2_sh = sh
            cash -= dollars

    def sell_rotation(dt, which: str):
        nonlocal r1_sh, r1_tk, r2_sh, r2_tk, cash
        if which == "r1" and r1_tk and r1_sh > 0:
            p = price(r1_tk, dt)
            if np.isfinite(p):
                cash += r1_sh * p * (1 - COST)
            r1_sh = 0.0
            r1_tk = None
        if which == "r2" and r2_tk and r2_sh > 0:
            p = price(r2_tk, dt)
            if np.isfinite(p):
                cash += r2_sh * p * (1 - COST)
            r2_sh = 0.0
            r2_tk = None

    def deploy_contribution(amt: float, dt: pd.Timestamp, y: int, *, rotate: bool):
        nonlocal pending_top1, pending_year, cash, contributed, units
        cv, v1, v2, cpend = mtm(dt)
        v_before = cv + v1 + v2 + cash  # cash already includes pending before we add
        # strip pending from mtm cash for nav base — pending is still asset
        nav = (v_before / units) if units > 0 else 1.0
        contributed += amt
        units += amt / nav
        cash += amt

        tk1 = p1.get(y, "")
        tk2 = p2.get(y, "") if spec.r2_frac > 0 else ""

        # decide fractions (size-up)
        cf, f1, f2 = spec.core_frac, spec.r1_frac, spec.r2_frac
        sizeup = False
        if spec.sizeup_when == "sma150_above" and tk1:
            st = sma_state_at(tk1, stores, dt, 150)
            if st["above"] == 1.0:
                sizeup = True
        elif spec.sizeup_when == "orb_formed" and orb_dates.get(y) is not None:
            # year already has / will have ORB; at funding time use whether ORB already broke
            od = orb_dates.get(y)
            if od is not None and dt >= od:
                sizeup = True
        if sizeup:
            f1 = spec.sizeup_r1
            f2 = spec.r2_frac  # keep runner sleeve if any
            cf = max(0.0, 1.0 - f1 - f2)

        # gate: park Top1 dollars in SPMO or delay
        gate_ok = True
        if spec.top1_gate == "sma150_above" and tk1:
            st = sma_state_at(tk1, stores, dt, 150)
            gate_ok = st["above"] == 1.0
        elif spec.top1_gate == "orb_break_only":
            od = orb_dates.get(y)
            gate_ok = od is not None and dt >= od

        if rotate:
            # full recycle of prior satellite into new names (retain_0 analogue)
            if r1_tk and r1_tk != tk1:
                sell_rotation(dt, "r1")
            if r2_tk and r2_tk != tk2:
                sell_rotation(dt, "r2")

        # Split: core takes its contribution slice; satellite gets recycled + its slices.
        # Gate fail = steer *new contribution* Top1 dollars into SPMO, but still recycle
        # the existing satellite into the new Rank1 (don't liquidate the book into SPMO).
        contrib_core = amt * cf
        contrib_r1 = amt * f1
        contrib_r2 = amt * f2
        if not gate_ok:
            contrib_core += contrib_r1
            contrib_r1 = 0.0

        buy_core(contrib_core, dt)

        if rotate:
            residual = max(cash, 0.0)  # recycled proceeds + satellite contribution slices
            sat = f1 + f2
            if sat <= 0:
                if cash > 0:
                    c = cash
                    buy_core(c, dt)
            else:
                # Recycled capital follows sleeve targets even when contrib gate fails.
                r1_part = residual * (f1 / sat)
                r2_part = residual - r1_part
                # If contrib_r1 was steered to core, residual still includes only f1/(f1+f2)
                # of post-core cash — which still has recycled + contrib_r2 (+ contrib_r1 if gate ok).
                delay_orb = spec.schedule == "orb_break" and (
                    orb_dates.get(y) is None or dt < orb_dates[y]
                )
                if delay_orb:
                    pending_top1 += r1_part
                    pending_year = y
                    cash -= r1_part
                elif tk1 and r1_part > 0:
                    buy_name(tk1, r1_part, dt, "r1")
                elif r1_part > 0:
                    buy_core(r1_part, dt)
                if tk2 and r2_part > 0:
                    buy_name(tk2, r2_part, dt, "r2")
                elif r2_part > 0:
                    buy_core(r2_part, dt)
        else:
            # contribution-only (monthly DCA between January rotations)
            delay_orb = spec.schedule == "orb_break" and (
                orb_dates.get(y) is None or dt < orb_dates[y]
            )
            if delay_orb and contrib_r1 > 0:
                pending_top1 += contrib_r1
                pending_year = y
                cash -= contrib_r1
            elif tk1 and contrib_r1 > 0:
                buy_name(tk1, contrib_r1, dt, "r1")
            elif contrib_r1 > 0:
                buy_core(contrib_r1, dt)
            if tk2 and contrib_r2 > 0:
                buy_name(tk2, contrib_r2, dt, "r2")
            elif contrib_r2 > 0:
                buy_core(contrib_r2, dt)

    def try_release_pending(dt: pd.Timestamp):
        nonlocal pending_top1, pending_year, cash
        if pending_top1 <= 0 or pending_year is None:
            return
        y = pending_year
        od = orb_dates.get(y)
        if od is None:
            # never broke — park in core at year-end handled elsewhere
            return
        if dt < od:
            return
        tk1 = p1.get(y, "")
        cash += pending_top1
        amt = pending_top1
        pending_top1 = 0.0
        pending_year = None
        if tk1:
            buy_name(tk1, amt, dt, "r1")
        else:
            buy_core(amt, dt)

    last_rotate_year: Optional[int] = None

    for dt in cal:
        y = int(dt.year)
        try_release_pending(dt)

        # year-end: if orb never broke, dump pending into core
        if pending_top1 > 0 and pending_year is not None and y > pending_year:
            cash += pending_top1
            buy_core(pending_top1, dt)
            pending_top1 = 0.0
            pending_year = None

        funded = False
        rotate = False

        if spec.schedule == "monthly_dca":
            key = (y, int(dt.month))
            if monthly_events.get(key) == dt and y in p1:
                # rotate on first January contribution of the year
                rotate = last_rotate_year != y and int(dt.month) == 1
                if rotate:
                    last_rotate_year = y
                deploy_contribution(ANNUAL / 12.0, dt, y, rotate=rotate)
                funded = True
        elif spec.schedule in ("annual_jan", "annual_month", "orb_break", "sma_gate"):
            # sma_gate uses annual jan funding with gate
            ev = annual_events.get(y)
            if ev == dt and y in p1:
                rotate = True
                last_rotate_year = y
                deploy_contribution(ANNUAL, dt, y, rotate=True)
                funded = True

        cv, v1, v2, ctot = mtm(dt)
        eq = cv + v1 + v2 + cash  # pending already in cash after try_release; if still pending it's in cash? 
        # pending_top1 is NOT in cash — add it
        eq = cv + v1 + v2 + cash + pending_top1
        nav = (eq / units) if units > 0 else 1.0
        rows.append(
            {
                "date": dt,
                "equity": eq,
                "unit_nav": nav,
                "contributed": contributed,
                "core_value": cv,
                "r1_value": v1,
                "r2_value": v2,
                "cash": cash + pending_top1,
                "pending_top1": pending_top1,
            }
        )

    daily = pd.DataFrame(rows)
    return daily, metrics_from_daily(daily)


# --------------------------------------------------------------------------- analysis boards
def rank_yoy_board(stores, p1, p2, years) -> pd.DataFrame:
    rows = []
    for y in years:
        tk1 = p1.get(y, "")
        tk2 = p2.get(y, "")
        corrupt = is_corrupt_year(y, tk1)
        r1 = hold_twr(tk1, stores, y)
        r2 = hold_twr(tk2, stores, y)
        ew = np.nanmean([r1, r2]) if (np.isfinite(r1) or np.isfinite(r2)) else float("nan")
        # size-up runner: 70% Rank1 / 30% Rank2 equal-risk blend of holding returns
        blend70 = 0.7 * r1 + 0.3 * r2 if np.isfinite(r1) and np.isfinite(r2) else float("nan")
        blend50 = 0.5 * r1 + 0.5 * r2 if np.isfinite(r1) and np.isfinite(r2) else float("nan")
        rows.append(
            {
                "year": y,
                "rank1": tk1,
                "rank1_twr": r1,
                "rank2": tk2,
                "rank2_twr": r2,
                "gap_r1_minus_r2": r1 - r2 if np.isfinite(r1) and np.isfinite(r2) else float("nan"),
                "top2_ew_twr": ew,
                "top2_70_30_twr": blend70,
                "top2_50_50_twr": blend50,
                "r1_beat_r2": 1 if (np.isfinite(r1) and np.isfinite(r2) and r1 > r2) else 0,
                "corrupt": int(corrupt),
            }
        )
    return pd.DataFrame(rows)


def condition_features(stores, p1, p2, years) -> pd.DataFrame:
    rows = []
    for y in years:
        tk1 = p1.get(y, "")
        tk2 = p2.get(y, "")
        jan = pd.Timestamp(y, 1, 2)
        # approx first session via store
        s = get_store(tk1, stores) if tk1 else None
        if s is not None:
            sub = s[s["date"] >= pd.Timestamp(y, 1, 1)]
            jan = pd.Timestamp(sub.iloc[0]["date"]) if len(sub) else jan
        st = sma_state_at(tk1, stores, jan, 150) if tk1 else {}
        st200 = sma_state_at(tk1, stores, jan, 200) if tk1 else {}
        od = year_orb_break_date(tk1, stores, y) if tk1 else None
        r1 = hold_twr(tk1, stores, y)
        r1_from_orb = hold_twr(tk1, stores, y, start_dt=od) if od is not None else float("nan")
        r2 = hold_twr(tk2, stores, y)
        # Jan–Mar OR width as % of mid
        orb_width = float("nan")
        if s is not None:
            orb = s[(s["date"] >= pd.Timestamp(y, 1, 1)) & (s["date"] <= pd.Timestamp(y, 3, 31))]
            if len(orb) >= 5:
                hi, lo = float(orb["high"].max()), float(orb["low"].min())
                mid = 0.5 * (hi + lo)
                orb_width = (hi - lo) / mid if mid > 0 else float("nan")
        rows.append(
            {
                "year": y,
                "rank1": tk1,
                "rank2": tk2,
                "rank1_twr": r1,
                "rank2_twr": r2,
                "rank1_from_orb_twr": r1_from_orb,
                "sma150_above_jan": st.get("above", float("nan")),
                "sma150_submerged_jan": st.get("submerged", float("nan")),
                "sma200_above_jan": st200.get("above", float("nan")),
                "orb_broke": 1.0 if od is not None else 0.0,
                "orb_break_date": str(od.date()) if od is not None else "",
                "orb_width": orb_width,
                "orb_width_q": "",  # filled below
            }
        )
    df = pd.DataFrame(rows)
    if df["orb_width"].notna().sum() >= 4:
        try:
            df["orb_width_q"] = pd.qcut(df["orb_width"], 2, labels=["narrow", "wide"])
        except Exception:
            df["orb_width_q"] = ""
    return df


def condition_lift(feat: pd.DataFrame) -> pd.DataFrame:
    """Bucket lift of Rank1 hold TWR vs baseline — diagnostic only."""
    base = float(feat["rank1_twr"].mean())
    rows = []

    def add(name, mask):
        sub = feat.loc[mask]
        if len(sub) < 2:
            return
        m = float(sub["rank1_twr"].mean())
        rows.append(
            {
                "condition": name,
                "n": int(len(sub)),
                "mean_rank1_twr": m,
                "lift_vs_base": m - base,
                "hit_rate_pos": float((sub["rank1_twr"] > 0).mean()),
                "years": ",".join(str(int(x)) for x in sub["year"].tolist()),
            }
        )

    add("sma150_above_jan", feat["sma150_above_jan"] == 1.0)
    add("sma150_submerged_jan", feat["sma150_submerged_jan"] == 1.0)
    add("sma200_above_jan", feat["sma200_above_jan"] == 1.0)
    add("orb_broke", feat["orb_broke"] == 1.0)
    add("orb_never_broke", feat["orb_broke"] == 0.0)
    if "orb_width_q" in feat.columns:
        for q in feat["orb_width_q"].dropna().unique():
            add("orb_width_%s" % q, feat["orb_width_q"] == q)
    # Rank2 also positive (both momentum names working)
    both = feat["rank1_twr"].notna() & feat["rank2_twr"].notna()
    add("rank2_also_positive", both & (feat["rank2_twr"] > 0))
    add("rank2_negative", both & (feat["rank2_twr"] <= 0))
    rows.append(
        {
            "condition": "BASELINE_all_years",
            "n": int(len(feat)),
            "mean_rank1_twr": base,
            "lift_vs_base": 0.0,
            "hit_rate_pos": float((feat["rank1_twr"] > 0).mean()),
            "years": "all",
        }
    )
    return pd.DataFrame(rows).sort_values("lift_vs_base", ascending=False)


def write_charts(
    rank: pd.DataFrame,
    board: pd.DataFrame,
    timing: pd.DataFrame,
    feat: pd.DataFrame,
) -> None:
    CHARTS.mkdir(parents=True, exist_ok=True)

    fig, ax = plt.subplots(figsize=(11, 5.5))
    x = rank["year"].astype(int)
    w = 0.27
    ax.bar(x - w, rank["rank1_twr"] * 100, width=w, label="Rank1", color="#0f766e")
    ax.bar(x, rank["rank2_twr"] * 100, width=w, label="Rank2", color="#9333ea")
    ax.bar(x + w, rank["top2_50_50_twr"] * 100, width=w, label="Top2 50/50", color="#b45309")
    ax.axhline(0, color="black", lw=0.8)
    ax.set_ylabel("Holding-year TWR %")
    ax.set_title("Rank1 vs Rank2 vs Top2 equal-weight (YoY)")
    ax.legend()
    ax.grid(True, axis="y", alpha=0.3)
    fig.tight_layout()
    fig.savefig(CHARTS / "rank1_rank2_top2_yoy.png", dpi=140)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(10, 5))
    b = board.sort_values("twr_cagr", ascending=True)
    ax.barh(b["label"], b["twr_cagr"] * 100, color="#0f766e")
    ax.set_xlabel("TWR CAGR %")
    ax.set_title("Runner size-up + baseline portfolio board")
    ax.grid(True, axis="x", alpha=0.3)
    fig.tight_layout()
    fig.savefig(CHARTS / "runner_sizeup_board.png", dpi=140)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(10, 5))
    t = timing.sort_values("twr_cagr", ascending=True)
    ax.barh(t["label"], t["twr_cagr"] * 100, color="#1d4ed8")
    ax.set_xlabel("TWR CAGR %")
    ax.set_title("Contribution / entry timing board (equity HP)")
    ax.grid(True, axis="x", alpha=0.3)
    fig.tight_layout()
    fig.savefig(CHARTS / "contribution_timing_board.png", dpi=140)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(10, 5))
    colors = ["#0f766e" if v == 1 else "#b91c1c" for v in feat["sma150_above_jan"].fillna(0)]
    ax.scatter(feat["year"], feat["rank1_twr"] * 100, c=colors, s=80, zorder=3)
    for _, r in feat.iterrows():
        ax.annotate(str(r["rank1"]), (r["year"], r["rank1_twr"] * 100), fontsize=8, xytext=(4, 4), textcoords="offset points")
    ax.axhline(0, color="black", lw=0.8)
    ax.set_title("Rank1 hold TWR (green=SMA150 above at Jan, red=submerged)")
    ax.set_ylabel("Hold TWR %")
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(CHARTS / "rank1_sma_gate_scatter.png", dpi=140)
    plt.close(fig)


def write_summary(
    out: Path,
    rank: pd.DataFrame,
    board: pd.DataFrame,
    timing: pd.DataFrame,
    feat: pd.DataFrame,
    lift: pd.DataFrame,
) -> str:
    lines = [
        "# Equity-adapted HP analysis — S3_retain_0 (SPMO 60 / Top1 rotation)",
        "",
        "Hub: `%s`" % out,
        "",
        "Futures HP = campaign WR + size-up nulls. **Equity HP** here = Rank1/Rank2 YoY edge, "
        "runner size-up inside the satellite, and contribution/entry timing (DCA, month, year-ORB, SMA).",
        "",
        "**Research / diagnostic only. Not a promotion gate.** "
        "YoY board = %d–%d picks history; portfolio sims stay on SPMO from %d."
        % (int(rank["year"].min()), int(rank["year"].max()), PORTFOLIO_START_Y),
        "",
        "## 1. Year-over-year individual stock returns (Rank1 vs Rank2)",
        "",
        "| Year | Rank1 | Hold TWR | Rank2 | Hold TWR | Gap | Top2 50/50 | Top2 70/30 | Note |",
        "|---:|---|---:|---|---:|---:|---:|---:|---|",
    ]
    for _, r in rank.iterrows():
        note = "CORRUPT EP ticker-reuse" if int(r.get("corrupt", 0) or 0) else ""
        lines.append(
            "| %d | %s | %s | %s | %s | %s | %s | %s | %s |"
            % (
                int(r["year"]),
                r["rank1"],
                pct(float(r["rank1_twr"])),
                r["rank2"],
                pct(float(r["rank2_twr"])),
                pct(float(r["gap_r1_minus_r2"])),
                pct(float(r["top2_50_50_twr"])),
                pct(float(r["top2_70_30_twr"])),
                note,
            )
        )
    clean = rank[rank["corrupt"] != 1] if "corrupt" in rank.columns else rank
    post16 = rank[rank["year"] >= PORTFOLIO_START_Y]
    miss = clean[clean["r1_beat_r2"] == 0]
    miss_txt = ", ".join(
        "%d %s>%s" % (int(r.year), r.rank2, r.rank1) for _, r in miss.iterrows()
    ) or "none"
    n_clean = len(clean)
    n_beat = int(clean["r1_beat_r2"].sum()) if n_clean else 0
    lines += [
        "",
        "- Rank1 beat Rank2 (excl. corrupt): **%d / %d**" % (n_beat, n_clean),
        "- Mean Rank1 hold (excl. corrupt): **%s** | Rank2: **%s** | Top2 50/50: **%s** | Top2 70/30: **%s**"
        % (
            pct(float(clean["rank1_twr"].mean())),
            pct(float(clean["rank2_twr"].mean())),
            pct(float(clean["top2_50_50_twr"].mean())),
            pct(float(clean["top2_70_30_twr"].mean())),
        ),
        "- SPMO-era subset (%d–%d): Rank1 mean **%s** | Rank2 **%s** | Rank1 wins **%d/%d**"
        % (
            PORTFOLIO_START_Y,
            int(post16["year"].max()) if len(post16) else PORTFOLIO_START_Y,
            pct(float(post16["rank1_twr"].mean())) if len(post16) else "n/a",
            pct(float(post16["rank2_twr"].mean())) if len(post16) else "n/a",
            int(post16["r1_beat_r2"].sum()) if len(post16) else 0,
            len(post16),
        ),
        "- **2010 EP** is flagged CORRUPT (ticker reuse; real El Paso acquired) — shown for history, "
        "excluded from means / win-rate.",
        "",
        "### What sizing up the runner does (stock-level)",
        "",
        "- Pure Rank1 mean hold is highest; blending Rank2 **dilutes** average return in this sample "
        "(Rank2 trails in %d/%d clean years)." % (n_beat, n_clean),
        "- Blending helps the **miss years**: %s." % miss_txt,
        "- So runner size-up is a **variance / regret hedge**, not an expected-return upgrade.",
        "",
        "## 2. Portfolio board — runner size-up inside S3-style book",
        "",
        "| Strategy | Final | TWR | CF-MDD | Calmar | Sharpe | R1 wt | R2 wt |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in board.sort_values("twr_cagr", ascending=False).iterrows():
        lines.append(
            "| %s | %s | %s | %s | %.2f | %.2f | %s | %s |"
            % (
                r["label"],
                money(float(r["final_equity"])),
                pct(float(r["twr_cagr"])),
                pct(float(r["cf_mdd"])),
                float(r["calmar"]),
                float(r["sharpe"]),
                pct(float(r["r1_wt_end"])),
                pct(float(r["r2_wt_end"])),
            )
        )
    lines += [
        "",
        "## 3. Equity HP surface — contribution / entry timing",
        "",
        "| Variant | Final | TWR | CF-MDD | Calmar | Sharpe |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for _, r in timing.sort_values("twr_cagr", ascending=False).iterrows():
        lines.append(
            "| %s | %s | %s | %s | %.2f | %.2f |"
            % (
                r["label"],
                money(float(r["final_equity"])),
                pct(float(r["twr_cagr"])),
                pct(float(r["cf_mdd"])),
                float(r["calmar"]),
                float(r["sharpe"]),
            )
        )
    lines += [
        "",
        "## 4. Condition lift on Rank1 holding-year TWR (diagnostic)",
        "",
        "| Condition | N | Mean Rank1 TWR | Lift vs base | +year hit |",
        "|---|---:|---:|---:|---:|",
    ]
    for _, r in lift.iterrows():
        lines.append(
            "| %s | %d | %s | %s | %.0f%% |"
            % (
                r["condition"],
                int(r["n"]),
                pct(float(r["mean_rank1_twr"])),
                pct(float(r["lift_vs_base"])),
                100.0 * float(r["hit_rate_pos"]),
            )
        )
    lines += [
        "",
        "## 5. Feature tape (for audit)",
        "",
        "| Year | Rank1 | TWR | SMA150↑ Jan | ORB broke | ORB date | From-ORB TWR | Rank2 TWR |",
        "|---:|---|---:|---:|---:|---|---:|---:|",
    ]
    for _, r in feat.iterrows():
        lines.append(
            "| %d | %s | %s | %s | %s | %s | %s | %s |"
            % (
                int(r["year"]),
                r["rank1"],
                pct(float(r["rank1_twr"])),
                "Y" if r["sma150_above_jan"] == 1 else "N",
                "Y" if r["orb_broke"] == 1 else "N",
                r["orb_break_date"] or "—",
                pct(float(r["rank1_from_orb_twr"])),
                pct(float(r["rank2_twr"])),
            )
        )
    lines += [
        "",
        "## Stance",
        "",
        "- **Keep S3_retain_0 baseline** (Jan annual, Rank1-only satellite) as the research primary.",
        "- Runner size-up **reduces** full-sample TWR but softens Rank1 miss years — optional regret hedge, not HP edge.",
        "- **Jan lump ≈ monthly DCA** on TWR; delaying the annual buy to Apr/Jul/Oct or waiting for year-ORB "
        "**destroys** most of the edge (Rank1 from-ORB TWR << full-year hold).",
        "- SMA150 contrib-gate (park new Top1 dollars in SPMO when submerged) is roughly flat-to-worse vs baseline "
        "(only 2 submerged years; one was 2019 AMD +143%).",
        "- SMA150 **size-up 40→60** looks best on paper but fires in **9/11** years — nearly an always-on "
        "concentration hike, not a selective HP filter. Needs frozen holdout before any promote.",
        "- Wide Jan–Mar OR is the strongest *diagnostic* Rank1 lift (+39pp) but N=5 and post-hoc.",
        "- Paper-monitor continues on the unfiltered S3 rulebook.",
        "",
    ]
    text = "\n".join(lines)
    (out / "SUMMARY.md").write_text(text, encoding="utf-8")
    return text


def write_email(
    out: Path,
    rank: pd.DataFrame,
    board: pd.DataFrame,
    timing: pd.DataFrame,
    lift: pd.DataFrame,
) -> str:
    base = board[board["label"].str.contains("BASE_S3")].iloc[0]
    best_time = timing.sort_values("twr_cagr", ascending=False).iloc[0]
    worst_time = timing.sort_values("twr_cagr", ascending=True).iloc[0]
    top_lift = lift[lift["condition"] != "BASELINE_all_years"].iloc[0]
    clean = rank[rank["corrupt"] != 1] if "corrupt" in rank.columns else rank
    lines = [
        "Equity HP analysis: S3_retain_0 (SPMO60 / Top1 rotation)",
        "Hub: %s" % out,
        "",
        "YoY Rank1/Rank2 extended %d–%d (excl. corrupt EP 2010 from means)."
        % (int(rank["year"].min()), int(rank["year"].max())),
        "YoY Rank1 mean hold %s | Rank2 %s | Top2 50/50 %s | Rank1 beats Rank2 %d/%d"
        % (
            pct(float(clean["rank1_twr"].mean())),
            pct(float(clean["rank2_twr"].mean())),
            pct(float(clean["top2_50_50_twr"].mean())),
            int(clean["r1_beat_r2"].sum()),
            len(clean),
        ),
        "",
        "Rank1 vs Rank2 by year:",
    ]
    for _, r in rank.iterrows():
        flag = " [CORRUPT]" if int(r.get("corrupt", 0) or 0) else ""
        lines.append(
            "  %d  %s %s  |  %s %s  | gap %s%s"
            % (
                int(r["year"]),
                r["rank1"],
                pct(float(r["rank1_twr"])),
                r["rank2"],
                pct(float(r["rank2_twr"])),
                pct(float(r["gap_r1_minus_r2"])),
                flag,
            )
        )
    lines += [
        "",
        "Runner size-up (portfolio): baseline %s final %s TWR %s CF-MDD %s"
        % (base["label"], money(float(base["final_equity"])), pct(float(base["twr_cagr"])), pct(float(base["cf_mdd"]))),
    ]
    for _, r in board[~board["label"].str.contains("BASE_S3")].sort_values("twr_cagr", ascending=False).iterrows():
        lines.append(
            "  %s  final %s  TWR %s  MDD %s  (vs base TWR %+0.1fpp)"
            % (
                r["label"],
                money(float(r["final_equity"])),
                pct(float(r["twr_cagr"])),
                pct(float(r["cf_mdd"])),
                100.0 * (float(r["twr_cagr"]) - float(base["twr_cagr"])),
            )
        )
    lines += [
        "",
        "Timing board: best %s TWR %s | worst %s TWR %s"
        % (best_time["label"], pct(float(best_time["twr_cagr"])), worst_time["label"], pct(float(worst_time["twr_cagr"]))),
        "Top condition lift: %s (n=%d, lift %s)"
        % (top_lift["condition"], int(top_lift["n"]), pct(float(top_lift["lift_vs_base"]))),
        "",
        "Stance: keep Jan Rank1-only S3. Runner size-up = miss-year hedge not return upgrade. "
        "ORB/month delay kills edge. SMA size-up nearly always-on. Diagnostic; YoY N now includes 2010+ history.",
        "",
    ]
    body = "\n".join(lines)
    (out / "EMAIL.txt").write_text(body, encoding="utf-8")
    return body


def run(email: bool = False) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    _progress("Load picks + calendar")
    stores: Dict[str, Optional[pd.DataFrame]] = {}
    # Full picks (incl. corrupt EP 2010) for YoY history; clean picks for portfolio.
    p1_yoy, p2_yoy = load_picks(exclude_corrupt=False)
    p1, p2 = load_picks(exclude_corrupt=True)
    spmo = get_store(CORE, stores)
    end = pd.Timestamp(spmo["date"].max())
    yoy_years = [y for y in sorted(p1_yoy) if YOY_START_Y <= y <= int(end.year)]
    years = [y for y in sorted(p1) if PORTFOLIO_START_Y <= y <= int(end.year)]
    start = pd.Timestamp(PORTFOLIO_START_Y, 1, 1)
    cal = master_cal(stores, start, end)

    _progress("Rank1/Rank2 YoY board (%d–%d)" % (yoy_years[0], yoy_years[-1]))
    rank = rank_yoy_board(stores, p1_yoy, p2_yoy, yoy_years)
    rank.to_csv(OUT / "rank_yoy_returns.csv", index=False)

    _progress("Condition features + lift (portfolio-era years)")
    feat = condition_features(stores, p1, p2, years)
    feat.to_csv(OUT / "condition_features.csv", index=False)
    lift = condition_lift(feat)
    lift.to_csv(OUT / "condition_lift.csv", index=False)

    # Portfolio variants
    specs_runner = [
        SleeveSpec("BASE_S3_60_40_R1", 0.60, 0.40, 0.0),
        SleeveSpec("R2_sizeup_60_30_10", 0.60, 0.30, 0.10),
        SleeveSpec("R2_sizeup_50_40_10", 0.50, 0.40, 0.10),
        SleeveSpec("TOP2_EW_60_20_20", 0.60, 0.20, 0.20),
        SleeveSpec("TOP2_EW_50_25_25", 0.50, 0.25, 0.25),
        SleeveSpec("R1_only_50_50", 0.50, 0.50, 0.0),
    ]
    specs_timing = [
        SleeveSpec("TIME_annual_Jan", 0.60, 0.40, 0.0, schedule="annual_jan"),
        SleeveSpec("TIME_annual_Apr", 0.60, 0.40, 0.0, schedule="annual_month", month=4),
        SleeveSpec("TIME_annual_Jul", 0.60, 0.40, 0.0, schedule="annual_month", month=7),
        SleeveSpec("TIME_annual_Oct", 0.60, 0.40, 0.0, schedule="annual_month", month=10),
        SleeveSpec("TIME_monthly_DCA", 0.60, 0.40, 0.0, schedule="monthly_dca"),
        SleeveSpec("TIME_wait_year_ORB", 0.60, 0.40, 0.0, schedule="orb_break"),
        SleeveSpec("GATE_sma150_else_SPMO", 0.60, 0.40, 0.0, schedule="annual_jan", top1_gate="sma150_above"),
        SleeveSpec("SIZEUP_sma150_40to60", 0.60, 0.40, 0.0, schedule="annual_jan", sizeup_when="sma150_above", sizeup_r1=0.60),
        # when sizeup fires core becomes 0.40 (1-0.6); when not, 60/40
        SleeveSpec("SIZEUP_sma150_40to50", 0.60, 0.40, 0.0, schedule="annual_jan", sizeup_when="sma150_above", sizeup_r1=0.50),
    ]

    board_rows = []
    _progress("Runner size-up portfolio sims")
    for sp in specs_runner:
        daily, met = simulate(sp, stores, cal, p1, p2, years)
        daily.to_csv(EQDIR / ("equity_%s.csv" % sp.label), index=False)
        yb = yearly_twr(daily)
        yb.to_csv(OUT / ("yearly_%s.csv" % sp.label), index=False)
        board_rows.append({"label": sp.label, **met})
        _progress("  %s TWR %s final %s" % (sp.label, pct(met["twr_cagr"]), money(met["final_equity"])))
    board = pd.DataFrame(board_rows)
    board.to_csv(OUT / "runner_sizeup_board.csv", index=False)

    timing_rows = []
    _progress("Contribution / timing / HP gate sims")
    for sp in specs_timing:
        daily, met = simulate(sp, stores, cal, p1, p2, years)
        daily.to_csv(EQDIR / ("equity_%s.csv" % sp.label), index=False)
        yb = yearly_twr(daily)
        yb.to_csv(OUT / ("yearly_%s.csv" % sp.label), index=False)
        timing_rows.append({"label": sp.label, **met})
        _progress("  %s TWR %s final %s" % (sp.label, pct(met["twr_cagr"]), money(met["final_equity"])))
    timing = pd.DataFrame(timing_rows)
    timing.to_csv(OUT / "contribution_timing_board.csv", index=False)

    write_charts(rank, board, timing, feat)
    summary = write_summary(OUT, rank, board, timing, feat, lift)
    body = write_email(OUT, rank, board, timing, lift)

    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps(
            {
                "ok": True,
                "hub": str(OUT),
                "n_years_portfolio": len(years),
                "n_years_yoy": len(yoy_years),
                "yoy_start": int(yoy_years[0]),
                "yoy_end": int(yoy_years[-1]),
                "rank1_mean": float(rank.loc[rank["corrupt"] != 1, "rank1_twr"].mean()),
                "rank2_mean": float(rank.loc[rank["corrupt"] != 1, "rank2_twr"].mean()),
                "base_twr": float(board[board["label"].str.contains("BASE_S3")].iloc[0]["twr_cagr"]),
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    try:
        base = board[board["label"].str.contains("BASE_S3")].iloc[0]
        clean_rank = rank[rank["corrupt"] != 1]
        log_run(
            run_class="ha",
            variant_slug=OUT.name,
            instrument="SPMO_TOP1",
            hub_path=OUT,
            engine="equity_top1_hp_analysis",
            net_usd=float(base["net_gains"]),
            stress_dd_usd=float(base["cf_mdd"]) * float(base["final_equity"]),
            close_mtm_dd_usd=float(base["cf_mdd"]) * float(base["final_equity"]),
            ns=float(base["calmar"]),
            sharpe=float(base["sharpe"]),
            calmar=float(base["calmar"]),
            parmar=float(base["calmar"]),
            trades=int(len(years)),
            n_years=int(len(yoy_years)),
            meta={
                "rank1_mean_hold": float(clean_rank["rank1_twr"].mean()),
                "rank2_mean_hold": float(clean_rank["rank2_twr"].mean()),
                "top2_50_50_mean": float(clean_rank["top2_50_50_twr"].mean()),
                "yoy_start": int(yoy_years[0]),
                "yoy_end": int(yoy_years[-1]),
            },
            notes="equity-adapted HP: Rank1/2 YoY 2010+, runner size-up, timing/ORB/SMA",
        )
    except Exception as exc:
        _progress("run_ledger skip: %s" % exc)

    if email:
        atts = [
            OUT / "SUMMARY.md",
            OUT / "rank_yoy_returns.csv",
            OUT / "runner_sizeup_board.csv",
            OUT / "contribution_timing_board.csv",
            OUT / "condition_lift.csv",
            CHARTS / "rank1_rank2_top2_yoy.png",
            CHARTS / "runner_sizeup_board.png",
            CHARTS / "contribution_timing_board.png",
        ]
        send_email(
            subject="potions: equity HP Rank1/2 YoY extended to 2010 + timing",
            body=body,
            attachments=[p for p in atts if p.exists()],
        )
        _progress("email sent")

    _progress("DONE %s" % OUT)
    print(summary[:1500], flush=True)
    return OUT


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    args = ap.parse_args(list(argv) if argv is not None else None)
    try:
        run(email=args.email)
        return 0
    except Exception:
        tb = traceback.format_exc()
        _progress("FAILED\n" + tb)
        try:
            send_email(subject="potions: equity HP analysis S3_retain_0 FAILED", body=tb[-5000:])
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
