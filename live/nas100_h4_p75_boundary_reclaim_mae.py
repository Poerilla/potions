"""MAE of NAS100 4-hour P75 boundary-reclaim winners.

Measures how far eventual winners traded back into the P75 range before
continuing. Research only.

  python -m live.nas100_h4_p75_boundary_reclaim_mae --email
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
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
M1_PATH = REPO / "fx" / "nas100_1m.csv"
HUB = REPO / "live" / "state" / "nas100_h4_p75_boundary_reclaim_mae"

BOOKS = [
    {
        "label": "full-range stop, one trade",
        "sid": "nas100_h4p75_E1_R0_boundary_reclaim",
        "hub": REPO / "live" / "state" / "nas100_h4_p75_boundary_reclaim",
        "range_from_entry": True,
    },
    {
        "label": "60% stop, second reclaim after a stop",
        "sid": "nas100_h4p75_E1_R0_boundary_reclaim_sl60_re2",
        "hub": REPO / "live" / "state" / "nas100_h4_p75_boundary_reclaim_stops",
        "range_from_entry": False,
    },
]


def _trades(book: Dict) -> pd.DataFrame:
    hub = Path(book["hub"])
    sid = book["sid"]
    opps = pd.read_csv(hub / "opps" / ("%s.csv" % sid))
    units = pd.read_csv(hub / "audits" / sid / sid / "unit_fills.csv")
    units["trade_id"] = units["trade_id"].astype(str)
    unit_map = units.set_index("trade_id")
    arms: Dict[str, Dict] = {}
    entries: Dict[str, Dict] = {}
    rows: List[Dict] = []
    for rec in opps.itertuples(index=False):
        opp_id = str(rec.opp_id) if pd.notna(rec.opp_id) else ""
        if rec.event == "arm" and opp_id:
            arms[opp_id] = {"side": str(rec.side), "orig_stop": float(rec.stop), "orig_target": float(rec.target)}
        elif rec.event == "entry" and opp_id:
            entries[opp_id] = {"entry_ts": _ts(rec.ts), "entry_price": float(rec.price), "stop": float(rec.stop), "target": float(rec.target)}
        elif rec.event == "exit" and opp_id and opp_id in entries:
            arm = arms[opp_id]
            entry = entries[opp_id]
            side = arm["side"]
            if book["range_from_entry"]:
                rng_lo, rng_hi = _range_from_r0(side, float(entry["stop"]), float(entry["target"]))
            else:
                rng_lo, rng_hi = _range_from_r0(side, float(arm["orig_stop"]), float(arm["orig_target"]))
            unit = unit_map.loc[opp_id]
            rows.append(
                {
                    "trade_id": opp_id,
                    "side": side,
                    "entry_ts": entry["entry_ts"],
                    "exit_ts": _ts(rec.ts),
                    "entry_price": float(entry["entry_price"]),
                    "exit_price": float(rec.price),
                    "exit_reason": str(rec.reason),
                    "stop": float(entry["stop"]),
                    "target": float(entry["target"]),
                    "rng_lo": rng_lo,
                    "rng_hi": rng_hi,
                    "net_usd": float(unit.usd),
                }
            )
    return pd.DataFrame(rows)


def _winner_mae(m1: pd.DataFrame, rec: pd.Series) -> Dict:
    entry_ts = _ts(rec["entry_ts"])
    exit_ts = _ts(rec["exit_ts"])
    # Position is open from the entry bar through the bar before the exit.
    # The exit bar is excluded so a target or stop print is not treated as adverse travel.
    window = m1.loc[entry_ts:exit_ts]
    if exit_ts in window.index and len(window) > 1:
        window = window.iloc[:-1]
    if window.empty:
        window = m1.loc[entry_ts:entry_ts]
    width = float(rec["rng_hi"]) - float(rec["rng_lo"])
    if rec["side"] == "long":
        worst = float(window["low"].min())
        boundary = float(rec["rng_hi"])
        penetration = max(0.0, boundary - worst)
        mae_entry = max(0.0, float(rec["entry_price"]) - worst)
    else:
        worst = float(window["high"].max())
        boundary = float(rec["rng_lo"])
        penetration = max(0.0, worst - boundary)
        mae_entry = max(0.0, worst - float(rec["entry_price"]))
    frac = penetration / width if width > 0 else np.nan
    return {
        "worst_price": worst,
        "penetration_pts": penetration,
        "penetration_frac": frac,
        "mae_from_entry_pts": mae_entry,
        "reentered_range": bool(penetration > 0),
        "bars": int(len(window)),
    }


def _summarize(label: str, winners: pd.DataFrame) -> Dict:
    frac = winners["penetration_frac"]
    return {
        "book": label,
        "winners": int(len(winners)),
        "reentered_range": int(winners["reentered_range"].sum()),
        "never_reentered": int((~winners["reentered_range"]).sum()),
        "median_frac": float(frac.median()) if len(winners) else None,
        "p75_frac": float(frac.quantile(0.75)) if len(winners) else None,
        "p90_frac": float(frac.quantile(0.90)) if len(winners) else None,
        "max_frac": float(frac.max()) if len(winners) else None,
        "past_50": int((frac > 0.50).sum()),
        "past_60": int((frac > 0.60).sum()),
        "median_mae_pts": float(winners["mae_from_entry_pts"].median()) if len(winners) else None,
    }


def run(email: bool = False) -> str:
    HUB.mkdir(parents=True, exist_ok=True)
    m1 = load_m1_csv(M1_PATH)
    summaries = []
    detail_rows = []
    for book in BOOKS:
        trades = _trades(book)
        winners = trades[trades["net_usd"] > 0].copy()
        measured = []
        for rec in winners.itertuples(index=False):
            mae = _winner_mae(m1, pd.Series(rec._asdict()))
            row = {"book": book["label"], **rec._asdict(), **mae}
            measured.append(row)
            detail_rows.append(row)
        frame = pd.DataFrame(measured)
        summaries.append(_summarize(book["label"], frame))
        frame.to_csv(HUB / ("%s_winner_mae.csv" % book["sid"]), index=False)
    pd.DataFrame(detail_rows).to_csv(HUB / "winner_mae.csv", index=False)
    lines = [
        "NAS100 4-hour P75 boundary-reclaim winner MAE",
        "",
        "Research only. Hub: %s" % HUB,
        "Penetration is how far a winner traded back through the broken P75 boundary, as a fraction of the range width.",
        "0 means the winner never re-entered the range. 1 means it reached the opposite side.",
        "The hold window runs from the entry bar through the bar before the exit.",
        "",
    ]
    for row in summaries:
        lines.append(
            "%s: %d winners, %d re-entered the range, %d never did. Median penetration %.0f%%, p75 %.0f%%, p90 %.0f%%, max %.0f%%. Past 50%%: %d. Past 60%%: %d. Median MAE from entry %.1f pts."
            % (
                row["book"],
                row["winners"],
                row["reentered_range"],
                row["never_reentered"],
                100 * row["median_frac"],
                100 * row["p75_frac"],
                100 * row["p90_frac"],
                100 * row["max_frac"],
                row["past_50"],
                row["past_60"],
                row["median_mae_pts"],
            )
        )
    lines.extend(["", "The full-range book is the uncensored read. The 60% stop book cannot show penetration past its stop.", "No live, demo, daemon, or funding change."])
    report = "\n".join(lines) + "\n"
    (HUB / "SUMMARY.md").write_text(report, encoding="utf-8")
    (HUB / "EMAIL.txt").write_text(report, encoding="utf-8")
    (HUB / "summary.json").write_text(json.dumps(summaries, indent=2), encoding="utf-8")
    if email:
        send_email(subject="potions: NAS100 4h P75 boundary reclaim winner MAE", body=report)
    return report


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    report = run(email=args.email)
    full = json.loads((HUB / "summary.json").read_text(encoding="utf-8"))[0]
    log_run(
        run_class="pandas",
        variant_slug="nas100_h4_p75_boundary_reclaim_mae",
        instrument="NAS100",
        hub_path=str(HUB),
        trades=full["winners"],
        notes="winner penetration into the 4h P75 range",
        meta=full,
    )
    print(report, flush=True)


if __name__ == "__main__":
    main()
