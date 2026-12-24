"""Session charts for the strongest second-break cell.

The cell is the highest net-to-stress row in live/state/orb_second_break/summary.csv.
Each chart is the cash session, 09:30–16:00 ET, with the opening range, the
midpoint, the fill, the stop, and TP1.

  python -m live.orb_second_break_charts --email
"""

from __future__ import annotations

import argparse
from datetime import time
from pathlib import Path
from typing import Optional, Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .sma150_or_touch_replay import load_front

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "orb_second_break"
NY = "America/New_York"
TICK = 0.25


def _tick(price: float) -> float:
    return round(float(price) / TICK) * TICK


def _best_cell() -> pd.Series:
    grid = pd.read_csv(HUB / "summary.csv")
    return grid.sort_values(["ns", "net"], ascending=False).iloc[0]


def _levels(side: str, fill: float, orh: float, orl: float, risk: str) -> tuple:
    width = orh - orl
    up = side == "long"
    if risk == "1r":
        stop = _tick(fill - width if up else fill + width)
    elif risk == "0.5r":
        stop = _tick(fill - 0.5 * width if up else fill + 0.5 * width)
    else:
        stop = float("nan")
    if up:
        stop = min(stop, fill - TICK)
        target = _tick(orh + width)
    else:
        stop = max(stop, fill + TICK)
        target = _tick(orl - width)
    return stop, target


def _plot(day, side: str, outcome: str, net: float, fill_ts, fill: float, exit_ts, exit_px: float, bars: pd.DataFrame, orl: float, orh: float, stop: float, target: float, path: Path) -> None:
    plot = bars.copy()
    plot.index = plot.index.tz_convert(NY).tz_localize(None)
    chart_end = plot.index[-1] + pd.Timedelta(minutes=5)
    bell = pd.Timestamp(day) + pd.Timedelta(hours=16)
    if chart_end >= bell - pd.Timedelta(minutes=10):
        chart_end = bell
    x = mdates.date2num(plot.index.to_pydatetime())
    width = 5.0 / (24.0 * 60.0) * 0.86
    colors = np.where(plot["close"].to_numpy() >= plot["open"].to_numpy(), "#168a5a", "#c43d3d")
    fig, ax = plt.subplots(figsize=(14.2, 5.8))
    ax.vlines(x, plot["low"], plot["high"], color=colors, linewidth=0.8, alpha=0.9, zorder=3)
    span = float(plot["high"].max() - plot["low"].min())
    body = max(span * 0.0012, 0.25)
    for xi, o, c, color in zip(x, plot["open"], plot["close"], colors):
        ax.add_patch(
            plt.Rectangle((xi - width / 2.0, min(o, c)), width, max(abs(c - o), body), facecolor=color, edgecolor=color, linewidth=0.4, alpha=0.9, zorder=4)
        )
    or_start = pd.Timestamp(day) + pd.Timedelta(hours=9, minutes=30)
    left = mdates.date2num(or_start.to_pydatetime())
    right = mdates.date2num(chart_end.to_pydatetime())
    ax.add_patch(plt.Rectangle((left, orl), right - left, orh - orl, facecolor="#4c78a8", edgecolor="none", alpha=0.16, zorder=1))
    ax.plot([or_start, chart_end], [orh, orh], color="#4c78a8", lw=1.15, zorder=5)
    ax.plot([or_start, chart_end], [orl, orl], color="#4c78a8", lw=1.15, zorder=5, label="Opening range")
    mid = (orh + orl) / 2.0
    ax.plot([or_start, chart_end], [mid, mid], color="#4c78a8", lw=0.8, ls=":", zorder=5, label="Midpoint")
    ax.plot([or_start, chart_end], [target, target], color="#168a5a", lw=1.2, ls="--", zorder=5, label="TP1")
    if stop == stop:
        ax.plot([or_start, chart_end], [stop, stop], color="#c43d3d", lw=1.2, ls="--", zorder=5, label="Stop")
    entry_x = fill_ts.tz_convert(NY).tz_localize(None)
    ax.scatter([entry_x], [fill], marker="^" if side == "long" else "v", s=46, color="#1f4b99", zorder=7, label="Fill")
    if exit_ts is not None:
        exit_x = exit_ts.tz_convert(NY).tz_localize(None)
        ax.scatter([exit_x], [exit_px], marker="o", s=28, color="#222", zorder=7, label="Exit")
    ax.axvline(entry_x, color="#1f4b99", lw=0.8, ls="--", zorder=6)
    pad = max(span * 0.05, 1.0)
    ax.set_xlim(plot.index[0] - pd.Timedelta(minutes=8), chart_end)
    ax.set_ylim(float(plot["low"].min()) - pad, float(plot["high"].max()) + pad)
    ax.xaxis.set_major_locator(mdates.HourLocator(interval=1))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    ax.grid(True, axis="y", color="#e6e6e6", lw=0.6)
    ax.set_ylabel("MNQ")
    ax.set_title(
        "MNQ  %s  %s  %s  %+.0f   b2 close-fail through midpoint, stop entry, half-range stop"
        % (day.isoformat(), side, outcome, net),
        loc="left",
        fontsize=11,
    )
    ax.legend(frameon=False, loc="upper left", ncol=3, fontsize=8)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=110)
    plt.close(fig)


