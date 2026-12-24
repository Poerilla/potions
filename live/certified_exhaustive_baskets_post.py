"""Coverage-cohort and expanded leaderboard post-pass for exhaustive baskets.

Coverage cohorts are defined from tape dates alone. Research only.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from live.certified_exhaustive_baskets import (
    DD50_DD,
    SLEEVE_CAPITAL,
    _align_intersection,
    _combine,
    _metrics_from_path,
    _scale_for,
    _sleeve_arrays,
    futures_catalog,
    load_book,
)

REPO = Path(__file__).resolve().parents[1]


def _board(lead: pd.DataFrame, field: str, extras: list) -> pd.DataFrame:
    cols = {
        "rank": lead["rank"].to_numpy(),
        "metric": lead["metric"].to_numpy(),
        "basket_id": lead["basket_id"].to_numpy(),
        "study": lead["study"].to_numpy(),
        "value": lead[field].to_numpy(),
    }
    for name in extras:
        if name in lead.columns:
            cols[name] = lead[name].to_numpy()
    cols["note"] = lead["note"].to_numpy()
    return pd.DataFrame(cols)


def _leaders(frame: pd.DataFrame, field: str, reverse: bool, n: int = 25) -> pd.DataFrame:
    ok = frame[np.isfinite(frame[field])].copy()
    if field in {"ns", "calmar", "common_ns", "cohort_ns"}:
        stress_col = "max_mtm_stress_dd" if "max_mtm_stress_dd" in ok.columns else "cohort_stress"
        cap_col = "starting_capital" if "starting_capital" in ok.columns else None
        if stress_col in ok.columns and cap_col:
            ok = ok[ok[stress_col].abs() > 0.01 * ok[cap_col]]
    ok = ok.sort_values(field, ascending=not reverse).head(n)
    ok.insert(0, "rank", range(1, len(ok) + 1))
    ok["metric"] = field
    ok["note"] = "discovery_conditioned"
    return ok


def expand_leaderboards(hub: Path) -> None:
    baskets = pd.read_csv(hub / "ALL_BASKETS.csv")
    ok = baskets[baskets["status"] == "ok"].copy()
    ok["year_consistency"] = ok["positive_years"] / (ok["positive_years"] + ok["negative_years"]).replace(0, np.nan)
    ok["capital_efficiency"] = ok["return_per_dollar"]
    rows = []
    specs = [
        ("terminal_equity", True),
        ("cagr", True),
        ("ns", True),
        ("calmar", True),
        ("sharpe", True),
        ("max_mtm_stress_dd", True),
        ("year_consistency", True),
        ("mean_overlap_frac", False),
        ("capital_efficiency", True),
    ]
    for field, rev in specs:
        lead = _leaders(ok, field, rev)
        rows.append(_board(lead, field, ["ns", "cagr", "terminal_equity"]))
    out = pd.concat(rows, ignore_index=True)
    out.to_csv(hub / "MAX_SHARED_HISTORY_LEADERBOARD.csv", index=False)

    common = ok[ok["common_ns"].notna()].copy()
    common["year_consistency"] = common["positive_years"] / (common["positive_years"] + common["negative_years"]).replace(0, np.nan)
    common["capital_efficiency"] = common["eq100k_net"] / 100000.0
    rows = []
    for field, rev in (
        ("common_terminal", True),
        ("common_cagr", True),
        ("common_ns", True),
        ("common_calmar", True),
        ("common_sharpe", True),
        ("common_stress", True),
        ("year_consistency", True),
        ("mean_overlap_frac", False),
        ("capital_efficiency", True),
    ):
        lead = _leaders(common, field, rev)
        rows.append(_board(lead, field, ["common_ns", "common_cagr", "common_terminal"]))
    pd.concat(rows, ignore_index=True).to_csv(hub / "COMMON_WINDOW_LEADERBOARD.csv", index=False)

    feas_path = hub / "CAPITAL_FEASIBILITY.csv"
    if feas_path.exists():
        feas = pd.read_csv(feas_path)
        if "min_inception_capital_cme" in feas.columns:
            lead = feas.sort_values("min_inception_capital_cme").head(25).copy()
            lead.insert(0, "rank", range(1, len(lead) + 1))
            lead["metric"] = "min_inception_capital_cme"
            lead["note"] = "discovery_conditioned_integer_copy"
            lead.to_csv(hub / "MIN_EXECUTABLE_CAPITAL_LEADERBOARD.csv", index=False)


def futures_coverage_cohort() -> dict:
    hub = REPO / "live/state/certified_futures_exhaustive_baskets"
    universe = pd.read_csv(hub / "UNIVERSE_MANIFEST.csv")
    # Coverage-only rule, frozen after seeing tape end dates and before using cohort P&L:
    # drop books whose native tape ends before 2026-01-01 so one short weekly tape
    # cannot collapse the all-eligible window.
    cohort_ids = universe.loc[universe["coverage_end"] >= "2026-01-01", "book_id"].tolist()
    start = pd.Timestamp(universe.loc[universe["book_id"].isin(cohort_ids), "coverage_start"].max())
    end = pd.Timestamp(universe.loc[universe["book_id"].isin(cohort_ids), "coverage_end"].min())
    catalog = {spec.book_id: spec for spec in futures_catalog()}
    loaded = {book_id: load_book(catalog[book_id]) for book_id in cohort_ids}
    baskets = pd.read_csv(hub / "ALL_BASKETS.csv")
    rows = []
    for rec in baskets.itertuples(index=False):
        keys = str(rec.basket_id).split("+")
        if any(k not in loaded for k in keys):
            continue
        cal = _align_intersection(loaded, keys, start, end)
        if len(cal) < 40:
            continue
        scales = {k: _scale_for(loaded[k].native.get("stress_dd_usd") or 0.0, "dd50") for k in keys}
        arrays = [_sleeve_arrays(loaded[k], cal, scales[k]) for k in keys]
        comb = _combine(arrays)
        met = _metrics_from_path(comb["close"], comb["stress"], comb["realized"], SLEEVE_CAPITAL * len(keys), cal)
        rows.append(
            {
                "basket_id": rec.basket_id,
                "study": rec.study,
                "members": rec.members,
                "cohort_start": str(cal[0].date()),
                "cohort_end": str(cal[-1].date()),
                "cohort_net": met.get("net_usd"),
                "cohort_ns": met.get("ns"),
                "cohort_cagr": met.get("cagr"),
                "cohort_sharpe": met.get("sharpe"),
                "cohort_calmar": met.get("calmar"),
                "cohort_stress": met.get("max_mtm_stress_dd"),
                "cohort_terminal": met.get("terminal_equity"),
                "starting_capital": SLEEVE_CAPITAL * len(keys),
            }
        )
    frame = pd.DataFrame(rows)
    frame.to_csv(hub / "COVERAGE_COHORT_BASKETS.csv", index=False)
    board = []
    for field, rev in (
        ("cohort_terminal", True),
        ("cohort_cagr", True),
        ("cohort_ns", True),
        ("cohort_calmar", True),
        ("cohort_sharpe", True),
        ("cohort_stress", True),
    ):
        lead = _leaders(frame, field, rev)
        board.append(_board(lead, field, ["cohort_ns", "cohort_cagr", "cohort_terminal"]))
    pd.concat(board, ignore_index=True).to_csv(hub / "COVERAGE_COHORT_LEADERBOARD.csv", index=False)
    summary = {
        "cohort_rule": "coverage_end >= 2026-01-01; window = max start to min end of remaining books",
        "cohort_n_books": len(cohort_ids),
        "excluded_short_coverage": sorted(set(universe["book_id"]) - set(cohort_ids)),
        "cohort_start": str(start.date()),
        "cohort_end": str(end.date()),
        "baskets": int(len(frame)),
        "median_pair_ns": float(frame.loc[frame["members"] == 2, "cohort_ns"].median()) if len(frame) else None,
        "median_triple_ns": float(frame.loc[frame["members"] == 3, "cohort_ns"].median()) if len(frame) else None,
        "dd50_dd": DD50_DD,
    }
    (hub / "COVERAGE_COHORT.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main() -> None:
    expand_leaderboards(REPO / "live/state/certified_cfd_fx_metals_exhaustive_baskets")
    expand_leaderboards(REPO / "live/state/certified_futures_exhaustive_baskets")
    print(json.dumps(futures_coverage_cohort(), indent=2))


if __name__ == "__main__":
    main()
