"""Weekly-candle ST + P75 + yearly-OR charts (4 calendar years per PNG).

For each futures symbol (MNQ, NQ, YM, MYM, ES, MES) and equities in
``EXTRA_DAILY_FILES`` (e.g. MRNA):
  - Resample daily → weekly (W-FRI)
  - SuperTrend ATR(14)x3 + causal expanding P75 over-extension on weekly bars
  - Shade each P75 weekly candle [low, high] until the next P75 candle
  - Shade each completed Jan–Mar yearly OR [low, high] from OR lock (end of Mar)
    until the next year's OR locks (OR→OR span)
  - One chart = 4 calendar years (trailing windows from history end)

Also regenerates daily 1y charts with a shared yearly-OR band (via
``daily_st_deviation_study`` helpers) under the same hub.

  python3 -m live.weekly_st_p75_or_charts --email
  python3 -m live.weekly_st_p75_or_charts --symbols MRNA --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .build_nq_1m_10am_open_sample_charts import plot_candles
from .build_ym_1m_atr_supertrend_sample import compute_supertrend
from .daily_st_deviation_study import (
    DAILY_FILES,
    FIVE_YR,
    SYMBOLS,
    analyze_excursions,
    compute_p75_ranges,
    load_daily_with_st,
)
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
DEFAULT_HUB = REPO / "live" / "state" / "weekly_st_p75_or_charts"
OUT = DEFAULT_HUB
WEEKLY_CHARTS = OUT / "weekly"
DAILY_CHARTS = OUT / "daily"
PNG_BATCH_BYTES = 18 * 1024 * 1024
PNG_MAX_PER_EMAIL = 8
YEARS_PER_WEEKLY = 4

# Equities / extras (same OHLC schema as futures daily CSVs)
EXTRA_DAILY_FILES = {
    "MRNA": REPO / "mrna" / "mrna_daily.csv",
}


def _set_hub(hub: Path) -> None:
    global OUT, WEEKLY_CHARTS, DAILY_CHARTS
    OUT = hub
    WEEKLY_CHARTS = OUT / "weekly"
    DAILY_CHARTS = OUT / "daily"


def _ensure_daily_path(symbol: str) -> None:
    """Register equity/extra daily CSVs into DAILY_FILES for load_daily_with_st."""
    if symbol in DAILY_FILES:
        return
    path = EXTRA_DAILY_FILES.get(symbol)
    if path is None or not path.exists():
        raise FileNotFoundError(
            f"No daily CSV for {symbol}. Expected futures in DAILY_FILES or "
            f"EXTRA_DAILY_FILES path {EXTRA_DAILY_FILES.get(symbol)}"
        )
    DAILY_FILES[symbol] = path


def _fmt_px(x: float) -> str:
    """Compact price label (futures ints vs equity decimals)."""
    ax = abs(float(x))
    if ax >= 1000:
        return f"{x:.0f}"
    if ax >= 100:
        return f"{x:.1f}"
    return f"{x:.2f}"


def _progress(msg: str) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    line = msg.rstrip() + "\n"
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(line)
    print(line, end="", flush=True)


def _pack_png_batches(paths: Sequence[Path]) -> List[List[Path]]:
    batches: List[List[Path]] = []
    cur: List[Path] = []
    cur_bytes = 0
    for p in paths:
        if not p.exists() or not p.is_file():
            continue
        sz = p.stat().st_size
        if sz > 8 * 1024 * 1024:
            continue
        overflow = cur and (len(cur) >= PNG_MAX_PER_EMAIL or cur_bytes + sz > PNG_BATCH_BYTES)
        if overflow:
            batches.append(cur)
            cur = []
            cur_bytes = 0
        cur.append(p)
        cur_bytes += sz
    if cur:
        batches.append(cur)
    return batches


def resample_weekly(daily: pd.DataFrame) -> pd.DataFrame:
    work = daily.copy()
    if not isinstance(work.index, pd.DatetimeIndex):
        raise ValueError("daily frame must be DatetimeIndex")
    agg = (
        work.resample("W-FRI")
        .agg(
            {
                "open": "first",
                "high": "max",
                "low": "min",
                "close": "last",
                "volume": "sum",
            }
        )
        .dropna(subset=["open", "high", "low", "close"])
    )
    return agg


def load_weekly_with_st(symbol: str, atr_len: int = 14, mult: float = 3.0) -> pd.DataFrame:
    daily = load_daily_with_st(symbol, atr_len=atr_len, mult=mult)
    # Drop ST cols before resample; recompute on weekly
    base = daily[["open", "high", "low", "close", "volume"]].copy()
    w = resample_weekly(base)
    st = compute_supertrend(w.copy(), atr_len=atr_len, multiplier=mult)
    w["supertrend"] = st["supertrend"].values
    w["st_trend"] = st["supertrend_trend"].values
    prev_c = w["close"].shift(1)
    tr = pd.concat(
        [w["high"] - w["low"], (w["high"] - prev_c).abs(), (w["low"] - prev_c).abs()],
        axis=1,
    ).max(axis=1)
    w["atr"] = tr.ewm(alpha=1.0 / atr_len, adjust=False).mean()
    bull = w["st_trend"] == 1
    w["dev_pts"] = np.where(bull, w["close"] - w["supertrend"], w["supertrend"] - w["close"])
    w["dev_pct"] = 100.0 * w["dev_pts"] / w["close"]
    w["dev_atr"] = w["dev_pts"] / w["atr"].replace(0, np.nan)
    return w


def yearly_or_levels(daily: pd.DataFrame) -> Dict[int, dict]:
    """Jan–Mar opening range per calendar year (complete Jan+Mar required)."""
    out: Dict[int, dict] = {}
    d = daily.copy()
    d["year"] = d.index.year
    d["month"] = d.index.month
    for year, g in d.groupby("year"):
        opening = g[g["month"].isin((1, 2, 3))]
        if opening.empty:
            continue
        months = set(int(m) for m in opening["month"].unique())
        if 1 not in months or 3 not in months:
            continue
        rh = float(opening["high"].max())
        rl = float(opening["low"].min())
        if not np.isfinite(rh) or not np.isfinite(rl) or rh <= rl:
            continue
        lock_ts = opening.index[-1]  # last Jan–Mar session
        out[int(year)] = {
            "yor_high": rh,
            "yor_low": rl,
            "or_start": opening.index[0],
            "or_end": lock_ts,
            "range": rh - rl,
        }
    return out


def apply_or_to_or_spans(index: pd.DatetimeIndex, or_levels: Dict[int, dict]) -> pd.DataFrame:
    """Project each year's OR [lo,hi] from OR lock until the next year's OR lock."""
    years = sorted(or_levels)
    hi = np.full(len(index), np.nan)
    lo = np.full(len(index), np.nan)
    side_year = np.full(len(index), np.nan)
    for i, yr in enumerate(years):
        lvl = or_levels[yr]
        start = lvl["or_end"]
        end = or_levels[years[i + 1]]["or_end"] if i + 1 < len(years) else index[-1]
        mask = (index >= start) & (index <= end)
        hi[mask] = lvl["yor_high"]
        lo[mask] = lvl["yor_low"]
        side_year[mask] = yr
    return pd.DataFrame({"or_hi": hi, "or_lo": lo, "or_year": side_year}, index=index)


def year_windows(years: Sequence[int], size: int = YEARS_PER_WEEKLY) -> List[Tuple[int, int]]:
    ys = sorted(int(y) for y in years)
    if not ys:
        return []
    windows: List[Tuple[int, int]] = []
    i = len(ys)
    while i > 0:
        start = max(0, i - size)
        chunk = ys[start:i]
        if len(chunk) >= 2:
            windows.append((chunk[0], chunk[-1]))
        elif len(chunk) == 1 and not windows:
            # single trailing year only if nothing else
            windows.append((chunk[0], chunk[0]))
        i = start
        if start == 0:
            break
    return list(reversed(windows))


def plot_weekly_window(
    symbol: str,
    y0: int,
    y1: int,
    wdf: pd.DataFrame,
    out_png: Path,
) -> None:
    fig, (ax, vol_ax) = plt.subplots(
        2,
        1,
        figsize=(18, 8.5),
        sharex=True,
        gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04},
    )

    # OR→OR spans (blue)
    or_ok = wdf["or_hi"].notna() & wdf["or_lo"].notna()
    if or_ok.any():
        ax.fill_between(
            wdf.index,
            wdf["or_lo"].where(or_ok),
            wdf["or_hi"].where(or_ok),
            step="post",
            color="#42a5f5",
            alpha=0.18,
            zorder=1,
            label="Yearly OR → next OR",
        )
        ax.step(wdf.index, wdf["or_hi"].where(or_ok), where="post", color="#1565c0", ls="--", lw=1.0, alpha=0.85, zorder=2)
        ax.step(wdf.index, wdf["or_lo"].where(or_ok), where="post", color="#1565c0", ls="--", lw=1.0, alpha=0.85, zorder=2)

    # P75→P75 spans (amber / green-red by side)
    bull_rng = wdf["p75_side"] == 1
    bear_rng = wdf["p75_side"] == -1
    if bull_rng.any():
        ax.fill_between(
            wdf.index,
            wdf["p75_lo"].where(bull_rng),
            wdf["p75_hi"].where(bull_rng),
            step="post",
            color="#f5b041",
            alpha=0.22,
            zorder=1,
            label="P75 weekly → next P75 (bull)",
        )
        ax.step(wdf.index, wdf["p75_hi"].where(bull_rng), where="post", color="#d35400", ls=":", lw=0.95, alpha=0.8, zorder=2)
        ax.step(wdf.index, wdf["p75_lo"].where(bull_rng), where="post", color="#d35400", ls=":", lw=0.95, alpha=0.8, zorder=2)
    if bear_rng.any():
        ax.fill_between(
            wdf.index,
            wdf["p75_lo"].where(bear_rng),
            wdf["p75_hi"].where(bear_rng),
            step="post",
            color="#e74c3c",
            alpha=0.16,
            zorder=1,
            label="P75 weekly → next P75 (bear)",
        )
        ax.step(wdf.index, wdf["p75_hi"].where(bear_rng), where="post", color="#c0392b", ls=":", lw=0.95, alpha=0.8, zorder=2)
        ax.step(wdf.index, wdf["p75_lo"].where(bear_rng), where="post", color="#c0392b", ls=":", lw=0.95, alpha=0.8, zorder=2)

    plot_candles(ax, wdf, width_days=3.2)

    bull = wdf["supertrend"].where(wdf["st_trend"] == 1)
    bear = wdf["supertrend"].where(wdf["st_trend"] == -1)
    ax.step(wdf.index, bull, where="post", color="#009c5b", linewidth=1.35, label="Weekly ST ATR(14)x3 bull", zorder=5)
    ax.step(wdf.index, bear, where="post", color="#d62728", linewidth=1.35, label="Weekly ST ATR(14)x3 bear", zorder=5)

    trigs = wdf[wdf["is_p75"]]
    if len(trigs):
        ax.scatter(
            trigs.index,
            np.where(trigs["st_trend"] == 1, trigs["high"], trigs["low"]),
            marker="D",
            s=48,
            color="#7b3fb2",
            edgecolors="white",
            lw=0.5,
            zorder=9,
            label=f"P75 weekly trigger ({len(trigs)})",
        )

    # Year separators
    for yr in range(y0, y1 + 1):
        ts = pd.Timestamp(year=yr, month=1, day=1)
        if wdf.index[0] <= ts <= wdf.index[-1]:
            ax.axvline(ts, color="#999999", lw=0.8, ls=":", alpha=0.55)
            vol_ax.axvline(ts, color="#999999", lw=0.8, ls=":", alpha=0.55)

    n_or = int(wdf["or_year"].dropna().nunique()) if "or_year" in wdf.columns else 0
    ax.set_title(
        f"{symbol} Weekly Candles + ST + P75→P75 & Yearly OR→OR — {y0}–{y1} "
        f"({len(wdf)} weeks, {int(wdf['is_p75'].sum())} P75, {n_or} OR spans)",
        fontsize=12,
        weight="bold",
    )
    ax.set_ylabel(symbol)
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    ax.legend(loc="upper left", fontsize=8, ncol=2)

    if "volume" in wdf.columns:
        colors = np.where(wdf["close"] >= wdf["open"], "#168a5a", "#c43d3d")
        vol_ax.bar(wdf.index, wdf["volume"], color=colors, alpha=0.45, width=4.0)
    vol_ax.set_ylabel("Vol")
    vol_ax.grid(True, axis="y", color="#e6e6e6", linewidth=0.5)
    vol_ax.xaxis.set_major_locator(mdates.MonthLocator(interval=3))
    vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %Y"))
    for label in vol_ax.get_xticklabels():
        label.set_rotation(90)
        label.set_fontsize(7)

    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=135, bbox_inches="tight")
    plt.close(fig)


def plot_daily_year_with_or(
    symbol: str,
    year: int,
    df_year: pd.DataFrame,
    or_lvl: dict | None,
    avg_peak_atr: float,
    p75_peak_atr: float,
    avg_peak_pct: float,
    out_png: Path,
) -> None:
    fig, (ax, ind_ax) = plt.subplots(
        2,
        1,
        figsize=(18, 8.5),
        sharex=True,
        gridspec_kw={"height_ratios": [3.5, 1.3], "hspace": 0.06},
    )

    # Shared yearly OR band
    if or_lvl is not None:
        ax.axhspan(
            or_lvl["yor_low"],
            or_lvl["yor_high"],
            color="#90caf9",
            alpha=0.16,
            zorder=0,
            label=f"Yearly OR {_fmt_px(or_lvl['yor_low'])}–{_fmt_px(or_lvl['yor_high'])}",
        )
        ax.axvspan(
            or_lvl["or_start"],
            or_lvl["or_end"],
            color="#90caf9",
            alpha=0.12,
            zorder=0,
            label="Jan–Mar OR window",
        )
        ax.axhline(or_lvl["yor_high"], color="#1565c0", lw=1.15, alpha=0.85)
        ax.axhline(or_lvl["yor_low"], color="#1565c0", lw=1.15, alpha=0.85)
        apr = pd.Timestamp(year=int(year), month=4, day=1)
        if df_year.index[0] <= apr <= df_year.index[-1]:
            ax.axvline(apr, color="#333333", linestyle="--", linewidth=0.9, alpha=0.55, label="Apr (OR locked)")

    bull_rng = df_year["p75_side"] == 1
    bear_rng = df_year["p75_side"] == -1
    if bull_rng.any():
        ax.fill_between(
            df_year.index,
            df_year["p75_lo"].where(bull_rng),
            df_year["p75_hi"].where(bull_rng),
            step="post",
            color="#009c5b",
            alpha=0.14,
            label="P75 over-ext range (bull)",
            zorder=1,
        )
        ax.step(df_year.index, df_year["p75_hi"].where(bull_rng), where="post", color="#009c5b", ls="--", lw=0.9, alpha=0.75, zorder=2)
        ax.step(df_year.index, df_year["p75_lo"].where(bull_rng), where="post", color="#009c5b", ls="--", lw=0.9, alpha=0.75, zorder=2)
    if bear_rng.any():
        ax.fill_between(
            df_year.index,
            df_year["p75_lo"].where(bear_rng),
            df_year["p75_hi"].where(bear_rng),
            step="post",
            color="#d62728",
            alpha=0.14,
            label="P75 over-ext range (bear)",
            zorder=1,
        )
        ax.step(df_year.index, df_year["p75_hi"].where(bear_rng), where="post", color="#d62728", ls="--", lw=0.9, alpha=0.75, zorder=2)
        ax.step(df_year.index, df_year["p75_lo"].where(bear_rng), where="post", color="#d62728", ls="--", lw=0.9, alpha=0.75, zorder=2)

    plot_candles(ax, df_year, width_days=0.62)
    bull = df_year["supertrend"].where(df_year["st_trend"] == 1)
    bear = df_year["supertrend"].where(df_year["st_trend"] == -1)
    ax.step(df_year.index, bull, where="post", color="#009c5b", linewidth=1.4, label="Daily ST ATR(14)x3 bull")
    ax.step(df_year.index, bear, where="post", color="#d62728", linewidth=1.4, label="Daily ST ATR(14)x3 bear")

    trigs = df_year[df_year["is_p75"]]
    if len(trigs):
        ax.scatter(
            trigs.index,
            np.where(trigs["st_trend"] == 1, trigs["high"], trigs["low"]),
            marker="D",
            s=42,
            color="#7b3fb2",
            edgecolors="white",
            lw=0.5,
            zorder=9,
            label=f">P75 trigger ({len(trigs)})",
        )

    or_txt = ""
    if or_lvl is not None:
        or_txt = f" | YOR {_fmt_px(or_lvl['yor_low'])}–{_fmt_px(or_lvl['yor_high'])}"
    ax.set_title(
        f"{symbol} Daily + ST + P75 ranges + Yearly OR — {year} ({len(df_year)} sessions{or_txt})",
        fontsize=12,
        weight="bold",
    )
    ax.set_ylabel(symbol)
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    ax.legend(loc="upper left", fontsize=8, ncol=2)

    bar_colors = np.where(df_year["st_trend"] == 1, "#168a5a", "#c43d3d")
    ind_ax.bar(df_year.index, df_year["dev_atr"], width=0.68, color=bar_colors, alpha=0.55, label="Distance from ST (ATR)")
    ind_ax.axhline(avg_peak_atr, color="#0057b8", ls="--", lw=1.1, label=f"5y avg peak ({avg_peak_atr:.2f} ATR / {avg_peak_pct:.1f}%)")
    ind_ax.axhline(p75_peak_atr, color="#7b3fb2", ls=":", lw=1.0, label=f"5y P75 peak ({p75_peak_atr:.2f} ATR)")
    ind_ax.axhline(0.0, color="#333333", lw=0.7)
    ind_ax.set_ylabel("Dev (ATR)")
    ind_ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    ind_ax.legend(loc="upper left", fontsize=8)
    ax2 = ind_ax.twinx()
    ax2.plot(df_year.index, df_year["dev_pct"], color="#222222", lw=0.9, alpha=0.65)
    ax2.set_ylabel("Dev (%)")
    ind_ax.xaxis.set_major_locator(mdates.MonthLocator())
    ind_ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %Y"))
    for lbl in ind_ax.get_xticklabels():
        lbl.set_rotation(45)
        lbl.set_fontsize(8)

    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=135, bbox_inches="tight")
    plt.close(fig)


def build_symbol(symbol: str) -> dict:
    daily = load_daily_with_st(symbol)
    or_levels = yearly_or_levels(daily)

    # --- Weekly charts ---
    weekly = load_weekly_with_st(symbol)
    # P75 threshold from weekly legs over FIVE_YR (fallback: all available)
    exc = analyze_excursions(weekly, years=FIVE_YR)
    if exc.empty:
        all_yrs = sorted(int(y) for y in weekly.index.year.unique())
        exc = analyze_excursions(weekly, years=all_yrs)
    p75_peak_atr = float(exc["max_dev_atr"].quantile(0.75)) if len(exc) else 0.0
    avg_peak_atr = float(exc["max_dev_atr"].mean()) if len(exc) else 0.0
    avg_peak_pct = float(exc["max_dev_pct"].mean()) if len(exc) else 0.0
    weekly, _sig = compute_p75_ranges(weekly, p75_peak_atr)

    or_span = apply_or_to_or_spans(weekly.index, or_levels)
    weekly = weekly.join(or_span)

    years = sorted(int(y) for y in weekly.index.year.unique())
    windows = year_windows(years, YEARS_PER_WEEKLY)
    w_dir = WEEKLY_CHARTS / symbol.lower()
    w_dir.mkdir(parents=True, exist_ok=True)
    weekly_pngs: List[Path] = []
    weekly_rows = []
    for y0, y1 in windows:
        wdf = weekly[(weekly.index.year >= y0) & (weekly.index.year <= y1)].dropna(subset=["supertrend"])
        if len(wdf) < 20:
            continue
        fname = f"{symbol.lower()}_weekly_st_p75_or_{y0}_{y1}.png"
        out_png = w_dir / fname
        plot_weekly_window(symbol, y0, y1, wdf, out_png)
        weekly_pngs.append(out_png)
        weekly_rows.append(
            {
                "symbol": symbol,
                "y0": y0,
                "y1": y1,
                "weeks": len(wdf),
                "p75_triggers": int(wdf["is_p75"].sum()),
                "or_spans": int(wdf["or_year"].dropna().nunique()),
                "chart": f"weekly/{symbol.lower()}/{fname}",
            }
        )
        _progress(f"weekly {symbol} {y0}-{y1} → {out_png.name}")

    # --- Daily charts (1y) with shared yearly OR ---
    d_exc = analyze_excursions(daily, years=FIVE_YR)
    if d_exc.empty:
        d_exc = analyze_excursions(daily, years=sorted(int(y) for y in daily.index.year.unique()))
    d_p75 = float(d_exc["max_dev_atr"].quantile(0.75)) if len(d_exc) else 0.0
    d_avg = float(d_exc["max_dev_atr"].mean()) if len(d_exc) else 0.0
    d_avg_pct = float(d_exc["max_dev_pct"].mean()) if len(d_exc) else 0.0
    daily_p75, _ = compute_p75_ranges(daily, d_p75)

    d_dir = DAILY_CHARTS / symbol.lower()
    d_dir.mkdir(parents=True, exist_ok=True)
    daily_pngs: List[Path] = []
    daily_rows = []
    for yr in sorted(int(y) for y in daily_p75.index.year.unique()):
        dfy = daily_p75[daily_p75.index.year == yr].dropna(subset=["supertrend"])
        if dfy.empty:
            continue
        fname = f"{symbol.lower()}_daily_st_p75_yor_{yr}.png"
        out_png = d_dir / fname
        plot_daily_year_with_or(symbol, yr, dfy, or_levels.get(yr), d_avg, d_p75, d_avg_pct, out_png)
        daily_pngs.append(out_png)
        daily_rows.append(
            {
                "symbol": symbol,
                "year": yr,
                "sessions": len(dfy),
                "p75_triggers": int(dfy["is_p75"].sum()),
                "has_yor": yr in or_levels,
                "chart": f"daily/{symbol.lower()}/{fname}",
            }
        )
        _progress(f"daily {symbol} {yr} → {out_png.name}")

    return {
        "symbol": symbol,
        "weekly_pngs": weekly_pngs,
        "daily_pngs": daily_pngs,
        "weekly_rows": weekly_rows,
        "daily_rows": daily_rows,
        "weekly_p75_atr": p75_peak_atr,
        "daily_p75_atr": d_p75,
    }


def write_index(results: List[dict]) -> None:
    lines = [
        "# Weekly ST + P75→P75 + Yearly OR→OR Charts",
        "",
        "Weekly candles, 4 calendar years per chart. Blue = yearly Jan–Mar OR high/low projected until the next year's OR locks. Amber/red = weekly P75 over-extension candle [low, high] projected until the next P75 weekly candle.",
        "",
        "## Weekly (4y / chart)",
        "",
        "| Symbol | Window | Weeks | P75 | OR spans | Chart |",
        "|---|---|---:|---:|---:|---|",
    ]
    for res in results:
        for r in res["weekly_rows"]:
            lines.append(
                f"| {r['symbol']} | {r['y0']}–{r['y1']} | {r['weeks']} | {r['p75_triggers']} | {r['or_spans']} | [{r['chart']}]({r['chart']}) |"
            )
    lines += [
        "",
        "## Daily (1y / chart, shared yearly OR band)",
        "",
        "| Symbol | Year | Sessions | P75 | Has YOR | Chart |",
        "|---|---:|---:|---:|---|---|",
    ]
    for res in results:
        for r in res["daily_rows"]:
            lines.append(
                f"| {r['symbol']} | {r['year']} | {r['sessions']} | {r['p75_triggers']} | {r['has_yor']} | [{r['chart']}]({r['chart']}) |"
            )
    (OUT / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    pd.DataFrame([r for res in results for r in res["weekly_rows"]]).to_csv(OUT / "weekly_manifest.csv", index=False)
    pd.DataFrame([r for res in results for r in res["daily_rows"]]).to_csv(OUT / "daily_manifest.csv", index=False)


def _email_pngs(label: str, pngs: Sequence[Path], hub_note: str) -> int:
    batches = _pack_png_batches(pngs)
    sent = 0
    for i, batch in enumerate(batches, start=1):
        names = ", ".join(p.stem for p in batch[:4])
        if len(batch) > 4:
            names += f" … (+{len(batch) - 4})"
        subject = f"potions: {label} {i}/{len(batches)} (no zip, {len(batch)} PNGs)"
        body = "\n".join(
            [
                f"{label} — PNG attachments only (no zip).",
                hub_note,
                f"Batch {i}/{len(batches)}: {names}",
                f"Hub: {OUT}",
            ]
        )
        rid = send_email(subject=subject, body=body, attachments=[str(p) for p in batch])
        _progress(f"emailed {label} batch {i}/{len(batches)} ({len(batch)} pngs) → {rid}")
        sent += len(batch)
    return sent


def run(symbols: Sequence[str]) -> dict:
    OUT.mkdir(parents=True, exist_ok=True)
    WEEKLY_CHARTS.mkdir(parents=True, exist_ok=True)
    DAILY_CHARTS.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    results = []
    for sym in symbols:
        try:
            _ensure_daily_path(sym)
        except FileNotFoundError as exc:
            _progress(f"skip unknown {sym}: {exc}")
            continue
        _progress(f"=== {sym} ===")
        results.append(build_symbol(sym))

    write_index(results)
    n_w = sum(len(r["weekly_pngs"]) for r in results)
    n_d = sum(len(r["daily_pngs"]) for r in results)
    body = (
        f"Weekly ST/P75/OR charts ({YEARS_PER_WEEKLY}y/chart) + daily ST/P75 + yearly OR (1y/chart)\n"
        f"Symbols: {', '.join(symbols)}\n"
        f"Weekly charts: {n_w}\n"
        f"Daily charts: {n_d}\n"
        f"Hub: {OUT}\n"
        "Stance: visual only — no trades / no promote gate.\n"
    )
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps({"ok": True, "n_weekly": n_w, "n_daily": n_d, "symbols": list(symbols)}, indent=2),
        encoding="utf-8",
    )
    return {"results": results, "body": body, "n_weekly": n_w, "n_daily": n_d}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument(
        "--symbols",
        default=",".join(SYMBOLS),
        help="Comma-separated symbols (default: all 6 futures)",
    )
    ap.add_argument(
        "--hub",
        default="",
        help="Hub directory under live/state (default: weekly_st_p75_or_charts; "
        "equity-only defaults to <sym>_weekly_st_p75_or_charts)",
    )
    ap.add_argument("--skip-daily", action="store_true")
    args = ap.parse_args(argv)
    email = (args.email or not args.no_email) and not args.no_email
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    if args.hub:
        hub = REPO / "live" / "state" / args.hub if not Path(args.hub).is_absolute() else Path(args.hub)
    elif symbols and all(s in EXTRA_DAILY_FILES for s in symbols):
        slug = "_".join(s.lower() for s in symbols) + "_weekly_st_p75_or_charts"
        hub = REPO / "live" / "state" / slug
    else:
        hub = DEFAULT_HUB
    _set_hub(hub)

    run_id = begin_run(
        run_class="other",
        variant_slug=hub.name,
        instrument=",".join(symbols),
        hub_path=str(OUT),
        engine="weekly_st_p75_or_charts",
    )
    try:
        # Optional skip-daily: patch by filtering after build is fine; keep simple — always build both
        res = run(symbols)
        if args.skip_daily:
            for r in res["results"]:
                r["daily_pngs"] = []
            res["n_daily"] = 0

        complete_run(run_id, meta={"n_weekly": res["n_weekly"], "n_daily": res["n_daily"]})

        if email:
            # Prefer MNQ weekly first when present, else requested order
            weekly_ordered: List[Path] = []
            daily_ordered: List[Path] = []
            prefer = (["MNQ"] if "MNQ" in symbols else []) + [s for s in symbols if s != "MNQ"]
            by_sym = {r["symbol"]: r for r in res["results"]}
            for s in prefer:
                if s in by_sym:
                    weekly_ordered.extend(by_sym[s]["weekly_pngs"])
            for s in prefer:
                if s in by_sym:
                    daily_ordered.extend(by_sym[s]["daily_pngs"])

            sym_label = "+".join(prefer) if len(prefer) <= 3 else f"{prefer[0]}+peers"
            n1 = _email_pngs(
                f"{sym_label} weekly ST/P75/OR (4y)",
                weekly_ordered,
                "Blue=yearly OR→OR span; amber/red=weekly P75→P75 span. Visual only.",
            )
            n2 = _email_pngs(
                f"{sym_label} daily ST/P75 + yearly OR (1y)",
                daily_ordered,
                "Shared blue band = Jan–Mar yearly OR; P75 ranges still projected candle→candle.",
            )
            _progress(f"email done: {n1} weekly + {n2} daily PNGs")
            # summary without attachments
            send_email(subject="potions: weekly+daily ST/P75/OR charts complete", body=res["body"])
        print("done", flush=True)
        return 0
    except Exception:
        err = traceback.format_exc()
        print(err, flush=True)
        try:
            fail_run(run_id, notes=err[-4000:])
            if email:
                send_email(subject="potions: weekly+daily ST/P75/OR charts FAILED", body=err[-4000:])
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