def _exit_time(minutes: pd.DataFrame, fill_ts, side: str, outcome: str, stop: float, target: float) -> Optional[pd.Timestamp]:
    after = minutes.loc[minutes["ts"] > fill_ts]
    if after.empty or outcome == "eod":
        return None if after.empty else after["ts"].iloc[-1]
    level = target if outcome == "tp1" else stop
    if level != level:
        return after["ts"].iloc[-1]
    for ts, high, low in zip(after["ts"], after["high"], after["low"]):
        if side == "long" and ((outcome == "tp1" and high >= level) or (outcome != "tp1" and low <= level)):
            return ts
        if side == "short" and ((outcome == "tp1" and low <= level) or (outcome != "tp1" and high >= level)):
            return ts
    return after["ts"].iloc[-1]


def _write_index(rows: list, cell: pd.Series) -> None:
    by_year = {}
    for row in rows:
        by_year.setdefault(row["year"], []).append(row)
    parts = [
        "<!doctype html><meta charset='utf-8'><title>MNQ b2 stop half-range</title>",
        "<body style='font-family:sans-serif;margin:28px;background:#fafafa;color:#222'>",
        "<h1>MNQ second break, close-confirmed midpoint failure</h1>",
        "<p>Strongest cell by net-to-stress: b2, stop entry at the opening-range boundary, stop half a range beyond the fill. "
        "%d trades, net %+.0f, stress %+.0f, N/S %.2f. "
        "Blue band is the 09:30–09:45 range, dotted line its midpoint, green dash is TP1, red dash is the stop. "
        "The marker is the fill and the dot is the exit.</p>"
        % (int(cell.fills), float(cell.net), float(cell.stress), float(cell.ns)),
    ]
    for year in sorted(by_year):
        parts.append("<h2>%d</h2>" % year)
        for row in by_year[year]:
            parts.append(
                "<figure style='margin:0 0 28px'><figcaption style='font-weight:600;margin-bottom:6px'>%s · %s · %s · %+.0f</figcaption>"
                "<a href='%s'><img src='%s' style='width:100%%;max-width:1180px;border:1px solid #ddd;background:#fff'></a></figure>"
                % (row["date"], row["side"], row["outcome"], row["net"], row["rel"], row["rel"])
            )
    parts.append("</body>")
    (HUB / "charts_b2_stop_0_5r" / "index.html").write_text("\n".join(parts) + "\n")


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Charts for the strongest second-break cell.")
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    cell = _best_cell()
    trades = pd.read_csv(HUB / "trades.csv")
    chosen = trades.loc[
        (trades["market"] == cell.market)
        & (trades["fail"] == cell.fail)
        & (trades["entry"] == cell.entry)
        & (trades["risk"] == cell.risk)
    ].copy()
    chosen["day"] = pd.to_datetime(chosen["day"]).dt.date
    print("cell %s %s %s %s trades %d" % (cell.market, cell.fail, cell.entry, cell.risk, len(chosen)), flush=True)
    print("loading", cell.market.lower(), flush=True)
    minutes = load_front(cell.market.lower())
    clock = minutes["ts"].dt.time
    rth = minutes.loc[(clock >= time(9, 30)) & (clock < time(16, 0))].copy()
    out_root = HUB / "charts_b2_stop_0_5r"
    rows = []
    n = len(chosen)
    for i, trade in enumerate(chosen.itertuples(index=False)):
        day = trade.day
        day_bars = rth.loc[rth["ts"].dt.date == day]
        if day_bars.empty:
            continue
        or_bars = day_bars.loc[(day_bars["ts"].dt.time >= time(9, 30)) & (day_bars["ts"].dt.time < time(9, 45))]
        if or_bars.empty:
            continue
        orl = float(or_bars["low"].min())
        orh = float(or_bars["high"].max())
        five = (
            day_bars.set_index("ts")
            .resample("5min", label="left", closed="left")
            .agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"))
            .dropna(subset=["open"])
        )
        fill_ts = pd.Timestamp(trade.ts)
        if fill_ts.tzinfo is None:
            fill_ts = fill_ts.tz_localize(NY)
        stop, target = _levels(trade.side, float(trade.fill), orh, orl, str(cell.risk))
        exit_ts = _exit_time(day_bars, fill_ts, trade.side, trade.outcome, stop, target)
        rel = "charts/%d/%s_%s_%s.png" % (day.year, day.isoformat(), trade.side, trade.outcome)
        path = out_root / rel
        _plot(day, trade.side, trade.outcome, float(trade.net), fill_ts, float(trade.fill), exit_ts, float(trade.exit), five, orl, orh, stop, target, path)
        rows.append({"year": day.year, "date": day.isoformat(), "side": trade.side, "outcome": trade.outcome, "net": float(trade.net), "rel": rel})
        if (i + 1) % 100 == 0 or i + 1 == n:
            print("  chart %d/%d" % (i + 1, n), flush=True)
    rows.sort(key=lambda row: row["date"])
    _write_index(rows, cell)
    text = (
        "Charts for the strongest second-break cell: %s %s %s %s.\n"
        "%d session charts, net %+.0f, stress %+.0f, N/S %.2f.\n"
        "Gallery: live/state/orb_second_break/charts_b2_stop_0_5r/index.html\n"
        % (cell.market, cell.fail, cell.entry, cell.risk, len(rows), float(cell.net), float(cell.stress), float(cell.ns))
    )
    (out_root / "EMAIL.txt").write_text(text)
    print(text)
    if args.email:
        from .notify_email import send_email
        send_email(subject="potions: charts for the strongest second-break cell", body=text)


if __name__ == "__main__":
    main()
