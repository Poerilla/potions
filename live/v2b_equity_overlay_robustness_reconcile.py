"""Independently reconcile saved v2b equity-overlay robustness artifacts.

This checker does not import the analysis driver and does not rerun a broker or
any permutation. It recomputes observed book paths and saved empirical tests
from the frozen outputs, then verifies the linked research ledgers.
"""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
from typing import Dict, Iterable

import numpy as np
import pandas as pd


REPO = Path(__file__).resolve().parents[1]
SOURCE_HUB = REPO / "live" / "state" / "v2b_equity_overlay_hp"
OUT = SOURCE_HUB / "robustness_20261208"
CAMPAIGNS = SOURCE_HUB / "campaigns.csv"
PUBLISHED = SOURCE_HUB / "overlay_lift.csv"
DSR_LEDGER = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
RUN_LEDGER = REPO / "data" / "validation" / "broker_run_ledger.csv"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _score(values: Iterable[float]) -> Dict[str, float]:
    nets = np.asarray(list(values), dtype=float)
    equity = np.cumsum(nets)
    stress = float((equity - np.maximum.accumulate(equity)).min())
    net = float(nets.sum())
    ns = net / abs(stress) if stress < 0 else (net if net > 0 else 0.0)
    return {"net": net, "stress": stress, "ns": ns}


def _empirical_p(actual: float, values: pd.Series) -> float:
    finite = pd.to_numeric(values, errors="coerce").dropna().to_numpy(dtype=float)
    return float((1 + np.count_nonzero(finite >= float(actual))) / (1 + len(finite)))


def _bh(values: pd.Series) -> np.ndarray:
    p = values.to_numpy(dtype=float)
    order = np.argsort(p)
    ranked = p[order] * len(p) / np.arange(1, len(p) + 1)
    ranked = np.minimum.accumulate(ranked[::-1])[::-1]
    output = np.empty_like(ranked)
    output[order] = np.minimum(ranked, 1.0)
    return output


def _as_bool(values: pd.Series) -> pd.Series:
    if pd.api.types.is_bool_dtype(values):
        return values
    return values.astype(str).str.strip().str.lower().map({"true": True, "false": False})


def _target_trial_statuses(path: Path, trial_ids: Iterable[str]) -> Dict[str, str]:
    """Read only well-formed target rows from the historically ragged DSR CSV."""
    wanted = set(trial_ids)
    header = None
    status_index = None
    statuses: Dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        row = next(csv.reader([line]))
        if header is None:
            header = row
            status_index = header.index("status")
            continue
        if row[0] not in wanted:
            continue
        assert len(row) == len(header)
        statuses[row[0]] = row[status_index]
    assert set(statuses) == wanted
    return statuses


