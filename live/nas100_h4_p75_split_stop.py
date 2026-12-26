"""NAS100 4-hour P75 two-contract split-stop reclaim.

Research only. One contract stops at 28% of the range, the other at 60%.
One re-entry uses the same two-contract mechanics.

  python -m live.nas100_h4_p75_split_stop --email
"""

from __future__ import annotations

import argparse
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from .mtf_entry_research import _run_m1_config
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "nas100_h4_p75_split_stop"
M1_PATH = REPO / "fx" / "nas100_1m.csv"
DSR_ID = "TRL-NAS100-H4P75-SPLIT-STOP-20261226"
TICK = 0.25

VARIANTS = [
    {"sid": "nas100_h4p75_sl60_qty2_re2", "split": ""},
    {"sid": "nas100_h4p75_sl28_sl60_qty2_re2", "split": "0.28,0.60"},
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
        "max_contracts": 2,
        "audit_root": str(HUB / "audits"),
        "config": {
            "parent": "h4_p75",
            "exec_timeframe": "1m",
            "pattern_id": "boundary_reclaim",
            "entry_model": "E1",
            "risk_model": "R0",
            "sides": "both",
            "max_trades_per_range": 1,
            "qty": 2,
            "tick": TICK,
            "pattern_cache": "",
            "opportunity_log": str(HUB / "opps" / ("%s.csv" % sid)),
            "stop_frac": 0.60,
            "reentry_after_stop": True,
            "split_stop_fracs": variant["split"],
        },
    }


def write_report(rows: List[Dict], ledger_id: str) -> str:
    by_id = {row["strategy_id"]: row for row in rows}
    base = by_id["nas100_h4p75_sl60_qty2_re2"]
    split = by_id["nas100_h4p75_sl28_sl60_qty2_re2"]
    lines = [
        "NAS100 4-hour P75 two-contract split-stop reclaim",
        "",
        "Research only. Hub: %s" % HUB,
        "Each entry is 2 contracts. One re-entry uses the same contract mechanics.",
        "Split book: one stop at 28% of the range, one stop at 60%. Both target the original 1R.",
        "",
        "Book | Trades | Units | Net | Stress | N/S | Exp/opp | Refresh | Causality",
    ]
    for variant in VARIANTS:
        row = by_id[variant["sid"]]
        lines.append(
            "%s | %s | %s | $%.1f | $%.1f | %.2f | $%.2f | $%.1f | %s"
            % (
                variant["sid"],
                row.get("trades"),
                row.get("units"),
                float(row.get("net_usd") or 0),
                float(row.get("stress_dd_usd") or 0),
                float(row.get("ns") or 0),
                float(row.get("exp_per_opp") or 0),
                float(row.get("refresh_net_usd") or 0),
                row.get("causality_violations"),
            )
        )
    beat = float(split.get("ns") or 0) > float(base.get("ns") or 0) and float(split.get("net_usd") or 0) > float(base.get("net_usd") or 0)
    lines.extend(
        [
            "",
            "Split stop beats the two-contract 60 percent book on net and N/S: %s." % ("yes" if beat else "no"),
            "Split refresh net $%.1f versus baseline refresh net $%.1f."
            % (float(split.get("refresh_net_usd") or 0), float(base.get("refresh_net_usd") or 0)),
            "2024+ refresh is selection-conditioned.",
            "Stance: RESEARCH ONLY.",
            "DSR %s" % DSR_ID,
            "Ledger %s" % ledger_id,
        ]
    )
    report = "\n".join(lines) + "\n"
    (HUB / "SUMMARY.md").write_text(report, encoding="utf-8")
    (HUB / "EMAIL.txt").write_text(report, encoding="utf-8")
    return report


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    HUB.mkdir(parents=True, exist_ok=True)
    ledger_id = begin_run(
        run_class="broker_like",
        variant_slug="nas100_h4_p75_split_stop",
        instrument="NAS100",
        hub_path=str(HUB),
        dsr_trial_id=DSR_ID,
        notes="two-contract reclaim, 28% and 60% stops, same re-entry",
    )
    try:
        rows = []
        for variant in VARIANTS:
            row = _run_m1_config(_payload(variant))
            rows.append(row)
            print("done", row.get("strategy_id"), row.get("trades"), row.get("units"), row.get("net_usd"), row.get("ns"), flush=True)
        report = write_report(rows, ledger_id)
        best = max(rows, key=lambda row: float(row.get("ns") or 0))
        complete_run(
            ledger_id,
            net_usd=float(best.get("net_usd") or 0),
            stress_dd_usd=float(best.get("stress_dd_usd") or 0),
            ns=float(best.get("ns") or 0),
            trades=int(best.get("trades") or 0),
            notes="NAS100 4h P75 split-stop reclaim",
        )
        path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
        lines = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith(DSR_ID + ",") and line.endswith("peek_pending"):
                line = line[: line.rfind("peek_pending")] + "peek_complete"
            lines.append(line)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        if args.email:
            send_email(subject="potions: NAS100 4h P75 split-stop reclaim", body=report)
        print(report, flush=True)
    except Exception:
        fail_run(ledger_id, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: NAS100 4h P75 split-stop reclaim crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
