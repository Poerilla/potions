"""USDJPY Asia-range session charts for campaigns with hourly P75 candles.

1m candles from Asia 19:00 through London 11:59, Asia range, hourly P75
candle shading, and campaign trade markers.

  python -m live.usdjpy_asia_range_p75_session_charts --email
"""

from __future__ import annotations

import argparse
from datetime import timedelta
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .build_nq_1m_10am_open_sample_charts import plot_candles
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .usdjpy_asia_range_p75_candle_filter import HOURLY, MINUTE, NY, _load_bars

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "usdjpy_asia_range_p75_candle_filter"
CHARTS = HUB / "charts"
PNG_MAX = 8
CAMPAIGNS = HUB / "unfiltered_campaigns.csv"
UNITS = (
    REPO
    / "live/state/fx_v2b_asia_range_london_usdjpy_sizing/states"
    / "usdjpy_v2b_asia_range_london_S_3_1_3/unit_trades.csv"
)


def _hourly_ohlc() -> pd.DataFrame:
    flags = _load_bars(HOURLY, 60)
    raw = pd.read_csv(HOURLY, usecols=["ts_event", "open", "high", "low", "close"])
    raw["ts"] = pd.to_datetime(raw["ts_event"], utc=True)
    raw = raw.sort_values("ts").drop_duplicates("ts", keep="last")
    merged = flags.merge(raw[["ts", "open"]], on="ts", how="left")
    merged["ts_ny"] = merged["ts"].dt.tz_convert(NY)
    merged["complete_ny"] = merged["ts_ny"] + pd.Timedelta(hours=1)
    return merged


def _load_minute_windows(sessions: Sequence[pd.Timestamp]) -> pd.DataFrame:
    need = set()
    for session in sessions:
        day = pd.Timestamp(session).date()
        need.add(day)
        need.add(day - timedelta(days=1))
    chunks = []
    for chunk in pd.read_csv(
        MINUTE,
        usecols=["ts_event", "open", "high", "low", "close", "volume"],
        chunksize=500000,
    ):
        ts = pd.to_datetime(chunk["ts_event"], utc=True).dt.tz_convert(NY)
        keep = ts.dt.date.isin(need)
        if not bool(keep.any()):
            continue
        part = chunk.loc[keep, ["open", "high", "low", "close", "volume"]].copy()
        part["ts"] = ts.loc[keep]
        chunks.append(part)
    if not chunks:
        return pd.DataFrame()
    frame = pd.concat(chunks, ignore_index=True)
    frame = frame.sort_values("ts").drop_duplicates("ts", keep="last")
    return frame.set_index("ts")


def _session_bounds(session: pd.Timestamp):
    day = pd.Timestamp(session).tz_localize(NY)
    asia_start = day - pd.Timedelta(hours=5)
    london_open = day + pd.Timedelta(hours=3)
    london_end = day + pd.Timedelta(hours=11, minutes=59)
    return asia_start, london_open, london_end


def _session_slice(bars: pd.DataFrame, session: pd.Timestamp) -> pd.DataFrame:
    asia_start, _, london_end = _session_bounds(session)
    return bars.loc[(bars.index >= asia_start) & (bars.index <= london_end)].copy()


def _asia_range(bars: pd.DataFrame, session: pd.Timestamp) -> Dict[str, float]:
    asia_start, london_open, _ = _session_bounds(session)
    asia = bars.loc[(bars.index >= asia_start) & (bars.index < london_open)]
    if asia.empty:
        return {"high": float("nan"), "low": float("nan")}
    return {"high": float(asia["high"].max()), "low": float(asia["low"].min())}


