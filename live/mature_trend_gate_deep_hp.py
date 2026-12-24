"""Deep-check + high-probability analysis for mature trend + spy_sma150_slope gate.

Book: age 60–180, prefer mature, TP=10% SL=10%, entry_gate=spy_sma150_slope
(skip unless SPY > SMA150 and SMA150 rising 5d).

  python -m live.mature_trend_gate_deep_hp --email
  python -m live.mature_trend_gate_deep_hp --email --quick
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from dataclasses import asdict, replace
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .biotech_trend_cycle_study import enrich, fetch_yahoo
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .young_trend_rotation import (
    CAPITAL,
    Params,
    START,
    _build_regime,
    _load_panel,
    _metrics,
    _sector_trending_map,
    _spy_bh,
    _universe,
    simulate,
)

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "mature_trend_gate_deep_hp"
CHARTS = OUT / "charts"

BOOK = Params(
    min_age=60,
    max_age=180,
    max_ext=0.40,
    tp=0.10,
    sl=0.10,
    age_prefer="mature",
    entry_gate="spy_sma150_slope",
    label="mature_spy_sma150_slope",
)


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


# young_trend_rotation may not export _eq_dd_proxy — define local
def _eq_dd(eq: pd.DataFrame) -> pd.DataFrame:
    out = eq.sort_values("date").copy()
    out["peak"] = out["equity"].cummax()
    out["dd"] = out["equity"] / out["peak"] - 1.0
    return out


def _yearly_board(trades: pd.DataFrame, eq: pd.DataFrame) -> pd.DataFrame:
    t = trades.copy()
    t["entry_date"] = pd.to_datetime(t["entry_date"])
    t["exit_date"] = pd.to_datetime(t["exit_date"])
    t["year"] = t["exit_date"].dt.year
    eq = eq.copy()
    eq["date"] = pd.to_datetime(eq["date"])
    eq["year"] = eq["date"].dt.year
    rows = []
    start_eq = CAPITAL
    for y in sorted(t["year"].unique()):
        yt = t[t["year"] == y]
        ye = eq[eq["year"] == y]
        if ye.empty:
            continue
        y_start = float(ye.iloc[0]["equity"])
        y_end = float(ye.iloc[-1]["equity"])
        # stress ≈ sum of losing trade rets * start capital proxy (unit ret sum of losers)
        losers = yt[yt["ret"] <= 0]["ret"]
        stress = float((-losers).sum()) if len(losers) else 0.0
        net_ret = float(yt["ret"].sum())
        n = int(len(yt))
        wr = float((yt["ret"] > 0).mean()) if n else 0.0
        mdd = float(_eq_dd(ye)["dd"].min()) if len(ye) > 1 else 0.0
        ns = (net_ret / stress) if stress > 1e-12 else (float("inf") if net_ret > 0 else 0.0)
        # compound $100k path using calendar equity ratio
        end_100k = start_eq * (y_end / y_start) if y_start > 0 else start_eq
        rows.append(
            {
                "year": int(y),
                "n": n,
                "win_rate": wr,
                "sum_ret": net_ret,
                "avg_ret": float(yt["ret"].mean()) if n else 0.0,
                "stress_loss_sum": stress,
                "net_over_stress": ns if np.isfinite(ns) else 99.0,
                "mdd": mdd,
                "sl_n": int((yt["exit_reason"] == "SL").sum()),
                "tp_n": int((yt["exit_reason"] == "TP").sum()),
                "trend_break_n": int((yt["exit_reason"] == "trend_break").sum()),
                "sector_break_n": int((yt["exit_reason"] == "sector_break").sum()),
                "year_start_eq": y_start,
                "year_end_eq": y_end,
                "year_ret": y_end / y_start - 1.0 if y_start > 0 else 0.0,
                "end_equity_100k": 100_000.0 * (end_100k / CAPITAL),
            }
        )
        start_eq = end_100k
    return pd.DataFrame(rows)


def _robustness(trades: pd.DataFrame, eq: pd.DataFrame) -> Dict:
    t = trades.copy()
    by_ticker = (
        t.groupby("ticker")
        .agg(n=("ret", "size"), sum_ret=("ret", "sum"), mean_ret=("ret", "mean"), worst=("ret", "min"))
        .sort_values("sum_ret")
    )
    by_sector = (
        t.groupby("sector")
        .agg(n=("ret", "size"), sum_ret=("ret", "sum"), mean_ret=("ret", "mean"), worst=("ret", "min"))
        .sort_values("sum_ret")
    )
    by_exit = (
        t.groupby("exit_reason")
        .agg(n=("ret", "size"), sum_ret=("ret", "sum"), mean_ret=("ret", "mean"), worst=("ret", "min"))
        .sort_values("sum_ret")
    )
    # rolling 20-trade
    roll = []
    rets = t["ret"].to_numpy()
    w = 20
    for i in range(w - 1, len(rets)):
        window = rets[i - w + 1 : i + 1]
        roll.append(
            {
                "i": i,
                "exit_date": str(t.iloc[i]["exit_date"]),
                "sum_ret": float(window.sum()),
                "wr": float((window > 0).mean()),
                "mean_ret": float(window.mean()),
            }
        )
    roll_df = pd.DataFrame(roll)
    # losing streak
    streak = cur = 0
    for r in rets:
        if r <= 0:
            cur += 1
            streak = max(streak, cur)
        else:
            cur = 0
    dd = _eq_dd(eq)
    trough = int(dd["dd"].idxmin()) if len(dd) else None
    recovery_days = None
    if trough is not None:
        peak_eq = float(dd.loc[trough, "peak"])
        after = dd.loc[trough:]
        recovered = after[after["equity"] >= peak_eq]
        if len(recovered):
            recovery_days = int((pd.Timestamp(recovered.iloc[0]["date"]) - pd.Timestamp(dd.loc[trough, "date"])).days)
    top3_share = 0.0
    if len(by_ticker):
        total_abs_neg = float((-by_ticker.loc[by_ticker["sum_ret"] < 0, "sum_ret"]).sum())
        top3 = float((-by_ticker.head(3)["sum_ret"].clip(upper=0)).sum())
        top3_share = (top3 / total_abs_neg) if total_abs_neg > 0 else 0.0
    return {
        "by_ticker": by_ticker.reset_index().to_dict(orient="records"),
        "by_sector": by_sector.reset_index().to_dict(orient="records"),
        "by_exit": by_exit.reset_index().to_dict(orient="records"),
        "rolling20": roll_df,
        "max_losing_streak": int(streak),
        "mdd": float(dd["dd"].min()) if len(dd) else 0.0,
        "mdd_date": str(pd.Timestamp(dd.loc[trough, "date"]).date()) if trough is not None else None,
        "recovery_days": recovery_days,
        "top3_loser_ticker_share": top3_share,
        "avg_hold": float(t["bars_held"].mean()) if len(t) else 0.0,
        "median_age": float(t["trend_age_entry"].median()) if len(t) else 0.0,
    }


def _annotate_hp(trades: pd.DataFrame, regime: Dict) -> pd.DataFrame:
    """Causal features at entry (prior close signal day ≈ entry_date - 1 trading approx)."""
    t = trades.copy()
    t["entry_date"] = pd.to_datetime(t["entry_date"])
    t["exit_date"] = pd.to_datetime(t["exit_date"])
    t["dow"] = t["entry_date"].dt.day_name()
    t["month"] = t["entry_date"].dt.month
    t["year"] = t["entry_date"].dt.year
    t["wom"] = ((t["entry_date"].dt.day - 1) // 7 + 1).astype(int)
    # age / ext quartiles
    t["age_q"] = pd.qcut(t["trend_age_entry"], 4, labels=["age_q1", "age_q2", "age_q3", "age_q4"], duplicates="drop")
    t["ext_q"] = pd.qcut(t["extension_entry"], 4, labels=["ext_q1", "ext_q2", "ext_q3", "ext_q4"], duplicates="drop")
    # SPY regime context on entry date
    spy_slope = regime["spy_sma150_slope"].astype(bool)
    spy_sma = regime["spy_sma150"].astype(bool)
    spy_3ma = regime["spy_3ma"].astype(bool)
    # days since slope turned on (run length)
    run = []
    cur = 0
    for v in spy_slope.fillna(False).tolist():
        cur = cur + 1 if v else 0
        run.append(cur)
    slope_run = pd.Series(run, index=spy_slope.index)

    def _lookup(series: pd.Series, dt: pd.Timestamp, default=np.nan):
        # entry is open after prior close signal; use entry_date if present else prior
        if dt in series.index:
            return series.loc[dt]
        # nearest prior
        prior = series.index[series.index <= dt]
        return series.loc[prior[-1]] if len(prior) else default

    t["spy_slope_on"] = [_lookup(spy_slope, d, False) for d in t["entry_date"]]
    t["spy_sma_on"] = [_lookup(spy_sma, d, False) for d in t["entry_date"]]
    t["spy_3ma_on"] = [_lookup(spy_3ma, d, False) for d in t["entry_date"]]
    t["slope_run_days"] = [_lookup(slope_run, d, 0) for d in t["entry_date"]]
    t["slope_run_bucket"] = pd.cut(
        t["slope_run_days"],
        bins=[-0.1, 5, 20, 60, 10_000],
        labels=["run_1_5", "run_6_20", "run_21_60", "run_60p"],
    )
    # SPY distance to SMA150
    try:
        spy = enrich(fetch_yahoo("SPY", start=START))
        spy["date"] = pd.to_datetime(spy["date"]).dt.normalize()
        spy = spy.set_index("date")
        spy["dist"] = spy["close"] / spy["sma150"] - 1.0
        t["spy_dist_sma150"] = [_lookup(spy["dist"], d, np.nan) for d in t["entry_date"]]
        t["spy_dist_q"] = pd.qcut(
            t["spy_dist_sma150"], 4, labels=["spy_dist_q1", "spy_dist_q2", "spy_dist_q3", "spy_dist_q4"], duplicates="drop"
        )
    except Exception as exc:  # noqa: BLE001
        _progress("spy dist annotate failed: %s" % exc)
        t["spy_dist_sma150"] = np.nan
        t["spy_dist_q"] = "na"
    return t


def _bucket_stats(df: pd.DataFrame, col: str, min_n: int = 8) -> pd.DataFrame:
    base_wr = float((df["ret"] > 0).mean()) if len(df) else 0.0
    base_avg = float(df["ret"].mean()) if len(df) else 0.0
    rows = []
    for key, g in df.groupby(col, dropna=False):
        n = int(len(g))
        if n < min_n:
            continue
        wr = float((g["ret"] > 0).mean())
        avg = float(g["ret"].mean())
        # z for WR vs baseline (normal approx)
        p0 = base_wr
        se = math.sqrt(p0 * (1 - p0) / n) if 0 < p0 < 1 else 1.0
        z = (wr - p0) / se if se > 0 else 0.0
        rows.append(
            {
                "feature": col,
                "bucket": str(key),
                "n": n,
                "wr": wr,
                "avg_ret": avg,
                "sum_ret": float(g["ret"].sum()),
                "wr_lift": wr - base_wr,
                "avg_lift": avg - base_avg,
                "z_wr": z,
                "sl_rate": float((g["exit_reason"] == "SL").mean()),
                "notable": bool(n >= min_n and (wr - base_wr) > 0 and (avg - base_avg) > 0 and (abs(z) >= 1.28 or (avg - base_avg) >= 0.35 * abs(base_avg) if base_avg != 0 else False)),
            }
        )
    return pd.DataFrame(rows)


def _hp_profile(ann: pd.DataFrame, min_n: int = 8) -> Tuple[pd.DataFrame, List[str], Dict]:
    feats = ["dow", "month", "wom", "sector", "exit_reason", "age_q", "ext_q", "slope_run_bucket", "spy_dist_q", "spy_3ma_on"]
    parts = []
    for f in feats:
        if f not in ann.columns:
            continue
        parts.append(_bucket_stats(ann, f, min_n=min_n))
    buckets = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    notables = buckets[buckets["notable"]].sort_values(["wr_lift", "avg_lift"], ascending=False) if len(buckets) else buckets

    # Sit-out candidates: buckets with BOTH wr and avg below baseline, n>=min_n, material drag
    base_wr = float((ann["ret"] > 0).mean())
    base_avg = float(ann["ret"].mean())
    sit = []
    if len(buckets):
        weak = buckets[(buckets["wr"] < base_wr) & (buckets["avg_ret"] < base_avg) & (buckets["n"] >= min_n)].copy()
        weak["drag"] = weak["avg_lift"]  # more negative = worse
        weak = weak.sort_values("drag")
        for _, r in weak.head(12).iterrows():
            sit.append(
                "sit_out %s=%s (n=%d WR %.0f%% avg %.2f%% vs base %.0f%% / %.2f%%)"
                % (r["feature"], r["bucket"], r["n"], 100 * r["wr"], 100 * r["avg_ret"], 100 * base_wr, 100 * base_avg)
            )
    # Counterfactual: drop worst sit-out feature/bucket pairs one at a time (diagnostic)
    cf = []
    if len(buckets):
        weak_cf = buckets[(buckets["wr"] < base_wr) & (buckets["avg_ret"] < base_avg) & (buckets["n"] >= min_n)].copy()
        weak_cf = weak_cf.sort_values("avg_lift") if len(weak_cf) else weak_cf
        for _, r in weak_cf.head(5).iterrows():
            mask = ann[r["feature"]].astype(str) != str(r["bucket"])
            kept = ann[mask]
            if len(kept) < 20:
                continue
            cf.append(
                {
                    "drop": "%s=%s" % (r["feature"], r["bucket"]),
                    "n_kept": int(len(kept)),
                    "n_dropped": int((~mask).sum()),
                    "wr": float((kept["ret"] > 0).mean()),
                    "avg_ret": float(kept["ret"].mean()),
                    "sum_ret": float(kept["ret"].sum()),
                    "base_wr": base_wr,
                    "base_avg": base_avg,
                }
            )
    return buckets, sit, {"notables": notables.to_dict(orient="records") if len(notables) else [], "counterfactual": cf, "base_wr": base_wr, "base_avg": base_avg}


def _charts(eq: pd.DataFrame, yearly: pd.DataFrame, roll: pd.DataFrame, buckets: pd.DataFrame, label: str) -> None:
    CHARTS.mkdir(parents=True, exist_ok=True)
    dd = _eq_dd(eq)
    fig, ax = plt.subplots(figsize=(10, 4))
    ax.plot(pd.to_datetime(eq["date"]), eq["equity"], color="#1a7f37", lw=1.3)
    ax.axhline(CAPITAL, color="#57606a", ls="--", lw=0.8)
    ax.set_title("Equity — %s" % label)
    ax.grid(True, alpha=0.25)
    fig.tight_layout()
    fig.savefig(CHARTS / "equity.png", dpi=140)
    plt.close()

    fig, ax = plt.subplots(figsize=(10, 3))
    ax.fill_between(pd.to_datetime(dd["date"]), dd["dd"], 0, color="#cf222e", alpha=0.35)
    ax.set_title("Drawdown")
    ax.grid(True, alpha=0.25)
    fig.tight_layout()
    fig.savefig(CHARTS / "drawdown.png", dpi=140)
    plt.close()

    if len(yearly):
        fig, ax = plt.subplots(figsize=(9, 3.5))
        colors = ["#1a7f37" if v >= 0 else "#cf222e" for v in yearly["year_ret"]]
        ax.bar(yearly["year"].astype(str), 100 * yearly["year_ret"], color=colors)
        ax.axhline(0, color="#57606a", lw=0.8)
        ax.set_ylabel("Year return %")
        ax.set_title("Year-by-year equity return")
        fig.tight_layout()
        fig.savefig(CHARTS / "yearly_ret.png", dpi=140)
        plt.close()

    if len(roll):
        fig, ax = plt.subplots(figsize=(10, 3))
        ax.plot(pd.to_datetime(roll["exit_date"]), roll["sum_ret"], color="#0969da", lw=1.1)
        ax.axhline(0, color="#57606a", lw=0.8)
        ax.set_title("Rolling 20-trade sum_ret")
        fig.tight_layout()
        fig.savefig(CHARTS / "rolling20.png", dpi=140)
        plt.close()

    if len(buckets):
        top = buckets.sort_values("wr_lift", ascending=False).head(12)
        fig, ax = plt.subplots(figsize=(9, 4.5))
        labels = (top["feature"] + "=" + top["bucket"]).tolist()
        ax.barh(labels, 100 * top["wr_lift"], color="#0969da")
        ax.axvline(0, color="#57606a", lw=0.8)
        ax.set_xlabel("WR lift pp")
        ax.set_title("Top WR-lift buckets (diagnostic)")
        fig.tight_layout()
        fig.savefig(CHARTS / "hp_wr_lift.png", dpi=140)
        plt.close()


def run(quick: bool = False, refresh: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    ticker_sector = _universe()
    frames, failed = _load_panel(list(ticker_sector.keys()), refresh=refresh)
    ticker_sector = {t: s for t, s in ticker_sector.items() if t in frames}
    _progress("loaded %d failed %d" % (len(frames), len(failed)))
    sector_trend = _sector_trending_map(frames, ticker_sector, False)
    regime = _build_regime(frames, ticker_sector)

    p = BOOK
    if quick:
        p = replace(BOOK, max_age=120, label=BOOK.label + "_quick")
    _progress("simulate %s" % p.label)
    sim = simulate(frames, ticker_sector, sector_trend, p, regime=regime)
    all_dates = sorted({d for df in frames.values() for d in df["date"].tolist()})
    years = max((all_dates[-1] - all_dates[0]).days / 365.25, 1e-9)
    met = _metrics(sim, years)
    spy = _spy_bh(all_dates)

    trades = pd.DataFrame(sim["trades"])
    eq = pd.DataFrame(sim["equity"])
    trades.to_csv(OUT / "trades.csv", index=False)
    eq.to_csv(OUT / "equity_curve.csv", index=False)
    (OUT / "metrics.json").write_text(
        json.dumps({"strategy_id": p.label, "symbol": "EQUITIES_MULTISECTOR", "params": asdict(p), **met}, indent=2, default=str),
        encoding="utf-8",
    )

    # --- Deep-check ---
    yearly = _yearly_board(trades, eq)
    yearly.to_csv(OUT / "yearly_breakdown.csv", index=False)
    rob = _robustness(trades, eq)
    rob["rolling20"].to_csv(OUT / "rolling20.csv", index=False)
    pd.DataFrame(rob["by_ticker"]).to_csv(OUT / "by_ticker.csv", index=False)
    pd.DataFrame(rob["by_sector"]).to_csv(OUT / "by_sector.csv", index=False)
    pd.DataFrame(rob["by_exit"]).to_csv(OUT / "by_exit.csv", index=False)

    weak_year = yearly.sort_values("net_over_stress").iloc[0] if len(yearly) else None
    yearly_md = [
        "# Mature + spy_sma150_slope — YEARLY",
        "",
        "Book: age 60–180 prefer-mature · TP10/SL10 · gate=spy_sma150_slope",
        "",
        "| Year | N | WR | Year ret | Sum ret | Stress | N/S | MDD | SL | TP | TB | SB |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in yearly.iterrows():
        yearly_md.append(
            "| %d | %d | %.0f%% | %.1f%% | %.2f | %.2f | %.2f | %.1f%% | %d | %d | %d | %d |"
            % (
                r["year"],
                r["n"],
                100 * r["win_rate"],
                100 * r["year_ret"],
                r["sum_ret"],
                r["stress_loss_sum"],
                r["net_over_stress"],
                100 * r["mdd"],
                r["sl_n"],
                r["tp_n"],
                r["trend_break_n"],
                r["sector_break_n"],
            )
        )
    if weak_year is not None:
        yearly_md += [
            "",
            "Weakest N/S year: **%d** (N/S=%.2f, year_ret=%.1f%%)."
            % (weak_year["year"], weak_year["net_over_stress"], 100 * weak_year["year_ret"]),
        ]
    yearly_md += [
        "",
        "Full-sample: final $%.0f CAGR %.1f%% MDD %.1f%% n=%d Sharpe %.2f gate_block_days=%d"
        % (met["final"], 100 * met["cagr"], 100 * met["mdd"], met["n_trades"], met["sharpe"], met["gate_block_days"]),
    ]
    if spy:
        yearly_md.append("SPY $5k B&H: $%.0f CAGR %.1f%%" % (spy["final"], 100 * spy["cagr"]))
    (OUT / "YEARLY.md").write_text("\n".join(yearly_md), encoding="utf-8")

    rob_md = [
        "# Mature + spy_sma150_slope — ROBUSTNESS",
        "",
        "- MDD %.1f%% on %s; recovery_days=%s"
        % (100 * rob["mdd"], rob["mdd_date"], rob["recovery_days"]),
        "- Max losing streak: %d trades" % rob["max_losing_streak"],
        "- Top-3 loser tickers share of negative sum_ret: %.0f%%" % (100 * rob["top3_loser_ticker_share"]),
        "- Avg hold %.1f bars; median entry age %.0f" % (rob["avg_hold"], rob["median_age"]),
        "",
        "## Exit reasons",
        "",
        "| Reason | N | Sum ret | Mean | Worst |",
        "|---|---:|---:|---:|---:|",
    ]
    for r in rob["by_exit"]:
        rob_md.append(
            "| %s | %d | %.2f | %.2f%% | %.2f%% |"
            % (r["exit_reason"], r["n"], r["sum_ret"], 100 * r["mean_ret"], 100 * r["worst"])
        )
    rob_md += ["", "## Worst sectors", "", "| Sector | N | Sum ret | Mean |", "|---|---:|---:|---:|"]
    for r in rob["by_sector"][:8]:
        rob_md.append("| %s | %d | %.2f | %.2f%% |" % (r["sector"], r["n"], r["sum_ret"], 100 * r["mean_ret"]))
    rob_md += ["", "## Worst tickers", "", "| Ticker | N | Sum ret | Mean | Worst |", "|---|---:|---:|---:|---:|"]
    for r in rob["by_ticker"][:10]:
        rob_md.append(
            "| %s | %d | %.2f | %.2f%% | %.2f%% |"
            % (r["ticker"], r["n"], r["sum_ret"], 100 * r["mean_ret"], 100 * r["worst"])
        )
    (OUT / "ROBUSTNESS_AUDIT.md").write_text("\n".join(rob_md), encoding="utf-8")

    # --- HP ---
    ann = _annotate_hp(trades, regime)
    ann.to_csv(OUT / "trades_annotated.csv", index=False)
    min_n = 6 if quick else 8
    buckets, sit_outs, hp_meta = _hp_profile(ann, min_n=min_n)
    buckets.to_csv(OUT / "hp_buckets.csv", index=False)
    pd.DataFrame(hp_meta["notables"]).to_csv(OUT / "hp_notables.csv", index=False)
    pd.DataFrame(hp_meta["counterfactual"]).to_csv(OUT / "hp_counterfactual_sitouts.csv", index=False)

    hp_md = [
        "# Mature + spy_sma150_slope — HIGH PROBABILITY / SIT-OUT",
        "",
        "Diagnostic only — multiple comparisons; not a promotion gate.",
        "",
        "Baseline: n=%d WR %.0f%% avg_ret %.2f%%"
        % (len(ann), 100 * hp_meta["base_wr"], 100 * hp_meta["base_avg"]),
        "",
        "## Notable high-prob buckets (WR↑ and avg↑)",
        "",
    ]
    if hp_meta["notables"]:
        hp_md += ["| Feature | Bucket | N | WR | Avg | WR lift | Avg lift | z_WR |", "|---|---|---:|---:|---:|---:|---:|---:|"]
        for r in hp_meta["notables"][:15]:
            hp_md.append(
                "| %s | %s | %d | %.0f%% | %.2f%% | %+.1fpp | %+.2fpp | %.2f |"
                % (
                    r["feature"],
                    r["bucket"],
                    r["n"],
                    100 * r["wr"],
                    100 * r["avg_ret"],
                    100 * r["wr_lift"],
                    100 * r["avg_lift"],
                    r["z_wr"],
                )
            )
    else:
        hp_md.append("_No dual-lift notables at min_n=%d._" % min_n)
    hp_md += ["", "## Sit-out candidates (weak WR and avg)", ""]
    if sit_outs:
        for s in sit_outs:
            hp_md.append("- " + s)
    else:
        hp_md.append("_None clear._")
    hp_md += ["", "## Counterfactual (drop weak bucket, keep rest)", ""]
    if hp_meta["counterfactual"]:
        hp_md += ["| Drop | N kept | N dropped | WR | Avg | vs base WR | vs base avg |", "|---|---:|---:|---:|---:|---:|---:|"]
        for r in hp_meta["counterfactual"]:
            hp_md.append(
                "| %s | %d | %d | %.0f%% | %.2f%% | %+.1fpp | %+.2fpp |"
                % (
                    r["drop"],
                    r["n_kept"],
                    r["n_dropped"],
                    100 * r["wr"],
                    100 * r["avg_ret"],
                    100 * (r["wr"] - r["base_wr"]),
                    100 * (r["avg_ret"] - r["base_avg"]),
                )
            )
    else:
        hp_md.append("_No counterfactuals._")
    hp_md += [
        "",
        "## Stance",
        "",
        "Research only. Prefer confirming sit-outs on a frozen holdout before any filter promote.",
        "The spy_sma150_slope gate itself remains the primary sit-out; HP buckets are secondary hypotheses.",
        "",
    ]
    (OUT / "HP_ANALYSIS.md").write_text("\n".join(hp_md), encoding="utf-8")

    _charts(eq, yearly, rob["rolling20"], buckets, p.label)

    # Combined report
    report = [
        "# Mature trend gate — deep-check + HP",
        "",
        "Params: `%s`" % json.dumps(asdict(p)),
        "",
        yearly_md[0],
        *yearly_md[1:],
        "",
        "---",
        "",
        *rob_md,
        "",
        "---",
        "",
        *hp_md,
    ]
    (OUT / "report.md").write_text("\n".join(report), encoding="utf-8")
    (OUT / "README.md").write_text(
        "Driver: `python -m live.mature_trend_gate_deep_hp --email`\n\nSee YEARLY.md, ROBUSTNESS_AUDIT.md, HP_ANALYSIS.md.\n",
        encoding="utf-8",
    )
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps(
            {
                "ok": True,
                "findings": {
                    "metrics": met,
                    "params": asdict(p),
                    "weak_year": weak_year.to_dict() if weak_year is not None else None,
                    "hp_notables_n": len(hp_meta["notables"]),
                    "sit_outs": sit_outs[:8],
                    "spy": spy,
                },
            },
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )

    # --- Emails ---
    deep_email = [
        "Mature trend DEEP-CHECK — spy_sma150_slope gate",
        "Hub: live/state/mature_trend_gate_deep_hp/",
        "",
        "Book: age60-180 mature · TP10/SL10 · skip unless SPY>SMA150 & rising",
        "Full sample: $%.0f CAGR %.1f%% MDD %.1f%% n=%d Sharpe %.2f (block_days=%d)"
        % (met["final"], 100 * met["cagr"], 100 * met["mdd"], met["n_trades"], met["sharpe"], met["gate_block_days"]),
        "MDD date %s · recovery_days=%s · max lose streak %d"
        % (rob["mdd_date"], rob["recovery_days"], rob["max_losing_streak"]),
        "",
        "Yearly (year_ret / N / N/S):",
    ]
    for _, r in yearly.iterrows():
        deep_email.append(
            "  %d: %+.1f%% n=%d N/S=%.2f MDD=%.1f%% SL=%d"
            % (r["year"], 100 * r["year_ret"], r["n"], r["net_over_stress"], 100 * r["mdd"], r["sl_n"])
        )
    if weak_year is not None:
        deep_email.append(
            "Weakest N/S: %d (%.2f, year_ret %+.1f%%)" % (weak_year["year"], weak_year["net_over_stress"], 100 * weak_year["year_ret"])
        )
    deep_email += [
        "",
        "Worst sectors: "
        + ", ".join("%s(%.2f)" % (r["sector"], r["sum_ret"]) for r in rob["by_sector"][:4]),
        "Stance: research only — gate helps MDD; still not promote.",
        "Artifacts: YEARLY.md ROBUSTNESS_AUDIT.md charts/",
    ]
    deep_text = "\n".join(deep_email)
    (OUT / "EMAIL_DEEP.txt").write_text(deep_text, encoding="utf-8")

    hp_email = [
        "Mature trend HIGH-PROBABILITY / sit-out — spy_sma150_slope",
        "Hub: live/state/mature_trend_gate_deep_hp/",
        "",
        "Baseline n=%d WR %.0f%% avg %.2f%%"
        % (len(ann), 100 * hp_meta["base_wr"], 100 * hp_meta["base_avg"]),
        "",
        "Notable HP buckets (WR↑ avg↑):",
    ]
    if hp_meta["notables"]:
        for r in hp_meta["notables"][:8]:
            hp_email.append(
                "  • %s=%s n=%d WR %.0f%% (%+.1fpp) avg %.2f%%"
                % (r["feature"], r["bucket"], r["n"], 100 * r["wr"], 100 * r["wr_lift"], 100 * r["avg_ret"])
            )
    else:
        hp_email.append("  (none at min_n=%d)" % min_n)
    hp_email += ["", "Sit-out candidates:"]
    for s in sit_outs[:8]:
        hp_email.append("  • " + s)
    if not sit_outs:
        hp_email.append("  (none clear)")
    if hp_meta["counterfactual"]:
        hp_email += ["", "Counterfactual drops:"]
        for r in hp_meta["counterfactual"][:5]:
            hp_email.append(
                "  drop %s → WR %.0f%% avg %.2f%% (kept %d)"
                % (r["drop"], 100 * r["wr"], 100 * r["avg_ret"], r["n_kept"])
            )
    hp_email += [
        "",
        "Diagnostic only — confirm on frozen holdout before any filter promote.",
        "Artifacts: HP_ANALYSIS.md hp_buckets.csv charts/hp_wr_lift.png",
    ]
    hp_text = "\n".join(hp_email)
    (OUT / "EMAIL_HP.txt").write_text(hp_text, encoding="utf-8")
    (OUT / "EMAIL.txt").write_text(deep_text + "\n\n----\n\n" + hp_text, encoding="utf-8")

    return {
        "met": met,
        "deep_text": deep_text,
        "hp_text": hp_text,
        "out": OUT,
        "findings": {
            "metrics": met,
            "params": asdict(p),
            "sit_outs": sit_outs[:8],
            "hp_notables_n": len(hp_meta["notables"]),
        },
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args()
    email = bool(args.email) and not args.no_email
    if not args.email and not args.no_email:
        email = True
    run_id = begin_run(
        run_class="deep_check",
        variant_slug="mature_trend_gate_deep_hp",
        instrument="EQUITIES_MULTISECTOR",
        hub_path=str(OUT.relative_to(REPO)),
        notes="mature+spy_sma150_slope deep-check + HP",
    )
    try:
        # Fix import: remove bad _eq_dd_proxy import if present by running
        payload = run(quick=args.quick, refresh=args.refresh)
        complete_run(run_id, meta=payload["findings"])
        if email:
            deep_atts = [CHARTS / n for n in ("equity.png", "drawdown.png", "yearly_ret.png", "rolling20.png") if (CHARTS / n).exists()]
            hp_atts = [CHARTS / n for n in ("hp_wr_lift.png", "equity.png") if (CHARTS / n).exists()]
            rid1 = send_email(
                subject="potions: mature trend DEEP-CHECK (spy_sma150_slope)",
                body=payload["deep_text"],
                to=args.to,
                attachments=deep_atts or None,
            )
            _progress("deep email: %s" % rid1)
            rid2 = send_email(
                subject="potions: mature trend HIGH-PROBABILITY / sit-outs",
                body=payload["hp_text"],
                to=args.to,
                attachments=hp_atts or None,
            )
            _progress("hp email: %s" % rid2)
        _progress("done")
    except Exception:
        err = traceback.format_exc()
        _progress(err)
        try:
            fail_run(run_id, notes=err[-1500:])
        except Exception:
            pass
        try:
            send_email(subject="potions: mature trend deep/HP FAILED", body=err[-4000:], to=args.to)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
