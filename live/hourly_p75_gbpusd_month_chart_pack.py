"""Random monthly GBPUSD 1h chart pack with causal hourly P75 ranges.

One PNG per randomly selected calendar month of GBPUSD hourly candles, with:
  - the same causal expanding P75 construction as the daily P75 year charts
  - each hourly P75 candle ``[low, high]`` shaded until the next hourly P75
  - SuperTrend ATR(14)×3 and P75 trigger markers

  python -m live.hourly_p75_gbpusd_month_chart_pack --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .daily_p75_gbpusd_year_chart_pack import plot_fx_candles, replay_causal_p75
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HOURLY_PARQUET = REPO / "live" / "state" / "_cache" / "bars" / "gbpusd_1h.parquet"
HOURLY_CSV = REPO / "fx" / "gbpusd_1h.csv"
DEFAULT_HUB = REPO / "live" / "state" / "hourly_p75_gbpusd_month_charts"
NY = "America/New_York"
MIN_MONTH_BARS = 400
DEFAULT_N = 30
DEFAULT_SEED = 20261220
PNG_MAX_PER_EMAIL = 8
PNG_BATCH_BYTES = 18 * 1024 * 1024
CANDLE_WIDTH_DAYS = (1.0 / 24.0) * 0.70


def load_hourly() -> pd.DataFrame:
    if HOURLY_PARQUET.exists():
        df = pd.read_parquet(HOURLY_PARQUET)
        df["ts"] = pd.to_datetime(df["ts"])
        if df["ts"].dt.tz is None:
            df["ts"] = df["ts"].dt.tz_localize(NY, ambiguous="NaT", nonexistent="shift_forward")
        else:
            df["ts"] = df["ts"].dt.tz_convert(NY)
    else:
        df = pd.read_csv(HOURLY_CSV)
        df["ts"] = pd.to_datetime(df["ts_event"], utc=True).dt.tz_convert(NY)
    df = df.sort_values("ts").drop_duplicates(subset=["ts"], keep="last").set_index("ts")
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"])
    ok = (
        (df["open"] > 0)
        & (df["high"] > 0)
        & (df["low"] > 0)
        & (df["close"] > 0)
        & (df["high"] >= df["low"])
    )
    return df.loc[ok, ["open", "high", "low", "close", "volume"]]


def complete_months(df: pd.DataFrame) -> List[pd.Period]:
    naive = df.index.tz_convert(NY).tz_localize(None)
    months = naive.to_period("M")
    counts = pd.Series(1, index=months).groupby(level=0).sum()
    first = months.min()
    last = months.max()
    keep: List[pd.Period] = []
    for ym, n in counts.items():
        if ym == first or ym == last:
            # Drop a partial first/last month of the tape.
            month_start = ym.to_timestamp(how="start")
            month_end = (ym + 1).to_timestamp(how="start")
            sub = df[(naive >= month_start) & (naive < month_end)]
            if sub.empty:
                continue
            if sub.index[0] > pd.Timestamp(month_start).tz_localize(NY) + pd.Timedelta(days=3):
                continue
            if sub.index[-1] < pd.Timestamp(month_end).tz_localize(NY) - pd.Timedelta(days=4):
                continue
        if int(n) >= MIN_MONTH_BARS:
            keep.append(ym)
    return keep


def pick_months(eligible: Sequence[pd.Period], n: int, seed: int) -> List[pd.Period]:
    rng = np.random.default_rng(int(seed))
    pool = list(eligible)
    if n >= len(pool):
        return sorted(pool)
    idx = rng.choice(len(pool), size=int(n), replace=False)
    return sorted(pool[i] for i in idx)


def month_slice(df: pd.DataFrame, ym: pd.Period) -> pd.DataFrame:
    start = pd.Timestamp(ym.to_timestamp(how="start")).tz_localize(NY)
    end = pd.Timestamp((ym + 1).to_timestamp(how="start")).tz_localize(NY)
    return df[(df.index >= start) & (df.index < end)].copy()


def plot_month(ym: pd.Period, df: pd.DataFrame, out_png: Path) -> Dict[str, object]:
    fig, (ax, vol_ax) = plt.subplots(
        2,
        1,
        figsize=(18, 8.5),
        sharex=True,
        gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04},
    )

    bull_rng = df["p75_side"] == 1
    bear_rng = df["p75_side"] == -1
    if bull_rng.any():
        ax.fill_between(
            df.index,
            df["p75_lo"].where(bull_rng),
            df["p75_hi"].where(bull_rng),
            step="post",
            color="#f5b041",
            alpha=0.28,
            zorder=1,
            label="Hourly P75 [L,H] → next P75 (bull)",
        )
        ax.step(
            df.index,
            df["p75_hi"].where(bull_rng),
            where="post",
            color="#d35400",
            ls=":",
            lw=0.95,
            alpha=0.85,
            zorder=2,
        )
        ax.step(
            df.index,
            df["p75_lo"].where(bull_rng),
            where="post",
            color="#d35400",
            ls=":",
            lw=0.95,
            alpha=0.85,
            zorder=2,
        )
    if bear_rng.any():
        ax.fill_between(
            df.index,
            df["p75_lo"].where(bear_rng),
            df["p75_hi"].where(bear_rng),
            step="post",
            color="#e74c3c",
            alpha=0.18,
            zorder=1,
            label="Hourly P75 [L,H] → next P75 (bear)",
        )
        ax.step(
            df.index,
            df["p75_hi"].where(bear_rng),
            where="post",
            color="#c0392b",
            ls=":",
            lw=0.95,
            alpha=0.85,
            zorder=2,
        )
        ax.step(
            df.index,
            df["p75_lo"].where(bear_rng),
            where="post",
            color="#c0392b",
            ls=":",
            lw=0.95,
            alpha=0.85,
            zorder=2,
        )

    plot_fx_candles(ax, df, width_days=CANDLE_WIDTH_DAYS)

    bull = df["supertrend"].where(df["st_trend"] == 1)
    bear = df["supertrend"].where(df["st_trend"] == -1)
    ax.step(df.index, bull, where="post", color="#009c5b", linewidth=1.15, label="1h ST ATR(14)×3 bull", zorder=5)
    ax.step(df.index, bear, where="post", color="#d62728", linewidth=1.15, label="1h ST ATR(14)×3 bear", zorder=5)

    trigs = df[df["is_p75"]]
    if len(trigs):
        ax.scatter(
            trigs.index,
            np.where(trigs["st_trend"] == 1, trigs["high"], trigs["low"]),
            marker="D",
            s=36,
            color="#7b3fb2",
            edgecolors="white",
            lw=0.45,
            zorder=9,
            label=f"Hourly P75 trigger ({len(trigs)})",
        )

    carried = bool(np.isfinite(df["p75_hi"].iloc[0])) and not bool(df["is_p75"].iloc[0])
    n_p75 = int(df["is_p75"].sum())
    ax.set_title(
        f"GBPUSD 1h P75 — {ym}  ({len(df)} hours, {n_p75} P75 this month"
        + (", range carried in" if carried else "")
        + ")",
        fontsize=12,
        weight="bold",
    )
    ax.set_ylabel("GBPUSD")
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    handles, labels = ax.get_legend_handles_labels()
    seen = {}
    for h, lab in zip(handles, labels):
        if lab and lab not in seen:
            seen[lab] = h
    if seen:
        ax.legend(seen.values(), seen.keys(), loc="lower right", fontsize=8)

    colors = np.where(df["close"] >= df["open"], "#168a5a", "#c43d3d")
    vol_ax.bar(df.index, df["volume"], color=colors, alpha=0.45, width=CANDLE_WIDTH_DAYS)
    vol_ax.set_ylabel("Vol")
    vol_ax.grid(True, axis="y", color="#e6e6e6", linewidth=0.5)
    vol_ax.xaxis.set_major_locator(mdates.DayLocator(interval=2, tz=df.index.tz))
    vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %d", tz=df.index.tz))
    for label in vol_ax.get_xticklabels():
        label.set_rotation(90)
        label.set_fontsize(7)

    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=135, bbox_inches="tight")
    plt.close(fig)
    return {
        "month": str(ym),
        "hours": int(len(df)),
        "p75_triggers": n_p75,
        "carried_range": carried,
        "range_lo": float(df["p75_lo"].iloc[-1]) if np.isfinite(df["p75_lo"].iloc[-1]) else None,
        "range_hi": float(df["p75_hi"].iloc[-1]) if np.isfinite(df["p75_hi"].iloc[-1]) else None,
        "chart": out_png.name,
    }


def _pack_png_batches(paths: Sequence[Path]) -> List[List[Path]]:
    batches: List[List[Path]] = []
    cur: List[Path] = []
    cur_bytes = 0
    for p in paths:
        if not p.exists():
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


def write_index(hub: Path, manifest: pd.DataFrame, seed: int, n_eligible: int) -> None:
    lines = [
        "# GBPUSD hourly P75 — random monthly 1h chart pack",
        "",
        "One chart per randomly selected calendar month of **hourly candles**.",
        "Each hourly P75 trigger candle's `[low, high]` is shaded and held until the next hourly P75 candle.",
        "P75 uses the same causal expanding SuperTrend ATR(14)×3 construction as the GBPUSD daily P75 year charts.",
        "",
        f"- Instrument: GBPUSD 1h (`{HOURLY_PARQUET.relative_to(REPO)}`)",
        f"- Eligible complete months: {n_eligible}",
        f"- Sample: {len(manifest)} months, seed `{seed}`",
        f"- Charts: {len(manifest)}",
        "",
        "| # | month | hours | P75 | carried range | chart |",
        "|---:|---|---:|---:|---|---|",
    ]
    for i, rec in enumerate(manifest.itertuples(index=False), start=1):
        lines.append(
            f"| {i} | {rec.month} | {int(rec.hours)} | {int(rec.p75_triggers)} | "
            f"{bool(rec.carried_range)} | [{rec.chart}](charts/{rec.chart}) |"
        )
    (hub / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    html = [
        "<html><head><title>GBPUSD hourly P75 monthly charts</title></head><body>",
        "<h1>GBPUSD hourly P75 — random monthly 1h charts</h1>",
        "<p>Each hourly P75 [low, high] is shaded until the next hourly P75 candle.</p>",
        "<ul>",
    ]
    for rec in manifest.itertuples(index=False):
        html.append(
            f'<li><a href="charts/{rec.chart}">{rec.month}</a> — '
            f"{int(rec.hours)} hours, {int(rec.p75_triggers)} P75</li>"
        )
        html.append(f'<p><img src="charts/{rec.chart}" style="max-width:100%"></p>')
    html += ["</ul></body></html>"]
    (hub / "index.html").write_text("\n".join(html) + "\n", encoding="utf-8")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default=None)
    ap.add_argument("--hub", type=Path, default=DEFAULT_HUB)
    ap.add_argument("--n", type=int, default=DEFAULT_N)
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = ap.parse_args(argv)

    hub = Path(args.hub)
    charts_dir = hub / "charts"
    hub.mkdir(parents=True, exist_ok=True)
    charts_dir.mkdir(parents=True, exist_ok=True)

    rid = begin_run(
        run_class="other",
        variant_slug="gbpusd_hourly_p75_month_charts",
        instrument="GBPUSD",
        hub_path=str(hub.relative_to(REPO)),
        meta={"chart": "monthly_1h_p75_shade", "n": int(args.n), "seed": int(args.seed)},
        notes="GBPUSD hourly P75 random monthly 1h chart pack",
    )
    try:
        print("loading GBPUSD 1h …", flush=True)
        raw = load_hourly()
        print(f"  bars={len(raw):,} {raw.index[0]} → {raw.index[-1]}", flush=True)
        df = replay_causal_p75(raw)
        eligible = complete_months(df)
        picked = pick_months(eligible, args.n, args.seed)
        print(f"  eligible months={len(eligible)}  picked={len(picked)}  seed={args.seed}", flush=True)

        rows = []
        pngs: List[Path] = []
        for i, ym in enumerate(picked, start=1):
            sub = month_slice(df, ym)
            png = charts_dir / f"{i:02d}_{ym}_gbpusd_1h_p75.png"
            rec = plot_month(ym, sub, png)
            rec["idx"] = i
            rows.append(rec)
            pngs.append(png)
            print(f"  wrote {png.name}", flush=True)

        manifest = pd.DataFrame(rows)
        manifest.to_csv(hub / "chart_manifest.csv", index=False)
        write_index(hub, manifest, seed=int(args.seed), n_eligible=len(eligible))

        n_p75 = int(manifest["p75_triggers"].sum())
        email_body = "\n".join(
            [
                "potions: GBPUSD hourly P75 monthly 1h chart pack",
                "",
                f"Hub: {hub.relative_to(REPO)}",
                f"Charts: {len(pngs)} randomly selected calendar months of GBPUSD 1h candles",
                f"Seed: {args.seed}  eligible complete months: {len(eligible)}",
                "Overlay: causal hourly P75 candle [low, high] shaded until the next hourly P75 candle",
                "Same SuperTrend ATR(14)×3 expanding-P75 construction as the daily P75 year charts",
                f"Hourly P75 triggers in the 30-month sample: {n_p75}",
                "Visual check: whether hourly P75 ranges are respected across the month",
                "Research only.",
                "",
                "PNGs attached in follow-up batches (unzipped).",
                f"INDEX: {hub.relative_to(REPO)}/INDEX.md",
            ]
        )
        (hub / "EMAIL.txt").write_text(email_body + "\n", encoding="utf-8")
        (hub / "RUN_COMPLETE.json").write_text(
            json.dumps(
                {
                    "hub": str(hub.relative_to(REPO)),
                    "charts": len(pngs),
                    "seed": int(args.seed),
                    "eligible_months": len(eligible),
                    "months": [str(m) for m in picked],
                    "p75_triggers": n_p75,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        complete_run(
            rid,
            trades=int(len(pngs)),
            notes="GBPUSD hourly P75 random monthly 1h chart pack",
        )

        if args.email:
            send_email(
                subject="potions: GBPUSD hourly P75 monthly 1h charts",
                body=email_body,
                to=args.to,
            )
            batches = _pack_png_batches(pngs)
            for i, batch in enumerate(batches, start=1):
                send_email(
                    subject=f"potions: GBPUSD hourly P75 month charts batch {i}/{len(batches)}",
                    body=(
                        "GBPUSD — 1 calendar month of hourly candles per chart.\n"
                        "Hourly P75 [low, high] shaded until the next hourly P75 candle.\n"
                        f"Hub: {hub.relative_to(REPO)}\n"
                        f"Batch {i}/{len(batches)}: {len(batch)} PNGs (not zipped).\n"
                    ),
                    to=args.to,
                    attachments=[str(p) for p in batch],
                )
                print(f"  emailed batch {i}/{len(batches)} ({len(batch)} PNGs)", flush=True)
        return 0
    except Exception as exc:
        fail_run(rid, error=str(exc))
        tb = traceback.format_exc()
        crash_body = (
            "potions: GBPUSD hourly P75 monthly 1h chart pack CRASHED\n\n"
            f"Hub: {hub}\n\n{tb[-1800:]}"
        )
        (hub / "EMAIL.txt").write_text(crash_body, encoding="utf-8")
        try:
            send_email(
                subject="potions: GBPUSD hourly P75 monthly charts CRASHED",
                body=crash_body,
                to=args.to,
            )
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
