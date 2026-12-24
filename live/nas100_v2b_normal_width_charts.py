"""Chart retained normal-width NAS100 base V2B sessions from the banked tape."""

from __future__ import annotations

import argparse
import gc
import json
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.patches import Rectangle

from .intraday_native_or_width_filter import BOOKS, _campaigns, _nas_widths, _score, _session_frame
from .run_ledger import log_run


REPO = Path(__file__).resolve().parents[1]
NY = "America/New_York"
DEFAULT_OUTPUT = REPO / "live/state/intraday_native_or_width_filter/nas100_base_normal_width_charts"
BAR_PATH = REPO / "fx/nas100_1m.csv"
STATE_ROOT = REPO / "live/state/nas100_clean_break_vs_v2b_20261030/research/v2b/state"


def _select_sessions(frame: pd.DataFrame, sample_size: int, seed: int) -> pd.DataFrame:
    normal = frame[frame["width_bucket"] == "normal"].copy()
    winners = normal[normal["net_usd"] > 0]
    losers = normal[normal["net_usd"] < 0]
    win_n = min(len(winners), sample_size // 2)
    loss_n = min(len(losers), sample_size - win_n)
    selected = pd.concat(
        [
            winners.sample(n=win_n, random_state=seed),
            losers.sample(n=loss_n, random_state=seed + 1),
        ],
        ignore_index=True,
    )
    remaining = sample_size - len(selected)
    if remaining:
        pool = normal[~normal["session_date"].isin(selected["session_date"])]
        selected = pd.concat([selected, pool.sample(n=min(remaining, len(pool)), random_state=seed + 2)])
    return selected.sort_values("session_date").reset_index(drop=True)


def _load_selected_bars(path: Path, sessions: Set[str]) -> Dict[str, pd.DataFrame]:
    chunks: List[pd.DataFrame] = []
    usecols = ["ts_event", "open", "high", "low", "close", "volume", "symbol"]
    for chunk in pd.read_csv(path, usecols=usecols, chunksize=50_000):
        ts = pd.to_datetime(chunk["ts_event"], utc=True, errors="coerce")
        ny = ts.dt.tz_convert(NY)
        day = ny.dt.strftime("%Y-%m-%d")
        clock = ny.dt.strftime("%H:%M")
        keep = day.isin(sessions) & (clock >= "09:30") & (clock < "16:00")
        if not keep.any():
            continue
        part = chunk.loc[keep].copy()
        part["ts"] = ny.loc[keep]
        part["session_date"] = day.loc[keep]
        chunks.append(part)
        del chunk, ts, ny, day, clock, keep, part
        gc.collect()
    if not chunks:
        return {}
    bars = pd.concat(chunks, ignore_index=True)
    for col in ("open", "high", "low", "close", "volume"):
        bars[col] = pd.to_numeric(bars[col], errors="coerce")
    bars = bars.dropna(subset=["ts", "open", "high", "low", "close"])
    return {
        day: group.set_index("ts").sort_index()
        for day, group in bars.groupby("session_date", sort=True)
    }


def _load_trade_rows(path: Path, date_col: str) -> pd.DataFrame:
    frame = pd.read_csv(path)
    frame[date_col] = pd.to_datetime(frame[date_col], utc=True, errors="coerce").dt.tz_convert(NY)
    frame["session_date"] = frame[date_col].dt.strftime("%Y-%m-%d")
    return frame


def _candles(ax, bars: pd.DataFrame) -> None:
    x = mdates.date2num(bars.index.to_pydatetime())
    colors = np.where(bars["close"] >= bars["open"], "#168a5a", "#c43d3d")
    width = (1.0 / (24 * 60)) * 0.72
    ax.vlines(x, bars["low"], bars["high"], color=colors, linewidth=0.7, alpha=0.9, zorder=3)
    for xi, opening, close, color in zip(x, bars["open"], bars["close"], colors):
        low = min(float(opening), float(close))
        height = max(abs(float(close) - float(opening)), 0.05)
        ax.add_patch(
            Rectangle(
                (xi - width / 2, low),
                width,
                height,
                facecolor=color,
                edgecolor=color,
                linewidth=0.3,
                alpha=0.82,
                zorder=4,
            )
        )


def _plot_levels(ax, bars: pd.DataFrame) -> Dict[str, float]:
    opening_range = bars.between_time("09:30", "09:44")
    high = float(opening_range["high"].max())
    low = float(opening_range["low"].min())
    width = high - low
    ax.axvspan(opening_range.index[0], opening_range.index[-1], color="#f4c95d", alpha=0.16, label="09:30-09:45 OR")
    levels = {
        "OR high": high,
        "OR low": low,
        "Long stop": high + 0.1,
        "Short stop": low - 0.1,
        "Long TP1": high + width,
        "Long TP2": high + 2 * width,
        "Short TP1": low - width,
        "Short TP2": low - 2 * width,
    }
    styles = {
        "OR high": ("#2458a6", "-"),
        "OR low": ("#7b4f9d", "-"),
        "Long stop": ("#168a5a", "--"),
        "Short stop": ("#c43d3d", "--"),
        "Long TP1": ("#168a5a", ":"),
        "Long TP2": ("#0d6b43", ":"),
        "Short TP1": ("#c43d3d", ":"),
        "Short TP2": ("#8f2525", ":"),
    }
    for label, price in levels.items():
        color, style = styles[label]
        ax.axhline(price, color=color, linestyle=style, linewidth=0.9, alpha=0.85, label=label)
    return levels


def _plot_fills(ax, fills: pd.DataFrame) -> None:
    seen: Set[str] = set()
    for row in fills.sort_values("ts").itertuples(index=False):
        entry = row.reason == "entry"
        if entry and row.side == "buy":
            marker, color, label = "^", "#087f4f", "Long entry"
        elif entry:
            marker, color, label = "v", "#b92525", "Short entry"
        else:
            marker, color, label = "o", "#e47723", "Exit fill"
        ax.scatter(row.ts, row.price, marker=marker, s=58 if entry else 36, color=color, edgecolor="white", linewidth=0.4, zorder=8, label=None if label in seen else label)
        seen.add(label)
        ax.annotate(
            "%s %s x%d" % (row.ts.strftime("%H:%M"), row.reason, int(row.quantity)),
            (row.ts, row.price),
            xytext=(4, 7 if row.side == "buy" else -12),
            textcoords="offset points",
            fontsize=6,
            color="#263238",
        )


def _plot_units(ax, units: pd.DataFrame) -> None:
    for row in units.itertuples(index=False):
        color = "#168a5a" if float(row.net_usd) >= 0 else "#c43d3d"
        ax.plot([row.entry_ts, row.exit_ts], [row.entry_price, row.exit_price], color=color, linewidth=0.65, alpha=0.38, zorder=2)


def _session_chart(path: Path, bars: pd.DataFrame, fills: pd.DataFrame, units: pd.DataFrame, summary: pd.Series) -> None:
    fig, (ax, volume_ax) = plt.subplots(
        2,
        1,
        figsize=(18, 8.5),
        sharex=True,
        gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04},
    )
    _candles(ax, bars)
    _plot_levels(ax, bars)
    _plot_units(ax, units)
    _plot_fills(ax, fills)
    ax.set_title(
        "NAS100 base V2B normal-width session - %s\n"
        "rank %.1f%%, OR %.2f, %d campaign(s), net $%.2f"
        % (
            summary["session_date"],
            100.0 * float(summary["width_rank_60"]),
            float(summary["width"]),
            int(summary["trades"]),
            float(summary["net_usd"]),
        )
    )
    ax.set_ylabel("NAS100")
    ax.grid(True, color="#e3e7e8", linewidth=0.55, alpha=0.75)
    ax.legend(loc="lower right", fontsize=7, ncol=2)

    colors = np.where(bars["close"] >= bars["open"], "#168a5a", "#c43d3d")
    volume_ax.bar(bars.index, bars["volume"], width=(1.0 / (24 * 60)) * 0.72, color=colors, alpha=0.45)
    volume_ax.set_ylabel("Volume")
    volume_ax.grid(True, axis="y", color="#e3e7e8", linewidth=0.5)
    volume_ax.xaxis.set_major_locator(mdates.MinuteLocator(byminute=[0, 30], tz=bars.index.tz))
    volume_ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=bars.index.tz))
    volume_ax.set_xlabel("America/New_York")
    ax.set_xlim(bars.index[0], bars.index[-1])
    fig.text(0.01, 0.01, "Banked historical research fills through 2025-09-30; not live OANDA fills.", fontsize=8, color="#52616b")
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=135, bbox_inches="tight")
    plt.close(fig)


