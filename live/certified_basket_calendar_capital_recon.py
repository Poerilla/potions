"""Calendar and capital reconciliation for frozen A9-AP / F9-FP baskets.

Research only. Reconstructs each frozen Engine + PaperBroker book on its
verified native trading calendar, rebuilds every original basket on a
synchronized mark calendar, and separately simulates integer-sized futures
paths. Does not change membership, configurations, quantities, or
normalization. Does not overwrite the original exhaustive-basket hubs.

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.certified_basket_calendar_capital_recon --email
"""

from __future__ import annotations

import argparse
import csv
import itertools
import json
import math
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from live.certified_exhaustive_baskets import (
    CME_IM,
    CME_MM,
    DD50_DD,
    FREE_EQUITY_BUFFER,
    HOLDOUT_START,
    JPY_USD,
    NY,
    SLEEVE_CAPITAL,
    TRADOVATE_IM,
    BookSpec,
    cfd_catalog,
    futures_catalog,
)
from live.notify_email import send_email
from live.replay_audit import POINT_VALUES
from live.run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live/state/certified_basket_calendar_capital_recon"
ORIG_A = REPO / "live/state/certified_cfd_fx_metals_exhaustive_baskets"
ORIG_F = REPO / "live/state/certified_futures_exhaustive_baskets"

DAILY_BARS = {
    "NAS100": REPO / "fx/nas100_daily.csv",
    "US30": REPO / "fx/us30_daily.csv",
    "SPX500": REPO / "fx/spx500_daily.csv",
    "USDJPY": REPO / "fx/usdjpy_daily.csv",
    "EURUSD": REPO / "fx/eurusd_daily.csv",
    "AUDJPY": REPO / "fx/audjpy_daily.csv",
    "GBPUSD": REPO / "fx/gbpusd_daily.csv",
    "6J": REPO / "fx/6j_daily.csv",
    "XAUUSD": REPO / "fx/xauusd_daily.csv",
    "XAGUSD": REPO / "fx/xagusd_daily.csv",
    "NQ": REPO / "nq/nq_daily.csv",
    "MNQ": REPO / "mnq/mnq_daily.csv",
    "ES": REPO / "es/es_daily.csv",
    "MES": REPO / "mes/mes_daily.csv",
    "YM": REPO / "ym/ym_daily.csv",
    "MYM": REPO / "mym/mym_daily.csv",
}

RELATED_A = {"nas100_clean_break_width", "nas100_v2b_s001"}
RELATED_F = {
    "mnq_monday_plan",
    "nq_monday_plan",
    "mes_monday_plan",
}
PRIOR_OPPOSED = {
    "mnq_po_s311",
    "nq_po_s313",
    "mes_po_s050",
    "es_po_s050",
    "mym_po_s500",
    "ym_po_s050",
}
MICROS = {"MNQ", "MES", "MYM"}
EPS = 1e-8
REALIZED_TOL = 1e-4


