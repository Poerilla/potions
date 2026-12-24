"""5-minute NFP charts for MNQ or NQ.

Run ``python -m live.mnq_nfp_day_charts --market nq`` for NQ.

Each chart starts at 18:00 ET the evening before the release and ends at the
New York cash close, 16:00 ET, or at the early halt when that session stopped
sooner. The 150-period average is the 5-minute close of that same contract,
warmed up on earlier bars so it is on the chart from the 18:00 open. The
vertical line is 08:30 ET. The band is the New York opening range, the high
and low of 09:30–09:45 ET.
"""

from __future__ import annotations

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
CALENDAR = ROOT / "data" / "validation" / "us_macro_event_calendar_2010_2026.csv"
NY = "America/New_York"
LABEL = "MNQ"
BARS = ROOT / "mnq" / "raw" / "mnq_1m_latest.csv"
HUB = ROOT / "live" / "state" / "mnq_nfp_5m"

_BARS = {
    "mnq": ROOT / "mnq" / "raw" / "mnq_1m_latest.csv",
    "nq": ROOT / "nq" / "raw" / "nq_front_1m_20100606_20261114.csv",
}


def configure(market: str) -> None:
    global LABEL, BARS, HUB
    market = market.lower()
    LABEL = market.upper()
    BARS = _BARS[market]
    HUB = ROOT / "live" / "state" / ("%s_nfp_5m" % market)


def load_nfp_dates() -> list:
    cal = pd.read_csv(CALENDAR)
    nfp = cal.loc[cal["event_type"] == "NFP", "date"]
    return [pd.Timestamp(v).date() for v in nfp]


def load_minutes() -> pd.DataFrame:
    raw = pd.read_csv(BARS, usecols=["ts_event", "open", "high", "low", "close", "volume", "symbol"])
    raw = raw.loc[~raw["symbol"].astype(str).str.contains("-", regex=False)].copy()
    raw = raw.loc[raw["symbol"].astype(str).str.startswith(LABEL)].copy()
    raw["ts"] = pd.to_datetime(raw["ts_event"], utc=True).dt.tz_convert(NY)
    raw = (
        raw.groupby(["symbol", "ts"], as_index=False)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
        )
        .sort_values("ts")
    )
    return raw


def session_bounds(day):
    """18:00 ET the previous evening through the 16:00 ET cash close."""
    end = pd.Timestamp(day).tz_localize(NY) + pd.Timedelta(hours=16)
    start = end - pd.Timedelta(hours=22)
    return start, end


def opening_range(hist: pd.DataFrame, day):
    """High and low of [09:30, 09:45) ET, the NY opening range."""
    start = pd.Timestamp(day).tz_localize(NY) + pd.Timedelta(hours=9, minutes=30)
    end = start + pd.Timedelta(minutes=15)
    sl = hist.loc[(hist["ts"] >= start) & (hist["ts"] < end)]
    if sl.empty:
        return None, None
    return float(sl["low"].min()), float(sl["high"].max())


def five_minute(frame: pd.DataFrame) -> pd.DataFrame:
    if frame.empty:
        return frame
    out = (
        frame.set_index("ts")
        .resample("5min", label="left", closed="left")
        .agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"), volume=("volume", "sum"))
        .dropna(subset=["open"])
    )
    out["sma150"] = out["close"].rolling(150, min_periods=150).mean()
    return out


def _chart_end(day, index: pd.DatetimeIndex) -> pd.Timestamp:
    """16:00 ET when the session trades into the close, otherwise the halt."""
    bell = pd.Timestamp(day) + pd.Timedelta(hours=16)
    last = index[-1] + pd.Timedelta(minutes=5)
    if last >= bell - pd.Timedelta(minutes=10):
        return bell
    return last


