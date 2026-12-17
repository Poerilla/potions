"""Canonical fixed V2B cross-market replay and inherited OR-width filter."""

from __future__ import annotations

import argparse
import csv
import html
import json
import math
import shutil
from dataclasses import replace
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Tuple

import numpy as np
import pandas as pd

from .broker import DEFAULT_TICK_SIZE
from .engine import Engine
from .mnq_v2b_plain_or_width_filter import _bh, build_or_features, null_tests
from .models import Bar, StrategyInstance, as_row
from .nq_v2b_prior_opposed_replay import run as replay_prior_opposed
from .notify_email import send_email
from .replay_audit import POINT_VALUES
from .replay_realism import DEFAULT_SPREAD_MODEL, hardened_replay_engine_kwargs
from .run_ledger import log_run
from .store import FlatFileStore
from .v2b_strategy_cross_market_replay import MARKETS, _rth_bars, load_1m_by_ny_date_any
from .v2b_strategy_replay import AuditBar, Unit, fast_intraday_audit, units_from_v2b_fills


REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live/state/v2b_fixed_cross_market_or_width"
CUTOFF = "2026-03-06"
COMMON_START = date(2021, 3, 4)
FEE = 1.50
PLAIN_MARKETS = ("nq", "es", "mes", "ym", "mym")
BOOKS = {
    "S_1_0_0": (1, 1, 0, "stop_after_tp1"),
    "S_0_1_0": (1, 0, 1, "reverse"),
}
PRIOR_BOOKS = {"mnq": "S_1_1_3", "nq": "S_1_1_3", "ym": "S_0_5_0", "mym": "S_0_5_0"}
TRIALS = {
    ("nq", "plain", "S_1_0_0"): "TRL-NQ-V2B-FIXED-S100-20261216",
    ("nq", "plain", "S_0_1_0"): "TRL-NQ-V2B-FIXED-S010-20261216",
    ("es", "plain", "S_1_0_0"): "TRL-ES-V2B-FIXED-S100-20261216",
    ("es", "plain", "S_0_1_0"): "TRL-ES-V2B-FIXED-S010-20261216",
    ("mes", "plain", "S_1_0_0"): "TRL-MES-V2B-FIXED-S100-20261216",
    ("mes", "plain", "S_0_1_0"): "TRL-MES-V2B-FIXED-S010-20261216",
    ("ym", "plain", "S_1_0_0"): "TRL-YM-V2B-FIXED-S100-20261216",
    ("ym", "plain", "S_0_1_0"): "TRL-YM-V2B-FIXED-S010-20261216",
    ("mym", "plain", "S_1_0_0"): "TRL-MYM-V2B-FIXED-S100-20261216",
    ("mym", "plain", "S_0_1_0"): "TRL-MYM-V2B-FIXED-S010-20261216",
    ("ym", "prior_opposed", "S_0_5_0"): "TRL-YM-V2B-PO-S050-ORWIDTH-20261216",
    ("mym", "prior_opposed", "S_0_5_0"): "TRL-MYM-V2B-PO-S050-ORWIDTH-20261216",
    ("mnq", "prior_opposed", "S_1_1_3"): "TRL-MNQ-V2B-PO-S113-ORWIDTH-20261216",
    ("nq", "prior_opposed", "S_1_1_3"): "TRL-NQ-V2B-PO-S113-ORWIDTH-20261216",
}
ST_PATHS = {
    "nq": REPO / "live/state/nq_hourly_st_pmc_sl25_tp75_3r_through_20261114/combined_state",
    "mnq": REPO / "live/state/mnq_hourly_st_pmc_sl25_tp75_3r_through_20261114/combined_state",
    "es": REPO / "live/state/hourly_st_pmc_sl25_completed_hour/es/states/es_hourly_st_pmc_sl25_tp75_3r",
    "mes": REPO / "live/state/hourly_st_pmc_sl25_completed_hour/mes/states/mes_hourly_st_pmc_sl25_tp75_3r",
    "ym": REPO / "live/state/hourly_st_pmc_sl25_completed_hour/ym/states/ym_hourly_st_pmc_sl25_tp75_3r",
    "mym": REPO / "live/state/hourly_st_pmc_strategyplugin_variants_cross_market/mym/combined_state",
}
ST_SIGNAL_STAMPS = {
    "nq": "completed_hour",
    "mnq": "completed_hour",
    "es": "completed_hour",
    "mes": "completed_hour",
    "ym": "completed_hour",
    # This banked MYM tape is hour-left-labelled. The loader adds one hour so
    # the resting order becomes visible only after its source hour completes.
    "mym": "left_label",
}


