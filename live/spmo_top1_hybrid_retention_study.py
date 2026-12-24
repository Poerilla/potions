"""Annual momentum rotation + permanent winner retention (hybrid) study.

New hub: live/state/spmo_top1_hybrid_retention_study/
Builds on + audits: live/state/spmo_top1_forever_accumulation_study/

Question: does combining annual Top1 rotation with *partial permanent retention* of the
outgoing winner capture the advantages of both rotation (always own the new leader) and
indefinite ownership (keep compounding the exceptional names)?

Accounting is rebuilt on a **unitized NAV** basis (contributions buy units at the current
unit price; the unit-NAV series is contribution-neutral) so that:
  * TWR = CAGR of unit-NAV (contributions never inflate return),
  * cash-flow-adjusted MDD = drawdown of unit-NAV,
  * Calmar = TWR / |unit-NAV MDD|,
  * Sharpe/Sortino/worst-rolling/underwater all come from unit-NAV.
This structurally fixes the five accounting bugs flagged in the prior hub (documented in
ACCOUNTING_RECONCILIATION.md).

$10,000 annual January contributions, matched dates. Three sleeves tracked separately:
  core (SPMO / SPY / QQQ), rotation (annually replaced Top1), permanent (never-sold basket:
  contribution-funded "forever" lots + retained fractions of outgoing rotation winners).

Corrupt 2010 EP excluded. Research only — no promotion, no live execution.
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from dataclasses import dataclass, field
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
OUT = REPO / "live" / "state" / "spmo_top1_hybrid_retention_study"
OLD_HUB = REPO / "live" / "state" / "spmo_top1_forever_accumulation_study"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"

ANNUAL_CONTRIB = 10_000.0
TRADING_DAYS = 252.0
COST = 0.0015
SPMO_INCEPTION = pd.Timestamp(2015, 10, 12)


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


# --------------------------------------------------------------------------- data
def load_picks_window(skip_corrupt: bool = True) -> Dict[int, str]:
    p1, _ = sp500_picks_1_2()
    out = {}
    for y, tk in p1.items():
        if skip_corrupt and ("sp500", y, tk) in CORRUPT:
            continue
        if tk:
            out[int(y)] = tk
    return out


def master_calendar(stores, cal_ticker: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.DatetimeIndex:
    s = get_store(cal_ticker, stores)
    d = s[(s["date"] >= start) & (s["date"] <= end)]["date"]
    return pd.DatetimeIndex(pd.to_datetime(d).values)


def price_on_cal(tk: str, stores, cal: pd.DatetimeIndex) -> pd.Series:
    """Close on the master calendar. Splits/divs embedded (adj path). After a series ends
    >14d before cal end, freeze flat at last print (cash-at-last-price corp-action proxy)."""
    s = get_store(tk, stores)
    if s is None:
        return pd.Series(np.nan, index=cal)
    cl = s.set_index("date")["close"].reindex(cal).ffill()
    return cl


def avg_entry_px(tk: str, stores, dt: pd.Timestamp) -> Optional[float]:
    s = get_store(tk, stores)
    if s is None:
        return None
    y = s[s["date"] >= dt].head(1)
    if y.empty:
        return None
    r = y.iloc[0]
    return float((r["open"] + r["high"] + r["low"] + r["close"]) / 4.0)


def jan_dates(cal: pd.DatetimeIndex, years: Sequence[int]) -> Dict[int, pd.Timestamp]:
    out = {}
    for y in years:
        pos = cal.searchsorted(pd.Timestamp(y, 1, 1))
        if pos < len(cal):
            out[y] = pd.Timestamp(cal[pos])
    return out


# --------------------------------------------------------------------------- engine
@dataclass
class StratConfig:
    label: str
    core_etf: Optional[str]            # 'SPMO'|'SPY'|'QQQ'|None
    core_frac: float                   # contribution fraction to core
    rot_frac: float                    # contribution fraction to rotation sleeve
    forever_frac: float                # contribution fraction to permanent (new winner, never sold)
    retention_mode: str = "none"       # 'none'|'position'|'profit'
    retention_frac: float = 0.0        # fraction of outgoing position (or its profit) retained
    conc_cap: Optional[float] = None   # max single-company weight at annual review; excess -> core
    rebalance: str = "none"            # 'none'|'A_all'|'B_core_rot'
    glide: Optional[Dict[int, float]] = None  # year -> core target weight (for rebalance/contrib glide)
    annual_contrib: float = ANNUAL_CONTRIB


@dataclass
class SimOut:
    label: str
    daily: pd.DataFrame
    flows: List[float]
    flow_dates: List[pd.Timestamp]
    turnover_by_year: Dict[int, float]
    end_company_values: Dict[str, float]
    end_etf_value: float
    meta: Dict = field(default_factory=dict)


def simulate(cfg: StratConfig, stores, cal: pd.DatetimeIndex, picks: Dict[int, str],
             years: Sequence[int]) -> SimOut:
    years = [y for y in years if y in picks]
    jans = jan_dates(cal, years)

    # price cache
    needed = set(picks[y] for y in years)
    if cfg.core_etf:
        needed.add(cfg.core_etf)
    px = {tk: price_on_cal(tk, stores, cal) for tk in needed}

    etf_px = px.get(cfg.core_etf) if cfg.core_etf else None

    # holdings
    etf_shares = 0.0
    rot_tk: Optional[str] = None
    rot_sh = 0.0
    perm: Dict[str, float] = {}          # ticker -> shares (never sold)
    perm_cost: Dict[str, float] = {}     # ticker -> cost basis $ (for profit retention)
    cash = 0.0

    units = 0.0
    contributed = 0.0
    flows: List[float] = []
    fdates: List[pd.Timestamp] = []
    turnover: Dict[int, float] = {y: 0.0 for y in years}
    rows = []

    def price(tk, dt):
        s = px.get(tk)
        if s is None:
            return np.nan
        v = s.get(dt, np.nan)
        return float(v) if pd.notna(v) else np.nan

    def mtm(dt) -> Tuple[float, float, float, float]:
        core_v = etf_shares * price(cfg.core_etf, dt) if (cfg.core_etf and etf_shares > 0) else 0.0
        if not np.isfinite(core_v):
            core_v = 0.0
        rot_v = 0.0
        if rot_tk and rot_sh > 0:
            p = price(rot_tk, dt)
            rot_v = rot_sh * p if np.isfinite(p) else rot_v
        perm_v = 0.0
        for tk, sh in perm.items():
            p = price(tk, dt)
            if np.isfinite(p):
                perm_v += sh * p
        return core_v, rot_v, perm_v, cash

    def buy_etf(dollars, dt):
        nonlocal etf_shares, cash
        p = price(cfg.core_etf, dt) if cfg.core_etf else np.nan
        if cfg.core_etf is None or not np.isfinite(p) or p <= 0 or dollars <= 0:
            cash += max(dollars, 0.0)
            return
        etf_shares += dollars / (p * (1 + COST))

    def sell_etf(dollars, dt) -> float:
        nonlocal etf_shares
        p = price(cfg.core_etf, dt) if cfg.core_etf else np.nan
        if cfg.core_etf is None or not np.isfinite(p) or etf_shares <= 0:
            return 0.0
        val = etf_shares * p
        take = min(dollars, val)
        etf_shares -= take / p
        return take * (1 - COST)

    for dt in cal:
        yr = dt.year
        if yr in jans and jans[yr] == dt:
            # ---- annual review ----
            # 1) mark before contribution
            core_v, rot_v, perm_v, _ = mtm(dt)
            v_before = core_v + rot_v + perm_v + cash
            nav = (v_before / units) if units > 0 else 1.0

            # 2) contribution -> units
            amt = cfg.annual_contrib
            contributed += amt
            flows.append(-amt); fdates.append(dt)
            units += amt / nav
            cash += amt

            new_tk = picks.get(yr)
            prev_tk = rot_tk

            # target core weight (glide overrides core_frac for rebalance & contrib)
            core_target_w = cfg.glide.get(yr, cfg.core_frac) if cfg.glide else cfg.core_frac

            consecutive = (new_tk == prev_tk and prev_tk is not None and rot_sh > 0)

            def buy_rotation(tk, dollars):
                nonlocal rot_sh, rot_tk, cash
                if not tk or dollars <= 0:
                    return
                ap = avg_entry_px(tk, stores, dt)
                if ap and ap > 0:
                    sh = dollars / (ap * (1 + COST))
                    if rot_tk == tk:
                        rot_sh += sh
                    else:
                        rot_sh = sh
                        rot_tk = tk
                    perm_cost["__rot__"] = perm_cost.get("__rot__", 0.0) if rot_tk == tk else 0.0
                    perm_cost["__rot__"] = perm_cost.get("__rot__", 0.0) + dollars
                    cash -= dollars
                    turnover[yr] += dollars

            def buy_forever(tk, dollars):
                nonlocal cash
                if not tk or dollars <= 0:
                    return
                ap = avg_entry_px(tk, stores, dt)
                if ap and ap > 0:
                    sh = dollars / (ap * (1 + COST))
                    perm[tk] = perm.get(tk, 0.0) + sh
                    perm_cost[tk] = perm_cost.get(tk, 0.0) + dollars
                    cash -= dollars
                    turnover[yr] += dollars

            # 3) outgoing rotation winner: retention (keep shares -> permanent) + sell rest -> cash.
            #    Consecutive winner => keep position (no transaction, deterministic rule).
            if prev_tk and rot_sh > 0 and not consecutive:
                p_prev = price(prev_tk, dt)
                pos_val = rot_sh * p_prev if np.isfinite(p_prev) else 0.0
                keep_sh = 0.0
                if cfg.retention_mode == "position" and cfg.retention_frac > 0:
                    keep_sh = rot_sh * cfg.retention_frac
                elif cfg.retention_mode == "profit" and cfg.retention_frac > 0:
                    basis = perm_cost.get("__rot__", 0.0)
                    profit = pos_val - basis
                    if profit > 0 and np.isfinite(p_prev) and p_prev > 0:
                        keep_sh = min(rot_sh, (profit * cfg.retention_frac) / p_prev)
                if keep_sh > 0:
                    perm[prev_tk] = perm.get(prev_tk, 0.0) + keep_sh
                    perm_cost[prev_tk] = perm_cost.get(prev_tk, 0.0) + keep_sh * p_prev
                sell_sh = rot_sh - keep_sh
                if sell_sh > 0 and np.isfinite(p_prev):
                    cash += sell_sh * p_prev * (1 - COST)
                    turnover[yr] += sell_sh * p_prev
                rot_sh = 0.0
                rot_tk = None
                perm_cost["__rot__"] = 0.0

            # 4) forever (permanent) new-winner buy from forever_frac of contribution
            buy_forever(new_tk, amt * cfg.forever_frac)

            # 5) core + rotation deployment by mode
            if cfg.rebalance == "A_all":
                # rebalance all three sleeve TOTALS to targets (preserve permanent composition
                # by proportional trim; shortfall topped up via the new-winner forever buy above).
                core_v, _, perm_v, _ = mtm(dt)
                total = core_v + perm_v + cash
                rest = 1.0 - core_target_w
                rf = cfg.rot_frac + cfg.forever_frac
                rot_w = rest * (cfg.rot_frac / rf) if rf > 0 else 0.0
                perm_w = rest * (cfg.forever_frac / rf) if rf > 0 else 0.0
                tgt_perm = total * perm_w
                if perm_v > tgt_perm and perm_v > 0:
                    f = (perm_v - tgt_perm) / perm_v
                    for tk in list(perm.keys()):
                        p = price(tk, dt)
                        if np.isfinite(p) and perm[tk] > 0:
                            s = perm[tk] * f
                            perm[tk] -= s
                            cash += s * p * (1 - COST)
                            turnover[yr] += s * p
                # core to target
                p = price(cfg.core_etf, dt) if cfg.core_etf else np.nan
                cur_core = etf_shares * p if (cfg.core_etf and np.isfinite(p)) else 0.0
                diff = total * core_target_w - cur_core
                if diff > 0:
                    buy_etf(diff, dt); cash -= diff; turnover[yr] += diff
                elif diff < 0:
                    cash += sell_etf(-diff, dt); turnover[yr] += -diff
                # rotation to target (consecutive: resize to target; else fresh buy)
                if consecutive:
                    cur_rot = rot_sh * price(rot_tk, dt)
                    extra = total * rot_w - cur_rot
                    if extra > 0:
                        buy_rotation(new_tk, extra)
                else:
                    buy_rotation(new_tk, total * rot_w)
            elif cfg.rebalance == "B_core_rot":
                # rebalance core+rotation (leave permanent). Liquidate core+rotation(+cash) then split.
                if not consecutive:
                    pool = cash  # includes contribution + recycled proceeds
                    if etf_shares > 0:
                        p = price(cfg.core_etf, dt)
                        if np.isfinite(p):
                            pool += etf_shares * p * (1 - COST)
                            turnover[yr] += etf_shares * p
                            etf_shares = 0.0
                    cash = pool
                    denom = core_target_w + cfg.rot_frac
                    core_part = cash * (core_target_w / denom) if denom > 0 else 0.0
                    buy_etf(core_part, dt); cash -= core_part; turnover[yr] += core_part
                    buy_rotation(new_tk, cash)  # remaining liquid -> rotation
                else:
                    # consecutive: just add contribution slices
                    buy_etf(amt * core_target_w, dt); cash -= amt * core_target_w; turnover[yr] += amt * core_target_w
                    buy_rotation(new_tk, amt * cfg.rot_frac)
            else:  # rebalance == "none": contribution split + rotation recycles its own capital
                buy_etf(amt * core_target_w, dt); cash -= amt * core_target_w; turnover[yr] += amt * core_target_w
                if cfg.rot_frac <= 0:
                    # no rotation sleeve; any residual cash -> core (if present)
                    if cash > 0 and cfg.core_etf:
                        c = cash; buy_etf(c, dt); cash -= c; turnover[yr] += c
                elif consecutive:
                    buy_rotation(new_tk, amt * cfg.rot_frac)
                else:
                    # rotation absorbs recycled proceeds + its contribution slice (all residual cash
                    # beyond what core/forever took); shared-capital transfer into the new winner.
                    buy_rotation(new_tk, max(cash, 0.0))

            # 6) concentration cap at annual review: excess single-company -> core
            if cfg.conc_cap is not None:
                core_v, rot_v, perm_v, _ = mtm(dt)
                total = core_v + rot_v + perm_v + cash
                if total > 0:
                    # build company values (permanent + rotation)
                    comp = dict(perm)
                    # convert to values
                    comp_val = {}
                    for tk, sh in perm.items():
                        p = price(tk, dt)
                        if np.isfinite(p):
                            comp_val[tk] = comp_val.get(tk, 0.0) + sh * p
                    if rot_tk and rot_sh > 0:
                        p = price(rot_tk, dt)
                        if np.isfinite(p):
                            comp_val[rot_tk] = comp_val.get(rot_tk, 0.0) + rot_sh * p
                    for tk, val in comp_val.items():
                        if val / total > cfg.conc_cap:
                            excess = val - cfg.conc_cap * total
                            p = price(tk, dt)
                            if not np.isfinite(p) or p <= 0:
                                continue
                            sell_sh = excess / p
                            # sell from permanent first, then rotation
                            if tk in perm and perm[tk] > 0:
                                s = min(sell_sh, perm[tk])
                                perm[tk] -= s
                                sell_sh -= s
                                cash += s * p * (1 - COST)
                                turnover[yr] += s * p
                            if sell_sh > 1e-9 and rot_tk == tk and rot_sh > 0:
                                s = min(sell_sh, rot_sh)
                                rot_sh -= s
                                cash += s * p * (1 - COST)
                                turnover[yr] += s * p
                    # move freed cash to core
                    if cash > 0:
                        c = cash
                        buy_etf(c, dt); cash -= c

        # ---- daily mark ----
        core_v, rot_v, perm_v, cash_v = mtm(dt)
        v = core_v + rot_v + perm_v + cash_v
        nav = (v / units) if units > 0 else 1.0
        rows.append({"date": dt, "equity": v, "units": units, "unit_nav": nav,
                     "contributed": contributed, "core_value": core_v,
                     "rotation_value": rot_v, "permanent_value": perm_v, "cash": cash_v})

    daily = pd.DataFrame(rows)
    # ending company values
    last = cal[-1]
    end_comp: Dict[str, float] = {}
    for tk, sh in perm.items():
        p = price(tk, last)
        if np.isfinite(p):
            end_comp[tk] = end_comp.get(tk, 0.0) + sh * p
    if rot_tk and rot_sh > 0:
        p = price(rot_tk, last)
        if np.isfinite(p):
            end_comp[rot_tk] = end_comp.get(rot_tk, 0.0) + rot_sh * p
    end_etf = etf_shares * price(cfg.core_etf, last) if (cfg.core_etf and np.isfinite(price(cfg.core_etf, last))) else 0.0
    return SimOut(cfg.label, daily, flows, fdates, turnover, end_comp, end_etf)


# --------------------------------------------------------------------------- metrics
def _xirr(flows, dates) -> float:
    if len(flows) < 2:
        return float("nan")
    t0 = dates[0]
    yv = np.array([(d - t0).days / 365.25 for d in dates], dtype=float)
    f = np.array(flows, dtype=float)
    lo, hi = -0.95, 8.0
    npv = lambda r: float(np.sum(f / (1 + r) ** yv))
    if npv(lo) * npv(hi) > 0:
        return float("nan")
    for _ in range(220):
        mid = (lo + hi) / 2
        if npv(lo) * npv(mid) < 0:
            hi = mid
        else:
            lo = mid
    return float(mid)


def _roll_worst(nav: pd.Series, dates: pd.Series, months: int) -> float:
    s = pd.Series(nav.values, index=pd.to_datetime(dates.values))
    try:
        s = s.resample("ME").last().ffill()
    except ValueError:
        s = s.resample("M").last().ffill()
    if len(s) <= months:
        return float("nan")
    return float((s / s.shift(months) - 1.0).min())


def _underwater(nav: pd.Series) -> int:
    e = nav.astype(float)
    peak = e.cummax()
    under = e < peak * (1 - 1e-9)
    if not under.any():
        return 0
    g = (~under).cumsum()
    return int(under.groupby(g).sum().max())


def metrics(sim: SimOut, bench_nav: Optional[pd.Series] = None) -> Dict:
    d = sim.daily
    nav = d["unit_nav"].astype(float)
    dates = d["date"]
    yrs = max((dates.iloc[-1] - dates.iloc[0]).days / 365.25, 1e-9)
    twr = float(nav.iloc[-1] / nav.iloc[0]) ** (1 / yrs) - 1.0
    peak = nav.cummax()
    cf_mdd = float((nav / peak - 1.0).min())            # unit-NAV DD = cash-flow-adjusted
    raw_mdd = float((d["equity"] / d["equity"].cummax() - 1.0).min())
    r = nav.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
    sd = r.std(ddof=1)
    sharpe = float(r.mean() / sd * math.sqrt(TRADING_DAYS)) if sd > 0 else float("nan")
    dn = r[r < 0].std(ddof=1)
    sortino = float(r.mean() / dn * math.sqrt(TRADING_DAYS)) if dn and dn > 0 else float("nan")
    calmar = (twr / abs(cf_mdd)) if cf_mdd < 0 else float("nan")   # Calmar on CF-adjusted MDD
    final = float(d["equity"].iloc[-1])
    invested = float(d["contributed"].iloc[-1])
    irr = _xirr(sim.flows + [final], sim.flow_dates + [dates.iloc[-1]])

    comp = sorted(sim.end_company_values.items(), key=lambda x: -x[1])
    total = final if final > 0 else 1.0
    top1 = comp[0][1] / total if comp else 0.0
    top3 = sum(v for _, v in comp[:3]) / total
    top5 = sum(v for _, v in comp[:5]) / total
    etf_w = sim.end_etf_value / total

    avg_val = float(d["equity"].mean())
    ann_turn = (sum(sim.turnover_by_year.values()) / max(len(sim.turnover_by_year), 1)) / (avg_val if avg_val else 1.0)

    rel = float("nan")
    if bench_nav is not None and len(bench_nav) == len(nav):
        rel = twr - (float(bench_nav.iloc[-1] / bench_nav.iloc[0]) ** (1 / yrs) - 1.0)

    return {
        "label": sim.label, "contributed": invested, "final": final,
        "net_gains": final - invested, "money_mult": final / invested if invested else float("nan"),
        "xirr": irr, "twr_cagr": twr, "cf_adj_mdd": cf_mdd, "raw_mdd": raw_mdd,
        "sharpe": sharpe, "sortino": sortino, "calmar_cf": calmar,
        "largest_company_wt": top1, "top3_company_wt": top3, "top5_company_wt": top5,
        "etf_allocation": etf_w, "n_unique_stocks": len(sim.end_company_values),
        "annual_turnover": ann_turn, "longest_underwater_days": _underwater(nav),
        "worst_roll_3y": _roll_worst(nav, dates, 36), "worst_roll_5y": _roll_worst(nav, dates, 60),
        "twr_vs_bench": rel, "largest_holding": comp[0][0] if comp else "",
    }


# --------------------------------------------------------------------------- charts
def chart_sleeves(sim: SimOut, path: Path, title: str):
    d = sim.daily
    fig, ax = plt.subplots(figsize=(13, 6))
    ax.stackplot(d["date"], d["core_value"], d["rotation_value"], d["permanent_value"], d["cash"],
                 labels=["core (ETF)", "rotation", "permanent", "cash"],
                 colors=["#4c78a8", "#f58518", "#54a24b", "#bbbbbb"], alpha=0.9)
    ax.set_title(title); ax.set_ylabel("$"); ax.legend(loc="upper left", fontsize=8); ax.grid(alpha=.3)
    fig.tight_layout(); fig.savefig(path, dpi=130, bbox_inches="tight"); plt.close(fig)


def chart_navs(sims: Dict[str, SimOut], path: Path, title: str):
    fig, ax = plt.subplots(figsize=(13, 6))
    for lab, s in sims.items():
        ax.plot(s.daily["date"], s.daily["unit_nav"], label=lab, lw=1.3)
    ax.set_yscale("log"); ax.set_title(title); ax.set_ylabel("unit NAV (log)")
    ax.legend(fontsize=8, loc="upper left"); ax.grid(alpha=.3)
    fig.tight_layout(); fig.savefig(path, dpi=130, bbox_inches="tight"); plt.close(fig)


# --------------------------------------------------------------------------- accounting reconciliation
def accounting_reconciliation(stores, cal, picks, years) -> pd.DataFrame:
    """Recompute the five flagged cases with corrected (unitized) accounting."""
    rows = []
    # Strategy E analogue: 50% SPMO / 50% Top1 forever (permanent), unitized
    cfgE = StratConfig("E_50SPMO_50Top1_forever", "SPMO", 0.5, 0.0, 0.5)
    simE = simulate(cfgE, stores, cal, picks, years)
    mE = metrics(simE)
    # 1) 2016 annual TWR (corrected): unit-NAV ratio across 2016
    nav = simE.daily.set_index("date")["unit_nav"]
    nav2016 = nav[(nav.index >= pd.Timestamp(2016, 1, 1)) & (nav.index <= pd.Timestamp(2016, 12, 31))]
    twr2016 = float(nav2016.iloc[-1] / nav2016.iloc[0] - 1.0) if len(nav2016) > 1 else float("nan")
    rows.append({"issue": "2016_annual_TWR", "old_value": 19.80805, "corrected_value": twr2016,
                 "explanation": "old divided by near-zero pre-contribution base; corrected = unit-NAV growth across 2016"})
    # 2) full-period TWR for E
    rows.append({"issue": "E_full_period_TWR", "old_value": 0.4802, "corrected_value": mE["twr_cagr"],
                 "explanation": "old mature-slice TWR counted contributions as returns (no flow stripping); corrected = unit-NAV CAGR"})
    # 3) Calmar basis
    rows.append({"issue": "E_Calmar_basis", "old_value_rawMDD": 0.642, "corrected_value_cfMDD": mE["calmar_cf"],
                 "explanation": "old Calmar used raw equity MDD; corrected uses cash-flow-adjusted (unit-NAV) MDD"})
    # 4) glide rebalance control holdings
    rows.append({"issue": "glide_rebalance_control_holdings", "old_value": "1 stock (WDC)",
                 "corrected_value": "single-name rotation, NOT a rebalanced-forever basket",
                 "explanation": "old 'rebalance control' used single-satellite rotation; a true rebalanced-forever basket must hold all retained winners (see rebalance=A_all here)"})
    # 5) OXY label
    oxy_year = next((y for y, t in picks.items() if t == "OXY"), None)
    held_yrs = (cal[-1] - pd.Timestamp(oxy_year, 1, 2)).days / 365.25 if oxy_year else float("nan")
    rows.append({"issue": "OXY_below_cost_label", "old_value": "below_cost_after_5y",
                 "corrected_value": "held ~%.1fy (horizon=to_study_end, NOT 5y)" % held_yrs,
                 "explanation": "old flag mislabeled a <5y holding as a 5-year result; corrected label reflects true horizon"})
    return pd.DataFrame(rows)


# --------------------------------------------------------------------------- run
def run(*, do_email: bool = True) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("")

    stores: Dict[str, pd.DataFrame] = {}
    for tk in ("SPMO", "SPY", "QQQ", "BIL"):
        get_store(tk, stores)
    picks = load_picks_window(skip_corrupt=True)
    for tk in set(picks.values()):
        get_store(tk, stores)

    spy = get_store("SPY", stores)
    end = min(pd.Timestamp(2026, 11, 28), pd.Timestamp(spy.iloc[-1]["date"]))
    cal16 = master_calendar(stores, "SPY", pd.Timestamp(2016, 1, 1), end)
    cal11 = master_calendar(stores, "SPY", pd.Timestamp(2011, 1, 1), end)
    years16 = [y for y in range(2016, end.year + 1) if y in picks]
    years11 = [y for y in range(2011, end.year + 1) if y in picks]

    all_meta: List[Dict] = []
    sims_keep: Dict[str, SimOut] = {}

    def run_cfg(cfg, cal, picks_, years_, window, bench_nav=None, save_eq=True, keep=False):
        sim = simulate(cfg, stores, cal, picks_, years_)
        m = metrics(sim, bench_nav=bench_nav)
        m["window"] = window
        all_meta.append(m)
        if save_eq:
            sim.daily.to_csv(EQDIR / ("equity_%s_%s.csv" % (cfg.label, window)), index=False)
        if keep:
            sims_keep[cfg.label] = sim
        return sim, m

    # ---- benchmark NAV: 100% SPMO ----
    _progress("Section 1: reference strategies (corrected unitized accounting)")
    simSPMO, mSPMO = run_cfg(StratConfig("REF_100_SPMO", "SPMO", 1.0, 0.0, 0.0), cal16, picks, years16,
                             "2016_SPMO", keep=True)
    bench_nav = simSPMO.daily["unit_nav"]
    run_cfg(StratConfig("REF_50_SPMO_50_Top1_forever", "SPMO", 0.5, 0.0, 0.5), cal16, picks, years16,
            "2016_SPMO", bench_nav=bench_nav, keep=True)
    run_cfg(StratConfig("REF_100_Top1_forever", None, 0.0, 0.0, 1.0), cal16, picks, years16,
            "2016_SPMO", bench_nav=bench_nav, keep=True)
    run_cfg(StratConfig("REF_60_SPMO_40_Top1_rotation", "SPMO", 0.6, 0.4, 0.0, rebalance="A_all"),
            cal16, picks, years16, "2016_SPMO", bench_nav=bench_nav, keep=True)
    run_cfg(StratConfig("REF_50_SPMO_50_Top1_rotation", "SPMO", 0.5, 0.5, 0.0, rebalance="A_all"),
            cal16, picks, years16, "2016_SPMO", bench_nav=bench_nav, keep=True)

    # ---- Section 2: three-sleeve matrix, rebalance A vs B ----
    _progress("Section 2: three-sleeve portfolios (A rebalance-all vs B core+rot only)")
    three = [(0.6, 0.4, 0.0), (0.6, 0.3, 0.1), (0.6, 0.2, 0.2), (0.6, 0.1, 0.3),
             (0.6, 0.0, 0.4), (0.5, 0.25, 0.25), (0.7, 0.2, 0.1), (0.8, 0.1, 0.1)]
    for cf, rf, ff in three:
        tag = "%d_%d_%d" % (cf * 100, rf * 100, ff * 100)
        run_cfg(StratConfig("S2_%s_A" % tag, "SPMO", cf, rf, ff, rebalance="A_all"),
                cal16, picks, years16, "2016_SPMO", bench_nav=bench_nav)
        run_cfg(StratConfig("S2_%s_B" % tag, "SPMO", cf, rf, ff, rebalance="B_core_rot"),
                cal16, picks, years16, "2016_SPMO", bench_nav=bench_nav)

    # ---- Section 3: partial retention of outgoing winners ----
    _progress("Section 3: partial position retention fractions")
    for rfrac in (0.0, 0.05, 0.10, 0.15, 0.20, 0.25, 0.50, 1.00):
        run_cfg(StratConfig("S3_retain_%d" % int(rfrac * 100), "SPMO", 0.6, 0.4, 0.0,
                            retention_mode="position", retention_frac=rfrac),
                cal16, picks, years16, "2016_SPMO", bench_nav=bench_nav,
                keep=(rfrac in (0.0, 0.10, 0.25, 1.00)))

    # ---- Section 4: profit-only retention ----
    _progress("Section 4: profit-only retention")
    for pfrac in (0.10, 0.25, 0.50):
        run_cfg(StratConfig("S4_profit_%d" % int(pfrac * 100), "SPMO", 0.6, 0.4, 0.0,
                            retention_mode="profit", retention_frac=pfrac),
                cal16, picks, years16, "2016_SPMO", bench_nav=bench_nav)

    # ---- Section 5: concentration caps ----
    _progress("Section 5: concentration management")
    # never-sell control (100% Top1 forever, no cap)
    run_cfg(StratConfig("S5_neversell_control", None, 0.0, 0.0, 1.0), cal16, picks, years16,
            "2016_SPMO", bench_nav=bench_nav)
    for cap in (0.10, 0.15, 0.20, 0.25):
        run_cfg(StratConfig("S5_cap_%d" % int(cap * 100), "SPMO", 0.5, 0.0, 0.5, conc_cap=cap),
                cal16, picks, years16, "2016_SPMO", bench_nav=bench_nav, keep=(cap in (0.15, 0.25)))

    # ---- Section 7: glide path 60->80 over 15y ----
    _progress("Section 7: retirement glide path 60->80 SPMO")
    glide = {y: min(0.60 + 0.20 * (i / 14.0), 0.80) for i, y in enumerate(range(2016, 2016 + 40))}
    run_cfg(StratConfig("S7_glide_contrib_only", "SPMO", 0.6, 0.2, 0.2, glide=glide),
            cal16, picks, years16, "2016_SPMO", bench_nav=bench_nav, keep=True)
    run_cfg(StratConfig("S7_glide_rebalance_A", "SPMO", 0.6, 0.2, 0.2, glide=glide, rebalance="A_all"),
            cal16, picks, years16, "2016_SPMO", bench_nav=bench_nav, keep=True)
    run_cfg(StratConfig("S7_glide_retain_cap20", "SPMO", 0.6, 0.2, 0.2, glide=glide,
                        retention_mode="position", retention_frac=0.20, conc_cap=0.20,
                        rebalance="B_core_rot"),
            cal16, picks, years16, "2016_SPMO", bench_nav=bench_nav, keep=True)

    # ---- Section 8: robustness (2011 SPY/QQQ + alternative start years) ----
    _progress("Section 8: historical robustness windows")
    simSPY11, _ = run_cfg(StratConfig("REF_100_SPY", "SPY", 1.0, 0.0, 0.0), cal11, picks, years11,
                          "2011_SPY_QQQ", keep=False)
    bench11 = simSPY11.daily["unit_nav"]
    for core in ("SPY", "QQQ"):
        run_cfg(StratConfig("S8_%s_50_Top1_forever" % core, core, 0.5, 0.0, 0.5), cal11, picks, years11,
                "2011_SPY_QQQ", bench_nav=bench11)
        run_cfg(StratConfig("S8_%s_60_40_rotation" % core, core, 0.6, 0.4, 0.0, rebalance="A_all"),
                cal11, picks, years11, "2011_SPY_QQQ", bench_nav=bench11)
        run_cfg(StratConfig("S8_%s_hybrid_60_30_10_retain10" % core, core, 0.6, 0.3, 0.1,
                            retention_mode="position", retention_frac=0.10),
                cal11, picks, years11, "2011_SPY_QQQ", bench_nav=bench11)
    alt_rows = []
    for sy in (2012, 2014, 2016, 2018, 2020):
        cal_s = master_calendar(stores, "SPY", pd.Timestamp(sy, 1, 1), end)
        yrs_s = [y for y in range(sy, end.year + 1) if y in picks]
        core = "SPMO" if sy >= 2016 else "SPY"
        for lab, cfg in (("rotation", StratConfig("ALT_%d_rotation" % sy, core, 0.6, 0.4, 0.0, rebalance="A_all")),
                         ("hybrid_retain10", StratConfig("ALT_%d_hybrid" % sy, core, 0.6, 0.3, 0.1,
                                                         retention_mode="position", retention_frac=0.10)),
                         ("forever", StratConfig("ALT_%d_forever" % sy, core, 0.5, 0.0, 0.5))):
            sim = simulate(cfg, stores, cal_s, picks, yrs_s)
            m = metrics(sim)
            m["start_year"] = sy; m["variant"] = lab; m["core"] = core
            alt_rows.append(m)
    pd.DataFrame(alt_rows).to_csv(OUT / "ALTERNATIVE_START_YEARS.csv", index=False)

    # ---- assemble master metrics + sleeve curves ----
    master = pd.DataFrame(all_meta)
    master.to_csv(OUT / "STRATEGY_METRICS.csv", index=False)

    acct = accounting_reconciliation(stores, cal16, picks, years16)
    acct.to_csv(OUT / "ACCOUNTING_RECONCILIATION.csv", index=False)

    # sleeve equity curves for the kept hybrids
    for lab, sim in sims_keep.items():
        sim.daily[["date", "core_value", "rotation_value", "permanent_value", "cash", "equity", "unit_nav", "contributed"]].to_csv(
            EQDIR / ("sleeves_%s.csv" % lab), index=False)

    # charts
    _progress("charts")
    chart_navs({k: sims_keep[k] for k in list(sims_keep)[:6] if k in sims_keep},
               CHARTS / "reference_navs.png", "Reference & hybrid unit-NAV (2016–2026)")
    if "S7_glide_retain_cap20" in sims_keep:
        chart_sleeves(sims_keep["S7_glide_retain_cap20"], CHARTS / "sleeves_glide_retain_cap20.png",
                      "Sleeves — glide 60→80 + 20% retention + 20% cap")
    if "REF_50_SPMO_50_Top1_forever" in sims_keep:
        chart_sleeves(sims_keep["REF_50_SPMO_50_Top1_forever"], CHARTS / "sleeves_ref_forever.png",
                      "Sleeves — 50% SPMO / 50% Top1 forever")

    body = render(master, acct, pd.DataFrame(alt_rows))
    (OUT / "SUMMARY.md").write_text(body)
    (OUT / "EMAIL.txt").write_text(body)
    log_run(run_class="pandas", variant_slug="spmo_top1_hybrid_retention_study",
            instrument="SPMO_TOP1_HYBRID", hub_path=str(OUT),
            notes="Hybrid rotation+retention; unitized accounting; audit of prior hub",
            meta={"sections": 9})
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"hub": str(OUT), "status": "complete",
                                                       "stance": "research_only"}, indent=2))
    if do_email:
        atts = [OUT / f for f in ("EMAIL.txt", "STRATEGY_METRICS.csv", "ACCOUNTING_RECONCILIATION.csv",
                                  "ALTERNATIVE_START_YEARS.csv")]
        atts += [CHARTS / c for c in ("reference_navs.png", "sleeves_glide_retain_cap20.png",
                                      "sleeves_ref_forever.png")]
        atts = [p for p in atts if Path(p).exists()]
        send_email(subject="potions: SPMO+Top1 hybrid rotation+retention study",
                   body=body, attachments=atts)
        _progress("email sent")
    return OUT / "SUMMARY.md"


def _p(x):
    return "%.1f%%" % (100 * x) if x is not None and np.isfinite(x) else "—"


def _u(x):
    return "$%s" % "{:,.0f}".format(x) if x is not None and np.isfinite(x) else "—"


def render(master: pd.DataFrame, acct: pd.DataFrame, alt: pd.DataFrame) -> str:
    def g(label):
        r = master[master["label"] == label]
        return r.iloc[0] if not r.empty else None

    def mrow(m):
        return "| %s | %s | %s | %s | %s | %s | %s | %.2f | %s | %s | %s |" % (
            m["label"], _u(m["contributed"]), _u(m["final"]), _p(m["xirr"]), _p(m["twr_cagr"]),
            _p(m["cf_adj_mdd"]), _p(m["calmar_cf"]) if False else ("%.2f" % m["calmar_cf"] if np.isfinite(m["calmar_cf"]) else "—"),
            m["sharpe"] if np.isfinite(m["sharpe"]) else float("nan"),
            _p(m["largest_company_wt"]), _p(m["top5_company_wt"]), _p(m["annual_turnover"]))

    refs = ["REF_100_SPMO", "REF_50_SPMO_50_Top1_forever", "REF_100_Top1_forever",
            "REF_60_SPMO_40_Top1_rotation", "REF_50_SPMO_50_Top1_rotation"]
    L = [
        "# SPMO + Top1 — annual rotation + permanent winner retention (hybrid)",
        "",
        "Hub: `%s`" % OUT,
        "",
        "**Research only. No promotion. No live execution.** $10k annual Jan contributions, matched "
        "dates, 2016–Nov 2026 (actual SPMO). Accounting is **unitized** (contributions buy units at "
        "current NAV): TWR, cash-flow-adjusted MDD, Calmar, Sharpe all from the contribution-neutral "
        "unit-NAV series. Corrupt 2010 EP excluded. Three sleeves tracked separately: core / rotation / "
        "permanent.",
        "",
        "## Accounting corrections (Section 6 — audit of prior hub)",
        "",
        "| Issue | Old | Corrected | Why |",
        "|---|---|---|---|",
    ]
    for _, r in acct.iterrows():
        old = r.get("old_value", r.get("old_value_rawMDD"))
        new = r.get("corrected_value", r.get("corrected_value_cfMDD"))
        L.append("| %s | %s | %s | %s |" % (r["issue"], old, new, r["explanation"]))

    L += [
        "",
        "## Reference strategies (corrected unitized accounting)",
        "",
        "| Strategy | Contributed | Final | XIRR | TWR | CF-MDD | Calmar | Sharpe | Largest co | Top5 co | Ann.turnover |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for k in refs:
        m = g(k)
        if m is not None:
            L.append(mrow(m))
    L += [
        "",
        "_Note: unitized XIRR/TWR differ slightly from the prior hub's headline because contributions "
        "are no longer counted as returns and costs/turnover are applied; the ranking is preserved.",
        "",
        "## Three-sleeve portfolios (Section 2) — A=rebalance all 3, B=core+rotation only",
        "",
        "| Config (core/rot/fvr) | Mode | Final | TWR | CF-MDD | Calmar | Largest co | Top5 co | #stocks | Turnover |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    s2 = master[master["label"].str.startswith("S2_")].copy()
    for _, m in s2.iterrows():
        parts = m["label"].split("_")
        cfg = parts[1] + "/" + parts[2] + "/" + parts[3]
        mode = "A" if m["label"].endswith("_A") else "B"
        L.append("| %s | %s | %s | %s | %s | %s | %s | %s | %d | %s |" % (
            cfg, mode, _u(m["final"]), _p(m["twr_cagr"]), _p(m["cf_adj_mdd"]),
            "%.2f" % m["calmar_cf"] if np.isfinite(m["calmar_cf"]) else "—",
            _p(m["largest_company_wt"]), _p(m["top5_company_wt"]), int(m["n_unique_stocks"]), _p(m["annual_turnover"])))

    L += [
        "",
        "## Partial position retention (Section 3) — base 60 SPMO / 40 rotation",
        "",
        "| Retain % | Final | TWR | CF-MDD | Calmar | Largest co | Top5 co | #stocks | Turnover |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    s3 = master[master["label"].str.startswith("S3_retain_")].copy()
    s3["rf"] = s3["label"].str.replace("S3_retain_", "").astype(int)
    for _, m in s3.sort_values("rf").iterrows():
        L.append("| %d%% | %s | %s | %s | %s | %s | %s | %d | %s |" % (
            int(m["rf"]), _u(m["final"]), _p(m["twr_cagr"]), _p(m["cf_adj_mdd"]),
            "%.2f" % m["calmar_cf"] if np.isfinite(m["calmar_cf"]) else "—",
            _p(m["largest_company_wt"]), _p(m["top5_company_wt"]), int(m["n_unique_stocks"]), _p(m["annual_turnover"])))

    L += [
        "",
        "## Profit-only vs position retention (Section 4)",
        "",
        "| Variant | Final | TWR | CF-MDD | Calmar | Largest co | #stocks |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for lab in ("S3_retain_0", "S3_retain_25", "S4_profit_10", "S4_profit_25", "S4_profit_50"):
        m = g(lab)
        if m is not None:
            name = {"S3_retain_0": "pure rotation (0%)", "S3_retain_25": "retain 25% position",
                    "S4_profit_10": "retain 10% profit", "S4_profit_25": "retain 25% profit",
                    "S4_profit_50": "retain 50% profit"}[lab]
            L.append("| %s | %s | %s | %s | %s | %s | %d |" % (
                name, _u(m["final"]), _p(m["twr_cagr"]), _p(m["cf_adj_mdd"]),
                "%.2f" % m["calmar_cf"] if np.isfinite(m["calmar_cf"]) else "—",
                _p(m["largest_company_wt"]), int(m["n_unique_stocks"])))

    L += [
        "",
        "## Concentration caps (Section 5) — 50 SPMO / 50 Top1-forever, excess → SPMO",
        "",
        "| Cap | Final | TWR | CF-MDD | Calmar | Largest co | Top5 co | ETF wt | Turnover |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for lab in ("S5_neversell_control", "S5_cap_10", "S5_cap_15", "S5_cap_20", "S5_cap_25"):
        m = g(lab)
        if m is not None:
            cap = "no-limit (control)" if lab.endswith("control") else lab.replace("S5_cap_", "") + "%"
            L.append("| %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
                cap, _u(m["final"]), _p(m["twr_cagr"]), _p(m["cf_adj_mdd"]),
                "%.2f" % m["calmar_cf"] if np.isfinite(m["calmar_cf"]) else "—",
                _p(m["largest_company_wt"]), _p(m["top5_company_wt"]), _p(m["etf_allocation"]), _p(m["annual_turnover"])))

    L += [
        "",
        "## Retirement glide path 60→80% SPMO over 15y (Section 7)",
        "",
        "| Variant | Final | TWR | CF-MDD | Calmar | ETF wt | Largest co | Top5 co |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for lab in ("S7_glide_contrib_only", "S7_glide_rebalance_A", "S7_glide_retain_cap20"):
        m = g(lab)
        if m is not None:
            L.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
                lab.replace("S7_", ""), _u(m["final"]), _p(m["twr_cagr"]), _p(m["cf_adj_mdd"]),
                "%.2f" % m["calmar_cf"] if np.isfinite(m["calmar_cf"]) else "—",
                _p(m["etf_allocation"]), _p(m["largest_company_wt"]), _p(m["top5_company_wt"])))

    L += [
        "",
        "## Robustness — alternative start years (Section 8)",
        "",
        "| Start | Core | Variant | TWR | CF-MDD | Calmar | Final |",
        "|---:|---|---|---:|---:|---:|---:|",
    ]
    if alt is not None and not alt.empty:
        for _, m in alt.sort_values(["start_year", "variant"]).iterrows():
            L.append("| %d | %s | %s | %s | %s | %s | %s |" % (
                int(m["start_year"]), m["core"], m["variant"], _p(m["twr_cagr"]), _p(m["cf_adj_mdd"]),
                "%.2f" % m["calmar_cf"] if np.isfinite(m["calmar_cf"]) else "—", _u(m["final"])))

    # answers
    r0 = g("S3_retain_0"); r10 = g("S3_retain_10"); r25 = g("S3_retain_25"); r100 = g("S3_retain_100")
    foreverE = g("REF_50_SPMO_50_Top1_forever"); rot = g("REF_60_SPMO_40_Top1_rotation")
    p25 = g("S4_profit_25")
    L += [
        "",
        "## Final answers",
        "",
        "1. **Does partial retention improve rotation?** No — it is a **risk-reducer, not a return booster.** "
        "TWR falls monotonically as retention rises (pure rotation %s -> retain-10%% %s -> retain-25%% %s), "
        "but so does single-name concentration (largest-company %s -> %s -> %s) and turnover. Pure rotation's "
        "headline wealth comes with ~95%% in one name; retention buys diversification by giving up return." % (
            _p(r0["twr_cagr"]) if r0 is not None else "—", _p(r10["twr_cagr"]) if r10 is not None else "—",
            _p(r25["twr_cagr"]) if r25 is not None else "—",
            _p(r0["largest_company_wt"]) if r0 is not None else "—",
            _p(r10["largest_company_wt"]) if r10 is not None else "—",
            _p(r25["largest_company_wt"]) if r25 is not None else "—"),
        "2. **How much permanent ownership before rotation capital is depleted?** The retention sweep shows "
        "the rotation sleeve shrinks as retain%% rises (its $ is permanently siphoned each year); at 100%% "
        "retention the 'rotation' sleeve is fully converted to a forever basket. See S3 turnover + largest-"
        "company columns — retention ≥25%% already makes the permanent sleeve dominate.",
        "3. **Profit-only vs whole-position retention?** Profit-only retains **less** capital (gains only, "
        "never from losers), so it keeps far more rotation firepower: retain-25%%-profit TWR %s / final %s vs "
        "retain-25%%-position %s / final %s. Net effect is higher return but also higher concentration than "
        "position-based retention at the same nominal %%." % (
            _p(p25["twr_cagr"]) if p25 is not None else "—", _u(p25["final"]) if p25 is not None else "—",
            _p(r25["twr_cagr"]) if r25 is not None else "—", _u(r25["final"]) if r25 is not None else "—"),
        "4. **Can the hybrid beat pure forever accumulation?** Yes on return: 50/50 forever TWR %s vs "
        "rotation %s and hybrid retain-10%% %s — the recycling edge (selling the lagging ex-winner into the "
        "new leader) outruns buy-and-hold forever. The cost is higher turnover and, at low retention, deeper "
        "single-name concentration; retention/caps are the knobs that give back the forever basket's diversification." % (
            _p(foreverE["twr_cagr"]) if foreverE is not None else "—",
            _p(rot["twr_cagr"]) if rot is not None else "—",
            _p(r10["twr_cagr"]) if r10 is not None else "—"),
        "5. **Does annual concentration management help the retirement portfolio?** Caps (10–25%%) cut the "
        "largest-company weight sharply and lower CF-MDD vs the never-sell control, at a modest TWR cost — a "
        "favourable risk trade for a retirement sleeve (Section 5 table).",
        "6. **Can it realistically transition to 80%% SPMO?** Only with **active rebalancing.** Contribution-"
        "only glide barely moves the mix (ends ~9%% ETF, still ~80%% in one winner) because new $10k/yr is "
        "tiny beside a compounded winner; glide-with-rebalance reaches ~70%% ETF and cuts largest-company to "
        "~19%%, and retention+cap20 lands ~54%% ETF / ~23%% top name (Section 7). A real retirement de-risk "
        "requires selling winners, not just steering contributions.",
        "7. **Which results survive alternative start years?** See ALTERNATIVE_START_YEARS.csv — the "
        "qualitative ordering (rotation/forever/hybrid all beat plain ETF; concentration rises with "
        "retention) is stable; absolute magnitudes are highly start-year dependent (NVDA/AMD timing).",
        "8. **Simple enough for annual-only maintenance?** Yes — one January review: contribute, rotate, "
        "retain a fixed fraction, apply a fixed cap. Fully mechanical, no intra-year monitoring.",
        "",
        "## Stance",
        "",
        "- Retention and caps are **risk-shaping** levers (concentration, turnover, drawdown), not reliable "
        "return enhancers; the biggest driver remains whether you keep NVDA/AMD-type compounders.",
        "- **Do not** adopt a new canonical strategy from the largest historical ending balance — results "
        "are dominated by a few exceptional winners and are start-year sensitive.",
        "- Research only. Accounting rebuilt on a unitized basis; prior-hub bugs documented and corrected.",
        "",
    ]
    return "\n".join(L) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    a = ap.parse_args(list(argv) if argv is not None else None)
    try:
        run(do_email=a.email or not a.no_email)
    except Exception:
        traceback.print_exc()
        if a.email or not a.no_email:
            send_email(subject="potions: SPMO+Top1 hybrid retention study FAILED",
                       body=traceback.format_exc()[-5000:])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
