"""Causal state validation and efficiency-decay attribution for v2b books.

This module intentionally analyzes completed Engine states instead of choosing a
front contract or replaying raw data.  Replay drivers must record the causal
contract selector and, for prior-opposed books, completed-hour gate semantics.

Examples::

    python -m live.v2b_family_validation \
      --state-root live/state/.../states/mnq_plain_S_1_0_0 \
      --market mnq --family plain --book S_1_0_0 \
      --contract-selector preopen --sessions-complete \
      --cutoff 2026-03-06 --email

    python -m live.v2b_family_validation --catalog catalog.csv --email
"""

from __future__ import annotations

import argparse
import html
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .run_ledger import log_run
from .replay_audit import POINT_VALUES
from .v2b_strategy_replay import units_from_v2b_fills


REPO = Path(__file__).resolve().parents[1]
DEFAULT_OUT = REPO / "live" / "state" / "v2b_family_validation"
SAFE_SELECTORS = {"preopen", "prior_day", "broker_resolved", "fixed_contract"}
BOOKS = {
    "S_1_0_0": {"entry_qty": 1, "tp1_qty": 1, "tp2_qty": 0},
    "S_0_1_0": {"entry_qty": 1, "tp1_qty": 0, "tp2_qty": 1},
}


@dataclass(frozen=True)
class Case:
    market: str
    family: str
    book: str
    state_root: Path
    contract_selector: str
    sessions_complete: bool
    cutoff: str
    gate_mode: str = ""
    st_signal_stamp: str = ""
    label: str = ""

    @property
    def slug(self) -> str:
        return "_".join(
            part.replace("-", "_").replace(" ", "_").lower()
            for part in (self.market, self.family, self.book)
        )


def _bool(value: Any) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "y", "pass"}


def _safe_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("nan")


def _profit_factor(values: pd.Series) -> float:
    wins = float(values[values > 0].sum())
    losses = abs(float(values[values < 0].sum()))
    return wins / losses if losses else (float("inf") if wins else 0.0)


def _closed_drawdown(values: pd.Series) -> float:
    equity = values.cumsum()
    if equity.empty:
        return 0.0
    curve = pd.concat([pd.Series([0.0]), equity.reset_index(drop=True)], ignore_index=True)
    return float((curve - curve.cummax()).min())


def _strategy_config(state_root: Path) -> Tuple[str, str, Dict[str, Any]]:
    path = state_root / "strategy_instances.csv"
    if not path.exists():
        return "", "", {}
    frame = pd.read_csv(path)
    if frame.empty:
        return "", "", {}
    row = frame.iloc[0]
    try:
        config = json.loads(str(row.get("config_json", "{}")))
    except json.JSONDecodeError:
        config = {}
    return str(row.get("strategy_id", "")), str(row.get("instrument", "")), config


def _load_units(state_root: Path, strategy_id: str, instrument: str) -> pd.DataFrame:
    path = state_root / "unit_trades.csv"
    if path.exists():
        units = pd.read_csv(path)
    else:
        if not strategy_id:
            raise ValueError("strategy_id is required when unit_trades.csv is absent")
        raw = units_from_v2b_fills(state_root / "fills.csv", strategy_id)
        point_value = POINT_VALUES.get(instrument.upper())
        if point_value is None:
            raise ValueError("unknown point value for %s; generate unit_trades.csv in the replay" % instrument)
        units = pd.DataFrame(
            {
                "trade_id": [u.trade_id for u in raw],
                "direction": [u.direction for u in raw],
                "entry_ts": [u.entry_ts for u in raw],
                "entry_price": [u.entry_price for u in raw],
                "exit_ts": [u.exit_ts for u in raw],
                "exit_price": [u.exit_price for u in raw],
                "exit_reason": [u.exit_reason for u in raw],
                "net_usd": [u.points * point_value - 1.50 for u in raw],
            }
        )
    required = {"trade_id", "direction", "entry_ts", "exit_ts", "exit_reason", "net_usd"}
    missing = required - set(units.columns)
    if missing:
        raise ValueError("unit trade tape is missing: %s" % sorted(missing))
    units["net_usd"] = pd.to_numeric(units["net_usd"], errors="coerce").fillna(0.0)
    units["entry_ts"] = pd.to_datetime(units["entry_ts"], utc=True)
    units["exit_ts"] = pd.to_datetime(units["exit_ts"], utc=True)
    return units


