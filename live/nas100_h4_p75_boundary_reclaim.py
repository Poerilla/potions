"""NAS100 4-hour P75 boundary-reclaim Engine replay and trade charts.

Research only. Parent is the banked NAS100 4-hour P75 grid. The charted
book is boundary_reclaim E1/R0. Minute E0 is the execution baseline.

  python -m live.nas100_h4_p75_boundary_reclaim --email
"""

from __future__ import annotations

import argparse
import json
import traceback
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .daily_p75_gbpusd_year_chart_pack import plot_fx_candles
from .mtf_cfd_boundary_reclaim_charts import _display_frame, _reclaim_level
from .mtf_ema_pullback_sample_charts import _axis_format, _range_from_r0, _ts
from .mtf_entry.cache import load_m1_csv
from .mtf_entry_research import _run_m1_config
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "nas100_h4_p75_boundary_reclaim"
M1_PATH = REPO / "fx" / "nas100_1m.csv"
NY = "America/New_York"
TICK = 0.25
FEE = 0.0
DSR_ID = "TRL-NAS100-H4P75-BOUNDARY-20261226"
E0_SID = "nas100_h4p75_E0_R0_original"
BR_SID = "nas100_h4p75_E1_R0_boundary_reclaim"


def _config(sid: str, pattern_id: str, entry_model: str) -> Dict:
    return {
        "parent": "h4_p75",
        "exec_timeframe": "1m",
        "pattern_id": pattern_id,
        "entry_model": entry_model,
        "risk_model": "R0",
        "sides": "both",
        "max_trades_per_range": 1,
        "qty": 1,
        "tick": TICK,
        "pattern_cache": "",
        "opportunity_log": str(HUB / "opps" / ("%s.csv" % sid)),
    }


def _payload(sid: str, pattern_id: str, entry_model: str) -> Dict:
    return {
        "symbol": "NAS100",
        "sid": sid,
        "state_root": str(HUB / "states" / sid),
        "m1": str(M1_PATH),
        "tick": TICK,
        "fee": FEE,
        "config": _config(sid, pattern_id, entry_model),
        "audit_root": str(HUB / "audits"),
    }


def load_trades(sid: str = BR_SID) -> pd.DataFrame:
    opps = pd.read_csv(HUB / "opps" / ("%s.csv" % sid))
    units = pd.read_csv(HUB / "audits" / sid / sid / "unit_fills.csv")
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
            side = str(arm.get("side") or "long")
            stop = float(entry["stop"])
            target = float(entry["target"])
            rng_lo, rng_hi = _range_from_r0(side, stop, target)
            if unit is not None:
                net = float(unit.usd)
            elif side == "long":
                net = float(rec.price) - float(entry["entry_price"])
            else:
                net = float(entry["entry_price"]) - float(rec.price)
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
    if trades.empty:
        return trades
    trades["seq"] = np.arange(1, len(trades) + 1)
    trades["win"] = trades["net_usd"] >= 0
    return trades


