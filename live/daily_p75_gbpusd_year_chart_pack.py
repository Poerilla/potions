"""Yearly daily chart pack for GBPUSD daily P75 apr_dec S_0_1_0.

One PNG per calendar year of GBPUSD daily candles, with:
  - causal expanding P75 candle [low, high] shaded until the next P75 candle
  - Engine+PaperBroker trades taken (entry / exit / connector / net)

  python -m live.daily_p75_gbpusd_year_chart_pack --email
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

from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
DAILY_CSV = REPO / "fx" / "gbpusd_daily.csv"
STATE_ROOT = (
    REPO
    / "live"
    / "state"
    / "daily_p75_range_v2b_fx_cfd_metals"
    / "states"
    / "gbpusd_apr_dec_S_0_1_0"
)
DEFAULT_HUB = (
    REPO
    / "live"
    / "state"
    / "daily_p75_range_v2b_fx_cfd_metals"
    / "year_charts"
    / "gbpusd_apr_dec_S_0_1_0"
)
NY = "America/New_York"
POINT_VALUE = 100_000.0
FEE_PER_UNIT = 7.0
ATR_LEN = 14
ATR_MULT = 3.0
MIN_LEGS = 10
PNG_MAX_PER_EMAIL = 8
PNG_BATCH_BYTES = 18 * 1024 * 1024


def plot_fx_candles(ax, df: pd.DataFrame, width_days: float = 0.72) -> None:
    x = mdates.date2num(df.index.to_pydatetime())
    colors = np.where(df["close"] >= df["open"], "#168a5a", "#c43d3d")
    ax.vlines(x, df["low"], df["high"], color=colors, linewidth=0.75, alpha=0.9, zorder=3)
    for xi, o, c, color in zip(x, df["open"], df["close"], colors):
        bottom = min(o, c)
        height = max(abs(c - o), 5e-5)
        ax.add_patch(
            plt.Rectangle(
                (xi - width_days / 2.0, bottom),
                width_days,
                height,
                facecolor=color,
                edgecolor=color,
                linewidth=0.35,
                alpha=0.82,
                zorder=4,
            )
        )


def load_daily() -> pd.DataFrame:
    df = pd.read_csv(DAILY_CSV)
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").drop_duplicates(subset=["date"], keep="last").set_index("date")
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"])
    # Drop corrupt zero/non-positive OHLC rows (e.g. 2026-03-14) so ST and candles stay readable.
    ok = (df["open"] > 0) & (df["high"] > 0) & (df["low"] > 0) & (df["close"] > 0) & (df["high"] >= df["low"])
    return df.loc[ok]


def replay_causal_p75(df: pd.DataFrame) -> pd.DataFrame:
    """Match DailyP75RangeV2bStrategy ST / expanding P75 / range projection."""
    out = df.copy()
    n = len(out)
    high = out["high"].to_numpy(float)
    low = out["low"].to_numpy(float)
    close = out["close"].to_numpy(float)

    st = np.full(n, np.nan)
    trend = np.ones(n, dtype=int)
    atr = np.full(n, np.nan)
    dev_atr = np.full(n, np.nan)
    p75_thresh = np.full(n, np.nan)
    is_p75 = np.zeros(n, dtype=bool)
    p75_hi = np.full(n, np.nan)
    p75_lo = np.full(n, np.nan)
    p75_side = np.full(n, np.nan)

    prev_close: Optional[float] = None
    run_atr: Optional[float] = None
    fu: Optional[float] = None
    fl: Optional[float] = None
    cur_trend = 1
    bar_count = 0
    leg_peaks: List[float] = []
    cur_leg_max = 0.0
    rng_lo: Optional[float] = None
    rng_hi: Optional[float] = None
    rng_side: Optional[int] = None
    alpha = 1.0 / float(ATR_LEN)

    for i in range(n):
        h, l, c = float(high[i]), float(low[i]), float(close[i])
        tr = (h - l) if prev_close is None else max(h - l, abs(h - prev_close), abs(l - prev_close))
        run_atr = tr if run_atr is None else alpha * tr + (1.0 - alpha) * run_atr
        hl2 = 0.5 * (h + l)
        bu = hl2 + ATR_MULT * run_atr
        bl = hl2 - ATR_MULT * run_atr
        prev_trend = cur_trend
        if fu is None or fl is None:
            fu, fl = bu, bl
            cur_trend = 1
        else:
            pc = float(prev_close)
            if bu < fu or pc > fu:
                fu = bu
            if bl > fl or pc < fl:
                fl = bl
            if cur_trend == 1 and c < fl:
                cur_trend = -1
            elif cur_trend == -1 and c > fu:
                cur_trend = 1
        prev_close = c
        bar_count += 1
        cur_st = fl if cur_trend == 1 else fu
        st[i] = cur_st
        trend[i] = cur_trend
        atr[i] = run_atr

        if bar_count < ATR_LEN or run_atr <= 0:
            if rng_hi is not None:
                p75_hi[i] = rng_hi
                p75_lo[i] = rng_lo
                p75_side[i] = rng_side
            continue

        dpts = (c - cur_st) if cur_trend == 1 else (cur_st - c)
        d_atr = dpts / run_atr
        if cur_trend != prev_trend and bar_count > ATR_LEN:
            if cur_leg_max > 0:
                leg_peaks.append(cur_leg_max)
            cur_leg_max = max(0.0, d_atr)
        else:
            cur_leg_max = max(cur_leg_max, d_atr)
        dev_atr[i] = d_atr

        if len(leg_peaks) >= MIN_LEGS:
            p75 = float(np.quantile(leg_peaks, 0.75))
            p75_thresh[i] = p75
            if d_atr > p75 and h > l:
                is_p75[i] = True
                rng_lo = l
                rng_hi = h
                rng_side = cur_trend

        if rng_hi is not None:
            p75_hi[i] = rng_hi
            p75_lo[i] = rng_lo
            p75_side[i] = rng_side

    out["supertrend"] = st
    out["st_trend"] = trend
    out["atr"] = atr
    out["dev_atr"] = dev_atr
    out["p75_thresh"] = p75_thresh
    out["is_p75"] = is_p75
    out["p75_hi"] = p75_hi
    out["p75_lo"] = p75_lo
    out["p75_side"] = p75_side
    return out


def load_campaigns(state_root: Optional[Path] = None, fee_per_unit: Optional[float] = None) -> pd.DataFrame:
    root = Path(state_root) if state_root is not None else STATE_ROOT
    fee = FEE_PER_UNIT if fee_per_unit is None else float(fee_per_unit)
    fills = pd.read_csv(root / "fills.csv")
    fills["ts"] = pd.to_datetime(fills["ts"], utc=True).dt.tz_convert(NY)
    fills["price"] = pd.to_numeric(fills["price"], errors="coerce")
    fills["quantity"] = pd.to_numeric(fills["quantity"], errors="coerce").fillna(1).astype(int)
    rows = []
    for trade_id, group in fills.sort_values("ts").groupby("trade_id"):
        entries = group[group["reason"].astype(str) == "entry"]
        exits = group[group["reason"].astype(str) != "entry"]
        if entries.empty or exits.empty:
            continue
        entry = entries.iloc[0]
        exit_row = exits.iloc[-1]
        qty = int(entry["quantity"])
        entry_px = float(entry["price"])
        exit_px = float(exit_row["price"])
        side = "long" if str(entry["side"]).lower() == "buy" else "short"
        pts = (exit_px - entry_px) if side == "long" else (entry_px - exit_px)
        net = pts * POINT_VALUE * qty - 2.0 * fee * qty
        rows.append(
            {
                "trade_id": str(trade_id),
                "seq": int(str(trade_id).rsplit("_", 1)[-1]),
                "side": side,
                "entry_ts": pd.Timestamp(entry["ts"]),
                "exit_ts": pd.Timestamp(exit_row["ts"]),
                "entry_date": pd.Timestamp(entry["ts"]).tz_localize(None).normalize(),
                "exit_date": pd.Timestamp(exit_row["ts"]).tz_localize(None).normalize(),
                "entry_price": entry_px,
                "exit_price": exit_px,
                "qty": qty,
                "exit_reason": str(exit_row["reason"]),
                "net_usd": float(net),
            }
        )
    return pd.DataFrame(rows).sort_values("entry_ts").reset_index(drop=True)


def plot_year(
    year: int,
    df: pd.DataFrame,
    trades: pd.DataFrame,
    out_png: Path,
) -> Dict[str, object]:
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
            label="P75 [L,H] → next P75 (bull)",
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
            label="P75 [L,H] → next P75 (bear)",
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

    plot_fx_candles(ax, df, width_days=0.72)

    bull = df["supertrend"].where(df["st_trend"] == 1)
    bear = df["supertrend"].where(df["st_trend"] == -1)
    ax.step(df.index, bull, where="post", color="#009c5b", linewidth=1.35, label="Daily ST ATR(14)×3 bull", zorder=5)
    ax.step(df.index, bear, where="post", color="#d62728", linewidth=1.35, label="Daily ST ATR(14)×3 bear", zorder=5)

    trigs = df[df["is_p75"]]
    if len(trigs):
        ax.scatter(
            trigs.index,
            np.where(trigs["st_trend"] == 1, trigs["high"], trigs["low"]),
            marker="D",
            s=42,
            color="#7b3fb2",
            edgecolors="white",
            lw=0.45,
            zorder=9,
            label=f"P75 trigger ({len(trigs)})",
        )

    apr = pd.Timestamp(year=year, month=4, day=1)
    if df.index[0] <= apr <= df.index[-1]:
        ax.axvline(apr, color="#0057b8", lw=0.9, ls="--", alpha=0.55, zorder=3)
        vol_ax.axvline(apr, color="#0057b8", lw=0.9, ls="--", alpha=0.55)
        ax.annotate(
            "Apr–Dec entries",
            xy=(apr, df["high"].max()),
            xytext=(6, -10),
            textcoords="offset points",
            fontsize=7,
            color="#0057b8",
        )

    year_trades = trades[
        (trades["entry_date"] <= df.index[-1]) & (trades["exit_date"] >= df.index[0])
    ]
    shown = 0
    year_net = 0.0
    for rec in year_trades.itertuples(index=False):
        is_long = str(getattr(rec, "side", "long")) != "short"
        color = "#006dce" if is_long else "#7b3fb2"
        entry_x = rec.entry_date if rec.entry_date in df.index or df.index[0] <= rec.entry_date <= df.index[-1] else None
        exit_x = rec.exit_date if df.index[0] <= rec.exit_date <= df.index[-1] else None
        if rec.entry_date.year == year:
            year_net += float(rec.net_usd)
        if entry_x is None and exit_x is None:
            continue
        shown += 1
        in_entry = df.index[0] <= rec.entry_date <= df.index[-1]
        in_exit = df.index[0] <= rec.exit_date <= df.index[-1]
        plot_entry = rec.entry_date if in_entry else df.index[0]
        plot_exit = rec.exit_date if in_exit else df.index[-1]
        y_entry = rec.entry_price if in_entry else float(df["close"].iloc[0])
        y_exit = rec.exit_price if in_exit else float(df["close"].iloc[-1])
        if in_entry:
            ax.scatter(
                [rec.entry_date],
                [rec.entry_price],
                marker="^" if is_long else "v",
                s=115,
                color=color,
                zorder=11,
                label=("Long entry" if is_long else "Short entry") if shown == 1 else None,
            )
            tag = "WIN" if rec.net_usd >= 0 else "LOSS"
            ax.annotate(
                f"{int(rec.seq)} {tag} ${rec.net_usd:,.0f}\n{rec.exit_reason}",
                xy=(rec.entry_date, rec.entry_price),
                xytext=(8, 22 if is_long else -28),
                textcoords="offset points",
                fontsize=8,
                weight="bold",
                color=color,
                arrowprops={"arrowstyle": "->", "color": color, "lw": 0.8},
                zorder=12,
            )
        if in_exit:
            ax.scatter(
                [rec.exit_date],
                [rec.exit_price],
                marker="x",
                s=90,
                color=color,
                zorder=11,
                label="Exit" if shown == 1 else None,
            )
        ax.plot(
            [plot_entry, plot_exit],
            [y_entry, y_exit],
            color=color,
            linewidth=1.2,
            alpha=0.8,
            zorder=8,
        )

    n_entries = int((trades["entry_date"].dt.year == year).sum())
    n_p75 = int(df["is_p75"].sum())
    ax.set_title(
        f"GBPUSD daily P75 apr_dec S_0_1_0 — {year}  "
        f"({len(df)} sessions, {n_p75} P75, {n_entries} entries, year net ${year_net:,.0f})",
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
    vol_ax.bar(df.index, df["volume"], color=colors, alpha=0.45, width=0.72)
    vol_ax.set_ylabel("Vol")
    vol_ax.grid(True, axis="y", color="#e6e6e6", linewidth=0.5)
    vol_ax.xaxis.set_major_locator(mdates.MonthLocator())
    vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%b"))
    for label in vol_ax.get_xticklabels():
        label.set_rotation(90)
        label.set_fontsize(7)

    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=135, bbox_inches="tight")
    plt.close(fig)
    return {
        "year": year,
        "sessions": int(len(df)),
        "p75_triggers": n_p75,
        "entries": n_entries,
        "year_net_usd": round(year_net, 2),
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


def write_index(hub: Path, manifest: pd.DataFrame, trades: pd.DataFrame, label: str = "", state_root: Optional[Path] = None) -> None:
    root = Path(state_root) if state_root is not None else STATE_ROOT
    tape = root.relative_to(REPO) if root.is_absolute() else root
    title = label or "GBPUSD daily P75 apr_dec S_0_1_0"
    lines = [
        "# %s — yearly daily chart pack" % title,
        "",
        "One chart per calendar year of **daily candles**.",
        "Each P75 trigger candle's `[low, high]` is shaded and held until the next P75 candle.",
        "Trades are the stored Engine+PaperBroker tape (`%s`)." % root.name,
        "",
        f"- Book: {title}",
        f"- Tape: `{tape}/fills.csv`",
        f"- Campaigns: {len(trades)}  net ${trades['net_usd'].sum():,.0f}",
        f"- Charts: {len(manifest)}",
        "",
        "| Year | sessions | P75 | entries | year net | chart |",
        "|---:|---:|---:|---:|---:|---|",
    ]
    for rec in manifest.itertuples(index=False):
        lines.append(
            f"| {int(rec.year)} | {int(rec.sessions)} | {int(rec.p75_triggers)} | "
            f"{int(rec.entries)} | ${float(rec.year_net_usd):,.0f} | "
            f"[{rec.chart}](charts/{rec.chart}) |"
        )
    lines += ["", "## Trades", ""]
    lines.append("| # | entry | exit | net | reason |")
    lines.append("|---:|---|---|---:|---|")
    for rec in trades.itertuples(index=False):
        lines.append(
            f"| {int(rec.seq)} | {rec.entry_date.date()} @ {rec.entry_price:.5f} | "
            f"{rec.exit_date.date()} @ {rec.exit_price:.5f} | ${rec.net_usd:,.0f} | {rec.exit_reason} |"
        )
    (hub / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default=None)
    ap.add_argument("--hub", type=Path, default=DEFAULT_HUB)
    ap.add_argument("--state-root", type=Path, default=STATE_ROOT)
    ap.add_argument("--fee-per-unit", type=float, default=None)
    ap.add_argument("--label", default="GBPUSD daily P75 apr_dec S_0_1_0")
    args = ap.parse_args(argv)

    hub = Path(args.hub)
    state_root = Path(args.state_root)
    charts_dir = hub / "charts"
    hub.mkdir(parents=True, exist_ok=True)
    charts_dir.mkdir(parents=True, exist_ok=True)

    rid = begin_run(
        run_class="other",
        variant_slug="gbpusd_apr_dec_S_0_1_0_year_charts",
        instrument="GBPUSD",
        hub_path=str(hub.relative_to(REPO)),
        meta={"book": "gbpusd_apr_dec_S_0_1_0", "chart": "yearly_daily_p75_shade"},
        notes="GBPUSD daily P75 yearly chart pack",
    )
    try:
        raw = load_daily()
        df = replay_causal_p75(raw)
        trades = load_campaigns(state_root=state_root, fee_per_unit=args.fee_per_unit)
        years = sorted(int(y) for y in df.index.year.unique())
        rows = []
        pngs: List[Path] = []
        for year in years:
            sub = df[df.index.year == year]
            if sub.empty:
                continue
            png = charts_dir / f"{year}_gbpusd_daily_p75.png"
            rec = plot_year(year, sub, trades, png)
            rows.append(rec)
            pngs.append(png)
            print(f"  wrote {png.name}", flush=True)

        manifest = pd.DataFrame(rows)
        manifest.to_csv(hub / "chart_manifest.csv", index=False)
        trades_out = trades.copy()
        trades_out["entry_date"] = trades_out["entry_date"].dt.date.astype(str)
        trades_out["exit_date"] = trades_out["exit_date"].dt.date.astype(str)
        trades_out.to_csv(hub / "trades.csv", index=False)
        write_index(hub, manifest, trades, label=args.label, state_root=state_root)

        n_p75 = int(df["is_p75"].sum())
        net = float(trades["net_usd"].sum())
        email_body = "\n".join(
            [
                "potions: %s yearly chart pack" % args.label,
                "",
                f"Hub: {hub.relative_to(REPO)}",
                f"Charts: {len(pngs)} yearly PNGs (1 calendar year of daily candles each)",
                "Overlay: causal P75 candle [low, high] shaded until the next P75 candle",
                f"Trades taken: {len(trades)}  net ${net:,.0f}  P75 triggers: {n_p75}",
                "Book: %s" % args.label,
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
                    "trades": int(len(trades)),
                    "net_usd": net,
                    "p75_triggers": n_p75,
                    "years": years,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        complete_run(
            rid,
            net_usd=net,
            trades=int(len(trades)),
            notes="GBPUSD daily P75 yearly chart pack",
        )

        if args.email:
            send_email(subject="potions: %s yearly charts" % args.label, body=email_body, to=args.to)
            batches = _pack_png_batches(pngs)
            for i, batch in enumerate(batches, start=1):
                send_email(
                    subject=f"potions: GBPUSD daily P75 year charts batch {i}/{len(batches)}",
                    body=(
                        f"GBPUSD daily P75 apr_dec S_0_1_0 — 1 year of daily candles per chart.\n"
                        f"P75 [low, high] shaded until the next P75 candle; trades marked.\n"
                        f"Hub: {hub.relative_to(REPO)}\n"
                        f"Batch {i}/{len(batches)}: {len(batch)} PNGs (not zipped).\n"
                    ),
                    to=args.to,
                    attachments=[str(p) for p in batch],
                )
                print(f"  emailed batch {i}/{len(batches)}", flush=True)
        print(f"done: {len(pngs)} charts → {hub}", flush=True)
        return 0
    except Exception:
        tb = traceback.format_exc()
        fail_run(rid, notes=tb[-1500:])
        (hub / "EMAIL.txt").write_text("FAILED\n" + tb, encoding="utf-8")
        if args.email:
            send_email(
                subject="potions: GBPUSD daily P75 year charts FAILED",
                body=tb[-4000:],
                to=args.to,
            )
        raise


if __name__ == "__main__":
    raise SystemExit(main())
