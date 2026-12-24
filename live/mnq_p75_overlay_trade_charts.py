"""MNQ trade charts with 1m P75 candle-range overlays (unzipped email batches).

1) Prior-opposed v2b resting-limit — 40 most-recent campaigns, RTH 1m + OR + 1m P75
2) Hourly ST+PMC best sleeve (no v2b gate) — 50 most-recent trades, 1m candles +
   hourly ST step + most-recent 1m P75 that fits the window and interacts with price

Uses the same front-month RTH 1m P75 stack as ``mnq_1m_rth_p75_day_charts``.

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.mnq_p75_overlay_trade_charts --email
"""

from __future__ import annotations

import argparse
import traceback
from pathlib import Path
from typing import List, Optional, Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .build_nq_1m_10am_open_sample_charts import plot_candles
from .build_ym_1m_atr_supertrend_sample import compute_supertrend
from .mnq_1m_rth_p75_day_charts import attach_st_p75
from .notify_email import send_email
from .nq_v2b_prior_opposed_15m_charts import FillTrade, _load_v2b_fill_groups
from .replay_audit import POINT_VALUES

REPO = Path(__file__).resolve().parents[1]
NY = "America/New_York"
BARS = REPO / "mnq" / "raw" / "mnq_1m_latest.csv"
OUT = REPO / "live" / "state" / "mnq_p75_overlay_trade_charts"
PO_FILLS = (
    REPO
    / "live/state/mnq_v2b_prior_opposed_stpmc_resting_limit_through_20261114"
    / "states/mnq_v2b_prior_opposed_stpmc_only_S_1_1_3/fills.csv"
)
ST_FILLS = (
    REPO
    / "live/state/mnq_hourly_st_pmc_sl25_tp75_3r_through_20261114"
    / "combined_state/fills.csv"
)
FEE = 1.50
PV = float(POINT_VALUES["MNQ"])
MAX_P75_WIDTH = 200.0  # skip spike-trigger candles (bad prints)


def _load_campaign_trades(fills_path: Path) -> List[FillTrade]:
    fills = pd.read_csv(fills_path)
    fills["ts"] = pd.to_datetime(fills["ts"], utc=True).dt.tz_convert(NY)
    fills["price"] = pd.to_numeric(fills["price"], errors="coerce")
    fills["quantity"] = pd.to_numeric(fills["quantity"], errors="coerce").fillna(1).astype(int)
    trades: List[FillTrade] = []
    for trade_id, group in fills.sort_values("ts").groupby("trade_id"):
        entries = group[group["reason"].astype(str).isin(["entry", "runner_entry"])]
        exits = group[~group["reason"].astype(str).isin(["entry", "runner_entry"])]
        if entries.empty or exits.empty:
            continue
        entry = entries.iloc[0]
        side = "long" if str(entry["side"]).lower() == "buy" else "short"
        entry_px = float(entry["price"])
        net = 0.0
        for _, exit_row in exits.iterrows():
            px = float(exit_row["price"])
            qty = int(exit_row["quantity"])
            pts = px - entry_px if side == "long" else entry_px - px
            net += pts * PV * qty - FEE * qty
        last_exit = exits.iloc[-1]
        trades.append(
            FillTrade(
                trade_id=str(trade_id),
                side=side,
                entry_ts=pd.Timestamp(entry["ts"]),
                entry_price=entry_px,
                exit_ts=pd.Timestamp(last_exit["ts"]),
                exit_price=float(last_exit["price"]),
                net_usd=net,
            )
        )
    return sorted(trades, key=lambda t: t.entry_ts)


def _load_front_month_raw() -> pd.DataFrame:
    """Front-month MNQ 1m (volume leader per session), all hours."""
    raw = pd.read_csv(BARS, usecols=["ts_event", "open", "high", "low", "close", "volume", "symbol"])
    raw = raw[~raw["symbol"].astype(str).str.contains("-", na=False)].copy()
    raw["ts"] = pd.to_datetime(raw["ts_event"], utc=True).dt.tz_convert(NY)
    raw = (
        raw.groupby(["symbol", "ts"], as_index=False)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
        )
    )
    raw["session"] = raw["ts"].dt.strftime("%Y-%m-%d")
    leader = (
        raw.groupby(["session", "symbol"], as_index=False)["volume"]
        .sum()
        .sort_values("volume", ascending=False)
        .groupby("session", as_index=False)
        .first()[["session", "symbol"]]
    )
    raw = raw.merge(leader, on=["session", "symbol"], how="inner")
    return raw.sort_values("ts").reset_index(drop=True)


