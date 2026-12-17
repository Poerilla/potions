"""Independent viability review for MNQ plain v2b S_0_1_0.

This is an audit harness, not a production strategy.  It isolates two known
implementation assumptions without changing the shared ``v2b_scaleout``
plugin:

* retain sizing for both members of the initial OCO entry pair;
* optionally submit a market order after the 15:58 bar for the 15:59 open,
  instead of creating a same-bar market-close order after seeing 15:59.

It also compares the legacy full-day-volume front contract with causal
prior-completed-day and pre-open-volume selectors.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Type

import numpy as np
import pandas as pd

from .bars import rth_bars
from .engine import Engine
from .models import Bar, OrderIntent, StrategyInstance, as_row
from .replay_realism import hardened_replay_engine_kwargs
from .run_ledger import log_run
from .store import FlatFileStore
from .strategies.v2b_scaleout import V2BScaleoutStrategy
from .v2b_sizing_sweep import V2BSizingScenario
from .v2b_strategy_cross_market_replay import MARKETS, _regime_dates
from .v2b_strategy_replay import AuditBar, Unit, fast_intraday_audit, units_from_v2b_fills

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "mnq_v2b_plain_s010_viability_review"
RAW = REPO / "mnq" / "raw" / "mnq_1m_20210304_20261114.csv"
TRIAL_ID = "TRL-MNQ-V2B-S010-20261216190224"
POINT_VALUE = 2.0
TICK = 0.25
BASE_FEE = 1.50

S010 = V2BSizingScenario(
    slug="S_0_1_0",
    label="TP2 only",
    entry_qty=1,
    tp1_qty=0,
    tp2_qty=1,
    notes="One MNQ contract; full exit at 2R or initial stop/EOD.",
)


class ReviewFixedV2B(V2BScaleoutStrategy):
    """Review-only correction for shared-trade OCO sizing persistence."""

    def _entry_orders(
        self,
        ts: str,
        state: Dict[str, Any],
        directions: Sequence[str],
        *,
        price: Optional[float] = None,
    ) -> List[OrderIntent]:
        orders = super()._entry_orders(ts, state, directions, price=price)
        by_trade: Dict[str, List[OrderIntent]] = {}
        for order in orders:
            by_trade.setdefault(order.trade_id, []).append(order)
        for trade_id, trade_orders in by_trade.items():
            trade = state.get("trades", {}).get(trade_id)
            if not isinstance(trade, dict):
                continue
            saved: Dict[str, Dict[str, int]] = {}
            for order in trade_orders:
                direction = "Long" if order.side == "buy" else "Short"
                sizing = self._sizing_for_entry(ts, direction)
                if sizing is None:
                    continue
                saved[direction] = {
                    "entry_qty": int(sizing["entry_qty"]),
                    "tp1_qty": int(sizing["tp1_qty"]),
                    "tp2_qty": int(sizing["tp2_qty"]),
                }
            trade["sizing_by_direction"] = saved
        return orders

    def _close_all(
        self,
        context,
        ts: str,
        reason: str,
        order_type: str = "market",
    ) -> OrderIntent:
        if bool(self.config.get("review_causal_eod_next_open")):
            order_type = "market"
        return super()._close_all(context, ts, reason, order_type=order_type)


@dataclass(frozen=True)
class Variant:
    slug: str
    selector: str
    sizing_fix: bool
    causal_eod: bool
    slippage_ticks: float
    fee_per_unit: float = BASE_FEE
    min_rth_minutes: int = 15


VARIANTS = (
    Variant("legacy_bug_full_day_moc_1t", "full_day", False, False, 1.0),
    Variant("fixed_full_day_moc_1t", "full_day", True, False, 1.0),
    Variant("fixed_prior_day_moc_1t", "prior_day", True, False, 1.0),
    Variant("fixed_preopen_next_minute_1t", "preopen", True, True, 1.0),
    Variant("fixed_preopen_next_minute_2t", "preopen", True, True, 2.0),
    Variant("fixed_preopen_next_minute_4t", "preopen", True, True, 4.0),
    Variant("fixed_preopen_next_minute_1t_fee4", "preopen", True, True, 1.0, 4.0),
    Variant(
        "fixed_preopen_full_sessions_next_minute_1t",
        "preopen",
        True,
        True,
        1.0,
        BASE_FEE,
        390,
    ),
)


def _front_maps(df: pd.DataFrame) -> Dict[str, Dict[date, str]]:
    daily_volume = df.groupby(["session_date", "symbol"], sort=True)["volume"].sum()
    full_day = (
        daily_volume.groupby(level="session_date").idxmax().map(lambda x: x[1]).to_dict()
    )

    dates = sorted(full_day)
    prior_day = {dates[i]: full_day[dates[i - 1]] for i in range(1, len(dates))}

    clock = df["ts_event"].dt.time
    session_key = pd.Series(pd.NaT, index=df.index, dtype="object")
    evening = clock >= time(18, 0)
    overnight = clock < time(9, 30)
    session_key.loc[evening] = df.loc[evening, "session_date"].map(
        lambda d: d + timedelta(days=1)
    )
    session_key.loc[overnight] = df.loc[overnight, "session_date"]
    pre = df.loc[session_key.notna(), ["symbol", "volume"]].copy()
    pre["trade_date"] = session_key.loc[session_key.notna()].values
    pre_volume = pre.groupby(["trade_date", "symbol"], sort=True)["volume"].sum()
    preopen = (
        pre_volume.groupby(level="trade_date").idxmax().map(lambda x: x[1]).to_dict()
    )
    return {"full_day": full_day, "prior_day": prior_day, "preopen": preopen}


def load_contract_tapes() -> Tuple[Dict[str, Dict[date, pd.DataFrame]], pd.DataFrame]:
    print("Loading MNQ all-contract 1m CSV...", flush=True)
    df = pd.read_csv(RAW, parse_dates=["ts_event"])
    df = df[~df["symbol"].astype(str).str.contains("-", na=False)].copy()
    df = df[df["symbol"].astype(str).str.upper().str.startswith("MNQ")].copy()
    if df["ts_event"].dt.tz is None:
        df["ts_event"] = df["ts_event"].dt.tz_localize("UTC")
    df["ts_event"] = df["ts_event"].dt.tz_convert("America/New_York")
    df["session_date"] = df["ts_event"].dt.date
    maps = _front_maps(df)

    all_dates = sorted(set().union(*(set(m) for m in maps.values())))
    selection_rows = []
    for d in all_dates:
        selection_rows.append(
            {
                "session_date": d.isoformat(),
                "full_day_symbol": maps["full_day"].get(d, ""),
                "prior_day_symbol": maps["prior_day"].get(d, ""),
                "preopen_symbol": maps["preopen"].get(d, ""),
            }
        )
    selections = pd.DataFrame(selection_rows)

    tapes: Dict[str, Dict[date, pd.DataFrame]] = {}
    for name, mapping in maps.items():
        selected = df[df["symbol"] == df["session_date"].map(mapping)].copy()
        selected = selected.set_index("ts_event").sort_index()
        tapes[name] = {
            d: g.drop(columns=["session_date"], errors="ignore")
            for d, g in selected.groupby(selected.index.date)
        }
        print("  %s: %d selected NY dates" % (name, len(tapes[name])), flush=True)
    return tapes, selections


def _rth_observed_count(frame: Optional[pd.DataFrame], session: date) -> int:
    if frame is None or frame.empty:
        return 0
    mask = frame.index.map(
        lambda ts: ts.date() == session and time(9, 30) <= ts.time() < time(16, 0)
    )
    return int(frame.loc[mask].index.nunique())


def _eligible_sessions(
    gby: Dict[date, pd.DataFrame], min_rth_minutes: int = 15
) -> List[date]:
    cfg = MARKETS["mnq"]
    candidates = _regime_dates(cfg, gby, start=max(cfg.start or date.min, date(2021, 3, 4)))
    return [
        d
        for d in candidates
        if _rth_observed_count(gby.get(d), d) >= int(min_rth_minutes)
    ]


def _make_engine(
    state_root: Path,
    instance: StrategyInstance,
    *,
    sizing_fix: bool,
    slippage_ticks: float,
) -> Engine:
    store = FlatFileStore(state_root, defer_table_writes=True)
    store.ensure()
    store.write_table("strategy_instances", [as_row(instance)])
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        **hardened_replay_engine_kwargs(slippage_ticks=slippage_ticks),
    )
    if sizing_fix:
        engine.manager.registry._types["v2b_scaleout"] = ReviewFixedV2B
        engine.manager.reload()
    return engine


def _unit_frame(units: Sequence[Unit], fee: float) -> pd.DataFrame:
    rows = []
    for u in units:
        rows.append(
            {
                "trade_id": u.trade_id,
                "direction": u.direction,
                "entry_ts": u.entry_ts,
                "exit_ts": u.exit_ts,
                "exit_reason": u.exit_reason,
                "gross_usd": u.points * POINT_VALUE,
                "net_usd": u.points * POINT_VALUE - fee,
            }
        )
    return pd.DataFrame(rows)


def _pf(values: Iterable[float]) -> float:
    arr = np.asarray(list(values), dtype=float)
    wins = float(arr[arr > 0].sum())
    losses = abs(float(arr[arr < 0].sum()))
    return wins / losses if losses > 1e-9 else (math.inf if wins > 0 else 0.0)


def _breakdowns(slug: str, units: Sequence[Unit], fee: float) -> Tuple[pd.DataFrame, pd.DataFrame]:
    frame = _unit_frame(units, fee)
    if frame.empty:
        return pd.DataFrame(), pd.DataFrame()
    frame["exit_year"] = pd.to_datetime(frame["exit_ts"], utc=True).dt.tz_convert(
        "America/New_York"
    ).dt.year
    yearly_rows = []
    for year, group in frame.groupby("exit_year"):
        yearly_rows.append(
            {
                "variant": slug,
                "year": int(year),
                "units": len(group),
                "trades": group["trade_id"].nunique(),
                "net_usd": float(group["net_usd"].sum()),
                "win_rate_pct": 100.0 * float((group["net_usd"] > 0).mean()),
                "profit_factor": _pf(group["net_usd"]),
            }
        )
    side_rows = []
    for direction, group in frame.groupby("direction"):
        side_rows.append(
            {
                "variant": slug,
                "direction": direction,
                "units": len(group),
                "trades": group["trade_id"].nunique(),
                "net_usd": float(group["net_usd"].sum()),
                "avg_net_usd": float(group["net_usd"].mean()),
                "win_rate_pct": 100.0 * float((group["net_usd"] > 0).mean()),
                "profit_factor": _pf(group["net_usd"]),
            }
        )
    return pd.DataFrame(yearly_rows), pd.DataFrame(side_rows)


def _invariants(state_root: Path, slug: str, sizing_fix: bool, causal_eod: bool) -> Dict[str, Any]:
    fills = pd.read_csv(state_root / "fills.csv")
    orders = pd.read_csv(state_root / "orders.csv")
    entry_fills = fills[fills["reason"] == "entry"].copy()
    entry_orders = orders[(orders["bracket_role"] == "entry") & (orders["status"] == "filled")].copy()
    joined = entry_fills.merge(
        entry_orders[["broker_order_id", "live_after_ts"]], on="broker_order_id", how="left"
    )
    fill_ts = pd.to_datetime(joined["ts"], utc=True)
    live_ts = pd.to_datetime(joined["live_after_ts"], utc=True)
    early_entries = int((fill_ts <= live_ts).fillna(True).sum())

    entry_direction = entry_fills.assign(
        direction=np.where(entry_fills["side"].str.lower() == "buy", "Long", "Short")
    )[["trade_id", "direction"]]
    target_orders = orders[orders["bracket_role"].isin(["tp1", "tp2"])][
        ["trade_id", "bracket_role"]
    ].drop_duplicates()
    target_map = entry_direction.merge(target_orders, on="trade_id", how="left")
    bad_target = target_map.groupby(["trade_id", "direction"])["bracket_role"].apply(
        lambda s: set(s.dropna()) != {"tp2"}
    )

    violations_path = state_root / "causality_violations.csv"
    violations = max(0, sum(1 for _ in violations_path.open(encoding="utf-8")) - 1)
    errors = 0
    alerts_path = state_root / "alerts.csv"
    if alerts_path.exists() and alerts_path.stat().st_size:
        alerts = pd.read_csv(alerts_path)
        errors = int((alerts.get("severity", pd.Series(dtype=str)) == "engine_error").sum())

    eod_orders = orders[orders["bracket_role"] == "eod_close"]
    wrong_eod_type = int(
        ((eod_orders["order_type"] != ("market" if causal_eod else "market_close"))).sum()
    )
    return {
        "variant": slug,
        "sizing_fix": sizing_fix,
        "causal_eod": causal_eod,
        "entry_fills": len(entry_fills),
        "early_or_same_bar_entry_fills": early_entries,
        "tp2_only_target_mismatches": int(bad_target.sum()),
        "long_target_mismatches": int(bad_target[bad_target.index.get_level_values(1) == "Long"].sum()),
        "short_target_mismatches": int(bad_target[bad_target.index.get_level_values(1) == "Short"].sum()),
        "causality_guard_violations": violations,
        "engine_errors": errors,
        "eod_orders": len(eod_orders),
        "wrong_eod_order_type": wrong_eod_type,
    }


def replay_variant(variant: Variant, gby: Dict[date, pd.DataFrame]) -> Tuple[Dict[str, Any], pd.DataFrame, pd.DataFrame, Dict[str, Any]]:
    state_root = OUT / "states" / variant.slug
    if state_root.exists():
        shutil.rmtree(state_root)
    sessions = _eligible_sessions(gby, variant.min_rth_minutes)
    config = S010.to_config("mnq", [d.isoformat() for d in sessions], sessions[0])
    config.update({"suppress_alerts": True})
    if variant.causal_eod:
        config.update({"eod_cutoff": "15:58", "review_causal_eod_next_open": True})
    instance = StrategyInstance(
        strategy_id=variant.slug,
        strategy_type="v2b_scaleout",
        version="v1-review",
        instrument="MNQ",
        broker_instrument="MNQ",
        account_mode="paper",
        enabled=True,
        timeframes="1m",
        max_contracts=1,
        max_open_orders=16,
        config_json=json.dumps(config, sort_keys=True),
    )
    engine = _make_engine(
        state_root,
        instance,
        sizing_fix=variant.sizing_fix,
        slippage_ticks=variant.slippage_ticks,
    )
    audit_bars: List[AuditBar] = []
    for idx, session in enumerate(sessions, start=1):
        day = rth_bars(gby.get(session), session, dense=True)
        if day.empty:
            continue
        for ts, row in day.iterrows():
            ts_s = pd.Timestamp(ts).isoformat()
            bar = Bar(
                instrument="MNQ",
                timeframe="1m",
                ts=ts_s,
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row.get("volume", 0.0)),
                complete=True,
                source=str(RAW),
            )
            engine.process_bar(bar)
            audit_bars.append(AuditBar(ts_s, bar.open, bar.high, bar.low, bar.close))
        if idx % 250 == 0:
            print("  %s: %d/%d sessions" % (variant.slug, idx, len(sessions)), flush=True)
    engine.store.flush_tables()
    units = units_from_v2b_fills(state_root / "fills.csv", variant.slug)
    audit = fast_intraday_audit(
        strategy_id=variant.slug,
        state_root=state_root,
        bars=audit_bars,
        units=units,
        instrument="MNQ",
        fee_per_unit=variant.fee_per_unit,
    )
    stress = float(audit["intrabar_stress_dd_usd"])
    net = float(audit["net_usd"])
    row: Dict[str, Any] = {
        "variant": variant.slug,
        "selector": variant.selector,
        "sizing_fix": variant.sizing_fix,
        "eod_mode": "next_minute_market" if variant.causal_eod else "same_bar_market_close",
        "slippage_ticks": variant.slippage_ticks,
        "fee_per_unit": variant.fee_per_unit,
        "start": sessions[0].isoformat(),
        "end": sessions[-1].isoformat(),
        "eligible_sessions": len(sessions),
        "min_rth_minutes": variant.min_rth_minutes,
        "units": len(units),
        "trades": len({u.trade_id for u in units}),
        "net_usd": net,
        "closed_dd_usd": float(audit["closed_dd_usd"]),
        "stress_dd_usd": stress,
        "ns": net / abs(stress) if stress else 0.0,
        "win_rate_pct": float(audit["win_rate"]),
        "profit_factor": float(audit["profit_factor"]),
        "max_open_units": int(audit["max_open_units"]),
        "state_root": str(state_root.relative_to(REPO)),
    }
    yearly, sides = _breakdowns(variant.slug, units, variant.fee_per_unit)
    invariants = _invariants(state_root, variant.slug, variant.sizing_fix, variant.causal_eod)
    return row, yearly, sides, invariants


def _write_data_quality(
    tapes: Dict[str, Dict[date, pd.DataFrame]], selections: pd.DataFrame
) -> pd.DataFrame:
    rows = []
    eligible_union = sorted(set().union(*(_eligible_sessions(g) for g in tapes.values())))
    lookup = selections.set_index("session_date")
    for session in eligible_union:
        key = session.isoformat()
        rows.append(
            {
                "session_date": key,
                "full_day_symbol": lookup.at[key, "full_day_symbol"] if key in lookup.index else "",
                "prior_day_symbol": lookup.at[key, "prior_day_symbol"] if key in lookup.index else "",
                "preopen_symbol": lookup.at[key, "preopen_symbol"] if key in lookup.index else "",
                "full_day_rth_minutes": _rth_observed_count(tapes["full_day"].get(session), session),
                "prior_day_rth_minutes": _rth_observed_count(tapes["prior_day"].get(session), session),
                "preopen_rth_minutes": _rth_observed_count(tapes["preopen"].get(session), session),
            }
        )
    out = pd.DataFrame(rows)
    out.to_csv(OUT / "data_quality_by_session.csv", index=False)
    selections.to_csv(OUT / "contract_selections.csv", index=False)
    return out


def _write_summary(
    results: pd.DataFrame,
    yearly: pd.DataFrame,
    sides: pd.DataFrame,
    invariants: pd.DataFrame,
    quality: pd.DataFrame,
) -> str:
    primary_slug = "fixed_preopen_next_minute_1t"
    primary = results.set_index("variant").loc[primary_slug]
    y = yearly[yearly["variant"] == primary_slug]
    s = sides[sides["variant"] == primary_slug]
    profitable_years = int((y["net_usd"] > 0).sum())
    side_positive = bool(len(s) == 2 and (s["net_usd"] > 0).all())
    stress_rows = results.set_index("variant")
    friction_positive = bool(
        stress_rows.loc["fixed_preopen_next_minute_2t", "net_usd"] > 0
        and stress_rows.loc["fixed_preopen_next_minute_4t", "net_usd"] > 0
        and stress_rows.loc["fixed_preopen_next_minute_1t_fee4", "net_usd"] > 0
    )
    intended_pass = bool(
        primary["net_usd"] > 0
        and primary["profit_factor"] > 1.0
        and primary["ns"] >= 2.0
        and profitable_years >= 4
        and side_positive
        and friction_positive
    )

    full_pre_diff = int(
        (quality["full_day_symbol"] != quality["preopen_symbol"]).sum()
    )
    rth_minutes = pd.to_numeric(quality["preopen_rth_minutes"], errors="coerce")
    incomplete_days = int((rth_minutes < 390).sum())
    early_close_days = int((rth_minutes == 210).sum())
    legacy_inv = invariants.set_index("variant").loc["legacy_bug_full_day_moc_1t"]
    verdict = (
        "PAPER CANDIDATE AFTER IMPLEMENTATION REPAIR"
        if intended_pass
        else "NOT YET VIABLE FOR PAPER EXECUTION"
    )

    lines = [
        "# MNQ plain v2b S_0_1_0 viability review",
        "",
        "## Decision",
        "",
        "- **Current shared implementation: FAIL.** The initial OCO pair shares one trade id and the second direction overwrites the first direction's sizing. The published TP2-only row therefore executes long fills as legacy TP1-only and short fills as TP2-only.",
        "- **Intended repaired strategy: %s.**" % verdict,
        "- This is a review harness only. The production plugin was not changed.",
        "",
        "## Primary causal specification",
        "",
        "- Prior-completed daily MA50 > MA150, shifted one session.",
        "- 09:30-09:44 NY opening range; OCO buy-stop at OR high + 1 tick and sell-stop at OR low - 1 tick.",
        "- One MNQ contract; initial stop at the opposite OR edge; full target at 2R; one opposite-direction reverse may arm only after the first leg exits.",
        "- Contract chosen from volume known by 09:30 NY, not full-session future volume.",
        "- EOD market order is created after the 15:58 completed bar and fills no earlier than the 15:59 open.",
        "- Synthetic spread + adverse stop slippage; $1.50 round-turn-equivalent fee per completed unit.",
        "",
        "## Variant results",
        "",
        "| Variant | Selector | EOD | Slip | Fee | Trades | Net | Stress DD | N/S | WR | PF |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in results.iterrows():
        lines.append(
            "| `{}` | {} | {} | {:.1f} | ${:.2f} | {} | ${:+,.0f} | ${:+,.0f} | {:.2f} | {:.1f}% | {:.2f} |".format(
                r["variant"],
                r["selector"],
                r["eod_mode"],
                r["slippage_ticks"],
                r["fee_per_unit"],
                int(r["trades"]),
                r["net_usd"],
                r["stress_dd_usd"],
                r["ns"],
                r["win_rate_pct"],
                r["profit_factor"],
            )
        )
    lines.extend(
        [
            "",
            "## Implementation findings",
            "",
            "1. **OCO sizing overwrite (critical):** %d legacy trades have a non-TP2 target; %d are long-side mismatches. This invalidates the prior S_0_1_0 baseline as a TP2-only result."
            % (legacy_inv["tp2_only_target_mismatches"], legacy_inv["long_target_mismatches"]),
            "2. **Full-position TP1 state bug (high):** if TP1 flattens the entire position, the TP1 handler does not close the trade, increment the completed leg count, or arm the permitted reverse. This compounds the OCO overwrite on long fills and also affects genuine TP1-only books.",
            "3. **EOD callback parity (medium):** the shared plugin creates a market-close order only after receiving the completed 15:59 bar, then Engine fills it at that same close. Because flattening is unconditional, a live adapter could reproduce the economics with a pre-scheduled order; the callback itself does not prove that implementation. Follow-up ablation found only a $145 TP2 net difference between a scheduled 15:59-close proxy and a causal 16:00 market fill.",
            "4. **Future-dependent contract selection (medium, small measured impact):** the legacy CSV loader chooses the current day's contract using full-day volume. Full-day and causal pre-open choices disagree on %d eligible sessions; the follow-up complete-session TP1 ablation changed aggregate net by only -$1, so this did not create the historical edge."
            % full_pre_diff,
            "5. **Early-close calendar mismatch (high):** %d sessions have fewer than 390 observed RTH minutes, including %d exact 210-minute holiday sessions. The dense-bar helper forward-fills them to 15:59, allowing a synthetic post-close EOD fill. The full-session-only row removes all incomplete sessions; production needs an exchange calendar and true session close."
            % (incomplete_days, early_close_days),
            "6. **OHLC execution limits (medium):** 1m bars cannot prove intraminute ordering or queue position. Stop-first adverse-path logic is conservative, but partial fills, exchange rejects, outages, and real bid/ask depth remain unmodeled.",
            "",
            "Follow-up target/state/EOD/roll ablation: `live/state/mnq_v2b_plain_ablation_review/SUMMARY.md`. Explicit TP2 N/S 0.38 versus explicit TP1 0.30 on identical causal 16:00 execution; TP1 stop-after-win N/S 0.34. The old-window gains were real through 2026-03-06, but later data lost $6.4k-$8.9k across all tested policies.",
            "",
            "## Stability",
            "",
            "Primary profitable calendar years: **%d/%d**. Both sides positive: **%s**. All friction rows positive: **%s**."
            % (profitable_years, len(y), side_positive, friction_positive),
            "",
            "### By year",
            "",
            "| Year | Trades | Net | WR | PF |",
            "|---:|---:|---:|---:|---:|",
        ]
    )
    for _, r in y.iterrows():
        lines.append(
            "| {} | {} | ${:+,.0f} | {:.1f}% | {:.2f} |".format(
                int(r["year"]),
                int(r["trades"]),
                r["net_usd"],
                r["win_rate_pct"],
                r["profit_factor"],
            )
        )
    lines.extend(["", "### By side", "", "| Side | Trades | Net | Avg/unit | WR | PF |", "|---|---:|---:|---:|---:|---:|"])
    for _, r in s.iterrows():
        lines.append(
            "| {} | {} | ${:+,.0f} | ${:+.2f} | {:.1f}% | {:.2f} |".format(
                r["direction"],
                int(r["trades"]),
                r["net_usd"],
                r["avg_net_usd"],
                r["win_rate_pct"],
                r["profit_factor"],
            )
        )
    lines.extend(
        [
            "",
            "## Complexity and automatability",
            "",
            "The trading rule is comparatively simple: one prior-day trend bit, one 15-minute range, a two-order OCO entry, one stop/target bracket, an optional one-time reverse, and a scheduled flatten. It is materially easier to automate and reconcile than the ST+PMC or dynamic-size overlays.",
            "",
            "It is **not deployable from this repository today**: there is no Interactive Brokers adapter, and the shared plugin must first fix OCO sizing persistence and EOD timing. A paper demo should additionally prove broker-native OCA cancellation, bracket attachment after fills, restart reconciliation, contract-roll choice, duplicate-fill idempotence, and timer-driven flattening.",
            "",
            "## Promotion gate",
            "",
            "1. Repair `v2b_scaleout` with unit tests covering asymmetric OCO sizes on both first-fill directions and full-position TP exits.",
            "2. Replace full-day-volume front selection with a frozen causal roll policy shared by replay and live routing.",
            "3. Implement a timer/pre-submitted broker exit rather than same-bar market-close replay semantics.",
            "4. Rerun this exact harness and then complete at least 20 paper campaigns with zero order-state mismatches before considering capital.",
            "",
            "## Reproduction",
            "",
            "```bash",
            "cd /home/tester/hsm/potions",
            "export PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src",
            "python -m live.mnq_v2b_plain_s010_viability_review",
            "```",
            "",
            "DSR trials: `%s`, `TRL-MNQ-V2B-S010-FRICTION-20261216190224`, `TRL-MNQ-V2B-S010-STABILITY-20261216190224`, `TRL-MNQ-V2B-S010-EARLYCLOSE-20261216194323`." % TRIAL_ID,
        ]
    )
    text = "\n".join(lines) + "\n"
    (OUT / "SUMMARY.md").write_text(text, encoding="utf-8")
    return verdict


def _finish_report(
    results: pd.DataFrame,
    yearly: pd.DataFrame,
    sides: pd.DataFrame,
    invariants: pd.DataFrame,
    quality: pd.DataFrame,
) -> None:
    verdict = _write_summary(results, yearly, sides, invariants, quality)
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps(
            {
                "ok": True,
                "completed_at": datetime.utcnow().isoformat() + "Z",
                "verdict": verdict,
                "trial_id": TRIAL_ID,
                "variants": len(results),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    print("Wrote %s" % (OUT / "SUMMARY.md"), flush=True)


def render_existing() -> int:
    _finish_report(
        pd.read_csv(OUT / "results.csv"),
        pd.read_csv(OUT / "yearly.csv"),
        pd.read_csv(OUT / "sides.csv"),
        pd.read_csv(OUT / "invariants.csv"),
        pd.read_csv(OUT / "data_quality_by_session.csv"),
    )
    return 0


def run() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    tapes, selections = load_contract_tapes()
    quality = _write_data_quality(tapes, selections)
    result_rows: List[Dict[str, Any]] = []
    yearly_frames: List[pd.DataFrame] = []
    side_frames: List[pd.DataFrame] = []
    invariant_rows: List[Dict[str, Any]] = []
    for variant in VARIANTS:
        print("\n=== %s ===" % variant.slug, flush=True)
        row, yearly, sides, invariants = replay_variant(variant, tapes[variant.selector])
        result_rows.append(row)
        yearly_frames.append(yearly)
        side_frames.append(sides)
        invariant_rows.append(invariants)
        log_run(
            run_class="audit",
            variant_slug="mnq_v2b_plain_s010_%s" % variant.slug,
            instrument="MNQ",
            hub_path=str(OUT.relative_to(REPO)),
            net_usd=row["net_usd"],
            stress_dd_usd=row["stress_dd_usd"],
            close_mtm_dd_usd=row["closed_dd_usd"],
            ns=row["ns"],
            trades=row["trades"],
            replay_start=row["start"],
            replay_end=row["end"],
            dsr_trial_id=TRIAL_ID,
            meta={
                "selector": variant.selector,
                "sizing_fix": variant.sizing_fix,
                "causal_eod": variant.causal_eod,
                "slippage_ticks": variant.slippage_ticks,
                "fee_per_unit": variant.fee_per_unit,
            },
            notes="MNQ plain S_0_1_0 implementation/viability review",
        )
    results = pd.DataFrame(result_rows)
    yearly = pd.concat(yearly_frames, ignore_index=True)
    sides = pd.concat(side_frames, ignore_index=True)
    invariants = pd.DataFrame(invariant_rows)
    results.to_csv(OUT / "results.csv", index=False)
    yearly.to_csv(OUT / "yearly.csv", index=False)
    sides.to_csv(OUT / "sides.csv", index=False)
    invariants.to_csv(OUT / "invariants.csv", index=False)
    _finish_report(results, yearly, sides, invariants, quality)
    return 0


def run_one(variant_slug: str) -> int:
    matches = [v for v in VARIANTS if v.slug == variant_slug]
    if len(matches) != 1:
        raise ValueError("unknown or duplicate variant: %s" % variant_slug)
    variant = matches[0]
    tapes, selections = load_contract_tapes()
    quality = _write_data_quality(tapes, selections)
    row, yearly_new, sides_new, invariants_new = replay_variant(
        variant, tapes[variant.selector]
    )

    def replace_rows(path: Path, new: pd.DataFrame) -> pd.DataFrame:
        old = pd.read_csv(path) if path.exists() else pd.DataFrame()
        if not old.empty and "variant" in old.columns:
            old = old[old["variant"] != variant.slug]
        return pd.concat([old, new], ignore_index=True, sort=False)

    results = replace_rows(OUT / "results.csv", pd.DataFrame([row]))
    yearly = replace_rows(OUT / "yearly.csv", yearly_new)
    sides = replace_rows(OUT / "sides.csv", sides_new)
    invariants = replace_rows(OUT / "invariants.csv", pd.DataFrame([invariants_new]))
    order = {v.slug: i for i, v in enumerate(VARIANTS)}
    results = results.sort_values("variant", key=lambda s: s.map(order)).reset_index(drop=True)
    yearly = yearly.sort_values(["variant", "year"], key=lambda s: s.map(order) if s.name == "variant" else s).reset_index(drop=True)
    sides = sides.sort_values(["variant", "direction"], key=lambda s: s.map(order) if s.name == "variant" else s).reset_index(drop=True)
    invariants = invariants.sort_values("variant", key=lambda s: s.map(order)).reset_index(drop=True)
    results.to_csv(OUT / "results.csv", index=False)
    yearly.to_csv(OUT / "yearly.csv", index=False)
    sides.to_csv(OUT / "sides.csv", index=False)
    invariants.to_csv(OUT / "invariants.csv", index=False)
    log_run(
        run_class="audit",
        variant_slug="mnq_v2b_plain_s010_%s" % variant.slug,
        instrument="MNQ",
        hub_path=str(OUT.relative_to(REPO)),
        net_usd=row["net_usd"],
        stress_dd_usd=row["stress_dd_usd"],
        close_mtm_dd_usd=row["closed_dd_usd"],
        ns=row["ns"],
        trades=row["trades"],
        replay_start=row["start"],
        replay_end=row["end"],
        dsr_trial_id="TRL-MNQ-V2B-S010-EARLYCLOSE-20261216194323",
        meta={
            "selector": variant.selector,
            "sizing_fix": variant.sizing_fix,
            "causal_eod": variant.causal_eod,
            "slippage_ticks": variant.slippage_ticks,
            "fee_per_unit": variant.fee_per_unit,
            "min_rth_minutes": variant.min_rth_minutes,
        },
        notes="MNQ plain S_0_1_0 early-close exclusion robustness",
    )
    _finish_report(results, yearly, sides, invariants, quality)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report-only", action="store_true")
    parser.add_argument("--only", choices=[v.slug for v in VARIANTS])
    args = parser.parse_args(argv)
    if args.report_only:
        return render_existing()
    if args.only:
        return run_one(args.only)
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
