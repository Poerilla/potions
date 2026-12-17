"""Robustness and causality checks for the MNQ/NQ v2b equity overlays.

The driver uses the frozen campaign tape from ``v2b_equity_overlay_hp``.  It
does not rerun broker fills.  It reproduces the published overlay rows before
running matched-exposure, calendar-shift, selection-aware, annual-stability,
and point-in-time-universe checks.

Run from the potions repository::

    python -m live.v2b_equity_overlay_robustness --email
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import html as html_lib
import io
import json
import math
import os
import subprocess
import traceback
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from ._equity_gap_common import load_md
from . import run_ledger as run_ledger_module
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .v2b_equity_overlay_hp import build_regimes


REPO = Path(__file__).resolve().parents[1]
SOURCE_HUB = REPO / "live" / "state" / "v2b_equity_overlay_hp"
OUT = SOURCE_HUB / "robustness_20261208"
CHARTS = OUT / "charts"
CAMPAIGNS_PATH = SOURCE_HUB / "campaigns.csv"
PUBLISHED_LIFT_PATH = SOURCE_HUB / "overlay_lift.csv"
DSR_LEDGER = REPO / "data" / "validation" / "dsr_trial_ledger.csv"

SEED = 20261208
N_MATCHED = 5000
N_SHIFT = 2000
N_MASTER = 2000
N_ORDER = 2000
OVERLAYS = (
    "spy_sma150",
    "spy_sma200",
    "breadth50",
    "low_vol",
    "sma200_and_breadth50",
)
TRIAL_IDS = {
    "breadth": "TRL-2026-00210",
    "causality": "TRL-2026-00211",
    "annual": "TRL-2026-00212",
    "low_vol": "TRL-2026-00213",
    "order": "TRL-2026-00214",
}


def _progress(message: str) -> None:
    print(message, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as handle:
        handle.write(message + "\n")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _stable_seed(label: str) -> int:
    raw = hashlib.sha256((str(SEED) + "|" + label).encode("utf-8")).digest()
    return int.from_bytes(raw[:8], "little") % (2 ** 32 - 1)


def _fast_git_state(repo_root: Path) -> Dict[str, object]:
    """Return the commit without a full dirty-tree scan for this batch only."""
    try:
        process = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_root),
            check=False,
            capture_output=True,
            text=True,
        )
        commit = process.stdout.strip() if process.returncode == 0 else ""
    except OSError:
        commit = ""
    return {"repo_root": str(repo_root), "commit": commit, "dirty": True, "status_short": []}


def score_nets(nets: np.ndarray) -> Dict[str, float]:
    """Match the source study's cumulative-net stress convention exactly."""
    values = np.asarray(nets, dtype=float)
    if values.size == 0:
        return {"n": 0, "net": 0.0, "stress": 0.0, "ns": 0.0, "wr": 0.0, "avg": 0.0}
    equity = np.cumsum(values)
    peak = np.maximum.accumulate(equity)
    stress = float((equity - peak).min())
    net = float(values.sum())
    ns = net / abs(stress) if stress < 0 else (net if net > 0 else 0.0)
    return {
        "n": int(values.size),
        "net": net,
        "stress": stress,
        "ns": ns,
        "wr": float((values > 0).mean()),
        "avg": float(values.mean()),
    }


def score_mask(nets: np.ndarray, mask: np.ndarray) -> Dict[str, float]:
    base = score_nets(nets)
    overlay = score_nets(np.asarray(nets, dtype=float) * np.asarray(mask, dtype=bool))
    return {
        "n_base": base["n"],
        "n_taken": int(np.asarray(mask, dtype=bool).sum()),
        "net_base": base["net"],
        "stress_base": base["stress"],
        "ns_base": base["ns"],
        "net": overlay["net"],
        "stress": overlay["stress"],
        "ns": overlay["ns"],
        "d_net": overlay["net"] - base["net"],
        "d_stress": overlay["stress"] - base["stress"],
        "d_ns": overlay["ns"] - base["ns"],
    }


def empirical_p(actual: float, null_values: Sequence[float]) -> float:
    values = np.asarray(null_values, dtype=float)
    values = values[np.isfinite(values)]
    if values.size == 0:
        return float("nan")
    return float((1 + int(np.sum(values >= float(actual)))) / (1 + values.size))


def bh_qvalues(values: Sequence[float]) -> np.ndarray:
    p = np.asarray(values, dtype=float)
    out = np.full(p.shape, np.nan, dtype=float)
    finite = np.flatnonzero(np.isfinite(p))
    if finite.size == 0:
        return out
    order = finite[np.argsort(p[finite])]
    ranked = p[order] * finite.size / np.arange(1, finite.size + 1)
    ranked = np.minimum.accumulate(ranked[::-1])[::-1]
    out[order] = np.minimum(ranked, 1.0)
    return out


def _normalise_ticker(value: str) -> str:
    return str(value).strip().upper().replace(".", "-")


def build_original_breadth(md) -> pd.DataFrame:
    """Recreate the source's future-coverage-selected panel breadth."""
    prices = md.close.copy()
    columns = prices.columns[prices.notna().mean() > 0.70]
    prices = prices[columns]
    sma200 = prices.rolling(200, min_periods=150).mean()
    # This intentionally reproduces the source: unavailable names become False.
    raw = (prices > sma200).astype(float).mean(axis=1)
    return pd.DataFrame(
        {
            "original_breadth": raw,
            "original_panel_n": len(columns),
            "original_valid_n": (prices.notna() & sma200.notna()).sum(axis=1),
        }
    )


def build_pit_sp500_breadth(md) -> pd.DataFrame:
    """Breadth among point-in-time S&P 500 members with a valid D-1 SMA."""
    prices = md.close.sort_index()
    sma200 = prices.rolling(200, min_periods=150).mean()
    above = prices > sma200
    valid = prices.notna() & sma200.notna()

    history = md.hist500[["date", "tickers"]].dropna().sort_values("date").copy()
    history["date"] = pd.to_datetime(history["date"])
    membership = pd.merge_asof(
        pd.DataFrame({"date": prices.index}),
        history,
        on="date",
        direction="backward",
    ).set_index("date")["tickers"]

    available_columns = set(prices.columns)
    cache: Dict[str, Tuple[List[str], List[str]]] = {}
    breadth_values: List[float] = []
    total_member_counts: List[int] = []
    member_counts: List[int] = []
    valid_counts: List[int] = []
    missing_price_counts: List[int] = []
    missing_counts: List[int] = []
    for dt, raw_members in membership.items():
        key = "" if pd.isna(raw_members) else str(raw_members)
        if key not in cache:
            parsed = [_normalise_ticker(item) for item in key.split(",") if item]
            cache[key] = (parsed, [item for item in parsed if item in available_columns])
        all_members, members = cache[key]
        total_member_counts.append(len(all_members))
        member_counts.append(len(members))
        missing_price_counts.append(len(all_members) - len(members))
        if not members:
            breadth_values.append(float("nan"))
            valid_counts.append(0)
            missing_counts.append(0)
            continue
        usable = valid.loc[dt, members]
        usable_members = list(usable.index[usable.to_numpy(dtype=bool)])
        valid_counts.append(len(usable_members))
        missing_counts.append(len(members) - len(usable_members))
        if not usable_members:
            breadth_values.append(float("nan"))
        else:
            breadth_values.append(float(above.loc[dt, usable_members].mean()))
    return pd.DataFrame(
        {
            "pit_breadth": breadth_values,
            "pit_member_n_total": total_member_counts,
            "pit_member_n_with_price_column": member_counts,
            "pit_price_column_coverage": np.divide(
                member_counts,
                total_member_counts,
                out=np.full(len(member_counts), np.nan, dtype=float),
                where=np.asarray(total_member_counts) > 0,
            ),
            "pit_valid_n": valid_counts,
            "pit_missing_price_column_n": missing_price_counts,
            "pit_missing_or_warmup_n": missing_counts,
        },
        index=prices.index,
    )


def lagged_gate(raw: pd.Series, calendar: pd.DatetimeIndex) -> Tuple[pd.Series, pd.Series]:
    raw = raw.sort_index()
    gate = (raw > 0.50).astype(float).shift(1)
    source = pd.Series(raw.index, index=raw.index, dtype="datetime64[ns]").shift(1)
    gate = gate.reindex(calendar).ffill().fillna(0.0)
    source = source.reindex(calendar).ffill()
    return gate, source


