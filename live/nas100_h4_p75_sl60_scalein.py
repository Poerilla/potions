"""NAS100 4-hour P75 60% stop risk-neutral scale-in sweep.

Research only. Reentry stays off. The 10% delayed entry is the price control.

  python -m live.nas100_h4_p75_sl60_scalein --email --workers 1
"""

from __future__ import annotations

import argparse
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from .mtf_entry_research import _run_m1_config
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "nas100_h4_p75_sl60_scalein"
M1_PATH = REPO / "fx" / "nas100_1m.csv"
DSR_ID = "TRL-NAS100-H4P75-SL60-SCALEIN-20261226"
TICK = 0.25

VARIANTS = [
    {"sid": "nas100_h4p75_sl60_boundary", "pattern_id": "boundary_reclaim", "scale_adds": "", "delay_mode": "", "penetration_frac": 0.0},
    {"sid": "nas100_h4p75_sl60_add10", "pattern_id": "boundary_reclaim", "scale_adds": "0.10", "delay_mode": "", "penetration_frac": 0.0},
    {"sid": "nas100_h4p75_sl60_add20", "pattern_id": "boundary_reclaim", "scale_adds": "0.20", "delay_mode": "", "penetration_frac": 0.0},
    {"sid": "nas100_h4p75_sl60_add10_20", "pattern_id": "boundary_reclaim", "scale_adds": "0.10,0.20", "delay_mode": "", "penetration_frac": 0.0},
    {"sid": "nas100_h4p75_sl60_delay10", "pattern_id": "", "scale_adds": "", "delay_mode": "penetration", "penetration_frac": 0.10},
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
        "max_contracts": 60,
        "audit_root": str(HUB / "audits"),
        "config": {
            "parent": "h4_p75",
            "exec_timeframe": "1m",
            "pattern_id": variant["pattern_id"],
            "entry_model": "E1",
            "risk_model": "R0",
            "sides": "both",
            "max_trades_per_range": 1,
            "qty": 1,
            "tick": TICK,
            "pattern_cache": "",
            "opportunity_log": str(HUB / "opps" / ("%s.csv" % sid)),
            "stop_frac": 0.60,
            "reentry_after_stop": False,
            "scale_adds": variant["scale_adds"],
            "scale_budget_units": 10,
            "max_qty": 20,
            "delay_mode": variant["delay_mode"],
            "penetration_frac": variant["penetration_frac"],
        },
    }


def write_report(rows: List[Dict], ledger_id: str) -> str:
    by_id = {row["strategy_id"]: row for row in rows}
    base = by_id["nas100_h4p75_sl60_boundary"]
    delay = by_id["nas100_h4p75_sl60_delay10"]
    lines = [
        "NAS100 4-hour P75 60% stop scale-in sweep",
        "",
        "Research only. Hub: %s" % HUB,
        "Reentry off. Budget is 10 units times the boundary-to-60%-stop distance.",
        "The 10% delayed entry is the explicit price control. It uses the same stop, target, and budget.",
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
    lines.append("")
    for variant in VARIANTS[1:4]:
        row = by_id[variant["sid"]]
        beat_base = float(row.get("ns") or 0) > float(base.get("ns") or 0) and float(row.get("exp_per_opp") or 0) > float(base.get("exp_per_opp") or 0)
        beat_delay = float(row.get("ns") or 0) > float(delay.get("ns") or 0) and float(row.get("exp_per_opp") or 0) > float(delay.get("exp_per_opp") or 0)
        lines.append("%s beats boundary-only on N/S and expectancy: %s." % (variant["sid"], "yes" if beat_base else "no"))
        lines.append("%s beats the 10%% delayed entry on N/S and expectancy: %s." % (variant["sid"], "yes" if beat_delay else "no"))
    lines.extend(
        [
            "",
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
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args(argv)
    HUB.mkdir(parents=True, exist_ok=True)
    ledger_id = begin_run(
        run_class="broker_like",
        variant_slug="nas100_h4_p75_sl60_scalein",
        instrument="NAS100",
        hub_path=str(HUB),
        dsr_trial_id=DSR_ID,
        notes="60% stop scale-in sweep with 10% delayed-entry control",
    )
    try:
        payloads = [_payload(variant) for variant in VARIANTS]
        rows = []
        if args.workers <= 1:
            for payload in payloads:
                row = _run_m1_config(payload)
                rows.append(row)
                print("done", row.get("strategy_id"), row.get("trades"), row.get("units"), row.get("net_usd"), row.get("ns"), flush=True)
        else:
            with ProcessPoolExecutor(max_workers=args.workers) as pool:
                futs = [pool.submit(_run_m1_config, payload) for payload in payloads]
                for fut in as_completed(futs):
                    row = fut.result()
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
            notes="NAS100 4h P75 60% stop scale-in sweep with 10% delay control",
        )
        path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
        lines = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith(DSR_ID + ",") and line.endswith("peek_pending"):
                line = line[: line.rfind("peek_pending")] + "peek_complete"
            lines.append(line)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        if args.email:
            send_email(subject="potions: NAS100 4h P75 60% stop scale-in sweep", body=report)
        print(report, flush=True)
    except Exception:
        fail_run(ledger_id, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: NAS100 4h P75 60% stop scale-in sweep crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
