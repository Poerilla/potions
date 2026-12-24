"""Sample charts for XAUUSD hourly-P75 E1 EMA-pullback M1 entries.

Each PNG shows the causal P75 parent range, overlay M1 EMA150/EMA300, the
original EMA20/50 pullback fill, exit, and the R0 stop/target. Fills are
not recomputed.

  python -m live.mtf_ema_pullback_sample_charts --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .daily_p75_gbpusd_year_chart_pack import plot_fx_candles
from .hp_catalog.compute import ema
from .mtf_entry.cache import load_m1_csv
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "mtf_entry_research"
SID = "xauusd_h1p75_E1_R0_ema_pullback"
OPPS = HUB / "opps" / f"{SID}.csv"
UNIT_FILLS = HUB / "audits" / SID / SID / "unit_fills.csv"
M1_PATH = REPO / "fx" / "xauusd_1m.csv"
DEFAULT_OUT = HUB / "ema_pullback_sample_charts"
NY = "America/New_York"
DEFAULT_N = 30
DEFAULT_SEED = 20261222
POINT_VALUE = 100.0


def _ts(value) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        return ts.tz_localize(NY)
    return ts.tz_convert(NY)


def _range_from_r0(side: str, stop: float, target: float) -> Tuple[float, float]:
    width = abs(float(stop) - float(target)) / 2.0
    if side == "long":
        return float(stop), float(stop) + width
    return float(stop) - width, float(stop)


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
    trades["year"] = trades["entry_ts"].dt.year
    return trades


def sample_trades(trades: pd.DataFrame, n: int, seed: int) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    quotas = [
        ("long", True, 8),
        ("short", True, 7),
        ("long", False, 8),
        ("short", False, 7),
    ]
    picked: List[int] = []
    for side, win, k in quotas:
        pool = trades[(trades["side"] == side) & (trades["win"] == win)]
        if pool.empty:
            continue
        years = sorted(pool["year"].unique())
        take = min(k, len(pool))
        chosen: List[int] = []
        if len(years) >= take:
            year_pick = list(rng.choice(years, size=take, replace=False))
            for year in year_pick:
                year_pool = pool[pool["year"] == year]
                chosen.append(int(rng.choice(year_pool.index.to_numpy())))
        else:
            chosen = [int(i) for i in rng.choice(pool.index.to_numpy(), size=take, replace=False)]
        picked.extend(chosen)
    if len(picked) < n:
        remain = trades.index.difference(picked)
        extra = min(n - len(picked), len(remain))
        if extra:
            picked.extend(int(i) for i in rng.choice(remain.to_numpy(), size=extra, replace=False))
    sample = trades.loc[sorted(set(picked))].sort_values("entry_ts").reset_index(drop=True)
    return sample.head(n)


def _display_frame(m1: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> Tuple[pd.DataFrame, int]:
    window = m1.loc[start:end].copy()
    n = len(window)
    if n <= 1080:
        window["ema150"] = m1["ema150"].reindex(window.index)
        window["ema300"] = m1["ema300"].reindex(window.index)
        return window, 1
    rule = "5min" if n <= 4200 else "15min"
    minutes = 5 if rule == "5min" else 15
    grouped = window.resample(rule, label="left", closed="left")
    out = pd.DataFrame(
        {
            "open": grouped["open"].first(),
            "high": grouped["high"].max(),
            "low": grouped["low"].min(),
            "close": grouped["close"].last(),
            "volume": grouped["volume"].sum(),
            "ema150": grouped["ema150"].last(),
            "ema300": grouped["ema300"].last(),
        }
    ).dropna(subset=["open", "high", "low", "close"])
    return out, minutes


def _axis_format(vol_ax, df: pd.DataFrame) -> None:
    span = df.index[-1] - df.index[0]
    tz = df.index.tz
    if span <= pd.Timedelta(hours=18):
        vol_ax.xaxis.set_major_locator(mdates.MinuteLocator(byminute=[0, 30], tz=tz))
        vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=tz))
    elif span <= pd.Timedelta(days=3):
        vol_ax.xaxis.set_major_locator(mdates.HourLocator(interval=2, tz=tz))
        vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d %H:%M", tz=tz))
    else:
        vol_ax.xaxis.set_major_locator(mdates.DayLocator(tz=tz))
        vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %d", tz=tz))
    for label in vol_ax.get_xticklabels():
        label.set_rotation(90)
        label.set_fontsize(7)


def plot_trade(m1: pd.DataFrame, rec: pd.Series, out_png: Path) -> Dict:
    pad_before = pd.Timedelta(hours=2)
    pad_after = pd.Timedelta(minutes=45)
    range_ts = rec["range_ts"] if pd.notna(rec["range_ts"]) else rec["arm_ts"]
    start = min(_ts(range_ts), _ts(rec["arm_ts"]), _ts(rec["entry_ts"])) - pad_before
    end = _ts(rec["exit_ts"]) + pad_after
    start = max(start, m1.index[0])
    end = min(end, m1.index[-1])
    df, minutes = _display_frame(m1, start, end)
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
    ax.plot(df.index, df["ema150"], color="#d97706", linewidth=1.25, label="EMA150", zorder=6)
    ax.plot(df.index, df["ema300"], color="#2563eb", linewidth=1.25, label="EMA300", zorder=6)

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
        ax.axvline(_ts(rec["arm_ts"]), color="#0057b8", linestyle="--", linewidth=0.9, alpha=0.65, label="H1 breakout")

    is_long = rec["side"] == "long"
    color = "#006dce" if is_long else "#7b3fb2"
    if pd.notna(rec["submit_ts"]) and rec["submit_ts"] in m1.index:
        ax.scatter(
            [_ts(rec["submit_ts"])],
            [float(m1.loc[_ts(rec["submit_ts"]), "close"])],
            marker="D",
            s=70,
            color=color,
            zorder=10,
            label="EMA pullback",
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
        "XAUUSD hourly P75 + M1 EMA pullback E1/R0 — %s %s $%.0f  %s  (%s candles)"
        % (rec["trade_id"], rec["side"], float(rec["net_usd"]), rec["exit_reason"], tf),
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
    ax.legend(
        seen.values(),
        seen.keys(),
        loc="center left",
        bbox_to_anchor=(1.01, 0.5),
        fontsize=8,
        framealpha=0.94,
    )
    y0 = min(float(df["low"].min()), rng_lo, float(rec["stop"]), float(rec["target"]), float(rec["entry_price"]), float(rec["exit_price"]))
    y1 = max(float(df["high"].max()), rng_hi, float(rec["stop"]), float(rec["target"]), float(rec["entry_price"]), float(rec["exit_price"]))
    pad = max((y1 - y0) * 0.06, 0.4)
    ax.set_ylim(y0 - pad, y1 + pad)
    left = df.index[0] - pd.Timedelta(minutes=minutes)
    right = df.index[-1] + pd.Timedelta(minutes=minutes)
    ax.set_xlim(left, right)

    if minutes > 1 and pd.notna(rec["entry_ts"]):
        inset_start = _ts(rec["submit_ts"] if pd.notna(rec["submit_ts"]) else rec["entry_ts"]) - pd.Timedelta(minutes=75)
        inset_end = _ts(rec["entry_ts"]) + pd.Timedelta(minutes=90)
        inset_df, _ = _display_frame(m1, inset_start, inset_end)
        if not inset_df.empty:
            inset = ax.inset_axes([0.015, 0.56, 0.30, 0.40])
            plot_fx_candles(inset, inset_df, width_days=(1.0 / (24.0 * 60.0)) * 0.72)
            inset.plot(inset_df.index, inset_df["ema150"], color="#d97706", linewidth=1.0)
            inset.plot(inset_df.index, inset_df["ema300"], color="#2563eb", linewidth=1.0)
            inset.axhline(float(rec["stop"]), color="#c43d3d", linewidth=0.8, linestyle="--")
            inset.axhline(float(rec["target"]), color="#168a5a", linewidth=0.8, linestyle="--")
            inset.axhspan(rng_lo, rng_hi, color="#f4c430", alpha=0.12)
            if pd.notna(rec["submit_ts"]) and _ts(rec["submit_ts"]) in m1.index:
                inset.scatter(
                    [_ts(rec["submit_ts"])],
                    [float(m1.loc[_ts(rec["submit_ts"]), "close"])],
                    marker="D",
                    s=28,
                    color=color,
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
            ipad = max((iy1 - iy0) * 0.12, 0.25)
            inset.set_ylim(iy0 - ipad, iy1 + ipad)
            inset.set_xlim(
                inset_df.index[0] - pd.Timedelta(minutes=1),
                inset_df.index[-1] + pd.Timedelta(minutes=1),
            )
            inset.set_title("M1 entry", fontsize=8)
            inset.tick_params(labelsize=6)
            inset.grid(True, color="#e2e2e2", linewidth=0.4, alpha=0.7)
            inset.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=inset_df.index.tz))

    colors = np.where(df["close"] >= df["open"], "#168a5a", "#c43d3d")
    vol_ax.bar(df.index, df["volume"], color=colors, alpha=0.45, width=width_days)
    vol_ax.set_ylabel("Vol")
    vol_ax.grid(True, axis="y", color="#e6e6e6", linewidth=0.5)
    _axis_format(vol_ax, df)

    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=135, bbox_inches="tight")
    plt.close(fig)
    return {"tf_minutes": minutes, "bars": int(len(df)), "start": str(df.index[0]), "end": str(df.index[-1])}


def write_index(out_dir: Path, sample: pd.DataFrame, manifest: pd.DataFrame, book: pd.DataFrame) -> None:
    lines = [
        "# XAUUSD hourly P75 + M1 EMA pullback sample charts",
        "",
        "Research only. Engine+PaperBroker fills from `xauusd_h1p75_E1_R0_ema_pullback`.",
        "",
        "Parent: hourly P75 both cap1. Fills remain the original M1 EMA20/EMA50 pullback book.",
        "Chart overlay only: EMA150 and EMA300. No backtest rerun.",
        "R0 keeps the original P75 stop and 1R target.",
        "",
        "Book: %d trades, net $%.0f. Sample: %d charts."
        % (len(book), float(book["net_usd"].sum()), len(sample)),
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


def build(n: int = DEFAULT_N, seed: int = DEFAULT_SEED, out_dir: Path = DEFAULT_OUT, email: bool = False) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    chart_dir = out_dir / "charts"
    chart_dir.mkdir(parents=True, exist_ok=True)
    trades = load_trades()
    sample = sample_trades(trades, n=n, seed=seed)
    m1 = load_m1_csv(M1_PATH)
    m1["ema150"] = ema(m1["close"], 150)
    m1["ema300"] = ema(m1["close"], 300)
    rows = []
    for i, rec in sample.iterrows():
        idx = i + 1
        tag = "win" if rec["win"] else "loss"
        fname = "%03d_%s_%s_%s.png" % (idx, tag, rec["side"], rec["trade_id"].replace(":", "").replace("+", ""))
        meta = plot_trade(m1, rec, chart_dir / fname)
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
        print("chart", fname, flush=True)
    manifest = pd.DataFrame(rows)
    manifest.to_csv(out_dir / "chart_manifest.csv", index=False)
    write_index(out_dir, sample, manifest, trades)
    summary = {
        "n_book": int(len(trades)),
        "n_sample": int(len(sample)),
        "sample_net_usd": float(sample["net_usd"].sum()),
        "wins": int(sample["win"].sum()),
        "losses": int((~sample["win"]).sum()),
        "hub": str(out_dir),
    }
    (out_dir / "SUMMARY.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    body = (
        "XAUUSD hourly P75 + M1 EMA pullback sample charts\n\n"
        "Research only. Hub: %s\n"
        "Book %d trades. Sample %d charts (%d wins / %d losses), sample net $%.0f.\n"
        "Each chart overlays M1 EMA150/EMA300 on the original EMA20/50 pullback fills, with the hourly P75 range, entry/exit, SL and TP. No backtest rerun.\n"
        % (out_dir, len(trades), len(sample), int(sample["win"].sum()), int((~sample["win"]).sum()), float(sample["net_usd"].sum()))
    )
    (out_dir / "EMAIL.txt").write_text(body, encoding="utf-8")
    if email:
        attachments = [chart_dir / manifest.iloc[i]["chart"] for i in range(min(4, len(manifest)))]
        send_email(
            subject="potions: XAUUSD EMA pullback sample charts",
            body=body,
            attachments=attachments,
        )
    return out_dir


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--n", type=int, default=DEFAULT_N)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    rid = begin_run(
        run_class="other",
        variant_slug="mtf_xauusd_ema_pullback_sample_charts",
        instrument="XAUUSD",
        hub_path=str(args.out),
        meta={"n": args.n, "seed": args.seed, "sid": SID},
    )
    try:
        out = build(n=args.n, seed=args.seed, out_dir=Path(args.out), email=args.email)
        complete_run(rid, notes="ema pullback sample charts", trades=args.n)
        print("wrote", out)
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: EMA pullback charts crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
