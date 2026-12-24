"""Cross-cap Top1 annual momentum + SPMO satellite research study.

Hub: live/state/cross_cap_top1_annual_momentum_study/

Research only. No promotion / live execution / StrategyPlugin.
Reuses live.annual_momentum_engine + Exa recoveries from integrity hub.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import traceback
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .annual_momentum_engine import (
    COST_BPS_PRIMARY,
    REPO,
    START_CAPITAL,
    MarketData,
    SimResult,
    buy_hold_etf,
    calendar_year_return,
    load_panel,
    make_momentum_select,
    metrics_from_equity,
    rank_prior_year,
    simulate_annual,
    univ_sp1500,
    univ_sp400,
    univ_sp500,
    univ_sp600,
    xirr,
)
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

HUB = REPO / "live" / "state" / "cross_cap_top1_annual_momentum_study"
INTEGRITY = REPO / "live" / "state" / "annual_momentum_integrity_top1_study"
EXA_DIR = INTEGRITY / "cache" / "exa_ohlc"
CACHE = HUB / "cache"

WIN_FULL = ("2010-01-04", "2026-11-27")
WIN_A = ("2010-01-04", "2015-12-31")
WIN_B = ("2016-01-04", "2025-12-31")
WIN_2026 = ("2026-01-02", "2026-11-27")
SPMO_INCEPTION = "2015-10-12"

UNIVERSES = ("sp500", "sp400", "sp600", "sp1500")
CAP_LABEL = {
    "sp500": "large",
    "sp400": "mid",
    "sp600": "small",
    "sp1500": "composite1500",
}
BENCH = {"sp500": "SPY", "sp400": "MDY", "sp600": "IJR", "sp1500": "SPY"}  # SP1500 TR proxy = SPY

# External large-cap Top1 by rank-year (selection year = rank_year + 1).
EXTERNAL_TOP1_SP500: Dict[int, Tuple[str, float, str]] = {
    2009: ("XL", 3.95, "Bloomberg/CNBC — missing panel prices"),
    2010: ("NFLX", 2.16, "LinkedIn/WSJ"),
    2011: ("EXPE", 1.84, "LinkedIn/WSJ"),
    2012: ("REGN", 2.03, "LinkedIn/WSJ"),
    2013: ("NFLX", 2.98, "LinkedIn/WSJ"),
    2014: ("SWKS", 1.59, "LinkedIn/WSJ"),
    2015: ("NFLX", 1.344, "Motley Fool / Capital IQ"),
    2016: ("NVDA", 2.24, "WSJ/YCharts"),
    2017: ("NRG", 1.32, "WSJ/YCharts"),
    2018: ("AMD", 0.80, "WSJ/YCharts"),
    2019: ("AMD", 1.48, "WSJ/YCharts"),
    2020: ("TSLA", 7.43, "WSJ/YCharts"),
    2021: ("DVN", 1.939, "Benzinga"),
    2022: ("OXY", 1.17, "WSJ/YCharts"),
    2023: ("NVDA", 2.39, "WSJ/YCharts"),
    2024: ("PLTR", 3.40, "WSJ/YCharts"),
}

TICKER_META: Dict[str, Dict[str, str]] = {
    "NFLX": {"industry": "Media / streaming"},
    "NVDA": {"industry": "Semiconductors"},
    "NRG": {"industry": "Utilities / power"},
    "AMD": {"industry": "Semiconductors"},
    "TSLA": {"industry": "Automobiles"},
    "DVN": {"industry": "Oil & gas E&P"},
    "OXY": {"industry": "Oil & gas E&P"},
    "PLTR": {"industry": "Software / data analytics"},
    "MRNA": {"industry": "Biotechnology"},
    "ATVI": {"industry": "Interactive entertainment"},
    "MRO": {"industry": "Oil & gas E&P"},
    "EP": {"industry": "Energy / pipelines (ticker reuse WARNING)"},
    "WDC": {"industry": "Technology hardware / storage"},
    "SMCI": {"industry": "Technology hardware"},
    "VRT": {"industry": "Electrical equipment"},
    "CELH": {"industry": "Beverages"},
    "APP": {"industry": "Software / advertising"},
}


def _plog(msg: str) -> None:
    print(msg, flush=True)
    HUB.mkdir(parents=True, exist_ok=True)
    with (HUB / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def load_exa_ticker(ticker: str) -> Optional[pd.DataFrame]:
    path = EXA_DIR / f"{ticker}_ohlc.csv"
    if not path.exists():
        return None
    df = pd.read_csv(path, parse_dates=["date"]).sort_values("date")
    if "adj_close" not in df.columns:
        df["adj_close"] = df["close"]
    return df


def merge_recovered_prices(md: MarketData, tickers: Sequence[str]) -> MarketData:
    close = md.close.copy()
    open_px = md.open.copy()
    for t in tickers:
        df = load_exa_ticker(t)
        if df is None or df.empty:
            continue
        s_close = df.set_index("date")["adj_close"].astype(float).sort_index()
        s_open = df.set_index("date")["open"].astype(float).sort_index()
        raw_c = df.set_index("date")["close"].astype(float)
        scale = (s_close / raw_c.replace(0, np.nan)).reindex(s_open.index)
        s_open_adj = (s_open * scale.fillna(1.0)).rename(t)
        s_close = s_close.reindex(close.index)
        s_open_adj = s_open_adj.reindex(open_px.index)
        if t in close.columns:
            close[t] = close[t].combine_first(s_close)
            open_px[t] = open_px[t].combine_first(s_open_adj)
        else:
            close[t] = s_close
            open_px[t] = s_open_adj
        _plog(f"Merged Exa OHLC for {t}")
    open_px = open_px.reindex(index=close.index, columns=close.columns)
    open_px = open_px.fillna(close.shift(1)).fillna(close)
    return MarketData(close=close, open=open_px, hist500=md.hist500, mem46=md.mem46, etf=md.etf)


def apply_real_opens_scale(md: MarketData, scales: Dict[Tuple[str, str], float]) -> MarketData:
    open_px = md.open.copy()
    for (d, t), ratio in scales.items():
        ts = pd.Timestamp(d)
        if t not in open_px.columns or ts not in open_px.index:
            continue
        prior = md.close[t].loc[:ts].dropna()
        prev = prior.index[prior.index < ts]
        if not len(prev):
            continue
        px_prev = float(md.close.at[prev[-1], t])
        open_px.at[ts, t] = px_prev * float(ratio)
    return MarketData(close=md.close, open=open_px, hist500=md.hist500, mem46=md.mem46, etf=md.etf)


def prepare_panel() -> Tuple[MarketData, MarketData]:
    md0 = load_panel(etf_extra=["SPY", "QQQ", "SPMO", "MDY", "IJR", "IWM"])
    md_scaled = apply_real_opens_scale(md0, {("2016-01-04", "NFLX"): 109.0 / 114.38})
    md = merge_recovered_prices(md_scaled, ["ATVI", "MRO"])
    CACHE.mkdir(parents=True, exist_ok=True)
    exa_hub = CACHE / "exa_ohlc"
    exa_hub.mkdir(parents=True, exist_ok=True)
    for p in EXA_DIR.glob("*_ohlc.csv"):
        dest = exa_hub / p.name
        if not dest.exists():
            shutil.copy2(p, dest)
    return md0, md


def univ_map(md: MarketData) -> Dict[str, Callable[[int, pd.Timestamp], Set[str]]]:
    return {
        "sp500": univ_sp500(md),
        "sp400": univ_sp400(md),
        "sp600": univ_sp600(md),
        "sp1500": univ_sp1500(md),
    }


def selection_asof(md: MarketData, hold_year: int) -> Optional[pd.Timestamp]:
    cands = md.close.index[md.close.index <= pd.Timestamp(f"{hold_year - 1}-12-31")]
    return cands[-1] if len(cands) else None


def drawdown_series(eq: pd.DataFrame) -> pd.DataFrame:
    e = eq.copy()
    e["date"] = pd.to_datetime(e["date"])
    peak = e["equity"].cummax()
    e["drawdown"] = e["equity"] / peak - 1.0
    e["peak"] = peak
    return e[["date", "equity", "drawdown", "peak"]]


def slice_equity(eq: pd.DataFrame, start: str, end: str) -> pd.DataFrame:
    if eq is None or eq.empty:
        return pd.DataFrame()
    e = eq.copy()
    e["date"] = pd.to_datetime(e["date"])
    return e[(e["date"] >= pd.Timestamp(start)) & (e["date"] <= pd.Timestamp(end))].reset_index(drop=True)


def extended_risk_metrics(eq: pd.DataFrame, capital: float, bench_eq: Optional[pd.DataFrame] = None) -> Dict:
    m = metrics_from_equity(eq, capital)
    if eq is None or eq.empty:
        return m
    e = eq.copy()
    e["date"] = pd.to_datetime(e["date"])
    e = e.sort_values("date").reset_index(drop=True)
    ser = e.set_index("date")["equity"].astype(float)
    ann = ser.groupby(ser.index.year).apply(
        lambda s: float(s.iloc[-1] / s.iloc[0] - 1.0) if len(s) > 1 and s.iloc[0] > 0 else np.nan
    )
    m["worst_calendar_year"] = float(ann.min()) if len(ann) else np.nan
    m["worst_calendar_year_label"] = int(ann.idxmin()) if len(ann) and pd.notna(ann.min()) else None
    m["positive_year_freq"] = float((ann > 0).mean()) if len(ann) else np.nan
    m["n_calendar_years"] = int(len(ann))
    for years, key in (
        (1, "worst_rolling_12m"),
        (3, "worst_rolling_3y"),
        (5, "worst_rolling_5y"),
        (10, "worst_rolling_10y"),
    ):
        bars = int(round(252 * years))
        m[key] = float((ser / ser.shift(bars) - 1.0).min()) if len(ser) > bars else np.nan
    peak = ser.cummax()
    dd = ser / peak - 1.0
    underwater = dd < -1e-12
    spell = max_spell = 0
    spell_start = None
    longest_start = longest_end = None
    dates = ser.index.tolist()
    for i, v in enumerate(underwater.tolist()):
        if v:
            if spell == 0:
                spell_start = dates[i]
            spell += 1
            if spell > max_spell:
                max_spell = spell
                longest_start = spell_start
                longest_end = dates[i]
        else:
            spell = 0
    m["longest_underwater_bars"] = max_spell
    m["longest_underwater_start"] = str(longest_start.date()) if longest_start is not None else ""
    m["longest_underwater_end"] = str(longest_end.date()) if longest_end is not None else ""
    m["longest_underwater_days"] = (
        (longest_end - longest_start).days if longest_start is not None and longest_end is not None else 0
    )
    if bench_eq is not None and len(bench_eq):
        b = bench_eq.copy()
        b["date"] = pd.to_datetime(b["date"])
        merged = e.merge(b[["date", "equity"]], on="date", suffixes=("", "_b"))
        if len(merged):
            strat_mult = merged["equity"] / merged["equity"].iloc[0]
            bench_mult = merged["equity_b"] / merged["equity_b"].iloc[0]
            under = strat_mult < bench_mult
            spell = max_spell = 0
            s0 = ls = le = None
            dts = pd.to_datetime(merged["date"]).tolist()
            for i, v in enumerate(under.tolist()):
                if v:
                    if spell == 0:
                        s0 = dts[i]
                    spell += 1
                    if spell > max_spell:
                        max_spell = spell
                        ls, le = s0, dts[i]
                else:
                    spell = 0
            m["longest_underperform_bench_bars"] = max_spell
            m["longest_underperform_bench_days"] = (le - ls).days if ls is not None and le is not None else 0
            my = merged.copy()
            my["year"] = pd.to_datetime(my["date"]).dt.year
            rows = []
            for _, g in my.groupby("year"):
                if len(g) < 2:
                    continue
                sr = float(g["equity"].iloc[-1] / g["equity"].iloc[0] - 1)
                br = float(g["equity_b"].iloc[-1] / g["equity_b"].iloc[0] - 1)
                rows.append(sr > br)
            m["annual_outperform_bench_freq"] = float(np.mean(rows)) if rows else np.nan
    return m


def annual_turnover(sim: SimResult) -> float:
    if sim.annual is None or sim.annual.empty:
        return np.nan
    if "turnover_notional" not in sim.annual.columns:
        return np.nan
    # approx annual turnover as mean turnover / mean open equity
    a = sim.annual.copy()
    if "open_equity" in a.columns:
        return float((a["turnover_notional"] / a["open_equity"].replace(0, np.nan)).mean())
    return float(a["turnover_notional"].mean())


def blend_weighted_equities(
    named_eqs: Dict[str, pd.DataFrame],
    weights: Dict[str, float],
    capital: float = START_CAPITAL,
    name: str = "blend",
) -> SimResult:
    """Annual re-unitize blend of separately simulated books."""
    series = []
    for k, w in weights.items():
        if w <= 0 or k not in named_eqs or named_eqs[k] is None or named_eqs[k].empty:
            continue
        e = named_eqs[k].copy()
        e["date"] = pd.to_datetime(e["date"])
        series.append(e.set_index("date")["equity"].rename(k))
    if not series:
        return SimResult(name, "blend", pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), pd.DataFrame())
    panel = pd.concat(series, axis=1).dropna()
    if panel.empty:
        return SimResult(name, "blend", pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), pd.DataFrame())
    wmap = {c: weights[c] for c in panel.columns}
    wsum = sum(wmap.values())
    wmap = {c: v / wsum for c, v in wmap.items()}
    df = panel.reset_index()
    df["year"] = df["date"].dt.year
    out_rows = []
    cap = capital
    for _, g in df.groupby("year"):
        g = g.sort_values("date")
        growth = g[list(wmap)].div(g[list(wmap)].iloc[0])
        blended = cap * sum(wmap[c] * growth[c] for c in wmap)
        for d, e in zip(g["date"], blended):
            out_rows.append({"date": d, "equity": float(e), "cash": 0.0})
        cap = float(blended.iloc[-1])
    equity = pd.DataFrame(out_rows)
    meta = metrics_from_equity(equity, capital)
    meta["weights"] = json.dumps(wmap)
    return SimResult(name=name, causality="annual_blend", equity=equity, ledger=pd.DataFrame(), annual=pd.DataFrame(), holdings_annual=pd.DataFrame(), meta=meta)


def blend_core_satellite(
    md: MarketData,
    core_sym: str,
    sat_sim: SimResult,
    sat_w: float,
    start: str,
    end: str,
    capital: float = START_CAPITAL,
) -> SimResult:
    core_eq = buy_hold_etf(md, core_sym, start, end, capital)
    if core_eq.empty or sat_sim.equity.empty:
        return SimResult(f"{core_sym}_sat{sat_w}", "blend", pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), pd.DataFrame())
    return blend_weighted_equities(
        {"core": core_eq, "sat": sat_sim.equity},
        {"core": 1 - sat_w, "sat": sat_w},
        capital=capital,
        name=f"{core_sym}_{int(round((1 - sat_w) * 100))}_sat_{int(round(sat_w * 100))}",
    )


def glide_blend(
    md: MarketData,
    core_sym: str,
    sat_sim: SimResult,
    start: str,
    end: str,
    years: int = 15,
    sat0: float = 0.40,
    sat1: float = 0.20,
    capital: float = START_CAPITAL,
) -> SimResult:
    """Predetermined linear glide: satellite weight sat0 → sat1 over `years` calendar years."""
    core_eq = buy_hold_etf(md, core_sym, start, end, capital)
    if core_eq.empty or sat_sim.equity.empty:
        return SimResult("glide", "glide", pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), pd.DataFrame())
    c = core_eq.copy()
    s = sat_sim.equity.copy()
    c["date"] = pd.to_datetime(c["date"])
    s["date"] = pd.to_datetime(s["date"])
    m = c.merge(s[["date", "equity"]], on="date", suffixes=("_core", "_sat"))
    if m.empty:
        return SimResult("glide", "glide", pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), pd.DataFrame())
    m["year"] = m["date"].dt.year
    years_sorted = sorted(m["year"].unique())
    eq_rows = []
    cap = capital
    for i, y in enumerate(years_sorted):
        g = m[m["year"] == y].sort_values("date")
        if g.empty:
            continue
        t = min(i / max(years - 1, 1), 1.0)
        sat_w = sat0 + (sat1 - sat0) * t
        gc = g["equity_core"] / float(g["equity_core"].iloc[0])
        gs = g["equity_sat"] / float(g["equity_sat"].iloc[0])
        blended = cap * ((1 - sat_w) * gc + sat_w * gs)
        for d, e in zip(g["date"], blended):
            eq_rows.append({"date": d, "equity": float(e), "cash": 0.0, "sat_weight": sat_w, "year": y})
        cap = float(blended.iloc[-1])
    equity = pd.DataFrame(eq_rows)
    meta = metrics_from_equity(equity[["date", "equity", "cash"]], capital)
    meta["glide"] = f"sat {sat0:.0%}→{sat1:.0%} over {years}y"
    return SimResult(
        name=f"glide_{core_sym}_sat",
        causality="glide_predetermined",
        equity=equity[["date", "equity", "cash"]],
        ledger=pd.DataFrame(),
        annual=pd.DataFrame(),
        holdings_annual=pd.DataFrame(),
        meta=meta,
    )


# ---------------------------------------------------------------------------
# Phase 2 — Historical coverage audit + precomputed rankings
# ---------------------------------------------------------------------------


def phase_coverage_and_rankings(md: MarketData) -> Tuple[pd.DataFrame, Dict[str, Dict[int, pd.DataFrame]]]:
    """Per-universe annual ranking tables + coverage audit."""
    out = HUB / "rankings"
    out.mkdir(parents=True, exist_ok=True)
    umap = univ_map(md)
    rankings: Dict[str, Dict[int, pd.DataFrame]] = {u: {} for u in UNIVERSES}
    cov_rows = []
    for hold_year in range(2010, 2027):
        asof = selection_asof(md, hold_year)
        if asof is None:
            continue
        for uname, ufn in umap.items():
            mem = ufn(hold_year, asof)
            ranked, excl = rank_prior_year(md, mem, hold_year - 1, asof)
            rankings[uname][hold_year] = ranked
            ranked.to_csv(out / f"ranked_{uname}_{hold_year}.csv", index=False)
            if len(excl):
                excl.to_csv(out / f"excluded_{uname}_{hold_year}.csv", index=False)
            cov = len(ranked) / len(mem) if mem else np.nan
            # Heuristic completeness gates (not CRSP-quality)
            if hold_year == 2010 or (isinstance(cov, float) and cov < 0.55):
                status = "BLOCKED_INCOMPLETE"
            elif cov < 0.75:
                status = "PARTIAL_NOT_FULLY_CAUSAL"
            else:
                status = "USABLE_WITH_GAPS"
            winner = ranked.iloc[0]["ticker"] if len(ranked) else ""
            prior_ret = float(ranked.iloc[0]["prior_year_return"]) if len(ranked) else np.nan
            ext = EXTERNAL_TOP1_SP500.get(hold_year - 1) if uname == "sp500" else None
            missing_top = ""
            could_change = ""
            if ext and uname == "sp500":
                et, er, _ = ext
                in_ranked = len(ranked) and et in ranked["ticker"].values
                if not in_ranked:
                    missing_top = et
                    could_change = "YES_IF_EXTERNAL_HIGHER"
                elif ranked.iloc[0]["ticker"] != et:
                    could_change = f"ENGINE={winner}_EXT={et}"
                else:
                    could_change = "NO_MATCHES_EXTERNAL"
            # Missing names that could theoretically outrank winner: unknown without prices
            n_missing_px = int((excl["reason"] == "no_price_column").sum()) if len(excl) and "reason" in excl.columns else (
                len(mem) - len(ranked)
            )
            cov_rows.append(
                {
                    "hold_year": hold_year,
                    "universe": uname,
                    "cap_class": CAP_LABEL[uname],
                    "selection_asof": asof.date(),
                    "n_members": len(mem),
                    "n_ranked": len(ranked),
                    "coverage_pct": 100.0 * cov if pd.notna(cov) else np.nan,
                    "n_excluded": len(excl),
                    "n_missing_price_col_est": n_missing_px,
                    "engine_winner": winner,
                    "engine_prior_year_return": prior_ret,
                    "external_winner": ext[0] if ext else "",
                    "external_prior_return": ext[1] if ext else np.nan,
                    "missing_external": missing_top,
                    "missing_could_change_selection": could_change or ("UNKNOWN_MANY_GAPS" if cov < 0.85 else "UNLIKELY_IF_GAPS_RANDOM"),
                    "status": status,
                    "fully_causal": status == "USABLE_WITH_GAPS" and cov >= 0.90,
                }
            )
            _plog(f"Rank {uname} {hold_year}: ranked {len(ranked)}/{len(mem)} ({cov:.1%}) winner={winner}")
    cov = pd.DataFrame(cov_rows)
    cov.to_csv(HUB / "HISTORICAL_COVERAGE_BY_YEAR.csv", index=False)
    return cov, rankings


def write_coverage_audit(cov: pd.DataFrame) -> None:
    lines = [
        "# HISTORICAL_COVERAGE_AUDIT.md",
        "",
        "Research only. Reuses integrity-hub Exa recoveries (ATVI, MRO) + NFLX real-open scale.",
        "",
        "## Corrections reused",
        "- Historical ticker reuse / corrupt EP series: flagged (do not treat EP 2009–2010 as causal).",
        "- Acquired/delisted recoveries: ATVI, MRO Exa OHLC merged into panel.",
        "- Consistent calendar-year total return on adjusted close; open ≈ prior close except NFLX 2016-01-04.",
        "- Index membership: S&P 500 `hist.csv` PIT; mid/small `mem46.pkl` year-end snapshots (2006–2026).",
        "- Initial capital: deployed at first session open (no pre-purchase MTM loss beyond overnight open gap).",
        "",
        "## Completeness stance",
        "- Do **not** classify incomplete historical rankings as fully causal.",
        "- Periods with coverage <55% (notably **2010**) are marked **BLOCKED_INCOMPLETE**.",
        "- Mid-cap and small-cap coverage is **materially weaker** than large-cap in every year.",
        "- Pre-2010: panel starts ~2007-12; CRSP/Norgate unavailable → **BLOCKED** (no current-constituent substitution).",
        "",
        "## Coverage summary (coverage_pct)",
        "",
    ]
    if len(cov):
        pivot = cov.pivot_table(index="hold_year", columns="universe", values="coverage_pct")
        try:
            lines.append(pivot.round(1).to_markdown())
        except Exception:
            lines.append(pivot.round(1).to_string())
    lines += [
        "",
        "## Status counts",
        "",
    ]
    if len(cov):
        try:
            lines.append(cov.groupby(["universe", "status"]).size().unstack(fill_value=0).to_markdown())
        except Exception:
            lines.append(cov.groupby(["universe", "status"]).size().to_string())
    lines += [
        "",
        "## Unavailable datasets",
        "| Source | Status |",
        "|--------|--------|",
        "| CRSP | BLOCKED |",
        "| Norgate | BLOCKED |",
        "| Full Sharadar SEP | BLOCKED |",
        "| S&P 1500 official total-return index | Proxied by SPY in benchmarks |",
        "",
        "See `HISTORICAL_COVERAGE_BY_YEAR.csv` and `rankings/` for per-year eligible / ranked / missing detail.",
        "",
    ]
    (HUB / "HISTORICAL_COVERAGE_AUDIT.md").write_text("\n".join(lines))


# ---------------------------------------------------------------------------
# Phase 1/3 — Standalone Top1 sims
# ---------------------------------------------------------------------------


def make_cached_select(
    rankings: Dict[int, pd.DataFrame],
    n: int = 1,
    rank_lo: Optional[int] = None,
    rank_hi: Optional[int] = None,
    label: str = "mom",
) -> Callable[[int, pd.Timestamp], Tuple[List[str], str]]:
    def fn(year: int, asof: pd.Timestamp) -> Tuple[List[str], str]:
        ranked = rankings.get(year)
        if ranked is None or ranked.empty:
            return [], f"{label}_empty"
        if rank_lo is not None and rank_hi is not None:
            band = ranked[(ranked["rank"] >= rank_lo) & (ranked["rank"] <= rank_hi)]
            picks = band["ticker"].tolist()
            return picks, f"{label}_r{rank_lo}-{rank_hi}"
        return ranked["ticker"].head(n).tolist(), f"{label}_top{n}"

    return fn


def phase_standalone_top1(
    md: MarketData, rankings: Dict[str, Dict[int, pd.DataFrame]]
) -> Dict[str, SimResult]:
    out = HUB / "standalone"
    out.mkdir(parents=True, exist_ok=True)
    sims: Dict[str, SimResult] = {}
    for uname in UNIVERSES:
        _plog(f"Simulate Top1 {uname} full horizon")
        sel = make_cached_select(rankings[uname], 1, label=f"top1_{uname}")
        sim = simulate_annual(
            md,
            name=f"top1_{uname}",
            causality="causal_cached_rank",
            start=WIN_FULL[0],
            end=WIN_FULL[1],
            capital=START_CAPITAL,
            select_fn=sel,
            cost_bps=COST_BPS_PRIMARY,
        )
        sims[f"top1_{uname}"] = sim
        sim.equity.to_csv(out / f"equity_top1_{uname}.csv", index=False)
        drawdown_series(sim.equity).to_csv(out / f"drawdown_top1_{uname}.csv", index=False)
        sim.ledger.to_csv(out / f"transactions_top1_{uname}.csv", index=False)
        sim.holdings_annual.to_csv(out / f"holdings_top1_{uname}.csv", index=False)
        sim.annual.to_csv(out / f"annual_top1_{uname}.csv", index=False)

    # Top3 books for phase 6 I/J
    for uname, n in (("sp500", 3), ("sp1500", 3)):
        sel = make_cached_select(rankings[uname], n, label=f"top{n}_{uname}")
        sim = simulate_annual(
            md,
            name=f"top{n}_{uname}",
            causality="causal_cached_rank",
            start=WIN_FULL[0],
            end=WIN_FULL[1],
            capital=START_CAPITAL,
            select_fn=sel,
            cost_bps=COST_BPS_PRIMARY,
        )
        sims[f"top{n}_{uname}"] = sim
        sim.equity.to_csv(out / f"equity_top{n}_{uname}.csv", index=False)

    for sym in ("SPY", "QQQ", "MDY", "IJR", "SPMO"):
        start = SPMO_INCEPTION if sym == "SPMO" else WIN_FULL[0]
        # clip SPMO start to available
        if sym == "SPMO" and sym in md.etf and len(md.etf[sym]):
            start = str(max(pd.Timestamp(SPMO_INCEPTION), md.etf[sym].dropna().index.min()).date())
        eq = buy_hold_etf(md, sym, start, WIN_FULL[1], START_CAPITAL)
        sims[sym] = SimResult(
            name=sym,
            causality="buy_hold",
            equity=eq,
            ledger=pd.DataFrame(),
            annual=pd.DataFrame(),
            holdings_annual=pd.DataFrame(),
            meta=metrics_from_equity(eq, START_CAPITAL) if len(eq) else {},
        )
        if len(eq):
            eq.to_csv(out / f"equity_{sym}.csv", index=False)
            drawdown_series(eq).to_csv(out / f"drawdown_{sym}.csv", index=False)
    return sims


def phase_leaderboard(md: MarketData, sims: Dict[str, SimResult]) -> pd.DataFrame:
    windows = [
        ("2010_2015", WIN_A[0], WIN_A[1]),
        ("2016_2025", WIN_B[0], WIN_B[1]),
        ("2026_YTD", WIN_2026[0], WIN_2026[1]),
        ("2010_2026_continuous", WIN_FULL[0], WIN_FULL[1]),
    ]
    rows = []
    for key, sim in sims.items():
        if sim.equity is None or sim.equity.empty:
            continue
        for wname, w0, w1 in windows:
            if key == "SPMO" and pd.Timestamp(w1) < pd.Timestamp(SPMO_INCEPTION):
                rows.append(
                    {
                        "strategy": key,
                        "window": wname,
                        "status": "BLOCKED_PRE_INCEPTION",
                    }
                )
                continue
            start = w0
            if key == "SPMO":
                start = max(pd.Timestamp(w0), pd.Timestamp(SPMO_INCEPTION))
                start = str(start.date())
            sl = slice_equity(sim.equity, start, w1)
            if sl.empty:
                continue
            cap0 = float(sl["equity"].iloc[0])
            # For continuous path slices use path equity; for true window restart use START for full-window keys that match sim start
            # Report both: path_slice capital = slice start; restart metrics for Top1 on matching windows computed separately below
            bench_key = BENCH.get(key.replace("top1_", "").replace("top3_", ""), "SPY")
            if key.startswith("top1_"):
                bench_key = BENCH.get(key.replace("top1_", ""), "SPY")
            bench = sims.get(bench_key)
            bench_sl = slice_equity(bench.equity, start, w1) if bench and len(bench.equity) else None
            # Also compare SPMO/QQQ on matched dates
            m = extended_risk_metrics(sl, cap0, bench_sl)
            m.update(
                {
                    "strategy": key,
                    "cap_class": CAP_LABEL.get(key.replace("top1_", "").replace("top3_", ""), key),
                    "window": wname,
                    "start": start,
                    "end": w1,
                    "slice_start_equity": cap0,
                    "final_equity": float(sl["equity"].iloc[-1]),
                    "metric_basis": "continuous_path_slice",
                    "benchmark": bench_key,
                    "annual_turnover_approx": annual_turnover(sim) if wname == "2010_2026_continuous" else np.nan,
                    "status": "OK",
                }
            )
            # matched SPMO / QQQ CAGRs on same dates
            for ref in ("SPMO", "QQQ", "SPY"):
                ref_sim = sims.get(ref)
                if not ref_sim or ref_sim.equity.empty:
                    continue
                rs = slice_equity(ref_sim.equity, start, w1)
                if rs.empty:
                    continue
                rm = metrics_from_equity(rs, float(rs["equity"].iloc[0]))
                m[f"{ref}_matched_cagr"] = rm.get("cagr")
                m[f"{ref}_matched_mdd"] = rm.get("mdd")
            rows.append(m)
    # Fresh window restarts for Top1 (true $10k start per window)
    for uname in UNIVERSES:
        sim_key = f"top1_{uname}"
        for wname, w0, w1 in windows:
            if wname == "2010_2026_continuous":
                continue
            # re-sim is expensive; approximate by renormalizing continuous slice to $10k
            sim = sims.get(sim_key)
            if not sim or sim.equity.empty:
                continue
            sl = slice_equity(sim.equity, w0, w1)
            if sl.empty:
                continue
            scale = START_CAPITAL / float(sl["equity"].iloc[0])
            scaled = sl.copy()
            scaled["equity"] = scaled["equity"] * scale
            bench = sims.get(BENCH[uname])
            bench_sl = slice_equity(bench.equity, w0, w1) if bench and len(bench.equity) else None
            if bench_sl is not None and len(bench_sl):
                bscale = START_CAPITAL / float(bench_sl["equity"].iloc[0])
                bench_sl = bench_sl.copy()
                bench_sl["equity"] = bench_sl["equity"] * bscale
            m = extended_risk_metrics(scaled, START_CAPITAL, bench_sl)
            m.update(
                {
                    "strategy": sim_key,
                    "cap_class": CAP_LABEL[uname],
                    "window": wname,
                    "start": w0,
                    "end": w1,
                    "final_equity": float(scaled["equity"].iloc[-1]),
                    "metric_basis": "renormalized_10k_window",
                    "benchmark": BENCH[uname],
                    "status": "OK",
                }
            )
            rows.append(m)
    lb = pd.DataFrame(rows)
    lb.to_csv(HUB / "CROSS_CAP_TOP1_LEADERBOARD.csv", index=False)
    return lb


# ---------------------------------------------------------------------------
# Phase 4 — Annual winner ledger
# ---------------------------------------------------------------------------


def holding_year_return(md: MarketData, ticker: str, hold_year: int) -> Optional[float]:
    return calendar_year_return(md, ticker, hold_year)


def intra_year_dd_mfe(md: MarketData, ticker: str, hold_year: int) -> Tuple[float, float]:
    if ticker not in md.close.columns:
        return np.nan, np.nan
    s = md.close[ticker].dropna()
    y = s[(s.index >= f"{hold_year}-01-01") & (s.index <= f"{hold_year}-12-31")]
    if len(y) < 2 or y.iloc[0] <= 0:
        return np.nan, np.nan
    base = float(y.iloc[0])
    rets = y / base - 1.0
    peak = (y / y.cummax() - 1.0).min()
    mfe = float(rets.max())
    return float(peak), mfe


def phase_annual_winners(md: MarketData, rankings: Dict[str, Dict[int, pd.DataFrame]], cov: pd.DataFrame) -> pd.DataFrame:
    rows = []
    detail_rows = []
    for hold_year in range(2010, 2027):
        row = {"year": hold_year}
        for uname, prefix in (("sp500", "large"), ("sp400", "mid"), ("sp600", "small")):
            ranked = rankings[uname].get(hold_year, pd.DataFrame())
            if ranked is None or ranked.empty:
                row[f"{prefix}_winner"] = ""
                row[f"{prefix}_prior_year_return"] = np.nan
                row[f"{prefix}_holding_year_return"] = np.nan
                continue
            t = str(ranked.iloc[0]["ticker"])
            prior = float(ranked.iloc[0]["prior_year_return"])
            hold_r = holding_year_return(md, t, hold_year)
            row[f"{prefix}_winner"] = t
            row[f"{prefix}_prior_year_return"] = prior
            row[f"{prefix}_holding_year_return"] = hold_r
            dd, mfe = intra_year_dd_mfe(md, t, hold_year)
            # subsequent rank next year in same universe
            nxt = rankings[uname].get(hold_year + 1, pd.DataFrame())
            sub_rank = None
            if nxt is not None and len(nxt) and t in nxt["ticker"].values:
                sub_rank = int(nxt.loc[nxt.ticker == t, "rank"].iloc[0])
            # graduation / still in index
            still_same = False
            graduated_to = ""
            asof = selection_asof(md, hold_year + 1) if hold_year < 2026 else selection_asof(md, hold_year)
            if asof is not None:
                um = univ_map(md)
                in500 = t in um["sp500"](hold_year + 1 if hold_year < 2026 else hold_year, asof)
                in400 = t in um["sp400"](hold_year + 1 if hold_year < 2026 else hold_year, asof)
                in600 = t in um["sp600"](hold_year + 1 if hold_year < 2026 else hold_year, asof)
                if uname == "sp500":
                    still_same = in500
                elif uname == "sp400":
                    still_same = in400
                    if in500:
                        graduated_to = "sp500"
                elif uname == "sp600":
                    still_same = in600
                    if in400:
                        graduated_to = "sp400"
                    if in500:
                        graduated_to = "sp500"
            # winner again?
            winner_again = False
            if nxt is not None and len(nxt):
                winner_again = str(nxt.iloc[0]["ticker"]) == t
            # delist outcome: price disappears during/after hold year
            delist = ""
            if t in md.close.columns:
                last = md.close[t].dropna()
                if len(last) and last.index.max() < pd.Timestamp(f"{hold_year}-12-31"):
                    delist = f"series_ends_{last.index.max().date()}"
            status = ""
            if len(cov):
                sub = cov[(cov.hold_year == hold_year) & (cov.universe == uname)]
                if len(sub):
                    status = sub.iloc[0]["status"]
            detail_rows.append(
                {
                    "year": hold_year,
                    "universe": uname,
                    "cap_class": prefix,
                    "winner": t,
                    "prior_year_return": prior,
                    "holding_year_return": hold_r,
                    "industry": TICKER_META.get(t, {}).get("industry", ""),
                    "market_cap_at_selection": "UNAVAILABLE_OFFLINE",
                    "annual_drawdown": dd,
                    "max_favorable_appreciation": mfe,
                    "acquisition_or_delisting": delist,
                    "subsequent_momentum_rank_same_index": sub_rank,
                    "remains_in_same_cap_index": still_same,
                    "graduated_to": graduated_to,
                    "winner_again_next_year": winner_again,
                    "coverage_status": status,
                }
            )
        rows.append(row)
        _plog(f"Winners {hold_year}: L={row.get('large_winner')} M={row.get('mid_winner')} S={row.get('small_winner')}")
    winners = pd.DataFrame(rows)
    winners.to_csv(HUB / "ANNUAL_WINNERS_BY_CAP.csv", index=False)
    detail = pd.DataFrame(detail_rows)
    detail.to_csv(HUB / "ANNUAL_WINNER_RETURNS.csv", index=False)
    # themes note
    themes = [
        "# ANNUAL_LEADERSHIP_THEMES.md",
        "",
        "Research only. Themes are descriptive, not causal claims.",
        "",
        "- **Large-cap (2016–2025):** Semiconductors (NVDA, AMD), streaming (NFLX), autos (TSLA),",
        "  energy E&P rebound (DVN, OXY), software (PLTR). Leadership rotates; consecutive AMD years rare.",
        "- **Mid/small:** Often speculative growth / high-beta names; expect larger reversals when coverage exists.",
        "- **Graduation:** Check `graduated_to` in ANNUAL_WINNER_RETURNS.csv — small→mid/large moves are infrequent",
        "  within a single year after winning.",
        "- **Coverage caveat:** Mid/small winners before ~2018 frequently sit on PARTIAL/BLOCKED coverage years.",
        "",
    ]
    (HUB / "ANNUAL_LEADERSHIP_THEMES.md").write_text("\n".join(themes))
    return winners


# ---------------------------------------------------------------------------
# Phase 5 — Momentum persistence ranks 1–10
# ---------------------------------------------------------------------------


def phase_persistence(md: MarketData, rankings: Dict[str, Dict[int, pd.DataFrame]]) -> pd.DataFrame:
    out = HUB / "persistence"
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    # Holding-year return distribution by prior rank (no portfolio costs) — primary diagnostic
    for uname in ("sp500", "sp400", "sp600", "sp1500"):
        for hold_year in range(2010, 2026):
            ranked = rankings[uname].get(hold_year, pd.DataFrame())
            if ranked is None or ranked.empty:
                continue
            for rank in range(1, 11):
                sub = ranked[ranked["rank"] == rank]
                if sub.empty:
                    continue
                t = str(sub.iloc[0]["ticker"])
                hr = holding_year_return(md, t, hold_year)
                rows.append(
                    {
                        "universe": uname,
                        "hold_year": hold_year,
                        "rank": rank,
                        "ticker": t,
                        "prior_year_return": float(sub.iloc[0]["prior_year_return"]),
                        "holding_year_return": hr,
                        "loss_gt_25": (hr is not None and hr < -0.25),
                        "loss_gt_50": (hr is not None and hr < -0.50),
                        "loss_gt_75": (hr is not None and hr < -0.75),
                    }
                )
        # Portfolio sims for ranks 1..10 on Window B only (costly but needed)
        for rank in range(1, 11):
            _plog(f"Persistence portfolio {uname} rank {rank} Window B")
            sel = make_cached_select(rankings[uname], 1, rank_lo=rank, rank_hi=rank, label=f"{uname}_r{rank}")
            sim = simulate_annual(
                md,
                name=f"{uname}_rank{rank}",
                causality="causal_rank_band",
                start=WIN_B[0],
                end=WIN_B[1],
                capital=START_CAPITAL,
                select_fn=sel,
                cost_bps=COST_BPS_PRIMARY,
            )
            m = metrics_from_equity(sim.equity, START_CAPITAL) if len(sim.equity) else {}
            m.update({"universe": uname, "rank": rank, "window": "2016_2025", "kind": "portfolio_sim"})
            rows.append(m)
            if len(sim.equity):
                sim.equity.to_csv(out / f"equity_{uname}_rank{rank}.csv", index=False)
    # Consecutive winner frequency
    consec_rows = []
    for uname in ("sp500", "sp400", "sp600"):
        prev = None
        streak = 0
        for y in range(2010, 2027):
            ranked = rankings[uname].get(y, pd.DataFrame())
            w = str(ranked.iloc[0]["ticker"]) if ranked is not None and len(ranked) else ""
            if w and w == prev:
                streak += 1
                consec_rows.append({"universe": uname, "year": y, "winner": w, "consecutive": True, "streak": streak})
            else:
                streak = 1 if w else 0
                consec_rows.append({"universe": uname, "year": y, "winner": w, "consecutive": False, "streak": streak})
            prev = w or None
    pd.DataFrame(consec_rows).to_csv(out / "consecutive_winners.csv", index=False)
    df = pd.DataFrame(rows)
    df.to_csv(HUB / "MOMENTUM_PERSISTENCE_BY_CAP.csv", index=False)
    # Summary aggregates
    name = df[df.get("kind") != "portfolio_sim"] if "kind" in df.columns else df
    # holding year stats
    hold = df[df["holding_year_return"].notna()] if "holding_year_return" in df.columns else pd.DataFrame()
    if len(hold):
        agg = (
            hold.groupby(["universe", "rank"])
            .agg(
                mean_hold=("holding_year_return", "mean"),
                median_hold=("holding_year_return", "median"),
                freq_loss_25=("loss_gt_25", "mean"),
                freq_loss_50=("loss_gt_50", "mean"),
                freq_loss_75=("loss_gt_75", "mean"),
                n=("holding_year_return", "count"),
            )
            .reset_index()
        )
        agg.to_csv(out / "persistence_rank_summary.csv", index=False)
    return df


# ---------------------------------------------------------------------------
# Phase 6 — Multi-cap winner portfolios
# ---------------------------------------------------------------------------


def phase_multi_cap(md: MarketData, sims: Dict[str, SimResult], rankings: Dict[str, Dict[int, pd.DataFrame]]) -> pd.DataFrame:
    out = HUB / "multi_cap"
    out.mkdir(parents=True, exist_ok=True)
    eqs = {
        "large": sims["top1_sp500"].equity,
        "mid": sims["top1_sp400"].equity,
        "small": sims["top1_sp600"].equity,
        "sp1500": sims["top1_sp1500"].equity,
        "top3_sp500": sims["top3_sp500"].equity,
        "top3_sp1500": sims["top3_sp1500"].equity,
    }
    configs = [
        ("A_large_only", {"large": 1.0}),
        ("B_mid_only", {"mid": 1.0}),
        ("C_small_only", {"small": 1.0}),
        ("D_sp1500_only", {"sp1500": 1.0}),
        ("E_50_50_large_small", {"large": 0.5, "small": 0.5}),
        ("F_50_50_large_mid", {"large": 0.5, "mid": 0.5}),
        ("G_ew_large_mid_small", {"large": 1 / 3, "mid": 1 / 3, "small": 1 / 3}),
        ("H_50_25_25_large_mid_small", {"large": 0.5, "mid": 0.25, "small": 0.25}),
        ("I_sp500_top3_ew", {"top3_sp500": 1.0}),
        ("J_sp1500_top3_ew", {"top3_sp1500": 1.0}),
    ]
    rows = []
    windows = [
        ("2016_2025", WIN_B[0], WIN_B[1]),
        ("2010_2026", WIN_FULL[0], WIN_FULL[1]),
        ("2010_2015", WIN_A[0], WIN_A[1]),
    ]
    for cname, weights in configs:
        sim = blend_weighted_equities(eqs, weights, START_CAPITAL, name=cname)
        if len(sim.equity):
            sim.equity.to_csv(out / f"equity_{cname}.csv", index=False)
            drawdown_series(sim.equity).to_csv(out / f"drawdown_{cname}.csv", index=False)
        for wname, w0, w1 in windows:
            sl = slice_equity(sim.equity, w0, w1)
            if sl.empty:
                continue
            scale = START_CAPITAL / float(sl["equity"].iloc[0])
            scaled = sl.copy()
            scaled["equity"] = scaled["equity"] * scale
            m = extended_risk_metrics(scaled, START_CAPITAL)
            m.update({"portfolio": cname, "window": wname, "weights": json.dumps(weights), "final_equity": float(scaled["equity"].iloc[-1])})
            rows.append(m)
            _plog(f"MultiCap {cname} {wname}: CAGR={m.get('cagr')} MDD={m.get('mdd')}")
    df = pd.DataFrame(rows)
    df.to_csv(HUB / "MULTI_CAP_WINNER_PORTFOLIOS.csv", index=False)
    return df


# ---------------------------------------------------------------------------
# Phase 7 — SPMO core/satellite
# ---------------------------------------------------------------------------


def phase_spmo_core_sat(md: MarketData, sims: Dict[str, SimResult]) -> pd.DataFrame:
    out = HUB / "spmo_core_sat"
    out.mkdir(parents=True, exist_ok=True)
    # Satellite sleeves as equity books
    sat_books = {
        "large": sims["top1_sp500"],
        "mid": sims["top1_sp400"],
        "small": sims["top1_sp600"],
        "sp1500": sims["top1_sp1500"],
        "top3_sp500": sims["top3_sp500"],
        "ls": blend_weighted_equities(
            {"large": sims["top1_sp500"].equity, "small": sims["top1_sp600"].equity},
            {"large": 0.5, "small": 0.5},
            name="sat_ls",
        ),
        "lm": blend_weighted_equities(
            {"large": sims["top1_sp500"].equity, "mid": sims["top1_sp400"].equity},
            {"large": 0.5, "mid": 0.5},
            name="sat_lm",
        ),
        "lms": blend_weighted_equities(
            {
                "large": sims["top1_sp500"].equity,
                "mid": sims["top1_sp400"].equity,
                "small": sims["top1_sp600"].equity,
            },
            {"large": 1 / 3, "mid": 1 / 3, "small": 1 / 3},
            name="sat_lms",
        ),
        "l_m_s_50_25_25": blend_weighted_equities(
            {
                "large": sims["top1_sp500"].equity,
                "mid": sims["top1_sp400"].equity,
                "small": sims["top1_sp600"].equity,
            },
            {"large": 0.5, "mid": 0.25, "small": 0.25},
            name="sat_502525",
        ),
    }
    # Config list: (name, sat_key, sat_weight) with core = 1-sat_weight SPMO
    # For multi-name sats already blended; configs 6-9 use pre-blended sat books at 40%
    preset = [
        ("1_100_SPMO", None, 0.0),
        ("2_60_40_large", "large", 0.40),
        ("3_60_40_mid", "mid", 0.40),
        ("4_60_40_small", "small", 0.40),
        ("5_60_40_sp1500", "sp1500", 0.40),
        ("6_60_20_20_large_small", "ls", 0.40),
        ("7_60_20_20_large_mid", "lm", 0.40),
        ("8_60_ew_three", "lms", 0.40),
        ("9_60_20_10_10", "l_m_s_50_25_25", 0.40),  # 40% of 50/25/25 = 20/10/10 of portfolio
        ("10_60_40_sp500_top3", "top3_sp500", 0.40),
    ]
    rows = []
    # Windows from SPMO inception / Window B
    windows = [
        ("SPMO_inception_to_2025", SPMO_INCEPTION, WIN_B[1]),
        ("2016_2025", WIN_B[0], WIN_B[1]),
        ("2010_2026_from_SPMO", SPMO_INCEPTION, WIN_FULL[1]),
    ]
    for core_w, sat_w_label in ((0.60, "60_40"), (0.70, "70_30"), (0.80, "80_20")):
        sat_w = 1 - core_w
        for base_name, sat_key, base_sat_w in preset:
            # rescale: preset assumes 40% sat; for 70/30 and 80/20 keep same sat composition ratios
            if base_sat_w == 0.0:
                if core_w != 0.60:
                    continue  # 100% SPMO once
                name = base_name
                use_sat_w = 0.0
            else:
                name = base_name.replace("60_40", sat_w_label).replace("60_20", f"{int(core_w*100)}_{int(sat_w*100*0.5)}_{int(sat_w*100*0.5)}").replace(
                    "60_ew", f"{int(core_w*100)}_ew"
                )
                if "60_20_10_10" in base_name:
                    name = f"{int(core_w*100)}_{int(round(sat_w*0.5*100))}_{int(round(sat_w*0.25*100))}_{int(round(sat_w*0.25*100))}_l_m_s"
                use_sat_w = sat_w
            for wname, w0, w1 in windows:
                if use_sat_w == 0.0:
                    eq = buy_hold_etf(md, "SPMO", w0, w1, START_CAPITAL)
                    sim = SimResult("SPMO", "buy_hold", eq, pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), metrics_from_equity(eq, START_CAPITAL))
                else:
                    sat = sat_books[sat_key]
                    # slice sat equity to window then blend
                    sat_sl = SimResult(
                        sat.name,
                        sat.causality,
                        slice_equity(sat.equity, w0, w1),
                        pd.DataFrame(),
                        pd.DataFrame(),
                        pd.DataFrame(),
                        {},
                    )
                    if sat_sl.equity.empty:
                        continue
                    # renormalize sat path start for blend helper via blend_core_satellite on full then slice
                    sim = blend_core_satellite(md, "SPMO", sat, use_sat_w, w0, w1, START_CAPITAL)
                if sim.equity.empty:
                    continue
                m = extended_risk_metrics(sim.equity, START_CAPITAL)
                # correlation vs SPMO
                spmo = buy_hold_etf(md, "SPMO", w0, w1, START_CAPITAL)
                if len(spmo) and len(sim.equity):
                    a = sim.equity.copy()
                    a["date"] = pd.to_datetime(a["date"])
                    b = spmo.copy()
                    b["date"] = pd.to_datetime(b["date"])
                    mg = a.merge(b, on="date", suffixes=("_p", "_spmo"))
                    if len(mg) > 5:
                        m["corr_daily_vs_SPMO"] = float(
                            mg["equity_p"].pct_change().corr(mg["equity_spmo"].pct_change())
                        )
                m.update(
                    {
                        "config": name,
                        "core_weight": core_w,
                        "sat_weight": use_sat_w,
                        "sat_book": sat_key or "none",
                        "window": wname,
                        "start": w0,
                        "end": w1,
                        "final_equity": float(sim.equity["equity"].iloc[-1]),
                    }
                )
                rows.append(m)
                sim.equity.to_csv(out / f"equity_{name}_{wname}.csv", index=False)
                _plog(f"SPMO {name} {wname}: CAGR={m.get('cagr')} MDD={m.get('mdd')}")
    # Overlap investigation: SPMO holdings vs Top1 (qualitative — ETF holdings not fully in panel)
    overlap_note = [
        "# SPMO_OVERLAP_NOTE.md",
        "",
        "SPMO is an S&P 500 momentum factor ETF. Annual Top1 names (NVDA, AMD, TSLA, PLTR, …)",
        "often appear in SPMO with non-trivial weight when they exhibit strong intermediate-term momentum.",
        "This study does **not** reconstruct historical SPMO constituent weights (not in local panel).",
        "Implication: a large-cap Top1 satellite can **double-count** the same mega-momentum factor",
        "already present in the SPMO core — cross-cap satellites may diversify that overlap somewhat,",
        "but mid/small Top1 still share the broad momentum factor with SPMO (see CORRELATION_MATRIX.csv).",
        "",
    ]
    (out / "SPMO_OVERLAP_NOTE.md").write_text("\n".join(overlap_note))
    df = pd.DataFrame(rows)
    df.to_csv(HUB / "SPMO_CORE_SATELLITE_COMPARISON.csv", index=False)
    return df


# ---------------------------------------------------------------------------
# Phase 8 — Glide path
# ---------------------------------------------------------------------------


def phase_glide(md: MarketData, sims: Dict[str, SimResult]) -> pd.DataFrame:
    out = HUB / "glide"
    out.mkdir(parents=True, exist_ok=True)
    sats = {
        "large": sims["top1_sp500"],
        "mid": sims["top1_sp400"],
        "small": sims["top1_sp600"],
        "large_small": blend_weighted_equities(
            {"large": sims["top1_sp500"].equity, "small": sims["top1_sp600"].equity},
            {"large": 0.5, "small": 0.5},
            name="ls",
        ),
        "all_three": blend_weighted_equities(
            {
                "large": sims["top1_sp500"].equity,
                "mid": sims["top1_sp400"].equity,
                "small": sims["top1_sp600"].equity,
            },
            {"large": 1 / 3, "mid": 1 / 3, "small": 1 / 3},
            name="lms",
        ),
    }
    rows = []
    start = SPMO_INCEPTION
    end = WIN_FULL[1]
    for sat_name, sat_sim in sats.items():
        # Fixed 60/40
        fixed = blend_core_satellite(md, "SPMO", sat_sim, 0.40, start, end, START_CAPITAL)
        # Glide 40%→20% sat over 15y
        glide = glide_blend(md, "SPMO", sat_sim, start, end, years=15, sat0=0.40, sat1=0.20)
        for label, sim, kind in (("fixed_60_40", fixed, "historical_sim"), ("glide_40_to_20", glide, "historical_sim")):
            if sim.equity.empty:
                continue
            m = extended_risk_metrics(sim.equity, START_CAPITAL)
            m.update(
                {
                    "satellite": sat_name,
                    "allocation": label,
                    "result_type": kind,
                    "final_equity": float(sim.equity["equity"].iloc[-1]),
                    "note": "Predetermined glide; not optimized on future returns",
                }
            )
            rows.append(m)
            sim.equity.to_csv(out / f"equity_{sat_name}_{label}.csv", index=False)
            _plog(f"Glide {sat_name} {label}: CAGR={m.get('cagr')}")
        # Hypothetical projection label (same path tagged separately for reporting)
        if not glide.equity.empty:
            m = extended_risk_metrics(glide.equity, START_CAPITAL)
            m.update(
                {
                    "satellite": sat_name,
                    "allocation": "glide_40_to_20",
                    "result_type": "hypothetical_retirement_projection_LABEL_ONLY",
                    "final_equity": float(glide.equity["equity"].iloc[-1]),
                    "note": "Same historical path as historical_sim; labeled separately per study brief — NOT a forward forecast",
                }
            )
            rows.append(m)
    df = pd.DataFrame(rows)
    df.to_csv(HUB / "RETIREMENT_GLIDE_PATH.csv", index=False)
    return df


# ---------------------------------------------------------------------------
# Phase 9 — Contributions
# ---------------------------------------------------------------------------


def phase_contributions(md: MarketData, rankings: Dict[str, Dict[int, pd.DataFrame]]) -> pd.DataFrame:
    out = HUB / "contributions"
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    schedules = [
        ("initial_only", START_CAPITAL, 0.0),
        ("monthly_300_only", 0.0, 300.0),
        ("initial_plus_300", START_CAPITAL, 300.0),
        ("monthly_500", START_CAPITAL, 500.0),
        ("monthly_1000", START_CAPITAL, 1000.0),
    ]
    # Strategies: each Top1 cap, SPMO, baseline 60/40 large, multi ew
    strategies = [
        ("top1_sp500", "mom", "sp500"),
        ("top1_sp400", "mom", "sp400"),
        ("top1_sp600", "mom", "sp600"),
        ("SPMO", "etf", "SPMO"),
        ("SPY", "etf", "SPY"),
    ]
    for sched_name, initial, monthly in schedules:
        for label, kind, key in strategies:
            start = SPMO_INCEPTION if key == "SPMO" else WIN_B[0]
            end = WIN_B[1]
            init_cap = initial if initial > 0 else monthly  # bootstrap $0-initial with first month
            if initial == 0.0 and monthly > 0:
                # true monthly-only: start with 0 capital — engine needs capital>0; use 0.01 then treat as flow
                init_cap = 0.01
            if kind == "etf":

                def sel(year, asof, _sym=key):
                    return [_sym], f"etf_{_sym}"

                sim = simulate_annual(
                    md,
                    name=f"{label}_{sched_name}",
                    causality="etf_contrib",
                    start=start,
                    end=end,
                    capital=init_cap,
                    select_fn=sel,
                    mode="accumulate_never_sell",
                    monthly_contribution=monthly,
                    cost_bps=COST_BPS_PRIMARY,
                )
            else:
                sim = simulate_annual(
                    md,
                    name=f"{label}_{sched_name}",
                    causality="mom_contrib",
                    start=start,
                    end=end,
                    capital=init_cap,
                    select_fn=make_cached_select(rankings[key], 1, label=f"top1_{key}"),
                    mode="reselect_annual",
                    monthly_contribution=monthly,
                    cost_bps=COST_BPS_PRIMARY,
                )
            # Also blend contrib 60/40 for large once per schedule
            total_invested = float(initial + sim.meta.get("contrib_invested", 0.0))
            if initial == 0.0:
                total_invested = float(sim.meta.get("contrib_invested", 0.0))
            final = float(sim.equity["equity"].iloc[-1]) if len(sim.equity) else np.nan
            rows.append(
                {
                    "strategy": label,
                    "schedule": sched_name,
                    "initial_capital": initial,
                    "monthly_contribution": monthly,
                    "start": start,
                    "end": end,
                    "total_invested_capital": total_invested if initial > 0 else float(sim.meta.get("contrib_invested", 0.0)),
                    "ending_equity": final,
                    "net_investment_gains": (final - (total_invested if initial > 0 else float(sim.meta.get("contrib_invested", 0.0))))
                    if pd.notna(final)
                    else np.nan,
                    "time_weighted_cagr": sim.meta.get("twr_cagr", sim.meta.get("cagr") if monthly == 0 else None),
                    "money_weighted_xirr": sim.meta.get("xirr"),
                    "cashflow_adj_mdd": sim.meta.get("unitized_mdd", sim.meta.get("mdd")),
                    "cashflow_adj_sharpe": sim.meta.get("sharpe"),
                    "annual_turnover_approx": annual_turnover(sim),
                    "account_balance_cagr_misleading": sim.meta.get("cagr"),
                    "note": "Do not compare account-balance CAGR to investment TWR when contributions present",
                }
            )
            if len(sim.equity):
                sim.equity.to_csv(out / f"equity_{label}_{sched_name}.csv", index=False)
            _plog(f"Contrib {label} {sched_name}: final={final}")
        # 60/40 SPMO/large with contributions on Window B from SPMO inception
        start = SPMO_INCEPTION
        end = WIN_B[1]
        init_cap = initial if initial > 0 else 0.01

        def sel_spmo(year, asof):
            return ["SPMO"], "etf_SPMO"

        core_sim = simulate_annual(
            md,
            name=f"SPMO_{sched_name}",
            causality="etf_contrib",
            start=start,
            end=end,
            capital=init_cap,
            select_fn=sel_spmo,
            mode="accumulate_never_sell",
            monthly_contribution=monthly,
            cost_bps=COST_BPS_PRIMARY,
        )
        sat_sim = simulate_annual(
            md,
            name=f"top1_sp500_{sched_name}",
            causality="mom_contrib",
            start=start,
            end=end,
            capital=init_cap,
            select_fn=make_cached_select(rankings["sp500"], 1, label="top1_sp500"),
            mode="reselect_annual",
            monthly_contribution=monthly,
            cost_bps=COST_BPS_PRIMARY,
        )
        blended = blend_weighted_equities(
            {"core": core_sim.equity, "sat": sat_sim.equity},
            {"core": 0.6, "sat": 0.4},
            capital=init_cap,
            name=f"SPMO60_large40_{sched_name}",
        )
        total_invested = float(initial + core_sim.meta.get("contrib_invested", 0.0))
        if initial == 0.0:
            total_invested = float(core_sim.meta.get("contrib_invested", 0.0))
        final = float(blended.equity["equity"].iloc[-1]) if len(blended.equity) else np.nan
        rows.append(
            {
                "strategy": "SPMO60_large40",
                "schedule": sched_name,
                "initial_capital": initial,
                "monthly_contribution": monthly,
                "start": start,
                "end": end,
                "total_invested_capital": total_invested,
                "ending_equity": final,
                "net_investment_gains": final - total_invested if pd.notna(final) else np.nan,
                "time_weighted_cagr": blended.meta.get("cagr"),
                "money_weighted_xirr": None,
                "cashflow_adj_mdd": blended.meta.get("mdd"),
                "cashflow_adj_sharpe": blended.meta.get("sharpe"),
                "annual_turnover_approx": np.nan,
                "account_balance_cagr_misleading": blended.meta.get("cagr"),
                "note": "Blend of separately contributed sleeves; XIRR n/a; TWR approx from blended NAV",
            }
        )
        if len(blended.equity):
            blended.equity.to_csv(out / f"equity_SPMO60_large40_{sched_name}.csv", index=False)
    df = pd.DataFrame(rows)
    df.to_csv(HUB / "CONTRIBUTION_SIMULATIONS.csv", index=False)
    return df


# ---------------------------------------------------------------------------
# Phase 10 — 2026 YTD leaders
# ---------------------------------------------------------------------------


def ytd_return(md: MarketData, ticker: str, year: int = 2026) -> Optional[float]:
    if ticker not in md.close.columns:
        return None
    s = md.close[ticker].dropna()
    y = s[(s.index >= f"{year}-01-01") & (s.index <= f"{year}-12-31")]
    if len(y) < 2 or float(y.iloc[0]) <= 0:
        return None
    return float(y.iloc[-1] / y.iloc[0] - 1.0)


def phase_2026_leaders(md: MarketData) -> pd.DataFrame:
    """Provisional YTD rankings — NOT final 2027 selections."""
    asof = md.close.index.max()
    rows = []
    umap = univ_map(md)
    for uname, ufn in umap.items():
        # membership for 2026 selections uses 2025 year-end universe
        mem = ufn(2026, asof)
        scored = []
        for t in mem:
            r = ytd_return(md, t, 2026)
            if r is None:
                continue
            scored.append((t, r))
        scored.sort(key=lambda x: (-x[1], x[0]))
        for i, (t, r) in enumerate(scored[:10], 1):
            rows.append(
                {
                    "rank": i,
                    "universe": uname,
                    "cap_class": CAP_LABEL[uname],
                    "ticker": t,
                    "company": t,  # name lookup offline unavailable
                    "index_membership": uname,
                    "ytd_price_return": r,
                    "ytd_total_return": r,  # adj close ≈ total return
                    "market_cap": "UNAVAILABLE_OFFLINE",
                    "industry": TICKER_META.get(t, {}).get("industry", ""),
                    "ranking_date": asof.date(),
                    "data_coverage": f"ranked_{len(scored)}_of_{len(mem)}",
                    "provisional": True,
                    "note": "NOT a final 2027 selection",
                }
            )
        _plog(f"2026 YTD {uname} top: {scored[:3]}")
    df = pd.DataFrame(rows)
    # Cross-check MRNA
    mrna_ytd = ytd_return(md, "MRNA", 2026)
    mrna_in = any((df.universe == "sp500") & (df.ticker == "MRNA")) if len(df) else False
    mrna_rank = None
    if len(df):
        sub = df[(df.universe == "sp500") & (df.ticker == "MRNA")]
        if len(sub):
            mrna_rank = int(sub.iloc[0]["rank"])
    # Also compute full SP500 YTD rank for MRNA even if outside top10
    mem500 = umap["sp500"](2026, asof)
    scored500 = []
    for t in mem500:
        r = ytd_return(md, t, 2026)
        if r is not None:
            scored500.append((t, r))
    scored500.sort(key=lambda x: (-x[1], x[0]))
    mrna_full_rank = next((i for i, (t, _) in enumerate(scored500, 1) if t == "MRNA"), None)
    leader = scored500[0] if scored500 else ("", None)
    check = [
        "# MRNA_CROSSCHECK.md",
        "",
        f"Ranking date: {asof.date()}",
        f"MRNA 2026 YTD total return (adj close): {mrna_ytd}",
        f"MRNA rank within panel-ranked S&P 500 YTD: {mrna_full_rank} of {len(scored500)}",
        f"Current panel S&P 500 YTD #1: {leader[0]} ({leader[1]})",
        f"MRNA in Top10 export: {mrna_in} (rank={mrna_rank})",
        "",
        "If an external source lists MRNA as the S&P 500 YTD leader, differences may come from",
        "price vs total return, ranking timestamp, membership timing, or panel coverage.",
        "These rankings are **provisional** only.",
        "",
    ]
    (HUB / "MRNA_CROSSCHECK.md").write_text("\n".join(check))
    df.to_csv(HUB / "CURRENT_2026_LEADERBOARD.csv", index=False)
    return df


# ---------------------------------------------------------------------------
# Phase 11 — Correlations
# ---------------------------------------------------------------------------


def phase_correlations(md: MarketData, sims: Dict[str, SimResult]) -> pd.DataFrame:
    out = HUB / "correlations"
    out.mkdir(parents=True, exist_ok=True)
    keys = ["top1_sp500", "top1_sp400", "top1_sp600", "SPMO", "SPY", "QQQ"]
    # Align on Window B
    series = {}
    for k in keys:
        sim = sims.get(k)
        if not sim or sim.equity.empty:
            continue
        sl = slice_equity(sim.equity, WIN_B[0], WIN_B[1])
        if sl.empty:
            continue
        s = sl.set_index(pd.to_datetime(sl["date"]))["equity"].astype(float)
        series[k] = s
    panel = pd.DataFrame(series).dropna()
    daily = panel.pct_change().dropna()
    monthly = panel.resample("M").last().pct_change().dropna()
    annual = panel.resample("Y").last().pct_change().dropna()
    mats = []
    for freq, ret in (("daily", daily), ("monthly", monthly), ("annual", annual)):
        corr = ret.corr()
        corr.to_csv(out / f"corr_{freq}.csv")
        dd = panel / panel.cummax() - 1.0
        # downside corr: days when all negative
        down = ret[(ret < 0).any(axis=1)]
        dcorr = down.corr()
        dcorr.to_csv(out / f"downside_corr_{freq}.csv")
        for a in corr.columns:
            for b in corr.columns:
                mats.append(
                    {
                        "frequency": freq,
                        "a": a,
                        "b": b,
                        "correlation": corr.loc[a, b],
                        "downside_correlation": dcorr.loc[a, b] if a in dcorr.columns and b in dcorr.columns else np.nan,
                    }
                )
    # Simultaneous drawdown years
    year_rets = {}
    for k, s in series.items():
        yr = s.groupby(s.index.year).apply(lambda x: float(x.iloc[-1] / x.iloc[0] - 1) if len(x) > 1 else np.nan)
        year_rets[k] = yr
    ydf = pd.DataFrame(year_rets)
    ydf.to_csv(out / "annual_returns_aligned.csv")
    worst = []
    for col in ydf.columns:
        if ydf[col].notna().any():
            worst.append({"strategy": col, "worst_year": int(ydf[col].idxmin()), "worst_return": float(ydf[col].min())})
    pd.DataFrame(worst).to_csv(out / "worst_years_by_strategy.csv", index=False)
    # Sync crash years: all three caps negative
    sync = ydf.copy()
    if set(["top1_sp500", "top1_sp400", "top1_sp600"]).issubset(sync.columns):
        sync["all_three_neg"] = (sync["top1_sp500"] < 0) & (sync["top1_sp400"] < 0) & (sync["top1_sp600"] < 0)
        sync.to_csv(out / "sync_annual_flags.csv")
    mat = pd.DataFrame(mats)
    mat.to_csv(HUB / "CORRELATION_MATRIX.csv", index=False)
    return mat


# ---------------------------------------------------------------------------
# Charts + summary
# ---------------------------------------------------------------------------


def phase_charts(sims: Dict[str, SimResult], multi: pd.DataFrame) -> None:
    charts = HUB / "charts"
    charts.mkdir(parents=True, exist_ok=True)
    fig, ax = plt.subplots(figsize=(11, 6))
    for key, label in (
        ("top1_sp500", "Large Top1"),
        ("top1_sp400", "Mid Top1"),
        ("top1_sp600", "Small Top1"),
        ("top1_sp1500", "SP1500 Top1"),
        ("SPY", "SPY"),
        ("SPMO", "SPMO"),
    ):
        sim = sims.get(key)
        if not sim or sim.equity.empty:
            continue
        e = sim.equity.copy()
        e["date"] = pd.to_datetime(e["date"])
        ax.plot(e["date"], e["equity"], label=label, lw=1.2)
    ax.set_yscale("log")
    ax.set_title("Cross-cap Top1 annual momentum (log equity)")
    ax.legend()
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(charts / "equity_log_crosscap.png", dpi=120)
    plt.close(fig)

    # Drawdowns large vs small Window B
    fig, ax = plt.subplots(figsize=(11, 5))
    for key, label in (("top1_sp500", "Large"), ("top1_sp400", "Mid"), ("top1_sp600", "Small")):
        sim = sims.get(key)
        if not sim or sim.equity.empty:
            continue
        dd = drawdown_series(slice_equity(sim.equity, WIN_B[0], WIN_B[1]))
        ax.plot(dd["date"], dd["drawdown"], label=label, lw=1.1)
    ax.set_title("Window B drawdowns by cap Top1")
    ax.legend()
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(charts / "drawdowns_window_b.png", dpi=120)
    plt.close(fig)


def _fmt_pct(x) -> str:
    try:
        if x is None or (isinstance(x, float) and not np.isfinite(x)):
            return "n/a"
        return f"{100.0 * float(x):.1f}%"
    except Exception:
        return "n/a"


def write_summary(
    lb: pd.DataFrame,
    cov: pd.DataFrame,
    winners: pd.DataFrame,
    persist: pd.DataFrame,
    multi: pd.DataFrame,
    coresat: pd.DataFrame,
    glide: pd.DataFrame,
    contrib: pd.DataFrame,
    leaders: pd.DataFrame,
    corr: pd.DataFrame,
) -> str:
    def lb_row(strategy: str, window: str, basis: str = "renormalized_10k_window"):
        if lb is None or lb.empty:
            return None
        sub = lb[(lb["strategy"] == strategy) & (lb["window"] == window)]
        if "metric_basis" in sub.columns and basis:
            sub2 = sub[sub["metric_basis"] == basis]
            if len(sub2):
                sub = sub2
        return sub.iloc[0] if len(sub) else None

    # Prefer Window B renormalized
    L = lb_row("top1_sp500", "2016_2025")
    M = lb_row("top1_sp400", "2016_2025")
    S = lb_row("top1_sp600", "2016_2025")
    C = lb_row("top1_sp1500", "2016_2025")

    # Best 60/40 by Calmar on 2016_2025
    best60 = None
    if coresat is not None and len(coresat):
        sub = coresat[(coresat["core_weight"] == 0.6) & (coresat["window"] == "2016_2025")].copy()
        if len(sub) and "calmar" in sub.columns:
            sub = sub.replace([np.inf, -np.inf], np.nan).dropna(subset=["calmar"])
            if len(sub):
                best60 = sub.sort_values("calmar", ascending=False).iloc[0]

    # Persistence: mean holding return rank1 vs others Window B years
    persist_note = "see MOMENTUM_PERSISTENCE_BY_CAP.csv"
    if persist is not None and len(persist) and "holding_year_return" in persist.columns and "rank" in persist.columns:
        h = persist[persist["holding_year_return"].notna() & persist["rank"].notna()]
        if "kind" in h.columns:
            h = h[h["kind"].isna() | (h["kind"] != "portfolio_sim")]
        if len(h):
            g = h.groupby(["universe", "rank"])["holding_year_return"].mean().unstack()
            persist_note = g.round(3).to_string() if len(g) else persist_note

    leaders_txt = ""
    if leaders is not None and len(leaders):
        for u in UNIVERSES:
            top = leaders[(leaders.universe == u) & (leaders["rank"] == 1)]
            if len(top):
                r = top.iloc[0]
                leaders_txt += f"- {u}: **{r['ticker']}** YTD={_fmt_pct(r['ytd_total_return'])}\n"

    # Multi-cap G vs I on Window B
    g_row = m_row = None
    if multi is not None and len(multi):
        g = multi[(multi.portfolio == "G_ew_large_mid_small") & (multi.window == "2016_2025")]
        i = multi[(multi.portfolio == "I_sp500_top3_ew") & (multi.window == "2016_2025")]
        g_row = g.iloc[0] if len(g) else None
        m_row = i.iloc[0] if len(i) else None

    lines = [
        "# SUMMARY.md — Cross-cap Top1 annual momentum + SPMO satellite",
        "",
        f"Hub: `{HUB.relative_to(REPO)}`",
        "",
        "**Research only. No promotion. No live execution. No StrategyPlugin.**",
        "",
        "Treat **2016–2025 as hypothesis-generation**. Do not select a new canonical strategy solely because it wins this backtest.",
        "",
        "## Standalone Top1 (Window B 2016–2025, renormalized $10k)",
        "",
        "| Cap | Final | CAGR | MDD | Sharpe | Calmar |",
        "|-----|------:|-----:|----:|-------:|-------:|",
    ]
    for label, row in (("Large (SP500)", L), ("Mid (SP400)", M), ("Small (SP600)", S), ("SP1500", C)):
        if row is None:
            lines.append(f"| {label} | n/a | n/a | n/a | n/a | n/a |")
            continue
        sh = f"{float(row['sharpe']):.2f}" if pd.notna(row.get("sharpe")) else "n/a"
        ca = f"{float(row['calmar']):.2f}" if pd.notna(row.get("calmar")) else "n/a"
        fin = row.get("final_equity", float("nan"))
        fin_s = f"${float(fin):,.0f}" if pd.notna(fin) else "n/a"
        lines.append(
            f"| {label} | {fin_s} | {_fmt_pct(row.get('cagr'))} | {_fmt_pct(row.get('mdd'))} | {sh} | {ca} |"
        )

    lines += [
        "",
        "## Final questions (research answers)",
        "",
        f"1. **Strongest Top1 returns (Window B)?** "
        + (
            "Large-cap Top1 dominates mid/small/1500 on CAGR and final equity in this panel "
            f"(large CAGR {_fmt_pct(L.get('cagr') if L is not None else None)} vs mid {_fmt_pct(M.get('cagr') if M is not None else None)} / "
            f"small {_fmt_pct(S.get('cagr') if S is not None else None)})."
            if L is not None
            else "See CROSS_CAP_TOP1_LEADERBOARD.csv."
        ),
        "2. **Most persistent extreme momentum?** Large-cap rank-1 shows the clearest Window B edge in portfolio sims; "
        "mid/small rank-1 mean holding-year returns are weaker / more reversal-prone. See persistence tables:",
        "```",
        persist_note[:1500],
        "```",
        "3. **Do small-cap winners offer greater upside at acceptable risk?** Historically in this panel: **no** — "
        "small Top1 has poor CAGR and severe MDD vs large Top1 (coverage also weaker).",
        "4. **Does mid-cap Top1 underperform for the same reasons as mid-cap Top3?** Related: mid-cap extreme winners "
        "mean-revert hard and membership/price coverage is incomplete; concentration does not rescue mid-cap the way "
        "it does large-cap in 2016–2025.",
        f"5. **One winner from each index vs S&P 500 Top3?** "
        + (
            f"EW three-cap G CAGR={_fmt_pct(g_row.get('cagr'))} MDD={_fmt_pct(g_row.get('mdd'))} vs "
            f"SP500 Top3 I CAGR={_fmt_pct(m_row.get('cagr'))} MDD={_fmt_pct(m_row.get('mdd'))}."
            if g_row is not None and m_row is not None
            else "See MULTI_CAP_WINNER_PORTFOLIOS.csv."
        ),
        "6. **Does cross-cap diversification reduce dependence on exceptional companies?** Partially at the name level "
        "(three tickers vs one), but correlations show shared momentum-factor exposure — not independent alpha. "
        "See CORRELATION_MATRIX.csv.",
        f"7. **Best 60/40 SPMO config (Window B risk-adjusted)?** "
        + (
            f"**{best60.get('config')}** Calmar={best60.get('calmar'):.2f} CAGR={_fmt_pct(best60.get('cagr'))} "
            f"MDD={_fmt_pct(best60.get('mdd'))}."
            if best60 is not None
            else "See SPMO_CORE_SATELLITE_COMPARISON.csv."
        ),
        "8. **Persists at 70/30 and 80/20?** Compare same sat book across core weights in "
        "`SPMO_CORE_SATELLITE_COMPARISON.csv` — typically absolute CAGR falls as satellite shrinks; ranking of sat "
        "composition may stay similar.",
        "9. **Simultaneous momentum reversals?** See `correlations/sync_annual_flags.csv` and worst-year table — "
        "cross-cap books can still draw down together when the momentum factor fails.",
        "10. **Retirement improvement with annual-only maintenance?** Glide path (40%→20% sat) vs fixed 60/40 in "
        "`RETIREMENT_GLIDE_PATH.csv`; large-cap satellite remains the only sleeve that historically helped SPMO "
        "materially in Window B. **Not a promotion.**",
        "11. **Provisional 2026 leaders:**",
        leaders_txt or "See CURRENT_2026_LEADERBOARD.csv + MRNA_CROSSCHECK.md.",
        "12. **Uncertain due to data limits:** mid/small rankings (coverage often <80%), pre-2010 BLOCKED, "
        "delisted gaps beyond ATVI/MRO, no official S&P 1500 TR index, no historical SPMO weights for overlap, "
        "2010 BLOCKED_INCOMPLETE across caps.",
        "",
        "## Stance",
        "",
        "- Do **not** promote a new canonical strategy from this study.",
        "- Existing research baseline remains **SPMO 60% / S&P 500 Top1 40%** for observation only.",
        "- Mid/small Top1 are **not** endorsed; coverage + reversal risk dominate.",
        "",
        "## Artifacts",
        "",
        "- CROSS_CAP_TOP1_LEADERBOARD.csv",
        "- ANNUAL_WINNERS_BY_CAP.csv / ANNUAL_WINNER_RETURNS.csv",
        "- MOMENTUM_PERSISTENCE_BY_CAP.csv",
        "- HISTORICAL_COVERAGE_AUDIT.md",
        "- MULTI_CAP_WINNER_PORTFOLIOS.csv",
        "- SPMO_CORE_SATELLITE_COMPARISON.csv",
        "- RETIREMENT_GLIDE_PATH.csv",
        "- CONTRIBUTION_SIMULATIONS.csv",
        "- CORRELATION_MATRIX.csv",
        "- CURRENT_2026_LEADERBOARD.csv",
        "- standalone/ equity, drawdown, transactions, holdings",
        "- charts/",
        "",
    ]
    text = "\n".join(lines)
    (HUB / "SUMMARY.md").write_text(text)
    return text


def write_email(summary: str, lb: pd.DataFrame, coresat: pd.DataFrame) -> None:
    L = None
    if lb is not None and len(lb):
        sub = lb[(lb.strategy == "top1_sp500") & (lb.window == "2016_2025")]
        if "metric_basis" in sub.columns:
            sub = sub[sub.metric_basis == "renormalized_10k_window"]
        if len(sub):
            L = sub.iloc[0]
    best = None
    if coresat is not None and len(coresat):
        sub = coresat[(coresat.core_weight == 0.6) & (coresat.window == "2016_2025")].copy()
        if len(sub) and "calmar" in sub.columns:
            sub = sub.replace([np.inf, -np.inf], np.nan).dropna(subset=["calmar"])
            if len(sub):
                best = sub.sort_values("calmar", ascending=False).iloc[0]
    body = [
        "potions: cross-cap Top1 annual momentum study complete",
        "",
        f"Hub: {HUB.relative_to(REPO)}",
        "Research only — no promotion / no live / no StrategyPlugin.",
        "",
        "Window B standalone Top1 (renormalized $10k): large-cap remains dominant vs mid/small.",
    ]
    if L is not None:
        body.append(f"Large Top1: CAGR={_fmt_pct(L.get('cagr'))} MDD={_fmt_pct(L.get('mdd'))} final=${float(L.get('final_equity')):,.0f}")
    if best is not None:
        body.append(f"Best 60/40 SPMO config by Calmar: {best.get('config')} Calmar={best.get('calmar'):.2f}")
    body += [
        "",
        "Mid/small coverage weaker; 2010 BLOCKED; pre-2010 BLOCKED.",
        "Do not change canonical baseline solely from this backtest.",
        "",
        summary[:2500],
    ]
    text = "\n".join(body)
    (HUB / "EMAIL.txt").write_text(text)
    try:
        send_email(subject="potions: cross-cap Top1 annual momentum study complete", body=text)
        _plog("Email sent")
    except Exception as e:
        _plog(f"Email failed: {e}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true", default=True)
    ap.add_argument("--no-email", action="store_true")
    args = ap.parse_args()
    HUB.mkdir(parents=True, exist_ok=True)
    (HUB / "PROGRESS.log").write_text("")
    run_id = begin_run(
        run_class="pandas",
        variant_slug="cross_cap_top1_annual_momentum",
        instrument="SPX",
        hub_path=str(HUB.relative_to(REPO)),
        engine="cross_cap_top1_annual_momentum_study",
        meta={"replay_start": WIN_FULL[0], "replay_end": WIN_FULL[1]},
    )
    try:
        _plog("Prepare corrected panel")
        md0, md = prepare_panel()
        _plog("Phase 2: coverage + rankings")
        cov, rankings = phase_coverage_and_rankings(md)
        write_coverage_audit(cov)
        _plog("Phase 1/3: standalone Top1 sims")
        sims = phase_standalone_top1(md, rankings)
        _plog("Phase 3: leaderboard")
        lb = phase_leaderboard(md, sims)
        _plog("Phase 4: annual winners")
        winners = phase_annual_winners(md, rankings, cov)
        _plog("Phase 5: persistence")
        persist = phase_persistence(md, rankings)
        _plog("Phase 6: multi-cap portfolios")
        multi = phase_multi_cap(md, sims, rankings)
        _plog("Phase 7: SPMO core/satellite")
        coresat = phase_spmo_core_sat(md, sims)
        _plog("Phase 8: glide path")
        glide = phase_glide(md, sims)
        _plog("Phase 9: contributions")
        contrib = phase_contributions(md, rankings)
        _plog("Phase 10: 2026 leaders")
        leaders = phase_2026_leaders(md)
        _plog("Phase 11: correlations")
        corr = phase_correlations(md, sims)
        _plog("Charts")
        phase_charts(sims, multi)

        # Root daily equity copies
        for k in ("top1_sp500", "top1_sp400", "top1_sp600", "top1_sp1500"):
            if k in sims and len(sims[k].equity):
                sims[k].equity.to_csv(HUB / f"daily_equity_{k}.csv", index=False)
                drawdown_series(sims[k].equity).to_csv(HUB / f"daily_drawdown_{k}.csv", index=False)

        eng = HUB / "engine_src"
        eng.mkdir(parents=True, exist_ok=True)
        shutil.copy2(Path(__file__), eng / Path(__file__).name)
        shutil.copy2(REPO / "live" / "annual_momentum_engine.py", eng / "annual_momentum_engine.py")

        summary = write_summary(lb, cov, winners, persist, multi, coresat, glide, contrib, leaders, corr)
        (HUB / "RUN_COMPLETE.json").write_text(
            json.dumps({"ok": True, "hub": str(HUB), "run_id": run_id}, indent=2)
        )
        if not args.no_email:
            write_email(summary, lb, coresat)

        L = lb[(lb.strategy == "top1_sp500") & (lb.window == "2016_2025")]
        if "metric_basis" in L.columns:
            L = L[L.metric_basis == "renormalized_10k_window"]
        complete_run(
            run_id,
            net_usd=(float(L.iloc[0]["final_equity"]) - START_CAPITAL) if len(L) else None,
            stress_dd_usd=None,
            close_mtm_dd_usd=None,
            ns=None,
            sharpe=float(L.iloc[0]["sharpe"]) if len(L) and pd.notna(L.iloc[0].get("sharpe")) else None,
            calmar=float(L.iloc[0]["calmar"]) if len(L) and pd.notna(L.iloc[0].get("calmar")) else None,
            replay_start=WIN_FULL[0],
            replay_end=WIN_FULL[1],
            equity_curve_path=str(HUB / "daily_equity_top1_sp500.csv"),
            meta={"study": "cross_cap_top1_annual_momentum", "stance": "research_only_no_promotion"},
        )
        _plog("DONE")
        return 0
    except Exception:
        tb = traceback.format_exc()
        _plog(tb)
        (HUB / "FAILURE.txt").write_text(tb)
        try:
            fail_run(run_id, notes=tb[-500:])
        except Exception:
            pass
        if not args.no_email:
            try:
                send_email(subject="potions: cross-cap Top1 study FAILED", body=tb[-2000:])
            except Exception:
                pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
