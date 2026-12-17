"""SMA150 prior-session retest as filter + size-up gate across CFD index books.

Builds the same causal D-1 SMA150 retest → D+1 eligibility gate used on NQ/MNQ,
annotates frozen Engine campaign tapes for NAS100 / US30 / SPX500 (and related
v2b / clean-break / London / first-hour books), and reports:

- base vs **filter** (trade only on gate days)
- base vs **size-up overlay** (gate days ×2/×4, rest unchanged) on campaign nets

This is a campaign-tape screen (closed-equity N/S), not a new intrabar stress
replay. Paper/research only. One summary email for all trials.
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .notify_email import send_email
from .prior_opposed_causal_deep_check import (
    NY,
    build_daily_features,
    load_campaigns,
    score,
)
from .rare_prior_session_sma150_retest_prior_opposed import build_session_feature_gate
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "sma150_gate_cfd_index_screen"
CONDITION = "prior_session_retest_ma150"


@dataclass(frozen=True)
class BookSpec:
    market: str  # NAS100 / US30 / SPX500
    family: str
    label: str
    unit_trades: Path
    viable_hint: str  # viable | mixed | unviable | research


def _fx_daily_to_rth(path: Path) -> pd.DataFrame:
    raw = pd.read_csv(path)
    # Accept date or session_date
    if "session_date" in raw.columns:
        session = pd.to_datetime(raw["session_date"]).dt.strftime("%Y-%m-%d")
    elif "date" in raw.columns:
        session = pd.to_datetime(raw["date"]).dt.strftime("%Y-%m-%d")
    else:
        raise ValueError("no date column in %s" % path)
    out = pd.DataFrame(
        {
            "session_date": session,
            "open": pd.to_numeric(raw["open"], errors="coerce"),
            "high": pd.to_numeric(raw["high"], errors="coerce"),
            "low": pd.to_numeric(raw["low"], errors="coerce"),
            "close": pd.to_numeric(raw["close"], errors="coerce"),
            "volume": pd.to_numeric(raw["volume"], errors="coerce") if "volume" in raw.columns else 0.0,
        }
    ).dropna(subset=["open", "high", "low", "close"])
    # available_at = session RTH close 16:00 NY (fail-closed for next-session use)
    ts = pd.to_datetime(out["session_date"]).dt.tz_localize(NY) + pd.Timedelta(hours=16)
    out["available_at"] = ts
    out["last_bar_ts"] = ts
    return out.sort_values("available_at").drop_duplicates("session_date", keep="last")


def catalog() -> List[BookSpec]:
    s = REPO / "live" / "state"
    books: List[BookSpec] = []

    def add(market, family, label, rel, hint):
        path = s / rel
        if path.exists():
            books.append(BookSpec(market, family, label, path, hint))

    # NAS100 — viable / research
    add(
        "NAS100",
        "clean_break",
        "NAS100 clean-break trail06_m4_e2 (1mfill)",
        "nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_validation/states/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill/unit_trades.csv",
        "viable",
    )
    add(
        "NAS100",
        "prior_opposed",
        "NAS100 prior-opposed S_1_1_3",
        "nas100_v2b_prior_opposed_stpmc_broker_like/states/nas100_v2b_prior_opposed_stpmc_only_S_1_1_3/unit_trades.csv",
        "research",
    )
    add(
        "NAS100",
        "v2b_london",
        "NAS100 London ungated S_1_1_3",
        "fx_v2b_london_ungated/states/nas100_v2b_london_S_1_1_3/unit_trades.csv",
        "unviable",
    )
    add(
        "NAS100",
        "v2b_london",
        "NAS100 London prior-opposed S_1_1_3",
        "fx_v2b_london_prior_opposed/states/nas100_v2b_london_prior_opposed_S_1_1_3/unit_trades.csv",
        "research",
    )
    add(
        "NAS100",
        "v2b_london_4h",
        "NAS100 London 4h OR S_1_1_3",
        "fx_v2b_london_4h_or/states/nas100_v2b_london_4h_or_S_1_1_3/unit_trades.csv",
        "mixed",
    )
    add(
        "NAS100",
        "first_hour",
        "NAS100 first-hour follow 3R",
        "first_hour_follow_broker/states/nas100_fh_follow_3r_all/unit_trades.csv",
        "viable",
    )
    add(
        "NAS100",
        "monthly_fade",
        "NAS100 monthly ATR4 fade ladder",
        "monthly_atr4_fade_ladder/states/nas100_monthly_atr4_fade_ladder/unit_trades.csv",
        "research",
    )

    # US30
    add(
        "US30",
        "v2b_london",
        "US30 London ungated S_1_1_3",
        "fx_v2b_london_ungated/states/us30_v2b_london_S_1_1_3/unit_trades.csv",
        "unviable",
    )
    add(
        "US30",
        "v2b_london",
        "US30 London prior-opposed S_1_1_3",
        "fx_v2b_london_prior_opposed/states/us30_v2b_london_prior_opposed_S_1_1_3/unit_trades.csv",
        "research",
    )
    add(
        "US30",
        "v2b_london_4h",
        "US30 London 4h OR S_1_1_3",
        "fx_v2b_london_4h_or/states/us30_v2b_london_4h_or_S_1_1_3/unit_trades.csv",
        "mixed",
    )
    add(
        "US30",
        "first_hour",
        "US30 first-hour follow 3R",
        "first_hour_follow_broker/states/us30_fh_follow_3r_all/unit_trades.csv",
        "viable",
    )
    add(
        "US30",
        "monthly_fade",
        "US30 monthly ATR4 fade ladder",
        "monthly_atr4_fade_ladder/states/us30_monthly_atr4_fade_ladder/unit_trades.csv",
        "research",
    )
    add(
        "US30",
        "clean_break",
        "US30 clean-break trail06_m4_e2 (top3)",
        "v2b_clean_break_pyramid_trail_cfd_top3_v1/states/us30_v2b_clean_break_trail06_m4_e2_out_be/unit_trades.csv",
        "unviable",
    )
    add(
        "US30",
        "v2b_london",
        "US30 London prior-aligned S_1_1_3",
        "fx_v2b_london_prior_aligned/states/us30_v2b_london_prior_aligned_S_1_1_3/unit_trades.csv",
        "unviable",
    )
    add(
        "US30",
        "v2b_london_2h",
        "US30 London 2h OR S_1_1_3",
        "fx_v2b_london_2h_or/states/us30_v2b_london_2h_or_S_1_1_3/unit_trades.csv",
        "mixed",
    )
    add(
        "US30",
        "quarterly_fade",
        "US30 quarterly ATR4 fade ladder",
        "quarterly_atr4_fade_ladder/states/us30_quarterly_atr4_fade_ladder/unit_trades.csv",
        "research",
    )

    # NAS100 extras (2h / prior-aligned / quarterly)
    add(
        "NAS100",
        "v2b_london",
        "NAS100 London prior-aligned S_1_1_3",
        "fx_v2b_london_prior_aligned/states/nas100_v2b_london_prior_aligned_S_1_1_3/unit_trades.csv",
        "unviable",
    )
    add(
        "NAS100",
        "v2b_london_2h",
        "NAS100 London 2h OR S_1_1_3",
        "fx_v2b_london_2h_or/states/nas100_v2b_london_2h_or_S_1_1_3/unit_trades.csv",
        "mixed",
    )
    add(
        "NAS100",
        "quarterly_fade",
        "NAS100 quarterly ATR4 fade ladder",
        "quarterly_atr4_fade_ladder/states/nas100_quarterly_atr4_fade_ladder/unit_trades.csv",
        "research",
    )

    # SPX500 — clean-break + any London books present
    add(
        "SPX500",
        "clean_break",
        "SPX500 clean-break trail06_m4_e2 (top3)",
        "v2b_clean_break_pyramid_trail_cfd_top3_v1/states/spx500_v2b_clean_break_trail06_m4_e2_out_be/unit_trades.csv",
        "research",
    )
    add(
        "SPX500",
        "clean_break",
        "SPX500 clean-break trail06_m8_e2 (top3)",
        "v2b_clean_break_pyramid_trail_cfd_top3_v1/states/spx500_v2b_clean_break_trail06_m8_e2_out_be/unit_trades.csv",
        "research",
    )
    add(
        "SPX500",
        "clean_break",
        "SPX500 clean-break trail06_m4_e1 opp BE (top3)",
        "v2b_clean_break_pyramid_trail_cfd_top3_v1/states/spx500_v2b_clean_break_trail06_m4_e1_opp_be/unit_trades.csv",
        "research",
    )
    for rel, label, hint in (
        (
            "fx_v2b_london_ungated/states/spx500_v2b_london_S_1_1_3/unit_trades.csv",
            "SPX500 London ungated S_1_1_3",
            "unviable",
        ),
        (
            "fx_v2b_london_prior_opposed/states/spx500_v2b_london_prior_opposed_S_1_1_3/unit_trades.csv",
            "SPX500 London prior-opposed S_1_1_3",
            "research",
        ),
        (
            "weekly_open_day_breakout_w1_base_add8h_cfd_fx/states/spx500_base_w1/unit_trades.csv",
            "SPX500 weekly open-day W1 base",
            "research",
        ),
    ):
        add("SPX500", "v2b_london" if "london" in rel else "weekly", label, rel, hint)

    return books


DAILY_PATHS = {
    "NAS100": REPO / "fx" / "nas100_daily.csv",
    "US30": REPO / "fx" / "us30_daily.csv",
    "SPX500": REPO / "fx" / "spx500_daily.csv",
}


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _gate_for_market(market: str) -> pd.DataFrame:
    path = DAILY_PATHS[market]
    rth = _fx_daily_to_rth(path)
    gate = build_session_feature_gate(rth)
    gate["session_date"] = gate["session_date"].astype(str)
    return gate


def _annotate(camps: pd.DataFrame, gate: pd.DataFrame) -> pd.DataFrame:
    out = camps.copy()
    out["session_date"] = pd.to_datetime(out["entry_ts"], utc=True).dt.tz_convert(NY).dt.strftime(
        "%Y-%m-%d"
    )
    g = gate[["session_date", "eligible", "causal", "feature_session_date", "feature_available_at"]].copy()
    g["eligible"] = g["eligible"].astype(bool)
    merged = out.merge(g, on="session_date", how="left")
    merged["sma150_gate"] = merged["eligible"].fillna(False).astype(bool)
    return merged


def _scaled_score(nets: np.ndarray, gate: np.ndarray, mult: float) -> Dict[str, float]:
    scaled = nets.copy()
    scaled[gate] = scaled[gate] * mult
    return score(scaled)


def evaluate_book(book: BookSpec, gate: pd.DataFrame) -> Dict[str, object]:
    camps = load_campaigns(book.unit_trades)
    ann = _annotate(camps, gate)
    nets = ann["net_usd"].to_numpy(dtype=float)
    gmask = ann["sma150_gate"].to_numpy(dtype=bool)
    base = score(nets)
    filt = score(nets[gmask]) if gmask.any() else score([])
    off = score(nets[~gmask]) if (~gmask).any() else score([])
    su2 = _scaled_score(nets, gmask, 2.0)
    su4 = _scaled_score(nets, gmask, 4.0)
    n_gate = int(gmask.sum())
    return {
        "market": book.market,
        "family": book.family,
        "label": book.label,
        "viable_hint": book.viable_hint,
        "n_campaigns": int(base["n"]),
        "n_gate": n_gate,
        "gate_share_pct": 100.0 * n_gate / base["n"] if base["n"] else 0.0,
        "base_net": base["net"],
        "base_wr": 100.0 * base["wr"],
        "base_pf": base["pf"] if math.isfinite(base["pf"]) else None,
        "base_ns": base["ns"],
        "filter_net": filt["net"],
        "filter_wr": 100.0 * filt["wr"],
        "filter_pf": filt["pf"] if math.isfinite(filt["pf"]) else None,
        "filter_ns": filt["ns"],
        "filter_n": int(filt["n"]),
        "delta_ns_filter": filt["ns"] - base["ns"],
        "offgate_ns": off["ns"],
        "sizeup_2x_net": su2["net"],
        "sizeup_2x_ns": su2["ns"],
        "delta_ns_sizeup_2x": su2["ns"] - base["ns"],
        "sizeup_4x_net": su4["net"],
        "sizeup_4x_ns": su4["ns"],
        "delta_ns_sizeup_4x": su4["ns"] - base["ns"],
        "gate_wr": 100.0 * float((ann.loc[gmask, "net_usd"] > 0).mean()) if n_gate else None,
        "offgate_wr": 100.0 * float((ann.loc[~gmask, "net_usd"] > 0).mean()) if int((~gmask).sum()) else None,
        "unit_trades": str(book.unit_trades),
    }


def render(rows: Sequence[Mapping[str, object]]) -> str:
    lines = [
        "# SMA150 gate — CFD index screen (filter + size-up)",
        "",
        "Causal prior-session SMA150 retest → next-session eligibility (same construction as NQ/MNQ rare model).",
        "Applied to frozen Engine campaign tapes across **NAS100 / US30 / SPX500** "
        "(markets with daily bars for the gate). Closed-equity N/S; not a new intrabar stress audit.",
        "This email is the single full-board summary for all CFD index trials.",
        "",
        "## Board",
        "",
        "| Market | Family | Book | Hint | N | Gate N | Gate% | Base N/S | Filter N/S | ΔN/S filt | Size-up 2× N/S | ΔN/S 2× | Size-up 4× N/S | ΔN/S 4× | Gate WR | Off WR |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in sorted(rows, key=lambda x: (-float(x["delta_ns_sizeup_2x"]), -float(x["delta_ns_filter"]))):
        lines.append(
            "| %s | %s | %s | %s | %d | %d | %.1f | %.2f | %.2f | %+.2f | %.2f | %+.2f | %.2f | %+.2f | %s | %s |"
            % (
                r["market"],
                r["family"],
                r["label"],
                r["viable_hint"],
                int(r["n_campaigns"]),
                int(r["n_gate"]),
                float(r["gate_share_pct"]),
                float(r["base_ns"]),
                float(r["filter_ns"]),
                float(r["delta_ns_filter"]),
                float(r["sizeup_2x_ns"]),
                float(r["delta_ns_sizeup_2x"]),
                float(r["sizeup_4x_ns"]),
                float(r["delta_ns_sizeup_4x"]),
                ("%.0f%%" % float(r["gate_wr"])) if r["gate_wr"] is not None else "—",
                ("%.0f%%" % float(r["offgate_wr"])) if r["offgate_wr"] is not None else "—",
            )
        )

    improved = [r for r in rows if float(r["delta_ns_filter"]) > 0.25 or float(r["delta_ns_sizeup_2x"]) > 0.25]
    hurt = [r for r in rows if float(r["delta_ns_filter"]) < -0.25 and float(r["delta_ns_sizeup_2x"]) < 0]
    lines += [
        "",
        "## Readout",
        "",
        "- **Filter** keeps only SMA150-gate sessions (rare). Useful if gate WR ≫ off-gate and N stays usable.",
        "- **Size-up** keeps the full book and multiplies gate-day campaign nets (×2 / ×4).",
        "- Lift on closed N/S does **not** by itself authorize demo/live size changes.",
        "",
        "### Relative lifts (ΔN/S filter > +0.25 or size-up 2× > +0.25)",
        "",
    ]
    if improved:
        for r in improved:
            lines.append(
                "- **%s** (%s): filter ΔN/S %+.2f · size-up2 ΔN/S %+.2f · gate %d/%d"
                % (
                    r["label"],
                    r["viable_hint"],
                    float(r["delta_ns_filter"]),
                    float(r["delta_ns_sizeup_2x"]),
                    int(r["n_gate"]),
                    int(r["n_campaigns"]),
                )
            )
    else:
        lines.append("- None cleared the +0.25 ΔN/S soft screen.")
    lines += ["", "### Clear hurts", ""]
    if hurt:
        for r in hurt:
            lines.append(
                "- **%s**: filter ΔN/S %+.2f · size-up2 ΔN/S %+.2f"
                % (r["label"], float(r["delta_ns_filter"]), float(r["delta_ns_sizeup_2x"]))
            )
    else:
        lines.append("- None with both filter and size-up 2× clearly negative.")
    lines += [
        "",
        "## Stance",
        "",
        "- RESEARCH / paper screen only.",
        "- NAS100 clean-break remains the CFD flagship if size-up lift is modest; do not replace it with SMA150-filter-only without broker stress confirmation.",
        "",
        "Hub: `%s`" % OUT,
        "",
    ]
    return "\n".join(lines) + "\n"


def run(*, do_email: bool = True) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    books = catalog()
    _progress("Catalogued %d books" % len(books))
    gates: Dict[str, pd.DataFrame] = {}
    rows: List[Dict[str, object]] = []
    for book in books:
        try:
            if book.market not in gates:
                if book.market not in DAILY_PATHS or not DAILY_PATHS[book.market].exists():
                    _progress("SKIP %s — no daily" % book.label)
                    continue
                _progress("Building SMA150 gate for %s" % book.market)
                gates[book.market] = _gate_for_market(book.market)
                gates[book.market].to_csv(OUT / ("gate_%s.csv" % book.market.lower()), index=False)
            _progress("Eval %s" % book.label)
            rows.append(evaluate_book(book, gates[book.market]))
        except Exception as exc:
            _progress("FAIL %s: %s" % (book.label, exc))
            rows.append(
                {
                    "market": book.market,
                    "family": book.family,
                    "label": book.label,
                    "viable_hint": book.viable_hint,
                    "error": str(exc),
                    "n_campaigns": 0,
                    "n_gate": 0,
                    "gate_share_pct": 0,
                    "base_net": 0,
                    "base_wr": 0,
                    "base_pf": None,
                    "base_ns": 0,
                    "filter_net": 0,
                    "filter_wr": 0,
                    "filter_pf": None,
                    "filter_ns": 0,
                    "filter_n": 0,
                    "delta_ns_filter": 0,
                    "offgate_ns": 0,
                    "sizeup_2x_net": 0,
                    "sizeup_2x_ns": 0,
                    "delta_ns_sizeup_2x": 0,
                    "sizeup_4x_net": 0,
                    "sizeup_4x_ns": 0,
                    "delta_ns_sizeup_4x": 0,
                    "gate_wr": None,
                    "offgate_wr": None,
                    "unit_trades": str(book.unit_trades),
                }
            )

    ok = [r for r in rows if "error" not in r]
    pd.DataFrame(rows).to_csv(OUT / "screen_board.csv", index=False)
    report = render(ok if ok else rows)
    (OUT / "SUMMARY.md").write_text(report)
    (OUT / "EMAIL.txt").write_text(report)
    log_run(
        run_class="ha",
        variant_slug="sma150_gate_cfd_index_screen",
        instrument="NAS100,US30,SPX500",
        hub_path=str(OUT),
        notes="SMA150 filter+size-up tape screen across CFD index books",
        meta={"n_books": len(ok)},
    )
    if do_email:
        send_email(
            subject="potions: SMA150 gate CFD index screen (NAS100/US30/SPX500) — filter + size-up",
            body=report,
            attachments=[OUT / "SUMMARY.md", OUT / "screen_board.csv"],
        )
        _progress("email sent")
    return OUT / "SUMMARY.md"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    a = ap.parse_args(argv)
    try:
        run(do_email=a.email or not a.no_email)
    except Exception:
        traceback.print_exc()
        if a.email or not a.no_email:
            send_email(
                subject="potions: SMA150 CFD screen FAILED",
                body=traceback.format_exc()[-5000:],
            )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