def _rth_mask(ts: pd.Series) -> pd.Series:
    hm = ts.dt.hour * 60 + ts.dt.minute
    return (hm >= 9 * 60 + 30) & (hm < 16 * 60)


def _build_rth_p75(raw: pd.DataFrame, sessions_needed: Sequence[str], warmup_days: int = 80) -> pd.DataFrame:
    """RTH front-month bars + attach_st_p75 covering needed sessions + warmup."""
    rth = raw[_rth_mask(raw["ts"])].copy()
    day_counts = rth.groupby("session")["close"].count()
    elig = sorted(day_counts[day_counts >= 300].index.tolist())
    needed = sorted(set(sessions_needed))
    last_needed = max(needed)
    if last_needed not in elig:
        # allow short final sessions
        elig = sorted(set(elig) | set(needed))
    end_i = elig.index(last_needed) if last_needed in elig else len(elig) - 1
    start_i = max(0, end_i - warmup_days - len(needed) - 5)
    keep = set(elig[start_i : end_i + 1]) | set(needed)
    df = rth[rth["session"].isin(keep)].copy().reset_index(drop=True)
    return attach_st_p75(df)


def _pick_p75_row(
    p75_df: pd.DataFrame,
    window: pd.DataFrame,
    *,
    before: Optional[pd.Timestamp] = None,
) -> Optional[pd.Series]:
    """Most recent clean 1m P75 trigger that interacts with the chart window price."""
    if p75_df.empty or window.empty:
        return None
    lo = float(window["low"].min())
    hi = float(window["high"].max())
    w1 = window["ts"].iloc[-1]
    cutoff = before if before is not None else w1
    trigs = p75_df[p75_df["p75_trigger"].astype(bool)].copy()
    if trigs.empty:
        return None
    trigs = trigs[trigs["ts"] <= cutoff]
    if trigs.empty:
        return None
    trigs = trigs[(trigs["high"] - trigs["low"]) <= MAX_P75_WIDTH]
    if trigs.empty:
        return None
    interact = trigs[(trigs["high"] >= lo) & (trigs["low"] <= hi)]
    pool = interact if not interact.empty else trigs
    # Prefer triggers on/near the window session
    sess = str(window["session"].iloc[-1]) if "session" in window.columns else None
    if sess is not None:
        same = pool[pool["session"] == sess]
        if not same.empty:
            return same.iloc[-1]
    return pool.iloc[-1]


def _shade_p75(ax, row: pd.Series, day: pd.DataFrame, label: str = "1m P75") -> None:
    lo, hi = float(row["low"]), float(row["high"])
    t0 = pd.Timestamp(row["ts"])
    indexed = day.set_index("ts").sort_index()
    after = indexed.index >= t0
    if not after.any():
        # trigger before window — still show full-window band
        after = np.ones(len(indexed), dtype=bool)
    ax.fill_between(
        indexed.index,
        lo,
        hi,
        where=after,
        step="post",
        color="#f5b041",
        alpha=0.28,
        zorder=1,
        label=f"{label} [L,H]",
    )
    ax.axhline(hi, color="#d35400", lw=1.05, ls="--", alpha=0.85, zorder=2)
    ax.axhline(lo, color="#d35400", lw=1.05, ls="--", alpha=0.85, zorder=2)
    mark_t = t0 if t0 >= indexed.index[0] else indexed.index[0]
    ax.scatter([mark_t], [hi], marker="D", s=55, color="#d35400", zorder=12, label=label)
    ax.annotate(
        f"{label}\n{t0.strftime('%m-%d %H:%M')}\n[{lo:.0f},{hi:.0f}]",
        xy=(mark_t, hi),
        xytext=(10, 18),
        textcoords="offset points",
        fontsize=7,
        color="#d35400",
        weight="bold",
        arrowprops={"arrowstyle": "->", "color": "#d35400", "lw": 0.7},
    )


def _add_or(ax, day: pd.DataFrame) -> None:
    hm = day["ts"].dt.hour * 60 + day["ts"].dt.minute
    opening = day[(hm >= 9 * 60 + 30) & (hm < 9 * 60 + 45)]
    if opening.empty:
        return
    rh, rl = float(opening["high"].max()), float(opening["low"].min())
    ax.axhline(rh, color="#455a64", lw=0.95, alpha=0.7, label="OR high")
    ax.axhline(rl, color="#455a64", lw=0.95, alpha=0.7, label="OR low")