def _trade_frame(units: pd.DataFrame) -> pd.DataFrame:
    def joined_reason(values: pd.Series) -> str:
        return "+".join(sorted(set(str(x) for x in values if pd.notna(x))))

    trades = (
        units.sort_values(["entry_ts", "exit_ts"])
        .groupby("trade_id", as_index=False)
        .agg(
            direction=("direction", "first"),
            entry_ts=("entry_ts", "min"),
            exit_ts=("exit_ts", "max"),
            exit_reason=("exit_reason", joined_reason),
            net_usd=("net_usd", "sum"),
            units=("net_usd", "size"),
        )
    )
    ny = trades["entry_ts"].dt.tz_convert("America/New_York")
    trades["session_date"] = ny.dt.date.astype(str)
    trades["weekday"] = ny.dt.day_name().str[:3]
    minute = ny.dt.hour * 60 + ny.dt.minute
    trades["entry_time_bucket"] = pd.cut(
        minute,
        bins=[0, 584, 599, 659, 779, 1439],
        labels=["pre_0945", "0945_0959", "1000_1059", "1100_1259", "1300_plus"],
        include_lowest=True,
    ).astype(str)
    trades["leg"] = trades["trade_id"].astype(str).str.extract(r"_(\d+)$", expand=False)
    trades["leg"] = trades["leg"].fillna("unknown").map(
        lambda x: "first" if str(x).lstrip("0") == "1" else "reverse"
    )
    return trades


def _attach_order_features(state_root: Path, trades: pd.DataFrame) -> pd.DataFrame:
    fills_path = state_root / "fills.csv"
    orders_path = state_root / "orders.csv"
    out = trades.copy()
    out["or_width_points"] = np.nan
    if not fills_path.exists() or not orders_path.exists():
        return out
    fills = pd.read_csv(fills_path)
    orders = pd.read_csv(orders_path)
    if fills.empty or orders.empty:
        return out
    entry_fills = fills[fills.get("reason", "") == "entry"]
    entry_orders = entry_fills[["trade_id", "broker_order_id"]].merge(
        orders[["broker_order_id", "stop_price"]], on="broker_order_id", how="left"
    )
    entry_stop = entry_orders.groupby("trade_id")["stop_price"].first()
    wide = orders[orders.get("bracket_role", "") == "wide_stop"].copy()
    wide_stop = wide.groupby("trade_id")["stop_price"].first()
    risk = pd.concat([entry_stop.rename("entry_stop"), wide_stop.rename("wide_stop")], axis=1)
    risk["or_width_points"] = (risk["entry_stop"] - risk["wide_stop"]).abs()
    out["or_width_points"] = out["trade_id"].map(risk["or_width_points"])
    session_width = out.groupby("session_date")["or_width_points"].transform("first")
    out["or_width_points"] = out["or_width_points"].fillna(session_width)
    return out


def _frozen_or_bins(trades: pd.DataFrame, cutoff: str) -> pd.Series:
    old = trades.loc[trades["session_date"] <= cutoff, "or_width_points"].dropna()
    if old.nunique() < 4:
        return pd.Series("unknown", index=trades.index, dtype="object")
    edges = np.unique(np.quantile(old, [0.0, 0.25, 0.5, 0.75, 1.0]))
    if len(edges) < 3:
        return pd.Series("unknown", index=trades.index, dtype="object")
    edges[0], edges[-1] = -np.inf, np.inf
    labels = ["Q%d" % (i + 1) for i in range(len(edges) - 1)]
    return pd.cut(trades["or_width_points"], bins=edges, labels=labels, include_lowest=True).astype(str)