def _plot(day, symbol: str, bars: pd.DataFrame, path: Path, or_low, or_high) -> None:
    plot = bars.copy()
    plot.index = plot.index.tz_convert(NY).tz_localize(None)
    release = pd.Timestamp(day) + pd.Timedelta(hours=8, minutes=30)
    chart_end = _chart_end(day, plot.index)
    x = mdates.date2num(plot.index.to_pydatetime())
    width = 5.0 / (24.0 * 60.0) * 0.86
    colors = np.where(plot["close"].to_numpy() >= plot["open"].to_numpy(), "#168a5a", "#c43d3d")

    fig, ax = plt.subplots(figsize=(14.2, 5.8))
    ax.vlines(x, plot["low"], plot["high"], color=colors, linewidth=0.8, alpha=0.9, zorder=3)
    span = float(plot["high"].max() - plot["low"].min())
    body = max(span * 0.0012, 0.25)
    for xi, o, c, color in zip(x, plot["open"], plot["close"], colors):
        ax.add_patch(
            plt.Rectangle(
                (xi - width / 2.0, min(o, c)),
                width,
                max(abs(c - o), body),
                facecolor=color,
                edgecolor=color,
                linewidth=0.4,
                alpha=0.9,
                zorder=4,
            )
        )
    sma = plot["sma150"].dropna()
    if not sma.empty:
        ax.plot(sma.index, sma.to_numpy(), color="#e67e22", lw=1.6, label="SMA150", zorder=5)
    if or_low is not None and or_high is not None and or_high > or_low:
        or_start = pd.Timestamp(day) + pd.Timedelta(hours=9, minutes=30)
        left = mdates.date2num(or_start.to_pydatetime())
        right = mdates.date2num(chart_end.to_pydatetime())
        ax.add_patch(
            plt.Rectangle(
                (left, or_low),
                right - left,
                or_high - or_low,
                facecolor="#4c78a8",
                edgecolor="none",
                alpha=0.16,
                zorder=1,
            )
        )
        ax.plot([or_start, chart_end], [or_high, or_high], color="#4c78a8", lw=1.15, zorder=5)
        ax.plot([or_start, chart_end], [or_low, or_low], color="#4c78a8", lw=1.15, zorder=5, label="NY opening range")
        ax.text(chart_end - pd.Timedelta(minutes=6), or_high, "OR", color="#4c78a8", fontsize=8, va="bottom", ha="right")
    ax.axvline(release, color="#1f4b99", lw=1.15, ls="--", zorder=6)
    top = float(plot["high"].max())
    ax.text(
        release + pd.Timedelta(minutes=8),
        top,
        "NFP  8:30 ET",
        color="#1f4b99",
        fontsize=9,
        va="top",
        ha="left",
    )
    ax.set_xlim(plot.index[0] - pd.Timedelta(minutes=10), chart_end)
    pad = max(span * 0.04, 1.0)
    ax.set_ylim(float(plot["low"].min()) - pad, top + pad)
    ax.xaxis.set_major_locator(mdates.HourLocator(interval=2))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d  %H:%M"))
    ax.tick_params(axis="x", labelrotation=0, labelsize=8)
    ax.grid(True, axis="y", color="#e6e6e6", lw=0.6)
    ax.set_ylabel(LABEL)
    ax.set_title(
        "%s  %s   NFP   5-minute   18:00–%s ET   NY OR 09:30–09:45   %s"
        % (LABEL, day.isoformat(), chart_end.strftime("%H:%M"), symbol),
        loc="left",
        fontsize=12,
    )
    ax.legend(frameon=False, loc="upper left")
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=110)
    plt.close(fig)


def _release_range(bars: pd.DataFrame, day) -> float:
    release = (pd.Timestamp(day).tz_localize(NY) + pd.Timedelta(hours=8, minutes=30))
    hit = bars.loc[bars.index == release]
    if hit.empty:
        return float("nan")
    return float(hit["high"].iloc[0] - hit["low"].iloc[0])


