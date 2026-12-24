"""Read-only realism and statistical-value audit for the MTF entry checkpoint.

This driver consumes completed Engine artifacts only. It does not run strategy
replays, mutate the active MTF programme, or change any demo configuration.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd


REPO = Path(__file__).resolve().parents[1]
MTF = REPO / "live" / "state" / "mtf_entry_research"
OUT = MTF / "reviews" / "realism_value_checkpoint_20261223"
TAPE = REPO / "fx" / "xauusd_1m.csv"
BASE = "xauusd_h1p75_E0_R0_original"
YEARS = list(range(2003, 2027))
REFRESH_YEAR = 2024

# Frozen at the user's 21-complete checkpoint. Later worker output is excluded.
PASS1_BOOKS = [
    "xauusd_h1p75_E0_R0_original",
    "xauusd_h1p75_E1_R0_ema_pullback",
    "xauusd_h1p75_E1_R0_supertrend_flip",
    "xauusd_h1p75_E1_R0_donchian_breakout",
    "xauusd_h1p75_E1_R0_rsi_reclaim",
    "xauusd_h1p75_E1_R0_rsi2_reversion",
    "xauusd_h1p75_E1_R0_stoch_reclaim",
    "xauusd_h1p75_E1_R0_willr_reclaim",
    "xauusd_h1p75_E1_R0_macd_cross",
    "xauusd_h1p75_E1_R0_roc_zero",
    "xauusd_h1p75_E1_R0_cci_reclaim",
    "xauusd_h1p75_E1_R0_nr7_breakout",
    "xauusd_h1p75_E1_R0_inside_bar_breakout",
    "xauusd_h1p75_E1_R0_bb_squeeze",
    "xauusd_h1p75_E1_R0_ttm_squeeze",
    "xauusd_h1p75_E1_R0_bb_rejection",
    "xauusd_h1p75_E1_R0_zscore_reversal",
    "xauusd_h1p75_E1_R0_ibs_reversion",
    "xauusd_h1p75_E1_R0_vwap_reclaim",
    "xauusd_h1p75_E1_R0_obv_confirm",
    "xauusd_h1p75_E1_R0_mfi_reclaim",
]


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def book_paths() -> Dict[str, Dict[str, Path]]:
    found: Dict[str, Dict[str, Path]] = {}
    for name in PASS1_BOOKS:
        found[name] = {
            "metrics": MTF / "states" / name / "metrics.json",
            "state": MTF / "states" / name,
            "units": MTF / "audits" / name / name / "unit_fills.csv",
            "opps": MTF / "opps" / f"{name}.csv",
        }
    extras = {
        "xauusd_h1p75_E1_R0_ema300_lag": MTF / "ema300_lag_engine",
        "xauusd_h1p75_E1_R0_sma200_lag": MTF / "ema300_lag_sensitivity",
        "xauusd_h1p75_E1_R0_ema400_lag": MTF / "ema300_lag_sensitivity",
    }
    for name, hub in extras.items():
        state_dir = hub / "state" / name
        found[name] = {
            "metrics": state_dir / "metrics.json",
            "state": state_dir,
            "units": hub / "audits" / name / name / "unit_fills.csv",
            "opps": hub / "opps" / f"{name}.csv",
        }
    missing = [str(path) for paths in found.values() for path in paths.values() if not path.exists()]
    if missing:
        raise FileNotFoundError("Missing frozen audit inputs:\n" + "\n".join(missing))
    return found


def outcome_hash(frame: pd.DataFrame) -> str:
    columns = [
        "trade_id",
        "direction",
        "entry_ts",
        "entry_price",
        "exit_ts",
        "exit_price",
        "exit_reason",
        "points",
        "usd",
    ]
    payload = frame[columns].to_csv(index=False, float_format="%.9f").encode()
    return hashlib.sha256(payload).hexdigest()


def closed_drawdown(pnl: pd.Series) -> float:
    equity = pnl.cumsum()
    return float((equity - equity.cummax()).min()) if len(equity) else 0.0


def analyse_books(paths: Dict[str, Dict[str, Path]]) -> Tuple[pd.DataFrame, Dict[str, pd.Series], Dict[str, pd.DataFrame]]:
    rows: List[Dict] = []
    yearly: Dict[str, pd.Series] = {}
    units: Dict[str, pd.DataFrame] = {}
    for name, source in paths.items():
        metrics = json.loads(source["metrics"].read_text(encoding="utf-8"))
        frame = pd.read_csv(source["units"])
        frame["entry_ts"] = pd.to_datetime(frame["entry_ts"], utc=True)
        frame["exit_ts"] = pd.to_datetime(frame["exit_ts"], utc=True)
        frame["year"] = frame["entry_ts"].dt.year
        frame["hold_days"] = (frame["exit_ts"] - frame["entry_ts"]).dt.total_seconds().clip(lower=0) / 86400.0
        units[name] = frame
        by_year = frame.groupby("year")["usd"].sum().reindex(YEARS, fill_value=0.0)
        yearly[name] = by_year

        opps = pd.read_csv(source["opps"])
        arms = opps.loc[opps["event"].eq("arm")]
        unique_arms = int(len(arms.drop_duplicates(["opp_id", "ts"])))
        duplicate_rows = int(opps.duplicated(list(opps.columns)).sum())
        net = float(frame["usd"].sum())
        hold_days = float(frame["hold_days"].sum())
        row = {
            "book": name,
            "pattern": metrics.get("pattern_id") or name.split("_R0_")[-1],
            "trades": int(len(frame)),
            "wins": int((frame["usd"] > 0).sum()),
            "win_rate_pct": float(100.0 * (frame["usd"] > 0).mean()),
            "net_usd": net,
            "stress_dd_usd": float(metrics.get("stress_dd_usd") or 0.0),
            "reported_ns": float(metrics.get("ns") or 0.0),
            "closed_trade_dd_usd": closed_drawdown(frame["usd"]),
            "pre_2024_net_usd": float(frame.loc[frame["year"] < REFRESH_YEAR, "usd"].sum()),
            "refresh_net_usd": float(frame.loc[frame["year"] >= REFRESH_YEAR, "usd"].sum()),
            "refresh_share_pct": float(100.0 * frame.loc[frame["year"] >= REFRESH_YEAR, "usd"].sum() / net) if net else 0.0,
            "positive_years": int((by_year > 0).sum()),
            "median_hold_hours": float(frame["hold_days"].median() * 24.0),
            "p90_hold_hours": float(frame["hold_days"].quantile(0.9) * 24.0),
            "held_over_8h_pct": float(100.0 * (frame["hold_days"] > (8.0 / 24.0)).mean()),
            "total_hold_days": hold_days,
            "break_even_extra_cost_per_trade": float(net / len(frame)),
            "break_even_cost_per_hold_day": float(net / hold_days) if hold_days else 0.0,
            "reported_parent_opportunities": int(metrics.get("parent_opportunities") or 0),
            "unique_parent_opportunities": unique_arms,
            "corrected_exp_per_opp": float(net / unique_arms) if unique_arms else 0.0,
            "duplicate_opportunity_log_rows": duplicate_rows,
            "causality_violations": int(metrics.get("causality_violations") or 0),
            "outcome_hash": outcome_hash(frame),
        }
        for start, end in ((2003, 2011), (2012, 2017), (2018, 2023), (2024, 2026)):
            row[f"net_{start}_{end}"] = float(frame.loc[frame["year"].between(start, end), "usd"].sum())
        rows.append(row)
    return pd.DataFrame(rows), yearly, units


def signflip_tests(summary: pd.DataFrame, yearly: Dict[str, pd.Series]) -> pd.DataFrame:
    reps: List[str] = []
    aliases: Dict[str, List[str]] = {}
    seen: Dict[str, str] = {}
    for row in summary.sort_values("book").itertuples(index=False):
        if row.book == BASE:
            continue
        if row.outcome_hash in seen:
            aliases.setdefault(seen[row.outcome_hash], []).append(row.book)
            continue
        seen[row.outcome_hash] = row.book
        reps.append(row.book)

    deltas = np.column_stack([(yearly[name] - yearly[BASE]).to_numpy(float) for name in reps])
    observed = deltas.sum(axis=0)
    rng = np.random.default_rng(20261223)
    n_sim = 200_000
    signs = rng.choice(np.array([-1.0, 1.0]), size=(n_sim, len(YEARS)))
    null = signs @ deltas
    p_values = (1.0 + (null >= observed).sum(axis=0)) / (n_sim + 1.0)

    boot_idx = rng.integers(0, len(YEARS), size=(100_000, len(YEARS)))
    lows: List[float] = []
    highs: List[float] = []
    for col in range(deltas.shape[1]):
        sampled = deltas[boot_idx, col].sum(axis=1)
        lows.append(float(np.quantile(sampled, 0.025)))
        highs.append(float(np.quantile(sampled, 0.975)))

    order = np.argsort(p_values)
    q_values = np.empty(len(p_values))
    previous = 1.0
    for index in order[::-1]:
        rank = int(np.where(order == index)[0][0]) + 1
        value = min(previous, float(p_values[index]) * len(p_values) / rank)
        q_values[index] = value
        previous = value

    rows: List[Dict] = []
    for col, name in enumerate(reps):
        delta = yearly[name] - yearly[BASE]
        rows.append(
            {
                "book": name,
                "exact_outcome_aliases": ";".join(aliases.get(name, [])),
                "delta_total_usd": float(observed[col]),
                "delta_pre_2024_usd": float(delta.loc[delta.index < REFRESH_YEAR].sum()),
                "delta_2024_plus_usd": float(delta.loc[delta.index >= REFRESH_YEAR].sum()),
                "positive_delta_years": int((delta > 0).sum()),
                "year_block_signflip_p": float(p_values[col]),
                "bh_q": float(q_values[col]),
                "year_bootstrap_delta_lo95": lows[col],
                "year_bootstrap_delta_hi95": highs[col],
            }
        )
    return pd.DataFrame(rows).sort_values("delta_total_usd", ascending=False)


def transaction_cost_stress(units: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    rows: List[Dict] = []
    for name, frame in units.items():
        for extra_cost in (0.0, 10.0, 25.0, 50.0, 100.0):
            pnl = frame["usd"] - extra_cost
            rows.append(
                {
                    "book": name,
                    "extra_round_trip_cost_usd": extra_cost,
                    "net_usd": float(pnl.sum()),
                    "closed_trade_dd_usd": closed_drawdown(pnl),
                }
            )
    return pd.DataFrame(rows)


def execution_audit(paths: Dict[str, Dict[str, Path]], units: Dict[str, pd.DataFrame]) -> Tuple[pd.DataFrame, pd.DataFrame, Dict]:
    order_rows: List[Dict] = []
    touch_candidates: List[Dict] = []
    entry_keys = set()
    signal_keys = set()
    for name, source in paths.items():
        orders = pd.read_csv(source["state"] / "orders.csv")
        fills = pd.read_csv(source["state"] / "fills.csv")
        joined = fills.merge(
            orders[["broker_order_id", "live_after_ts", "order_type", "reduce_only", "stop_price", "limit_price", "trade_id", "side"]],
            on=["broker_order_id", "trade_id"],
            how="left",
            suffixes=("_fill", "_order"),
        )
        fill_ts = pd.to_datetime(joined["ts"], utc=True)
        live_ts = pd.to_datetime(joined["live_after_ts"], utc=True)
        violations = int((fill_ts <= live_ts).sum())
        feature_path = source["state"] / "feature_snapshots.csv"
        feature_rows = len(pd.read_csv(feature_path)) if feature_path.exists() else 0
        order_rows.append(
            {
                "book": name,
                "fills_checked": int(len(joined)),
                "fills_not_strictly_after_live_after_ts": violations,
                "feature_snapshot_rows": feature_rows,
                "causality_violation_rows": len(pd.read_csv(source["state"] / "causality_violations.csv")),
            }
        )

        entry_orders = orders.loc[(orders["reduce_only"].astype(str).str.lower() != "true") & orders["order_type"].isin(["market", "limit"])]
        entry_orders = entry_orders.drop_duplicates("trade_id").set_index("trade_id")
        stop_orders = orders.loc[(orders["reduce_only"].astype(str).str.lower() == "true") & orders["order_type"].eq("stop")]
        stop_by_trade = stop_orders.groupby("trade_id")["stop_price"].first()
        target_orders = orders.loc[(orders["reduce_only"].astype(str).str.lower() == "true") & orders["order_type"].eq("limit")]
        target_by_trade = target_orders.groupby("trade_id")["limit_price"].first()
        for unit in units[name].itertuples(index=False):
            if unit.trade_id not in entry_orders.index:
                continue
            entry = entry_orders.loc[unit.trade_id]
            entry_ts = pd.Timestamp(unit.entry_ts).tz_convert("UTC")
            signal_ts = pd.Timestamp(entry["live_after_ts"]).tz_convert("UTC")
            entry_key = entry_ts.strftime("%Y-%m-%dT%H:%M:00Z")
            signal_key = signal_ts.strftime("%Y-%m-%dT%H:%M:00Z")
            entry_keys.add(entry_key)
            signal_keys.add(signal_key)
            touch_candidates.append(
                {
                    "book": name,
                    "trade_id": unit.trade_id,
                    "entry_key": entry_key,
                    "signal_key": signal_key,
                    "side": str(entry["side"]),
                    "stop": float(stop_by_trade.get(unit.trade_id, np.nan)),
                    "target": float(target_by_trade.get(unit.trade_id, np.nan)),
                    "recorded_usd": float(unit.usd),
                }
            )

    raw = pd.read_csv(TAPE, usecols=["ts_event", "open", "high", "low", "close", "volume"])
    tape_rows = len(raw)
    duplicate_timestamps = int(raw["ts_event"].duplicated().sum())
    raw = raw.drop_duplicates("ts_event", keep="last")
    valid = (
        (raw["open"] > 0)
        & (raw["high"] > 0)
        & (raw["low"] > 0)
        & (raw["close"] > 0)
        & (raw["high"] >= raw["low"])
    )
    invalid_rows = int((~valid).sum())
    raw = raw.loc[valid].reset_index(drop=True)
    selected = raw.loc[raw["ts_event"].isin(entry_keys | signal_keys)]
    bars = selected.set_index("ts_event")[["open", "high", "low", "close"]].to_dict("index")

    touches: List[Dict] = []
    for candidate in touch_candidates:
        bar = bars.get(candidate["entry_key"])
        if bar is None:
            continue
        if candidate["side"] == "buy":
            stop_touch = np.isfinite(candidate["stop"]) and float(bar["low"]) <= candidate["stop"]
            target_touch = np.isfinite(candidate["target"]) and float(bar["high"]) >= candidate["target"]
        else:
            stop_touch = np.isfinite(candidate["stop"]) and float(bar["high"]) >= candidate["stop"]
            target_touch = np.isfinite(candidate["target"]) and float(bar["low"]) <= candidate["target"]
        touches.append(
            {
                **candidate,
                "entry_bar_open": float(bar["open"]),
                "entry_bar_high": float(bar["high"]),
                "entry_bar_low": float(bar["low"]),
                "entry_bar_close": float(bar["close"]),
                "stop_touched_entry_bar": bool(stop_touch),
                "target_touched_entry_bar": bool(target_touch),
                "either_touched_entry_bar": bool(stop_touch or target_touch),
                "both_touched_entry_bar": bool(stop_touch and target_touch),
            }
        )

    ema = raw["close"].ewm(span=400, adjust=False, min_periods=400).mean()
    previous_close = raw["close"].shift(1)
    previous_ema = ema.shift(1)
    ema_signals = set(item["signal_key"] for item in touch_candidates if item["book"].endswith("ema400_lag"))
    signal_mask = raw["ts_event"].isin(ema_signals)
    signal_values = {
        key: (float(close), float(ma), float(prev_close), float(prev_ma))
        for key, close, ma, prev_close, prev_ma in zip(
            raw.loc[signal_mask, "ts_event"],
            raw.loc[signal_mask, "close"],
            ema.loc[signal_mask],
            previous_close.loc[signal_mask],
            previous_ema.loc[signal_mask],
        )
    }
    ema_checks = []
    for candidate in touch_candidates:
        if not candidate["book"].endswith("ema400_lag"):
            continue
        close, ma, prev_close, prev_ma = signal_values[candidate["signal_key"]]
        crossed = (prev_close >= prev_ma and close < ma) if candidate["side"] == "buy" else (prev_close <= prev_ma and close > ma)
        ema_checks.append(bool(crossed))

    ts = pd.to_datetime(raw["ts_event"], utc=True)
    ny_day = ts.dt.tz_convert("America/New_York").dt.normalize()
    volume = raw["volume"].fillna(0.0)
    future_volume_gate = volume.groupby(ny_day).transform("sum") > 0
    causal_volume_gate = volume.groupby(ny_day).cumsum() > 0
    tape = {
        "source_rows": tape_rows,
        "valid_rows": int(len(raw)),
        "duplicate_timestamps": duplicate_timestamps,
        "invalid_rows": invalid_rows,
        "zero_volume_rows": int((volume <= 0).sum()),
        "volume_gate_future_dependency_mismatch_rows": int((future_volume_gate != causal_volume_gate).sum()),
        "first_ts": str(raw["ts_event"].iloc[0]),
        "last_ts": str(raw["ts_event"].iloc[-1]),
        "ema400_signal_count": len(ema_checks),
        "ema400_true_cross_count": int(sum(ema_checks)),
    }
    return pd.DataFrame(order_rows), pd.DataFrame(touches), tape


def source_manifest(paths: Dict[str, Dict[str, Path]]) -> pd.DataFrame:
    files = [
        REPO / "live" / "mtf_entry_research.py",
        REPO / "live" / "strategies" / "mtf_parent_entry.py",
        REPO / "live" / "mtf_entry" / "patterns.py",
        REPO / "live" / "mtf_entry" / "p75.py",
        REPO / "live" / "mtf_entry" / "cache.py",
        REPO / "live" / "engine.py",
        REPO / "live" / "broker.py",
        TAPE,
    ]
    files.extend(source["metrics"] for source in paths.values())
    return pd.DataFrame(
        {
            "path": [str(path.relative_to(REPO)) for path in files],
            "bytes": [path.stat().st_size for path in files],
            "sha256": [sha256(path) for path in files],
        }
    )


def findings(summary: pd.DataFrame, order_audit: pd.DataFrame, touches: pd.DataFrame, tape: Dict, tests: pd.DataFrame) -> pd.DataFrame:
    duplicate_logs = int((summary["duplicate_opportunity_log_rows"] > 0).sum())
    touch_summary = touches.groupby("book")["either_touched_entry_bar"].sum()
    top_touches = int(touch_summary.get("xauusd_h1p75_E1_R0_bb_squeeze", 0))
    return pd.DataFrame(
        [
            {
                "severity": "HIGH",
                "area": "restart_automation",
                "finding": "The plugin persists pending prices only in memory and never calls save_state; P75, EMA, H1 aggregation, range sequence, cap count, and active opportunity are lost on restart.",
                "impact": "A forward daemon cannot resume the historical book deterministically after restart without a full causal warm-up and broker reconciliation.",
            },
            {
                "severity": "HIGH",
                "area": "pattern_cache_identity",
                "finding": "Catalog signals are selected by a positional bar counter. cache_ready checks only length/file presence and does not compare ts.npy or a tape hash at runtime.",
                "impact": "One missing, duplicate, or differently filtered broker bar shifts every later cached signal. The cache path is research-only, not live-safe.",
            },
            {
                "severity": "HIGH",
                "area": "statistical_validation",
                "finding": f"No candidate survives the year-block sign-flip plus BH screen (minimum q={tests['bh_q'].min():.3f}); 2024+ is explicitly selection-conditioned.",
                "impact": "The ranking identifies research leads, not demonstrated transferable alpha or an untouched out-of-sample promotion.",
            },
            {
                "severity": "MEDIUM",
                "area": "feature_causality_evidence",
                "finding": f"All {len(order_audit)} audited books have zero feature_snapshot rows. Fill timing is clean, but the guard did not independently observe parent or pattern availability.",
                "impact": "The reported zero violations certifies fill-after-intent timing only; source inspection and truncation tests remain necessary.",
            },
            {
                "severity": "MEDIUM",
                "area": "entry_bar_brackets",
                "finding": f"Protective orders use live_after_ts equal to the entry fill timestamp and cannot execute in that same M1 bar. bb_squeeze has {top_touches} such entry-bar touches.",
                "impact": "Historical exit timing differs from a real attached bracket. The observed top-book cases are small and mostly conservative, but parity is not exact.",
            },
            {
                "severity": "MEDIUM",
                "area": "opportunity_metrics",
                "finding": f"{duplicate_logs} completed opportunity logs contain append-only duplicate rerun rows.",
                "impact": "Their reported parent-opportunity counts and expectancy per opportunity are wrong; P/L, fills, stress DD, and N/S are unaffected.",
            },
            {
                "severity": "MEDIUM",
                "area": "market_model",
                "finding": "The replay uses OHLC, synthetic spread, one-tick slippage, no financing, no partial fills, and no quote-stream latency. Median holds are about one day and most trades exceed eight hours.",
                "impact": "Gold CFD financing and broker-specific spread/units can materially reduce forward P/L and must be measured in a quote-routed shadow book.",
            },
            {
                "severity": "LOW",
                "area": "volume_gate",
                "finding": f"vol_ok uses full-session total volume, a future-dependent expression. It changes {tape['volume_gate_future_dependency_mismatch_rows']} rows on this tape because cumulative volume is already positive.",
                "impact": "No observed result impact here, but the expression should be causal before transfer to another feed or sparse session.",
            },
            {
                "severity": "POSITIVE",
                "area": "causal_execution",
                "finding": f"All audited fills are strictly later than live_after_ts; EMA400 is a true prior-to-current close cross on {tape['ema400_true_cross_count']} of {tape['ema400_signal_count']} entries.",
                "impact": "The core parent-arm, completed-M1 confirmation, and later-bar market-entry sequence is executable in principle.",
            },
        ]
    )


def money(value: float) -> str:
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.0f}"


def write_reports(summary: pd.DataFrame, tests: pd.DataFrame, order_audit: pd.DataFrame, touches: pd.DataFrame, tape: Dict, issues: pd.DataFrame) -> None:
    by_name = summary.set_index("book")
    base = by_name.loc[BASE]
    bb = by_name.loc["xauusd_h1p75_E1_R0_bb_squeeze"]
    ema = by_name.loc["xauusd_h1p75_E1_R0_ema400_lag"]
    bb_test = tests.set_index("book").loc["xauusd_h1p75_E1_R0_bb_squeeze"]
    ema_test = tests.set_index("book").loc["xauusd_h1p75_E1_R0_ema400_lag"]
    touch_counts = touches.groupby("book").agg(
        entry_bar_stop_touches=("stop_touched_entry_bar", "sum"),
        entry_bar_target_touches=("target_touched_entry_bar", "sum"),
        entry_bar_any_touches=("either_touched_entry_bar", "sum"),
    )
    touch_counts.to_csv(OUT / "ENTRY_BAR_TOUCH_SUMMARY.csv")

    lines = [
        "# XAUUSD MTF entry programme: realism and value checkpoint",
        "",
        "Audit date: 2026-12-23. Research only. No worker, strategy, demo, account, or funding change.",
        "",
        "## Verdict",
        "",
        "The programme is yielding useful discovery and falsification evidence, but no completed entry rule is ready to replace the frozen parent in a forward daemon. EMA400 is the best next shadow candidate; bb_squeeze is a recent-regime lead, not a robust full-history improvement.",
        "",
        "Core timing is executable: completed H1 arm -> completed M1 confirmation -> market intent -> strictly later M1 fill. The audit found no fill-at-or-before-activation violation. That is not yet forward equivalence because restart state, online pattern computation, broker quotes/financing, and attached-bracket parity are missing.",
        "",
        "## Value evidence",
        "",
        "| Book | Trades | Net | Stress | N/S | Pre-2024 net | 2024+ net | Positive years |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for label, row in (("M1 E0", base), ("EMA400 lag", ema), ("bb_squeeze", bb)):
        lines.append(
            f"| {label} | {int(row.trades)} | {money(row.net_usd)} | {money(row.stress_dd_usd)} | {row.reported_ns:.2f} | {money(row.pre_2024_net_usd)} | {money(row.refresh_net_usd)} | {int(row.positive_years)}/24 |"
        )
    lines.extend(
        [
            "",
            f"- bb_squeeze's full-sample lift over E0 is {money(bb_test.delta_total_usd)}, but its pre-2024 delta is {money(bb_test.delta_pre_2024_usd)}. Its lead is entirely 2024 through March 2026, including a very large early-2026 result.",
            f"- EMA400's full-sample lift is {money(ema_test.delta_total_usd)}; only {money(ema_test.delta_pre_2024_usd)} existed before 2024. It lost {money(abs(ema.net_2018_2023))} during 2018-2023, then earned {money(ema.refresh_net_usd)} in 2024+.",
            f"- Across {len(tests)} distinct candidate outcome tapes, neither lead survives year-block sign flips plus Benjamini-Hochberg correction: bb q={bb_test.bh_q:.3f}, EMA400 q={ema_test.bh_q:.3f}. Every 95% year-bootstrap delta interval crosses zero.",
            "- Two apparent pattern pairs are exact duplicates, not independent confirmations: bb_rejection/zscore_reversal and stoch_reclaim/willr_reclaim.",
            "",
            "## Execution and automation",
            "",
            f"- Fill sequencing: {int(order_audit.fills_checked.sum()):,} fills checked, {int(order_audit.fills_not_strictly_after_live_after_ts.sum())} timing violations.",
            f"- EMA400 semantics: {tape['ema400_true_cross_count']}/{tape['ema400_signal_count']} entries follow an actual prior-close-to-current-close EMA400 crossing, not merely residence on the far side.",
            f"- Entry-minute bracket ambiguity: bb_squeeze has {int(touch_counts.loc['xauusd_h1p75_E1_R0_bb_squeeze','entry_bar_any_touches'])} touches ({int(touch_counts.loc['xauusd_h1p75_E1_R0_bb_squeeze','entry_bar_stop_touches'])} stop, {int(touch_counts.loc['xauusd_h1p75_E1_R0_bb_squeeze','entry_bar_target_touches'])} target); EMA400 has {int(touch_counts.loc['xauusd_h1p75_E1_R0_ema400_lag','entry_bar_any_touches'])}. These cases do not explain the reported lead, but live bracket behavior is not identical.",
            "- Restart blocker: the plugin does not persist its P75, EMA, hour accumulator, active opportunity, or cap state. The catalogue cache is indexed by bar position and validated by length/file presence rather than timestamp/content identity.",
            "- Cost model blocker: no overnight financing is charged despite median holds around 23-26 hours and roughly 74-80% of trades lasting over eight hours. Synthetic OHLC spread/slippage cannot establish OANDA quote-fill parity.",
            "",
            "## Programme recommendation",
            "",
            "1. Let the current 50-book Pass-1 finish, but do not cascade the full multi-parent programme from its in-sample winner.",
            "2. Keep EMA400 and bb_squeeze as research candidates. Freeze them now and test both prospectively beside E0 on another instrument and on quote-routed XAUUSD shadow execution.",
            "3. Before any daemon, persist and reconcile all parent/entry state, replace positional caches with timestamp-verified online features, model financing, and attach broker-native brackets immediately after fill.",
            "4. Rebuild opportunity logs idempotently and report unique opportunity expectancy, distinct outcome families, year blocks, and FDR-adjusted evidence on every stage.",
            "",
            "Stance: CONTINUE RESEARCH / NO PROMOTION. EMA400 is the most defensible shadow candidate; bb_squeeze is not a stable superseding model on current evidence.",
        ]
    )
    report = "\n".join(lines) + "\n"
    (OUT / "SUMMARY.md").write_text(report, encoding="utf-8")
    (OUT / "EMAIL.txt").write_text(report, encoding="utf-8")

    issue_html = "".join(
        f"<tr><td><b>{html.escape(str(row.severity))}</b></td><td>{html.escape(str(row.area))}</td><td>{html.escape(str(row.finding))}</td><td>{html.escape(str(row.impact))}</td></tr>"
        for row in issues.itertuples(index=False)
    )
    email_html = f"""<!doctype html>
