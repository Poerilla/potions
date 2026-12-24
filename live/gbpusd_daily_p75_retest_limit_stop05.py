"""GBPUSD daily P75 retest-limit: long-only best variant with SL at 0.5 original R.

Matched winner spec: apr_dec S_0_1_0, cap 3. Also unlimited matched book.

  python -m live.gbpusd_daily_p75_retest_limit_stop05 --email
"""

from __future__ import annotations

import argparse
import csv
import json
import traceback
from pathlib import Path
from typing import Dict, List, Sequence

import pandas as pd

from .gbpusd_daily_p75_retest_limit import (
    BOOKS,
    OUT,
    REFRESH_START,
    SYMBOL,
    load_bars,
    run_one,
)
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run, log_run

DSR = Path(__file__).resolve().parents[1] / "data" / "validation" / "dsr_trial_ledger.csv"
BOOK = BOOKS[0]  # S_0_1_0
KA_NET = 48189.0
KA_STRESS = -11028.0
KA_TRADES = 65


def append_dsr_trial() -> str:
    DSR.parent.mkdir(parents=True, exist_ok=True)
    trial_id = f"TRL-GBPUSD-P75-RETEST-SL05-{pd.Timestamp.utcnow().strftime('%Y%m%d%H%M%S')}"
    row = {
        "trial_id": trial_id,
        "ts": pd.Timestamp.utcnow().isoformat(),
        "family": "daily_p75_retest_limit",
        "instrument": "GBPUSD",
        "hypothesis": (
            "GBPUSD daily P75 retest-limit long-only apr_dec S_0_1_0 cap3 with SL moved to 0.5 original R; "
            "TP stays 1.0 original R; 1 unit; unlimited matched book; KA 65 / 48189 / -11028"
        ),
        "status": "peek_pending",
    }
    new_file = (not DSR.exists()) or DSR.stat().st_size == 0
    with DSR.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=["trial_id", "ts", "family", "instrument", "hypothesis", "status"],
            quoting=csv.QUOTE_MINIMAL,
        )
        if new_file:
            writer.writeheader()
        writer.writerow(row)
    return trial_id


