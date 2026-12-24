"""Trade-overlay chart pack for MNQ first-P75 OCO ±1R (Engine fills).

Writes sample-100 style day charts under
``live/state/mnq_first_p75_oco_1r_broker/charts_1_0_0/``.

  PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src \\
    python -m live.mnq_first_p75_oco_1r_trade_charts --email
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .build_nq_1m_10am_open_sample_charts import plot_candles
from .mnq_1m_rth_p75_day_charts import attach_st_p75, load_mnq_1m_front_rth
from .notify_email import send_email
from .replay_audit import units_from_live_fills
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "mnq_first_p75_oco_1r_broker"
FILLS = HUB / "states" / "mnq_first_p75_oco_1r" / "fills.csv"
OUT = HUB / "charts_1_0_0"
NY = "America/New_York"
POINT_VALUE = 2.0
FEE = 1.50
SID = "mnq_first_p75_oco_1r"


def _ts(x) -> pd.Timestamp:
    t = pd.Timestamp(x)
    if t.tzinfo is None:
        return t.tz_localize(NY)
    return t.tz_convert(NY)


def load_trades() -> pd.DataFrame:
    units = units_from_live_fills(FILLS, SID)
    rows = []
    for u in units:
        et = _ts(u.entry_ts)
        xt = _ts(u.exit_ts)
        long = str(u.direction).lower().startswith("l")
        pts = (float(u.exit_price) - float(u.entry_price)) * (1.0 if long else -1.0)
        net = pts * POINT_VALUE - 2.0 * FEE
        rows.append(
            {
                "trade_id": u.trade_id,
                "session": et.strftime("%Y-%m-%d"),
                "side": "long" if long else "short",
                "entry_ts": et,
                "exit_ts": xt,
                "entry": float(u.entry_price),
                "exit": float(u.exit_price),
                "exit_reason": str(u.exit_reason or ""),
                "pts": pts,
                "net_usd": net,
            }
        )
    return pd.DataFrame(rows).sort_values("entry_ts").reset_index(drop=True)


def plot_day_with_trades(
    day_df: pd.DataFrame,
    session: str,
    trades: pd.DataFrame,
    out_png: Path,
) -> Dict:
    day = day_df.set_index("ts").sort_index()
    # Drop synthetic 16:00 fill bars if any leaked (volume 0 identical OHLC) — tape is RTH only
    fig, (ax, vol_ax) = plt.subplots(
        2,
        1,
        figsize=(18, 8.5),
        sharex=True,
        gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04},
    )

    trigs = day[day["p75_trigger"].astype(bool)]
    first_ts = trigs.index[0] if len(trigs) else None
    rng_hi = rng_lo = r_width = None
    if first_ts is not None:
        row = day.loc[first_ts]
        rng_lo = float(row["low"])
        rng_hi = float(row["high"])
        r_width = rng_hi - rng_lo
        after = day.index >= first_ts
        ax.fill_between(
            day.index,
            rng_lo,
            rng_hi,
            where=after,
            step="post",
            color="#f5b041",
            alpha=0.28,
            zorder=1,
            label="First P75 [L,H]",
        )
        ax.axhline(rng_hi, color="#d35400", lw=1.05, ls="--", alpha=0.85, zorder=2)
        ax.axhline(rng_lo, color="#d35400", lw=1.05, ls="--", alpha=0.85, zorder=2)
        if r_width > 0:
            ax.axhline(rng_hi + r_width, color="#9a9a9a", lw=1.0, alpha=0.45, zorder=2, label=f"+R ({rng_hi + r_width:.2f})")
            ax.axhline(rng_lo - r_width, color="#9a9a9a", lw=1.0, alpha=0.45, zorder=2, label=f"−R ({rng_lo - r_width:.2f})")
        pad = (day["high"].max() - day["low"].min()) * 0.012
        ax.scatter(
            [first_ts],
            [rng_hi + pad],
            marker="D",
            s=70,
            color="#d35400",
            zorder=10,
            label="First P75 trigger",
        )

    plot_candles(ax, day, width_days=(1 / (24 * 60)) * 0.72)
    bull = day["st"].where(day["st_dir"] == 1)
    bear = day["st"].where(day["st_dir"] == -1)
    ax.step(day.index, bull, where="post", color="#009c5b", lw=1.35, label="ST bull", zorder=5)
    ax.step(day.index, bear, where="post", color="#d62728", lw=1.35, label="ST bear", zorder=5)

    day_net = 0.0
    n_tr = 0
    for _, tr in trades.iterrows():
        n_tr += 1
        long = tr["side"] == "long"
        color = "#006dce" if long else "#7b3fb2"
        et, xt = tr["entry_ts"], tr["exit_ts"]
        ep, xp = float(tr["entry"]), float(tr["exit"])
        ax.scatter([et], [ep], marker="^" if long else "v", s=115, color=color, zorder=11, label=None)
        ax.scatter([xt], [xp], marker="x", s=90, color=color, zorder=11)
        ax.plot([et, xt], [ep, xp], color=color, linewidth=1.2, alpha=0.8, zorder=9)
        ax.annotate(
            f"1 {tr['side']} ${tr['net_usd']:.0f}\n{tr['exit_reason']}",
            xy=(et, ep),
            xytext=(8, 22 if long else -28),
            textcoords="offset points",
            fontsize=8,
            weight="bold",
            color=color,
            arrowprops={"arrowstyle": "->", "color": color, "lw": 0.8},
            zorder=12,
        )
        day_net += float(tr["net_usd"])

    # Legend proxies for trade colors (once)
    if n_tr:
        ax.scatter([], [], marker="^", s=90, color="#006dce", label="Long entry")
        ax.scatter([], [], marker="v", s=90, color="#7b3fb2", label="Short entry")
        ax.scatter([], [], marker="x", s=70, color="#333333", label="Exit")

    ax.axvline(day.index[0], color="#0057b8", ls="--", lw=0.9, alpha=0.55)
    ax.axvline(day.index[-1], color="#333333", ls="--", lw=0.9, alpha=0.55)

    colors = np.where(day["close"] >= day["open"], "#168a5a", "#c43d3d")
    vol_ax.bar(day.index, day["volume"], width=(1 / (24 * 60)) * 0.72, color=colors, alpha=0.45)
    vol_ax.xaxis.set_major_locator(mdates.MinuteLocator(byminute=[30, 0], tz=day.index.tz))
    vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=day.index.tz))
    for lab in vol_ax.get_xticklabels():
        lab.set_rotation(90)
        lab.set_fontsize(7)

    first_txt = (
        f"P75@{first_ts.strftime('%H:%M')} R={r_width:.1f}"
        if first_ts is not None and r_width is not None
        else "no P75"
    )
    ax.set_title(
        f"MNQ 1m RTH first-P75 OCO ±1R  ·  {session}  ·  {first_txt}  ·  "
        f"{n_tr} trade(s) net ${day_net:,.0f}  [charts_1_0_0]",
        fontsize=12,
        fontweight="bold",
    )
    ax.set_ylabel("Price")
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    ax.legend(loc="upper left", fontsize=8)
    ax.set_xlim(day.index[0], day.index[-1])
    vol_ax.set_ylabel("Volume")
    vol_ax.grid(True, color="#e2e2e2", linewidth=0.45, alpha=0.6)

    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=135, bbox_inches="tight")
    plt.close(fig)
    return {"session": session, "trades": n_tr, "net_usd": day_net}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=100)
    ap.add_argument("--warmup-days", type=int, default=60)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--attach", type=int, default=12)
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)

    if not FILLS.exists():
        raise SystemExit(f"Missing fills: {FILLS} — run live.mnq_first_p75_oco_1r_broker first")

    OUT.mkdir(parents=True, exist_ok=True)
    trades = load_trades()
    print(f"Loaded {len(trades)} Engine units", flush=True)

    print("Loading MNQ 1m RTH + P75 …", flush=True)
    df, chart_sessions = load_mnq_1m_front_rth(warmup_days=args.warmup_days, chart_days=args.days)
    df = attach_st_p75(df)
    trade_sessions = set(trades["session"].tolist())

    manifest = []
    chart_paths: List[Path] = []
    # One chart per traded session in the 100-day window (skip empty days)
    sessions = [s for s in chart_sessions if s in trade_sessions]
    for i, sess in enumerate(sessions, start=1):
        day = df[df["session"] == sess]
        day_tr = trades[trades["session"] == sess]
        png = OUT / f"{i:03d}_{sess}_mnq_first_p75_oco_1r.png"
        stats = plot_day_with_trades(day, sess, day_tr, png)
        rel = png.name
        manifest.append(
            {
                "idx": i,
                "session": sess,
                "trades": int(stats["trades"]),
                "net_usd": float(stats["net_usd"]),
                "side": ",".join(day_tr["side"].tolist()),
                "exit_reason": ",".join(day_tr["exit_reason"].tolist()),
                "chart": rel,
            }
        )
        chart_paths.append(png)
        if i % 10 == 0 or i == len(sessions):
            print(f"  charted {i}/{len(sessions)}", flush=True)

    man = pd.DataFrame(manifest)
    man.to_csv(OUT / "chart_manifest.csv", index=False)

    total_net = float(man["net_usd"].sum()) if len(man) else 0.0
    n_win = int((man["net_usd"] > 0).sum()) if len(man) else 0
    lines = [
        "# MNQ first-P75 OCO ±1R — trade charts (`charts_1_0_0`)",
        "",
        f"- Window sessions with fills: **{len(sessions)}** / {args.days} RTH days",
        f"- Sizing tag: **1_0_0** (1 contract, flat TP@±1R / SL opposing boundary)",
        f"- Source fills: `{FILLS}`",
        f"- Pack net (sum of day callouts): **${total_net:,.2f}** · winning days {n_win}/{len(man)}",
        "- Overlay: first P75 [L,H] + grey ±R, ST(14×3), Engine entry/exit markers",
        "",
        "| idx | session | side | exit | net | chart |",
        "|---:|---|---|---|---:|---|",
    ]
    for m in manifest:
        lines.append(
            f"| {m['idx']} | {m['session']} | {m['side']} | {m['exit_reason']} | "
            f"${m['net_usd']:.0f} | [{m['chart']}]({m['chart']}) |"
        )
    (OUT / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    html = [
        "<!doctype html><html><head><meta charset='utf-8'><title>MNQ first-P75 OCO 1_0_0</title>",
        "<style>body{font-family:system-ui,sans-serif;margin:1.5rem} img{max-width:100%;margin:0 0 1.5rem;border:1px solid #ddd}</style>",
        "</head><body>",
        f"<h1>MNQ first-P75 OCO ±1R — charts_1_0_0 ({len(sessions)} traded days)</h1>",
        f"<p>Pack net ${total_net:,.0f}. Engine+PaperBroker fills.</p>",
    ]
    for m in reversed(manifest):
        html.append(f"<h3>{m['session']} — {m['side']} ${m['net_usd']:.0f} ({m['exit_reason']})</h3>")
        html.append(f"<img src='{m['chart']}' alt='{m['session']}' loading='lazy'/>")
    html.append("</body></html>")
    (OUT / "index.html").write_text("\n".join(html), encoding="utf-8")

    body = (
        f"MNQ first-P75 OCO ±1R trade chart pack (charts_1_0_0)\n\n"
        f"Traded days charted: {len(sessions)}\n"
        f"Pack day-net sum: ${total_net:,.2f}\n"
        f"Winning days: {n_win}/{len(man)}\n"
        f"Hub folder: {OUT}\n"
        f"INDEX: {OUT / 'INDEX.md'}\n"
        f"Gallery: {OUT / 'index.html'}\n"
        f"Fills: {FILLS}\n"
    )
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")

    log_run(
        run_class="other",
        variant_slug="mnq_first_p75_oco_1r_charts_1_0_0",
        instrument="MNQ",
        hub_path="live/state/mnq_first_p75_oco_1r_broker/charts_1_0_0",
        net_usd=total_net,
        trades=int(len(trades)),
        units=int(len(sessions)),
        notes=f"Trade overlay charts for first-P75 OCO 1_0_0; {len(sessions)} days",
    )

    if args.email and chart_paths:
        attach_n = max(0, min(args.attach, len(chart_paths)))
        # Prefer a mix: best and worst + most recent
        ranked = man.sort_values("net_usd")
        pick_idx = set()
        for idx in list(ranked.head(3)["idx"]) + list(ranked.tail(3)["idx"]) + list(man.tail(6)["idx"]):
            pick_idx.add(int(idx))
        attach = [OUT / m["chart"] for m in manifest if m["idx"] in pick_idx][:attach_n]
        if len(attach) < attach_n:
            attach = chart_paths[-attach_n:]
        send_email(
            subject=f"potions charts: MNQ first-P75 OCO charts_1_0_0 ({len(sessions)} days, +{len(attach)} PNGs)",
            body=body + f"\nAttached {len(attach)} sample charts (best/worst/recent).\n",
            to=args.to,
            attachments=[str(p) for p in attach],
        )
        print(f"Emailed + {len(attach)} attachments", flush=True)

    print(f"Done — {len(manifest)} charts in {OUT}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
