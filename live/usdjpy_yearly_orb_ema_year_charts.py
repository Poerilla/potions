"""USDJPY yearly charts: daily candles, Jan-Mar yearly ORB, EMA90, EMA180.

One PNG per year. EMAs are computed on the full daily close history, then
sliced to the chart year. The yearly ORB is the completed January-March
high/low, matching ``yearly_orb_scaleout3``.

  python -m live.usdjpy_yearly_orb_ema_year_charts --email
"""

from __future__ import annotations

import argparse
import traceback
from pathlib import Path
from typing import List, Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .daily_ma50_yearly_charts import plot_candles
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "usdjpy_yearly_orb_ema_year_charts"
DAILY_PATH = REPO / "fx" / "usdjpy_daily.csv"
EMA_FAST = 90
EMA_SLOW = 180
PNG_BATCH_BYTES = 18 * 1024 * 1024
PNG_MAX_PER_EMAIL = 12


def _progress(msg: str) -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    line = msg.rstrip() + "\n"
    with (HUB / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(line)
    print(line, end="", flush=True)


def load_daily() -> pd.DataFrame:
    daily = pd.read_csv(DAILY_PATH, parse_dates=["date"]).sort_values("date")
    daily["date"] = pd.to_datetime(daily["date"]).dt.tz_localize(None)
    for col in ("open", "high", "low", "close", "volume"):
        daily[col] = pd.to_numeric(daily[col], errors="coerce")
    daily = daily.dropna(subset=["date", "open", "high", "low", "close"]).reset_index(drop=True)
    daily["ema90"] = daily["close"].ewm(span=EMA_FAST, adjust=False).mean()
    daily["ema180"] = daily["close"].ewm(span=EMA_SLOW, adjust=False).mean()
    # First EMA180 print waits until 180 daily closes exist.
    daily.loc[: EMA_SLOW - 2, "ema180"] = np.nan
    daily.loc[: EMA_FAST - 2, "ema90"] = np.nan
    return daily


def or_levels(year_bars: pd.DataFrame) -> dict | None:
    opening = year_bars[year_bars["date"].dt.month.isin((1, 2, 3))]
    if opening.empty:
        return None
    months = set(int(m) for m in opening["date"].dt.month.unique())
    if 1 not in months or 3 not in months:
        return None
    rh = float(opening["high"].max())
    rl = float(opening["low"].min())
    if not np.isfinite(rh) or not np.isfinite(rl) or rh <= rl:
        return None
    return {
        "yor_high": rh,
        "yor_low": rl,
        "yor_mid": (rh + rl) / 2.0,
        "range": rh - rl,
        "or_start": opening["date"].iloc[0],
        "or_end": opening["date"].iloc[-1],
        "or_days": int(len(opening)),
    }


def draw_year(year: int, year_bars: pd.DataFrame, levels: dict, out_path: Path) -> None:
    fig, (ax, vol_ax) = plt.subplots(
        2,
        1,
        figsize=(18, 8.5),
        sharex=True,
        gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04},
    )
    plot_candles(ax, year_bars, width_days=0.62)
    ax.axvspan(levels["or_start"], levels["or_end"], color="#90caf9", alpha=0.22, zorder=0, label="Jan-Mar OR window")
    ax.axhspan(levels["yor_low"], levels["yor_high"], color="#90caf9", alpha=0.10, zorder=0)
    apr = pd.Timestamp(year=int(year), month=4, day=1)
    ax.axvline(apr, color="#333333", linestyle="--", linewidth=0.9, alpha=0.55, label="Apr trade start")

    overlays = [
        (levels["yor_high"], "YOR high", "#0057b8", "-", 1.35),
        (levels["yor_low"], "YOR low", "#0057b8", "-", 1.35),
        (levels["yor_mid"], "YOR mid", "#455a64", ":", 0.9),
    ]
    x_left = year_bars["date"].iloc[0]
    for value, label, color, style, lw in overlays:
        ax.axhline(value, color=color, linestyle=style, linewidth=lw, alpha=0.88, label=label)
        ax.text(x_left, value, "  %s  %.3f" % (label, value), color=color, fontsize=7, va="bottom")

    ax.plot(year_bars["date"], year_bars["ema90"], color="#ef6c00", linewidth=1.55, label="EMA 90", zorder=4)
    ax.plot(year_bars["date"], year_bars["ema180"], color="#6a1b9a", linewidth=1.55, label="EMA 180", zorder=4)

    ax.set_title(
        "USDJPY daily %d  yearly ORB %.3f-%.3f  R=%.3f  EMA90 / EMA180"
        % (year, levels["yor_low"], levels["yor_high"], levels["range"])
    )
    ax.set_ylabel("USDJPY")
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    ax.legend(loc="upper left", fontsize=8, ncol=2)

    y_vals = [
        float(year_bars["low"].min()),
        float(year_bars["high"].max()),
        levels["yor_low"],
        levels["yor_high"],
    ]
    if year_bars["ema90"].notna().any():
        y_vals.extend([float(year_bars["ema90"].min()), float(year_bars["ema90"].max())])
    if year_bars["ema180"].notna().any():
        y_vals.extend([float(year_bars["ema180"].min()), float(year_bars["ema180"].max())])
    y0, y1 = min(y_vals), max(y_vals)
    pad = max((y1 - y0) * 0.04, 0.05)
    ax.set_ylim(y0 - pad, y1 + pad)

    colors = np.where(year_bars["close"] >= year_bars["open"], "#168a5a", "#c43d3d")
    vol_ax.bar(year_bars["date"], year_bars["volume"].fillna(0.0), color=colors, alpha=0.45, width=0.75)
    vol_ax.set_ylabel("Vol")
    vol_ax.grid(True, axis="y", color="#e6e6e6", linewidth=0.5)
    vol_ax.xaxis.set_major_locator(mdates.MonthLocator(interval=1))
    vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%b"))
    for label in vol_ax.get_xticklabels():
        label.set_rotation(90)
        label.set_fontsize(7)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=135, bbox_inches="tight")
    plt.close(fig)


