"""Prior-opposed campaign *growth* extension (research-only).

Extends the completed min-capital weekly campaign study without re-running
strategy optimization or minimum-capital discovery. Locked starting capitals
and CME/Tradovate margin policy come from that hub.

Configs (each × capped@100% weekly realized vs uncapped):
  1. fixed        — original 1-book exposure, retain profits
  2. weekly       — equity / capital_per_book at every Monday
  3. monthly      — resize on calendar month change
  4. quarterly    — resize on calendar quarter change
  5. recover_seed — withdraw start capital at first 100% cumulative return;
                    continue on remaining eligible equity (fixed books sized once)

  PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src \\
    python -m live.prior_opposed_campaign_growth_study --email
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .notify_email import send_email
from .prior_opposed_min_capital_campaign_study import (
    BOOKS,
    MARGIN_CME_IM,
    MARGIN_TRADOVATE_IM,
    OUT as PARENT_OUT,
    _camp_arrays,
    _monday_of,
    load_tape,
    margin_book_im,
    week_series,
)
from .replay_audit import POINT_VALUES
from .run_ledger import begin_run, complete_run, fail_run
from .v2b_st_pmc_alignment_study import REPO

NY = "America/New_York"
OUT = PARENT_OUT / "growth"
CHARTS = OUT / "charts"

# Locked from completed min-capital study (do not rediscover).
START_CAPITAL: Dict[str, float] = {
    "MYM": 8600.0,
    "MES": 13000.0,
    "MNQ": 17200.0,
    "YM": 83600.0,
    "ES": 115000.0,
    "NQ": 255800.0,
}
MARKET_ORDER = ("MYM", "MES", "MNQ", "YM", "ES", "NQ")
CONFIGS = ("fixed", "weekly", "monthly", "quarterly", "recover_seed")
CAP_LABELS = (("cap100", 1.0), ("uncapped", None))
MAX_BOOKS = 20
OOS_SPLIT = date(2024, 1, 1)
HORIZONS = (13, 26, 52, 104)
PAPER_STANCE = (
    "CONTINUE PAPER — growth extension is research-only on historical tapes; "
    "min-capital survivability gates unchanged; no independent live validation yet."
)


def _friday_of(monday: date) -> date:
    return monday + timedelta(days=4)


def _years_between(a: date, b: date) -> float:
    return max((b - a).days / 365.25, 1e-9)


def _cagr(start: float, end: float, years: float) -> float:
    if start <= 0 or years <= 0:
        return float("nan")
    if end <= 0:
        return -1.0
    return float((end / start) ** (1.0 / years) - 1.0)


def _enrich_camps(market: str, camps: pd.DataFrame) -> pd.DataFrame:
    """Attach gross / embedded cost residual from entry/exit prices (fees+slip in tape)."""
    pv = float(POINT_VALUES[market])
    out = camps.copy()
    signed = (out["exit_price"] - out["entry_price"]).astype(float) * pv
    short = out["direction"].astype(str).str.lower().str.startswith("s")
    signed = signed.where(~short, -signed)
    # camps are trade-level aggregates; rebuild from unit rows if present
    return out.assign(gross_usd=signed, cost_usd=signed - out["net_usd"].astype(float))


def _trade_level_arrays(market: str, state: Path) -> Dict[date, dict]:
    """Per-week arrays of net/gross/cost at campaign (trade_id) level."""
    ut = pd.read_csv(state / "unit_trades.csv")
    ut["entry_ts"] = pd.to_datetime(ut["entry_ts"], utc=True).dt.tz_convert(NY)
    ut["exit_ts"] = pd.to_datetime(ut["exit_ts"], utc=True).dt.tz_convert(NY)
    pv = float(POINT_VALUES[market])
    signed = (ut["exit_price"].astype(float) - ut["entry_price"].astype(float)) * pv
    short = ut["direction"].astype(str).str.lower().str.startswith("s")
    ut["gross_usd"] = signed.where(~short, -signed)
    ut["cost_usd"] = ut["gross_usd"] - ut["net_usd"].astype(float)
    g = ut.groupby("trade_id", sort=False)
    camps = pd.DataFrame(
        {
            "trade_id": g.size().index,
            "entry_ts": g["entry_ts"].first(),
            "exit_ts": g["exit_ts"].last(),
            "net_usd": g["net_usd"].sum(),
            "gross_usd": g["gross_usd"].sum(),
            "cost_usd": g["cost_usd"].sum(),
            "units": g.size().astype(int),
            "direction": g["direction"].first(),
        }
    ).reset_index(drop=True)
    camps = camps.sort_values("entry_ts").reset_index(drop=True)
    camps["week_monday"] = camps["entry_ts"].map(_monday_of)
    by_week: Dict[date, dict] = {}
    for mon, grp in camps.groupby("week_monday", sort=False):
        by_week[mon] = {
            "net": grp["net_usd"].to_numpy(dtype=float),
            "gross": grp["gross_usd"].to_numpy(dtype=float),
            "cost": grp["cost_usd"].to_numpy(dtype=float),
        }
    return by_week


@dataclass
class GrowthResult:
    survived: bool
    fail_reason: str
    start_capital: float
    end_equity: float
    wealth: float  # account + withdrawn
    withdrawn: float
    max_dd_usd: float
    max_dd_pct: float
    weeks_run: int
    doubled: bool
    weeks_to_double: Optional[int]
    weeks_to_recover_seed: Optional[int]
    cap_activations: int
    max_books: int
    max_contracts: int
    max_margin_util: float
    equity_path: List[float] = field(default_factory=list)
    books_path: List[int] = field(default_factory=list)
    week_ledger: List[dict] = field(default_factory=list)
    annual: List[dict] = field(default_factory=list)


def simulate_growth(
    *,
    by_week: Dict[date, dict],
    week_mondays: Sequence[date],
    week_stress_dd: Dict[date, float],
    week_closed_dd: Dict[date, float],
    start_capital: float,
    capital_per_book: float,
    book_units: int,
    margin_im_per_contract: float,
    scale: str,
    profit_cap_frac: Optional[float],
    start_monday: Optional[date] = None,
    horizon_weeks: Optional[int] = None,
    max_books: int = MAX_BOOKS,
    record_ledger: bool = True,
) -> GrowthResult:
    """Chronological campaign growth walk.

    Profit cap: after a completed trade pushes realized week net >= frac * week_open,
    skip later *entries* that week (do not truncate the completing trade).
    Size only at scheduled decision points using equity available then.
    recover_seed: at first eq >= 2*start, withdraw start; continue on remainder with fixed books.
    """
    if start_monday is None:
        start_monday = week_mondays[0]
    mons = [m for m in week_mondays if m >= start_monday]
    if horizon_weeks is not None:
        mons = mons[: int(horizon_weeks)]
    if not mons:
        return GrowthResult(
            False, "no_weeks", start_capital, start_capital, start_capital, 0.0, 0.0, 0.0, 0, False, None, None, 0, 0, 0, 0.0
        )

    margin_per_book = float(margin_im_per_contract) * int(book_units)
    eq = float(start_capital)
    peak = eq
    max_dd_usd = 0.0
    max_dd_pct = 0.0
    withdrawn = 0.0
    doubled = False
    weeks_to_double: Optional[int] = None
    weeks_to_recover: Optional[int] = None
    recovered = False
    cap_act = 0
    books_fixed = max(1, min(max_books, int(eq // capital_per_book)))
    if books_fixed < 1 or eq < margin_per_book:
        return GrowthResult(
            False,
            "insufficient_start",
            start_capital,
            eq,
            eq,
            0.0,
            0.0,
            0.0,
            0,
            False,
            None,
            None,
            0,
            0,
            0,
            0.0,
        )

    last_books = books_fixed
    max_books_seen = 0
    max_contracts = 0
    max_margin_util = 0.0
    path: List[float] = [eq] if record_ledger else []
    books_path: List[int] = []
    ledger: List[dict] = []
    annual_map: Dict[int, dict] = {}
    status = "active"

    # recover_seed: fixed 1-book until seed withdrawn, then fixed books sized once
    # from remaining equity (not weekly resize — that falsely terminates on small dips).
    active_scale = "fixed" if scale == "recover_seed" else scale

    for wi, mon in enumerate(mons):
        week_open = eq
        wealth_open = eq + withdrawn

        if active_scale == "fixed":
            books = books_fixed
        else:
            allow = True
            if active_scale == "monthly" and wi > 0:
                allow = mon.month != mons[wi - 1].month
            elif active_scale == "quarterly" and wi > 0:
                q = (mon.month - 1) // 3
                pq = (mons[wi - 1].month - 1) // 3
                allow = q != pq or mon.year != mons[wi - 1].year
            if active_scale == "weekly" or allow:
                books = min(max_books, max(0, int(eq // capital_per_book)))
            else:
                books = last_books

        if books < 1 or eq < margin_per_book:
            status = "failed_margin_or_size"
            if record_ledger:
                ledger.append(
                    _ledger_row(
                        mon,
                        week_open,
                        eq,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        books,
                        book_units,
                        0,
                        0,
                        0,
                        withdrawn,
                        wealth_open,
                        status,
                        False,
                    )
                )
            return GrowthResult(
                False,
                "margin_or_size",
                start_capital,
                eq,
                eq + withdrawn,
                withdrawn,
                max_dd_usd,
                max_dd_pct,
                wi,
                doubled,
                weeks_to_double,
                weeks_to_recover,
                cap_act,
                max_books_seen,
                max_contracts,
                max_margin_util,
                path + ([eq] if record_ledger else []),
                books_path,
                ledger,
                _annual_list(annual_map),
            )

        contracts = books * int(book_units)
        margin_req = contracts * float(margin_im_per_contract)
        margin_util = (margin_req / week_open) if week_open > 0 else 0.0
        max_margin_util = max(max_margin_util, margin_util)
        max_books_seen = max(max_books_seen, books)
        max_contracts = max(max_contracts, contracts)

        week_net = 0.0
        week_gross = 0.0
        week_cost = 0.0
        realized = 0.0
        capped = False
        skipped = 0
        traded = 0
        week_peak = week_open
        week_trough = week_open
        arr = by_week.get(mon)
        if arr is not None and len(arr["net"]):
            for raw_n, raw_g, raw_c in zip(arr["net"], arr["gross"], arr["cost"]):
                if capped:
                    skipped += 1
                    continue
                pnl = float(raw_n) * books
                g = float(raw_g) * books
                c = float(raw_c) * books
                eq += pnl
                realized += pnl
                week_net += pnl
                week_gross += g
                week_cost += c
                traded += 1
                week_peak = max(week_peak, eq)
                week_trough = min(week_trough, eq)
                if eq > peak:
                    peak = eq
                dd_usd = eq - peak
                if dd_usd < max_dd_usd:
                    max_dd_usd = dd_usd
                if peak > 0:
                    dd_pct = (eq - peak) / peak
                    if dd_pct < max_dd_pct:
                        max_dd_pct = dd_pct
                if eq <= 0:
                    status = "failed_ruin"
                    if record_ledger:
                        path.append(eq)
                        books_path.append(books)
                        ledger.append(
                            _ledger_row(
                                mon,
                                week_open,
                                eq,
                                week_gross,
                                week_cost,
                                week_net,
                                week_open - week_trough,
                                week_peak - week_trough,
                                abs(float(week_stress_dd.get(mon, 0.0))) * books,
                                abs(float(week_closed_dd.get(mon, 0.0))) * books,
                                margin_util,
                                books,
                                book_units,
                                contracts,
                                traded,
                                skipped,
                                withdrawn,
                                eq + withdrawn,
                                status,
                                True,
                            )
                        )
                    return GrowthResult(
                        False,
                        "ruin",
                        start_capital,
                        eq,
                        max(0.0, eq) + withdrawn,
                        withdrawn,
                        max_dd_usd,
                        max_dd_pct,
                        wi + 1,
                        doubled,
                        weeks_to_double,
                        weeks_to_recover,
                        cap_act,
                        max_books_seen,
                        max_contracts,
                        max_margin_util,
                        path,
                        books_path,
                        ledger,
                        _annual_list(annual_map),
                    )
                if (
                    profit_cap_frac is not None
                    and week_open > 0
                    and realized >= profit_cap_frac * week_open
                ):
                    capped = True
                    cap_act += 1

        last_books = books
        withdraw_week = 0.0
        # Doubling / capital recovery (after week PnL settles)
        if not doubled and eq >= 2.0 * start_capital:
            doubled = True
            weeks_to_double = wi + 1
        if scale == "recover_seed" and not recovered and eq >= 2.0 * start_capital:
            remain = eq - start_capital
            withdraw_week = start_capital
            withdrawn += start_capital
            eq = remain
            recovered = True
            weeks_to_recover = wi + 1
            books_fixed = min(max_books, max(0, int(eq // capital_per_book)))
            active_scale = "fixed"
            last_books = max(books_fixed, 0)
            if books_fixed < 1 or eq < margin_per_book:
                status = "failed_margin_or_size_after_recover"
                if record_ledger:
                    path.append(eq)
                    books_path.append(0)
                    row = _ledger_row(
                        mon,
                        week_open,
                        eq,
                        week_gross,
                        week_cost,
                        week_net,
                        max(0.0, week_open - week_trough),
                        max(0.0, week_open - week_trough),
                        max(0.0, abs(float(week_stress_dd.get(mon, 0.0)))),
                        abs(float(week_closed_dd.get(mon, 0.0))),
                        margin_util,
                        0,
                        book_units,
                        0,
                        traded,
                        skipped,
                        withdrawn,
                        eq + withdrawn,
                        status,
                        capped,
                    )
                    row["withdrawal_this_week"] = withdraw_week
                    ledger.append(row)
                return GrowthResult(
                    False,
                    "margin_or_size",
                    start_capital,
                    eq,
                    eq + withdrawn,
                    withdrawn,
                    max_dd_usd,
                    max_dd_pct,
                    wi + 1,
                    doubled,
                    weeks_to_double,
                    weeks_to_recover,
                    cap_act,
                    max_books_seen,
                    max_contracts,
                    max_margin_util,
                    path,
                    books_path,
                    ledger,
                    _annual_list(annual_map),
                )

        wealth_close = eq + withdrawn
        status = "active_capped" if capped else ("recovered_seed" if recovered else "active")

        # annual snapshot (calendar year of week Friday)
        yr = _friday_of(mon).year
        annual_map[yr] = {
            "year": yr,
            "closing_equity": eq,
            "wealth": wealth_close,
            "withdrawn_cum": withdrawn,
            "books": books,
            "status": status,
        }

        if record_ledger:
            path.append(eq)
            books_path.append(books)
            closed_dd_week = max(0.0, week_open - week_trough)
            open_dd_week = max(0.0, abs(float(week_stress_dd.get(mon, 0.0))) * books)
            row = _ledger_row(
                mon,
                week_open,
                eq,
                week_gross,
                week_cost,
                week_net,
                closed_dd_week,
                max(closed_dd_week, week_peak - week_trough),
                open_dd_week,
                abs(float(week_closed_dd.get(mon, 0.0))) * books,
                margin_util,
                books,
                book_units,
                contracts,
                traded,
                skipped,
                withdrawn,
                wealth_close,
                status,
                capped,
            )
            row["withdrawal_this_week"] = withdraw_week
            ledger.append(row)

    return GrowthResult(
        True,
        "",
        start_capital,
        eq,
        eq + withdrawn,
        withdrawn,
        max_dd_usd,
        max_dd_pct,
        len(mons),
        doubled,
        weeks_to_double,
        weeks_to_recover,
        cap_act,
        max_books_seen,
        max_contracts,
        max_margin_util,
        path if record_ledger else [start_capital, eq],
        books_path,
        ledger,
        _annual_list(annual_map),
    )


def _ledger_row(
    mon: date,
    week_open: float,
    week_close: float,
    gross: float,
    cost: float,
    net: float,
    max_closed_dd: float,
    max_path_dd: float,
    max_open_dd: float,
    tape_closed_dd: float,
    margin_util: float,
    books: int,
    book_units: int,
    contracts: int,
    traded: int,
    skipped: int,
    withdrawn: float,
    wealth: float,
    status: str,
    capped: bool,
) -> dict:
    # Split embedded cost residual: tape does not separate commission vs slip.
    # Report full residual under commissions_and_slippage; mirror into both cols for schema.
    half = 0.5 * float(cost)
    return {
        "week_start": str(mon),
        "week_end": str(_friday_of(mon)),
        "opening_equity": week_open,
        "book_exposure": books,
        "contract_qty": contracts,
        "book_units_per_book": book_units,
        "gross_pnl": gross,
        "commissions_usd": half,
        "slippage_usd": half,
        "commissions_and_slippage_usd": cost,
        "net_pnl": net,
        "max_closed_dd": max_closed_dd,
        "max_open_dd": max_open_dd,
        "max_path_dd": max_path_dd,
        "tape_closed_dd_scaled": tape_closed_dd,
        "max_margin_utilization": margin_util,
        "closing_equity": week_close,
        "withdrawals_cum": withdrawn,
        "withdrawal_this_week": 0.0,  # filled by caller if needed
        "cumulative_economic_wealth": wealth,
        "campaigns_traded": traded,
        "campaigns_skipped_cap": skipped,
        "profit_cap_active": int(bool(capped)),
        "campaign_status": status,
    }


def _annual_list(annual_map: Dict[int, dict]) -> List[dict]:
    return [annual_map[y] for y in sorted(annual_map)]


def _summary_row(
    market: str,
    book: str,
    config: str,
    cap_label: str,
    res: GrowthResult,
    mons: Sequence[date],
) -> dict:
    years = _years_between(mons[0], _friday_of(mons[min(len(mons), res.weeks_run) - 1])) if res.weeks_run else 0.0
    end_wealth = res.wealth
    net = end_wealth - res.start_capital
    ret = (end_wealth / res.start_capital - 1.0) if res.start_capital else float("nan")
    cagr = _cagr(res.start_capital, end_wealth, years) if res.survived or end_wealth > 0 else float("nan")
    # Robust capital efficiency: CAGR / |max DD%| * survival, penalize failures.
    dd_abs = abs(res.max_dd_pct) if res.max_dd_pct != 0 else 1e-6
    eff = (cagr / dd_abs) if res.survived and not math.isnan(cagr) else -999.0
    # Also report simple net/start
    simple_eff = net / res.start_capital if res.start_capital else float("nan")
    return {
        "market": market,
        "book": book,
        "config": config,
        "profit_cap": cap_label,
        "survived": int(res.survived),
        "fail_reason": res.fail_reason,
        "start_capital": res.start_capital,
        "end_equity": res.end_equity,
        "withdrawn": res.withdrawn,
        "end_wealth": end_wealth,
        "total_net_profit": net,
        "cumulative_return": ret,
        "cagr": cagr,
        "max_dd_usd": res.max_dd_usd,
        "max_dd_pct": res.max_dd_pct,
        "weeks_to_double": res.weeks_to_double,
        "weeks_to_recover_seed": res.weeks_to_recover_seed,
        "max_book_exposure": res.max_books,
        "max_contracts": res.max_contracts,
        "max_margin_utilization": res.max_margin_util,
        "cap_activation_weeks": res.cap_activations,
        "weeks_run": res.weeks_run,
        "years": years,
        "capital_efficiency_simple": simple_eff,
        "robust_capital_efficiency": eff,
    }


def _oos_metrics(ledger: List[dict], start_capital: float, split: date) -> dict:
    if not ledger:
        return {
            "oos_net": np.nan,
            "oos_return": np.nan,
            "oos_weeks": 0,
            "is_net": np.nan,
            "is_return": np.nan,
            "is_weeks": 0,
        }
    df = pd.DataFrame(ledger)
    df["week_start"] = pd.to_datetime(df["week_start"]).dt.date
    is_df = df[df["week_start"] < split]
    oos_df = df[df["week_start"] >= split]
    def _block(sub, open0):
        if not len(sub):
            return 0.0, 0.0, 0
        net = float(sub["net_pnl"].sum())
        # return on capital at block open
        open_eq = float(sub["opening_equity"].iloc[0])
        ret = net / open_eq if open_eq else float("nan")
        return net, ret, len(sub)
    is_net, is_ret, is_n = _block(is_df, start_capital)
    oos_net, oos_ret, oos_n = _block(oos_df, start_capital)
    return {
        "is_net": is_net,
        "is_return": is_ret,
        "is_weeks": is_n,
        "oos_net": oos_net,
        "oos_return": oos_ret,
        "oos_weeks": oos_n,
        "oos_split": str(split),
    }


def _save_fig(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    plt.tight_layout()
    plt.savefig(path, dpi=120)
    plt.close()


def _write_mym_deep_dive(
    path: Path,
    rows: pd.DataFrame,
    annual: pd.DataFrame,
    rolling: pd.DataFrame,
    failures: pd.DataFrame,
) -> None:
    mym = rows[rows.market == "MYM"].copy()
    lines = [
        "# MYM Campaign Growth Deep Dive",
        "",
        f"**Generated (UTC):** {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}",
        f"**Hub:** `{OUT}`",
        "",
        "## Stance",
        "",
        f"- {PAPER_STANCE}",
        "- Starting capital locked at **$8,600** (CME robust from min-capital study).",
        "- Book: `S_5_0_0` (5 MYM contracts per book unit).",
        "- Fees/slippage embedded in reused Engine tape `net_usd`; gross reconstructed from prices.",
        "",
        "## Configuration scoreboard (MYM)",
        "",
    ]
    show = mym[
        [
            "config",
            "profit_cap",
            "survived",
            "start_capital",
            "end_wealth",
            "total_net_profit",
            "cumulative_return",
            "cagr",
            "max_dd_pct",
            "weeks_to_double",
            "weeks_to_recover_seed",
            "max_book_exposure",
            "cap_activation_weeks",
            "robust_capital_efficiency",
            "fail_reason",
        ]
    ].sort_values(["survived", "robust_capital_efficiency"], ascending=[False, False])
    try:
        lines.append(show.to_markdown(index=False))
    except Exception:
        lines.append("```")
        lines.append(show.to_string(index=False))
        lines.append("```")

    lines += [
        "",
        "## Key findings",
        "",
    ]
    fixed_u = mym[(mym.config == "fixed") & (mym.profit_cap == "uncapped")]
    weekly_u = mym[(mym.config == "weekly") & (mym.profit_cap == "uncapped")]
    monthly_u = mym[(mym.config == "monthly") & (mym.profit_cap == "uncapped")]
    recover = mym[(mym.config == "recover_seed") & (mym.profit_cap == "uncapped")]
    if len(fixed_u):
        r = fixed_u.iloc[0]
        lines.append(
            f"- **Fixed retain:** end wealth ${r.end_wealth:,.0f}, CAGR {r.cagr:.1%}, "
            f"max DD {r.max_dd_pct:.1%}, weeks-to-double {r.weeks_to_double}."
        )
    if len(weekly_u):
        r = weekly_u.iloc[0]
        lines.append(
            f"- **Weekly scaling:** survived={int(r.survived)} fail=`{r.fail_reason}` "
            f"end wealth ${r.end_wealth:,.0f}. "
            "Strict Monday resize at capital_per_book=$8,600 fails after any week that leaves equity < one book unit."
        )
    if len(monthly_u):
        r = monthly_u.iloc[0]
        lines.append(
            f"- **Monthly scaling:** survived={int(r.survived)} end wealth ${r.end_wealth:,.0f}, "
            f"max books {int(r.max_book_exposure)}, CAGR {r.cagr:.1%}."
        )
    if len(recover):
        r = recover.iloc[0]
        lines.append(
            f"- **Seed recovery:** withdrawn ${r.withdrawn:,.0f}, remaining end equity ${r.end_equity:,.0f}, "
            f"economic wealth ${r.end_wealth:,.0f}, weeks-to-recover {r.weeks_to_recover_seed}."
        )

    # Cap vs uncapped
    lines += ["", "### 100% weekly profit cap vs uncapped", ""]
    for cfg in CONFIGS:
        a = mym[(mym.config == cfg) & (mym.profit_cap == "cap100")]
        b = mym[(mym.config == cfg) & (mym.profit_cap == "uncapped")]
        if len(a) and len(b):
            lines.append(
                f"- `{cfg}`: cap activations={int(a.iloc[0].cap_activation_weeks)}; "
                f"cap end ${a.iloc[0].end_wealth:,.0f} vs uncapped ${b.iloc[0].end_wealth:,.0f}."
            )

    lines += ["", "## Annual balances (selected configs)", ""]
    if len(annual):
        ann_m = annual[annual.market == "MYM"]
        pivot_cfgs = ["fixed", "monthly", "quarterly", "recover_seed"]
        sub = ann_m[ann_m.config.isin(pivot_cfgs) & (ann_m.profit_cap == "uncapped")]
        if len(sub):
            try:
                lines.append(
                    sub.pivot_table(index="year", columns="config", values="wealth", aggfunc="last").to_markdown()
                )
            except Exception:
                lines.append("```")
                lines.append(sub.to_string(index=False))
                lines.append("```")

    lines += ["", "## Rolling-start survival (full horizon, uncapped)", ""]
    if len(rolling):
        rs = rolling[(rolling.market == "MYM") & (rolling.profit_cap == "uncapped") & (rolling.horizon == "full")]
        if len(rs):
            try:
                lines.append(
                    rs[
                        [
                            "config",
                            "n",
                            "survival_rate",
                            "median_end_wealth",
                            "p10_end_wealth",
                            "p90_end_wealth",
                            "median_weeks_to_double",
                            "fail_margin_pct",
                            "fail_ruin_pct",
                        ]
                    ].to_markdown(index=False)
                )
            except Exception:
                lines.append(rs.to_string(index=False))

    lines += ["", "## Campaign failures", ""]
    fail = failures[failures.market == "MYM"] if len(failures) else failures
    if len(fail):
        try:
            lines.append(fail.to_markdown(index=False))
        except Exception:
            lines.append(fail.to_string(index=False))
    else:
        lines.append("- No chronological full-history failures for MYM under fixed/monthly/quarterly/recover (see weekly).")

    lines += [
        "",
        "## Accounting notes",
        "",
        "- Weekly ledger distinguishes **account equity** vs **cumulative economic wealth** (equity + withdrawn seed).",
        "- Position size uses only equity at the scheduled sizing decision (never mid-week).",
        "- Uncapped multi-book paths are hypothetical vs a fixed 1-book live sleeve; margin utilization reported.",
        "- Research only — historical growth ≠ future growth.",
        "",
        "## Charts",
        "",
        "- `charts/mym_equity_linear.png`",
        "- `charts/mym_equity_log.png`",
        "- `charts/mym_weekly_exposure.png`",
        "- `charts/cross_market_leaderboard.png`",
        "",
    ]
    path.write_text("\n".join(lines) + "\n")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--quick", action="store_true", help="MYM-only + thinner rolling grid")
    args = ap.parse_args(argv)
    do_email = bool(args.email) and not bool(args.no_email)

    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)

    rid = begin_run(
        run_class="sweep",
        variant_slug="prior_opposed_campaign_growth",
        instrument=",".join(MARKET_ORDER if not args.quick else ["MYM"]),
        hub_path=str(OUT.relative_to(REPO)),
        meta={"parent": str(PARENT_OUT.relative_to(REPO)), "configs": list(CONFIGS)},
        notes="Growth extension on locked min-capital starts; no rediscovery",
    )

    try:
        markets = ("MYM",) if args.quick else MARKET_ORDER
        print("Loading tapes...", flush=True)
        tapes = {m: load_tape(m) for m in markets}
        by_weeks = {}
        stress_maps = {}
        closed_maps = {}
        for m, t in tapes.items():
            by_weeks[m] = _trade_level_arrays(m, BOOKS[m]["state"])
            stress_maps[m] = {
                d: float(s) for d, s in zip(t.weeks["week_monday"], t.weeks["stress_dd_usd"])
            }
            closed_maps[m] = {
                d: float(s) for d, s in zip(t.weeks["week_monday"], t.weeks["closed_dd_usd"])
            }

        summary_rows = []
        ledger_rows = []
        annual_rows = []
        doubling_rows = []
        scaling_rows = []
        rolling_det = []
        rolling_sum = []
        failure_rows = []
        results_store: Dict[Tuple[str, str, str], GrowthResult] = {}

        for m in markets:
            t = tapes[m]
            cap0 = float(START_CAPITAL[m])
            capital_per_book = cap0  # established capital requirement per book unit
            cme_im = float(MARGIN_CME_IM[m])
            nets, _, mons = week_series(t)
            print(f"Growth sims {m} ({len(mons)} weeks)...", flush=True)

            for config in CONFIGS:
                for cap_label, frac in CAP_LABELS:
                    res = simulate_growth(
                        by_week=by_weeks[m],
                        week_mondays=mons,
                        week_stress_dd=stress_maps[m],
                        week_closed_dd=closed_maps[m],
                        start_capital=cap0,
                        capital_per_book=capital_per_book,
                        book_units=t.book_units,
                        margin_im_per_contract=cme_im,
                        scale=config,
                        profit_cap_frac=frac,
                    )
                    results_store[(m, config, cap_label)] = res
                    row = _summary_row(m, t.book, config, cap_label, res, mons)
                    oos = _oos_metrics(res.week_ledger, cap0, OOS_SPLIT)
                    row.update(oos)
                    summary_rows.append(row)
                    scaling_rows.append(
                        {
                            "market": m,
                            "book": t.book,
                            "config": config,
                            "profit_cap": cap_label,
                            "survived": int(res.survived),
                            "fail_reason": res.fail_reason,
                            "start_capital": cap0,
                            "end_equity": res.end_equity,
                            "end_wealth": res.wealth,
                            "withdrawn": res.withdrawn,
                            "max_dd_pct": res.max_dd_pct,
                            "max_books": res.max_books,
                            "cap_activations": res.cap_activations,
                            "cagr": row["cagr"],
                            "robust_capital_efficiency": row["robust_capital_efficiency"],
                        }
                    )
                    doubling_rows.append(
                        {
                            "market": m,
                            "config": config,
                            "profit_cap": cap_label,
                            "start_capital": cap0,
                            "doubled": int(res.doubled),
                            "weeks_to_double": res.weeks_to_double,
                            "years_to_double": (
                                None
                                if res.weeks_to_double is None
                                else _years_between(mons[0], _friday_of(mons[res.weeks_to_double - 1]))
                            ),
                            "weeks_to_recover_seed": res.weeks_to_recover_seed,
                            "withdrawn": res.withdrawn,
                            "end_wealth": res.wealth,
                        }
                    )
                    if not res.survived:
                        failure_rows.append(
                            {
                                "market": m,
                                "config": config,
                                "profit_cap": cap_label,
                                "fail_reason": res.fail_reason,
                                "weeks_run": res.weeks_run,
                                "end_equity": res.end_equity,
                                "end_wealth": res.wealth,
                            }
                        )
                    for lr in res.week_ledger:
                        # fill weekly withdrawal delta
                        ledger_rows.append(
                            {
                                "market": m,
                                "book": t.book,
                                "config": config,
                                "profit_cap": cap_label,
                                "start_capital": cap0,
                                **lr,
                            }
                        )
                    for ar in res.annual:
                        annual_rows.append(
                            {
                                "market": m,
                                "book": t.book,
                                "config": config,
                                "profit_cap": cap_label,
                                "start_capital": cap0,
                                **ar,
                            }
                        )

            # Rolling-start distributions (uncapped + cap100 for primary configs)
            roll_cfgs = CONFIGS if not args.quick else ("fixed", "weekly", "monthly", "recover_seed")
            for config in roll_cfgs:
                for cap_label, frac in CAP_LABELS:
                    det = []
                    for i, mon in enumerate(mons):
                        remaining = len(mons) - i
                        for H in list(HORIZONS) + [None]:
                            if H is not None and remaining < H:
                                det.append(
                                    {
                                        "market": m,
                                        "config": config,
                                        "profit_cap": cap_label,
                                        "start_monday": str(mon),
                                        "horizon": H,
                                        "status": "censored_short_history",
                                        "survived": np.nan,
                                        "end_wealth": np.nan,
                                        "end_equity": np.nan,
                                        "doubled": np.nan,
                                        "weeks_to_double": np.nan,
                                        "max_dd_pct": np.nan,
                                        "fail_reason": "censored",
                                    }
                                )
                                continue
                            r = simulate_growth(
                                by_week=by_weeks[m],
                                week_mondays=mons,
                                week_stress_dd=stress_maps[m],
                                week_closed_dd=closed_maps[m],
                                start_capital=cap0,
                                capital_per_book=capital_per_book,
                                book_units=t.book_units,
                                margin_im_per_contract=cme_im,
                                scale=config,
                                profit_cap_frac=frac,
                                start_monday=mon,
                                horizon_weeks=H,
                                record_ledger=False,
                            )
                            det.append(
                                {
                                    "market": m,
                                    "config": config,
                                    "profit_cap": cap_label,
                                    "start_monday": str(mon),
                                    "horizon": H if H is not None else "full",
                                    "status": "ok" if r.survived else "fail",
                                    "survived": int(r.survived),
                                    "end_wealth": r.wealth,
                                    "end_equity": r.end_equity,
                                    "withdrawn": r.withdrawn,
                                    "doubled": int(r.doubled),
                                    "weeks_to_double": r.weeks_to_double,
                                    "max_dd_pct": r.max_dd_pct,
                                    "fail_reason": r.fail_reason,
                                }
                            )
                    det_df = pd.DataFrame(det)
                    rolling_det.append(det_df)
                    for H in list(HORIZONS) + ["full"]:
                        sub = det_df[(det_df.horizon == H) & (det_df.status != "censored_short_history")]
                        if not len(sub):
                            continue
                        dbl = sub["weeks_to_double"].dropna()
                        ew = sub["end_wealth"].astype(float)
                        rolling_sum.append(
                            {
                                "market": m,
                                "config": config,
                                "profit_cap": cap_label,
                                "horizon": H,
                                "n": len(sub),
                                "survival_rate": float(sub["survived"].mean()),
                                "median_end_wealth": float(ew.median()),
                                "p10_end_wealth": float(ew.quantile(0.10)),
                                "p90_end_wealth": float(ew.quantile(0.90)),
                                "mean_end_wealth": float(ew.mean()),
                                "median_weeks_to_double": float(dbl.median()) if len(dbl) else np.nan,
                                "median_max_dd_pct": float(sub["max_dd_pct"].median()),
                                "fail_ruin_pct": float((sub["fail_reason"] == "ruin").mean()),
                                "fail_margin_pct": float((sub["fail_reason"] == "margin_or_size").mean()),
                            }
                        )

        summary = pd.DataFrame(summary_rows)
        # Leaderboard: among survived configs, rank by robust capital efficiency;
        # prefer uncapped primary view but include both; also a primary fixed+uncapped board.
        lb = summary.copy()
        lb["rank_key_surv"] = lb["survived"]
        lb = lb.sort_values(
            ["survived", "robust_capital_efficiency", "capital_efficiency_simple"],
            ascending=[False, False, False],
        ).reset_index(drop=True)
        lb.insert(0, "rank", range(1, len(lb) + 1))
        # Focused leaderboard: one row per market using best surviving config by robust eff (uncapped preferred tie-break)
        focus_rows = []
        for m in markets:
            sub = summary[(summary.market == m) & (summary.survived == 1)]
            if not len(sub):
                sub = summary[summary.market == m]
            # prefer uncapped when robust eff within 5%
            sub2 = sub.copy()
            sub2["tie"] = sub2.apply(
                lambda r: r.robust_capital_efficiency + (0.01 if r.profit_cap == "uncapped" else 0.0),
                axis=1,
            )
            best = sub2.sort_values("tie", ascending=False).iloc[0]
            focus_rows.append(best)
        focus = pd.DataFrame(focus_rows).sort_values("robust_capital_efficiency", ascending=False)
        focus.insert(0, "rank_market", range(1, len(focus) + 1))

        # Write deliverables
        lb.to_csv(OUT / "CAMPAIGN_GROWTH_LEADERBOARD.csv", index=False)
        focus.to_csv(OUT / "CAMPAIGN_GROWTH_LEADERBOARD_BY_MARKET.csv", index=False)
        pd.DataFrame(ledger_rows).to_csv(OUT / "WEEKLY_GROWTH_LEDGER.csv", index=False)
        pd.DataFrame(annual_rows).to_csv(OUT / "ANNUAL_BALANCES.csv", index=False)
        pd.DataFrame(scaling_rows).to_csv(OUT / "SCALING_COMPARISON.csv", index=False)
        pd.DataFrame(doubling_rows).to_csv(OUT / "CAPITAL_DOUBLING_TIMELINES.csv", index=False)
        roll_sum_df = pd.DataFrame(rolling_sum)
        roll_sum_df.to_csv(OUT / "ROLLING_START_GROWTH.csv", index=False)
        if rolling_det:
            pd.concat(rolling_det, ignore_index=True).to_csv(OUT / "ROLLING_START_GROWTH_DETAIL.csv", index=False)
        pd.DataFrame(failure_rows).to_csv(OUT / "CAMPAIGN_FAILURES.csv", index=False)

        # Also mirror primary deliverable names into parent hub for discoverability
        for name in (
            "CAMPAIGN_GROWTH_LEADERBOARD.csv",
            "WEEKLY_GROWTH_LEDGER.csv",
            "ANNUAL_BALANCES.csv",
            "SCALING_COMPARISON.csv",
            "CAPITAL_DOUBLING_TIMELINES.csv",
            "ROLLING_START_GROWTH.csv",
        ):
            src = OUT / name
            if src.exists():
                (PARENT_OUT / name).write_bytes(src.read_bytes())

        # Charts — all markets equity (fixed uncapped + monthly uncapped)
        fig, ax = plt.subplots(figsize=(11, 6))
        for m in markets:
            r = results_store.get((m, "fixed", "uncapped"))
            if r and r.equity_path:
                ax.plot(r.equity_path, label=f"{m} fixed")
        ax.set_title("Account equity — fixed 1-book (uncapped)")
        ax.set_xlabel("Week index")
        ax.set_ylabel("Equity ($)")
        ax.legend(fontsize=8)
        ax.grid(True, alpha=0.3)
        _save_fig(CHARTS / "all_markets_fixed_equity_linear.png")

        fig, ax = plt.subplots(figsize=(11, 6))
        for m in markets:
            r = results_store.get((m, "fixed", "uncapped"))
            if r and r.equity_path:
                y = np.maximum(np.array(r.equity_path, dtype=float), 1.0)
                ax.semilogy(y, label=f"{m} fixed")
        ax.set_title("Account equity (log) — fixed 1-book (uncapped)")
        ax.set_xlabel("Week index")
        ax.set_ylabel("Equity ($)")
        ax.legend(fontsize=8)
        ax.grid(True, alpha=0.3, which="both")
        _save_fig(CHARTS / "all_markets_fixed_equity_log.png")

        # MYM deep charts
        if "MYM" in tapes:
            fig, ax = plt.subplots(figsize=(11, 6))
            for config, lab in (
                ("fixed", "fixed"),
                ("weekly", "weekly"),
                ("monthly", "monthly"),
                ("quarterly", "quarterly"),
                ("recover_seed", "recover seed"),
            ):
                r = results_store.get(("MYM", config, "uncapped"))
                if not r:
                    continue
                # wealth path from ledger if present
                if r.week_ledger:
                    w = [START_CAPITAL["MYM"]] + [row["cumulative_economic_wealth"] for row in r.week_ledger]
                    ax.plot(w, label=lab)
                else:
                    ax.plot(r.equity_path, label=lab)
            ax.set_title("MYM economic wealth — uncapped configs")
            ax.set_xlabel("Week index")
            ax.set_ylabel("Wealth ($)")
            ax.legend()
            ax.grid(True, alpha=0.3)
            _save_fig(CHARTS / "mym_equity_linear.png")

            fig, ax = plt.subplots(figsize=(11, 6))
            for config, lab in (
                ("fixed", "fixed"),
                ("monthly", "monthly"),
                ("quarterly", "quarterly"),
                ("recover_seed", "recover seed"),
            ):
                r = results_store.get(("MYM", config, "uncapped"))
                if not r or not r.week_ledger:
                    continue
                w = np.maximum(
                    np.array(
                        [START_CAPITAL["MYM"]] + [row["cumulative_economic_wealth"] for row in r.week_ledger],
                        dtype=float,
                    ),
                    1.0,
                )
                ax.semilogy(w, label=lab)
            ax.set_title("MYM economic wealth (log) — uncapped")
            ax.legend()
            ax.grid(True, alpha=0.3, which="both")
            _save_fig(CHARTS / "mym_equity_log.png")

            fig, ax = plt.subplots(figsize=(11, 5))
            for config, lab in (("fixed", "fixed"), ("monthly", "monthly"), ("quarterly", "quarterly")):
                r = results_store.get(("MYM", config, "uncapped"))
                if r and r.books_path:
                    ax.step(range(len(r.books_path)), r.books_path, where="post", label=lab)
            ax.set_title("MYM weekly book exposure")
            ax.set_xlabel("Week index")
            ax.set_ylabel("Books")
            ax.legend()
            ax.grid(True, alpha=0.3)
            _save_fig(CHARTS / "mym_weekly_exposure.png")

            # Cap vs uncapped for monthly
            fig, ax = plt.subplots(figsize=(11, 5))
            for cap_label in ("cap100", "uncapped"):
                r = results_store.get(("MYM", "monthly", cap_label))
                if r and r.week_ledger:
                    w = [START_CAPITAL["MYM"]] + [row["cumulative_economic_wealth"] for row in r.week_ledger]
                    ax.plot(w, label=f"monthly {cap_label}")
            ax.set_title("MYM monthly scaling — 100% weekly cap vs uncapped")
            ax.legend()
            ax.grid(True, alpha=0.3)
            _save_fig(CHARTS / "mym_monthly_cap_vs_uncapped.png")

        # Cross-market leaderboard chart (by-market focus)
        fig, ax = plt.subplots(figsize=(10, 5))
        focus_plot = focus.copy()
        ax.barh(
            focus_plot["market"] + " / " + focus_plot["config"],
            focus_plot["robust_capital_efficiency"].clip(lower=-5),
            color="#2a6f97",
        )
        ax.set_xlabel("Robust capital efficiency (CAGR / |max DD|)")
        ax.set_title("Cross-market growth leaderboard (best surviving config)")
        ax.invert_yaxis()
        ax.grid(True, axis="x", alpha=0.3)
        _save_fig(CHARTS / "cross_market_leaderboard.png")

        # Copy key charts to parent charts/
        parent_charts = PARENT_OUT / "charts"
        parent_charts.mkdir(parents=True, exist_ok=True)
        for fn in CHARTS.glob("*.png"):
            (parent_charts / f"growth_{fn.name}").write_bytes(fn.read_bytes())

        failures_df = pd.DataFrame(failure_rows)
        annual_df = pd.DataFrame(annual_rows)
        _write_mym_deep_dive(
            OUT / "MYM_CAMPAIGN_DEEP_DIVE.md",
            summary,
            annual_df,
            roll_sum_df,
            failures_df,
        )
        (PARENT_OUT / "MYM_CAMPAIGN_DEEP_DIVE.md").write_text((OUT / "MYM_CAMPAIGN_DEEP_DIVE.md").read_text())

        # Short growth report
        top = focus.iloc[0] if len(focus) else None
        report = [
            "# Prior-Opposed Campaign Growth Extension",
            "",
            f"**Generated (UTC):** {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}",
            f"**Hub:** `{OUT}`",
            "",
            f"**Stance:** {PAPER_STANCE}",
            "",
            "## Locked starting capitals (from min-capital study)",
            "",
        ]
        for m in markets:
            report.append(f"- {m} `{tapes[m].book}`: ${START_CAPITAL[m]:,.0f}")
        report += ["", "## By-market leaderboard (robust capital efficiency)", ""]
        cols = [
            "rank_market",
            "market",
            "config",
            "profit_cap",
            "start_capital",
            "end_wealth",
            "cagr",
            "max_dd_pct",
            "weeks_to_double",
            "cap_activation_weeks",
            "robust_capital_efficiency",
            "oos_return",
        ]
        try:
            report.append(focus[cols].to_markdown(index=False))
        except Exception:
            report.append(focus[cols].to_string(index=False))
        report += [
            "",
            "## Failures (chronological full history)",
            "",
        ]
        if len(failures_df):
            try:
                report.append(failures_df.to_markdown(index=False))
            except Exception:
                report.append(failures_df.to_string(index=False))
        else:
            report.append("- none")
        report += [
            "",
            "## Deliverables",
            "",
            "- CAMPAIGN_GROWTH_LEADERBOARD.csv",
            "- WEEKLY_GROWTH_LEDGER.csv",
            "- ANNUAL_BALANCES.csv",
            "- SCALING_COMPARISON.csv",
            "- CAPITAL_DOUBLING_TIMELINES.csv",
            "- ROLLING_START_GROWTH.csv",
            "- MYM_CAMPAIGN_DEEP_DIVE.md",
            "",
        ]
        (OUT / "GROWTH_REPORT.md").write_text("\n".join(report) + "\n")

        # EMAIL
        mym_fixed = summary[(summary.market == "MYM") & (summary.config == "fixed") & (summary.profit_cap == "uncapped")]
        mym_week = summary[(summary.market == "MYM") & (summary.config == "weekly") & (summary.profit_cap == "uncapped")]
        mym_mon = summary[(summary.market == "MYM") & (summary.config == "monthly") & (summary.profit_cap == "uncapped")]
        mym_rec = summary[(summary.market == "MYM") & (summary.config == "recover_seed") & (summary.profit_cap == "uncapped")]
        email_lines = [
            "Prior-opposed campaign growth extension complete.",
            "",
            f"Hub: {OUT}",
            f"Parent: {PARENT_OUT}",
            f"Stance: {PAPER_STANCE}",
            "",
            "Locked starts: MYM $8.6k / MES $13k / MNQ $17.2k / YM $83.6k / ES $115k / NQ $255.8k",
            "",
        ]
        if top is not None:
            email_lines.append(
                f"Top by robust capital efficiency: {top.market} {top.config}/{top.profit_cap} "
                f"eff={top.robust_capital_efficiency:.2f} CAGR={top.cagr:.1%} wealth=${top.end_wealth:,.0f}"
            )
        if len(mym_fixed):
            r = mym_fixed.iloc[0]
            email_lines.append(f"MYM fixed uncapped: wealth=${r.end_wealth:,.0f} CAGR={r.cagr:.1%} DD={r.max_dd_pct:.1%}")
        if len(mym_week):
            r = mym_week.iloc[0]
            email_lines.append(f"MYM weekly: survived={int(r.survived)} fail={r.fail_reason or '-'} wealth=${r.end_wealth:,.0f}")
        if len(mym_mon):
            r = mym_mon.iloc[0]
            email_lines.append(
                f"MYM monthly: wealth=${r.end_wealth:,.0f} max_books={int(r.max_book_exposure)} "
                f"cap_weeks={int(r.cap_activation_weeks)}"
            )
        if len(mym_rec):
            r = mym_rec.iloc[0]
            email_lines.append(
                f"MYM recover_seed: withdrawn=${r.withdrawn:,.0f} wealth=${r.end_wealth:,.0f} "
                f"weeks_to_recover={r.weeks_to_recover_seed}"
            )
        email_lines += ["", "Promote/reject: CONTINUE PAPER (no stance change)."]
        email_body = "\n".join(email_lines) + "\n"
        (OUT / "EMAIL.txt").write_text(email_body)
        (PARENT_OUT / "GROWTH_EMAIL.txt").write_text(email_body)

        complete_run(
            rid,
            net_usd=float(mym_fixed.iloc[0].total_net_profit) if len(mym_fixed) else None,
            stress_dd_usd=float(mym_fixed.iloc[0].max_dd_usd) if len(mym_fixed) else None,
            close_mtm_dd_usd=float(mym_fixed.iloc[0].max_dd_usd) if len(mym_fixed) else None,
            trades=int(tapes["MYM"].n_campaigns) if "MYM" in tapes else None,
            meta={
                "stance": PAPER_STANCE,
                "top_market": None if top is None else str(top.market),
                "top_config": None if top is None else str(top.config),
                "mym_weekly_survived": int(mym_week.iloc[0].survived) if len(mym_week) else None,
            },
        )

        if do_email:
            send_email(subject="potions: prior-opposed campaign growth extension complete", body=email_body)

        run_complete = {
            "ok": True,
            "hub": str(OUT),
            "stance": PAPER_STANCE,
            "n_markets": len(markets),
            "top_market": None if top is None else str(top.market),
            "top_config": None if top is None else f"{top.config}/{top.profit_cap}",
        }
        (OUT / "RUN_COMPLETE.json").write_text(json.dumps(run_complete, indent=2))
        print("DONE", json.dumps(run_complete), flush=True)
        return 0

    except Exception as e:
        tb = traceback.format_exc()
        print(tb, flush=True)
        fail_run(rid, notes=str(e))
        err = f"prior-opposed campaign growth FAILED\nHub: {OUT}\n\n{tb}"
        (OUT / "EMAIL.txt").write_text(err)
        if do_email or not args.no_email:
            try:
                send_email(subject="potions: prior-opposed campaign growth FAILED", body=err)
            except Exception:
                pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