def campaign_mask(campaigns: pd.DataFrame, gate: pd.Series) -> np.ndarray:
    values = gate.reindex(pd.DatetimeIndex(campaigns["entry_date"])).to_numpy(dtype=float)
    return np.isfinite(values) & (values >= 0.5)


def _book_key(market: str, slug: str) -> str:
    return "{}_{}".format(str(market).lower(), slug)


def _ordered_books(campaigns: pd.DataFrame) -> Iterable[Tuple[Tuple[str, str], pd.DataFrame]]:
    for market, slug in (("mnq", "S_1_0_0"), ("mnq", "S_1_1_3"), ("nq", "S_1_0_0"), ("nq", "S_1_1_3")):
        book = campaigns.loc[(campaigns["market"] == market) & (campaigns["slug"] == slug)].copy()
        if book.empty:
            continue
        # The published study performs a second date sort.  trade_id makes its
        # same-day tie order explicit and reproduces the published stress path.
        book = book.sort_values(["entry_date", "trade_id"], kind="mergesort").reset_index(drop=True)
        if not book["entry_date"].is_monotonic_increasing:
            raise ValueError("{} {} campaign tape is not chronological".format(market, slug))
        yield (market, slug), book


def verify_published_rows(
    campaigns: pd.DataFrame,
    regimes: Mapping[str, pd.Series],
) -> pd.DataFrame:
    published = pd.read_csv(PUBLISHED_LIFT_PATH)
    rows = []
    for (market, slug), book in _ordered_books(campaigns):
        nets = book["net_usd"].to_numpy(dtype=float)
        base = score_nets(nets)
        published_book = published.loc[(published["market"] == market) & (published["slug"] == slug)]
        if published_book.empty:
            raise ValueError("Published lift row missing for {} {}".format(market, slug))
        for overlay in OVERLAYS:
            expected = published_book.loc[published_book["overlay"] == overlay]
            if len(expected) != 1:
                raise ValueError("Expected one published {} {} {} row".format(market, slug, overlay))
            mask = campaign_mask(book, regimes[overlay])
            actual = score_mask(nets, mask)
            expected_row = expected.iloc[0]
            for name in ("net", "stress", "ns"):
                if not math.isclose(float(actual[name]), float(expected_row[name]), rel_tol=0.0, abs_tol=1e-8):
                    raise AssertionError(
                        "Published reproduction failed {} {} {} {}: {} != {}".format(
                            market, slug, overlay, name, actual[name], expected_row[name]
                        )
                    )
            if int(actual["n_taken"]) != int(expected_row["n_taken"]):
                raise AssertionError("Published n_taken reproduction failed")
            rows.append(
                {
                    "market": market,
                    "slug": slug,
                    "overlay": overlay,
                    "net_match": True,
                    "stress_match": True,
                    "ns_match": True,
                    "n_taken_match": True,
                    "base_net": base["net"],
                    "base_stress": base["stress"],
                    "base_ns": base["ns"],
                }
            )
    return pd.DataFrame(rows)


def _day_structure(campaigns: pd.DataFrame, actual_mask: np.ndarray):
    dates = pd.DatetimeIndex(campaigns["entry_date"])
    unique_dates = pd.DatetimeIndex(dates.unique()).sort_values()
    date_to_code = {date: index for index, date in enumerate(unique_dates)}
    codes = np.array([date_to_code[date] for date in dates], dtype=int)
    day_counts = np.bincount(codes, minlength=len(unique_dates))
    day_on = np.zeros(len(unique_dates), dtype=bool)
    for day_code in range(len(unique_dates)):
        flags = np.asarray(actual_mask, dtype=bool)[codes == day_code]
        if flags.size and not np.all(flags == flags[0]):
            raise AssertionError("A daily regime gate differs within one campaign date")
        day_on[day_code] = bool(flags[0]) if flags.size else False
    strata: List[Tuple[np.ndarray, int]] = []
    years = unique_dates.year
    for year in sorted(set(years)):
        for count in sorted(set(day_counts[years == year])):
            ids = np.flatnonzero((years == year) & (day_counts == count))
            taken = int(day_on[ids].sum())
            strata.append((ids, taken))
    return unique_dates, codes, day_on, strata


def run_matched_null(
    campaigns: pd.DataFrame,
    actual_mask: np.ndarray,
    *,
    n_perm: int,
    seed: int,
) -> Tuple[Dict[str, float], pd.DataFrame]:
    nets = campaigns["net_usd"].to_numpy(dtype=float)
    actual = score_mask(nets, actual_mask)
    _, codes, _, strata = _day_structure(campaigns, actual_mask)
    rng = np.random.default_rng(seed)
    rows: List[Dict[str, float]] = []
    for replicate in range(n_perm):
        selected_days = np.zeros(max(int(codes.max()) + 1, 0), dtype=bool)
        for ids, taken in strata:
            if taken:
                selected_days[rng.choice(ids, size=taken, replace=False)] = True
        mask = selected_days[codes]
        scored = score_mask(nets, mask)
        rows.append(
            {
                "replicate": replicate,
                "n_taken": scored["n_taken"],
                "net": scored["net"],
                "stress": scored["stress"],
                "ns": scored["ns"],
                "d_net": scored["d_net"],
                "d_stress": scored["d_stress"],
                "d_ns": scored["d_ns"],
            }
        )
    null = pd.DataFrame(rows)
    summary = dict(actual)
    summary.update(
        {
            "n_perm": int(len(null)),
            "p_d_ns": empirical_p(actual["d_ns"], null["d_ns"]),
            "p_d_net": empirical_p(actual["d_net"], null["d_net"]),
            "p_d_stress": empirical_p(actual["d_stress"], null["d_stress"]),
            "null_d_ns_p50": float(null["d_ns"].median()),
            "null_d_ns_p95": float(null["d_ns"].quantile(0.95)),
            "null_d_net_p50": float(null["d_net"].median()),
        }
    )
    return summary, null


def _shift_specs(
    campaigns: pd.DataFrame,
    gate: pd.Series,
) -> Tuple[np.ndarray, List[Tuple[np.ndarray, np.ndarray, np.ndarray]]]:
    dates = pd.DatetimeIndex(campaigns["entry_date"])
    specs = []
    for year in sorted(set(dates.year)):
        campaign_indices = np.flatnonzero(dates.year == year)
        calendar_dates = gate.index[gate.index.year == year]
        if len(calendar_dates) == 0:
            continue
        positions = calendar_dates.get_indexer(dates[campaign_indices])
        if np.any(positions < 0):
            raise ValueError("Campaign dates are absent from the union calendar")
        values = gate.reindex(calendar_dates).fillna(0.0).to_numpy(dtype=float) >= 0.5
        specs.append((campaign_indices, positions, values))
    return dates.to_numpy(), specs


def shifted_campaign_mask(
    n_campaigns: int,
    specs: Sequence[Tuple[np.ndarray, np.ndarray, np.ndarray]],
    rng: np.random.Generator,
) -> np.ndarray:
    mask = np.zeros(n_campaigns, dtype=bool)
    for campaign_indices, positions, values in specs:
        if len(values) <= 1:
            shifted = values
        else:
            offset = int(rng.integers(1, len(values)))
            shifted = np.roll(values, offset)
        mask[campaign_indices] = shifted[positions]
    return mask


def run_shift_null(
    campaigns: pd.DataFrame,
    actual_mask: np.ndarray,
    gate: pd.Series,
    *,
    n_perm: int,
    seed: int,
) -> Tuple[Dict[str, float], pd.DataFrame]:
    nets = campaigns["net_usd"].to_numpy(dtype=float)
    actual = score_mask(nets, actual_mask)
    _, specs = _shift_specs(campaigns, gate)
    rng = np.random.default_rng(seed)
    rows = []
    for replicate in range(n_perm):
        mask = shifted_campaign_mask(len(campaigns), specs, rng)
        scored = score_mask(nets, mask)
        rows.append(
            {
                "replicate": replicate,
                "n_taken": scored["n_taken"],
                "net": scored["net"],
                "stress": scored["stress"],
                "ns": scored["ns"],
                "d_net": scored["d_net"],
                "d_stress": scored["d_stress"],
                "d_ns": scored["d_ns"],
            }
        )
    null = pd.DataFrame(rows)
    summary = dict(actual)
    summary.update(
        {
            "n_perm": int(len(null)),
            "p_d_ns": empirical_p(actual["d_ns"], null["d_ns"]),
            "p_d_net": empirical_p(actual["d_net"], null["d_net"]),
            "p_d_stress": empirical_p(actual["d_stress"], null["d_stress"]),
            "null_d_ns_p50": float(null["d_ns"].median()),
            "null_d_ns_p95": float(null["d_ns"].quantile(0.95)),
            "null_d_net_p50": float(null["d_net"].median()),
        }
    )
    return summary, null