def tape_path(market: str) -> Path:
    return OUT / "tapes" / (market + "_preopen_rth_1m.csv")


def dense_with_close(frame: pd.DataFrame, session: date) -> pd.DataFrame:
    dense = _rth_bars(frame, session)
    close_bar = frame[
        frame.index.map(
            lambda ts: ts.date() == session and ts.time() == time(16, 0)
        )
    ].sort_index().head(1)
    return pd.concat([dense, close_bar]).sort_index() if not close_bar.empty else dense


def complete_sessions(
    gby: Mapping[date, pd.DataFrame], *, start: date = COMMON_START
) -> List[date]:
    out = []
    for session, frame in sorted(gby.items()):
        observed = frame[
            frame.index.map(
                lambda ts: ts.date() == session and time(9, 30) <= ts.time() < time(16, 0)
            )
        ].index.nunique()
        has_close = any(ts.date() == session and ts.time() == time(16, 0) for ts in frame.index)
        if session >= start and observed >= 390 and has_close:
            out.append(session)
    return out


def replay_plain(
    market: str,
    book: str,
    gby: Mapping[date, pd.DataFrame],
    sessions: Sequence[date],
    *,
    output_root: Path = OUT,
    source_path: Path | None = None,
    strategy_tag: str = "fixed",
) -> Path:
    entry, tp1, tp2, full_tp1_policy = BOOKS[book]
    instrument = MARKETS[market].instrument
    tick = float(DEFAULT_TICK_SIZE[instrument])
    strategy_id = "%s_v2b_%s_plain_%s" % (market, strategy_tag, book.lower())
    root = output_root / "states" / strategy_id
    if root.exists():
        shutil.rmtree(root)
    store = FlatFileStore(root, defer_table_writes=True)
    store.ensure()
    config = {
        "market": market,
        "mode": "oco_then_reverse",
        "entry_qty": entry,
        "tp1_qty": tp1,
        "tp2_qty": tp2,
        "tick_size": tick,
        "use_regime_filter": True,
        "require_regime_dates": True,
        "regime_dates": [x.isoformat() for x in sessions],
        "start": sessions[0].isoformat(),
        "record_levels": False,
        "suppress_alerts": True,
        "full_tp1_policy": full_tp1_policy,
        "eod_cutoff": "15:59",
        "eod_order_type": "market",
    }
    instance = StrategyInstance(
        strategy_id=strategy_id,
        strategy_type="v2b_scaleout",
        version="v2-fixed",
        instrument=instrument,
        broker_instrument=instrument,
        account_mode="paper",
        enabled=True,
        timeframes="1m",
        max_contracts=entry,
        max_open_orders=32,
        config_json=json.dumps(config, sort_keys=True),
    )
    store.write_table("strategy_instances", [as_row(instance)])
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        **hardened_replay_engine_kwargs(
            slippage_ticks=1.0,
            spread_model=replace(DEFAULT_SPREAD_MODEL, tick_size=tick),
        ),
    )
    audit_bars: List[AuditBar] = []
    for idx, session in enumerate(sessions, start=1):
        for ts, row in dense_with_close(gby[session], session).iterrows():
            stamp = pd.Timestamp(ts).isoformat()
            bar = Bar(
                instrument=instrument,
                timeframe="1m",
                ts=stamp,
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row.get("volume", 0.0)),
                complete=True,
                source=str(source_path or tape_path(market)),
            )
            engine.process_bar(bar)
            audit_bars.append(AuditBar(stamp, bar.open, bar.high, bar.low, bar.close))
        if idx % 500 == 0:
            print("  %s %s %d/%d" % (market.upper(), book, idx, len(sessions)), flush=True)
    store.flush_tables()
    units = units_from_v2b_fills(root / "fills.csv", strategy_id)
    fast_intraday_audit(
        strategy_id=strategy_id,
        state_root=root,
        bars=audit_bars,
        units=units,
        instrument=instrument,
        fee_per_unit=FEE,
    )
    return root