def _progress(message: str) -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat()
    with (HUB / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write("%s %s\n" % (stamp, message))
    print(message, flush=True)


def _write_csv(path: Path, rows: Sequence[Dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    fields: List[str] = []
    for row in rows:
        for key in row:
            if key not in fields:
                fields.append(key)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _parse_day(series: pd.Series) -> pd.Series:
    ts = pd.to_datetime(series, utc=True, errors="coerce")
    if ts.isna().all():
        naive = pd.to_datetime(series, errors="coerce")
        return naive.dt.normalize()
    # Date-only labels parse as UTC midnight. Keep the calendar date.
    # Offset midnight stamps such as 00:00-05:00 are NY session dates.
    date_label = (ts.dt.hour == 0) & (ts.dt.minute == 0) & (ts.dt.second == 0)
    utc_day = ts.dt.tz_localize(None).dt.normalize()
    ny_day = ts.dt.tz_convert(NY).dt.tz_localize(None).dt.normalize()
    return utc_day.where(date_label, ny_day)


def _usd_series(values: pd.Series, spec: BookSpec, already_usd: bool) -> pd.Series:
    out = pd.to_numeric(values, errors="coerce")
    if already_usd:
        if spec.quote == "JPY":
            out = out / JPY_USD
        return out
    out = out * float(POINT_VALUES.get(spec.instrument, 1.0))
    if spec.quote == "JPY":
        out = out / JPY_USD
    return out


def _market_days(instrument: str) -> pd.DatetimeIndex:
    path = DAILY_BARS[instrument]
    raw = pd.read_csv(path, usecols=["date"])
    days = pd.to_datetime(raw["date"], errors="coerce").dt.normalize()
    return pd.DatetimeIndex(sorted(set(days.dropna())))


def _event_days(path: Path, columns: Sequence[str]) -> pd.DatetimeIndex:
    if not path.exists():
        return pd.DatetimeIndex([])
    raw = pd.read_csv(path)
    stamps = []
    for col in columns:
        if col in raw.columns:
            stamps.append(_parse_day(raw[col]))
    if not stamps:
        return pd.DatetimeIndex([])
    days = pd.concat(stamps, ignore_index=True).dropna()
    return pd.DatetimeIndex(sorted(set(days)))


def _metrics_from_path(
    close: np.ndarray,
    stress: np.ndarray,
    realized: np.ndarray,
    capital: float,
    days_index: pd.DatetimeIndex,
) -> Dict[str, float]:
    if len(close) == 0:
        return {}
    close_pnl = close - close[0]
    realized_pnl = realized - realized[0]
    stress_pnl = stress - stress[0]
    equity = capital + close_pnl
    real_eq = capital + realized_pnl
    peak = np.maximum.accumulate(equity)
    peak_rel = equity - peak
    stress_eq = capital + stress_pnl
    stress_dd = float(np.min(stress_eq - peak))
    close_dd = float(np.min(peak_rel))
    net = float(close_pnl[-1])
    realized_net = float(realized_pnl[-1])
    unrealized = net - realized_net
    rets = np.diff(equity, prepend=equity[0])
    rets[0] = 0.0
    years = max((days_index[-1] - days_index[0]).days / 365.25, 1e-9)
    obs_per_year = (max(len(equity) - 1, 1) / years) if years else 0.0
    vol = float(np.std(rets, ddof=0) * math.sqrt(obs_per_year)) if len(rets) else 0.0
    sharpe = float((np.mean(rets) * obs_per_year) / vol) if vol else 0.0
    downside = rets[rets < 0]
    dvol = float(np.std(downside, ddof=0) * math.sqrt(obs_per_year)) if len(downside) else 0.0
    sortino = float((np.mean(rets) * obs_per_year) / dvol) if dvol else 0.0
    terminal = float(equity[-1])
    cagr = (terminal / capital) ** (1.0 / years) - 1.0 if capital > 0 and terminal > 0 else float("nan")
    calmar = (cagr / abs(close_dd / capital)) if close_dd < 0 and np.isfinite(cagr) else float("nan")
    underwater = peak_rel < -1e-9
    longest = 0
    run = 0
    recoveries: List[int] = []
    rec = 0
    in_dd = False
    for flag in underwater:
        if flag:
            run += 1
            longest = max(longest, run)
            in_dd = True
            rec += 1
        else:
            if in_dd:
                recoveries.append(rec)
            run = 0
            rec = 0
            in_dd = False
    year_map: Dict[int, float] = {}
    tmp = pd.Series(close_pnl, index=days_index)
    yearly = tmp.groupby(tmp.index.year).agg(["first", "last"])
    for year, row in yearly.iterrows():
        year_map[int(year)] = float(row["last"] - row["first"])
    pos_years = sum(1 for v in year_map.values() if v > 0)
    neg_years = sum(1 for v in year_map.values() if v < 0)
    worst_year = min(year_map.values()) if year_map else 0.0

    def roll(n: int) -> float:
        if len(close_pnl) <= n:
            return float("nan")
        window = close_pnl[n:] - close_pnl[:-n]
        return float(np.min(window))

    ns = (net / abs(stress_dd)) if stress_dd else float("nan")
    return {
        "starting_capital": capital,
        "terminal_equity": terminal,
        "net_usd": net,
        "realized_net_usd": realized_net,
        "unrealized_net_usd": unrealized,
        "cagr": cagr,
        "return_per_dollar": net / capital if capital else float("nan"),
        "max_mtm_stress_dd": stress_dd,
        "stress_dd_usd": stress_dd,
        "max_peak_rel_mtm_dd": close_dd,
        "close_dd_usd": close_dd,
        "max_closed_dd": float(np.min(real_eq - np.maximum.accumulate(real_eq))),
        "ns": ns,
        "sharpe": sharpe,
        "sortino": sortino,
        "calmar": calmar,
        "ann_vol": vol / capital if capital else float("nan"),
        "positive_years": pos_years,
        "negative_years": neg_years,
        "worst_calendar_year": worst_year,
        "worst_roll_63": roll(63),
        "worst_roll_126": roll(126),
        "worst_roll_252": roll(252),
        "longest_underwater": longest,
        "time_underwater_pct": float(np.mean(underwater)) if len(underwater) else 0.0,
        "median_recovery_days": float(np.median(recoveries)) if recoveries else 0.0,
        "years": years,
        "days": int(len(close)),
        "obs_per_year": obs_per_year,
        "year_map": year_map,
    }


@dataclass
class ReconBook:
    spec: BookSpec
    tape_daily: pd.DataFrame
    daily: pd.DataFrame
    unknown_days: pd.DatetimeIndex
    market_days: pd.DatetimeIndex
    fill_days: pd.DatetimeIndex
    native_mark_net: float
    native_eod_net: float
    orig_days: int
    recon_days: int
    sitout_days: int
    closed_days: int
    unknown_count: int
    tape_not_in_market: int
    campaigns: int
    fills: int
    max_open_units: float
    pending_status: str
    pending_daily: pd.Series
    campaign_net: float
    coverage_start: pd.Timestamp
    coverage_end: pd.Timestamp
    related_variant: bool
    notes: List[str] = field(default_factory=list)


def _load_raw_daily(spec: BookSpec) -> Tuple[pd.DataFrame, pd.DataFrame]:
    raw = pd.read_csv(spec.equity_path)
    ts_col = "ts" if "ts" in raw.columns else "date"
    day = _parse_day(raw[ts_col])
    already_usd = "close_equity_usd" in raw.columns
    if already_usd:
        close = _usd_series(raw["close_equity_usd"], spec, True)
        stress = _usd_series(raw["intrabar_stress_equity_usd"] if "intrabar_stress_equity_usd" in raw.columns else raw["close_equity_usd"], spec, True)
        realized = _usd_series(raw["realized_usd"] if "realized_usd" in raw.columns else raw["close_equity_usd"], spec, True)
    else:
        close = _usd_series(raw["close_equity_points"], spec, False)
        stress = _usd_series(raw["intrabar_stress_points"], spec, False)
        realized = _usd_series(raw["realized_points"], spec, False)
    units = pd.to_numeric(raw.get("open_units", 0.0), errors="coerce").fillna(0.0)
    frame = pd.DataFrame(
        {
            "ts": pd.to_datetime(raw[ts_col], utc=True, errors="coerce"),
            "day": day,
            "realized_usd": realized,
            "open_units": units,
            "close_equity_usd": close,
            "intrabar_stress_equity_usd": stress,
        }
    ).dropna(subset=["day", "close_equity_usd"])
    frame = frame.sort_values(["ts", "day"])
    grouped = frame.groupby("day", sort=True)
    daily = pd.DataFrame(
        {
            "realized_usd": grouped["realized_usd"].last(),
            "open_units_max": grouped["open_units"].max(),
            "open_units_last": grouped["open_units"].last(),
            "open_units_first": grouped["open_units"].first(),
            "realized_first": grouped["realized_usd"].first(),
            "close_equity_usd": grouped["close_equity_usd"].last(),
            "intrabar_stress_equity_usd": grouped["intrabar_stress_equity_usd"].min(),
        }
    )
    return daily, frame


def _campaign_net(source_dir: Path, spec: BookSpec) -> Tuple[int, int, float]:
    unit_path = source_dir / "unit_trades.csv"
    fills_path = source_dir / "fills.csv"
    campaigns = 0
    fills = 0
    net = float("nan")
    if unit_path.exists():
        units = pd.read_csv(unit_path)
        fills = int(len(units))
        col = "net_usd" if "net_usd" in units.columns else ("pnl_usd" if "pnl_usd" in units.columns else None)
        if "trade_id" in units.columns:
            campaigns = int(units.groupby("trade_id").ngroups)
            if col:
                vals = units.groupby("trade_id")[col].sum().astype(float)
                if spec.quote == "JPY":
                    vals = vals / JPY_USD
                net = float(vals.sum())
        elif col:
            campaigns = fills
            vals = units[col].astype(float)
            if spec.quote == "JPY":
                vals = vals / JPY_USD
            net = float(vals.sum())
    if fills_path.exists():
        fills = int(len(pd.read_csv(fills_path, usecols=[0])))
    return campaigns, fills, net


def _pending_daily(source_dir: Path) -> Tuple[str, pd.Series]:
    path = source_dir / "orders.csv"
    if not path.exists():
        return "UNVERIFIED_ORDERS_ABSENT", pd.Series(dtype=float)
    raw = pd.read_csv(path)
    if raw.empty:
        return "orders_empty", pd.Series(dtype=float)
    status = raw.get("status", pd.Series([""] * len(raw))).astype(str).str.lower()
    remaining = pd.to_numeric(raw.get("remaining_quantity", 0.0), errors="coerce").fillna(0.0)
    live_after = raw["live_after_ts"] if "live_after_ts" in raw.columns else raw.get("created_at")
    expires = raw["expires_after_ts"] if "expires_after_ts" in raw.columns else live_after
    pending_mask = remaining > 0
    # Working remainder on cancelled/filled rows is not live pending exposure.
    pending_mask &= ~status.isin(["filled", "cancelled", "canceled", "rejected", "expired"])
    if not bool(pending_mask.any()):
        # Native tapes often expire unfilled remainder at session end; treat as verified none live overnight.
        return "verified_no_live_pending_remainder", pd.Series(dtype=float)
    live_days = _parse_day(live_after)
    exp_days = _parse_day(expires)
    rows = []
    for i in raw.index[pending_mask]:
        start = live_days.loc[i]
        end = exp_days.loc[i] if pd.notna(exp_days.loc[i]) else start
        if pd.isna(start):
            continue
        qty = float(remaining.loc[i])
        for day in pd.date_range(start, end, freq="D"):
            rows.append((pd.Timestamp(day).normalize(), qty))
    if not rows:
        return "pending_unparsed", pd.Series(dtype=float)
    frame = pd.DataFrame(rows, columns=["day", "qty"])
    series = frame.groupby("day")["qty"].sum()
    return "verified_from_orders_csv", series


def _cache_dir(series: str) -> Path:
    path = HUB / "cache" / series
    path.mkdir(parents=True, exist_ok=True)
    return path


def _save_cached_book(series: str, book: ReconBook) -> None:
    folder = _cache_dir(series)
    daily = book.daily.copy()
    daily.index.name = "day"
    daily.to_csv(folder / ("%s_daily.csv" % book.spec.book_id))
    meta = {
        "book_id": book.spec.book_id,
        "unknown_days": [str(x.date()) for x in book.unknown_days],
        "native_mark_net": book.native_mark_net,
        "native_eod_net": book.native_eod_net,
        "orig_days": book.orig_days,
        "recon_days": book.recon_days,
        "sitout_days": book.sitout_days,
        "closed_days": book.closed_days,
        "unknown_count": book.unknown_count,
        "tape_not_in_market": book.tape_not_in_market,
        "campaigns": book.campaigns,
        "fills": book.fills,
        "max_open_units": book.max_open_units,
        "pending_status": book.pending_status,
        "campaign_net": book.campaign_net,
        "coverage_start": str(book.coverage_start.date()),
        "coverage_end": str(book.coverage_end.date()),
        "related_variant": book.related_variant,
        "notes": book.notes,
        "pending_daily": {str(k.date()): float(v) for k, v in book.pending_daily.items()} if len(book.pending_daily) else {},
    }
    (folder / ("%s_meta.json" % book.spec.book_id)).write_text(json.dumps(meta), encoding="utf-8")


def _load_cached_book(series: str, spec: BookSpec) -> Optional[ReconBook]:
    folder = HUB / "cache" / series
    daily_path = folder / ("%s_daily.csv" % spec.book_id)
    meta_path = folder / ("%s_meta.json" % spec.book_id)
    if not daily_path.exists() or not meta_path.exists():
        return None
    daily = pd.read_csv(daily_path, parse_dates=["day"]).set_index("day")
    daily.index = pd.DatetimeIndex(daily.index).tz_localize(None).normalize()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    pending = pd.Series({pd.Timestamp(k): v for k, v in (meta.get("pending_daily") or {}).items()}, dtype=float)
    return ReconBook(
        spec=spec,
        tape_daily=pd.DataFrame(),
        daily=daily,
        unknown_days=pd.DatetimeIndex(pd.to_datetime(meta.get("unknown_days") or [])),
        market_days=pd.DatetimeIndex([]),
        fill_days=pd.DatetimeIndex([]),
        native_mark_net=float(meta["native_mark_net"]),
        native_eod_net=float(meta["native_eod_net"]),
        orig_days=int(meta["orig_days"]),
        recon_days=int(meta["recon_days"]),
        sitout_days=int(meta["sitout_days"]),
        closed_days=int(meta["closed_days"]),
        unknown_count=int(meta["unknown_count"]),
        tape_not_in_market=int(meta["tape_not_in_market"]),
        campaigns=int(meta["campaigns"]),
        fills=int(meta["fills"]),
        max_open_units=float(meta["max_open_units"]),
        pending_status=str(meta["pending_status"]),
        pending_daily=pending,
        campaign_net=float(meta["campaign_net"]) if meta.get("campaign_net") == meta.get("campaign_net") else float("nan"),
        coverage_start=pd.Timestamp(meta["coverage_start"]),
        coverage_end=pd.Timestamp(meta["coverage_end"]),
        related_variant=bool(meta["related_variant"]),
        notes=list(meta.get("notes") or []),
    )


def reconstruct_book(spec: BookSpec, market_cache: Dict[str, pd.DatetimeIndex]) -> ReconBook:
    tape, _raw = _load_raw_daily(spec)
    source_dir = spec.equity_path.parent
    campaigns, fills, campaign_net = _campaign_net(source_dir, spec)
    fill_days = _event_days(source_dir / "fills.csv", ["ts", "fill_ts", "time"])
    if len(fill_days) == 0:
        fill_days = _event_days(source_dir / "unit_trades.csv", ["entry_ts", "exit_ts"])
        if len(fill_days) == 0:
            fill_days = _event_days(source_dir / "unit_fills.csv", ["ts", "entry_ts", "exit_ts"])
    pending_status, pending_daily = _pending_daily(source_dir)
    market = market_cache[spec.instrument]
    tape_has_sunday = bool((tape.index.dayofweek == 6).any())
    market_has_sunday = bool((market.dayofweek == 6).any())
    if tape_has_sunday or (spec.asset_class in {"fx", "futures", "metals"} and market_has_sunday and spec.timeframe == "daily"):
        session_market = market
    elif spec.asset_class == "cfd" and spec.timeframe != "daily":
        session_market = market[market.dayofweek < 5]
    elif spec.asset_class == "futures" and not tape_has_sunday:
        session_market = market[market.dayofweek < 5] if not market_has_sunday else market
        # RTH futures books without Sunday tape marks use weekday sessions.
        session_market = market[market.dayofweek < 5]
    else:
        session_market = market[market.dayofweek < 5] if not tape_has_sunday else market

    start = tape.index[0]
    end = tape.index[-1]
    native = session_market[(session_market >= start) & (session_market <= end)]
    calendar = pd.DatetimeIndex(sorted(set(native).union(set(tape.index))))
    calendar = calendar[(calendar >= start) & (calendar <= end)]

    tape_days = list(tape.index)
    tape_pos = {d: i for i, d in enumerate(tape_days)}
    fill_set = set(fill_days)
    market_set = set(session_market)
    notes: List[str] = []

    # Session-complete EOD: if last mark still shows units but the next tape
    # session opens flat, the frozen tape recorded the flatten fill on the
    # session-close timestamp after the last equity snapshot.
    eod_close = tape["close_equity_usd"].copy()
    eod_real = tape["realized_usd"].copy()
    eod_units = tape["open_units_last"].copy()
    flatten_applied = 0
    for i, day in enumerate(tape_days):
        last_units = float(tape.iloc[i]["open_units_last"])
        if abs(last_units) <= EPS:
            eod_close.iloc[i] = float(tape.iloc[i]["close_equity_usd"])
            eod_real.iloc[i] = float(tape.iloc[i]["realized_usd"])
            eod_units.iloc[i] = 0.0
            continue
        if i + 1 < len(tape_days):
            nxt = tape.iloc[i + 1]
            if abs(float(nxt["open_units_first"])) <= EPS:
                post = float(nxt["realized_first"])
                eod_close.iloc[i] = post
                eod_real.iloc[i] = post
                eod_units.iloc[i] = 0.0
                flatten_applied += 1
                continue
        eod_close.iloc[i] = float(tape.iloc[i]["close_equity_usd"])
        eod_real.iloc[i] = float(tape.iloc[i]["realized_usd"])
        eod_units.iloc[i] = last_units
    if flatten_applied:
        notes.append("eod_flatten_applied_%d" % flatten_applied)

    rows = []
    unknown: List[pd.Timestamp] = []
    sitout = 0
    closed = 0
    tape_not_in_market = int(sum(1 for d in tape.index if d not in set(market)))
    last_known_close = None
    last_known_real = None
    last_known_units = 0.0
    last_tape_i = -1

    for day in calendar:
        if day in tape_pos:
            i = tape_pos[day]
            rec = tape.iloc[i]
            close = float(rec["close_equity_usd"])
            realized = float(rec["realized_usd"])
            units_last = float(rec["open_units_last"])
            units_max = float(rec["open_units_max"])
            stress = float(rec["intrabar_stress_equity_usd"])
            rows.append(
                {
                    "day": day,
                    "realized_usd": realized,
                    "close_equity_usd": close,
                    "intrabar_stress_equity_usd": stress,
                    "open_units": units_max,
                    "open_units_last": float(eod_units.iloc[i]),
                    "mark_units_last": units_last,
                    "status": "tape_mark",
                }
            )
            # Carry state after the session uses flatten confirmation, while the
            # tape-day mark itself keeps the frozen last snapshot.
            last_known_close = float(eod_close.iloc[i])
            last_known_real = float(eod_real.iloc[i])
            last_known_units = float(eod_units.iloc[i])
            last_tape_i = i
            continue

        # Missing tape day inside coverage.
        prev_i = last_tape_i
        next_i = prev_i + 1 if prev_i + 1 < len(tape_days) else None
        in_market = day in market_set
        has_fill = day in fill_set
        if prev_i < 0 or last_known_close is None:
            unknown.append(day)
            continue
        prev_flat = abs(last_known_units) <= EPS
        next_real = float(tape.iloc[next_i]["realized_first"]) if next_i is not None else last_known_real
        next_flat_open = abs(float(tape.iloc[next_i]["open_units_first"])) <= EPS if next_i is not None else prev_flat
        realized_continues = abs(float(next_real) - float(last_known_real)) <= max(REALIZED_TOL, 1e-6 * max(1.0, abs(last_known_real)))
        if prev_flat and (not has_fill) and next_flat_open and realized_continues:
            status = "confirmed_sitout" if in_market else "confirmed_market_closed"
            if in_market:
                sitout += 1
            else:
                closed += 1
            rows.append(
                {
                    "day": day,
                    "realized_usd": last_known_real,
                    "close_equity_usd": last_known_real,
                    "intrabar_stress_equity_usd": last_known_real,
                    "open_units": 0.0,
                    "open_units_last": 0.0,
                    "mark_units_last": 0.0,
                    "status": status,
                }
            )
            last_known_close = last_known_real
            continue
        unknown.append(day)

    daily = pd.DataFrame(rows).set_index("day").sort_index()
    native_mark_net = float(tape["close_equity_usd"].iloc[-1] - tape["close_equity_usd"].iloc[0])
    native_eod_net = float(daily["close_equity_usd"].iloc[-1] - daily["close_equity_usd"].iloc[0]) if len(daily) else float("nan")
    return ReconBook(
        spec=spec,
        tape_daily=tape,
        daily=daily,
        unknown_days=pd.DatetimeIndex(unknown),
        market_days=pd.DatetimeIndex(session_market),
        fill_days=fill_days,
        native_mark_net=native_mark_net,
        native_eod_net=native_eod_net,
        orig_days=int(len(tape)),
        recon_days=int(len(daily)),
        sitout_days=sitout,
        closed_days=closed,
        unknown_count=len(unknown),
        tape_not_in_market=tape_not_in_market,
        campaigns=campaigns,
        fills=fills,
        max_open_units=float(tape["open_units_max"].abs().max()) if len(tape) else 0.0,
        pending_status=pending_status,
        pending_daily=pending_daily,
        campaign_net=campaign_net,
        coverage_start=start,
        coverage_end=end,
        related_variant=bool(spec.related_variant),
        notes=notes,
    )


def _coverage_window(books: Dict[str, ReconBook], keys: Sequence[str]) -> Tuple[pd.Timestamp, pd.Timestamp]:
    start = max(books[k].coverage_start for k in keys)
    end = min(books[k].coverage_end for k in keys)
    return start, end


def _sync_calendar(books: Dict[str, ReconBook], keys: Sequence[str], start: pd.Timestamp, end: pd.Timestamp) -> Tuple[pd.DatetimeIndex, int]:
    union = set()
    unknown = set()
    for key in keys:
        daily = books[key].daily
        union.update(daily.loc[start:end].index)
        unknown.update(pd.DatetimeIndex(books[key].unknown_days[(books[key].unknown_days >= start) & (books[key].unknown_days <= end)]))
    # Keep union days only when every constituent has known state, carrying
    # confirmed flat exposure on a sleeve whose own market is closed.
    known_union = []
    dropped_unknown = 0
    for day in sorted(union):
        ok = True
        for key in keys:
            book = books[key]
            if day in book.daily.index:
                continue
            if day in set(book.unknown_days):
                ok = False
                break
            # Day is outside this book's reconstructed native calendar.
            prior = book.daily.loc[:day]
            if prior.empty:
                ok = False
                break
            if abs(float(prior["open_units_last"].iloc[-1])) > EPS:
                ok = False
                break
        if ok:
            known_union.append(day)
        else:
            dropped_unknown += 1
    return pd.DatetimeIndex(known_union), dropped_unknown


def _sleeve_on_calendar(book: ReconBook, calendar: pd.DatetimeIndex, scale: float) -> Dict[str, np.ndarray]:
    close = []
    stress = []
    realized = []
    units = []
    last_close = None
    last_real = None
    last_stress = None
    if len(calendar):
        prior = book.daily[book.daily.index < calendar[0]]
        if len(prior):
            last_close = float(prior["close_equity_usd"].iloc[-1])
            last_real = float(prior["realized_usd"].iloc[-1])
            last_stress = float(prior["intrabar_stress_equity_usd"].iloc[-1])
        elif calendar[0] not in book.daily.index and len(book.daily):
            last_close = float(book.daily["close_equity_usd"].iloc[0])
            last_real = float(book.daily["realized_usd"].iloc[0])
            last_stress = float(book.daily["intrabar_stress_equity_usd"].iloc[0])
    for day in calendar:
        if day in book.daily.index:
            rec = book.daily.loc[day]
            last_close = float(rec["close_equity_usd"])
            last_real = float(rec["realized_usd"])
            last_stress = float(rec["intrabar_stress_equity_usd"])
            close.append(last_close * scale)
            stress.append(last_stress * scale)
            realized.append(last_real * scale)
            units.append(float(rec["open_units"]) * scale)
        else:
            # Confirmed closed/flat carry; unknown days were already excluded.
            close.append(float(last_close) * scale)
            stress.append(float(last_close) * scale)
            realized.append(float(last_real) * scale)
            units.append(0.0)
    return {
        "close": np.asarray(close, dtype=float),
        "stress": np.asarray(stress, dtype=float),
        "realized": np.asarray(realized, dtype=float),
        "units": np.asarray(units, dtype=float),
    }


def _combine(arrays: Sequence[Dict[str, np.ndarray]]) -> Dict[str, np.ndarray]:
    close = sum(a["close"] - a["close"][0] for a in arrays)
    stress = sum(a["stress"] - a["stress"][0] for a in arrays)
    realized = sum(a["realized"] - a["realized"][0] for a in arrays)
    units = sum(np.abs(a["units"]) for a in arrays)
    return {"close": close, "stress": stress, "realized": realized, "units": units}


def _scale_dd50(stress: float) -> float:
    mag = abs(float(stress))
    return (DD50_DD / mag) if mag > 0 else 1.0


def _native_stress(book: ReconBook) -> float:
    daily = book.daily
    met = _metrics_from_path(
        daily["close_equity_usd"].to_numpy(float),
        daily["intrabar_stress_equity_usd"].to_numpy(float),
        daily["realized_usd"].to_numpy(float),
        SLEEVE_CAPITAL,
        daily.index,
    )
    return float(met.get("stress_dd_usd") or 0.0)


def _pair_corr(a: np.ndarray, b: np.ndarray) -> float:
    if len(a) < 3 or np.std(a) == 0 or np.std(b) == 0:
        return float("nan")
    return float(np.corrcoef(a, b)[0, 1])


def _integer_path(
    books: Dict[str, ReconBook],
    keys: Sequence[str],
    calendar: pd.DatetimeIndex,
    copies: int,
    capital: float,
    margin_im: Dict[str, float],
    margin_mm: Dict[str, float],
) -> Dict[str, object]:
    if copies < 1 or not np.isfinite(capital) or capital <= 0:
        return {
            "copies": copies,
            "starting_capital": capital,
            "status": "infeasible",
            "survived": False,
        }
    arrays = [_sleeve_on_calendar(books[k], calendar, float(copies)) for k in keys]
    comb = _combine(arrays)
    met = _metrics_from_path(comb["close"], comb["stress"], comb["realized"], capital, calendar)
    equity = capital + (comb["close"] - comb["close"][0])
    stress_eq = capital + (comb["stress"] - comb["stress"][0])
    im = np.zeros(len(calendar), dtype=float)
    mm = np.zeros(len(calendar), dtype=float)
    pending_im = np.zeros(len(calendar), dtype=float)
    pending_unverified = False
    for key, arr in zip(keys, arrays):
        inst = books[key].spec.instrument
        units = np.abs(arr["units"])
        im += units * float(margin_im.get(inst, 0.0))
        mm += units * float(margin_mm.get(inst, 0.0))
        pending = books[key].pending_daily
        if books[key].pending_status.startswith("UNVERIFIED"):
            pending_unverified = True
        if len(pending):
            for i, day in enumerate(calendar):
                pending_im[i] += float(copies) * float(pending.get(day, 0.0)) * float(margin_im.get(inst, 0.0))
    util = np.divide(im, np.where(equity > 0, equity, np.nan))
    rejected = 0
    liquidated = False
    liq_day = ""
    reject_day = ""
    prev_units = 0.0
    prev_equity = capital
    max_util = float(np.nanmax(util)) if np.isfinite(util).any() else 0.0
    min_stress = float(np.min(stress_eq))
    for i, day in enumerate(calendar):
        units_now = float(comb["units"][i])
        entered = units_now > prev_units + 1e-9
        if entered:
            need = im[i] + pending_im[i]
            if need > prev_equity * (1.0 - FREE_EQUITY_BUFFER) + 1e-6:
                rejected += 1
                if not reject_day:
                    reject_day = str(pd.Timestamp(day).date())
        if mm[i] > 0 and stress_eq[i] + 1e-9 < mm[i]:
            liquidated = True
            if not liq_day:
                liq_day = str(pd.Timestamp(day).date())
        prev_units = units_now
        prev_equity = float(equity[i])
    survived = (not liquidated) and rejected == 0 and min_stress > 0
    return {
        "copies": copies,
        "starting_capital": capital,
        "status": "ok" if survived else ("liquidated" if liquidated else ("rejected_orders" if rejected else "path_failed")),
        "survived": bool(survived),
        "terminal_equity": met.get("terminal_equity"),
        "net_usd": met.get("net_usd"),
        "cagr": met.get("cagr"),
        "ns": met.get("ns"),
        "sharpe": met.get("sharpe"),
        "sortino": met.get("sortino"),
        "calmar": met.get("calmar"),
        "max_mtm_stress_dd": met.get("max_mtm_stress_dd"),
        "max_peak_rel_mtm_dd": met.get("max_peak_rel_mtm_dd"),
        "max_margin_util": max_util,
        "max_im": float(np.max(im)) if len(im) else 0.0,
        "max_mm": float(np.max(mm)) if len(mm) else 0.0,
        "max_pending_im": float(np.max(pending_im)) if len(pending_im) else 0.0,
        "pending_status": "UNVERIFIED" if pending_unverified else "from_constituent_orders_or_none",
        "rejected_entry_days": rejected,
        "first_reject_day": reject_day,
        "liquidated": liquidated,
        "liquidation_day": liq_day,
        "min_stress_equity": min_stress,
        "margin_schedule": "constant_proxy",
        "shared_account": "TAPE_ADDITIVE_INTEGER_COPIES",
        "joint_engine_replay": False,
    }


def _survival_capital(path_one: Dict[str, object], books: Dict[str, ReconBook], keys: Sequence[str], calendar: pd.DatetimeIndex) -> float:
    arrays = [_sleeve_on_calendar(books[k], calendar, 1.0) for k in keys]
    comb = _combine(arrays)
    close_pnl = comb["close"] - comb["close"][0]
    stress_pnl = comb["stress"] - comb["stress"][0]
    need = 0.0
    prev_units = 0.0
    prev_close = 0.0
    for i, key_units in enumerate(comb["units"]):
        im = 0.0
        mm = 0.0
        for key, arr in zip(keys, arrays):
            inst = books[key].spec.instrument
            u = abs(float(arr["units"][i]))
            im += u * CME_IM.get(inst, 0.0)
            mm += u * CME_MM.get(inst, 0.0)
        if mm > 0:
            need = max(need, mm - float(stress_pnl[i]))
        if float(key_units) > prev_units + 1e-9 and im > 0:
            need = max(need, im / (1.0 - FREE_EQUITY_BUFFER) - float(prev_close))
        prev_units = float(key_units)
        prev_close = float(close_pnl[i])
    return float(need)


def _leaders(frame: pd.DataFrame, field: str, n: int = 10, mask: Optional[pd.Series] = None) -> pd.DataFrame:
    ok = frame[frame["status"] == "ok"].copy()
    if mask is not None:
        ok = ok[mask.reindex(ok.index).fillna(False)]
    ok = ok[np.isfinite(ok[field])]
    if field in {"ns", "common_ns", "holdout_ns", "integer_ns", "integer_cagr"}:
        stress_col = "max_mtm_stress_dd" if "ns" in field or field == "ns" else "max_mtm_stress_dd"
        if field.startswith("integer"):
            stress_col = "integer_stress" if "integer_stress" in ok.columns else stress_col
        if stress_col in ok.columns and "starting_capital" in ok.columns:
            cap = ok["starting_capital"] if not field.startswith("integer") else ok.get("integer_capital", ok["starting_capital"])
            ok = ok[ok[stress_col].abs() > 0.01 * cap]
    ok = ok.sort_values(field, ascending=False).head(n)
    ok.insert(0, "rank", range(1, len(ok) + 1))
    ok.insert(1, "metric", field)
    return ok


def _rank_map(frame: pd.DataFrame, field: str) -> Dict[str, int]:
    ok = frame[(frame["status"] == "ok") & np.isfinite(frame[field])].sort_values(field, ascending=False)
    return {bid: i for i, bid in enumerate(ok["basket_id"], 1)}


def run_universe(series: str, books: Dict[str, ReconBook], orig_hub: Path) -> Dict[str, object]:
    out_hub = HUB / ("cfd" if series == "A" else "futures")
    out_hub.mkdir(parents=True, exist_ok=True)
    catalog_ids = list(books)
    orig = pd.read_csv(orig_hub / "ALL_BASKETS.csv")
    orig_ok = orig[orig["status"] == "ok"].copy()
    combos = list(itertools.combinations(sorted(catalog_ids), 2)) + list(itertools.combinations(sorted(catalog_ids), 3))
    expected = 5456 if series == "A" else 16215
    if len(combos) != expected:
        raise RuntimeError("basket count %d != %d" % (len(combos), expected))

    if series == "A":
        common_start, common_end = pd.Timestamp("2016-12-12"), pd.Timestamp("2025-07-14")
        cohort_start, cohort_end = common_start, common_end
    else:
        common_start, common_end = pd.Timestamp("2021-03-04"), pd.Timestamp("2023-08-16")
        cohort_start, cohort_end = pd.Timestamp("2021-03-04"), pd.Timestamp("2026-03-03")

    native_stress = {k: _native_stress(books[k]) for k in catalog_ids}
    rows = []
    feas_rows = []
    yearly_rows = []
    recon_rows = []
    _progress("%s enumerating %d baskets" % (series, len(combos)))
    for idx, combo in enumerate(combos, 1):
        keys = tuple(sorted(combo))
        bid = "+".join(keys)
        n = len(keys)
        start, end = _coverage_window(books, keys)
        cal, dropped_unknown = _sync_calendar(books, keys, start, end)
        related = any(books[k].related_variant or k in (RELATED_A if series == "A" else RELATED_F) for k in keys)
        primary = all(not books[k].related_variant for k in keys)
        instruments = [books[k].spec.instrument for k in keys]
        families = [books[k].spec.family for k in keys]
        if len(cal) < 40:
            rows.append(
                {
                    "basket_id": bid,
                    "members": n,
                    "status": "insufficient_known_calendar",
                    "days": int(len(cal)),
                    "dropped_unknown_days": dropped_unknown,
                    "shared_start": str(start.date()),
                    "shared_end": str(end.date()),
                }
            )
            continue
        scales = {k: _scale_dd50(native_stress[k]) for k in keys}
        arrays = [_sleeve_on_calendar(books[k], cal, scales[k]) for k in keys]
        comb = _combine(arrays)
        capital = SLEEVE_CAPITAL * n
        met = _metrics_from_path(comb["close"], comb["stress"], comb["realized"], capital, cal)
        pair_corrs = []
        sleeve_pnls = [(arr["close"] - arr["close"][0]) for arr in arrays]
        for i, j in itertools.combinations(range(n), 2):
            pa = np.diff(sleeve_pnls[i], prepend=sleeve_pnls[i][0])
            pb = np.diff(sleeve_pnls[j], prepend=sleeve_pnls[j][0])
            pa[0] = 0.0
            pb[0] = 0.0
            pair_corrs.append(_pair_corr(pa, pb))
        common_met = {}
        if cal[0] <= common_start and cal[-1] >= common_end:
            ccal = cal[(cal >= common_start) & (cal <= common_end)]
            if len(ccal) >= 40:
                c_arrays = [_sleeve_on_calendar(books[k], ccal, scales[k]) for k in keys]
                ccomb = _combine(c_arrays)
                common_met = _metrics_from_path(ccomb["close"], ccomb["stress"], ccomb["realized"], capital, ccal)
        cohort_met = {}
        if series == "F" and cal[0] <= cohort_start and cal[-1] >= cohort_end:
            hcal = cal[(cal >= cohort_start) & (cal <= cohort_end)]
            if len(hcal) >= 40:
                h_arrays = [_sleeve_on_calendar(books[k], hcal, scales[k]) for k in keys]
                hcomb = _combine(h_arrays)
                cohort_met = _metrics_from_path(hcomb["close"], hcomb["stress"], hcomb["realized"], capital, hcal)
        hold_met = {}
        hd = cal[cal >= HOLDOUT_START]
        if len(hd) >= 40:
            h_arrays = [_sleeve_on_calendar(books[k], hd, scales[k]) for k in keys]
            hcomb = _combine(h_arrays)
            hold_met = _metrics_from_path(hcomb["close"], hcomb["stress"], hcomb["realized"], capital, hd)
        causal_met = {}
        warmup_end = pd.Timestamp(year=cal[0].year + 2, month=1, day=1) - pd.Timedelta(days=1)
        if cal[-1] > warmup_end:
            warm_cal = cal[cal <= warmup_end]
            oos_cal = cal[cal > warmup_end]
            if len(warm_cal) > 60 and len(oos_cal) > 40:
                causal_scales = {}
                ok_warm = True
                for k in keys:
                    warm_arr = _sleeve_on_calendar(books[k], warm_cal, 1.0)
                    warm_met = _metrics_from_path(warm_arr["close"], warm_arr["stress"], warm_arr["realized"], SLEEVE_CAPITAL, warm_cal)
                    if not np.isfinite(warm_met.get("stress_dd_usd", np.nan)):
                        ok_warm = False
                        break
                    causal_scales[k] = _scale_dd50(warm_met.get("stress_dd_usd") or 0.0)
                if ok_warm:
                    causal_arrays = [_sleeve_on_calendar(books[k], oos_cal, causal_scales[k]) for k in keys]
                    causal = _combine(causal_arrays)
                    causal_met = _metrics_from_path(causal["close"], causal["stress"], causal["realized"], capital, oos_cal)
                    causal_met["oos_start"] = str(oos_cal[0].date())
                    causal_met["warmup_days"] = int(len(warm_cal))
                    causal_met["oos_days"] = int(len(oos_cal))

        row = {
            "basket_id": bid,
            "members": n,
            "books": bid,
            "unique_instruments": len(set(instruments)),
            "unique_families": len(set(families)),
            "related_variant_basket": related,
            "primary_basket": primary,
            "prior_opposed_basket": any(k in PRIOR_OPPOSED for k in keys),
            "micros_only": all(inst in MICROS for inst in instruments) if series == "F" else False,
            "status": "ok",
            "shared_start": str(cal[0].date()),
            "shared_end": str(cal[-1].date()),
            "days": int(len(cal)),
            "dropped_unknown_days": dropped_unknown,
            "calendar": "native_union_confirmed_sitout",
            "sizing": "DD50_retrospective",
            "dd50_scales": json.dumps({k: round(scales[k], 6) for k in keys}),
            **{k: met.get(k) for k in met if k != "year_map"},
            "mean_pair_corr": float(np.nanmean(pair_corrs)) if pair_corrs else float("nan"),
            "common_days": common_met.get("days"),
            "common_net": common_met.get("net_usd"),
            "common_ns": common_met.get("ns"),
            "common_cagr": common_met.get("cagr"),
            "common_sharpe": common_met.get("sharpe"),
            "common_calmar": common_met.get("calmar"),
            "common_stress": common_met.get("max_mtm_stress_dd"),
            "common_terminal": common_met.get("terminal_equity"),
            "cohort_ns": cohort_met.get("ns"),
            "cohort_cagr": cohort_met.get("cagr"),
            "cohort_days": cohort_met.get("days"),
            "holdout_net": hold_met.get("net_usd"),
            "holdout_ns": hold_met.get("ns"),
            "holdout_cagr": hold_met.get("cagr"),
            "holdout_sharpe": hold_met.get("sharpe"),
            "causal_oos_net": causal_met.get("net_usd"),
            "causal_oos_ns": causal_met.get("ns"),
            "causal_oos_start": causal_met.get("oos_start"),
            "causal_warmup_days": causal_met.get("warmup_days"),
            "joint_broker": "UNVERIFIED",
        }

        if series == "F":
            native_im = 0.0
            native_mm = 0.0
            for k in keys:
                units = max(books[k].max_open_units, 1.0)
                native_im += units * CME_IM.get(books[k].spec.instrument, 0.0)
                native_mm += units * CME_MM.get(books[k].spec.instrument, 0.0)
            min_inception = native_im / (1.0 - FREE_EQUITY_BUFFER) if native_im else float("nan")
            one = _integer_path(books, keys, cal, 1, min_inception, CME_IM, CME_MM)
            surv_cap = _survival_capital(one, books, keys, cal)
            feas = {
                "basket_id": bid,
                "arith_dd50_terminal": met.get("terminal_equity"),
                "arith_dd50_ns": met.get("ns"),
                "arith_dd50_cagr": met.get("cagr"),
                "arith_dd50_stress": met.get("max_mtm_stress_dd"),
                "native_im_cme": native_im,
                "native_mm_cme": native_mm,
                "min_inception_capital_cme": min_inception,
                "min_path_survival_capital_cme": surv_cap,
                "margin_schedule": "constant_CME_proxy",
                "tradovate_label": "constant_Tradovate_proxy_sensitivity",
                "buffer": FREE_EQUITY_BUFFER,
                "one_copy_status": one.get("status"),
                "one_copy_survived": one.get("survived"),
                "one_copy_terminal": one.get("terminal_equity"),
                "one_copy_net": one.get("net_usd"),
                "one_copy_cagr": one.get("cagr"),
                "one_copy_ns": one.get("ns"),
                "one_copy_stress": one.get("max_mtm_stress_dd"),
                "one_copy_max_util": one.get("max_margin_util"),
                "one_copy_rejected": one.get("rejected_entry_days"),
                "one_copy_liquidated": one.get("liquidated"),
                "pending_status": one.get("pending_status"),
                "shared_account": one.get("shared_account"),
            }
            for cap, label in ((100000.0, "cap100k"), (150000.0, "cap150k"), (200000.0, "cap200k")):
                copies = int(math.floor((cap * (1.0 - FREE_EQUITY_BUFFER)) / native_im)) if native_im else 0
                path = _integer_path(books, keys, cal, copies, cap, CME_IM, CME_MM) if copies >= 1 else {"copies": 0, "status": "infeasible", "survived": False}
                feas["%s_copies" % label] = copies if copies >= 1 else 0
                feas["%s_status" % label] = path.get("status")
                feas["%s_survived" % label] = path.get("survived")
                feas["%s_terminal" % label] = path.get("terminal_equity")
                feas["%s_net" % label] = path.get("net_usd")
                feas["%s_cagr" % label] = path.get("cagr")
                feas["%s_ns" % label] = path.get("ns")
                feas["%s_stress" % label] = path.get("max_mtm_stress_dd")
                feas["%s_max_util" % label] = path.get("max_margin_util")
                feas["%s_rejected" % label] = path.get("rejected_entry_days")
                feas["%s_liquidated" % label] = path.get("liquidated")
            trad_im = 0.0
            for k in keys:
                trad_im += max(books[k].max_open_units, 1.0) * TRADOVATE_IM.get(books[k].spec.instrument, 0.0)
            feas["native_im_tradovate"] = trad_im
            feas["min_inception_capital_tradovate"] = trad_im / (1.0 - FREE_EQUITY_BUFFER) if trad_im else float("nan")
            feas_rows.append(feas)
            row["integer_capital"] = 100000.0
            row["integer_copies_100k"] = feas["cap100k_copies"]
            row["integer_ns"] = feas.get("cap100k_ns")
            row["integer_cagr"] = feas.get("cap100k_cagr")
            row["integer_stress"] = feas.get("cap100k_stress")
            row["integer_terminal"] = feas.get("cap100k_terminal")
            row["min_inception_capital"] = min_inception
            row["min_path_survival_capital"] = surv_cap
            row["one_copy_ns"] = one.get("ns")
            row["one_copy_cagr"] = one.get("cagr")

        rows.append(row)
        recon_rows.append(
            {
                "basket_id": bid,
                "starting_capital": capital,
                "realized_net": met.get("realized_net_usd"),
                "unrealized_net": met.get("unrealized_net_usd"),
                "terminal_equity": met.get("terminal_equity"),
                "recon_error": (capital + (met.get("realized_net_usd") or 0) + (met.get("unrealized_net_usd") or 0)) - (met.get("terminal_equity") or 0),
            }
        )
        for year, val in (met.get("year_map") or {}).items():
            yearly_rows.append({"basket_id": bid, "year": year, "net_usd": val})
        if idx % 250 == 0:
            _progress("%s processed %d/%d" % (series, idx, len(combos)))

    frame = pd.DataFrame(rows)
    frame.to_csv(out_hub / "ALL_BASKETS.csv", index=False)
    pd.DataFrame(recon_rows).to_csv(out_hub / "ACCOUNTING_RECONCILIATION.csv", index=False)
    pd.DataFrame(yearly_rows).to_csv(out_hub / "YEARLY_RETURNS.csv", index=False)
    if feas_rows:
        pd.DataFrame(feas_rows).to_csv(out_hub / "INTEGER_CAPITAL.csv", index=False)

    # Before / after versus original intersection calendar.
    compare = orig_ok.merge(frame, on="basket_id", how="outer", suffixes=("_orig", "_corr"))
    keep = [
        "basket_id",
        "members_orig",
        "days_orig",
        "days_corr",
        "net_usd_orig",
        "net_usd_corr",
        "terminal_equity_orig",
        "terminal_equity_corr",
        "max_mtm_stress_dd_orig",
        "max_mtm_stress_dd_corr",
        "max_peak_rel_mtm_dd_orig",
        "max_peak_rel_mtm_dd_corr",
        "ns_orig",
        "ns_corr",
        "cagr_orig",
        "cagr_corr",
        "sharpe_orig",
        "sharpe_corr",
        "sortino_orig",
        "sortino_corr",
        "calmar_orig",
        "calmar_corr",
        "mean_pair_corr_orig",
        "mean_pair_corr_corr",
        "positive_years_orig",
        "positive_years_corr",
        "negative_years_orig",
        "negative_years_corr",
        "median_recovery_days_orig",
        "median_recovery_days_corr",
        "holdout_ns_orig",
        "holdout_ns_corr",
        "common_ns_orig",
        "common_ns_corr",
        "common_cagr_orig",
        "common_cagr_corr",
        "causal_oos_ns_orig",
        "causal_oos_ns_corr",
        "worst_roll_63_orig",
        "worst_roll_63_corr",
        "worst_roll_126_orig",
        "worst_roll_126_corr",
        "worst_roll_252_orig",
        "worst_roll_252_corr",
    ]
    for col in keep:
        if col not in compare.columns:
            compare[col] = np.nan
    compare[keep].to_csv(out_hub / "BEFORE_AFTER.csv", index=False)

    ok = frame[frame["status"] == "ok"].copy()
    boards = []
    if series == "A":
        specs = [
            ("common_ns", ok["common_ns"].notna(), "CFD/FX/metals common-window N/S"),
            ("common_cagr", ok["common_cagr"].notna(), "CFD/FX/metals common-window CAGR"),
            ("holdout_ns", ok["holdout_ns"].notna(), "Holdout N/S"),
            ("sharpe", ok["sharpe"].notna(), "Sharpe"),
            ("calmar", ok["calmar"].notna(), "Calmar"),
            ("ns", ok["ns"].notna(), "Max-history N/S"),
        ]
    else:
        specs = [
            ("ns", ok["ns"].notna(), "Futures arithmetic N/S"),
            ("integer_ns", ok["integer_ns"].notna() if "integer_ns" in ok.columns else ok["ns"].notna(), "Futures integer-sized N/S"),
            ("integer_cagr", ok["integer_cagr"].notna() if "integer_cagr" in ok.columns else ok["cagr"].notna(), "Futures integer-sized CAGR"),
            ("holdout_ns", ok["holdout_ns"].notna(), "Holdout N/S"),
            ("sharpe", ok["sharpe"].notna(), "Sharpe"),
            ("calmar", ok["calmar"].notna(), "Calmar"),
        ]
    related_mask = ~ok["related_variant_basket"].astype(bool)
    pair_mask = ok["members"] == 2
    triple_mask = ok["members"] == 3
    for field, base_mask, title in specs:
        for subset_name, subset in (
            ("pairs", pair_mask),
            ("triples", triple_mask),
            ("combined", pd.Series(True, index=ok.index)),
            ("ex_related", related_mask),
        ):
            lead = _leaders(ok, field, 10, base_mask & subset)
            lead["board"] = title
            lead["subset"] = subset_name
            boards.append(lead)
        if series == "F":
            lead = _leaders(ok, field, 10, base_mask & ~ok["prior_opposed_basket"].astype(bool))
            lead["board"] = title
            lead["subset"] = "ex_prior_opposed"
            boards.append(lead)
            lead = _leaders(ok, field, 10, base_mask & ok["micros_only"].astype(bool))
            lead["board"] = title
            lead["subset"] = "micros_only"
            boards.append(lead)
    if series == "F" and "min_inception_capital" in ok.columns:
        tmp = ok.copy()
        tmp["neg_inception"] = -tmp["min_inception_capital"]
        tmp["neg_survival"] = -tmp["min_path_survival_capital"]
        for field, title in (("neg_inception", "Minimum inception capital"), ("neg_survival", "Minimum observed path-survival capital")):
            for subset_name, subset in (("pairs", pair_mask), ("triples", triple_mask), ("combined", pd.Series(True, index=ok.index)), ("micros_only", ok["micros_only"].astype(bool)), ("ex_prior_opposed", ~ok["prior_opposed_basket"].astype(bool))):
                lead = _leaders(tmp, field, 10, subset)
                lead["board"] = title
                lead["subset"] = subset_name
                lead["value"] = -lead[field]
                boards.append(lead)
    if boards:
        pd.concat(boards, ignore_index=True).to_csv(out_hub / "LEADERBOARDS.csv", index=False)

    # Rank changes for original leaders.
    rank_rows = []
    for field_orig, field_corr in (("ns", "ns"), ("cagr", "cagr"), ("sharpe", "sharpe"), ("common_ns", "common_ns"), ("holdout_ns", "holdout_ns")):
        if field_orig not in orig_ok.columns or field_corr not in ok.columns:
            continue
        old = _rank_map(orig_ok.rename(columns={}), field_orig)
        new = _rank_map(ok, field_corr)
        for bid, old_rank in list(old.items())[:25]:
            rank_rows.append(
                {
                    "metric": field_orig,
                    "basket_id": bid,
                    "orig_rank": old_rank,
                    "corr_rank": new.get(bid),
                    "rank_change": (new.get(bid) - old_rank) if bid in new else None,
                }
            )
    pd.DataFrame(rank_rows).to_csv(out_hub / "RANK_CHANGES.csv", index=False)

    summary = {
        "series": series,
        "baskets": int(len(frame)),
        "ok": int((frame["status"] == "ok").sum()),
        "median_days_corr": float(ok["days"].median()) if len(ok) else None,
        "median_ns_corr": float(ok["ns"].median()) if len(ok) else None,
        "median_pair_ns": float(ok.loc[ok["members"] == 2, "ns"].median()) if len(ok) else None,
        "median_triple_ns": float(ok.loc[ok["members"] == 3, "ns"].median()) if len(ok) else None,
        "median_sharpe": float(ok["sharpe"].median()) if len(ok) else None,
        "causal_missing": int(ok["causal_oos_ns"].isna().sum()) if len(ok) else None,
        "median_days_orig": float(orig_ok["days"].median()),
        "median_ns_orig": float(orig_ok["ns"].median()),
        "median_sharpe_orig": float(orig_ok["sharpe"].median()),
    }
    (out_hub / "SUMMARY.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def _investigation_rows(books: Dict[str, ReconBook]) -> List[Dict[str, object]]:
    rows = []
    for key, book in books.items():
        rows.append(
            {
                "book_id": key,
                "instrument": book.spec.instrument,
                "family": book.spec.family,
                "orig_tape_days": book.orig_days,
                "recon_days": book.recon_days,
                "confirmed_sitout_days": book.sitout_days,
                "confirmed_market_closed_days": book.closed_days,
                "unknown_days": book.unknown_count,
                "tape_days_not_in_daily_bars": book.tape_not_in_market,
                "coverage_start": str(book.coverage_start.date()),
                "coverage_end": str(book.coverage_end.date()),
                "native_mark_net": book.native_mark_net,
                "native_eod_net": book.native_eod_net,
                "campaign_net": book.campaign_net,
                "campaigns": book.campaigns,
                "fills": book.fills,
                "pending_status": book.pending_status,
                "notes": "|".join(book.notes),
            }
        )
    return rows


def _standalone_rows(books: Dict[str, ReconBook]) -> List[Dict[str, object]]:
    rows = []
    for key, book in books.items():
        met = _metrics_from_path(
            book.daily["close_equity_usd"].to_numpy(float),
            book.daily["intrabar_stress_equity_usd"].to_numpy(float),
            book.daily["realized_usd"].to_numpy(float),
            SLEEVE_CAPITAL,
            book.daily.index,
        )
        rows.append({"book_id": key, **{k: met.get(k) for k in met if k != "year_map"}, "orig_days": book.orig_days, "recon_days": book.recon_days})
    return rows


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--universe", choices=["cfd", "futures", "both"], default="both")
    parser.add_argument("--reuse-cache", action="store_true")
    args = parser.parse_args(argv)
    HUB.mkdir(parents=True, exist_ok=True)
    run_id = begin_run(
        run_class="sidecar",
        variant_slug="certified_basket_calendar_capital_recon",
        instrument="MULTI",
        hub_path=str(HUB.relative_to(REPO)),
        notes="A9-AP/F9-FP calendar and integer-capital reconciliation",
    )
    try:
        _progress("loading market calendars")
        market_cache = {inst: _market_days(inst) for inst in DAILY_BARS}
        books_a: Dict[str, ReconBook] = {}
        books_f: Dict[str, ReconBook] = {}
        if args.universe in {"cfd", "both"}:
            for spec in cfd_catalog():
                cached = _load_cached_book("A", spec) if args.reuse_cache else None
                if cached is not None:
                    _progress("cache A %s" % spec.book_id)
                    books_a[spec.book_id] = cached
                    continue
                _progress("reconstruct A %s" % spec.book_id)
                books_a[spec.book_id] = reconstruct_book(spec, market_cache)
                _save_cached_book("A", books_a[spec.book_id])
            _write_csv(HUB / "cfd" / "CALENDAR_INVESTIGATION.csv", _investigation_rows(books_a))
            _write_csv(HUB / "cfd" / "STANDALONE_RECON.csv", _standalone_rows(books_a))
        if args.universe in {"futures", "both"}:
            for spec in futures_catalog():
                cached = _load_cached_book("F", spec) if args.reuse_cache else None
                if cached is not None:
                    _progress("cache F %s" % spec.book_id)
                    books_f[spec.book_id] = cached
                    continue
                _progress("reconstruct F %s" % spec.book_id)
                books_f[spec.book_id] = reconstruct_book(spec, market_cache)
                _save_cached_book("F", books_f[spec.book_id])
            _write_csv(HUB / "futures" / "CALENDAR_INVESTIGATION.csv", _investigation_rows(books_f))
            _write_csv(HUB / "futures" / "STANDALONE_RECON.csv", _standalone_rows(books_f))

        summaries = {}
        if books_a:
            summaries["A"] = run_universe("A", books_a, ORIG_A)
        if books_f:
            summaries["F"] = run_universe("F", books_f, ORIG_F)
        (HUB / "SUMMARY.json").write_text(json.dumps(summaries, indent=2, default=str), encoding="utf-8")
        complete_run(run_id, notes="calendar/capital recon complete", meta=summaries)
        _progress("complete")
        if args.email:
            body = [
                "A9-AP / F9-FP calendar and capital reconciliation complete.",
                "Hub: live/state/certified_basket_calendar_capital_recon/",
                "Original exhaustive hubs preserved.",
                "Research only / continue paper.",
                json.dumps(summaries, indent=2, default=str),
            ]
            (HUB / "EMAIL.txt").write_text("\n".join(body), encoding="utf-8")
            send_email(subject="potions: A9-AP/F9-FP calendar recon complete", body="\n".join(body))
        return 0
    except Exception:
        fail_run(run_id, notes=traceback.format_exc()[-1500:])
        if args.email:
            send_email(subject="potions: A9-AP/F9-FP calendar recon crashed", body=traceback.format_exc())
        raise


if __name__ == "__main__":
    raise SystemExit(main())