def run_master_null(
    campaigns: pd.DataFrame,
    gates: Mapping[str, pd.Series],
    *,
    n_perm: int,
    seed: int,
) -> Tuple[Dict[str, object], pd.DataFrame]:
    nets = campaigns["net_usd"].to_numpy(dtype=float)
    actual_scores = {
        name: score_mask(nets, campaign_mask(campaigns, gate)) for name, gate in gates.items()
    }
    actual_winner = max(actual_scores, key=lambda name: actual_scores[name]["d_ns"])
    actual_best = actual_scores[actual_winner]
    specs = {name: _shift_specs(campaigns, gate)[1] for name, gate in gates.items()}
    rng = np.random.default_rng(seed)
    rows = []
    for replicate in range(n_perm):
        scores = {}
        for name in gates:
            mask = shifted_campaign_mask(len(campaigns), specs[name], rng)
            scores[name] = score_mask(nets, mask)
        winner = max(scores, key=lambda name: scores[name]["d_ns"])
        best = scores[winner]
        rows.append(
            {
                "replicate": replicate,
                "winner": winner,
                "best_d_ns": best["d_ns"],
                "best_d_net": best["d_net"],
                "best_ns": best["ns"],
            }
        )
    null = pd.DataFrame(rows)
    summary: Dict[str, object] = {
        "actual_winner": actual_winner,
        "actual_best_d_ns": actual_best["d_ns"],
        "actual_best_d_net": actual_best["d_net"],
        "actual_best_ns": actual_best["ns"],
        "n_perm": int(len(null)),
        "p_best_d_ns": empirical_p(actual_best["d_ns"], null["best_d_ns"]),
        "p_best_d_net": empirical_p(actual_best["d_net"], null["best_d_net"]),
        "null_best_d_ns_p50": float(null["best_d_ns"].median()),
        "null_best_d_ns_p95": float(null["best_d_ns"].quantile(0.95)),
    }
    return summary, null


def run_same_day_order_sensitivity(
    campaigns: pd.DataFrame,
    actual_mask: np.ndarray,
    *,
    n_perm: int,
    seed: int,
) -> Tuple[Dict[str, float], pd.DataFrame]:
    """Randomize only campaign order inside each date and rescore path stress."""
    nets = campaigns["net_usd"].to_numpy(dtype=float)
    flags = np.asarray(actual_mask, dtype=bool)
    actual = score_mask(nets, flags)
    day_blocks = [
        group.index.to_numpy(dtype=int)
        for _, group in campaigns.reset_index(drop=True).groupby("entry_date", sort=True)
    ]
    rng = np.random.default_rng(seed)
    rows = []
    for replicate in range(n_perm):
        order = np.concatenate(
            [rng.permutation(block) if len(block) > 1 else block for block in day_blocks]
        )
        scored = score_mask(nets[order], flags[order])
        rows.append(
            {
                "replicate": replicate,
                "base_stress": scored["stress_base"],
                "base_ns": scored["ns_base"],
                "overlay_stress": scored["stress"],
                "overlay_ns": scored["ns"],
                "d_ns": scored["d_ns"],
            }
        )
    distribution = pd.DataFrame(rows)
    summary = {
        "actual_base_stress": actual["stress_base"],
        "actual_base_ns": actual["ns_base"],
        "actual_overlay_stress": actual["stress"],
        "actual_overlay_ns": actual["ns"],
        "actual_d_ns": actual["d_ns"],
        "d_ns_min": float(distribution["d_ns"].min()),
        "d_ns_p05": float(distribution["d_ns"].quantile(0.05)),
        "d_ns_p50": float(distribution["d_ns"].median()),
        "d_ns_p95": float(distribution["d_ns"].quantile(0.95)),
        "d_ns_max": float(distribution["d_ns"].max()),
        "actual_percentile": float((distribution["d_ns"] <= actual["d_ns"]).mean()),
        "n_perm": int(len(distribution)),
    }
    return summary, distribution


def annual_rows(
    campaigns: pd.DataFrame,
    mask: np.ndarray,
    *,
    market: str,
    slug: str,
    definition: str,
    overlay: str,
) -> pd.DataFrame:
    data = campaigns.copy()
    data["gate_on"] = np.asarray(mask, dtype=bool)
    data["year"] = data["entry_date"].dt.year
    rows = []
    for year, group in data.groupby("year", sort=True):
        idx = group.index.to_numpy(dtype=int)
        nets = campaigns.loc[idx, "net_usd"].to_numpy(dtype=float)
        flags = data.loc[idx, "gate_on"].to_numpy(dtype=bool)
        scored = score_mask(nets, flags)
        first_date = pd.Timestamp(group["entry_date"].min())
        last_date = pd.Timestamp(group["entry_date"].max())
        complete = (first_date.month == 1 or (first_date.month == 2 and first_date.day <= 1)) and (
            last_date.month >= 12 or (last_date.month == 11 and last_date.day >= 30)
        )
        rows.append(
            {
                "market": market,
                "slug": slug,
                "definition": definition,
                "overlay": overlay,
                "year": int(year),
                "first_entry_date": first_date.date().isoformat(),
                "last_entry_date": last_date.date().isoformat(),
                "complete_year": bool(complete),
                **scored,
            }
        )
    return pd.DataFrame(rows)


def prequential_rows(
    campaigns: pd.DataFrame,
    mask: np.ndarray,
    annual: pd.DataFrame,
    *,
    market: str,
    slug: str,
    definition: str,
) -> pd.DataFrame:
    data = campaigns.copy()
    data["gate_on"] = np.asarray(mask, dtype=bool)
    data["year"] = data["entry_date"].dt.year
    complete_years = sorted(annual.loc[annual["complete_year"], "year"].astype(int).unique())
    rows = []
    for position in range(2, len(complete_years)):
        test_year = complete_years[position]
        train_years = complete_years[:position]
        train = data.loc[data["year"].isin(train_years)]
        test = data.loc[data["year"] == test_year]
        train_score = score_mask(
            train["net_usd"].to_numpy(dtype=float), train["gate_on"].to_numpy(dtype=bool)
        )
        test_score = score_mask(
            test["net_usd"].to_numpy(dtype=float), test["gate_on"].to_numpy(dtype=bool)
        )
        adopt = bool(train_score["d_ns"] > 0)
        selected_net = test_score["net"] if adopt else test_score["net_base"]
        rows.append(
            {
                "market": market,
                "slug": slug,
                "definition": definition,
                "test_year": test_year,
                "train_years": ";".join(str(year) for year in train_years),
                "train_d_ns": train_score["d_ns"],
                "adopt_breadth": adopt,
                "test_base_net": test_score["net_base"],
                "test_overlay_net": test_score["net"],
                "test_d_net": test_score["d_net"],
                "test_base_ns": test_score["ns_base"],
                "test_overlay_ns": test_score["ns"],
                "test_d_ns": test_score["d_ns"],
                "selected_net": selected_net,
                "selected_d_net": selected_net - test_score["net_base"],
            }
        )
    return pd.DataFrame(rows)