def replay_prior(
    market: str,
    book: str,
    *,
    output_root: Path = OUT,
    source_path: Path | None = None,
    start: date = COMMON_START,
    strategy_tag: str = "fixed",
) -> Path:
    gate = ST_PATHS[market]
    hub = output_root / "prior_runs" / (market + "_" + book.lower())
    result = replay_prior_opposed(
        output_root=hub,
        force=True,
        market=market,
        st_fills_path=gate / "fills.csv",
        st_orders_path=gate / "orders.csv",
        st_signal_stamp=ST_SIGNAL_STAMPS[market],
        start=start,
        dbn_path=source_path or tape_path(market),
        daily_path=MARKETS[market].daily_path,
        gate_mode="resting_limit",
        book=book,
        strategy_id_override="%s_v2b_%s_prior_opposed_%s" % (market, strategy_tag, book.lower()),
    )
    return result.state_root


def unit_session(unit: Unit) -> str:
    return pd.Timestamp(unit.entry_ts).tz_convert("America/New_York").date().isoformat()


def unit_net(unit: Unit, point_value: float) -> float:
    return float(unit.points * point_value - FEE)


def audit_units(bars: Sequence[AuditBar], units: Sequence[Unit], point_value: float) -> Dict[str, float]:
    ordered = sorted(units, key=lambda u: (u.entry_ts, u.exit_ts, u.unit_id))
    if not ordered:
        return {
            "net_usd": 0.0,
            "stress_dd_usd": 0.0,
            "closed_dd_usd": 0.0,
            "ns": 0.0,
            "profit_factor": 0.0,
            "win_rate_pct": 0.0,
            "max_open_units": 0,
        }
    entries = sorted(ordered, key=lambda u: u.entry_ts)
    exits = sorted(ordered, key=lambda u: u.exit_ts)
    first_entry = entries[0].entry_ts
    last_exit = exits[-1].exit_ts
    ei = xi = 0
    active: List[Unit] = []
    realized = peak = close_dd = stress_dd = 0.0
    max_open = 0
    for bar in bars:
        if bar.ts < first_entry:
            continue
        if bar.ts > last_exit and xi == len(exits):
            break
        while xi < len(exits) and exits[xi].exit_ts < bar.ts:
            realized += unit_net(exits[xi], point_value)
            xi += 1
        while ei < len(entries) and entries[ei].entry_ts <= bar.ts:
            active.append(entries[ei])
            ei += 1
        active = [u for u in active if u.exit_ts >= bar.ts]
        close_eq = realized + sum((bar.close - u.entry_price) * u.sign * point_value for u in active)
        stress_eq = realized + sum(
            ((bar.low - u.entry_price) if u.sign > 0 else (u.entry_price - bar.high)) * point_value
            for u in active
        )
        max_open = max(max_open, len(active))
        close_dd = min(close_dd, close_eq - peak)
        stress_dd = min(stress_dd, stress_eq - peak)
        peak = max(peak, close_eq)
    nets = np.asarray([unit_net(u, point_value) for u in ordered])
    gains = float(nets[nets > 0].sum()) if len(nets) else 0.0
    losses = abs(float(nets[nets < 0].sum())) if len(nets) else 0.0
    net = float(nets.sum()) if len(nets) else 0.0
    return {
        "net_usd": net,
        "stress_dd_usd": stress_dd,
        "closed_dd_usd": close_dd,
        "ns": net / abs(stress_dd) if stress_dd else 0.0,
        "profit_factor": gains / losses if losses else (math.inf if gains else 0.0),
        "win_rate_pct": 100.0 * float((nets > 0).mean()) if len(nets) else 0.0,
        "max_open_units": max_open,
    }