def _causality_checks(case: Case, state_root: Path, config: Mapping[str, Any]) -> pd.DataFrame:
    rows: List[Dict[str, Any]] = []

    def add(check: str, passed: bool, observed: Any, requirement: str) -> None:
        rows.append(
            {
                "check": check,
                "status": "PASS" if passed else "FAIL",
                "observed": observed,
                "requirement": requirement,
            }
        )

    selector = case.contract_selector.strip().lower()
    add("causal_contract_selector", selector in SAFE_SELECTORS, selector or "missing", "preopen/prior_day/broker_resolved/fixed_contract")
    add("complete_sessions", case.sessions_complete, case.sessions_complete, "explicitly verified complete sessions")
    expected = BOOKS.get(case.book)
    if expected:
        observed = {key: config.get(key) for key in expected}
        add("book_configuration", observed == expected, json.dumps(observed, sort_keys=True), json.dumps(expected, sort_keys=True))
    else:
        add("book_configuration", False, case.book, "S_1_0_0 or S_0_1_0")

    if case.family == "prior_opposed":
        add("resting_limit_gate", case.gate_mode == "resting_limit", case.gate_mode or "missing", "resting_limit")
        add("completed_hour_stamp", case.st_signal_stamp == "completed_hour", case.st_signal_stamp or "missing", "completed_hour")

    fills_path, orders_path = state_root / "fills.csv", state_root / "orders.csv"
    if fills_path.exists() and orders_path.exists():
        fills, orders = pd.read_csv(fills_path), pd.read_csv(orders_path)
        entries = fills[fills.get("reason", "") == "entry"].merge(
            orders[["broker_order_id", "live_after_ts"]], on="broker_order_id", how="left"
        )
        fill_ts = pd.to_datetime(entries.get("ts"), utc=True, errors="coerce")
        live_after = pd.to_datetime(entries.get("live_after_ts"), utc=True, errors="coerce")
        missing = int(live_after.isna().sum())
        early = int(((fill_ts <= live_after) & live_after.notna()).sum())
        add("entry_strictly_after_live_after", early == 0 and missing == 0, "early=%d missing=%d entries=%d" % (early, missing, len(entries)), "early=0 missing=0")
    else:
        add("entry_strictly_after_live_after", False, "fills/orders missing", "fills.csv and orders.csv")

    violations = state_root / "causality_violations.csv"
    if violations.exists():
        try:
            count = len(pd.read_csv(violations))
        except pd.errors.EmptyDataError:
            count = 0
        add("causality_guard", count == 0, count, "0 violations")
    else:
        add("causality_guard", False, "artifact missing", "header-only or empty causality_violations.csv")
    return pd.DataFrame(rows)


