"""Biotech top-20 / top-3 / top-1 trend study on a 4-year market-cycle window.

Universe: pure-play biotech by market cap (US-listed / ADR), ranked as of Dec 2026.
Window: S&P 500 2022 bear trough 2022-10-12 → +4y 2026-10-12 (market-cycle anchors).

Signals on each name (and equal-weight top-20 basket):
  - SMA150 regime + reclaim / lose crosses
  - Yearly ORB (Jan–Mar high/low → Apr–Dec push/range)
  - 3-EMA stack (EMA 8 / 21 / 55) and 8×21 crosses
  - ATR SuperTrend (14, 3.0)

Outputs PNGs (no zip) under live/state/biotech_trend_cycle_study/charts/ and emails them.

  python -m live.biotech_trend_cycle_study --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import requests

from .build_ym_1m_atr_supertrend_sample import compute_supertrend
from .notify_email import send_email
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "biotech_trend_cycle_study"
CHARTS = OUT / "charts"
CACHE = OUT / "cache"

# Pure-play biotech by market cap (Dec 2026). Foreign hard listings swapped for
# next liquid US/ADR names so Yahoo OHLCV is reliable.
TOP20: List[Tuple[str, str, float]] = [
    ("AMGN", "Amgen", 261.0),
    ("GILD", "Gilead Sciences", 216.0),
    ("VRTX", "Vertex Pharmaceuticals", 132.0),
    ("REGN", "Regeneron", 103.0),
    ("MRNA", "Moderna", 102.0),
    ("ARGX", "argenx", 72.0),
    ("CSLLY", "CSL (ADR)", 61.6),
    ("ONC", "BeOne Medicines", 49.8),
    ("RVMD", "Revolution Medicines", 39.9),
    ("BIIB", "Biogen", 38.4),
    ("INSM", "Insmed", 37.6),
    ("GMAB", "Genmab", 36.3),
    ("INCY", "Incyte", 23.7),
    ("UTHR", "United Therapeutics", 23.0),
    ("BNTX", "BioNTech", 22.4),
    ("ALNY", "Alnylam", 22.0),
    ("ASND", "Ascendis Pharma", 17.8),
    ("NBIX", "Neurocrine", 16.9),
    ("BBIO", "BridgeBio", 16.7),
    ("EXEL", "Exelixis", 16.5),
]

CYCLE_START = pd.Timestamp("2022-10-12")  # S&P 500 bear-market closing trough
CYCLE_END = pd.Timestamp("2026-10-12")  # +4 calendar years (market-cycle window)
FETCH_START = "2020-01-01"  # warmup for SMA150 / EMAs / ST
EMA_FAST, EMA_MID, EMA_SLOW = 8, 21, 55


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def fetch_yahoo(ticker: str, start: str = FETCH_START) -> pd.DataFrame:
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / ("%s_daily.csv" % ticker.replace(".", "_").replace("-", "_"))
    if path.exists() and path.stat().st_size > 200:
        age_h = (pd.Timestamp.utcnow().timestamp() - path.stat().st_mtime) / 3600.0
        if age_h < 18:
            return pd.read_csv(path, parse_dates=["date"])
    s = int(pd.Timestamp(start).tz_localize("UTC").timestamp())
    e = int(pd.Timestamp.utcnow().timestamp()) + 86400
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/%s"
        "?period1=%d&period2=%d&interval=1d&events=history&includeAdjustedClose=true"
        % (ticker, s, e)
    )
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=45)
    r.raise_for_status()
    result = (r.json().get("chart") or {}).get("result") or []
    if not result or not result[0].get("timestamp"):
        raise RuntimeError("no data for %s" % ticker)
    data = result[0]
    q = (data.get("indicators") or {}).get("quote", [{}])[0]
    adj = ((data.get("indicators") or {}).get("adjclose") or [{}])[0].get("adjclose") or q.get("close")
    df = pd.DataFrame(
        {
            "date": pd.to_datetime(data["timestamp"], unit="s", utc=True).tz_convert(None).normalize(),
            "open": q.get("open"),
            "high": q.get("high"),
            "low": q.get("low"),
            "close": q.get("close"),
            "adj_close": adj,
            "volume": q.get("volume"),
        }
    ).dropna(subset=["close"])
    factor = pd.to_numeric(df["adj_close"], errors="coerce") / pd.to_numeric(df["close"], errors="coerce")
    factor = factor.replace([np.inf, -np.inf], np.nan).fillna(1.0)
    for c in ("open", "high", "low", "close"):
        df[c] = pd.to_numeric(df[c], errors="coerce") * factor
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0)
    df = df.dropna(subset=["high", "low", "close"]).sort_values("date").drop_duplicates("date")
    df["ticker"] = ticker
    df.to_csv(path, index=False)
    return df


def enrich(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy().reset_index(drop=True)
    out["sma150"] = out["close"].rolling(150, min_periods=150).mean()
    out["ema8"] = out["close"].ewm(span=EMA_FAST, adjust=False).mean()
    out["ema21"] = out["close"].ewm(span=EMA_MID, adjust=False).mean()
    out["ema55"] = out["close"].ewm(span=EMA_SLOW, adjust=False).mean()
    out["ema_stack_bull"] = (out["ema8"] > out["ema21"]) & (out["ema21"] > out["ema55"])
    out["ema_stack_bear"] = (out["ema8"] < out["ema21"]) & (out["ema21"] < out["ema55"])
    out["ema8_x_21_up"] = (out["ema8"] > out["ema21"]) & (out["ema8"].shift(1) <= out["ema21"].shift(1))
    out["ema8_x_21_dn"] = (out["ema8"] < out["ema21"]) & (out["ema8"].shift(1) >= out["ema21"].shift(1))
    st = compute_supertrend(out, atr_len=14, multiplier=3.0)
    out["supertrend"] = st["supertrend"]
    out["st_dir"] = st["supertrend_trend"]
    out["above_sma150"] = out["close"] > out["sma150"]
    out["sma150_cross_up"] = out["above_sma150"] & (~out["above_sma150"].shift(1).fillna(False))
    out["sma150_cross_dn"] = (~out["above_sma150"]) & out["above_sma150"].shift(1).fillna(False)
    out["year"] = out["date"].dt.year
    out["month"] = out["date"].dt.month
    or_rows = []
    for y, g in out.groupby("year"):
        orb = g[g["month"] <= 3]
        if len(orb) < 20:
            continue
        or_rows.append({"year": int(y), "or_high": float(orb["high"].max()), "or_low": float(orb["low"].min())})
    if or_rows:
        out = out.merge(pd.DataFrame(or_rows), on="year", how="left")
    else:
        out["or_high"] = np.nan
        out["or_low"] = np.nan
    out["yorb_above_high"] = out["close"] > out["or_high"]
    out["yorb_below_low"] = out["close"] < out["or_low"]
    out["yorb_regime"] = np.where(
        out["month"] <= 3,
        "forming",
        np.where(out["yorb_above_high"], "push_up", np.where(out["yorb_below_low"], "push_down", "range")),
    )
    return out


def clip_cycle(df: pd.DataFrame) -> pd.DataFrame:
    return df[(df["date"] >= CYCLE_START) & (df["date"] <= CYCLE_END)].copy()


def run_lengths(mask: pd.Series) -> List[int]:
    """Lengths of True runs (calendar bars)."""
    m = mask.fillna(False).astype(bool).to_numpy()
    lengths: List[int] = []
    run = 0
    for v in m:
        if v:
            run += 1
        elif run:
            lengths.append(run)
            run = 0
    if run:
        lengths.append(run)
    return lengths


def current_run(mask: pd.Series) -> int:
    m = mask.fillna(False).astype(bool).to_numpy()
    n = 0
    for v in reversed(m):
        if not v:
            break
        n += 1
    return n


def yoy_returns(df: pd.DataFrame) -> Dict[str, float]:
    """Calendar YoY total returns (adj close). 2026 is YTD through last bar in cycle."""
    out: Dict[str, float] = {}
    for y in range(CYCLE_START.year, CYCLE_END.year + 1):
        start = pd.Timestamp("%d-01-01" % y)
        end = pd.Timestamp("%d-12-31" % y)
        prior = df[df["date"] < start]
        year = df[(df["date"] >= start) & (df["date"] <= end)]
        if prior.empty or year.empty:
            continue
        p0 = float(prior["close"].iloc[-1])
        p1 = float(year["close"].iloc[-1])
        if p0 > 0:
            out[str(y)] = p1 / p0 - 1.0
    # Full cycle return
    cyc = clip_cycle(df)
    if len(cyc) >= 2:
        out["cycle_4y"] = float(cyc["close"].iloc[-1] / cyc["close"].iloc[0] - 1.0)
    return out


def signal_summary(df_full: pd.DataFrame) -> Dict:
    cyc = clip_cycle(df_full)
    if cyc.empty:
        return {}
    last = cyc.iloc[-1]
    st_long = cyc["st_dir"] > 0
    above = cyc["above_sma150"].fillna(False)
    stack = cyc["ema_stack_bull"].fillna(False)
    push = cyc["yorb_regime"] == "push_up"
    st_lens = run_lengths(st_long)
    sma_lens = run_lengths(above)
    ema_lens = run_lengths(stack)
    yorb_lens = run_lengths(push)
    return {
        "last_date": str(pd.Timestamp(last["date"]).date()),
        "last_close": float(last["close"]),
        "above_sma150": bool(last["above_sma150"]) if pd.notna(last["above_sma150"]) else None,
        "dist_sma150_pct": float(last["close"] / last["sma150"] - 1.0) if pd.notna(last["sma150"]) else None,
        "sma150_cross_ups": int(cyc["sma150_cross_up"].sum()),
        "sma150_cross_dns": int(cyc["sma150_cross_dn"].sum()),
        "sma150_current_run_days": current_run(above) if bool(last.get("above_sma150")) else -current_run(~above),
        "sma150_avg_bull_run": float(np.mean(sma_lens)) if sma_lens else None,
        "sma150_max_bull_run": int(max(sma_lens)) if sma_lens else None,
        "ema_stack_bull": bool(last["ema_stack_bull"]) if pd.notna(last["ema_stack_bull"]) else None,
        "ema8_x_21_ups": int(cyc["ema8_x_21_up"].sum()),
        "ema8_x_21_dns": int(cyc["ema8_x_21_dn"].sum()),
        "ema_current_stack_run": current_run(stack) if bool(last.get("ema_stack_bull")) else -current_run(~stack),
        "ema_avg_bull_run": float(np.mean(ema_lens)) if ema_lens else None,
        "ema_max_bull_run": int(max(ema_lens)) if ema_lens else None,
        "st_dir": int(last["st_dir"]) if pd.notna(last["st_dir"]) else None,
        "st_current_run_days": current_run(st_long) if int(last.get("st_dir") or 0) > 0 else -current_run(~st_long),
        "st_avg_long_run": float(np.mean(st_lens)) if st_lens else None,
        "st_max_long_run": int(max(st_lens)) if st_lens else None,
        "yorb_regime": str(last["yorb_regime"]),
        "or_high": float(last["or_high"]) if pd.notna(last["or_high"]) else None,
        "or_low": float(last["or_low"]) if pd.notna(last["or_low"]) else None,
        "yorb_push_days": int(push.sum()),
        "yorb_avg_push_run": float(np.mean(yorb_lens)) if yorb_lens else None,
        "yorb_max_push_run": int(max(yorb_lens)) if yorb_lens else None,
        "pct_days_above_sma150": float(above.mean()),
        "pct_days_st_long": float(st_long.mean()),
        "pct_days_ema_stack": float(stack.mean()),
    }


def build_ew_basket(frames: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Equal-weight index of available names, rebased to 100 at cycle start."""
    closes = []
    for tk, df in frames.items():
        s = df.set_index("date")["close"].rename(tk)
        closes.append(s)
    wide = pd.concat(closes, axis=1).sort_index()
    wide = wide[(wide.index >= CYCLE_START) & (wide.index <= CYCLE_END)]
    rets = wide.pct_change()
    # first row: set so level = 100 using mean of available on first day
    ew_ret = rets.mean(axis=1, skipna=True)
    level = (1.0 + ew_ret.fillna(0.0)).cumprod() * 100.0
    # rebuild synthetic OHLC from level for ST / SMA (proxy)
    out = pd.DataFrame({"date": level.index, "close": level.values})
    out["open"] = out["close"].shift(1).fillna(out["close"])
    out["high"] = out[["open", "close"]].max(axis=1) * 1.001
    out["low"] = out[["open", "close"]].min(axis=1) * 0.999
    out["volume"] = 0.0
    # Need warmup: prepend pre-cycle EW if possible
    wide_full = pd.concat(closes, axis=1).sort_index()
    wide_full = wide_full[wide_full.index >= pd.Timestamp(FETCH_START)]
    rets_full = wide_full.pct_change()
    ew_full = (1.0 + rets_full.mean(axis=1, skipna=True).fillna(0.0)).cumprod() * 100.0
    full = pd.DataFrame({"date": ew_full.index, "close": ew_full.values})
    full["open"] = full["close"].shift(1).fillna(full["close"])
    full["high"] = full[["open", "close"]].max(axis=1) * 1.001
    full["low"] = full[["open", "close"]].min(axis=1) * 0.999
    full["volume"] = 0.0
    return enrich(full)