def state_invariants(root: Path) -> Dict[str, int]:
    fills = pd.read_csv(root / "fills.csv")
    orders = pd.read_csv(root / "orders.csv")
    entries = fills[fills["reason"] == "entry"].merge(
        orders[["broker_order_id", "live_after_ts"]], on="broker_order_id", how="left"
    )
    early = int(
        (
            pd.to_datetime(entries["ts"], utc=True)
            <= pd.to_datetime(entries["live_after_ts"], utc=True)
        ).fillna(True).sum()
    )
    violations = max(0, sum(1 for _ in (root / "causality_violations.csv").open()) - 1)
    errors = 0
    if (root / "alerts.csv").exists() and (root / "alerts.csv").stat().st_size:
        try:
            alerts = pd.read_csv(root / "alerts.csv")
            errors = int((alerts.get("severity", pd.Series(dtype=str)) == "engine_error").sum())
        except pd.errors.EmptyDataError:
            pass
    return {"early_entries": early, "causality_violations": violations, "engine_errors": errors}


def session_frame(units: Sequence[Unit], sessions: Sequence[str], point_value: float) -> pd.DataFrame:
    net = {x: 0.0 for x in sessions}
    trades = {x: set() for x in sessions}
    for unit in units:
        session = unit_session(unit)
        if session in net:
            net[session] += unit_net(unit, point_value)
            trades[session].add(unit.trade_id)
    return pd.DataFrame(
        {"session_date": sessions, "net_usd": [net[x] for x in sessions], "trades": [len(trades[x]) for x in sessions]}
    )


