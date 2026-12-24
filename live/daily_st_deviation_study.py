"""Daily candles + ATR(14)x3 SuperTrend trailing stop + price deviation indicator (NQ & MNQ).

1 chart = 1 calendar year (last 5 full years: 2021–2025, plus 2026 YTD).
Measures price pull-away from the ST trailing stop (points, %, and ATR multiples)
and computes average/median/P75/P90 peak pull-away before price reverts to close
the distance to the trailing stop (touch or ST flip).

Follows ``potions-trade-charting`` layout (18x8.5 wide, plot_candles, post-step ST,
DatetimeIndex x-axis, INDEX.md, chart_manifest.csv, HTML gallery).

  python -m live.daily_st_deviation_study --email
"""

from __future__ import annotations

import argparse
import html as html_lib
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
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "daily_st_deviation"
CHARTS = OUT / "charts"

DAILY_FILES = {
    "NQ": REPO / "nq" / "nq_daily.csv",
    "MNQ": REPO / "mnq" / "mnq_daily.csv",
    "YM": REPO / "ym" / "ym_daily.csv",
    "MYM": REPO / "mym" / "mym_daily.csv",
    "ES": REPO / "es" / "es_daily.csv",
    "MES": REPO / "mes" / "mes_daily.csv",
}
SYMBOLS = ("NQ", "MNQ", "YM", "MYM", "ES", "MES")
FIVE_YR = (2021, 2022, 2023, 2024, 2025)


def load_daily_with_st(symbol: str, atr_len: int = 14, mult: float = 3.0) -> pd.DataFrame:
    path = DAILY_FILES[symbol]
    df = pd.read_csv(path)
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").drop_duplicates(subset=["date"], keep="last").set_index("date")
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"])

    st = compute_supertrend(df.copy(), atr_len=atr_len, multiplier=mult)
    df["supertrend"] = st["supertrend"]
    df["st_trend"] = st["supertrend_trend"]

    # ATR (EWM alpha=1/atr_len matching compute_supertrend)
    prev_c = df["close"].shift(1)
    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_c).abs(),
            (df["low"] - prev_c).abs(),
        ],
        axis=1,
    ).max(axis=1)
    df["atr"] = tr.ewm(alpha=1.0 / atr_len, adjust=False).mean()

    # Signed deviation in trend direction (positive = pulling away from stop)
    bull = df["st_trend"] == 1
    df["dev_pts"] = np.where(bull, df["close"] - df["supertrend"], df["supertrend"] - df["close"])
    df["dev_pct"] = 100.0 * df["dev_pts"] / df["close"]
    df["dev_atr"] = df["dev_pts"] / df["atr"].replace(0, np.nan)
    # Signed plot version (+ when bull, - when bear) so direction is obvious
    df["signed_dev_pct"] = np.where(bull, df["dev_pct"], -df["dev_pct"])
    df["signed_dev_atr"] = np.where(bull, df["dev_atr"], -df["dev_atr"])
    return df


