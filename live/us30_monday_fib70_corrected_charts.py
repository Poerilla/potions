"""Direction-correct US30 Monday OR fib70 trade charts.

The legacy chart pack used a generic campaign loader that interpreted every buy
as an entry and every sell as an exit.  That reverses short campaigns.  This
driver instead treats the Engine fill whose reason is ``entry`` as authoritative
and plots every fill belonging to the same trade ID.  Monday's completed RTH
opening range is read from the strategy's causal feature snapshots.
"""

from __future__ import annotations

import argparse
import html
import json
import random
import shutil
import zipfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import pandas as pd

from .build_nq_1m_10am_open_sample_charts import plot_candles
from .fx_data import load_fx_1m_by_ny_date
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run


REPO = Path(__file__).resolve().parents[1]
AUDIT_HUB = REPO / "live/state/us30_monday_fib70_cont_improvement_20261218"
STATE = AUDIT_HUB / "states/fib700_touch"
OUT = AUDIT_HUB / "chart_packs/fib700_touch_corrected"
ONE_MINUTE = REPO / "fx/us30_1m.csv"
NY = "America/New_York"
SAMPLE_SEED = 20261218

FILL_COLORS = {
    "entry": "#075985",
    "dd30": "#f59e0b",
    "dd50": "#dc2626",
    "stop": "#7f1d1d",
    "target": "#15803d",
    "week_end": "#111827",
    "flatten": "#111827",
}


def _ny(value: Any) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        return ts.tz_localize("UTC").tz_convert(NY)
    return ts.tz_convert(NY)


def _monday(value: pd.Timestamp) -> date:
    return (value.normalize() - pd.Timedelta(days=value.weekday())).date()


def _or_by_week(features: pd.DataFrame) -> Dict[str, Tuple[float, float]]:
    rows = features[features["feature_name"].astype(str) == "monday_or_range"]
    out: Dict[str, Tuple[float, float]] = {}
    for row in rows.itertuples(index=False):
        try:
            high_text, low_text = str(row.value_ref).split("/", 1)
            metadata = json.loads(str(row.metadata_json or "{}"))
            week = str(metadata.get("week_monday") or _monday(_ny(row.current_bar_ts)))
            out[week] = (float(high_text), float(low_text))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
    return out


