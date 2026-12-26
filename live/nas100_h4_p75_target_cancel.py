"""NAS100 4-hour P75 target-cancel reclaim versus breakout OCO.

Research only. Both comparison books use a 60% stop.

  python -m live.nas100_h4_p75_target_cancel --stage oco --email
  python -m live.nas100_h4_p75_target_cancel --stage cancel --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from .mtf_entry_research import _run_m1_config
from .notify_email import send_email
from .run_ledger import complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "nas100_h4_p75_target_cancel"
M1_PATH = REPO / "fx" / "nas100_1m.csv"
DSR_ID = "TRL-NAS100-H4P75-TARGET-CANCEL-20261226"
LEDGER_ID = "brl_4e92de6748ba"
TICK = 0.25

VARIANTS = [
    {
        "sid": "nas100_h4p75_sl60_re2_baseline",
        "entry_model": "E1",
        "pattern_id": "boundary_reclaim",
        "reentry": True,
        "cancel": False,
    },
    {
        "sid": "nas100_h4p75_sl60_re2_target_cancel",
        "entry_model": "E1",
        "pattern_id": "boundary_reclaim",
        "reentry": True,
        "cancel": True,
    },
    {
        "sid": "nas100_h4p75_sl60_oco_breakout",
        "entry_model": "OCO",
        "pattern_id": "",
        "reentry": False,
        "cancel": False,
    },
]


def _payload(variant: Dict) -> Dict:
    sid = variant["sid"]
    return {
        "symbol": "NAS100",
        "sid": sid,
        "state_root": str(HUB / "states" / sid),
        "m1": str(M1_PATH),
        "tick": TICK,
        "fee": 0.0,
        "max_contracts": 1,
        "audit_root": str(HUB / "audits"),
        "config": {
            "parent": "h4_p75",
            "exec_timeframe": "1m",
            "pattern_id": variant["pattern_id"],
            "entry_model": variant["entry_model"],
            "risk_model": "R0",
            "sides": "both",
            "max_trades_per_range": 1,
            "qty": 1,
            "tick": TICK,
            "pattern_cache": "",
            "opportunity_log": str(HUB / "opps" / ("%s.csv" % sid)),
            "stop_frac": 0.60,
            "reentry_after_stop": variant["reentry"],
            "cancel_if_target_before_entry": variant["cancel"],
        },
    }


def _load_rows() -> List[Dict]:
    rows = []
    for variant in VARIANTS:
        path = HUB / "states" / variant["sid"] / "metrics.json"
        if path.exists():
            rows.append(json.loads(path.read_text(encoding="utf-8")))
    return rows


def write_report(rows: List[Dict]) -> str:
    by_id = {row["strategy_id"]: row for row in rows}
    lines = [
        "NAS100 4-hour P75 target-cancel and breakout OCO",
        "",
        "Research only. Hub: %s" % HUB,
        "All books use a 60% stop and quantity 1.",
        "",
        "Book | Trades | Net | Stress | N/S | Exp/opp | Refresh | Causality",
    ]
    for variant in VARIANTS:
        if variant["sid"] not in by_id:
            continue
        row = by_id[variant["sid"]]
        lines.append(
            "%s | %s | $%.1f | $%.1f | %.2f | $%.2f | $%.1f | %s"
            % (
                variant["sid"],
                row.get("trades"),
                float(row.get("net_usd") or 0),
                float(row.get("stress_dd_usd") or 0),
                float(row.get("ns") or 0),
                float(row.get("exp_per_opp") or 0),
                float(row.get("refresh_net_usd") or 0),
                row.get("causality_violations"),
            )
        )
    base = by_id.get("nas100_h4p75_sl60_re2_baseline")
    cancel = by_id.get("nas100_h4p75_sl60_re2_target_cancel")
    oco = by_id.get("nas100_h4p75_sl60_oco_breakout")
    lines.append("")
    if cancel and base:
        lines.append(
            "Target-cancel versus baseline: net $%.1f versus $%.1f, stress $%.1f versus $%.1f, N/S %.2f versus %.2f."
            % (
                float(cancel.get("net_usd") or 0),
                float(base.get("net_usd") or 0),
                float(cancel.get("stress_dd_usd") or 0),
                float(base.get("stress_dd_usd") or 0),
                float(cancel.get("ns") or 0),
                float(base.get("ns") or 0),
            )
        )
    if oco and base:
        lines.append(
            "Breakout OCO versus baseline: net $%.1f versus $%.1f, stress $%.1f versus $%.1f, N/S %.2f versus %.2f."
            % (
                float(oco.get("net_usd") or 0),
                float(base.get("net_usd") or 0),
                float(oco.get("stress_dd_usd") or 0),
                float(base.get("stress_dd_usd") or 0),
                float(oco.get("ns") or 0),
                float(base.get("ns") or 0),
            )
        )
    lines.extend(
        [
            "2024+ refresh is selection-conditioned.",
            "Stance: RESEARCH ONLY.",
            "DSR %s" % DSR_ID,
            "Ledger %s" % LEDGER_ID,
        ]
    )
    report = "\n".join(lines) + "\n"
    (HUB / "SUMMARY.md").write_text(report, encoding="utf-8")
    (HUB / "EMAIL.txt").write_text(report, encoding="utf-8")
    return report


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--stage", choices=["oco", "cancel", "all"], default="all")
    args = parser.parse_args(argv)
    HUB.mkdir(parents=True, exist_ok=True)
    if args.stage == "oco":
        chosen = [variant for variant in VARIANTS if variant["sid"] != "nas100_h4p75_sl60_re2_target_cancel"]
    elif args.stage == "cancel":
        chosen = [variant for variant in VARIANTS if variant["sid"] == "nas100_h4p75_sl60_re2_target_cancel"]
    else:
        chosen = list(VARIANTS)
    try:
        for variant in chosen:
            row = _run_m1_config(_payload(variant))
            print("done", row.get("strategy_id"), row.get("trades"), row.get("net_usd"), row.get("stress_dd_usd"), row.get("ns"), flush=True)
        rows = _load_rows()
        report = write_report(rows)
        if args.stage != "oco":
            best = max(rows, key=lambda row: float(row.get("ns") or 0))
            complete_run(
                LEDGER_ID,
                net_usd=float(best.get("net_usd") or 0),
                stress_dd_usd=float(best.get("stress_dd_usd") or 0),
                ns=float(best.get("ns") or 0),
                trades=int(best.get("trades") or 0),
                notes="target-cancel reclaim versus breakout OCO, 60% stop",
            )
            path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
            lines = []
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.startswith(DSR_ID + ",") and line.endswith("peek_pending"):
                    line = line[: line.rfind("peek_pending")] + "peek_complete"
                lines.append(line)
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        if args.email:
            subject = "potions: NAS100 4h P75 breakout OCO versus 60% stop reclaim" if args.stage == "oco" else "potions: NAS100 4h P75 target-cancel versus breakout OCO"
            send_email(subject=subject, body=report)
        print(report, flush=True)
    except Exception:
        fail_run(LEDGER_ID, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: NAS100 4h P75 target-cancel replay crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
