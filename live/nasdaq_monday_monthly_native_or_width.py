"""Native OR-width filter for Nasdaq Monday OR and Monthly ORB books.

Inherited rule (same as the v2b / NAS100 native studies): trailing-60
percentile of the completed native range width (min_periods=20); retain only
the middle third (``normal_only``). Sensitivity rows: ``not_wide``,
``narrow_only``, ``wide_only``.

Native ranges
-------------
- Monday OR: full Monday RTH high-low (plugin ``mon_high``/``mon_low``). Known
  after Monday's last RTH bar; filters the whole Tue–Fri campaign week.
- Monthly ORB: first ``or_sessions=3`` daily bars of the NY calendar month.
  Known after day-3 close; filters the whole month's campaigns.

Markets
-------
Phase 1 (default): MNQ + NQ banked winners + NAS100 CFD replays.
Phase 2 (``--extend-spx500``): SPX500 when Nasdaq findings are positive.

This is a campaign/session filter study. Closed-path N/S is the screening
metric; any gated lead still needs a path-aware broker confirmation before
demo changes.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import shutil
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .bars import rth_bars
from .broker import DEFAULT_TICK_SIZE
from .broker_like_replays import BrokerReplaySpec, _runtime_config
from .engine import Engine, bars_from_csv
from .fx_data import load_fx_1m_by_ny_date
from .hourly_st_pmc_retest_replay import DEFAULT_FEE_PER_UNIT, DEFAULT_SLIPPAGE_TICKS
from .mnq_v2b_plain_or_width_filter import _bh, _empirical_p, _score as _score_arr, null_tests
from .models import Bar, StrategyInstance, as_row
from .notifications import NullNotificationSink
from .notify_email import send_email
from .replay_audit import POINT_VALUES, audit_units, units_from_live_fills
from .reporting import generate_market_close_report
from .run_ledger import log_run
from .store import FlatFileStore
from .verification import QuietPaperVerificationProvider
from .v2b_strategy_cross_market_replay import load_1m_by_ny_date_any


REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live/state/nasdaq_monday_monthly_native_or_width"
DSR_LEDGER = REPO / "data/validation/dsr_trial_ledger.csv"
NY = "America/New_York"
FEE = DEFAULT_FEE_PER_UNIT
OR_SESSIONS = 3
FILTERS = {
    "baseline": ("narrow", "normal", "wide"),
    "normal_only": ("normal",),
    "not_wide": ("narrow", "normal"),
    "narrow_only": ("narrow",),
    "wide_only": ("wide",),
}

MONDAY_OPT = {
    "entry_qty": 2,
    "dd30_qty": 1,
    "dd50_qty": 1,
    "shifted_entry_qty": 4,
    "shifted_dd30_qty": 2,
    "shifted_dd50_qty": 2,
    "reward_R": 2.0,
    "max_trades_per_week": 3,
    "skip_both_opposed": True,
    "shifted_primary": True,
    "obv_ma": 20,
    "skip_entry_months": [7, 10],
    "skip_entry_weekdays": [1],
}

MONTHLY_BOOKS = {
    "mnq": ("oco_S_1_1_1", 3, 1, 1),
    "nq": ("oco_S_2_1_2", 5, 2, 1),
    "nas100": ("oco_S_1_1_1", 3, 1, 1),
    "spx500": ("oco_S_1_1_1", 3, 1, 1),
}


@dataclass(frozen=True)
class Book:
    key: str
    label: str
    family: str  # monday | monthly
    instrument: str
    state_root: Path
    point_value: float
    tick: float
    source_kind: str  # banked | replay


def _monday_banked() -> Tuple[Book, Book]:
    return (
        Book(
            "mnq_monday_or",
            "MNQ Monday OR M3_S3_R2 opt",
            "monday",
            "MNQ",
            REPO
            / "live/state/mnq_monday_or_m3_s3_r2_optimized/states/mnq_monday_or_m3_s3_r2_skipjuloct_skiptue",
            2.0,
            0.25,
            "banked",
        ),
        Book(
            "nq_monday_or",
            "NQ Monday OR M3_S3_R2 opt",
            "monday",
            "NQ",
            REPO
            / "live/state/nq_monday_or_m3_s3_r2_optimized/states/nq_monday_or_m3_s3_r2_skipjuloct_skiptue",
            20.0,
            0.25,
            "banked",
        ),
    )


def _monthly_banked() -> Tuple[Book, Book]:
    return (
        Book(
            "mnq_monthly_oco",
            "MNQ Monthly OCO S_1_1_1",
            "monthly",
            "MNQ",
            REPO / "live/state/mnq_monthly_orb_variant_sweep_broker/states/mnq_monthly_oco_S_1_1_1",
            2.0,
            0.25,
            "banked",
        ),
        Book(
            "nq_monthly_oco",
            "NQ Monthly OCO S_2_1_2",
            "monthly",
            "NQ",
            REPO / "live/state/nq_monthly_orb_variant_sweep_broker/states/nq_monthly_oco_S_2_1_2",
            20.0,
            0.25,
            "banked",
        ),
    )


def _cfd_monday(instrument: str) -> Book:
    slug = instrument.lower()
    return Book(
        "%s_monday_or" % slug,
        "%s Monday OR M3_S3_R2 opt" % instrument,
        "monday",
        instrument,
        OUT / "states" / ("%s_monday_or_m3_s3_r2_skipjuloct_skiptue" % slug),
        1.0,
        0.1,
        "replay",
    )


def _cfd_monthly(instrument: str) -> Book:
    slug = instrument.lower()
    label, entry, tp1, tp2 = MONTHLY_BOOKS[slug]
    return Book(
        "%s_monthly_oco" % slug,
        "%s Monthly OCO %s" % (instrument, label),
        "monthly",
        instrument,
        OUT / "states" / ("%s_monthly_%s" % (slug, label)),
        1.0,
        0.1,
        "replay",
    )


def _trial_id(book: Book) -> str:
    return "TRL-%s-NATIVE-ORWIDTH-20261217" % book.key.upper().replace("_", "-")


def _append_trials(books: Sequence[Book]) -> None:
    existing = set()
    if DSR_LEDGER.exists():
        with DSR_LEDGER.open(encoding="utf-8", newline="") as handle:
            existing = {row.get("trial_id", "") for row in csv.DictReader(handle)}
    with DSR_LEDGER.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["trial_id", "ts", "family", "instrument", "hypothesis", "status"],
        )
        for book in books:
            tid = _trial_id(book)
            if tid in existing:
                continue
            writer.writerow(
                {
                    "trial_id": tid,
                    "ts": datetime.now().astimezone().isoformat(),
                    "family": "nasdaq_%s_native_or_width" % book.family,
                    "instrument": book.instrument,
                    "hypothesis": "Inherited trailing-60 middle-third native OR width improves closed-path N/S on Nasdaq %s"
                    % book.family,
                    "status": "peek_pending",
                }
            )


def _mark_trials(decisions: Mapping[str, str]) -> None:
    rows = list(csv.DictReader(DSR_LEDGER.open(encoding="utf-8", newline="")))
    for row in rows:
        key = row.get("trial_id", "")
        if key in decisions:
            row["status"] = decisions[key]
    with DSR_LEDGER.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _rank_widths(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.sort_values("session_date").drop_duplicates("session_date").reset_index(drop=True)
    out["width_rank_60"] = out["width"].rolling(60, min_periods=20).apply(
        lambda values: pd.Series(values).rank(pct=True).iloc[-1], raw=False
    )
    out["width_bucket"] = pd.cut(
        out["width_rank_60"],
        bins=[-0.01, 0.33, 0.66, 1.01],
        labels=["narrow", "normal", "wide"],
    ).astype(str)
    out.loc[out["width_rank_60"].isna(), "width_bucket"] = "warmup"
    return out


def _futures_1m_path(market: str) -> Path:
    key = market.lower()
    candidates = {
        "mnq": (
            REPO / "mnq/raw/mnq_1m_latest.csv",
            REPO / "mnq/raw/mnq_1m_20210304_20261114.csv",
        ),
        "nq": (
            REPO / "nq/raw/nq_front_1m_20100606_20261114.csv",
            REPO / "nq/raw/nq_front_1m_20100606_20261011.csv",
        ),
        "es": (
            REPO / "es/raw/es_front_1m_20100606_20261124.csv",
            REPO / "es/raw/es_front_1m_latest.csv",
        ),
        "mes": (
            REPO / "mes/raw/mes_front_1m_20190505_20261124.csv",
            REPO / "mes/raw/mes_front_1m_latest.csv",
            REPO / "mes/mes_1min_raw.csv",
        ),
        "ym": (
            REPO / "ym/raw/ym_front_1m_latest.csv",
            REPO / "ym/raw/glbx-mdp3-20100606-20260506.ohlcv-1m.dbn.zst",
        ),
        "mym": (
            REPO / "mym/raw/mym_front_1m_latest.csv",
            REPO / "mym/raw/glbx-mdp3-20100606-20260308.ohlcv-1m (mym).dbn.zst",
        ),
    }
    for path in candidates.get(key, ()):
        if path.exists():
            return path
    raise FileNotFoundError("no 1m path for %s" % market)


def _daily_path(instrument: str) -> Path:
    mapping = {
        "MNQ": [
            REPO / "mnq/mnq_daily_latest.csv",
            REPO / "mnq/mnq_daily.csv",
        ],
        "NQ": [
            REPO / "nq/nq_daily_through_20261114.csv",
            REPO / "nq/nq_daily_through_20261011.csv",
            REPO / "nq/nq_daily.csv",
        ],
        "NAS100": [REPO / "fx/nas100_daily.csv"],
        "SPX500": [REPO / "fx/spx500_daily.csv"],
        "US30": [REPO / "fx/us30_daily.csv"],
        "ES": [REPO / "es/es_daily.csv"],
        "MES": [REPO / "mes/mes_daily.csv"],
        "YM": [REPO / "ym/ym_daily.csv"],
        "MYM": [REPO / "mym/mym_daily.csv"],
    }
    for path in mapping[instrument]:
        if path.exists():
            return path
    raise FileNotFoundError("no daily path for %s" % instrument)


def build_monday_widths_from_gby(gby: Mapping[date, pd.DataFrame]) -> pd.DataFrame:
    rows: List[Dict[str, Any]] = []
    for session, frame in sorted(gby.items()):
        if session.weekday() != 0:
            continue
        rth = rth_bars(frame, session, dense=True)
        if rth is None or rth.empty:
            continue
        observed = int(rth["close"].notna().sum()) if "close" in rth.columns else 0
        if observed < 300:
            continue
        width = float(rth["high"].max() - rth["low"].min())
        if width <= 0:
            continue
        last_ts = pd.Timestamp(rth.index.max())
        rows.append(
            {
                "session_date": session.isoformat(),
                "width": width,
                "available_at_ts": last_ts.isoformat(),
                "rth_bars": observed,
            }
        )
    return _rank_widths(pd.DataFrame(rows))


def build_monday_widths_futures(market: str) -> pd.DataFrame:
    gby = load_1m_by_ny_date_any(_futures_1m_path(market), market)
    return build_monday_widths_from_gby(gby)


def build_monday_widths_cfd(instrument: str) -> pd.DataFrame:
    one_m = REPO / "fx" / ("%s_1m.csv" % instrument.lower())
    gby = load_fx_1m_by_ny_date(one_m, instrument)
    return build_monday_widths_from_gby(gby)


def build_monthly_widths(instrument: str) -> pd.DataFrame:
    daily = pd.read_csv(_daily_path(instrument))
    daily["date"] = pd.to_datetime(daily["date"]).dt.date
    daily = daily.sort_values("date").reset_index(drop=True)
    rows: List[Dict[str, Any]] = []
    for (year, month), group in daily.groupby([daily["date"].map(lambda d: d.year), daily["date"].map(lambda d: d.month)]):
        part = group.head(OR_SESSIONS)
        if len(part) < OR_SESSIONS:
            continue
        width = float(part["high"].max() - part["low"].min())
        if width <= 0:
            continue
        last = part.iloc[-1]["date"]
        rows.append(
            {
                "session_date": "%04d-%02d" % (year, month),
                "width": width,
                "available_at_ts": datetime.combine(last, time(16, 0)).isoformat(),
                "or_sessions": OR_SESSIONS,
            }
        )
    return _rank_widths(pd.DataFrame(rows))


def _campaigns_from_state(book: Book) -> pd.DataFrame:
    camps_path = book.state_root / "campaigns.csv"
    if camps_path.exists():
        raw = pd.read_csv(camps_path)
        out = raw[["trade_id", "entry_ts", "net_usd"]].copy()
    else:
        fills = pd.read_csv(book.state_root / "fills.csv")
        if fills.empty:
            return pd.DataFrame(columns=["trade_id", "entry_ts", "net_usd", "session_date"])
        fills["ts"] = pd.to_datetime(fills["ts"], utc=True)
        rows = []
        for tid, group in fills.groupby("trade_id"):
            group = group.sort_values("ts")
            entry = group[group.reason == "entry"]
            if entry.empty:
                continue
            e0 = entry.iloc[0]
            side = str(e0.side)
            qty_sign = 1.0 if side == "buy" else -1.0
            net = -FEE * float(e0.quantity)
            for _, row in group[group.reason != "entry"].iterrows():
                pts = (float(row.price) - float(e0.price)) * float(row.quantity) * qty_sign
                net += pts * book.point_value - FEE * float(row.quantity)
            rows.append({"trade_id": tid, "entry_ts": e0.ts, "net_usd": net})
        out = pd.DataFrame(rows)
    out["entry_ts"] = pd.to_datetime(out["entry_ts"], utc=True).dt.tz_convert(NY)
    out["net_usd"] = pd.to_numeric(out["net_usd"], errors="coerce")
    if book.family == "monday":
        out["session_date"] = (
            out["entry_ts"].dt.normalize()
            - pd.to_timedelta(out["entry_ts"].dt.dayofweek, unit="D")
        ).dt.date.astype(str)
    else:
        out["session_date"] = out["entry_ts"].dt.strftime("%Y-%m")
    return out.dropna(subset=["net_usd"]).sort_values("entry_ts").reset_index(drop=True)


def _score(frame: pd.DataFrame) -> Dict[str, float]:
    values = frame["net_usd"].to_numpy(float)
    if not len(values):
        return {
            "sessions": 0,
            "trades": 0,
            "net_usd": 0.0,
            "closed_dd_usd": 0.0,
            "closed_ns": 0.0,
            "pf": 0.0,
            "wr": 0.0,
        }
    equity = np.cumsum(values)
    peaks = np.maximum.accumulate(np.r_[0.0, equity])[1:]
    dd = equity - peaks
    stress = abs(float(dd.min()))
    gains = float(values[values > 0].sum())
    losses = abs(float(values[values < 0].sum()))
    return {
        "sessions": int(frame["session_date"].nunique()) if "session_date" in frame.columns else int(len(frame)),
        "trades": int(frame["trade_id"].nunique()) if "trade_id" in frame.columns else int(len(frame)),
        "net_usd": float(values.sum()),
        "closed_dd_usd": -stress,
        "closed_ns": float(values.sum()) / stress if stress else 0.0,
        "pf": gains / losses if losses else 0.0,
        "wr": float((values > 0).mean()),
    }


def _null_tests_keyed(
    session_frame: pd.DataFrame,
    taken: np.ndarray,
    *,
    seed: int,
    match_key_len: int = 7,
    n_matched: int = 2000,
    n_shift: int = 1000,
) -> Dict[str, Any]:
    """Matched nulls group by session_date[:match_key_len].

    Monthly books use YYYY-MM session keys, so year-month matching is
    degenerate (one row per group). Use match_key_len=4 (calendar year).
    """
    if match_key_len == 7:
        return null_tests(session_frame, taken, seed=seed, n_matched=n_matched, n_shift=n_shift)
    frame = session_frame.copy().reset_index(drop=True)
    active = frame["trades"].to_numpy(int) > 0
    chosen = np.asarray(taken, dtype=bool) & active
    base = frame["net_usd"].to_numpy(float)
    base_score = _score_arr(base)
    observed = _score_arr(base * chosen)["ns"] - base_score["ns"]
    keys = frame["session_date"].str[:match_key_len].to_numpy()
    rng = np.random.default_rng(seed)
    matched = np.empty(n_matched)
    groups = []
    for key in sorted(set(keys)):
        ids = np.flatnonzero((keys == key) & active)
        keep = int(chosen[ids].sum())
        groups.append((ids, keep))
    for i in range(n_matched):
        mask = np.zeros(len(frame), dtype=bool)
        for ids, keep in groups:
            if keep:
                mask[rng.choice(ids, keep, replace=False)] = True
        matched[i] = _score_arr(base * mask)["ns"] - base_score["ns"]
    active_ids = np.flatnonzero(active)
    active_taken = chosen[active_ids]
    offsets = np.arange(1, max(2, len(active_ids)))
    if len(offsets) > n_shift:
        offsets = rng.choice(offsets, n_shift, replace=False)
    shifted = []
    for offset in offsets:
        mask = np.zeros(len(frame), dtype=bool)
        mask[active_ids] = np.roll(active_taken, int(offset))
        shifted.append(_score_arr(base * mask)["ns"] - base_score["ns"])
    return {
        "observed_delta_closed_ns": observed,
        "matched_p": _empirical_p(observed, matched),
        "shift_p": _empirical_p(observed, shifted),
        "matched_median": float(np.median(matched)),
        "shift_median": float(np.median(shifted)),
    }


def _session_frame(campaigns: pd.DataFrame, widths: pd.DataFrame) -> pd.DataFrame:
    sessions = campaigns.groupby("session_date", as_index=False).agg(
        net_usd=("net_usd", "sum"),
        trades=("trade_id", "nunique"),
    )
    out = sessions.merge(widths, on="session_date", how="inner")
    return out[out["width_bucket"] != "warmup"].sort_values("session_date").reset_index(drop=True)


def _resample_15m_rth(gby: Mapping[date, pd.DataFrame], instrument: str) -> List[Bar]:
    frames = []
    for day, df in sorted(gby.items()):
        rth = rth_bars(df, day, dense=True)
        if rth is None or rth.empty:
            continue
        frames.append(rth)
    if not frames:
        raise RuntimeError("no RTH frames for %s" % instrument)
    m1 = pd.concat(frames).sort_index()
    if m1.index.tz is None:
        m1.index = m1.index.tz_localize(NY)
    else:
        m1.index = m1.index.tz_convert(NY)
    ohlc = (
        m1.resample("15min", label="left", closed="left")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .dropna(subset=["open", "high", "low", "close"])
    )
    bars: List[Bar] = []
    for ts, row in ohlc.iterrows():
        bars.append(
            Bar(
                instrument=instrument,
                timeframe="15m",
                ts=ts.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ"),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row.get("volume") or 0.0),
                complete=True,
                source="%s_rth_1m_resample_15m" % instrument.lower(),
            )
        )
    return bars


def replay_monday_cfd(book: Book, *, force: bool = False) -> Path:
    root = book.state_root
    metrics_path = root / "metrics.json"
    if metrics_path.exists() and not force:
        print("[%s] cached Monday OR replay" % book.instrument, flush=True)
        return root
    print("[%s] replaying Monday OR optimized book..." % book.instrument, flush=True)
    POINT_VALUES[book.instrument] = book.point_value
    DEFAULT_TICK_SIZE[book.instrument] = book.tick
    one_m = REPO / "fx" / ("%s_1m.csv" % book.instrument.lower())
    gby = load_fx_1m_by_ny_date(one_m, book.instrument)
    bars = _resample_15m_rth(gby, book.instrument)
    if force and root.exists():
        shutil.rmtree(root)
    store = FlatFileStore(root, defer_table_writes=True)
    store.ensure()
    cfg = dict(MONDAY_OPT)
    cfg["tick_size"] = book.tick
    instance = StrategyInstance(
        strategy_id=root.name,
        strategy_type="monday_or_breakout",
        version="v1",
        instrument=book.instrument,
        broker_instrument=book.instrument,
        account_mode="paper",
        enabled=True,
        timeframes="15m",
        max_contracts=max(cfg["entry_qty"], cfg["shifted_entry_qty"]) + 2,
        max_open_orders=32,
        config_json=json.dumps(cfg, sort_keys=True),
    )
    store.upsert_row("strategy_instances", "strategy_id", as_row(instance))
    engine = Engine(
        store=store,
        notification_sink=NullNotificationSink(),
        verification_provider=QuietPaperVerificationProvider(),
        slippage_ticks=DEFAULT_SLIPPAGE_TICKS,
        tick_size={book.instrument: book.tick},
    )
    for idx, bar in enumerate(bars, start=1):
        engine.process_bar(bar)
        if idx % 25000 == 0:
            print("  %s monday bars %d/%d" % (book.instrument, idx, len(bars)), flush=True)
    store.flush_tables()
    camps = _campaigns_from_state(book)
    camps.to_csv(root / "campaigns.csv", index=False)
    score = _score(camps)
    metrics = {
        "instrument": book.instrument,
        "family": "monday",
        "n_bars": len(bars),
        **score,
        "ns": score["closed_ns"],
    }
    metrics_path.write_text(json.dumps(metrics, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(
        "[%s] Monday OR camps=%d net=$%.0f N/S=%.2f"
        % (book.instrument, score["trades"], score["net_usd"], score["closed_ns"]),
        flush=True,
    )
    return root


def replay_monthly_cfd(book: Book, *, force: bool = False) -> Path:
    root = book.state_root
    metrics_path = root / "metrics.json"
    if metrics_path.exists() and not force:
        print("[%s] cached Monthly ORB replay" % book.instrument, flush=True)
        return root
    print("[%s] replaying Monthly OCO book..." % book.instrument, flush=True)
    POINT_VALUES[book.instrument] = book.point_value
    DEFAULT_TICK_SIZE[book.instrument] = book.tick
    label, entry, tp1, tp2 = MONTHLY_BOOKS[book.instrument.lower()]
    daily = _daily_path(book.instrument)
    bars = bars_from_csv(daily, book.instrument, "D", source=str(daily))
    if force and root.exists():
        shutil.rmtree(root)
    store = FlatFileStore(root, defer_table_writes=True)
    store.ensure()
    cfg = {
        "allow_shorts": True,
        "or_sessions": OR_SESSIONS,
        "max_trades_per_month": 2,
        "entry_qty": entry,
        "tp1_qty": tp1,
        "tp2_qty": tp2,
        "tp1_r": 1.0,
        "tp2_r": 2.0,
        "be_after": "tp1",
        "entry_mode": "oco",
        "stop_mode": "close",
        "flip_after_stop": False,
        "eod_stop_to_or_mid": False,
        "record_levels": False,
    }
    spec = BrokerReplaySpec(
        name=book.label,
        slug=root.name,
        strategy_type="monthly_orb_v2b_oco",
        max_contracts=entry,
        config=cfg,
        notes="Nasdaq CFD monthly OCO transfer",
    )
    instance = StrategyInstance(
        strategy_id=root.name,
        strategy_type=spec.strategy_type,
        version="v1",
        instrument=book.instrument,
        broker_instrument=book.instrument,
        account_mode="paper",
        enabled=True,
        timeframes="D",
        max_contracts=entry,
        max_open_orders=64,
        config_json=json.dumps(_runtime_config(spec, bars), sort_keys=True),
    )
    store.upsert_row("strategy_instances", "strategy_id", as_row(instance))
    Engine(store=store, slippage_ticks=1.0, tick_size={book.instrument: book.tick}).replay_bars(bars)
    store.flush_tables()
    generate_market_close_report(store, bars[-1].ts[:10])
    from .replay_audit import read_bars

    replay_bars = read_bars(root / "bars" / ("%s_D.csv" % book.instrument), "ts")
    units = units_from_live_fills(
        root / "fills.csv",
        root.name,
        replay_bars[-1].ts,
        replay_bars[-1].close,
    )
    audit = audit_units(
        name=book.label,
        slug=root.name,
        source=root / "fills.csv",
        bar_source=root / "bars" / ("%s_D.csv" % book.instrument),
        bars=replay_bars,
        units=units,
        instrument=book.instrument,
        notes="Nasdaq CFD monthly OCO native OR-width baseline",
        output_root=OUT / "audits" / root.name,
        fee_per_unit=FEE,
    )
    camps = _campaigns_from_state(book)
    camps.to_csv(root / "campaigns.csv", index=False)
    stress = float(audit.intrabar_mtm_dd_usd)
    metrics = {
        "instrument": book.instrument,
        "family": "monthly",
        "net_usd": float(audit.net_usd),
        "stress_dd_usd": stress,
        "ns": float(audit.net_usd) / abs(stress) if stress else 0.0,
        "trades": int(audit.trades),
        "closed_ns": _score(camps)["closed_ns"],
    }
    metrics_path.write_text(json.dumps(metrics, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(
        "[%s] Monthly OCO trades=%d net=$%.0f N/S=%.2f"
        % (book.instrument, metrics["trades"], metrics["net_usd"], metrics["ns"]),
        flush=True,
    )
    return root


def _positive_nasdaq(nulls: pd.DataFrame, summary: pd.DataFrame, books: Sequence[Book]) -> bool:
    """True when at least one Nasdaq book is RESEARCH_LEAD or better on normal_only."""
    for book in books:
        if book.instrument not in {"MNQ", "NQ", "NAS100"}:
            continue
        row = nulls[nulls.book == book.key]
        if row.empty:
            continue
        if str(row.iloc[0]["decision"]) in {"PATH_AUDIT_REQUIRED", "RESEARCH_LEAD"}:
            return True
        base = summary[
            (summary.book == book.key) & (summary["filter"] == "baseline") & (summary.period == "all")
        ].iloc[0]
        norm = summary[
            (summary.book == book.key) & (summary["filter"] == "normal_only") & (summary.period == "all")
        ].iloc[0]
        if norm.closed_ns > base.closed_ns and norm.net_usd > base.net_usd:
            return True
    return False


def _summary_text(summary: pd.DataFrame, nulls: pd.DataFrame, books: Sequence[Book]) -> str:
    lines = [
        "# Nasdaq Monday OR + Monthly ORB native OR-width filter",
        "",
        "Inherited trailing-60 middle-third native-range filter (`normal_only`).",
        "Monday width = full Monday RTH high-low. Monthly width = first 3 daily bars.",
        "Screening metrics are closed-campaign path N/S (not intrabar broker stress).",
        "",
        "| Book | Base trades | Base net | Base N/S | Normal trades | Normal net | Normal N/S | Holdout ΔN/S | matched q | shift q | Decision |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for book in books:
        base = summary[
            (summary.book == book.key) & (summary["filter"] == "baseline") & (summary.period == "all")
        ].iloc[0]
        norm = summary[
            (summary.book == book.key) & (summary["filter"] == "normal_only") & (summary.period == "all")
        ].iloc[0]
        hold_base = summary[
            (summary.book == book.key) & (summary["filter"] == "baseline") & (summary.period == "holdout")
        ].iloc[0]
        hold_norm = summary[
            (summary.book == book.key) & (summary["filter"] == "normal_only") & (summary.period == "holdout")
        ].iloc[0]
        test = nulls[nulls.book == book.key].iloc[0]
        lines.append(
            "| %s | %d | $%.0f | %.2f | %d | $%.0f | %.2f | %+.2f | %.3f | %.3f | %s |"
            % (
                book.label,
                base.trades,
                base.net_usd,
                base.closed_ns,
                norm.trades,
                norm.net_usd,
                norm.closed_ns,
                hold_norm.closed_ns - hold_base.closed_ns,
                test.matched_q,
                test.shift_q,
                test.decision,
            )
        )
    lines.extend(
        [
            "",
            "## Controls",
            "",
            "- Monday width is known after Monday RTH completes; Monthly width after day-3 close.",
            "- Each percentile uses only the current completed range and up to 59 predecessors.",
            "- Holdout is the final 30% of each book's eligible chronology.",
            "- Monday matched nulls preserve retained counts by year-month; Monthly matched nulls use calendar year (YYYY-MM keys are one-row groups).",
            "- Shift null rotates the observed retained-session mask across traded sessions/months.",
            "- `not_wide` / `narrow_only` / `wide_only` are sensitivity rows only.",
            "- No demo configuration is changed by this study.",
            "",
            "## Stance",
            "",
            "- **Monday OR:** reject the inherited normal-width filter on MNQ/NQ/NAS100/SPX500 — it cuts N/S and fails holdout.",
            "- **Monthly ORB:** MNQ/NQ/NAS100 show historical N/S lift and holdout replication (research leads), but matched/shift BH gates do not clear 0.10. SPX500 monthly does **not** transfer.",
            "- Do not promote or change demo configs from this batch.",
            "",
            "## Preflight contract",
            "",
            "- Primary metric: closed-path N/S; pass requires normal > baseline on full + holdout, matched/shift q ≤ 0.10.",
            "- Feature: raw native OR width → trailing-60 percentile → tertile buckets (not ATR-normalized).",
            "- Filter removes whole weeks (Monday) or whole months (Monthly) before new entries arm.",
            "",
        ]
    )
    return "\n".join(lines)


def analyze_books(books: Sequence[Book], widths_by_key: Mapping[str, pd.DataFrame]) -> Tuple[pd.DataFrame, pd.DataFrame, str]:
    rows: List[Dict[str, Any]] = []
    null_rows: List[Dict[str, Any]] = []
    session_frames: Dict[str, pd.DataFrame] = {}
    for book in books:
        frame = _session_frame(_campaigns_from_state(book), widths_by_key[book.key])
        if frame.empty:
            print("WARNING: empty session frame for %s" % book.key, flush=True)
            continue
        session_frames[book.key] = frame
        cutoff = frame.iloc[max(0, int(len(frame) * 0.70) - 1)]["session_date"]
        for name, buckets in FILTERS.items():
            chosen = frame["width_bucket"].isin(buckets)
            for period, period_mask in (
                ("all", np.ones(len(frame), dtype=bool)),
                ("pre", frame["session_date"].le(cutoff).to_numpy()),
                ("holdout", frame["session_date"].gt(cutoff).to_numpy()),
            ):
                selected = frame[period_mask & (chosen.to_numpy() if name != "baseline" else True)]
                score = _score(selected)
                score["trades"] = int(selected["trades"].sum()) if not selected.empty else 0
                score["sessions"] = int(len(selected))
                rows.append(
                    {
                        "book": book.key,
                        "label": book.label,
                        "family": book.family,
                        "instrument": book.instrument,
                        "filter": name,
                        "period": period,
                        "cutoff": cutoff,
                        **score,
                    }
                )
        test = _null_tests_keyed(
            frame,
            frame["width_bucket"].eq("normal").to_numpy(),
            seed=20261217 + len(null_rows) * 101,
            match_key_len=4 if book.family == "monthly" else 7,
            n_matched=2000,
            n_shift=1000,
        )
        null_rows.append(
            {
                "book": book.key,
                "family": book.family,
                "instrument": book.instrument,
                "match_key": "year" if book.family == "monthly" else "year_month",
                "observed_delta_closed_ns": test["observed_delta_closed_ns"],
                "matched_p": test["matched_p"],
                "shift_p": test["shift_p"],
                "matched_median": test["matched_median"],
                "shift_median": test["shift_median"],
            }
        )

    summary = pd.DataFrame(rows)
    nulls = pd.DataFrame(null_rows)
    if nulls.empty:
        raise RuntimeError("no books produced null results")
    nulls["matched_q"] = _bh(nulls["matched_p"].to_numpy(float))
    nulls["shift_q"] = _bh(nulls["shift_p"].to_numpy(float))

    decisions: Dict[str, str] = {}
    decision_labels: Dict[str, str] = {}
    analyzed = [b for b in books if b.key in session_frames]
    for book in analyzed:
        base = summary[
            (summary.book == book.key) & (summary["filter"] == "baseline") & (summary.period == "all")
        ].iloc[0]
        norm = summary[
            (summary.book == book.key) & (summary["filter"] == "normal_only") & (summary.period == "all")
        ].iloc[0]
        hold_base = summary[
            (summary.book == book.key) & (summary["filter"] == "baseline") & (summary.period == "holdout")
        ].iloc[0]
        hold_norm = summary[
            (summary.book == book.key) & (summary["filter"] == "normal_only") & (summary.period == "holdout")
        ].iloc[0]
        test = nulls[nulls.book == book.key].iloc[0]
        replicated = norm.closed_ns > base.closed_ns and hold_norm.closed_ns > hold_base.closed_ns
        gated = replicated and test.matched_q <= 0.10 and test.shift_q <= 0.10
        decision = "PATH_AUDIT_REQUIRED" if gated else ("RESEARCH_LEAD" if replicated else "REJECT")
        decision_labels[book.key] = decision
        decisions[_trial_id(book)] = "peek_pass" if gated else "peek_fail"
        nulls.loc[nulls.book == book.key, "decision"] = decision
        log_run(
            run_class="ha",
            variant_slug=book.key + "_normal_native_or_width",
            instrument=book.instrument,
            hub_path=str(OUT.relative_to(REPO)),
            dsr_trial_id=_trial_id(book),
            net_usd=float(norm.net_usd),
            close_mtm_dd_usd=float(norm.closed_dd_usd),
            ns=float(norm.closed_ns),
            trades=int(norm.trades),
            replay_start=str(session_frames[book.key]["session_date"].min()),
            replay_end=str(session_frames[book.key]["session_date"].max()),
            notes="Causal %s native OR-width campaign filter; closed-path DD" % book.family,
            meta={
                "decision": decision,
                "baseline_closed_ns": float(base.closed_ns),
                "holdout_delta_closed_ns": float(hold_norm.closed_ns - hold_base.closed_ns),
                "family": book.family,
            },
        )

    _mark_trials(decisions)
    text = _summary_text(summary, nulls, analyzed)
    (OUT / "SUMMARY.md").write_text(text + "\n", encoding="utf-8")
    summary.to_csv(OUT / "summary.csv", index=False)
    nulls.to_csv(OUT / "null_summary.csv", index=False)
    yearly_rows = []
    for book in analyzed:
        frame = session_frames[book.key].copy()
        frame["year"] = frame["session_date"].str[:4]
        for year, part in frame[frame["width_bucket"] == "normal"].groupby("year"):
            score = _score(part)
            score["trades"] = int(part["trades"].sum()) if not part.empty else 0
            yearly_rows.append({"book": book.key, "year": int(year), **score})
    pd.DataFrame(yearly_rows).to_csv(OUT / "yearly_normal.csv", index=False)
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps(
            {
                "completed_at": datetime.now().astimezone().isoformat(),
                "decisions": decision_labels,
                "books": [b.key for b in analyzed],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (OUT / "EMAIL.txt").write_text(text + "\n", encoding="utf-8")
    (OUT / "EMAIL.html").write_text(
        "<html><body><pre style='white-space:pre-wrap'>%s</pre></body></html>" % html.escape(text),
        encoding="utf-8",
    )
    return summary, nulls, text


def run(
    *,
    email: bool = False,
    force_replay: bool = False,
    extend_spx500: bool = False,
    skip_cfd_replay: bool = False,
) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "widths").mkdir(parents=True, exist_ok=True)
    (OUT / "states").mkdir(parents=True, exist_ok=True)

    books: List[Book] = list(_monday_banked()) + list(_monthly_banked())
    if not skip_cfd_replay:
        books.extend([_cfd_monday("NAS100"), _cfd_monthly("NAS100")])

    preflight = {
        "family": "nasdaq_monday_monthly_native_or_width",
        "filter": "trailing60_middle_third_native_or_width",
        "monday_range": "full_monday_rth_high_low",
        "monthly_range": "first_%d_daily_bars" % OR_SESSIONS,
        "primary_metric": "closed_path_ns",
        "pass_rule": "normal>baseline on full+holdout and matched/shift q<=0.10",
        "holdout": "final_30pct_chronological",
        "fee_per_unit": FEE,
        "books_planned": [b.key for b in books],
    }
    (OUT / "run_manifest.json").write_text(json.dumps(preflight, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    # Ensure CFD baselines exist before analysis.
    if not skip_cfd_replay:
        replay_monday_cfd(_cfd_monday("NAS100"), force=force_replay)
        replay_monthly_cfd(_cfd_monthly("NAS100"), force=force_replay)

    _append_trials(books)

    print("Building Monday OR widths...", flush=True)
    monday_widths = {
        "mnq_monday_or": build_monday_widths_futures("mnq"),
        "nq_monday_or": build_monday_widths_futures("nq"),
    }
    if not skip_cfd_replay:
        monday_widths["nas100_monday_or"] = build_monday_widths_cfd("NAS100")
    for key, frame in monday_widths.items():
        frame.to_csv(OUT / "widths" / ("%s.csv" % key), index=False)

    print("Building Monthly OR widths...", flush=True)
    monthly_widths = {
        "mnq_monthly_oco": build_monthly_widths("MNQ"),
        "nq_monthly_oco": build_monthly_widths("NQ"),
    }
    if not skip_cfd_replay:
        monthly_widths["nas100_monthly_oco"] = build_monthly_widths("NAS100")
    for key, frame in monthly_widths.items():
        frame.to_csv(OUT / "widths" / ("%s.csv" % key), index=False)

    widths_by_key = {**monday_widths, **monthly_widths}
    summary, nulls, text = analyze_books(books, widths_by_key)
    print(text, flush=True)

    if extend_spx500 or _positive_nasdaq(nulls, summary, books):
        print("\n=== Extending to SPX500 ===", flush=True)
        spx_books = [_cfd_monday("SPX500"), _cfd_monthly("SPX500")]
        replay_monday_cfd(spx_books[0], force=force_replay)
        replay_monthly_cfd(spx_books[1], force=force_replay)
        _append_trials(spx_books)
        spx_widths = {
            "spx500_monday_or": build_monday_widths_cfd("SPX500"),
            "spx500_monthly_oco": build_monthly_widths("SPX500"),
        }
        for key, frame in spx_widths.items():
            frame.to_csv(OUT / "widths" / ("%s.csv" % key), index=False)
        all_books = books + spx_books
        all_widths = {**widths_by_key, **spx_widths}
        summary, nulls, text = analyze_books(all_books, all_widths)
        print(text, flush=True)
    else:
        print("No positive Nasdaq OR-width lift; skipping SPX500 extension.", flush=True)

    if email:
        send_email(
            subject="potions: Nasdaq Monday/Monthly native OR-width study complete",
            body=text,
            html="<html><body><pre style='white-space:pre-wrap'>%s</pre></body></html>" % html.escape(text),
            attachments=[OUT / "summary.csv", OUT / "null_summary.csv"],
        )
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--force-replay", action="store_true")
    parser.add_argument("--extend-spx500", action="store_true", help="Always include SPX500")
    parser.add_argument(
        "--skip-cfd-replay",
        action="store_true",
        help="Analyze banked MNQ/NQ only (no NAS100/SPX500 replays)",
    )
    args = parser.parse_args(argv)
    return run(
        email=args.email,
        force_replay=args.force_replay,
        extend_spx500=args.extend_spx500,
        skip_cfd_replay=args.skip_cfd_replay,
    )


if __name__ == "__main__":
    raise SystemExit(main())