def write_metrics(state_root: Path, sid: str, cap: int, stop_r: float) -> None:
    (state_root / "metrics.json").write_text(
        json.dumps(
            {
                "symbol": SYMBOL,
                "instrument": SYMBOL,
                "strategy_id": sid,
                "variant_slug": sid,
                "quote": "USD",
                "point_value": 100000.0,
                "tick": 0.0001,
                "fee_per_unit": 0.0,
                "book": "S_0_1_0",
                "window": "apr_dec",
                "cap": cap,
                "sides": "long",
                "stop_r": stop_r,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def write_report(rows: List[Dict], ka: Dict, trial_id: str) -> str:
    lines = [
        "# GBPUSD daily P75 retest-limit — long-only 0.5R stop",
        "",
        "Engine+PaperBroker. Frozen spec: long-only `apr_dec S_0_1_0`.",
        "Original R is the P75 range width. Candidate stop is 0.5 original R from the broken edge.",
        "TP2 stays 1.0 original R. Size stays 1 unit. Unlimited matched book is included because cap 3 was selected on the 1.0R-stop tape.",
        f"DSR `{trial_id}`. Refresh split `{REFRESH_START}`.",
        "",
        "## Long-only known answer",
        "",
        (
            f"- Replayed `{ka['strategy_id']}`: trades {int(ka['trades'])} | "
            f"net ${ka['net_usd']:,.0f} | stress ${ka['stress_dd_usd']:,.0f} | "
            f"**N/S {ka['ns']:.2f}** | causality viol {int(ka['causality_violations'])}"
        ),
        "- Banked long-only cap3 remains 65 trades, $48,189 / −$11,028 / N/S 4.37.",
        "",
        "## 0.5R-stop books",
        "",
        "| Cap | Trades | Net | Stress DD | **N/S** | WR % | Refresh net | Causality viol |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        lines.append(
            f"| {r['cap_tag']} | {int(r['trades'])} | ${r['net_usd']:,.0f} | "
            f"${r['stress_dd_usd']:,.0f} | **{r['ns']:.2f}** | {r['win_rate']:.1f}% | "
            f"${r['refresh_net_usd']:,.0f} | {int(r['causality_violations'])} |"
        )
    cap3 = next((r for r in rows if int(r["cap"]) == 3), None)
    stance = "research only"
    if cap3 is not None:
        if float(cap3["ns"]) > float(ka["ns"]) and float(cap3["refresh_net_usd"]) > 0:
            stance = "research only / 0.5R stop improved N/S on this pass, not promoted"
        elif float(cap3["net_usd"]) > 0 and float(cap3["ns"]) > 1:
            stance = "research only / interesting but not promoted"
        else:
            stance = "research only / 0.5R stop did not beat the banked 1.0R-stop book"
    lines += [
        "",
        "## Stance",
        "",
        f"{stance}. Banked close-entry `gbpusd_apr_dec_S_0_1_0` remains the FX daily P75 lead.",
        "Hub: `live/state/gbpusd_daily_p75_retest_limit/`.",
        "",
    ]
    body = "\n".join(lines)
    (OUT / "STOP_05R.md").write_text(body, encoding="utf-8")
    (OUT / "STOP_05R_EMAIL.txt").write_text(body, encoding="utf-8")
    return body


def run() -> Dict:
    trial_id = append_dsr_trial()
    bars, abars, skipped = load_bars()
    ka = run_one(
        "apr_dec",
        True,
        BOOK,
        3,
        bars,
        abars,
        sides="long",
        sid="gbpusd_apr_dec_S_0_1_0_cap3_ka_sl05",
        stop_r=1.0,
    )
    write_metrics(OUT / "states" / ka["strategy_id"], ka["strategy_id"], 3, 1.0)
    print(
        f"{ka['strategy_id']}: trades={ka['trades']} net={ka['net_usd']:.0f} "
        f"ns={ka['ns']:.2f} viol={ka['causality_violations']}",
        flush=True,
    )
    if (
        int(ka["trades"]) != KA_TRADES
        or abs(float(ka["net_usd"]) - KA_NET) > 1.0
        or abs(float(ka["stress_dd_usd"]) - KA_STRESS) > 1.0
        or int(ka["causality_violations"]) != 0
    ):
        raise RuntimeError(
            "long-only known answer failed: trades=%s net=%s stress=%s viol=%s"
            % (ka["trades"], ka["net_usd"], ka["stress_dd_usd"], ka["causality_violations"])
        )

    rows: List[Dict] = []
    for cap, sid in (
        (3, "gbpusd_apr_dec_S_0_1_0_cap3_sl05"),
        (0, "gbpusd_apr_dec_S_0_1_0_unlim_sl05"),
    ):
        row = run_one(
            "apr_dec",
            True,
            BOOK,
            cap,
            bars,
            abars,
            sides="long",
            sid=sid,
            stop_r=0.5,
        )
        write_metrics(OUT / "states" / row["strategy_id"], row["strategy_id"], cap, 0.5)
        rows.append(row)
        print(
            f"{row['strategy_id']}: trades={row['trades']} net={row['net_usd']:.0f} "
            f"ns={row['ns']:.2f} viol={row['causality_violations']}",
            flush=True,
        )
        log_run(
            run_class="broker_like",
            variant_slug=row["strategy_id"],
            instrument=SYMBOL,
            hub_path=str(OUT / "states" / row["strategy_id"]),
            net_usd=row["net_usd"],
            stress_dd_usd=row["stress_dd_usd"],
            close_mtm_dd_usd=row["closed_dd_usd"],
            ns=row["ns"],
            trades=row["trades"],
            dsr_trial_id=trial_id,
            notes="GBPUSD daily P75 retest-limit 0.5R stop",
            meta={"window": "apr_dec", "book": "S_0_1_0", "cap": cap, "sides": "long", "stop_r": 0.5},
        )
    body = write_report(rows, ka, trial_id)
    return {"rows": rows, "ka": ka, "body": body, "trial_id": trial_id, "skipped": skipped}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)
    email = not args.no_email

    run_id = begin_run(
        run_class="broker_like",
        variant_slug="gbpusd_daily_p75_retest_limit_sl05",
        instrument=SYMBOL,
        hub_path=str(OUT),
        engine="Engine+PaperBroker(daily_p75_retest_limit)",
    )
    try:
        res = run()
        cap3 = next(r for r in res["rows"] if int(r["cap"]) == 3)
        complete_run(
            run_id,
            net_usd=float(cap3["net_usd"]),
            stress_dd_usd=float(cap3["stress_dd_usd"]),
            close_mtm_dd_usd=float(cap3["closed_dd_usd"]),
            ns=float(cap3["ns"]),
            trades=int(cap3["trades"]),
            meta={"best": cap3["strategy_id"], "dsr_trial_id": res["trial_id"], "n_books": len(res["rows"])},
        )
        if email:
            rid = send_email(
                subject="potions: GBPUSD daily P75 retest-limit 0.5R stop complete",
                body=res["body"],
                to=args.to,
            )
            print(f"email sent: {rid}", flush=True)
        print("done", flush=True)
        return 0
    except Exception:
        err = traceback.format_exc()
        print(err, flush=True)
        try:
            fail_run(run_id, notes=err[-4000:])
        except Exception:
            pass
        try:
            send_email(
                subject="potions: GBPUSD daily P75 retest-limit 0.5R stop FAILED",
                body=err[-4000:],
                to=args.to,
            )
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
