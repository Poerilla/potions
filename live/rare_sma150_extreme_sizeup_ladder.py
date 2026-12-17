"""NQ/MNQ rare SMA150 gate — moderate→extreme size ladder on prior-opposed.

Emails how the SMA150 gate lifts N/S and PF vs the leading prior-opposed book,
then brokers the **rare-only** sleeve at escalating sizes (base 5 → stress-matched
moderate → 2×/4×/8×/16× of base) with no annual trade cap.

Full base-book overlays at extreme sizes are intentionally not run here (margin /
artifact cost); rare-only isolates the gate economics. Paper/research only.
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import pandas as pd

from .notify_email import send_email
from .nq_v2b_prior_opposed_replay import run as run_prior_opposed_replay
from .prior_opposed_causal_deep_check import load_campaigns, load_rth_daily, score
from .rare_prior_session_sma150_retest_prior_opposed import (
    CONDITION,
    DATASETS,
    REPLAY_CONFIG,
    REPO,
    build_session_feature_gate,
)
from .rare_prior_session_sma150_sizeup_experiment import risk_normalized_sizing
from .run_ledger import begin_run, complete_run, fail_run

HUB_PARENT = REPO / "live" / "state" / "rare_prior_session_sma150_retest_prior_opposed"
OUT = HUB_PARENT / "extreme_sizeup_ladder"
BASE_ENTRY = 5

# Moderate = stress-matched from known sizeup experiment; extreme = multiples of base 5.
LADDER_MULTS = (1, 2, 4, 8, 16)  # × base 5 → 5,10,20,40,80

SELECTED = {
    "mnq": HUB_PARENT / "selected_campaigns_mnq_refresh_20261114.csv",
    "nq": HUB_PARENT / "selected_campaigns_nq_extended_2010_2026.csv",
}

BASE_SUMMARY = {
    "mnq": REPO
    / "live/state/mnq_v2b_prior_opposed_stpmc_resting_limit_through_20261114/summary.csv",
    "nq": REPO
    / "live/state/nq_v2b_prior_opposed_stpmc_resting_limit_through_20261011/summary.csv",
}
# Prefer extended NQ if present
_NQ_EXT = REPO / "live/state/prior_opposed_causal_deep_check/nq_extended_2010_2026"
RARE_REPLAY_SUMMARY = {
    "mnq": HUB_PARENT / "replays/mnq/summary.csv",
    "nq": HUB_PARENT / "replays/nq/summary.csv",
}


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _book_shape(entry_qty: int) -> Tuple[int, int, int]:
    entry_qty = max(1, int(entry_qty))
    scale = max(1, int(math.floor(entry_qty / 5.0 + 0.5)))
    while 2 * scale > entry_qty and scale > 1:
        scale -= 1
    if 2 * scale > entry_qty:
        return 0, 0, entry_qty
    return scale, scale, entry_qty - 2 * scale


def _read_summary(path: Path) -> Dict[str, float]:
    df = pd.read_csv(path)
    row = df.iloc[0]
    def get(*names, default=0.0):
        for n in names:
            if n in row.index and pd.notna(row[n]):
                return float(row[n])
        return float(default)

    return {
        "net_usd": get("net_usd"),
        "stress_dd_usd": get("intrabar_stress_dd_usd", "stress_dd_usd"),
        "ns": get("net_over_stress", "ns"),
        "win_rate_pct": get("win_rate_pct", "win_rate"),
        "profit_factor": get("profit_factor"),
        "trades": get("trades", "campaigns"),
    }


def _gate_overrides(market: str, entry_qty: int) -> Dict[str, Dict[str, object]]:
    dataset_key = REPLAY_CONFIG[market]["source_dataset"]
    dataset = next(d for d in DATASETS if d.key == dataset_key)
    gate = build_session_feature_gate(load_rth_daily(dataset.rth_daily_path))
    eligible = gate[gate["eligible"].astype(bool) & gate["causal"].astype(bool)]
    tp1, tp2, _runner = _book_shape(entry_qty)
    overrides: Dict[str, Dict[str, object]] = {}
    for row in eligible.itertuples(index=False):
        overrides[str(row.session_date)] = {
            "entry_qty": entry_qty,
            "tp1_qty": tp1,
            "tp2_qty": tp2,
            "available_at_ts": str(row.feature_available_at),
            "feature_session_date": str(row.feature_session_date),
            "feature": CONDITION,
            "policy": "extreme_sizeup_ladder",
        }
    return overrides


def _lift_from_selected(market: str, base: Mapping[str, float]) -> Dict[str, object]:
    """Compare frozen 5u rare selected tape vs full prior-opposed base summary."""
    sel = pd.read_csv(SELECTED[market])
    m = score(pd.to_numeric(sel["net_usd"], errors="coerce").fillna(0.0))
    return {
        "market": market.upper(),
        "base_net": base["net_usd"],
        "base_ns": base["ns"],
        "base_wr": base["win_rate_pct"],
        "base_pf": base["profit_factor"],
        "base_trades": base["trades"],
        "rare_n": int(m["n"]),
        "rare_net_5u": m["net"],
        "rare_ns_closed": m["ns"],
        "rare_wr": 100.0 * m["wr"],
        "rare_pf": m["pf"] if math.isfinite(m["pf"]) else None,
        "wr_lift_pp": 100.0 * m["wr"] - base["win_rate_pct"],
        "pf_lift": (m["pf"] - base["profit_factor"]) if math.isfinite(m["pf"]) else None,
    }


def replay_size(market: str, entry_qty: int, tag: str, *, force: bool) -> Dict[str, object]:
    cfg = REPLAY_CONFIG[market]
    overrides = _gate_overrides(market, entry_qty)
    root = OUT / "replays" / market / tag
    root.mkdir(parents=True, exist_ok=True)
    (root / "session_sizing_overrides.json").write_text(json.dumps(overrides, indent=2) + "\n")
    rid = begin_run(
        run_class="broker_like",
        variant_slug="rare_sma150_extreme_%s_%s" % (market, tag),
        instrument=market.upper(),
        hub_path=str(OUT),
        notes="Rare-only SMA150 sleeve entry_qty=%d" % entry_qty,
        meta={"entry_qty": entry_qty, "sessions": len(overrides)},
    )
    try:
        result = run_prior_opposed_replay(
            root,
            force=force,
            market=market,
            start=cfg["start"],
            dbn_path=Path(cfg["minute_bars"]),
            daily_path=Path(cfg["daily"]),
            st_fills_path=Path(cfg["st_fills"]),
            st_orders_path=Path(cfg["st_orders"]),
            gate_mode="resting_limit",
            prior_opposite_only=True,
            book="S_1_1_3",
            session_gate_dates=sorted(overrides),
            session_sizing_overrides=overrides,
            strategy_id_override="%s_rare_sma150_%s" % (market, tag),
        )
        complete_run(
            rid,
            net_usd=result.net_usd,
            stress_dd_usd=result.stress_dd_usd,
            ns=result.net_stress,
            trades=result.trades,
            units=result.units,
        )
        camps = load_campaigns(result.state_root / "unit_trades.csv")
        sc = score(camps["net_usd"])
        return {
            "market": market.upper(),
            "tag": tag,
            "entry_qty": entry_qty,
            "sessions_gated": len(overrides),
            "campaigns": result.trades,
            "units": result.units,
            "net_usd": result.net_usd,
            "stress_dd_usd": result.stress_dd_usd,
            "ns": result.net_stress,
            "win_rate_pct": result.win_rate_pct,
            "profit_factor": result.profit_factor,
            "closed_ns": sc["ns"],
            "causality_violations": result.causality_violations,
            "run_id": rid,
        }
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        raise


def render(lifts: Sequence[Mapping], ladder: Sequence[Mapping], moderate: Sequence[Mapping]) -> str:
    lines = [
        "# NQ/MNQ — SMA150 gate lift + extreme size ladder",
        "",
        "Leading book = prior-opposed resting-limit `S_1_1_3`. Rare gate = prior-session "
        "SMA150 retest → next session only.",
        "",
        "## How the gate lifts WR / PF / closed N/S (frozen 5u rare tape vs full base)",
        "",
        "| Market | Base trades | Base WR | Base PF | Base N/S | Rare N | Rare WR | Rare PF | Rare closed N/S | WR lift |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in lifts:
        pf = r["rare_pf"]
        pf_s = ("%.2f" % pf) if pf is not None and math.isfinite(float(pf)) else "inf"
        lines.append(
            "| %s | %.0f | %.1f%% | %.2f | %.2f | %d | **%.1f%%** | **%s** | %.2f | %+.1f pp |"
            % (
                r["market"],
                float(r["base_trades"]),
                float(r["base_wr"]),
                float(r["base_pf"]),
                float(r["base_ns"]),
                int(r["rare_n"]),
                float(r["rare_wr"]),
                pf_s,
                float(r["rare_ns_closed"]),
                float(r["wr_lift_pp"]),
            )
        )
    lines += [
        "",
        "Gate WR is much higher than the full prior-opposed book; PF follows. Closed N/S on the "
        "tiny rare sample is **not** comparable to broker intrabar N/S of the full book — use the "
        "ladder below for sized rare-sleeve broker N/S.",
        "",
        "## Moderate stress-matched size (from size-up experiment anchors)",
        "",
        "| Market | Tag | Qty | Camps | Net | Stress | N/S | WR | PF |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in moderate:
        lines.append(
            "| %s | %s | %d | %d | $%.0f | $%.0f | **%.2f** | %.1f%% | %.2f |"
            % (
                r["market"],
                r["tag"],
                int(r["entry_qty"]),
                int(r["campaigns"]),
                float(r["net_usd"]),
                float(r["stress_dd_usd"]),
                float(r["ns"]),
                float(r["win_rate_pct"]),
                float(r["profit_factor"]),
            )
        )
    lines += [
        "",
        "## Extreme ladder (rare-only broker, entry = 5 × mult)",
        "",
        "| Market | Mult | Qty | Camps | Units | Net | Stress | N/S | WR | PF | Causality |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in ladder:
        lines.append(
            "| %s | %s | %d | %d | %d | $%.0f | $%.0f | **%.2f** | %.1f%% | %.2f | %s |"
            % (
                r["market"],
                r["tag"],
                int(r["entry_qty"]),
                int(r["campaigns"]),
                int(r["units"]),
                float(r["net_usd"]),
                float(r["stress_dd_usd"]),
                float(r["ns"]),
                float(r["win_rate_pct"]),
                float(r["profit_factor"]),
                r["causality_violations"],
            )
        )
    lines += [
        "",
        "## Readout",
        "",
        "- **WR/PF lift** from the gate is real on the frozen rare tape (MNQ ~93% WR, NQ ~76% WR).",
        "- **N/S on rare-only** typically falls as size rises if stress scales near-linear while "
        "path concentration grows — watch stress dollars for margin.",
        "- Extreme sizes are research sensitivities; they are not demo/live approvals.",
        "- Prefer the existing stress-matched paper overlay "
        "(`rare_prior_session_sma150_retest_prior_opposed_sizeup_experiment`) as the moderate "
        "executable reference (MNQ 16 / NQ 8).",
        "",
        "Hub: `%s`" % OUT,
        "",
    ]
    return "\n".join(lines) + "\n"


def run(*, force: bool = False, do_email: bool = True) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    lifts: List[Dict[str, object]] = []
    moderate_rows: List[Dict[str, object]] = []
    ladder_rows: List[Dict[str, object]] = []

    for market in ("mnq", "nq"):
        _progress("Lift table %s" % market)
        base = _read_summary(BASE_SUMMARY[market])
        lifts.append(_lift_from_selected(market, base))

        # Moderate: stress-matched qty if rare replay summary exists
        try:
            rare_sum = _read_summary(RARE_REPLAY_SUMMARY[market])
            sizing = risk_normalized_sizing(base["stress_dd_usd"], rare_sum["stress_dd_usd"], BASE_ENTRY)
            mod_qty = int(sizing["entry_qty"])
        except Exception:
            mod_qty = 16 if market == "mnq" else 8
        _progress("Moderate %s qty=%d" % (market, mod_qty))
        moderate_rows.append(replay_size(market, mod_qty, "moderate_stress_matched", force=force))

        for mult in LADDER_MULTS:
            qty = BASE_ENTRY * mult
            tag = "x%d_qty%d" % (mult, qty)
            _progress("Ladder %s %s" % (market, tag))
            ladder_rows.append(replay_size(market, qty, tag, force=force))

    pd.DataFrame(lifts).to_csv(OUT / "gate_lift.csv", index=False)
    pd.DataFrame(moderate_rows + ladder_rows).to_csv(OUT / "ladder_broker.csv", index=False)
    report = render(lifts, ladder_rows, moderate_rows)
    (OUT / "SUMMARY.md").write_text(report)
    (OUT / "EMAIL.txt").write_text(report)
    if do_email:
        send_email(
            subject="potions: NQ/MNQ SMA150 gate lift + extreme size ladder (prior-opposed)",
            body=report,
            attachments=[OUT / "SUMMARY.md", OUT / "gate_lift.csv", OUT / "ladder_broker.csv"],
        )
        _progress("email sent")
    return OUT / "SUMMARY.md"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    a = ap.parse_args(argv)
    try:
        run(force=a.force, do_email=a.email or not a.no_email)
    except Exception as exc:
        traceback.print_exc()
        if a.email or not a.no_email:
            send_email(
                subject="potions: NQ/MNQ SMA150 extreme ladder FAILED",
                body="%s\n\n%s" % (exc, traceback.format_exc()[-4000:]),
            )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
