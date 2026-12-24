"""Chart every EMA300-lag loser for completed futures books.

Each PNG shows the causal hourly P75 range, M1 EMA300, H1 arm, lag signal,
next-bar market fill, exit, and R0 stop/target. Fills are not recomputed.

  python -m live.mtf_ema300_lag_futures_loser_charts --symbols NQ MNQ ES --email
"""

from __future__ import annotations

import argparse
import json
import traceback
import zipfile
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .daily_p75_gbpusd_year_chart_pack import plot_fx_candles
from .hp_catalog.compute import ema
from .mtf_ema300_lag_futures import FEE, HUB as PARENT_HUB, load_futures_m1
from .mtf_ema_pullback_sample_charts import _axis_format, _range_from_r0, _ts
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
OUT_ROOT = PARENT_HUB / "loser_charts"
NY = "America/New_York"
ZIP_MAX = int(7.5 * 1024 * 1024)
# Resend counts base64 payload; keep raw zip bytes well under 40MB.
EMAIL_MAX = int(22 * 1024 * 1024)
DEFAULT_SYMBOLS = ["NQ", "MNQ", "ES"]


def load_trades(symbol: str) -> pd.DataFrame:
    sid = "%s_h1p75_E1_R0_ema300_lag" % symbol.lower()
    opps = pd.read_csv(PARENT_HUB / "opps" / ("%s.csv" % sid))
    units = pd.read_csv(PARENT_HUB / "audits" / sid / sid / "unit_fills.csv")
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
            net = float(unit.usd) - FEE if unit is not None else np.nan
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


def _display_frame(m1: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> Tuple[pd.DataFrame, int]:
    window = m1.loc[start:end].copy()
    n = len(window)
    if n <= 1080:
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
            "ema300": grouped["ema300"].last(),
        }
    ).dropna(subset=["open", "high", "low", "close"])
    return out, minutes


def plot_trade(m1: pd.DataFrame, rec: pd.Series, out_png: Path, symbol: str) -> Dict:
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
    signal_ts = rec["submit_ts"] if pd.notna(rec.get("submit_ts")) else None
    if signal_ts is not None and _ts(signal_ts) in m1.index:
        ax.scatter(
            [_ts(signal_ts)],
            [float(m1.loc[_ts(signal_ts), "close"])],
            marker="D",
            s=70,
            color=color,
            zorder=10,
            label="EMA300 lag close",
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
    ax.annotate(
        "%d LOSS $%.0f\n%s" % (int(rec["seq"]), float(rec["net_usd"]), rec["exit_reason"]),
        xy=(_ts(rec["entry_ts"]), float(rec["entry_price"])),
        xytext=(8, 22 if is_long else -28),
        textcoords="offset points",
        fontsize=8,
        weight="bold",
        color=color,
        arrowprops={"arrowstyle": "->", "color": color, "lw": 0.8},
        zorder=13,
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
    ax.set_xlim(df.index[0] - pd.Timedelta(minutes=minutes), df.index[-1] + pd.Timedelta(minutes=minutes))

    if minutes > 1:
        inset_anchor = rec["submit_ts"] if pd.notna(rec.get("submit_ts")) else rec["entry_ts"]
        inset_start = _ts(inset_anchor) - pd.Timedelta(minutes=75)
        inset_end = _ts(rec["entry_ts"]) + pd.Timedelta(minutes=90)
        inset_df, _ = _display_frame(m1, inset_start, inset_end)
        if not inset_df.empty:
            inset = ax.inset_axes([0.015, 0.56, 0.30, 0.40])
            plot_fx_candles(inset, inset_df, width_days=(1.0 / (24.0 * 60.0)) * 0.72)
            inset.plot(inset_df.index, inset_df["ema300"], color="#2563eb", linewidth=1.0)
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
            iy0 = min(float(inset_df["low"].min()), float(rec["entry_price"]), rng_lo, float(rec["stop"]))
            iy1 = max(float(inset_df["high"].max()), float(rec["entry_price"]), rng_hi, float(rec["target"]))
            ipad = max((iy1 - iy0) * 0.12, 0.25)
            inset.set_ylim(iy0 - ipad, iy1 + ipad)
            inset.set_xlim(
                inset_df.index[0] - pd.Timedelta(minutes=1),
                inset_df.index[-1] + pd.Timedelta(minutes=1),
            )
            inset.set_title("M1 EMA300 lag entry", fontsize=8)
            inset.tick_params(labelsize=6)
            inset.grid(True, color="#e2e2e2", linewidth=0.4, alpha=0.7)
            inset.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=inset_df.index.tz))

    colors = np.where(df["close"] >= df["open"], "#168a5a", "#c43d3d")
    vol_ax.bar(df.index, df["volume"], color=colors, alpha=0.45, width=width_days)
    vol_ax.set_ylabel("Vol")
    vol_ax.grid(True, axis="y", color="#e6e6e6", linewidth=0.5)
    _axis_format(vol_ax, df)

    tf = "1m" if minutes == 1 else "%dm" % minutes
    ax.set_title(
        "%s hourly P75 + M1 EMA300 lag E1/R0 loser — %s %s $%.0f  %s  (%s candles)"
        % (symbol, rec["trade_id"], rec["side"], float(rec["net_usd"]), rec["exit_reason"], tf),
        fontsize=12,
        weight="bold",
    )
    ax.set_ylabel(symbol)
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    handles, labels = ax.get_legend_handles_labels()
    seen = {}
    for handle, lab in zip(handles, labels):
        if lab and lab not in seen:
            seen[lab] = handle
    ax.legend(seen.values(), seen.keys(), loc="upper left", fontsize=8)

    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=135, bbox_inches="tight")
    plt.close(fig)
    return {"tf_minutes": minutes, "bars": int(len(df)), "start": str(df.index[0]), "end": str(df.index[-1])}


