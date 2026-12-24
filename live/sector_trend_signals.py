"""Multi-sector BUY / SELL / ACCUMULATE trend signals.

Reuses the biotech trend-cycle indicators (SMA150 regime, Yearly ORB, EMA
8/21/55 stack, ATR SuperTrend 14/3.0) and the BUY/SELL/ACCUMULATE classifier
across the expanded basket catalog (``sector_baskets_catalog``): legacy
thematic sleeves + US GICS / Canada / ETF / FX baskets, ticker-deduped.

Each basket emits a per-name action, an equal-weight basket action, and a Top-1 /
Top-3 call. The daily email highlights the **Top-10** non-crypto baskets by
action score and **always keeps the crypto** sleeve (sentiment + halving).

Research only. Not live orders.

  python -m live.sector_trend_signals --email
  python -m live.sector_trend_signals --sector tech --sector us_semis --email
  python -m live.sector_trend_signals --refresh --no-email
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

from .biotech_trend_cycle_study import (
    CYCLE_END,
    CYCLE_START,
    build_ew_basket,
    clip_cycle,
    enrich,
    fetch_yahoo,
    plot_name_panel,
    signal_summary,
)
from .biotech_trend_signals import classify_action
from . import crypto_sentiment
from .notify_email import send_email
from .run_ledger import log_run
from .sector_baskets_catalog import SECTORS

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "sector_trend_signals"

# Email focuses on the Top-N non-crypto baskets by action score; crypto is always kept.
EMAIL_TOP_N = 10
ACTION_SCORE = {"BUY": 3.0, "ACCUMULATE": 2.0, "HOLD": 1.0, "SELL": 0.0}

ACTION_COLORS = {
    "BUY": "#1a7f37",
    "ACCUMULATE": "#9a6700",
    "SELL": "#cf222e",
    "HOLD": "#57606a",
}

# Halving dates and block rewards: bitcoin.org/en/halving.
# Days-to-peak, peak multiple, and post-peak drawdown: Wells Fargo Investment
# Institute, daily data through 2026-06-30. The 2028 date is an estimate for
# block 1,050,000 at a 10-minute block time; the block number is fixed, the day is not.
BTC_HALVINGS = (
    {"date": "2012-11-28", "block": 210000, "reward": "50 to 25", "days_to_peak": 366, "multiple": 92.1, "drawdown": -0.84},
    {"date": "2016-07-09", "block": 420000, "reward": "25 to 12.5", "days_to_peak": 525, "multiple": 29.3, "drawdown": -0.83},
    {"date": "2020-05-11", "block": 630000, "reward": "12.5 to 6.25", "days_to_peak": 547, "multiple": 7.8, "drawdown": -0.77},
    {"date": "2024-04-20", "block": 840000, "reward": "6.25 to 3.125", "days_to_peak": 534, "multiple": 1.9, "drawdown": -0.53},
)
BTC_NEXT_HALVING = pd.Timestamp("2028-04-12")
BTC_NEXT_BLOCK = 1050000
BTC_NEXT_REWARD = "3.125 to 1.5625"


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _sector_dir(key: str) -> Path:
    d = OUT / key
    (d / "charts").mkdir(parents=True, exist_ok=True)
    return d


def _load_or_fetch(key: str, ticker: str, refresh: bool) -> pd.DataFrame:
    cache = _sector_dir(key) / ("prices_%s.csv" % ticker.replace(".", "_").replace("-", "_"))
    if cache.exists() and not refresh:
        df = pd.read_csv(cache, parse_dates=["date"])
        need = {"sma150", "ema_stack_bull", "st_dir", "yorb_regime", "ema8_x_21_up"}
        if need.issubset(df.columns) and len(df) > 160:
            return df
    raw = fetch_yahoo(ticker)
    df = enrich(raw)
    df.to_csv(cache, index=False)
    return df


def _halving_status(btc: pd.DataFrame) -> Dict:
    """Where the latest BTC bar sits in the published halving cycle."""
    last_dt = pd.Timestamp(btc["date"].iloc[-1])
    last_px = float(btc["close"].iloc[-1])
    halving = pd.Timestamp(BTC_HALVINGS[-1]["date"])
    since = btc.loc[btc["date"] >= halving]
    peak_dt = pd.Timestamp(since.loc[since["close"].idxmax(), "date"]) if len(since) else last_dt
    peak_px = float(since["close"].max()) if len(since) else last_px
    days_since = int((last_dt - halving).days)
    days_to_next = int((BTC_NEXT_HALVING - last_dt).days)
    window_lo = min(h["days_to_peak"] for h in BTC_HALVINGS)
    window_hi = max(h["days_to_peak"] for h in BTC_HALVINGS)
    if days_since < 0:
        phase = "before the latest halving"
    elif days_since <= window_hi:
        phase = "inside the historical peak window, %d to %d days after a halving" % (window_lo, window_hi)
    else:
        phase = "past the historical peak window (%d to %d days after a halving)" % (window_lo, window_hi)
    return {
        "asof": str(last_dt.date()),
        "last_close": last_px,
        "days_since_halving": days_since,
        "days_to_next": days_to_next,
        "peak_date": str(peak_dt.date()),
        "peak_close": peak_px,
        "drawdown_from_peak": (last_px / peak_px - 1.0) if peak_px else None,
        "phase": phase,
        "peak_window_days": (window_lo, window_hi),
    }


def _chart_halving_cycle(btc: pd.DataFrame, eth: Optional[pd.DataFrame]) -> Path:
    """Full fetched history for BTC and ETH, with halving lines on a log scale."""
    panels = [("Bitcoin (BTC-USD)", btc)]
    if eth is not None and not eth.empty:
        panels.append(("Ethereum (ETH-USD)", eth))
    fig, axes = plt.subplots(len(panels), 1, figsize=(12.5, 4.4 * len(panels)), sharex=True)
    axes = np.atleast_1d(axes)
    for ax, (title, df) in zip(axes, panels):
        ax.plot(df["date"], df["close"], color="#1b1b1b", lw=1.2, label="Close", zorder=5)
        ax.plot(df["date"], df["sma150"], color="#e9c46a", lw=1.05, label="SMA150")
        long_m = df["st_dir"] > 0
        ax.plot(df.loc[long_m, "date"], df.loc[long_m, "supertrend"], color="#2a9d8f", lw=0.9, label="ST long")
        ax.plot(df.loc[~long_m, "date"], df.loc[~long_m, "supertrend"], color="#e76f51", lw=0.9, label="ST short")
        ax.set_yscale("log")
        ymin, ymax = float(df["close"].min()), float(df["close"].max())
        for h in BTC_HALVINGS:
            ts = pd.Timestamp(h["date"])
            if ts < df["date"].iloc[0] or ts > df["date"].iloc[-1]:
                continue
            ax.axvline(ts, color="#6f42c1", lw=1.0, ls="--", zorder=2)
            ax.text(ts, ymax, "  halving %s" % h["date"][:4], color="#6f42c1", fontsize=8, va="top")
            # Historical peak window: halving through the published days-to-peak for that cycle.
            ax.axvspan(ts, ts + pd.Timedelta(days=int(h["days_to_peak"])), color="#6f42c1", alpha=0.08, zorder=0)
        ax.set_title(title, fontsize=11)
        ax.set_ylabel("price (log)")
        ax.grid(True, alpha=0.25, which="both")
        ax.legend(loc="upper left", fontsize=7, ncol=4, frameon=False)
        ax.set_ylim(ymin * 0.8, ymax * 1.15)
    axes[-1].xaxis.set_major_locator(mdates.MonthLocator(bymonth=[1, 7]))
    axes[-1].xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    axes[-1].tick_params(axis="x", labelsize=8, rotation=30)
    fig.suptitle(
        "Halving cycle — purple lines are the 2020 and 2024 halvings; the band is that cycle's published peak window. Next estimate ~%s (block %s)."
        % (BTC_NEXT_HALVING.date(), f"{BTC_NEXT_BLOCK:,}"),
        fontsize=10,
        y=0.995,
    )
    fig.tight_layout(rect=(0, 0, 1, 0.97))
    path = _sector_dir("crypto") / "charts" / "btc_halving_cycle.png"
    fig.savefig(path, dpi=140, bbox_inches="tight")
    plt.close(fig)
    return path


def _write_halving_note(status: Dict) -> None:
    lines = [
        "# Bitcoin halving cycle",
        "",
        "The block subsidy halves every 210,000 blocks, about four years. Dates and rewards are from [bitcoin.org/en/halving](https://bitcoin.org/en/halving). Days from halving to peak, the peak multiple, and the drawdown after the peak are from Wells Fargo Investment Institute (daily data through 2026-06-30). The next halving is block 1,050,000. A 10-minute block time puts that near %s; the day moves if blocks run fast or slow."
        % BTC_NEXT_HALVING.date(),
        "",
        "| Halving | Block | Reward (BTC) | Days to peak | Peak vs halving | Drawdown after peak |",
        "|---|---:|---|---:|---:|---:|",
    ]
    for h in BTC_HALVINGS:
        lines.append(
            "| %s | %s | %s | %d | %.1fx | %.0f%% |"
            % (h["date"], f"{h['block']:,}", h["reward"], h["days_to_peak"], h["multiple"], 100 * h["drawdown"])
        )
    lines.append("| ~%s (estimate) | %s | %s | — | — | — |" % (BTC_NEXT_HALVING.date(), f"{BTC_NEXT_BLOCK:,}", BTC_NEXT_REWARD))
    dd = status.get("drawdown_from_peak")
    lines += [
        "",
        "On the Yahoo BTC-USD series, as of %s: %d days after the 2024-04-20 halving, %s. The highest close since that halving is %.0f on %s. The latest close is %.0f, %s that high. The estimated next halving is %d days out."
        % (
            status["asof"],
            status["days_since_halving"],
            status["phase"],
            status["peak_close"],
            status["peak_date"],
            status["last_close"],
            ("%+.0f%% from" % (100 * dd)) if dd is not None else "versus",
            status["days_to_next"],
        ),
        "",
        "This is the published cycle, not a price target. The gain after each halving has been smaller than the one before.",
        "",
    ]
    (_sector_dir("crypto") / "HALVING.md").write_text("\n".join(lines), encoding="utf-8")


def _chart_sector_overview(key: str, label: str, basket: pd.DataFrame, frames: Dict[str, pd.DataFrame], ranked: pd.DataFrame, action: str) -> Path:
    cyc = clip_cycle(basket)
    fig = plt.figure(figsize=(14, 10.0))
    gs = fig.add_gridspec(3, 1, height_ratios=[2.4, 1.3, 1.6], hspace=0.30)
    ax0 = fig.add_subplot(gs[0])
    plot_name_panel(ax0, cyc, "%s — equal-weight basket (rebased 100). Signal: %s" % (label, action))
    if key == "crypto":
        for h in BTC_HALVINGS:
            ts = pd.Timestamp(h["date"])
            if CYCLE_START <= ts <= CYCLE_END:
                ax0.axvline(ts, color="#6f42c1", lw=1.0, ls="--", zorder=1)
                ax0.text(ts, ax0.get_ylim()[1], " halving", color="#6f42c1", fontsize=7, va="top")
    ax1 = fig.add_subplot(gs[1], sharex=ax0)
    for tk in list(frames.keys()):
        d = clip_cycle(frames[tk])
        if d.empty:
            continue
        norm = d["close"] / float(d["close"].iloc[0]) * 100.0
        ax1.plot(d["date"], norm, lw=0.7, alpha=0.55, label=tk)
    ax1.axhline(100, color="#999", lw=0.6)
    ax1.set_ylabel("rebased 100")
    ax1.set_title("Members (rebased to 100 at cycle start)")
    ax1.legend(loc="upper left", fontsize=6, ncol=6, frameon=False)
    ax1.xaxis.set_major_locator(mdates.MonthLocator(bymonth=[1, 4, 7, 10]))
    ax1.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    ax1.tick_params(axis="x", labelsize=8, rotation=30)
    ax1.grid(True, alpha=0.25)
    ax2 = fig.add_subplot(gs[2])
    plot = ranked.dropna(subset=["cycle_4y"]).sort_values("cycle_4y")
    colors = ["#2a9d8f" if v >= 0 else "#e76f51" for v in plot["cycle_4y"]]
    ax2.barh(plot["ticker"], plot["cycle_4y"] * 100.0, color=colors, height=0.7)
    ax2.axvline(0, color="#333", lw=0.7)
    ax2.set_xlabel("Cycle total return %% (%s to %s)" % (CYCLE_START.date(), CYCLE_END.date()))
    ax2.set_title("Cycle returns")
    fig.suptitle("%s trend signals (SMA150 · Yearly ORB · EMA 8/21/55 · ATR SuperTrend)" % label, fontsize=12, y=0.995)
    path = _sector_dir(key) / "charts" / "overview.png"
    fig.savefig(path, dpi=135, bbox_inches="tight")
    plt.close(fig)
    return path


def run_sector(key: str, refresh: bool) -> Dict:
    spec = SECTORS[key]
    label = str(spec["label"])
    names: List[Tuple[str, str, float]] = list(spec["names"])  # type: ignore[arg-type]
    frames: Dict[str, pd.DataFrame] = {}
    rows: List[Dict] = []
    ranked_rows: List[Dict] = []
    ranked_order = sorted(names, key=lambda n: -n[2])
    rank_of = {tk: i for i, (tk, _, _) in enumerate(ranked_order, 1)}
    for tk, name, mcap in names:
        _progress("  [%s] load %s" % (key, tk))
        try:
            df = _load_or_fetch(key, tk, refresh=refresh)
            frames[tk] = df
            act = classify_action(df)
            sig = signal_summary(df)
            cyc = clip_cycle(df)
            cyc_ret = float(cyc["close"].iloc[-1] / cyc["close"].iloc[0] - 1.0) if len(cyc) >= 2 else np.nan
            rows.append(
                {
                    "sector": key,
                    "sector_label": label,
                    "scope": "member",
                    "rank": rank_of[tk],
                    "ticker": tk,
                    "name": name,
                    "mcap_b": mcap,
                    **act,
                    "sma150_current_run_days": sig.get("sma150_current_run_days"),
                    "st_current_run_days": sig.get("st_current_run_days"),
                }
            )
            ranked_rows.append({"ticker": tk, "name": name, "cycle_4y": cyc_ret})
        except Exception as exc:  # noqa: BLE001
            _progress("  [%s] FAIL %s: %s" % (key, tk, exc))
            rows.append(
                {
                    "sector": key,
                    "sector_label": label,
                    "scope": "member",
                    "rank": rank_of.get(tk),
                    "ticker": tk,
                    "name": name,
                    "mcap_b": mcap,
                    "action": "HOLD",
                    "reason": "load failed: %s" % exc,
                    "bull_votes": 0,
                    "bear_votes": 0,
                }
            )
    if len(frames) < 2:
        raise RuntimeError("sector %s loaded too few tickers (%d)" % (key, len(frames)))

    basket = build_ew_basket(frames)
    act_ew = classify_action(basket)
    rows.append(
        {
            "sector": key,
            "sector_label": label,
            "scope": "basket",
            "rank": 0,
            "ticker": "EW_%s" % key.upper(),
            "name": "Equal-weight %s" % label,
            "mcap_b": np.nan,
            **act_ew,
        }
    )
    top = ranked_order[0]
    base_top1 = next((r for r in rows if r["ticker"] == top[0] and r["scope"] == "member"), None)
    if base_top1:
        rows.append({**base_top1, "scope": "top1"})
    for tk, _, _ in ranked_order[:3]:
        base = next((r for r in rows if r["ticker"] == tk and r["scope"] == "member"), None)
        if base:
            rows.append({**base, "scope": "top3"})

    ranked = pd.DataFrame(ranked_rows)
    sdir = _sector_dir(key)
    overview = _chart_sector_overview(key, label, basket, frames, ranked, act_ew["action"])
    cycle_chart = None
    halving = None
    sentiment = None
    if key == "crypto" and "BTC-USD" in frames:
        halving = _halving_status(frames["BTC-USD"])
        cycle_chart = _chart_halving_cycle(frames["BTC-USD"], frames.get("ETH-USD"))
        _write_halving_note(halving)
        try:
            sentiment = crypto_sentiment.build_sentiment()
        except Exception:
            sentiment = None
    basket.to_csv(sdir / "ew_basket.csv", index=False)
    sigs = pd.DataFrame(rows)
    sigs.to_csv(sdir / "signals.csv", index=False)
    return {
        "key": key,
        "label": label,
        "signals": sigs,
        "basket_action": act_ew,
        "overview_chart": overview,
        "n_loaded": len(frames),
        "frames": frames,
        "cycle_chart": cycle_chart,
        "halving": halving,
        "sentiment": sentiment,
    }


def _cid(ticker: str) -> str:
    return "acc_" + "".join(ch if ch.isalnum() else "_" for ch in ticker)


def _chart_accumulate_18m(df: pd.DataFrame, ticker: str, name: str) -> Path:
    """Last 18 calendar months: close, SMA150, EMA 8/21/55, ATR SuperTrend."""
    last = pd.Timestamp(df["date"].iloc[-1])
    start = last - pd.DateOffset(months=18)
    win = df.loc[df["date"] >= start].copy()
    if len(win) < 40:
        win = df.tail(380).copy()
    fig, ax = plt.subplots(figsize=(10.2, 4.1))
    ax.plot(win["date"], win["close"], color="#1b1b1b", lw=1.35, label="Close", zorder=5)
    ax.plot(win["date"], win["sma150"], color="#e9c46a", lw=1.15, label="SMA150")
    ax.plot(win["date"], win["ema8"], color="#2a9d8f", lw=0.8, label="EMA8")
    ax.plot(win["date"], win["ema21"], color="#264653", lw=0.8, label="EMA21")
    ax.plot(win["date"], win["ema55"], color="#8ab17d", lw=0.8, label="EMA55")
    long_m = win["st_dir"] > 0
    ax.plot(win.loc[long_m, "date"], win.loc[long_m, "supertrend"], color="#2a9d8f", lw=1.0, label="ST long")
    ax.plot(win.loc[~long_m, "date"], win.loc[~long_m, "supertrend"], color="#e76f51", lw=1.0, label="ST short")
    ax.set_title("%s (%s) — ACCUMULATE — last 18 months" % (name, ticker), fontsize=11)
    ax.set_xlim(win["date"].iloc[0], win["date"].iloc[-1])
    ax.xaxis.set_major_locator(mdates.MonthLocator(interval=2))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    ax.tick_params(axis="x", labelsize=8, rotation=30)
    ax.grid(True, alpha=0.25)
    ax.legend(loc="upper left", fontsize=7, ncol=4, frameon=False)
    ax.set_ylabel("price")
    fig.tight_layout()
    folder = OUT / "accumulate_18m"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / ("%s.png" % _cid(ticker))
    fig.savefig(path, dpi=120, bbox_inches="tight")
    plt.close(fig)
    return path


def _accumulate_charts(results: List[Dict]) -> List[Dict]:
    """One 18-month chart per name flagged ACCUMULATE in any sector."""
    charts: Dict[str, Dict] = {}
    order: List[str] = []
    for res in results:
        frames = res.get("frames") or {}
        mem = res["signals"]
        mem = mem[mem["scope"] == "member"]
        for _, row in mem.sort_values("rank").iterrows():
            if str(row.get("action")) != "ACCUMULATE":
                continue
            tk = str(row["ticker"])
            if tk not in charts:
                df = frames.get(tk)
                if df is None or df.empty:
                    continue
                path = _chart_accumulate_18m(df, tk, str(row.get("name") or tk))
                charts[tk] = {
                    "ticker": tk,
                    "name": str(row.get("name") or tk),
                    "sectors": [res["label"]],
                    "reason": str(row.get("reason") or ""),
                    "dist": row.get("dist_sma150_pct"),
                    "path": path,
                    "cid": _cid(tk),
                }
                order.append(tk)
            elif res["label"] not in charts[tk]["sectors"]:
                charts[tk]["sectors"].append(res["label"])
    _progress("accumulate 18m charts: %d" % len(order))
    return [charts[tk] for tk in order]


def _dashboard(results: List[Dict]) -> Path:
    n = len(results)
    cols = 2
    rowsn = (n + cols - 1) // cols
    fig, axes = plt.subplots(rowsn, cols, figsize=(14, 3.0 * rowsn))
    axes = np.atleast_1d(axes).ravel()
    for ax, res in zip(axes, results):
        basket = pd.read_csv(OUT / res["key"] / "ew_basket.csv", parse_dates=["date"])
        cyc = clip_cycle(basket)
        act = res["basket_action"]["action"]
        ax.plot(cyc["date"], cyc["close"], color="#1b1b1b", lw=1.2)
        ax.plot(cyc["date"], cyc["sma150"], color="#e9c46a", lw=1.0)
        long_m = cyc["st_dir"] > 0
        ax.plot(cyc.loc[long_m, "date"], cyc.loc[long_m, "supertrend"], color="#2a9d8f", lw=0.9)
        ax.plot(cyc.loc[~long_m, "date"], cyc.loc[~long_m, "supertrend"], color="#e76f51", lw=0.9)
        ax.set_title("%s — %s" % (res["label"], act), fontsize=9, color=ACTION_COLORS.get(act, "#333"))
        ax.xaxis.set_major_locator(mdates.MonthLocator(bymonth=[1, 7]))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%y-%m"))
        ax.tick_params(axis="x", labelsize=7, rotation=20)
        ax.tick_params(axis="y", labelsize=7)
        ax.grid(True, alpha=0.2)
    for ax in axes[len(results):]:
        ax.axis("off")
    fig.suptitle("Sector trend dashboard — equal-weight basket regimes (SMA150 · ATR SuperTrend)", fontsize=12, y=0.998)
    fig.tight_layout(rect=(0, 0, 1, 0.985))
    path = OUT / "dashboard.png"
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


def _badge(action: str) -> str:
    color = ACTION_COLORS.get(action, "#57606a")
    return (
        '<span style="display:inline-block;padding:2px 8px;border-radius:10px;'
        'background:%s;color:#fff;font-size:11px;font-weight:600;">%s</span>' % (color, action)
    )


def _fmt_pct(v) -> str:
    if v is None or (isinstance(v, float) and (np.isnan(v))):
        return "—"
    return "%+.1f%%" % (100 * float(v))


def _basket_score(res: Dict) -> float:
    """Rank score for Top-N email selection (higher = more attention)."""
    act = str(res["basket_action"].get("action") or "HOLD")
    base = ACTION_SCORE.get(act, 1.0)
    sig = res["signals"]
    mem = sig[sig["scope"] == "member"]
    if mem.empty:
        return base
    n = float(len(mem))
    buy_frac = float((mem["action"] == "BUY").sum()) / n
    acc_frac = float((mem["action"] == "ACCUMULATE").sum()) / n
    sell_frac = float((mem["action"] == "SELL").sum()) / n
    # Prefer baskets with constructive member mix; light cycle-return tiebreak if present.
    cycle = 0.0
    if "cycle_ret" in mem.columns:
        try:
            cycle = float(pd.to_numeric(mem["cycle_ret"], errors="coerce").mean() or 0.0)
        except Exception:
            cycle = 0.0
    return base + 0.5 * buy_frac + 0.35 * acc_frac - 0.25 * sell_frac + 0.05 * cycle


def select_email_results(results: List[Dict], top_n: int = EMAIL_TOP_N) -> List[Dict]:
    """Top-N non-crypto baskets by score, then crypto (always retained)."""
    crypto = [r for r in results if r.get("key") == "crypto"]
    others = [r for r in results if r.get("key") != "crypto"]
    ranked = sorted(others, key=_basket_score, reverse=True)
    top = ranked[: max(0, int(top_n))]
    # Preserve score order for top, crypto last.
    return top + crypto


def build_email_html(
    results: List[Dict],
    asof: str,
    accumulate: Optional[Sequence[Dict]] = None,
    all_results: Optional[Sequence[Dict]] = None,
) -> str:
    css = (
        "body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;"
        "color:#1b1b1b;font-size:14px;line-height:1.45;margin:0;padding:18px;background:#f6f8fa;}"
        ".card{background:#fff;border:1px solid #d0d7de;border-radius:10px;padding:14px 16px;margin:0 0 14px;}"
        "h1{font-size:19px;margin:0 0 4px;} h2{font-size:15px;margin:0 0 8px;}"
        ".muted{color:#656d76;font-size:12px;} table{border-collapse:collapse;width:100%;font-size:12.5px;}"
        "th,td{border-bottom:1px solid #eaeef2;padding:5px 8px;text-align:left;} th{color:#656d76;font-weight:600;}"
        ".pill{font-size:11px;color:#fff;border-radius:10px;padding:2px 8px;}"
        "img.chart{width:100%;max-width:680px;border:1px solid #eaeef2;border-radius:8px;margin-top:8px;}"
    )
    universe = list(all_results) if all_results is not None else list(results)
    overview_rows = []
    for res in universe:
        sig = res["signals"]
        mem = sig[sig["scope"] == "member"]
        top1 = sig[sig["scope"] == "top1"]
        counts = mem["action"].value_counts().to_dict() if len(mem) else {}
        top1_txt = ""
        if len(top1):
            r = top1.iloc[0]
            top1_txt = "%s %s" % (r["ticker"], _badge(str(r["action"])))
        starred = " ★" if res in results and res.get("key") != "crypto" else ""
        if res.get("key") == "crypto":
            starred = " (always kept)"
        overview_rows.append(
            "<tr><td><b>%s%s</b></td><td>%s</td><td>%s</td>"
            "<td>B %d · A %d · S %d · H %d</td></tr>"
            % (
                res["label"],
                starred,
                _badge(res["basket_action"]["action"]),
                top1_txt,
                int(counts.get("BUY", 0)),
                int(counts.get("ACCUMULATE", 0)),
                int(counts.get("SELL", 0)),
                int(counts.get("HOLD", 0)),
            )
        )
    parts = [
        "<!DOCTYPE html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>",
        "<style>%s</style></head><body>" % css,
        "<div class='card'>",
        "<h1>Sector trend signals — Top %d + crypto</h1>" % EMAIL_TOP_N,
        "<div class='muted'>As of %s · market-cycle window %s → %s · research only, not a live order.</div>"
        % (asof, CYCLE_START.date(), CYCLE_END.date()),
        "<p class='muted'>Pillars: SMA150 · Yearly ORB · EMA 8/21/55 · ATR SuperTrend (14, 3.0). "
        "Detail cards below are the <b>Top %d</b> non-crypto baskets by action score (★), "
        "plus <b>crypto</b> (sentiment + halving). Full universe listed in the table.</p>" % EMAIL_TOP_N,
        "<table><tr><th>Basket</th><th>Action</th><th>Top-1</th><th>Member mix</th></tr>",
        "".join(overview_rows),
        "</table></div>",
    ]
    # Per-sector detail cards
    for res in results:
        sig = res["signals"]
        mem = sig[sig["scope"] == "member"].sort_values("rank")
        buckets = []
        for act in ("BUY", "ACCUMULATE", "SELL", "HOLD"):
            tks = mem.loc[mem["action"] == act, "ticker"].tolist()
            if tks:
                buckets.append("%s: %s" % (_badge(act), ", ".join(tks)))
        body_rows = []
        for _, r in mem.iterrows():
            body_rows.append(
                "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td class='muted'>%s</td></tr>"
                % (
                    r.get("ticker", ""),
                    r.get("name", ""),
                    _badge(str(r.get("action", "HOLD"))),
                    _fmt_pct(r.get("dist_sma150_pct")),
                    str(r.get("reason", "")),
                )
            )
        parts.append(
            "<div class='card'><h2>%s &nbsp; %s</h2><div class='muted'>Equal-weight basket: %s</div><p>%s</p>"
            "<table><tr><th>Ticker</th><th>Name</th><th>Action</th><th>vs SMA150</th><th>Reason</th></tr>%s</table></div>"
            % (
                res["label"],
                _badge(res["basket_action"]["action"]),
                res["basket_action"].get("reason", ""),
                "<br>".join(buckets) or "—",
                "".join(body_rows),
            )
        )
    for res in results:
        if not res.get("halving") or not res.get("cycle_chart"):
            continue
        sent = res.get("sentiment")
        if sent:
            try:
                parts.append(crypto_sentiment.sentiment_html(sent))
            except Exception:
                pass
        h = res["halving"]
        rows = []
        for item in BTC_HALVINGS:
            rows.append(
                "<tr><td>%s</td><td>%s</td><td>%s</td><td>%d</td><td>%.1fx</td><td>%.0f%%</td></tr>"
                % (item["date"], f"{item['block']:,}", item["reward"], item["days_to_peak"], item["multiple"], 100 * item["drawdown"])
            )
        rows.append(
            "<tr><td>~%s</td><td>%s</td><td>%s</td><td>—</td><td>—</td><td>—</td></tr>"
            % (BTC_NEXT_HALVING.date(), f"{BTC_NEXT_BLOCK:,}", BTC_NEXT_REWARD)
        )
        parts.append(
            "<div class='card'><h2>Bitcoin halving cycle</h2>"
            "<p class='muted'>The subsidy halves every 210,000 blocks, about four years. "
            "Dates from bitcoin.org. Days to the peak, the multiple, and the later drawdown are from "
            "Wells Fargo Investment Institute through 2026-06-30. The shaded bands on the chart are those peak windows. "
            "The next halving is block 1,050,000, estimated near %s if blocks average 10 minutes.</p>"
            "<table><tr><th>Halving</th><th>Block</th><th>Reward</th><th>Days to peak</th><th>Multiple</th><th>Drawdown</th></tr>%s</table>"
            "<p>As of %s, Bitcoin is <b>%d days</b> after the 2024-04-20 halving, %s. "
            "Highest close since that halving: <b>%.0f</b> on %s. Latest close <b>%.0f</b> (%s that high). "
            "Estimated next halving is %d days out. The gain after each halving has been smaller than the one before. This is cycle history, not a price target.</p>"
            "<img class='chart' src='cid:btc_halving_cycle' alt='Bitcoin and Ethereum halving cycle'></div>"
            % (
                BTC_NEXT_HALVING.date(),
                "".join(rows),
                h["asof"],
                h["days_since_halving"],
                h["phase"],
                h["peak_close"],
                h["peak_date"],
                h["last_close"],
                _fmt_pct(h.get("drawdown_from_peak")),
                h["days_to_next"],
            )
        )
    acc = list(accumulate or [])
    parts.append(
        "<div class='card'><h2>ACCUMULATE — last 18 months</h2>"
        "<p class='muted'>One chart per name flagged ACCUMULATE. Window is the last 18 calendar months "
        "of adjusted price, with SMA150, EMA 8/21/55, and ATR SuperTrend.</p></div>"
    )
    if not acc:
        parts.append("<div class='card muted'>No ACCUMULATE names in this run.</div>")
    for item in acc:
        parts.append(
            "<div class='card'><h2>%s %s &nbsp; %s</h2>"
            "<div class='muted'>%s · vs SMA150 %s</div>"
            "<div class='muted'>%s</div>"
            "<img class='chart' src='cid:%s' alt='%s 18 month chart'></div>"
            % (
                item["ticker"],
                item["name"],
                _badge("ACCUMULATE"),
                ", ".join(item["sectors"]),
                _fmt_pct(item.get("dist")),
                item.get("reason") or "",
                item["cid"],
                item["ticker"],
            )
        )
    parts.append(
        "<div class='card muted'>Dashboard chart attached. ACCUMULATE charts above are the last 18 months. "
        "Hub: live/state/sector_trend_signals. "
        "Signals come from a fixed indicator rule, not a human or model view of fundamentals.</div></body></html>"
    )
    return "".join(parts)


def build_email_text(
    results: List[Dict],
    asof: str,
    accumulate: Optional[Sequence[Dict]] = None,
    all_results: Optional[Sequence[Dict]] = None,
) -> str:
    lines = [
        "Sector trend signals — Top %d + crypto — %s" % (EMAIL_TOP_N, asof),
        "Research only. Pillars: SMA150, Yearly ORB, EMA 8/21/55, ATR SuperTrend.",
        "Detail below = Top-%d non-crypto by action score + crypto always." % EMAIL_TOP_N,
        "",
    ]
    if all_results is not None:
        lines.append("Full universe basket actions:")
        for res in all_results:
            lines.append("  %s: %s" % (res["label"], res["basket_action"]["action"]))
        lines.append("")
        lines.append("Top %d + crypto detail:" % EMAIL_TOP_N)
        lines.append("")
    for res in results:
        sig = res["signals"]
        mem = sig[sig["scope"] == "member"]
        lines.append("%s — basket %s" % (res["label"], res["basket_action"]["action"]))
        for act in ("BUY", "ACCUMULATE", "SELL"):
            tks = mem.loc[mem["action"] == act, "ticker"].tolist()
            if tks:
                lines.append("  %s: %s" % (act, ", ".join(tks)))
        lines.append("")
    for res in results:
        sent = res.get("sentiment")
        if sent:
            stext = crypto_sentiment.sentiment_text(sent)
            if stext:
                lines.append("Crypto sentiment:")
                lines.extend(stext)
                lines.append("")
    for res in results:
        h = res.get("halving")
        if not h:
            continue
        lines.append(
            "Bitcoin halving cycle: %d days after 2024-04-20 (%s). Peak close since then %.0f on %s. Latest %.0f (%s). Next estimate %s, %d days out."
            % (
                h["days_since_halving"],
                h["phase"],
                h["peak_close"],
                h["peak_date"],
                h["last_close"],
                _fmt_pct(h.get("drawdown_from_peak")),
                BTC_NEXT_HALVING.date(),
                h["days_to_next"],
            )
        )
        lines.append("")
    acc = list(accumulate or [])
    lines.append("ACCUMULATE charts (last 18 months): %s" % (", ".join(item["ticker"] for item in acc) or "none"))
    lines.append("Hub: %s" % OUT)
    return "\n".join(lines)


def run_all(refresh: bool = False, only: Optional[Sequence[str]] = None) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    keys = [k for k in SECTORS if (not only or k in only)]
    _progress("sectors: %s" % ", ".join(keys))
    results: List[Dict] = []
    all_sigs: List[pd.DataFrame] = []
    for key in keys:
        _progress("== sector %s ==" % key)
        res = run_sector(key, refresh=refresh)
        results.append(res)
        all_sigs.append(res["signals"])
    combined = pd.concat(all_sigs, ignore_index=True)
    combined.to_csv(OUT / "signals.csv", index=False)
    email_results = select_email_results(results, top_n=EMAIL_TOP_N)
    _progress("email baskets: %s" % ", ".join(r["key"] for r in email_results))
    import shutil

    _progress("dashboard (all baskets → dashboard_all_baskets.png)")
    full_dash = _dashboard(results)
    shutil.copy2(full_dash, OUT / "dashboard_all_baskets.png")
    _progress("dashboard (Top-%d + crypto → dashboard.png)" % EMAIL_TOP_N)
    dash = _dashboard(email_results)
    accumulate = _accumulate_charts(results)
    for res in results:
        res.pop("frames", None)
    dates = []
    for df in all_sigs:
        if "last_date" in df.columns:
            for v in df["last_date"].dropna().tolist():
                sv = str(v)
                if len(sv) == 10 and sv[:4].isdigit():
                    dates.append(sv)
    asof = max(dates) if dates else str(pd.Timestamp.now(tz="America/New_York").date())
    email_tickers = set()
    for res in email_results:
        mem = res["signals"]
        mem = mem[mem["scope"] == "member"]
        email_tickers.update(mem["ticker"].astype(str).tolist())
    accumulate_email = [a for a in accumulate if a.get("ticker") in email_tickers]
    html = build_email_html(email_results, asof, accumulate_email, all_results=results)
    text = build_email_text(email_results, asof, accumulate_email, all_results=results)
    (OUT / "EMAIL.html").write_text(html, encoding="utf-8")
    (OUT / "EMAIL.txt").write_text(text, encoding="utf-8")
    top_keys = [r["key"] for r in email_results]
    findings = {
        "asof": asof,
        "n_baskets": len(results),
        "email_top_keys": top_keys,
        "sectors": {
            res["key"]: {
                "label": res["label"],
                "basket": res["basket_action"]["action"],
                "n": res["n_loaded"],
                "score": _basket_score(res),
                "counts": res["signals"][res["signals"]["scope"] == "member"]["action"].value_counts().to_dict(),
            }
            for res in results
        },
        "dashboard": str(dash),
        "accumulate_18m": [item["ticker"] for item in accumulate_email],
    }
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "findings": findings}, indent=2, default=str), encoding="utf-8")
    try:
        log_run(
            run_class="pandas",
            variant_slug="sector_trend_signals",
            instrument="EQUITIES_MULTISECTOR",
            hub_path=str(OUT.relative_to(REPO)),
            replay_start=str(CYCLE_START.date()),
            replay_end=str(CYCLE_END.date()),
            meta={"sectors": len(results), "email_top": top_keys, "asof": asof},
            notes="multi-basket BUY/SELL/ACCUMULATE; email Top-%d + crypto" % EMAIL_TOP_N,
        )
    except Exception as exc:  # noqa: BLE001
        _progress("ledger skip: %s" % exc)
    return {
        "results": email_results,
        "all_results": results,
        "findings": findings,
        "html": html,
        "text": text,
        "dashboard": dash,
        "accumulate_charts": [item["path"] for item in accumulate_email],
        "cycle_charts": [res["cycle_chart"] for res in email_results if res.get("cycle_chart")],
        "asof": asof,
    }


def send_signal_email(payload: Dict, to: Optional[str] = None) -> str:
    subject = "Sector signals %s — %s" % (
        payload["asof"],
        " · ".join(
            "%s %s" % (res["label"].split(" ")[0], res["basket_action"]["action"]) for res in payload["results"]
        )[:140],
    )
    attachments = [payload["dashboard"]] + list(payload.get("cycle_charts") or []) + list(payload.get("accumulate_charts") or [])
    return send_email(
        subject=subject,
        body=payload["text"],
        html=payload["html"],
        to=to,
        attachments=attachments,
    )


def main() -> None:
    ap = argparse.ArgumentParser(description="Multi-sector BUY/SELL/ACCUMULATE trend signals")
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--refresh", action="store_true", help="Refetch Yahoo prices (ignore cache)")
    ap.add_argument("--sector", action="append", default=[], help="Limit to sector key(s): %s" % ", ".join(SECTORS))
    ap.add_argument("--to", default=None, help="Recipient override (default NOTIFY_TO)")
    args = ap.parse_args()
    email = bool(args.email) and not args.no_email
    if not args.email and not args.no_email:
        email = True
    try:
        payload = run_all(refresh=args.refresh, only=args.sector or None)
        if email:
            rid = send_signal_email(payload, to=args.to)
            _progress("email sent: %s" % rid)
        _progress("done %s" % json.dumps(payload["findings"], default=str))
    except Exception:
        err = traceback.format_exc()
        _progress(err)
        try:
            send_email(subject="potions: sector trend signals FAILED", body=err[-4000:], to=args.to)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
