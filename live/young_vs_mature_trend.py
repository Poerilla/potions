"""Young vs mature (longer-running) trend rotation — compare + drawdown attribution.

Reuses ``live.young_trend_rotation`` load/simulate path. Mature book raises the
age band and ranks older TRENDING names first.

  python -m live.young_vs_mature_trend --email
  python -m live.young_vs_mature_trend --email --quick
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from dataclasses import asdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .young_trend_rotation import (
    CAPITAL,
    Params,
    _load_panel,
    _metrics,
    _sector_trending_map,
    _spy_bh,
    _universe,
    simulate,
)

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "young_vs_mature_trend"

# Fair matched exit params for head-to-head (lower-TP harvest set).
MATCHED_TP = 0.10
MATCHED_SL = 0.10

YOUNG_P = Params(
    min_age=5,
    max_age=40,
    max_ext=0.25,
    tp=MATCHED_TP,
    sl=MATCHED_SL,
    age_prefer="young",
    label="young_age5-40_tp10_sl10",
)
MATURE_P = Params(
    min_age=40,
    max_age=180,
    max_ext=0.40,
    tp=MATCHED_TP,
    sl=MATCHED_SL,
    age_prefer="mature",
    label="mature_age40-180_tp10_sl10",
)


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _eq_dd(eq: pd.DataFrame) -> pd.DataFrame:
    out = eq.sort_values("date").copy()
    out["peak"] = out["equity"].cummax()
    out["dd"] = out["equity"] / out["peak"] - 1.0
    return out


def _underwater_episodes(eq: pd.DataFrame, floor: float = -0.05) -> pd.DataFrame:
    """Episodes where DD stays at or below ``floor`` (default −5%)."""
    dd = _eq_dd(eq)
    deep = dd["dd"].to_numpy() <= floor
    episodes = []
    i = 0
    n = len(dd)
    while i < n:
        if not deep[i]:
            i += 1
            continue
        j = i
        while j < n and deep[j]:
            j += 1
        chunk = dd.iloc[i:j]
        trough_i = int(chunk["dd"].idxmin())
        episodes.append(
            {
                "start": str(pd.Timestamp(chunk.iloc[0]["date"]).date()),
                "end": str(pd.Timestamp(chunk.iloc[-1]["date"]).date()),
                "trough_date": str(pd.Timestamp(dd.loc[trough_i, "date"]).date()),
                "trough_dd": float(chunk["dd"].min()),
                "bars": int(len(chunk)),
                "equity_start": float(chunk.iloc[0]["equity"]),
                "equity_trough": float(chunk["equity"].min()),
            }
        )
        i = j
    return pd.DataFrame(episodes)


def _trade_attribution(trades: pd.DataFrame, label: str) -> Dict:
    if trades is None or trades.empty:
        return {"label": label, "empty": True}
    t = trades.copy()
    t["pnl"] = t["ret"] * CAPITAL  # approximate $ on constant notional (all-in resets)
    # better: reconstruct rough contrib using compounding order — use ret as weight
    by_reason = (
        t.groupby("exit_reason")
        .agg(n=("ret", "size"), mean_ret=("ret", "mean"), sum_ret=("ret", "sum"), worst=("ret", "min"))
        .sort_values("sum_ret")
        .reset_index()
    )
    by_sector = (
        t.groupby("sector")
        .agg(n=("ret", "size"), mean_ret=("ret", "mean"), sum_ret=("ret", "sum"), worst=("ret", "min"))
        .sort_values("sum_ret")
        .reset_index()
    )
    # age buckets at entry
    bins = [0, 5, 20, 40, 60, 90, 180, 10_000]
    labels = ["0-5", "5-20", "20-40", "40-60", "60-90", "90-180", "180+"]
    t["age_bucket"] = pd.cut(t["trend_age_entry"], bins=bins, labels=labels, right=False)
    by_age = (
        t.groupby("age_bucket", observed=False)
        .agg(n=("ret", "size"), mean_ret=("ret", "mean"), sum_ret=("ret", "sum"), worst=("ret", "min"))
        .reset_index()
    )
    losers = t.nsmallest(min(12, len(t)), "ret")[
        ["entry_date", "exit_date", "ticker", "sector", "trend_age_entry", "extension_entry", "exit_reason", "ret", "bars_held"]
    ]
    winners = t.nlargest(min(8, len(t)), "ret")[
        ["entry_date", "exit_date", "ticker", "sector", "trend_age_entry", "extension_entry", "exit_reason", "ret", "bars_held"]
    ]
    # concentration: share of total negative sum_ret from top-3 loser sectors
    neg = by_sector[by_sector["sum_ret"] < 0]
    neg_sum = float(neg["sum_ret"].sum()) if len(neg) else 0.0
    top3_neg = float(neg.nsmallest(3, "sum_ret")["sum_ret"].sum()) if len(neg) else 0.0
    return {
        "label": label,
        "empty": False,
        "by_reason": by_reason.to_dict(orient="records"),
        "by_sector": by_sector.to_dict(orient="records"),
        "by_age": by_age.to_dict(orient="records"),
        "worst_trades": losers.to_dict(orient="records"),
        "best_trades": winners.to_dict(orient="records"),
        "neg_sector_sum_ret": neg_sum,
        "top3_neg_sector_share": (top3_neg / neg_sum) if neg_sum < 0 else 0.0,
        "avg_age_entry": float(t["trend_age_entry"].mean()),
        "median_age_entry": float(t["trend_age_entry"].median()),
        "avg_hold": float(t["bars_held"].mean()),
        "sl_share": float((t["exit_reason"] == "SL").mean()),
        "trend_break_share": float((t["exit_reason"] == "trend_break").mean()),
        "sector_break_share": float((t["exit_reason"] == "sector_break").mean()),
        "tp_share": float((t["exit_reason"] == "TP").mean()),
    }


def _map_trades_to_dd_episodes(eq: pd.DataFrame, trades: pd.DataFrame, floor: float = -0.10) -> List[Dict]:
    """For each deep DD episode, list overlapping trades and their rets."""
    eps = _underwater_episodes(eq, floor=floor)
    if eps.empty or trades is None or trades.empty:
        return []
    out = []
    t = trades.copy()
    t["entry_date"] = pd.to_datetime(t["entry_date"])
    t["exit_date"] = pd.to_datetime(t["exit_date"])
    for _, ep in eps.iterrows():
        a = pd.Timestamp(ep["start"])
        b = pd.Timestamp(ep["end"])
        overlap = t[(t["exit_date"] >= a) & (t["entry_date"] <= b)].copy()
        out.append(
            {
                "episode": ep.to_dict(),
                "n_trades": int(len(overlap)),
                "sum_ret": float(overlap["ret"].sum()) if len(overlap) else 0.0,
                "trades": overlap.sort_values("ret")[
                    ["entry_date", "exit_date", "ticker", "sector", "trend_age_entry", "exit_reason", "ret"]
                ]
                .assign(
                    entry_date=lambda x: x["entry_date"].dt.strftime("%Y-%m-%d"),
                    exit_date=lambda x: x["exit_date"].dt.strftime("%Y-%m-%d"),
                )
                .to_dict(orient="records")[:15],
            }
        )
    return out


def _pseudocode() -> str:
    return """\
