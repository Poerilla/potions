"""Sample charts for XAUUSD hourly-P75 RSI reclaim M1 entries.

Each PNG shows the causal P75 parent range, M1 RSI(14) with 30/70 reclaim
levels, the reclaim close, market fill, exit, and the R0 stop/target.

  python -m live.mtf_rsi_reclaim_sample_charts --email --n 40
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
from .hp_catalog.compute import rsi
from .mtf_ema_pullback_sample_charts import _axis_format, _range_from_r0, _ts
from .mtf_entry.cache import load_m1_csv
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "mtf_entry_research"
SID = "xauusd_h1p75_E1_R0_rsi_reclaim"
OPPS = HUB / "opps" / ("%s.csv" % SID)
UNIT_FILLS = HUB / "audits" / SID / SID / "unit_fills.csv"
M1_PATH = REPO / "fx" / "xauusd_1m.csv"
DEFAULT_OUT = HUB / "rsi_reclaim_sample_charts"
NY = "America/New_York"
DEFAULT_N = 40
DEFAULT_SEED = 20261222
POINT_VALUE = 100.0
RSI_N = 14
RSI_LONG = 30.0
RSI_SHORT = 70.0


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
            submits[opp_id] = {
                "submit_ts": _ts(rec.ts),
                "submit_px": float(rec.price) if pd.notna(rec.price) else np.nan,
            }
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
            side = str(
                arm.get("side")
                or ("long" if str(getattr(unit, "direction", "")).lower().startswith("l") else "short")
            )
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
    trades["year"] = trades["entry_ts"].dt.year
    return trades


def sample_trades(trades: pd.DataFrame, n: int, seed: int) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    half = n // 4
    quotas = [
        ("long", True, half),
        ("short", True, half),
        ("long", False, half),
        ("short", False, n - 3 * half),
    ]
    picked: List[int] = []
    for side, win, k in quotas:
        pool = trades[(trades["side"] == side) & (trades["win"] == win)]
        if pool.empty or k <= 0:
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
    return trades.loc[sorted(set(picked))].sort_values("entry_ts").reset_index(drop=True).head(n)


def add_rsi(m1: pd.DataFrame) -> pd.DataFrame:
    out = m1.copy()
    out["rsi14"] = rsi(out["close"], RSI_N)
    return out


def _display_frame(m1: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> Tuple[pd.DataFrame, int]:
    window = m1.loc[start:end].copy()
    n = len(window)
    cols = ["open", "high", "low", "close", "volume", "rsi14"]
    if n <= 1080:
        return window[cols], 1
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
            "rsi14": grouped["rsi14"].last(),
        }
    ).dropna(subset=["open", "high", "low", "close"])
    return out, minutes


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

    fig, (ax, rsi_ax, vol_ax) = plt.subplots(
        3,
        1,
        figsize=(18, 8.5),
        sharex=True,
        gridspec_kw={"height_ratios": [4, 1.15, 1], "hspace": 0.04},
    )
    width_days = (minutes / (24.0 * 60.0)) * 0.72
    plot_fx_candles(ax, df, width_days=width_days)

    rng_lo = float(rec["rng_lo"])
    rng_hi = float(rec["rng_hi"])
    ax.axhspan(rng_lo, rng_hi, color="#f4c430", alpha=0.16, label="P75 range", zorder=1)
    ax.axhline(rng_hi, color="#b45309", linewidth=1.0, alpha=0.85, label="P75 high", zorder=2)
    ax.axhline(rng_lo, color="#7c3aed", linewidth=1.0, alpha=0.85, label="P75 low", zorder=2)
    ax.axhline(float(rec["stop"]), color="#c43d3d", linewidth=1.15, linestyle="--", label="SL", zorder=5)
    ax.axhline(float(rec["target"]), color="#168a5a", linewidth=1.15, linestyle="--", label="TP", zorder=5)

    if pd.notna(rec["range_ts"]):
        ax.axvline(_ts(rec["range_ts"]), color="#b45309", linestyle=":", linewidth=0.9, alpha=0.7, label="P75 trigger")
        rsi_ax.axvline(_ts(rec["range_ts"]), color="#b45309", linestyle=":", linewidth=0.8, alpha=0.55)
    if pd.notna(rec["arm_ts"]):
        ax.axvline(_ts(rec["arm_ts"]), color="#0057b8", linestyle="--", linewidth=0.9, alpha=0.65, label="H1 breakout")
        rsi_ax.axvline(_ts(rec["arm_ts"]), color="#0057b8", linestyle="--", linewidth=0.8, alpha=0.5)

    is_long = rec["side"] == "long"
    color = "#006dce" if is_long else "#7b3fb2"
    signal_ts = rec["submit_ts"] if pd.notna(rec.get("submit_ts")) else None
    if signal_ts is not None and _ts(signal_ts) in m1.index:
        sig_px = float(m1.loc[_ts(signal_ts), "close"])
        ax.scatter([_ts(signal_ts)], [sig_px], marker="D", s=70, color=color, zorder=10, label="RSI reclaim close")
        rsi_px = m1.loc[_ts(signal_ts), "rsi14"]
        if pd.notna(rsi_px):
            rsi_ax.scatter([_ts(signal_ts)], [float(rsi_px)], marker="D", s=46, color=color, zorder=10, label="RSI reclaim")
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
        "XAUUSD hourly P75 + M1 RSI reclaim E1/R0 — %s %s $%.0f  %s  (%s candles)"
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
    y0, y1 = min(y_vals), max(y_vals)
    pad = max((y1 - y0) * 0.06, 0.4)
    ax.set_ylim(y0 - pad, y1 + pad)
    x0 = df.index[0] - pd.Timedelta(minutes=minutes)
    x1 = df.index[-1] + pd.Timedelta(minutes=minutes)
    ax.set_xlim(x0, x1)

    rsi_ax.plot(df.index, df["rsi14"], color="#1d4ed8", linewidth=1.15, label="RSI14")
    rsi_ax.axhline(RSI_LONG, color="#168a5a", linewidth=0.9, linestyle="--", alpha=0.85, label="RSI 30")
    rsi_ax.axhline(RSI_SHORT, color="#c43d3d", linewidth=0.9, linestyle="--", alpha=0.85, label="RSI 70")
    rsi_ax.axhline(50.0, color="#94a3b8", linewidth=0.7, linestyle=":", alpha=0.8)
    rsi_ax.set_ylim(0, 100)
    rsi_ax.set_ylabel("RSI14")
    rsi_ax.grid(True, color="#e2e2e2", linewidth=0.5, alpha=0.75)
    rsi_ax.legend(loc="upper left", fontsize=7, framealpha=0.9, ncol=3)

    if minutes > 1 and pd.notna(rec["entry_ts"]):
        inset_anchor = rec["submit_ts"] if pd.notna(rec.get("submit_ts")) else rec["entry_ts"]
        inset_start = _ts(inset_anchor) - pd.Timedelta(minutes=75)
        inset_end = _ts(rec["entry_ts"]) + pd.Timedelta(minutes=90)
        inset_df, _ = _display_frame(m1, inset_start, inset_end)
        if not inset_df.empty:
            inset = ax.inset_axes([0.015, 0.56, 0.30, 0.40])
            plot_fx_candles(inset, inset_df, width_days=(1.0 / (24.0 * 60.0)) * 0.72)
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
            inset.set_title("M1 RSI reclaim entry", fontsize=8)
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
        "# XAUUSD hourly P75 + M1 RSI reclaim sample charts",
        "",
        "Research only. Engine+PaperBroker fills from `xauusd_h1p75_E1_R0_rsi_reclaim`.",
        "",
        "Parent: hourly P75 both cap1. After the H1 break, wait for M1 RSI(14) to reclaim.",
        "Long: RSI crosses back above 30. Short: RSI crosses back below 70. Then market-enter.",
        "R0 keeps the original P75 stop and 1R target.",
        "Charts show P75 range, RSI14 with 30/70, H1 arm, reclaim close, fill, exit, SL and TP.",
        "",
        "This is the current completed Pass-1 MTF catalog leader. EMA400 lag is a later dedicated book, not this Pass-1 method.",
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
    m1 = add_rsi(load_m1_csv(M1_PATH))
    rows = []
    for i, rec in sample.iterrows():
        idx = i + 1
        tag = "win" if rec["win"] else "loss"
        fname = "%03d_%s_%s_%s.png" % (idx, tag, rec["side"], rec["trade_id"].replace(":", "").replace("+", ""))
        rec = rec.copy()
        rec["seq"] = idx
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
        "pattern_id": "rsi_reclaim",
        "rsi_n": RSI_N,
    }
    (out_dir / "SUMMARY.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    body = (
        "XAUUSD hourly P75 + M1 RSI reclaim sample charts\n\n"
        "Research only. Hub: %s\n"
        "This is the current completed Pass-1 MTF catalog leader, not the later EMA400 lag book.\n"
        "Book %d trades, net $%.0f. Sample %d charts (%d wins / %d losses), sample net $%.0f.\n"
        "Each chart shows the hourly P75 range, M1 RSI14 with 30/70 reclaim, H1 arm, reclaim close, fill, exit, SL and TP.\n"
        "Pass-1 remains unfinished; remaining catalog rows can still change this ranking.\n"
        % (
            out_dir,
            len(trades),
            float(trades["net_usd"].sum()),
            len(sample),
            int(sample["win"].sum()),
            int((~sample["win"]).sum()),
            float(sample["net_usd"].sum()),
        )
    )
    (out_dir / "EMAIL.txt").write_text(body, encoding="utf-8")
    if email:
        attachments = [out_dir / "INDEX.md", out_dir / "chart_manifest.csv"]
        attachments.extend(chart_dir / str(name) for name in manifest["chart"].tolist())
        send_email(
            subject="potions: XAUUSD RSI reclaim MTF sample charts",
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
        variant_slug="mtf_xauusd_rsi_reclaim_sample_charts",
        instrument="XAUUSD",
        hub_path=str(args.out),
        meta={"n": args.n, "seed": args.seed, "sid": SID, "rsi_n": RSI_N},
    )
    try:
        out = build(n=args.n, seed=args.seed, out_dir=Path(args.out), email=args.email)
        complete_run(rid, notes="rsi reclaim sample charts", trades=args.n)
        print("wrote", out)
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: RSI reclaim charts crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
