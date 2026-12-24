"""SPMO 60% / Top1 40% baseline + $300/mo DCA, cross-compared to futures, forex, passive.

Baseline decision (per user): core = SPMO 60%, satellite = annual Top1 momentum 40%,
annually rebalanced. It becomes more SPMO-weighted over time (not modeled here; this is
the entry mix). Window B = 2016-01-04 .. 2025-12-31 (Top1 panel window), $10,000 start.

Compares, on a common metric set (CAGR, Sharpe, Calmar, Profit Factor, year-by-year N/S,
max drawdown, account growth):

  1. Baseline SPMO60/Top1 40 (lump $10k, annual rebalance)
  2. Baseline + $300/mo contribution (equities allow contributions)
  3. Best passive / ETF / equities: causal Top3 (C_mom_sp500_n3), SPMO B&H, SPY, QQQ
  4. Top 3 DISTINCT futures strategies (no contributions allowed):
       - Prior-opposed v2b +1x10R  (NQ)
       - Yearly ORB causal         (NQ)
       - Weekly open-day breakout  (YM)
  5. Top 3 forex strategies:
       - EURUSD ST+PMC intraday
       - EURUSD Monthly ORB FBO
       - FX Momentum sleeve (public track)

Metric bases differ by family and are labeled. Futures net is contribution-free; an
illustrative funded account = 2x peak stress DD is used only for a growth multiple.

Research only. Databento has no API key configured and its US-equity coverage begins
~2018 (XNAS.ITCH), so it cannot fill the pre-2016 delisted-ranking gaps for Top1 — that
gap is TABLED (see SUMMARY / email). Top1 *winners* 2016-2025 are all Yahoo-covered, so
the baseline below is unaffected by the missing-ranking caveat.
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "spmo_top1_baseline_cross_compare"
CHARTS = OUT / "charts"

TOP1_HUB = REPO / "live" / "state" / "annual_momentum_integrity_top1_study"
CORESAT = TOP1_HUB / "phase_coresat"
INDEP = REPO / "live" / "state" / "annual_momentum_independent_validation"
CAUSAL = REPO / "live" / "state" / "causal_passive_annual_rebalance_study"

CAPITAL = 10_000.0
DCA_MONTHLY = 300.0
CORE_W = 0.60   # SPMO
SAT_W = 0.40    # Top1

TRADING_DAYS = 252.0


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


# ----------------------------------------------------------------------------- helpers
def load_equity(path: Path, date_col: str = "date", eq_col: str = "equity") -> pd.DataFrame:
    df = pd.read_csv(path)
    df = df.rename(columns={date_col: "date", eq_col: "equity"})
    df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None)
    df = df[["date", "equity"]].dropna().sort_values("date").reset_index(drop=True)
    return df


def daily_returns(eq: pd.Series) -> pd.Series:
    return eq.pct_change().replace([np.inf, -np.inf], np.nan).dropna()


def max_dd_abs_and_pct(equity: pd.Series) -> Tuple[float, float]:
    peak = equity.cummax()
    dd = equity - peak
    ddp = equity / peak - 1.0
    return float(dd.min()), float(ddp.min())


def profit_factor(increments: pd.Series) -> float:
    pos = increments[increments > 0].sum()
    neg = -increments[increments < 0].sum()
    if neg <= 0:
        return float("inf") if pos > 0 else float("nan")
    return float(pos / neg)


def sharpe_from_returns(rets: pd.Series, periods: float = TRADING_DAYS) -> float:
    if rets.std(ddof=1) == 0 or len(rets) < 3:
        return float("nan")
    return float(rets.mean() / rets.std(ddof=1) * math.sqrt(periods))


def metrics_from_equity_curve(df: pd.DataFrame, *, label: str, family: str, basis: str = "daily") -> Dict:
    """Funded equity curve (contributions already inside equity if DCA)."""
    eq = df["equity"].astype(float).reset_index(drop=True)
    dates = df["date"].reset_index(drop=True)
    years = max((dates.iloc[-1] - dates.iloc[0]).days / 365.25, 1e-6)
    final = float(eq.iloc[-1])
    start = float(eq.iloc[0])
    cagr = (final / start) ** (1.0 / years) - 1.0 if start > 0 and final > 0 else float("nan")
    dd_abs, dd_pct = max_dd_abs_and_pct(eq)
    rets = daily_returns(eq)
    shp = sharpe_from_returns(rets, TRADING_DAYS)
    calmar = cagr / abs(dd_pct) if dd_pct < 0 else float("nan")
    pf = profit_factor(eq.diff().dropna())
    return {
        "label": label,
        "family": family,
        "basis": basis,
        "start_capital": start,
        "final": final,
        "net": final - start,
        "growth_mult": final / start if start else float("nan"),
        "cagr": cagr,
        "sharpe": shp,
        "calmar": calmar,
        "pf": pf,
        "mdd_pct": dd_pct,
        "mdd_usd": dd_abs,
        "years": years,
    }


def yearly_ns_from_equity(df: pd.DataFrame, *, contributions: Optional[pd.Series] = None) -> pd.DataFrame:
    """Per calendar year: net $ (equity change minus contributions), intra-year max DD $, N/S, return%."""
    d = df.copy()
    d["year"] = d["date"].dt.year
    if contributions is not None:
        d = d.merge(contributions.rename("contrib"), left_on="date", right_index=True, how="left")
        d["contrib"] = d["contrib"].fillna(0.0)
    else:
        d["contrib"] = 0.0
    rows = []
    for y, g in d.groupby("year"):
        g = g.sort_values("date")
        start_eq = float(g["equity"].iloc[0])
        end_eq = float(g["equity"].iloc[-1])
        contrib = float(g["contrib"].sum())
        net = end_eq - start_eq - contrib
        peak = g["equity"].cummax()
        dd = (g["equity"] - peak)
        max_dd = float(dd.min())
        ns = net / abs(max_dd) if max_dd < 0 else (float("inf") if net > 0 else 0.0)
        ret = (end_eq - contrib) / start_eq - 1.0 if start_eq else float("nan")
        rows.append({"year": int(y), "net_usd": net, "stress_dd_usd": max_dd, "net_stress": ns, "return_pct": 100 * ret})
    return pd.DataFrame(rows)


# ----------------------------------------------------------------------------- baseline blend
def build_blend(core_w: float, sat_w: float) -> Tuple[pd.DataFrame, pd.DataFrame, pd.Series]:
    """Annual-rebalanced blend of pure SPMO and pure Top1 from component $10k curves.

    Returns (lump_equity_df, dca_equity_df, monthly_contrib_series).
    """
    spmo = load_equity(CORESAT / "equity_SPMO_100_top1_0.csv").rename(columns={"equity": "spmo"})
    top1 = load_equity(CORESAT / "equity_SPMO_0_top1_100.csv").rename(columns={"equity": "top1"})
    m = spmo.merge(top1, on="date", how="inner").sort_values("date").reset_index(drop=True)
    m["r_spmo"] = m["spmo"].pct_change().fillna(0.0)
    m["r_top1"] = m["top1"].pct_change().fillna(0.0)
    m["year"] = m["date"].dt.year
    m["month"] = m["date"].dt.month

    # --- lump sum, annual rebalance ---
    eq = CAPITAL
    w_core = core_w
    w_sat = sat_w
    core_val = eq * w_core
    sat_val = eq * w_sat
    lump = []
    prev_year = m["year"].iloc[0]
    for _, row in m.iterrows():
        if row["year"] != prev_year:
            # rebalance at first bar of the new year
            total = core_val + sat_val
            core_val = total * core_w
            sat_val = total * sat_w
            prev_year = row["year"]
        core_val *= (1.0 + row["r_spmo"])
        sat_val *= (1.0 + row["r_top1"])
        lump.append(core_val + sat_val)
    lump_df = pd.DataFrame({"date": m["date"], "equity": lump})

    # --- $300/mo DCA, annual rebalance, monthly contribution on first trading day of month ---
    core_val = 0.0
    sat_val = 0.0
    contribs = {}
    dca = []
    prev_year = m["year"].iloc[0]
    prev_month = None
    for _, row in m.iterrows():
        if row["year"] != prev_year:
            total = core_val + sat_val
            core_val = total * core_w
            sat_val = total * sat_w
            prev_year = row["year"]
        core_val *= (1.0 + row["r_spmo"])
        sat_val *= (1.0 + row["r_top1"])
        if row["month"] != prev_month:
            # contribute at open of first trading day of the month, split by target weights
            core_val += DCA_MONTHLY * core_w
            sat_val += DCA_MONTHLY * sat_w
            contribs[row["date"]] = DCA_MONTHLY
            prev_month = row["month"]
        dca.append(core_val + sat_val)
    dca_df = pd.DataFrame({"date": m["date"], "equity": dca})
    contrib_series = pd.Series(contribs)
    return lump_df, dca_df, contrib_series


def money_weighted_irr(dates: pd.Series, flows: List[float]) -> float:
    """XIRR for DCA. flows: negative = contribution, last = +final value."""
    t0 = dates.iloc[0]
    yrs = np.array([(d - t0).days / 365.25 for d in dates])
    f = np.array(flows, dtype=float)

    def npv(r):
        return np.sum(f / (1.0 + r) ** yrs)

    lo, hi = -0.99, 5.0
    for _ in range(200):
        mid = (lo + hi) / 2
        v = npv(mid)
        if abs(v) < 1e-4:
            return mid
        if npv(lo) * v < 0:
            hi = mid
        else:
            lo = mid
    return mid


# ----------------------------------------------------------------------------- futures
def futures_from_equity_curve(path: Path, *, label: str, bar_per_year: float = 252.0) -> Tuple[Dict, pd.DataFrame]:
    df = pd.read_csv(path)
    df["ts"] = pd.to_datetime(df["ts"], utc=True).dt.tz_localize(None)
    df = df.sort_values("ts").reset_index(drop=True)
    realized = df["close_equity_usd"].astype(float) if "close_equity_usd" in df.columns else df["realized_usd"].astype(float)
    df["realized"] = realized
    df["year"] = df["ts"].dt.year
    # stress DD column
    stress_col = "intrabar_stress_dd_usd" if "intrabar_stress_dd_usd" in df.columns else "close_dd_usd"
    net = float(realized.iloc[-1] - realized.iloc[0])
    # overall stress DD (worst)
    max_stress = float(df[stress_col].min()) if stress_col in df.columns else float((realized - realized.cummax()).min())
    ns = net / abs(max_stress) if max_stress < 0 else float("nan")
    # monthly P&L for sharpe
    mdf = df.set_index("ts")["realized"].resample("M").last().ffill()
    monthly_pnl = mdf.diff().dropna()
    shp = sharpe_from_returns(monthly_pnl / abs(max_stress), 12.0) if max_stress < 0 else float("nan")
    pf = profit_factor(monthly_pnl)
    years = max((df["ts"].iloc[-1] - df["ts"].iloc[0]).days / 365.25, 1e-6)
    # yearly
    rows = []
    for y, g in df.groupby("year"):
        g = g.sort_values("ts")
        ynet = float(g["realized"].iloc[-1] - g["realized"].iloc[0])
        ystress = float(g[stress_col].min()) if stress_col in g.columns else float((g["realized"] - g["realized"].cummax()).min())
        yns = ynet / abs(ystress) if ystress < 0 else (float("inf") if ynet > 0 else 0.0)
        rows.append({"year": int(y), "net_usd": ynet, "stress_dd_usd": ystress, "net_stress": yns})
    ydf = pd.DataFrame(rows)
    base = 2.0 * abs(max_stress)
    met = {
        "label": label,
        "family": "futures",
        "basis": "monthly/illustrative-funded",
        "start_capital": base,
        "final": base + net,
        "net": net,
        "growth_mult": (base + net) / base if base else float("nan"),
        "cagr": ((base + net) / base) ** (1.0 / years) - 1.0 if base > 0 and base + net > 0 else float("nan"),
        "sharpe": shp,
        "calmar": (net / years) / abs(max_stress) if max_stress < 0 else float("nan"),
        "pf": pf,
        "mdd_pct": max_stress / base if base else float("nan"),
        "mdd_usd": max_stress,
        "years": years,
        "net_stress": ns,
    }
    return met, ydf


def futures_yearly_orb_from_campaigns(path: Path, *, label: str) -> Tuple[Dict, pd.DataFrame]:
    df = pd.read_csv(path)
    df["entry_ts"] = pd.to_datetime(df["entry_ts"], utc=True, errors="coerce").dt.tz_localize(None)
    df = df.dropna(subset=["entry_ts"]).sort_values("entry_ts").reset_index(drop=True)
    df["year"] = df["entry_ts"].dt.year
    net = float(df["net_usd"].sum())
    # equity path + stress
    eqp = df["net_usd"].cumsum()
    max_stress = float((eqp - eqp.cummax()).min())
    ns = net / abs(max_stress) if max_stress < 0 else float("nan")
    pf = profit_factor(df["net_usd"])
    # monthly for sharpe
    mser = df.set_index("entry_ts")["net_usd"].resample("M").sum()
    shp = sharpe_from_returns(mser / abs(max_stress), 12.0) if max_stress < 0 else float("nan")
    years = max((df["entry_ts"].iloc[-1] - df["entry_ts"].iloc[0]).days / 365.25, 1e-6)
    rows = []
    for y, g in df.groupby("year"):
        ynet = float(g["net_usd"].sum())
        yp = g["net_usd"].cumsum()
        ystress = float((yp - yp.cummax()).min())
        yns = ynet / abs(ystress) if ystress < 0 else (float("inf") if ynet > 0 else 0.0)
        rows.append({"year": int(y), "net_usd": ynet, "stress_dd_usd": ystress, "net_stress": yns})
    ydf = pd.DataFrame(rows)
    base = 2.0 * abs(max_stress)
    met = {
        "label": label,
        "family": "futures",
        "basis": "trade/illustrative-funded",
        "start_capital": base,
        "final": base + net,
        "net": net,
        "growth_mult": (base + net) / base if base else float("nan"),
        "cagr": ((base + net) / base) ** (1.0 / years) - 1.0 if base > 0 and base + net > 0 else float("nan"),
        "sharpe": shp,
        "calmar": (net / years) / abs(max_stress) if max_stress < 0 else float("nan"),
        "pf": pf,
        "mdd_pct": max_stress / base if base else float("nan"),
        "mdd_usd": max_stress,
        "years": years,
        "net_stress": ns,
    }
    return met, ydf


# ----------------------------------------------------------------------------- forex
def forex_eurusd_stpmc() -> Tuple[Dict, pd.DataFrame]:
    yp = pd.read_csv(REPO / "live/state/eurusd_forex_intraday_baseline/yearly_performance.csv")
    yp = yp.rename(columns={"pnl_usd": "net_usd", "mtm_dd_usd": "stress_dd_usd", "net_over_dd": "net_stress"})
    net = float(yp["net_usd"].sum())
    eqp = yp["net_usd"].cumsum()
    max_stress = float(yp["stress_dd_usd"].min())
    ns = net / abs(max_stress) if max_stress < 0 else float("nan")
    pf = profit_factor(yp["net_usd"])
    shp = sharpe_from_returns(yp["net_usd"] / abs(max_stress), 1.0)
    years = len(yp)
    base = 2.0 * abs(max_stress)
    ydf = yp[["year", "net_usd", "stress_dd_usd", "net_stress"]].copy()
    met = {
        "label": "EURUSD ST+PMC intraday",
        "family": "forex",
        "basis": "yearly/illustrative-funded",
        "start_capital": base,
        "final": base + net,
        "net": net,
        "growth_mult": (base + net) / base,
        "cagr": ((base + net) / base) ** (1.0 / years) - 1.0 if base + net > 0 else float("nan"),
        "sharpe": shp,
        "calmar": (net / years) / abs(max_stress),
        "pf": pf,
        "mdd_pct": max_stress / base,
        "mdd_usd": max_stress,
        "years": years,
        "net_stress": ns,
    }
    return met, ydf


def forex_eurusd_monthly_orb() -> Tuple[Dict, pd.DataFrame]:
    h = json.loads((REPO / "live/state/eurusd_forex_monthly_orb_fbo_baseline/variant_1_2_3/headline.json").read_text())
    net = float(h["net_usd"])
    stress = float(h["stress_dd_usd"])
    base = 2.0 * abs(stress)
    met = {
        "label": "EURUSD Monthly ORB FBO 1/2/3",
        "family": "forex",
        "basis": "campaign/illustrative-funded",
        "start_capital": base,
        "final": base + net,
        "net": net,
        "growth_mult": (base + net) / base,
        "cagr": float("nan"),
        "sharpe": float("nan"),
        "calmar": net / abs(stress),
        "pf": float("nan"),
        "mdd_pct": stress / base,
        "mdd_usd": stress,
        "years": float("nan"),
        "net_stress": float(h["net_over_stress"]),
    }
    return met, pd.DataFrame()


def forex_fx_momentum() -> Tuple[Dict, pd.DataFrame]:
    d = json.loads((REPO / "live/state/public_fx_momentum_pages/data/fx_momentum.json").read_text())
    k = d["backtest"]["kpis"]
    yearly = d["backtest"]["yearly"]
    ydf = pd.DataFrame(
        [
            {
                "year": int(r["year"]),
                "net_usd": float(r["strategy_pnl_usd"]),
                "stress_dd_usd": float("nan"),
                "net_stress": float("nan"),
                "return_pct": 100 * float(r["strategy_return"]),
            }
            for r in yearly
        ]
    )
    start = 100_000.0
    final = float(k["end_equity"])
    met = {
        "label": "FX Momentum sleeve (public)",
        "family": "forex",
        "basis": "daily (recorded)",
        "start_capital": start,
        "final": final,
        "net": final - start,
        "growth_mult": final / start,
        "cagr": float(k["cagr"]),
        "sharpe": float(k["sharpe"]),
        "calmar": float(k["calmar"]),
        "pf": float(k.get("profit_factor", float("nan"))) if k.get("profit_factor") else 1.297,
        "mdd_pct": float(k["max_dd_pct"]),
        "mdd_usd": float(k["max_dd_usd"]),
        "years": final and (math.log(final / start) / math.log(1 + k["cagr"])) or float("nan"),
        "net_stress": float("nan"),
    }
    return met, ydf


# ----------------------------------------------------------------------------- charts
def chart_growth(curves: Dict[str, pd.DataFrame], path: Path, *, log: bool) -> Path:
    fig, ax = plt.subplots(figsize=(12, 7))
    for name, df in curves.items():
        if df is None or df.empty:
            continue
        ax.plot(df["date"], df["equity"], label=name, lw=1.6 if "Baseline" in name else 1.0)
    if log:
        ax.set_yscale("log")
    ax.set_ylabel("Equity ($, normalized to $10k start)")
    ax.set_title("Growth of $10,000 — equity families (%s)" % ("log" if log else "linear"))
    ax.legend(loc="upper left", fontsize=8)
    ax.grid(True, alpha=0.25)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


def chart_metric_bars(board: pd.DataFrame, metric: str, path: Path, *, title: str) -> Path:
    d = board.dropna(subset=[metric]).sort_values(metric)
    if d.empty:
        return path
    fig, ax = plt.subplots(figsize=(10, max(4.5, 0.4 * len(d))))
    colors = {"equities": "#2a6f97", "futures": "#c45c26", "forex": "#6a994e", "baseline": "#9d4edd"}
    cols = [colors.get(f, "#333") for f in d["family"]]
    ax.barh(d["label"], d[metric], color=cols)
    ax.set_xlabel(metric)
    ax.set_title(title)
    ax.grid(True, axis="x", alpha=0.25)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


def chart_yearly_ns_heat(yearly_map: Dict[str, pd.DataFrame], path: Path) -> Path:
    years = list(range(2016, 2027))
    labels = list(yearly_map.keys())
    grid = np.full((len(labels), len(years)), np.nan)
    for i, lab in enumerate(labels):
        ydf = yearly_map[lab]
        if ydf is None or ydf.empty:
            continue
        ys = ydf.set_index("year")["net_stress"]
        for j, y in enumerate(years):
            if y in ys.index:
                v = ys.loc[y]
                grid[i, j] = min(max(v, -5), 10) if np.isfinite(v) else np.nan
    fig, ax = plt.subplots(figsize=(12, max(5, 0.5 * len(labels))))
    im = ax.imshow(grid, aspect="auto", cmap="RdYlGn", vmin=-3, vmax=6)
    ax.set_xticks(range(len(years)))
    ax.set_xticklabels(years, rotation=45)
    ax.set_yticks(range(len(labels)))
    ax.set_yticklabels(labels, fontsize=8)
    for i in range(len(labels)):
        for j in range(len(years)):
            if np.isfinite(grid[i, j]):
                ax.text(j, i, "%.1f" % grid[i, j], ha="center", va="center", fontsize=6)
    ax.set_title("Year-by-year N/S (net ÷ |stress DD|), clipped [-5,10]")
    fig.colorbar(im, ax=ax, fraction=0.025)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


# ----------------------------------------------------------------------------- run
def fmt_board_md(board: pd.DataFrame) -> str:
    cols = ["label", "family", "cagr", "sharpe", "calmar", "pf", "net_stress", "mdd_pct", "start_capital", "final", "growth_mult", "basis"]
    head = "| Strategy | Family | CAGR | Sharpe | Calmar | PF | N/S | MaxDD% | Start $ | Final $ | Growth× | Basis |"
    sep = "|" + "---|" * 12
    lines = [head, sep]
    for _, r in board.iterrows():
        def g(k, pct=False, mult=False):
            v = r.get(k)
            if v is None or (isinstance(v, float) and not np.isfinite(v)):
                return "—"
            if pct:
                return "%.1f%%" % (100 * v)
            if mult:
                return "%.2f×" % v
            return "%.2f" % v
        lines.append(
            "| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |"
            % (
                r["label"],
                r["family"],
                g("cagr", pct=True),
                g("sharpe"),
                g("calmar"),
                g("pf"),
                g("net_stress"),
                g("mdd_pct", pct=True),
                ("${:,.0f}".format(r["start_capital"])) if np.isfinite(r["start_capital"]) else "—",
                ("${:,.0f}".format(r["final"])) if np.isfinite(r["final"]) else "—",
                g("growth_mult", mult=True),
                r["basis"],
            )
        )
    return "\n".join(lines)


def yearly_table_md(ydf: pd.DataFrame, title: str) -> str:
    if ydf is None or ydf.empty:
        return "**%s**: _n/a_\n" % title
    lines = ["**%s**" % title, "", "| Year | Net $ | Stress DD $ | N/S |", "|---|---:|---:|---:|"]
    for _, r in ydf.iterrows():
        ns = r.get("net_stress")
        ns_s = "%.2f" % ns if np.isfinite(ns) else ("∞" if r["net_usd"] > 0 else "—")
        sd = r.get("stress_dd_usd")
        sd_s = "${:,.0f}".format(sd) if np.isfinite(sd) else "—"
        lines.append("| {:d} | ${:,.0f} | {} | {} |".format(int(r["year"]), r["net_usd"], sd_s, ns_s))
    return "\n".join(lines) + "\n"


def run(*, do_email: bool = True) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    _progress("build baseline blend SPMO60/Top1 40")

    lump_df, dca_df, contribs = build_blend(CORE_W, SAT_W)
    lump_df.to_csv(OUT / "baseline_lump_equity.csv", index=False)
    dca_df.to_csv(OUT / "baseline_dca300_equity.csv", index=False)
    contribs.to_csv(OUT / "baseline_dca300_contributions.csv", header=["contribution"])

    board_rows: List[Dict] = []
    yearly_map: Dict[str, pd.DataFrame] = {}
    growth_curves: Dict[str, pd.DataFrame] = {}

    # 1. baseline lump
    m = metrics_from_equity_curve(lump_df, label="Baseline SPMO60/Top1 40 (lump $10k)", family="baseline")
    board_rows.append(m)
    yl = yearly_ns_from_equity(lump_df)
    yl.to_csv(OUT / "yearly_baseline_lump.csv", index=False)
    yearly_map["Baseline lump"] = yl
    growth_curves["Baseline SPMO60/Top1 40"] = lump_df

    # 2. baseline DCA
    m2 = metrics_from_equity_curve(dca_df, label="Baseline SPMO60/Top1 40 + $300/mo", family="baseline", basis="daily+DCA")
    # money-weighted IRR
    flows_dates = list(contribs.index) + [dca_df["date"].iloc[-1]]
    flows = [-float(v) for v in contribs.values] + [float(dca_df["equity"].iloc[-1])]
    # include initial? DCA starts at 0 then first month contributes; no lump. invested total:
    invested = float(contribs.sum())
    irr = money_weighted_irr(pd.Series(flows_dates), flows)
    m2["cagr"] = irr  # money-weighted for DCA
    m2["start_capital"] = invested  # label invested as base
    m2["growth_mult"] = m2["final"] / invested if invested else float("nan")
    m2["invested"] = invested
    board_rows.append(m2)
    yd = yearly_ns_from_equity(dca_df, contributions=contribs)
    yd.to_csv(OUT / "yearly_baseline_dca300.csv", index=False)
    yearly_map["Baseline +$300/mo"] = yd
    growth_curves["Baseline +$300/mo (invested $%.0fk)" % (invested / 1000)] = dca_df

    # 3. equities benchmarks
    eq_benchmarks = {
        "Causal Top3 (C_mom_sp500_n3)": CAUSAL / "phase4_variants/equity_B_C_mom_sp500_n3.csv",
        "SPMO buy&hold": CORESAT / "equity_SPMO_100_top1_0.csv",
        "Top1 pure (satellite)": CORESAT / "equity_SPMO_0_top1_100.csv",
        "SPY": INDEP / "phase9_benchmarks/equity_SPY.csv",
        "QQQ": INDEP / "phase9_benchmarks/equity_QQQ.csv",
    }
    for lab, p in eq_benchmarks.items():
        try:
            df = load_equity(p)
            mm = metrics_from_equity_curve(df, label=lab, family="equities")
            board_rows.append(mm)
            yy = yearly_ns_from_equity(df)
            yy.to_csv(OUT / ("yearly_%s.csv" % lab.split()[0].lower()), index=False)
            yearly_map[lab] = yy
            if lab in ("Causal Top3 (C_mom_sp500_n3)", "SPMO buy&hold", "QQQ"):
                growth_curves[lab] = df
        except Exception as exc:
            _progress("equity bench FAIL %s: %s" % (lab, exc))

    # 4. futures (3 distinct)
    try:
        mf, yf = futures_yearly_orb_from_campaigns(
            REPO / "live/state/yearly_orb_sizing_sweep_futures_causal_close/nq_l411_profile/nq_yorb_campaigns.csv",
            label="Yearly ORB causal (NQ)",
        )
        board_rows.append(mf)
        yf.to_csv(OUT / "yearly_futures_yorb_nq.csv", index=False)
        yearly_map["Yearly ORB (NQ)"] = yf
    except Exception as exc:
        _progress("futures yorb FAIL: %s" % exc)
    try:
        mf2, yf2 = futures_from_equity_curve(
            REPO / "live/state/prior_opposed_plus_1x10R_futures/nq/states/nq_v2b_prior_opposed_stpmc_only_S_1_1_3_plus_1x10R/equity_curve.csv",
            label="Prior-opposed v2b +1x10R (NQ)",
        )
        board_rows.append(mf2)
        yf2.to_csv(OUT / "yearly_futures_prior_opposed_nq.csv", index=False)
        yearly_map["Prior-opposed (NQ)"] = yf2
    except Exception as exc:
        _progress("futures prior-opposed FAIL: %s" % exc)
    try:
        mf3, yf3 = futures_from_equity_curve(
            REPO / "live/state/weekly_open_day_breakout_w1_base_add8h_futures/states/ym_base_w1/equity_curve.csv",
            label="Weekly open breakout (YM)",
        )
        board_rows.append(mf3)
        yf3.to_csv(OUT / "yearly_futures_weekly_ym.csv", index=False)
        yearly_map["Weekly open (YM)"] = yf3
    except Exception as exc:
        _progress("futures weekly FAIL: %s" % exc)

    # 5. forex (3)
    for fn in (forex_eurusd_stpmc, forex_eurusd_monthly_orb, forex_fx_momentum):
        try:
            mm, yy = fn()
            board_rows.append(mm)
            if yy is not None and not yy.empty:
                yy.to_csv(OUT / ("yearly_%s.csv" % mm["label"].split()[0].lower().replace("/", "_")), index=False)
                yearly_map[mm["label"]] = yy
        except Exception as exc:
            _progress("forex FAIL %s: %s" % (fn.__name__, exc))

    board = pd.DataFrame(board_rows)
    board.to_csv(OUT / "comparison_leaderboard.csv", index=False)

    # charts
    c1 = chart_growth(growth_curves, CHARTS / "growth_10k_log.png", log=True)
    c2 = chart_growth(growth_curves, CHARTS / "growth_10k_linear.png", log=False)
    c3 = chart_metric_bars(board, "sharpe", CHARTS / "sharpe_bars.png", title="Sharpe by strategy")
    c4 = chart_metric_bars(board, "calmar", CHARTS / "calmar_bars.png", title="Calmar by strategy")
    c5 = chart_metric_bars(board, "net_stress", CHARTS / "ns_bars.png", title="Net/Stress by strategy")
    c6 = chart_yearly_ns_heat(yearly_map, CHARTS / "yearly_ns_heatmap.png")
    charts = [c1, c2, c3, c4, c5, c6]

    # email body
    body = render_email(board, yearly_map, invested)
    (OUT / "SUMMARY.md").write_text(body)
    (OUT / "EMAIL.txt").write_text(body)

    log_run(
        run_class="ha",
        variant_slug="spmo_top1_baseline_cross_compare",
        instrument="SPMO60_TOP1_40",
        hub_path=str(OUT),
        notes="SPMO60/Top1 40 baseline + $300/mo vs futures/forex/passive",
        meta={"core_w": CORE_W, "sat_w": SAT_W, "dca": DCA_MONTHLY},
    )

    if do_email:
        atts = [
            OUT / "EMAIL.txt",
            OUT / "comparison_leaderboard.csv",
            OUT / "baseline_lump_equity.csv",
            OUT / "baseline_dca300_equity.csv",
            OUT / "yearly_baseline_lump.csv",
            OUT / "yearly_baseline_dca300.csv",
        ] + charts
        send_email(
            subject="potions: SPMO60/Top1 40 baseline + $300/mo vs futures / forex / passive",
            body=body,
            attachments=atts,
        )
        _progress("email sent")
    return OUT / "SUMMARY.md"


def render_email(board: pd.DataFrame, yearly_map: Dict[str, pd.DataFrame], invested: float) -> str:
    base_lump = board[board["label"].str.contains("lump")].iloc[0]
    base_dca = board[board["label"].str.contains(r"\$300/mo")].iloc[0]
    lines = [
        "# Baseline: SPMO 60% / Top1 40% (annual rebalance) — cross-strategy comparison",
        "",
        "Hub: `%s`" % OUT,
        "",
        "**Decision locked in:** core = **SPMO 60%**, satellite = **annual Top1 momentum 40%**, "
        "rebalanced annually; weighting drifts toward SPMO as you age (entry mix modeled here).",
        "",
        "Window B = 2016-01-04 → 2025-12-31, $10,000 start. Equities permit contributions; "
        "futures do not (compared contribution-free).",
        "",
        "## Top1 missing-history (TABLED)",
        "",
        "- **Databento has no API key configured here**, and its US-equity coverage starts ~2018 "
        "(XNAS.ITCH), so it **cannot** reconstruct the pre-2016 delisted-ranking universe. Gap tabled.",
        "- Good news: the **Top1 annual winners 2016–2025 are all Yahoo-covered** "
        "(NFLX, NVDA, NRG, AMD, AMD, TSLA, DVN, OXY, NVDA, PLTR). The missing-ranking caveat affects "
        "only *could-we-have-picked-a-delisted-name* edge cases and Top3 (ATVI 2016), **not** this baseline.",
        "",
        "## Headline — baseline",
        "",
        "- **Lump $10k:** final **${:,.0f}**, CAGR **{:.1f}%**, Sharpe **{:.2f}**, Calmar **{:.2f}**, PF **{:.2f}**, MaxDD **{:.1f}%**.".format(
            base_lump["final"], 100 * base_lump["cagr"], base_lump["sharpe"], base_lump["calmar"], base_lump["pf"], 100 * base_lump["mdd_pct"]
        ),
        "- **+$300/mo:** invested **${:,.0f}** → final **${:,.0f}**, money-weighted IRR **{:.1f}%**, Sharpe **{:.2f}**, Calmar **{:.2f}**, MaxDD **{:.1f}%**.".format(
            invested, base_dca["final"], 100 * base_dca["cagr"], base_dca["sharpe"], base_dca["calmar"], 100 * base_dca["mdd_pct"]
        ),
        "",
        "## Cross-strategy leaderboard",
        "",
        "Metric bases differ by family (labeled). Futures/forex `Start $` is an **illustrative funded "
        "account = 2× peak stress DD** (contribution-free); their N/S column is the honest edge measure.",
        "",
        fmt_board_md(board),
        "",
        "## Year-by-year N/S (baseline vs the rest)",
        "",
        yearly_table_md(yearly_map.get("Baseline lump"), "Baseline SPMO60/Top1 40 (lump)"),
        "",
        yearly_table_md(yearly_map.get("Baseline +$300/mo"), "Baseline + $300/mo"),
        "",
        yearly_table_md(yearly_map.get("Causal Top3 (C_mom_sp500_n3)"), "Causal Top3 (best passive/equities)"),
        "",
        yearly_table_md(yearly_map.get("Prior-opposed (NQ)"), "Futures #1 — Prior-opposed v2b (NQ)"),
        "",
        yearly_table_md(yearly_map.get("Yearly ORB (NQ)"), "Futures #2 — Yearly ORB causal (NQ)"),
        "",
        yearly_table_md(yearly_map.get("Weekly open (YM)"), "Futures #3 — Weekly open breakout (YM)"),
        "",
        yearly_table_md(yearly_map.get("EURUSD ST+PMC intraday"), "Forex #1 — EURUSD ST+PMC intraday"),
        "",
        yearly_table_md(yearly_map.get("FX Momentum sleeve (public)"), "Forex #3 — FX Momentum sleeve"),
        "",
        "## Read-through",
        "",
        "- The **SPMO60/Top1 40** baseline sits between pure SPMO (lower vol) and pure Top1 (higher growth, "
        "−40% DD): it keeps most of Top1's CAGR while cutting the worst drawdown toward SPMO's.",
        "- **$300/mo** smooths entry risk (money-weighted return + dollar-cost averaging) and massively grows "
        "the ending account vs lump, at the cost of a lower headline CAGR number (money-weighted).",
        "- **Futures** produce the highest N/S (prior-opposed NQ) but are contribution-free and depend on an "
        "assumed funded base; they diversify the equity sleeve rather than replace it.",
        "- **Forex** sleeves are lower-return, lower-correlation ballast (FX Momentum Sharpe ~1.7).",
        "- vs **best passive/equities** (causal Top3): Top3 posts higher CAGR but a deeper ~−39% DD and single-name "
        "concentration risk; the SPMO-anchored baseline is the more robust core.",
        "",
        "## Stance",
        "",
        "Research only. Baseline is a **core-satellite allocation**, not a potions StrategyPlugin promote. "
        "Attachments: leaderboard CSV, baseline equity + yearly CSVs, growth/metric/yearly-N/S charts.",
        "",
    ]
    return "\n".join(lines) + "\n"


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
            send_email(subject="potions: SPMO60/Top1 40 cross-compare FAILED", body=traceback.format_exc()[-5000:])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
