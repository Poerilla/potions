"""NAS100 Monthly OCO normal-width RESEARCH_LEAD monthly charts.

Broker-like monthly ORB style (daily candles per calendar month, OR band +
TP1 levels) for the native OR-width study:

  live/state/nasdaq_monday_monthly_native_or_width

- ``normal`` months: taken fills with the usual entry/exit markers.
- Non-normal months (wide / narrow / warmup): every baseline campaign that the
  ``normal_only`` filter would sit out is marked with **purple dots** at the
  would-be entry and would-be final exit.

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.nas100_monthly_oco_normal_width_charts --email
"""

from __future__ import annotations

import argparse
import csv
import json
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

from .notify_email import send_email
from .run_ledger import log_run


REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live/state/nasdaq_monday_monthly_native_or_width"
STATE = HUB / "states/nas100_monthly_oco_S_1_1_1"
WIDTHS = HUB / "widths/nas100_monthly_oco.csv"
DEFAULT_OUT = HUB / "charts/nas100_monthly_oco_normal_only"
OR_SESSIONS = 3
PURPLE = "#7b3fb2"
REALISM = (
    "Realism baseline (2026-05-20): slippage=1 tick, fee=$1.50/RT, "
    "stop gap-through ON, stop-first same-bar, OCO-collapsed risk."
)
CAPTION = (
    "NAS100 Monthly OCO S_1_1_1 · normal_only RESEARCH_LEAD "
    "(closed N/S 1.62→14.68; holdout Δ+8.57; matched q 0.048 / shift q 0.170). "
    "Purple dots = would-be entry/exit on months the native OR-width filter sits out."
)


@dataclass(frozen=True)
class Bar:
    ts: str
    open: float
    high: float
    low: float
    close: float
    volume: float

    @property
    def day(self) -> date:
        return _parse_day(self.ts)


@dataclass(frozen=True)
class Fill:
    trade_id: str
    side: str
    quantity: int
    price: float
    ts: str
    reason: str

    @property
    def day(self) -> date:
        return _parse_day(self.ts)

    @property
    def is_entry(self) -> bool:
        return self.reason in {"entry", "runner_entry"}

    @property
    def month_key(self) -> str:
        d = self.day
        return "%04d-%02d" % (d.year, d.month)


@dataclass(frozen=True)
class SkippedTrade:
    trade_id: str
    entry_ts: str
    entry_price: float
    exit_ts: str
    exit_price: float
    net_usd: float
    month_key: str
    width_bucket: str


def _parse_day(value: str) -> date:
    text = str(value).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        return datetime.fromisoformat(text[:10]).date()


def _read_csv(path: Path) -> List[Dict[str, str]]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _load_bars(path: Path) -> List[Bar]:
    bars: List[Bar] = []
    for row in _read_csv(path):
        bars.append(
            Bar(
                ts=str(row.get("ts") or row.get("ts_event") or ""),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row.get("volume") or 0.0),
            )
        )
    bars.sort(key=lambda b: b.ts)
    return bars


def _load_fills(path: Path) -> List[Fill]:
    fills: List[Fill] = []
    for row in _read_csv(path):
        fills.append(
            Fill(
                trade_id=str(row["trade_id"]),
                side=str(row["side"]),
                quantity=int(float(row["quantity"] or 0)),
                price=float(row["price"] or 0),
                ts=str(row["ts"]),
                reason=str(row["reason"]),
            )
        )
    fills.sort(key=lambda f: (f.ts, f.trade_id, f.reason))
    return fills