PSEUDOCODE — young / mature trend rotation (Python flow)
========================================================

LOAD
  universe ← sector_baskets_catalog equities/ETFs (drop crypto/FX, DROP list)
  for each ticker:
      prices ← Yahoo daily (cache under sector_trend_signals / biotech hubs)
      if .TO: convert OHLCV to USD via CAD=X close
      enrich ← SMA150, yearly ORB, EMA 8/21/55, ATR SuperTrend, extension
      trending[t] ← (≥3 bull pillars) AND above SMA150 AND SuperTrend long
      trend_age[t] ← bars since current TRENDING episode started (0 if flat)
  sector_trend[s,t] ← equal-weight basket of sector names also TRENDING (BUY rule)

ELIGIBLE LIST at close of day t (point-in-time)
  candidates ← tickers where:
      trending[t] AND min_age ≤ trend_age ≤ max_age
      AND extension ≤ max_ext
      AND sector_trend[sector(ticker), t]
      AND not in cooldown
  YOUNG:  sort by (age ASC, extension ASC, dollar_vol DESC)   # prefer freshly trending
  MATURE: sort by (age DESC, extension ASC, dollar_vol DESC)  # prefer longer-running
  pick ← first name whose sector ≠ last_exit_sector (else idle)

EXECUTE (all-in one name, $5k start, 5 bps/side slip, fractional)
  signal at CLOSE t → fill OPEN t+1
  while in position each bar:
      if low/open hits SL and high/open hits TP → SL first (conservative)
      elif SL → exit at SL (or gap open)
      elif TP → exit at TP (or gap open)
      elif trend_break → exit close
      elif sector_break → exit close
      elif bars_held ≥ time_stop(60) → exit close
  on exit: cooldown[ticker]=True until TRENDING breaks (trend_restart)
  next entry only on a later open (no same-day rotate)