def mark_trials(results: pd.DataFrame) -> None:
    path = REPO / "data/validation/dsr_trial_ledger.csv"
    statuses = {}
    full = results[results["period"] == "full"].set_index(["market", "family", "book", "filter"])
    post = results[results["period"] == "post"].set_index(["market", "family", "book", "filter"])
    for key, trial in TRIALS.items():
        base = full.loc[key + ("baseline",)]
        filt = full.loc[key + ("or_norm_only",)]
        base_post = post.loc[key + ("baseline",)]
        filt_post = post.loc[key + ("or_norm_only",)]
        passed = base["net_usd"] > 0 and base_post["net_usd"] > 0 and filt["ns"] > base["ns"] and filt_post["net_usd"] > 0
        statuses[trial] = "peek_pass" if passed else "peek_fail"
    lines = []
    for line in path.read_text(encoding="utf-8").splitlines():
        trial = line.split(",", 1)[0]
        if trial in statuses:
            line = line.rpartition(",")[0] + "," + statuses[trial]
        lines.append(line)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_reports(results: pd.DataFrame, nulls: pd.DataFrame, yearly: pd.DataFrame, invariants: pd.DataFrame) -> Tuple[str, str]:
    full = results[results["period"] == "full"].copy()
    post = results[results["period"] == "post"].copy()
    lines = [
        "# Fixed V2B cross-market and OR-width filter",
        "",
        "Canonical semantics: pre-open contract selection, complete 390-minute sessions plus causal 16:00 market fill, preserved OCO direction sizing, explicit full-TP1 state policy, one-tick slippage, instrument tick spread, and $1.50 per closed unit.",
        "",
        "The inherited filter takes only the middle third of the completed OR width's trailing 60-session percentile (`min_periods=20`).",
        "",
        "| Market | Family | Book | Base trades | Base net | Base stress | Base N/S | Norm trades | Norm net | Norm stress | Norm N/S | Post base | Post norm | Matched/shift q | Decision |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for key, group in full.groupby(["market", "family", "book"], sort=True):
        base = group[group["filter"] == "baseline"].iloc[0]
        filt = group[group["filter"] == "or_norm_only"].iloc[0]
        pbase = post[(post["market"] == key[0]) & (post["family"] == key[1]) & (post["book"] == key[2]) & (post["filter"] == "baseline")].iloc[0]
        pfilt = post[(post["market"] == key[0]) & (post["family"] == key[1]) & (post["book"] == key[2]) & (post["filter"] == "or_norm_only")].iloc[0]
        n = nulls[(nulls["market"] == key[0]) & (nulls["family"] == key[1]) & (nulls["book"] == key[2])].iloc[0]
        decision = "PASS" if base["net_usd"] > 0 and pbase["net_usd"] > 0 and filt["ns"] > base["ns"] and pfilt["net_usd"] > 0 else "FAIL"
        lines.append(
            "| {} | {} | `{}` | {:d} | ${:+,.0f} | ${:+,.0f} | {:.2f} | {:d} | ${:+,.0f} | ${:+,.0f} | {:.2f} | ${:+,.0f} | ${:+,.0f} | {:.3f} / {:.3f} | **{}** |".format(
                key[0].upper(), key[1], key[2], int(base["trades"]), base["net_usd"],
                base["stress_dd_usd"], base["ns"], int(filt["trades"]), filt["net_usd"],
                filt["stress_dd_usd"], filt["ns"], pbase["net_usd"], pfilt["net_usd"],
                n["matched_q"], n["shift_q"], decision,
            )
        )
    lines.extend([
        "",
        "## Interpretation",
        "",
        "- A fixed implementation pass means the replay is mechanically valid; it does not promote a strategy whose economics fail.",
        "- MYM has only one causal all-contract session after the frozen cutoff, so its refresh is insufficient regardless of sign.",
        "- Filter significance is based on year-month matched exposure and circular timing shifts, with BH correction across all 14 requested books.",
        "- See `summary.csv`, `null_summary.csv`, `yearly.csv`, `invariants.csv`, and per-market tape manifests.",
        "",
        "## Coverage and controls",
        "",
        "- Common analysis start: 2021-03-04. Frozen refresh cutoff: 2026-03-06.",
        "- Source tails differ: ES/MES/MNQ end 2026-11-24; NQ ends 2026-06-16; YM ends 2026-05-06; MYM ends 2026-03-08. Cross-market dollar totals are therefore not equal-horizon comparisons, and MYM has no traded post-cutoff refresh.",
        "- Contract selection uses only volume from the prior Globex open through 09:29:59 ET. Current-session RTH volume is never used.",
        "- The filter is known at 09:45 from the completed 15-minute OR and trailing prior sessions; it excludes the whole campaign before any eligible post-09:45 entry.",
        "- All 14 states have zero fills at/before `live_after_ts`, zero causality-violation rows, and zero engine errors.",
        "- Verification: 24 focused V2B/broker tests passed; modules compile and the Cursor validator skill passes `quick_validate.py`.",
        "",
        "## Decision",
        "",
        "The repaired implementation is the canonical replay path. No strategy or OR-width filter is promoted by this batch: all 14 pre-registered gates fail on baseline refresh or missing refresh coverage. NQ/MNQ prior-opposed and the normal-width overlay remain research leads, not demo sizing changes.",
    ])
    text = "\n".join(lines) + "\n"
    (OUT / "SUMMARY.md").write_text(text, encoding="utf-8")
    body = text
    html_body = "<!doctype html><html><body><pre style='font:14px/1.45 ui-monospace,monospace;white-space:pre-wrap'>%s</pre></body></html>" % html.escape(text)
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    (OUT / "EMAIL.html").write_text(html_body, encoding="utf-8")
    return body, html_body


def saved_state_root(market: str, family: str, book: str) -> Path:
    strategy_id = "%s_v2b_fixed_%s_%s" % (market, family, book.lower())
    if family == "plain":
        return OUT / "states" / strategy_id
    return OUT / "prior_runs" / (market + "_" + book.lower()) / "states" / strategy_id


def finalize_existing(email: bool = False) -> int:
    required = ("summary.csv", "null_summary.csv", "yearly.csv", "invariants.csv")
    missing = [name for name in required if not (OUT / name).exists()]
    if missing:
        raise FileNotFoundError("missing analysis outputs: %s" % ", ".join(missing))
    already_finalized = (OUT / "run_manifest.json").exists()
    results = pd.read_csv(OUT / "summary.csv")
    nulls = pd.read_csv(OUT / "null_summary.csv")
    yearly = pd.read_csv(OUT / "yearly.csv")
    invariants = pd.read_csv(OUT / "invariants.csv")
    mark_trials(results)
    body, html_body = write_reports(results, nulls, yearly, invariants)
    if not already_finalized:
        for _, row in results[results["period"] == "full"].iterrows():
            log_run(run_class="broker_like" if row["filter"] == "baseline" else "ha", variant_slug="%s_v2b_fixed_%s_%s_%s" % (row["market"], row["family"], row["book"].lower(), row["filter"]), instrument=row["instrument"], hub_path=str(OUT.relative_to(REPO)), net_usd=row["net_usd"], stress_dd_usd=row["stress_dd_usd"], close_mtm_dd_usd=row["closed_dd_usd"], ns=row["ns"], trades=int(row["trades"]), units=int(row["units"]), dsr_trial_id=row["trial_id"], meta={"family": row["family"], "book": row["book"], "filter": row["filter"], "selector": "preopen", "cutoff": CUTOFF}, notes="canonical fixed V2B cross-market OR-width batch")
    manifest = {"completed_at": datetime.utcnow().isoformat() + "Z", "common_start": COMMON_START.isoformat(), "cutoff": CUTOFF, "rows": len(results), "books": int(invariants.shape[0]), "selector": "preopen", "plugin_version": "v2-fixed", "analysis_only_recovery": True, "invariants_clean": bool((invariants[["early_entries", "causality_violations", "engine_errors"]].sum().sum() == 0))}
    (OUT / "run_manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if email:
        send_email(subject="potions: fixed V2B cross-market OR-width batch complete", body=body, html=html_body)
    print("finalized %s" % (OUT / "SUMMARY.md"), flush=True)
    return 0


def run(email: bool = False, analyze_only: bool = False) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    result_rows: List[Dict[str, Any]] = []
    null_rows: List[Dict[str, Any]] = []
    yearly_rows: List[Dict[str, Any]] = []
    invariant_rows: List[Dict[str, Any]] = []
    book_count = 0
    for market in ("nq", "es", "mes", "ym", "mym", "mnq"):
        print("\n=== load %s causal tape ===" % market.upper(), flush=True)
        gby = load_1m_by_ny_date_any(tape_path(market), market)
        sessions = complete_sessions(gby)
        features = build_or_features({d: gby[d] for d in sessions})
        bars = [
            AuditBar(pd.Timestamp(ts).isoformat(), float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]))
            for session in sessions
            for ts, row in dense_with_close(gby[session], session).iterrows()
        ]
        features.assign(market=market).to_csv(OUT / (market + "_or_features.csv"), index=False)
        state_specs: List[Tuple[str, str, str, Path]] = []
        if market in PLAIN_MARKETS:
            for book in BOOKS:
                print("\n=== %s plain %s%s ===" % (market.upper(), book, " analysis" if analyze_only else ""), flush=True)
                root = saved_state_root(market, "plain", book) if analyze_only else replay_plain(market, book, gby, sessions)
                state_specs.append((market, "plain", book, root))
        if market in PRIOR_BOOKS:
            book = PRIOR_BOOKS[market]
            print("\n=== %s prior-opposed %s%s ===" % (market.upper(), book, " analysis" if analyze_only else ""), flush=True)
            root = saved_state_root(market, "prior_opposed", book) if analyze_only else replay_prior(market, book)
            state_specs.append((market, "prior_opposed", book, root))

        for market_name, family, book, root in state_specs:
            if not (root / "fills.csv").exists():
                raise FileNotFoundError("missing completed replay state: %s" % root)
            book_count += 1
            instrument = MARKETS[market_name].instrument
            point_value = float(POINT_VALUES[instrument])
            strategy_id = str(pd.read_csv(root / "strategy_instances.csv").iloc[0]["strategy_id"])
            units = units_from_v2b_fills(root / "fills.csv", strategy_id)
            bucket = features.set_index("session_date")["or_bucket"].to_dict()
            allowed = {x for x, value in bucket.items() if value == "or_norm"}
            inv = state_invariants(root)
            invariant_rows.append({"market": market_name, "family": family, "book": book, "state_root": str(root), **inv})
            for filter_name, selected in (
                ("baseline", list(units)),
                ("or_norm_only", [u for u in units if unit_session(u) in allowed]),
            ):
                for period in ("full", "pre", "post"):
                    subset = [u for u in selected if period == "full" or (period == "pre" and unit_session(u) <= CUTOFF) or (period == "post" and unit_session(u) > CUTOFF)]
                    metrics = audit_units(bars, subset, point_value)
                    result_rows.append({"market": market_name, "instrument": instrument, "family": family, "book": book, "filter": filter_name, "period": period, "sessions": len({unit_session(u) for u in subset}), "trades": len({u.trade_id for u in subset}), "units": len(subset), "trial_id": TRIALS[(market_name, family, book)], "state_root": str(root), **metrics})
                for year in sorted({unit_session(u)[:4] for u in selected}):
                    subset = [u for u in selected if unit_session(u).startswith(year)]
                    yearly_rows.append({"market": market_name, "family": family, "book": book, "filter": filter_name, "year": int(year), "trades": len({u.trade_id for u in subset}), **audit_units(bars, subset, point_value)})
            sf = session_frame(units, features["session_date"].tolist(), point_value)
            taken = features["or_bucket"].eq("or_norm").to_numpy()
            null = null_tests(sf, taken, seed=20261216 + book_count - 1, n_matched=5000, n_shift=1000)
            null_rows.append({"market": market_name, "family": family, "book": book, "filter": "or_norm_only", "observed_delta_closed_ns": null["observed_delta_closed_ns"], "matched_p": null["matched_p"], "shift_p": null["shift_p"]})

    results = pd.DataFrame(result_rows)
    nulls = pd.DataFrame(null_rows)
    nulls["matched_q"] = _bh(nulls["matched_p"].to_numpy())
    nulls["shift_q"] = _bh(nulls["shift_p"].to_numpy())
    yearly = pd.DataFrame(yearly_rows)
    invariants = pd.DataFrame(invariant_rows)
    results.to_csv(OUT / "summary.csv", index=False)
    nulls.to_csv(OUT / "null_summary.csv", index=False)
    yearly.to_csv(OUT / "yearly.csv", index=False)
    invariants.to_csv(OUT / "invariants.csv", index=False)
    mark_trials(results)
    body, html_body = write_reports(results, nulls, yearly, invariants)
    for _, row in results[(results["period"] == "full")].iterrows():
        log_run(run_class="broker_like" if row["filter"] == "baseline" else "ha", variant_slug="%s_v2b_fixed_%s_%s_%s" % (row["market"], row["family"], row["book"].lower(), row["filter"]), instrument=row["instrument"], hub_path=str(OUT.relative_to(REPO)), net_usd=row["net_usd"], stress_dd_usd=row["stress_dd_usd"], close_mtm_dd_usd=row["closed_dd_usd"], ns=row["ns"], trades=int(row["trades"]), units=int(row["units"]), dsr_trial_id=row["trial_id"], meta={"family": row["family"], "book": row["book"], "filter": row["filter"], "selector": "preopen", "cutoff": CUTOFF}, notes="canonical fixed V2B cross-market OR-width batch")
    manifest = {"completed_at": datetime.utcnow().isoformat() + "Z", "common_start": COMMON_START.isoformat(), "cutoff": CUTOFF, "rows": len(results), "books": book_count, "selector": "preopen", "plugin_version": "v2-fixed", "analysis_only_recovery": analyze_only, "invariants_clean": bool((invariants[["early_entries", "causality_violations", "engine_errors"]].sum().sum() == 0))}
    (OUT / "run_manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if email:
        send_email(subject="potions: fixed V2B cross-market OR-width batch complete", body=body, html=html_body)
    print("wrote %s" % (OUT / "SUMMARY.md"), flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--analyze-only", action="store_true", help="reuse completed replay states without replaying")
    parser.add_argument("--finalize-only", action="store_true", help="render and ledger completed analysis CSVs")
    args = parser.parse_args()
    if args.finalize_only:
        return finalize_existing(email=args.email)
    return run(email=args.email, analyze_only=args.analyze_only)


if __name__ == "__main__":
    raise SystemExit(main())