def build() -> dict:
    charts_dir = HUB / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)
    daily = load_daily()
    rows = []
    pngs: List[Path] = []
    skipped = []
    for year, group in daily.groupby(daily["date"].dt.year):
        year = int(year)
        levels = or_levels(group)
        if levels is None:
            skipped.append(year)
            _progress("USDJPY %d skipped (incomplete Jan-Mar OR)" % year)
            continue
        fname = "usdjpy_yearly_orb_ema_%d.png" % year
        out_path = charts_dir / fname
        draw_year(year, group.reset_index(drop=True), levels, out_path)
        pngs.append(out_path)
        rows.append(
            {
                "year": year,
                "or_days": levels["or_days"],
                "yor_high": levels["yor_high"],
                "yor_low": levels["yor_low"],
                "yor_mid": levels["yor_mid"],
                "range": levels["range"],
                "bars": int(len(group)),
                "ema90_end": float(group["ema90"].iloc[-1]) if pd.notna(group["ema90"].iloc[-1]) else np.nan,
                "ema180_end": float(group["ema180"].iloc[-1]) if pd.notna(group["ema180"].iloc[-1]) else np.nan,
                "chart": "charts/%s" % fname,
            }
        )
        _progress("wrote %s" % out_path)
    manifest = pd.DataFrame(rows)
    manifest.to_csv(HUB / "chart_manifest.csv", index=False)
    lines = [
        "# USDJPY yearly ORB + EMA90 + EMA180",
        "",
        "Daily candles from `fx/usdjpy_daily.csv`. One chart per year.",
        "Yearly ORB is the completed January-March high/low/mid, same window as `yearly_orb_scaleout3`.",
        "EMA90 and EMA180 are daily-close EMAs warmed on the full history.",
        "No trade markers.",
        "",
        "Years charted: %d. Skipped incomplete OR years: %s."
        % (len(rows), ", ".join(str(y) for y in skipped) if skipped else "none"),
        "",
        "| Year | OR days | YOR high | YOR low | R | EMA90 year-end | EMA180 year-end | Chart |",
        "|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for row in rows:
        lines.append(
            "| {year} | {or_days} | {yor_high:.3f} | {yor_low:.3f} | {range:.3f} | {ema90_end:.3f} | {ema180_end:.3f} | [{chart}]({chart}) |".format(
                **row
            )
        )
    (HUB / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"years": len(rows), "pngs": pngs, "rows": rows, "skipped": skipped}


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


def email_charts(pngs: Sequence[Path], skipped: Sequence[int]) -> int:
    batches = _pack_png_batches(pngs)
    sent = 0
    for i, batch in enumerate(batches, start=1):
        years = ", ".join(p.stem.split("_")[-1] for p in batch)
        subject = "potions: USDJPY yearly ORB EMA charts %d/%d" % (i, len(batches))
        body = "\n".join(
            [
                "USDJPY yearly charts: daily candles, Jan-Mar yearly ORB, EMA90, EMA180.",
                "Hub: %s" % HUB,
                "Batch %d of %d: %s" % (i, len(batches), years),
                "Skipped incomplete OR years: %s" % (", ".join(str(y) for y in skipped) if skipped else "none"),
                "Research only. No trades plotted.",
            ]
        )
        html_bits = ["<p>%s</p>" % body.replace("\n", "<br>")]
        for p in batch:
            html_bits.append(
                '<p><b>%s</b></p><img src="cid:%s" alt="%s" style="max-width:100%%"/>' % (p.stem, p.stem, p.stem)
            )
        send_email(subject=subject, body=body, html="\n".join(html_bits), attachments=list(batch))
        sent += 1
        _progress("emailed batch %d (%d pngs)" % (i, len(batch)))
    return sent


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="USDJPY yearly ORB + EMA90/EMA180 year charts.")
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    HUB.mkdir(parents=True, exist_ok=True)
    rid = begin_run(
        run_class="other",
        variant_slug="usdjpy_yearly_orb_ema_year_charts",
        instrument="USDJPY",
        hub_path=str(HUB.relative_to(REPO)),
        notes="Per-year USDJPY daily charts with yearly ORB, EMA90, EMA180",
    )
    try:
        result = build()
        n_emails = 0
        if args.email:
            n_emails = email_charts(result["pngs"], result["skipped"])
        email_txt = "\n".join(
            [
                "USDJPY yearly ORB + EMA90 + EMA180 charts complete.",
                "Hub: %s" % HUB,
                "Years: %d" % result["years"],
                "Skipped: %s" % (", ".join(str(y) for y in result["skipped"]) if result["skipped"] else "none"),
                "PNGs: %d  emails: %d" % (len(result["pngs"]), n_emails),
                "Research only.",
            ]
        )
        (HUB / "EMAIL.txt").write_text(email_txt + "\n", encoding="utf-8")
        complete_run(rid, trades=len(result["pngs"]), n_years=result["years"], meta={"emails": n_emails})
        _progress(email_txt)
        return 0
    except Exception:
        tb = traceback.format_exc()
        (HUB / "EMAIL.txt").write_text("FAILED\n%s\n" % tb, encoding="utf-8")
        fail_run(rid, notes=tb[-800:])
        if args.email:
            send_email(subject="potions: USDJPY yearly ORB EMA charts FAILED", body=tb[-4000:])
        raise


if __name__ == "__main__":
    raise SystemExit(main())
