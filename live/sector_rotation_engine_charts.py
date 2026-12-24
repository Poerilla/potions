"""Charts + markdown report for the sector-rotation engine (part 2)."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Dict, List

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

LABELS = ["OVERHEATED", "TRENDING", "EARLY_TURN", "DEAD_BOTTOMING", "DEAD", "NEUTRAL"]
LABEL_COLORS = {
    "OVERHEATED": "#d1495b",
    "TRENDING": "#2a9d8f",
    "EARLY_TURN": "#e9c46a",
    "DEAD_BOTTOMING": "#9d4edd",
    "DEAD": "#6c757d",
    "NEUTRAL": "#dee2e6",
}


def _save(fig, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=120, bbox_inches="tight")
    plt.close(fig)
    return path


def make_charts(baskets, labels, masks, panels, comp, cyc, lead, cfg, charts_dir: Path) -> List[Path]:
    out: List[Path] = []
    inds = list(baskets.keys())

    # 1) basket indices rebased 100 (log) + shaded by label (uses cycle ribbon separately)
    fig, ax = plt.subplots(figsize=(13, 6.5))
    for ind in inds:
        idx = baskets[ind]["ew_index"].dropna()
        if idx.empty:
            continue
        ax.plot(idx.index, idx / idx.iloc[0] * 100.0, lw=1.2, label=ind)
    ax.set_yscale("log")
    ax.set_title("Basket equal-weight indices (rebased 100, log)")
    ax.set_ylabel("Index (log)")
    ax.legend(loc="upper left", fontsize=8, ncol=2)
    ax.grid(True, which="both", alpha=0.2)
    out.append(_save(fig, charts_dir / "01_basket_indices_log.png"))

    # 2) RS-rank heatmap (baskets x weeks, trailing 52w)
    rs = pd.DataFrame({ind: baskets[ind]["rs_rank"] for ind in inds})
    rsw = rs.resample(cfg["output"]["weekly_day"]).last().tail(52)
    fig, ax = plt.subplots(figsize=(13, 5))
    im = ax.imshow(rsw.T.to_numpy(), aspect="auto", cmap="RdYlGn_r", vmin=1, vmax=8)
    ax.set_yticks(range(len(inds))); ax.set_yticklabels(inds, fontsize=8)
    xt = np.linspace(0, len(rsw) - 1, min(13, len(rsw))).astype(int)
    ax.set_xticks(xt); ax.set_xticklabels([rsw.index[i].strftime("%Y-%m-%d") for i in xt], rotation=45, fontsize=7, ha="right")
    ax.set_title("Relative-strength rank (1=strongest) — trailing 52 weeks")
    fig.colorbar(im, ax=ax, fraction=0.025, pad=0.01)
    out.append(_save(fig, charts_dir / "02_rs_rank_heatmap.png"))

    # 3) breadth small multiples
    ncol = 2; nrow = math.ceil(len(inds) / ncol)
    fig, axes = plt.subplots(nrow, ncol, figsize=(13, 2.2 * nrow), sharex=True)
    axes = np.array(axes).reshape(-1)
    for i, ind in enumerate(inds):
        ax = axes[i]
        b = baskets[ind]
        ax.plot(b.index, b["breadth_sma150"], lw=0.9, color="#264653", label=">SMA150")
        ax.plot(b.index, b["breadth_st"], lw=0.8, color="#2a9d8f", alpha=0.8, label="ST up")
        ax.axhline(0.5, color="#aaa", ls=":", lw=0.7)
        ax.set_ylim(0, 1); ax.set_title(ind, fontsize=9)
        if i == 0:
            ax.legend(fontsize=6, loc="upper left")
    for j in range(len(inds), len(axes)):
        axes[j].axis("off")
    fig.suptitle("Breadth per basket (% members above SMA150 / supertrend up)", y=1.0)
    out.append(_save(fig, charts_dir / "03_breadth_small_multiples.png"))

    # 4) basket RSI vs distance-from-SMA150 scatter (quadrants) with last-4-week trail
    fig, ax = plt.subplots(figsize=(9, 7.5))
    for ind in inds:
        b = baskets[ind].dropna(subset=["basket_rsi", "median_dist_sma150"])
        if b.empty:
            continue
        tail = b.tail(20)  # ~4 weeks
        ax.plot(tail["basket_rsi"], 100 * tail["median_dist_sma150"], "-", lw=0.7, alpha=0.5, color="#888")
        last = tail.iloc[-1]
        lab = labels[ind].iloc[-1]
        ax.scatter(last["basket_rsi"], 100 * last["median_dist_sma150"], s=90,
                   color=LABEL_COLORS.get(lab, "#333"), edgecolor="k", zorder=5)
        ax.annotate(ind, (last["basket_rsi"], 100 * last["median_dist_sma150"]), fontsize=8,
                    xytext=(4, 4), textcoords="offset points")
    ax.axvline(cfg["classification"]["overheated_rsi"], color="#d1495b", ls="--", lw=0.8)
    ax.axvline(50, color="#aaa", ls=":", lw=0.7)
    ax.axhline(0, color="#aaa", ls=":", lw=0.7)
    ax.set_xlabel("Basket RSI14"); ax.set_ylabel("Median distance above SMA150 (%)")
    ax.set_title("Regime quadrants (last 4-week trail; dot colored by current label)")
    ax.grid(True, alpha=0.2)
    out.append(_save(fig, charts_dir / "04_rsi_vs_distance_quadrants.png"))

    # 5) per-industry member panels: normalized lines (leaders highlighted) + trend-score heatmap
    for ind in inds:
        cols = [c for c in masks[ind].columns if c in panels["close"].columns and masks[ind][c].any()]
        if not cols:
            continue
        fig, (axp, axh) = plt.subplots(2, 1, figsize=(13, 8), gridspec_kw={"height_ratios": [2, 1.4]})
        # normalized lines
        px = panels["close"][cols]
        last_scores = comp["trend_score"][cols].iloc[-1]
        leaders = list(last_scores.dropna().sort_values(ascending=False).head(3).index)
        for c in cols:
            s = px[c].dropna()
            if len(s) < 20:
                continue
            norm = s / s.iloc[0]
            if c in leaders:
                axp.plot(norm.index, norm, lw=1.6, label=c, zorder=5)
            else:
                axp.plot(norm.index, norm, lw=0.6, color="#ccc", alpha=0.6)
        axp.set_yscale("log"); axp.set_title("%s — members normalized (leaders highlighted)" % ind)
        axp.legend(fontsize=7, loc="upper left", ncol=2); axp.grid(True, which="both", alpha=0.2)
        # trend-score heatmap (weekly, members x time)
        ts = comp["trend_score"][cols].resample(cfg["output"]["weekly_day"]).last()
        ts = ts.loc[:, ts.notna().any()].tail(80)
        im = axh.imshow(ts.T.to_numpy(), aspect="auto", cmap="RdYlGn", vmin=0, vmax=100)
        axh.set_yticks(range(ts.shape[1])); axh.set_yticklabels(list(ts.columns), fontsize=6)
        xt = np.linspace(0, len(ts) - 1, min(10, len(ts))).astype(int)
        axh.set_xticks(xt); axh.set_xticklabels([ts.index[i].strftime("%y-%m") for i in xt], fontsize=6)
        axh.set_title("member trend-score (0-100), trailing")
        fig.colorbar(im, ax=axh, fraction=0.02, pad=0.01)
        out.append(_save(fig, charts_dir / ("05_panel_%s.png" % ind.replace("-", "_"))))

    # 6) cycle timeline ribbon per basket
    fig, ax = plt.subplots(figsize=(13, 5))
    for i, ind in enumerate(inds):
        lab = labels[ind]
        # draw colored segments
        vals = lab.to_numpy()
        dates = lab.index
        j = 0
        while j < len(vals):
            k = j
            while k + 1 < len(vals) and vals[k + 1] == vals[j]:
                k += 1
            ax.axhspan(0, 0, xmin=0, xmax=0)  # noop to keep ax
            ax.barh(i, (mdates.date2num(dates[k]) - mdates.date2num(dates[j]) + 1),
                    left=mdates.date2num(dates[j]), height=0.8,
                    color=LABEL_COLORS.get(vals[j], "#eee"))
            j = k + 1
    ax.set_yticks(range(len(inds))); ax.set_yticklabels(inds, fontsize=8)
    ax.xaxis_date(); ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    ax.set_title("Regime cycle ribbon per basket")
    handles = [plt.Rectangle((0, 0), 1, 1, color=LABEL_COLORS[L]) for L in LABELS]
    ax.legend(handles, LABELS, loc="upper center", bbox_to_anchor=(0.5, -0.08), ncol=6, fontsize=7)
    out.append(_save(fig, charts_dir / "06_cycle_ribbon.png"))

    # 7) lead-lag corr heatmap
    fig, ax = plt.subplots(figsize=(7.5, 6.5))
    im = ax.imshow(lead.astype(float).to_numpy(), cmap="coolwarm", vmin=-0.5, vmax=0.5)
    ax.set_xticks(range(len(inds))); ax.set_xticklabels(inds, rotation=45, ha="right", fontsize=7)
    ax.set_yticks(range(len(inds))); ax.set_yticklabels(inds, fontsize=7)
    ax.set_title("Lead-lag corr: row leads column by 1 week")
    fig.colorbar(im, ax=ax, fraction=0.045, pad=0.02)
    out.append(_save(fig, charts_dir / "07_leadlag_corr.png"))

    return out


def _tbl(df: pd.DataFrame, cols=None, n=None) -> str:
    if df is None or df.empty:
        return "_none_"
    d = df[cols] if cols else df
    if n:
        d = d.head(n)
    return d.to_string(index=False)


def build_report(
    baskets, labels, basket_weekly, transitions, em, hit, cyc, rot, contemp, lead,
    dchk, stab, oos, oos_verdict, dist_p90s, uni_present, failed, versions, cfg, run_date,
) -> str:
    inds = list(baskets.keys())
    # current snapshot table
    cur_rows = []
    for ind in inds:
        b = baskets[ind].iloc[-1]
        cur_rows.append({
            "industry": ind,
            "label": labels[ind].iloc[-1],
            "breadth_sma150": round(float(b["breadth_sma150"]), 2) if np.isfinite(b["breadth_sma150"]) else None,
            "breadth_st": round(float(b["breadth_st"]), 2) if np.isfinite(b["breadth_st"]) else None,
            "basket_rsi": round(float(b["basket_rsi"]), 1) if np.isfinite(b["basket_rsi"]) else None,
            "rs_rank": int(b["rs_rank"]) if np.isfinite(b["rs_rank"]) else None,
            "median_score": round(float(b["median_trend_score"]), 1) if np.isfinite(b["median_trend_score"]) else None,
            "med_bottom": round(float(b["median_bottom_score"]), 2) if np.isfinite(b["median_bottom_score"]) else None,
        })
    cur = pd.DataFrame(cur_rows).sort_values("rs_rank", na_position="last")

    trending = cur[cur["label"] == "TRENDING"]["industry"].tolist()
    overheated = cur[cur["label"] == "OVERHEATED"]["industry"].tolist()
    deadish = cur[cur["label"].isin(["DEAD", "DEAD_BOTTOMING"])]["industry"].tolist()
    earlyt = cur[cur["label"] == "EARLY_TURN"]["industry"].tolist()

    # label changes in the most recent week
    recent = transitions.copy()
    if not recent.empty:
        recent["date"] = pd.to_datetime(recent["date"])
        last_dt = recent["date"].max()
        recent = recent[recent["date"] >= last_dt - pd.Timedelta(days=10)]

    L = [
        "# Sector-rotation engine — weekly regime map (run_date %s)" % run_date,
        "",
        "Hub: `live/state/sector_rotation_engine/`  —  **research only, no promotion / no live execution.**",
        "",
        "8 industry baskets built from a liquidity-selected, survivorship-safe universe "
        "(%d candidates loaded; quarterly top-%d by 60d median $-volume). Every feature uses "
        "data through the close of the bar only; membership is point-in-time." % (len(uni_present), cfg["selection"]["n_per_basket"]),
        "",
        "## Weekly 5-line summary",
        "",
        "- **Trending now:** %s" % (", ".join(trending) or "none"),
        "- **Overheated (late/narrow risk):** %s" % (", ".join(overheated) or "none"),
        "- **Early-turn (bases forming):** %s" % (", ".join(earlyt) or "none"),
        "- **Dead / dead-bottoming:** %s" % (", ".join(deadish) or "none"),
        "- **Label changes last ~week:** %s" % (
            "; ".join("%s %s→%s" % (r.industry, r.from_label, r.to_label) for r in recent.itertuples()) if not recent.empty else "none"),
        "",
        "## Current basket snapshot (sorted by RS rank)",
        "",
        _tbl(cur),
        "",
        "## Top-3 / overheated / dead lists",
        "",
        "- Top-3 trending (by RS rank): %s" % (", ".join(cur[cur["label"] == "TRENDING"].head(3)["industry"]) or "none"),
        "- Overheated: %s" % (", ".join(overheated) or "none"),
        "- Dead / bottoming: %s" % (", ".join(deadish) or "none"),
        "",
        "## STEP 4 — early movers (lead time & hit-rate)",
        "",
        "First members to flip trend-up *before* basket breadth crossed 50%, and how often the "
        "first-3 flippers were followed by basket TRENDING within 30/60 days:",
        "",
        _tbl(hit),
        "",
        "Most recent early-mover signals:",
        "",
        _tbl(em.sort_values("basket_flip_date").tail(12) if not em.empty else em),
        "",
        "## STEP 5 — cycles & rotation",
        "",
        "Rotation order each year (first basket to TRENDING / first to annual price peak):",
        "",
        _tbl(rot.tail(10)),
        "",
        "Lead-lag (row leads column by 1 week, weekly-return corr) — strongest leaders:",
        "",
        _leaders_text(lead),
        "",
        "Per-basket time-in-label and return-in-label are in `cycles.csv`.",
        "",
        "## VALIDATION GATES",
        "",
        "**No look-ahead:** all indicators use trailing windows / shift(+k) only; quarterly "
        "membership built from data ≤ selection date. Indicator versions logged below.",
        "",
        "**Survivorship:** delisted names kept in the candidate pool and in history "
        "(e.g. SIVB, FRC, SBNY-class, PXD, MRO, SGEN, ATVI, CNSL); they drop out of baskets only "
        "when their tape ends, never removed retroactively. Failed/absent tickers this run: %s." % (", ".join(failed) or "none"),
        "",
        "**Data checks (missing bars / stale runs / split jumps):** see `data_checks.csv`. "
        "Worst offenders:",
        "",
        _tbl(dchk.sort_values("stale_runs", ascending=False).head(8)),
        "",
        "**Label stability (flip-rate gate < %.0f%%/week):**" % (100 * cfg["validation"]["max_flip_rate"]),
        "",
        _tbl(stab),
        "",
        "**Out-of-sample label test:** thresholds (per-basket distance P90) chosen on the first "
        "%.0f%% of history; forward returns by label measured on the last %.0f%%, vs an equal-weight "
        "all-universe benchmark (`oos_forward_returns.csv`)." % (100 * cfg["validation"]["oos_train_frac"], 100 * (1 - cfg["validation"]["oos_train_frac"])),
        "",
        "```",
        oos_verdict or "(insufficient OOS samples)",
        "```",
        "",
        "## Indicator versions",
        "",
        "```json",
        _json(versions),
        "```",
        "",
        "## Artifacts",
        "",
        "- basket_weekly.csv, member_weekly.csv, transitions.csv (append-only, keyed by run_date)",
        "- membership_snapshots.csv, cycles.csv, rotation_sequence.csv, early_movers.csv, early_mover_hitrate.csv",
        "- basket_corr_contemporaneous.csv, basket_corr_leadlag_1w.csv",
        "- data_checks.csv, label_stability.csv, oos_forward_returns.csv",
        "- charts/01..07 + per-industry panels (05_panel_*.png)",
        "",
        "## Stance",
        "",
        "- Diagnostic regime map, **not** a trading signal or StrategyPlugin. The OOS section states "
        "plainly whether OVERHEATED/DEAD labels actually separate forward returns.",
        "- Research only. No promotion, no live execution.",
        "",
    ]
    return "\n".join(L) + "\n"


def _leaders_text(lead: pd.DataFrame) -> str:
    try:
        ld = lead.astype(float)
    except Exception:
        return "_n/a_"
    pairs = []
    for a in ld.index:
        for b in ld.columns:
            if a == b:
                continue
            v = ld.loc[a, b]
            if np.isfinite(v):
                pairs.append((v, a, b))
    pairs.sort(reverse=True)
    return "\n".join("- %s leads %s (corr %+.2f)" % (a, b, v) for v, a, b in pairs[:6]) or "_n/a_"


def _json(d: Dict) -> str:
    import json
    return json.dumps(d, indent=2)
