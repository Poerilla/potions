"""Full-book diagnostic: EMA300 lag market entries with original R0 SL/TP.

Research only. Same frozen lag rule as the 30-sample chart subset, applied to
every completed original ema_pullback trade. Not a promotion replay.

  python -m live.mtf_ema300_lag_full --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

from .hp_catalog.compute import ema
from .mtf_ema300_lag_sample import DSR_ID as SAMPLE_DSR_ID
from .mtf_ema300_lag_sample import replay_one
from .mtf_ema_pullback_sample_charts import load_trades
from .mtf_entry.cache import load_m1_csv
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "mtf_entry_research"
SID = "xauusd_h1p75_E1_R0_ema_pullback"
OPPS = HUB / "opps" / f"{SID}.csv"
M1_PATH = REPO / "fx" / "xauusd_1m.csv"
OUT = HUB / "ema300_lag_full"
SAMPLE_REPLAY = HUB / "ema300_lag_sample" / "sample_replay.csv"
NY = "America/New_York"
POINT_VALUE = 100.0
EMA_N = 300
REFRESH = pd.Timestamp("2024-01-01", tz=NY)
DSR_ID = "TRL-XAUUSD-EMA300-LAG-FULL-20261222"
ORIG_BOOK_NET = 110816.20000000091


def _ts(value) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        return ts.tz_localize(NY)
    return ts.tz_convert(NY)


def next_range_map(opps: pd.DataFrame) -> Dict[int, pd.Timestamp]:
    ranges = []
    for rec in opps.itertuples(index=False):
        if str(rec.event) == "new_range":
            ranges.append((int(float(rec.range_seq)), _ts(rec.ts)))
    out: Dict[int, pd.Timestamp] = {}
    for i, (seq, ts) in enumerate(ranges):
        if i + 1 < len(ranges):
            out[seq] = ranges[i + 1][1]
    return out


def _usd(side: str, entry: float, exit_px: float) -> float:
    pts = (exit_px - entry) if side == "long" else (entry - exit_px)
    return float(pts) * POINT_VALUE


def _first(mask: np.ndarray) -> Optional[int]:
    hits = np.flatnonzero(mask)
    if hits.size == 0:
        return None
    return int(hits[0])


def replay_one_np(
    index: pd.DatetimeIndex,
    opens: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    ema300: np.ndarray,
    rec: pd.Series,
    expire_ts: Optional[pd.Timestamp],
) -> Dict:
    side = str(rec["side"])
    stop = float(rec["stop"])
    target = float(rec["target"])
    arm_ts = rec["arm_ts"]
    start = int(index.searchsorted(arm_ts, side="left"))
    end = len(index) if expire_ts is None else int(index.searchsorted(expire_ts, side="right"))
    base = {
        "trade_id": rec["trade_id"],
        "side": side,
        "arm_ts": str(arm_ts),
        "orig_entry_ts": str(rec["entry_ts"]),
        "orig_exit_ts": str(rec["exit_ts"]),
        "orig_entry": float(rec["entry_price"]),
        "orig_exit": float(rec["exit_price"]),
        "orig_reason": str(rec["exit_reason"]),
        "orig_net_usd": float(rec["net_usd"]),
        "stop": stop,
        "target": target,
        "expire_ts": str(expire_ts) if expire_ts is not None else "",
        "status": "no_signal",
        "signal_ts": "",
        "entry_ts": "",
        "exit_ts": "",
        "entry_price": np.nan,
        "exit_price": np.nan,
        "exit_reason": "",
        "ema300_signal": np.nan,
        "net_usd": 0.0,
        "filled": False,
        "year": int(pd.Timestamp(rec["entry_ts"]).year),
        "refresh": bool(pd.Timestamp(rec["entry_ts"]) >= REFRESH),
    }
    if start >= end:
        base["status"] = "no_bars"
        return base

    o = opens[start:end]
    h = highs[start:end]
    l = lows[start:end]
    c = closes[start:end]
    e = ema300[start:end]
    n = len(c)
    if side == "long":
        abort_stop = l <= stop
        abort_tgt = h >= target
        lagged = np.isfinite(e) & (c < e)
    else:
        abort_stop = h >= stop
        abort_tgt = l <= target
        lagged = np.isfinite(e) & (c > e)
    abort = abort_stop | abort_tgt
    abort_i = _first(abort)
    lag_i = _first(lagged)
    if abort_i is not None and (lag_i is None or abort_i <= lag_i):
        base["status"] = "stop_before_entry" if bool(abort_stop[abort_i]) else "target_before_entry"
        return base
    if lag_i is None:
        base["status"] = "expired_no_lag"
        return base

    base["signal_ts"] = str(index[start + lag_i])
    base["ema300_signal"] = float(e[lag_i])
    fill_i = lag_i + 1
    if fill_i >= n:
        base["status"] = "expired_before_fill"
        return base

    fill_ts = index[start + fill_i]
    entry = float(o[fill_i])
    if side == "long" and not (stop < entry < target):
        base["status"] = "invalid_fill_geometry"
        base["entry_ts"] = str(fill_ts)
        base["entry_price"] = entry
        return base
    if side == "short" and not (target < entry < stop):
        base["status"] = "invalid_fill_geometry"
        base["entry_ts"] = str(fill_ts)
        base["entry_price"] = entry
        return base

    exit_i = None
    exit_px = None
    reason = ""
    for i in range(fill_i, n):
        bar_o = float(o[i])
        bar_h = float(h[i])
        bar_l = float(l[i])
        bar_c = float(c[i])
        ts = index[start + i]
        if side == "long":
            if bar_o <= stop:
                exit_i, exit_px, reason = i, bar_o, "stop"
                break
            if bar_o >= target:
                exit_i, exit_px, reason = i, bar_o, "target"
                break
            hit_stop = bar_l <= stop
            hit_tgt = bar_h >= target
            if hit_stop and hit_tgt:
                exit_i, exit_px, reason = i, stop, "stop"
                break
            if hit_stop:
                exit_i, exit_px, reason = i, stop, "stop"
                break
            if hit_tgt:
                exit_i, exit_px, reason = i, target, "target"
                break
        else:
            if bar_o >= stop:
                exit_i, exit_px, reason = i, bar_o, "stop"
                break
            if bar_o <= target:
                exit_i, exit_px, reason = i, bar_o, "target"
                break
            hit_stop = bar_h >= stop
            hit_tgt = bar_l <= target
            if hit_stop and hit_tgt:
                exit_i, exit_px, reason = i, stop, "stop"
                break
            if hit_stop:
                exit_i, exit_px, reason = i, stop, "stop"
                break
            if hit_tgt:
                exit_i, exit_px, reason = i, target, "target"
                break
        if expire_ts is not None and ts >= expire_ts:
            exit_i, exit_px, reason = i, bar_c, "new_range"
            break

    if exit_i is None:
        exit_i = n - 1
        exit_px = float(c[-1])
        reason = "eod_or_end"

    exit_ts = index[start + exit_i]
    net = _usd(side, entry, float(exit_px))
    base.update(
        {
            "status": "filled",
            "filled": True,
            "entry_ts": str(fill_ts),
            "exit_ts": str(exit_ts),
            "entry_price": entry,
            "exit_price": float(exit_px),
            "exit_reason": reason,
            "net_usd": net,
        }
    )
    return base


def close_dd(nets: Sequence[float]) -> float:
    equity = 0.0
    peak = 0.0
    dd = 0.0
    for net in nets:
        equity += float(net)
        if equity > peak:
            peak = equity
        dd = min(dd, equity - peak)
    return float(dd)


def cap1_mask(out: pd.DataFrame) -> np.ndarray:
    keep = np.zeros(len(out), dtype=bool)
    filled = out.loc[out["filled"], ["entry_ts", "exit_ts", "trade_id"]].copy()
    if filled.empty:
        return keep
    filled["entry_parsed"] = pd.to_datetime(filled["entry_ts"])
    filled["exit_parsed"] = pd.to_datetime(filled["exit_ts"])
    filled = filled.sort_values(["entry_parsed", "trade_id"])
    busy_until = None
    chosen = set()
    for idx, rec in filled.iterrows():
        if busy_until is not None and rec["entry_parsed"] < busy_until:
            continue
        chosen.add(idx)
        busy_until = rec["exit_parsed"]
    for i, idx in enumerate(out.index):
        if idx in chosen:
            keep[i] = True
    return keep


def known_answer_sample(m1: pd.DataFrame, trades: pd.DataFrame, expire: Dict[int, pd.Timestamp]) -> Dict:
    sample = pd.read_csv(SAMPLE_REPLAY)
    by_id = trades.set_index("trade_id")
    mismatches = []
    index = m1.index
    opens = m1["open"].to_numpy(dtype=float)
    highs = m1["high"].to_numpy(dtype=float)
    lows = m1["low"].to_numpy(dtype=float)
    closes = m1["close"].to_numpy(dtype=float)
    ema300 = m1["ema300"].to_numpy(dtype=float)
    for rec in sample.itertuples(index=False):
        trade = by_id.loc[str(rec.trade_id)]
        series = trade.copy()
        series["trade_id"] = str(rec.trade_id)
        got = replay_one_np(index, opens, highs, lows, closes, ema300, series, expire.get(int(trade.range_seq)))
        py = replay_one(m1, series, expire.get(int(trade.range_seq)))
        status_ok = str(got["status"]) == str(rec.status) == str(py["status"])
        net_ok = abs(float(got["net_usd"]) - float(rec.net_usd)) < 1e-6 and abs(float(py["net_usd"]) - float(rec.net_usd)) < 1e-6
        if not (status_ok and net_ok):
            mismatches.append(
                {
                    "trade_id": str(rec.trade_id),
                    "expected_status": str(rec.status),
                    "np_status": got["status"],
                    "py_status": py["status"],
                    "expected_net": float(rec.net_usd),
                    "np_net": float(got["net_usd"]),
                    "py_net": float(py["net_usd"]),
                }
            )
    return {
        "n": int(len(sample)),
        "mismatches": mismatches,
        "pass": len(mismatches) == 0,
        "sample_dsr_trial_id": SAMPLE_DSR_ID,
    }


def yearly_table(out: pd.DataFrame, nets: pd.Series) -> pd.DataFrame:
    years = sorted(out["year"].unique())
    rows = []
    for year in years:
        mask = out["year"] == year
        orig = float(out.loc[mask, "orig_net_usd"].sum())
        cand = float(nets.loc[mask].sum())
        rows.append(
            {
                "year": int(year),
                "orig_trades": int(mask.sum()),
                "candidate_fills": int((out.loc[mask, "filled"]).sum()),
                "orig_net_usd": orig,
                "candidate_net_usd": cand,
                "delta_net_usd": cand - orig,
            }
        )
    return pd.DataFrame(rows)


def run() -> Path:
    manifest_path = OUT / "run_manifest.json"
    if not manifest_path.exists():
        raise RuntimeError("preflight manifest missing; freeze contract before replay")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("status") != "PREFLIGHT_FROZEN":
        raise RuntimeError("preflight is not frozen")

    OUT.mkdir(parents=True, exist_ok=True)
    trades = load_trades()
    opps = pd.read_csv(OPPS)
    expire = next_range_map(opps)
    m1 = load_m1_csv(M1_PATH)
    m1["ema300"] = ema(m1["close"], EMA_N)

    ka = known_answer_sample(m1, trades, expire)
    (OUT / "known_answer.json").write_text(json.dumps(ka, indent=2), encoding="utf-8")
    if not ka["pass"]:
        raise RuntimeError("30-sample known-answer failed: %s" % ka["mismatches"][:3])

    index = m1.index
    opens = m1["open"].to_numpy(dtype=float)
    highs = m1["high"].to_numpy(dtype=float)
    lows = m1["low"].to_numpy(dtype=float)
    closes = m1["close"].to_numpy(dtype=float)
    ema300 = m1["ema300"].to_numpy(dtype=float)
    rows: List[Dict] = []
    for rec in trades.itertuples(index=False):
        series = pd.Series(rec._asdict())
        series["trade_id"] = rec.trade_id
        series["arm_ts"] = rec.arm_ts
        series["entry_ts"] = rec.entry_ts
        series["exit_ts"] = rec.exit_ts
        rows.append(replay_one_np(index, opens, highs, lows, closes, ema300, series, expire.get(int(rec.range_seq))))
    out = pd.DataFrame(rows)
    out.to_csv(OUT / "full_replay.csv", index=False)

    filled = out[out["filled"]].copy()
    orig_net = float(out["orig_net_usd"].sum())
    cand_nets = out["net_usd"].where(out["filled"], 0.0)
    new_net = float(cand_nets.sum())
    cap_keep = cap1_mask(out)
    cap_nets = out["net_usd"].where(cap_keep, 0.0)
    cap_net = float(cap_nets.sum())
    orig_dd = close_dd(
        out.assign(orig_entry_parsed=pd.to_datetime(out["orig_entry_ts"]))
        .sort_values("orig_entry_parsed")["orig_net_usd"]
        .tolist()
    )
    cand_order = filled.assign(entry_parsed=pd.to_datetime(filled["entry_ts"])).sort_values("entry_parsed") if len(filled) else filled
    cand_dd = close_dd(cand_order["net_usd"].tolist()) if len(cand_order) else 0.0
    cap_order = (
        out.loc[cap_keep].assign(entry_parsed=lambda df: pd.to_datetime(df["entry_ts"])).sort_values("entry_parsed")
        if cap_keep.any()
        else out.iloc[0:0]
    )
    cap_dd = close_dd(cap_order["net_usd"].tolist()) if len(cap_order) else 0.0

    refresh_mask = out["refresh"].astype(bool)
    orig_refresh = float(out.loc[refresh_mask, "orig_net_usd"].sum())
    cand_refresh = float(cand_nets.loc[refresh_mask].sum())
    cap_refresh = float(cap_nets.loc[refresh_mask].sum())

    yearly = yearly_table(out, cand_nets)
    yearly.to_csv(OUT / "yearly_breakdown.csv", index=False)

    skip_reasons = out.loc[~out["filled"], "status"].value_counts().to_dict()
    filled_orig_net = float(out.loc[out["filled"], "orig_net_usd"].sum())
    skipped_orig_net = float(out.loc[~out["filled"], "orig_net_usd"].sum())
    better = int((cand_nets > out["orig_net_usd"]).sum())
    worse = int((cand_nets < out["orig_net_usd"]).sum())
    orig_stops = float(out.loc[out["orig_reason"] == "stop", "orig_net_usd"].sum())
    orig_targets = float(out.loc[out["orig_reason"] == "target", "orig_net_usd"].sum())
    cand_stops = float(filled.loc[filled["exit_reason"] == "stop", "net_usd"].sum()) if len(filled) else 0.0
    cand_targets = float(filled.loc[filled["exit_reason"] == "target", "net_usd"].sum()) if len(filled) else 0.0

    meaningful = bool(len(filled) > 0 and new_net > orig_net)
    refresh_ok = bool(cand_refresh > orig_refresh)
    summary = {
        "n_book": int(len(out)),
        "n_filled": int(len(filled)),
        "n_skipped": int((~out["filled"]).sum()),
        "orig_net_usd": orig_net,
        "orig_book_metrics_net_usd": ORIG_BOOK_NET,
        "orig_wins": int((out["orig_net_usd"] >= 0).sum()),
        "candidate_net_usd": new_net,
        "candidate_wins": int((filled["net_usd"] >= 0).sum()) if len(filled) else 0,
        "candidate_losses": int((filled["net_usd"] < 0).sum()) if len(filled) else 0,
        "delta_net_usd": new_net - orig_net,
        "lift_pct": ((new_net / orig_net) - 1.0) * 100.0 if orig_net else None,
        "cap1_fills": int(cap_keep.sum()),
        "cap1_net_usd": cap_net,
        "cap1_delta_net_usd": cap_net - orig_net,
        "orig_close_dd_usd": orig_dd,
        "candidate_close_dd_usd": cand_dd,
        "cap1_close_dd_usd": cap_dd,
        "orig_ns_close": (orig_net / abs(orig_dd)) if orig_dd else None,
        "candidate_ns_close": (new_net / abs(cand_dd)) if cand_dd else None,
        "cap1_ns_close": (cap_net / abs(cap_dd)) if cap_dd else None,
        "refresh_start": "2024-01-01",
        "orig_refresh_net_usd": orig_refresh,
        "candidate_refresh_net_usd": cand_refresh,
        "cap1_refresh_net_usd": cap_refresh,
        "refresh_improved": refresh_ok,
        "skip_reasons": skip_reasons,
        "filled_orig_net_usd": filled_orig_net,
        "skipped_orig_net_usd": skipped_orig_net,
        "better": better,
        "worse": worse,
        "orig_stop_net_usd": orig_stops,
        "orig_target_net_usd": orig_targets,
        "candidate_stop_net_usd": cand_stops,
        "candidate_target_net_usd": cand_targets,
        "meaningful": meaningful,
        "known_answer_pass": True,
        "scope": "full ema_pullback book diagnostic; same R0 SL/TP; EMA300 lag market entry",
        "dsr_trial_id": DSR_ID,
        "promotion_grade": False,
    }
    (OUT / "SUMMARY.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    stance = "research only; full-book lift is diagnostic and not a promotion"
    if not meaningful:
        stance = "reject lift; full-book candidate net did not beat the original ema_pullback book"
    elif not refresh_ok:
        stance = "research only; full-book net improved but 2024+ refresh did not beat the original refresh"

    lines = [
        "# XAUUSD hourly P75 full book: EMA300 lag market entry",
        "",
        "Research only. Same lag rule as the 30-sample chart subset, applied to every original ema_pullback trade.",
        "Same original R0 stop and 1R target. Market fill on the next M1 open after the first completed close through EMA300.",
        "",
        f"- Original book: {summary['n_book']} trades, {summary['orig_wins']} wins, net ${summary['orig_net_usd']:.0f}",
        f"- EMA300 lag independent: {summary['n_filled']} fills, {summary['candidate_wins']} wins / {summary['candidate_losses']} losses, net ${summary['candidate_net_usd']:.0f}",
        f"- Delta vs original book: ${summary['delta_net_usd']:.0f} ({summary['lift_pct']:.1f}%)",
        f"- Cap1 book: {summary['cap1_fills']} fills, net ${summary['cap1_net_usd']:.0f}, delta ${summary['cap1_delta_net_usd']:.0f}",
        f"- Close DD original / candidate / cap1: ${summary['orig_close_dd_usd']:.0f} / ${summary['candidate_close_dd_usd']:.0f} / ${summary['cap1_close_dd_usd']:.0f}",
        f"- 2024+ refresh original / candidate / cap1: ${summary['orig_refresh_net_usd']:.0f} / ${summary['candidate_refresh_net_usd']:.0f} / ${summary['cap1_refresh_net_usd']:.0f}",
        f"- Skipped: {summary['n_skipped']} {summary['skip_reasons']}",
        f"- Skipped original net: ${summary['skipped_orig_net_usd']:.0f}; filled-subset original net: ${summary['filled_orig_net_usd']:.0f}",
        f"- Better / worse trades: {summary['better']} / {summary['worse']}",
        f"- Original stops / targets: ${summary['orig_stop_net_usd']:.0f} / ${summary['orig_target_net_usd']:.0f}",
        f"- Candidate stops / targets: ${summary['candidate_stop_net_usd']:.0f} / ${summary['candidate_target_net_usd']:.0f}",
        f"- Meaningful lift on this book: {summary['meaningful']}",
        f"- Stance: {stance}",
        "",
        "| year | orig trades | lag fills | orig net | lag net | delta |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for rec in yearly.itertuples(index=False):
        lines.append(
            "| %d | %d | %d | %.0f | %.0f | %.0f |"
            % (rec.year, rec.orig_trades, rec.candidate_fills, rec.orig_net_usd, rec.candidate_net_usd, rec.delta_net_usd)
        )
    (OUT / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    email = (
        "XAUUSD EMA300 lag full-book diagnostic\n\n"
        "Hub: %s\n"
        "Full original ema_pullback book. Same R0 SL/TP.\n"
        "Wait for M1 close through EMA300, then market order on the next open.\n"
        "Original book net $%.0f. Candidate independent fills %d / %d, net $%.0f, delta $%.0f (%.1f%%).\n"
        "Cap1 fills %d, net $%.0f, delta $%.0f.\n"
        "2024+ refresh original $%.0f, candidate $%.0f, cap1 $%.0f.\n"
        "Meaningful lift on this book: %s.\n"
        "Stance: %s.\n"
        "Research only. Pandas diagnostic, not an Engine+PaperBroker promotion replay.\n"
        % (
            OUT,
            orig_net,
            int(len(filled)),
            int(len(out)),
            new_net,
            new_net - orig_net,
            summary["lift_pct"] or 0.0,
            int(cap_keep.sum()),
            cap_net,
            cap_net - orig_net,
            orig_refresh,
            cand_refresh,
            cap_refresh,
            summary["meaningful"],
            stance,
        )
    )
    (OUT / "EMAIL.txt").write_text(email, encoding="utf-8")
    manifest["status"] = "REPLAY_COMPLETE"
    manifest["summary"] = {
        "orig_net_usd": orig_net,
        "candidate_net_usd": new_net,
        "delta_net_usd": new_net - orig_net,
        "meaningful": meaningful,
        "refresh_improved": refresh_ok,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return OUT


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    rid = begin_run(
        run_class="pandas",
        variant_slug="xauusd_h1p75_ema300_lag_full",
        instrument="XAUUSD",
        hub_path=str(OUT),
        dsr_trial_id=DSR_ID,
        meta={"ema": EMA_N, "same_sl_tp": True, "refresh": "2024-01-01"},
    )
    try:
        out = run()
        summary = json.loads((OUT / "SUMMARY.json").read_text())
        complete_run(
            rid,
            notes="EMA300 lag full-book diagnostic",
            trades=summary["n_filled"],
            net_usd=summary["candidate_net_usd"],
            close_mtm_dd_usd=summary["candidate_close_dd_usd"],
            ns=summary["candidate_ns_close"],
            yearly_csv_path=OUT / "yearly_breakdown.csv",
        )
        if args.email:
            send_email(subject="potions: XAUUSD EMA300 lag full-book diagnostic", body=(OUT / "EMAIL.txt").read_text())
        print((OUT / "SUMMARY.md").read_text())
        print("wrote", out)
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: EMA300 lag full-book crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
