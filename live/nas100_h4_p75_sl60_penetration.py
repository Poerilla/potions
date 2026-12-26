"""60% stop penetration profile, first and second attempts separately.

Research only. The stop is 60% of the range from the broken boundary.
Full-range conditional rates are not reused.

  python -m live.nas100_h4_p75_sl60_penetration --email --ledger-id <id>
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

from .mtf_ema_pullback_sample_charts import _range_from_r0, _ts
from .mtf_entry.cache import load_m1_csv
from .notify_email import send_email
from .run_ledger import complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "nas100_h4_p75_sl60_penetration"
M1_PATH = REPO / "fx" / "nas100_1m.csv"
OPPS = (
    REPO
    / "live"
    / "state"
    / "nas100_h4_p75_boundary_reclaim_stops"
    / "opps"
    / "nas100_h4p75_E1_R0_boundary_reclaim_sl60_re2.csv"
)
DSR_ID = "TRL-NAS100-H4P75-SL60-PENETRATION-20261226"
DEPTHS = (0.10, 0.20, 0.30, 0.40, 0.50, 0.60)
STOP_FRAC = 0.60
REFRESH = pd.Timestamp("2024-01-01", tz="America/New_York")


def _attempts() -> pd.DataFrame:
    opps = pd.read_csv(OPPS)
    new_ranges = [_ts(ts) for ts in opps.loc[opps["event"] == "new_range", "ts"]]
    entries = {}
    exits = {}
    for rec in opps.itertuples(index=False):
        opp_id = str(rec.opp_id) if pd.notna(rec.opp_id) else ""
        if rec.event == "entry" and opp_id:
            entries[opp_id] = _ts(rec.ts)
        elif rec.event == "exit" and opp_id:
            exits[opp_id] = {"ts": _ts(rec.ts), "reason": str(rec.reason)}
    rows = []
    for rec in opps.itertuples(index=False):
        if rec.event != "arm":
            continue
        arm_ts = _ts(rec.ts)
        side = str(rec.side)
        rng_lo, rng_hi = _range_from_r0(side, float(rec.stop), float(rec.target))
        width = rng_hi - rng_lo
        if side == "long":
            stop = rng_hi - STOP_FRAC * width
        else:
            stop = rng_lo + STOP_FRAC * width
        later = [ts for ts in new_ranges if ts > arm_ts]
        attempt = "second" if str(rec.reason) == "second_reclaim" else "first"
        opp_id = str(rec.opp_id)
        rows.append(
            {
                "opp_id": opp_id,
                "attempt": attempt,
                "side": side,
                "arm_ts": arm_ts,
                "end_ts": later[0] if later else None,
                "entry_ts": entries.get(opp_id),
                "exit_reason": (exits.get(opp_id) or {}).get("reason"),
                "stop": stop,
                "target": float(rec.target),
                "rng_lo": rng_lo,
                "rng_hi": rng_hi,
                "width": width,
                "filled": opp_id in entries,
            }
        )
    return pd.DataFrame(rows)


def _walk(m1: pd.DataFrame, arm: pd.Series, start_ts) -> Dict:
    window = m1.loc[m1.index > start_ts]
    if arm["end_ts"] is not None and pd.notna(arm["end_ts"]):
        window = window.loc[window.index < arm["end_ts"]]
    side = arm["side"]
    width = float(arm["width"])
    boundary = float(arm["rng_hi"] if side == "long" else arm["rng_lo"])
    stop = float(arm["stop"])
    target = float(arm["target"])
    max_frac = 0.0
    first_touch = {depth: None for depth in DEPTHS}
    terminal = "open"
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
            if first_touch[depth] is None and frac + 1e-12 >= depth:
                first_touch[depth] = {"ts": ts, "same_bar": bool(hit_target or hit_stop)}
        if hit_stop and hit_target:
            terminal = "same_bar_stop_target"
            break
        if hit_stop:
            terminal = "stop"
            break
        if hit_target:
            terminal = "target"
            break
    else:
        if len(window):
            terminal = "new_range" if arm["end_ts"] is not None and pd.notna(arm["end_ts"]) else "end"
    return {"max_frac": max_frac, "terminal": terminal, "first_touch": first_touch, "window": window}


def _after(window: pd.DataFrame, touch_ts, side: str, stop: float, target: float) -> str:
    later = window.loc[window.index > touch_ts]
    for _, bar in later.iterrows():
        high = float(bar["high"])
        low = float(bar["low"])
        hit_stop = low <= stop if side == "long" else high >= stop
        hit_target = high >= target if side == "long" else low <= target
        if hit_stop and hit_target:
            return "same_bar_stop_target"
        if hit_stop:
            return "stop"
        if hit_target:
            return "target"
    return "unresolved"


def profile(m1: pd.DataFrame, attempts: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for arm in attempts.itertuples(index=False):
        series = pd.Series(arm._asdict())
        walked = _walk(m1, series, arm.arm_ts)
        post = None
        if arm.filled and arm.entry_ts is not None and pd.notna(arm.entry_ts):
            post = _walk(m1, series, arm.entry_ts)
        for depth in DEPTHS:
            touch = walked["first_touch"][depth]
            row = {
                "opp_id": arm.opp_id,
                "attempt": arm.attempt,
                "side": arm.side,
                "arm_ts": arm.arm_ts,
                "filled": bool(arm.filled),
                "exit_reason": arm.exit_reason,
                "refresh": bool(arm.arm_ts >= REFRESH),
                "max_frac": walked["max_frac"],
                "terminal": walked["terminal"],
                "depth": depth,
                "reached": touch is not None,
                "same_bar": bool(touch["same_bar"]) if touch else False,
                "conditional": "",
                "post_entry_reached": False,
            }
            if touch is not None and not touch["same_bar"]:
                row["conditional"] = _after(walked["window"], touch["ts"], arm.side, arm.stop, arm.target)
            elif touch is not None:
                row["conditional"] = "same_bar"
            if post is not None:
                row["post_entry_reached"] = post["first_touch"][depth] is not None
                row["post_entry_terminal"] = post["terminal"]
                row["post_entry_max_frac"] = post["max_frac"]
            rows.append(row)
    return pd.DataFrame(rows)


def summarize(frame: pd.DataFrame, attempt: str) -> List[Dict]:
    sub_all = frame[frame["attempt"] == attempt]
    one = sub_all[sub_all["depth"] == DEPTHS[0]]
    n = int(one["opp_id"].nunique())
    out = []
    for depth in DEPTHS:
        sub = sub_all[sub_all["depth"] == depth]
        reached = sub[sub["reached"]]
        clean = reached[~reached["same_bar"]]
        decided = clean[clean["conditional"].isin(["target", "stop"])]
        target_n = int((decided["conditional"] == "target").sum())
        stop_n = int((decided["conditional"] == "stop").sum())
        filled = sub[sub["filled"]]
        out.append(
            {
                "attempt": attempt,
                "depth": depth,
                "opportunities": n,
                "filled": int(one["filled"].sum()),
                "terminal_target": int((one["terminal"] == "target").sum()),
                "terminal_stop": int((one["terminal"] == "stop").sum()),
                "reached": int(len(reached)),
                "conditional_n": int(len(decided)),
                "conditional_target": target_n,
                "conditional_stop": stop_n,
                "conditional_target_rate": float(target_n / len(decided)) if len(decided) else None,
                "post_entry_reached": int(filled["post_entry_reached"].sum()) if len(filled) else 0,
                "post_entry_filled": int(filled["opp_id"].nunique()) if len(filled) else 0,
            }
        )
    return out


def write_report(attempts: pd.DataFrame, summaries: List[Dict]) -> str:
    lines = [
        "NAS100 4-hour P75 60% stop penetration profile",
        "",
        "Research only. Hub: %s" % HUB,
        "First and second attempts are separate. The stop is 60% of the range from the broken boundary.",
        "Full-range conditional rates are not reused.",
        "",
    ]
    for attempt in ("first", "second"):
        one = attempts[attempts["attempt"] == attempt]
        lines.append(
            "%s attempts: %d opportunities, %d filled. Path terminals from the arm: target %d, 60%% stop %d, new range %d."
            % (
                attempt,
                len(one),
                int(one["filled"].sum()),
                int((one["path_terminal"] == "target").sum()) if "path_terminal" in one.columns else 0,
                int((one["path_terminal"] == "stop").sum()) if "path_terminal" in one.columns else 0,
                int((one["path_terminal"] == "new_range").sum()) if "path_terminal" in one.columns else 0,
            )
        )
    lines.extend(["", "Attempt | Depth | Reached | Conditional N | Target | Stop | Target rate | Post-entry reached"])
    for row in summaries:
        rate = "" if row["conditional_target_rate"] is None else "%.0f%%" % (100 * row["conditional_target_rate"])
        lines.append(
            "%s | %.0f%% | %d | %d | %d | %d | %s | %d/%d"
            % (
                row["attempt"],
                100 * row["depth"],
                row["reached"],
                row["conditional_n"],
                row["conditional_target"],
                row["conditional_stop"],
                rate,
                row["post_entry_reached"],
                row["post_entry_filled"],
            )
        )
    lines.extend(["", "2024+ refresh is selection-conditioned.", "DSR %s" % DSR_ID])
    report = "\n".join(lines) + "\n"
    (HUB / "SUMMARY.md").write_text(report, encoding="utf-8")
    (HUB / "EMAIL.txt").write_text(report, encoding="utf-8")
    pd.DataFrame(summaries).to_csv(HUB / "summary.csv", index=False)
    return report


def run(email: bool = False) -> str:
    HUB.mkdir(parents=True, exist_ok=True)
    m1 = load_m1_csv(M1_PATH)
    attempts = _attempts()
    frame = profile(m1, attempts)
    # attach path terminal onto attempts for the report
    terminals = frame[frame["depth"] == DEPTHS[0]][["opp_id", "terminal"]].rename(columns={"terminal": "path_terminal"})
    attempts = attempts.merge(terminals, on="opp_id", how="left")
    frame.to_csv(HUB / "penetration_events.csv", index=False)
    attempts.to_csv(HUB / "attempts.csv", index=False)
    summaries = summarize(frame, "first") + summarize(frame, "second")
    (HUB / "summary.json").write_text(json.dumps(summaries, indent=2), encoding="utf-8")
    report = write_report(attempts, summaries)
    if email:
        send_email(subject="potions: NAS100 4h P75 60% stop penetration profile", body=report)
    return report


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--ledger-id", default="")
    args = parser.parse_args(argv)
    try:
        report = run(email=args.email)
        if args.ledger_id:
            complete_run(args.ledger_id, notes="NAS100 4h P75 60% stop penetration, attempts split")
        print(report, flush=True)
    except Exception:
        if args.ledger_id:
            import traceback
            fail_run(args.ledger_id, notes=traceback.format_exc()[-2000:])
        raise


if __name__ == "__main__":
    main()
