"""Rank the 08:30 ET 5-minute candle on each MNQ or NQ NFP session.

``python -m live.mnq_nfp_candle_study --market nq``

Size is that bar's high minus low, in points, on the session's volume-leader
contract. The largest 20%, 10%, and 5% of those candles are copied, as the
full session chart, into their own folders. The tighter cuts are the top of
the same ranking, so the 5% folder is inside the 10%, and the 10% is inside
the 20%.
"""

from __future__ import annotations

import math
import shutil
from pathlib import Path

import pandas as pd

import live.mnq_nfp_day_charts as charts

CUTS = (("top_20pct", 0.20), ("top_10pct", 0.10), ("top_5pct", 0.05))
OUT = charts.HUB / "largest_candles"


def _release_bar(minutes: pd.DataFrame, day, symbol: str) -> dict:
    start, end = charts.session_bounds(day)
    hist = minutes.loc[
        (minutes["symbol"] == symbol) & (minutes["ts"] >= start - pd.Timedelta(days=1)) & (minutes["ts"] < end)
    ]
    bars = charts.five_minute(hist)
    release = pd.Timestamp(day).tz_localize(charts.NY) + pd.Timedelta(hours=8, minutes=30)
    hit = bars.loc[bars.index == release]
    if hit.empty:
        return {}
    row = hit.iloc[0]
    op, cl = float(row["open"]), float(row["close"])
    return {
        "open": op,
        "high": float(row["high"]),
        "low": float(row["low"]),
        "close": cl,
        "range_pts": float(row["high"] - row["low"]),
        "body_pts": cl - op,
        "direction": "up" if cl > op else ("down" if cl < op else "flat"),
    }


def _copy(ranked: pd.DataFrame, name: str, k: int) -> Path:
    dest = OUT / name
    dest.mkdir(parents=True, exist_ok=True)
    for old in dest.glob("*.png"):
        old.unlink()
    for i, row in enumerate(ranked.head(k).itertuples(index=False), start=1):
        src = charts.ROOT / row.path
        filename = "%02d_%s_%s_%.2fpts.png" % (i, row.date, row.symbol, row.range_pts)
        shutil.copy2(src, dest / filename)
    return dest


def _write_report(ranked: pd.DataFrame, counts: dict) -> None:
    lines = [
        "# %s NFP 5-minute candles, ranked by range" % charts.LABEL,
        "",
        "One candle per NFP session: the 5-minute bar that opens at 08:30 ET, on that session's volume-leader contract. Size is high minus low, in points. %d candles."
        % len(ranked),
        "",
        "Median range **%.2f** points. The largest 20%% starts at **%.2f** points (%d candles), the largest 10%% at **%.2f** (%d), and the largest 5%% at **%.2f** (%d)."
        % (
            float(ranked.range_pts.median()),
            float(ranked.iloc[counts["top_20pct"] - 1].range_pts),
            counts["top_20pct"],
            float(ranked.iloc[counts["top_10pct"] - 1].range_pts),
            counts["top_10pct"],
            float(ranked.iloc[counts["top_5pct"] - 1].range_pts),
            counts["top_5pct"],
        ),
        "",
        "Up closes in the largest 20 percent: **%d**. Down closes: **%d**."
        % (
            int((ranked.head(counts["top_20pct"]).direction == "up").sum()),
            int((ranked.head(counts["top_20pct"]).direction == "down").sum()),
        ),
        "",
    ]
    for name, k in (("Largest 5%", counts["top_5pct"]), ("Largest 10%", counts["top_10pct"]), ("Largest 20%", counts["top_20pct"])):
        lines.append("## %s" % name)
        lines.append("")
        lines.append("| Rank | Date | Contract | Range | Open | Close | Direction |")
        lines.append("|---:|---|---|---:|---:|---:|---|")
        for i, row in enumerate(ranked.head(k).itertuples(index=False), start=1):
            lines.append(
                "| %d | %s | %s | %.2f | %.2f | %.2f | %s |"
                % (i, row.date, row.symbol, row.range_pts, row.open, row.close, row.direction)
            )
        lines.append("")
    lines.append("Charts: `top_20pct/`, `top_10pct/`, `top_5pct/` under this folder. Each file is the full session chart for that release.")
    lines.append("")
    (OUT / "report.md").write_text("\n".join(lines) + "\n")


def _write_index(ranked: pd.DataFrame, counts: dict) -> None:
    parts = [
        "<!doctype html><meta charset='utf-8'><title>Largest %s NFP candles</title>" % charts.LABEL,
        "<body style='font-family:sans-serif;margin:28px;background:#fafafa;color:#222'>",
        "<h1>Largest %s NFP 5-minute candles</h1>" % charts.LABEL,
        "<p>The 08:30 ET bar on each of %d sessions, ranked by high minus low. Median %.1f points.</p>"
        % (len(ranked), float(ranked.range_pts.median())),
    ]
    for title, name, k in (
        ("Largest 5%", "top_5pct", counts["top_5pct"]),
        ("Largest 10%", "top_10pct", counts["top_10pct"]),
        ("Largest 20%", "top_20pct", counts["top_20pct"]),
    ):
        parts.append("<h2>%s — %d candles, from %.1f points</h2>" % (title, k, float(ranked.iloc[k - 1].range_pts)))
        for i, row in enumerate(ranked.head(k).itertuples(index=False), start=1):
            filename = "%02d_%s_%s_%.2fpts.png" % (i, row.date, row.symbol, row.range_pts)
            parts.append(
                "<figure style='margin:0 0 22px'><figcaption style='font-weight:600'>%d · %s · %s · %.2f pts · %s</figcaption>"
                "<img src='%s/%s' style='width:100%%;max-width:1180px;border:1px solid #ddd;background:#fff'></figure>"
                % (i, row.date, row.symbol, row.range_pts, row.direction, name, filename)
            )
    parts.append("</body>")
    (OUT / "index.html").write_text("\n".join(parts) + "\n")


def main(argv=None) -> None:
    import argparse
    global OUT
    parser = argparse.ArgumentParser(description="Rank NFP 5-minute release candles.")
    parser.add_argument("--market", choices=["mnq", "nq"], default="mnq")
    args = parser.parse_args(argv)
    charts.configure(args.market)
    OUT = charts.HUB / "largest_candles"
    days = pd.read_csv(charts.HUB / "days.csv")
    days = days.loc[days["status"] == "charted"].copy()
    print("loading minutes")
    minutes = charts.load_minutes()
    rows = []
    for rec in days.itertuples(index=False):
        day = pd.Timestamp(rec.date).date()
        bar = _release_bar(minutes, day, rec.symbol)
        if not bar:
            print("missing", rec.date)
            continue
        bar.update({"date": rec.date, "year": int(rec.year), "symbol": rec.symbol, "path": rec.path})
        rows.append(bar)
    ranked = pd.DataFrame(rows).sort_values(["range_pts", "date"], ascending=[False, True]).reset_index(drop=True)
    ranked.insert(0, "rank", ranked.index + 1)
    n = len(ranked)
    counts = {name: max(1, int(math.ceil(n * frac))) for name, frac in CUTS}
    OUT.mkdir(parents=True, exist_ok=True)
    ranked.to_csv(OUT / "candles.csv", index=False)
    for name, _frac in CUTS:
        _copy(ranked, name, counts[name])
        print(name, counts[name], "cutoff", round(float(ranked.iloc[counts[name] - 1].range_pts), 2))
    _write_report(ranked, counts)
    _write_index(ranked, counts)
    print("wrote", OUT, "n", n)


if __name__ == "__main__":
    main()