def _overview(path: Path, normal: pd.DataFrame) -> None:
    frame = normal.sort_values("session_date").copy()
    frame["date"] = pd.to_datetime(frame["session_date"])
    frame["equity"] = frame["net_usd"].cumsum()
    frame["drawdown"] = frame["equity"] - frame["equity"].cummax().clip(lower=0)
    fig, (equity_ax, pnl_ax, rank_ax) = plt.subplots(
        3,
        1,
        figsize=(17, 10),
        gridspec_kw={"height_ratios": [3, 1.5, 1.5], "hspace": 0.13},
    )
    equity_ax.plot(frame["date"], frame["equity"], color="#135d66", linewidth=1.5, label="Normal-width equity")
    equity_ax.fill_between(frame["date"], frame["drawdown"], 0, color="#d05745", alpha=0.20, label="Closed-session drawdown")
    stats = _score(frame)
    equity_ax.set_title(
        "NAS100 base V2B retained normal-width book | %d sessions / %d trades | net $%.2f | closed N/S %.2f"
        % (stats["sessions"], stats["trades"], stats["net_usd"], stats["closed_ns"])
    )
    equity_ax.set_ylabel("USD")
    equity_ax.legend(loc="upper left", fontsize=8)
    pnl_ax.bar(frame["date"], frame["net_usd"], color=np.where(frame["net_usd"] >= 0, "#168a5a", "#c43d3d"), width=2.0)
    pnl_ax.axhline(0, color="#263238", linewidth=0.7)
    pnl_ax.set_ylabel("Session net")
    rank_ax.scatter(frame["date"], frame["width_rank_60"] * 100, c=frame["net_usd"], cmap="RdYlGn", s=9, alpha=0.75)
    rank_ax.axhspan(33, 66, color="#168a5a", alpha=0.08)
    rank_ax.set_ylim(30, 69)
    rank_ax.set_ylabel("Width rank %")
    rank_ax.set_xlabel("Session date")
    for axis in (equity_ax, pnl_ax, rank_ax):
        axis.grid(True, color="#e3e7e8", linewidth=0.5, alpha=0.75)
    fig.savefig(path, dpi=145, bbox_inches="tight")
    plt.close(fig)