def analyze_excursions(df: pd.DataFrame, years: Sequence[int] = FIVE_YR) -> pd.DataFrame:
    """Measure peak pull-away in each trend leg before price reverts to ST (wick touch or flip)."""
    sub = df[df.index.year.isin(years)].dropna(subset=["supertrend", "dev_atr"]).copy()
    if sub.empty:
        return pd.DataFrame()

    # Segment into contiguous trend legs
    leg_id = (sub["st_trend"] != sub["st_trend"].shift(1)).cumsum()
    rows = []
    for lid, g in sub.groupby(leg_id):
        if len(g) < 2:
            continue
        trd = int(g["st_trend"].iloc[0])
        side = "Bull" if trd == 1 else "Bear"
        peak_idx = g["dev_atr"].idxmax()
        peak_pos = g.index.get_loc(peak_idx)
        after = g.iloc[peak_pos:]
        # Did price come back to touch ST (low <= ST for bull, high >= ST for bear) or end of leg (flip)?
        if trd == 1:
            touches = after[after["low"] <= after["supertrend"]]
        else:
            touches = after[after["high"] >= after["supertrend"]]
        if len(touches):
            rev_dt = touches.index[0]
            rev_type = "touch_or_flip"
        else:
            rev_dt = g.index[-1]
            rev_type = "flip_or_end"
        days_to_peak = int(peak_pos)
        days_peak_to_rev = int(g.index.get_loc(rev_dt) - peak_pos)
        rows.append(
            {
                "leg_id": int(lid),
                "side": side,
                "start_date": g.index[0].date().isoformat(),
                "peak_date": peak_idx.date().isoformat(),
                "end_date": g.index[-1].date().isoformat(),
                "leg_days": int(len(g)),
                "days_to_peak": days_to_peak,
                "days_peak_to_rev": days_peak_to_rev,
                "max_dev_pts": float(g.loc[peak_idx, "dev_pts"]),
                "max_dev_pct": float(g.loc[peak_idx, "dev_pct"]),
                "max_dev_atr": float(g.loc[peak_idx, "dev_atr"]),
                "rev_type": rev_type,
            }
        )
    return pd.DataFrame(rows)