def _load_widths(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for row in _read_csv(path):
        out[str(row["session_date"])] = str(row.get("width_bucket") or "unknown")
    return out


def _load_campaigns(path: Path) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for row in _read_csv(path):
        trade_id = str(row["trade_id"])
        out[trade_id] = {
            "net_usd": float(row.get("net_usd") or 0.0),
            "session_date": str(row.get("session_date") or ""),
        }
    return out


def _skipped_trades(
    fills: Sequence[Fill],
    widths: Dict[str, str],
    campaigns: Dict[str, Dict[str, Any]],
) -> List[SkippedTrade]:
    by_id: Dict[str, List[Fill]] = defaultdict(list)
    for fill in fills:
        by_id[fill.trade_id].append(fill)
    skipped: List[SkippedTrade] = []
    for trade_id, legs in by_id.items():
        camp = campaigns.get(trade_id, {})
        month = str(camp.get("session_date") or legs[0].month_key)
        bucket = widths.get(month, "unknown")
        if bucket == "normal":
            continue
        entries = [f for f in legs if f.is_entry]
        exits = [f for f in legs if not f.is_entry]
        if not entries or not exits:
            continue
        entry = entries[0]
        exit_fill = exits[-1]
        skipped.append(
            SkippedTrade(
                trade_id=trade_id,
                entry_ts=entry.ts,
                entry_price=entry.price,
                exit_ts=exit_fill.ts,
                exit_price=exit_fill.price,
                net_usd=float(camp.get("net_usd") or 0.0),
                month_key=month,
                width_bucket=bucket,
            )
        )
    skipped.sort(key=lambda t: (t.month_key, t.entry_ts, t.trade_id))
    return skipped


def _plot_candles(ax: Any, bars: Sequence[Bar]) -> Dict[str, int]:
    x_map: Dict[str, int] = {}
    width = 0.62 if len(bars) > 40 else 0.72
    if bars:
        price_span = max(b.high for b in bars) - min(b.low for b in bars)
        min_body = max(price_span * 0.001, 1e-8)
    else:
        min_body = 1e-8
    for idx, bar in enumerate(bars):
        key = bar.ts[:10]
        x_map[key] = idx
        up = bar.close >= bar.open
        color = "#089981" if up else "#f23645"
        ax.vlines(idx, bar.low, bar.high, color=color, linewidth=1.0, alpha=0.95)
        lower = min(bar.open, bar.close)
        height = max(abs(bar.close - bar.open), max((bar.high - bar.low) * 0.015, min_body))
        ax.add_patch(
            Rectangle(
                (idx - width / 2.0, lower),
                width,
                height,
                facecolor=color,
                edgecolor=color,
                linewidth=0.7,
                alpha=0.9,
            )
        )
    ax.set_xlim(-1, max(len(bars), 1))
    return x_map


def _plot_taken_fills(ax: Any, x_map: Dict[str, int], fills: Sequence[Fill]) -> None:
    y_span = ax.get_ylim()[1] - ax.get_ylim()[0]
    bump = y_span * 0.018 if y_span else 1.0
    label_count = 0
    for fill in fills:
        key = fill.ts[:10]
        if key not in x_map:
            continue
        x = x_map[key]
        marker = "^" if fill.side == "buy" else "v"
        color = "#16a34a" if fill.is_entry else "#dc2626"
        if fill.side == "sell" and fill.is_entry:
            color = "#9333ea"
        if fill.side == "buy" and not fill.is_entry:
            color = "#f97316"
        y = fill.price + (bump if marker == "^" else -bump)
        ax.scatter(
            [x],
            [fill.price],
            marker=marker,
            s=52,
            color=color,
            edgecolor="black",
            linewidth=0.35,
            zorder=5,
        )
        if label_count < 90:
            txt = "%s%d %s" % (fill.side[0].upper(), fill.quantity, fill.reason[:7])
            ax.text(
                x,
                y,
                txt,
                fontsize=6,
                ha="center",
                va="bottom" if marker == "^" else "top",
                color=color,
            )
            label_count += 1


def _plot_skipped(ax: Any, x_map: Dict[str, int], skipped: Sequence[SkippedTrade]) -> None:
    seen_entry = False
    seen_exit = False
    for trade in skipped:
        e_key = trade.entry_ts[:10]
        x_key = trade.exit_ts[:10]
        if e_key in x_map:
            ax.scatter(
                [x_map[e_key]],
                [trade.entry_price],
                marker="o",
                s=70,
                color=PURPLE,
                edgecolor="white",
                linewidth=0.6,
                zorder=6,
                label=None if seen_entry else "Not taken entry",
            )
            seen_entry = True
        if x_key in x_map:
            ax.scatter(
                [x_map[x_key]],
                [trade.exit_price],
                marker="o",
                s=70,
                color=PURPLE,
                edgecolor="black",
                linewidth=0.55,
                zorder=6,
                label=None if seen_exit else "Not taken exit",
            )
            seen_exit = True
        if e_key in x_map and x_key in x_map:
            ax.plot(
                [x_map[e_key], x_map[x_key]],
                [trade.entry_price, trade.exit_price],
                color=PURPLE,
                linewidth=1.0,
                alpha=0.55,
                linestyle="--",
                zorder=4,
            )


def _format_xaxis(ax: Any, bars: Sequence[Bar]) -> None:
    if not bars:
        return
    step = max(len(bars) // 8, 1)
    ticks = list(range(0, len(bars), step))
    if ticks[-1] != len(bars) - 1:
        ticks.append(len(bars) - 1)
    labels = [bars[idx].ts[:10] for idx in ticks]
    ax.set_xticks(ticks)
    ax.set_xticklabels(labels, rotation=30, ha="right", fontsize=8)


def _plot_month(
    *,
    out: Path,
    year: int,
    month: int,
    bars: Sequence[Bar],
    taken_fills: Sequence[Fill],
    skipped: Sequence[SkippedTrade],
    width_bucket: str,
    month_net: float,
) -> None:
    fig, ax = plt.subplots(figsize=(14, 7))
    x_map = _plot_candles(ax, bars)
    range_bars = list(bars[:OR_SESSIONS])
    if range_bars:
        rh = max(b.high for b in range_bars)
        rl = min(b.low for b in range_bars)
        rv = rh - rl
        ax.axhline(rh, color="#2563eb", linewidth=1.5, label="OR high")
        ax.axhline(rl, color="#9333ea", linewidth=1.5, label="OR low")
        ax.axhline(rh + rv, color="#2563eb", linestyle=":", linewidth=1.0, label="Long TP1")
        ax.axhline(rl - rv, color="#9333ea", linestyle=":", linewidth=1.0, label="Short TP1")
        if len(range_bars) < len(bars):
            ax.axvline(len(range_bars) - 0.5, color="#64748b", linewidth=1.0, alpha=0.7)

    status = "TAKEN (normal)" if width_bucket == "normal" else "NOT TRADED (%s)" % width_bucket
    if width_bucket == "normal":
        _plot_taken_fills(ax, x_map, taken_fills)
    else:
        _plot_skipped(ax, x_map, skipped)

    ax.set_title(
        "NAS100 Monthly OCO S_1_1_1 · %04d-%02d · %s\n"
        "campaigns taken=%d skipped=%d · month baseline net $%.0f · filter bucket=%s"
        % (
            year,
            month,
            status,
            len({f.trade_id for f in taken_fills}) if width_bucket == "normal" else 0,
            len(skipped) if width_bucket != "normal" else 0,
            month_net,
            width_bucket,
        )
    )
    ax.set_ylabel("NAS100")
    ax.legend(loc="upper left", fontsize=8)
    ax.grid(True, alpha=0.18)
    _format_xaxis(ax, bars)
    fig.tight_layout()
    fig.text(0.01, 0.005, REALISM + " | " + CAPTION, fontsize=6.5, color="#475569", ha="left")
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=150)
    plt.close(fig)


def _pack_batches(paths: Sequence[Path], max_bytes: int = 18_000_000) -> List[List[Path]]:
    batches: List[List[Path]] = []
    current: List[Path] = []
    size = 0
    for path in paths:
        nbytes = path.stat().st_size if path.exists() else 0
        if current and size + nbytes > max_bytes:
            batches.append(current)
            current = []
            size = 0
        current.append(path)
        size += nbytes
    if current:
        batches.append(current)
    return batches


def build(output: Path, *, email: bool, force: bool, limit: Optional[int]) -> Dict[str, Any]:
    output.mkdir(parents=True, exist_ok=True)
    charts_dir = output / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)

    bars = _load_bars(STATE / "bars/NAS100_D.csv")
    fills = _load_fills(STATE / "fills.csv")
    widths = _load_widths(WIDTHS)
    campaigns = _load_campaigns(STATE / "campaigns.csv")
    skipped_all = _skipped_trades(fills, widths, campaigns)

    # Map fills onto campaign session months (not fill calendar month).
    trade_month = {tid: str(meta.get("session_date") or "") for tid, meta in campaigns.items()}
    fills_by_month: Dict[str, List[Fill]] = defaultdict(list)
    for fill in fills:
        month_key = trade_month.get(fill.trade_id) or fill.month_key
        fills_by_month[month_key].append(fill)
    skipped_by_month: Dict[str, List[SkippedTrade]] = defaultdict(list)
    for trade in skipped_all:
        skipped_by_month[trade.month_key].append(trade)

    # Only months that have a campaign (taken or skipped).
    active = sorted(set(fills_by_month) | set(skipped_by_month))
    if limit is not None:
        active = active[: max(int(limit), 0)]

    manifest: List[Dict[str, Any]] = []
    built: List[Path] = []
    for month_key in active:
        year_s, month_s = month_key.split("-")
        year, month = int(year_s), int(month_s)
        month_bars = [b for b in bars if b.day.year == year and b.day.month == month]
        if not month_bars:
            continue
        bucket = widths.get(month_key, "unknown")
        month_fills = fills_by_month.get(month_key, [])
        month_skipped = skipped_by_month.get(month_key, [])
        month_trade_ids = {f.trade_id for f in month_fills}
        month_net = float(sum(float(campaigns[tid]["net_usd"]) for tid in month_trade_ids if tid in campaigns))
        rel = Path("charts") / year_s / ("%s.png" % month_key)
        out = output / rel
        if force or not out.exists():
            _plot_month(
                out=out,
                year=year,
                month=month,
                bars=month_bars,
                taken_fills=month_fills if bucket == "normal" else [],
                skipped=month_skipped if bucket != "normal" else [],
                width_bucket=bucket,
                month_net=month_net,
            )
        built.append(out)
        trade_n = (
            len(month_trade_ids)
            if bucket == "normal"
            else len(month_skipped)
        )
        manifest.append(
            {
                "month": month_key,
                "width_bucket": bucket,
                "status": "taken" if bucket == "normal" else "not_traded",
                "trades": trade_n,
                "net_usd": month_net if bucket == "normal" else sum(t.net_usd for t in month_skipped),
                "chart": rel.as_posix(),
            }
        )

    manifest_df_rows = manifest
    with (output / "chart_manifest.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=["month", "width_bucket", "status", "trades", "net_usd", "chart"],
        )
        writer.writeheader()
        writer.writerows(manifest_df_rows)

    taken = [r for r in manifest if r["status"] == "taken"]
    not_traded = [r for r in manifest if r["status"] == "not_traded"]
    taken_net = sum(float(r["net_usd"]) for r in taken)
    skipped_net = sum(float(r["net_usd"]) for r in not_traded)

    by_year: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in manifest:
        by_year[row["month"][:4]].append(row)

    lines = [
        "# NAS100 Monthly OCO · normal_only RESEARCH_LEAD charts",
        "",
        CAPTION,
        "",
        f"> {REALISM}",
        "",
        "- Hub: `live/state/nasdaq_monday_monthly_native_or_width`",
        "- Book: `nas100_monthly_oco_S_1_1_1` (`monthly_orb_v2b_oco`, OCO S_1_1_1)",
        "- Filter: trailing-60 middle-third native OR width (`normal_only`)",
        f"- Charts: **{len(manifest)}** months ({len(taken)} taken / {len(not_traded)} not traded)",
        f"- Taken net (normal months): **${taken_net:,.0f}**",
        f"- Baseline net on not-traded months (counterfactual): **${skipped_net:,.0f}**",
        "",
        "## Legend",
        "",
        "- Taken months: green/purple triangles for entries, red/orange for exits (broker-like monthly ORB style).",
        "- Not-traded months: **purple dots** at would-be entry and would-be final exit (dashed purple connector).",
        "",
    ]
    for year, rows in sorted(by_year.items()):
        lines.append(f"## {year}")
        lines.append("")
        lines.append("| Month | Status | Bucket | Trades | Net | Chart |")
        lines.append("|---|---|---|---:|---:|---|")
        for row in rows:
            lines.append(
                "| {month} | {status} | {width_bucket} | {trades} | ${net_usd:,.0f} | [{month}]({chart}) |".format(
                    **row
                )
            )
        lines.append("")
    (output / "INDEX.md").write_text("\n".join(lines), encoding="utf-8")

    zip_path = output / "nas100_monthly_oco_normal_only_charts.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in built:
            zf.write(path, arcname=path.relative_to(output).as_posix())
        zf.write(output / "INDEX.md", arcname="INDEX.md")
        zf.write(output / "chart_manifest.csv", arcname="chart_manifest.csv")

    meta = {
        "charts": len(built),
        "taken_months": len(taken),
        "not_traded_months": len(not_traded),
        "taken_net_usd": taken_net,
        "not_traded_counterfactual_net_usd": skipped_net,
        "hub": str(HUB),
        "output": str(output),
        "zip": str(zip_path),
        "decision": "RESEARCH_LEAD",
        "closed_ns_baseline_to_normal": "1.62→14.68",
    }
    (output / "RUN_COMPLETE.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    email_body = "\n".join(
        [
            "NAS100 Monthly OCO normal_only RESEARCH_LEAD charts ready.",
            "",
            "Metrics: closed N/S 1.62→14.68; holdout ΔN/S +8.57; matched q 0.048; shift q 0.170.",
            "Stance: RESEARCH_LEAD (matched/shift BH gates do not jointly clear 0.10 — no demo promote).",
            "",
            "Hub: %s" % HUB,
            "Charts: %s" % output,
            "Zip: %s" % zip_path,
            "",
            "Months charted: %d (%d taken / %d not traded)." % (len(manifest), len(taken), len(not_traded)),
            "Taken net: $%.0f. Counterfactual net on sit-outs: $%.0f." % (taken_net, skipped_net),
            "",
            "Style: broker-like monthly ORB daily candles. Not-traded campaigns use purple dots at would-be entry and final exit.",
            "INDEX.md lists every month. Full pack attached as zip (+ sample PNGs in follow-up batches when size allows).",
            "",
        ]
    )
    (output / "EMAIL.txt").write_text(email_body, encoding="utf-8")

    log_run(
        run_class="chart",
        variant_slug="nas100_monthly_oco_normal_only_charts",
        instrument="NAS100",
        hub_path=output,
        engine="banked_monthly_oco_fills_plus_daily_charts",
        trades=sum(int(r["trades"]) for r in taken),
        net_usd=taken_net,
        command=["python", "-m", "live.nas100_monthly_oco_normal_width_charts"],
        meta=meta,
        notes="Monthly ORB-style charts for RESEARCH_LEAD normal_only + purple not-traded markers",
    )

    if email:
        # Prefer zip + a small sample of taken and not-traded months so the inbox
        # has immediate visuals without blowing attachment limits.
        sample: List[Path] = []
        for row in taken[:4] + not_traded[:6]:
            sample.append(output / row["chart"])
        sample = [p for p in sample if p.exists()]
        first_atts = [zip_path] + sample
        send_email(
            subject="potions: NAS100 Monthly OCO normal_only RESEARCH_LEAD charts (zip)",
            body=email_body + "\nAttached: full zip + %d sample PNGs.\n" % len(sample),
            attachments=first_atts,
        )
        # Remaining PNGs in size-capped batches (no zip).
        remaining = [p for p in built if p not in sample]
        for i, batch in enumerate(_pack_batches(remaining), start=1):
            send_email(
                subject="potions: NAS100 Monthly OCO charts PNG batch %d" % i,
                body=email_body + "\nPNG batch %d — %d charts\n" % (i, len(batch)),
                attachments=batch,
            )

    return meta


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--output", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--limit", type=int, default=None, help="Chart only first N active months (smoke)")
    args = ap.parse_args(argv)
    meta = build(args.output, email=bool(args.email), force=bool(args.force), limit=args.limit)
    print(json.dumps(meta, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
