"""Diagnostic: 30-sample EMA300 lag market entries with original R0 SL/TP.

Research only. Uses the frozen EMA-pullback chart sample. Not a promotion replay.

  python -m live.mtf_ema300_lag_sample --email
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
from .mtf_ema_pullback_sample_charts import load_trades, sample_trades
from .mtf_entry.cache import load_m1_csv
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "mtf_entry_research"
SID = "xauusd_h1p75_E1_R0_ema_pullback"
OPPS = HUB / "opps" / f"{SID}.csv"
M1_PATH = REPO / "fx" / "xauusd_1m.csv"
OUT = HUB / "ema300_lag_sample"
NY = "America/New_York"
POINT_VALUE = 100.0
SEED = 20261222
N = 30
EMA_N = 300
DSR_ID = "TRL-XAUUSD-EMA300-LAG-SAMPLE-20261222"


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


def replay_one(m1: pd.DataFrame, rec: pd.Series, expire_ts: Optional[pd.Timestamp]) -> Dict:
    side = str(rec["side"])
    stop = float(rec["stop"])
    target = float(rec["target"])
    arm_ts = rec["arm_ts"]
    window = m1.loc[arm_ts:]
    if expire_ts is not None:
        window = window.loc[:expire_ts]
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
    }
    if window.empty:
        base["status"] = "no_bars"
        return base

    signal_i = None
    for i, (ts, bar) in enumerate(window.iterrows()):
        # Parent R0 levels remain live while waiting. A stop or target touch
        # ends the opportunity before a later lag entry can fill.
        if side == "long" and float(bar["low"]) <= stop:
            base["status"] = "stop_before_entry"
            return base
        if side == "long" and float(bar["high"]) >= target:
            base["status"] = "target_before_entry"
            return base
        if side == "short" and float(bar["high"]) >= stop:
            base["status"] = "stop_before_entry"
            return base
        if side == "short" and float(bar["low"]) <= target:
            base["status"] = "target_before_entry"
            return base
        ema300 = float(bar["ema300"]) if pd.notna(bar["ema300"]) else np.nan
        if not np.isfinite(ema300):
            continue
        close = float(bar["close"])
        lagged = (close < ema300) if side == "long" else (close > ema300)
        if not lagged:
            continue
        signal_i = i
        base["signal_ts"] = str(ts)
        base["ema300_signal"] = ema300
        break

    if signal_i is None:
        base["status"] = "expired_no_lag"
        return base

    if signal_i + 1 >= len(window):
        base["status"] = "expired_before_fill"
        return base

    fill_ts = window.index[signal_i + 1]
    fill_bar = window.iloc[signal_i + 1]
    entry = float(fill_bar["open"])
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

    # Fill bar itself can stop/target after the open.
    path = window.iloc[signal_i + 1 :]
    exit_ts = None
    exit_px = None
    reason = ""
    for ts, bar in path.iterrows():
        o = float(bar["open"])
        h = float(bar["high"])
        l = float(bar["low"])
        c = float(bar["close"])
        if side == "long":
            if o <= stop:
                exit_ts, exit_px, reason = ts, o, "stop"
                break
            if o >= target:
                exit_ts, exit_px, reason = ts, o, "target"
                break
            hit_stop = l <= stop
            hit_tgt = h >= target
            if hit_stop and hit_tgt:
                exit_ts, exit_px, reason = ts, stop, "stop"
                break
            if hit_stop:
                exit_ts, exit_px, reason = ts, stop, "stop"
                break
            if hit_tgt:
                exit_ts, exit_px, reason = ts, target, "target"
                break
        else:
            if o >= stop:
                exit_ts, exit_px, reason = ts, o, "stop"
                break
            if o <= target:
                exit_ts, exit_px, reason = ts, o, "target"
                break
            hit_stop = h >= stop
            hit_tgt = l <= target
            if hit_stop and hit_tgt:
                exit_ts, exit_px, reason = ts, stop, "stop"
                break
            if hit_stop:
                exit_ts, exit_px, reason = ts, stop, "stop"
                break
            if hit_tgt:
                exit_ts, exit_px, reason = ts, target, "target"
                break
        if expire_ts is not None and ts >= expire_ts:
            exit_ts, exit_px, reason = ts, c, "new_range"
            break

    if exit_ts is None:
        last_ts = path.index[-1]
        exit_ts, exit_px, reason = last_ts, float(path.iloc[-1]["close"]), "eod_or_end"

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


def run() -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    trades = load_trades()
    sample = sample_trades(trades, n=N, seed=SEED)
    opps = pd.read_csv(OPPS)
    expire = next_range_map(opps)
    m1 = load_m1_csv(M1_PATH)
    m1["ema300"] = ema(m1["close"], EMA_N)
    rows: List[Dict] = []
    for rec in sample.itertuples(index=False):
        series = pd.Series(rec._asdict())
        series["arm_ts"] = rec.arm_ts
        series["entry_ts"] = rec.entry_ts
        series["exit_ts"] = rec.exit_ts
        rows.append(replay_one(m1, series, expire.get(int(rec.range_seq))))
    out = pd.DataFrame(rows)
    out.to_csv(OUT / "sample_replay.csv", index=False)

    filled = out[out["filled"]]
    orig_net = float(out["orig_net_usd"].sum())
    new_net = float(filled["net_usd"].sum()) if len(filled) else 0.0
    summary = {
        "n_sample": int(len(out)),
        "n_filled": int(len(filled)),
        "n_skipped": int((~out["filled"]).sum()),
        "orig_net_usd": orig_net,
        "orig_wins": int((out["orig_net_usd"] >= 0).sum()),
        "candidate_net_usd": new_net,
        "candidate_wins": int((filled["net_usd"] >= 0).sum()) if len(filled) else 0,
        "candidate_losses": int((filled["net_usd"] < 0).sum()) if len(filled) else 0,
        "delta_net_usd": new_net - orig_net,
        "skip_reasons": out.loc[~out["filled"], "status"].value_counts().to_dict(),
        "meaningful": bool(len(filled) > 0 and new_net > orig_net),
        "scope": "30-sample diagnostic; same R0 SL/TP; EMA300 lag market entry",
        "dsr_trial_id": DSR_ID,
    }
    (OUT / "SUMMARY.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    lines = [
        "# XAUUSD hourly P75 sample: EMA300 lag market entry",
        "",
        "Research only. Diagnostic on the same 30 EMA-pullback chart samples.",
        "Same original R0 stop and 1R target. Market fill on the next M1 open after the first completed close through EMA300.",
        "",
        f"- Original sample: {summary['n_sample']} trades, {summary['orig_wins']} wins, net ${summary['orig_net_usd']:.0f}",
        f"- EMA300 lag: {summary['n_filled']} fills, {summary['candidate_wins']} wins / {summary['candidate_losses']} losses, net ${summary['candidate_net_usd']:.0f}",
        f"- Delta vs original sample: ${summary['delta_net_usd']:.0f}",
        f"- Skipped: {summary['n_skipped']} {summary['skip_reasons']}",
        f"- Meaningful lift on this subset: {summary['meaningful']}",
        "",
        "| trade | side | orig net | new status | new net | orig exit | new exit |",
        "|---|---|---:|---|---:|---|---|",
    ]
    for rec in out.itertuples(index=False):
        lines.append(
            "| `%s` | %s | %.0f | %s | %.0f | %s | %s |"
            % (
                rec.trade_id,
                rec.side,
                float(rec.orig_net_usd),
                rec.status if not rec.filled else rec.exit_reason,
                float(rec.net_usd),
                rec.orig_reason,
                rec.exit_reason or rec.status,
            )
        )
    (OUT / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    email = (
        "XAUUSD EMA300 lag sample diagnostic\n\n"
        "Hub: %s\n"
        "Same 30 EMA-pullback chart samples. Same R0 SL/TP.\n"
        "Wait for M1 close through EMA300, then market order on the next open.\n"
        "Original sample net $%.0f. Candidate fills %d / 30, net $%.0f, delta $%.0f.\n"
        "Meaningful lift on this subset: %s.\n"
        "Research only. Not a full-book promotion replay.\n"
        % (
            OUT,
            orig_net,
            int(len(filled)),
            new_net,
            new_net - orig_net,
            summary["meaningful"],
        )
    )
    (OUT / "EMAIL.txt").write_text(email, encoding="utf-8")
    return OUT


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    rid = begin_run(
        run_class="pandas",
        variant_slug="xauusd_h1p75_ema300_lag_sample",
        instrument="XAUUSD",
        hub_path=str(OUT),
        dsr_trial_id=DSR_ID,
        meta={"n": N, "seed": SEED, "ema": EMA_N, "same_sl_tp": True},
    )
    try:
        out = run()
        summary = json.loads((OUT / "SUMMARY.json").read_text())
        complete_run(
            rid,
            notes="EMA300 lag sample diagnostic",
            trades=summary["n_filled"],
            net_usd=summary["candidate_net_usd"],
        )
        if args.email:
            send_email(subject="potions: XAUUSD EMA300 lag sample diagnostic", body=(OUT / "EMAIL.txt").read_text())
        print((OUT / "SUMMARY.md").read_text())
        print("wrote", out)
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: EMA300 lag sample crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