BOOKS COMPARED HERE
  young:  age∈[5,40],  max_ext=25%, prefer young,  TP=10% SL=10%
  mature: age∈[40,180], max_ext=40%, prefer mature, TP=10% SL=10%

DRAWDOWN ATTRIBUTION
  equity peak→trough episodes (DD ≤ −5% / −10%)
  overlay overlapping trades; bucket loss by exit_reason, sector, age_bucket
  compare young vs mature: which exits / sectors / ages drive MDD
"""


def run(quick: bool = False, refresh: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    (OUT / "charts").mkdir(exist_ok=True)

    ticker_sector = _universe()
    _progress("universe %d tickers" % len(ticker_sector))
    # Prefer already-loaded young hub panel if present and not refreshing
    frames, failed = _load_panel(list(ticker_sector.keys()), refresh=refresh)
    ticker_sector = {t: s for t, s in ticker_sector.items() if t in frames}
    (OUT / "failed_tickers.txt").write_text("\n".join(failed), encoding="utf-8")
    _progress("loaded %d failed %d" % (len(frames), len(failed)))

    sector_trend = _sector_trending_map(frames, ticker_sector, allow_accumulate=False)
    all_dates = sorted({d for df in frames.values() for d in df["date"].tolist()})
    years = max((all_dates[-1] - all_dates[0]).days / 365.25, 1e-9) if all_dates else 1.0

    young_p = YOUNG_P
    mature_p = MATURE_P
    if quick:
        young_p = Params(**{**asdict(YOUNG_P), "label": YOUNG_P.label + "_quick"})
        mature_p = Params(**{**asdict(MATURE_P), "max_age": 120, "label": MATURE_P.label + "_quick"})

    _progress("sim young %s" % young_p.label)
    sim_y = simulate(frames, ticker_sector, sector_trend, young_p)
    m_y = _metrics(sim_y, years)
    _progress("sim mature %s" % mature_p.label)
    sim_m = simulate(frames, ticker_sector, sector_trend, mature_p)
    m_m = _metrics(sim_m, years)

    # Extra mature robustness cells (age bands × ext) at matched TP/SL
    mature_grid = []
    bands = [(40, 120), (60, 180), (90, 250)] if not quick else [(40, 120)]
    exts = [0.25, 0.40, 0.60] if not quick else [0.40]
    for (mn, mx), ext in ((b, e) for b in bands for e in exts):
        p = Params(
            min_age=mn,
            max_age=mx,
            max_ext=ext,
            tp=MATCHED_TP,
            sl=MATCHED_SL,
            age_prefer="mature",
            label="mature_%d-%d_ext%.0f" % (mn, mx, 100 * ext),
        )
        sim = simulate(frames, ticker_sector, sector_trend, p)
        met = _metrics(sim, years)
        mature_grid.append({**met, "min_age": mn, "max_age": mx, "max_ext": ext, "label": p.label})
        _progress("grid %s final=%.0f n=%d mdd=%.1f%%" % (p.label, met["final"], met["n_trades"], 100 * met["mdd"]))

    # Prefer best mature PF with n>=20 for charting (else primary mature)
    cand = [r for r in mature_grid if r["n_trades"] >= 20]
    if not cand:
        cand = mature_grid or [{**m_m, "label": mature_p.label, "min_age": mature_p.min_age, "max_age": mature_p.max_age, "max_ext": mature_p.max_ext}]
    best_m = max(cand, key=lambda r: (r["profit_factor"] if np.isfinite(r.get("profit_factor", 0)) else 0, r["cagr"]))
    best_mp = Params(
        min_age=int(best_m["min_age"]),
        max_age=int(best_m["max_age"]),
        max_ext=float(best_m["max_ext"]),
        tp=MATCHED_TP,
        sl=MATCHED_SL,
        age_prefer="mature",
        label="chart_" + str(best_m["label"]),
    )
    sim_mb = simulate(frames, ticker_sector, sector_trend, best_mp)
    m_mb = _metrics(sim_mb, years)

    spy = _spy_bh(all_dates)

    trades_y = pd.DataFrame(sim_y["trades"])
    trades_m = pd.DataFrame(sim_mb["trades"])
    eq_y = pd.DataFrame(sim_y["equity"])
    eq_m = pd.DataFrame(sim_mb["equity"])

    attr_y = _trade_attribution(trades_y, "young")
    attr_m = _trade_attribution(trades_m, "mature_charted")
    eps_y = _underwater_episodes(eq_y, floor=-0.05)
    eps_m = _underwater_episodes(eq_m, floor=-0.05)
    deep_y = _map_trades_to_dd_episodes(eq_y, trades_y, floor=-0.10)
    deep_m = _map_trades_to_dd_episodes(eq_m, trades_m, floor=-0.10)

    # Artifacts
    trades_y.to_csv(OUT / "trades_young.csv", index=False)
    trades_m.to_csv(OUT / "trades_mature.csv", index=False)
    eq_y.to_csv(OUT / "equity_young.csv", index=False)
    eq_m.to_csv(OUT / "equity_mature.csv", index=False)
    pd.DataFrame(mature_grid).to_csv(OUT / "grid_mature.csv", index=False)
    eps_y.to_csv(OUT / "dd_episodes_young.csv", index=False)
    eps_m.to_csv(OUT / "dd_episodes_mature.csv", index=False)
    (OUT / "attribution.json").write_text(
        json.dumps({"young": attr_y, "mature": attr_m, "deep_young": deep_y, "deep_mature": deep_m}, indent=2, default=str),
        encoding="utf-8",
    )
    (OUT / "PSEUDOCODE.txt").write_text(_pseudocode(), encoding="utf-8")

    # Charts: overlay equity + DD
    if len(eq_y) and len(eq_m):
        fig, ax = plt.subplots(figsize=(10, 4.2))
        ax.plot(pd.to_datetime(eq_y["date"]), eq_y["equity"], label="Young %s" % young_p.label, color="#0969da", lw=1.3)
        ax.plot(pd.to_datetime(eq_m["date"]), eq_m["equity"], label="Mature %s" % best_mp.label, color="#1a7f37", lw=1.3)
        ax.axhline(CAPITAL, color="#57606a", ls="--", lw=0.8)
        if spy:
            # rough SPY line from first common date
            ax.set_title("Young vs mature trend rotation (matched TP/SL)")
        ax.set_ylabel("USD")
        ax.legend(loc="best", fontsize=8)
        ax.grid(True, alpha=0.25)
        fig.tight_layout()
        fig.savefig(OUT / "charts" / "equity_overlay.png", dpi=140)
        plt.close()

        ddy = _eq_dd(eq_y)
        ddm = _eq_dd(eq_m)
        fig, ax = plt.subplots(figsize=(10, 3.2))
        ax.fill_between(pd.to_datetime(ddy["date"]), ddy["dd"], 0, color="#0969da", alpha=0.35, label="Young DD")
        ax.plot(pd.to_datetime(ddm["date"]), ddm["dd"], color="#1a7f37", lw=1.2, label="Mature DD")
        ax.set_title("Drawdown overlay")
        ax.legend(loc="best", fontsize=8)
        ax.grid(True, alpha=0.25)
        fig.tight_layout()
        fig.savefig(OUT / "charts" / "drawdown_overlay.png", dpi=140)
        plt.close()

        # Exit-reason contribution bars (sum_ret)
        def _reason_bar(attr: Dict, title: str, fname: str, color: str) -> None:
            if attr.get("empty"):
                return
            df = pd.DataFrame(attr["by_reason"])
            if df.empty:
                return
            fig, ax = plt.subplots(figsize=(8, 3.5))
            ax.barh(df["exit_reason"], df["sum_ret"], color=color)
            ax.axvline(0, color="#57606a", lw=0.8)
            ax.set_xlabel("Sum of trade returns (unit notional)")
            ax.set_title(title)
            fig.tight_layout()
            fig.savefig(OUT / "charts" / fname, dpi=140)
            plt.close()

        _reason_bar(attr_y, "Young — P/L by exit reason", "young_exit_reason.png", "#0969da")
        _reason_bar(attr_m, "Mature — P/L by exit reason", "mature_exit_reason.png", "#1a7f37")

        # Sector losers
        def _sector_bar(attr: Dict, title: str, fname: str) -> None:
            if attr.get("empty"):
                return
            df = pd.DataFrame(attr["by_sector"]).sort_values("sum_ret").head(10)
            if df.empty:
                return
            fig, ax = plt.subplots(figsize=(8, 4))
            colors = ["#cf222e" if v < 0 else "#1a7f37" for v in df["sum_ret"]]
            ax.barh(df["sector"].astype(str), df["sum_ret"], color=colors)
            ax.axvline(0, color="#57606a", lw=0.8)
            ax.set_title(title)
            fig.tight_layout()
            fig.savefig(OUT / "charts" / fname, dpi=140)
            plt.close()

        _sector_bar(attr_y, "Young — sectors by sum return (worst 10)", "young_sectors.png")
        _sector_bar(attr_m, "Mature — sectors by sum return (worst 10)", "mature_sectors.png")

    # Narrative drawdown analysis
    def _fmt_attr(attr: Dict) -> List[str]:
        if attr.get("empty"):
            return ["(no trades)"]
        lines = [
            "avg age at entry %.1f (median %.1f); avg hold %.1f bars"
            % (attr["avg_age_entry"], attr["median_age_entry"], attr["avg_hold"]),
            "exit mix: TP %.0f%% · SL %.0f%% · trend_break %.0f%% · sector_break %.0f%%"
            % (100 * attr["tp_share"], 100 * attr["sl_share"], 100 * attr["trend_break_share"], 100 * attr["sector_break_share"]),
            "top-3 losing sectors share of negative sum_ret: %.0f%%" % (100 * attr["top3_neg_sector_share"]),
            "",
            "By exit reason (sum_ret ascending = most damaging):",
        ]
        for r in sorted(attr["by_reason"], key=lambda x: x["sum_ret"]):
            lines.append(
                "  - %s: n=%d mean=%.2f%% sum=%.2f worst=%.2f%%"
                % (r["exit_reason"], r["n"], 100 * r["mean_ret"], r["sum_ret"], 100 * r["worst"])
            )
        lines.append("")
        lines.append("Worst sectors:")
        for r in sorted(attr["by_sector"], key=lambda x: x["sum_ret"])[:6]:
            lines.append(
                "  - %s: n=%d mean=%.2f%% sum=%.2f"
                % (r["sector"], r["n"], 100 * r["mean_ret"], r["sum_ret"])
            )
        lines.append("")
        lines.append("Worst trades:")
        for r in attr["worst_trades"][:8]:
            lines.append(
                "  - %s %s→%s age=%s %s ret=%.1f%%"
                % (r["ticker"], r["entry_date"], r["exit_date"], r["trend_age_entry"], r["exit_reason"], 100 * r["ret"])
            )
        return lines

    def _fmt_deep(deep: List[Dict], name: str) -> List[str]:
        if not deep:
            return ["%s: no ≤−10%% DD episodes" % name]
        lines = ["%s deep DD episodes (≤−10%%):" % name]
        for d in deep[:6]:
            ep = d["episode"]
            lines.append(
                "  • %s→%s trough %s (%.1f%%) | %d overlapping trades sum_ret=%.2f"
                % (ep["start"], ep["end"], ep["trough_date"], 100 * ep["trough_dd"], d["n_trades"], d["sum_ret"])
            )
            for tr in d["trades"][:5]:
                lines.append(
                    "      %s %s %s age=%s %s %.1f%%"
                    % (tr["ticker"], tr["exit_date"], tr["sector"], tr["trend_age_entry"], tr["exit_reason"], 100 * tr["ret"])
                )
        return lines

    # Verdict on where DD comes from
    young_worse_mdd = m_y["mdd"] < m_mb["mdd"]  # more negative = worse
    dd_verdict = []
    if young_worse_mdd:
        dd_verdict.append(
            "Young book prints the deeper MDD (%.1f%% vs mature %.1f%%)."
            % (100 * m_y["mdd"], 100 * m_mb["mdd"])
        )
    else:
        dd_verdict.append(
            "Mature book prints the deeper MDD (%.1f%% vs young %.1f%%)."
            % (100 * m_mb["mdd"], 100 * m_y["mdd"])
        )
    # reason comparison
    def _reason_sum(attr: Dict, reason: str) -> float:
        if attr.get("empty"):
            return 0.0
        for r in attr["by_reason"]:
            if r["exit_reason"] == reason:
                return float(r["sum_ret"])
        return 0.0

    for reason in ("SL", "trend_break", "sector_break", "TP", "time_stop"):
        sy, sm = _reason_sum(attr_y, reason), _reason_sum(attr_m, reason)
        if sy < -0.05 or sm < -0.05:
            dd_verdict.append(
                "%s exits: young sum_ret=%.2f vs mature sum_ret=%.2f"
                % (reason, sy, sm)
            )
    if not attr_y.get("empty") and not attr_m.get("empty"):
        dd_verdict.append(
            "Young avg entry age %.0f bars vs mature %.0f — false starts vs late-trend exhaustion differ."
            % (attr_y["avg_age_entry"], attr_m["avg_age_entry"])
        )
        if attr_y["sl_share"] > attr_m["sl_share"] + 0.05:
            dd_verdict.append("Young takes SL more often (%.0f%% vs %.0f%%) — chop after early entry." % (100 * attr_y["sl_share"], 100 * attr_m["sl_share"]))
        if attr_m["trend_break_share"] > attr_y["trend_break_share"] + 0.05:
            dd_verdict.append(
                "Mature exits more on trend_break (%.0f%% vs %.0f%%) — giving back after the trend ages out."
                % (100 * attr_m["trend_break_share"], 100 * attr_y["trend_break_share"])
            )

    report = [
        "# Young vs mature trend rotation",
        "",
        "Research only. Matched TP=10% / SL=10%, same universe & sector TRENDING gate.",
        "",
        "## Head-to-head",
        "",
        "| Book | Age band | Prefer | Final | CAGR | MDD | Sharpe | Trades | WR | PF | Avg age |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        "| Young | %d–%d | young | $%.0f | %.1f%% | %.1f%% | %.2f | %d | %.0f%% | %.2f | %.0f |"
        % (
            young_p.min_age,
            young_p.max_age,
            m_y["final"],
            100 * m_y["cagr"],
            100 * m_y["mdd"],
            m_y["sharpe"],
            m_y["n_trades"],
            100 * m_y["win_rate"],
            m_y["profit_factor"] if np.isfinite(m_y["profit_factor"]) else 0,
            attr_y.get("avg_age_entry", 0) if not attr_y.get("empty") else 0,
        ),
        "| Mature (charted) | %d–%d | mature | $%.0f | %.1f%% | %.1f%% | %.2f | %d | %.0f%% | %.2f | %.0f |"
        % (
            best_mp.min_age,
            best_mp.max_age,
            m_mb["final"],
            100 * m_mb["cagr"],
            100 * m_mb["mdd"],
            m_mb["sharpe"],
            m_mb["n_trades"],
            100 * m_mb["win_rate"],
            m_mb["profit_factor"] if np.isfinite(m_mb["profit_factor"]) else 0,
            attr_m.get("avg_age_entry", 0) if not attr_m.get("empty") else 0,
        ),
        "| Mature primary 40–180 | 40–180 | mature | $%.0f | %.1f%% | %.1f%% | %.2f | %d | %.0f%% | %.2f | — |"
        % (
            m_m["final"],
            100 * m_m["cagr"],
            100 * m_m["mdd"],
            m_m["sharpe"],
            m_m["n_trades"],
            100 * m_m["win_rate"],
            m_m["profit_factor"] if np.isfinite(m_m["profit_factor"]) else 0,
        ),
    ]
    if spy:
        report.append("| SPY $5k B&H | — | — | $%.0f | %.1f%% | — | — | — | — | — | — |" % (spy["final"], 100 * spy["cagr"]))
    report += [
        "",
        "## Where the drawdown comes from",
        "",
    ]
    report += ["- " + x for x in dd_verdict]
    report += ["", "### Young attribution", ""]
    report += _fmt_attr(attr_y)
    report += ["", "### Mature attribution", ""]
    report += _fmt_attr(attr_m)
    report += ["", "### Deep underwater episodes", ""]
    report += _fmt_deep(deep_y, "Young")
    report += [""]
    report += _fmt_deep(deep_m, "Mature")
    report += [
        "",
        "## Mature age/ext grid (matched TP/SL)",
        "",
        "| Label | Final | CAGR | MDD | N | PF |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for r in sorted(mature_grid, key=lambda x: -x["cagr"]):
        report.append(
            "| %s | $%.0f | %.1f%% | %.1f%% | %d | %.2f |"
            % (
                r["label"],
                r["final"],
                100 * r["cagr"],
                100 * r["mdd"],
                r["n_trades"],
                r["profit_factor"] if np.isfinite(r["profit_factor"]) else 0,
            )
        )
    report += [
        "",
        "## Pseudocode",
        "",
        "See `PSEUDOCODE.txt` (also emailed).",
        "",
        "## Artifacts",
        "",
        "- trades_young.csv / trades_mature.csv / equity_*.csv / attribution.json",
        "- charts/equity_overlay.png, drawdown_overlay.png, *_exit_reason.png, *_sectors.png",
        "",
    ]
    (OUT / "report.md").write_text("\n".join(report), encoding="utf-8")
    (OUT / "README.md").write_text(
        "Driver: `python -m live.young_vs_mature_trend --email`\n\nSee report.md and PSEUDOCODE.txt.\n",
        encoding="utf-8",
    )

    findings = {
        "young": {**m_y, "params": asdict(young_p)},
        "mature_primary": {**m_m, "params": asdict(mature_p)},
        "mature_charted": {**m_mb, "params": asdict(best_mp)},
        "spy": spy,
        "dd_verdict": dd_verdict,
        "n_loaded": len(frames),
    }
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "findings": findings}, indent=2, default=str), encoding="utf-8")

    email_lines = [
        "Young vs mature trend rotation complete",
        "Hub: live/state/young_vs_mature_trend/",
        "",
        "Matched TP=10%% SL=10%%, same universe/sector gate.",
        "Young age 5–40 prefer-young: final $%.0f CAGR %.1f%% MDD %.1f%% n=%d"
        % (m_y["final"], 100 * m_y["cagr"], 100 * m_y["mdd"], m_y["n_trades"]),
        "Mature charted %s: final $%.0f CAGR %.1f%% MDD %.1f%% n=%d"
        % (best_mp.label, m_mb["final"], 100 * m_mb["cagr"], 100 * m_mb["mdd"], m_mb["n_trades"]),
        "",
        "Drawdown takeaways:",
    ]
    for v in dd_verdict:
        email_lines.append("  • " + v)
    if spy:
        email_lines.append("SPY $5k B&H: $%.0f CAGR %.1f%%" % (spy["final"], 100 * spy["cagr"]))
    email_lines += [
        "",
        "Pseudocode of the Python flow is attached / in PSEUDOCODE.txt.",
        "Report: report.md | charts/equity_overlay.png",
        "Research only — not promotion.",
    ]
    text = "\n".join(email_lines)
    (OUT / "EMAIL.txt").write_text(text, encoding="utf-8")
    return {"findings": findings, "text": text, "out": OUT, "pseudocode": _pseudocode()}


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
        run_class="pandas",
        variant_slug="young_vs_mature_trend",
        instrument="EQUITIES_MULTISECTOR",
        hub_path=str(OUT.relative_to(REPO)),
        notes="young vs mature trend rotation + DD attribution",
    )
    try:
        payload = run(quick=args.quick, refresh=args.refresh)
        complete_run(run_id, meta=payload["findings"])
        if email:
            atts = []
            for name in (
                "equity_overlay.png",
                "drawdown_overlay.png",
                "young_exit_reason.png",
                "mature_exit_reason.png",
                "young_sectors.png",
                "mature_sectors.png",
            ):
                p = OUT / "charts" / name
                if p.exists():
                    atts.append(p)
            # include pseudocode as body appendix (also file in hub)
            body = payload["text"] + "\n\n" + ("=" * 60) + "\n\n" + payload["pseudocode"]
            rid = send_email(
                subject="potions: young vs mature trend + DD attribution",
                body=body,
                to=args.to,
                attachments=atts or None,
            )
            _progress("email sent: %s" % rid)
        _progress("done")
    except Exception:
        err = traceback.format_exc()
        _progress(err)
        try:
            fail_run(run_id, notes=err[-1500:])
        except Exception:
            pass
        try:
            send_email(subject="potions: young vs mature trend FAILED", body=err[-4000:], to=args.to)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
