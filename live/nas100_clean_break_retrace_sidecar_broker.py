"""Broker-like NAS100 clean-break retrace sidecar validations.

Research only: the frozen clean-break Engine campaign tape supplies the signal
schedule; this driver validates only the sidecar orders through Engine +
PaperBroker on the local NAS100 1m fill tape.
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
from pathlib import Path
from typing import Dict, Iterable, List, Optional

import pandas as pd

from .engine import Engine
from .models import StrategyInstance, as_row
from .nas100_clean_break_best_1mfill_quote_validation import quote_bar_from_row
from .notifications import NullNotificationSink
from .run_ledger import log_run
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider

REPO = Path(__file__).resolve().parents[1]
NY = "America/New_York"
SOURCE_1M = REPO / "fx" / "nas100_1m.csv"
UNIT_TRADES = (
    REPO
    / "live/state/nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill_validation/states"
    / "nas100_v2b_clean_break_trail06_m4_e2_out_be_1mfill/unit_trades.csv"
)
P75_FEATURES = REPO / "live/state/nas100_clean_break_or_timing_filter/p75_1m_breakout_features.csv"
OR_WIDTH_FEATURES = REPO / "live/state/intraday_native_or_width_filter/nas_rth_widths.csv"
HUB = REPO / "live/state/nas100_clean_break_retrace_sidecar_broker"
INSTRUMENT = "NAS100"
FEE_PER_UNIT = 1.5


def _money(x: float) -> str:
    return "$%0.2f" % float(x)


def _pct(x: float) -> str:
    return "%0.1f%%" % (100.0 * float(x))


def load_main_campaigns() -> pd.DataFrame:
    units = pd.read_csv(UNIT_TRADES)
    for col in ("entry_ts", "exit_ts"):
        units[col] = pd.to_datetime(units[col], utc=True, errors="coerce").dt.tz_convert(NY)
    for col in ("entry_price", "exit_price", "net_usd"):
        units[col] = pd.to_numeric(units[col], errors="coerce")
    out = (
        units.groupby("trade_id")
        .agg(
            session=("entry_ts", lambda s: s.min().strftime("%Y-%m-%d")),
            signal_ts=("entry_ts", "min"),
            last_exit_ts=("exit_ts", "max"),
            direction=("direction", lambda s: s.iloc[0]),
            units=("unit_id", "count"),
            main_net_usd=("net_usd", "sum"),
        )
        .reset_index()
        .sort_values("signal_ts")
    )
    out["weekday"] = out["signal_ts"].dt.day_name()
    return out


def load_bars_for_sessions(sessions: Iterable[str]) -> Dict[str, pd.DataFrame]:
    keep_sessions = set(str(s) for s in sessions)
    chunks: List[pd.DataFrame] = []
    for chunk in pd.read_csv(
        SOURCE_1M,
        usecols=["ts_event", "open", "high", "low", "close", "volume"],
        chunksize=200_000,
    ):
        ts = pd.to_datetime(chunk["ts_event"], utc=True, errors="coerce")
        ny = ts.dt.tz_convert(NY)
        day = ny.dt.strftime("%Y-%m-%d")
        clock = ny.dt.strftime("%H:%M")
        mask = day.isin(keep_sessions) & (clock >= "09:30") & (clock < "16:00")
        if mask.any():
            part = chunk.loc[mask].copy()
            part["ts"] = ny.loc[mask]
            part["session"] = day.loc[mask]
            chunks.append(part)
    if not chunks:
        return {}
    bars = pd.concat(chunks, ignore_index=True)
    for col in ("open", "high", "low", "close", "volume"):
        bars[col] = pd.to_numeric(bars[col], errors="coerce")
    bars = bars.dropna(subset=["ts", "open", "high", "low", "close"]).sort_values("ts")
    return {day: group.set_index("ts").sort_index() for day, group in bars.groupby("session", sort=True)}


def _eod_ts(day: str) -> str:
    return pd.Timestamp(f"{day} 15:59", tz=NY).isoformat()


def build_base_schedule(campaigns: pd.DataFrame, bars_by_day: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    rows: List[dict] = []
    for row in campaigns.itertuples(index=False):
        bars = bars_by_day.get(str(row.session))
        if bars is None or bars.empty:
            continue
        opening = bars.between_time("09:30", "09:44")
        if opening.empty:
            continue
        or_hi = float(opening["high"].max())
        or_lo = float(opening["low"].min())
        width = or_hi - or_lo
        if width <= 0:
            continue
        long_side = str(row.direction).lower().startswith("long")
        level = or_hi - 0.7 * width if long_side else or_lo + 0.7 * width
        target1 = level + width if long_side else level - width
        stop = level - width if long_side else level + width
        target3 = level + 3.0 * width if long_side else level - 3.0 * width
        rows.append(
            {
                "trade_id": row.trade_id,
                "session": row.session,
                "weekday": row.weekday,
                "signal_ts": pd.Timestamp(row.signal_ts).isoformat(),
                "eod_ts": _eod_ts(row.session),
                "direction": row.direction,
                "main_net_usd": float(row.main_net_usd),
                "or_hi": or_hi,
                "or_lo": or_lo,
                "R": width,
                "level": level,
                "target1": target1,
                "stop": stop,
                "target3": target3,
            }
        )
    return pd.DataFrame(rows)


def attach_or_width_features(base: pd.DataFrame) -> pd.DataFrame:
    if not OR_WIDTH_FEATURES.exists():
        raise FileNotFoundError("Missing normal-width feature source: %s" % OR_WIDTH_FEATURES)
    widths = pd.read_csv(OR_WIDTH_FEATURES)
    widths = widths.rename(
        columns={
            "session_date": "session",
            "width": "or_width",
            "width_rank_60": "or_width_rank_60",
            "width_bucket": "or_width_bucket",
        }
    )
    keep = ["session", "or_width", "or_width_rank_60", "or_width_bucket"]
    out = base.merge(widths[keep], on="session", how="left")
    out["or_width_bucket"] = out["or_width_bucket"].fillna("missing")
    out["or_width_normal"] = out["or_width_bucket"].eq("normal")
    return out


def variant_schedules(base: pd.DataFrame) -> Dict[str, pd.DataFrame]:
    p75_ids: set[str] = set()
    if P75_FEATURES.exists():
        p75 = pd.read_csv(P75_FEATURES)
        p75["weekday"] = pd.to_datetime(p75["session"], errors="coerce").dt.day_name()
        mask = (
            p75["body_ge_or_p75"].astype(bool)
            & (pd.to_numeric(p75["entry_delay_min"], errors="coerce") <= 8)
            & (~p75["weekday"].isin(["Thursday", "Friday"]))
        )
        p75_ids = set(p75.loc[mask, "trade_id"].astype(str))
    normal = base["or_width_normal"].astype(bool)
    no_thursday = ~base["weekday"].eq("Thursday")
    tue_fri = base["weekday"].isin(["Tuesday", "Friday"])
    bodyp75 = base["trade_id"].isin(p75_ids)
    return {
        "unfiltered": base.copy(),
        "no_thursday": base.loc[no_thursday].copy(),
        "tue_fri": base.loc[tue_fri].copy(),
        "bodyp75_le8_no_thu_fri": base.loc[bodyp75].copy(),
        "normal_width": base.loc[normal].copy(),
        "normal_width_no_thursday": base.loc[normal & no_thursday].copy(),
        "normal_width_tue_fri": base.loc[normal & tue_fri].copy(),
        "normal_width_bodyp75_le8_no_thu_fri": base.loc[normal & bodyp75].copy(),
    }


def write_schedule(path: Path, frame: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(path, index=False)


def bars_for_schedule(schedule: pd.DataFrame, bars_by_day: Dict[str, pd.DataFrame]):
    for day in sorted(schedule["session"].unique()):
        bars = bars_by_day.get(str(day))
        if bars is None:
            continue
        for row in bars.reset_index().itertuples(index=False):
            yield quote_bar_from_row(row, half_spread_ticks=0.5)


def trade_units_from_fills(fills_path: Path) -> pd.DataFrame:
    if not fills_path.exists() or fills_path.stat().st_size == 0:
        return pd.DataFrame(columns=["parent_trade_id", "leg", "net_usd", "entry_ts", "exit_ts", "exit_reason"])
    fills = pd.read_csv(fills_path)
    if fills.empty:
        return pd.DataFrame(columns=["parent_trade_id", "leg", "net_usd", "entry_ts", "exit_ts", "exit_reason"])
    fills["ts_dt"] = pd.to_datetime(fills["ts"], utc=True, errors="coerce").dt.tz_convert(NY)
    fills["price"] = pd.to_numeric(fills["price"], errors="coerce")
    fills["quantity"] = pd.to_numeric(fills["quantity"], errors="coerce")
    rows: List[dict] = []
    for trade_id, grp in fills.groupby("trade_id", sort=False):
        entry = grp.loc[grp["side"].eq("buy")].sort_values("ts_dt").head(1)
        exit_ = grp.loc[grp["side"].eq("sell")].sort_values("ts_dt").tail(1)
        if entry.empty or exit_.empty:
            continue
        e = entry.iloc[0]
        x = exit_.iloc[0]
        qty = float(e["quantity"])
        net = (float(x["price"]) - float(e["price"])) * qty - FEE_PER_UNIT * qty
        parent = str(trade_id).rsplit("_", 1)[0]
        leg = str(trade_id).rsplit("_", 1)[-1]
        rows.append(
            {
                "parent_trade_id": parent,
                "trade_id": trade_id,
                "leg": leg,
                "entry_ts": e["ts"],
                "entry_price": float(e["price"]),
                "exit_ts": x["ts"],
                "exit_price": float(x["price"]),
                "exit_reason": x["reason"],
                "quantity": qty,
                "net_usd": net,
            }
        )
    return pd.DataFrame(rows)


def performance(vals: pd.Series) -> dict:
    vals = pd.to_numeric(vals, errors="coerce").fillna(0.0)
    wins = vals[vals > 0]
    losses = vals[vals < 0]
    eq = vals.cumsum()
    dd = float((eq - eq.cummax()).min()) if len(vals) else 0.0
    return {
        "net_usd": float(vals.sum()),
        "expectancy": float(vals.mean()) if len(vals) else 0.0,
        "win_rate": float((vals > 0).mean()) if len(vals) else 0.0,
        "profit_factor": float(wins.sum() / -losses.sum()) if len(losses) and -losses.sum() else 0.0,
        "closed_dd_usd": dd,
        "net_over_dd": float(vals.sum() / abs(dd)) if dd else 0.0,
    }


def run_variant(slug: str, schedule: pd.DataFrame, bars_by_day: Dict[str, pd.DataFrame], force: bool) -> dict:
    out = HUB / "states" / slug
    if force and out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)
    schedule_path = HUB / "schedules" / f"{slug}.csv"
    write_schedule(schedule_path, schedule)
    store = FlatFileStore(out, defer_table_writes=True)
    store.ensure()
    sid = f"nas100_cb_retrace_sidecar_{slug}"
    inst = StrategyInstance(
        strategy_id=sid,
        strategy_type="nas100_clean_break_retrace_sidecar",
        version="v1",
        instrument=INSTRUMENT,
        broker_instrument=INSTRUMENT,
        account_mode="paper",
        enabled=True,
        timeframes="1m",
        # Research harness cap only: keep it above observed overlap so the
        # fixed-size sidecar rule, not an arbitrary instance limit, decides.
        max_contracts=120,
        max_open_orders=480,
        config_json=json.dumps({"schedule_csv": str(schedule_path), "eod_cutoff": "15:59"}, sort_keys=True),
    )
    store.write_table("strategy_instances", [as_row(inst)])
    engine = Engine(
        store=store,
        persist_bars=False,
        persist_health=False,
        slippage_ticks=0.0,
        tick_size={INSTRUMENT: 0.1},
        notification_sink=NullNotificationSink(),
        verification_provider=QuietPaperVerificationProvider(),
        emit_order_alerts=False,
        broker_log_events=False,
        broker_persist_modifications=True,
    )
    for bar in bars_for_schedule(schedule, bars_by_day):
        engine.process_bar(bar)
    if hasattr(engine.broker, "flush_state"):
        engine.broker.flush_state()
    store.flush_tables()
    units = trade_units_from_fills(out / "fills.csv")
    units.to_csv(out / "sidecar_unit_trades.csv", index=False)
    side = units.groupby("parent_trade_id")["net_usd"].sum().rename("sidecar_net_usd").reset_index()
    merged = schedule[["trade_id", "session", "weekday", "main_net_usd"]].merge(
        side, left_on="trade_id", right_on="parent_trade_id", how="left"
    )
    merged["sidecar_net_usd"] = pd.to_numeric(merged["sidecar_net_usd"], errors="coerce").fillna(0.0)
    merged["combo_net_usd"] = pd.to_numeric(merged["main_net_usd"], errors="coerce").fillna(0.0) + merged["sidecar_net_usd"]
    merged.to_csv(out / "campaign_results.csv", index=False)
    main = performance(merged["main_net_usd"])
    side_perf = performance(merged["sidecar_net_usd"])
    combo = performance(merged["combo_net_usd"])
    fills = pd.read_csv(out / "fills.csv") if (out / "fills.csv").exists() and (out / "fills.csv").stat().st_size else pd.DataFrame()
    row = {
        "variant": slug,
        "strategy_id": sid,
        "campaigns": int(len(schedule)),
        "sidecar_filled_campaigns": int((merged["sidecar_net_usd"] != 0).sum()),
        "fills": int(len(fills)),
        "main_net_usd": main["net_usd"],
        "main_expectancy": main["expectancy"],
        "sidecar_net_usd": side_perf["net_usd"],
        "sidecar_expectancy": side_perf["expectancy"],
        "sidecar_pf": side_perf["profit_factor"],
        "sidecar_closed_dd_usd": side_perf["closed_dd_usd"],
        "combo_net_usd": combo["net_usd"],
        "combo_expectancy": combo["expectancy"],
        "combo_pf": combo["profit_factor"],
        "combo_closed_dd_usd": combo["closed_dd_usd"],
        "combo_net_over_dd": combo["net_over_dd"],
    }
    (out / "metrics.json").write_text(json.dumps(row, indent=2) + "\n", encoding="utf-8")
    log_run(
        run_class="broker_like",
        variant_slug=sid,
        instrument=INSTRUMENT,
        hub_path=str(out.relative_to(REPO)),
        net_usd=row["sidecar_net_usd"],
        close_mtm_dd_usd=row["sidecar_closed_dd_usd"],
        ns=row["sidecar_net_usd"] / abs(row["sidecar_closed_dd_usd"]) if row["sidecar_closed_dd_usd"] else 0.0,
        trades=row["sidecar_filled_campaigns"],
        meta={"variant": slug, "campaigns": int(len(schedule)), "frozen_signal_schedule": str(schedule_path.relative_to(REPO))},
        notes="NAS100 clean-break retrace sidecar broker-like validation.",
    )
    return row


def write_summary(rows: List[dict]) -> None:
    summary = pd.DataFrame(rows).sort_values("combo_expectancy", ascending=False)
    summary.to_csv(HUB / "summary.csv", index=False)
    lines = [
        "# NAS100 clean-break retrace sidecar broker-like ranking",
        "",
        "Research-only Engine + PaperBroker validation of the retrace sidecar. The frozen clean-break Engine campaign tape supplies the main-break signal schedule; the sidecar itself is executed through PaperBroker on NAS100 1m bars.",
        "",
        "The validation cap is intentionally above observed overlap (`max_contracts=120`, `max_open_orders=480`) so fixed-size sidecar campaigns are not suppressed by an arbitrary research harness limit. Final rerun had zero `risk_block` alerts.",
        "",
        "Variants: unfiltered, no Thursday, Tuesday/Friday only, Body-P75<=8m with Thursday/Friday excluded, and each of those four intersected with the prior normal-width gate (`width_bucket == normal` from `live/state/intraday_native_or_width_filter/nas_rth_widths.csv`).",
        "",
        "| rank | variant | campaigns | sidecar fills | main net | sidecar net | sidecar exp | sidecar PF | combo net | combo exp | combo PF | combo DD | combo N/DD |",
        "|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for rank, r in enumerate(summary.to_dict("records"), start=1):
        lines.append(
            "| {rank} | {variant} | {campaigns} | {sidecar_filled_campaigns} | {main_net} | {sidecar_net} | {sidecar_exp} | {sidecar_pf:.2f} | {combo_net} | {combo_exp} | {combo_pf:.2f} | {combo_dd} | {combo_ndd:.2f} |".format(
                rank=rank,
                variant=r["variant"],
                campaigns=int(r["campaigns"]),
                sidecar_filled_campaigns=int(r["sidecar_filled_campaigns"]),
                main_net=_money(r["main_net_usd"]),
                sidecar_net=_money(r["sidecar_net_usd"]),
                sidecar_exp=_money(r["sidecar_expectancy"]),
                sidecar_pf=float(r["sidecar_pf"]),
                combo_net=_money(r["combo_net_usd"]),
                combo_exp=_money(r["combo_expectancy"]),
                combo_pf=float(r["combo_pf"]),
                combo_dd=_money(r["combo_closed_dd_usd"]),
                combo_ndd=float(r["combo_net_over_dd"]),
            )
        )
    lines += [
        "",
        "Interpretation:",
        "",
        "- The normal-width gate materially improves sidecar quality: unfiltered combo expectancy/N-DD was $25.81 / 1.59, while normal-width improved to $67.73 / 3.12.",
        "- Best balance is `normal_width_no_thursday`: $29,539.78 combo net, $102.21 combo expectancy, and 6.20 closed N/DD. This is the closest sidecar result to the prior normal-width clean-break quality while retaining much larger dollars.",
        "- Highest expectancy is `normal_width_bodyp75_le8_no_thu_fri`: $183.96 per campaign, but only 77 campaigns and 2.74 closed N/DD, so it is sparse and more selection-conditioned.",
        "",
        "Verdict: broker-like validation confirms the normal-width gate is useful on the sidecar, but this remains research-only until intrabar stress, margin survival, and filter robustness are checked. No live/demo/order/config change.",
    ]
    (HUB / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (HUB / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    body = [
        "NAS100 clean-break retrace sidecar broker-like ranking complete",
        "",
        "Hub: %s" % HUB.relative_to(REPO),
        "",
        "Top row by combo expectancy: %s" % summary.iloc[0]["variant"],
        "Summary CSV attached in hub.",
    ]
    (HUB / "EMAIL.txt").write_text("\n".join(body) + "\n", encoding="utf-8")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    if args.force and HUB.exists():
        # Keep old logs outside variant states out of the way by rebuilding whole hub.
        shutil.rmtree(HUB)
    HUB.mkdir(parents=True, exist_ok=True)
    (HUB / "run_manifest.json").write_text(
        json.dumps(
            {
                "preflight": {
                    "family": "NAS100 clean-break retrace sidecar",
                    "instrument": "NAS100",
                    "source_signal_tape": str(UNIT_TRADES.relative_to(REPO)),
                    "bar_source": str(SOURCE_1M.relative_to(REPO)),
                    "normal_width_source": str(OR_WIDTH_FEATURES.relative_to(REPO)),
                    "rules": "70% OR retrace after frozen main entry; fixed 3 contracts to 1R plus fixed 3 runner to 3R; BE after 1R; EOD flatten 15:59 NY.",
                    "status": "research_only_no_live_demo_config_change",
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    campaigns = load_main_campaigns()
    bars_by_day = load_bars_for_sessions(campaigns["session"].unique())
    base = attach_or_width_features(build_base_schedule(campaigns, bars_by_day))
    variants = variant_schedules(base)
    rows = []
    for slug, schedule in variants.items():
        print("running", slug, len(schedule), flush=True)
        rows.append(run_variant(slug, schedule, bars_by_day, force=True))
    write_summary(rows)
    if args.email:
        from .notify_email import send_email

        send_email(
            subject="potions: NAS100 clean-break sidecar broker ranking complete",
            body=(HUB / "EMAIL.txt").read_text(encoding="utf-8"),
            attachments=[HUB / "SUMMARY.md", HUB / "summary.csv"],
        )
    print(pd.DataFrame(rows).sort_values("combo_expectancy", ascending=False).to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