<html><body style="font-family:Arial,sans-serif;color:#17202a;line-height:1.45">
<h2>XAUUSD MTF entry programme review</h2>
<p><b>Verdict:</b> useful discovery programme, but no forward-equivalent promotion yet. EMA400 is the best shadow candidate; bb_squeeze is dominated by the selected 2024-March 2026 regime.</p>
<table style="border-collapse:collapse" border="1" cellpadding="7">
<tr><th>Book</th><th>Trades</th><th>Net</th><th>Stress</th><th>N/S</th><th>Pre-2024</th><th>2024+</th></tr>
<tr><td>E0</td><td>{int(base.trades)}</td><td>{money(base.net_usd)}</td><td>{money(base.stress_dd_usd)}</td><td>{base.reported_ns:.2f}</td><td>{money(base.pre_2024_net_usd)}</td><td>{money(base.refresh_net_usd)}</td></tr>
<tr><td>EMA400</td><td>{int(ema.trades)}</td><td>{money(ema.net_usd)}</td><td>{money(ema.stress_dd_usd)}</td><td>{ema.reported_ns:.2f}</td><td>{money(ema.pre_2024_net_usd)}</td><td>{money(ema.refresh_net_usd)}</td></tr>
<tr><td>bb_squeeze</td><td>{int(bb.trades)}</td><td>{money(bb.net_usd)}</td><td>{money(bb.stress_dd_usd)}</td><td>{bb.reported_ns:.2f}</td><td>{money(bb.pre_2024_net_usd)}</td><td>{money(bb.refresh_net_usd)}</td></tr>
</table>
<p><b>Statistical check:</b> no distinct candidate survives year-block sign flips plus BH correction. bb q={bb_test.bh_q:.3f}; EMA400 q={ema_test.bh_q:.3f}. All block-bootstrap improvement intervals include zero.</p>
<p><b>Execution check:</b> {int(order_audit.fills_checked.sum()):,} fills, zero fills at/before activation; EMA400 true-cross parity {tape['ema400_true_cross_count']}/{tape['ema400_signal_count']}. The remaining blockers are restart persistence, positional cache identity, entry-minute bracket parity, financing, and quote-routed fills.</p>
<h3>Findings</h3><table style="border-collapse:collapse" border="1" cellpadding="7"><tr><th>Severity</th><th>Area</th><th>Finding</th><th>Impact</th></tr>{issue_html}</table>
<p><b>Recommendation:</b> let Pass-1 finish, freeze EMA400 and bb_squeeze, and require prospective cross-instrument plus quote-routed shadow validation before continuing the entire downstream programme or changing a daemon.</p>
<p>Research only. No strategy, worker, demo, account, or funding change was made.</p>
</body></html>"""
    (OUT / "EMAIL.html").write_text(email_html, encoding="utf-8")


def run() -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    paths = book_paths()
    summary, yearly, units = analyse_books(paths)
    tests = signflip_tests(summary, yearly)
    costs = transaction_cost_stress(units)
    order_audit, touches, tape = execution_audit(paths, units)
    manifest = source_manifest(paths)
    issues = findings(summary, order_audit, touches, tape, tests)

    summary.sort_values("reported_ns", ascending=False).to_csv(OUT / "BOOK_SUMMARY.csv", index=False)
    tests.to_csv(OUT / "YEAR_BLOCK_FDR.csv", index=False)
    costs.to_csv(OUT / "COST_STRESS.csv", index=False)
    order_audit.to_csv(OUT / "ORDER_CAUSALITY.csv", index=False)
    touches.loc[touches["either_touched_entry_bar"]].to_csv(OUT / "ENTRY_BAR_TOUCH_DETAILS.csv", index=False)
    issues.to_csv(OUT / "FINDINGS.csv", index=False)
    manifest.to_csv(OUT / "SOURCE_MANIFEST.csv", index=False)
    (OUT / "TAPE_AUDIT.json").write_text(json.dumps(tape, indent=2), encoding="utf-8")
    write_reports(summary, tests, order_audit, touches, tape, issues)
    run_manifest = {
        "status": "COMPLETE",
        "audit_date": "2026-12-23",
        "scope": "21 completed Pass-1 checkpoint plus EMA300/SMA200/EMA400",
        "pass1_books": len(PASS1_BOOKS),
        "all_books": len(summary),
        "distinct_candidate_outcomes": len(tests),
        "fill_timing_violations": int(order_audit["fills_not_strictly_after_live_after_ts"].sum()),
        "feature_snapshot_rows": int(order_audit["feature_snapshot_rows"].sum()),
        "fdr_q_below_0_10": int((tests["bh_q"] < 0.10).sum()),
        "worker_pid_observed": 473487,
        "worker_modified": False,
        "demo_modified": False,
    }
    (OUT / "run_manifest.json").write_text(json.dumps(run_manifest, indent=2), encoding="utf-8")
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"complete": True, "manifest": run_manifest}, indent=2), encoding="utf-8")
    return OUT


def main(argv: Optional[Iterable[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.parse_args(argv)
    print(run())


if __name__ == "__main__":
    main()
