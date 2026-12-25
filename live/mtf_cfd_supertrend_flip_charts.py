"""All NAS100 daily-P75 SuperTrend-flip trade charts.

Each PNG shows the causal daily P75 range, completed H1 SuperTrend ATR20 x 3.0,
the M1 SuperTrend flip that filled the book, entry/exit, and the R0 stop/target.

  python -m live.mtf_cfd_supertrend_flip_charts --email
"""

from __future__ import annotations

import argparse
import json
import traceback
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .daily_p75_gbpusd_year_chart_pack import plot_fx_candles
from .hp_catalog.compute import supertrend
from .mtf_ema_pullback_sample_charts import _axis_format, _range_from_r0, _ts
from .mtf_entry.cache import load_m1_csv
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "mtf_entry_research" / "daily_p75" / "cfd" / "nas100"
SID = "nas100_d1p75_E1_R0_supertrend_flip"
OPPS = HUB / "opps" / f"{SID}.csv"
UNIT_FILLS = HUB / "audits" / SID / SID / "unit_fills.csv"
M1_PATH = REPO / "fx" / "nas100_1m.csv"
DEFAULT_OUT = HUB / "supertrend_flip_charts_h1"
NY = "America/New_York"
POINT_VALUE = 1.0
ST_N = 20
ST_MULT = 3.0
ST_TF = "H1"


def load_trades() -> pd.DataFrame:
    opps = pd.read_csv(OPPS)
    units = pd.read_csv(UNIT_FILLS)
    units["trade_id"] = units["trade_id"].astype(str)
    unit_map = units.set_index("trade_id")
    rows: List[Dict] = []
    current_range_ts: Dict[int, pd.Timestamp] = {}
    last_range_seq = None
    last_range_ts = None
    arms: Dict[str, Dict] = {}
    submits: Dict[str, Dict] = {}
    entries: Dict[str, Dict] = {}
    for rec in opps.itertuples(index=False):
        event = str(rec.event)
        if event == "new_range":
            seq = int(float(rec.range_seq))
            current_range_ts[seq] = _ts(rec.ts)
            last_range_seq = seq
            last_range_ts = current_range_ts[seq]
            continue
        opp_id = str(rec.opp_id) if pd.notna(rec.opp_id) else ""
        if event == "arm" and opp_id:
            seq = int(float(rec.range_seq)) if pd.notna(rec.range_seq) else last_range_seq
            arms[opp_id] = {
                "range_seq": seq,
                "side": str(rec.side),
                "arm_ts": _ts(rec.ts),
                "range_ts": current_range_ts.get(seq, last_range_ts),
                "stop": float(rec.stop),
                "target": float(rec.target),
            }
        elif event == "submit" and opp_id:
            submits[opp_id] = {"submit_ts": _ts(rec.ts), "submit_px": float(rec.price) if pd.notna(rec.price) else np.nan}
        elif event == "entry" and opp_id:
            entries[opp_id] = {
                "entry_ts": _ts(rec.ts),
                "entry_price": float(rec.price),
                "stop": float(rec.stop),
                "target": float(rec.target),
            }
        elif event == "exit" and opp_id and opp_id in entries:
            arm = arms.get(opp_id, {})
            submit = submits.get(opp_id, {})
            entry = entries[opp_id]
            unit = unit_map.loc[opp_id] if opp_id in unit_map.index else None
            side = str(arm.get("side") or ("long" if str(getattr(unit, "direction", "")).lower().startswith("l") else "short"))
            stop = float(entry["stop"])
            target = float(entry["target"])
            rng_lo, rng_hi = _range_from_r0(side, stop, target)
            net = float(unit.usd) if unit is not None else (
                (float(rec.price) - entry["entry_price"]) * POINT_VALUE
                if side == "long"
                else (entry["entry_price"] - float(rec.price)) * POINT_VALUE
            )
            rows.append(
                {
                    "trade_id": opp_id,
                    "range_seq": int(arm.get("range_seq") or 0),
                    "side": side,
                    "range_ts": arm.get("range_ts"),
                    "arm_ts": arm.get("arm_ts"),
                    "submit_ts": submit.get("submit_ts"),
                    "submit_px": submit.get("submit_px"),
                    "entry_ts": entry["entry_ts"],
                    "exit_ts": _ts(rec.ts),
                    "entry_price": float(entry["entry_price"]),
                    "exit_price": float(rec.price),
                    "exit_reason": str(rec.reason),
                    "stop": stop,
                    "target": target,
                    "rng_lo": rng_lo,
                    "rng_hi": rng_hi,
                    "net_usd": net,
                }
            )
    trades = pd.DataFrame(rows).sort_values("entry_ts").reset_index(drop=True)
    trades["seq"] = np.arange(1, len(trades) + 1)
    trades["win"] = trades["net_usd"] >= 0
    return trades