def plot_session(
    *,
    idx: int,
    camp: pd.Series,
    units: pd.DataFrame,
    bars: pd.DataFrame,
    hourly: pd.DataFrame,
    out: Path,
) -> Dict[str, object]:
    session = pd.Timestamp(camp["session"])
    window = _session_slice(bars, session)
    if window.empty:
        raise RuntimeError("no 1m bars for %s" % session.date())
    asia = _asia_range(window, session)
    session_key = pd.Timestamp(session).normalize()
    p75 = hourly[(hourly["session"].notna()) & (pd.to_datetime(hourly["session"]) == session_key) & (hourly["p75"])]
    trades = units[units["trade_id"] == camp["trade_id"]].copy()

    fig, (ax, vol_ax) = plt.subplots(
        2,
        1,
        figsize=(18, 8.5),
        sharex=True,
        gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04},
    )
    plot_candles(ax, window, width_days=(1 / (24 * 60)) * 0.72)
    asia_start, london_open, london_end = _session_bounds(session)
    ax.axvspan(asia_start, london_open, color="#cfe8ff", alpha=0.28, label="Asia range 19:00-03:00")
    ax.axvspan(london_open, london_end, color="#ffe8cc", alpha=0.22, label="London window to 11:59")
    if np.isfinite(asia["high"]):
        ax.axhline(asia["high"], color="#1a4b8c", linestyle="--", linewidth=1.15, label="Asia high %.3f" % asia["high"])
        ax.axhline(asia["low"], color="#1a4b8c", linestyle=":", linewidth=1.15, label="Asia low %.3f" % asia["low"])
        rng = asia["high"] - asia["low"]
        ax.axhline(
            asia["high"] + rng,
            color="#1e8449",
            linestyle=":",
            linewidth=0.9,
            alpha=0.8,
            label="Long +1R %.3f" % (asia["high"] + rng),
        )
        ax.axhline(
            asia["low"] - rng,
            color="#922b21",
            linestyle=":",
            linewidth=0.9,
            alpha=0.8,
            label="Short +1R %.3f" % (asia["low"] - rng),
        )
    labeled = False
    for rec in p75.itertuples(index=False):
        ax.axvspan(
            rec.ts_ny,
            rec.complete_ny,
            color="#f4d03f",
            alpha=0.38,
            label=None if labeled else "Hourly P75 candle",
        )
        ax.scatter([rec.ts_ny], [rec.high], marker="D", s=42, color="#b9770e", zorder=9)
        labeled = True
    if not trades.empty:
        trades["entry_ts"] = pd.to_datetime(trades["entry_ts"], utc=True).dt.tz_convert(NY)
        trades["exit_ts"] = pd.to_datetime(trades["exit_ts"], utc=True).dt.tz_convert(NY)
        side = str(trades["direction"].iloc[0])
        color = "#006dce" if side == "Long" else "#7b3fb2"
        entry_ts = trades["entry_ts"].min()
        entry_px = float(trades["entry_price"].iloc[0])
        ax.scatter(
            [entry_ts],
            [entry_px],
            marker="^" if side == "Long" else "v",
            s=115,
            color=color,
            zorder=11,
            label="%s entry" % side,
        )
        exit_labeled = False
        for rec in trades.itertuples(index=False):
            ax.scatter(
                [rec.exit_ts],
                [float(rec.exit_price)],
                marker="x",
                s=90,
                color=color,
                zorder=11,
                label=None if exit_labeled else "Unit exit",
            )
            ax.plot(
                [entry_ts, rec.exit_ts],
                [entry_px, float(rec.exit_price)],
                color=color,
                linewidth=1.2,
                alpha=0.55,
            )
            exit_labeled = True
        last = trades.sort_values("exit_ts").iloc[-1]
        ax.annotate(
            "%s $%.0f\n%s" % (side, float(camp["net_usd"]), str(last["exit_reason"])),
            xy=(entry_ts, entry_px),
            xytext=(8, 22 if side == "Long" else -28),
            textcoords="offset points",
            fontsize=8,
            weight="bold",
            arrowprops={"arrowstyle": "->", "color": color, "lw": 0.8},
        )
    ax.set_title(
        "USDJPY Asia-range %s  |  hourly P75 n=%d  |  campaign $%.0f"
        % (session.date().isoformat(), int(camp["hourly_p75_n"]), float(camp["net_usd"]))
    )
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    ax.legend(loc="lower right", fontsize=8)
    colors = np.where(window["close"] >= window["open"], "#168a5a", "#c43d3d")
    vol_ax.bar(window.index, window["volume"].fillna(0.0), width=0.00055, color=colors, alpha=0.45)
    vol_ax.xaxis.set_major_locator(mdates.MinuteLocator(byminute=[0, 30], tz=window.index.tz))
    vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=window.index.tz))
    for label in vol_ax.get_xticklabels():
        label.set_rotation(90)
        label.set_fontsize(7)
    fig.savefig(out, dpi=135, bbox_inches="tight")
    plt.close(fig)
    return {
        "idx": idx,
        "session": session.date().isoformat(),
        "hourly_p75_n": int(camp["hourly_p75_n"]),
        "direction": str(camp["direction"]),
        "net_usd": float(camp["net_usd"]),
        "chart": out.name,
        "trades": int(len(trades)),
    }


