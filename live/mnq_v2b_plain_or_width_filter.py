"""Causal OR-width session filters for repaired MNQ plain v2b TP1/TP2 books.

Primary rule is inherited without tuning from the NQ prior-opposed HP study:
the completed 09:30-09:45 OR's percentile rank in a trailing 60-session window
(minimum 20), with the middle third labeled ``or_norm``.  This study filters
whole sessions rather than sizing them up.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import math
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .mnq_v2b_plain_ablation_review import _dense_session
from .mnq_v2b_plain_s010_viability_review import (
    BASE_FEE,
    POINT_VALUE,
    RAW,
    _eligible_sessions,
    load_contract_tapes,
)
from .notify_email import send_email
from .replay_audit import Unit
from .run_ledger import log_run
from .v2b_strategy_replay import AuditBar, units_from_v2b_fills


REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "mnq_v2b_plain_or_width_filter"
CUTOFF = "2026-03-06"
TRIAL_PRIMARY = "TRL-MNQ-V2B-ORWIDTH-NORM-20261216"
TRIAL_SECONDARY = "TRL-MNQ-V2B-ORWIDTH-SENS-20261216"
BASE_STATES = {
    "S_1_0_0": REPO
    / "live/state/mnq_v2b_plain_ablation_review/states/tp1_preopen_market1600_stop_after_tp1",
    "S_0_1_0": REPO
    / "live/state/mnq_v2b_plain_ablation_review/states/tp2_preopen_market1600_reverse",
}
FILTERS = {
    "baseline": ("or_narrow", "or_norm", "or_wide"),
    "or_norm_only": ("or_norm",),
    "not_wide": ("or_narrow", "or_norm"),
    "narrow_only": ("or_narrow",),
    "wide_only": ("or_wide",),
}


def _append_trials() -> None:
    path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
    lines = path.read_text(encoding="utf-8").splitlines()
    header = next(line for line in lines if line.startswith("trial_id,"))
    fields = header.split(",")
    existing = {line.split(",", 1)[0] for line in lines if line and not line.startswith("#")}
    planned = [
        {
            "trial_id": TRIAL_PRIMARY,
            "ts": datetime.now().astimezone().isoformat(),
            "family": "v2b_plain_or_width_filter",
            "instrument": "MNQ",
            "hypothesis": "Inherited trailing-60 middle-third OR rank filter improves refreshed plain S_1_0_0 and S_0_1_0 efficiency with positive post-2026-03-06 net",
            "status": "peek_pending",
        },
        {
            "trial_id": TRIAL_SECONDARY,
            "ts": datetime.now().astimezone().isoformat(),
            "family": "v2b_plain_or_width_filter",
            "instrument": "MNQ",
            "hypothesis": "Predeclared narrow plus normal OR sensitivity identifies whether excluding top-third OR sessions improves either plain book",
            "status": "peek_pending",
        },
    ]
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        for row in planned:
            if row["trial_id"] not in existing:
                writer.writerow(row)


def _mark_trial(trial_id: str, status: str) -> None:
    path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
    lines = path.read_text(encoding="utf-8").splitlines()
    updated = []
    for line in lines:
        if line.startswith(trial_id + ","):
            before, _, _old_status = line.rpartition(",")
            line = before + "," + status
        updated.append(line)
    path.write_text("\n".join(updated) + "\n", encoding="utf-8")


def build_or_features(gby: Mapping[date, pd.DataFrame]) -> pd.DataFrame:
    rows: List[Dict[str, Any]] = []
    for session, frame in sorted(gby.items()):
        if frame is None or frame.empty:
            continue
        opening = frame[
            frame.index.map(
                lambda ts: ts.date() == session and time(9, 30) <= ts.time() < time(9, 45)
            )
        ]
        if opening.index.nunique() < 15:
            continue
        rows.append(
            {
                "session_date": session.isoformat(),
                "or_width_points": float(opening["high"].max() - opening["low"].min()),
                "or_last_bar_ts": pd.Timestamp(opening.index.max()).isoformat(),
                "available_at_ts": pd.Timestamp(
                    datetime.combine(session, time(9, 45)), tz="America/New_York"
                ).isoformat(),
            }
        )
    out = pd.DataFrame(rows).sort_values("session_date").reset_index(drop=True)
    out["or_rank_60"] = out["or_width_points"].rolling(60, min_periods=20).apply(
        lambda values: pd.Series(values).rank(pct=True).iloc[-1], raw=False
    )
    out["or_bucket"] = pd.cut(
        out["or_rank_60"],
        bins=[-0.01, 0.33, 0.66, 1.01],
        labels=["or_narrow", "or_norm", "or_wide"],
    ).astype(str)
    out.loc[out["or_rank_60"].isna(), "or_bucket"] = "or_warmup"
    return out


def build_audit_bars(
    gby: Mapping[date, pd.DataFrame], sessions: Sequence[date]
) -> List[AuditBar]:
    bars: List[AuditBar] = []
    for idx, session in enumerate(sessions, start=1):
        day = _dense_session(gby.get(session), session, time(16, 0))
        for ts, row in day.iterrows():
            bars.append(
                AuditBar(
                    pd.Timestamp(ts).isoformat(),
                    float(row["open"]),
                    float(row["high"]),
                    float(row["low"]),
                    float(row["close"]),
                )
            )
        if idx % 250 == 0:
            print("  audit bars: %d/%d sessions" % (idx, len(sessions)), flush=True)
    return bars


def _unit_session(unit: Unit) -> str:
    return pd.Timestamp(unit.entry_ts).tz_convert("America/New_York").date().isoformat()


def _unit_net(unit: Unit) -> float:
    return float(unit.points * POINT_VALUE - BASE_FEE)


def _score(values: Iterable[float]) -> Dict[str, float]:
    arr = np.asarray(list(values), dtype=float)
    if not len(arr):
        return {"net": 0.0, "stress": 0.0, "ns": 0.0, "pf": 0.0, "wr": 0.0}
    equity = np.cumsum(arr)
    dd = equity - np.maximum.accumulate(np.r_[0.0, equity])[-len(equity) :]
    stress = abs(float(dd.min()))
    gains = float(arr[arr > 0].sum())
    losses = abs(float(arr[arr < 0].sum()))
    return {
        "net": float(arr.sum()),
        "stress": stress,
        "ns": float(arr.sum()) / stress if stress else (99.0 if arr.sum() > 0 else 0.0),
        "pf": gains / losses if losses else (99.0 if gains else 0.0),
        "wr": float((arr > 0).mean()),
    }


def _session_nets(units: Sequence[Unit], sessions: Sequence[str]) -> pd.DataFrame:
    values: Dict[str, float] = {session: 0.0 for session in sessions}
    trades: Dict[str, set] = {session: set() for session in sessions}
    for unit in units:
        session = _unit_session(unit)
        if session not in values:
            continue
        values[session] += _unit_net(unit)
        trades[session].add(unit.trade_id)
    return pd.DataFrame(
        {
            "session_date": sessions,
            "net_usd": [values[x] for x in sessions],
            "trades": [len(trades[x]) for x in sessions],
        }
    )


def _empirical_p(observed: float, null: Sequence[float]) -> float:
    arr = np.asarray(null, dtype=float)
    return float((1 + np.sum(arr >= observed - 1e-12)) / (len(arr) + 1))


def _bh(values: Sequence[float]) -> np.ndarray:
    p = np.asarray(values, dtype=float)
    order = np.argsort(p)
    ranked = p[order]
    adjusted = np.minimum.accumulate((ranked * len(p) / np.arange(1, len(p) + 1))[::-1])[::-1]
    out = np.empty_like(adjusted)
    out[order] = np.clip(adjusted, 0, 1)
    return out


def null_tests(
    session_frame: pd.DataFrame,
    taken: np.ndarray,
    *,
    seed: int,
    n_matched: int = 5000,
    n_shift: int = 1000,
) -> Dict[str, Any]:
    frame = session_frame.copy().reset_index(drop=True)
    active = frame["trades"].to_numpy(int) > 0
    chosen = np.asarray(taken, dtype=bool) & active
    base = frame["net_usd"].to_numpy(float)
    base_score = _score(base)
    observed = _score(base * chosen)["ns"] - base_score["ns"]
    ym = frame["session_date"].str[:7].to_numpy()
    rng = np.random.default_rng(seed)
    matched = np.empty(n_matched)
    groups = []
    for key in sorted(set(ym)):
        ids = np.flatnonzero((ym == key) & active)
        keep = int(chosen[ids].sum())
        groups.append((ids, keep))
    for i in range(n_matched):
        mask = np.zeros(len(frame), dtype=bool)
        for ids, keep in groups:
            if keep:
                mask[rng.choice(ids, keep, replace=False)] = True
        matched[i] = _score(base * mask)["ns"] - base_score["ns"]

    active_ids = np.flatnonzero(active)
    active_taken = chosen[active_ids]
    offsets = np.arange(1, max(2, len(active_ids)))
    if len(offsets) > n_shift:
        offsets = rng.choice(offsets, n_shift, replace=False)
    shifted = []
    for offset in offsets:
        mask = np.zeros(len(frame), dtype=bool)
        mask[active_ids] = np.roll(active_taken, int(offset))
        shifted.append(_score(base * mask)["ns"] - base_score["ns"])
    return {
        "observed_delta_closed_ns": observed,
        "matched_p": _empirical_p(observed, matched),
        "shift_p": _empirical_p(observed, shifted),
        "matched_median": float(np.median(matched)),
        "matched_p95": float(np.quantile(matched, 0.95)),
        "shift_median": float(np.median(shifted)),
        "shift_p95": float(np.quantile(shifted, 0.95)),
        "matched": matched,
        "shifted": np.asarray(shifted),
    }


def _audit_row(
    book: str,
    name: str,
    units: Sequence[Unit],
    bars: Sequence[AuditBar],
    allowed: set,
    period: str,
) -> Dict[str, Any]:
    subset = []
    for unit in units:
        session = _unit_session(unit)
        if session not in allowed:
            continue
        if period == "pre" and session > CUTOFF:
            continue
        if period == "post" and session <= CUTOFF:
            continue
        subset.append(unit)
    audit = _audit_units(bars, subset)
    sessions = {_unit_session(unit) for unit in subset}
    return {
        "book": book,
        "filter": name,
        "period": period,
        "sessions": len(sessions),
        "trades": len({unit.trade_id for unit in subset}),
        "units": len(subset),
        "net_usd": float(audit["net_usd"]),
        "stress_dd_usd": float(audit["intrabar_stress_dd_usd"]),
        "ns": float(audit["net_usd"] / abs(audit["intrabar_stress_dd_usd"]))
        if audit["intrabar_stress_dd_usd"]
        else 0.0,
        "win_rate_pct": float(audit["win_rate"]),
        "profit_factor": float(audit["profit_factor"]),
    }


def _audit_units(bars: Sequence[AuditBar], units: Sequence[Unit]) -> Dict[str, float]:
    ordered = sorted(units, key=lambda unit: (unit.entry_ts, unit.exit_ts, unit.unit_id))
    entries = sorted(ordered, key=lambda unit: unit.entry_ts)
    exits = sorted(ordered, key=lambda unit: unit.exit_ts)
    entry_idx = 0
    exit_idx = 0
    active: List[Unit] = []
    realized = 0.0
    peak = 0.0
    close_dd = 0.0
    stress_dd = 0.0
    max_open = 0
    for bar in bars:
        while exit_idx < len(exits) and exits[exit_idx].exit_ts < bar.ts:
            realized += _unit_net(exits[exit_idx])
            exit_idx += 1
        while entry_idx < len(entries) and entries[entry_idx].entry_ts <= bar.ts:
            active.append(entries[entry_idx])
            entry_idx += 1
        active = [unit for unit in active if unit.exit_ts >= bar.ts]
        close_equity = realized + sum(
            (bar.close - unit.entry_price) * unit.sign * POINT_VALUE for unit in active
        )
        stress_equity = realized + sum(
            ((bar.low - unit.entry_price) if unit.sign > 0 else (unit.entry_price - bar.high))
            * POINT_VALUE
            for unit in active
        )
        max_open = max(max_open, len(active))
        close_dd = min(close_dd, close_equity - peak)
        stress_dd = min(stress_dd, stress_equity - peak)
        peak = max(peak, close_equity)
    nets = np.asarray([_unit_net(unit) for unit in ordered], dtype=float)
    gains = float(nets[nets > 0].sum()) if len(nets) else 0.0
    losses = abs(float(nets[nets < 0].sum())) if len(nets) else 0.0
    return {
        "net_usd": float(nets.sum()) if len(nets) else 0.0,
        "closed_dd_usd": close_dd,
        "intrabar_stress_dd_usd": stress_dd,
        "max_open_units": max_open,
        "win_rate": 100.0 * float((nets > 0).mean()) if len(nets) else 0.0,
        "profit_factor": gains / losses if losses else (math.inf if gains else 0.0),
    }


def _money(value: float) -> str:
    return "${:+,.0f}".format(float(value))


def build_yearly(features: pd.DataFrame) -> pd.DataFrame:
    feature_map = features.set_index("session_date")["or_bucket"].to_dict()
    rows = []
    for book, state in BASE_STATES.items():
        strategy_id = pd.read_csv(state / "strategy_instances.csv").iloc[0]["strategy_id"]
        units = units_from_v2b_fills(state / "fills.csv", str(strategy_id))
        for name, buckets in FILTERS.items():
            selected = [
                unit
                for unit in units
                if name == "baseline" or feature_map.get(_unit_session(unit)) in buckets
            ]
            years = sorted({_unit_session(unit)[:4] for unit in selected})
            for year in years:
                ordered = sorted(
                    (unit for unit in selected if _unit_session(unit).startswith(year)),
                    key=lambda unit: unit.exit_ts,
                )
                score = _score(_unit_net(unit) for unit in ordered)
                rows.append(
                    {
                        "book": book,
                        "filter": name,
                        "year": int(year),
                        "trades": len({unit.trade_id for unit in ordered}),
                        "net_usd": score["net"],
                        "closed_stress_usd": -score["stress"],
                        "closed_ns": score["ns"],
                        "profit_factor": score["pf"],
                    }
                )
    return pd.DataFrame(rows)


def write_report(
    results: pd.DataFrame,
    nulls: pd.DataFrame,
    features: pd.DataFrame,
    yearly: pd.DataFrame,
) -> Tuple[str, str]:
    full = results[results["period"] == "full"].copy()
    post = results[results["period"] == "post"].copy()
    primary = full[full["filter"] == "or_norm_only"].merge(
        nulls[nulls["filter"] == "or_norm_only"], on=["book", "filter"], how="left"
    )
    lines = [
        "# MNQ plain v2b OR-width filter",
        "",
        "Primary rule inherited without tuning from NQ prior-opposed: completed 15-minute OR ranked in a causal trailing 60-session window (minimum 20); take only the middle third (`or_norm`). The old label `Opening 15m range vs ATR` is stale: the implementation is a rolling OR-width percentile, not ATR normalization.",
        "",
        "All canonical rows reuse repaired plain-book fills and rebuild intrabar stress on the causal pre-open contract tape. The gate removes an entire session before either OCO entry can arm.",
        "",
        "## Primary result",
        "",
        "| Book | Base N/S | Norm N/S | Delta | Norm trades | Net | Stress | PF | Post net | Loss avoided | Matched p | Shift p | BH q matched/shift |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, row in primary.iterrows():
        base = full[(full["book"] == row["book"]) & (full["filter"] == "baseline")].iloc[0]
        p = post[(post["book"] == row["book"]) & (post["filter"] == "or_norm_only")].iloc[0]
        lines.append(
            "| %s | %.2f | %.2f | %+.2f | %d | %s | %s | %.2f | %s | %.1f%% | %.3f | %.3f | %.3f / %.3f |"
            % (
                row["book"], base["ns"], row["ns"], row["ns"] - base["ns"], int(row["trades"]),
                _money(row["net_usd"]), _money(row["stress_dd_usd"]), row["profit_factor"],
                _money(p["net_usd"]),
                100.0 * (1.0 - abs(p["net_usd"]) / abs(post[(post["book"] == row["book"]) & (post["filter"] == "baseline")].iloc[0]["net_usd"])),
                row["matched_p"], row["shift_p"],
                row["matched_q"], row["shift_q"],
            )
        )
    lines.extend(
        [
            "",
            "## All predeclared width buckets",
            "",
            "| Book | Filter | Trades | Coverage | Net | Stress | N/S | PF | Post trades | Post net | Post N/S |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for _, row in full.sort_values(["book", "filter"]).iterrows():
        base = full[(full["book"] == row["book"]) & (full["filter"] == "baseline")].iloc[0]
        p = post[(post["book"] == row["book"]) & (post["filter"] == row["filter"])].iloc[0]
        coverage = row["trades"] / max(1, base["trades"])
        lines.append(
            "| %s | `%s` | %d | %.1f%% | %s | %s | %.2f | %.2f | %d | %s | %.2f |"
            % (
                row["book"], row["filter"], int(row["trades"]), 100 * coverage,
                _money(row["net_usd"]), _money(row["stress_dd_usd"]), row["ns"], row["profit_factor"],
                int(p["trades"]), _money(p["net_usd"]), p["ns"],
            )
        )
    bucket_counts = features["or_bucket"].value_counts().to_dict()
    norm_yearly = yearly[yearly["filter"] == "or_norm_only"].copy()
    lines.extend(
        [
            "",
            "## Yearly normal-OR path",
            "",
            "| Book | Year | Trades | Net | Closed N/S | PF |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )
    for _, row in norm_yearly.sort_values(["book", "year"]).iterrows():
        lines.append(
            "| %s | %d | %d | %s | %.2f | %.2f |"
            % (row["book"], row["year"], row["trades"], _money(row["net_usd"]), row["closed_ns"], row["profit_factor"])
        )
    lines.extend(
        [
            "",
            "## Controls and interpretation",
            "",
            "- OR wall-clock availability is 09:45 ET after the 09:44-labeled confirming bar. Entry orders use that confirming bar as `live_after_ts`; earliest modeled fills are on the 09:45 bar. No outcome field defines the gate.",
            "- Feature sessions: narrow `%d`, normal `%d`, wide `%d`, warm-up `%d`."
            % tuple(bucket_counts.get(x, 0) for x in ("or_narrow", "or_norm", "or_wide", "or_warmup")),
            "- Matched null preserves the number of retained traded sessions inside each year-month. Shift null circularly moves the observed retained-session mask across traded sessions.",
            "- Null objective is delta closed-path N/S. Canonical displayed N/S is rebuilt intrabar MTM stress from the one-minute tape.",
            "- `not_wide`, `narrow_only`, and `wide_only` are predeclared sensitivity rows, not separate promotions. Any favorable row still needs a new frozen cross-market holdout.",
            "",
            "## Decision",
            "",
        ]
    )
    all_primary_positive = True
    for _, row in primary.iterrows():
        base = full[(full["book"] == row["book"]) & (full["filter"] == "baseline")].iloc[0]
        p = post[(post["book"] == row["book"]) & (post["filter"] == "or_norm_only")].iloc[0]
        passed = (
            row["ns"] > base["ns"]
            and row["net_usd"] > 0
            and p["net_usd"] > 0
            and row["matched_q"] <= 0.10
            and row["shift_q"] <= 0.10
        )
        all_primary_positive &= passed
        lines.append(
            "- `%s` inherited `or_norm_only`: **%s**."
            % (row["book"], "PASSES exploratory gates" if passed else "DOES NOT PASS")
        )
    lines.append(
            "- Family stance: **%s**. This is a filter study, not authority to change the live/demo config."
        % ("candidate for frozen external replication" if all_primary_positive else "historically strong risk throttle, but no promotion because the refreshed sleeve remains negative")
    )
    lines.extend(
        [
            "",
            "Artifacts: `summary.csv`, `null_summary.csv`, `or_features.csv`, `null_distributions/`, `run_manifest.json`.",
            "",
        ]
    )
    text = "\n".join(lines)
    html_body = "<html><body><h2>MNQ plain v2b OR-width filter</h2><pre style='white-space:pre-wrap;font-family:Arial,sans-serif'>%s</pre></body></html>" % html.escape(text)
    return text, html_body


def run(email: bool = False) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    _append_trials()
    print("Loading causal pre-open MNQ tapes...", flush=True)
    tapes, selections = load_contract_tapes()
    gby = tapes["preopen"]
    features = build_or_features(gby)
    features.to_csv(OUT / "or_features.csv", index=False)
    selections.to_csv(OUT / "contract_selections.csv", index=False)
    complete_sessions = _eligible_sessions(gby, 390)
    bars = build_audit_bars(gby, complete_sessions)
    feature_map = features.set_index("session_date")["or_bucket"].to_dict()
    universe = [d.isoformat() for d in complete_sessions]

    rows: List[Dict[str, Any]] = []
    null_rows: List[Dict[str, Any]] = []
    null_root = OUT / "null_distributions"
    null_root.mkdir(parents=True, exist_ok=True)
    for book, state in BASE_STATES.items():
        strategy_id = pd.read_csv(state / "strategy_instances.csv").iloc[0]["strategy_id"]
        units = units_from_v2b_fills(state / "fills.csv", str(strategy_id))
        session_frame = _session_nets(units, universe)
        session_frame["or_bucket"] = session_frame["session_date"].map(feature_map).fillna("or_warmup")
        for name, buckets in FILTERS.items():
            allowed = {session for session in universe if feature_map.get(session) in buckets}
            if name == "baseline":
                allowed = set(universe)
            for period in ("full", "pre", "post"):
                rows.append(_audit_row(book, name, units, bars, allowed, period))
            if name != "baseline":
                test = null_tests(
                    session_frame,
                    session_frame["or_bucket"].isin(buckets).to_numpy(),
                    seed=20261216 + list(FILTERS).index(name) + (0 if book == "S_1_0_0" else 100),
                )
                null_rows.append(
                    {
                        "book": book,
                        "filter": name,
                        "observed_delta_closed_ns": test["observed_delta_closed_ns"],
                        "matched_p": test["matched_p"],
                        "shift_p": test["shift_p"],
                        "matched_median": test["matched_median"],
                        "matched_p95": test["matched_p95"],
                        "shift_median": test["shift_median"],
                        "shift_p95": test["shift_p95"],
                    }
                )
                pd.DataFrame({"delta_closed_ns": test["matched"]}).to_csv(
                    null_root / (book.lower() + "_" + name + "_matched.csv"), index=False
                )
                pd.DataFrame({"delta_closed_ns": test["shifted"]}).to_csv(
                    null_root / (book.lower() + "_" + name + "_shift.csv"), index=False
                )

    result = pd.DataFrame(rows)
    nulls = pd.DataFrame(null_rows)
    for name in FILTERS:
        if name == "baseline":
            continue
        idx = nulls["filter"] == name
        nulls.loc[idx, "matched_q"] = _bh(nulls.loc[idx, "matched_p"].to_numpy())
        nulls.loc[idx, "shift_q"] = _bh(nulls.loc[idx, "shift_p"].to_numpy())
    result.to_csv(OUT / "summary.csv", index=False)
    nulls.to_csv(OUT / "null_summary.csv", index=False)
    yearly = build_yearly(features)
    yearly.to_csv(OUT / "yearly.csv", index=False)
    report, html_body = write_report(result, nulls, features, yearly)
    (OUT / "SUMMARY.md").write_text(report, encoding="utf-8")
    (OUT / "EMAIL.txt").write_text(report, encoding="utf-8")
    (OUT / "EMAIL.html").write_text(html_body, encoding="utf-8")
    (OUT / "run_manifest.json").write_text(
        json.dumps(
            {
                "primary": "or_norm_only",
                "definition": "trailing 60-session OR-width percentile, min 20; middle third",
                "feature_available_at": "09:45 America/New_York",
                "books": list(BASE_STATES),
                "filters": {key: list(value) for key, value in FILTERS.items()},
                "cutoff": CUTOFF,
                "matched_seeds": 5000,
                "shift_offsets_max": 1000,
                "contract_selector": "preopen",
                "raw_source": str(RAW.relative_to(REPO)),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )

    primary = result[(result["filter"] == "or_norm_only") & (result["period"] == "full")]
    post = result[(result["filter"] == "or_norm_only") & (result["period"] == "post")]
    merged = primary.merge(nulls[nulls["filter"] == "or_norm_only"], on=["book", "filter"])
    passed = True
    for _, row in merged.iterrows():
        base = result[(result["book"] == row["book"]) & (result["filter"] == "baseline") & (result["period"] == "full")].iloc[0]
        post_row = post[post["book"] == row["book"]].iloc[0]
        passed &= bool(
            row["ns"] > base["ns"]
            and row["net_usd"] > 0
            and post_row["net_usd"] > 0
            and row["matched_q"] <= 0.10
            and row["shift_q"] <= 0.10
        )
    _mark_trial(TRIAL_PRIMARY, "peek_pass" if passed else "peek_fail")
    _mark_trial(TRIAL_SECONDARY, "peek_complete_diagnostic")

    for _, row in result[result["period"] == "full"].iterrows():
        log_run(
            run_class="ha",
            variant_slug="mnq_v2b_plain_orwidth_%s_%s" % (row["book"].lower(), row["filter"]),
            instrument="MNQ",
            hub_path=OUT,
            engine="saved_fills_plus_intrabar_mtm_filter",
            net_usd=row["net_usd"],
            stress_dd_usd=row["stress_dd_usd"],
            ns=row["ns"],
            trades=int(row["trades"]),
            units=int(row["units"]),
            dsr_trial_id=TRIAL_PRIMARY if row["filter"] == "or_norm_only" else TRIAL_SECONDARY,
            meta={"book": row["book"], "filter": row["filter"], "cutoff": CUTOFF},
            notes="causal whole-session OR-width filter on repaired MNQ plain v2b fills",
        )

    if email:
        send_email(
            subject="potions: MNQ plain v2b OR-width filter complete",
            body=report,
            html=html_body,
            to="tshepok13@gmail.com",
            attachments=[OUT / "SUMMARY.md", OUT / "summary.csv", OUT / "null_summary.csv", OUT / "yearly.csv", OUT / "run_manifest.json"],
        )
    print("Wrote %s" % (OUT / "SUMMARY.md"))
    return 0


def refresh_report() -> int:
    features = pd.read_csv(OUT / "or_features.csv")
    results = pd.read_csv(OUT / "summary.csv")
    nulls = pd.read_csv(OUT / "null_summary.csv")
    yearly = build_yearly(features)
    yearly.to_csv(OUT / "yearly.csv", index=False)
    report, html_body = write_report(results, nulls, features, yearly)
    (OUT / "SUMMARY.md").write_text(report, encoding="utf-8")
    (OUT / "EMAIL.txt").write_text(report, encoding="utf-8")
    (OUT / "EMAIL.html").write_text(html_body, encoding="utf-8")
    print("Refreshed %s" % (OUT / "SUMMARY.md"))
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args(argv)
    if args.report_only:
        return refresh_report()
    return run(email=args.email)


if __name__ == "__main__":
    raise SystemExit(main())