def compute_p75_ranges(df: pd.DataFrame, p75_peak_atr: float) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Tag candles where dev_atr > p75_peak_atr and project [low, high] forward until next trigger."""
    out = df.copy()
    is_p75 = (out["dev_atr"] > p75_peak_atr).fillna(False)
    out["is_p75"] = is_p75

    # Forward-fill the trigger candle's [low, high] and side until the next P75 candle
    out["p75_hi"] = np.where(is_p75, out["high"], np.nan)
    out["p75_lo"] = np.where(is_p75, out["low"], np.nan)
    out["p75_side"] = np.where(is_p75, out["st_trend"], np.nan)
    out["p75_hi"] = out["p75_hi"].ffill()
    out["p75_lo"] = out["p75_lo"].ffill()
    out["p75_side"] = out["p75_side"].ffill()

    # Significance stats on 5-year window (2021-2025)
    sub5 = out[out.index.year.isin(FIVE_YR)].copy()
    triggers = sub5[sub5["is_p75"]]
    n_trig = len(triggers)
    close = out["close"].to_numpy(float)
    high = out["high"].to_numpy(float)
    low = out["low"].to_numpy(float)
    trend = out["st_trend"].to_numpy(int)
    idx_list = out.index

    # Trend-aligned forward returns for P75 candles vs unconditional 5y days
    stat_rows = []
    pos_map = {dt: i for i, dt in enumerate(idx_list)}
    trig_pos = [pos_map[dt] for dt in triggers.index]
    all5_pos = [pos_map[dt] for dt in sub5.index]

    for h in (1, 3, 5, 10, 20):
        t_rets = []
        for i in trig_pos:
            if i + h < len(close) and close[i] > 0:
                r = (close[i + h] / close[i] - 1.0) * (1.0 if trend[i] == 1 else -1.0)
                t_rets.append(r)
        u_rets = []
        for i in all5_pos:
            if i + h < len(close) and close[i] > 0:
                r = (close[i + h] / close[i] - 1.0) * (1.0 if trend[i] == 1 else -1.0)
                u_rets.append(r)
        tr_arr = np.asarray(t_rets, dtype=float)
        ur_arr = np.asarray(u_rets, dtype=float)
        stat_rows.append(
            {
                "horizon_d": h,
                "n_p75": int(len(tr_arr)),
                "p75_mean_trend_ret": float(np.mean(tr_arr)) if len(tr_arr) else np.nan,
                "p75_med_trend_ret": float(np.median(tr_arr)) if len(tr_arr) else np.nan,
                "p75_revert_rate": float(np.mean(tr_arr < 0)) if len(tr_arr) else np.nan,
                "unc_mean_trend_ret": float(np.mean(ur_arr)) if len(ur_arr) else np.nan,
                "diff_vs_unc": (float(np.mean(tr_arr)) - float(np.mean(ur_arr))) if len(tr_arr) and len(ur_arr) else np.nan,
            }
        )

    # First-break direction out of the P75 range (before next P75 candle)
    cont_first = 0
    rev_first = 0
    gaps = []
    for k, i in enumerate(trig_pos):
        nxt = trig_pos[k + 1] if k + 1 < len(trig_pos) else len(close)
        if k + 1 < len(trig_pos):
            gaps.append(nxt - i)
        hi_r, lo_r, trd = high[i], low[i], trend[i]
        for j in range(i + 1, nxt):
            broke_hi = close[j] > hi_r
            broke_lo = close[j] < lo_r
            if broke_hi or broke_lo:
                if (trd == 1 and broke_hi) or (trd == -1 and broke_lo):
                    cont_first += 1
                else:
                    rev_first += 1
                break

    sig_df = pd.DataFrame(stat_rows)
    sig_df["n_triggers_5y"] = n_trig
    sig_df["cont_break_first"] = cont_first
    sig_df["rev_break_first"] = rev_first
    sig_df["avg_bars_between_p75"] = float(np.mean(gaps)) if gaps else np.nan
    return out, sig_df


def plot_year(
    symbol: str,
    year: int,
    df_year: pd.DataFrame,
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

    # Projected P75 over-extension ranges (drawn behind candles)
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

    # Mark P75 trigger candles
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

    ax.set_title(
        f"{symbol} Daily Candles + SuperTrend ATR(14)x3 & Price Deviation from Stop — {year} ({len(df_year)} sessions)",
        fontsize=12,
        weight="bold",
    )
    ax.set_ylabel(symbol)
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    ax.legend(loc="upper left", fontsize=8.5)

    # Bottom panel: deviation from trailing stop in ATR multiples (bars) + % (secondary axis)
    dev_atr = df_year["dev_atr"]
    bar_colors = np.where(df_year["st_trend"] == 1, "#168a5a", "#c43d3d")
    ind_ax.bar(df_year.index, dev_atr, width=0.68, color=bar_colors, alpha=0.55, label="Distance from ST (ATR)")
    ind_ax.axhline(avg_peak_atr, color="#0057b8", ls="--", lw=1.1, label=f"5y avg peak pull-away ({avg_peak_atr:.2f} ATR / {avg_peak_pct:.1f}%)")
    ind_ax.axhline(p75_peak_atr, color="#7b3fb2", ls=":", lw=1.0, label=f"5y P75 peak ({p75_peak_atr:.2f} ATR)")
    ind_ax.axhline(0.0, color="#333333", lw=0.7)
    ind_ax.set_ylabel("Dev (ATR)")
    ind_ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    ind_ax.legend(loc="upper left", fontsize=8)

    # Secondary axis for % deviation
    ax2 = ind_ax.twinx()
    ax2.plot(df_year.index, df_year["dev_pct"], color="#222222", lw=0.9, alpha=0.65, label="Dev (%)")
    ax2.set_ylabel("Dev (%)", color="#222222")
    ax2.tick_params(axis="y", labelsize=8)

    ind_ax.xaxis.set_major_locator(mdates.MonthLocator())
    ind_ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %Y"))
    ind_ax.set_xlabel("Date")
    for lbl in ind_ax.get_xticklabels():
        lbl.set_rotation(45)
        lbl.set_fontsize(8)

    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=135, bbox_inches="tight")
    plt.close(fig)


def run() -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    # Remove any legacy flat PNGs in CHARTS/
    for old_png in CHARTS.glob("*.png"):
        old_png.unlink()

    manifest_rows = []
    stats_by_sym: Dict[str, Dict] = {}
    all_excursions = []
    all_sig = []

    for sym in SYMBOLS:
        sym_dir = CHARTS / sym.lower()
        sym_dir.mkdir(parents=True, exist_ok=True)
        df = load_daily_with_st(sym)
        exc = analyze_excursions(df, years=FIVE_YR)
        exc["symbol"] = sym
        all_excursions.append(exc)

        sub5 = df[df.index.year.isin(FIVE_YR)].dropna(subset=["dev_atr"])
        avg_peak_atr = float(exc["max_dev_atr"].mean()) if len(exc) else 0.0
        med_peak_atr = float(exc["max_dev_atr"].median()) if len(exc) else 0.0
        p75_peak_atr = float(exc["max_dev_atr"].quantile(0.75)) if len(exc) else 0.0
        p90_peak_atr = float(exc["max_dev_atr"].quantile(0.90)) if len(exc) else 0.0
        avg_peak_pct = float(exc["max_dev_pct"].mean()) if len(exc) else 0.0
        med_peak_pct = float(exc["max_dev_pct"].median()) if len(exc) else 0.0
        avg_peak_pts = float(exc["max_dev_pts"].mean()) if len(exc) else 0.0
        avg_days_to_peak = float(exc["days_to_peak"].mean()) if len(exc) else 0.0
        avg_days_to_rev = float(exc["days_peak_to_rev"].mean()) if len(exc) else 0.0

        df, sig_df = compute_p75_ranges(df, p75_peak_atr)
        sig_df["symbol"] = sym
        all_sig.append(sig_df)

        stats_by_sym[sym] = {
            "symbol": sym,
            "n_legs_5y": int(len(exc)),
            "daily_mean_atr": float(sub5["dev_atr"].mean()),
            "daily_med_atr": float(sub5["dev_atr"].median()),
            "daily_mean_pct": float(sub5["dev_pct"].mean()),
            "avg_peak_atr": avg_peak_atr,
            "med_peak_atr": med_peak_atr,
            "p75_peak_atr": p75_peak_atr,
            "p90_peak_atr": p90_peak_atr,
            "avg_peak_pct": avg_peak_pct,
            "med_peak_pct": med_peak_pct,
            "avg_peak_pts": avg_peak_pts,
            "avg_days_to_peak": avg_days_to_peak,
            "avg_days_peak_to_rev": avg_days_to_rev,
        }

        all_years = sorted(int(y) for y in df.index.year.unique())
        sym_cards = []
        for yr in all_years:
            dfy = df[df.index.year == yr].dropna(subset=["supertrend"])
            if dfy.empty:
                continue
            fname = f"{sym.lower()}_daily_st_{yr}.png"
            plot_year(sym, yr, dfy, avg_peak_atr, p75_peak_atr, avg_peak_pct, sym_dir / fname)
            rel_chart = f"charts/{sym.lower()}/{fname}"
            row = {
                "symbol": sym,
                "year": yr,
                "sessions": len(dfy),
                "mean_dev_atr": round(float(dfy["dev_atr"].mean()), 2),
                "max_dev_atr": round(float(dfy["dev_atr"].max()), 2),
                "mean_dev_pct": round(float(dfy["dev_pct"].mean()), 2),
                "max_dev_pct": round(float(dfy["dev_pct"].max()), 2),
                "chart": rel_chart,
            }
            manifest_rows.append(row)
            sym_cards.append(
                f"<div class='card'><div class='cap'><b>{sym} {yr}</b> ({len(dfy)} sessions) · "
                f"mean {row['mean_dev_atr']:.2f} ATR ({row['mean_dev_pct']:.1f}%) · max {row['max_dev_atr']:.2f} ATR ({row['max_dev_pct']:.1f}%)</div>"
                f"<a href='{fname}' target='_blank'><img loading='lazy' src='{fname}'/></a></div>"
            )
        sym_html = f"""<!doctype html><html><head><meta charset="utf-8">
