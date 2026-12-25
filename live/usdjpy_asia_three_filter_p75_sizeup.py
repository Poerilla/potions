"""Three-filter Asia book plus hourly-P75 size-up.

The three-filter baseline is the existing causal Engine A1 replay:
January + roll50 session list, shorts only when D-1 ADX >= 25.

Size-up: on taken sessions with exactly one hourly P75 candle, scale size.
2x and 3x are integer Engine replays. 1.25x and 1.5x are mark-to-market
scales of the existing Engine tape.

  python -m live.usdjpy_asia_three_filter_p75_sizeup --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set

import pandas as pd

from .broker import DEFAULT_TICK_SIZE
from .engine import Engine
from .fx_data import load_fx_1m_by_ny_date
from .fx_or_markets import session_bars
from .fx_v2b_asia_range_london import LONDON, _spread
from .fx_v2b_london_ungated import JPY_USD, MARKETS
from .models import Bar, StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .regime_atlas_engine_validation import ASIA_SOURCE, _campaigns_from_units, _causality_row, _read_config
from .replay_audit import POINT_VALUES, Bar as AuditBar
from .replay_realism import hardened_replay_engine_kwargs
from .run_ledger import begin_run, complete_run, fail_run
from .store import FlatFileStore
from .v2b_strategy_replay import fast_intraday_audit, units_from_v2b_fills
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "usdjpy_asia_three_filter_p75_sizeup"
DSR = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
DSR_ID = "TRL-USDJPY-ASIA-P75-SIZEUP-20261225"
NY = "America/New_York"
A1_STATE = REPO / "live/state/regime_atlas_engine_validation/states/regime_atlas_asia_a1"
A1_METRICS = A1_STATE / "metrics.json"
COMBINED_STATE = ASIA_SOURCE
UNFILTERED = REPO / "live/state/usdjpy_asia_range_p75_candle_filter/unfiltered_campaigns.csv"
COMBINED = REPO / "live/state/usdjpy_asia_range_p75_candle_filter/combined_campaigns.csv"
LADDER = (1.0, 1.25, 1.5, 2.0, 3.0)
POINT_VALUE = 1000.0


def _mark_dsr(status: str) -> None:
    if not DSR.exists():
        return
    lines = DSR.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if line.startswith(DSR_ID + ",") and (line.rstrip().endswith("peek_pending") or line.rstrip().endswith("peek_failed")):
            line = line[: line.rfind("peek_")] + status
        out.append(line)
    DSR.write_text("\n".join(out) + "\n", encoding="utf-8")


def _append_dsr() -> None:
    if DSR.exists() and DSR_ID in DSR.read_text(encoding="utf-8"):
        return
    ts = datetime.now(timezone.utc).isoformat()
    row = (
        '%s,%s,asia_p75_sizeup,USDJPY,'
        '"On the USDJPY Asia three-filter Engine book, sizing exactly-one hourly P75 sessions to 3x raises net without reducing stress N/S",'
        "peek_pending\n"
    ) % (DSR_ID, ts)
    with DSR.open("a", encoding="utf-8") as fh:
        fh.write(row)


def _p75_sessions(path: Path, count: int) -> Set[str]:
    camp = pd.read_csv(path)
    camp["session"] = pd.to_datetime(camp["session"]).dt.strftime("%Y-%m-%d")
    if count == 1:
        hit = camp["hourly_p75_n"] == 1
    else:
        hit = camp["hourly_p75_n"] >= 1
    return set(camp.loc[hit, "session"])


def _scale_equity(equity: pd.DataFrame, campaigns: pd.DataFrame, sessions: Set[str], mult: float) -> Dict[str, float]:
    eq = equity.copy()
    eq["ts"] = pd.to_datetime(eq["ts"], utc=True).dt.tz_convert(NY)
    for col in ("realized_usd", "close_equity_usd", "intrabar_stress_equity_usd"):
        eq[col] = pd.to_numeric(eq[col], errors="coerce") / JPY_USD
    camp = campaigns.copy()
    camp["entry_ts"] = pd.to_datetime(camp["entry_ts"], utc=True).dt.tz_convert(NY)
    camp["exit_ts"] = pd.to_datetime(camp["exit_ts"], utc=True).dt.tz_convert(NY)
    camp["session"] = camp["entry_ts"].dt.strftime("%Y-%m-%d")
    camp["net_usd"] = pd.to_numeric(camp["net_usd"], errors="coerce")
    camp = camp.sort_values("entry_ts")

    close = eq["close_equity_usd"].to_numpy()
    stress = eq["intrabar_stress_equity_usd"].to_numpy()
    ts = eq["ts"]
    scaled_close = close.copy()
    scaled_stress = stress.copy()
    cum = 0.0
    cursor = 0
    n = len(eq)
    for rec in camp.itertuples(index=False):
        m = mult if rec.session in sessions else 1.0
        start = int(ts.searchsorted(rec.entry_ts, side="left"))
        end = int(ts.searchsorted(rec.exit_ts, side="right"))
        start = max(start, cursor)
        end = min(max(end, start), n)
        base = float(close[start - 1]) if start else 0.0
        if start > cursor:
            scaled_close[cursor:start] = cum
            scaled_stress[cursor:start] = cum
        if end > start:
            scaled_close[start:end] = cum + m * (close[start:end] - base)
            scaled_stress[start:end] = cum + m * (stress[start:end] - base)
        cum += m * float(rec.net_usd)
        cursor = end
    if cursor < n:
        scaled_close[cursor:] = cum
        scaled_stress[cursor:] = cum
    close_peak = pd.Series(scaled_close).cummax()
    close_dd = float((scaled_close - close_peak).min())
    # Published Asia stress DD is intrabar stress equity versus the close-equity peak.
    stress_dd = float((scaled_stress - close_peak).min())
    net = float(cum)
    peak_units = 7.0 * mult
    return {
        "n": int(len(camp)),
        "qualifying_n": int(camp["session"].isin(sessions).sum()),
        "qualifying_net_usd": float(camp.loc[camp["session"].isin(sessions), "net_usd"].sum()),
        "net_usd": net,
        "close_dd_usd": close_dd,
        "stress_dd_usd": stress_dd,
        "ns": (net / abs(stress_dd)) if stress_dd else 0.0,
        "peak_units": peak_units,
    }


def _load_bars(sessions: Sequence[str]):
    market = MARKETS["USDJPY"]
    POINT_VALUES[market.symbol] = market.point_value
    DEFAULT_TICK_SIZE[market.symbol] = market.tick
    gby = load_fx_1m_by_ny_date(REPO / "fx/usdjpy_1m.csv", market.symbol)
    engine_bars: List[Bar] = []
    audit_bars: List[AuditBar] = []
    for session in sessions:
        day = date.fromisoformat(session)
        frame = session_bars(gby.get(day), day, LONDON, dense=True)
        raw = gby.get(day)
        if raw is not None and not raw.empty:
            later = raw[
                raw.index.map(lambda ts: ts.date() == day and ts.time() >= pd.Timestamp("12:00").time())
            ].sort_index().head(1)
            if not later.empty:
                frame = pd.concat([frame, later]).sort_index()
        if frame is None or frame.empty:
            continue
        for ts, row in frame.iterrows():
            if pd.isna(row.get("close")):
                continue
            ts_s = pd.Timestamp(ts).isoformat()
            bar = Bar(
                market.symbol,
                "1m",
                ts_s,
                float(row.open),
                float(row.high),
                float(row.low),
                float(row.close),
                float(row.get("volume", 0.0) or 0.0),
                True,
                str(REPO / "fx/usdjpy_1m.csv"),
            )
            engine_bars.append(bar)
            audit_bars.append(AuditBar(ts_s, bar.open, bar.high, bar.low, bar.close))
    return market, engine_bars, audit_bars


def _size_cfg(base: dict, sessions: Set[str], mult: int) -> dict:
    cfg = json.loads(json.dumps(base))
    entry = 7 * mult
    tp1 = 3 * mult
    tp2 = 1 * mult
    overrides = cfg.get("session_direction_sizing_overrides") or {}
    session_sizing = dict(cfg.get("session_sizing_overrides") or {})
    for session in sorted(sessions):
        available = pd.Timestamp("%s 03:00:00" % session, tz=NY).isoformat()
        session_sizing[session] = {
            "available_at_ts": available,
            "entry_qty": entry,
            "tp1_qty": tp1,
            "tp2_qty": tp2,
        }
        row = overrides.get(session)
        if isinstance(row, dict) and isinstance(row.get("Short"), dict) and bool(row["Short"].get("enabled", True)):
            row["Short"]["entry_qty"] = entry
            row["Short"]["tp1_qty"] = tp1
            row["Short"]["tp2_qty"] = tp2
    cfg["session_sizing_overrides"] = session_sizing
    cfg["session_direction_sizing_overrides"] = overrides
    return cfg


def _fill_tape_complete(state_root: Path) -> bool:
    fills_path = state_root / "fills.csv"
    if not fills_path.exists() or fills_path.stat().st_size == 0:
        return False
    fills = pd.read_csv(fills_path)
    if fills.empty or "ts" not in fills.columns:
        return False
    last = str(fills["ts"].iloc[-1])
    return last.startswith("2026-02-19")


def _peak_notional(fills: pd.DataFrame) -> float:
    entries = fills[fills["reason"].astype(str) == "entry"]
    if entries.empty:
        return 0.0
    return float((pd.to_numeric(entries["quantity"]) * pd.to_numeric(entries["price"]) * POINT_VALUE).max())


def _engine_replay(tag: str, cfg: dict, sessions: Sequence[str], bars, max_contracts: int) -> Dict[str, float]:
    market, engine_bars, audit_bars = bars
    state_root = HUB / "states" / tag
    if _fill_tape_complete(state_root):
        print("ENGINE %s REUSE completed fill tape" % tag, flush=True)
    else:
        if state_root.exists():
            import shutil

            shutil.rmtree(state_root)
        store = FlatFileStore(state_root, defer_table_writes=True)
        store.ensure()
        instance = StrategyInstance(
            tag, "v2b_scaleout", "v1", market.symbol, market.symbol, "paper", True, "1m", max_contracts, 64, json.dumps(cfg, sort_keys=True)
        )
        store.write_table("strategy_instances", [as_row(instance)])
        engine = Engine(
            store=store,
            persist_bars=False,
            persist_health=False,
            tick_size={market.symbol: market.tick},
            notification_sink=NullNotificationSink(),
            verification_provider=QuietPaperVerificationProvider(),
            emit_order_alerts=False,
            broker_log_events=False,
            broker_persist_modifications=False,
            **hardened_replay_engine_kwargs(slippage_ticks=1.0, spread_model=_spread(market.tick, market.family)),
        )
        print("ENGINE %s START bars=%d" % (tag, len(engine_bars)), flush=True)
        for i, bar in enumerate(engine_bars, 1):
            engine.process_bar(bar)
            if i % 250000 == 0:
                print("ENGINE %s %d/%d" % (tag, i, len(engine_bars)), flush=True)
        if hasattr(engine.broker, "flush_state"):
            engine.broker.flush_state()
        store.flush_tables()
    units = units_from_v2b_fills(state_root / "fills.csv", tag)
    audit = fast_intraday_audit(
        strategy_id=tag,
        state_root=state_root,
        bars=audit_bars,
        units=units,
        instrument=market.symbol,
        fee_per_unit=market.fee_per_unit,
    )
    campaigns = _campaigns_from_units(units, market.point_value, market.fee_per_unit, 1.0 / JPY_USD)
    campaigns.to_csv(state_root / "campaigns.csv", index=False)
    # Audit nets on this book are JPY ranking units.
    net = float(campaigns["net_usd"].sum())
    stress = float(audit["intrabar_stress_dd_usd"]) / JPY_USD
    close = float(audit["closed_dd_usd"]) / JPY_USD
    fills = pd.read_csv(state_root / "fills.csv")
    entries = fills[fills["reason"].astype(str) == "entry"]
    n_trades = int(entries["trade_id"].nunique()) if not entries.empty else 0
    refresh = campaigns[pd.to_datetime(campaigns["entry_ts"], utc=True) >= pd.Timestamp("2024-01-01", tz="UTC")]
    causal = _causality_row("asia", tag, state_root)
    metrics = {
        "tag": tag,
        "n": n_trades,
        "units": int(len(units)),
        "net_usd": net,
        "stress_dd_usd": stress,
        "close_dd_usd": close,
        "ns": (net / abs(stress)) if stress else 0.0,
        "max_open_units": int(audit["max_open_units"]),
        "peak_notional_usd": _peak_notional(fills),
        "refresh_net_usd": float(refresh["net_usd"].sum()) if len(refresh) else 0.0,
        "causality_violations": int(causal["causality_violations"]),
        "feature_available_before_decision": bool(causal["feature_available_before_decision"]),
        "entry_fills_strictly_after_live_after": bool(causal["entry_fills_strictly_after_live_after"]),
        "state_root": str(state_root),
    }
    (state_root / "metrics.json").write_text(json.dumps(metrics, indent=2) + "\n", encoding="utf-8")
    print(
        "ENGINE %s DONE n=%d net=$%.0f stress=$%.0f ns=%.2f max_units=%d"
        % (tag, n_trades, net, stress, metrics["ns"], metrics["max_open_units"]),
        flush=True,
    )
    return metrics


def _fmt(value: float) -> str:
    sign = "-" if value < 0 else ""
    return "%s$%s" % (sign, format(abs(value), ",.0f"))


def run(email: bool = False) -> Dict:
    HUB.mkdir(parents=True, exist_ok=True)
    _append_dsr()
    rid = begin_run(
        run_class="broker_like",
        variant_slug="usdjpy_asia_three_filter_p75_sizeup",
        instrument="USDJPY",
        hub_path=str(HUB.relative_to(REPO)),
        dsr_trial_id=DSR_ID,
        notes="Three-filter Asia A1 known answer plus hourly P75 3x size-up",
    )
    try:
        a1 = json.loads(A1_METRICS.read_text(encoding="utf-8"))
        a1_camp = pd.read_csv(A1_STATE / "campaigns.csv")
        a1_eq = pd.read_csv(A1_STATE / "equity_curve.csv")
        combined_camp = pd.read_csv(COMBINED)
        combined_eq = pd.read_csv(COMBINED_STATE / "equity_curve.csv")
        # Combined campaign nets in the P75 hub are already USD.
        if float(combined_camp["net_usd"].abs().median()) > 5000:
            combined_camp["net_usd"] = combined_camp["net_usd"] / JPY_USD
        a1_eq1 = _p75_sessions(UNFILTERED, 1) & set(pd.to_datetime(a1_camp["entry_ts"], utc=True).dt.tz_convert(NY).dt.strftime("%Y-%m-%d"))
        a1_ge1 = _p75_sessions(UNFILTERED, 0) & set(pd.to_datetime(a1_camp["entry_ts"], utc=True).dt.tz_convert(NY).dt.strftime("%Y-%m-%d"))
        comb_eq1 = _p75_sessions(COMBINED, 1)
        comb_ge1 = _p75_sessions(COMBINED, 0)

        rows = []
        for book, camp, eq, sessions, rule in (
            ("combined_archived", combined_camp, combined_eq, comb_eq1, "eq1"),
            ("combined_archived", combined_camp, combined_eq, comb_ge1, "ge1"),
            ("a1_three_filter", a1_camp, a1_eq, a1_eq1, "eq1"),
            ("a1_three_filter", a1_camp, a1_eq, a1_ge1, "ge1"),
        ):
            base = None
            for mult in LADDER:
                met = _scale_equity(eq, camp, sessions, mult)
                if base is None:
                    base = met
                rows.append(
                    {
                        "book": book,
                        "rule": rule,
                        "mult": mult,
                        "method": "mtm_scale",
                        "net_delta_usd": met["net_usd"] - base["net_usd"],
                        **met,
                    }
                )
                print(
                    "SCALE %s %s %.2fx net=$%.0f stress=$%.0f ns=%.2f"
                    % (book, rule, mult, met["net_usd"], met["stress_dd_usd"], met["ns"]),
                    flush=True,
                )
        scale = pd.DataFrame(rows)
        scale.to_csv(HUB / "mtm_scale_ladder.csv", index=False)

        print("loading Asia session bars", flush=True)
        source_cfg = _read_config(ASIA_SOURCE)
        sessions = list(map(str, source_cfg["regime_dates"]))
        bars = _load_bars(sessions)
        import csv
        import sys

        csv.field_size_limit(sys.maxsize)
        with (A1_STATE / "strategy_instances.csv").open(newline="", encoding="utf-8") as fh:
            a1_cfg = json.loads(next(csv.DictReader(fh))["config_json"])

        engine_rows = []
        for mult in (2, 3):
            tag = "a1_p75_eq1_%dx" % mult
            cfg = _size_cfg(a1_cfg, a1_eq1, mult)
            engine_rows.append(_engine_replay(tag, cfg, sessions, bars, max_contracts=7 * mult))
        engine = pd.DataFrame(engine_rows)
        engine.to_csv(HUB / "engine_sizeup.csv", index=False)

        base_scale = scale[(scale.book == "a1_three_filter") & (scale.rule == "eq1") & (scale.mult == 1.0)].iloc[0]
        eng3 = engine[engine.tag == "a1_p75_eq1_3x"].iloc[0]
        useful = bool(eng3["net_usd"] > float(a1["net_usd"]) and eng3["ns"] >= float(a1["ns"]))
        stance = (
            "SIZE-UP 3x raises net and holds stress N/S"
            if useful
            else "REJECT 3x size-up; net or stress N/S does not clear the three-filter baseline"
        )

        lines = [
            "# USDJPY Asia three-filter book and hourly P75 size-up",
            "",
            "Research only. No live, demo, daemon, or funding changes.",
            "",
            "## Broker-like three-filter baseline",
            "",
            "Yes. The causal Engine+PaperBroker A1 replay already is January skip + roll50 + shorts only when D-1 ADX >= 25.",
            "January and roll50 are the certified `S_3_1_3_flt` session list: 943 sessions, no January.",
            "A1: **%d campaigns / %s / stress %s / N/S %.2f**. Ledger `brl_626e5b6fc5f7`. 0 causality violations."
            % (int(a1["campaigns"]), _fmt(float(a1["net_usd"])), _fmt(float(a1["stress_dd_usd"])), float(a1["ns"])),
            "The archived combined January+roll50 tape is 861 / $178,142 / N/S 7.23. That is the book behind the earlier arithmetic table.",
            "",
            "## Mark-to-market size-up ladder",
            "",
            "Qualifying rule for the earlier table: exactly one hourly P75 candle.",
            "1x scale must recover the source tape. Combined 1x net should be about $178,142. A1 1x net should be about $215,739.",
            "",
            "| Book | Rule | Size | Qualifying N | Net | Delta | Stress DD | N/S | Peak units |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for rec in scale.itertuples(index=False):
            lines.append(
                "| %s | %s | %.2fx | %d | %s | %s | %s | %.2f | %.0f |"
                % (
                    rec.book,
                    rec.rule,
                    rec.mult,
                    rec.qualifying_n,
                    _fmt(rec.net_usd),
                    _fmt(rec.net_delta_usd),
                    _fmt(rec.stress_dd_usd),
                    rec.ns,
                    rec.peak_units,
                )
            )
        lines.extend(
            [
                "",
                "## Engine size-up on the three-filter book",
                "",
                "| Replay | N | Net | Stress DD | N/S | Max units | Peak notional | Refresh net | Causality |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
                "| A1 1x known answer | %d | %s | %s | %.2f | 7 | %s | %s | 0 |"
                % (
                    int(a1["campaigns"]),
                    _fmt(float(a1["net_usd"])),
                    _fmt(float(a1["stress_dd_usd"])),
                    float(a1["ns"]),
                    _fmt(_peak_notional(pd.read_csv(A1_STATE / "fills.csv"))),
                    _fmt(float(a1["refresh_net_usd"])),
                ),
            ]
        )
        for rec in engine.itertuples(index=False):
            lines.append(
                "| %s | %d | %s | %s | %.2f | %d | %s | %s | %d |"
                % (
                    rec.tag,
                    rec.n,
                    _fmt(rec.net_usd),
                    _fmt(rec.stress_dd_usd),
                    rec.ns,
                    rec.max_open_units,
                    _fmt(rec.peak_notional_usd),
                    _fmt(rec.refresh_net_usd),
                    rec.causality_violations,
                )
            )
        lines.extend(
            [
                "",
                "Peak notional uses USDJPY point value 1,000 per 1.0 price unit. Practice margin rate is account-specific.",
                "1x MTM scale check: A1 %s / stress %s." % (_fmt(float(base_scale["net_usd"])), _fmt(float(base_scale["stress_dd_usd"]))),
                "",
                "## Stance",
                "",
                "- Three-filter broker-like baseline: retain. It already exists as A1.",
                "- Hourly P75 3x size-up: %s." % stance,
                "- DSR `%s`. Ledger `%s`." % (DSR_ID, rid),
            ]
        )
        summary = "\n".join(lines) + "\n"
        (HUB / "SUMMARY.md").write_text(summary, encoding="utf-8")
        (HUB / "EMAIL.txt").write_text(summary, encoding="utf-8")
        (HUB / "RUN_COMPLETE.json").write_text(json.dumps({"complete": True, "stance": stance, "dsr_trial_id": DSR_ID}, indent=2) + "\n", encoding="utf-8")
        complete_run(
            rid,
            net_usd=float(eng3["net_usd"]),
            stress_dd_usd=float(eng3["stress_dd_usd"]),
            close_mtm_dd_usd=float(eng3["close_dd_usd"]),
            ns=float(eng3["ns"]),
            trades=int(eng3["n"]),
            units=int(eng3["units"]),
            equity_curve_path=Path(eng3["state_root"]) / "equity_curve.csv",
            notes=stance,
        )
        _mark_dsr("peek_complete")
        if email:
            send_email(subject="potions: USDJPY Asia three-filter P75 size-up complete", body=summary)
        return {"stance": stance}
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        _mark_dsr("peek_failed")
        if email:
            send_email(
                subject="potions: USDJPY Asia three-filter P75 size-up crashed",
                body="Hub: %s\n%s\n%s" % (HUB, exc, traceback.format_exc()),
            )
        raise


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    run(email=args.email)


if __name__ == "__main__":
    main()