def _draw_trade(ax, trade: FillTrade, fills: Optional[pd.DataFrame] = None) -> None:
    color = "#006dce" if trade.side == "long" else "#7b3fb2"
    marker = "^" if trade.side == "long" else "v"
    ax.scatter([trade.entry_ts], [trade.entry_price], s=120, color=color, marker=marker, zorder=11)
    ax.scatter([trade.exit_ts], [trade.exit_price], s=90, color=color, marker="x", zorder=11)
    if trade.exit_ts != trade.entry_ts:
        ax.plot(
            [trade.entry_ts, trade.exit_ts],
            [trade.entry_price, trade.exit_price],
            color=color,
            lw=1.2,
            alpha=0.85,
            zorder=10,
        )
    ax.annotate(
        f"{trade.side} ${trade.net_usd:.0f}",
        xy=(trade.entry_ts, trade.entry_price),
        xytext=(8, 22 if trade.side == "long" else -28),
        textcoords="offset points",
        fontsize=8,
        weight="bold",
        color=color,
        arrowprops={"arrowstyle": "->", "color": color, "lw": 0.8},
    )
    if fills is not None:
        exits = fills[~fills["reason"].astype(str).isin(["entry", "runner_entry"])]
        for _, row in exits.iterrows():
            ax.scatter(
                [pd.Timestamp(row["ts"])],
                [float(row["price"])],
                s=40,
                color=color,
                marker="o" if str(row["reason"]) in {"tp1", "tp2"} else "x",
                zorder=11,
                alpha=0.7,
            )


def _finish_axes(ax, vol_ax, day: pd.DataFrame, title: str) -> None:
    d = day.set_index("ts")
    colors = np.where(d["close"] >= d["open"], "#168a5a", "#c43d3d")
    vol_ax.bar(d.index, d["volume"], width=(1 / (24 * 60)) * 0.72, color=colors, alpha=0.45)
    vol_ax.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=6, maxticks=14))
    vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d %H:%M", tz=d.index.tz))
    for lab in vol_ax.get_xticklabels():
        lab.set_rotation(90)
        lab.set_fontsize(7)
    ax.set_title(title, fontsize=11, fontweight="bold")
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    handles, labels = ax.get_legend_handles_labels()
    if handles:
        ax.legend(loc="upper left", fontsize=7)
    ax.set_ylabel("MNQ")


def _email_batches(charts: List[Path], *, subject_prefix: str, body: str, to: str, batch: int = 10) -> None:
    n_b = (len(charts) + batch - 1) // batch
    for b in range(n_b):
        chunk = charts[b * batch : (b + 1) * batch]
        send_email(
            subject=f"{subject_prefix} (batch {b+1}/{n_b}, {len(chunk)} PNGs)",
            body=body + f"\nBatch {b+1}/{n_b}: {len(chunk)} attachments (not zipped).\n",
            to=to,
            attachments=[str(p) for p in chunk],
        )
        print(f"  emailed batch {b+1}/{n_b} ({len(chunk)})", flush=True)