def failure_mode(symbol: str, book: pd.DataFrame, losers: pd.DataFrame) -> Dict:
    holds = (losers["exit_ts"] - losers["entry_ts"]).dt.total_seconds() / 3600.0
    lag_h = []
    for rec in losers.itertuples(index=False):
        if pd.notna(rec.arm_ts) and pd.notna(rec.submit_ts):
            lag_h.append((_ts(rec.submit_ts) - _ts(rec.arm_ts)).total_seconds() / 3600.0)
    by_exit = losers.groupby("exit_reason")["net_usd"].agg(["count", "sum", "mean"])
    by_side = losers.groupby("side")["net_usd"].agg(["count", "sum", "mean"])
    book_side = book.groupby("side")["net_usd"].agg(["count", "sum", "mean"])
    stop_n = int((losers["exit_reason"] == "stop").sum())
    close_n = int((losers["exit_reason"] == "close").sum())
    n = max(len(losers), 1)
    mode = "full R0 stop after the EMA300 lag fill"
    if close_n > stop_n:
        mode = "new-range flatten before stop or 1R target"
    payload = {
        "symbol": symbol,
        "book_trades": int(len(book)),
        "book_net_usd": float(book["net_usd"].sum()),
        "losers": int(len(losers)),
        "loser_net_usd": float(losers["net_usd"].sum()),
        "stop_losers": stop_n,
        "close_losers": close_n,
        "stop_share": stop_n / n,
        "close_share": close_n / n,
        "long_losers": int((losers["side"] == "long").sum()),
        "short_losers": int((losers["side"] == "short").sum()),
        "loser_hold_h_median": float(holds.median()) if len(holds) else None,
        "lag_wait_h_median": float(np.median(lag_h)) if lag_h else None,
        "main_failure_mode": mode,
        "exit_table": by_exit.reset_index().to_dict(orient="records"),
        "loser_side_table": by_side.reset_index().to_dict(orient="records"),
        "book_side_table": book_side.reset_index().to_dict(orient="records"),
    }
    return payload


