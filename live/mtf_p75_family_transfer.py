"""Frozen P75 entry-family transfer across instruments and parents.

Research only. Reads the frozen geometry choice from the hub, then runs
E0, that geometry book, and H1 EMA 400 confirmation.

  python -m live.mtf_p75_family_transfer --email --workers 1
"""

from __future__ import annotations

import argparse
import json
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from .mtf_entry_research import UNIVERSE, _run_m1_config
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "mtf_p75_family_transfer"
DSR_ID = "TRL-MTF-P75-FAMILY-TRANSFER-20261226"
SYMBOLS = ("XAUUSD", "XAGUSD", "NAS100", "SPX500", "US30", "EURUSD", "GBPUSD", "USDJPY", "AUDJPY")
PARENTS = ("hourly_p75", "h4_p75", "daily_p75")
PARENT_TAG = {"hourly_p75": "h1", "h4_p75": "h4", "daily_p75": "d1"}


def _spec(symbol: str) -> Dict:
    return next(row for row in UNIVERSE if row["symbol"] == symbol)


def _frozen() -> Dict:
    path = HUB / "FROZEN.json"
    if not path.exists():
        raise SystemExit("FROZEN.json is missing; freeze the geometry book after the scale-in sweep")
    return json.loads(path.read_text(encoding="utf-8"))


def _books(frozen: Dict) -> List[Dict]:
    geometry = {
        "tag": "geometry",
        "pattern_id": frozen["pattern_id"],
        "entry_model": "E1",
        "stop_frac": float(frozen["stop_frac"]),
        "delay_mode": frozen.get("delay_mode") or "",
        "penetration_frac": float(frozen.get("penetration_frac") or 0),
        "h1_ema_n": None,
    }
    return [
        {"tag": "e0", "pattern_id": "", "entry_model": "E0", "stop_frac": 1.0, "delay_mode": "", "penetration_frac": 0.0, "h1_ema_n": None},
        geometry,
        {"tag": "h1ema400", "pattern_id": "h1_ema_lag", "entry_model": "E1", "stop_frac": 1.0, "delay_mode": "", "penetration_frac": 0.0, "h1_ema_n": 400},
    ]


def _payload(symbol: str, parent: str, book: Dict) -> Dict:
    spec = _spec(symbol)
    sid = "%s_%s_%s" % (symbol.lower(), PARENT_TAG[parent], book["tag"])
    config = {
        "parent": parent,
        "exec_timeframe": "1m",
        "pattern_id": book["pattern_id"],
        "entry_model": book["entry_model"],
        "risk_model": "R0",
        "sides": "both",
        "max_trades_per_range": 1,
        "qty": 1,
        "tick": float(spec["tick"]),
        "pattern_cache": "",
        "opportunity_log": str(HUB / "opps" / ("%s.csv" % sid)),
        "stop_frac": book["stop_frac"],
        "reentry_after_stop": False,
        "delay_mode": book["delay_mode"],
        "penetration_frac": book["penetration_frac"],
        "h1_ema_n": book["h1_ema_n"] or 400,
    }
    return {
        "symbol": symbol,
        "sid": sid,
        "state_root": str(HUB / "states" / sid),
        "m1": str(spec["m1"]),
        "tick": float(spec["tick"]),
        "fee": float(spec["fee"]),
        "max_contracts": 1,
        "audit_root": str(HUB / "audits"),
        "config": config,
    }


def write_report(rows: List[Dict], frozen: Dict, ledger_id: str) -> str:
    by_id = {row["strategy_id"]: row for row in rows}
    lines = [
        "P75 entry-family transfer",
        "",
        "Research only. Hub: %s" % HUB,
        "Frozen geometry: %s" % frozen.get("label"),
        "Timeframe family: completed H1 EMA 400 lag, original stop.",
        "JPY nets are quote units. N/S is the cross-instrument comparison.",
        "",
        "Cell | E0 N/S | Geometry N/S | H1 EMA400 N/S | Geometry transfers | H1 EMA transfers",
    ]
    geometry_hits = 0
    ema_hits = 0
    cells = 0
    for symbol in SYMBOLS:
        for parent in PARENTS:
            tag = PARENT_TAG[parent]
            e0 = by_id["%s_%s_e0" % (symbol.lower(), tag)]
            geo = by_id["%s_%s_geometry" % (symbol.lower(), tag)]
            ema = by_id["%s_%s_h1ema400" % (symbol.lower(), tag)]
            geo_ok = float(geo.get("ns") or 0) > float(e0.get("ns") or 0) and float(geo.get("exp_per_opp") or 0) > float(e0.get("exp_per_opp") or 0)
            ema_ok = float(ema.get("ns") or 0) > float(e0.get("ns") or 0) and float(ema.get("exp_per_opp") or 0) > float(e0.get("exp_per_opp") or 0)
            geometry_hits += int(geo_ok)
            ema_hits += int(ema_ok)
            cells += 1
            lines.append(
                "%s %s | %.2f | %.2f | %.2f | %s | %s"
                % (symbol, parent, float(e0.get("ns") or 0), float(geo.get("ns") or 0), float(ema.get("ns") or 0), "yes" if geo_ok else "no", "yes" if ema_ok else "no")
            )
    lines.extend(
        [
            "",
            "Geometry transfers on %s of %s cells." % (geometry_hits, cells),
            "H1 EMA 400 transfers on %s of %s cells." % (ema_hits, cells),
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
    frozen = _frozen()
    ledger_id = begin_run(
        run_class="sweep",
        variant_slug="mtf_p75_family_transfer",
        instrument="MULTI",
        hub_path=str(HUB),
        dsr_trial_id=DSR_ID,
        notes="frozen geometry and H1 EMA 400 transfer",
    )
    try:
        payloads = [_payload(symbol, parent, book) for symbol in SYMBOLS for parent in PARENTS for book in _books(frozen)]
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
        report = write_report(rows, frozen, ledger_id)
        complete_run(ledger_id, notes="P75 family transfer complete")
        path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
        lines = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith(DSR_ID + ",") and line.endswith("peek_pending"):
                line = line[: line.rfind("peek_pending")] + "peek_complete"
            lines.append(line)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        if args.email:
            send_email(subject="potions: P75 entry-family transfer", body=report)
        print(report, flush=True)
    except Exception:
        fail_run(ledger_id, notes=traceback.format_exc()[-2000:])
        if args.email:
            send_email(subject="potions: P75 entry-family transfer crashed", body=traceback.format_exc()[-2500:])
        raise


if __name__ == "__main__":
    main()