def _period_metrics(trades: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for period, group in trades.groupby("period", sort=False):
        pnl = group.sort_values("exit_ts")["net_usd"]
        rows.append(
            {
                "period": period,
                "trades": len(group),
                "net_usd": float(pnl.sum()),
                "avg_trade_usd": float(pnl.mean()),
                "win_rate_pct": 100.0 * float((pnl > 0).mean()),
                "profit_factor": _profit_factor(pnl),
                "closed_path_dd_usd": _closed_drawdown(pnl),
            }
        )
    return pd.DataFrame(rows)


def _mechanism_metrics(trades: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for period, group in trades.groupby("period", sort=False):
        target = group["exit_reason"].str.contains("tp", case=False, na=False)
        stop = group["exit_reason"].str.contains("wide_stop", case=False, na=False)
        rows.append(
            {
                "period": period,
                "trades": len(group),
                "or_width_median_points": float(group["or_width_points"].median()),
                "or_width_mean_points": float(group["or_width_points"].mean()),
                "target_rate_pct": 100.0 * float(target.mean()),
                "wide_stop_rate_pct": 100.0 * float(stop.mean()),
                "target_avg_usd": float(group.loc[target, "net_usd"].mean()),
                "wide_stop_avg_usd": float(group.loc[stop, "net_usd"].mean()),
            }
        )
    return pd.DataFrame(rows)


def _bootstrap_delta(trades: pd.DataFrame, samples: int = 5000) -> Dict[str, float]:
    old = trades.loc[trades["period"] == "pre", "net_usd"].to_numpy(float)
    post = trades.loc[trades["period"] == "post", "net_usd"].to_numpy(float)
    if not len(old) or not len(post):
        return {"delta": float("nan"), "ci_low": float("nan"), "ci_high": float("nan"), "p_nonnegative": float("nan")}
    rng = np.random.default_rng(20261216)
    draws = np.empty(samples)
    for idx in range(samples):
        draws[idx] = rng.choice(post, len(post), replace=True).mean() - rng.choice(old, len(old), replace=True).mean()
    return {
        "delta": float(post.mean() - old.mean()),
        "ci_low": float(np.quantile(draws, 0.025)),
        "ci_high": float(np.quantile(draws, 0.975)),
        "p_nonnegative": float((draws >= 0).mean()),
    }


def _feature_breakdown(trades: pd.DataFrame, feature: str) -> pd.DataFrame:
    rows = []
    for (value, period), group in trades.groupby([feature, "period"], dropna=False):
        rows.append(
            {
                "feature": feature,
                "value": str(value),
                "period": period,
                "trades": len(group),
                "share": len(group) / max(1, int((trades["period"] == period).sum())),
                "net_usd": float(group["net_usd"].sum()),
                "avg_trade_usd": float(group["net_usd"].mean()),
                "win_rate_pct": 100.0 * float((group["net_usd"] > 0).mean()),
                "profit_factor": _profit_factor(group["net_usd"]),
            }
        )
    return pd.DataFrame(rows)


def _decompose(trades: pd.DataFrame, feature: str) -> Dict[str, Any]:
    table = trades.pivot_table(index=feature, columns="period", values="net_usd", aggfunc=["mean", "count"], fill_value=0.0)
    if table.empty or ("mean", "pre") not in table or ("mean", "post") not in table:
        return {"feature": feature, "composition_usd_per_trade": np.nan, "within_usd_per_trade": np.nan, "reconstructed_delta": np.nan}
    old_n = table[("count", "pre")].astype(float)
    post_n = table[("count", "post")].astype(float)
    old_w = old_n / max(1.0, old_n.sum())
    post_w = post_n / max(1.0, post_n.sum())
    old_mean = table[("mean", "pre")].astype(float)
    post_mean = table[("mean", "post")].astype(float)
    composition = float(((post_w - old_w) * old_mean).sum())
    within = float((post_w * (post_mean - old_mean)).sum())
    return {
        "feature": feature,
        "composition_usd_per_trade": composition,
        "within_usd_per_trade": within,
        "reconstructed_delta": composition + within,
    }


def _fmt_money(value: Any) -> str:
    x = _safe_float(value)
    return "n/a" if math.isnan(x) else "${:+,.2f}".format(x)


def _write_case_report(case: Case, output: Path) -> Dict[str, Any]:
    state_root = case.state_root.resolve()
    strategy_id, instrument, config = _strategy_config(state_root)
    units = _load_units(state_root, strategy_id, instrument or case.market.upper())
    trades = _attach_order_features(state_root, _trade_frame(units))
    trades["or_width_quartile"] = _frozen_or_bins(trades, case.cutoff)
    trades["period"] = np.where(trades["session_date"] <= case.cutoff, "pre", "post")
    checks = _causality_checks(case, state_root, config)
    periods = _period_metrics(trades)
    mechanisms = _mechanism_metrics(trades)
    bootstrap = _bootstrap_delta(trades)

    causal_features = ["direction", "leg", "entry_time_bucket", "weekday", "or_width_quartile"]
    breakdown = pd.concat([_feature_breakdown(trades, x) for x in causal_features + ["exit_reason"]], ignore_index=True)
    decomposition = pd.DataFrame([_decompose(trades, x) for x in causal_features])
    yearly = _feature_breakdown(trades.assign(year=trades["session_date"].str[:4]), "year")

    output.mkdir(parents=True, exist_ok=True)
    trades.to_csv(output / "trade_features.csv", index=False)
    checks.to_csv(output / "causality_checks.csv", index=False)
    periods.to_csv(output / "period_metrics.csv", index=False)
    mechanisms.to_csv(output / "mechanism_metrics.csv", index=False)
    breakdown.to_csv(output / "feature_breakdown.csv", index=False)
    decomposition.to_csv(output / "decay_decomposition.csv", index=False)
    yearly.to_csv(output / "yearly_breakdown.csv", index=False)
    (output / "run_manifest.json").write_text(
        json.dumps(
            {
                "market": case.market,
                "family": case.family,
                "book": case.book,
                "state_root": str(state_root),
                "strategy_id": strategy_id,
                "contract_selector": case.contract_selector,
                "sessions_complete": case.sessions_complete,
                "gate_mode": case.gate_mode,
                "st_signal_stamp": case.st_signal_stamp,
                "cutoff": case.cutoff,
                "bootstrap_samples": 5000,
                "or_bins": "quartiles frozen on pre-cutoff trades",
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )

    period_idx = periods.set_index("period")
    mechanism_idx = mechanisms.set_index("period")
    pre = period_idx.loc["pre"] if "pre" in period_idx.index else pd.Series(dtype=float)
    post = period_idx.loc["post"] if "post" in period_idx.index else pd.Series(dtype=float)
    pre_mechanism = mechanism_idx.loc["pre"] if "pre" in mechanism_idx.index else pd.Series(dtype=float)
    post_mechanism = mechanism_idx.loc["post"] if "post" in mechanism_idx.index else pd.Series(dtype=float)
    status = "PASS" if (checks["status"] == "PASS").all() else "FAIL"
    top = decomposition.reindex(decomposition["within_usd_per_trade"].abs().sort_values(ascending=False).index)
    lines = [
        "# %s %s %s validation" % (case.market.upper(), case.family.replace("_", " "), case.book),
        "",
        "**Causality status: %s.** This status validates the saved state's declared ordering, not profitability." % status,
        "",
        "## Efficiency loss",
        "",
        "- Cutoff: `%s`; pre %d trades, post %d trades." % (case.cutoff, int(pre.get("trades", 0)), int(post.get("trades", 0))),
        "- Average trade changed from %s to %s: **%s per trade** (95%% bootstrap CI %s to %s; bootstrap probability delta >= 0: %.3f)."
        % (
            _fmt_money(pre.get("avg_trade_usd")),
            _fmt_money(post.get("avg_trade_usd")),
            _fmt_money(bootstrap["delta"]),
            _fmt_money(bootstrap["ci_low"]),
            _fmt_money(bootstrap["ci_high"]),
            bootstrap["p_nonnegative"],
        ),
        "- Net changed from %s (PF %.2f) to %s (PF %.2f)."
        % (_fmt_money(pre.get("net_usd")), _safe_float(pre.get("profit_factor")), _fmt_money(post.get("net_usd")), _safe_float(post.get("profit_factor"))),
        "- Median OR width changed from %.2f to %.2f points; target rate %.1f%% to %.1f%%; wide-stop rate %.1f%% to %.1f%%. Average wide-stop loss changed from %s to %s."
        % (
            _safe_float(pre_mechanism.get("or_width_median_points")),
            _safe_float(post_mechanism.get("or_width_median_points")),
            _safe_float(pre_mechanism.get("target_rate_pct")),
            _safe_float(post_mechanism.get("target_rate_pct")),
            _safe_float(pre_mechanism.get("wide_stop_rate_pct")),
            _safe_float(post_mechanism.get("wide_stop_rate_pct")),
            _fmt_money(pre_mechanism.get("wide_stop_avg_usd")),
            _fmt_money(post_mechanism.get("wide_stop_avg_usd")),
        ),
        "",
        "The decompositions below are separate views of the same average-trade change and must not be added across features. `Composition` is a change in how often a bucket appeared; `within` is deterioration inside the same bucket.",
        "",
        "| Feature | Composition/trade | Within-bucket/trade | Reconstructed delta |",
        "|---|---:|---:|---:|",
    ]
    for _, row in top.iterrows():
        lines.append(
            "| %s | %s | %s | %s |"
            % (row["feature"], _fmt_money(row["composition_usd_per_trade"]), _fmt_money(row["within_usd_per_trade"]), _fmt_money(row["reconstructed_delta"]))
        )
    lines.extend(
        [
            "",
            "## Causality checks",
            "",
            "| Check | Status | Observed | Required |",
            "|---|---|---|---|",
        ]
    )
    for _, row in checks.iterrows():
        lines.append("| %s | **%s** | `%s` | `%s` |" % (row["check"], row["status"], row["observed"], row["requirement"]))
    lines.extend(
        [
            "",
            "## Interpretation limits",
            "",
            "- OR-width buckets are frozen from the pre-cutoff sample; post data do not set thresholds.",
            "- Direction, leg, entry time, weekday, and OR width are available by entry. Exit reason is outcome-only and appears in `feature_breakdown.csv` for diagnosis, never as a live filter.",
            "- Closed-path drawdown in `period_metrics.csv` is not intrabar stress. Use the broker replay's MTM audit for canonical N/S.",
            "- A failed manifest/check blocks promotion even when P&L is positive.",
            "",
        ]
    )
    (output / "SUMMARY.md").write_text("\n".join(lines), encoding="utf-8")

    log_run(
        run_class="audit",
        variant_slug="v2b_family_validation_%s" % case.slug,
        instrument=case.market.upper(),
        hub_path=output,
        engine="saved_state_causal_audit",
        net_usd=float(trades["net_usd"].sum()),
        close_mtm_dd_usd=_closed_drawdown(trades.sort_values("exit_ts")["net_usd"]),
        trades=len(trades),
        units=len(units),
        replay_start=str(trades["entry_ts"].min()),
        replay_end=str(trades["exit_ts"].max()),
        meta={"causality_status": status, "cutoff": case.cutoff, "family": case.family, "book": case.book},
        notes="v2b family saved-state causality and efficiency-decay attribution",
    )
    return {
        "case": case,
        "output": output,
        "status": status,
        "trades": len(trades),
        "net_usd": float(trades["net_usd"].sum()),
        "pre_avg": _safe_float(pre.get("avg_trade_usd")),
        "post_avg": _safe_float(post.get("avg_trade_usd")),
        "delta_avg": bootstrap["delta"],
        "ci_low": bootstrap["ci_low"],
        "ci_high": bootstrap["ci_high"],
    }


def _catalog_cases(path: Path, default_cutoff: str) -> List[Case]:
    frame = pd.read_csv(path, dtype=str).fillna("")
    required = {"market", "family", "book", "state_root", "contract_selector", "sessions_complete"}
    missing = required - set(frame.columns)
    if missing:
        raise ValueError("catalog is missing columns: %s" % sorted(missing))
    cases = []
    for _, row in frame.iterrows():
        state = Path(row["state_root"])
        if not state.is_absolute():
            state = REPO / state
        cases.append(
            Case(
                market=row["market"].lower(),
                family=row["family"].lower(),
                book=row["book"],
                state_root=state,
                contract_selector=row["contract_selector"],
                sessions_complete=_bool(row["sessions_complete"]),
                cutoff=row.get("cutoff", "") or default_cutoff,
                gate_mode=row.get("gate_mode", ""),
                st_signal_stamp=row.get("st_signal_stamp", ""),
                label=row.get("label", ""),
            )
        )
    return cases


def _write_index(results: Sequence[Dict[str, Any]], output_root: Path) -> None:
    rows = []
    lines = [
        "# V2B family validation matrix",
        "",
        "| Market | Family | Book | Causality | Trades | Net | Pre avg | Post avg | Delta/trade | 95% CI |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for result in results:
        case = result["case"]
        row = {
            "market": case.market,
            "family": case.family,
            "book": case.book,
            "causality_status": result["status"],
            "trades": result["trades"],
            "net_usd": result["net_usd"],
            "pre_avg_trade_usd": result["pre_avg"],
            "post_avg_trade_usd": result["post_avg"],
            "delta_avg_trade_usd": result["delta_avg"],
            "ci_low": result["ci_low"],
            "ci_high": result["ci_high"],
            "summary": str(Path(result["output"]) / "SUMMARY.md"),
        }
        rows.append(row)
        lines.append(
            "| %s | %s | %s | **%s** | %d | %s | %s | %s | %s | %s to %s |"
            % (
                case.market.upper(), case.family, case.book, result["status"], result["trades"],
                _fmt_money(result["net_usd"]), _fmt_money(result["pre_avg"]), _fmt_money(result["post_avg"]),
                _fmt_money(result["delta_avg"]), _fmt_money(result["ci_low"]), _fmt_money(result["ci_high"]),
            )
        )
    pd.DataFrame(rows).to_csv(output_root / "matrix.csv", index=False)
    (output_root / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _email(results: Sequence[Dict[str, Any]], output_root: Path) -> None:
    from .notify_email import send_email

    plain = (output_root / "INDEX.md").read_text(encoding="utf-8")
    body_rows = "".join(
        "<tr><td>%s</td><td>%s</td><td>%s</td><td><b>%s</b></td><td>%d</td><td>%s</td></tr>"
        % (
            html.escape(r["case"].market.upper()), html.escape(r["case"].family), html.escape(r["case"].book),
            html.escape(r["status"]), r["trades"], html.escape(_fmt_money(r["delta_avg"])),
        )
        for r in results
    )
    body = "<html><body><h2>V2B family validation</h2><p>Hub: <code>%s</code></p><table border='1' cellpadding='6'><tr><th>Market</th><th>Family</th><th>Book</th><th>Causality</th><th>Trades</th><th>Post-pre avg</th></tr>%s</table><p>Each case folder contains the full causal checks and decay decomposition.</p></body></html>" % (html.escape(str(output_root)), body_rows)
    attachments = [output_root / "INDEX.md", output_root / "matrix.csv"]
    for result in results:
        case_root = Path(result["output"])
        attachments.extend(
            [
                case_root / "SUMMARY.md",
                case_root / "decay_decomposition.csv",
                case_root / "mechanism_metrics.csv",
                case_root / "causality_checks.csv",
            ]
        )
    send_email(
        subject="potions: v2b family validation complete",
        body=plain,
        html=body,
        to="tshepok13@gmail.com",
        attachments=attachments,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, help="CSV batch catalog; see the Cursor skill for schema.")
    parser.add_argument("--state-root", type=Path)
    parser.add_argument("--market", choices=["mnq", "nq", "ym", "mym", "es", "mes"])
    parser.add_argument("--family", choices=["plain", "prior_opposed"], default="plain")
    parser.add_argument("--book", choices=sorted(BOOKS), default="S_1_0_0")
    parser.add_argument("--contract-selector", default="")
    parser.add_argument("--sessions-complete", action="store_true")
    parser.add_argument("--gate-mode", default="")
    parser.add_argument("--st-signal-stamp", default="")
    parser.add_argument("--cutoff", default="2026-03-06")
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--email", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.catalog:
        cases = _catalog_cases(args.catalog, args.cutoff)
    else:
        if not args.state_root or not args.market:
            raise SystemExit("single-case mode requires --state-root and --market")
        state = args.state_root if args.state_root.is_absolute() else REPO / args.state_root
        cases = [
            Case(
                market=args.market,
                family=args.family,
                book=args.book,
                state_root=state,
                contract_selector=args.contract_selector,
                sessions_complete=args.sessions_complete,
                cutoff=args.cutoff,
                gate_mode=args.gate_mode,
                st_signal_stamp=args.st_signal_stamp,
            )
        ]
    args.output_root.mkdir(parents=True, exist_ok=True)
    results = [_write_case_report(case, args.output_root / case.slug) for case in cases]
    _write_index(results, args.output_root)
    if args.email:
        _email(results, args.output_root)
    print("Wrote %s" % (args.output_root / "INDEX.md"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