<title>{sym} Daily ST Deviation ({all_years[0]}–{all_years[-1]})</title>
<style>body{{font-family:system-ui,sans-serif;margin:18px;background:#fafafa}}.card{{background:#fff;border:1px solid #ddd;border-radius:6px;padding:10px;margin-bottom:16px}}.cap{{font-size:13px;margin-bottom:6px}}img{{width:100%;height:auto;display:block}}</style>
</head><body><h2>{sym} Daily Candles + SuperTrend ATR(14)x3 + P75 Ranges ({all_years[0]}–{all_years[-1]})</h2>
<p><a href="../../index.html">← All 6 instruments</a></p>
{''.join(sym_cards)}</body></html>"""
        (sym_dir / "index.html").write_text(sym_html, encoding="utf-8")
        print(f"  {sym}: {len(sym_cards)} yearly charts → {sym_dir}", flush=True)

    pd.DataFrame(manifest_rows).to_csv(OUT / "chart_manifest.csv", index=False)
    exc_all = pd.concat(all_excursions, ignore_index=True)
    exc_all.to_csv(OUT / "excursions_5y.csv", index=False)
    sig_all = pd.concat(all_sig, ignore_index=True)
    sig_all.to_csv(OUT / "p75_significance.csv", index=False)

    # INDEX.md
    lines = [
        "# Daily SuperTrend ATR(14)x3 — Price Deviation from Trailing Stop (NQ & MNQ, 2021–2026)",
        "",
        "Each chart shows 1 calendar year of daily candles (`plot_candles`), post-step SuperTrend `ATR(14)x3`,",
        "and the signed distance from close to the trailing stop below (bars = ATR multiples, line = %).",
        "",
        "## 5-Year Pull-Away Summary (2021–2025)",
        "",
        "| Symbol | Legs | Daily Mean (ATR) | Avg Peak Pull-Away (ATR) | Median Peak (ATR) | P75 Peak (ATR) | P90 Peak (ATR) | Avg Peak (%) | Avg Peak (pts) | Avg Days→Peak | Avg Peak→Revert |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for sym in SYMBOLS:
        s = stats_by_sym[sym]
        lines.append(
            f"| {sym} | {s['n_legs_5y']} | {s['daily_mean_atr']:.2f} | **{s['avg_peak_atr']:.2f}** | "
            f"{s['med_peak_atr']:.2f} | {s['p75_peak_atr']:.2f} | {s['p90_peak_atr']:.2f} | "
            f"{s['avg_peak_pct']:.2f}% | {s['avg_peak_pts']:.0f} | {s['avg_days_to_peak']:.1f}d | {s['avg_days_peak_to_rev']:.1f}d |"
        )

    lines += [
        "",
        "## P75 Over-Extension Significance (2021–2025)",
        "",
        "Trend-aligned forward returns after candles with `dev_atr > 5y P75` vs all 5y days (negative = reversion toward ST):",
        "",
        "| Symbol | Horizon | n | P75 Mean | Unc Mean | Diff | Revert % | Cont Break 1st | Rev Break 1st | Avg Bars→Next P75 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in sig_all.iterrows():
        lines.append(
            f"| {r['symbol']} | {int(r['horizon_d'])}d | {int(r['n_p75'])} | {100*r['p75_mean_trend_ret']:+.2f}% | "
            f"{100*r['unc_mean_trend_ret']:+.2f}% | {100*r['diff_vs_unc']:+.2f}pp | {100*r['p75_revert_rate']:.0f}% | "
            f"{int(r['cont_break_first'])} | {int(r['rev_break_first'])} | {r['avg_bars_between_p75']:.1f} |"
        )

    lines += [
        "",
        "## Yearly Charts",
        "",
        "| Symbol | Year | Sessions | Mean Dev (ATR) | Max Dev (ATR) | Mean Dev (%) | Max Dev (%) | Chart |",
        "|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in manifest_rows:
        lines.append(
            f"| {r['symbol']} | {r['year']} | {r['sessions']} | {r['mean_dev_atr']:.2f} | {r['max_dev_atr']:.2f} | "
            f"{r['mean_dev_pct']:.2f}% | {r['max_dev_pct']:.2f}% | [{r['chart']}]({r['chart']}) |"
        )
    (OUT / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Master index linking each symbol's folder
    sym_links = []
    for sym in SYMBOLS:
        s = stats_by_sym[sym]
        cnt = sum(1 for r in manifest_rows if r["symbol"] == sym)
        sym_links.append(
            f"<tr><td><b><a href='charts/{sym.lower()}/index.html'>{sym}</a></b></td>"
            f"<td>{cnt}</td><td>{s['n_legs_5y']}</td><td>{s['avg_peak_atr']:.2f}</td>"
            f"<td>{s['p75_peak_atr']:.2f}</td><td>{s['avg_peak_pct']:.2f}%</td></tr>"
        )
    gallery = f"""<!doctype html><html><head><meta charset="utf-8">
<title>Daily ST Deviation — NQ, MNQ, YM, MYM, ES, MES</title>
<style>body{{font-family:system-ui,sans-serif;margin:20px}}table{{border-collapse:collapse}}th,td{{border:1px solid #ccc;padding:6px 12px;text-align:right}}th{{background:#f0f0f0}}</style>
</head><body><h2>Daily Candles + SuperTrend ATR(14)x3 + P75 Ranges (Full History through 2026-12-08)</h2>
<table><tr><th>Symbol</th><th>Charts</th><th>5y Legs</th><th>Avg Peak (ATR)</th><th>P75 Peak (ATR)</th><th>Avg Peak (%)</th></tr>
{''.join(sym_links)}</table></body></html>"""
    (OUT / "index.html").write_text(gallery, encoding="utf-8")

    body = (
        "Daily SuperTrend ATR(14)x3 — Price Deviation from Trailing Stop (NQ & MNQ, 2021–2025)\n"
        "Hub: live/state/daily_st_deviation/ (INDEX.md + index.html)\n\n"
        + "\n".join(
            f"{sym}: {s['n_legs_5y']} legs | avg peak pull-away {s['avg_peak_atr']:.2f} ATR "
            f"(med {s['med_peak_atr']:.2f}, P75 {s['p75_peak_atr']:.2f}, P90 {s['p90_peak_atr']:.2f}) | "
            f"avg peak {s['avg_peak_pct']:.2f}% ({s['avg_peak_pts']:.0f} pts) | "
            f"avg {s['avg_days_to_peak']:.1f}d to peak, {s['avg_days_peak_to_rev']:.1f}d back to stop"
            for sym, s in stats_by_sym.items()
        )
    )
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps({"ok": True, "stats": stats_by_sym, "n_charts": len(manifest_rows)}, indent=2),
        encoding="utf-8",
    )
    return {"stats": stats_by_sym, "manifest": manifest_rows, "body": body}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)
    email = (args.email or not args.no_email) and not args.no_email

    run_id = begin_run(
        run_class="other",
        variant_slug="daily_st_deviation",
        instrument="NQ,MNQ",
        hub_path=str(OUT),
        engine="daily_st_deviation_study",
    )
    try:
        res = run()
        complete_run(run_id, meta={"stats": res["stats"], "n_charts": len(res["manifest"])})
        if email:
            # Attach 2026 charts for all 6 symbols (no zip)
            atts = [CHARTS / sym.lower() / f"{sym.lower()}_daily_st_2026.png" for sym in SYMBOLS]
            atts = [p for p in atts if p.exists()]
            rid = send_email(
                subject=f"potions: Daily ST deviation full-history ({len(res['manifest'])} charts across 6 futures)",
                body=res["body"],
                to=args.to,
                attachments=atts,
            )
            print(f"email sent ({len(atts)} PNGs): {rid}", flush=True)
        print("done", flush=True)
        return 0
    except Exception:
        err = traceback.format_exc()
        print(err, flush=True)
        try:
            fail_run(run_id, notes=err[-4000:])
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