def chart_prior_opposed(
    raw: pd.DataFrame, p75_df: pd.DataFrame, n: int, email: bool, to: str
) -> Path:
    out = OUT / "prior_opposed_resting_limit"
    charts_dir = out / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)
    trades = _load_campaign_trades(PO_FILLS)[-n:]
    groups = _load_v2b_fill_groups(PO_FILLS)
    rth = raw[_rth_mask(raw["ts"])].copy()

    manifest = []
    paths: List[Path] = []
    for i, trade in enumerate(trades, start=1):
        session = trade.entry_ts.strftime("%Y-%m-%d")
        day = rth[rth["session"] == session].copy()
        if day.empty:
            continue
        day_p75 = p75_df[p75_df["session"] == session]
        # join ST from p75 frame when available
        if not day_p75.empty:
            day = day_p75.copy()
        p75 = _pick_p75_row(p75_df, day, before=trade.entry_ts)
        fig, (ax, vol_ax) = plt.subplots(
            2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04}
        )
        d = day.set_index("ts")
        plot_candles(ax, d, width_days=(1 / (24 * 60)) * 0.72)
        if "st" in day.columns:
            ax.step(d.index, d["st"].where(d["st_dir"] == 1), where="post", color="#009c5b", lw=1.2, label="1m ST bull")
            ax.step(d.index, d["st"].where(d["st_dir"] == -1), where="post", color="#d62728", lw=1.2, label="1m ST bear")
        _add_or(ax, day)
        if p75 is not None:
            _shade_p75(ax, p75, day, label="1m P75")
        _draw_trade(ax, trade, groups.get(trade.trade_id))
        png = charts_dir / f"{i:03d}_{session}_{trade.side}_{trade.trade_id[-8:]}.png"
        _finish_axes(
            ax,
            vol_ax,
            day,
            f"MNQ prior-opposed RL S_1_1_3 — {session} {trade.side} net ${trade.net_usd:.0f}",
        )
        fig.savefig(png, dpi=135, bbox_inches="tight")
        plt.close(fig)
        paths.append(png)
        manifest.append(
            {
                "idx": i,
                "session": session,
                "side": trade.side,
                "net_usd": trade.net_usd,
                "chart": png.name,
                "p75_ts": str(p75["ts"]) if p75 is not None else "",
                "p75_lo": float(p75["low"]) if p75 is not None else "",
                "p75_hi": float(p75["high"]) if p75 is not None else "",
            }
        )
        if i % 10 == 0:
            print(f"  prior-opposed {i}/{len(trades)}", flush=True)

    pd.DataFrame(manifest).to_csv(out / "chart_manifest.csv", index=False)
    (out / "INDEX.md").write_text(
        "# MNQ prior-opposed resting-limit + 1m P75\n\n"
        f"- Source: `{PO_FILLS.relative_to(REPO)}`\n"
        f"- Charts: {len(paths)} most recent campaigns\n"
        "- Overlay: 1m SuperTrend + 15m OR + **1m P75 candle range** (front-month RTH)\n",
        encoding="utf-8",
    )
    if email and paths:
        _email_batches(
            paths,
            subject_prefix="potions charts: MNQ prior-opposed RL + 1m P75",
            body=(
                "MNQ v2b prior-opposed resting-limit (hour-complete / through 2026-11-14).\n"
                "40 most-recent campaigns. 1m candles + OR + 1m P75 range overlay.\n"
                f"Hub: {out}\n"
            ),
            to=to,
        )
    return out