def _style_dates(ax) -> None:
    ax.xaxis.set_major_locator(mdates.MonthLocator(bymonth=[1, 4, 7, 10]))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    ax.tick_params(axis="x", labelsize=8, rotation=30)
    ax.grid(True, alpha=0.25)


def plot_name_panel(ax, cyc: pd.DataFrame, title: str, show_legend: bool = True) -> None:
    ax.plot(cyc["date"], cyc["close"], color="#1b1b1b", lw=1.35, label="Close", zorder=5)
    ax.plot(cyc["date"], cyc["sma150"], color="#e9c46a", lw=1.15, label="SMA150", zorder=4)
    ax.plot(cyc["date"], cyc["ema8"], color="#2a9d8f", lw=0.8, alpha=0.9, label="EMA8")
    ax.plot(cyc["date"], cyc["ema21"], color="#264653", lw=0.8, alpha=0.9, label="EMA21")
    ax.plot(cyc["date"], cyc["ema55"], color="#8ab17d", lw=0.8, alpha=0.85, label="EMA55")
    # SuperTrend colored
    st = cyc["supertrend"]
    long_m = cyc["st_dir"] > 0
    ax.plot(cyc.loc[long_m, "date"], st[long_m], color="#2a9d8f", lw=1.0, label="ST long", zorder=3)
    ax.plot(cyc.loc[~long_m, "date"], st[~long_m], color="#e76f51", lw=1.0, label="ST short", zorder=3)
    # Yearly ORB bands (step by year)
    for y, g in cyc.groupby("year"):
        if g["or_high"].notna().any():
            oh = float(g["or_high"].iloc[-1])
            ol = float(g["or_low"].iloc[-1])
            ax.hlines(oh, g["date"].iloc[0], g["date"].iloc[-1], colors="#4c78a8", lw=0.85, linestyles="--", alpha=0.7)
            ax.hlines(ol, g["date"].iloc[0], g["date"].iloc[-1], colors="#4c78a8", lw=0.85, linestyles=":", alpha=0.7)
    # Mark EMA 8/21 crosses
    ups = cyc[cyc["ema8_x_21_up"]]
    dns = cyc[cyc["ema8_x_21_dn"]]
    if len(ups):
        ax.scatter(ups["date"], ups["close"], marker="^", s=28, color="#2a9d8f", zorder=6, label="EMA8×21 up")
    if len(dns):
        ax.scatter(dns["date"], dns["close"], marker="v", s=28, color="#e76f51", zorder=6, label="EMA8×21 dn")
    ax.set_title(title, fontsize=11)
    ax.set_xlim(CYCLE_START, CYCLE_END)
    _style_dates(ax)
    if show_legend:
        ax.legend(loc="upper left", fontsize=7, ncol=3, frameon=False)


