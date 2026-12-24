"""Weekly 5-minute MNQ visual charts showing causal P75 over-extension ranges (no trades).

Loads ``live/state/_cache/bars/mnq_5m.parquet`` (RTH 09:30-16:00 NY), computes
5m SuperTrend(14, 3.0) + ATR(14) + strictly causal expanding P75 over-extension
ranges (``min_legs=10``), and renders 20 sample weekly charts to
``live/state/mnq_5m_p75_weekly_charts/``.

Run:
  python3 -m live.mnq_5m_p75_weekly_charts --email
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import List, Sequence

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
import numpy as np
import pandas as pd

from .build_ym_1m_atr_supertrend_sample import compute_supertrend
from .notify_email import send_email

REPO = Path(__file__).resolve().parents[1]
PARQUET = REPO / "live" / "state" / "_cache" / "bars" / "mnq_5m.parquet"
OUT = REPO / "live" / "state" / "mnq_5m_p75_weekly_charts"


def load_mnq_5m_rth_with_p75(atr_len: int = 14, mult: float = 3.0, min_legs: int = 10) -> pd.DataFrame:
    df = pd.read_parquet(PARQUET)
    df["ts"] = pd.to_datetime(df["ts"])
    if df["ts"].dt.tz is None:
        df["ts"] = df["ts"].dt.tz_localize("America/New_York")
    else:
        df["ts"] = df["ts"].dt.tz_convert("America/New_York")

    # RTH 09:30 - 16:00 NY
    hm = df["ts"].dt.hour * 60 + df["ts"].dt.minute
    df = df[(hm >= 9 * 60 + 30) & (hm < 16 * 60)].sort_values("ts").reset_index(drop=True)

    st_df = compute_supertrend(df.copy(), atr_len=atr_len, multiplier=mult)
    df["st"] = st_df["supertrend"].values
    df["st_dir"] = st_df["supertrend_trend"].values

    prev_c = df["close"].shift(1)
    tr = pd.concat(
        [df["high"] - df["low"], (df["high"] - prev_c).abs(), (df["low"] - prev_c).abs()],
        axis=1,
    ).max(axis=1)
    df["atr"] = tr.ewm(alpha=1.0 / atr_len, adjust=False).mean()

    n = len(df)
    rng_lo = np.full(n, np.nan)
    rng_hi = np.full(n, np.nan)
    in_range = np.zeros(n, dtype=bool)
    p75_trigger = np.zeros(n, dtype=bool)

    st_dir_arr = df["st_dir"].values
    st_arr = df["st"].values
    atr_arr = df["atr"].values
    hi_arr = df["high"].values
    lo_arr = df["low"].values
    cl_arr = df["close"].values

    leg_max_dev: List[float] = []
    cur_dir = 0
    cur_leg_max = 0.0
    active = False
    leg_triggered = False
    r_lo = np.nan
    r_hi = np.nan
    p75_val = np.nan

    for i in range(n):
        d = int(st_dir_arr[i]) if not np.isnan(st_dir_arr[i]) else 0
        st_v = st_arr[i]
        atr_v = atr_arr[i]
        hi_v = hi_arr[i]
        lo_v = lo_arr[i]
        cl_v = cl_arr[i]

        if d != 0 and cur_dir != 0 and d != cur_dir:
            if cur_leg_max > 0:
                leg_max_dev.append(cur_leg_max)
                if len(leg_max_dev) >= min_legs:
                    p75_val = float(np.percentile(leg_max_dev, 75))
            cur_leg_max = 0.0
            leg_triggered = False
        if d != 0:
            cur_dir = d

        if not np.isnan(st_v) and not np.isnan(atr_v) and atr_v > 0 and cur_dir != 0:
            dev = (hi_v - st_v) / atr_v if cur_dir == 1 else (st_v - lo_v) / atr_v
            if dev > cur_leg_max:
                cur_leg_max = dev

            # Trigger on first bar in a leg that crosses P75 (or any bar >= P75 when not already triggered this leg)
            if not np.isnan(p75_val) and dev >= p75_val and not leg_triggered:
                active = True
                leg_triggered = True
                p75_trigger[i] = True
                r_lo = lo_v
                r_hi = hi_v

        if active:
            in_range[i] = True
            rng_lo[i] = r_lo
            rng_hi[i] = r_hi

    df["rng_lo"] = rng_lo
    df["rng_hi"] = rng_hi
    df["in_range"] = in_range
    df["p75_trigger"] = p75_trigger
    df["week_start"] = (df["ts"].dt.tz_localize(None) - pd.to_timedelta(df["ts"].dt.weekday, unit="D")).dt.strftime("%Y-%m-%d")
    return df


def plot_week(wdf: pd.DataFrame, week_start: str, out_png: Path) -> None:
    wdf = wdf.reset_index(drop=True)
    x = np.arange(len(wdf))

    fig, (ax, axv) = plt.subplots(
        2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4.2, 1.0]}
    )

    # Shaded causal P75 over-extension ranges
    if wdf["in_range"].any():
        ax.fill_between(
            x,
            wdf["rng_lo"].values,
            wdf["rng_hi"].values,
            where=wdf["in_range"].values,
            step="post",
            color="#f5b041",
            alpha=0.28,
            zorder=1,
            label="P75 Over-Ext Range",
        )
        ax.plot(
            x,
            wdf["rng_hi"].where(wdf["in_range"]).values,
            drawstyle="steps-post",
            color="#d35400",
            lw=1.1,
            ls="--",
            alpha=0.85,
            zorder=2,
        )
        ax.plot(
            x,
            wdf["rng_lo"].where(wdf["in_range"]).values,
            drawstyle="steps-post",
            color="#d35400",
            lw=1.1,
            ls="--",
            alpha=0.85,
            zorder=2,
        )

    # Candlesticks on compressed bar index
    op = wdf["open"].values
    hi = wdf["high"].values
    lo = wdf["low"].values
    cl = wdf["close"].values
    for i in range(len(wdf)):
        up = cl[i] >= op[i]
        col = "#009c5b" if up else "#d62728"
        ax.plot([i, i], [lo[i], hi[i]], color=col, lw=0.7, zorder=3)
        body_lo = min(op[i], cl[i])
        body_h = max(abs(cl[i] - op[i]), 0.25)
        ax.add_patch(Rectangle((i - 0.32, body_lo), 0.64, body_h, facecolor=col, edgecolor=col, lw=0.4, zorder=4))

    # Step SuperTrend
    st_up = wdf["st"].where(wdf["st_dir"] == 1).values
    st_dn = wdf["st"].where(wdf["st_dir"] == -1).values
    ax.plot(x, st_up, drawstyle="steps-post", color="#009c5b", lw=1.4, label="SuperTrend Up", zorder=5)
    ax.plot(x, st_dn, drawstyle="steps-post", color="#d62728", lw=1.4, label="SuperTrend Dn", zorder=5)

    # Mark P75 trigger candles
    trig_idx = np.where(wdf["p75_trigger"].values)[0]
    if len(trig_idx):
        ax.scatter(
            trig_idx,
            hi[trig_idx] + (hi.max() - lo.min()) * 0.015,
            marker="v",
            s=55,
            color="#d35400",
            zorder=6,
            label=f"P75 Trigger ({len(trig_idx)})",
        )

    # Day separators & ticks
    dates = wdf["ts"].dt.strftime("%a %m-%d").values
    day_starts = [0] + [i for i in range(1, len(wdf)) if dates[i] != dates[i - 1]]
    for ds in day_starts[1:]:
        ax.axvline(ds - 0.5, color="#999999", lw=0.8, ls=":", alpha=0.6)
        axv.axvline(ds - 0.5, color="#999999", lw=0.8, ls=":", alpha=0.6)

    axv.bar(x, wdf["volume"].values, width=0.65, color="#7f8c8d", alpha=0.55)
    axv.set_xticks(day_starts)
    axv.set_xticklabels([dates[i] for i in day_starts], fontsize=10)
    axv.set_ylabel("Volume")
    axv.grid(True, alpha=0.2)

    n_rng = int(wdf["p75_trigger"].sum())
    ax.set_title(
        f"MNQ 5m RTH — Week of {week_start} | Causal P75 Over-Extension Ranges ({n_rng} triggers, visual only)",
        fontsize=13,
        fontweight="bold",
    )
    ax.set_ylabel("Price")
    ax.grid(True, alpha=0.2)
    ax.legend(loc="upper left", fontsize=9)
    ax.set_xlim(-1, len(wdf) + 1)

    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=120)
    plt.close(fig)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", type=int, default=20)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)

    OUT.mkdir(parents=True, exist_ok=True)
    df = load_mnq_5m_rth_with_p75()

    # Pick the most recent `samples` full weeks (>= 200 RTH 5m bars) that have >= 1 P75 trigger
    wk_stats = (
        df.groupby("week_start")
        .agg(bars=("close", "count"), triggers=("p75_trigger", "sum"), range_bars=("in_range", "sum"))
        .reset_index()
    )
    elig = wk_stats[(wk_stats["bars"] >= 200) & (wk_stats["triggers"] >= 1)].sort_values("week_start")
    picked = elig.tail(args.samples).reset_index(drop=True)

    chart_paths: List[Path] = []
    manifest = []
    for idx, (_, r) in enumerate(picked.iterrows(), start=1):
        ws = str(r["week_start"])
        wdf = df[df["week_start"] == ws]
        png = OUT / f"{idx:02d}_mnq_5m_week_{ws}.png"
        plot_week(wdf, ws, png)
        chart_paths.append(png)
        manifest.append(
            {
                "rank": idx,
                "week_start": ws,
                "bars": int(r["bars"]),
                "p75_triggers": int(r["triggers"]),
                "range_bars": int(r["range_bars"]),
                "file": png.name,
            }
        )

    pd.DataFrame(manifest).to_csv(OUT / "chart_manifest.csv", index=False)
    idx_lines = ["# MNQ 5m RTH Weekly Causal P75 Range Charts (20 Samples)", ""]
    for m in manifest:
        idx_lines.append(
            f"- `{m['file']}` — Week of {m['week_start']} | {m['p75_triggers']} P75 triggers | {m['range_bars']} bars in range"
        )
    (OUT / "INDEX.md").write_text("\n".join(idx_lines) + "\n", encoding="utf-8")
    print(f"Generated {len(chart_paths)} weekly charts in {OUT}", flush=True)

    if args.email and chart_paths:
        # Send in 2 batches of 10 attachments so Resend stays well under size limits
        half = (len(chart_paths) + 1) // 2
        for part, chunk in enumerate((chart_paths[:half], chart_paths[half:]), start=1):
            if not chunk:
                continue
            body = (
                f"MNQ 5m RTH Weekly Causal P75 Over-Extension Range Charts — Part {part}/2 ({len(chunk)} samples)\n\n"
                f"- Timeframe: 5m RTH (09:30–16:00 NY), SuperTrend(14, 3.0), causal expanding P75 (min_legs=10)\n"
                f"- Visual only (no trades); amber shaded boxes = projected P75 ranges, orange triangles = P75 trigger candles\n"
                f"- Hub: {OUT}\n"
            )
            rid = send_email(
                subject=f"potions charts: MNQ 5m Weekly P75 Ranges (Part {part}/2, {len(chunk)} samples)",
                body=body,
                to=args.to,
                attachments=[str(p) for p in chunk],
            )
            print(f"Sent Part {part}/2 ({len(chunk)} charts) -> {rid}", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