def plot_trade(m1: pd.DataFrame, rec: pd.Series, out_png: Path, title_prefix: str = "NAS100 4h P75 + M1 boundary reclaim E1/R0") -> Dict:
    start_anchors = [_ts(rec["arm_ts"]), _ts(rec["entry_ts"])]
    if pd.notna(rec.get("submit_ts")):
        start_anchors.append(_ts(rec["submit_ts"]))
    start = max(min(start_anchors) - pd.Timedelta(hours=2), m1.index[0])
    end = min(_ts(rec["exit_ts"]) + pd.Timedelta(minutes=45), m1.index[-1])
    df, minutes = _display_frame(m1, start, end)
    if df.empty:
        raise RuntimeError("empty chart window for %s" % rec["trade_id"])

    fig, (ax, vol_ax) = plt.subplots(2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04})
    width_days = (minutes / (24.0 * 60.0)) * 0.72
    plot_fx_candles(ax, df, width_days=width_days)

    rng_lo = float(rec["rng_lo"])
    rng_hi = float(rec["rng_hi"])
    level = _reclaim_level(rec)
    ax.axhspan(rng_lo, rng_hi, color="#f4c430", alpha=0.16, label="P75 range", zorder=1)
    ax.axhline(rng_hi, color="#b45309", linewidth=1.0, alpha=0.85, label="P75 high", zorder=2)
    ax.axhline(rng_lo, color="#7c3aed", linewidth=1.0, alpha=0.85, label="P75 low", zorder=2)
    ax.axhline(float(rec["stop"]), color="#c43d3d", linewidth=1.15, linestyle="--", label="SL", zorder=5)
    ax.axhline(float(rec["target"]), color="#168a5a", linewidth=1.15, linestyle="--", label="TP", zorder=5)
    if pd.notna(rec["range_ts"]):
        ax.axvline(_ts(rec["range_ts"]), color="#b45309", linestyle=":", linewidth=0.9, alpha=0.7, label="P75 trigger")
    if pd.notna(rec["arm_ts"]):
        ax.axvline(_ts(rec["arm_ts"]), color="#0057b8", linestyle="--", linewidth=0.9, alpha=0.65, label="H4 breakout")

    is_long = rec["side"] == "long"
    color = "#006dce" if is_long else "#7b3fb2"
    signal_ts = rec["submit_ts"] if pd.notna(rec.get("submit_ts")) else None
    if signal_ts is not None and _ts(signal_ts) in m1.index:
        ax.scatter([_ts(signal_ts)], [float(m1.loc[_ts(signal_ts), "close"])], marker="D", s=70, color=color, zorder=10, label="Boundary reclaim")
        ax.scatter([_ts(signal_ts)], [level], marker="_", s=180, color=color, zorder=10, label="Reclaimed boundary")
    ax.scatter([_ts(rec["entry_ts"])], [float(rec["entry_price"])], marker="^" if is_long else "v", s=115, color=color, zorder=11, label="Entry")
    ax.scatter([_ts(rec["exit_ts"])], [float(rec["exit_price"])], marker="x", s=90, color=color, zorder=11, label="Exit")
    ax.plot([_ts(rec["entry_ts"]), _ts(rec["exit_ts"])], [float(rec["entry_price"]), float(rec["exit_price"])], color=color, linewidth=1.2, alpha=0.8, zorder=9)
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
        "%s — %s %s $%.0f  %s  (%s candles)"
        % (title_prefix, rec["trade_id"], rec["side"], float(rec["net_usd"]), rec["exit_reason"], tf),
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
    y_vals = [float(df["low"].min()), float(df["high"].max()), rng_lo, rng_hi, float(rec["stop"]), float(rec["target"]), float(rec["entry_price"]), float(rec["exit_price"])]
    y0, y1 = min(y_vals), max(y_vals)
    pad = max((y1 - y0) * 0.06, 0.4)
    ax.set_ylim(y0 - pad, y1 + pad)
    ax.set_xlim(df.index[0] - pd.Timedelta(minutes=minutes), df.index[-1] + pd.Timedelta(minutes=minutes))

    if minutes > 1 and pd.notna(rec["entry_ts"]):
        inset_anchor = rec["submit_ts"] if pd.notna(rec.get("submit_ts")) else rec["entry_ts"]
        inset_df, _ = _display_frame(m1, _ts(inset_anchor) - pd.Timedelta(minutes=75), _ts(rec["entry_ts"]) + pd.Timedelta(minutes=90), force_1m=True)
        if not inset_df.empty:
            y_mid = 0.5 * (y0 + y1)
            inset_box = [0.68, 0.08, 0.30, 0.40] if float(rec["exit_price"]) >= y_mid else [0.68, 0.56, 0.30, 0.40]
            inset = ax.inset_axes(inset_box)
            plot_fx_candles(inset, inset_df, width_days=(1.0 / (24.0 * 60.0)) * 0.72)
            inset.axhline(level, color="#0057b8", linewidth=1.0)
            inset.axhline(float(rec["stop"]), color="#c43d3d", linewidth=0.8, linestyle="--")
            inset.axhline(float(rec["target"]), color="#168a5a", linewidth=0.8, linestyle="--")
            inset.axhspan(rng_lo, rng_hi, color="#f4c430", alpha=0.12)
            if signal_ts is not None and _ts(signal_ts) in m1.index:
                inset.scatter([_ts(signal_ts)], [float(m1.loc[_ts(signal_ts), "close"])], marker="D", s=28, color=color, zorder=10)
            inset.scatter([_ts(rec["entry_ts"])], [float(rec["entry_price"])], marker="^" if is_long else "v", s=42, color=color, zorder=11)
            iy0 = min(float(inset_df["low"].min()), float(rec["entry_price"]), level)
            iy1 = max(float(inset_df["high"].max()), float(rec["entry_price"]), level)
            ipad = max((iy1 - iy0) * 0.12, 0.25)
            inset.set_ylim(iy0 - ipad, iy1 + ipad)
            inset.set_xlim(inset_df.index[0] - pd.Timedelta(minutes=1), inset_df.index[-1] + pd.Timedelta(minutes=1))
            inset.set_title("M1 boundary reclaim", fontsize=8)
            inset.tick_params(labelsize=6)
            inset.grid(True, color="#e2e2e2", linewidth=0.4, alpha=0.7)
            inset.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=inset_df.index.tz))

    colors = np.where(df["close"] >= df["open"], "#168a5a", "#c43d3d")
    vol_ax.bar(df.index, df["volume"], color=colors, alpha=0.45, width=width_days)
    vol_ax.set_ylabel("Vol (tape is 0)" if float(df["volume"].fillna(0).abs().sum()) == 0.0 else "Vol")
    if float(df["volume"].fillna(0).abs().sum()) == 0.0:
        vol_ax.set_ylim(0, 1)
    vol_ax.grid(True, axis="y", color="#e6e6e6", linewidth=0.5)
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
    return {"tf_minutes": minutes, "bars": int(len(df))}