def chart_top1(df: pd.DataFrame, ticker: str, name: str) -> Path:
    cyc = clip_cycle(df)
    fig, axes = plt.subplots(2, 1, figsize=(13.5, 8.2), sharex=True, gridspec_kw={"height_ratios": [3.2, 1.1]})
    plot_name_panel(axes[0], cyc, "%s (%s) — market cycle 2022-10-12 → 2026-10-12" % (name, ticker))
    # Signal ribbons
    ax = axes[1]
    ax.fill_between(cyc["date"], 0, 1, where=cyc["above_sma150"].fillna(False), color="#e9c46a", alpha=0.55, label=">SMA150", transform=ax.get_xaxis_transform())
    ax.fill_between(cyc["date"], 0, 1, where=cyc["ema_stack_bull"].fillna(False), color="#2a9d8f", alpha=0.35, label="EMA stack bull", transform=ax.get_xaxis_transform())
    ax.fill_between(cyc["date"], 0, 1, where=(cyc["st_dir"] > 0), color="#264653", alpha=0.25, label="ST long", transform=ax.get_xaxis_transform())
    ax.fill_between(cyc["date"], 0, 1, where=(cyc["yorb_regime"] == "push_up"), color="#4c78a8", alpha=0.35, label="YORB push-up", transform=ax.get_xaxis_transform())
    ax.set_yticks([])
    ax.set_ylabel("regimes")
    ax.legend(loc="upper left", fontsize=7, ncol=4, frameon=False)
    ax.set_xlim(CYCLE_START, CYCLE_END)
    _style_dates(ax)
    fig.suptitle("Top-1 biotech trend signals (SMA150 · Yearly ORB · EMA 8/21/55 · ATR SuperTrend)", fontsize=12, y=0.995)
    fig.tight_layout()
    path = CHARTS / ("top1_%s_cycle.png" % ticker)
    fig.savefig(path, dpi=140, bbox_inches="tight")
    plt.close(fig)
    return path


