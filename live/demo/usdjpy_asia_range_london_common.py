"""USDJPY Asia-range London v2b — shared paper/OANDA demo helpers.

Promoted book: ``S_3_1_3`` + Jan blackout + shadow roll50 WR≥40% / PF≥1.
Plugin: ``v2b_scaleout`` with ``session_or_ranges`` (Asia 19:00–03:00 NY) and
``live/asia_range_shadow.py`` book updated after each London EOD.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytz

from ..asia_range_shadow import (
    append_shadow_campaign,
    campaigns_from_unit_trades,
    DEFAULT_SIZING_UNIT,
    latest_clear_roll_end,
    load_shadow_book,
    load_shadow_meta,
    mark_shadow_session_evaluated,
    save_shadow_book,
    seed_shadow_nets,
    shadow_observation_sessions,
)
from ..broker import DEFAULT_TICK_SIZE
from ..engine import Engine
from ..fx_v2b_london_ungated import resolve_book
from ..models import Bar, StrategyInstance, as_row, utc_now_iso
from ..notifications import NullNotificationSink
from ..oanda import (
    DEFAULT_PRIMARY_ACCOUNT,
    OandaApiClient,
    OandaBroker,
    OandaConfig,
    QuoteOneMinuteBarBuilder,
    bid_ask_from_event,
    mid_price_from_event,
    parse_oanda_ts,
)
from ..replay_realism import hardened_replay_engine_kwargs
from ..store import FlatFileStore
from ..verification import QuietPaperVerificationProvider, SpoofVerificationProvider
from . import DEMO_ROOT, demo_run_root, next_stream_backoff
from .oanda_daemon_reconcile import (
    containment_bootstrap,
    containment_note_activity,
    containment_on_reconnect,
    containment_poll,
    install_containment,
    oanda_broker_with_supervisor,
)

NY = pytz.timezone("America/New_York")
ASIA_START = dt_time(19, 0)
ASIA_END = dt_time(3, 0)
LONDON_OPEN = dt_time(3, 0)
EOD = dt_time(11, 59)
PROGRESS_HEARTBEAT_SECONDS = 300
SHADOW_DEFER_RETRY_SECONDS = 300
SHADOW_SIM_READY = dt_time(12, 1)
ACCOUNT_CHANGES_POLL_SECONDS = 2.0
MIN_ASIA_BARS = 180
BOOK = "S_3_1_3"
# Research book uses small integer qtys (7/3/1). OANDA units are 1:1 with those
# integers unless scaled — micro fills (~$0.07 on a 155‑pip winner) are hard to
# review. Live/paper demos size at 1 standard lot (100k units) per research unit.
LIVE_UNITS_PER_LOT = 100_000
# Review note: research ``net_usd`` = book_qty * Δprice * POINT_VALUES(USDJPY=1e5).
# Live OANDA $ ≈ (book_qty * LIVE_UNITS_PER_LOT) * Δprice / USDJPY_rate (JPY PnL→USD).
# Do not compare raw research nets to account balance moves without that conversion.
PERFORMANCE_REVIEW_SIZING_NOTE = (
    "Asia-range live size = S_3_1_3 lots (entry 7 / tp1 3 / tp2 1 × 100k OANDA units); "
    "OCO Long entries explicitly use the validated de-facto 0/0/7 runner-only ladder. "
    "Research hub nets use POINT_VALUES scaling and are not 1:1 with OANDA cash PnL; "
    "convert before performance reviews. Shadow/candle-sim stay on research book qtys."
)


def research_book_sizing(book: str = BOOK) -> Dict[str, int]:
    raw = resolve_book(book)
    return {
        "entry_qty": int(raw["entry_qty"]),
        "tp1_qty": int(raw["tp1_qty"]),
        "tp2_qty": int(raw["tp2_qty"]),
    }


def live_broker_sizing(book: str = BOOK, *, units_per_lot: int = LIVE_UNITS_PER_LOT) -> Dict[str, int]:
    """OANDA/paper order sizes: research book counts × standard-lot units."""
    base = research_book_sizing(book)
    u = int(units_per_lot)
    return {
        "entry_qty": int(base["entry_qty"]) * u,
        "tp1_qty": int(base["tp1_qty"]) * u,
        "tp2_qty": int(base["tp2_qty"]) * u,
        "units_per_lot": u,
        "book_entry_lots": int(base["entry_qty"]),
        "book_tp1_lots": int(base["tp1_qty"]),
        "book_tp2_lots": int(base["tp2_qty"]),
    }


TICK = 0.001


def _load_demo_env() -> Dict[str, str]:
    env = dict(os.environ)
    dotenv = DEMO_ROOT / ".env"
    if dotenv.exists() and not env.get("OANDA_TOKEN"):
        for line in dotenv.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return env


def oanda_config_from_env() -> OandaConfig:
    return OandaConfig.from_env(_load_demo_env())


@dataclass(frozen=True)
class AsiaRangeDemoSpec:
    instrument: str
    strategy_id: str
    run_dirname: str
    paper_only: bool
    oanda_routing: bool
    tick: float = TICK
    book: str = BOOK
    strategy_type: str = "v2b_scaleout"
    cli_command: str = ""


PAPER_SPEC = AsiaRangeDemoSpec(
    instrument="USDJPY",
    strategy_id="usdjpy_asia_range_london_S_3_1_3_flt_paper",
    run_dirname="usdjpy_asia_range_london_paper",
    paper_only=True,
    oanda_routing=False,
    cli_command="demo-usdjpy-asia-range-paper",
)

OANDA_SPEC = AsiaRangeDemoSpec(
    instrument="USDJPY",
    strategy_id="usdjpy_asia_range_london_S_3_1_3_flt_oanda",
    run_dirname="usdjpy_asia_range_london_oanda",
    paper_only=False,
    oanda_routing=True,
    cli_command="demo-usdjpy-asia-range-oanda",
)


def default_output_root(spec: AsiaRangeDemoSpec) -> Path:
    return demo_run_root(spec.run_dirname)


def state_root_for(output_root: Path) -> Path:
    return output_root / "state"


def progress_path(output_root: Path) -> Path:
    return output_root / "PROGRESS.log"


def run_meta_path(output_root: Path) -> Path:
    return output_root / "RUN_META.json"


def pidfile_path(output_root: Path) -> Path:
    return output_root / "pidfile"


def run_log_path(output_root: Path) -> Path:
    return output_root / "run.log"


def shadow_path(output_root: Path) -> Path:
    return output_root / "shadow_campaigns.json"


def campaign_parity_path(output_root: Path) -> Path:
    return output_root / "campaign_parity.csv"


_PARITY_FIELDS = (
    "session_date",
    "shadow_50_wr",
    "shadow_50_pf",
    "shadow_n",
    "decision",
    "reason",
    "realized_campaign_net",
    "next_shadow_n",
    "warmup",
    "logged_at",
)


def append_campaign_parity(output_root: Path, row: Dict[str, Any]) -> None:
    """Append one live-parity audit row (research tape comparable)."""
    import csv

    path = campaign_parity_path(output_root)
    output_root.mkdir(parents=True, exist_ok=True)
    write_header = not path.exists() or path.stat().st_size == 0
    payload = {k: row.get(k, "") for k in _PARITY_FIELDS}
    if not payload.get("logged_at"):
        payload["logged_at"] = datetime.now().isoformat(timespec="seconds")
    with path.open("a", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(_PARITY_FIELDS))
        if write_header:
            w.writeheader()
        w.writerow(payload)


def append_progress(output_root: Path, message: str) -> None:
    output_root.mkdir(parents=True, exist_ok=True)
    line = "[%s] %s" % (datetime.now().isoformat(timespec="seconds"), message)
    print(line, flush=True)
    with progress_path(output_root).open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


DEFAULT_SHADOW_SEED_WINDOW = 100


def ensure_shadow_seed(output_root: Path, *, window: int = DEFAULT_SHADOW_SEED_WINDOW) -> List[float]:
    path = shadow_path(output_root)
    existing = load_shadow_book(path)
    if existing:
        return existing
    nets = seed_shadow_nets(window=int(window))
    save_shadow_book(
        path,
        nets,
        meta={
            "seed": "usdjpy_v2b_asia_range_london_S_3_1_3 last%d" % int(window),
            "book": BOOK,
            "window": int(window),
        },
    )
    return nets


def reseed_shadow_from_research(
    output_root: Path,
    *,
    window: int = DEFAULT_SHADOW_SEED_WINDOW,
    roll_window: int = 50,
    min_wr: float = 0.40,
    min_pf: float = 1.0,
    end_idx: Optional[int] = None,
    after_nets: Optional[Sequence[float]] = None,
    prefer_clear_roll: bool = True,
) -> List[float]:
    """Replace live shadow book with a wider research seed.

    Default: last ``window`` campaigns ending at the latest research index whose
    trailing ``roll_window`` clears WR/PF (optionally after appending ``after_nets``,
    e.g. candle-sim backfills). Raw tape-tail last-N often still has a broken
    trailing-50, which leaves the live gate stuck after reseed.
    """
    all_nets = campaigns_from_unit_trades(DEFAULT_SIZING_UNIT)
    end = int(end_idx) if end_idx is not None else len(all_nets)
    if prefer_clear_roll and end_idx is None:
        found = latest_clear_roll_end(
            all_nets,
            window=int(roll_window),
            min_wr=float(min_wr),
            min_pf=float(min_pf),
            after=after_nets,
        )
        if found is not None:
            end = int(found)
    nets = seed_shadow_nets(window=int(window), end_idx=end)
    save_shadow_book(
        shadow_path(output_root),
        nets,
        meta={
            "seed": "usdjpy_v2b_asia_range_london_S_3_1_3 last%d_clear_roll%d" % (int(window), int(roll_window)),
            "book": BOOK,
            "window": int(window),
            "roll_window": int(roll_window),
            "research_end_idx": end,
            "research_tape_n": len(all_nets),
            "prefer_clear_roll": bool(prefer_clear_roll),
            "after_nets_n": len(list(after_nets or ())),
            "reseeded_at": utc_now_iso(),
        },
    )
    return nets


def _session_asia_or(output_root: Path, spec: AsiaRangeDemoSpec, sess: str) -> Optional[Tuple[float, float]]:
    """Read injected Asia H/L for ``sess`` from the live strategy_instances row."""
    store = FlatFileStore(state_root_for(output_root))
    rows = store.read_table("strategy_instances")
    for row in rows:
        if str(row.get("strategy_id") or "") != spec.strategy_id:
            continue
        try:
            cfg = json.loads(row.get("config_json") or "{}")
        except json.JSONDecodeError:
            return None
        raw = (cfg.get("session_or_ranges") or {}).get(sess)
        if not isinstance(raw, dict):
            return None
        try:
            return float(raw["high"]), float(raw["low"])
        except (KeyError, TypeError, ValueError):
            return None
    return None


def candle_sim_unfiltered_campaign_net(
    *,
    output_root: Path,
    spec: AsiaRangeDemoSpec,
    sess: str,
    asia_hi: float,
    asia_lo: float,
) -> Optional[float]:
    """EOD sit-out candle-sim: unfiltered S_3_1_3 on stored 1m bars (no broker orders).

    Advances the shadow book on skip days so the roll50 window cannot freeze.
    Returns campaign ``net_usd`` or None when bars/OR are insufficient / no trade.
    """
    import shutil
    import tempfile

    import pandas as pd

    bars = FlatFileStore(state_root_for(output_root)).read_bars(spec.instrument, "1m")
    if not bars:
        return None
    london_bars: List[Bar] = []
    seen_ts = set()
    for bar in bars:
        # Bars before 2026-10-22 were persisted twice; replay each minute once.
        if bar.ts in seen_ts:
            continue
        seen_ts.add(bar.ts)
        wall = parse_oanda_ts(bar.ts).astimezone(NY)
        if wall.date().isoformat() != sess:
            continue
        t = wall.timetz().replace(tzinfo=None)
        if t < LONDON_OPEN:
            continue
        # Keep through EOD flatten bar.
        if t > dt_time(12, 5):
            continue
        london_bars.append(bar)
    if len(london_bars) < 30:
        return None

    sizing = research_book_sizing(spec.book)
    sid = "%s_candle_sim_%s" % (spec.strategy_id, sess.replace("-", ""))
    tmp = Path(tempfile.mkdtemp(prefix="asia_candle_sim_", dir=str(output_root)))
    try:
        store = FlatFileStore(tmp, defer_table_writes=True)
        store.ensure()
        payload = {
            "mode": "oco_then_reverse",
            "entry_qty": sizing["entry_qty"],
            "tp1_qty": sizing["tp1_qty"],
            "tp2_qty": sizing["tp2_qty"],
            "tick_size": spec.tick,
            "rth_start": "03:00",
            "or_end": "03:00",
            "or_bars": 1,
            "eod_cutoff": "11:59",
            "use_regime_filter": False,
            "prior_opposite_only": False,
            "clock": "asia_range_london",
            "asia_window": "19:00-03:00",
            "session_or_ranges": {
                sess: {"high": float(asia_hi), "low": float(asia_lo), "source": "candle_sim"}
            },
            # Unfiltered — shadow must match research tape construction.
            "skip_entry_months": [],
            "shadow_roll_window": 0,
            "record_levels": False,
            "paper_only": True,
            "oanda_routing": False,
            "signal_price": "mid",
            "fill_price": "bid_ask",
            "suppress_alerts": True,
            "book": spec.book,
            "variant": "candle_sim_unfiltered",
        }
        store.write_table(
            "strategy_instances",
            [
                as_row(
                    StrategyInstance(
                        strategy_id=sid,
                        strategy_type=spec.strategy_type,
                        version="v1",
                        instrument=spec.instrument,
                        broker_instrument=spec.instrument,
                        account_mode="paper",
                        enabled=True,
                        timeframes="1m",
                        max_contracts=int(sizing["entry_qty"]),
                        max_open_orders=64,
                        config_json=json.dumps(payload, sort_keys=True),
                    )
                )
            ],
        )
        DEFAULT_TICK_SIZE.setdefault(spec.instrument, spec.tick)
        engine = Engine(
            store=store,
            persist_bars=False,
            persist_health=False,
            tick_size={spec.instrument: spec.tick},
            notification_sink=NullNotificationSink(),
            verification_provider=QuietPaperVerificationProvider(),
            emit_order_alerts=False,
            broker_log_events=False,
            broker_persist_modifications=False,
            **hardened_replay_engine_kwargs(slippage_ticks=0.0, spread_model=None),
        )
        for bar in london_bars:
            engine.process_bar(bar)
        # Engine/PaperBroker does not write unit_trades.csv (research replay audit does).
        # Prefer unit_trades when present; else derive research-scale net from fills /
        # realized_pnl so sit-out days still advance the shadow book.
        unit_path = tmp / "unit_trades.csv"
        if unit_path.exists():
            ut = pd.read_csv(unit_path)
            if not ut.empty and "net_usd" in ut.columns:
                if "entry_ts" in ut.columns:
                    ut["entry_ts"] = pd.to_datetime(ut["entry_ts"], utc=True)
                    today = ut[
                        ut["entry_ts"].dt.tz_convert("America/New_York").dt.date.astype(str) == sess
                    ]
                else:
                    today = ut
                if not today.empty:
                    if "trade_id" in today.columns:
                        return float(today.groupby("trade_id")["net_usd"].sum().sum())
                    return float(today["net_usd"].sum())
        return _campaign_net_from_candle_sim_store(store, instrument=spec.instrument)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _campaign_net_from_candle_sim_store(store: FlatFileStore, *, instrument: str) -> Optional[float]:
    """Research-scale campaign net from a candle-sim PaperBroker store.

    Research ``unit_trades.net_usd`` is ``qty * price_delta * POINT_VALUES`` (JPY-like
    units for USDJPY). PaperBroker ``realized_pnl`` is ``qty * price_delta`` only —
    multiply by ``POINT_VALUES`` so appended shadow nets stay on the seed scale.
    """
    from ..replay_audit import POINT_VALUES

    fills = list(store.read_table("fills") or [])
    if not fills:
        return None
    pv = float(POINT_VALUES.get(str(instrument).upper()) or 1.0)
    realized = 0.0
    for row in store.read_table("positions") or []:
        if str(row.get("instrument") or "").upper() != str(instrument).upper():
            continue
        try:
            realized += float(row.get("realized_pnl") or 0.0)
        except (TypeError, ValueError):
            continue
    if abs(realized) > 1e-12:
        return float(realized) * pv

    # Fallback FIFO if realized was not persisted.
    lots: List[Tuple[str, float, float]] = []
    net = 0.0
    saw_exit = False
    for row in fills:
        inst = str(row.get("instrument") or "").upper()
        if inst and inst != str(instrument).upper():
            continue
        side = str(row.get("side") or "").lower()
        reason = str(row.get("reason") or "").lower()
        try:
            qty = abs(float(row.get("quantity") or 0.0))
            px = float(row.get("price") or 0.0)
        except (TypeError, ValueError):
            continue
        if qty <= 0 or px <= 0 or side not in {"buy", "sell"}:
            continue
        if reason == "entry" or not lots:
            if reason == "entry" or (not lots and reason not in {"tp1", "tp2", "eod_close", "stop", "target"}):
                lots.append((side, qty, px))
                continue
        saw_exit = True
        remain = qty
        while remain > 1e-12 and lots:
            open_side, open_qty, open_px = lots[0]
            take = min(remain, open_qty)
            sign = 1.0 if open_side == "buy" else -1.0
            net += sign * (px - open_px) * take * pv
            open_qty -= take
            remain -= take
            if open_qty <= 1e-12:
                lots.pop(0)
            else:
                lots[0] = (open_side, open_qty, open_px)
    if not saw_exit:
        return None
    return float(net)


def backfill_shadow_campaigns(
    *,
    output_root: Path,
    spec: AsiaRangeDemoSpec,
    start_session: str,
    end_session: str,
) -> Dict[str, Any]:
    """Repair missing live shadow observations from stored bars, idempotently."""
    rows = FlatFileStore(state_root_for(output_root)).read_table("strategy_instances")
    ranges: Dict[str, Any] = {}
    for row in rows:
        if str(row.get("strategy_id") or "") != spec.strategy_id:
            continue
        try:
            cfg = json.loads(row.get("config_json") or "{}")
        except json.JSONDecodeError:
            cfg = {}
        ranges = dict(cfg.get("session_or_ranges") or {})
        break

    path = shadow_path(output_root)
    evaluated = set((load_shadow_meta(path) or {}).get("evaluated_sessions") or [])
    report: Dict[str, Any] = {
        "start_session": start_session,
        "end_session": end_session,
        "before_n": len(load_shadow_book(path)),
        "appended": [],
        "no_campaign": [],
        "missing_range": [],
        "already_evaluated": [],
    }
    for sess in sorted(d for d in ranges if start_session <= d <= end_session):
        if sess in evaluated:
            report["already_evaluated"].append(sess)
            continue
        raw = ranges.get(sess) or {}
        try:
            asia_hi = float(raw["high"])
            asia_lo = float(raw["low"])
        except (KeyError, TypeError, ValueError):
            report["missing_range"].append(sess)
            continue
        net = candle_sim_unfiltered_campaign_net(
            output_root=output_root,
            spec=spec,
            sess=sess,
            asia_hi=asia_hi,
            asia_lo=asia_lo,
        )
        if net is None:
            mark_shadow_session_evaluated(
                path,
                sess,
                source="stored_bars_backfill",
                outcome="no_campaign",
            )
            report["no_campaign"].append(sess)
        else:
            append_shadow_campaign(
                path,
                net,
                session_date=sess,
                source="stored_bars_backfill",
            )
            report["appended"].append({"session_date": sess, "net_usd": float(net)})
        evaluated.add(sess)
    report["after_n"] = len(load_shadow_book(path))
    report["advanced_by"] = report["after_n"] - report["before_n"]
    return report

def strategy_config_payload(spec: AsiaRangeDemoSpec, output_root: Path) -> Dict[str, Any]:
    # Broker orders: lots. Shadow/candle-sim keep research book qtys separately.
    sizing = live_broker_sizing(spec.book)
    research = research_book_sizing(spec.book)
    nets = ensure_shadow_seed(output_root)
    return {
        "mode": "oco_then_reverse",
        "entry_qty": sizing["entry_qty"],
        "tp1_qty": sizing["tp1_qty"],
        "tp2_qty": sizing["tp2_qty"],
        "oco_long_runner_only": True,
        "units_per_lot": sizing["units_per_lot"],
        "book_entry_lots": sizing["book_entry_lots"],
        "book_tp1_lots": sizing["book_tp1_lots"],
        "book_tp2_lots": sizing["book_tp2_lots"],
        "research_entry_qty": research["entry_qty"],
        "research_tp1_qty": research["tp1_qty"],
        "research_tp2_qty": research["tp2_qty"],
        "performance_review_sizing_note": PERFORMANCE_REVIEW_SIZING_NOTE,
        "tick_size": spec.tick,
        "rth_start": "03:00",
        "or_end": "03:00",
        "or_bars": 1,
        "eod_cutoff": "11:59",
        "use_regime_filter": False,
        "prior_opposite_only": False,
        "clock": "asia_range_london",
        "asia_window": "19:00-03:00",
        "session_or_ranges": {},
        "skip_entry_months": [1],
        "shadow_roll_window": 50,
        "shadow_min_wr": 0.40,
        "shadow_min_pf": 1.0,
        "shadow_campaigns_seed": nets,
        "shadow_campaigns_path": str(shadow_path(output_root)),
        "record_levels": True,
        "paper_only": spec.paper_only,
        "oanda_routing": spec.oanda_routing,
        "signal_price": "mid",
        "fill_price": "bid_ask" if spec.paper_only else "oanda",
        "book": spec.book,
        "variant": "skip_months+roll50_wr40_pf1+oco_long_runner_only",
    }


def write_run_meta(output_root: Path, *, spec: AsiaRangeDemoSpec, config: OandaConfig) -> Dict[str, Any]:
    payload = strategy_config_payload(spec, output_root)
    meta = {
        "started_at": utc_now_iso(),
        "pid": os.getpid(),
        "hostname": socket.gethostname(),
        "strategy_id": spec.strategy_id,
        "strategy_type": spec.strategy_type,
        "instrument": spec.instrument,
        "oanda_instrument": config.symbol_for(spec.instrument),
        "book": spec.book,
        "variant": "skip_months+roll50_wr40_pf1",
        "skip_entry_months": [1],
        "shadow_roll_window": 50,
        "shadow_min_wr": 0.40,
        "shadow_min_pf": 1.0,
        "entry_qty": payload["entry_qty"],
        "tp1_qty": payload["tp1_qty"],
        "tp2_qty": payload["tp2_qty"],
        "units_per_lot": payload.get("units_per_lot"),
        "book_entry_lots": payload.get("book_entry_lots"),
        "performance_review_sizing_note": PERFORMANCE_REVIEW_SIZING_NOTE,
        "account_mode": "paper",
        "oanda_routing": spec.oanda_routing,
        "allow_live_routing": False,
        "oanda_env": config.env,
        "oanda_account_id": config.account_id or DEFAULT_PRIMARY_ACCOUNT,
        "output_root": str(output_root),
        "state_root": str(state_root_for(output_root)),
        "tracker": "USDJPY Asia-range London S_3_1_3 filtered N/S 7.23",
        "hub": "live/state/fx_v2b_asia_range_london_usdjpy_filters",
        "note": (
            "Asia OR 19:00-03:00 → arm London 03:00 → flatten 11:59; Jan skip + shadow roll50. "
            + PERFORMANCE_REVIEW_SIZING_NOTE
        ),
    }
    output_root.mkdir(parents=True, exist_ok=True)
    run_meta_path(output_root).write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return meta


def bootstrap_store(output_root: Path, spec: AsiaRangeDemoSpec) -> FlatFileStore:
    store = FlatFileStore(state_root_for(output_root))
    store.ensure()
    payload = strategy_config_payload(spec, output_root)
    # Preserve Asia OR history across daemon restarts / size-ups.
    try:
        for row in store.read_table("strategy_instances") or []:
            if str(row.get("strategy_id") or "") != spec.strategy_id:
                continue
            prev = json.loads(row.get("config_json") or "{}")
            ranges = prev.get("session_or_ranges") or {}
            if isinstance(ranges, dict) and ranges:
                payload["session_or_ranges"] = dict(ranges)
            break
    except Exception:
        pass
    store.upsert_row(
        "strategy_instances",
        "strategy_id",
        as_row(
            StrategyInstance(
                strategy_id=spec.strategy_id,
                strategy_type=spec.strategy_type,
                version="v1",
                instrument=spec.instrument,
                broker_instrument=spec.instrument,
                account_mode="paper",
                enabled=True,
                timeframes="1m",
                max_contracts=int(payload["entry_qty"]),
                max_open_orders=64,
                config_json=json.dumps(payload, sort_keys=True),
            )
        ),
    )
    return store


def build_engine(store: FlatFileStore, *, spec: AsiaRangeDemoSpec, config: Optional[OandaConfig] = None, client: Optional[OandaApiClient] = None) -> Engine:
    DEFAULT_TICK_SIZE.setdefault(spec.instrument, spec.tick)
    if spec.oanda_routing:
        assert config is not None and client is not None
        broker = oanda_broker_with_supervisor(
            store,
            config=config,
            client=client,
            strategy_id=spec.strategy_id,
            instrument=spec.instrument,
            allow_live_routing=False,
        )
        return Engine(
            store=store,
            broker=broker,
            persist_bars=True,
            persist_health=True,
            tick_size={spec.instrument: spec.tick},
            verification_provider=SpoofVerificationProvider(store),
            emit_order_alerts=True,
            broker_log_events=True,
            broker_persist_modifications=True,
        )
    return Engine(
        store=store,
        persist_bars=True,
        persist_health=True,
        tick_size={spec.instrument: spec.tick},
        verification_provider=SpoofVerificationProvider(store),
        emit_order_alerts=True,
        broker_log_events=True,
        broker_persist_modifications=True,
        **hardened_replay_engine_kwargs(slippage_ticks=0.0, spread_model=None),
    )


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(x) for x in obj]
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)


class AsiaRangeRunner:
    """Stream quotes, build Asia H/L overnight, arm v2b at London open."""

    def __init__(
        self,
        *,
        spec: AsiaRangeDemoSpec,
        output_root: Optional[Path] = None,
        config: Optional[OandaConfig] = None,
        client: Optional[OandaApiClient] = None,
    ):
        self.spec = spec
        self.output_root = Path(output_root) if output_root is not None else default_output_root(spec)
        self.output_root.mkdir(parents=True, exist_ok=True)
        self.config = config or oanda_config_from_env()
        self.store = bootstrap_store(self.output_root, spec)
        self.client = client or OandaApiClient(config=self.config, store=self.store)
        self.engine = build_engine(self.store, spec=spec, config=self.config, client=self.client)
        self.builder_1m = QuoteOneMinuteBarBuilder(
            spec.instrument,
            source="oanda_asia_range_%s" % ("paper" if spec.paper_only else "oanda"),
        )
        self._last_progress_at = 0.0
        self._last_changes_poll_at = 0.0
        self.ticks_logged = 0
        self.bars_1m = 0
        self.fills_from_oanda = 0
        self.stop_requested = False
        self._asia_hi: Optional[float] = None
        self._asia_lo: Optional[float] = None
        self._asia_bars = 0
        self._asia_session: Optional[date] = None  # London session date this Asia window feeds
        self._injected_session: Optional[str] = None
        self._shadow_done_session: Optional[str] = None
        self._shadow_defer_session: Optional[str] = None
        self._shadow_retry_at = 0.0
        self._shadow_alarm_session: Optional[str] = None
        self._shadow_count_at_inject = len(load_shadow_book(shadow_path(self.output_root)))
        self.containment = None
        if spec.oanda_routing:
            install_containment(
                self,
                instrument=spec.instrument,
                strategy_id=spec.strategy_id,
                strategy_type=spec.strategy_type,
                entry_qty=float(strategy_config_payload(spec, self.output_root).get("entry_qty") or 0),
            )

    def request_stop(self, *_args: Any) -> None:
        self.stop_requested = True

    def bootstrap_reconcile(self) -> None:
        broker = self.engine.broker
        if isinstance(broker, OandaBroker):
            try:
                broker.register_authority_strategy(self.spec.strategy_id)
                broker.reconcile_from_account_details()
                append_progress(
                    self.output_root,
                    "OANDA reconcile lastTransactionID=%s open_orders=%d positions=%d"
                    % (
                        broker.last_transaction_id,
                        len(broker.reconcile_orders()),
                        len([p for p in broker.reconcile_positions() if p.quantity != 0]),
                    ),
                )
            except Exception as exc:
                append_progress(self.output_root, "WARN reconcile_from_account_details failed: %s" % exc)
        containment_bootstrap(self, append_progress_fn=append_progress)

    def maybe_poll_changes(self, *, force: bool = False) -> None:
        if not self.spec.oanda_routing:
            return
        now = time.time()
        if (not force) and (now - self._last_changes_poll_at < ACCOUNT_CHANGES_POLL_SECONDS):
            return
        self._last_changes_poll_at = now
        from .oanda_v2b_ungated_common import poll_account_changes

        n = poll_account_changes(self.engine, self.client, instrument=self.spec.instrument)
        if n:
            self.fills_from_oanda += n
            append_progress(
                self.output_root,
                "OANDA fills applied n=%d total=%d" % (n, self.fills_from_oanda),
            )
        containment_poll(self, append_progress_fn=append_progress)

    def _london_session_for_asia_ts(self, wall: datetime) -> date:
        """Asia [19:00, 03:00) feeds the London calendar date at/after 03:00."""
        if wall.timetz().replace(tzinfo=None) >= ASIA_START:
            return wall.date() + timedelta(days=1)
        return wall.date()

    def _in_asia_window(self, wall: datetime) -> bool:
        t = wall.timetz().replace(tzinfo=None)
        return t >= ASIA_START or t < ASIA_END

    def _update_asia_range(self, wall: datetime, high: float, low: float) -> None:
        sess = self._london_session_for_asia_ts(wall)
        if self._asia_session != sess:
            self._asia_session = sess
            self._asia_hi = None
            self._asia_lo = None
            self._asia_bars = 0
            self._injected_session = None
        if not self._in_asia_window(wall):
            return
        self._asia_bars += 1
        self._asia_hi = high if self._asia_hi is None else max(self._asia_hi, high)
        self._asia_lo = low if self._asia_lo is None else min(self._asia_lo, low)

    def _maybe_inject_session_or(self, wall: datetime) -> None:
        if self._asia_session is None or self._asia_hi is None or self._asia_lo is None:
            return
        if self._asia_hi <= self._asia_lo or self._asia_bars < MIN_ASIA_BARS:
            return
        sess = self._asia_session.isoformat()
        if self._injected_session == sess:
            return
        # Inject once we reach London open for that session.
        if wall.date() != self._asia_session:
            return
        if wall.timetz().replace(tzinfo=None) < LONDON_OPEN:
            return
        rows = self.store.read_table("strategy_instances")
        if not rows:
            return
        row = dict(rows[0])
        try:
            cfg = json.loads(row.get("config_json") or "{}")
        except json.JSONDecodeError:
            cfg = {}
        ranges = dict(cfg.get("session_or_ranges") or {})
        ranges[sess] = {
            "high": float(self._asia_hi),
            "low": float(self._asia_lo),
            "asia_bars": int(self._asia_bars),
            "asia_window": "19:00-03:00",
        }
        cfg["session_or_ranges"] = ranges
        # Refresh shadow seed from file so overnight EOD appends are visible.
        cfg["shadow_campaigns_seed"] = load_shadow_book(shadow_path(self.output_root))
        row["config_json"] = json.dumps(cfg, sort_keys=True)
        self.store.upsert_row("strategy_instances", "strategy_id", row)
        plugin = self.engine.manager.plugins.get(self.spec.strategy_id)
        if plugin is not None:
            plugin.config["session_or_ranges"] = ranges
            plugin.config["shadow_campaigns_seed"] = cfg["shadow_campaigns_seed"]
            plugin.config["shadow_campaigns_path"] = str(shadow_path(self.output_root))
            st = dict(plugin.state or {})
            st["shadow_campaigns"] = list(cfg["shadow_campaigns_seed"])
            plugin.state = st
            if hasattr(plugin, "_commit_state"):
                try:
                    plugin._commit_state(st)
                except Exception:
                    pass
        self._injected_session = sess
        self._shadow_count_at_inject = len(cfg["shadow_campaigns_seed"])
        append_progress(
            self.output_root,
            "asia_or injected session=%s hi=%.3f lo=%.3f bars=%d" % (sess, self._asia_hi, self._asia_lo, self._asia_bars),
        )
        self._log_parity_decision(sess, plugin)

    def _log_parity_decision(self, sess: str, plugin: Any) -> None:
        """Log skip/take + shadow WR/PF at London inject (live-parity audit)."""
        try:
            if plugin is None or not hasattr(plugin, "session_gate_decision"):
                return
            decision = plugin.session_gate_decision(sess, dict(plugin.state or {}))
            append_campaign_parity(
                self.output_root,
                {
                    "session_date": sess,
                    "shadow_50_wr": "%.4f" % float(decision.get("shadow_50_wr") or 0.0),
                    "shadow_50_pf": "%.4f" % float(decision.get("shadow_50_pf") or 0.0),
                    "shadow_n": int(decision.get("shadow_n") or 0),
                    "decision": decision.get("decision") or "",
                    "reason": decision.get("reason") or "",
                    "realized_campaign_net": "",
                    "next_shadow_n": "",
                    "warmup": "1" if decision.get("warmup") else "0",
                },
            )
            append_progress(
                self.output_root,
                "parity session=%s decision=%s reason=%s wr=%.3f pf=%.3f n=%d"
                % (
                    sess,
                    decision.get("decision"),
                    decision.get("reason"),
                    float(decision.get("shadow_50_wr") or 0.0),
                    float(decision.get("shadow_50_pf") or 0.0),
                    int(decision.get("shadow_n") or 0),
                ),
            )
        except Exception as exc:
            append_progress(self.output_root, "parity log failed session=%s: %s" % (sess, exc))

    def _maybe_append_shadow_from_live(self, wall: datetime) -> None:
        """After London EOD, append today's unfiltered campaign net into the shadow book.

        Every day uses the same unfiltered candle-sim on stored 1m bars. The OANDA
        daemon does not create research ``unit_trades.csv``; waiting for that file
        froze the roll-50 book on all taken sessions.
        """
        if wall.timetz().replace(tzinfo=None) < SHADOW_SIM_READY:
            return
        sess = wall.date().isoformat()
        if self._shadow_done_session == sess:
            return
        if self._shadow_defer_session == sess and time.monotonic() < self._shadow_retry_at:
            return
        try:
            decision = "unknown"
            plugin = self.engine.manager.plugins.get(self.spec.strategy_id)
            if plugin is not None and hasattr(plugin, "session_gate_decision"):
                try:
                    decision = str(
                        (plugin.session_gate_decision(sess, dict(plugin.state or {})) or {}).get("decision")
                        or "unknown"
                    )
                except Exception:
                    decision = "unknown"

            path = shadow_path(self.output_root)
            if sess in shadow_observation_sessions(path):
                self._shadow_done_session = sess
                return
            before_n = len(load_shadow_book(path))
            asia = _session_asia_or(self.output_root, self.spec, sess)
            if asia is None and self._asia_hi is not None and self._asia_lo is not None:
                asia = (float(self._asia_hi), float(self._asia_lo))
            if asia is None:
                self._send_shadow_hard_alarm(
                    sess,
                    reason="missing Asia OR after shadow deadline",
                    before_n=before_n,
                    after_n=before_n,
                )
                self._shadow_defer_session = sess
                self._shadow_retry_at = time.monotonic() + SHADOW_DEFER_RETRY_SECONDS
                return

            net = candle_sim_unfiltered_campaign_net(
                output_root=self.output_root,
                spec=self.spec,
                sess=sess,
                asia_hi=asia[0],
                asia_lo=asia[1],
            )
            source = "candle_sim_unfiltered"
            if net is None:
                has_fills = self._session_has_broker_fills(sess)
                if has_fills:
                    self._send_shadow_hard_alarm(
                        sess,
                        reason="broker fills exist but unfiltered candle-sim produced no observation",
                        before_n=before_n,
                        after_n=before_n,
                    )
                mark_shadow_session_evaluated(
                    path,
                    sess,
                    source=source,
                    outcome="no_campaign",
                )
                append_progress(
                    self.output_root,
                    "shadow evaluated session=%s no_campaign decision=%s broker_fills=%s n=%d"
                    % (sess, decision, has_fills, before_n),
                )
                append_campaign_parity(
                    self.output_root,
                    {
                        "session_date": sess,
                        "decision": "eod",
                        "reason": "candle_sim_no_campaign",
                        "next_shadow_n": before_n,
                    },
                )
                self._shadow_done_session = sess
                return

            nets = append_shadow_campaign(
                path,
                net,
                session_date=sess,
                source=source,
            )
            if len(nets) <= before_n:
                self._send_shadow_hard_alarm(
                    sess,
                    reason="shadow observation count failed to advance after campaign simulation",
                    before_n=before_n,
                    after_n=len(nets),
                )
            # Keep plugin state in sync with the shadow file (gate reloads file first).
            plugin = self.engine.manager.plugins.get(self.spec.strategy_id)
            if plugin is not None:
                st = dict(getattr(plugin, "state", None) or {})
                st["shadow_campaigns"] = list(nets)
                plugin.state = st
                try:
                    self.store.upsert_row(
                        "strategy_state",
                        "strategy_id",
                        {
                            "strategy_id": self.spec.strategy_id,
                            "state_json": json.dumps(st, separators=(",", ":")),
                            "updated_at": utc_now_iso(),
                        },
                    )
                except Exception:
                    pass
            append_progress(
                self.output_root,
                "shadow append session=%s net=%.2f source=%s decision=%s n=%d"
                % (sess, net, source, decision, len(nets)),
            )
            append_campaign_parity(
                self.output_root,
                {
                    "session_date": sess,
                    "shadow_50_wr": "",
                    "shadow_50_pf": "",
                    "shadow_n": "",
                    "decision": "eod",
                    "reason": source or "realized",
                    "realized_campaign_net": "%.4f" % float(net),
                    "next_shadow_n": len(nets),
                    "warmup": "",
                },
            )
            self._shadow_done_session = sess
        except Exception as exc:
            append_progress(self.output_root, "shadow append failed session=%s: %s" % (sess, exc))
            self._send_shadow_hard_alarm(
                sess,
                reason="shadow append exception: %s" % exc,
                before_n=len(load_shadow_book(shadow_path(self.output_root))),
                after_n=len(load_shadow_book(shadow_path(self.output_root))),
            )

    def _session_has_broker_fills(self, sess: str) -> bool:
        import pandas as pd

        path = state_root_for(self.output_root) / "fills.csv"
        if not path.exists():
            return False
        try:
            df = pd.read_csv(path, usecols=["ts"])
            if df.empty:
                return False
            ts = pd.to_datetime(df["ts"], utc=True)
            return bool((ts.dt.tz_convert("America/New_York").dt.date.astype(str) == sess).any())
        except Exception:
            return False

    def _send_shadow_hard_alarm(self, sess: str, *, reason: str, before_n: int, after_n: int) -> None:
        if self._shadow_alarm_session == sess:
            return
        self._shadow_alarm_session = sess
        payload = {
            "event": "shadow_observation_frozen_alarm",
            "session_date": sess,
            "strategy_id": self.spec.strategy_id,
            "reason": reason,
            "before_n": int(before_n),
            "after_n": int(after_n),
        }
        self.store.append_event("reconciliation_events", payload)
        append_progress(
            self.output_root,
            "HARD ALARM shadow observation frozen session=%s n=%d->%d reason=%s"
            % (sess, before_n, after_n, reason),
        )
        try:
            from ..notify_email import send_resend_email

            send_resend_email(
                subject="potions HARD ALARM: Asia shadow observation frozen [%s]" % sess,
                body="\n".join(
                    [
                        "strategy_id=%s" % self.spec.strategy_id,
                        "session=%s" % sess,
                        "shadow_count=%d -> %d" % (before_n, after_n),
                        "reason=%s" % reason,
                        "state=%s" % shadow_path(self.output_root),
                    ]
                ),
            )
        except BaseException as exc:
            self.store.append_event(
                "reconciliation_events",
                {"event": "shadow_alarm_email_error", "session_date": sess, "error": str(exc)},
            )

    def on_price_tick(
        self,
        *,
        bid: float,
        ask: float,
        mid: Optional[float],
        ts: str,
        quantity: float = 0.0,
        raw: Optional[Dict[str, Any]] = None,
    ) -> List[Bar]:
        mid_px = float(mid) if mid is not None else (float(bid) + float(ask)) / 2.0
        wall = parse_oanda_ts(ts).astimezone(NY)
        day = wall.date().isoformat()
        payload = {
            "type": "price",
            "instrument": self.spec.instrument,
            "oanda_instrument": self.config.symbol_for(self.spec.instrument),
            "bid": bid,
            "ask": ask,
            "mid": mid_px,
            "spread": float(ask) - float(bid),
            "quantity": quantity,
            "event_ts": ts,
        }
        if raw:
            payload["raw"] = _jsonable(raw)
        self.store.append_event("fx_ticks/%s" % day, payload)
        self.ticks_logged += 1
        containment_note_activity(self)

        completed: List[Bar] = []
        for bar_1m in self.builder_1m.on_quote(bid=float(bid), ask=float(ask), mid=mid_px, quantity=quantity, ts=ts):
            self.bars_1m += 1
            self._update_asia_range(parse_oanda_ts(bar_1m.ts).astimezone(NY), float(bar_1m.high), float(bar_1m.low))
            self._maybe_inject_session_or(parse_oanda_ts(bar_1m.ts).astimezone(NY))
            self.engine.process_bar(bar_1m)
            completed.append(bar_1m)
        self.maybe_poll_changes()
        self._maybe_append_shadow_from_live(wall)
        self._maybe_heartbeat()
        return completed

    def flush(self) -> List[Bar]:
        out: List[Bar] = []
        for bar_1m in self.builder_1m.flush():
            self.bars_1m += 1
            self._update_asia_range(parse_oanda_ts(bar_1m.ts).astimezone(NY), float(bar_1m.high), float(bar_1m.low))
            self._maybe_inject_session_or(parse_oanda_ts(bar_1m.ts).astimezone(NY))
            self.engine.process_bar(bar_1m)
            out.append(bar_1m)
        return out

    def _maybe_heartbeat(self) -> None:
        now = time.time()
        if now - self._last_progress_at < PROGRESS_HEARTBEAT_SECONDS:
            return
        self._last_progress_at = now
        open_positions = [
            p for p in self.engine.broker.reconcile_positions() if float(getattr(p, "quantity", 0) or 0) != 0
        ]
        append_progress(
            self.output_root,
            "heartbeat ticks=%d bars_1m=%d orders=%d open_positions=%d asia_bars=%d book=%s"
            % (
                self.ticks_logged,
                self.bars_1m,
                len(self.engine.broker.reconcile_orders()),
                len(open_positions),
                self._asia_bars,
                self.spec.book,
            ),
        )


def pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def read_pid(output_root: Path) -> Optional[int]:
    path = pidfile_path(output_root)
    if not path.exists():
        return None
    try:
        return int(path.read_text(encoding="utf-8").strip().splitlines()[0])
    except Exception:
        return None


def status_daemon(output_root: Path, *, spec: AsiaRangeDemoSpec) -> int:
    pid = read_pid(output_root)
    alive = bool(pid and pid_is_alive(pid))
    meta = {}
    if run_meta_path(output_root).exists():
        try:
            meta = json.loads(run_meta_path(output_root).read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    print(
        "pid=%s alive=%s started_at=%s state=%s routing=%s book=%s"
        % (
            pid,
            alive,
            meta.get("started_at"),
            state_root_for(output_root),
            spec.oanda_routing,
            spec.book,
        )
    )
    return 0 if alive else 1


def stop_daemon(output_root: Path) -> int:
    pid = read_pid(output_root)
    if not pid:
        print("no pidfile")
        return 1
    if not pid_is_alive(pid):
        pidfile_path(output_root).unlink(missing_ok=True)
        print("stale pidfile removed")
        return 0
    os.kill(pid, signal.SIGTERM)
    for _ in range(40):
        if not pid_is_alive(pid):
            break
        time.sleep(0.25)
    pidfile_path(output_root).unlink(missing_ok=True)
    print("stopped pid=%s" % pid)
    return 0


def spawn_daemon(*, spec: AsiaRangeDemoSpec, output_root: Path, max_ticks: int = 0, oanda_config_path: str = "") -> int:
    output_root.mkdir(parents=True, exist_ok=True)
    existing = read_pid(output_root)
    if existing and pid_is_alive(existing):
        print("already running pid=%s" % existing)
        return 1
    cmd = [
        sys.executable,
        "-m",
        "potions.live.cli",
        spec.cli_command,
        "--output-root",
        str(output_root),
    ]
    if max_ticks:
        cmd.extend(["--max-ticks", str(max_ticks)])
    if oanda_config_path:
        cmd.extend(["--oanda-config", oanda_config_path])
    logf = run_log_path(output_root).open("a", encoding="utf-8")
    child_env = _load_demo_env()
    child_env["PYTHONPATH"] = "/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
    proc = __import__("subprocess").Popen(
        cmd,
        stdout=logf,
        stderr=logf,
        start_new_session=True,
        cwd=str(Path(__file__).resolve().parents[2]),
        env=child_env,
    )
    pidfile_path(output_root).write_text("%s\n" % proc.pid, encoding="utf-8")
    append_progress(output_root, "spawned daemon pid=%s cmd=%s" % (proc.pid, " ".join(cmd)))
    print("spawned pid=%s" % proc.pid)
    try:
        import time as _time

        from potions.live.demo.singleton import sync_pid_registry

        _time.sleep(1.0)
        inv = sync_pid_registry(output_root=output_root, reason="daemon-spawn:%s" % spec.cli_command)
        print("PID registry: %s (%d books)" % (inv.get("path"), len(inv.get("books") or {})))
    except Exception as exc:  # noqa: BLE001
        print("PID registry sync warning: %s" % exc)
    return 0


def run_stream_loop(
    *,
    spec: AsiaRangeDemoSpec,
    output_root: Optional[Path] = None,
    config: Optional[OandaConfig] = None,
    max_ticks: int = 0,
    reconnect_initial_seconds: float = 2.0,
    reconnect_max_seconds: float = 60.0,
) -> int:
    from .oanda_v2b_ungated_common import (
        _interruptible_sleep,
        _log_stream_error,
        _price_levels,
        _remove_pidfile,
    )
    from .singleton import EXIT_REFUSED, claim_runtime

    cfg = config or oanda_config_from_env()
    cfg.validate_for_network()
    if str(cfg.env).lower() != "practice":
        root = Path(output_root) if output_root is not None else default_output_root(spec)
        append_progress(root, "REFUSING non-practice OANDA_ENV=%s" % cfg.env)
        return 2

    root = Path(output_root) if output_root is not None else default_output_root(spec)
    if not claim_runtime(
        strategy_id=spec.strategy_id,
        output_root=root,
        account_id=str(cfg.account_id or ""),
        instrument=spec.instrument,
        routes_orders=bool(spec.oanda_routing),
    ):
        return EXIT_REFUSED
    # Foreground smoke against the same output_root must not steal/delete a live daemon's pidfile.
    existing_pid = read_pid(root)
    own_pidfile = not (existing_pid and existing_pid != os.getpid() and pid_is_alive(existing_pid))
    meta = write_run_meta(root, spec=spec, config=cfg)
    runner = AsiaRangeRunner(spec=spec, output_root=root, config=cfg)
    runner.bootstrap_reconcile()
    if own_pidfile:
        pidfile_path(root).write_text(str(os.getpid()) + "\n", encoding="utf-8")
    else:
        append_progress(
            root,
            "pidfile owned by live pid=%s; this process (%s) will not claim or remove it"
            % (existing_pid, os.getpid()),
        )
    append_progress(
        root,
        "STARTED %s book=%s routing=%s account=%s state=%s pid=%s"
        % (spec.strategy_id, spec.book, spec.oanda_routing, cfg.account_id, state_root_for(root), os.getpid()),
    )
    append_progress(
        root,
        "RUN_META %s"
        % json.dumps(
            {k: meta[k] for k in ("started_at", "book", "variant", "oanda_env", "oanda_routing") if k in meta},
            sort_keys=True,
        ),
    )

    signal.signal(signal.SIGINT, runner.request_stop)
    signal.signal(signal.SIGTERM, runner.request_stop)

    client = runner.client
    oanda_name = cfg.symbol_for(spec.instrument)
    price_ticks = 0
    reconnect_attempt = 0
    backoff = float(reconnect_initial_seconds)
    exit_code = 0

    try:
        while not runner.stop_requested:
            reconnect_attempt += 1
            append_progress(
                root,
                "Opening pricing stream attempt=%d instrument=%s host=%s account=%s snapshot=True"
                % (reconnect_attempt, oanda_name, cfg.stream_hostname(), cfg.account_id),
            )
            try:
                response = client.pricing_stream([oanda_name], snapshot=True)
                status = int(getattr(response, "status", 0) or 0)
                if status != 200:
                    raise RuntimeError(
                        "pricing stream HTTP status=%s reason=%s"
                        % (response.status, getattr(response, "reason", ""))
                    )
            except Exception as open_exc:
                _log_stream_error(
                    root,
                    runner.store,
                    stage="stream_open",
                    exc=open_exc,
                    extra={"attempt": reconnect_attempt, "backoff_seconds": backoff},
                )
                if runner.stop_requested:
                    break
                append_progress(root, "RECONNECT sleeping %.1fs after stream_open failure" % backoff)
                _interruptible_sleep(runner, backoff)
                backoff = next_stream_backoff(backoff, reconnect_max_seconds, open_exc)
                continue

            append_progress(root, "STREAM connected attempt=%d status=200" % reconnect_attempt)
            containment_on_reconnect(runner, append_progress_fn=append_progress)
            backoff = float(reconnect_initial_seconds)
            session_ticks = 0
            try:
                for msg_type, msg in response.parts():
                    if runner.stop_requested:
                        break
                    if msg_type == "pricing.PricingHeartbeat" or getattr(msg, "type", None) == "HEARTBEAT":
                        containment_note_activity(runner)
                        runner._maybe_heartbeat()
                        continue
                    event = {
                        "instrument": getattr(msg, "instrument", oanda_name),
                        "time": getattr(msg, "time", utc_now_iso()),
                        "bids": _price_levels(getattr(msg, "bids", None)),
                        "asks": _price_levels(getattr(msg, "asks", None)),
                        "closeoutBid": getattr(msg, "closeoutBid", None),
                        "closeoutAsk": getattr(msg, "closeoutAsk", None),
                    }
                    bid, ask = bid_ask_from_event(event)
                    mid = mid_price_from_event(event)
                    if bid is None or ask is None:
                        if mid is None:
                            continue
                        half = spec.tick * 5.0
                        bid = mid - half
                        ask = mid + half
                    ts = str(event.get("time") or utc_now_iso())
                    try:
                        runner.on_price_tick(
                            bid=float(bid), ask=float(ask), mid=mid, ts=ts, quantity=0.0, raw=event
                        )
                    except Exception as tick_exc:
                        _log_stream_error(
                            root,
                            runner.store,
                            stage="tick_handle",
                            exc=tick_exc,
                            extra={"event_ts": ts},
                        )
                        continue
                    session_ticks += 1
                    price_ticks += 1
                    if max_ticks and price_ticks >= max_ticks:
                        append_progress(root, "max_ticks=%d reached; stopping" % max_ticks)
                        runner.request_stop()
                        break
            except Exception as stream_exc:
                _log_stream_error(
                    root,
                    runner.store,
                    stage="stream_read",
                    exc=stream_exc,
                    extra={"attempt": reconnect_attempt, "session_ticks": session_ticks, "total_ticks": price_ticks},
                )
                if runner.stop_requested:
                    break
                append_progress(root, "RECONNECT sleeping %.1fs after stream_read failure" % backoff)
                _interruptible_sleep(runner, backoff)
                backoff = next_stream_backoff(backoff, reconnect_max_seconds, stream_exc)
                continue

            if runner.stop_requested:
                break
            append_progress(
                root,
                "WARN stream ended without error attempt=%d session_ticks=%d; reconnecting in %.1fs"
                % (reconnect_attempt, session_ticks, backoff),
            )
            _interruptible_sleep(runner, backoff)
            backoff = next_stream_backoff(backoff, reconnect_max_seconds)
    except Exception as fatal_exc:
        _log_stream_error(root, runner.store, stage="fatal", exc=fatal_exc)
        exit_code = 1
    finally:
        runner.flush()
        append_progress(
            root,
            "STOPPED ticks=%d bars_1m=%d reconnect_attempts=%d"
            % (price_ticks, runner.bars_1m, reconnect_attempt),
        )
        if own_pidfile:
            cur = read_pid(root)
            if cur is None or cur == os.getpid():
                _remove_pidfile(root)
    return exit_code
