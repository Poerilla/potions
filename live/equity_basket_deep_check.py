"""Equity / equity-basket deep-check (contribution books).

Adapts the futures/FX ``instrument_deep_check`` yearly + robustness board to
unitized equity sleeves (SPMO + Top1 rotation, baskets, DCA hybrids):

- Yearly **unit-NAV TWR** (contribution-neutral), net $ ex-contributions, CF-MDD
- Sleeve weights / single-name concentration path
- Annual Rank-1 vs Rank-2 holding-year returns (selection history)
- Benchmarks: SPMO / SPY / QQQ calendar TWR when Yahoo panels load
- Rolling 3y/5y TWR, underwater, weakest year, contribution vs market gains
- Charts + EMAIL + run-ledger

Does **not** use fills/TP/SL campaign semantics (those are futures/FX).

Usage::

  python -m live.equity_basket_deep_check \\
    --equity-csv live/state/spmo_top1_hybrid_retention_study/equity/equity_S3_retain_0_2016_SPMO.csv \\
    --runner-up-csv live/state/spmo_top1_hybrid_retention_study/equity/equity_REF_60_SPMO_40_Top1_rotation_2016_SPMO.csv \\
    --label "S3_retain_0 SPMO60/Top1 rot" \\
    --runner-up-label "REF_60_40 annual rebal" \\
    --email
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .run_ledger import log_run
from .top1_heikin_ashi_strategy import load_yahoo_daily
from .top1_protective_stop_robustness import get_store, sp500_picks_1_2

REPO = Path(__file__).resolve().parents[1]
DEFAULT_OUT = REPO / "live" / "state" / "spmo_top1_s3_retain0_deep_check"


def money(v: float) -> str:
    return "$%s%.0f" % ("-" if v < 0 else "", abs(v))


def pct(v: float) -> str:
    if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
        return "n/a"
    return "%+.1f%%" % (100.0 * v)


def _load_equity(path: Path) -> pd.DataFrame:
    d = pd.read_csv(path, parse_dates=["date"]).sort_values("date").reset_index(drop=True)
    need = {"date", "equity", "unit_nav", "contributed"}
    missing = need - set(d.columns)
    if missing:
        raise ValueError("%s missing columns: %s" % (path, sorted(missing)))
    for c in ("core_value", "rotation_value", "permanent_value", "cash"):
        if c not in d.columns:
            d[c] = np.nan
    return d


def yearly_board(d: pd.DataFrame, label: str) -> pd.DataFrame:
    """Calendar-year unit-NAV TWR from prior year-end → this year-end."""
    d = d.copy()
    d["year"] = d["date"].dt.year
    ye = d.groupby("year").tail(1).set_index("year")
    ys = d.groupby("year").head(1).set_index("year")
    years = sorted(ye.index.astype(int))
    rows: List[Dict] = []
    for i, y in enumerate(years):
        end = ye.loc[y]
        if i == 0:
            start_nav = float(ys.loc[y]["unit_nav"])
            start_eq = float(ys.loc[y]["equity"])
            start_c = float(ys.loc[y]["contributed"])
        else:
            prev = ye.loc[years[i - 1]]
            start_nav = float(prev["unit_nav"])
            start_eq = float(prev["equity"])
            start_c = float(prev["contributed"])
        end_nav = float(end["unit_nav"])
        end_eq = float(end["equity"])
        end_c = float(end["contributed"])
        twr = (end_nav / start_nav - 1.0) if start_nav > 0 else float("nan")
        contrib = end_c - start_c
        net = end_eq - start_eq - contrib
        g = d[d["year"] == y]
        mdd = float((g["unit_nav"] / g["unit_nav"].cummax() - 1.0).min())
        core = float(end["core_value"]) if np.isfinite(end["core_value"]) else float("nan")
        rot = float(end["rotation_value"]) if np.isfinite(end["rotation_value"]) else float("nan")
        tot = core + rot if np.isfinite(core) and np.isfinite(rot) else float("nan")
        rows.append(
            {
                "label": label,
                "year": int(y),
                "twr": twr,
                "net_ex_contrib_usd": net,
                "contrib_usd": contrib,
                "equity_end_usd": end_eq,
                "unit_nav_end": end_nav,
                "unit_nav_mdd": mdd,
                "spmo_wt_end": (core / tot) if tot and tot > 0 else float("nan"),
                "top1_wt_end": (rot / tot) if tot and tot > 0 else float("nan"),
                "ns_proxy": (net / abs(mdd * start_eq)) if start_eq and mdd and abs(mdd) > 1e-12 else float("nan"),
            }
        )
    return pd.DataFrame(rows)


def full_period_metrics(d: pd.DataFrame) -> Dict[str, float]:
    start_nav = float(d.iloc[0]["unit_nav"])
    end_nav = float(d.iloc[-1]["unit_nav"])
    years = max((d.iloc[-1]["date"] - d.iloc[0]["date"]).days / 365.25, 1e-9)
    twr_cagr = (end_nav / start_nav) ** (1.0 / years) - 1.0 if start_nav > 0 else float("nan")
    cf_mdd = float((d["unit_nav"] / d["unit_nav"].cummax() - 1.0).min())
    # daily unit-nav returns for Sharpe
    r = d["unit_nav"].pct_change().dropna()
    sharpe = float(r.mean() / r.std() * math.sqrt(252)) if len(r) > 5 and r.std() > 0 else float("nan")
    downside = r[r < 0]
    sortino = (
        float(r.mean() / downside.std() * math.sqrt(252))
        if len(downside) > 5 and downside.std() > 0
        else float("nan")
    )
    calmar = (twr_cagr / abs(cf_mdd)) if cf_mdd and abs(cf_mdd) > 1e-12 else float("nan")
    underwater = d["unit_nav"] < d["unit_nav"].cummax()
    longest_uw = 0
    cur = 0
    for flag in underwater.astype(bool):
        if flag:
            cur += 1
            longest_uw = max(longest_uw, cur)
        else:
            cur = 0
    contrib = float(d.iloc[-1]["contributed"] - d.iloc[0]["contributed"])
    # first row may already include initial capital as contributed
    if float(d.iloc[0]["contributed"]) > 0 and contrib == 0:
        contrib = float(d.iloc[-1]["contributed"])
    elif float(d.iloc[0]["contributed"]) > 0:
        contrib = float(d.iloc[-1]["contributed"])  # total put in
    net = float(d.iloc[-1]["equity"] - d.iloc[-1]["contributed"])
    return {
        "final_equity": float(d.iloc[-1]["equity"]),
        "contributed": float(d.iloc[-1]["contributed"]),
        "net_gains": net,
        "twr_cagr": twr_cagr,
        "cf_mdd": cf_mdd,
        "sharpe": sharpe,
        "sortino": sortino,
        "calmar_cf": calmar,
        "longest_underwater_days": int(longest_uw),
        "spmo_wt_end": float(d.iloc[-1]["core_value"] / d.iloc[-1]["equity"])
        if float(d.iloc[-1]["equity"]) > 0 and np.isfinite(d.iloc[-1]["core_value"])
        else float("nan"),
        "top1_wt_end": float(d.iloc[-1]["rotation_value"] / d.iloc[-1]["equity"])
        if float(d.iloc[-1]["equity"]) > 0 and np.isfinite(d.iloc[-1]["rotation_value"])
        else float("nan"),
        "n_days": int(len(d)),
        "start": str(pd.Timestamp(d.iloc[0]["date"]).date()),
        "end": str(pd.Timestamp(d.iloc[-1]["date"]).date()),
    }


def rolling_twr(yearly: pd.DataFrame, window: int) -> pd.DataFrame:
    rows = []
    ys = yearly.sort_values("year")
    twrs = ys["twr"].tolist()
    years = ys["year"].tolist()
    for i in range(len(twrs) - window + 1):
        compound = 1.0
        for t in twrs[i : i + window]:
            compound *= 1.0 + float(t)
        cagr = compound ** (1.0 / window) - 1.0
        rows.append(
            {
                "end_year": int(years[i + window - 1]),
                "window": window,
                "cagr": cagr,
                "total": compound - 1.0,
            }
        )
    return pd.DataFrame(rows)


def bench_yearly(tickers: Sequence[str], years: Sequence[int]) -> pd.DataFrame:
    stores: Dict[str, Optional[pd.DataFrame]] = {}
    rows = []
    for tk in tickers:
        df = get_store(tk, stores)
        if df is None or df.empty:
            continue
        d = df.copy()
        d["date"] = pd.to_datetime(d["date"])
        col = "adj_close" if "adj_close" in d.columns else ("close" if "close" in d.columns else None)
        if col is None:
            continue
        for y in years:
            sub = d[(d["date"] >= pd.Timestamp(y, 1, 1)) & (d["date"] <= pd.Timestamp(y, 12, 31))]
            if len(sub) < 5:
                continue
            p0 = float(sub.iloc[0][col])
            p1 = float(sub.iloc[-1][col])
            if p0 <= 0:
                continue
            rows.append({"year": int(y), "ticker": tk, "twr": p1 / p0 - 1.0})
    return pd.DataFrame(rows)


def rank_holding_returns(years: Sequence[int]) -> pd.DataFrame:
    p1, p2 = sp500_picks_1_2()
    stores: Dict[str, Optional[pd.DataFrame]] = {}

    def hold_ret(tk: str, y: int) -> float:
        if not tk:
            return float("nan")
        df = get_store(tk, stores)
        if df is None or df.empty:
            return float("nan")
        d = df.copy()
        d["date"] = pd.to_datetime(d["date"])
        col = "adj_close" if "adj_close" in d.columns else "close"
        sub = d[(d["date"] >= pd.Timestamp(y, 1, 1)) & (d["date"] <= pd.Timestamp(y, 12, 31))]
        if len(sub) < 2:
            return float("nan")
        p0 = float(sub.iloc[0][col])
        p1 = float(sub.iloc[-1][col])
        return (p1 / p0 - 1.0) if p0 > 0 else float("nan")

    rows = []
    for y in years:
        if int(y) not in p1:
            continue
        r1 = hold_ret(p1[int(y)], int(y))
        tk2 = p2.get(int(y), "")
        r2 = hold_ret(tk2, int(y))
        rows.append(
            {
                "year": int(y),
                "rank1": p1[int(y)],
                "rank1_hold_twr": r1,
                "rank2": tk2 or "",
                "rank2_hold_twr": r2,
                "rank1_minus_rank2": r1 - r2 if np.isfinite(r1) and np.isfinite(r2) else float("nan"),
            }
        )
    return pd.DataFrame(rows)


def write_charts(
    out: Path,
    d: pd.DataFrame,
    yearly: pd.DataFrame,
    runner_yearly: Optional[pd.DataFrame],
    ranks: pd.DataFrame,
    label: str,
    runner_label: str,
) -> None:
    charts = out / "charts"
    charts.mkdir(parents=True, exist_ok=True)

    fig, ax = plt.subplots(figsize=(11, 5.5))
    ax.plot(d["date"], d["unit_nav"], lw=2, label=label, color="#0f766e")
    ax.set_yscale("log")
    ax.set_title("%s unit-NAV (log)" % label)
    ax.set_ylabel("Unit NAV")
    ax.grid(True, which="both", alpha=0.3)
    ax.legend()
    fig.tight_layout()
    fig.savefig(charts / "unit_nav.png", dpi=140)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(11, 5.5))
    ax.plot(d["date"], d["equity"], lw=2, label="Equity", color="#1d4ed8")
    ax.plot(d["date"], d["contributed"], lw=1.5, ls="--", label="Contributed", color="#64748b")
    ax.set_title("%s equity vs contributions" % label)
    ax.legend()
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(charts / "equity_vs_contrib.png", dpi=140)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(10, 5))
    x = yearly["year"].astype(int)
    w = 0.36
    ax.bar(x - w / 2, yearly["twr"] * 100.0, width=w, label=label, color="#0f766e")
    if runner_yearly is not None and not runner_yearly.empty:
        ax.bar(x + w / 2, runner_yearly["twr"] * 100.0, width=w, label=runner_label, color="#b45309")
    ax.axhline(0, color="black", lw=0.8)
    ax.set_ylabel("Calendar TWR %")
    ax.set_title("Year-by-year unit-NAV TWR")
    ax.legend()
    ax.grid(True, axis="y", alpha=0.3)
    fig.tight_layout()
    fig.savefig(charts / "yearly_twr_compare.png", dpi=140)
    plt.close(fig)

    if not ranks.empty:
        fig, ax = plt.subplots(figsize=(10, 5))
        ax.bar(ranks["year"] - 0.18, ranks["rank1_hold_twr"] * 100.0, width=0.36, label="Rank1 hold", color="#0f766e")
        ax.bar(ranks["year"] + 0.18, ranks["rank2_hold_twr"] * 100.0, width=0.36, label="Rank2 hold", color="#9333ea")
        ax.axhline(0, color="black", lw=0.8)
        ax.set_title("S&P 500 annual Rank1 vs Rank2 holding-year returns")
        ax.set_ylabel("Hold TWR %")
        ax.legend()
        ax.grid(True, axis="y", alpha=0.3)
        fig.tight_layout()
        fig.savefig(charts / "rank1_vs_rank2_hold.png", dpi=140)
        plt.close(fig)

    if "core_value" in d.columns and d["core_value"].notna().any():
        fig, ax = plt.subplots(figsize=(11, 5))
        eq = d["equity"].replace(0, np.nan)
        ax.stackplot(
            d["date"],
            (d["core_value"] / eq).fillna(0),
            (d["rotation_value"] / eq).fillna(0),
            (d["permanent_value"] / eq).fillna(0),
            labels=["SPMO/core", "Top1 rotation", "permanent"],
            colors=["#1d4ed8", "#0f766e", "#a16207"],
            alpha=0.85,
        )
        ax.set_ylim(0, 1.05)
        ax.set_title("%s sleeve weights" % label)
        ax.legend(loc="upper left")
        fig.tight_layout()
        fig.savefig(charts / "sleeve_weights.png", dpi=140)
        plt.close(fig)


def write_yearly_md(
    out: Path,
    yearly: pd.DataFrame,
    runner: Optional[pd.DataFrame],
    ranks: pd.DataFrame,
    benches: pd.DataFrame,
    label: str,
    runner_label: str,
) -> str:
    lines = [
        "# YEARLY — equity basket deep-check",
        "",
        "Unit-NAV TWR is contribution-neutral (correct for $10k annual Jan adds).",
        "Net $ is equity change minus contributions in the year.",
        "",
        "## %s (top strategy)" % label,
        "",
        "| Year | TWR | Net ex-contrib | Contrib | Equity end | Unit MDD | Top1 wt |",
        "|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in yearly.iterrows():
        lines.append(
            "| %d | %s | %s | %s | %s | %s | %s |"
            % (
                int(r["year"]),
                pct(float(r["twr"])),
                money(float(r["net_ex_contrib_usd"])),
                money(float(r["contrib_usd"])),
                money(float(r["equity_end_usd"])),
                pct(float(r["unit_nav_mdd"])),
                pct(float(r["top1_wt_end"])) if np.isfinite(r["top1_wt_end"]) else "n/a",
            )
        )
    if runner is not None and not runner.empty:
        lines += [
            "",
            "## %s (runner-up / prior baseline)" % runner_label,
            "",
            "| Year | TWR | Net ex-contrib | Equity end | Unit MDD | Top1 wt |",
            "|---:|---:|---:|---:|---:|---:|",
        ]
        for _, r in runner.iterrows():
            lines.append(
                "| %d | %s | %s | %s | %s | %s |"
                % (
                    int(r["year"]),
                    pct(float(r["twr"])),
                    money(float(r["net_ex_contrib_usd"])),
                    money(float(r["equity_end_usd"])),
                    pct(float(r["unit_nav_mdd"])),
                    pct(float(r["top1_wt_end"])) if np.isfinite(r["top1_wt_end"]) else "n/a",
                )
            )
        # side-by-side delta
        m = yearly.merge(runner, on="year", suffixes=("_top", "_run"))
        lines += [
            "",
            "## Top − runner TWR gap",
            "",
            "| Year | Top TWR | Runner TWR | Gap |",
            "|---:|---:|---:|---:|",
        ]
        for _, r in m.iterrows():
            gap = float(r["twr_top"]) - float(r["twr_run"])
            lines.append(
                "| %d | %s | %s | %s |"
                % (int(r["year"]), pct(float(r["twr_top"])), pct(float(r["twr_run"])), pct(gap))
            )

    if not ranks.empty:
        lines += [
            "",
            "## Selection history — Rank1 vs Rank2 holding-year returns",
            "",
            "| Year | Rank1 | Hold TWR | Rank2 | Hold TWR | Gap |",
            "|---:|---|---:|---|---:|---:|",
        ]
        for _, r in ranks.iterrows():
            lines.append(
                "| %d | %s | %s | %s | %s | %s |"
                % (
                    int(r["year"]),
                    r["rank1"],
                    pct(float(r["rank1_hold_twr"])),
                    r["rank2"] or "—",
                    pct(float(r["rank2_hold_twr"])),
                    pct(float(r["rank1_minus_rank2"])),
                )
            )

    if not benches.empty:
        pivot = benches.pivot_table(index="year", columns="ticker", values="twr")
        lines += ["", "## Benchmark calendar TWR", ""]
        hdr = "| Year | " + " | ".join(str(c) for c in pivot.columns) + " |"
        sep = "|---:|" + "|".join(["---:" for _ in pivot.columns]) + "|"
        lines += [hdr, sep]
        for y, row in pivot.iterrows():
            cells = " | ".join(pct(float(row[c])) if np.isfinite(row[c]) else "n/a" for c in pivot.columns)
            lines.append("| %d | %s |" % (int(y), cells))

    text = "\n".join(lines) + "\n"
    (out / "YEARLY.md").write_text(text, encoding="utf-8")
    return text


def write_robustness_md(
    out: Path,
    metrics: Dict[str, float],
    yearly: pd.DataFrame,
    roll3: pd.DataFrame,
    roll5: pd.DataFrame,
    ranks: pd.DataFrame,
    label: str,
) -> str:
    weakest = yearly.loc[yearly["twr"].idxmin()] if not yearly.empty else None
    best = yearly.loc[yearly["twr"].idxmax()] if not yearly.empty else None
    neg_years = int((yearly["twr"] < 0).sum()) if not yearly.empty else 0
    lines = [
        "# ROBUSTNESS_AUDIT — equity basket",
        "",
        "Adapted from futures/FX instrument deep-check for contribution equity sleeves.",
        "",
        "## Full-sample (%s)" % label,
        "",
        "| Metric | Value |",
        "|---|---:|",
        "| Window | %s → %s |" % (metrics.get("start"), metrics.get("end")),
        "| Final equity | %s |" % money(float(metrics["final_equity"])),
        "| Contributed | %s |" % money(float(metrics["contributed"])),
        "| Net gains | %s |" % money(float(metrics["net_gains"])),
        "| TWR CAGR | %s |" % pct(float(metrics["twr_cagr"])),
        "| CF-MDD (unit-NAV) | %s |" % pct(float(metrics["cf_mdd"])),
        "| Calmar (TWR/|CF-MDD|) | %.2f |" % float(metrics["calmar_cf"]),
        "| Sharpe | %.2f |" % float(metrics["sharpe"]),
        "| Sortino | %.2f |" % float(metrics["sortino"]),
        "| Longest underwater (days) | %d |" % int(metrics["longest_underwater_days"]),
        "| SPMO wt end | %s |" % pct(float(metrics["spmo_wt_end"])),
        "| Top1 wt end | %s |" % pct(float(metrics["top1_wt_end"])),
        "",
        "## Yearly consistency",
        "",
        "- Negative TWR years: **%d / %d**" % (neg_years, len(yearly)),
    ]
    if best is not None:
        lines.append("- Best year: **%d** %s (net %s)" % (int(best["year"]), pct(float(best["twr"])), money(float(best["net_ex_contrib_usd"]))))
    if weakest is not None:
        lines.append(
            "- Weakest year: **%d** %s (net %s, unit MDD %s)"
            % (
                int(weakest["year"]),
                pct(float(weakest["twr"])),
                money(float(weakest["net_ex_contrib_usd"])),
                pct(float(weakest["unit_nav_mdd"])),
            )
        )
    if not roll3.empty:
        w = roll3.loc[roll3["cagr"].idxmin()]
        lines += [
            "",
            "## Rolling windows",
            "",
            "- Worst rolling 3y CAGR: **%s** ending %d" % (pct(float(w["cagr"])), int(w["end_year"])),
        ]
    if not roll5.empty:
        w = roll5.loc[roll5["cagr"].idxmin()]
        lines.append("- Worst rolling 5y CAGR: **%s** ending %d" % (pct(float(w["cagr"])), int(w["end_year"])))

    lines += [
        "",
        "## Concentration / structure (equity adaptations)",
        "",
        "- Futures deep-check looks at campaign count, full-initial-SL %, entry hour.",
        "- Equity analogue: **single-name Top1 weight**, sleeve drift (no rebalance), annual rotation turnover.",
        "- End Top1 weight **%s** — book is a concentrated momentum satellite, not a diversified equity sleeve."
        % pct(float(metrics["top1_wt_end"])),
        "- CF-MDD **%s** is the capital-preservation stress analogue to futures intrabar stress DD."
        % pct(float(metrics["cf_mdd"])),
    ]
    if not ranks.empty:
        win = int((ranks["rank1_minus_rank2"] > 0).sum())
        lines += [
            "",
            "## Rank1 vs Rank2 selection edge",
            "",
            "- Rank1 beat Rank2 in holding year: **%d / %d**" % (win, len(ranks)),
            "- Mean Rank1 hold TWR: **%s** vs Rank2 **%s**"
            % (pct(float(ranks["rank1_hold_twr"].mean())), pct(float(ranks["rank2_hold_twr"].mean()))),
        ]
    lines += [
        "",
        "## Stance",
        "",
        "- Research / paper-monitor only — not a StrategyPlugin promote.",
        "- Yahoo survivorship + ranking-coverage caveats from the annual-momentum hubs still apply.",
        "",
    ]
    text = "\n".join(lines)
    (out / "ROBUSTNESS_AUDIT.md").write_text(text, encoding="utf-8")
    return text


def write_email(
    out: Path,
    label: str,
    runner_label: str,
    metrics: Dict[str, float],
    yearly: pd.DataFrame,
    runner: Optional[pd.DataFrame],
    ranks: pd.DataFrame,
) -> str:
    weakest = yearly.loc[yearly["twr"].idxmin()] if not yearly.empty else None
    lines = [
        "Equity basket deep-check: %s" % label,
        "Hub: %s" % out,
        "",
        "Full sample: final %s on %s contributed | TWR CAGR %s | CF-MDD %s | Calmar %.2f | Sharpe %.2f"
        % (
            money(float(metrics["final_equity"])),
            money(float(metrics["contributed"])),
            pct(float(metrics["twr_cagr"])),
            pct(float(metrics["cf_mdd"])),
            float(metrics["calmar_cf"]),
            float(metrics["sharpe"]),
        ),
        "End weights: SPMO %s / Top1 %s | underwater days %d"
        % (
            pct(float(metrics["spmo_wt_end"])),
            pct(float(metrics["top1_wt_end"])),
            int(metrics["longest_underwater_days"]),
        ),
        "",
        "Year-by-year TWR (%s vs %s):" % (label, runner_label),
    ]
    if runner is not None and not runner.empty:
        m = yearly.merge(runner, on="year", suffixes=("_t", "_r"))
        for _, r in m.iterrows():
            lines.append(
                "  %d  top %s  run %s  gap %s"
                % (
                    int(r["year"]),
                    pct(float(r["twr_t"])),
                    pct(float(r["twr_r"])),
                    pct(float(r["twr_t"]) - float(r["twr_r"])),
                )
            )
    else:
        for _, r in yearly.iterrows():
            lines.append("  %d  %s  net %s" % (int(r["year"]), pct(float(r["twr"])), money(float(r["net_ex_contrib_usd"]))))
    if weakest is not None:
        lines.append(
            "Weakest year: %d %s (unit MDD %s)"
            % (int(weakest["year"]), pct(float(weakest["twr"])), pct(float(weakest["unit_nav_mdd"])))
        )
    if not ranks.empty:
        lines.append(
            "Rank1 vs Rank2 hold: Rank1 wins %d/%d; mean Rank1 %s vs Rank2 %s"
            % (
                int((ranks["rank1_minus_rank2"] > 0).sum()),
                len(ranks),
                pct(float(ranks["rank1_hold_twr"].mean())),
                pct(float(ranks["rank2_hold_twr"].mean())),
            )
        )
    lines += ["", "Stance: research / paper-monitor only — do not promote.", ""]
    body = "\n".join(lines)
    (out / "EMAIL.txt").write_text(body, encoding="utf-8")
    return body


def run(
    equity_csv: Path,
    output_root: Path,
    label: str,
    runner_up_csv: Optional[Path] = None,
    runner_up_label: str = "runner_up",
    email: bool = False,
) -> Path:
    output_root.mkdir(parents=True, exist_ok=True)
    d = _load_equity(equity_csv)
    yearly = yearly_board(d, label)
    metrics = full_period_metrics(d)
    runner = None
    if runner_up_csv is not None:
        rd = _load_equity(runner_up_csv)
        runner = yearly_board(rd, runner_up_label)

    years = yearly["year"].astype(int).tolist()
    ranks = rank_holding_returns(years)
    benches = bench_yearly(["SPMO", "SPY", "QQQ"], years)
    roll3 = rolling_twr(yearly, 3)
    roll5 = rolling_twr(yearly, 5)

    yearly.to_csv(output_root / "yearly_breakdown.csv", index=False)
    if runner is not None:
        runner.to_csv(output_root / "yearly_runner_up.csv", index=False)
        cmp = yearly.merge(runner, on="year", suffixes=("_top", "_runner"))
        cmp["twr_gap"] = cmp["twr_top"] - cmp["twr_runner"]
        cmp.to_csv(output_root / "yearly_compare.csv", index=False)
    ranks.to_csv(output_root / "rank1_vs_rank2_holding_returns.csv", index=False)
    if not benches.empty:
        benches.to_csv(output_root / "benchmark_yearly_twr.csv", index=False)
    roll3.to_csv(output_root / "rolling_3y.csv", index=False)
    roll5.to_csv(output_root / "rolling_5y.csv", index=False)
    pd.DataFrame([metrics]).to_csv(output_root / "full_sample_metrics.csv", index=False)

    write_charts(output_root, d, yearly, runner, ranks, label, runner_up_label)
    write_yearly_md(output_root, yearly, runner, ranks, benches, label, runner_up_label)
    write_robustness_md(output_root, metrics, yearly, roll3, roll5, ranks, label)
    body = write_email(output_root, label, runner_up_label, metrics, yearly, runner, ranks)

    (output_root / "SUMMARY.md").write_text(
        (output_root / "YEARLY.md").read_text(encoding="utf-8")
        + "\n"
        + (output_root / "ROBUSTNESS_AUDIT.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (output_root / "RUN_COMPLETE.json").write_text(
        json.dumps(
            {
                "ok": True,
                "label": label,
                "runner_up_label": runner_up_label,
                "metrics": metrics,
                "hub": str(output_root),
            },
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )

    try:
        log_run(
            run_class="deep_check",
            variant_slug=output_root.name,
            instrument="SPMO_TOP1",
            hub_path=output_root,
            engine="equity_basket_deep_check",
            net_usd=float(metrics["net_gains"]),
            stress_dd_usd=float(metrics["cf_mdd"]) * float(metrics["final_equity"]),
            close_mtm_dd_usd=float(metrics["cf_mdd"]) * float(metrics["final_equity"]),
            ns=float(metrics["calmar_cf"]),
            sharpe=float(metrics["sharpe"]),
            sortino=float(metrics["sortino"]),
            calmar=float(metrics["calmar_cf"]),
            parmar=float(metrics["calmar_cf"]),
            trades=int(len(yearly)),
            n_years=int(len(yearly)),
            avg_yearly_net=float(yearly["net_ex_contrib_usd"].mean()) if not yearly.empty else None,
            avg_yearly_ns=float(yearly["twr"].mean()) if not yearly.empty else None,
            yearly_csv_path=output_root / "yearly_breakdown.csv",
            equity_curve_path=equity_csv,
            meta={
                "label": label,
                "runner_up": runner_up_label,
                "twr_cagr": metrics["twr_cagr"],
                "cf_mdd": metrics["cf_mdd"],
                "top1_wt_end": metrics["top1_wt_end"],
            },
            notes="equity_basket_deep_check S3_retain_0",
        )
    except Exception as exc:
        print("run_ledger skip: %s" % exc, flush=True)

    if email:
        from .notify_email import send_email

        send_email(subject="potions: equity basket deep-check %s" % label, body=body)
        print("email sent", flush=True)

    print("Wrote %s" % (output_root / "ROBUSTNESS_AUDIT.md"), flush=True)
    return output_root


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--equity-csv", type=Path, required=True)
    ap.add_argument("--runner-up-csv", type=Path, default=None)
    ap.add_argument("--output-root", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--label", default="S3_retain_0")
    ap.add_argument("--runner-up-label", default="REF_60_40_rebal")
    ap.add_argument("--email", action="store_true")
    args = ap.parse_args(list(argv) if argv is not None else None)
    run(
        equity_csv=args.equity_csv,
        output_root=args.output_root,
        label=args.label,
        runner_up_csv=args.runner_up_csv,
        runner_up_label=args.runner_up_label,
        email=args.email,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