def chart_top3(frames: Dict[str, pd.DataFrame], meta: Sequence[Tuple[str, str]]) -> Path:
    fig, axes = plt.subplots(3, 1, figsize=(13.5, 11.5), sharex=True)
    for ax, (tk, name) in zip(axes, meta):
        plot_name_panel(ax, clip_cycle(frames[tk]), "%s (%s)" % (name, tk), show_legend=(ax is axes[0]))
    fig.suptitle("Top-3 biotechs by market cap — 4y market cycle (SPX trough 2022-10-12 → 2026-10-12)", fontsize=12, y=0.995)
    fig.tight_layout()
    path = CHARTS / "top3_cycle_panel.png"
    fig.savefig(path, dpi=140, bbox_inches="tight")
    plt.close(fig)
    return path


def chart_top20(basket: pd.DataFrame, frames: Dict[str, pd.DataFrame], ranked: pd.DataFrame) -> Path:
    cyc = clip_cycle(basket)
    fig = plt.figure(figsize=(14, 10.5))
    gs = fig.add_gridspec(3, 1, height_ratios=[2.4, 1.4, 1.6], hspace=0.28)
    ax0 = fig.add_subplot(gs[0])
    plot_name_panel(ax0, cyc, "Equal-weight Top-20 biotech index (rebased 100 at cycle start)")
    # Normalized individual lines faint
    ax1 = fig.add_subplot(gs[1], sharex=ax0)
    for tk in list(frames.keys())[:20]:
        d = clip_cycle(frames[tk])
        if d.empty:
            continue
        norm = d["close"] / float(d["close"].iloc[0]) * 100.0
        ax1.plot(d["date"], norm, lw=0.7, alpha=0.55, label=tk)
    ax1.axhline(100, color="#999", lw=0.6)
    ax1.set_ylabel("rebased 100")
    ax1.set_title("Top-20 members (each rebased to 100 at cycle start)")
    ax1.legend(loc="upper left", fontsize=6, ncol=5, frameon=False)
    _style_dates(ax1)
    # YoY bar chart for latest complete-ish year + cycle
    ax2 = fig.add_subplot(gs[2])
    plot = ranked.sort_values("cycle_4y", ascending=True)
    colors = ["#2a9d8f" if v >= 0 else "#e76f51" for v in plot["cycle_4y"]]
    ax2.barh(plot["ticker"], plot["cycle_4y"] * 100.0, color=colors, height=0.7)
    ax2.axvline(0, color="#333", lw=0.7)
    ax2.set_xlabel("Cycle total return % (2022-10-12 → 2026-10-12)")
    ax2.set_title("Top-20 cycle returns")
    fig.suptitle("Top-20 biotechs — trends on the post-2022 bear trough market cycle", fontsize=12, y=0.995)
    path = CHARTS / "top20_cycle_overview.png"
    fig.savefig(path, dpi=140, bbox_inches="tight")
    plt.close(fig)
    return path


