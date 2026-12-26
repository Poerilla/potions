"""NAS100 4-hour P75 delayed-entry screen with time controls.

Research only. Reentry stays off. Risk budget is 10 units times range width.

  python -m live.nas100_h4_p75_delayed_entry --email --workers 1
"""

from __future__ import annotations

import argparse
import json
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from .mtf_entry_research import _run_m1_config
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "nas100_h4_p75_delayed_entry"
M1_PATH = REPO / "fx" / "nas100_1m.csv"
DSR_ID = "TRL-NAS100-H4P75-DELAYED-ENTRY-20261226"
TICK = 0.25

VARIANTS = [
    {"sid": "nas100_h4p75_E0_R0_budget10", "entry_model": "E0", "delay_mode": "", "penetration_frac": 0.0, "delay_minutes": 0, "qty": 10},
    {"sid": "nas100_h4p75_delay10", "entry_model": "E1", "delay_mode": "penetration", "penetration_frac": 0.10, "delay_minutes": 0, "qty": 10},
    {"sid": "nas100_h4p75_delay10_time", "entry_model": "E1", "delay_mode": "time", "penetration_frac": 0.0, "delay_minutes": 832, "qty": 10},
    {"sid": "nas100_h4p75_delay20", "entry_model": "E1", "delay_mode": "penetration", "penetration_frac": 0.20, "delay_minutes": 0, "qty": 10},
    {"sid": "nas100_h4p75_delay20_time", "entry_model": "E1", "delay_mode": "time", "penetration_frac": 0.0, "delay_minutes": 1052, "qty": 10},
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
        "max_contracts": 20,
        "audit_root": str(HUB / "audits"),
        "config": {
            "parent": "h4_p75",
            "exec_timeframe": "1m",
            "pattern_id": "",
            "entry_model": variant["entry_model"],
            "risk_model": "R0",
            "sides": "both",
            "max_trades_per_range": 1,
            "qty": variant["qty"],
            "tick": TICK,
            "pattern_cache": "",
            "opportunity_log": str(HUB / "opps" / ("%s.csv" % sid)),
            "reentry_after_stop": False,
            "delay_mode": variant["delay_mode"],
            "penetration_frac": variant["penetration_frac"],
            "delay_minutes": variant["delay_minutes"],
            "risk_budget_units": 10,
            "max_qty": 20,
        },
    }


def write_report(rows: List[Dict], ledger_id: str) -> str:
    by_id = {r["strategy_id"]: r for r in rows}
    lines = [
        "NAS100 4-hour P75 delayed-entry screen",
        "",
        "Research only. Hub: %s" % HUB,
        "Reentry off. Risk budget 10 units times range width. Original stop and target.",
        "",
        "Book | Trades | Net | Stress | N/S | Exp/opp | Refresh | Causality",
    ]
    for variant in VARIANTS:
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
    d10 = by_id["nas100_h4p75_delay10"]
    t10 = by_id["nas100_h4p75_delay10_time"]
    d20 = by_id["nas100_h4p75_delay20"]
    t20 = by_id["nas100_h4p75_delay20_time"]
    beat10 = float(d10.get("exp_per_opp") or 0) > float(t10.get("exp_per_opp") or 0) and float(d10.get("ns") or 0) > float(t10.get("ns") or 0)
    beat20 = float(d20.get("exp_per_opp") or 0) > float(t20.get("exp_per_opp") or 0) and float(d20.get("ns") or 0) > float(t20.get("ns") or 0)
    lines.extend(
        [
            "",
            "10%% delay beats its time control on expectancy and N/S: %s." % ("yes" if beat10 else "no"),
            "20%% delay beats its time control on expectancy and N/S: %s." % ("yes" if beat20 else "no"),
            "Scale-in stays untested until this control comparison is read.",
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
        variant_slug="nas100_h4_p75_delayed_entry",
        instrument="NAS100",
        hub_path=str(HUB),
        dsr_trial_id=DSR_ID,
        notes="delayed entry versus time control, reentry off",
    )
    try:
        payloads = [_payload(v) for v in VARIANTS]
        rows = []
        if args.workers <= 1:
            for payload in payloads:
                row = _run_m1_config(payload)
                rows.append(row)
                print("done", row.get("strategy_id"), row.get("trades"), row.get("net_usd"), row.get("ns"), flush=True)
        else:
            with ProcessPoolExecutor(max_workers=args.workers) as pool:
                futs = [pool.submit(_run_m1_config, payload) for payload in payloads]
                for fut in as_completed(futs):
                    row = fut.result()
                    rows.append(row)
                    print("done", row.get("strategy_id"), row.get("trades"), row.get("net_usd"), row.get("ns"), flush=True)
        report = write_report(rows, ledger_id)
        best = max(rows, key=lambda r: float(r.get("ns") or 0))
        complete_run(
            ledger_id,
            net_usd=float(best.get("net_usd") or 0),
            stress_dd_usd=float(best.get("stress_dd_usd") or 0),
            ns=float(best.get("ns") or 0),
            trades=int(best.get("trades") or 0),
            notes="NAS100 4h P75 delayed entry versus time control",
        )
        if args.email:
            send_email(subject="potions: NAS100 4h P75 delayed-entry screen", body=report)
        print(report, flush=True)
    except Exception:
        fail_run(ledger_id, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: NAS100 4h P75 delayed-entry screen crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