def drawdown_episode(
    campaigns: pd.DataFrame,
    mask: np.ndarray,
    *,
    market: str,
    slug: str,
    definition: str,
) -> Dict[str, object]:
    nets = campaigns["net_usd"].to_numpy(dtype=float)
    equity = np.cumsum(nets)
    peaks = np.maximum.accumulate(equity)
    drawdown = equity - peaks
    trough = int(np.argmin(drawdown))
    peak = int(np.argmax(equity[: trough + 1]))
    start = min(peak + 1, trough)
    episode_slice = slice(start, trough + 1)
    overlay_nets = nets * np.asarray(mask, dtype=bool)
    recent = campaigns["entry_date"] >= pd.Timestamp("2025-01-01")
    recent_base = score_nets(nets[recent.to_numpy(dtype=bool)])
    recent_overlay = score_nets(overlay_nets[recent.to_numpy(dtype=bool)])
    overlay_full = score_nets(overlay_nets)
    return {
        "market": market,
        "slug": slug,
        "definition": definition,
        "peak_date": pd.Timestamp(campaigns.iloc[peak]["entry_date"]).date().isoformat(),
        "episode_start_date": pd.Timestamp(campaigns.iloc[start]["entry_date"]).date().isoformat(),
        "trough_date": pd.Timestamp(campaigns.iloc[trough]["entry_date"]).date().isoformat(),
        "base_episode_net": float(nets[episode_slice].sum()),
        "overlay_same_episode_net": float(overlay_nets[episode_slice].sum()),
        "episode_campaigns": int(trough - start + 1),
        "episode_taken": int(np.asarray(mask, dtype=bool)[episode_slice].sum()),
        "base_full_stress": float(drawdown[trough]),
        "overlay_full_stress": overlay_full["stress"],
        "recent_base_net": recent_base["net"],
        "recent_base_stress": recent_base["stress"],
        "recent_overlay_net": recent_overlay["net"],
        "recent_overlay_stress": recent_overlay["stress"],
    }


def _update_trials(updates: Mapping[str, Mapping[str, object]]) -> None:
    lines = DSR_LEDGER.read_text(encoding="utf-8").splitlines(keepends=True)
    header = None
    header_map: Dict[str, int] = {}
    found = set()
    for index, line in enumerate(lines):
        if line.startswith("#") or not line.strip():
            continue
        parsed = next(csv.reader([line.rstrip("\r\n")]))
        if header is None:
            header = parsed
            header_map = {name: position for position, name in enumerate(header)}
            continue
        trial_id = parsed[0] if parsed else ""
        if trial_id not in updates:
            continue
        if len(parsed) != len(header):
            raise RuntimeError("{} has {} fields; expected {}".format(trial_id, len(parsed), len(header)))
        for name, value in updates[trial_id].items():
            parsed[header_map[name]] = "" if value is None else str(value)
        buffer = io.StringIO(newline="")
        csv.writer(buffer, lineterminator="\n").writerow(parsed)
        lines[index] = buffer.getvalue()
        found.add(trial_id)
    missing = set(updates).difference(found)
    if missing:
        raise RuntimeError("DSR trials not found: {}".format(sorted(missing)))
    temporary = DSR_LEDGER.with_name("{}.{}.tmp".format(DSR_LEDGER.name, os.getpid()))
    temporary.write_text("".join(lines), encoding="utf-8")
    temporary.replace(DSR_LEDGER)


def _fmt_money(value: float) -> str:
    return "${:,.0f}".format(float(value))


def _fmt_p(value: float) -> str:
    return "{:.4f}".format(float(value)) if np.isfinite(value) else "n/a"


def _markdown_table(frame: pd.DataFrame, columns: Sequence[str], formats: Mapping[str, str]) -> List[str]:
    lines = ["| " + " | ".join(columns) + " |", "|" + "|".join("---:" for _ in columns) + "|"]
    for _, row in frame.iterrows():
        cells = []
        for column in columns:
            value = row[column]
            fmt = formats.get(column, "{}")
            if fmt == "money":
                cells.append(_fmt_money(float(value)))
            elif fmt == "pct":
                cells.append("{:.1%}".format(float(value)))
            elif fmt == "p":
                cells.append(_fmt_p(float(value)))
            else:
                cells.append(fmt.format(value))
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def _write_charts(null_summary: pd.DataFrame, annual: pd.DataFrame, drawdowns: pd.DataFrame) -> None:
    CHARTS.mkdir(parents=True, exist_ok=True)
    pit = null_summary.loc[
        (null_summary["overlay"] == "breadth50") & (null_summary["definition"] == "pit_sp500")
    ].copy()
    if not pit.empty:
        pit["case"] = pit["market"].str.upper() + " " + pit["slug"]
        x = np.arange(len(pit))
        width = 0.36
        fig, ax = plt.subplots(figsize=(9.5, 4.8))
        ax.bar(x - width / 2, pit["matched_p_d_ns"], width, label="matched exposure", color="#126782")
        ax.bar(x + width / 2, pit["shift_p_d_ns"], width, label="calendar shift", color="#d17a22")
        ax.axhline(0.05, color="#b42318", lw=1.0, ls="--", label="p=0.05")
        ax.axhline(0.10, color="#666", lw=0.8, ls=":", label="p=0.10")
        ax.set_xticks(x)
        ax.set_xticklabels(pit["case"], rotation=20, ha="right")
        ax.set_ylim(0, min(1.0, max(0.15, float(pit[["matched_p_d_ns", "shift_p_d_ns"]].max().max()) * 1.15)))
        ax.set_ylabel("Empirical p-value for ΔN/S")
        ax.set_title("PIT-membership / available-price breadth50 null tests")
        ax.legend(fontsize=8)
        fig.tight_layout()
        fig.savefig(CHARTS / "pit_breadth50_null_pvalues.png", dpi=150)
        plt.close(fig)

    complete = annual.loc[
        (annual["overlay"] == "breadth50")
        & (annual["definition"] == "pit_sp500")
        & annual["complete_year"]
    ].copy()
    if not complete.empty:
        fig, ax = plt.subplots(figsize=(10.5, 5.0))
        for (market, slug), group in complete.groupby(["market", "slug"]):
            ax.plot(group["year"], group["d_net"], marker="o", lw=1.4, label="{} {}".format(market.upper(), slug))
        ax.axhline(0, color="#444", lw=0.9)
        ax.set_title("PIT-membership / available-price breadth50 annual net lift")
        ax.set_xlabel("Calendar year")
        ax.set_ylabel("Overlay net minus base net ($)")
        ax.legend(fontsize=8)
        ax.grid(alpha=0.2)
        fig.tight_layout()
        fig.savefig(CHARTS / "pit_breadth50_annual_net_lift.png", dpi=150)
        plt.close(fig)

    pit_dd = drawdowns.loc[drawdowns["definition"] == "pit_sp500"].copy()
    if not pit_dd.empty:
        pit_dd["case"] = pit_dd["market"].str.upper() + " " + pit_dd["slug"]
        x = np.arange(len(pit_dd))
        width = 0.36
        fig, ax = plt.subplots(figsize=(9.5, 4.8))
        ax.bar(x - width / 2, pit_dd["base_episode_net"], width, label="base", color="#a33d2d")
        ax.bar(x + width / 2, pit_dd["overlay_same_episode_net"], width, label="breadth50", color="#2d6a4f")
        ax.axhline(0, color="#444", lw=0.8)
        ax.set_xticks(x)
        ax.set_xticklabels(pit_dd["case"], rotation=20, ha="right")
        ax.set_ylabel("Net during base worst-stress episode ($)")
        ax.set_title("PIT-membership / available-price breadth50 in base stress episodes")
        ax.legend()
        fig.tight_layout()
        fig.savefig(CHARTS / "pit_breadth50_base_stress_episodes.png", dpi=150)
        plt.close(fig)