def build_h1_supertrend(m1: pd.DataFrame) -> pd.DataFrame:
    grouped = m1.resample("60min", label="left", closed="left")
    h1 = pd.DataFrame(
        {
            "open": grouped["open"].first(),
            "high": grouped["high"].max(),
            "low": grouped["low"].min(),
            "close": grouped["close"].last(),
            "volume": grouped["volume"].sum(),
        }
    ).dropna(subset=["open", "high", "low", "close"])
    st, direction = supertrend(h1["high"], h1["low"], h1["close"], ST_N, ST_MULT)
    h1["st"] = st
    h1["st_dir"] = direction
    h1["flip_long"] = (h1["st_dir"] > 0) & (h1["st_dir"].shift(1) < 0)
    h1["flip_short"] = (h1["st_dir"] < 0) & (h1["st_dir"].shift(1) > 0)
    # Left-labeled H1 is known only when the hour completes.
    h1["known_at"] = h1.index + pd.Timedelta(hours=1)
    return h1


def _display_frame(m1: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp, force_1m: bool = False) -> Tuple[pd.DataFrame, int]:
    window = m1.loc[start:end].copy()
    n = len(window)
    cols = ["open", "high", "low", "close", "volume"]
    if force_1m or n <= 1080:
        return window[cols], 1
    if n <= 4200:
        rule, minutes = "5min", 5
    elif n <= 20000:
        rule, minutes = "15min", 15
    elif n <= 80000:
        rule, minutes = "60min", 60
    else:
        rule, minutes = "240min", 240
    grouped = window.resample(rule, label="left", closed="left")
    out = pd.DataFrame(
        {
            "open": grouped["open"].first(),
            "high": grouped["high"].max(),
            "low": grouped["low"].min(),
            "close": grouped["close"].last(),
            "volume": grouped["volume"].sum(),
        }
    ).dropna(subset=["open", "high", "low", "close"])
    return out, minutes


def add_m1_supertrend(m1: pd.DataFrame) -> pd.DataFrame:
    out = m1.copy()
    st, direction = supertrend(out["high"], out["low"], out["close"], 10, 3.0)
    out["st"] = st
    out["st_dir"] = direction
    return out


