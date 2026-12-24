"""XAUUSD hourly P75 best-variant trade charts on full calendar months.

50 randomly selected Engine+PaperBroker trades from
`xauusd_all_year_S_0_1_0_both_cap1`. Each PNG is the trade's full entry
calendar month of hourly candles, with:

- causal hourly P75 `[low, high]` shaded and held until the next hourly P75
- every executed trade that overlaps the month
- the selected trade highlighted

  python -m live.xauusd_hourly_p75_trade_month_charts --email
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
from .hourly_p75_retest_limit_fx_cfd_metals import load_hourly_frame
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
P75_HUB = REPO / "live" / "state" / "hourly_p75_retest_limit_fx_cfd_metals"
SID = "xauusd_all_year_S_0_1_0_both_cap1"
STATE = P75_HUB / "states" / SID
UNIT_FILLS = P75_HUB / "audits" / SID / SID / "unit_fills.csv"
DEFAULT_HUB = P75_HUB / "deep_check" / SID / "trade_month_charts"
NY = "America/New_York"
DEFAULT_N = 50
DEFAULT_SEED = 20261220
PNG_MAX_PER_EMAIL = 8
PNG_BATCH_BYTES = 18 * 1024 * 1024
CANDLE_WIDTH_DAYS = (1.0 / 24.0) * 0.70
POINT_VALUE = 100.0


def load_campaigns() -> pd.DataFrame:
    if UNIT_FILLS.exists():
        units = pd.read_csv(UNIT_FILLS)
        rows = []
        for rec in units.itertuples(index=False):
            trade_id = str(rec.trade_id)
            entry_ts = pd.Timestamp(rec.entry_ts)
            exit_ts = pd.Timestamp(rec.exit_ts)
            if entry_ts.tzinfo is None:
                entry_ts = entry_ts.tz_localize(NY)
            else:
                entry_ts = entry_ts.tz_convert(NY)
            if exit_ts.tzinfo is None:
                exit_ts = exit_ts.tz_localize(NY)
            else:
                exit_ts = exit_ts.tz_convert(NY)
            side = "long" if str(rec.direction).lower().startswith("l") else "short"
            rows.append(
                {
                    "trade_id": trade_id,
                    "seq": int(trade_id.rsplit("_", 1)[-1]),
                    "side": side,
                    "entry_ts": entry_ts,
                    "exit_ts": exit_ts,
                    "entry_price": float(rec.entry_price),
                    "exit_price": float(rec.exit_price),
                    "exit_reason": str(rec.exit_reason),
                    "net_usd": float(rec.usd),
                }
            )
        return pd.DataFrame(rows).sort_values("entry_ts").reset_index(drop=True)

    fills = pd.read_csv(STATE / "fills.csv")
    fills["ts"] = pd.to_datetime(fills["ts"], utc=True).dt.tz_convert(NY)
    fills["price"] = pd.to_numeric(fills["price"], errors="coerce")
    rows = []
    for trade_id, group in fills.sort_values("ts").groupby("trade_id"):
        entries = group[group["reason"].astype(str) == "entry"]
        exits = group[group["reason"].astype(str) != "entry"]
        if entries.empty or exits.empty:
            continue
        entry = entries.iloc[0]
        exit_row = exits.iloc[-1]
        side = "long" if str(entry["side"]).lower() == "buy" else "short"
        entry_px = float(entry["price"])
        exit_px = float(exit_row["price"])
        pts = (exit_px - entry_px) if side == "long" else (entry_px - exit_px)
        rows.append(
            {
                "trade_id": str(trade_id),
                "seq": int(str(trade_id).rsplit("_", 1)[-1]),
                "side": side,
                "entry_ts": pd.Timestamp(entry["ts"]),
                "exit_ts": pd.Timestamp(exit_row["ts"]),
                "entry_price": entry_px,
                "exit_price": exit_px,
                "exit_reason": str(exit_row["reason"]),
                "net_usd": pts * POINT_VALUE,
            }
        )
    return pd.DataFrame(rows).sort_values("entry_ts").reset_index(drop=True)


def month_slice(df: pd.DataFrame, ym: pd.Period) -> pd.DataFrame:
    start = pd.Timestamp(ym.to_timestamp(how="start")).tz_localize(NY)
    end = pd.Timestamp((ym + 1).to_timestamp(how="start")).tz_localize(NY)
    return df[(df.index >= start) & (df.index < end)].copy()


def month_trades(trades: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    return trades[(trades["entry_ts"] < end) & (trades["exit_ts"] >= start)].copy()


def plot_trade_month(
    ym: pd.Period,
    df: pd.DataFrame,
    trades: pd.DataFrame,
    selected: pd.Series,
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
            label="Hourly P75 [L,H] → next P75 (bull)",
        )
        ax.step(df.index, df["p75_hi"].where(bull_rng), where="post", color="#d35400", ls=":", lw=0.95, alpha=0.85, zorder=2)
        ax.step(df.index, df["p75_lo"].where(bull_rng), where="post", color="#d35400", ls=":", lw=0.95, alpha=0.85, zorder=2)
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
        ax.step(df.index, df["p75_hi"].where(bear_rng), where="post", color="#c0392b", ls=":", lw=0.95, alpha=0.85, zorder=2)
        ax.step(df.index, df["p75_lo"].where(bear_rng), where="post", color="#c0392b", ls=":", lw=0.95, alpha=0.85, zorder=2)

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
            label="Hourly P75 trigger (%d)" % len(trigs),
        )

    start = df.index[0]
    end = df.index[-1]
    shown = 0
    month_net = 0.0
    selected_id = str(selected["trade_id"])
    for rec in trades.itertuples(index=False):
        is_long = str(rec.side) != "short"
        color = "#006dce" if is_long else "#7b3fb2"
        in_entry = start <= rec.entry_ts <= end
        in_exit = start <= rec.exit_ts <= end
        if not in_entry and not in_exit:
            continue
        shown += 1
        if in_entry:
            month_net += float(rec.net_usd)
        highlight = str(rec.trade_id) == selected_id
        size = 160 if highlight else 95
        plot_entry = rec.entry_ts if in_entry else start
        plot_exit = rec.exit_ts if in_exit else end
        y_entry = rec.entry_price if in_entry else float(df["close"].iloc[0])
        y_exit = rec.exit_price if in_exit else float(df["close"].iloc[-1])
        if in_entry:
            ax.scatter(
                [rec.entry_ts],
                [rec.entry_price],
                marker="^" if is_long else "v",
                s=size,
                color=color,
                zorder=12 if highlight else 11,
                edgecolors="#111111" if highlight else color,
                linewidths=1.1 if highlight else 0.0,
            )
        if in_exit:
            ax.scatter(
                [rec.exit_ts],
                [rec.exit_price],
                marker="x",
                s=110 if highlight else 80,
                color=color,
                zorder=12 if highlight else 11,
            )
        ax.plot(
            [plot_entry, plot_exit],
            [y_entry, y_exit],
            color=color,
            linewidth=1.8 if highlight else 1.0,
            alpha=0.95 if highlight else 0.55,
            zorder=10,
        )
        if highlight and in_entry:
            tag = "WIN" if rec.net_usd >= 0 else "LOSS"
            ax.annotate(
                "%d %s $%.0f\n%s" % (int(rec.seq), tag, rec.net_usd, rec.exit_reason),
                xy=(rec.entry_ts, rec.entry_price),
                xytext=(8, 22 if is_long else -28),
                textcoords="offset points",
                fontsize=8,
                weight="bold",
                color=color,
                arrowprops={"arrowstyle": "->", "color": color, "lw": 0.8},
                zorder=13,
            )

    carried = bool(np.isfinite(df["p75_hi"].iloc[0])) and not bool(df["is_p75"].iloc[0])
    n_p75 = int(df["is_p75"].sum())
    sel_tag = "WIN" if float(selected["net_usd"]) >= 0 else "LOSS"
    ax.set_title(
        "XAUUSD 1h P75 both cap1 — %s  trade %d %s $%.0f  (%d hours, %d P75, %d trades%s)"
        % (
            ym,
            int(selected["seq"]),
            sel_tag,
            float(selected["net_usd"]),
            len(df),
            n_p75,
            shown,
            ", range carried in" if carried else "",
        ),
        fontsize=12,
        weight="bold",
    )
    ax.set_ylabel("XAUUSD")
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    handles, labels = ax.get_legend_handles_labels()
    seen = {}
    for handle, lab in zip(handles, labels):
        if lab and lab not in seen:
            seen[lab] = handle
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
        "trades": shown,
        "month_net_usd": float(month_net),
        "selected_trade_id": selected_id,
        "selected_seq": int(selected["seq"]),
        "selected_net_usd": float(selected["net_usd"]),
        "selected_side": str(selected["side"]),
        "chart": out_png.name,
    }


def _pack_png_batches(paths: Sequence[Path]) -> List[List[Path]]:
    batches: List[List[Path]] = []
    cur: List[Path] = []
    cur_bytes = 0
    for path in paths:
        if not path.exists():
            continue
        size = path.stat().st_size
        if size > 8 * 1024 * 1024:
            continue
        overflow = cur and (len(cur) >= PNG_MAX_PER_EMAIL or cur_bytes + size > PNG_BATCH_BYTES)
        if overflow:
            batches.append(cur)
            cur = []
            cur_bytes = 0
        cur.append(path)
        cur_bytes += size
    if cur:
        batches.append(cur)
    return batches


def write_index(hub: Path, manifest: pd.DataFrame, seed: int, n_trades: int) -> None:
    lines = [
        "# XAUUSD hourly P75 both cap1 — 50 random trade month charts",
        "",
        "Each chart is the selected trade's **full entry calendar month** of hourly candles.",
        "Hourly P75 `[low, high]` is shaded and held until the next hourly P75.",
        "All executed trades overlapping the month are marked; the selected trade is highlighted.",
        "",
        "- Book: `xauusd_all_year_S_0_1_0_both_cap1`",
        "- Tape trades: %d" % n_trades,
        "- Sample: %d trades, seed `%d`" % (len(manifest), seed),
        "",
        "| # | month | seq | side | net | month trades | P75 | chart |",
        "|---:|---|---:|---|---:|---:|---:|---|",
    ]
    for i, rec in enumerate(manifest.itertuples(index=False), start=1):
        lines.append(
            "| %d | %s | %d | %s | $%.0f | %d | %d | [%s](charts/%s) |"
            % (
                i,
                rec.month,
                int(rec.selected_seq),
                rec.selected_side,
                float(rec.selected_net_usd),
                int(rec.trades),
                int(rec.p75_triggers),
                rec.chart,
                rec.chart,
            )
        )
    (hub / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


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
        variant_slug="xauusd_hourly_p75_trade_month_charts",
        instrument="XAUUSD",
        hub_path=str(hub.relative_to(REPO)),
        meta={"chart": "trade_month_1h_p75", "n": int(args.n), "seed": int(args.seed), "sid": SID},
        notes="XAUUSD hourly P75 50 random trade month charts",
    )
    try:
        print("loading XAUUSD 1h …", flush=True)
        raw, source = load_hourly_frame("XAUUSD")
        print("  bars=%d %s → %s  source=%s" % (len(raw), raw.index[0], raw.index[-1], source), flush=True)
        df = replay_causal_p75(raw)
        trades = load_campaigns()
        if trades.empty:
            raise RuntimeError("no campaigns for %s" % SID)
        n = min(int(args.n), len(trades))
        rng = np.random.default_rng(int(args.seed))
        pick_idx = np.sort(rng.choice(len(trades), size=n, replace=False))
        picked = trades.iloc[pick_idx].copy()
        print("  trades=%d  picked=%d  seed=%d" % (len(trades), len(picked), args.seed), flush=True)

        rows = []
        pngs: List[Path] = []
        for i, rec in enumerate(picked.itertuples(index=False), start=1):
            selected = picked.iloc[i - 1]
            ym = pd.Timestamp(selected["entry_ts"]).tz_convert(NY).tz_localize(None).to_period("M")
            sub = month_slice(df, ym)
            if sub.empty:
                raise RuntimeError("empty month slice for %s" % ym)
            start = sub.index[0]
            end = sub.index[-1] + pd.Timedelta(hours=1)
            month_tape = month_trades(trades, start, end)
            png = charts_dir / ("%02d_%s_t%04d_xauusd_1h_p75.png" % (i, ym, int(selected["seq"])))
            row = plot_trade_month(ym, sub, month_tape, selected, png)
            row["idx"] = i
            rows.append(row)
            pngs.append(png)
            print("  wrote %s" % png.name, flush=True)

        manifest = pd.DataFrame(rows)
        manifest.to_csv(hub / "chart_manifest.csv", index=False)
        write_index(hub, manifest, seed=int(args.seed), n_trades=len(trades))
        email_body = "\n".join(
            [
                "potions: XAUUSD hourly P75 both cap1 — 50 random trade month charts",
                "",
                "Hub: %s" % hub.relative_to(REPO),
                "Book: xauusd_all_year_S_0_1_0_both_cap1 (sweep-best N/S 7.59)",
                "Charts: %d randomly selected trades, each showing the full entry calendar month" % len(pngs),
                "Seed: %d  tape trades: %d" % (args.seed, len(trades)),
                "Overlay: hourly candles, causal P75 [low, high] shaded until the next hourly P75, executed trades",
                "Research only.",
                "",
                "PNGs attached in follow-up batches (unzipped).",
                "INDEX: %s/INDEX.md" % hub.relative_to(REPO),
            ]
        )
        (hub / "EMAIL.txt").write_text(email_body + "\n", encoding="utf-8")
        (hub / "RUN_COMPLETE.json").write_text(
            json.dumps(
                {
                    "hub": str(hub.relative_to(REPO)),
                    "charts": len(pngs),
                    "seed": int(args.seed),
                    "tape_trades": int(len(trades)),
                    "sid": SID,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        complete_run(rid, trades=int(len(pngs)), notes="XAUUSD hourly P75 50 random trade month charts")
        if args.email:
            send_email(
                subject="potions: XAUUSD hourly P75 50 trade month charts",
                body=email_body,
                to=args.to,
            )
            batches = _pack_png_batches(pngs)
            for i, batch in enumerate(batches, start=1):
                send_email(
                    subject="potions: XAUUSD hourly P75 trade month charts batch %d/%d" % (i, len(batches)),
                    body=(
                        "XAUUSD hourly P75 both cap1.\n"
                        "Each chart is one randomly selected trade's full calendar month of hourly candles.\n"
                        "P75 [low, high] shaded until the next hourly P75; executed trades marked.\n"
                        "Hub: %s\n"
                        "Batch %d/%d: %d PNGs (not zipped).\n"
                        % (hub.relative_to(REPO), i, len(batches), len(batch))
                    ),
                    to=args.to,
                    attachments=[str(p) for p in batch],
                )
                print("  emailed batch %d/%d (%d PNGs)" % (i, len(batches), len(batch)), flush=True)
        return 0
    except Exception as exc:
        fail_run(rid, error=str(exc))
        tb = traceback.format_exc()
        crash_body = "potions: XAUUSD hourly P75 trade month charts CRASHED\n\nHub: %s\n\n%s" % (hub, tb[-1800:])
        (hub / "EMAIL.txt").write_text(crash_body, encoding="utf-8")
        try:
            send_email(subject="potions: XAUUSD hourly P75 trade month charts CRASHED", body=crash_body, to=args.to)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