def _render_report(
    null_summary: pd.DataFrame,
    master: pd.DataFrame,
    annual: pd.DataFrame,
    prequential: pd.DataFrame,
    drawdowns: pd.DataFrame,
    order_summary: pd.DataFrame,
    timing: pd.DataFrame,
    daily: pd.DataFrame,
    source_sha: str,
    run_ids: Mapping[str, str],
) -> Tuple[str, str]:
    breadth = null_summary.loc[null_summary["overlay"] == "breadth50"].copy()
    pit = breadth.loc[breadth["definition"] == "pit_sp500"].copy()
    original = breadth.loc[breadth["definition"] == "original_panel"].copy()
    low_vol = null_summary.loc[
        (null_summary["market"] == "nq")
        & (null_summary["slug"] == "S_1_0_0")
        & (null_summary["overlay"] == "low_vol")
    ].iloc[0]
    low_master = master.loc[(master["market"] == "nq") & (master["slug"] == "S_1_0_0")].iloc[0]
    complete_pit = annual.loc[
        (annual["definition"] == "pit_sp500")
        & (annual["overlay"] == "breadth50")
        & annual["complete_year"]
    ]
    positive_cases = int((pit["d_ns"] > 0).sum())
    matched_passes = int((pit["matched_q_d_ns"] <= 0.10).sum())
    shift_passes = int((pit["shift_q_d_ns"] <= 0.10).sum())
    timing_violations = int(timing["timing_violation"].sum())
    disagreement = float(timing["breadth_gate_disagrees"].mean())
    feature_dates = pd.DatetimeIndex(timing["pit_feature_date"].dropna().unique())
    feature_coverage = daily.reindex(feature_dates)["pit_price_column_coverage"].dropna()
    recent_coverage = feature_coverage.loc[feature_coverage.index >= pd.Timestamp("2021-01-01")]
    coverage_min = float(feature_coverage.min())
    coverage_median = float(feature_coverage.median())
    coverage_latest = float(feature_coverage.sort_index().iloc[-1])
    recent_coverage_min = float(recent_coverage.min())

    if positive_cases == 4 and matched_passes >= 3 and shift_passes >= 3:
        stance = "Breadth50 survives as a post-hoc research candidate under PIT membership, but is not promoted without a genuinely unseen holdout."
    elif positive_cases >= 3:
        stance = "Breadth50 remains directionally interesting, but null and/or PIT-universe evidence is not strong enough for deployment."
    else:
        stance = "Breadth50 does not survive the causal-universe robustness check consistently; retain the ungated books."

    lines = [
        "# v2b equity-overlay robustness",
        "",
        "**Status:** post-selection robustness on a frozen campaign tape. No broker replay and no promotion authority.",
        "",
        "## Decision",
        "",
        "- {}".format(stance),
        "- The published original-panel breadth rows were reproduced exactly before the tests ran.",
        "- The original breadth universe is not fully causal: it selects columns using full-sample (>70%) data coverage.",
        "- Breadth-gate timestamp ordering itself is clean: {} D-1 feature-date violations across {:,} campaigns.".format(
            timing_violations, len(timing)
        ),
        "- Original and PIT breadth gates disagree on {:.1%} of campaign rows, so the universe correction is material.".format(disagreement),
        "- The PIT-membership replacement is not a complete historical constituent panel: available price columns cover {:.1%}-{:.1%} of recorded members on feature dates (median {:.1%}; 2021+ minimum {:.1%}).".format(
            coverage_min, coverage_latest, coverage_median, recent_coverage_min
        ),
        "",
        "## Breadth50 nulls",
        "",
        "Empirical p-values are right-tail tests of whole-book ΔN/S. Matched nulls preserve year, daily campaign count,",
        "and exact taken-campaign count. Shift nulls preserve calendar clustering but may vary campaign coverage.",
        "BH q-values adjust the four correlated MNQ/NQ book checks within each definition and null family.",
        "",
    ]
    table = pd.concat([original, pit], ignore_index=True)
    table["case"] = table["market"].str.upper() + " " + table["slug"]
    table["universe"] = table["definition"].map(
        {
            "original_panel": "original future-coverage panel",
            "pit_sp500": "PIT membership / available prices",
        }
    )
    lines += _markdown_table(
        table,
        ["case", "universe", "n_taken", "d_net", "d_ns", "matched_p_d_ns", "matched_q_d_ns", "shift_p_d_ns", "shift_q_d_ns"],
        {
            "case": "{}",
            "universe": "{}",
            "n_taken": "{:.0f}",
            "d_net": "money",
            "d_ns": "{:+.2f}",
            "matched_p_d_ns": "p",
            "matched_q_d_ns": "p",
            "shift_p_d_ns": "p",
            "shift_q_d_ns": "p",
        },
    )

    lines += [
        "",
        "## Selection-aware best-of-five null",
        "",
    ]
    master_table = master.copy()
    master_table["case"] = master_table["market"].str.upper() + " " + master_table["slug"]
    lines += _markdown_table(
        master_table,
        ["case", "actual_winner", "actual_best_d_ns", "p_best_d_ns", "null_best_d_ns_p95"],
        {
            "case": "{}",
            "actual_winner": "{}",
            "actual_best_d_ns": "{:+.2f}",
            "p_best_d_ns": "p",
            "null_best_d_ns_p95": "{:+.2f}",
        },
    )

    lines += [
        "",
        "## Same-day campaign-order sensitivity",
        "",
        "This diagnostic was added after the fail-closed reproduction check exposed that date-only tie order changes stress.",
        "The published path is now reproduced with explicit `(entry_date, trade_id)` order; the table shows the",
        "ΔN/S range from 2,000 random permutations only within dates containing multiple campaigns.",
        "",
    ]
    order_table = order_summary.copy()
    order_table["case"] = order_table["market"].str.upper() + " " + order_table["slug"]
    lines += _markdown_table(
        order_table,
        ["case", "definition", "actual_d_ns", "d_ns_p05", "d_ns_p50", "d_ns_p95", "actual_percentile"],
        {
            "case": "{}",
            "definition": "{}",
            "actual_d_ns": "{:+.2f}",
            "d_ns_p05": "{:+.2f}",
            "d_ns_p50": "{:+.2f}",
            "d_ns_p95": "{:+.2f}",
            "actual_percentile": "pct",
        },
    )

    lines += [
        "",
        "## NQ S_1_0_0 low-vol lead",
        "",
        "- Observed ΔN/S {:+.2f}; matched p={}, shift p={}, selection-aware best-of-five p={}.".format(
            float(low_vol["d_ns"]),
            _fmt_p(float(low_vol["matched_p_d_ns"])),
            _fmt_p(float(low_vol["shift_p_d_ns"])),
            _fmt_p(float(low_master["p_best_d_ns"])),
        ),
        "- Treat it as a lead only. It was selected from five overlays on the weakest base and removes about 40% of campaigns.",
        "",
        "## Annual stability",
        "",
    ]
    stability_rows = []
    for (market, slug), group in complete_pit.groupby(["market", "slug"]):
        stability_rows.append(
            {
                "case": "{} {}".format(market.upper(), slug),
                "complete_years": len(group),
                "net_lift_years": int((group["d_net"] > 0).sum()),
                "ns_lift_years": int((group["d_ns"] > 0).sum()),
                "total_d_net": float(group["d_net"].sum()),
            }
        )
    stability = pd.DataFrame(stability_rows)
    lines += _markdown_table(
        stability,
        ["case", "complete_years", "net_lift_years", "ns_lift_years", "total_d_net"],
        {
            "case": "{}",
            "complete_years": "{:.0f}",
            "net_lift_years": "{:.0f}",
            "ns_lift_years": "{:.0f}",
            "total_d_net": "money",
        },
    )
    if prequential.empty:
        lines += ["", "No case has enough complete years for the fixed two-year prequential diagnostic."]
    else:
        preq = (
            prequential.groupby(["market", "slug", "definition"], as_index=False)
            .agg(
                test_years=("test_year", "size"),
                adopted_years=("adopt_breadth", "sum"),
                positive_test_net_lift=("test_d_net", lambda values: int((values > 0).sum())),
                selected_d_net=("selected_d_net", "sum"),
            )
        )
        preq = preq.loc[preq["definition"] == "pit_sp500"].copy()
        preq["case"] = preq["market"].str.upper() + " " + preq["slug"]
        lines += ["", "Retrospective expanding prequential diagnostic (not true OOS):", ""]
        lines += _markdown_table(
            preq,
            ["case", "test_years", "adopted_years", "positive_test_net_lift", "selected_d_net"],
            {
                "case": "{}",
                "test_years": "{:.0f}",
                "adopted_years": "{:.0f}",
                "positive_test_net_lift": "{:.0f}",
                "selected_d_net": "money",
            },
        )

    lines += [
        "",
        "## Stress episodes and recent tape",
        "",
        "No NQ/MNQ plain-OCO demo maps to these books in `live/demo`, so the requested demo-loss check cannot be made honestly.",
        "The table instead evaluates PIT breadth during each frozen base book's worst cumulative-stress episode.",
        "",
    ]
    pit_dd = drawdowns.loc[drawdowns["definition"] == "pit_sp500"].copy()
    pit_dd["case"] = pit_dd["market"].str.upper() + " " + pit_dd["slug"]
    lines += _markdown_table(
        pit_dd,
        ["case", "episode_start_date", "trough_date", "base_episode_net", "overlay_same_episode_net", "episode_taken", "episode_campaigns", "recent_base_net", "recent_overlay_net"],
        {
            "case": "{}",
            "episode_start_date": "{}",
            "trough_date": "{}",
            "base_episode_net": "money",
            "overlay_same_episode_net": "money",
            "episode_taken": "{:.0f}",
            "episode_campaigns": "{:.0f}",
            "recent_base_net": "money",
            "recent_overlay_net": "money",
        },
    )

    lines += [
        "",
        "## Limits",
        "",
        "- MNQ and NQ are the same underlying index exposure, not independent replications.",
        "- The three 2021-start books have only two complete calendar years under the fixed rule (2024-2025); 2021-2023 and 2026 are partial tape years.",
        "- Every result is post-selection because the overlay table was inspected before this suite was registered.",
        "- PIT membership is applied backward-only, but the adjusted-close panel omits many older constituents: feature-date price-column coverage starts at {:.1%}, versus at least {:.1%} from 2021 onward. This is not a full survivorship-free breadth history.".format(
            coverage_min, recent_coverage_min
        ),
        "- The PIT panel uses retrospectively adjusted closes; the D-1 lag prevents future bars, but vendor restatements remain a data caveat.",
        "- Stress is the source study's single worst cumulative campaign path, not intrabar broker MTM stress.",
        "",
        "## Reproducibility",
        "",
        "- Frozen campaign SHA-256: `{}`".format(source_sha),
        "- Trials: `{}`, `{}`, `{}`, `{}`, `{}`".format(
            TRIAL_IDS["breadth"],
            TRIAL_IDS["causality"],
            TRIAL_IDS["annual"],
            TRIAL_IDS["low_vol"],
            TRIAL_IDS["order"],
        ),
        "- Runs: `{}`".format("`, `".join(run_ids.values())),
        "- Seed: `{}`; matched `{:,}`, shift `{:,}`, master `{:,}`, same-day order `{:,}` permutations.".format(
            SEED, N_MATCHED, N_SHIFT, N_MASTER, N_ORDER
        ),
        "- Independent saved-artifact reconciliation: [`RECONCILIATION.md`](RECONCILIATION.md); rerun with `python -m live.v2b_equity_overlay_robustness_reconcile`.",
        "- Artifacts: `null_summary.csv`, `null_distributions.csv.gz`, `master_summary.csv`, `master_null_distributions.csv.gz`,",
        "  `annual_breakdown.csv`, `prequential_walk_forward.csv`, `drawdown_periods.csv`, `same_day_order_summary.csv`,",
        "  `same_day_order_distributions.csv.gz`, `timing_audit.csv`,",
        "  `daily_breadth.csv`, `charts/`.",
        "",
    ]
    report = "\n".join(lines)
    email = "\n".join(
        [
            "v2b equity-overlay robustness complete",
            "Hub: live/state/v2b_equity_overlay_hp/robustness_20261208/",
            "",
            stance,
            "PIT breadth positive in {}/4 cases; matched q<=0.10 in {}/4; shift q<=0.10 in {}/4.".format(
                positive_cases, matched_passes, shift_passes
            ),
            "Original/PIT gate disagreement: {:.1%}; D-1 timing violations: {}.".format(disagreement, timing_violations),
            "PIT available-price coverage on feature dates: {:.1%}-{:.1%} (median {:.1%}).".format(
                coverage_min, coverage_latest, coverage_median
            ),
            "NQ S_1_0_0 low-vol selection-aware p={}.".format(_fmt_p(float(low_master["p_best_d_ns"]))),
            "",
            "Post-selection research only; no live/demo promotion.",
        ]
    )
    return report, email


