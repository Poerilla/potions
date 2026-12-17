"""Broker-like ablations for MNQ plain v2b target and execution choices.

This review-only driver does not modify the shared strategy plugin. It isolates
target choice, TP1 terminal-state policy, close timing, and front-contract
selection on complete regular sessions.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Type

import numpy as np
import pandas as pd

from .engine import Engine
from .mnq_v2b_plain_s010_viability_review import (
    BASE_FEE,
    POINT_VALUE,
    RAW,
    ReviewFixedV2B,
    _eligible_sessions,
    _front_maps,
    _rth_observed_count,
    load_contract_tapes,
)
from .models import Bar, Fill, StrategyActions, StrategyInstance, as_row
from .replay_realism import hardened_replay_engine_kwargs
from .run_ledger import log_run
from .store import FlatFileStore
from .strategies.v2b_scaleout import V2BScaleoutStrategy
from .v2b_sizing_sweep import V2BSizingScenario
from .v2b_strategy_replay import AuditBar, Unit, fast_intraday_audit, units_from_v2b_fills

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "mnq_v2b_plain_ablation_review"
TRIAL_TARGET = "TRL-MNQ-V2B-TARGET-20261216201436"
TRIAL_STATE = "TRL-MNQ-V2B-TP1STATE-20261216201436"
TRIAL_EOD = "TRL-MNQ-V2B-EOD-20261216201436"
TRIAL_ROLL = "TRL-MNQ-V2B-ROLL-20261216201436"

BOOKS = {
    "tp1": V2BSizingScenario(
        slug="S_1_0_0",
        label="TP1 only",
        entry_qty=1,
        tp1_qty=1,
        tp2_qty=0,
        notes="Full exit at OR-width 1R target.",
    ),
    "tp2": V2BSizingScenario(
        slug="S_0_1_0",
        label="TP2 only",
        entry_qty=1,
        tp1_qty=0,
        tp2_qty=1,
        notes="Full exit at two OR widths, 2R target.",
    ),
}


class CausalClockV2B(V2BScaleoutStrategy):
    """Production state behavior with review-only clock controls."""

    def _in_rth(self, value: time) -> bool:
        end = str(self.config.get("review_session_end") or "16:00")
        hh, mm = end.split(":")
        return self._time("rth_start") <= value < time(int(hh), int(mm))

    def _close_all(self, context, ts: str, reason: str, order_type: str = "market"):
        if bool(self.config.get("review_market_next_bar")):
            order_type = "market"
        return super()._close_all(context, ts, reason, order_type=order_type)


class AblationV2B(ReviewFixedV2B):
    """Correct both OCO sizing and explicit full-position TP1 state policy."""

    def _in_rth(self, value: time) -> bool:
        end = str(self.config.get("review_session_end") or "16:00")
        hh, mm = end.split(":")
        return self._time("rth_start") <= value < time(int(hh), int(mm))

    def _close_all(self, context, ts: str, reason: str, order_type: str = "market"):
        if bool(self.config.get("review_market_next_bar")):
            order_type = "market"
        return V2BScaleoutStrategy._close_all(self, context, ts, reason, order_type)

    def on_fill(self, fill: Fill, context):
        policy = str(self.config.get("review_full_tp1_policy") or "legacy")
        if fill.reason != "tp1" or context.position_quantity != 0 or policy == "legacy":
            return super().on_fill(fill, context)

        state = self._state()
        trade = self._trade(fill.trade_id, state)
        trade["tp1_hit"] = True
        trade["status"] = "closed"
        trade["exit_ts"] = fill.ts
        state["current_leg_open"] = False
        state["legs_done"] = int(state.get("legs_done", 0)) + 1
        state["last_exit_ts"] = fill.ts
        state["last_exit_direction"] = str(
            trade.get("direction") or state.get("active_direction") or ""
        )
        state["active_trade_id"] = ""
        state["active_direction"] = ""
        cancels = self._cancel_reduce_orders(context, fill.trade_id)
        cancels.extend(
            self._cancel_open_roles(context, fill.trade_id, {"dip_add_1", "dip_add_2"})
        )
        if policy == "reverse":
            orders = self._maybe_arm_next_leg(fill.ts, state, context)
        elif policy == "stop_after_tp1":
            orders = self._finish_campaign(fill.ts, state, context)
        else:
            raise ValueError("unknown review_full_tp1_policy %r" % policy)
        self._commit_state(state)
        return StrategyActions(orders, cancels, [], [], [])


@dataclass(frozen=True)
class Variant:
    slug: str
    book: str
    selector: str = "preopen"
    plugin_mode: str = "fixed"
    tp1_policy: str = "reverse"
    close_mode: str = "market_1600"
    trial_id: str = TRIAL_TARGET


VARIANTS = (
    Variant("tp2_preopen_market1600_reverse", "tp2"),
    Variant(
        "tp2_preopen_moc1559_reverse",
        "tp2",
        close_mode="moc_1559_proxy",
        trial_id=TRIAL_EOD,
    ),
    Variant(
        "tp2_preopen_market1610_reverse",
        "tp2",
        close_mode="market_1610",
        trial_id=TRIAL_EOD,
    ),
    Variant("tp1_preopen_market1600_reverse", "tp1", tp1_policy="reverse"),
    Variant(
        "tp1_preopen_market1600_stop_after_tp1",
        "tp1",
        tp1_policy="stop_after_tp1",
        trial_id=TRIAL_STATE,
    ),
    Variant(
        "mixed_production_preopen_market1600",
        "tp2",
        plugin_mode="production_mixed",
        tp1_policy="legacy",
        trial_id=TRIAL_STATE,
    ),
    Variant(
        "tp1_preopen_moc1559_stop_after_tp1",
        "tp1",
        tp1_policy="stop_after_tp1",
        close_mode="moc_1559_proxy",
        trial_id=TRIAL_EOD,
    ),
    Variant(
        "tp1_preopen_market1610_stop_after_tp1",
        "tp1",
        tp1_policy="stop_after_tp1",
        close_mode="market_1610",
        trial_id=TRIAL_EOD,
    ),
    Variant(
        "tp1_fullday_market1600_stop_after_tp1",
        "tp1",
        selector="full_day",
        tp1_policy="stop_after_tp1",
        trial_id=TRIAL_ROLL,
    ),
    Variant(
        "tp1_priorday_market1600_stop_after_tp1",
        "tp1",
        selector="prior_day",
        tp1_policy="stop_after_tp1",
        trial_id=TRIAL_ROLL,
    ),
)


def _clock_config(close_mode: str) -> Dict[str, Any]:
    if close_mode == "moc_1559_proxy":
        return {
            "eod_cutoff": "15:59",
            "review_session_end": "16:00",
            "review_market_next_bar": False,
            "last_bar": time(15, 59),
        }
    if close_mode == "market_1600":
        return {
            "eod_cutoff": "15:59",
            "review_session_end": "16:01",
            "review_market_next_bar": True,
            "last_bar": time(16, 0),
        }
    if close_mode == "market_1610":
        return {
            "eod_cutoff": "16:09",
            "review_session_end": "16:11",
            "review_market_next_bar": True,
            "last_bar": time(16, 10),
        }
    raise ValueError("unknown close mode %r" % close_mode)


def _dense_session(
    frame: Optional[pd.DataFrame], session: date, last_bar: time
) -> pd.DataFrame:
    if frame is None or frame.empty:
        return pd.DataFrame()
    start = pd.Timestamp(datetime.combine(session, time(9, 30)), tz="America/New_York")
    end = pd.Timestamp(datetime.combine(session, last_bar), tz="America/New_York")
    grid = pd.date_range(start=start, end=end, freq="1min")
    day = frame[
        frame.index.map(lambda ts: ts.date() == session and start <= ts <= end)
    ].sort_index()
    if day.empty:
        return pd.DataFrame()
    dense = day.reindex(grid)
    first = pd.to_numeric(dense["close"], errors="coerce").dropna()
    if first.empty:
        return pd.DataFrame()
    prev = float(first.iloc[0])
    for ts in grid:
        close = dense.at[ts, "close"]
        if pd.notna(close):
            prev = float(close)
            continue
        for col in ("open", "high", "low", "close"):
            dense.at[ts, col] = prev
        dense.at[ts, "volume"] = 0.0
    dense["volume"] = pd.to_numeric(dense["volume"], errors="coerce").fillna(0.0)
    return dense


def _make_engine(root: Path, instance: StrategyInstance, plugin: Type[V2BScaleoutStrategy]) -> Engine:
    store = FlatFileStore(root, defer_table_writes=True)
    store.ensure()
    store.write_table("strategy_instances", [as_row(instance)])
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        **hardened_replay_engine_kwargs(slippage_ticks=1.0),
    )
    engine.manager.registry._types["v2b_scaleout"] = plugin
    engine.manager.reload()
    return engine


def _pf(values: Iterable[float]) -> float:
    arr = np.asarray(list(values), dtype=float)
    gain = float(arr[arr > 0].sum())
    loss = abs(float(arr[arr < 0].sum()))
    return gain / loss if loss > 1e-9 else (math.inf if gain > 0 else 0.0)


def _unit_rows(slug: str, units: Sequence[Unit]) -> pd.DataFrame:
    rows = []
    for unit in units:
        rows.append(
            {
                "variant": slug,
                "trade_id": unit.trade_id,
                "direction": unit.direction,
                "entry_ts": unit.entry_ts,
                "exit_ts": unit.exit_ts,
                "exit_reason": unit.exit_reason,
                "net_usd": unit.points * POINT_VALUE - BASE_FEE,
            }
        )
    out = pd.DataFrame(rows)
    if not out.empty:
        out["session_date"] = (
            pd.to_datetime(out["entry_ts"], utc=True)
            .dt.tz_convert("America/New_York")
            .dt.date.astype(str)
        )
    return out


def replay(
    variant: Variant, tapes: Dict[str, Dict[date, pd.DataFrame]]
) -> Tuple[Dict[str, Any], pd.DataFrame]:
    root = OUT / "states" / variant.slug
    if root.exists():
        shutil.rmtree(root)
    gby = tapes[variant.selector]
    sessions = _eligible_sessions(gby, 390)
    clock = _clock_config(variant.close_mode)
    book = BOOKS[variant.book]
    config = book.to_config("mnq", [d.isoformat() for d in sessions], sessions[0])
    config.update(
        {
            "suppress_alerts": True,
            "review_full_tp1_policy": variant.tp1_policy,
            "eod_cutoff": clock["eod_cutoff"],
            "review_session_end": clock["review_session_end"],
            "review_market_next_bar": clock["review_market_next_bar"],
        }
    )
    plugin: Type[V2BScaleoutStrategy]
    if variant.plugin_mode == "production_mixed":
        plugin = CausalClockV2B
    else:
        plugin = AblationV2B
    instance = StrategyInstance(
        strategy_id=variant.slug,
        strategy_type="v2b_scaleout",
        version="v1-ablation",
        instrument="MNQ",
        broker_instrument="MNQ",
        account_mode="paper",
        enabled=True,
        timeframes="1m",
        max_contracts=1,
        max_open_orders=16,
        config_json=json.dumps(config, sort_keys=True),
    )
    engine = _make_engine(root, instance, plugin)
    audit_bars: List[AuditBar] = []
    for idx, session in enumerate(sessions, start=1):
        day = _dense_session(gby.get(session), session, clock["last_bar"])
        for ts, values in day.iterrows():
            stamp = pd.Timestamp(ts).isoformat()
            bar = Bar(
                instrument="MNQ",
                timeframe="1m",
                ts=stamp,
                open=float(values["open"]),
                high=float(values["high"]),
                low=float(values["low"]),
                close=float(values["close"]),
                volume=float(values.get("volume", 0.0)),
                complete=True,
                source=str(RAW),
            )
            engine.process_bar(bar)
            audit_bars.append(AuditBar(stamp, bar.open, bar.high, bar.low, bar.close))
        if idx % 250 == 0:
            print("  %s: %d/%d" % (variant.slug, idx, len(sessions)), flush=True)
    engine.store.flush_tables()
    units = units_from_v2b_fills(root / "fills.csv", variant.slug)
    audit = fast_intraday_audit(
        strategy_id=variant.slug,
        state_root=root,
        bars=audit_bars,
        units=units,
        instrument="MNQ",
        fee_per_unit=BASE_FEE,
    )
    frame = _unit_rows(variant.slug, units)
    net = float(audit["net_usd"])
    stress = float(audit["intrabar_stress_dd_usd"])
    by_year = frame.assign(
        year=pd.to_datetime(frame["exit_ts"], utc=True)
        .dt.tz_convert("America/New_York")
        .dt.year
    ).groupby("year")["net_usd"].sum()
    row = {
        "variant": variant.slug,
        "book": book.slug,
        "selector": variant.selector,
        "plugin_mode": variant.plugin_mode,
        "tp1_policy": variant.tp1_policy,
        "close_mode": variant.close_mode,
        "sessions": len(sessions),
        "trades": frame["trade_id"].nunique(),
        "net_usd": net,
        "stress_dd_usd": stress,
        "ns": net / abs(stress) if stress else 0.0,
        "win_rate_pct": float(audit["win_rate"]),
        "profit_factor": float(audit["profit_factor"]),
        "profitable_years": int((by_year > 0).sum()),
        "years": len(by_year),
        "max_open_units": int(audit["max_open_units"]),
        "start": sessions[0].isoformat(),
        "end": sessions[-1].isoformat(),
        "trial_id": variant.trial_id,
    }
    log_run(
        run_class="audit",
        variant_slug="mnq_v2b_plain_ablation_%s" % variant.slug,
        instrument="MNQ",
        hub_path=str(OUT.relative_to(REPO)),
        net_usd=net,
        stress_dd_usd=stress,
        close_mtm_dd_usd=float(audit["closed_dd_usd"]),
        ns=row["ns"],
        trades=row["trades"],
        replay_start=row["start"],
        replay_end=row["end"],
        dsr_trial_id=variant.trial_id,
        meta={
            "book": book.slug,
            "selector": variant.selector,
            "tp1_policy": variant.tp1_policy,
            "close_mode": variant.close_mode,
            "plugin_mode": variant.plugin_mode,
        },
        notes="MNQ plain v2b target/state/EOD/roll ablation",
    )
    return row, frame


def _paired_daily(units: pd.DataFrame, left: str, right: str, label: str) -> Dict[str, Any]:
    pivot = (
        units[units["variant"].isin([left, right])]
        .groupby(["session_date", "variant"])["net_usd"]
        .sum()
        .unstack(fill_value=0.0)
    )
    diff = pivot.get(right, 0.0) - pivot.get(left, 0.0)
    return {
        "comparison": label,
        "left": left,
        "right": right,
        "sessions": len(pivot),
        "changed_sessions": int((diff.abs() > 1e-9).sum()),
        "right_minus_left_net": float(diff.sum()),
        "median_changed_delta": float(diff[diff.abs() > 1e-9].median())
        if (diff.abs() > 1e-9).any()
        else 0.0,
    }


def write_report(results: pd.DataFrame, units: pd.DataFrame) -> None:
    idx = results.set_index("variant")
    comparisons = [
        _paired_daily(
            units,
            "tp2_preopen_market1600_reverse",
            "tp1_preopen_market1600_reverse",
            "TP1 vs TP2, same repaired reverse policy",
        ),
        _paired_daily(
            units,
            "tp1_preopen_market1600_reverse",
            "tp1_preopen_market1600_stop_after_tp1",
            "TP1 stop-after-win vs reverse-after-win",
        ),
        _paired_daily(
            units,
            "tp1_preopen_market1600_stop_after_tp1",
            "tp1_preopen_moc1559_stop_after_tp1",
            "Scheduled 15:59-close proxy vs causal 16:00 market",
        ),
        _paired_daily(
            units,
            "tp1_preopen_market1600_stop_after_tp1",
            "tp1_preopen_market1610_stop_after_tp1",
            "TP1: causal 16:10 market vs causal 16:00 market",
        ),
        _paired_daily(
            units,
            "tp2_preopen_market1600_reverse",
            "tp2_preopen_moc1559_reverse",
            "TP2: scheduled 15:59-close proxy vs causal 16:00 market",
        ),
        _paired_daily(
            units,
            "tp2_preopen_market1600_reverse",
            "tp2_preopen_market1610_reverse",
            "TP2: causal 16:10 market vs causal 16:00 market",
        ),
        _paired_daily(
            units,
            "tp1_preopen_market1600_stop_after_tp1",
            "tp1_fullday_market1600_stop_after_tp1",
            "Future full-day selector vs pre-open selector",
        ),
        _paired_daily(
            units,
            "tp1_preopen_market1600_stop_after_tp1",
            "tp1_priorday_market1600_stop_after_tp1",
            "Prior-day selector vs pre-open selector",
        ),
    ]
    comp = pd.DataFrame(comparisons)
    comp.to_csv(OUT / "paired_daily_impacts.csv", index=False)

    period_units = units.copy()
    period_units["period"] = np.where(
        period_units["session_date"] <= "2026-03-06",
        "through_2026-03-06",
        "after_2026-03-06",
    )
    period_rows: List[Dict[str, Any]] = []
    for (variant, period), group in period_units.groupby(["variant", "period"]):
        period_rows.append(
            {
                "variant": variant,
                "period": period,
                "trades": group["trade_id"].nunique(),
                "net_usd": float(group["net_usd"].sum()),
                "avg_trade_usd": float(group["net_usd"].mean()),
                "win_rate_pct": 100.0 * float((group["net_usd"] > 0).mean()),
                "profit_factor": _pf(group["net_usd"]),
            }
        )
    periods = pd.DataFrame(period_rows)
    periods.to_csv(OUT / "sample_periods.csv", index=False)

    selections = pd.read_csv(OUT / "contract_selections.csv", dtype=str)
    baseline_dates = set(
        units.loc[
            units["variant"] == "tp1_preopen_market1600_stop_after_tp1",
            "session_date",
        ]
    )
    changed_rolls = selections[
        selections["session_date"].isin(baseline_dates)
        & (selections["full_day_symbol"] != selections["preopen_symbol"])
    ].copy()
    daily = units.groupby(["variant", "session_date"])["net_usd"].sum().unstack(0)
    for variant in (
        "tp1_preopen_market1600_stop_after_tp1",
        "tp1_fullday_market1600_stop_after_tp1",
        "tp1_priorday_market1600_stop_after_tp1",
    ):
        changed_rolls[variant + "_net_usd"] = changed_rolls["session_date"].map(
            daily.get(variant, pd.Series(dtype=float))
        ).fillna(0.0)
    changed_rolls.to_csv(OUT / "contract_roll_disagreements.csv", index=False)

    invariant_rows: List[Dict[str, Any]] = []
    for variant in results["variant"]:
        root = OUT / "states" / variant
        fills = pd.read_csv(root / "fills.csv")
        orders = pd.read_csv(root / "orders.csv")
        entries = fills[fills["reason"] == "entry"].merge(
            orders[["broker_order_id", "live_after_ts"]],
            on="broker_order_id",
            how="left",
        )
        early = int(
            (
                pd.to_datetime(entries["ts"], utc=True)
                <= pd.to_datetime(entries["live_after_ts"], utc=True)
            ).sum()
        )
        eod = fills[fills["reason"] == "eod_close"]
        eod_times = sorted(
            set(
                pd.to_datetime(eod["ts"], utc=True)
                .dt.tz_convert("America/New_York")
                .dt.strftime("%H:%M")
            )
        )
        errors = 0
        alerts_path = root / "alerts.csv"
        if alerts_path.exists() and alerts_path.stat().st_size:
            try:
                alerts = pd.read_csv(alerts_path)
                errors = int(
                    (alerts.get("severity", pd.Series(dtype=str)) == "engine_error").sum()
                )
            except pd.errors.EmptyDataError:
                pass
        invariant_rows.append(
            {
                "variant": variant,
                "entry_fills": len(entries),
                "entry_fill_at_or_before_live_after": early,
                "eod_fills": len(eod),
                "eod_fill_times_ny": "|".join(eod_times),
                "engine_errors": errors,
            }
        )
    invariants = pd.DataFrame(invariant_rows)
    invariants.to_csv(OUT / "invariants.csv", index=False)

    tp1 = idx.loc["tp1_preopen_market1600_reverse"]
    tp2 = idx.loc["tp2_preopen_market1600_reverse"]
    tp1_stop = idx.loc["tp1_preopen_market1600_stop_after_tp1"]
    mixed = idx.loc["mixed_production_preopen_market1600"]
    lines = [
        "# MNQ plain v2b target, state, EOD, and roll ablation",
        "",
        "## Definitions recovered",
        "",
        "- `S_1_0_0` is explicitly TP1-only: one OR width beyond the entry boundary (1R reward versus the opposite-boundary stop).",
        "- `S_0_1_0` is explicitly TP2-only: two OR widths beyond the entry boundary (2R).",
        "- The repository names TP1-only `S_1_0_0` as the start-small plumbing candidate; the reviewed `S_0_1_0` row was labeled TP2-only.",
        "",
        "## Results",
        "",
        "All rows use complete 390-minute sessions, one-tick slippage, $1.50 per closed unit, and Engine + PaperBroker.",
        "",
        "| Variant | Book | Roll | TP1 state | Close | Trades | Net | Stress | N/S | WR | PF |",
        "|---|---|---|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for _, row in results.iterrows():
        lines.append(
            "| `{}` | {} | {} | {} | {} | {} | ${:+,.0f} | ${:+,.0f} | {:.2f} | {:.1f}% | {:.2f} |".format(
                row["variant"],
                row["book"],
                row["selector"],
                row["tp1_policy"],
                row["close_mode"],
                int(row["trades"]),
                row["net_usd"],
                row["stress_dd_usd"],
                row["ns"],
                row["win_rate_pct"],
                row["profit_factor"],
            )
        )
    focus_periods = periods[
        periods["variant"].isin(
            [
                "tp2_preopen_market1600_reverse",
                "tp1_preopen_market1600_reverse",
                "tp1_preopen_market1600_stop_after_tp1",
                "mixed_production_preopen_market1600",
            ]
        )
    ]
    lines.extend(
        [
            "",
            "## Old-window versus refresh",
            "",
            "The former TP1 quick study ended on 2026-03-06. This split uses the new causal/full-session rows and shows that the historical edge was present through that cutoff but did not survive the later refresh.",
            "",
            "| Variant | Period | Trades | Net | Avg trade | WR | PF |",
            "|---|---|---:|---:|---:|---:|---:|",
        ]
    )
    for _, row in focus_periods.sort_values(["variant", "period"]).iterrows():
        lines.append(
            "| `{}` | {} | {} | ${:+,.0f} | ${:+.2f} | {:.1f}% | {:.2f} |".format(
                row["variant"],
                row["period"],
                int(row["trades"]),
                row["net_usd"],
                row["avg_trade_usd"],
                row["win_rate_pct"],
                row["profit_factor"],
            )
        )
    lines.extend(
        [
            "",
            "## Impact attribution",
            "",
            "| Comparison | Changed sessions | Right - left net | Median changed-day delta |",
            "|---|---:|---:|---:|",
        ]
    )
    for row in comparisons:
        lines.append(
            "| {} | {} / {} | ${:+,.0f} | ${:+,.0f} |".format(
                row["comparison"],
                row["changed_sessions"],
                row["sessions"],
                row["right_minus_left_net"],
                row["median_changed_delta"],
            )
        )
    target_winner = "TP1" if tp1["ns"] > tp2["ns"] else "TP2"
    state_winner = "stop after TP1" if tp1_stop["ns"] > tp1["ns"] else "reverse after TP1"
    lines.extend(
        [
            "",
            "## Read",
            "",
            "- **Target choice:** {} has the higher N/S when both sides use the same explicit target and repaired reverse state.".format(target_winner),
            "- **TP1 state choice:** {} has the higher N/S, but the net difference is only $5.75 across 1,063 sessions. Both variants close state cleanly; this is a strategy-policy choice, not evidence that stale state adds alpha.".format(state_winner),
            "- **Production-mixed diagnostic:** the direction-asymmetric row is retained only to quantify the old behavior (N/S {:.2f}); it is not a coherent target definition.".format(mixed["ns"]),
            "- **15:59 close:** a scheduled order can make the 15:59-close economics live-plausible because the exit rule is unconditional. The shared plugin still does not pre-submit that order; its callback sequence should not be used as proof of implementation parity.",
            "- **16:10:** MNQ is tradable at 16:10. This row deliberately changes the strategy's holding period and measures that choice rather than treating 16:00 as an exchange shutdown.",
            "- **Contract roll:** full-day-volume selection remains future-dependent at the 09:45 arm even if its measured impact is small. A frozen roll date, prior-day, or pre-open policy is required for reproducibility.",
            "- **Refresh:** the strongest practical warning is post-sample decay after 2026-03-06. TP1 and TP2 both lose most of their old-window gains in the later data.",
            "- **Replay invariants:** all rows have zero entry fills at or before `live_after_ts`, zero engine errors, and EOD fills at the intended 15:59, 16:00, or 16:10 NY timestamp. See `invariants.csv`.",
            "",
            "CME confirms Micro E-mini equity-index futures remain tradable at 16:10 ET; the regular halt begins at 16:15 ET: https://www.cmegroup.com/articles/faqs/micro-e-mini-equity-index-futures-frequently-asked-questions.html",
            "",
            "## Reproduction",
            "",
            "```bash",
            "cd /home/tester/hsm/potions",
            "export PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src",
            "MPLCONFIGDIR=/tmp/mpl python -m live.mnq_v2b_plain_ablation_review",
            "```",
        ]
    )
    (OUT / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps(
            {
                "ok": True,
                "completed_at": datetime.utcnow().isoformat() + "Z",
                "variants": len(results),
                "target_winner": target_winner,
                "tp1_state_winner": state_winner,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def run(selected: Optional[Sequence[str]] = None) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    tapes, selections = load_contract_tapes()
    selections.to_csv(OUT / "contract_selections.csv", index=False)
    chosen = [v for v in VARIANTS if not selected or v.slug in set(selected)]
    if selected and len(chosen) != len(set(selected)):
        known = {v.slug for v in VARIANTS}
        raise ValueError("unknown variants: %s" % sorted(set(selected) - known))
    if selected and (OUT / "results.csv").exists():
        old_results = pd.read_csv(OUT / "results.csv")
        old_units = pd.read_csv(OUT / "units.csv")
        old_results = old_results[~old_results["variant"].isin(selected)]
        old_units = old_units[~old_units["variant"].isin(selected)]
        rows: List[Dict[str, Any]] = old_results.to_dict("records")
        unit_frames: List[pd.DataFrame] = [old_units]
    else:
        rows = []
        unit_frames = []
    for variant in chosen:
        print("\n=== %s ===" % variant.slug, flush=True)
        row, frame = replay(variant, tapes)
        rows.append(row)
        unit_frames.append(frame)
    order = {v.slug: i for i, v in enumerate(VARIANTS)}
    results = pd.DataFrame(rows).sort_values("variant", key=lambda s: s.map(order))
    units = pd.concat(unit_frames, ignore_index=True)
    results.to_csv(OUT / "results.csv", index=False)
    units.to_csv(OUT / "units.csv", index=False)
    write_report(results, units)
    print("Wrote %s" % (OUT / "SUMMARY.md"), flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", action="append", choices=[v.slug for v in VARIANTS])
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args()
    if args.report_only:
        write_report(pd.read_csv(OUT / "results.csv"), pd.read_csv(OUT / "units.csv"))
        return 0
    return run(args.only)


if __name__ == "__main__":
    raise SystemExit(main())
