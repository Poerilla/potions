"""A/B: NAS100 clean-break live candidate with vs without the OR-low safety stop.

Runs the frozen 5m-signal / 1m-fill validation twice (baseline, ``pyramid_safety_stop``),
then compares totals, yearly net, and the sessions where the safety stop fired.
Emails the comparison and appends PROGRESS.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import traceback
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
HSM = REPO.parent
HUB = REPO / "live" / "state" / "nas100_clean_break_safety_stop_20261110"
SID = "nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill"
ARMS = {"baseline": [], "safety_stop": ["--safety-stop"]}


def _run_arms() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(HSM)
    procs = {}
    for arm, extra in ARMS.items():
        log = (HUB / ("%s.log" % arm)).open("w")
        cmd = [
            sys.executable,
            "-m",
            "potions.live.nas100_clean_break_best_1mfill_quote_validation",
            "--hub",
            str((HUB / arm).relative_to(REPO)),
        ] + extra
        procs[arm] = subprocess.Popen(cmd, cwd=str(HSM), env=env, stdout=log, stderr=subprocess.STDOUT)
    for arm, proc in procs.items():
        if proc.wait() != 0:
            raise RuntimeError("%s arm failed (see %s.log)" % (arm, arm))


def _campaigns(arm: str) -> pd.DataFrame:
    fills = pd.read_csv(HUB / arm / "states" / SID / "fills.csv")
    fills["signed"] = fills.apply(lambda r: -r.price * r.quantity if r.side == "buy" else r.price * r.quantity, axis=1)
    g = fills.groupby("trade_id")
    out = pd.DataFrame(
        {
            "session": g.ts.first().str[:10],
            "gross_pts": g.signed.sum(),
            "max_qty": g.apply(lambda d: d[d.side == "buy"].quantity.sum()),
            "exit": g.apply(lambda d: ",".join(sorted(set(d[d.side == "sell"].reason)))),
        }
    )
    return out


def _summary(arm: str) -> dict:
    row = pd.read_csv(HUB / arm / "summary.csv").iloc[0].to_dict()
    return row


def _report() -> str:
    base, safe = _summary("baseline"), _summary("safety_stop")
    cb, cs = _campaigns("baseline"), _campaigns("safety_stop")
    fired = cs[cs.exit.str.contains("safety_stop")]
    joined = fired.join(cb[["gross_pts", "exit"]], rsuffix="_base", how="left")
    joined["delta_pts"] = joined.gross_pts - joined.gross_pts_base
    yb = cb.groupby(cb.session.str[:4]).gross_pts.sum()
    ys = cs.groupby(cs.session.str[:4]).gross_pts.sum()
    years = pd.DataFrame({"baseline": yb, "safety_stop": ys}).fillna(0.0)
    years["delta"] = years.safety_stop - years.baseline

    def line(name, r):
        return "| %s | %s | %s | %s | %s | %s | %s |" % (
            name, r["trades"], r["net_usd"], r["closed_dd_usd"], r["intrabar_stress_dd_usd"],
            "%.1f%%" % float(r["win_rate"]), "%.2f" % float(r["ns"]),
        )

    lines = [
        "# NAS100 clean-break safety stop A/B (2026-11-10)",
        "",
        "Frozen live candidate `trail06_m4_e2_out_be`, 5m signals / 1m fills, cap 3 research units (= 30 live lots).",
        "Safety stop: reduce-only sell stop at OR low for the full position from entry fill until the trail arms; "
        "resized on each add, replaced by the BE trail, cancelled on every exit.",
        "",
        "| Arm | Trades | Net (research units) | Closed DD | Stress DD | Win% | N/S |",
        "|---|---:|---:|---:|---:|---:|---:|",
        line("baseline", base),
        line("safety_stop", safe),
        "",
        "Safety stop fired on %d of %d campaigns (%.2f%%). Net delta on those campaigns: %.1f points "
        "(positive = the stop saved money vs the baseline exit)."
        % (len(fired), len(cs), 100.0 * len(fired) / max(1, len(cs)), joined.delta_pts.sum()),
        "",
    ]
    if len(joined):
        lines += ["| Session | Max units | Stop exit pts | Baseline pts | Baseline exit | Delta |", "|---|---:|---:|---:|---|---:|"]
        for _, r in joined.sort_values("session").iterrows():
            lines.append(
                "| %s | %d | %.1f | %.1f | %s | %.1f |"
                % (r.session, r.max_qty, r.gross_pts, r.gross_pts_base, r.exit_base, r.delta_pts)
            )
        lines.append("")
    lines += ["## Gross points by year", "", "| Year | Baseline | Safety stop | Delta |", "|---|---:|---:|---:|"]
    for y, r in years.iterrows():
        lines.append("| %s | %.1f | %.1f | %.1f |" % (y, r.baseline, r.safety_stop, r.delta))
    lines += ["", "Hubs: `%s/baseline`, `%s/safety_stop`." % (HUB.relative_to(REPO), HUB.relative_to(REPO))]
    return "\n".join(lines)


def main() -> None:
    sys.path.insert(0, str(HSM))
    from potions.live.notify_email import send_email

    HUB.mkdir(parents=True, exist_ok=True)
    try:
        _run_arms()
        text = _report()
        (HUB / "SUMMARY.md").write_text(text, encoding="utf-8")
        subject = "potions NAS clean-break safety stop A/B complete"
    except Exception:
        text = "A/B crashed.\n\n%s" % traceback.format_exc()
        subject = "potions NAS clean-break safety stop A/B CRASH"
    (HUB / "EMAIL.txt").write_text(text, encoding="utf-8")
    send_email(subject=subject, body=text)
    with (REPO / "live" / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write("[%s] %s -> %s/SUMMARY.md\n" % (pd.Timestamp.utcnow().isoformat(), subject, HUB.relative_to(REPO)))
    print(text)


if __name__ == "__main__":
    main()