def run_analysis(run_ids: Mapping[str, str]) -> Dict[str, object]:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    source_sha = _sha256(CAMPAIGNS_PATH)
    campaigns = pd.read_csv(CAMPAIGNS_PATH)
    campaigns["entry_date"] = pd.to_datetime(campaigns["entry_date"], errors="raise")
    campaigns["net_usd"] = pd.to_numeric(campaigns["net_usd"], errors="raise")
    if campaigns["trade_id"].duplicated().any():
        raise ValueError("Frozen campaign tape has duplicate trade_id values")
    if not np.isfinite(campaigns["net_usd"].to_numpy(dtype=float)).all():
        raise ValueError("Frozen campaign tape has non-finite net_usd")
    _progress("loaded {:,} frozen campaigns sha256={}".format(len(campaigns), source_sha))

    md = load_md(["SPY"], OUT)
    dates = pd.DatetimeIndex(sorted(campaigns["entry_date"].unique()))
    calendar = md.close.index.union(dates).sort_values()
    original_regimes = build_regimes(md, calendar)
    reproduction = verify_published_rows(campaigns, original_regimes)
    reproduction.to_csv(OUT / "published_reproduction.csv", index=False)
    _progress("reproduced all {} published overlay rows exactly".format(len(reproduction)))

    original_daily = build_original_breadth(md)
    pit_daily = build_pit_sp500_breadth(md)
    daily = original_daily.join(pit_daily, how="outer").sort_index()
    original_gate, original_source = lagged_gate(daily["original_breadth"], calendar)
    pit_gate, pit_source = lagged_gate(daily["pit_breadth"], calendar)
    daily = daily.reindex(calendar)
    daily["original_gate"] = original_gate
    daily["original_feature_date"] = original_source
    daily["pit_gate"] = pit_gate
    daily["pit_feature_date"] = pit_source
    daily.index.name = "date"
    daily.to_csv(OUT / "daily_breadth.csv")

    # Use PIT breadth for the causal replacement of the breadth-dependent combo.
    pit_regimes = dict(original_regimes)
    pit_regimes["breadth50"] = pit_gate
    pit_regimes["sma200_and_breadth50"] = (
        (original_regimes["spy_sma200"] >= 0.5) & (pit_gate >= 0.5)
    ).astype(float)

    enriched_parts = []
    timing_parts = []
    for (market, slug), book in _ordered_books(campaigns):
        original_mask = campaign_mask(book, original_gate)
        pit_mask = campaign_mask(book, pit_gate)
        entry_dates = pd.DatetimeIndex(book["entry_date"])
        original_features = original_source.reindex(entry_dates).to_numpy()
        pit_features = pit_source.reindex(entry_dates).to_numpy()
        timing_violation = []
        for entry, orig_feature, pit_feature in zip(entry_dates, original_features, pit_features):
            violation = pd.isna(orig_feature) or pd.isna(pit_feature)
            if not violation:
                violation = not (pd.Timestamp(orig_feature) < entry and pd.Timestamp(pit_feature) < entry)
            timing_violation.append(bool(violation))
        enriched = book.copy()
        enriched["original_breadth50"] = original_mask
        enriched["pit_breadth50"] = pit_mask
        enriched["original_feature_date"] = original_features
        enriched["pit_feature_date"] = pit_features
        for name, gate in original_regimes.items():
            enriched[name] = campaign_mask(book, gate)
        enriched_parts.append(enriched)
        timing_parts.append(
            pd.DataFrame(
                {
                    "trade_id": book["trade_id"],
                    "market": market,
                    "slug": slug,
                    "entry_date": entry_dates,
                    "original_feature_date": original_features,
                    "pit_feature_date": pit_features,
                    "original_breadth50": original_mask,
                    "pit_breadth50": pit_mask,
                    "breadth_gate_disagrees": original_mask != pit_mask,
                    "timing_violation": timing_violation,
                }
            )
        )
    enriched_all = pd.concat(enriched_parts, ignore_index=True)
    timing = pd.concat(timing_parts, ignore_index=True)
    enriched_all.to_csv(OUT / "campaigns_enriched.csv", index=False)
    timing.to_csv(OUT / "timing_audit.csv", index=False)
    if timing["timing_violation"].any():
        raise AssertionError("Breadth feature timing violations found")
    _progress("timing audit clean; original/PIT flags disagree on {:.1%} of campaigns".format(timing["breadth_gate_disagrees"].mean()))

    null_summaries = []
    null_distributions = []
    master_summaries = []
    master_distributions = []
    annual_frames = []
    prequential_frames = []
    drawdown_rows = []
    order_summaries = []
    order_distributions = []

    for (market, slug), book in _ordered_books(campaigns):
        key = _book_key(market, slug)
        gates_by_definition = {
            "original_panel": original_gate,
            "pit_sp500": pit_gate,
        }
        for definition, gate in gates_by_definition.items():
            actual_mask = campaign_mask(book, gate)
            matched_summary, matched_null = run_matched_null(
                book,
                actual_mask,
                n_perm=N_MATCHED,
                seed=_stable_seed("matched|{}|{}".format(key, definition)),
            )
            shift_summary, shift_null = run_shift_null(
                book,
                actual_mask,
                gate,
                n_perm=N_SHIFT,
                seed=_stable_seed("shift|{}|{}".format(key, definition)),
            )
            null_summaries.append(
                {
                    "market": market,
                    "slug": slug,
                    "definition": definition,
                    "overlay": "breadth50",
                    **{name: matched_summary[name] for name in ("n_base", "n_taken", "net_base", "stress_base", "ns_base", "net", "stress", "ns", "d_net", "d_stress", "d_ns")},
                    "matched_p_d_ns": matched_summary["p_d_ns"],
                    "matched_p_d_net": matched_summary["p_d_net"],
                    "matched_p_d_stress": matched_summary["p_d_stress"],
                    "matched_null_d_ns_p50": matched_summary["null_d_ns_p50"],
                    "matched_null_d_ns_p95": matched_summary["null_d_ns_p95"],
                    "shift_p_d_ns": shift_summary["p_d_ns"],
                    "shift_p_d_net": shift_summary["p_d_net"],
                    "shift_p_d_stress": shift_summary["p_d_stress"],
                    "shift_null_d_ns_p50": shift_summary["null_d_ns_p50"],
                    "shift_null_d_ns_p95": shift_summary["null_d_ns_p95"],
                }
            )
            for test, distribution in (("matched", matched_null), ("shift", shift_null)):
                out = distribution.copy()
                out.insert(0, "test", test)
                out.insert(0, "overlay", "breadth50")
                out.insert(0, "definition", definition)
                out.insert(0, "slug", slug)
                out.insert(0, "market", market)
                null_distributions.append(out)

            annual = annual_rows(
                book,
                actual_mask,
                market=market,
                slug=slug,
                definition=definition,
                overlay="breadth50",
            )
            annual_frames.append(annual)
            prequential = prequential_rows(
                book,
                actual_mask,
                annual,
                market=market,
                slug=slug,
                definition=definition,
            )
            if not prequential.empty:
                prequential_frames.append(prequential)
            drawdown_rows.append(
                drawdown_episode(
                    book,
                    actual_mask,
                    market=market,
                    slug=slug,
                    definition=definition,
                )
            )
            order_summary, order_null = run_same_day_order_sensitivity(
                book,
                actual_mask,
                n_perm=N_ORDER,
                seed=_stable_seed("same_day_order|{}|{}".format(key, definition)),
            )
            order_summaries.append(
                {
                    "market": market,
                    "slug": slug,
                    "definition": definition,
                    **order_summary,
                }
            )
            order_out = order_null.copy()
            order_out.insert(0, "definition", definition)
            order_out.insert(0, "slug", slug)
            order_out.insert(0, "market", market)
            order_distributions.append(order_out)
            _progress(
                "{} {} {} breadth ΔN/S={:+.3f} matched_p={:.4f} shift_p={:.4f}".format(
                    market, slug, definition, matched_summary["d_ns"], matched_summary["p_d_ns"], shift_summary["p_d_ns"]
                )
            )

        # Selection-aware null uses the exact five original study masks.
        master_summary, master_null = run_master_null(
            book,
            {name: original_regimes[name] for name in OVERLAYS},
            n_perm=N_MASTER,
            seed=_stable_seed("master|{}".format(key)),
        )
        master_summaries.append({"market": market, "slug": slug, **master_summary})
        master_out = master_null.copy()
        master_out.insert(0, "slug", slug)
        master_out.insert(0, "market", market)
        master_distributions.append(master_out)

        if market == "nq" and slug == "S_1_0_0":
            low_gate = original_regimes["low_vol"]
            low_mask = campaign_mask(book, low_gate)
            low_matched, low_matched_null = run_matched_null(
                book,
                low_mask,
                n_perm=N_MATCHED,
                seed=_stable_seed("matched|nq_s100|low_vol"),
            )
            low_shift, low_shift_null = run_shift_null(
                book,
                low_mask,
                low_gate,
                n_perm=N_SHIFT,
                seed=_stable_seed("shift|nq_s100|low_vol"),
            )
            null_summaries.append(
                {
                    "market": market,
                    "slug": slug,
                    "definition": "original_panel",
                    "overlay": "low_vol",
                    **{name: low_matched[name] for name in ("n_base", "n_taken", "net_base", "stress_base", "ns_base", "net", "stress", "ns", "d_net", "d_stress", "d_ns")},
                    "matched_p_d_ns": low_matched["p_d_ns"],
                    "matched_p_d_net": low_matched["p_d_net"],
                    "matched_p_d_stress": low_matched["p_d_stress"],
                    "matched_null_d_ns_p50": low_matched["null_d_ns_p50"],
                    "matched_null_d_ns_p95": low_matched["null_d_ns_p95"],
                    "shift_p_d_ns": low_shift["p_d_ns"],
                    "shift_p_d_net": low_shift["p_d_net"],
                    "shift_p_d_stress": low_shift["p_d_stress"],
                    "shift_null_d_ns_p50": low_shift["null_d_ns_p50"],
                    "shift_null_d_ns_p95": low_shift["null_d_ns_p95"],
                }
            )
            for test, distribution in (("matched", low_matched_null), ("shift", low_shift_null)):
                out = distribution.copy()
                out.insert(0, "test", test)
                out.insert(0, "overlay", "low_vol")
                out.insert(0, "definition", "original_panel")
                out.insert(0, "slug", slug)
                out.insert(0, "market", market)
                null_distributions.append(out)

    null_summary = pd.DataFrame(null_summaries)
    for definition in ("original_panel", "pit_sp500"):
        select = (null_summary["overlay"] == "breadth50") & (null_summary["definition"] == definition)
        null_summary.loc[select, "matched_q_d_ns"] = bh_qvalues(null_summary.loc[select, "matched_p_d_ns"])
        null_summary.loc[select, "shift_q_d_ns"] = bh_qvalues(null_summary.loc[select, "shift_p_d_ns"])
    low_select = null_summary["overlay"] == "low_vol"
    null_summary.loc[low_select, "matched_q_d_ns"] = null_summary.loc[low_select, "matched_p_d_ns"]
    null_summary.loc[low_select, "shift_q_d_ns"] = null_summary.loc[low_select, "shift_p_d_ns"]
    null_summary.to_csv(OUT / "null_summary.csv", index=False, float_format="%.10g")
    pd.concat(null_distributions, ignore_index=True).to_csv(
        OUT / "null_distributions.csv.gz", index=False, compression="gzip", float_format="%.10g"
    )

    master = pd.DataFrame(master_summaries)
    master.to_csv(OUT / "master_summary.csv", index=False, float_format="%.10g")
    pd.concat(master_distributions, ignore_index=True).to_csv(
        OUT / "master_null_distributions.csv.gz", index=False, compression="gzip", float_format="%.10g"
    )
    annual = pd.concat(annual_frames, ignore_index=True)
    annual.to_csv(OUT / "annual_breakdown.csv", index=False, float_format="%.10g")
    prequential = pd.concat(prequential_frames, ignore_index=True) if prequential_frames else pd.DataFrame()
    prequential.to_csv(OUT / "prequential_walk_forward.csv", index=False, float_format="%.10g")
    drawdowns = pd.DataFrame(drawdown_rows)
    drawdowns.to_csv(OUT / "drawdown_periods.csv", index=False, float_format="%.10g")
    order_summary = pd.DataFrame(order_summaries)
    order_summary.to_csv(OUT / "same_day_order_summary.csv", index=False, float_format="%.10g")
    pd.concat(order_distributions, ignore_index=True).to_csv(
        OUT / "same_day_order_distributions.csv.gz", index=False, compression="gzip", float_format="%.10g"
    )
    _write_charts(null_summary, annual, drawdowns)

    report, email = _render_report(
        null_summary,
        master,
        annual,
        prequential,
        drawdowns,
        order_summary,
        timing,
        daily,
        source_sha,
        run_ids,
    )
    (OUT / "ROBUSTNESS.md").write_text(report, encoding="utf-8")
    (OUT / "EMAIL.txt").write_text(email + "\n", encoding="utf-8")
    (OUT / "EMAIL.html").write_text(
        "<html><body><h2>v2b equity-overlay robustness</h2><pre>{}</pre></body></html>".format(
            html_lib.escape(email)
        ),
        encoding="utf-8",
    )
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps(
            {
                "ok": True,
                "campaign_sha256": source_sha,
                "trials": TRIAL_IDS,
                "runs": dict(run_ids),
                "matched_permutations": N_MATCHED,
                "shift_permutations": N_SHIFT,
                "master_permutations": N_MASTER,
                "same_day_order_permutations": N_ORDER,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return {
        "null_summary": null_summary,
        "master": master,
        "annual": annual,
        "prequential": prequential,
        "drawdowns": drawdowns,
        "order_summary": order_summary,
        "timing": timing,
        "source_sha": source_sha,
        "email": email,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--no-email", action="store_true")
    parser.add_argument("--to", default=None)
    args = parser.parse_args()
    email_requested = bool(args.email and not args.no_email)

    # begin_run only consumes the commit field, while its default helper also
    # scans this unusually large dirty tree. Keep the optimization process-local.
    run_ledger_module.git_state = _fast_git_state

    run_specs = {
        "breadth": ("ha", "v2b_breadth50_matched_shift_master", TRIAL_IDS["breadth"]),
        "causality": ("audit", "v2b_breadth50_pit_timing", TRIAL_IDS["causality"]),
        "annual": ("walk_forward", "v2b_breadth50_annual_drawdown_stability", TRIAL_IDS["annual"]),
        "low_vol": ("ha", "v2b_nq_s100_low_vol_robustness", TRIAL_IDS["low_vol"]),
        "order": ("audit", "v2b_same_day_campaign_order_sensitivity", TRIAL_IDS["order"]),
    }
    run_ids = {}
    for name, (run_class, slug, trial_id) in run_specs.items():
        run_ids[name] = begin_run(
            run_class=run_class,
            variant_slug=slug,
            instrument="NQ,MNQ" if name != "low_vol" else "NQ",
            hub_path=OUT,
            engine="frozen_campaign_overlay_robustness",
            dsr_trial_id=trial_id,
            meta={
                "post_selection": True,
                "broker_replay": False,
                "seed": SEED,
                "matched_permutations": N_MATCHED,
                "shift_permutations": N_SHIFT,
                "master_permutations": N_MASTER,
                "same_day_order_permutations": N_ORDER,
            },
        )

    try:
        result = run_analysis(run_ids)
        null_summary = result["null_summary"]
        pit = null_summary.loc[
            (null_summary["overlay"] == "breadth50") & (null_summary["definition"] == "pit_sp500")
        ]
        low = null_summary.loc[null_summary["overlay"] == "low_vol"].iloc[0]
        low_master = result["master"].loc[
            (result["master"]["market"] == "nq") & (result["master"]["slug"] == "S_1_0_0")
        ].iloc[0]
        violations = int(result["timing"]["timing_violation"].sum())
        disagreement = float(result["timing"]["breadth_gate_disagrees"].mean())
        common = {
            "replay_start": str(pd.to_datetime(pd.read_csv(CAMPAIGNS_PATH)["entry_date"]).min().date()),
            "replay_end": str(pd.to_datetime(pd.read_csv(CAMPAIGNS_PATH)["entry_date"]).max().date()),
            "trades": int(len(pd.read_csv(CAMPAIGNS_PATH))),
        }
        complete_run(
            run_ids["breadth"],
            notes="Breadth50 matched/shift/master nulls on original and PIT universes; post-selection only.",
            meta={
                "pit_positive_cases": int((pit["d_ns"] > 0).sum()),
                "pit_matched_q_le_010": int((pit["matched_q_d_ns"] <= 0.10).sum()),
                "pit_shift_q_le_010": int((pit["shift_q_d_ns"] <= 0.10).sum()),
            },
            **common,
        )
        complete_run(
            run_ids["causality"],
            notes="D-1 timing audit plus original full-sample universe versus PIT S&P 500 membership.",
            meta={"timing_violations": violations, "gate_disagreement": disagreement},
            **common,
        )
        complete_run(
            run_ids["annual"],
            notes="Retrospective annual/prequential and base-stress-episode diagnostics; not true OOS.",
            meta={"complete_year_rows": int(result["annual"]["complete_year"].sum())},
            n_years=int(result["annual"]["year"].nunique()),
            **common,
        )
        complete_run(
            run_ids["low_vol"],
            net_usd=float(low["net"]),
            stress_dd_usd=float(low["stress"]),
            ns=float(low["ns"]),
            notes="NQ S_1_0_0 low-vol matched/shift and best-of-five master null; post-selection lead only.",
            meta={
                "matched_p_d_ns": float(low["matched_p_d_ns"]),
                "shift_p_d_ns": float(low["shift_p_d_ns"]),
                "master_p_d_ns": float(low_master["p_best_d_ns"]),
            },
            replay_start=common["replay_start"],
            replay_end=common["replay_end"],
            trades=int(low["n_base"]),
        )
        order_width = result["order_summary"]["d_ns_p95"] - result["order_summary"]["d_ns_p05"]
        complete_run(
            run_ids["order"],
            notes="Same-day campaign tie-order sensitivity triggered by fail-closed published-row reproduction.",
            meta={
                "max_p90_d_ns_width": float(order_width.max()),
                "permutations": N_ORDER,
                "published_order": ["entry_date", "trade_id"],
            },
            **common,
        )
        _update_trials(
            {
                TRIAL_IDS["breadth"]: {
                    "status": "COMPLETE",
                    "trade_count": int(len(pd.read_csv(CAMPAIGNS_PATH))),
                    "run_hash": run_ids["breadth"],
                    "notes": "PIT breadth positive {}/4; matched BH q<=0.10 {}/4; shift BH q<=0.10 {}/4. Post-selection; see robustness hub.".format(
                        int((pit["d_ns"] > 0).sum()),
                        int((pit["matched_q_d_ns"] <= 0.10).sum()),
                        int((pit["shift_q_d_ns"] <= 0.10).sum()),
                    ),
                },
                TRIAL_IDS["causality"]: {
                    "status": "COMPLETE",
                    "trade_count": int(len(result["timing"])),
                    "run_hash": run_ids["causality"],
                    "notes": "D-1 timing violations {}; original universe uses future full-sample coverage; original/PIT gate disagreement {:.1%}.".format(
                        violations, disagreement
                    ),
                },
                TRIAL_IDS["annual"]: {
                    "status": "COMPLETE",
                    "trade_count": int(len(pd.read_csv(CAMPAIGNS_PATH))),
                    "run_hash": run_ids["annual"],
                    "notes": "Annual, retrospective prequential, base-stress episode, and 2025+ diagnostics complete; no directly corresponding NQ/MNQ demo book found.",
                },
                TRIAL_IDS["low_vol"]: {
                    "status": "COMPLETE",
                    "trade_count": int(low["n_base"]),
                    "net_pnl": float(low["net"]),
                    "run_hash": run_ids["low_vol"],
                    "notes": "Low-vol ΔN/S {:+.3f}; matched p={:.4f}; shift p={:.4f}; best-of-five master p={:.4f}; post-selection lead only.".format(
                        float(low["d_ns"]),
                        float(low["matched_p_d_ns"]),
                        float(low["shift_p_d_ns"]),
                        float(low_master["p_best_d_ns"]),
                    ),
                },
                TRIAL_IDS["order"]: {
                    "status": "COMPLETE",
                    "trade_count": int(len(pd.read_csv(CAMPAIGNS_PATH))),
                    "run_hash": run_ids["order"],
                    "notes": "Published path reproduced with explicit entry_date+trade_id order; 2,000 within-day permutations per case/definition; max 5th-95th percentile ΔN/S width {:.3f}. Diagnostic added after initial reproduction failure.".format(
                        float(order_width.max())
                    ),
                },
            }
        )
        if email_requested:
            try:
                recipient = send_email(
                    subject="potions: v2b equity-overlay robustness complete",
                    body=result["email"],
                    to=args.to,
                )
                _progress("email submitted to {}".format(recipient))
            except BaseException as exc:  # noqa: BLE001 - preserve completed analysis
                _progress("email failed after completed analysis: {}: {}".format(type(exc).__name__, exc))
        _progress("complete")
        return 0
    except BaseException as exc:  # noqa: BLE001 - every registered run must close
        error = traceback.format_exc()
        _progress(error)
        for name, run_id in run_ids.items():
            try:
                fail_run(run_id, notes=error[-4000:], meta={"failed_component": name})
            except BaseException:
                pass
        try:
            _update_trials(
                {
                    trial_id: {
                        "status": "FAILED",
                        "run_hash": run_ids[name],
                        "notes": "Robustness driver failed: {}: {}".format(type(exc).__name__, exc)[:1000],
                    }
                    for name, trial_id in TRIAL_IDS.items()
                }
            )
        except BaseException:
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
