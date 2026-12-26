"""Fill-based penetration profile for the NAS100 4-hour P75 60% stop book.

Research only. Reconstructs filled trades from the actual entry price and
timestamp, and marks which later adds could still have been executed.

  python -m live.nas100_h4_p75_sl60_fill_profile --email --ledger-id <id>
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import pandas as pd

from .mtf_ema_pullback_sample_charts import _ts
from .mtf_entry.cache import load_m1_csv
from .notify_email import send_email
from .run_ledger import complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "nas100_h4_p75_sl60_fill_profile"
M1_PATH = REPO / "fx" / "nas100_1m.csv"
ATTEMPTS = REPO / "live" / "state" / "nas100_h4_p75_sl60_penetration" / "attempts.csv"
UNITS = (
    REPO
    / "live"
    / "state"
    / "nas100_h4_p75_boundary_reclaim_stops"
    / "audits"
    / "nas100_h4p75_E1_R0_boundary_reclaim_sl60_re2"
    / "nas100_h4p75_E1_R0_boundary_reclaim_sl60_re2"
    / "unit_fills.csv"
)
DSR_ID = "TRL-NAS100-H4P75-SL60-FILL-PROFILE-20261226"
DEPTHS = (0.10, 0.20, 0.30)


def _fills() -> pd.DataFrame:
    attempts = pd.read_csv(ATTEMPTS)
    units = pd.read_csv(UNITS)
    units["trade_id"] = units["trade_id"].astype(str)
    unit_map = units.set_index("trade_id")
    rows = []
    for rec in attempts.itertuples(index=False):
        if not bool(rec.filled) or rec.opp_id not in unit_map.index:
            continue
        unit = unit_map.loc[rec.opp_id]
        rows.append(
            {
                "opp_id": rec.opp_id,
                "attempt": rec.attempt,
                "side": rec.side,
                "arm_ts": _ts(rec.arm_ts),
                "entry_ts": _ts(unit.entry_ts),
                "exit_ts": _ts(unit.exit_ts),
                "entry_price": float(unit.entry_price),
                "exit_price": float(unit.exit_price),
                "exit_reason": str(unit.exit_reason),
                "stop": float(rec.stop),
                "target": float(rec.target),
                "rng_lo": float(rec.rng_lo),
                "rng_hi": float(rec.rng_hi),
                "width": float(rec.width),
                "path_terminal": rec.path_terminal,
            }
        )
    return pd.DataFrame(rows)


def _target_before_entry(m1: pd.DataFrame, rec: pd.Series) -> bool:
    pre = m1.loc[(m1.index > rec["arm_ts"]) & (m1.index < rec["entry_ts"])]
    if pre.empty:
        return False
    if rec["side"] == "long":
        return bool((pre["high"] >= rec["target"]).any())
    return bool((pre["low"] <= rec["target"]).any())


def _profile_one(m1: pd.DataFrame, rec: pd.Series) -> Dict:
    window = m1.loc[(m1.index > rec["entry_ts"]) & (m1.index <= rec["exit_ts"])]
    side = rec["side"]
    boundary = float(rec["rng_hi"] if side == "long" else rec["rng_lo"])
    width = float(rec["width"])
    stop = float(rec["stop"])
    target = float(rec["target"])
    max_frac = 0.0
    touches = {depth: None for depth in DEPTHS}
    for ts, bar in window.iterrows():
        high = float(bar["high"])
        low = float(bar["low"])
        if side == "long":
            pen = max(0.0, boundary - low)
            hit_stop = low <= stop
            hit_target = high >= target
        else:
            pen = max(0.0, high - boundary)
            hit_stop = high >= stop
            hit_target = low <= target
        frac = pen / width if width > 0 else 0.0
        max_frac = max(max_frac, frac)
        for depth in DEPTHS:
            if touches[depth] is None and frac + 1e-12 >= depth and not hit_stop and not hit_target:
                touches[depth] = ts
        if hit_stop or hit_target:
            break
    out = {
        "max_frac_after_entry": max_frac,
        "target_before_entry": _target_before_entry(m1, rec),
        "delay_hours": (rec["entry_ts"] - rec["arm_ts"]).total_seconds() / 3600.0,
        "entry_vs_boundary": (float(rec["entry_price"]) - boundary) if side == "long" else (boundary - float(rec["entry_price"])),
    }
    for depth in DEPTHS:
        signal = touches[depth]
        executable = False
        add_fill_ts = ""
        if signal is not None:
            loc = m1.index.searchsorted(signal, side="right")
            if loc < len(m1.index) and m1.index[loc] < rec["exit_ts"]:
                executable = True
                add_fill_ts = str(m1.index[loc])
        out["reach_%.2f" % depth] = signal is not None
        out["exec_%.2f" % depth] = executable
        out["signal_%.2f" % depth] = "" if signal is None else str(signal)
        out["add_fill_%.2f" % depth] = add_fill_ts
    return out


def run(email: bool = False) -> str:
    HUB.mkdir(parents=True, exist_ok=True)
    m1 = load_m1_csv(M1_PATH)
    fills = _fills()
    measured = []
    for rec in fills.itertuples(index=False):
        row = rec._asdict()
        row.update(_profile_one(m1, pd.Series(row)))
        measured.append(row)
    frame = pd.DataFrame(measured)
    frame.to_csv(HUB / "fill_profile.csv", index=False)
    lines = [
        "NAS100 4-hour P75 60% stop fill profile",
        "",
        "Research only. Hub: %s" % HUB,
        "Walk starts on the bar after the actual entry fill.",
        "An add is executable only if a later bar retraces the depth without printing the stop or target, and the next bar is still before the exit.",
        "",
    ]
    summary = []
    for attempt in ("first", "second"):
        sub = frame[frame["attempt"] == attempt]
        lines.append(
            "%s fills: %d. Exits: target %d, stop %d, close %d. Target already printed before entry: %d."
            % (
                attempt,
                len(sub),
                int((sub["exit_reason"] == "target").sum()),
                int((sub["exit_reason"] == "stop").sum()),
                int((sub["exit_reason"] == "close").sum()),
                int(sub["target_before_entry"].sum()),
            )
        )
        clean = sub[~sub["target_before_entry"]]
        lines.append(
            "%s fills with no prior target: %d. Exits: target %d, stop %d, close %d."
            % (
                attempt,
                len(clean),
                int((clean["exit_reason"] == "target").sum()),
                int((clean["exit_reason"] == "stop").sum()),
                int((clean["exit_reason"] == "close").sum()),
            )
        )
        for depth in DEPTHS:
            reached = sub[sub["reach_%.2f" % depth]]
            executable = sub[sub["exec_%.2f" % depth]]
            # conditional on executable add signal: eventual exit
            target_n = int((executable["exit_reason"] == "target").sum())
            stop_n = int((executable["exit_reason"] == "stop").sum())
            decided = target_n + stop_n
            rate = None if decided == 0 else target_n / decided
            summary.append(
                {
                    "attempt": attempt,
                    "depth": depth,
                    "fills": int(len(sub)),
                    "reached": int(len(reached)),
                    "executable": int(len(executable)),
                    "exec_target": target_n,
                    "exec_stop": stop_n,
                    "exec_target_rate": rate,
                }
            )
    lines.extend(["", "Attempt | Depth | Reached | Executable adds | Later target | Later stop | Target rate"])
    for row in summary:
        rate = "" if row["exec_target_rate"] is None else "%.0f%%" % (100 * row["exec_target_rate"])
        lines.append(
            "%s | %.0f%% | %d | %d | %d | %d | %s"
            % (row["attempt"], 100 * row["depth"], row["reached"], row["executable"], row["exec_target"], row["exec_stop"], rate)
        )
    lines.extend(["", "2024+ refresh is selection-conditioned.", "DSR %s" % DSR_ID])
    report = "\n".join(lines) + "\n"
    (HUB / "SUMMARY.md").write_text(report, encoding="utf-8")
    (HUB / "EMAIL.txt").write_text(report, encoding="utf-8")
    pd.DataFrame(summary).to_csv(HUB / "summary.csv", index=False)
    (HUB / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    if email:
        send_email(subject="potions: NAS100 4h P75 60% stop fill profile", body=report)
    return report


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--ledger-id", default="")
    args = parser.parse_args(argv)
    try:
        report = run(email=args.email)
        if args.ledger_id:
            complete_run(args.ledger_id, notes="fill-based 60% stop profile")
        print(report, flush=True)
    except Exception:
        if args.ledger_id:
            import traceback
            fail_run(args.ledger_id, notes=traceback.format_exc()[-2000:])
        raise


if __name__ == "__main__":
    main()