def _email_charts(pngs: Sequence[Path], body: str) -> None:
    batch: List[Path] = []
    batch_bytes = 0
    part = 1
    for png in pngs:
        size = png.stat().st_size
        if batch and (len(batch) >= PNG_MAX or batch_bytes + size > 18 * 1024 * 1024):
            send_email(
                subject="potions: USDJPY Asia-range hourly P75 charts %d" % part,
                body=body,
                attachments=[str(p) for p in batch],
            )
            part += 1
            batch = []
            batch_bytes = 0
        batch.append(png)
        batch_bytes += size
    if batch:
        send_email(
            subject="potions: USDJPY Asia-range hourly P75 charts %d" % part,
            body=body,
            attachments=[str(p) for p in batch],
        )


def run(email: bool = False) -> Dict[str, object]:
    CHARTS.mkdir(parents=True, exist_ok=True)
    rid = begin_run(
        run_class="other",
        variant_slug="usdjpy_asia_range_p75_session_charts",
        instrument="USDJPY",
        hub_path=str(HUB.relative_to(REPO)),
        notes="Asia-range session charts for campaigns with hourly P75 candles",
    )
    try:
        camps = pd.read_csv(CAMPAIGNS)
        camps["session"] = pd.to_datetime(camps["session"])
        keep = camps[camps["hourly_p75_n"] >= 1].sort_values("session").reset_index(drop=True)
        units = pd.read_csv(UNITS)
        print("hourly P75 flags", flush=True)
        hourly = _hourly_ohlc()
        matched = int(
            hourly.loc[hourly["p75"] & hourly["session"].notna(), "session"]
            .pipe(pd.to_datetime)
            .dt.normalize()
            .isin(keep["session"].dt.normalize())
            .sum()
        )
        print("hourly P75 bars on charted sessions: %d" % matched, flush=True)
        print("loading 1m windows for %d sessions" % len(keep), flush=True)
        bars = _load_minute_windows(list(keep["session"]))
        rows = []
        pngs = []
        for i, camp in keep.iterrows():
            out = CHARTS / ("%03d_%s_asia_p75.png" % (i + 1, pd.Timestamp(camp["session"]).date().isoformat()))
            rec = plot_session(idx=i + 1, camp=camp, units=units, bars=bars, hourly=hourly, out=out)
            rows.append(rec)
            pngs.append(out)
            print("wrote %s" % out.name, flush=True)
        manifest = pd.DataFrame(rows)
        manifest.to_csv(HUB / "chart_manifest.csv", index=False)
        lines = [
            "USDJPY Asia-range hourly P75 session charts",
            "",
            "All unfiltered S_3_1_3 campaigns whose completed Asia window contained at least one hourly P75 candle.",
            "Charts show 1m candles, Asia range, +1R measured-move levels, hourly P75 shading, and the campaign trade.",
            "Hub: %s" % HUB,
            "",
            "N=%d  wins=%d  net=$%.0f" % (len(rows), int((keep["net_usd"] > 0).sum()), float(keep["net_usd"].sum())),
            "",
        ]
        for rec in rows:
            lines.append(
                "%02d  %s  %s  P75=%d  $%.0f  %s"
                % (rec["idx"], rec["session"], rec["direction"], rec["hourly_p75_n"], rec["net_usd"], rec["chart"])
            )
        body = "\n".join(lines) + "\n"
        (HUB / "CHARTS.md").write_text(body, encoding="utf-8")
        (HUB / "CHARTS_EMAIL.txt").write_text(body, encoding="utf-8")
        complete_run(rid, trades=len(rows), notes="charted %d hourly-P75 Asia sessions" % len(rows))
        if email:
            _email_charts(pngs, body)
        return {"n": len(rows), "charts": [str(p) for p in pngs]}
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        if email:
            send_email(
                subject="potions: USDJPY Asia-range hourly P75 charts crashed",
                body="Hub: %s\n%s" % (HUB, exc),
            )
        raise


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    run(email=args.email)


if __name__ == "__main__":
    main()
