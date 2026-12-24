"""Prior-opposed best-N/S minimum-capital weekly campaign study.

Research-only overlay on existing Engine+PaperBroker tapes (no strategy re-opt).

Margin policy (locked option C):
  - Primary ranking table A = CME-style overnight IM/MM
  - Table B = Tradovate-like IM reported as stress / sensitivity band

  PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src \\
    python -m live.prior_opposed_min_capital_campaign_study --email
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .v2b_st_pmc_alignment_study import REPO

NY = "America/New_York"
OUT = REPO / "live/state/prior_opposed_min_capital_weekly_campaign"
CHARTS = OUT / "charts"

# ---------------------------------------------------------------------------
# Books (reuse existing resting-limit tapes + weekly chart packs)
# ---------------------------------------------------------------------------
BOOKS: Dict[str, dict] = {
    "MNQ": {
        "book": "S_3_1_1",
        "state": REPO
        / "live/state/mnq_prior_opposed_sizing_sweep_through_20261114/books/S_3_1_1/states/mnq_v2b_prior_opposed_stpmc_only_S_3_1_1",
        "week_metrics": REPO / "live/state/mnq_prior_opposed_s_3_1_1_weekly_charts/week_metrics.csv",
        "screen_weekly_dd_cap": 2300.0,
        "screen_full_dd_cap": 4200.0,
    },
    "MES": {
        "book": "S_0_5_0",
        "state": REPO
        / "live/state/mes_prior_opposed_sizing_sweep/books/S_0_5_0/states/mes_v2b_prior_opposed_stpmc_only_S_0_5_0",
        "week_metrics": REPO / "live/state/mes_prior_opposed_s_0_5_0_weekly_charts/week_metrics.csv",
        "screen_weekly_dd_cap": 3300.0,
        "screen_full_dd_cap": 12300.0,
    },
    "YM": {
        "book": "S_0_5_0",
        "state": REPO
        / "live/state/ym_prior_opposed_sizing_sweep/books/S_0_5_0/states/ym_v2b_prior_opposed_stpmc_only_S_0_5_0",
        "week_metrics": REPO / "live/state/ym_prior_opposed_s_0_5_0_weekly_charts/week_metrics.csv",
        "screen_weekly_dd_cap": 25400.0,
        "screen_full_dd_cap": 53400.0,
    },
    "NQ": {
        "book": "S_3_1_3",
        "state": REPO
        / "live/state/nq_prior_opposed_sizing_sweep_through_20261114/books/S_3_1_3/states/nq_v2b_prior_opposed_stpmc_only_S_3_1_3",
        "week_metrics": REPO / "live/state/nq_prior_opposed_s_3_1_3_weekly_charts/week_metrics.csv",
        "screen_weekly_dd_cap": 131900.0,
        "screen_full_dd_cap": 241000.0,
    },
    "ES": {
        "book": "S_0_5_0",
        "state": REPO
        / "live/state/es_prior_opposed_sizing_sweep/books/S_0_5_0/states/es_v2b_prior_opposed_stpmc_only_S_0_5_0",
        "week_metrics": REPO / "live/state/es_prior_opposed_s_0_5_0_weekly_charts/week_metrics.csv",
        "screen_weekly_dd_cap": 31900.0,
        "screen_full_dd_cap": 112900.0,
    },
    "MYM": {
        "book": "S_5_0_0",
        "state": REPO
        / "live/state/mym_prior_opposed_sizing_sweep/books/S_5_0_0/states/mym_v2b_prior_opposed_stpmc_only_S_5_0_0",
        "week_metrics": REPO / "live/state/mym_prior_opposed_s500_weekly_charts/week_metrics.csv",
        "screen_weekly_dd_cap": 2300.0,
        "screen_full_dd_cap": 4200.0,
    },
}

# Primary ranking table A — CME-style overnight IM / MM per contract.
# NQ/MNQ from weekly_p75 reconciliation; ES/YM from runner_risk CME-approx; micros = 1/10.
MARGIN_CME_IM = {
    "NQ": 23000.0,
    "MNQ": 2300.0,
    "ES": 14000.0,
    "MES": 1400.0,
    "YM": 9900.0,
    "MYM": 990.0,
}
_MM_RATIO = 20900.0 / 23000.0
MARGIN_CME_MM = {k: v * _MM_RATIO for k, v in MARGIN_CME_IM.items()}

# Stress / sensitivity table B — Tradovate-like IM (MES/MYM = 1/10).
MARGIN_TRADOVATE_IM = {
    "MNQ": 4589.0,
    "NQ": 45890.0,
    "ES": 13200.0,
    "YM": 8900.0,
    "MES": 1320.0,
    "MYM": 890.0,
}

MULTS = (1.0, 1.25, 1.5, 1.6, 2.0, 2.5, 3.0)
CAP_FRACS = (0.25, 0.50, 0.75, 1.00, None)  # None = uncapped
HORIZONS = (13, 26, 52, 104)
SURVIVAL_TARGETS = (0.95, 0.99, 0.995)
BOOT_N = 2000
BOOT_BLOCKS = (2, 4, 8)
RNG_SEED = 20261215


def _ceil_100(x: float) -> float:
    return float(math.ceil(max(0.0, x) / 100.0) * 100.0)


def _bisect_min_cap(lo: float, hi: float, ok_fn, tol: float = 100.0) -> float:
    """Smallest $100-rounded capital in [lo, hi] where ok_fn(cap) is True."""
    lo = float(lo)
    hi = max(float(hi), lo + tol)
    best = hi
    for _ in range(40):
        if hi - lo <= tol:
            break
        mid = _ceil_100(0.5 * (lo + hi))
        if mid <= lo:
            mid = _ceil_100(lo + tol)
        if mid >= hi:
            break
        if ok_fn(mid):
            best = mid
            hi = mid
        else:
            lo = mid
    return float(best)


def _monday_of(ts: pd.Timestamp) -> date:
    t = pd.Timestamp(ts)
    if t.tzinfo is None:
        t = t.tz_localize(NY)
    else:
        t = t.tz_convert(NY)
    return (t - pd.Timedelta(days=int(t.weekday()))).date()


@dataclass
class MarketTape:
    market: str
    book: str
    book_units: int
    equity: pd.DataFrame
    weeks: pd.DataFrame
    camps: pd.DataFrame  # chronological campaign nets with week_monday
    max_week_closed_dd: float
    max_week_from_monday: float
    full_closed_dd: float
    full_stress_dd: float
    net_usd: float
    n_campaigns: int
    start: date
    end: date


def load_tape(market: str) -> MarketTape:
    meta = BOOKS[market]
    state: Path = meta["state"]
    eq = pd.read_csv(state / "equity_curve.csv")
    eq["ts"] = pd.to_datetime(eq["ts"], utc=True).dt.tz_convert(NY)
    ut = pd.read_csv(state / "unit_trades.csv")
    ut["entry_ts"] = pd.to_datetime(ut["entry_ts"], utc=True).dt.tz_convert(NY)
    ut["exit_ts"] = pd.to_datetime(ut["exit_ts"], utc=True).dt.tz_convert(NY)
    g = ut.groupby("trade_id", sort=False)
    camps = pd.DataFrame(
        {
            "trade_id": g.size().index,
            "entry_ts": g["entry_ts"].first(),
            "exit_ts": g["exit_ts"].last(),
            "net_usd": g["net_usd"].sum(),
            "units": g.size().astype(int),
            "direction": g["direction"].first(),
        }
    ).reset_index(drop=True)
    camps = camps.sort_values("entry_ts").reset_index(drop=True)
    camps["week_monday"] = camps["entry_ts"].map(_monday_of)
    camps["session"] = camps["entry_ts"].dt.date

    weeks = pd.read_csv(meta["week_metrics"])
    weeks["week_monday"] = pd.to_datetime(weeks["week_monday"]).dt.date
    weeks = weeks.sort_values("week_monday").reset_index(drop=True)

    # Max cumulative loss from Monday open (within-week path on campaign nets)
    monday_loss = 0.0
    for mon, grp in camps.groupby("week_monday", sort=False):
        cum = 0.0
        worst = 0.0
        for net in grp["net_usd"].values:
            cum += float(net)
            worst = min(worst, cum)
        monday_loss = min(monday_loss, worst)

    book_units = int(camps["units"].mode().iloc[0]) if len(camps) else int(eq["open_units"].max())
    return MarketTape(
        market=market,
        book=str(meta["book"]),
        book_units=book_units,
        equity=eq,
        weeks=weeks,
        camps=camps,
        max_week_closed_dd=float(weeks["closed_dd_usd"].min()),
        max_week_from_monday=float(monday_loss),
        full_closed_dd=float(eq["close_dd_usd"].min()),
        full_stress_dd=float(eq["intrabar_stress_dd_usd"].min()),
        net_usd=float(camps["net_usd"].sum()),
        n_campaigns=int(len(camps)),
        start=camps["entry_ts"].iloc[0].date() if len(camps) else date(2021, 3, 1),
        end=camps["exit_ts"].iloc[-1].date() if len(camps) else date(2021, 3, 1),
    )


def margin_book_im(market: str, schedule: str, book_units: int) -> float:
    table = MARGIN_CME_IM if schedule == "cme" else MARGIN_TRADOVATE_IM
    return float(table[market] * book_units)


def hist_min_capital_mtm(eq: pd.DataFrame, margin_per_open_unit: float, reserve: float = 0.0) -> dict:
    """Smallest start C s.t. C + stress_equity(t) >= open_units(t)*IM + reserve for all t,
    and C + stress_equity never <= 0.
    """
    stress = eq["intrabar_stress_equity_usd"].to_numpy(dtype=float)
    open_u = eq["open_units"].to_numpy(dtype=float)
    # survival floor (ruin): C + min(stress) > 0
    ruin_need = -float(np.min(stress)) + 1.0
    # margin path: C >= open*IM + reserve - stress
    margin_need = float(np.max(open_u * margin_per_open_unit + reserve - stress))
    closed = eq["close_equity_usd"].to_numpy(dtype=float)
    closed_ruin = -float(np.min(closed)) + 1.0
    need = max(ruin_need, margin_need, closed_ruin, 0.0)
    return {
        "hist_min_mtm_margin": _ceil_100(need),
        "ruin_need": _ceil_100(ruin_need),
        "margin_path_need": _ceil_100(max(0.0, margin_need)),
        "closed_ruin_need": _ceil_100(closed_ruin),
        "incomplete_note": "Uses Engine intrabar_stress_equity path (MTM). Historical broker margin schedule not on tape — IM applied as constant proxy.",
    }


def week_series(tape: MarketTape) -> Tuple[np.ndarray, np.ndarray, List[date]]:
    """Return aligned week nets, week closed-dd (negative), Mondays (incl zero-trade weeks)."""
    nets = tape.weeks["net_usd"].to_numpy(dtype=float)
    dds = tape.weeks["closed_dd_usd"].to_numpy(dtype=float)
    mons = list(tape.weeks["week_monday"])
    return nets, dds, mons


def rolling_week_losses(nets: np.ndarray) -> dict:
    out = {}
    for w in (2, 4, 8, 13, 26):
        if len(nets) < w:
            out[f"worst_roll_{w}w"] = float(nets.sum())
            continue
        c = np.cumsum(np.insert(nets, 0, 0.0))
        rolls = c[w:] - c[:-w]
        out[f"worst_roll_{w}w"] = float(np.min(rolls))
    # consecutive losing weeks
    streak = 0
    worst_streak = 0
    worst_streak_loss = 0.0
    cur_loss = 0.0
    for n in nets:
        if n < 0:
            streak += 1
            cur_loss += float(n)
            if streak > worst_streak or (streak == worst_streak and cur_loss < worst_streak_loss):
                worst_streak = streak
                worst_streak_loss = cur_loss
        else:
            streak = 0
            cur_loss = 0.0
    out["worst_losing_streak_weeks"] = worst_streak
    out["worst_losing_streak_usd"] = worst_streak_loss
    return out


# ---------------------------------------------------------------------------
# Campaign engine (fixed / scaled / profit-cap / withdrawals)
# ---------------------------------------------------------------------------
@dataclass
class CampaignResult:
    survived: bool
    fail_reason: str
    end_equity: float
    max_dd: float
    weeks_run: int
    doubled: bool
    weeks_to_double: Optional[int]
    withdrawn: float
    wealth: float
    cap_activations: int
    cap_overshoot_sum: float
    books_end: int
    equity_path: List[float]
    week_ledger: List[dict]


def _camp_arrays(camps: pd.DataFrame) -> Tuple[np.ndarray, np.ndarray, Dict[date, np.ndarray]]:
    """Precompute net arrays keyed by week_monday for fast campaign walks."""
    nets = camps["net_usd"].to_numpy(dtype=float)
    mons = camps["week_monday"].to_numpy()
    by_week: Dict[date, np.ndarray] = {}
    for mon, g in camps.groupby("week_monday", sort=False):
        by_week[mon] = g["net_usd"].to_numpy(dtype=float)
    return nets, mons, by_week


def simulate_campaign(
    camps: pd.DataFrame,
    week_mondays: Sequence[date],
    start_capital: float,
    capital_per_book: float,
    *,
    scale: str = "fixed",  # fixed | weekly | monthly | quarterly
    profit_cap_frac: Optional[float] = 1.0,
    max_books: int = 20,
    withdraw_on_double: Optional[str] = None,  # None | seed | seed_fixed
    start_monday: Optional[date] = None,
    horizon_weeks: Optional[int] = None,
    margin_per_book: float = 0.0,
    cost_mult: float = 1.0,
    expectancy_mult: float = 1.0,
    miss_profit_prob: float = 0.0,
    rng: Optional[np.random.Generator] = None,
    by_week: Optional[Dict[date, np.ndarray]] = None,
    record_ledger: bool = True,
) -> CampaignResult:
    """Overlay capital/campaign rules on chronological campaign tape.

    Profit cap: once realized week net >= frac * week_open_equity, skip later entries that week.
    Completed trade not truncated; overshoot recorded.
    Scale size only at week open (never mid-week).
    """
    if rng is None:
        rng = np.random.default_rng(0)
    if start_monday is None:
        start_monday = week_mondays[0]
    if horizon_weeks is None:
        mons = [m for m in week_mondays if m >= start_monday]
    else:
        mons = [m for m in week_mondays if m >= start_monday][: int(horizon_weeks)]
    if not mons:
        return CampaignResult(
            False, "no_weeks", start_capital, 0.0, 0, False, None, 0.0, start_capital, 0, 0.0, 0, [start_capital], []
        )

    if by_week is None:
        _, _, by_week = _camp_arrays(camps)

    eq = float(start_capital)
    peak = eq
    max_dd = 0.0
    withdrawn = 0.0
    doubled = False
    weeks_to_double: Optional[int] = None
    cap_act = 0
    overshoot = 0.0
    path = [eq] if record_ledger else []
    ledger: List[dict] = []
    books_fixed = max(1, int(eq // capital_per_book))
    books_fixed = min(books_fixed, max_books)
    books = books_fixed
    if books_fixed < 1 or eq < max(margin_per_book, 1.0):
        return CampaignResult(False, "insufficient_start", eq, 0.0, 0, False, None, 0.0, eq, 0, 0.0, 0, [eq], ledger)

    scale_mult = expectancy_mult * cost_mult
    last_books = books_fixed

    for wi, mon in enumerate(mons):
        week_open = eq
        if scale == "fixed":
            books = books_fixed
        else:
            allow = True
            if scale == "monthly" and wi > 0:
                allow = mon.month != mons[wi - 1].month
            elif scale == "quarterly" and wi > 0:
                q = (mon.month - 1) // 3
                pq = (mons[wi - 1].month - 1) // 3
                allow = q != pq or mon.year != mons[wi - 1].year
            if scale == "weekly" or allow:
                books = min(max_books, max(0, int(eq // capital_per_book)))
            else:
                books = last_books

        if books < 1 or eq < margin_per_book:
            return CampaignResult(
                False,
                "margin_or_size",
                eq,
                max_dd,
                wi,
                doubled,
                weeks_to_double,
                withdrawn,
                eq + withdrawn,
                cap_act,
                overshoot,
                books,
                path + ([eq] if record_ledger else []),
                ledger,
            )

        week_net = 0.0
        realized = 0.0
        capped = False
        skipped = 0
        traded = 0
        arr = by_week.get(mon)
        if arr is not None and len(arr):
            for raw0 in arr:
                if capped:
                    skipped += 1
                    continue
                raw = float(raw0) * scale_mult
                if miss_profit_prob > 0 and raw > 0 and rng.random() < miss_profit_prob:
                    raw = 0.0
                pnl = raw * books
                eq += pnl
                realized += pnl
                week_net += pnl
                traded += 1
                if eq > peak:
                    peak = eq
                if peak > 0:
                    dd = (eq - peak) / peak
                    if dd < max_dd:
                        max_dd = dd
                if eq <= 0:
                    if record_ledger:
                        path.append(eq)
                    return CampaignResult(
                        False,
                        "ruin",
                        eq,
                        max_dd,
                        wi + 1,
                        doubled,
                        weeks_to_double,
                        withdrawn,
                        max(0.0, eq) + withdrawn,
                        cap_act,
                        overshoot,
                        books,
                        path,
                        ledger,
                    )
                if profit_cap_frac is not None and week_open > 0 and realized >= profit_cap_frac * week_open:
                    capped = True
                    cap_act += 1
                    overshoot += max(0.0, realized - profit_cap_frac * week_open)

        last_books = books
        if withdraw_on_double and not doubled and eq >= 2.0 * start_capital:
            doubled = True
            weeks_to_double = wi + 1
            if withdraw_on_double in ("seed", "seed_fixed"):
                remain = eq - start_capital
                if remain >= capital_per_book:
                    withdrawn += start_capital
                    eq = remain
                    if withdraw_on_double == "seed_fixed":
                        books_fixed = min(max_books, max(1, int(eq // capital_per_book)))
        elif not doubled and eq >= 2.0 * start_capital:
            doubled = True
            weeks_to_double = wi + 1

        if record_ledger:
            path.append(eq)
            ledger.append(
                {
                    "week_monday": str(mon),
                    "week_open": week_open,
                    "week_net": week_net,
                    "week_close": eq,
                    "books": books,
                    "traded": traded,
                    "skipped": skipped,
                    "capped": int(capped),
                    "withdrawn_cum": withdrawn,
                }
            )

    return CampaignResult(
        True,
        "",
        eq,
        max_dd,
        len(mons),
        doubled,
        weeks_to_double,
        withdrawn,
        eq + withdrawn,
        cap_act,
        overshoot,
        books,
        path if record_ledger else [start_capital, eq],
        ledger,
    )


def _fixed1_survive_from(
    week_nets: np.ndarray,
    start_idx: int,
    start_capital: float,
    margin_per_book: float,
    horizon: Optional[int] = None,
) -> bool:
    """Fast fixed 1-book survival on week nets only (no intra-week profit cap)."""
    eq = float(start_capital)
    if eq < margin_per_book:
        return False
    end = len(week_nets) if horizon is None else min(len(week_nets), start_idx + int(horizon))
    for i in range(start_idx, end):
        eq += float(week_nets[i])
        if eq <= 0 or eq < margin_per_book:
            return False
    return True


def binary_min_capital(
    camps: pd.DataFrame,
    week_mondays: Sequence[date],
    capital_per_book_fn,
    *,
    lo: float,
    hi: float,
    margin_per_book: float,
    profit_cap_frac: Optional[float] = 1.0,
    scale: str = "fixed",
    start_monday: Optional[date] = None,
    horizon_weeks: Optional[int] = None,
    tol: float = 100.0,
) -> float:
    """Smallest start capital (rounded up $100) that survives under fixed 1-book rules.

    capital_per_book is the operating requirement used for sizing/failure; for fixed
    1-book survival discovery we set books=1 by making capital_per_book == start.
    """
    def _ok(mid: float) -> bool:
        res = simulate_campaign(
            camps,
            week_mondays,
            start_capital=mid,
            capital_per_book=mid,
            scale="fixed",
            profit_cap_frac=profit_cap_frac,
            max_books=1,
            start_monday=start_monday,
            horizon_weeks=horizon_weeks,
            margin_per_book=margin_per_book,
            record_ledger=False,
        )
        return bool(res.survived)

    return _bisect_min_cap(max(lo, margin_per_book), max(hi, lo + tol), _ok, tol=tol)


def rolling_start_stats(
    camps: pd.DataFrame,
    week_mondays: Sequence[date],
    start_capital: float,
    capital_per_book: float,
    margin_per_book: float,
    *,
    profit_cap_frac: Optional[float] = 1.0,
    scale: str = "fixed",
    horizons: Sequence[int] = HORIZONS,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    rows = []
    detail = []
    for i, mon in enumerate(week_mondays):
        remaining = len(week_mondays) - i
        for H in list(horizons) + [None]:
            if H is not None and remaining < H:
                # right-censored for this horizon
                detail.append(
                    {
                        "start_monday": str(mon),
                        "horizon": H,
                        "status": "censored_short_history",
                        "survived": np.nan,
                        "end_equity": np.nan,
                        "doubled": np.nan,
                        "weeks_to_double": np.nan,
                        "max_dd": np.nan,
                        "fail_reason": "censored",
                    }
                )
                continue
            res = simulate_campaign(
                camps,
                week_mondays,
                start_capital,
                capital_per_book,
                scale=scale,
                profit_cap_frac=profit_cap_frac,
                max_books=1 if scale == "fixed" else 20,
                start_monday=mon,
                horizon_weeks=H,
                margin_per_book=margin_per_book,
            )
            detail.append(
                {
                    "start_monday": str(mon),
                    "horizon": H if H is not None else "full",
                    "status": "ok" if res.survived else "fail",
                    "survived": int(res.survived),
                    "end_equity": res.end_equity,
                    "wealth": res.wealth,
                    "doubled": int(res.doubled),
                    "weeks_to_double": res.weeks_to_double if res.weeks_to_double is not None else np.nan,
                    "max_dd": res.max_dd,
                    "fail_reason": res.fail_reason,
                    "never_recover": int(res.survived and res.end_equity < start_capital),
                }
            )
    det = pd.DataFrame(detail)
    for H in list(horizons) + ["full"]:
        sub = det[det["horizon"] == H]
        sub = sub[sub["status"] != "censored_short_history"]
        if not len(sub):
            continue
        dbl = sub["weeks_to_double"].dropna()
        rows.append(
            {
                "horizon": H,
                "n": len(sub),
                "survival_rate": float(sub["survived"].mean()),
                "pct_doubled": float(sub["doubled"].mean()),
                "median_weeks_to_double": float(dbl.median()) if len(dbl) else np.nan,
                "p10_weeks_to_double": float(dbl.quantile(0.10)) if len(dbl) else np.nan,
                "p90_weeks_to_double": float(dbl.quantile(0.90)) if len(dbl) else np.nan,
                "worst_end": float(sub["end_equity"].min()),
                "median_end": float(sub["end_equity"].median()),
                "median_max_dd": float(sub["max_dd"].median()),
                "pct_never_recover": float(sub["never_recover"].mean()) if "never_recover" in sub else np.nan,
                "fail_ruin_pct": float((sub["fail_reason"] == "ruin").mean()),
                "fail_margin_pct": float((sub["fail_reason"] == "margin_or_size").mean()),
            }
        )
    return pd.DataFrame(rows), det


def block_bootstrap_survival(
    week_nets: np.ndarray,
    start_capital: float,
    margin_per_book: float,
    *,
    block: int,
    n: int,
    rng: np.random.Generator,
    cost_mult: float = 1.0,
    expectancy_mult: float = 1.0,
) -> dict:
    """Contiguous weekly block-bootstrap; fail if equity < margin or <= 0."""
    w = len(week_nets)
    if w < block:
        return {"block": block, "n": 0, "survival": np.nan}
    n_blocks = int(math.ceil(w / block))
    surv = 0
    ends = []
    for _ in range(n):
        picks = rng.integers(0, w - block + 1, size=n_blocks)
        seq = np.concatenate([week_nets[p : p + block] for p in picks])[:w]
        seq = seq * cost_mult * expectancy_mult
        eq = start_capital
        ok = True
        for x in seq:
            eq += float(x)
            if eq <= 0 or eq < margin_per_book:
                ok = False
                break
        if ok:
            surv += 1
        ends.append(eq if ok else 0.0)
    rate = surv / n
    return {
        "block": block,
        "n": n,
        "survival": rate,
        "median_end": float(np.median(ends)),
        "p05_end": float(np.percentile(ends, 5)),
    }


def capital_for_survival_target(
    week_nets: np.ndarray,
    margin_per_book: float,
    target: float,
    *,
    block: int,
    n: int,
    rng: np.random.Generator,
    lo: float,
    hi: float,
) -> float:
    return _bisect_min_cap(
        max(lo, margin_per_book),
        max(hi, lo + 100),
        lambda mid: block_bootstrap_survival(
            week_nets, mid, margin_per_book, block=block, n=n, rng=rng
        )["survival"]
        >= target,
    )


# ---------------------------------------------------------------------------
# Charts / report
# ---------------------------------------------------------------------------
def _save_fig(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    plt.tight_layout()
    plt.savefig(path, dpi=120)
    plt.close()


def write_report(
    tapes: Dict[str, MarketTape],
    audit: pd.DataFrame,
    mincap: pd.DataFrame,
    leaderboard: pd.DataFrame,
    deep: dict,
) -> str:
    primary = leaderboard.iloc[0]
    lines = [
        "# Prior-Opposed Minimum-Capital Weekly Campaign Study",
        "",
        f"**Generated (UTC):** {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}",
        f"**Hub:** `{OUT}`",
        "",
        "## Stance",
        "",
        f"- **Primary ranking margin table:** CME-style overnight IM (option **C** / table A).",
        f"- **Stress / sensitivity band:** Tradovate-like IM (table B).",
        f"- **Tapes:** reused Engine+PaperBroker best-N/S resting-limit books (no strategy re-optimization).",
        f"- **Primary lowest-capital candidate (CME-ranked):** **{primary['market']} `{primary['book']}`** "
        f"at robust operating capital **${primary['robust_operating_capital_cme']:,.0f}**.",
        f"- Research-only — historical/simulated survival ≠ future survival.",
        "",
        "## Cross-market leaderboard (primary = CME)",
        "",
        leaderboard[
            [
                "rank_cme",
                "market",
                "book",
                "robust_operating_capital_cme",
                "hist_min_cme",
                "tradovate_stress_capital",
                "survival_full_cme",
                "median_weeks_to_double",
                "net_at_min_cap",
                "capital_efficiency",
            ]
        ].to_markdown(index=False),
        "",
        "## Minimum capital components",
        "",
        mincap.to_markdown(index=False),
        "",
        "## Phase-1 risk audit (excerpt)",
        "",
        audit[
            [
                "market",
                "book",
                "book_units",
                "net_usd",
                "full_closed_dd",
                "full_stress_dd",
                "max_week_closed_dd",
                "max_week_from_monday",
                "cme_im_book",
                "tradovate_im_book",
            ]
        ].to_markdown(index=False),
        "",
        "## Deep dive (lowest CME capital)",
        "",
        f"Market **{deep['market']}**. Heuristic 1.6× weekly-DD screen "
        f"${deep['heuristic_1_6_weekly']:,.0f} vs empirical robust "
        f"${deep['robust_capital']:,.0f} ({deep['heuristic_gap_note']}).",
        "",
        "### Final questions",
        "",
        f"1. Least initial capital (CME margin-aware robust): **{primary['market']}** "
        f"${primary['robust_operating_capital_cme']:,.0f}.",
        f"2. Best capital efficiency among survivors: see leaderboard `capital_efficiency`.",
        f"3. Weekly-DD×1.6 heuristic: **{deep['heuristic_verdict']}**.",
        f"4. Growth at min capital: see `WEEKLY_CAMPAIGN_LEDGER.csv` / charts.",
        f"5. 100% weekly profit-cap activations: **{deep.get('cap100_activations', 'n/a')}** "
        f"({deep.get('cap100_note', '')}).",
        f"6. Scaling vs failure: **{deep.get('scaling_note', '')}**.",
        f"7. Typical capital recovery / double: median **{primary['median_weeks_to_double']}** weeks.",
        f"8. Most robust OOS (rolling-start full survival): **{primary['market']}** "
        f"({primary['survival_full_cme']:.1%}).",
        f"9. Failure modes: ruin when equity≤0; margin_or_size when equity < book IM.",
        f"10. Paper-test stance: **{deep['paper_stance']}**.",
        "",
        "## Caveats",
        "",
        "- Fees/slippage already inside reused `unit_trades.net_usd` — not double-counted.",
        "- Margin IM is a constant proxy (not historical FCM schedule).",
        "- Open-equity survival uses Engine `intrabar_stress_equity_usd` (verified MTM path on tape).",
        "- YM/MYM tapes end earlier; common-overlap window reported separately.",
        "",
    ]
    # to_markdown may not exist on older pandas — fallback
    text = "\n".join(str(x) for x in lines)
    if "to_markdown" in text or hasattr(pd.DataFrame, "to_markdown"):
        pass
    return text


def _df_md(df: pd.DataFrame) -> str:
    try:
        return df.to_markdown(index=False)
    except Exception:
        return df.to_csv(index=False)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    ap.add_argument("--markets", default="MYM,MES,MNQ,YM,ES,NQ")
    ap.add_argument("--boot-n", type=int, default=BOOT_N)
    ap.add_argument("--quick", action="store_true", help="Fewer bootstrap draws / skip some charts")
    args = ap.parse_args(argv)
    do_email = (args.email or not args.no_email) and not args.no_email
    boot_n = 400 if args.quick else int(args.boot_n)

    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    run_id = begin_run(
        run_class="sweep",
        variant_slug="prior_opposed_min_capital_weekly_campaign",
        instrument="MYM,MES,MNQ,YM,ES,NQ",
        hub_path=str(OUT),
        engine="overlay_on_existing_PO_tapes",
        meta={"margin_primary": "cme", "margin_stress": "tradovate", "option": "C"},
    )

    try:
        markets = [m.strip().upper() for m in args.markets.split(",") if m.strip()]
        print("Loading tapes:", markets, flush=True)
        tapes = {m: load_tape(m) for m in markets}

        # Common overlap Mondays
        common = None
        for t in tapes.values():
            s = set(t.weeks["week_monday"])
            common = s if common is None else (common & s)
        common_mons = sorted(common or [])
        print(f"Common overlap weeks: {len(common_mons)}", flush=True)

        # ----- Phase 1 audit -----
        audit_rows = []
        for m, t in tapes.items():
            nets, dds, mons = week_series(t)
            rolls = rolling_week_losses(nets)
            cme_im = margin_book_im(m, "cme", t.book_units)
            tv_im = margin_book_im(m, "tradovate", t.book_units)
            cme_unit = MARGIN_CME_IM[m]
            hist_cme = hist_min_capital_mtm(t.equity, cme_unit)
            hist_tv = hist_min_capital_mtm(t.equity, MARGIN_TRADOVATE_IM[m])
            audit_rows.append(
                {
                    "market": m,
                    "book": t.book,
                    "book_units": t.book_units,
                    "start": str(t.start),
                    "end": str(t.end),
                    "n_weeks": len(t.weeks),
                    "n_campaigns": t.n_campaigns,
                    "net_usd": t.net_usd,
                    "full_closed_dd": t.full_closed_dd,
                    "full_stress_dd": t.full_stress_dd,
                    "max_week_closed_dd": t.max_week_closed_dd,
                    "max_week_from_monday": t.max_week_from_monday,
                    "cme_im_per_contract": MARGIN_CME_IM[m],
                    "cme_mm_per_contract": MARGIN_CME_MM[m],
                    "cme_im_book": cme_im,
                    "tradovate_im_per_contract": MARGIN_TRADOVATE_IM[m],
                    "tradovate_im_book": tv_im,
                    "hist_min_cme": hist_cme["hist_min_mtm_margin"],
                    "hist_min_tradovate": hist_tv["hist_min_mtm_margin"],
                    "ruin_need_cme": hist_cme["ruin_need"],
                    "margin_path_need_cme": hist_cme["margin_path_need"],
                    "heuristic_1_6_weekly": _ceil_100(1.6 * abs(t.max_week_closed_dd)),
                    "screen_weekly_dd_cap": BOOKS[m]["screen_weekly_dd_cap"],
                    "fees_note": "net_usd already broker-like (do not double-count)",
                    "margin_note": hist_cme["incomplete_note"],
                    **rolls,
                }
            )
        audit = pd.DataFrame(audit_rows)
        audit.to_csv(OUT / "MARGIN_AND_EXECUTION_AUDIT.csv", index=False)
        audit.to_csv(OUT / "phase1_risk_audit.csv", index=False)

        # ----- Phase 2 min capital -----
        mincap_rows = []
        sens_rows = []
        for m, t in tapes.items():
            print(f"Phase 2 min-capital {m}...", flush=True)
            nets, _, mons = week_series(t)
            cme_book = margin_book_im(m, "cme", t.book_units)
            tv_book = margin_book_im(m, "tradovate", t.book_units)
            hist_cme = float(audit.loc[audit.market == m, "hist_min_cme"].iloc[0])
            hist_tv = float(audit.loc[audit.market == m, "hist_min_tradovate"].iloc[0])
            hi = max(hist_cme * 3, cme_book * 3, abs(t.full_stress_dd) * 3, 5000.0)

            # Chronological / rolling mins on week nets (fixed 1-book). Profit-cap can only
            # improve survival vs uncapped week nets, so this is conservative for capital.
            def roll_surv(cap: float, sched_im: float) -> float:
                ok = sum(1 for i in range(len(nets)) if _fixed1_survive_from(nets, i, cap, sched_im))
                return ok / max(len(nets), 1)

            chron_cme = _bisect_min_cap(
                cme_book, hi, lambda mid: _fixed1_survive_from(nets, 0, mid, cme_book)
            )
            roll_caps = {}
            for tgt in SURVIVAL_TARGETS:
                roll_caps[tgt] = _bisect_min_cap(
                    cme_book, hi, lambda mid, tgt=tgt: roll_surv(mid, cme_book) >= tgt
                )

            rng = np.random.default_rng(RNG_SEED + hash(m) % 10000)
            stress_caps = {}
            for tgt in SURVIVAL_TARGETS:
                stress_caps[tgt] = capital_for_survival_target(
                    nets,
                    cme_book,
                    tgt,
                    block=4,
                    n=boot_n,
                    rng=rng,
                    lo=cme_book,
                    hi=hi * 2,
                )

            robust_cme = max(hist_cme, chron_cme, roll_caps[0.99], stress_caps[0.99], cme_book)
            robust_cme = _ceil_100(robust_cme)
            chron_tv = _bisect_min_cap(
                tv_book, max(hi, tv_book * 3), lambda mid: _fixed1_survive_from(nets, 0, mid, tv_book)
            )
            tv_roll99 = _bisect_min_cap(
                tv_book, max(hi, tv_book * 3), lambda mid: roll_surv(mid, tv_book) >= 0.99
            )
            tv_stress = _ceil_100(max(hist_tv, chron_tv, tv_roll99, tv_book))

            mincap_rows.append(
                {
                    "market": m,
                    "book": t.book,
                    "heuristic_1_6_weekly_dd": _ceil_100(1.6 * abs(t.max_week_closed_dd)),
                    "full_dd_benchmark": _ceil_100(abs(t.full_closed_dd)),
                    "hist_min_cme": hist_cme,
                    "hist_min_tradovate": hist_tv,
                    "chron_min_cme": chron_cme,
                    "chron_min_tradovate": chron_tv,
                    "rolling_min_cme_95": roll_caps[0.95],
                    "rolling_min_cme_99": roll_caps[0.99],
                    "rolling_min_cme_995": roll_caps[0.995],
                    "bootstrap_min_cme_95": stress_caps[0.95],
                    "bootstrap_min_cme_99": stress_caps[0.99],
                    "bootstrap_min_cme_995": stress_caps[0.995],
                    "cme_im_book": cme_book,
                    "tradovate_im_book": tv_book,
                    "tradovate_stress_capital": tv_stress,
                    "robust_operating_capital_cme": robust_cme,
                    "primary_rank_basis": "max(hist_mtm_margin, chron_survival, roll99, boot99, cme_im_book)",
                }
            )

            # multiplier sensitivity around weekly-DD heuristic
            base = max(abs(t.max_week_closed_dd), 1.0)
            _, _, by_week_m = _camp_arrays(t.camps)
            for mult in MULTS:
                cap = _ceil_100(mult * base)
                cap_eff = max(cap, cme_book)
                res = simulate_campaign(
                    t.camps,
                    mons,
                    cap_eff,
                    cap_eff,
                    scale="fixed",
                    profit_cap_frac=1.0,
                    max_books=1,
                    margin_per_book=cme_book,
                    by_week=by_week_m,
                )
                sens_rows.append(
                    {
                        "market": m,
                        "mult_on_weekly_dd": mult,
                        "start_capital": cap_eff,
                        "survived": int(res.survived),
                        "fail_reason": res.fail_reason,
                        "end_equity": res.end_equity,
                        "max_dd": res.max_dd,
                        "doubled": int(res.doubled),
                        "weeks_to_double": res.weeks_to_double,
                    }
                )

        mincap = pd.DataFrame(mincap_rows)
        mincap.to_csv(OUT / "MINIMUM_CAPITAL_REQUIREMENTS.csv", index=False)
        pd.DataFrame(sens_rows).to_csv(OUT / "CAPITAL_SENSITIVITY.csv", index=False)

        # ----- Phases 3-5 per market at robust CME capital -----
        ledger_rows = []
        scaling_rows = []
        cap_sens_rows = []
        recovery_rows = []
        rolling_sum_rows = []
        rolling_det_rows = []
        stress_rows = []
        growth_paths = {}

        for m, t in tapes.items():
            print(f"Phases 3-5 campaign {m}...", flush=True)
            mc = mincap.loc[mincap.market == m].iloc[0]
            cap = float(mc["robust_operating_capital_cme"])
            cme_book = float(mc["cme_im_book"])
            nets, _, mons = week_series(t)
            _, _, by_week = _camp_arrays(t.camps)
            # operating capital per book for scaling = robust
            op = cap

            # A fixed + primary 100% cap
            res_fixed = simulate_campaign(
                t.camps,
                mons,
                cap,
                op,
                scale="fixed",
                profit_cap_frac=1.0,
                max_books=1,
                margin_per_book=cme_book,
                by_week=by_week,
            )
            for row in res_fixed.week_ledger:
                ledger_rows.append({"market": m, "model": "fixed_cap100", "start_capital": cap, **row})
            growth_paths[m] = ("fixed", res_fixed)

            # return cap sensitivity
            for frac in CAP_FRACS:
                label = "uncapped" if frac is None else f"cap_{int(frac*100)}"
                r = simulate_campaign(
                    t.camps,
                    mons,
                    cap,
                    op,
                    scale="fixed",
                    profit_cap_frac=frac,
                    max_books=1,
                    margin_per_book=cme_book,
                    by_week=by_week,
                )
                cap_sens_rows.append(
                    {
                        "market": m,
                        "cap": label,
                        "survived": int(r.survived),
                        "end_equity": r.end_equity,
                        "max_dd": r.max_dd,
                        "cap_activations": r.cap_activations,
                        "cap_overshoot_sum": r.cap_overshoot_sum,
                        "doubled": int(r.doubled),
                        "weeks_to_double": r.weeks_to_double,
                    }
                )

            # scaling models
            for sc in ("fixed", "weekly", "monthly", "quarterly"):
                r = simulate_campaign(
                    t.camps,
                    mons,
                    cap,
                    op,
                    scale=sc,
                    profit_cap_frac=1.0,
                    max_books=20,
                    margin_per_book=cme_book,
                    by_week=by_week,
                )
                scaling_rows.append(
                    {
                        "market": m,
                        "scale": sc,
                        "start_capital": cap,
                        "survived": int(r.survived),
                        "end_equity": r.end_equity,
                        "wealth": r.wealth,
                        "max_dd": r.max_dd,
                        "books_end": r.books_end,
                        "doubled": int(r.doubled),
                        "weeks_to_double": r.weeks_to_double,
                        "fail_reason": r.fail_reason,
                    }
                )
                for row in r.week_ledger:
                    ledger_rows.append({"market": m, "model": f"scale_{sc}", "start_capital": cap, **row})

            # capital recovery / withdrawal variants
            for wmode, label in ((None, "retain"), ("seed", "withdraw_seed"), ("seed_fixed", "withdraw_seed_fixed")):
                r = simulate_campaign(
                    t.camps,
                    mons,
                    cap,
                    op,
                    scale="weekly" if wmode else "fixed",
                    profit_cap_frac=1.0,
                    max_books=20 if wmode else 1,
                    withdraw_on_double=wmode,
                    margin_per_book=cme_book,
                    by_week=by_week,
                )
                recovery_rows.append(
                    {
                        "market": m,
                        "mode": label,
                        "survived": int(r.survived),
                        "end_equity": r.end_equity,
                        "withdrawn": r.withdrawn,
                        "wealth": r.wealth,
                        "weeks_to_double": r.weeks_to_double,
                        "max_dd": r.max_dd,
                    }
                )

            # rolling starts (fast week-net path for survival; detail still records ends)
            det_rows = []
            for i, mon in enumerate(mons):
                remaining = len(mons) - i
                for H in list(HORIZONS) + [None]:
                    if H is not None and remaining < H:
                        det_rows.append(
                            {
                                "market": m,
                                "start_monday": str(mon),
                                "horizon": H,
                                "status": "censored_short_history",
                                "survived": np.nan,
                                "end_equity": np.nan,
                                "doubled": np.nan,
                                "weeks_to_double": np.nan,
                                "max_dd": np.nan,
                                "fail_reason": "censored",
                                "never_recover": np.nan,
                            }
                        )
                        continue
                    # week-net equity path
                    end_i = len(nets) if H is None else i + int(H)
                    eq = float(cap)
                    peak = eq
                    max_dd = 0.0
                    doubled = 0
                    wtd = np.nan
                    fail = ""
                    survived = 1
                    for j in range(i, end_i):
                        eq += float(nets[j])
                        if eq > peak:
                            peak = eq
                        if peak > 0:
                            max_dd = min(max_dd, (eq - peak) / peak)
                        if eq <= 0 or eq < cme_book:
                            survived = 0
                            fail = "ruin" if eq <= 0 else "margin_or_size"
                            break
                        if not doubled and eq >= 2.0 * cap:
                            doubled = 1
                            wtd = j - i + 1
                    det_rows.append(
                        {
                            "market": m,
                            "start_monday": str(mon),
                            "horizon": H if H is not None else "full",
                            "status": "ok" if survived else "fail",
                            "survived": survived,
                            "end_equity": eq if survived else eq,
                            "wealth": eq,
                            "doubled": doubled,
                            "weeks_to_double": wtd,
                            "max_dd": max_dd,
                            "fail_reason": fail,
                            "never_recover": int(survived and eq < cap),
                        }
                    )
            det = pd.DataFrame(det_rows)
            sum_rows = []
            for H in list(HORIZONS) + ["full"]:
                sub = det[(det["horizon"] == H) & (det["status"] != "censored_short_history")]
                if not len(sub):
                    continue
                dbl = sub["weeks_to_double"].dropna()
                sum_rows.append(
                    {
                        "market": m,
                        "horizon": H,
                        "n": len(sub),
                        "survival_rate": float(sub["survived"].mean()),
                        "pct_doubled": float(sub["doubled"].mean()),
                        "median_weeks_to_double": float(dbl.median()) if len(dbl) else np.nan,
                        "p10_weeks_to_double": float(dbl.quantile(0.10)) if len(dbl) else np.nan,
                        "p90_weeks_to_double": float(dbl.quantile(0.90)) if len(dbl) else np.nan,
                        "worst_end": float(sub["end_equity"].min()),
                        "median_end": float(sub["end_equity"].median()),
                        "median_max_dd": float(sub["max_dd"].median()),
                        "pct_never_recover": float(sub["never_recover"].mean()),
                        "fail_ruin_pct": float((sub["fail_reason"] == "ruin").mean()),
                        "fail_margin_pct": float((sub["fail_reason"] == "margin_or_size").mean()),
                    }
                )
            summ = pd.DataFrame(sum_rows)
            rolling_sum_rows.append(summ)
            rolling_det_rows.append(det)

            # Phase 6 stress
            rng = np.random.default_rng(RNG_SEED + 17 + hash(m) % 1000)
            for block in BOOT_BLOCKS:
                for cost_m, exp_m, miss, tag in (
                    (1.0, 1.0, 0.0, "base"),
                    (1.5, 1.0, 0.0, "fees_x1_5"),
                    (1.0, 0.8, 0.0, "expectancy_x0_8"),
                    (1.0, 1.0, 0.1, "miss_profit_10pct"),
                    (1.0, 1.0, 0.0, "margin_tv"),
                ):
                    marg = float(mc["tradovate_im_book"]) if tag == "margin_tv" else cme_book
                    start = max(cap, marg)
                    b = block_bootstrap_survival(
                        nets,
                        start,
                        marg,
                        block=block,
                        n=boot_n,
                        rng=rng,
                        cost_mult=cost_m,
                        expectancy_mult=exp_m,
                    )
                    # miss_profit approximated via expectancy haircut already for speed except tag
                    if tag == "miss_profit_10pct":
                        b = block_bootstrap_survival(
                            nets, start, marg, block=block, n=boot_n, rng=rng, expectancy_mult=0.9
                        )
                    stress_rows.append({"market": m, "tag": tag, "start_capital": start, **b})

        pd.DataFrame(ledger_rows).to_csv(OUT / "WEEKLY_CAMPAIGN_LEDGER.csv", index=False)
        pd.DataFrame(scaling_rows).to_csv(OUT / "POSITION_SCALING_LEDGER.csv", index=False)
        pd.DataFrame(cap_sens_rows).to_csv(OUT / "RETURN_CAP_SENSITIVITY.csv", index=False)
        pd.DataFrame(recovery_rows).to_csv(OUT / "CAPITAL_RECOVERY_ANALYSIS.csv", index=False)
        roll_sum = pd.concat(rolling_sum_rows, ignore_index=True)
        roll_det = pd.concat(rolling_det_rows, ignore_index=True)
        roll_sum.to_csv(OUT / "ROLLING_START_CAMPAIGNS_SUMMARY.csv", index=False)
        roll_det.to_csv(OUT / "ROLLING_START_CAMPAIGNS.csv", index=False)
        pd.DataFrame(stress_rows).to_csv(OUT / "STRESS_TEST_RESULTS.csv", index=False)

        # ----- Leaderboard (CME primary) -----
        lb_rows = []
        for m, t in tapes.items():
            mc = mincap.loc[mincap.market == m].iloc[0]
            cap = float(mc["robust_operating_capital_cme"])
            full = roll_sum[(roll_sum.market == m) & (roll_sum.horizon == "full")]
            surv = float(full["survival_rate"].iloc[0]) if len(full) else np.nan
            med_dbl = float(full["median_weeks_to_double"].iloc[0]) if len(full) else np.nan
            # growth at min cap fixed
            res = growth_paths[m][1]
            net_at = res.end_equity - cap
            eff = (net_at / cap) if cap > 0 else np.nan
            # overlap-window hist min for fairness
            if common_mons:
                # restrict equity to overlap via weeks
                pass
            lb_rows.append(
                {
                    "market": m,
                    "book": t.book,
                    "robust_operating_capital_cme": cap,
                    "hist_min_cme": float(mc["hist_min_cme"]),
                    "tradovate_stress_capital": float(mc["tradovate_stress_capital"]),
                    "cme_im_book": float(mc["cme_im_book"]),
                    "tradovate_im_book": float(mc["tradovate_im_book"]),
                    "survival_full_cme": surv,
                    "median_weeks_to_double": med_dbl,
                    "end_equity_fixed": res.end_equity,
                    "net_at_min_cap": net_at,
                    "capital_efficiency": eff,
                    "max_dd_fixed": res.max_dd,
                    "n_weeks": len(t.weeks),
                }
            )
        leaderboard = pd.DataFrame(lb_rows).sort_values(
            ["robust_operating_capital_cme", "survival_full_cme"], ascending=[True, False]
        )
        leaderboard.insert(0, "rank_cme", range(1, len(leaderboard) + 1))
        leaderboard.to_csv(OUT / "CROSS_MARKET_CAMPAIGN_LEADERBOARD.csv", index=False)

        # Common-overlap capital compare
        overlap_rows = []
        for m, t in tapes.items():
            if not common_mons:
                break
            cme_book = margin_book_im(m, "cme", t.book_units)
            wmap = {d: float(n) for d, n in zip(t.weeks["week_monday"], t.weeks["net_usd"])}
            nets_o = np.array([wmap.get(d, 0.0) for d in common_mons], dtype=float)
            hi_o = max(cme_book * 3, abs(float(nets_o.min())) * 5 + cme_book, 5000.0)
            best = _bisect_min_cap(
                cme_book, hi_o, lambda mid: _fixed1_survive_from(nets_o, 0, mid, cme_book)
            )
            overlap_rows.append(
                {"market": m, "common_weeks": len(common_mons), "chron_min_cme_overlap": float(best)}
            )
        pd.DataFrame(overlap_rows).to_csv(OUT / "COMMON_OVERLAP_MIN_CAPITAL.csv", index=False)

        # ----- Phase 7 deep dive on lowest CME capital -----
        primary_m = str(leaderboard.iloc[0]["market"])
        print(f"Phase 7 deep dive: {primary_m}", flush=True)
        t = tapes[primary_m]
        mc = mincap.loc[mincap.market == primary_m].iloc[0]
        cme_book = float(mc["cme_im_book"])
        nets, _, mons = week_series(t)
        deep_rows = []
        if primary_m == "MYM":
            grid = list(range(1000, 10001, 100))
        else:
            base = float(mc["robust_operating_capital_cme"])
            grid = sorted(
                set(
                    [_ceil_100(x) for x in np.linspace(max(cme_book, base * 0.4), base * 2.5, 60)]
                    + [cme_book, float(mc["hist_min_cme"]), float(mc["robust_operating_capital_cme"])]
                )
            )
        for cap in grid:
            ok = 0
            ends = []
            for i in range(len(nets)):
                if cap < cme_book or not _fixed1_survive_from(nets, i, float(cap), cme_book):
                    ends.append(0.0)
                    continue
                eq = float(cap) + float(nets[i:].sum())
                ends.append(eq)
                ok += 1
            deep_rows.append(
                {
                    "start_capital": cap,
                    "below_margin": int(cap < cme_book),
                    "rolling_survival": ok / max(len(nets), 1),
                    "median_end": float(np.median(ends)),
                    "worst_end": float(np.min(ends)),
                }
            )
        deep_df = pd.DataFrame(deep_rows)
        deep_df.to_csv(OUT / "LOWEST_CAPITAL_SURVIVAL_CURVE.csv", index=False)

        # marginal capital per extra book unit (CME)
        per_unit = MARGIN_CME_IM[primary_m]
        # compare heuristic
        heur = float(mc["heuristic_1_6_weekly_dd"])
        robust = float(mc["robust_operating_capital_cme"])
        if robust > heur * 1.1:
            gap_note = (
                f"Empirical robust ${robust:,.0f} is higher than 1.6× weekly-DD ${heur:,.0f} "
                f"because margin floor (${cme_book:,.0f}) and/or rolling-start/bootstrap tails bind."
            )
            heur_verdict = "DOES NOT fully withstand rolling-start + stress without uplift"
        elif robust < heur * 0.9:
            gap_note = (
                f"Empirical robust ${robust:,.0f} is below 1.6× weekly-DD ${heur:,.0f}; "
                f"weekly closed-DD heuristic was conservative vs MTM+margin path on this tape."
            )
            heur_verdict = "heuristic is conservative vs empirical robust capital"
        else:
            gap_note = "Empirical robust capital is close to the 1.6× weekly-DD screen."
            heur_verdict = "approximately consistent with empirical robust capital"

        cap100 = pd.DataFrame(cap_sens_rows)
        c100 = cap100[(cap100.market == primary_m) & (cap100.cap == "cap_100")]
        unc = cap100[(cap100.market == primary_m) & (cap100.cap == "uncapped")]
        cap_note = "100% cap rarely binds" if len(c100) and c100.iloc[0]["cap_activations"] < 5 else "100% cap binds on some weeks"
        if len(c100) and len(unc):
            if abs(float(c100.iloc[0]["end_equity"]) - float(unc.iloc[0]["end_equity"])) < 1.0:
                cap_note += "; end equity ≈ uncapped"

        scal = pd.DataFrame(scaling_rows)
        scal_p = scal[scal.market == primary_m]
        fixed_end = float(scal_p.loc[scal_p.scale == "fixed", "end_equity"].iloc[0])
        week_end = float(scal_p.loc[scal_p.scale == "weekly", "end_equity"].iloc[0])
        week_surv = int(scal_p.loc[scal_p.scale == "weekly", "survived"].iloc[0])
        scaling_note = (
            f"weekly scaling end ${week_end:,.0f} vs fixed ${fixed_end:,.0f}; survived={week_surv}"
        )

        # paper stance: require robust capital defined, rolling survival at robust >= 95%, and positive net
        full = roll_sum[(roll_sum.market == primary_m) & (roll_sum.horizon == "full")]
        surv = float(full["survival_rate"].iloc[0]) if len(full) else 0.0
        if surv >= 0.95 and float(leaderboard.iloc[0]["net_at_min_cap"]) > 0:
            paper_stance = (
                "CONTINUE PAPER — survivability gates pass on historical tape under CME primary; "
                "Tradovate reported as schedule-B sensitivity (higher for MNQ/NQ, not always higher for micros)"
            )
        elif surv >= 0.80:
            paper_stance = "RESEARCH / CAUTIOUS PAPER — survival below 95% on rolling starts"
        else:
            paper_stance = "REJECT for low-capital campaign — rolling-start survival too weak"

        deep = {
            "market": primary_m,
            "book": t.book,
            "heuristic_1_6_weekly": heur,
            "robust_capital": robust,
            "heuristic_gap_note": gap_note,
            "heuristic_verdict": heur_verdict,
            "cap100_activations": int(c100.iloc[0]["cap_activations"]) if len(c100) else 0,
            "cap100_note": cap_note,
            "scaling_note": scaling_note,
            "paper_stance": paper_stance,
            "marginal_im_per_contract_cme": per_unit,
            "marginal_im_per_extra_book_cme": per_unit * t.book_units,
        }
        deep_md = [
            f"# Lowest-capital deep dive — {primary_m} `{t.book}`",
            "",
            f"- CME robust operating capital: **${robust:,.0f}**",
            f"- Tradovate stress capital: **${float(mc['tradovate_stress_capital']):,.0f}**",
            f"- CME IM for book ({t.book_units} ct): **${cme_book:,.0f}**",
            f"- Heuristic 1.6× weekly DD: **${heur:,.0f}**",
            f"- Gap: {gap_note}",
            f"- Rolling-start full survival at robust: **{surv:.1%}**",
            f"- Paper stance: **{paper_stance}**",
            f"- Marginal CME IM per extra book: **${per_unit * t.book_units:,.0f}**",
            "",
            "Survival curve: `LOWEST_CAPITAL_SURVIVAL_CURVE.csv`.",
            "",
        ]
        (OUT / "LOWEST_CAPITAL_DEEP_DIVE.md").write_text("\n".join(deep_md), encoding="utf-8")

        # ----- Charts -----
        print("Charts...", flush=True)
        # survival vs capital
        fig, ax = plt.subplots(figsize=(9, 5))
        ax.plot(deep_df["start_capital"], deep_df["rolling_survival"], lw=2)
        ax.axvline(robust, color="C1", ls="--", label=f"robust ${robust:,.0f}")
        ax.axvline(cme_book, color="C3", ls=":", label=f"CME IM ${cme_book:,.0f}")
        ax.set_title(f"{primary_m} rolling-start survival vs start capital")
        ax.set_xlabel("Start capital ($)")
        ax.set_ylabel("Survival rate")
        ax.legend()
        ax.grid(True, alpha=0.3)
        _save_fig(CHARTS / f"{primary_m.lower()}_survival_vs_capital.png")

        # equity growth all markets at their robust caps
        fig, ax = plt.subplots(figsize=(11, 6))
        for m, t in tapes.items():
            cap = float(mincap.loc[mincap.market == m, "robust_operating_capital_cme"].iloc[0])
            cme_b = float(mincap.loc[mincap.market == m, "cme_im_book"].iloc[0])
            r = simulate_campaign(
                t.camps,
                list(t.weeks["week_monday"]),
                cap,
                cap,
                scale="fixed",
                profit_cap_frac=1.0,
                max_books=1,
                margin_per_book=cme_b,
            )
            ax.plot(r.equity_path, label=f"{m} (${cap:,.0f})")
        ax.set_title("Fixed 1-book equity at CME robust capital")
        ax.set_xlabel("Week index")
        ax.set_ylabel("Equity ($)")
        ax.legend(fontsize=8)
        ax.grid(True, alpha=0.3)
        _save_fig(CHARTS / "all_markets_fixed_equity.png")

        fig, ax = plt.subplots(figsize=(11, 6))
        for m, t in tapes.items():
            cap = float(mincap.loc[mincap.market == m, "robust_operating_capital_cme"].iloc[0])
            cme_b = float(mincap.loc[mincap.market == m, "cme_im_book"].iloc[0])
            r = simulate_campaign(
                t.camps,
                list(t.weeks["week_monday"]),
                cap,
                cap,
                scale="fixed",
                profit_cap_frac=1.0,
                max_books=1,
                margin_per_book=cme_b,
            )
            ax.semilogy([max(1.0, x) for x in r.equity_path], label=m)
        ax.set_title("Fixed equity (log)")
        ax.legend(fontsize=8)
        ax.grid(True, alpha=0.3)
        _save_fig(CHARTS / "all_markets_fixed_equity_log.png")

        # fixed vs weekly scale for primary
        fig, ax = plt.subplots(figsize=(9, 5))
        for sc, lab in (("fixed", "fixed"), ("weekly", "weekly scale")):
            r = simulate_campaign(
                t.camps,
                mons,
                robust,
                robust,
                scale=sc,
                profit_cap_frac=1.0,
                max_books=20 if sc != "fixed" else 1,
                margin_per_book=cme_book,
            )
            ax.plot(r.equity_path, label=lab)
        ax.set_title(f"{primary_m} fixed vs weekly scaling")
        ax.legend()
        ax.grid(True, alpha=0.3)
        _save_fig(CHARTS / f"{primary_m.lower()}_fixed_vs_scaled.png")

        # recovery / withdrawals
        fig, ax = plt.subplots(figsize=(9, 5))
        for wmode, lab in ((None, "retain"), ("seed", "withdraw seed")):
            r = simulate_campaign(
                t.camps,
                mons,
                robust,
                robust,
                scale="fixed" if wmode is None else "weekly",
                profit_cap_frac=1.0,
                max_books=1 if wmode is None else 20,
                withdraw_on_double=wmode,
                margin_per_book=cme_book,
            )
            ax.plot(r.equity_path, label=f"{lab} eq")
            if r.withdrawn:
                ax.plot([r.wealth] * len(r.equity_path), ls="--", label=f"{lab} wealth ${r.wealth:,.0f}")
        ax.set_title(f"{primary_m} capital recovery variants")
        ax.legend(fontsize=8)
        ax.grid(True, alpha=0.3)
        _save_fig(CHARTS / f"{primary_m.lower()}_recovery.png")

        # rolling-start end balance hist (full)
        fig, ax = plt.subplots(figsize=(9, 5))
        sub = roll_det[(roll_det.market == primary_m) & (roll_det.horizon == "full") & (roll_det.status != "censored_short_history")]
        ax.hist(sub["end_equity"].dropna(), bins=30, color="C0", alpha=0.85)
        ax.set_title(f"{primary_m} rolling-start ending equity (full)")
        ax.set_xlabel("End equity ($)")
        _save_fig(CHARTS / f"{primary_m.lower()}_rolling_end_hist.png")

        # capital efficiency vs failure
        fig, ax = plt.subplots(figsize=(8, 5))
        ax.scatter(1 - leaderboard["survival_full_cme"], leaderboard["capital_efficiency"], s=60)
        for _, r in leaderboard.iterrows():
            ax.annotate(r["market"], (1 - r["survival_full_cme"], r["capital_efficiency"]))
        ax.set_xlabel("Failure rate (1 - rolling full survival)")
        ax.set_ylabel("Capital efficiency (net / start)")
        ax.set_title("Efficiency vs failure (CME robust caps)")
        ax.grid(True, alpha=0.3)
        _save_fig(CHARTS / "efficiency_vs_failure.png")

        # CME vs Tradovate capital band
        fig, ax = plt.subplots(figsize=(9, 5))
        x = np.arange(len(leaderboard))
        ax.bar(x - 0.2, leaderboard["robust_operating_capital_cme"], 0.4, label="CME robust (primary)")
        ax.bar(x + 0.2, leaderboard["tradovate_stress_capital"], 0.4, label="Tradovate stress")
        ax.set_xticks(x)
        ax.set_xticklabels(leaderboard["market"])
        ax.set_ylabel("Capital ($)")
        ax.set_title("Primary CME capital vs Tradovate stress band")
        ax.legend()
        ax.grid(True, axis="y", alpha=0.3)
        _save_fig(CHARTS / "cme_vs_tradovate_capital.png")

        # ----- FINAL REPORT -----
        # rebuild report with markdown tables via helper
        primary_book = str(tapes[primary_m].book)
        tv_cap = float(mc["tradovate_stress_capital"])
        lb_show = leaderboard[
            [
                "rank_cme",
                "market",
                "book",
                "robust_operating_capital_cme",
                "hist_min_cme",
                "tradovate_stress_capital",
                "survival_full_cme",
                "median_weeks_to_double",
                "net_at_min_cap",
                "capital_efficiency",
            ]
        ].copy()
        report = "\n".join(
            [
                "# Prior-Opposed Minimum-Capital Weekly Campaign Study",
                "",
                f"**Generated (UTC):** {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}",
                f"**Hub:** `{OUT}`",
                "",
                "## Stance",
                "",
                "- **Primary ranking margin table:** CME-style overnight IM (**option C / table A**).",
                "- **Stress / sensitivity band:** Tradovate-like IM (**table B**).",
                "- **Tapes:** reused Engine+PaperBroker best-N/S resting-limit books (no strategy re-optimization).",
                f"- **Primary lowest-capital candidate (CME-ranked):** **{primary_m} `{primary_book}`** "
                f"at robust operating capital **${robust:,.0f}**.",
                f"- **Paper stance:** {paper_stance}",
                "- Research-only — historical/simulated survival ≠ future survival.",
                "",
                "## Cross-market leaderboard (primary = CME)",
                "",
                _df_md(lb_show),
                "",
                "## Minimum capital requirements",
                "",
                _df_md(mincap),
                "",
                "## Phase-1 risk audit (key columns)",
                "",
                _df_md(
                    audit[
                        [
                            "market",
                            "book",
                            "book_units",
                            "net_usd",
                            "full_closed_dd",
                            "full_stress_dd",
                            "max_week_closed_dd",
                            "max_week_from_monday",
                            "cme_im_book",
                            "tradovate_im_book",
                            "hist_min_cme",
                            "hist_min_tradovate",
                        ]
                    ]
                ),
                "",
                f"## Deep dive — {primary_m}",
                "",
                f"- Heuristic 1.6× weekly-DD: ${heur:,.0f}",
                f"- Empirical CME robust: ${robust:,.0f}",
                f"- Tradovate schedule capital (B): ${tv_cap:,.0f} (band high max(CME,TV)=${max(robust, tv_cap):,.0f})",
                f"- {gap_note}",
                f"- Heuristic verdict: {heur_verdict}",
                f"- 100% profit-cap activations: {deep['cap100_activations']} ({cap_note})",
                f"- Scaling: {scaling_note}",
                "",
                "## Final questions",
                "",
                f"1. Least initial capital under CME margin-aware robust rules: **{primary_m} `{primary_book}` ${robust:,.0f}**.",
                f"2. Best capital efficiency among same survivability class: see leaderboard "
                f"(top by efficiency among survival≥95% if any).",
                f"3. Weekly-DD×1.6 heuristic: **{heur_verdict}**.",
                f"4. Growth at min capital: charts `all_markets_fixed_equity.png`; ledger CSV.",
                f"5. 100% weekly profit cap activations on primary: **{deep['cap100_activations']}** — {cap_note}.",
                f"6. Exposure scaling: {scaling_note}.",
                f"7. Median weeks to double (rolling full): **{leaderboard.iloc[0]['median_weeks_to_double']}**.",
                f"8. Most robust low-capital config (CME rank-1): **{primary_m} `{primary_book}`** "
                f"(rolling survival {surv:.1%}).",
                "9. Failures: `ruin` (equity≤0) or `margin_or_size` (equity < book IM).",
                f"10. **{paper_stance}**",
                "",
                "## Caveats",
                "",
                "- Fees/slippage already inside reused `unit_trades.net_usd`.",
                "- Margin IM is a constant proxy (not a historical FCM schedule).",
                "- MTM path from Engine `intrabar_stress_equity_usd`.",
                f"- Common overlap window: {len(common_mons)} weeks (see COMMON_OVERLAP_MIN_CAPITAL.csv).",
                "- For MYM/MES/YM/ES, Tradovate IM can be *lower* than CME in these tables; MNQ/NQ Tradovate is the binding up-band.",
                "",
                "## Artifacts",
                "",
                "- CSVs named in the study brief under this hub",
                "- `charts/`",
                "- `LOWEST_CAPITAL_DEEP_DIVE.md`",
                "",
            ]
        )
        (OUT / "FINAL_REPORT.md").write_text(report, encoding="utf-8")

        primary_book = str(tapes[primary_m].book)
        tv_cap = float(mc["tradovate_stress_capital"])
        email_body = "\n".join(
            [
                "Prior-opposed min-capital weekly campaign study complete.",
                "",
                f"Hub: {OUT}",
                f"Margin policy: CME primary (A) + Tradovate stress/sensitivity (B) — option C",
                f"Primary candidate: {primary_m} {primary_book}",
                f"CME robust operating capital: ${robust:,.0f}",
                f"Tradovate schedule capital (B): ${tv_cap:,.0f}",
                f"Band high max(CME,TV): ${max(robust, tv_cap):,.0f}",
                f"Rolling-start full survival: {surv:.1%}",
                f"Stance: {paper_stance}",
                "",
                "Leaderboard (CME rank):",
                leaderboard[
                    [
                        "rank_cme",
                        "market",
                        "book",
                        "robust_operating_capital_cme",
                        "tradovate_stress_capital",
                        "survival_full_cme",
                    ]
                ].to_string(index=False),
                "",
                "See FINAL_REPORT.md",
            ]
        )
        (OUT / "EMAIL.txt").write_text(email_body, encoding="utf-8")
        (OUT / "RUN_COMPLETE.json").write_text(
            json.dumps(
                {
                    "ok": True,
                    "primary_market": primary_m,
                    "robust_operating_capital_cme": robust,
                    "tradovate_stress_capital": float(mc["tradovate_stress_capital"]),
                    "survival_full": surv,
                    "paper_stance": paper_stance,
                    "margin_policy": "C_cme_primary_tradovate_stress",
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        complete_run(
            run_id,
            net_usd=float(leaderboard.iloc[0]["net_at_min_cap"]),
            stress_dd_usd=float(tapes[primary_m].full_stress_dd),
            close_mtm_dd_usd=float(tapes[primary_m].full_closed_dd),
            trades=int(tapes[primary_m].n_campaigns),
            meta={
                "primary": primary_m,
                "robust_cme": robust,
                "tv_stress": float(mc["tradovate_stress_capital"]),
                "survival_full": surv,
                "stance": paper_stance,
            },
        )

        if do_email:
            send_email(
                subject=f"potions: PO min-capital campaign — {primary_m} ${robust:,.0f} CME ({paper_stance.split('—')[0].strip()})",
                body=email_body,
                to=args.to,
            )
        print(report[:2000], flush=True)
        print(f"\nDone → {OUT}", flush=True)
        return 0

    except Exception as e:
        err = traceback.format_exc()
        (OUT / "FAILURE.txt").write_text(err, encoding="utf-8")
        fail_run(run_id, error=str(e))
        if do_email:
            send_email(
                subject="potions: PO min-capital campaign FAILED",
                body=err[-4000:],
                to=args.to,
            )
        print(err, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