def write_index(rows: list, first_ts, last_ts) -> None:
    charted = [row for row in rows if row["status"] == "charted"]
    by_year = {}
    for row in charted:
        by_year.setdefault(int(row["year"]), []).append(row)
    first = charted[0]["date"] if charted else ""
    last = charted[-1]["date"] if charted else ""
    parts = [
        "<!doctype html><meta charset='utf-8'><title>%s NFP days</title>" % LABEL,
        "<body style='font-family:sans-serif;margin:28px;background:#fafafa;color:#222'>",
        "<h1>%s on NFP days</h1>" % LABEL,
        "<p>%d sessions, %s through %s. Each chart starts at 18:00 ET the evening before and ends at the 16:00 ET close, or at the early halt when that session stopped sooner. "
        "The orange line is the 5-minute SMA150 of that contract. The blue band is the New York opening range, 09:30–09:45 ET, extended to the close. "
        "The dashed line is the 8:30 ET release. Minutes on file run from %s through %s, so a release outside that span is not charted. "
        "October 2025 was not published as its own release; that print is 2025-11-20. A Good Friday session that halts before the New York open has no opening range.</p>"
        % (len(charted), first, last, pd.Timestamp(first_ts).strftime("%Y-%m-%d %H:%M %Z"), pd.Timestamp(last_ts).strftime("%Y-%m-%d %H:%M %Z")),
    ]
    for year in sorted(by_year):
        parts.append("<h2>%d</h2>" % year)
        for row in by_year[year]:
            rel = "charts/%d/%s.png" % (year, row["date"])
            parts.append(
                "<figure style='margin:0 0 28px'><figcaption style='font-weight:600;margin-bottom:6px'>%s · %s</figcaption>"
                "<a href='%s'><img src='%s' style='width:100%%;max-width:1180px;border:1px solid #ddd;background:#fff'></a></figure>"
                % (row["date"], row["symbol"], rel, rel)
            )
    parts.append("</body>")
    (HUB / "index.html").write_text("\n".join(parts) + "\n")


def main(argv=None) -> None:
    import argparse
    parser = argparse.ArgumentParser(description="NFP session charts for MNQ or NQ.")
    parser.add_argument("--market", choices=["mnq", "nq"], default="mnq")
    args = parser.parse_args(argv)
    configure(args.market)
    HUB.mkdir(parents=True, exist_ok=True)
    dates = load_nfp_dates()
    print("loading minutes")
    minutes = load_minutes()
    first = minutes["ts"].min()
    last = minutes["ts"].max()
    print("bars", len(minutes), first, last)
    charted = []
    for day in dates:
        start, end = session_bounds(day)
        if end < first or start > last:
            charted.append({"date": day.isoformat(), "year": day.year, "symbol": "", "status": "outside the %s file" % LABEL, "bars": 0, "release_range": None})
            continue
        window = minutes.loc[(minutes["ts"] >= start) & (minutes["ts"] < end)]
        if window.empty:
            charted.append({"date": day.isoformat(), "year": day.year, "symbol": "", "status": "no bars in the session", "bars": 0, "release_range": None})
            continue
        symbol = window.groupby("symbol")["volume"].sum().idxmax()
        warm_start = start - pd.Timedelta(days=3)
        hist = minutes.loc[(minutes["symbol"] == symbol) & (minutes["ts"] >= warm_start) & (minutes["ts"] < end)]
        or_low, or_high = opening_range(hist, day)
        bars = five_minute(hist)
        session = bars.loc[(bars.index >= start) & (bars.index < end)]
        if session.empty:
            charted.append({"date": day.isoformat(), "year": day.year, "symbol": symbol, "status": "no 5-minute bars", "bars": 0, "release_range": None})
            continue
        path = HUB / "charts" / str(day.year) / ("%s.png" % day.isoformat())
        _plot(day, symbol, session, path, or_low, or_high)
        charted.append(
            {
                "date": day.isoformat(),
                "year": day.year,
                "symbol": symbol,
                "status": "charted",
                "bars": int(len(session)),
                "sma_bars": int(session["sma150"].notna().sum()),
                "release_range": _release_range(session, day),
                "or_low": or_low,
                "or_high": or_high,
                "path": str(path.relative_to(ROOT)),
            }
        )
        print("chart", day, symbol, len(session))
    pd.DataFrame(charted).to_csv(HUB / "days.csv", index=False)
    write_index(charted, first, last)
    (HUB / "summary.json").write_text(json.dumps({"charted": sum(1 for r in charted if r["status"] == "charted"), "rows": charted}, indent=2))
    print("wrote", HUB)


if __name__ == "__main__":
    main()