def build(output: Path, sample_size: int, seed: int) -> Dict[str, object]:
    output.mkdir(parents=True, exist_ok=True)
    frame = _session_frame(_campaigns(BOOKS[0]), _nas_widths())
    normal = frame[frame["width_bucket"] == "normal"].copy()
    selected = _select_sessions(frame, sample_size, seed)
    sessions = set(selected["session_date"].astype(str))
    bars = _load_selected_bars(BAR_PATH, sessions)
    fills = _load_trade_rows(STATE_ROOT / "fills.csv", "ts")
    units = _load_trade_rows(STATE_ROOT / "unit_trades.csv", "entry_ts")
    units["exit_ts"] = pd.to_datetime(units["exit_ts"], utc=True, errors="coerce").dt.tz_convert(NY)

    overview = output / "equity_overview.png"
    _overview(overview, normal)
    manifest: List[Dict[str, object]] = []
    for idx, row in selected.iterrows():
        day = str(row["session_date"])
        if day not in bars:
            continue
        day_fills = fills[fills["session_date"] == day]
        day_units = units[units["session_date"] == day]
        bucket = "winners" if float(row["net_usd"]) > 0 else "losers" if float(row["net_usd"]) < 0 else "flat"
        relative = Path("charts") / bucket / ("%02d_%s.png" % (idx + 1, day))
        if not (output / relative).exists():
            _session_chart(output / relative, bars[day], day_fills, day_units, row)
        manifest.append(
            {
                "sample_id": idx + 1,
                "session_date": day,
                "outcome": bucket[:-1] if bucket.endswith("s") else bucket,
                "width": float(row["width"]),
                "width_rank_pct": 100.0 * float(row["width_rank_60"]),
                "trades": int(row["trades"]),
                "net_usd": float(row["net_usd"]),
                "chart": relative.as_posix(),
            }
        )
    manifest_frame = pd.DataFrame(manifest)
    manifest_frame.to_csv(output / "chart_manifest.csv", index=False)
    stats = _score(normal)
    lines = [
        "# NAS100 Base V2B Normal-Width Trade Charts",
        "",
        "Deterministic diagnostic sample (`seed=%d`) of retained middle-third trailing-60 OR-width sessions. The sample is balanced between profitable and losing sessions; the overview covers all retained sessions." % seed,
        "",
        "- Full retained book: **%d sessions / %d trades / $%.2f net / %.2f closed-session N/S**." % (stats["sessions"], stats["trades"], stats["net_usd"], stats["closed_ns"]),
        "- Historical source ends `2025-09-30`; charts are banked research fills, not OANDA executions.",
        "- Width rank is causal at 09:45 ET: current completed OR plus at most 59 prior completed sessions.",
        "",
        "## Overview",
        "",
        "[![Normal-width equity overview](equity_overview.png)](equity_overview.png)",
        "",
        "## Sampled Sessions",
        "",
        "| # | Date | Outcome | Width | Rank | Trades | Net | Chart |",
        "|---:|---|---|---:|---:|---:|---:|---|",
    ]
    for item in manifest:
        lines.append(
            "| {sample_id} | {session_date} | {outcome} | {width:.2f} | {width_rank_pct:.1f}% | {trades} | ${net_usd:.2f} | [chart]({chart}) |".format(**item)
        )
    (output / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    metadata = {
        "seed": seed,
        "requested_sample_size": sample_size,
        "built_charts": len(manifest),
        "retained_stats": stats,
        "source_end": str(frame["session_date"].max()),
    }
    (output / "RUN_COMPLETE.json").write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    log_run(
        run_class="chart",
        variant_slug="nas100_base_v2b_normal_width_trade_charts",
        instrument="NAS100",
        hub_path=output,
        engine="banked_v2b_fills_plus_1m_chart",
        trades=int(stats["trades"]),
        net_usd=float(stats["net_usd"]),
        replay_start=str(normal["session_date"].min()),
        replay_end=str(normal["session_date"].max()),
        command=["python", "-m", "live.nas100_v2b_normal_width_charts"],
        meta=metadata,
        notes="Whole retained normal-width overview plus deterministic balanced session charts",
    )
    return metadata


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--sample-size", type=int, default=40)
    parser.add_argument("--seed", type=int, default=20261217)
    args = parser.parse_args(argv)
    result = build(args.output, args.sample_size, args.seed)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