def chart_st_pmc(raw: pd.DataFrame, p75_df: pd.DataFrame, n: int, email: bool, to: str) -> Path:
    out = OUT / "hourly_st_pmc_sl25_tp75"
    charts_dir = out / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)
    trades = _load_campaign_trades(ST_FILLS)[-n:]

    manifest = []
    paths: List[Path] = []
    for i, trade in enumerate(trades, start=1):
        session = trade.entry_ts.strftime("%Y-%m-%d")
        t0 = trade.entry_ts - pd.Timedelta(hours=3)
        t1 = max(trade.exit_ts + pd.Timedelta(hours=2), trade.entry_ts + pd.Timedelta(hours=4))
        win = raw[(raw["ts"] >= t0) & (raw["ts"] <= t1)].copy()
        if win.empty:
            win = raw[raw["session"] == session].copy()
        if win.empty:
            continue
        p75 = _pick_p75_row(p75_df, win, before=trade.entry_ts + pd.Timedelta(hours=1))
        h1 = (
            win.set_index("ts")
            .resample("1h", label="left", closed="left")
            .agg(
                open=("open", "first"),
                high=("high", "max"),
                low=("low", "min"),
                close=("close", "last"),
                volume=("volume", "sum"),
            )
            .dropna()
        )
        fig, (ax, vol_ax) = plt.subplots(
            2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04}
        )
        w = win.set_index("ts")
        plot_candles(ax, w, width_days=(1 / (24 * 60)) * 0.72)
        if len(h1) >= 3:
            st = compute_supertrend(h1.reset_index(), atr_len=14, multiplier=3.0)
            if "ts" in st.columns:
                st = st.set_index("ts")
            ax.step(
                st.index,
                st["supertrend"].where(st["supertrend_trend"] == 1),
                where="post",
                color="#009c5b",
                lw=1.5,
                label="1h ST bull",
            )
            ax.step(
                st.index,
                st["supertrend"].where(st["supertrend_trend"] == -1),
                where="post",
                color="#d62728",
                lw=1.5,
                label="1h ST bear",
            )
        if p75 is not None:
            _shade_p75(ax, p75, win, label="1m P75")
        _draw_trade(ax, trade)
        png = charts_dir / f"{i:03d}_{session}_{trade.side}_{trade.trade_id[-8:]}.png"
        _finish_axes(
            ax,
            vol_ax,
            win,
            f"MNQ hourly ST+PMC sl25/tp75 3R — {session} {trade.side} net ${trade.net_usd:.0f}",
        )
        fig.savefig(png, dpi=135, bbox_inches="tight")
        plt.close(fig)
        paths.append(png)
        manifest.append(
            {
                "idx": i,
                "session": session,
                "side": trade.side,
                "net_usd": trade.net_usd,
                "entry_ts": str(trade.entry_ts),
                "chart": png.name,
                "p75_ts": str(p75["ts"]) if p75 is not None else "",
                "p75_lo": float(p75["low"]) if p75 is not None else "",
                "p75_hi": float(p75["high"]) if p75 is not None else "",
            }
        )
        if i % 10 == 0:
            print(f"  st+pmc {i}/{len(trades)}", flush=True)

    pd.DataFrame(manifest).to_csv(out / "chart_manifest.csv", index=False)
    (out / "INDEX.md").write_text(
        "# MNQ hourly ST+PMC sl25/tp75 + 1m P75\n\n"
        f"- Source: `{ST_FILLS.relative_to(REPO)}`\n"
        f"- Charts: {len(paths)} most recent trades\n"
        "- 1m candles; 1h SuperTrend step; **1m P75** (most recent interacting clean range)\n",
        encoding="utf-8",
    )
    if email and paths:
        _email_batches(
            paths,
            subject_prefix="potions charts: MNQ ST+PMC sl25/tp75 + 1m P75",
            body=(
                "MNQ hourly ST+PMC `sl25_tp75_3r` (through 2026-11-14) — not v2b-gated.\n"
                "50 most-recent trades. 1m candles + 1h ST + 1m P75 range.\n"
                f"Hub: {out}\n"
            ),
            to=to,
        )
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    ap.add_argument("--po-n", type=int, default=40)
    ap.add_argument("--st-n", type=int, default=50)
    args = ap.parse_args(argv)
    OUT.mkdir(parents=True, exist_ok=True)
    try:
        print("loading front-month MNQ 1m …", flush=True)
        raw = _load_front_month_raw()
        po_trades = _load_campaign_trades(PO_FILLS)[-args.po_n :]
        st_trades = _load_campaign_trades(ST_FILLS)[-args.st_n :]
        sessions = sorted(
            {t.entry_ts.strftime("%Y-%m-%d") for t in po_trades + st_trades}
        )
        print(f"building RTH 1m P75 ({len(sessions)} trade sessions + warmup) …", flush=True)
        p75_df = _build_rth_p75(raw, sessions, warmup_days=80)
        n_trig = int(p75_df["p75_trigger"].sum())
        print(f"  p75 triggers in frame: {n_trig}", flush=True)

        print("prior-opposed charts …", flush=True)
        po = chart_prior_opposed(raw, p75_df, args.po_n, args.email, args.to)
        print("st+pmc charts …", flush=True)
        st = chart_st_pmc(raw, p75_df, args.st_n, args.email, args.to)

        po_man = pd.read_csv(po / "chart_manifest.csv")
        st_man = pd.read_csv(st / "chart_manifest.csv")
        body = (
            "MNQ chart packs with 1m P75 overlays (not zipped).\n\n"
            f"1) Prior-opposed resting-limit: {po}/charts "
            f"({len(po_man)} charts; P75 on {int(po_man['p75_ts'].astype(str).str.len().gt(0).sum())})\n"
            f"2) Hourly ST+PMC sl25/tp75: {st}/charts "
            f"({len(st_man)} charts; P75 on {int(st_man['p75_ts'].astype(str).str.len().gt(0).sum())})\n\n"
            "Performance reminder — MNQ prior-opposed hour-complete resting-limit S_1_1_3:\n"
            "- Banked promote tape: $128,360 / -$6,960 stress / N/S 18.44 "
            "(428 campaigns; hub mnq_v2b_prior_opposed_stpmc_resting_limit)\n"
            "- Through 2026-11-14 refresh (charted fills): $127,152.50 / -$13,550.50 / N/S 9.38 "
            "(493 campaigns)\n"
            "- Sizing: sleeve is fixed S_1_1_3 (1/1/3). All-days v2b sizing sweep favoured "
            "runner-heavy 1/1/3 (MNQ Net/Stress ~6.02) — that is plain v2b, not a separate "
            "prior-opposed size grid. No dedicated prior-opposed size-up sweep beyond S_1_1_3.\n"
        )
        (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
        if args.email:
            send_email(subject="potions: MNQ P75-overlay chart packs complete", body=body, to=args.to)
        print(body, flush=True)
        return 0
    except Exception:
        err = traceback.format_exc()
        (OUT / "FAILED.txt").write_text(err, encoding="utf-8")
        print(err, flush=True)
        if args.email:
            try:
                send_email(subject="potions: MNQ P75 overlay charts FAILED", body=err[-4000:], to=args.to)
            except Exception:
                pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