def write_index(out_dir: Path, symbol: str, losers: pd.DataFrame, manifest: pd.DataFrame, mode: Dict) -> None:
    lines = [
        "# %s hourly P75 + M1 EMA300 lag loser charts" % symbol,
        "",
        "Research only. Engine+PaperBroker fills from `%s_h1p75_E1_R0_ema300_lag`." % symbol.lower(),
        "",
        "Parent: hourly P75 both cap1. After the H1 break, wait for the first completed M1 close on the lag side of EMA300, then market-enter.",
        "R0 keeps the original P75 stop and 1R target. A new hourly P75 range flattens any open trade.",
        "Charts show P75 range, EMA300, H1 arm, lag close, fill, exit, SL and TP.",
        "",
        "Book: %d trades, net $%.0f. Losers charted: %d, loser net $%.0f."
        % (mode["book_trades"], mode["book_net_usd"], mode["losers"], mode["loser_net_usd"]),
        "",
        "## Main failure mode",
        "",
        "- Dominant loser exit: **%s** (%d / %d = %.0f%% stops, %d / %d = %.0f%% new-range flatten)."
        % (
            mode["main_failure_mode"],
            mode["stop_losers"],
            mode["losers"],
            100.0 * mode["stop_share"],
            mode["close_losers"],
            mode["losers"],
            100.0 * mode["close_share"],
        ),
        "- Long losers %d, short losers %d." % (mode["long_losers"], mode["short_losers"]),
        "- Median loser hold %.1f h. Median arm-to-lag wait %.1f h."
        % (mode["loser_hold_h_median"] or 0.0, mode["lag_wait_h_median"] or 0.0),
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


def zip_parts(out_dir: Path, symbol: str) -> List[Path]:
    chart_dir = out_dir / "charts"
    extras = [out_dir / name for name in ("INDEX.md", "chart_manifest.csv", "FAILURE_MODE.json", "EMAIL.txt") if (out_dir / name).exists()]
    charts = sorted(chart_dir.glob("*.png"))
    parts: List[Path] = []
    part_idx = 1
    current: List[Path] = list(extras)
    current_size = sum(p.stat().st_size for p in current)

    def _flush(files: List[Path], idx: int) -> Path:
        zip_path = out_dir / ("%s_ema300_lag_losers_part%02d.zip" % (symbol.lower(), idx))
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path in files:
                zf.write(path, arcname=str(path.relative_to(out_dir)))
        return zip_path

    for chart in charts:
        size = chart.stat().st_size
        if current and current_size + size > ZIP_MAX:
            parts.append(_flush(current, part_idx))
            part_idx += 1
            current = []
            current_size = 0
        current.append(chart)
        current_size += size
    if current:
        parts.append(_flush(current, part_idx))
    for path in parts:
        if path.stat().st_size > 8 * 1024 * 1024:
            raise RuntimeError("zip part exceeds 8 MiB: %s (%d)" % (path, path.stat().st_size))
    return parts


def email_body(symbol: str, mode: Dict, parts: Sequence[Path], out_dir: Path) -> str:
    book_sides = {row["side"]: row for row in mode["book_side_table"]}
    long_net = float(book_sides.get("long", {}).get("sum", 0.0))
    short_net = float(book_sides.get("short", {}).get("sum", 0.0))
    lines = [
        "%s EMA300 lag loser charts" % symbol,
        "",
        "Research only. Hub: %s" % out_dir,
        "Book: %s hourly P75 M1 EMA300 lag both cap1 S_0_1_0. Fee $1.50." % symbol,
        "Book %d trades, net $%.0f. Charted losers: %d, loser net $%.0f."
        % (mode["book_trades"], mode["book_net_usd"], mode["losers"], mode["loser_net_usd"]),
        "",
        "Main failure mode: %s." % mode["main_failure_mode"],
        "Stop losers %d / %d (%.0f%%). New-range flatten losers %d / %d (%.0f%%)."
        % (
            mode["stop_losers"],
            mode["losers"],
            100.0 * mode["stop_share"],
            mode["close_losers"],
            mode["losers"],
            100.0 * mode["close_share"],
        ),
        "Long losers %d, short losers %d. Both-sides long net $%.0f, short net $%.0f."
        % (mode["long_losers"], mode["short_losers"], long_net, short_net),
        "Median loser hold %.1f h. Median arm-to-lag wait %.1f h."
        % (mode["loser_hold_h_median"] or 0.0, mode["lag_wait_h_median"] or 0.0),
        "",
        "Each chart shows P75 range, EMA300, H1 arm, lag close, fill, exit, SL and TP.",
        "Zipped chart packs attached (%d files, each under 8 MiB):" % len(parts),
    ]
    for path in parts:
        lines.append("- %s (%.2f MiB)" % (path.name, path.stat().st_size / (1024 * 1024)))
    lines += ["", "Research only. No demo change."]
    return "\n".join(lines) + "\n"


def build_symbol(symbol: str, limit: int = 0, email: bool = False) -> Path:
    out_dir = OUT_ROOT / symbol.lower()
    chart_dir = out_dir / "charts"
    if chart_dir.exists():
        for old in chart_dir.glob("*.png"):
            old.unlink()
    chart_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("*_ema300_lag_losers_part*.zip"):
        old.unlink()
    print("load", symbol, flush=True)
    book = load_trades(symbol)
    losers = book[~book["win"]].copy().reset_index(drop=True)
    if limit and limit > 0:
        losers = losers.head(limit).copy()
    losers["seq"] = np.arange(1, len(losers) + 1)
    m1 = load_futures_m1(symbol)
    m1 = m1.copy()
    m1["ema300"] = ema(m1["close"], 300)
    rows = []
    for i, rec in losers.iterrows():
        idx = i + 1
        fname = "%03d_loss_%s_%s.png" % (
            idx,
            rec["side"],
            rec["trade_id"].replace(":", "").replace("+", ""),
        )
        rec = rec.copy()
        rec["seq"] = idx
        meta = plot_trade(m1, rec, chart_dir / fname, symbol)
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
        if idx == 1 or idx % 25 == 0 or idx == len(losers):
            print("chart", symbol, fname, flush=True)
    manifest = pd.DataFrame(rows)
    manifest.to_csv(out_dir / "chart_manifest.csv", index=False)
    mode = failure_mode(symbol, book, book[~book["win"]].copy())
    if limit and limit > 0:
        mode["charted_losers"] = int(len(losers))
    else:
        mode["charted_losers"] = int(len(losers))
    (out_dir / "FAILURE_MODE.json").write_text(json.dumps(mode, indent=2, default=str), encoding="utf-8")
    write_index(out_dir, symbol, losers, manifest, mode)
    parts = zip_parts(out_dir, symbol)
    body = email_body(symbol, mode, parts, out_dir)
    (out_dir / "EMAIL.txt").write_text(body, encoding="utf-8")
    if email:
        batches: List[List[Path]] = []
        current: List[Path] = []
        current_size = 0
        for path in parts:
            size = path.stat().st_size
            if current and current_size + size > EMAIL_MAX:
                batches.append(current)
                current = []
                current_size = 0
            current.append(path)
            current_size += size
        if current:
            batches.append(current)
        for i, batch in enumerate(batches, start=1):
            suffix = "" if len(batches) == 1 else " (%d/%d)" % (i, len(batches))
            batch_body = body
            if suffix:
                batch_body = body + "\nThis email carries zip parts: %s\n" % ", ".join(p.name for p in batch)
            send_email(
                subject="potions: %s EMA300 lag loser charts%s" % (symbol, suffix),
                body=batch_body,
                attachments=batch,
            )
            print("emailed", symbol, "batch", i, "of", len(batches), "parts", len(batch), flush=True)
    del m1
    return out_dir


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--symbols", nargs="+", default=DEFAULT_SYMBOLS)
    parser.add_argument("--limit", type=int, default=0, help="Chart only the first N losers (smoke).")
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    rid = begin_run(
        run_class="other",
        variant_slug="mtf_futures_ema300_lag_loser_charts",
        instrument=",".join(args.symbols),
        hub_path=str(OUT_ROOT),
        meta={"symbols": args.symbols, "limit": args.limit},
    )
    try:
        written = []
        for symbol in args.symbols:
            written.append(str(build_symbol(symbol.upper(), limit=args.limit, email=args.email)))
        complete_run(rid, notes="ema300 lag loser charts", trades=0)
        print("wrote", written)
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: futures EMA300 lag loser charts crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