def _date_frames(
    grouped: Mapping[date, pd.DataFrame],
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> pd.DataFrame:
    frames: List[pd.DataFrame] = []
    current = start.date()
    while current <= end.date():
        frame = grouped.get(current)
        if frame is not None and not frame.empty:
            part = frame.copy()
            if part.index.tz is None:
                part.index = part.index.tz_localize(NY)
            else:
                part.index = part.index.tz_convert(NY)
            frames.append(part)
        current += timedelta(days=1)
    if not frames:
        return pd.DataFrame()
    bars = pd.concat(frames).sort_index()
    bars = bars[~bars.index.duplicated(keep="last")]
    return bars[(bars.index >= start) & (bars.index <= end)]


def _display_bars(raw: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> Tuple[pd.DataFrame, str]:
    span = end - start
    if span <= pd.Timedelta(hours=10):
        return raw, "1m"
    bars = (
        raw.resample("15min", label="left", closed="left")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .dropna(subset=["open", "high", "low", "close"])
    )
    return bars, "15m"


def _entry_fill(group: pd.DataFrame) -> pd.Series:
    entries = group[group["reason"].astype(str) == "entry"].sort_values("ts")
    if len(entries) != 1:
        raise ValueError("trade must have exactly one entry fill; found %d" % len(entries))
    return entries.iloc[0]


def _plot_trade(
    row: pd.Series,
    fills: pd.DataFrame,
    grouped_bars: Mapping[date, pd.DataFrame],
    or_levels: Mapping[str, Tuple[float, float]],
    path: Path,
) -> Dict[str, Any]:
    fills = fills.sort_values(["ts", "fill_id"]).copy()
    entry = _entry_fill(fills)
    entry_ts = _ny(entry["ts"])
    exit_fills = fills[fills["reason"].astype(str) != "entry"]
    exit_ts = _ny(exit_fills["ts"].max()) if not exit_fills.empty else entry_ts
    side = "long" if str(entry["side"]) == "buy" else "short"
    if side != str(row["side"]):
        raise ValueError("campaign/fill side mismatch for %s" % row["trade_id"])

    week = _monday(entry_ts)
    week_key = week.isoformat()
    if week_key not in or_levels:
        raise ValueError("missing Monday OR for %s" % week_key)
    mon_high, mon_low = or_levels[week_key]

    monday_open = pd.Timestamp(week, tz=NY) + pd.Timedelta(hours=9, minutes=30)
    start = min(monday_open, entry_ts - pd.Timedelta(minutes=60))
    end = max(exit_ts + pd.Timedelta(minutes=30), entry_ts + pd.Timedelta(minutes=60))
    raw = _date_frames(grouped_bars, start, end)
    if raw.empty:
        raise ValueError("no US30 bars for %s" % row["trade_id"])
    bars, timeframe = _display_bars(raw, start, end)

    result = {
        "trade_id": str(row["trade_id"]),
        "week_monday": week_key,
        "entry_ts": entry_ts.isoformat(),
        "exit_ts": exit_ts.isoformat(),
        "side": side,
        "net_usd": float(row["net_usd"]),
        "outcome": "win" if float(row["net_usd"]) > 0 else "loss" if float(row["net_usd"]) < 0 else "flat",
        "monday_or_high": mon_high,
        "monday_or_low": mon_low,
        "monday_or_width": mon_high - mon_low,
        "fills": int(len(fills)),
        "timeframe": timeframe,
        "chart": str(path.relative_to(OUT)),
    }
    if path.exists():
        return result

    fig, (ax, vol_ax) = plt.subplots(
        2,
        1,
        figsize=(18, 8.5),
        sharex=True,
        gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04},
    )
    width_minutes = 1 if timeframe == "1m" else 15
    width_days = (width_minutes / (24 * 60)) * 0.72
    plot_candles(ax, bars, width_days=width_days)

    up = bars["close"] >= bars["open"]
    colors = ["#168a5a" if flag else "#c43d3d" for flag in up]
    vol_ax.bar(bars.index, bars["volume"], width=width_days, color=colors, alpha=0.45)

    ax.axhspan(mon_low, mon_high, color="#0284c7", alpha=0.08, label="Monday OR")
    ax.axhline(mon_high, color="#0369a1", lw=1.15, ls="--", label="Monday OR high")
    ax.axhline(mon_low, color="#0369a1", lw=1.15, ls="--", label="Monday OR low")
    ax.axhline((mon_high + mon_low) / 2.0, color="#38bdf8", lw=0.8, ls=":", label="Monday OR mid")

    for fill in fills.itertuples(index=False):
        ts = _ny(fill.ts)
        reason = str(fill.reason)
        color = FILL_COLORS.get(reason, "#475569")
        if reason == "entry":
            marker = "^" if side == "long" else "v"
            size = 125
        else:
            marker = "x"
            size = 85
        ax.scatter([ts], [float(fill.price)], marker=marker, s=size, color=color, zorder=12)
        offset = 24 if reason == "entry" else -27
        ax.annotate(
            "%s q%s @ %.1f" % (reason, int(float(fill.quantity)), float(fill.price)),
            xy=(ts, float(fill.price)),
            xytext=(5, offset),
            textcoords="offset points",
            fontsize=7,
            color=color,
            weight="bold" if reason == "entry" else "normal",
            arrowprops={"arrowstyle": "->", "color": color, "lw": 0.7},
        )

    net = float(row["net_usd"])
    outcome = "WIN" if net > 0 else "LOSS" if net < 0 else "FLAT"
    ax.set_title(
        "US30 Monday OR fib70 touch | %s | %s %s | net %+.1f | %s bars"
        % (week_key, side.upper(), outcome, net, timeframe),
        loc="left",
        fontsize=13,
        weight="bold",
    )
    ax.text(
        0.995,
        0.99,
        "OR %.1f / %.1f  width %.1f\ntrade %s" % (mon_high, mon_low, mon_high - mon_low, row["trade_id"]),
        transform=ax.transAxes,
        ha="right",
        va="top",
        fontsize=8,
        color="#334155",
        bbox={"boxstyle": "round,pad=0.35", "facecolor": "white", "edgecolor": "#cbd5e1", "alpha": 0.9},
    )
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    vol_ax.grid(True, axis="y", color="#e2e2e2", linewidth=0.45, alpha=0.65)
    ax.legend(loc="upper left", fontsize=8, ncol=4)
    locator = mdates.HourLocator(interval=1 if timeframe == "1m" else 6, tz=bars.index.tz)
    vol_ax.xaxis.set_major_locator(locator)
    vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d\n%H:%M", tz=bars.index.tz))
    vol_ax.tick_params(axis="x", labelrotation=90, labelsize=7)
    vol_ax.set_ylabel("volume")
    fig.text(
        0.01,
        0.005,
        "Direction source: reason=entry fill. All markers are authoritative Engine fills. "
        "Monday OR source: causal completed-range feature snapshot.",
        fontsize=7,
        color="#475569",
    )
    fig.subplots_adjust(left=0.055, right=0.995, top=0.925, bottom=0.15)
    fig.savefig(path, dpi=135, bbox_inches="tight")
    plt.close(fig)

    return result


def _sample_archives(sample: Sequence[Mapping[str, Any]]) -> List[Path]:
    archives: List[Path] = []
    for chunk_start in range(0, len(sample), 10):
        chunk = sample[chunk_start : chunk_start + 10]
        path = OUT / ("email_random50_part%02d.zip" % (chunk_start // 10 + 1))
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for row in chunk:
                archive.write(OUT / str(row["chart"]), arcname=Path(str(row["chart"])).name)
        archives.append(path)
    return archives


def _write_indexes(
    manifest: Sequence[Mapping[str, Any]],
    sample: Sequence[Mapping[str, Any]],
    *,
    total_campaigns: int,
) -> None:
    pd.DataFrame(manifest).to_csv(OUT / "chart_manifest.csv", index=False)
    pd.DataFrame(sample).to_csv(OUT / "random50_manifest.csv", index=False)

    lines = [
        "# US30 Monday OR fib70 touch - corrected trade charts",
        "",
        "- Direction comes only from the fill marked `reason=entry`; short campaigns are no longer reversed.",
        "- Every Engine fill for the trade ID is plotted at its actual timestamp and price.",
        "- The completed Monday OR is shaded and its high, low, and midpoint are shown.",
        "- Source campaigns: **%d**; deterministic random review pack: **%d** charts; sample seed: `%d`."
        % (total_campaigns, len(sample), SAMPLE_SEED),
        "",
        "| # | week | side | result | net | OR width | chart |",
        "|---:|---|---|---|---:|---:|---|",
    ]
    for idx, row in enumerate(manifest, start=1):
        lines.append(
            "| %d | %s | %s | %s | %+.1f | %.1f | [%s](%s) |"
            % (
                idx,
                row["week_monday"],
                row["side"],
                row["outcome"],
                row["net_usd"],
                row["monday_or_width"],
                Path(str(row["chart"])).name,
                row["chart"],
            )
        )
    (OUT / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    cards = []
    for row in sample:
        chart = html.escape(str(row["chart"]))
        cards.append(
            '<article><img src="%s" loading="lazy"><p><b>%s %s</b> net %+.1f, OR %.1f</p></article>'
            % (chart, html.escape(str(row["side"])), html.escape(str(row["outcome"])), row["net_usd"], row["monday_or_width"])
        )
    gallery = """<!doctype html><meta charset="utf-8"><title>US30 fib70 corrected random 50</title>
<style>body{font:15px Georgia,serif;background:#f4f1e8;color:#172033;margin:24px}h1{font:700 30px Georgia}main{display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:18px}article{background:#fff;padding:10px;border:1px solid #cbd5e1}img{width:100%%;height:auto}p{margin:8px 4px 2px}</style>
<h1>US30 Monday OR fib70 touch: corrected random 50</h1><p>Seed %d. Blue band is the completed Monday OR. Markers are authoritative Engine fills.</p><main>%s</main>""" % (SAMPLE_SEED, "".join(cards))
    (OUT / "random50_gallery.html").write_text(gallery, encoding="utf-8")


def build(*, force: bool = False, sample_n: int = 50) -> Dict[str, Any]:
    run_id = begin_run(
        run_class="audit",
        variant_slug="us30_monday_fib70_corrected_charts",
        instrument="US30",
        hub_path=str(OUT.relative_to(REPO)),
        meta={"source_state": str(STATE.relative_to(REPO)), "sample_seed": SAMPLE_SEED},
    )
    try:
        if force and OUT.exists():
            shutil.rmtree(OUT)
        charts = OUT / "charts"
        charts.mkdir(parents=True, exist_ok=True)

        campaigns = pd.read_csv(STATE / "campaigns_corrected.csv")
        total_campaigns = len(campaigns)
        rng = random.Random(SAMPLE_SEED)
        selected_indices = sorted(rng.sample(list(campaigns.index), min(int(sample_n), total_campaigns)))
        campaigns = campaigns.loc[selected_indices].sort_values("entry_ts").reset_index(drop=False)
        fills = pd.read_csv(STATE / "fills.csv")
        fills["ts"] = pd.to_datetime(fills["ts"], utc=True)
        features = pd.read_csv(STATE / "feature_snapshots.csv")
        or_levels = _or_by_week(features)
        grouped_bars = load_fx_1m_by_ny_date(ONE_MINUTE, "US30")
        fill_groups = {str(key): value.copy() for key, value in fills.groupby("trade_id", sort=False)}

        manifest: List[Dict[str, Any]] = []
        errors: List[Dict[str, str]] = []
        for idx, row in campaigns.sort_values("entry_ts").reset_index(drop=True).iterrows():
            trade_id = str(row["trade_id"])
            group = fill_groups.get(trade_id)
            if group is None or group.empty:
                errors.append({"trade_id": trade_id, "error": "missing fills"})
                continue
            fname = "%04d_%s.png" % (idx + 1, trade_id)
            try:
                manifest.append(_plot_trade(row, group, grouped_bars, or_levels, charts / fname))
            except Exception as exc:  # retain a complete, auditable error list
                errors.append({"trade_id": trade_id, "error": str(exc)})
            if (idx + 1) % 25 == 0:
                print("charted %d/%d" % (idx + 1, len(campaigns)), flush=True)

        pd.DataFrame(errors, columns=["trade_id", "error"]).to_csv(OUT / "chart_errors.csv", index=False)
        if errors:
            raise RuntimeError("chart generation had %d errors; see chart_errors.csv" % len(errors))
        if len(manifest) != len(campaigns):
            raise RuntimeError("chart count mismatch %d != %d" % (len(manifest), len(campaigns)))

        sample = list(manifest)
        _write_indexes(manifest, sample, total_campaigns=total_campaigns)
        archives = _sample_archives(sample)
        meta = {
            "charts": len(manifest),
            "source_campaigns": total_campaigns,
            "sample_charts": len(sample),
            "sample_seed": SAMPLE_SEED,
            "source_state": str(STATE.relative_to(REPO)),
            "direction_rule": "single reason=entry fill",
            "monday_or_rule": "monday_or_range feature snapshot value_ref",
            "sample_archives": [str(path.relative_to(OUT)) for path in archives],
        }
        (OUT / "RUN_META.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        complete_run(run_id, trades=len(manifest), notes="direction-correct charts; Monday OR included")
        return meta
    except Exception as exc:
        fail_run(run_id, notes=str(exc))
        raise


def email_report(meta: Mapping[str, Any]) -> None:
    archives = [OUT / str(path) for path in meta["sample_archives"]]
    body = (
        "US30 Monday OR fib70 corrected chart pack complete.\n\n"
        "Source campaigns: %d\nRandom charts: %d (seed %d)\n"
        "Direction: authoritative reason=entry fill; all trade fills plotted.\n"
        "Monday OR: completed range shown as high/low/mid lines and blue band.\n"
        "Hub: %s\n"
        % (meta["source_campaigns"], meta["sample_charts"], meta["sample_seed"], OUT)
    )
    html_body = (
        "<h2>US30 Monday OR fib70 corrected chart pack</h2>"
        "<p><b>%d</b> source campaigns; attached deterministic random <b>%d</b> charts (seed %d).</p>"
        "<p>Direction now comes only from the Engine fill marked <code>reason=entry</code>. "
        "Every fill is plotted at its actual timestamp and price. The completed Monday OR is "
        "shown as a blue band with high, low, and midpoint.</p><p>Hub: <code>%s</code></p>"
        % (meta["source_campaigns"], meta["sample_charts"], meta["sample_seed"], html.escape(str(OUT)))
    )
    send_email(
        subject="potions: US30 fib70 corrected charts + random 50",
        body=body,
        html=html_body,
        to="tshepok13@gmail.com",
        attachments=[OUT / "random50_manifest.csv", OUT / "random50_gallery.html", *archives],
    )
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    (OUT / "EMAIL.html").write_text(html_body, encoding="utf-8")


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--sample-n", type=int, default=50)
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)
    meta = build(force=args.force, sample_n=args.sample_n)
    if args.email:
        email_report(meta)
    print(json.dumps(meta, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