def chart_trades(trades: pd.DataFrame) -> Path:
    chart_dir = HUB / "charts"
    chart_dir.mkdir(parents=True, exist_ok=True)
    print("loading NAS100 M1 for charts", flush=True)
    m1 = load_m1_csv(M1_PATH)
    rows = []
    for i, rec in trades.iterrows():
        idx = i + 1
        tag = "win" if rec["win"] else "loss"
        fname = "%03d_%s_%s_%s.png" % (idx, tag, rec["side"], str(rec["trade_id"]).replace(":", "").replace("+", ""))
        rec = rec.copy()
        rec["seq"] = idx
        meta = plot_trade(m1, rec, chart_dir / fname)
        rows.append({"idx": idx, "session": str(rec["entry_ts"]), "trade_id": rec["trade_id"], "side": rec["side"], "exit_reason": rec["exit_reason"], "trades": 1, "net_usd": float(rec["net_usd"]), "chart": fname, "tf_minutes": meta["tf_minutes"]})
        print("chart", fname, flush=True)
    manifest = pd.DataFrame(rows)
    manifest.to_csv(HUB / "chart_manifest.csv", index=False)
    lines = [
        "# NAS100 4-hour P75 + M1 boundary reclaim trade charts",
        "",
        "Research only. Engine+PaperBroker fills from `%s`." % BR_SID,
        "",
        "Parent: 4-hour P75 both cap1 on the banked NAS100 4-hour grid.",
        "Long reclaim: M1 low tags the P75 high and the close finishes back above it.",
        "Short reclaim: M1 high tags the P75 low and the close finishes back below it.",
        "R0 keeps the original P75 stop and 1R target.",
        "",
        "Book: %d trades, net $%.0f." % (len(trades), float(trades["net_usd"].sum()) if len(trades) else 0.0),
        "",
        "| idx | trade | side | exit | net | chart |",
        "|---:|---|---|---|---:|---|",
    ]
    for rec in manifest.itertuples(index=False):
        lines.append("| %d | `%s` | %s | %s | %.0f | [%s](charts/%s) |" % (int(rec.idx), rec.trade_id, rec.side, rec.exit_reason, float(rec.net_usd), rec.chart, rec.chart))
    (HUB / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    zip_path = HUB / "nas100_h4_boundary_reclaim_charts.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in manifest["chart"].tolist():
            zf.write(chart_dir / str(name), arcname=str(name))
        zf.write(HUB / "INDEX.md", arcname="INDEX.md")
        zf.write(HUB / "chart_manifest.csv", arcname="chart_manifest.csv")
    return zip_path


def _stance(e0: Dict, br: Dict) -> str:
    if br.get("status") != "complete" or e0.get("status") != "complete":
        return "INCOMPLETE"
    if float(br.get("exp_per_opp") or 0) > float(e0.get("exp_per_opp") or 0) and float(br.get("ns") or 0) > float(e0.get("ns") or 0):
        return "RESEARCH CANDIDATE only. Boundary reclaim beats minute E0 on opportunity expectancy and N/S; unpromoted."
    return "BASELINE RETAIN. Boundary reclaim does not beat minute E0 on both opportunity expectancy and N/S."


def write_report(e0: Dict, br: Dict) -> str:
    stance = _stance(e0, br)
    lines = [
        "NAS100 4-hour P75 boundary reclaim",
        "",
        "Research only. Hub: %s" % HUB,
        "Parent: 4-hour P75 both cap1. Banked 4-hour grid, known at bucket completion.",
        "Minute E0: %s trades, net $%.1f, stress $%.1f, N/S %.2f, opps %s, exp/opp $%.2f, refresh $%.1f, causality %s."
        % (e0.get("trades"), float(e0.get("net_usd") or 0), float(e0.get("stress_dd_usd") or 0), float(e0.get("ns") or 0), e0.get("parent_opportunities"), float(e0.get("exp_per_opp") or 0), float(e0.get("refresh_net_usd") or 0), e0.get("causality_violations")),
        "Boundary reclaim E1/R0: %s trades, net $%.1f, stress $%.1f, N/S %.2f, opps %s, exp/opp $%.2f, refresh $%.1f, causality %s."
        % (br.get("trades"), float(br.get("net_usd") or 0), float(br.get("stress_dd_usd") or 0), float(br.get("ns") or 0), br.get("parent_opportunities"), float(br.get("exp_per_opp") or 0), float(br.get("refresh_net_usd") or 0), br.get("causality_violations")),
        "2024+ refresh is selection-conditioned.",
        "Stance: %s" % stance,
        "DSR %s" % DSR_ID,
        "Charts: every boundary-reclaim fill, with the 4-hour P75 range, reclaim, fill, exit, stop, and target.",
    ]
    report = "\n".join(lines) + "\n"
    (HUB / "SUMMARY.md").write_text(report, encoding="utf-8")
    (HUB / "EMAIL.txt").write_text(report, encoding="utf-8")
    return report


def _mark_dsr(status: str) -> None:
    path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
    if not path.exists():
        return
    lines = path.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if line.startswith(DSR_ID + ",") and line.rstrip().endswith("peek_pending"):
            line = line[: line.rfind("peek_pending")] + status
        out.append(line)
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def run(email: bool = False) -> Dict:
    HUB.mkdir(parents=True, exist_ok=True)
    (HUB / "run_manifest.json").write_text(
        json.dumps(
            {
                "family": "nas100_h4_p75_boundary_reclaim",
                "parent": "h4_p75",
                "book": "S_0_1_0 both cap1",
                "strategy": "boundary_reclaim E1/R0",
                "baseline": "minute E0",
                "dsr": DSR_ID,
                "preflight": str(HUB / "PREFLIGHT.md"),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print("running", E0_SID, flush=True)
    e0 = _run_m1_config(_payload(E0_SID, "", "E0"))
    print("done", E0_SID, e0.get("trades"), e0.get("net_usd"), e0.get("ns"), flush=True)
    print("running", BR_SID, flush=True)
    br = _run_m1_config(_payload(BR_SID, "boundary_reclaim", "E1"))
    print("done", BR_SID, br.get("trades"), br.get("net_usd"), br.get("ns"), flush=True)
    trades = load_trades()
    zip_path = chart_trades(trades) if len(trades) else None
    report = write_report(e0, br)
    _mark_dsr("peek_complete")
    if email:
        attachments = []
        chart_dir = HUB / "charts"
        if chart_dir.exists():
            attachments.extend(sorted(chart_dir.glob("*.png")))
        if zip_path is not None:
            attachments.append(zip_path)
        pngs = [p for p in attachments if p.suffix == ".png"]
        extras = [p for p in attachments if p.suffix != ".png"]
        batch: List[Path] = []
        batch_bytes = 0
        part = 1
        for png in pngs:
            size = png.stat().st_size
            if batch and (len(batch) >= 12 or batch_bytes + size > 18 * 1024 * 1024):
                send_email(
                    subject="potions: NAS100 4h P75 boundary reclaim charts %d" % part,
                    body=report,
                    attachments=batch,
                )
                part += 1
                batch = []
                batch_bytes = 0
            batch.append(png)
            batch_bytes += size
        if batch or extras:
            send_email(
                subject="potions: NAS100 4h P75 boundary reclaim trades",
                body=report,
                attachments=(batch + extras) or None,
            )
    return {"e0": e0, "boundary_reclaim": br, "charts": int(len(trades))}


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    rid = begin_run(
        run_class="broker_like",
        variant_slug="nas100_h4_p75_boundary_reclaim",
        instrument="NAS100",
        hub_path=str(HUB),
        dsr_trial_id=DSR_ID,
        meta={"parent": "h4_p75", "pattern": "boundary_reclaim"},
    )
    try:
        result = run(email=args.email)
        br = result["boundary_reclaim"]
        complete_run(
            rid,
            net_usd=br.get("net_usd"),
            stress_dd_usd=br.get("stress_dd_usd"),
            close_mtm_dd_usd=br.get("close_mtm_dd_usd"),
            ns=br.get("ns"),
            trades=br.get("trades"),
            notes="NAS100 4h P75 boundary reclaim",
        )
        print("wrote", HUB, "charts", result["charts"], flush=True)
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: NAS100 4h P75 boundary reclaim crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
