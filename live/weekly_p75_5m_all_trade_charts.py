"""Generate ALL traded-week 5m trade charts for NQ and MNQ under WeeklyP755mStrategy
(LONG_only ALL_3_6R, Engine + PaperBroker, curr_week_first, cfg 804dd84eaff6).

Exact visual style of ``live/state/mnq_5m_p75_weekly_charts/01_mnq_5m_week_2025-10-13.png``
(18x8.5 price+volume, amber shaded causal P75 reference range, 5m candlesticks, Mon-Fri
day separators, volume panel), EXCLUDING SuperTrend lines, and overlaying all Engine
entries, exits, 6R targets, stop levels, and Friday 15:50 EOW line.

Output:
  live/state/weekly_p75_5m_engine_audit/trade_charts/nq_curr_week_first/
  live/state/weekly_p75_5m_engine_audit/trade_charts/mnq_curr_week_first/
    (PNGs + INDEX.md + chart_manifest.csv + index.html)

Run:
  python3 -m live.weekly_p75_5m_all_trade_charts --email
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
import numpy as np
import pandas as pd

from .notify_email import send_email
from .weekly_p75_5m_chart_pack import CFG_HASH, GIT_HASH
from .weekly_p75_5m_engine_audit import load_engine_trades
from .weekly_p75_5m_full_suite import load_5m_rth

REPO = Path(__file__).resolve().parents[1]
OUT_ROOT = REPO / "live" / "state" / "weekly_p75_5m_engine_audit" / "trade_charts"

TARGETS = [
    ("NQ", REPO / "live" / "state" / "_cache" / "bars" / "nq_5m.parquet", 20.0, 2.50),
    ("MNQ", REPO / "live" / "state" / "_cache" / "bars" / "mnq_5m.parquet", 2.0, 0.85),
]


def _render_one_week(task: Tuple) -> Dict:
    sym, ws, wdf_dict, tr_rows, out_png_str, rank = task
    out_png = Path(out_png_str)
    wdf = pd.DataFrame(wdf_dict).reset_index(drop=True)
    x = np.arange(len(wdf))

    fig, (ax, axv) = plt.subplots(
        2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4.2, 1.0]}
    )

    # Shaded causal P75 reference range (curr_week_first) — exact style of 01_mnq_5m_week_2025-10-13.png
    has_rng = wdf["curr_lo"].notna() & wdf["curr_hi"].notna()
    if has_rng.any():
        rlo_first = float(wdf.loc[has_rng, "curr_lo"].iloc[0])
        rhi_first = float(wdf.loc[has_rng, "curr_hi"].iloc[0])
        ax.fill_between(
            x,
            wdf["curr_lo"].values,
            wdf["curr_hi"].values,
            where=has_rng.values,
            step="post",
            color="#f5b041",
            alpha=0.28,
            zorder=1,
            label=f"P75 Reference Range [{rlo_first:.2f}, {rhi_first:.2f}]",
        )
        ax.plot(
            x,
            wdf["curr_hi"].where(has_rng).values,
            drawstyle="steps-post",
            color="#d35400",
            lw=1.1,
            ls="--",
            alpha=0.85,
            zorder=2,
        )
        ax.plot(
            x,
            wdf["curr_lo"].where(has_rng).values,
            drawstyle="steps-post",
            color="#d35400",
            lw=1.1,
            ls="--",
            alpha=0.85,
            zorder=2,
        )

    # 5m candlesticks (NO SuperTrend lines)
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

    # Overlay trades entered this week
    ts_arr = pd.to_datetime(wdf["ts_naive"]).values
    wk_last_ts = ts_arr[-1]
    labeled_entry = False
    labeled_win = False
    labeled_loss = False
    labeled_tp = False
    labeled_sl = False
    carry_notes: List[str] = []

    for idx_t, tr in enumerate(tr_rows, start=1):
        e_ts = np.datetime64(tr["entry_ts_naive"])
        x_ts = np.datetime64(tr["exit_ts_naive"])
        ie = min(max(int(np.searchsorted(ts_arr, e_ts)), 0), len(wdf) - 1)
        ep = float(tr["entry_px"])
        xp = float(tr["exit_px"])
        net = float(tr["net_usd"])
        hold_h = float(tr["hold_hrs"])
        same_week = x_ts <= wk_last_ts
        ix = min(max(int(np.searchsorted(ts_arr, x_ts)), 0), len(wdf) - 1) if same_week else (len(wdf) - 1)

        # Reference range at entry bar for SL & 6R TP
        rlo_e = float(wdf["curr_lo"].iloc[ie]) if not pd.isna(wdf["curr_lo"].iloc[ie]) else (rlo_first if has_rng.any() else np.nan)
        rhi_e = float(wdf["curr_hi"].iloc[ie]) if not pd.isna(wdf["curr_hi"].iloc[ie]) else (rhi_first if has_rng.any() else np.nan)
        if not np.isnan(rlo_e) and ep > rlo_e:
            R = ep - rlo_e
            tp6 = ep + 6.0 * R
            span_end = max(ix, min(ie + 10, len(wdf) - 1))
            ax.plot(
                [ie, span_end], [rlo_e, rlo_e],
                color="#c0392b", lw=1.0, ls=":", alpha=0.85, zorder=5,
                label="Stop (Range Low)" if not labeled_sl else None,
            )
            labeled_sl = True
            # Draw 6R target line only if reasonably close to visible y-range or hit in week
            vis_hi = float(np.max(hi))
            vis_lo = float(np.min(lo))
            if tp6 <= vis_hi + 0.55 * (vis_hi - vis_lo) or (same_week and net > 0):
                ax.plot(
                    [ie, span_end], [tp6, tp6],
                    color="#1e8449", lw=1.1, ls="--", alpha=0.85, zorder=5,
                    label="TP (6R)" if not labeled_tp else None,
                )
                labeled_tp = True

        col = "#009c5b" if net >= 0 else "#d62728"
        ax.scatter(
            [ie], [ep], marker="^", s=95, color="#1f77b4", edgecolors="white", lw=0.6, zorder=7,
            label="LONG Entry" if not labeled_entry else None,
        )
        labeled_entry = True

        if same_week:
            lbl = None
            if net >= 0 and not labeled_win:
                lbl = "Exit (Win)"
                labeled_win = True
            elif net < 0 and not labeled_loss:
                lbl = "Exit (Loss)"
                labeled_loss = True
            ax.scatter([ix], [xp], marker="X", s=85, color=col, edgecolors="white", lw=0.5, zorder=7, label=lbl)
            ax.plot([ie, ix], [ep, xp], color=col, lw=1.1, ls=":", alpha=0.85, zorder=6)
        else:
            carry_notes.append(
                f"T{idx_t} held past Fri EOW -> {tr['exit_ts_str'][:16]} @ {xp:.2f} (${net:+,.0f}, {hold_h:.0f}h)"
            )

    # Friday 15:50 EOW dashed line
    fri_mask = (wdf["weekday"] == 4) & (wdf["hm"] == 15 * 60 + 50)
    fri_idx = np.where(fri_mask.values)[0]
    if len(fri_idx):
        ax.axvline(fri_idx[0], color="#444444", lw=1.0, ls="--", alpha=0.75, label="Fri 15:50 EOW")
        axv.axvline(fri_idx[0], color="#444444", lw=1.0, ls="--", alpha=0.75)

    if carry_notes:
        ax.text(
            0.99, 0.97, "\n".join(carry_notes),
            transform=ax.transAxes, ha="right", va="top", fontsize=8.5,
            bbox=dict(boxstyle="round,pad=0.35", facecolor="#fff8e1", edgecolor="#d35400", alpha=0.92),
            zorder=10,
        )

    # Day separators & x-ticks (exact style of 01_mnq_5m_week_2025-10-13.png)
    dates = wdf["date_lbl"].values
    day_starts = [0] + [i for i in range(1, len(wdf)) if dates[i] != dates[i - 1]]
    for ds in day_starts[1:]:
        ax.axvline(ds - 0.5, color="#999999", lw=0.8, ls=":", alpha=0.6)
        axv.axvline(ds - 0.5, color="#999999", lw=0.8, ls=":", alpha=0.6)

    axv.bar(x, wdf["volume"].values, width=0.65, color="#7f8c8d", alpha=0.55)
    axv.set_xticks(day_starts)
    axv.set_xticklabels([dates[i] for i in day_starts], fontsize=10)
    axv.set_ylabel("Volume")
    axv.grid(True, alpha=0.2)

    wk_net = sum(float(t["net_usd"]) for t in tr_rows)
    ax.set_title(
        f"{sym} 5m RTH — Week of {ws} | WeeklyP755mStrategy LONG_only ALL_3_6R (curr_week_first, cfg {CFG_HASH}) | "
        f"Trades: {len(tr_rows)} | Net: ${wk_net:,.0f}",
        fontsize=12.5,
        fontweight="bold",
    )
    ax.set_ylabel("Price")
    ax.grid(True, alpha=0.2)
    ax.legend(loc="upper left", fontsize=8.5)
    ax.set_xlim(-1, len(wdf) + 1)

    fig.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=115)
    plt.close(fig)

    return {
        "rank": rank,
        "symbol": sym,
        "week_start": ws,
        "trades": len(tr_rows),
        "week_net_usd": round(wk_net, 2),
        "carried_past_fri": len(carry_notes),
        "file": out_png.name,
    }


def build_symbol_charts(sym: str, parquet_path: Path, pv: float, fee: float, workers: int) -> Tuple[Path, List[Dict]]:
    df = load_5m_rth(parquet_path)
    df["ts_naive"] = df["ts"].dt.tz_localize(None)
    df["date_lbl"] = df["ts"].dt.strftime("%a %m-%d")
    df["weekday"] = df["ts"].dt.weekday
    df["hm"] = df["ts"].dt.hour * 60 + df["ts"].dt.minute

    tr = load_engine_trades(sym, "curr_week_first", pv, fee)
    tr["entry_ts_naive"] = tr["entry_ts"].dt.tz_localize(None)
    tr["exit_ts_naive"] = tr["exit_ts"].dt.tz_localize(None)
    tr["exit_ts_str"] = tr["exit_ts"].astype(str)
    tr["hold_hrs"] = (tr["exit_ts"] - tr["entry_ts"]).dt.total_seconds() / 3600.0

    out_dir = OUT_ROOT / f"{sym.lower()}_curr_week_first"
    if out_dir.exists():
        # Clear prior renders so stale charts (e.g. pre-fix runs) cannot mix with current ones
        for old in out_dir.glob("*.png"):
            old.unlink()
    out_dir.mkdir(parents=True, exist_ok=True)

    traded_weeks = sorted(tr["week_start"].unique())
    cols = ["ts_naive", "date_lbl", "weekday", "hm", "open", "high", "low", "close", "volume", "curr_lo", "curr_hi"]
    tasks = []
    for rank, ws in enumerate(traded_weeks, start=1):
        wdf = df.loc[df["week_start"] == ws, cols]
        if wdf.empty:
            continue
        wtr = tr[tr["week_start"] == ws].sort_values("entry_ts")
        tr_rows = wtr[["entry_ts_naive", "exit_ts_naive", "exit_ts_str", "entry_px", "exit_px", "net_usd", "hold_hrs"]].to_dict("records")
        png = out_dir / f"{rank:03d}_{sym.lower()}_week_{ws}.png"
        tasks.append((sym, ws, wdf.to_dict("list"), tr_rows, str(png), rank))

    manifest: List[Dict] = []
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for res in ex.map(_render_one_week, tasks, chunksize=8):
            manifest.append(res)

    manifest.sort(key=lambda r: r["rank"])
    pd.DataFrame(manifest).to_csv(out_dir / "chart_manifest.csv", index=False)

    total_trades = sum(m["trades"] for m in manifest)
    total_net = sum(m["week_net_usd"] for m in manifest)
    idx_lines = [
        f"# {sym} 5m Traded-Week Charts — WeeklyP755mStrategy LONG_only ALL_3_6R (`curr_week_first`, cfg `{CFG_HASH}`, git `{GIT_HASH}`)",
        "",
        f"Total traded weeks: **{len(manifest)}** | Total trades: **{total_trades}** | Total Net: **${total_net:,.0f}**",
        "Style: `01_mnq_5m_week_2025-10-13.png` (5m candlesticks + shaded causal P75 reference range + volume, SuperTrend lines excluded).",
        "",
    ]
    for m in manifest:
        carry = f" | carried past Fri: {m['carried_past_fri']}" if m["carried_past_fri"] else ""
        idx_lines.append(
            f"- `{m['file']}` — Week of {m['week_start']} | {m['trades']} trades | `${m['week_net_usd']:,.0f}`{carry}"
        )
    (out_dir / "INDEX.md").write_text("\n".join(idx_lines) + "\n", encoding="utf-8")

    html = [
        f"<!doctype html><html><head><meta charset='utf-8'><title>{sym} WeeklyP755mStrategy Trade Charts</title></head><body>",
        f"<h1>{sym} 5m Trade Charts — WeeklyP755mStrategy LONG_only ALL_3_6R ({len(manifest)} weeks, {total_trades} trades, ${total_net:,.0f})</h1>",
    ]
    for m in manifest:
        html.append(f"<h3>{m['week_start']} — {m['trades']} trades — ${m['week_net_usd']:,.0f}</h3>")
        html.append(f"<img src='{m['file']}' style='max-width:100%;'><hr>")
    html.append("</body></html>")
    (out_dir / "index.html").write_text("\n".join(html) + "\n", encoding="utf-8")
    print(f"Rendered {len(manifest)} weeks ({total_trades} trades) for {sym} -> {out_dir}", flush=True)
    return out_dir, manifest


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)

    summary_lines = [
        f"WeeklyP755mStrategy LONG_only ALL_3_6R (curr_week_first, cfg {CFG_HASH}) — All NQ & MNQ Trade Charts",
        "Style: 01_mnq_5m_week_2025-10-13.png (5m candles + amber causal P75 reference range + volume, NO SuperTrend lines).",
        "",
    ]
    sample_pngs: List[str] = []
    for sym, pq, pv, fee in TARGETS:
        out_dir, manifest = build_symbol_charts(sym, pq, pv, fee, args.workers)
        n_tr = sum(m["trades"] for m in manifest)
        net = sum(m["week_net_usd"] for m in manifest)
        summary_lines.append(f"- {sym}: {len(manifest)} traded-week charts ({n_tr} trades, Net ${net:,.0f}) -> {out_dir}")
        # Attach 4 recent + 1 top winner per symbol
        by_net = sorted(manifest, key=lambda r: r["week_net_usd"], reverse=True)
        picks = [by_net[0]] + manifest[-4:]
        seen = set()
        for p in picks:
            fp = str(out_dir / p["file"])
            if fp not in seen:
                seen.add(fp)
                sample_pngs.append(fp)

    if args.email:
        send_email(
            subject="potions TRADE CHARTS: ALL NQ & MNQ WeeklyP755mStrategy LONG_only ALL_3_6R (No SuperTrend)",
            body="\n".join(summary_lines) + "\n",
            to=args.to,
            attachments=sample_pngs,
        )
        print(f"Sent email with {len(sample_pngs)} sample PNGs", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
