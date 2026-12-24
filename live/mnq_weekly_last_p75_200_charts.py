"""Generate MNQ 5m traded-week charts showing ONLY last week's P75 range + TP1/TP2 dashed levels.

Output:
  live/state/weekly_last_p75_5m/mnq_traded_week_charts/
    001_mnq_week_YYYY-MM-DD.png ... 164_mnq_week_YYYY-MM-DD.png
    INDEX.md, chart_manifest.csv, index.html

Run:
  python3 -m live.mnq_weekly_last_p75_200_charts --limit 200 --email-count 40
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

from .notify_email import send_email
from .weekly_last_p75_5m_study import load_5m_rth_with_last_week_p75

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "weekly_last_p75_5m"
OUT = HUB / "mnq_traded_week_charts"
MNQ_PARQUET = REPO / "live" / "state" / "_cache" / "bars" / "mnq_5m.parquet"
TRADES_CSV = HUB / "mnq_1_1_1_be_tp1" / "trades.csv"


def plot_traded_week(wdf: pd.DataFrame, wtr: pd.DataFrame, week_start: str, out_png: Path) -> None:
    wdf = wdf.reset_index(drop=True)
    x = np.arange(len(wdf))
    rlo = float(wdf["rng_lo"].dropna().iloc[0])
    rhi = float(wdf["rng_hi"].dropna().iloc[0])

    fig, (ax, axv) = plt.subplots(
        2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4.2, 1.0]}
    )

    # ONLY last week's last P75 range shaded across the entire week
    ax.axhspan(rlo, rhi, color="#f5b041", alpha=0.25, zorder=1, label=f"Last Week P75 Range [{rlo:.2f}, {rhi:.2f}]")
    ax.axhline(rhi, color="#d35400", lw=1.2, ls="--", alpha=0.85, zorder=2)
    ax.axhline(rlo, color="#d35400", lw=1.2, ls="--", alpha=0.85, zorder=2)

    # 5m candlesticks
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

    # Plot trades + TP1 (1R) and TP2 (3R) dashed levels for each trade
    ts_idx = pd.to_datetime(wdf["ts"]).dt.tz_localize(None).values
    labeled_tp1 = False
    labeled_tp2 = False
    for _, tr in wtr.iterrows():
        ets = pd.Timestamp(tr["entry_ts"], tz="UTC").tz_convert("America/New_York").tz_localize(None).to_datetime64()
        xts = pd.Timestamp(tr["exit_ts"], tz="UTC").tz_convert("America/New_York").tz_localize(None).to_datetime64()
        ie = min(max(int(np.searchsorted(ts_idx, ets)), 0), len(wdf) - 1)
        ix = min(max(int(np.searchsorted(ts_idx, xts)), 0), len(wdf) - 1)
        ep = float(tr["entry_px"])
        xp = float(tr["exit_px"])
        net = float(tr["net_usd"])
        side = str(tr["side"])
        sgn = 1.0 if side == "LONG" else -1.0
        R = (ep - rlo) if side == "LONG" else (rhi - ep)
        tp1 = ep + sgn * 1.0 * R
        tp2 = ep + sgn * 3.0 * R
        span_end = max(ix, min(ie + 8, len(wdf) - 1))

        # TP1 & TP2 dashed horizontal segments spanning entry -> exit
        ax.plot(
            [ie, span_end],
            [tp1, tp1],
            color="#1e8449",
            lw=1.1,
            ls="--",
            alpha=0.85,
            zorder=5,
            label="TP1 (1R)" if not labeled_tp1 else None,
        )
        ax.plot(
            [ie, span_end],
            [tp2, tp2],
            color="#0b5345",
            lw=1.2,
            ls="-.",
            alpha=0.9,
            zorder=5,
            label="TP2 (3R)" if not labeled_tp2 else None,
        )
        labeled_tp1 = True
        labeled_tp2 = True

        col = "#009c5b" if net >= 0 else "#d62728"
        mk = "^" if side == "LONG" else "v"
        ax.scatter([ie], [ep], marker=mk, s=90, color="#1f77b4", zorder=6)
        ax.scatter([ix], [xp], marker="x", s=75, color=col, lw=1.8, zorder=6)
        ax.plot([ie, ix], [ep, xp], color=col, lw=1.1, ls=":", alpha=0.8, zorder=5)

    # Day separators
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

    wk_net = float(wtr["net_usd"].sum())
    ax.set_title(
        f"MNQ 5m RTH — Week of {week_start} | Trades: {len(wtr)} | Week Net: ${wk_net:,.0f} (1_1_1_be_tp1 + TP1/TP2)",
        fontsize=13,
        fontweight="bold",
    )
    ax.set_ylabel("Price")
    ax.grid(True, alpha=0.2)
    ax.legend(loc="upper left", fontsize=9)
    ax.set_xlim(-1, len(wdf) + 1)

    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=110)
    plt.close(fig)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--email-count", type=int, default=40)
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)

    OUT.mkdir(parents=True, exist_ok=True)
    df = load_5m_rth_with_last_week_p75(MNQ_PARQUET)
    tr = pd.read_csv(TRADES_CSV)
    tr["entry_dt"] = pd.to_datetime(tr["entry_ts"], utc=True).dt.tz_convert("America/New_York")
    tr["week_start"] = (
        tr["entry_dt"].dt.tz_localize(None) - pd.to_timedelta(tr["entry_dt"].dt.weekday, unit="D")
    ).dt.strftime("%Y-%m-%d")

    traded_weeks = sorted(tr["week_start"].unique())
    selected = traded_weeks[-args.limit :]

    manifest = []
    all_pngs: List[Path] = []
    for idx, ws in enumerate(selected, start=1):
        wdf = df[df["week_start"] == ws]
        if wdf.empty or wdf["rng_lo"].isna().all():
            continue
        wtr = tr[tr["week_start"] == ws]
        png = OUT / f"{idx:03d}_mnq_week_{ws}.png"
        plot_traded_week(wdf, wtr, ws, png)
        all_pngs.append(png)
        manifest.append(
            {
                "rank": idx,
                "week_start": ws,
                "trades": len(wtr),
                "week_net_usd": round(float(wtr["net_usd"].sum()), 2),
                "file": png.name,
            }
        )
        if idx % 50 == 0:
            print(f"Rendered {idx}/{len(selected)} charts...", flush=True)

    pd.DataFrame(manifest).to_csv(OUT / "chart_manifest.csv", index=False)
    idx_lines = [f"# MNQ 5m Traded-Week Charts ({len(manifest)} weeks, Last-Week P75 Range + TP1/TP2)", ""]
    for m in manifest:
        idx_lines.append(
            f"- `{m['file']}` — Week of {m['week_start']} | {m['trades']} trades | `${m['week_net_usd']:,.0f}`"
        )
    (OUT / "INDEX.md").write_text("\n".join(idx_lines) + "\n", encoding="utf-8")

    html = [
        "<!doctype html><html><head><meta charset='utf-8'><title>MNQ 5m Traded Weeks + TP Levels</title></head><body>",
        f"<h1>MNQ 5m Traded-Week Charts ({len(manifest)} weeks, with TP1 & TP2 levels)</h1>",
    ]
    for m in manifest:
        html.append(f"<h3>{m['week_start']} — {m['trades']} trades — ${m['week_net_usd']:,.0f}</h3>")
        html.append(f"<img src='{m['file']}' style='max-width:100%;'><hr>")
    html.append("</body></html>")
    (OUT / "index.html").write_text("\n".join(html), encoding="utf-8")
    print(f"Done: {len(manifest)} charts in {OUT}", flush=True)

    if args.email_count > 0 and all_pngs:
        to_send = all_pngs[-args.email_count :]
        batch_sz = 10
        n_batches = (len(to_send) + batch_sz - 1) // batch_sz
        for b in range(n_batches):
            chunk = to_send[b * batch_sz : (b + 1) * batch_sz]
            rid = send_email(
                subject=f"potions charts: MNQ 5m Traded Weeks w/ TP1 & TP2 (Batch {b+1}/{n_batches}, {len(chunk)} PNGs)",
                body=(
                    f"MNQ 5m Traded-Week Charts with Last-Week P75 Range + TP1 (1R dashed) & TP2 (3R dash-dot) levels.\n"
                    f"Batch {b+1}/{n_batches} ({len(chunk)} PNGs, no zips).\n"
                    f"Folder: {OUT}\n"
                ),
                to=args.to,
                attachments=[str(p) for p in chunk],
            )
            print(f"Sent batch {b+1}/{n_batches} ({len(chunk)} PNGs) -> {rid}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