def _h1_window(h1: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    known = h1["known_at"]
    in_win = h1.loc[(known >= start) & (known <= end)]
    before = h1.loc[known < start].tail(1)
    if before.empty:
        return in_win.copy()
    return pd.concat([before, in_win])


def _plot_supertrend(ax, h1: pd.DataFrame) -> None:
    if h1.empty:
        return
    idx = pd.DatetimeIndex(h1["known_at"])
    bull = pd.Series(h1["st"].where(h1["st_dir"] > 0).to_numpy(), index=idx)
    bear = pd.Series(h1["st"].where(h1["st_dir"] < 0).to_numpy(), index=idx)
    ax.step(bull.index, bull, where="post", color="#009c5b", linewidth=1.55, label="H1 SuperTrend bull", zorder=6)
    ax.step(bear.index, bear, where="post", color="#d62728", linewidth=1.55, label="H1 SuperTrend bear", zorder=6)


def plot_trade(m1: pd.DataFrame, h1: pd.DataFrame, rec: pd.Series, out_png: Path) -> Dict:
    pad_before = pd.Timedelta(hours=2)
    pad_after = pd.Timedelta(minutes=45)
    start_anchors = [_ts(rec["arm_ts"]), _ts(rec["entry_ts"])]
    if pd.notna(rec.get("submit_ts")):
        start_anchors.append(_ts(rec["submit_ts"]))
    start = min(start_anchors) - pad_before
    end = _ts(rec["exit_ts"]) + pad_after
    start = max(start, m1.index[0])
    end = min(end, m1.index[-1])
    hold = _ts(rec["exit_ts"]) - _ts(rec["entry_ts"])
    df, minutes = _display_frame(m1, start, end, force_1m=hold <= pd.Timedelta(hours=18))
    if df.empty:
        raise RuntimeError("empty chart window for %s" % rec["trade_id"])

    fig, (ax, vol_ax) = plt.subplots(
        2,
        1,
        figsize=(18, 8.5),
        sharex=True,
        gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04},
    )
    width_days = (minutes / (24.0 * 60.0)) * 0.72
    plot_fx_candles(ax, df, width_days=width_days)
    h1_win = _h1_window(h1, start, end)
    _plot_supertrend(ax, h1_win)

    rng_lo = float(rec["rng_lo"])
    rng_hi = float(rec["rng_hi"])
    ax.axhspan(rng_lo, rng_hi, color="#f4c430", alpha=0.16, label="P75 range", zorder=1)
    ax.axhline(rng_hi, color="#b45309", linewidth=1.0, alpha=0.85, label="P75 high", zorder=2)
    ax.axhline(rng_lo, color="#7c3aed", linewidth=1.0, alpha=0.85, label="P75 low", zorder=2)
    ax.axhline(float(rec["stop"]), color="#c43d3d", linewidth=1.15, linestyle="--", label="SL", zorder=5)
    ax.axhline(float(rec["target"]), color="#168a5a", linewidth=1.15, linestyle="--", label="TP", zorder=5)

    if pd.notna(rec["range_ts"]):
        ax.axvline(_ts(rec["range_ts"]), color="#b45309", linestyle=":", linewidth=0.9, alpha=0.7, label="P75 trigger")
    if pd.notna(rec["arm_ts"]):
        ax.axvline(_ts(rec["arm_ts"]), color="#0057b8", linestyle="--", linewidth=0.9, alpha=0.65, label="D1 breakout")

    is_long = rec["side"] == "long"
    color = "#006dce" if is_long else "#7b3fb2"
    signal_ts = rec["submit_ts"] if pd.notna(rec.get("submit_ts")) else None
    flip_col = "flip_long" if is_long else "flip_short"
    entry_ts = _ts(rec["entry_ts"])
    prior = h1[(h1[flip_col].fillna(False)) & (h1["known_at"] <= entry_ts)]
    flips = prior.tail(1)
    if signal_ts is not None and _ts(signal_ts) in m1.index:
        sig_px = float(m1.loc[_ts(signal_ts), "close"])
        ax.scatter([_ts(signal_ts)], [sig_px], marker="D", s=70, color=color, zorder=10, label="M1 SuperTrend flip")
        st_px = m1.loc[_ts(signal_ts), "st"] if "st" in m1.columns else np.nan
        if pd.notna(st_px):
            ax.scatter([_ts(signal_ts)], [float(st_px)], marker="_", s=180, color=color, zorder=10, label="Flip SuperTrend")
    if not flips.empty and start <= _ts(flips.iloc[0]["known_at"]) <= end:
        ax.scatter(
            list(flips["known_at"]),
            list(flips["close"]),
            marker="D",
            s=46,
            facecolors="none",
            edgecolors=color,
            linewidths=1.2,
            zorder=10,
            label="H1 SuperTrend flip",
        )
    ax.scatter(
        [_ts(rec["entry_ts"])],
        [float(rec["entry_price"])],
        marker="^" if is_long else "v",
        s=115,
        color=color,
        zorder=11,
        label="Entry",
    )
    ax.scatter(
        [_ts(rec["exit_ts"])],
        [float(rec["exit_price"])],
        marker="x",
        s=90,
        color=color,
        zorder=11,
        label="Exit",
    )
    ax.plot(
        [_ts(rec["entry_ts"]), _ts(rec["exit_ts"])],
        [float(rec["entry_price"]), float(rec["exit_price"])],
        color=color,
        linewidth=1.2,
        alpha=0.8,
        zorder=9,
    )
    tag = "WIN" if float(rec["net_usd"]) >= 0 else "LOSS"
    ax.annotate(
        "%d %s $%.0f\n%s" % (int(rec["seq"]), tag, float(rec["net_usd"]), rec["exit_reason"]),
        xy=(_ts(rec["entry_ts"]), float(rec["entry_price"])),
        xytext=(8, 22 if is_long else -28),
        textcoords="offset points",
        fontsize=8,
        weight="bold",
        color=color,
        arrowprops={"arrowstyle": "->", "color": color, "lw": 0.8},
        zorder=13,
    )

    tf = "1m" if minutes == 1 else "%dm" % minutes
    ax.set_title(
        "NAS100 daily P75 + H1 SuperTrend ATR20 flip — %s %s $%.0f  %s  (%s candles)"
        % (rec["trade_id"], rec["side"], float(rec["net_usd"]), rec["exit_reason"], tf),
        fontsize=12,
        weight="bold",
    )
    ax.set_ylabel("NAS100")
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    handles, labels = ax.get_legend_handles_labels()
    seen = {}
    for handle, lab in zip(handles, labels):
        if lab and lab not in seen:
            seen[lab] = handle
    ax.legend(seen.values(), seen.keys(), loc="upper left", fontsize=8, framealpha=0.94)
    y_vals = [
        float(df["low"].min()),
        float(df["high"].max()),
        rng_lo,
        rng_hi,
        float(rec["stop"]),
        float(rec["target"]),
        float(rec["entry_price"]),
        float(rec["exit_price"]),
    ]
    if not h1_win.empty and h1_win["st"].notna().any():
        y_vals.extend([float(h1_win["st"].min()), float(h1_win["st"].max())])
    y0, y1 = min(y_vals), max(y_vals)
    pad = max((y1 - y0) * 0.06, 0.4)
    ax.set_ylim(y0 - pad, y1 + pad)
    ax.set_xlim(df.index[0] - pd.Timedelta(minutes=minutes), df.index[-1] + pd.Timedelta(minutes=minutes))

    need_inset = minutes > 1
    if need_inset and pd.notna(rec["entry_ts"]):
        inset_anchor = rec["submit_ts"] if pd.notna(rec.get("submit_ts")) else rec["entry_ts"]
        inset_start = _ts(inset_anchor) - pd.Timedelta(minutes=75)
        inset_end = _ts(rec["entry_ts"]) + pd.Timedelta(minutes=90)
        if not flips.empty:
            flip_known = _ts(flips.iloc[0]["known_at"])
            if flip_known >= _ts(rec["entry_ts"]) - pd.Timedelta(hours=12):
                inset_start = min(inset_start, flip_known - pd.Timedelta(hours=1))
        inset_df, _ = _display_frame(m1, inset_start, inset_end, force_1m=True)
        inset_h1 = _h1_window(h1, inset_start, inset_end)
        if not inset_df.empty:
            inset = ax.inset_axes([0.68, 0.56, 0.30, 0.40])
            plot_fx_candles(inset, inset_df, width_days=(1.0 / (24.0 * 60.0)) * 0.72)
            _plot_supertrend(inset, inset_h1)
            inset.axhline(float(rec["stop"]), color="#c43d3d", linewidth=0.8, linestyle="--")
            inset.axhline(float(rec["target"]), color="#168a5a", linewidth=0.8, linestyle="--")
            inset.axhspan(rng_lo, rng_hi, color="#f4c430", alpha=0.12)
            if signal_ts is not None and _ts(signal_ts) in m1.index:
                inset.scatter(
                    [_ts(signal_ts)],
                    [float(m1.loc[_ts(signal_ts), "close"])],
                    marker="D",
                    s=28,
                    color=color,
                    zorder=10,
                )
            if not flips.empty and inset_start <= _ts(flips.iloc[0]["known_at"]) <= inset_end:
                inset.scatter(
                    list(flips["known_at"]),
                    list(flips["close"]),
                    marker="D",
                    s=28,
                    facecolors="none",
                    edgecolors=color,
                    linewidths=1.1,
                    zorder=10,
                )
            inset.scatter(
                [_ts(rec["entry_ts"])],
                [float(rec["entry_price"])],
                marker="^" if is_long else "v",
                s=42,
                color=color,
                zorder=11,
            )
            iy0 = min(float(inset_df["low"].min()), float(rec["entry_price"]))
            iy1 = max(float(inset_df["high"].max()), float(rec["entry_price"]))
            if not inset_h1.empty and inset_h1["st"].notna().any():
                iy0 = min(iy0, float(inset_h1["st"].min()))
                iy1 = max(iy1, float(inset_h1["st"].max()))
            ipad = max((iy1 - iy0) * 0.12, 0.25)
            inset.set_ylim(iy0 - ipad, iy1 + ipad)
            inset.set_xlim(
                inset_df.index[0] - pd.Timedelta(minutes=1),
                inset_df.index[-1] + pd.Timedelta(minutes=1),
            )
            inset.set_title("M1 SuperTrend flip", fontsize=8)
            inset.tick_params(labelsize=6)
            inset.grid(True, color="#e2e2e2", linewidth=0.4, alpha=0.7)
            inset.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=inset_df.index.tz))
            inset.legend().remove() if inset.get_legend() is not None else None

    colors = np.where(df["close"] >= df["open"], "#168a5a", "#c43d3d")
    vol_ax.bar(df.index, df["volume"], color=colors, alpha=0.45, width=width_days)
    vol_ax.set_ylabel("Vol")
    vol_ax.grid(True, axis="y", color="#e6e6e6", linewidth=0.5)
    if float(df["volume"].fillna(0).abs().sum()) == 0.0:
        vol_ax.set_ylabel("Vol (tape is 0)")
        vol_ax.set_ylim(0, 1)
    span = df.index[-1] - df.index[0]
    tz = df.index.tz
    if span > pd.Timedelta(days=45):
        vol_ax.xaxis.set_major_locator(mdates.WeekdayLocator(byweekday=mdates.MO, tz=tz))
        vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %d", tz=tz))
        for label in vol_ax.get_xticklabels():
            label.set_rotation(90)
            label.set_fontsize(7)
    elif span > pd.Timedelta(days=10):
        vol_ax.xaxis.set_major_locator(mdates.DayLocator(interval=2, tz=tz))
        vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %d", tz=tz))
        for label in vol_ax.get_xticklabels():
            label.set_rotation(90)
            label.set_fontsize(7)
    else:
        _axis_format(vol_ax, df)

    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=135, bbox_inches="tight")
    plt.close(fig)
    return {"tf_minutes": minutes, "bars": int(len(df)), "start": str(df.index[0]), "end": str(df.index[-1])}