def reconcile() -> Dict[str, object]:
    complete = json.loads((OUT / "RUN_COMPLETE.json").read_text(encoding="utf-8"))
    assert complete["ok"] is True
    campaign_sha = _sha256(CAMPAIGNS)
    assert campaign_sha == complete["campaign_sha256"]

    summary = pd.read_csv(OUT / "null_summary.csv")
    nulls = pd.read_csv(OUT / "null_distributions.csv.gz")
    assert len(summary) == 9
    for _, row in summary.iterrows():
        key = (
            nulls["market"].eq(row["market"])
            & nulls["slug"].eq(row["slug"])
            & nulls["definition"].eq(row["definition"])
            & nulls["overlay"].eq(row["overlay"])
        )
        for test, expected_n in (
            ("matched", int(complete["matched_permutations"])),
            ("shift", int(complete["shift_permutations"])),
        ):
            distribution = nulls.loc[key & nulls["test"].eq(test)]
            assert len(distribution) == expected_n
            for statistic in ("d_ns", "d_net", "d_stress"):
                expected = _empirical_p(float(row[statistic]), distribution[statistic])
                assert np.isclose(expected, row[f"{test}_p_{statistic}"], atol=1e-10)

    for definition in ("original_panel", "pit_sp500"):
        rows = summary.loc[
            summary["definition"].eq(definition) & summary["overlay"].eq("breadth50")
        ]
        assert np.allclose(_bh(rows["matched_p_d_ns"]), rows["matched_q_d_ns"])
        assert np.allclose(_bh(rows["shift_p_d_ns"]), rows["shift_q_d_ns"])

    master = pd.read_csv(OUT / "master_summary.csv")
    master_nulls = pd.read_csv(OUT / "master_null_distributions.csv.gz")
    assert len(master) == 4
    for _, row in master.iterrows():
        distribution = master_nulls.loc[
            master_nulls["market"].eq(row["market"])
            & master_nulls["slug"].eq(row["slug"])
        ]
        assert len(distribution) == int(complete["master_permutations"])
        expected = _empirical_p(float(row["actual_best_d_ns"]), distribution["best_d_ns"])
        assert np.isclose(expected, row["p_best_d_ns"], atol=1e-10)

    order = pd.read_csv(OUT / "same_day_order_summary.csv")
    order_nulls = pd.read_csv(OUT / "same_day_order_distributions.csv.gz")
    assert len(order) == 8
    for _, row in order.iterrows():
        distribution = order_nulls.loc[
            order_nulls["market"].eq(row["market"])
            & order_nulls["slug"].eq(row["slug"])
            & order_nulls["definition"].eq(row["definition"])
        ]
        assert len(distribution) == int(complete["same_day_order_permutations"])
        assert np.isclose(distribution["d_ns"].quantile(0.05), row["d_ns_p05"])
        assert np.isclose(distribution["d_ns"].quantile(0.95), row["d_ns_p95"])

    timing = pd.read_csv(
        OUT / "timing_audit.csv",
        parse_dates=["entry_date", "original_feature_date", "pit_feature_date"],
    )
    assert len(timing) == 8583
    assert not _as_bool(timing["timing_violation"]).fillna(True).any()
    assert timing["original_feature_date"].lt(timing["entry_date"]).all()
    assert timing["pit_feature_date"].lt(timing["entry_date"]).all()

    daily = pd.read_csv(OUT / "daily_breadth.csv", parse_dates=["date"]).set_index("date")
    feature_dates = pd.DatetimeIndex(timing["pit_feature_date"].unique())
    coverage = daily.reindex(feature_dates)["pit_price_column_coverage"].dropna()
    assert coverage.between(0.0, 1.0).all()

    campaigns = pd.read_csv(OUT / "campaigns_enriched.csv", parse_dates=["entry_date"])
    published = pd.read_csv(PUBLISHED)
    overlays = ("spy_sma150", "spy_sma200", "breadth50", "low_vol", "sma200_and_breadth50")
    for (market, slug), unordered in campaigns.groupby(["market", "slug"], sort=False):
        book = unordered.sort_values(["entry_date", "trade_id"], kind="mergesort")
        nets = book["net_usd"].to_numpy(dtype=float)
        base = _score(nets)
        breadth_rows = summary.loc[
            summary["market"].eq(market)
            & summary["slug"].eq(slug)
            & summary["overlay"].eq("breadth50")
        ]
        for _, row in breadth_rows.iterrows():
            mask_column = "original_breadth50" if row["definition"] == "original_panel" else "pit_breadth50"
            scored = _score(nets * _as_bool(book[mask_column]).to_numpy(dtype=bool))
            assert np.isclose(base["net"], row["net_base"])
            assert np.isclose(base["stress"], row["stress_base"])
            assert np.isclose(scored["net"], row["net"])
            assert np.isclose(scored["stress"], row["stress"])
            assert np.isclose(scored["ns"], row["ns"])
        for overlay in overlays:
            scored = _score(nets * _as_bool(book[overlay]).to_numpy(dtype=bool))
            expected = published.loc[
                published["market"].eq(market)
                & published["slug"].eq(slug)
                & published["overlay"].eq(overlay)
            ].iloc[0]
            assert np.isclose(scored["net"], expected["net"])
            assert np.isclose(scored["stress"], expected["stress"])
            assert np.isclose(scored["ns"], expected["ns"])

    runs = pd.read_csv(RUN_LEDGER, comment="#")
    for run_id in complete["runs"].values():
        linked = runs.loc[runs["run_id"].eq(run_id)]
        assert len(linked) == 1 and linked.iloc[0]["status"] == "COMPLETE"
    trial_statuses = _target_trial_statuses(DSR_LEDGER, complete["trials"].values())
    assert all(status == "COMPLETE" for status in trial_statuses.values())

    return {
        "status": "PASS",
        "campaign_sha256": campaign_sha,
        "published_rows_recomputed": int(len(published)),
        "summary_rows": int(len(summary)),
        "null_rows": int(len(nulls)),
        "master_null_rows": int(len(master_nulls)),
        "same_day_order_rows": int(len(order_nulls)),
        "timing_rows": int(len(timing)),
        "timing_violations": 0,
        "feature_price_coverage_min": float(coverage.min()),
        "feature_price_coverage_median": float(coverage.median()),
        "feature_price_coverage_latest": float(coverage.sort_index().iloc[-1]),
    }


def main() -> int:
    print(json.dumps(reconcile(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
