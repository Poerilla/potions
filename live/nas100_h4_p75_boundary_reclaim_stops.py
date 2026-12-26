"""NAS100 4-hour P75 boundary-reclaim stop and reentry screen.

Research only. Compares 50% and 60% range stops, with and without one
second reclaim after a stop, against the banked full-range one-trade book.

  python -m live.nas100_h4_p75_boundary_reclaim_stops --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import pandas as pd

from .mtf_entry_research import _run_m1_config
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "nas100_h4_p75_boundary_reclaim_stops"
BASE_HUB = REPO / "live" / "state" / "nas100_h4_p75_boundary_reclaim"
M1_PATH = REPO / "fx" / "nas100_1m.csv"
TICK = 0.25
FEE = 0.0
DSR_ID = "TRL-NAS100-H4P75-STOP-REENTRY-20261226"

VARIANTS = [
    {"sid": "nas100_h4p75_E1_R0_boundary_reclaim_sl50", "stop_frac": 0.50, "reentry": False, "cap": 1},
    {"sid": "nas100_h4p75_E1_R0_boundary_reclaim_sl60", "stop_frac": 0.60, "reentry": False, "cap": 1},
    {"sid": "nas100_h4p75_E1_R0_boundary_reclaim_re2", "stop_frac": 1.00, "reentry": True, "cap": 1},
    {"sid": "nas100_h4p75_E1_R0_boundary_reclaim_sl50_re2", "stop_frac": 0.50, "reentry": True, "cap": 1},
    {"sid": "nas100_h4p75_E1_R0_boundary_reclaim_sl60_re2", "stop_frac": 0.60, "reentry": True, "cap": 1},
]


def _payload(spec: Dict) -> Dict:
    sid = spec["sid"]
    return {
        "symbol": "NAS100",
        "sid": sid,
        "state_root": str(HUB / "states" / sid),
        "m1": str(M1_PATH),
        "tick": TICK,
        "fee": FEE,
        "audit_root": str(HUB / "audits"),
        "config": {
            "parent": "h4_p75",
            "exec_timeframe": "1m",
            "pattern_id": "boundary_reclaim",
            "entry_model": "E1",
            "risk_model": "R0",
            "sides": "both",
            "max_trades_per_range": int(spec["cap"]),
            "qty": 1,
            "tick": TICK,
            "pattern_cache": "",
            "opportunity_log": str(HUB / "opps" / ("%s.csv" % sid)),
            "stop_frac": float(spec["stop_frac"]),
            "reentry_after_stop": bool(spec["reentry"]),
        },
    }


def _baseline() -> Dict:
    path = BASE_HUB / "states" / "nas100_h4p75_E1_R0_boundary_reclaim" / "metrics.json"
    row = json.loads(path.read_text(encoding="utf-8"))
    row["stop_frac"] = 1.0
    row["reentry_after_stop"] = False
    row["label"] = "full stop, one trade"
    return row


def _improves(base: Dict, row: Dict) -> bool:
    return float(row.get("net_usd") or 0) > float(base.get("net_usd") or 0) and float(row.get("ns") or 0) > float(base.get("ns") or 0)


def write_report(base: Dict, rows: List[Dict]) -> str:
    improved = [r for r in rows if r.get("status") == "complete" and _improves(base, r)]
    if improved:
        best = max(improved, key=lambda r: (float(r.get("ns") or 0), float(r.get("net_usd") or 0)))
        stance = "RESEARCH CANDIDATE only. %s raises both net and N/S versus the full-range one-trade book; unpromoted." % best["strategy_id"]
    else:
        stance = "BASELINE RETAIN. No stop or reentry variant raises both net and N/S versus the full-range one-trade book."
    lines = [
        "NAS100 4-hour P75 boundary reclaim stop and reentry screen",
        "",
        "Research only. Hub: %s" % HUB,
        "Baseline full-range stop, one trade: %s trades, net $%.1f, stress $%.1f, N/S %.2f, exp/opp $%.2f, refresh $%.1f."
        % (base.get("trades"), float(base.get("net_usd") or 0), float(base.get("stress_dd_usd") or 0), float(base.get("ns") or 0), float(base.get("exp_per_opp") or 0), float(base.get("refresh_net_usd") or 0)),
        "Stop fraction is measured from the broken boundary. Target stays the original 1R.",
        "Second reclaim is allowed only after a stop, same range, same side, later bar.",
        "",
        "Variant | Stop | Reentry | Trades | Net | Stress | N/S | Exp/opp | Refresh | Causality",
    ]
    for row in rows:
        lines.append(
            "%s | %.2f | %s | %s | $%.1f | $%.1f | %.2f | $%.2f | $%.1f | %s"
            % (
                row.get("strategy_id"),
                float(row.get("stop_frac") or 0),
                "yes" if row.get("reentry_after_stop") else "no",
                row.get("trades"),
                float(row.get("net_usd") or 0),
                float(row.get("stress_dd_usd") or 0),
                float(row.get("ns") or 0),
                float(row.get("exp_per_opp") or 0),
                float(row.get("refresh_net_usd") or 0),
                row.get("causality_violations"),
            )
        )
    lines.extend(["", "2024+ refresh is selection-conditioned.", "Stance: %s" % stance, "DSR %s" % DSR_ID])
    report = "\n".join(lines) + "\n"
    (HUB / "SUMMARY.md").write_text(report, encoding="utf-8")
    (HUB / "EMAIL.txt").write_text(report, encoding="utf-8")
    pd.DataFrame(rows).to_csv(HUB / "summary.csv", index=False)
    return report


def _mark_dsr(status: str) -> None:
    path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
    lines = path.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if line.startswith(DSR_ID + ",") and line.rstrip().endswith("peek_pending"):
            line = line[: line.rfind("peek_pending")] + status
        out.append(line)
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def run(email: bool = False, workers: int = 2) -> List[Dict]:
    HUB.mkdir(parents=True, exist_ok=True)
    (HUB / "run_manifest.json").write_text(
        json.dumps({"family": "nas100_h4_p75_boundary_reclaim_stops", "dsr": DSR_ID, "variants": VARIANTS, "preflight": str(HUB / "PREFLIGHT.md")}, indent=2),
        encoding="utf-8",
    )
    payloads = [_payload(spec) for spec in VARIANTS]
    rows: List[Dict] = []
    if workers <= 1:
        for payload, spec in zip(payloads, VARIANTS):
            row = _run_m1_config(payload)
            row["stop_frac"] = spec["stop_frac"]
            row["reentry_after_stop"] = spec["reentry"]
            rows.append(row)
            print("done", spec["sid"], row.get("trades"), row.get("net_usd"), row.get("ns"), flush=True)
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_run_m1_config, payload): spec for payload, spec in zip(payloads, VARIANTS)}
            for fut in as_completed(futs):
                spec = futs[fut]
                row = fut.result()
                row["stop_frac"] = spec["stop_frac"]
                row["reentry_after_stop"] = spec["reentry"]
                rows.append(row)
                print("done", spec["sid"], row.get("trades"), row.get("net_usd"), row.get("ns"), flush=True)
    order = {spec["sid"]: i for i, spec in enumerate(VARIANTS)}
    rows.sort(key=lambda r: order.get(str(r.get("strategy_id")), 99))
    report = write_report(_baseline(), rows)
    _mark_dsr("peek_complete")
    if email:
        send_email(subject="potions: NAS100 4h P75 stop and reentry screen", body=report)
    return rows


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args(argv)
    rid = begin_run(
        run_class="broker_like",
        variant_slug="nas100_h4_p75_boundary_reclaim_stops",
        instrument="NAS100",
        hub_path=str(HUB),
        dsr_trial_id=DSR_ID,
        meta={"variants": [v["sid"] for v in VARIANTS]},
    )
    try:
        rows = run(email=args.email, workers=args.workers)
        best = max(rows, key=lambda r: float(r.get("ns") or -1e18))
        complete_run(rid, net_usd=best.get("net_usd"), stress_dd_usd=best.get("stress_dd_usd"), ns=best.get("ns"), trades=best.get("trades"), notes="NAS100 4h P75 stop and reentry screen")
        print("wrote", HUB, flush=True)
    except Exception:
        fail_run(rid, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: NAS100 4h P75 stop and reentry screen crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