def write_index(out_dir: Path, trades: pd.DataFrame, manifest: pd.DataFrame) -> None:
    lines = [
        "# NAS100 daily P75 + H1 SuperTrend flip trade charts",
        "",
        "Research only. Engine+PaperBroker fills from `nas100_d1p75_E1_R0_supertrend_flip`.",
        "",
        "Parent: daily P75 both cap1. The completed book entered on the M1 SuperTrend ATR10 x 3.0 flip.",
        "M1 SuperTrend ATR20/50/100 still hugged price, so these charts overlay completed H1 SuperTrend ATR20 x 3.0.",
        "R0 keeps the original P75 stop and 1R target.",
        "Charts show the P75 range, H1 SuperTrend, the M1 fill flip, exit, SL and TP.",
        "",
        "Book: %d trades, net $%.0f." % (len(trades), float(trades["net_usd"].sum())),
        "",
        "| idx | trade | side | exit | net | chart |",
        "|---:|---|---|---|---:|---|",
    ]
    for rec in manifest.itertuples(index=False):
        lines.append(
            "| %d | `%s` | %s | %s | %.0f | [%s](charts/%s) |"
            % (int(rec.idx), rec.trade_id, rec.side, rec.exit_reason, float(rec.net_usd), rec.chart, rec.chart)
        )
    (out_dir / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def build(out_dir: Path = DEFAULT_OUT, email: bool = False) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    chart_dir = out_dir / "charts"
    chart_dir.mkdir(parents=True, exist_ok=True)
    trades = load_trades()
    print("loading NAS100 M1 and H1 SuperTrend", flush=True)
    m1 = add_m1_supertrend(load_m1_csv(M1_PATH))
    h1 = build_h1_supertrend(m1)
    rows = []
    for i, rec in trades.iterrows():
        idx = i + 1
        tag = "win" if rec["win"] else "loss"
        fname = "%03d_%s_%s_%s.png" % (idx, tag, rec["side"], rec["trade_id"].replace(":", "").replace("+", ""))
        rec = rec.copy()
        rec["seq"] = idx
        meta = plot_trade(m1, h1, rec, chart_dir / fname)
        rows.append(
            {
                "idx": idx,
                "session": str(rec["entry_ts"]),
                "trade_id": rec["trade_id"],
                "side": rec["side"],
                "exit_reason": rec["exit_reason"],
                "trades": 1,
                "net_usd": float(rec["net_usd"]),
                "chart": fname,
                "tf_minutes": meta["tf_minutes"],
            }
        )
        print("chart", fname, "tf", meta["tf_minutes"], flush=True)
    manifest = pd.DataFrame(rows)
    manifest.to_csv(out_dir / "chart_manifest.csv", index=False)
    write_index(out_dir, trades, manifest)
    zip_path = out_dir / "nas100_supertrend_flip_charts.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in manifest["chart"].tolist():
            zf.write(chart_dir / str(name), arcname=str(name))
        zf.write(out_dir / "INDEX.md", arcname="INDEX.md")
        zf.write(out_dir / "chart_manifest.csv", arcname="chart_manifest.csv")
    summary = {
        "n_book": int(len(trades)),
        "net_usd": float(trades["net_usd"].sum()),
        "wins": int(trades["win"].sum()),
        "losses": int((~trades["win"]).sum()),
        "hub": str(out_dir),
        "st_n": ST_N,
        "st_mult": ST_MULT,
        "st_tf": ST_TF,
    }
    (out_dir / "SUMMARY.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    body = (
        "NAS100 daily P75 + H1 SuperTrend flip trade charts\n\n"
        "Research only. Hub: %s\n"
        "Book %d trades, net $%.0f (%d wins / %d losses).\n"
        "Each chart shows the daily P75 range, completed H1 SuperTrend ATR20 x 3.0, the M1 SuperTrend flip that filled the book, fill, exit, SL and TP.\n"
        "M1 SuperTrend ATR20/50/100 still hugged price. The chart overlay uses the longer H1 window so the line sits farther from price.\n"
        "The completed book itself entered on the M1 SuperTrend ATR10 flip. Long holds use coarser candles on the main panel and a 1-minute inset of the fill flip.\n"
        % (out_dir, len(trades), float(trades["net_usd"].sum()), int(trades["win"].sum()), int((~trades["win"]).sum()))
    )
    (out_dir / "EMAIL.txt").write_text(body, encoding="utf-8")
    if email:
        attachments = [chart_dir / str(name) for name in manifest["chart"].tolist()]
        attachments.append(zip_path)
        send_email(
            subject="potions: NAS100 daily P75 H1 SuperTrend flip trade charts",
            body=body,
            attachments=attachments,
        )
    return out_dir


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    rid = begin_run(
        run_class="other",
        variant_slug="mtf_nas100_daily_supertrend_flip_charts",
        instrument="NAS100",
        hub_path=str(args.out),
        meta={"sid": SID, "st_n": ST_N, "st_mult": ST_MULT, "st_tf": ST_TF},
    )
    try:
        out = build(out_dir=Path(args.out), email=args.email)
        complete_run(rid, notes="nas100 daily H1 SuperTrend flip charts", trades=17)
        print("wrote", out)
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: NAS100 SuperTrend flip charts crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
