"""Conditional penetration profile for NAS100 4-hour P75 breakouts.

Research only. Measures how far price retraces into the range after a
parent breakout, and whether the original target still prints before the
original stop after that retracement.

  python -m live.nas100_h4_p75_penetration_profile --email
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
HUB = REPO / "live" / "state" / "nas100_h4_p75_penetration_profile"
M1_PATH = REPO / "fx" / "nas100_1m.csv"
OPPS = REPO / "live" / "state" / "nas100_h4_p75_boundary_reclaim" / "opps" / "nas100_h4p75_E0_R0_original.csv"
LEDGER_ID = "brl_pending"
DSR_ID = "TRL-NAS100-H4P75-PENETRATION-20261226"
DEPTHS = (0.10, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80)
REFRESH = pd.Timestamp("2024-01-01", tz="America/New_York")


def _arms() -> pd.DataFrame:
    opps = pd.read_csv(OPPS)
    arms = opps[opps["event"] == "arm"].copy()
    new_ranges = [_ts(ts) for ts in opps.loc[opps["event"] == "new_range", "ts"]]
    rows = []
    for rec in arms.itertuples(index=False):
        arm_ts = _ts(rec.ts)
        later = [ts for ts in new_ranges if ts > arm_ts]
        side = str(rec.side)
        stop = float(rec.stop)
        target = float(rec.target)
        rng_lo, rng_hi = _range_from_r0(side, stop, target)
        rows.append(
            {
                "opp_id": str(rec.opp_id),
                "side": side,
                "arm_ts": arm_ts,
                "end_ts": later[0] if later else None,
                "stop": stop,
                "target": target,
                "rng_lo": rng_lo,
                "rng_hi": rng_hi,
                "width": rng_hi - rng_lo,
            }
        )
    return pd.DataFrame(rows)


def _walk(m1: pd.DataFrame, arm: pd.Series) -> Dict:
    start = arm["arm_ts"]
    window = m1.loc[m1.index > start]
    if arm["end_ts"] is not None:
        window = window.loc[window.index < arm["end_ts"]]
    side = arm["side"]
    width = float(arm["width"])
    boundary = float(arm["rng_hi"] if side == "long" else arm["rng_lo"])
    stop = float(arm["stop"])
    target = float(arm["target"])
    max_frac = 0.0
    first_touch = {depth: None for depth in DEPTHS}
    terminal = "open"
    terminal_ts = None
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
        if frac > max_frac:
            max_frac = frac
        for depth in DEPTHS:
            if first_touch[depth] is None and frac + 1e-12 >= depth:
                first_touch[depth] = {"ts": ts, "same_bar_target": bool(hit_target), "same_bar_stop": bool(hit_stop)}
        if hit_stop and hit_target:
            terminal = "same_bar_stop_target"
            terminal_ts = ts
            break
        if hit_stop:
            terminal = "stop"
            terminal_ts = ts
            break
        if hit_target:
            terminal = "target"
            terminal_ts = ts
            break
    else:
        if len(window):
            terminal = "new_range" if arm["end_ts"] is not None else "end"
            terminal_ts = window.index[-1]
    return {
        "max_frac": max_frac,
        "terminal": terminal,
        "terminal_ts": terminal_ts,
        "first_touch": first_touch,
        "window": window,
    }


def _after_touch(window: pd.DataFrame, touch_ts, side: str, stop: float, target: float) -> str:
    later = window.loc[window.index > touch_ts]
    for _, bar in later.iterrows():
        high = float(bar["high"])
        low = float(bar["low"])
        if side == "long":
            hit_stop = low <= stop
            hit_target = high >= target
        else:
            hit_stop = high >= stop
            hit_target = low <= target
        if hit_stop and hit_target:
            return "same_bar_stop_target"
        if hit_stop:
            return "stop"
        if hit_target:
            return "target"
    return "unresolved"


def profile(m1: pd.DataFrame, arms: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for arm in arms.itertuples(index=False):
        walked = _walk(m1, pd.Series(arm._asdict()))
        base = {
            "opp_id": arm.opp_id,
            "side": arm.side,
            "arm_ts": arm.arm_ts,
            "width": arm.width,
            "max_frac": walked["max_frac"],
            "terminal": walked["terminal"],
            "refresh": bool(arm.arm_ts >= REFRESH),
        }
        for depth in DEPTHS:
            touch = walked["first_touch"][depth]
            row = dict(base)
            row["depth"] = depth
            if touch is None:
                row["reached"] = False
                row["same_bar"] = False
                row["minutes_to_touch"] = np.nan
                row["conditional"] = ""
            else:
                row["reached"] = True
                row["same_bar"] = bool(touch["same_bar_target"] or touch["same_bar_stop"])
                row["minutes_to_touch"] = (touch["ts"] - arm.arm_ts).total_seconds() / 60.0
                if row["same_bar"]:
                    row["conditional"] = "same_bar"
                else:
                    row["conditional"] = _after_touch(walked["window"], touch["ts"], arm.side, arm.stop, arm.target)
            rows.append(row)
    return pd.DataFrame(rows)


def summarize(frame: pd.DataFrame) -> List[Dict]:
    out = []
    n = frame["opp_id"].nunique()
    for depth in DEPTHS:
        sub = frame[frame["depth"] == depth]
        reached = sub[sub["reached"]]
        clean = reached[~reached["same_bar"]]
        cond_target = int((clean["conditional"] == "target").sum())
        cond_stop = int((clean["conditional"] == "stop").sum())
        decided = cond_target + cond_stop
        out.append(
            {
                "depth": depth,
                "opportunities": n,
                "reached": int(len(reached)),
                "reach_rate": float(len(reached) / n) if n else 0.0,
                "same_bar": int(reached["same_bar"].sum()),
                "conditional_n": int(len(clean)),
                "conditional_target": cond_target,
                "conditional_stop": cond_stop,
                "conditional_target_rate": float(cond_target / decided) if decided else None,
                "median_minutes": float(reached["minutes_to_touch"].median()) if len(reached) else None,
            }
        )
    return out


def write_report(arms: pd.DataFrame, summary: List[Dict]) -> str:
    terminals = arms  # placeholder to keep signature simple
    _ = terminals
    lines = [
        "NAS100 4-hour P75 conditional penetration profile",
        "",
        "Research only. Hub: %s" % HUB,
        "Parent opportunities: %d. Walk starts on the bar after the breakout arm." % arms["opp_id"].nunique(),
        "Depth is the retracement back into the range, as a fraction of range width.",
        "Conditional target rate is target-before-stop after the first touch, excluding same-bar touches.",
        "",
        "Depth | Reached | Reach rate | Same bar | Conditional N | Target | Stop | Target rate | Median minutes",
    ]
    for row in summary:
        rate = "" if row["conditional_target_rate"] is None else "%.0f%%" % (100 * row["conditional_target_rate"])
        mins = "" if row["median_minutes"] is None else "%.0f" % row["median_minutes"]
        lines.append(
            "%.0f%% | %d | %.0f%% | %d | %d | %d | %d | %s | %s"
            % (
                100 * row["depth"],
                row["reached"],
                100 * row["reach_rate"],
                row["same_bar"],
                row["conditional_n"],
                row["conditional_target"],
                row["conditional_stop"],
                rate,
                mins,
            )
        )
    lines.extend(
        [
            "",
            "2024+ refresh is selection-conditioned.",
            "This profile freezes the later delayed-entry ladder. It is not an Engine result.",
            "DSR %s" % DSR_ID,
        ]
    )
    report = "\n".join(lines) + "\n"
    (HUB / "SUMMARY.md").write_text(report, encoding="utf-8")
    (HUB / "EMAIL.txt").write_text(report, encoding="utf-8")
    pd.DataFrame(summary).to_csv(HUB / "summary.csv", index=False)
    return report


def run(email: bool = False) -> str:
    HUB.mkdir(parents=True, exist_ok=True)
    m1 = load_m1_csv(M1_PATH)
    arms = _arms()
    frame = profile(m1, arms)
    frame.to_csv(HUB / "penetration_events.csv", index=False)
    arms.to_csv(HUB / "arms.csv", index=False)
    summary = summarize(frame)
    (HUB / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    report = write_report(arms, summary)
    if email:
        send_email(subject="potions: NAS100 4h P75 conditional penetration profile", body=report)
    return report


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--ledger-id", default="")
    args = parser.parse_args(argv)
    ledger_id = args.ledger_id
    try:
        report = run(email=args.email)
        summary = json.loads((HUB / "summary.json").read_text(encoding="utf-8"))
        if ledger_id:
            complete_run(ledger_id, trades=int(summary[0]["opportunities"]), notes="NAS100 4h P75 conditional penetration profile")
        print(report, flush=True)
    except Exception:
        if ledger_id:
            import traceback
            fail_run(ledger_id, notes=traceback.format_exc()[-2000:])
        raise


if __name__ == "__main__":
    main()
