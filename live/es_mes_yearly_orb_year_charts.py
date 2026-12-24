"""One-chart-per-year ES/MES yearly ORB overlays (OR + TP levels, no trades).

Jan–Mar opening range from daily front-month bars. TP25 = 0.25R and TP = 1.0R
from the range edge (same geometry as ``yearly_orb_scaleout3`` limit-retest).
PNGs emailed as attachments (not zip).

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.es_mes_yearly_orb_year_charts --email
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
HUB = REPO / "live" / "state" / "es_mes_yearly_orb_year_charts"
PNG_BATCH_BYTES = 18 * 1024 * 1024
PNG_MAX_PER_EMAIL = 12

MARKETS = {
    "ES": REPO / "es" / "es_daily.csv",
    "MES": REPO / "mes" / "mes_daily.csv",
}

# yearly_orb_scaleout3 defaults
TP25_FRAC = 0.25
TP_FULL_MULT = 1.0


def _progress(msg: str) -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    line = msg.rstrip() + "\n"
    with (HUB / "PROGRESS.log").open("a", encoding="utf-8") as fh:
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


def _or_levels(year_bars: pd.DataFrame) -> dict | None:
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
    rng = rh - rl
    return {
        "yor_high": rh,
        "yor_low": rl,
        "yor_mid": (rh + rl) / 2.0,
        "range": rng,
        "long_tp25": rh + rng * TP25_FRAC,
        "long_tp": rh + rng * TP_FULL_MULT,
        "short_tp25": rl - rng * TP25_FRAC,
        "short_tp": rl - rng * TP_FULL_MULT,
        "or_start": opening["date"].iloc[0],
        "or_end": opening["date"].iloc[-1],
        "or_days": int(len(opening)),
    }


def _draw_year(instrument: str, year: int, year_bars: pd.DataFrame, levels: dict, out_path: Path) -> None:
    fig, (ax, vol_ax) = plt.subplots(
        2,
        1,
        figsize=(18, 8.5),
        sharex=True,
        gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04},
    )
    plot_candles(ax, year_bars, width_days=0.62)
    ax.axvspan(levels["or_start"], levels["or_end"], color="#90caf9", alpha=0.22, zorder=0, label="Jan–Mar OR window")
    ax.axhspan(levels["yor_low"], levels["yor_high"], color="#90caf9", alpha=0.10, zorder=0)
    apr = pd.Timestamp(year=int(year), month=4, day=1)
    ax.axvline(apr, color="#333333", linestyle="--", linewidth=0.9, alpha=0.55, label="Apr trade start")

    overlays = [
        (levels["yor_high"], "YOR high", "#0057b8", "-", 1.35),
        (levels["yor_low"], "YOR low", "#0057b8", "-", 1.35),
        (levels["yor_mid"], "YOR mid", "#455a64", ":", 0.9),
        (levels["long_tp25"], "Long TP25 (0.25R)", "#2e7d32", "--", 1.15),
        (levels["long_tp"], "Long TP (1R)", "#1b5e20", "-", 1.35),
        (levels["short_tp25"], "Short TP25 (0.25R)", "#c62828", "--", 1.15),
        (levels["short_tp"], "Short TP (1R)", "#b71c1c", "-", 1.35),
    ]
    x_left = year_bars["date"].iloc[0]
    for value, label, color, style, lw in overlays:
        ax.axhline(value, color=color, linestyle=style, linewidth=lw, alpha=0.88, label=label)
        ax.text(x_left, value, "  %s  %.2f" % (label, value), color=color, fontsize=7, va="bottom")

    ax.set_title(
        "%s yearly ORB %d  (no trades)  OR %.2f–%.2f  R=%.2f"
        % (instrument, year, levels["yor_low"], levels["yor_high"], levels["range"])
    )
    ax.set_ylabel(instrument)
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    ax.legend(loc="upper left", fontsize=8, ncol=2)

    if "volume" in year_bars.columns:
        colors = np.where(year_bars["close"] >= year_bars["open"], "#168a5a", "#c43d3d")
        vol_ax.bar(year_bars["date"], year_bars["volume"], color=colors, alpha=0.45, width=0.75)
    vol_ax.set_ylabel("Vol")
    vol_ax.grid(True, axis="y", color="#e6e6e6", linewidth=0.5)
    vol_ax.xaxis.set_major_locator(mdates.MonthLocator(interval=1))
    vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%b"))
    for label in vol_ax.get_xticklabels():
        label.set_rotation(90)
        label.set_fontsize(7)

    fig.savefig(out_path, dpi=135, bbox_inches="tight")
    plt.close(fig)


def build_market(instrument: str, daily_path: Path) -> dict:
    out_dir = HUB / instrument.lower()
    charts_dir = out_dir / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)
    daily = pd.read_csv(daily_path, parse_dates=["date"]).sort_values("date")
    daily["date"] = pd.to_datetime(daily["date"]).dt.tz_localize(None)
    rows = []
    pngs: List[Path] = []
    for year, group in daily.groupby(daily["date"].dt.year):
        year = int(year)
        levels = _or_levels(group)
        if levels is None:
            _progress("%s %d skipped (incomplete Jan–Mar OR)" % (instrument, year))
            continue
        fname = "%s_yearly_orb_%d.png" % (instrument.lower(), year)
        rel = Path("charts") / fname
        out_path = out_dir / rel
        _draw_year(instrument, year, group.reset_index(drop=True), levels, out_path)
        pngs.append(out_path)
        rows.append(
            {
                "instrument": instrument,
                "year": year,
                "or_days": levels["or_days"],
                "yor_high": levels["yor_high"],
                "yor_low": levels["yor_low"],
                "range": levels["range"],
                "long_tp25": levels["long_tp25"],
                "long_tp": levels["long_tp"],
                "short_tp25": levels["short_tp25"],
                "short_tp": levels["short_tp"],
                "bars": int(len(group)),
                "chart": str(rel),
            }
        )
        _progress("wrote %s" % out_path)
    pd.DataFrame(rows).to_csv(out_dir / "chart_manifest.csv", index=False)
    lines = [
        "# %s yearly ORB — one chart per year" % instrument,
        "",
        "Daily candles. **No trades.** Jan–Mar yearly opening range (blue band) plus TP25 (0.25R) and TP (1R) on both sides. Source `%s`."
        % daily_path,
        "",
        "| Year | OR days | YOR high | YOR low | R | Long TP25 | Long TP | Short TP25 | Short TP | Chart |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for row in rows:
        lines.append(
            "| {year} | {or_days} | {yor_high:.2f} | {yor_low:.2f} | {range:.2f} | {long_tp25:.2f} | {long_tp:.2f} | {short_tp25:.2f} | {short_tp:.2f} | [{chart}]({chart}) |".format(
                **row
            )
        )
    (out_dir / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"instrument": instrument, "years": len(rows), "pngs": pngs, "rows": rows, "index": out_dir / "INDEX.md"}


def _email_batches(instrument: str, pngs: Sequence[Path], extra: str) -> int:
    batches = _pack_png_batches(pngs)
    sent = 0
    for i, batch in enumerate(batches, start=1):
        years = ", ".join(p.stem.split("_")[-1] for p in batch)
        subject = "potions: %s yearly ORB charts %d/%d (no zip)" % (instrument, i, len(batches))
        body = "\n".join(
            [
                "%s yearly ORB — one daily chart per year, no trade markers." % instrument,
                "Hub: %s" % HUB,
                extra,
                "Batch %d of %d: %s" % (i, len(batches), years),
                "Overlays: Jan–Mar OR high/low/mid, Long/Short TP25 (0.25R), Long/Short TP (1R).",
                "PNG attachments (not zip).",
            ]
        )
        html_bits = ["<p>%s</p>" % body.replace("\n", "<br>")]
        for p in batch:
            html_bits.append('<p><b>%s</b></p><img src="cid:%s" alt="%s" style="max-width:100%%"/>' % (p.stem, p.stem, p.stem))
        send_email(subject=subject, body=body, html="\n".join(html_bits), attachments=batch)
        sent += 1
        _progress("emailed %s batch %d (%d pngs)" % (instrument, i, len(batch)))
    return sent


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ES/MES yearly ORB year charts (OR + TP, no trades).")
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--output-root", type=Path, default=None)
    args = parser.parse_args(argv)
    global HUB
    if args.output_root is not None:
        HUB = args.output_root
    HUB.mkdir(parents=True, exist_ok=True)
    rid = begin_run(
        run_class="other",
        variant_slug="es_mes_yearly_orb_year_charts",
        instrument="ES,MES",
        hub_path=str(HUB.relative_to(REPO)),
        notes="Per-year daily charts with YOR + TP levels, no trades; email PNG not zip",
    )
    try:
        results = []
        all_pngs: List[Path] = []
        n_emails = 0
        for instrument, path in MARKETS.items():
            res = build_market(instrument, path)
            results.append(res)
            all_pngs.extend(res["pngs"])
        extra = "Years: " + "; ".join("%s %d" % (r["instrument"], r["years"]) for r in results)
        if args.email:
            for res in results:
                n_emails += _email_batches(res["instrument"], res["pngs"], extra)
        index_lines = [
            "# ES / MES yearly ORB year charts",
            "",
            extra,
            "",
            "No trades plotted. Email PNG attachments, not zip.",
            "",
        ]
        for res in results:
            index_lines.append("- [%s](%s/INDEX.md) — %d years" % (res["instrument"], res["instrument"].lower(), res["years"]))
        (HUB / "INDEX.md").write_text("\n".join(index_lines) + "\n", encoding="utf-8")
        email_txt = "\n".join(
            [
                "ES/MES yearly ORB year charts complete.",
                "Hub: %s" % HUB,
                extra,
                "PNGs: %d  emails: %d  (no zip)" % (len(all_pngs), n_emails),
            ]
        )
        (HUB / "EMAIL.txt").write_text(email_txt + "\n", encoding="utf-8")
        complete_run(rid, trades=len(all_pngs), n_years=sum(r["years"] for r in results), meta={"emails": n_emails})
        _progress(email_txt)
        return 0
    except Exception:
        tb = traceback.format_exc()
        (HUB / "EMAIL.txt").write_text("FAILED\n%s\n" % tb, encoding="utf-8")
        fail_run(rid, notes=tb[-800:])
        if args.email:
            send_email(subject="potions: ES/MES yearly ORB charts FAILED", body=tb[-4000:])
        raise


if __name__ == "__main__":
    raise SystemExit(main())