def chart_yoy_table(ranked: pd.DataFrame) -> Path:
    years = [c for c in ranked.columns if c.isdigit()]
    fig, ax = plt.subplots(figsize=(13.5, 8.5))
    ax.axis("off")
    cols = ["rank", "ticker", "name", "mcap_b"] + years + ["cycle_4y"]
    show = ranked[cols].copy()
    for c in years + ["cycle_4y"]:
        show[c] = show[c].map(lambda x: "—" if pd.isna(x) else "%+.1f%%" % (100 * x))
    show["mcap_b"] = show["mcap_b"].map(lambda x: "%.1f" % x)
    table = ax.table(
        cellText=show.values,
        colLabels=["#", "Ticker", "Name", "MCap $B"] + years + ["Cycle 4y"],
        loc="center",
        cellLoc="center",
    )
    table.auto_set_font_size(False)
    table.set_fontsize(8)
    table.scale(1.05, 1.35)
    ax.set_title("Biotech YoY returns (adj) — market-cap top 20 · cycle 2022-10-12 → 2026-10-12", pad=16)
    path = CHARTS / "top20_yoy_returns_table.png"
    fig.savefig(path, dpi=140, bbox_inches="tight")
    plt.close(fig)
    return path


def write_report(ranked: pd.DataFrame, signals: pd.DataFrame, chart_paths: List[Path]) -> str:
    lines = [
        "# Biotech trend cycle study",
        "",
        "Research only. Pure-play biotech ranked by market cap (Dec 2026).",
        "Chart window anchored on the **S&P 500 2022 bear-market trough** "
        "(`2022-10-12` → `2026-10-12`, exactly four years). Prefer market cycle over election cycle.",
        "",
        "Signals: SMA150 · Yearly ORB (Jan–Mar range) · EMA 8/21/55 stack + 8×21 crosses · ATR SuperTrend (14, 3.0).",
        "",
        "## Top 3 (market cap)",
        "",
        "| rank | ticker | name | cycle 4y | 2023 | 2024 | 2025 | 2026 YTD | >SMA150 | ST | EMA stack | YORB |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for _, r in ranked.head(3).iterrows():
        sig = signals[signals["ticker"] == r["ticker"]].iloc[0]
        lines.append(
            "| %d | %s | %s | %+.1f%% | %s | %s | %s | %s | %s | %s | %s | %s |"
            % (
                int(r["rank"]),
                r["ticker"],
                r["name"],
                100 * r["cycle_4y"],
                "—" if pd.isna(r.get("2023")) else "%+.1f%%" % (100 * r["2023"]),
                "—" if pd.isna(r.get("2024")) else "%+.1f%%" % (100 * r["2024"]),
                "—" if pd.isna(r.get("2025")) else "%+.1f%%" % (100 * r["2025"]),
                "—" if pd.isna(r.get("2026")) else "%+.1f%%" % (100 * r["2026"]),
                "above" if sig["above_sma150"] else "below",
                "long" if sig["st_dir"] and sig["st_dir"] > 0 else "short",
                "bull" if sig["ema_stack_bull"] else "no",
                sig["yorb_regime"],
            )
        )
    lines += [
        "",
        "## Trend durations (cycle window, trading days)",
        "",
        "| ticker | SMA150 avg/max bull | current SMA run | ST avg/max long | current ST run | EMA stack avg/max | current EMA run | YORB max push |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for _, s in signals.iterrows():
        if s["ticker"] not in set(ranked.head(3)["ticker"]) and s["ticker"] != "EW20":
            continue
        lines.append(
            "| %s | %.0f / %s | %+d | %.0f / %s | %+d | %.0f / %s | %+d | %s |"
            % (
                s["ticker"],
                s["sma150_avg_bull_run"] or 0,
                s["sma150_max_bull_run"],
                int(s["sma150_current_run_days"] or 0),
                s["st_avg_long_run"] or 0,
                s["st_max_long_run"],
                int(s["st_current_run_days"] or 0),
                s["ema_avg_bull_run"] or 0,
                s["ema_max_bull_run"],
                int(s["ema_current_stack_run"] or 0),
                s["yorb_max_push_run"],
            )
        )
    # Best cycle performers in the book
    best = ranked.sort_values("cycle_4y", ascending=False).head(5)
    lines += ["", "## Best cycle returns inside the top-20 book", ""]
    for _, r in best.iterrows():
        lines.append("- **%s** %s: %+.1f%% over the 4y cycle" % (r["ticker"], r["name"], 100 * r["cycle_4y"]))
    lines += ["", "## Charts (no zip)", ""]
    for p in chart_paths:
        lines.append("- `%s`" % p.relative_to(REPO))
    lines += ["", "Hub: `%s`" % OUT.relative_to(REPO), ""]
    text = "\n".join(lines)
    (OUT / "SUMMARY.md").write_text(text, encoding="utf-8")
    (OUT / "report.md").write_text(text, encoding="utf-8")
    return text


def run(email: bool = True) -> dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    _progress("cycle window %s → %s" % (CYCLE_START.date(), CYCLE_END.date()))

    frames: Dict[str, pd.DataFrame] = {}
    rows = []
    sig_rows = []
    for i, (tk, name, mcap) in enumerate(TOP20, 1):
        _progress("fetch %d/20 %s" % (i, tk))
        try:
            raw = fetch_yahoo(tk)
            df = enrich(raw)
            frames[tk] = df
            yoy = yoy_returns(df)
            row = {"rank": i, "ticker": tk, "name": name, "mcap_b": mcap, **yoy}
            rows.append(row)
            sig = signal_summary(df)
            sig["ticker"] = tk
            sig["name"] = name
            sig_rows.append(sig)
            df.to_csv(OUT / ("prices_%s.csv" % tk), index=False)
        except Exception as exc:  # noqa: BLE001
            _progress("FAIL %s: %s" % (tk, exc))

    if len(frames) < 10:
        raise RuntimeError("too few tickers loaded: %d" % len(frames))

    ranked = pd.DataFrame(rows)
    # ensure year columns
    for y in ("2022", "2023", "2024", "2025", "2026", "cycle_4y"):
        if y not in ranked.columns:
            ranked[y] = np.nan
    ranked.to_csv(OUT / "yoy_returns.csv", index=False)

    signals = pd.DataFrame(sig_rows)
    signals.to_csv(OUT / "signal_summary.csv", index=False)

    _progress("build EW basket")
    basket = build_ew_basket(frames)
    basket.to_csv(OUT / "ew20_basket.csv", index=False)
    ew_sig = signal_summary(basket)
    ew_sig["ticker"] = "EW20"
    ew_sig["name"] = "Equal-weight Top20"
    signals = pd.concat([signals, pd.DataFrame([ew_sig])], ignore_index=True)
    signals.to_csv(OUT / "signal_summary.csv", index=False)

    _progress("charts")
    top3_meta = [(t, n) for t, n, _ in TOP20[:3] if t in frames]
    paths = [
        chart_top20(basket, frames, ranked),
        chart_yoy_table(ranked),
        chart_top3(frames, top3_meta),
        chart_top1(frames[TOP20[0][0]], TOP20[0][0], TOP20[0][1]),
    ]
    # Extra individual top-3 detail charts (still PNGs, no zip)
    for tk, name, _ in TOP20[:3]:
        if tk in frames and tk != TOP20[0][0]:
            paths.append(chart_top1(frames[tk], tk, name))

    report = write_report(ranked, signals, paths)
    findings = {
        "n_loaded": len(frames),
        "cycle_start": str(CYCLE_START.date()),
        "cycle_end": str(CYCLE_END.date()),
        "top1": TOP20[0][0],
        "top3": [t for t, _, _ in TOP20[:3]],
        "best_cycle": ranked.sort_values("cycle_4y", ascending=False).iloc[0]["ticker"] if ranked["cycle_4y"].notna().any() else None,
        "charts": [str(p) for p in paths],
    }
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "findings": findings}, indent=2), encoding="utf-8")

    # Email body
    top3_lines = []
    for _, r in ranked.head(3).iterrows():
        top3_lines.append(
            "%d. %s (%s): cycle %+.1f%% | 2024 %s | 2025 %s | 2026 %s"
            % (
                int(r["rank"]),
                r["ticker"],
                r["name"],
                100 * r["cycle_4y"] if pd.notna(r["cycle_4y"]) else float("nan"),
                "—" if pd.isna(r.get("2024")) else "%+.1f%%" % (100 * r["2024"]),
                "—" if pd.isna(r.get("2025")) else "%+.1f%%" % (100 * r["2025"]),
                "—" if pd.isna(r.get("2026")) else "%+.1f%%" % (100 * r["2026"]),
            )
        )
    body = "\n".join(
        [
            "Biotech trend cycle study complete.",
            "",
            "Window: S&P 500 bear trough 2022-10-12 → 2026-10-12 (4y market cycle).",
            "Universe: top 20 pure-play biotech by market cap (US/ADR).",
            "Signals: SMA150, yearly ORB, EMA 8/21/55, ATR SuperTrend.",
            "",
            "Top 3:",
            *top3_lines,
            "",
            "Best cycle return in book: %s" % findings["best_cycle"],
            "Hub: %s" % OUT,
            "Charts attached as PNGs (no zip).",
            "",
            report[:3500],
        ]
    )
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")

    log_run(
        run_class="pandas",
        variant_slug="biotech_trend_cycle_study",
        instrument="BIOTECH",
        hub_path=str(OUT.relative_to(REPO)),
        replay_start=str(CYCLE_START.date()),
        replay_end=str(CYCLE_END.date()),
        meta={"n": len(frames), "top1": TOP20[0][0], "charts": len(paths)},
        notes="biotech YoY + SMA150/YORB/EMA/ST cycle charts",
    )

    if email:
        # Resend attachment limits — send in batches of ~3 PNGs
        try:
            batch1 = paths[:3]
            send_email(
                subject="potions: biotech top20/top3/top1 trend cycle charts (1/2)",
                body=body,
                attachments=batch1,
            )
            _progress("email 1/2 sent (%d png)" % len(batch1))
            if len(paths) > 3:
                send_email(
                    subject="potions: biotech top20/top3/top1 trend cycle charts (2/2)",
                    body="Remaining biotech cycle PNGs (no zip).\nHub: %s\n" % OUT,
                    attachments=paths[3:],
                )
                _progress("email 2/2 sent (%d png)" % len(paths[3:]))
        except Exception as exc:  # noqa: BLE001
            _progress("email FAILED: %s" % exc)
            raise

    return findings


def main() -> None:
    ap = argparse.ArgumentParser(description="Biotech top-20 trend cycle study")
    ap.add_argument("--email", action="store_true", help="Email PNG charts on completion")
    ap.add_argument("--no-email", action="store_true")
    args = ap.parse_args()
    email = bool(args.email) and not args.no_email
    if not args.email and not args.no_email:
        email = True  # default on for this research job
    try:
        findings = run(email=email)
        _progress("done %s" % json.dumps(findings))
    except Exception:
        err = traceback.format_exc()
        _progress(err)
        (OUT / "EMAIL.txt").write_text("Biotech trend cycle study FAILED\n\n%s\n" % err, encoding="utf-8")
        try:
            send_email(subject="potions: biotech trend cycle FAILED", body=err[-4000:])
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
