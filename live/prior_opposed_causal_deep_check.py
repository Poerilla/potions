"""Point-in-time condition deep-check for prior-opposed futures books.

This is an additive research audit. It never changes strategy entries or exits.
It aggregates an existing ``unit_trades.csv`` into campaigns, attaches features
that were observable before each entry, and applies chronological and
selection-aware checks to candidate conditions.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd


NY = "America/New_York"
DEFAULT_SEED = 20261125


def max_drawdown(values: Iterable[float]) -> float:
    arr = np.asarray(list(values), dtype=float)
    if arr.size == 0:
        return 0.0
    peaks = np.maximum.accumulate(arr)
    return float((arr - peaks).min())


def profit_factor(values: Iterable[float]) -> float:
    arr = np.asarray(list(values), dtype=float)
    wins = float(arr[arr > 0].sum())
    losses = abs(float(arr[arr < 0].sum()))
    if losses <= 1e-12:
        return math.inf if wins > 0 else 0.0
    return wins / losses


def score(values: Iterable[float]) -> Dict[str, float]:
    arr = np.asarray(list(values), dtype=float)
    if arr.size == 0:
        return {
            "n": 0,
            "net": 0.0,
            "closed_dd": 0.0,
            "ns": 0.0,
            "wr": 0.0,
            "avg": 0.0,
            "pf": 0.0,
        }
    equity = np.cumsum(arr)
    dd = max_drawdown(equity)
    net = float(arr.sum())
    return {
        "n": int(arr.size),
        "net": net,
        "closed_dd": dd,
        "ns": net / abs(dd) if dd < -1e-12 else (99.0 if net > 0 else 0.0),
        "wr": float((arr > 0).mean()),
        "avg": float(arr.mean()),
        "pf": profit_factor(arr),
    }


def load_campaigns(unit_trades_path: Path) -> pd.DataFrame:
    units = pd.read_csv(unit_trades_path)
    required = {
        "trade_id",
        "direction",
        "entry_ts",
        "entry_price",
        "exit_ts",
        "exit_reason",
        "net_usd",
    }
    missing = required.difference(units.columns)
    if missing:
        raise ValueError("unit trade tape is missing columns: %s" % sorted(missing))
    units["entry_ts"] = pd.to_datetime(units["entry_ts"], utc=True).dt.tz_convert(NY)
    units["exit_ts"] = pd.to_datetime(units["exit_ts"], utc=True).dt.tz_convert(NY)
    units["entry_price"] = pd.to_numeric(units["entry_price"], errors="coerce")
    units["net_usd"] = pd.to_numeric(units["net_usd"], errors="coerce").fillna(0.0)
    rows: List[Dict[str, object]] = []
    for trade_id, group in units.sort_values(["entry_ts", "unit_id"]).groupby(
        "trade_id", sort=False
    ):
        first = group.iloc[0]
        direction = str(first["direction"]).lower()
        side = "long" if direction.startswith("long") else "short"
        entry_ts = pd.Timestamp(group["entry_ts"].min())
        rows.append(
            {
                "campaign_id": str(trade_id),
                "trade_id": str(trade_id),
                "side": side,
                "entry_ts": entry_ts,
                "entry_price": float(first["entry_price"]),
                "exit_ts": pd.Timestamp(group["exit_ts"].max()),
                "net_usd": float(group["net_usd"].sum()),
                "units": int(len(group)),
                "exit_path": "|".join(group["exit_reason"].astype(str).tolist()),
            }
        )
    campaigns = pd.DataFrame(rows).sort_values("entry_ts").reset_index(drop=True)
    if campaigns.empty:
        raise ValueError("unit trade tape produced no campaigns")
    campaigns["session_date"] = campaigns["entry_ts"].dt.strftime("%Y-%m-%d")
    campaigns["year"] = campaigns["entry_ts"].dt.year.astype(int)
    return campaigns


def _to_ny_index(values: Iterable[object]) -> pd.DatetimeIndex:
    idx = pd.to_datetime(values, utc=True, errors="coerce")
    return pd.DatetimeIndex(idx).tz_convert(NY)


def _market_symbol_mask(symbols: pd.Series, market: str) -> pd.Series:
    market = market.lower()
    if market == "mnq":
        return symbols.str.startswith("MNQ", na=False)
    if market == "nq":
        return symbols.str.startswith("NQ", na=False) & ~symbols.str.startswith(
            "MNQ", na=False
        )
    if market == "mes":
        return symbols.str.startswith("MES", na=False)
    if market == "es":
        return symbols.str.startswith("ES", na=False) & ~symbols.str.startswith(
            "MES", na=False
        )
    if market == "mym":
        return symbols.str.startswith("MYM", na=False)
    if market == "ym":
        return symbols.str.startswith("YM", na=False) & ~symbols.str.startswith(
            "MYM", na=False
        )
    raise ValueError("unsupported market %r" % market)


def _build_rth_daily_csv(
    minute_path: Path, market: str, chunksize: int = 500_000
) -> pd.DataFrame:
    """Stream a multi-contract CSV while preserving the replay's contract rule."""
    full_day_volume: Dict[Tuple[str, str], float] = {}
    rth_by_contract: Dict[Tuple[str, str], Dict[str, object]] = {}
    usecols = ["ts_event", "open", "high", "low", "close", "volume", "symbol"]

    for chunk in pd.read_csv(minute_path, usecols=usecols, chunksize=chunksize):
        symbols = chunk["symbol"].astype(str)
        keep = ~symbols.str.contains("-", na=False) & _market_symbol_mask(
            symbols, market
        )
        chunk = chunk.loc[keep].copy()
        if chunk.empty:
            continue
        chunk["ts"] = pd.to_datetime(chunk["ts_event"], utc=True, errors="coerce").dt.tz_convert(NY)
        chunk = chunk.dropna(subset=["ts"])
        if chunk.empty:
            continue
        chunk["session_date"] = chunk["ts"].dt.strftime("%Y-%m-%d")
        for column in ("open", "high", "low", "close", "volume"):
            chunk[column] = pd.to_numeric(chunk[column], errors="coerce")
        chunk["volume"] = chunk["volume"].fillna(0.0)

        volume = chunk.groupby(["session_date", "symbol"], sort=False)["volume"].sum()
        for key, value in volume.items():
            full_day_volume[key] = full_day_volume.get(key, 0.0) + float(value)

        minute_of_day = chunk["ts"].dt.hour * 60 + chunk["ts"].dt.minute
        rth = chunk.loc[(minute_of_day >= 570) & (minute_of_day < 960)].dropna(
            subset=["open", "high", "low", "close"]
        )
        if rth.empty:
            continue
        grouped = (
            rth.sort_values("ts")
            .groupby(["session_date", "symbol"], sort=False)
            .agg(
                first_ts=("ts", "first"),
                last_ts=("ts", "last"),
                open=("open", "first"),
                high=("high", "max"),
                low=("low", "min"),
                close=("close", "last"),
                volume=("volume", "sum"),
                bars=("close", "size"),
            )
        )
        for key, values in grouped.iterrows():
            incoming = values.to_dict()
            state = rth_by_contract.get(key)
            if state is None:
                rth_by_contract[key] = incoming
                continue
            if pd.Timestamp(incoming["first_ts"]) < pd.Timestamp(state["first_ts"]):
                state["first_ts"] = incoming["first_ts"]
                state["open"] = incoming["open"]
            if pd.Timestamp(incoming["last_ts"]) > pd.Timestamp(state["last_ts"]):
                state["last_ts"] = incoming["last_ts"]
                state["close"] = incoming["close"]
            state["high"] = max(float(state["high"]), float(incoming["high"]))
            state["low"] = min(float(state["low"]), float(incoming["low"]))
            state["volume"] = float(state["volume"]) + float(incoming["volume"])
            state["bars"] = int(state["bars"]) + int(incoming["bars"])

    rows: List[Dict[str, object]] = []
    sessions = sorted({key[0] for key in full_day_volume})
    for session in sessions:
        candidates = [key for key in full_day_volume if key[0] == session]
        selected = sorted(
            candidates,
            key=lambda key: (-full_day_volume[key], key[1]),
        )[0]
        values = rth_by_contract.get(selected)
        if values is None:
            continue
        last_bar = pd.Timestamp(values["last_ts"])
        rows.append(
            {
                "session_date": session,
                "open": float(values["open"]),
                "high": float(values["high"]),
                "low": float(values["low"]),
                "close": float(values["close"]),
                "volume": float(values["volume"]),
                "bars": int(values["bars"]),
                "last_bar_ts": last_bar,
                "available_at": last_bar + pd.Timedelta(minutes=1),
            }
        )
    return pd.DataFrame(rows).sort_values("available_at").reset_index(drop=True)


def build_rth_daily(minute_path: Path, market: str) -> pd.DataFrame:
    """Aggregate genuine 09:30-15:59 bars; features become live after last bar."""
    if minute_path.suffix.lower() == ".csv":
        daily = _build_rth_daily_csv(minute_path, market)
        if daily.empty:
            raise ValueError("no RTH daily bars built from %s" % minute_path)
        return daily

    from .v2b_strategy_cross_market_replay import load_1m_by_ny_date_any

    by_day = load_1m_by_ny_date_any(minute_path.resolve(), market.lower())
    rows: List[Dict[str, object]] = []
    start_time = pd.Timestamp("09:30").time()
    end_time = pd.Timestamp("16:00").time()
    for session, raw in sorted(by_day.items()):
        if raw is None or raw.empty:
            continue
        frame = raw.copy()
        frame.index = _to_ny_index(frame.index)
        mask = (
            np.asarray([stamp.date() == session for stamp in frame.index])
            & np.asarray([start_time <= stamp.time() < end_time for stamp in frame.index])
        )
        rth = frame.loc[mask].sort_index()
        if rth.empty:
            continue
        for col in ("open", "high", "low", "close"):
            rth[col] = pd.to_numeric(rth[col], errors="coerce")
        rth = rth.dropna(subset=["open", "high", "low", "close"])
        if rth.empty:
            continue
        rows.append(
            {
                "session_date": session.isoformat(),
                "open": float(rth.iloc[0]["open"]),
                "high": float(rth["high"].max()),
                "low": float(rth["low"].min()),
                "close": float(rth.iloc[-1]["close"]),
                "volume": float(pd.to_numeric(rth.get("volume", 0.0), errors="coerce").fillna(0.0).sum())
                if "volume" in rth.columns
                else 0.0,
                "bars": int(len(rth)),
                "last_bar_ts": pd.Timestamp(rth.index[-1]),
                "available_at": pd.Timestamp(rth.index[-1]) + pd.Timedelta(minutes=1),
            }
        )
    daily = pd.DataFrame(rows).sort_values("available_at").reset_index(drop=True)
    if daily.empty:
        raise ValueError("no RTH daily bars built from %s" % minute_path)
    return daily


def load_rth_daily(path: Path) -> pd.DataFrame:
    daily = pd.read_csv(path)
    required = {"session_date", "open", "high", "low", "close", "available_at"}
    missing = required.difference(daily.columns)
    if missing:
        raise ValueError("RTH daily cache is missing columns: %s" % sorted(missing))
    daily["available_at"] = pd.to_datetime(daily["available_at"], utc=True).dt.tz_convert(NY)
    if "last_bar_ts" in daily.columns:
        daily["last_bar_ts"] = pd.to_datetime(daily["last_bar_ts"], utc=True).dt.tz_convert(NY)
    for col in ("open", "high", "low", "close", "volume"):
        if col in daily.columns:
            daily[col] = pd.to_numeric(daily[col], errors="coerce")
    return daily.sort_values("available_at").drop_duplicates("session_date", keep="last").reset_index(drop=True)


def rsi_wilder(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    up = delta.clip(lower=0.0)
    down = -delta.clip(upper=0.0)
    avg_up = up.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_down = down.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    rs = avg_up / avg_down.replace(0.0, np.nan)
    return 100.0 - 100.0 / (1.0 + rs)


def _last_percentile(values: np.ndarray) -> float:
    clean = values[np.isfinite(values)]
    if clean.size == 0:
        return np.nan
    return float((clean <= clean[-1]).mean())


def build_daily_features(rth_daily: pd.DataFrame) -> pd.DataFrame:
    daily = rth_daily.copy().sort_values("available_at").reset_index(drop=True)
    prev_close = daily["close"].shift(1)
    true_range = pd.concat(
        [
            daily["high"] - daily["low"],
            (daily["high"] - prev_close).abs(),
            (daily["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    daily["atr14"] = true_range.rolling(14, min_periods=14).mean()
    daily["atr_percentile"] = daily["atr14"].rolling(252, min_periods=60).apply(
        _last_percentile, raw=True
    )
    daily["rsi14"] = rsi_wilder(daily["close"], 14)

    for length in (20, 50, 150, 200):
        name = "sma%d" % length
        daily[name] = daily["close"].rolling(length, min_periods=length).mean()
        live_ma = daily[name].shift(1)
        # This is the actual level tested during the session.  Keep it separate
        # from ``smaN``, which includes this session's close and is only known
        # after the retest session has completed.
        daily["prior_session_retest_ma%d_level" % length] = live_ma
        daily["prior_session_retest_ma%d" % length] = (
            (daily["low"] <= live_ma) & (daily["high"] >= live_ma)
        )
        daily["prior_session_retest_ma%d_valid" % length] = live_ma.notna()

    daily["sma_stack_bull"] = (
        (daily["sma20"] > daily["sma50"])
        & (daily["sma50"] > daily["sma150"])
        & (daily["sma150"] > daily["sma200"])
    )
    daily["sma_stack_bear"] = (
        (daily["sma20"] < daily["sma50"])
        & (daily["sma50"] < daily["sma150"])
        & (daily["sma150"] < daily["sma200"])
    )
    daily["rsi_bucket"] = pd.cut(
        daily["rsi14"],
        bins=[-0.1, 30.0, 45.0, 55.0, 70.0, 100.1],
        labels=["rsi_le30", "rsi_30_45", "rsi_45_55", "rsi_55_70", "rsi_ge70"],
    ).astype(str)
    return daily


def attach_daily_features(campaigns: pd.DataFrame, daily: pd.DataFrame) -> pd.DataFrame:
    feature_cols = [
        "session_date",
        "available_at",
        "open",
        "high",
        "low",
        "close",
        "atr14",
        "atr_percentile",
        "rsi14",
        "rsi_bucket",
        "sma20",
        "sma50",
        "sma150",
        "sma200",
        "sma_stack_bull",
        "sma_stack_bear",
        "prior_session_retest_ma20",
        "prior_session_retest_ma20_level",
        "prior_session_retest_ma20_valid",
        "prior_session_retest_ma50",
        "prior_session_retest_ma50_level",
        "prior_session_retest_ma50_valid",
        "prior_session_retest_ma150",
        "prior_session_retest_ma150_level",
        "prior_session_retest_ma150_valid",
        "prior_session_retest_ma200",
        "prior_session_retest_ma200_level",
        "prior_session_retest_ma200_valid",
    ]
    right = daily[feature_cols].copy().rename(
        columns={
            "session_date": "feature_session_date",
            "available_at": "daily_available_at",
            "open": "prior_rth_open",
            "high": "prior_rth_high",
            "low": "prior_rth_low",
            "close": "prior_rth_close",
        }
    )
    out = pd.merge_asof(
        campaigns.sort_values("entry_ts"),
        right.sort_values("daily_available_at"),
        left_on="entry_ts",
        right_on="daily_available_at",
        direction="backward",
        allow_exact_matches=True,
    )
    atr = out["atr14"].replace(0.0, np.nan)
    for length in (20, 50, 150, 200):
        sma = out["sma%d" % length]
        out["entry_distance_ma%d_atr" % length] = (out["entry_price"] - sma) / atr
        out["entry_near_ma%d" % length] = out["entry_distance_ma%d_atr" % length].abs() <= 0.25
        out["prior_close_above_ma%d" % length] = out["prior_rth_close"] > sma
    ma200_known = out["sma200"].notna() & out["prior_rth_close"].notna()
    out["ma200_side_align"] = ma200_known & (
        ((out["side"] == "long") & out["prior_close_above_ma200"])
        | ((out["side"] == "short") & ~out["prior_close_above_ma200"])
    )
    out["rsi_reversal_align"] = (
        ((out["side"] == "long") & (out["rsi14"] <= 30.0))
        | ((out["side"] == "short") & (out["rsi14"] >= 70.0))
    )
    out["rsi_momentum_align"] = (
        ((out["side"] == "long") & (out["rsi14"] >= 55.0))
        | ((out["side"] == "short") & (out["rsi14"] <= 45.0))
    )
    return out


def attach_calendar_features(campaigns: pd.DataFrame, events_path: Path) -> pd.DataFrame:
    events = pd.read_csv(events_path)
    required = {"date", "event_type", "causal_status"}
    missing = required.difference(events.columns)
    if missing:
        raise ValueError("event calendar is missing columns: %s" % sorted(missing))
    events["date"] = events["date"].astype(str)
    scheduled = events[events["causal_status"].astype(str) == "scheduled_calendar"]
    scheduled_sets = {
        event_type: set(group["date"].astype(str))
        for event_type, group in scheduled.groupby("event_type")
    }
    all_event_sets = {
        event_type: set(group["date"].astype(str))
        for event_type, group in events.groupby("event_type")
    }
    out = campaigns.copy()
    out["day_of_week"] = out["entry_ts"].dt.day_name()
    out["month"] = out["entry_ts"].dt.month.astype(int)
    out["week_of_month"] = ((out["entry_ts"].dt.day - 1) // 7 + 1).astype(int)
    for event_type in ("CPI", "NFP", "FOMC"):
        out["is_%s" % event_type.lower()] = out["session_date"].isin(
            scheduled_sets.get(event_type, set())
        )
    chair_dates = all_event_sets.get("FED_CHAIR_SPEECH", set()).union(
        all_event_sets.get("FED_CHAIR_TESTIMONY", set())
    )
    out["is_fed_chair_appearance"] = out["session_date"].isin(chair_dates)
    out["is_scheduled_macro"] = out[["is_cpi", "is_nfp", "is_fomc"]].any(axis=1)
    return out


def attach_completed_outcome_features(campaigns: pd.DataFrame) -> pd.DataFrame:
    """Use only campaigns whose exits are strictly earlier than this entry."""
    out = campaigns.sort_values("entry_ts").reset_index(drop=True).copy()
    rows: List[Dict[str, object]] = []
    prior: List[Dict[str, object]] = []
    for current in out.itertuples(index=False):
        entry_ts = pd.Timestamp(current.entry_ts)
        completed = [item for item in prior if pd.Timestamp(item["exit_ts"]) < entry_ts]
        completed.sort(key=lambda item: pd.Timestamp(item["exit_ts"]))
        nets = [float(item["net_usd"]) for item in completed]
        loss_streak = 0
        win_streak = 0
        for value in reversed(nets):
            if value < 0:
                loss_streak += 1
            else:
                break
        for value in reversed(nets):
            if value > 0:
                win_streak += 1
            else:
                break
        last5 = nets[-5:]
        last10 = nets[-10:]
        rows.append(
            {
                "prior_outcome_available_at": completed[-1]["exit_ts"] if completed else pd.NaT,
                "completed_campaigns_before_entry": len(completed),
                "prior_campaign_net": nets[-1] if nets else np.nan,
                "prior_loss_streak": loss_streak,
                "prior_win_streak": win_streak,
                "trailing5_avg_net": float(np.mean(last5)) if len(last5) == 5 else np.nan,
                "trailing5_win_rate": float(np.mean(np.asarray(last5) > 0)) if len(last5) == 5 else np.nan,
                "trailing10_avg_net": float(np.mean(last10)) if len(last10) == 10 else np.nan,
                "trailing10_pf": profit_factor(last10) if len(last10) == 10 else np.nan,
            }
        )
        prior.append(
            {
                "exit_ts": pd.Timestamp(current.exit_ts),
                "net_usd": float(current.net_usd),
            }
        )
    features = pd.DataFrame(rows)
    features["prior_outcome_available_at"] = pd.to_datetime(
        features["prior_outcome_available_at"], utc=True
    ).dt.tz_convert(NY)
    return pd.concat([out, features], axis=1)


def causality_violations(campaigns: pd.DataFrame) -> pd.DataFrame:
    rows: List[Dict[str, object]] = []
    checks = (
        ("daily", "daily_available_at"),
        ("completed_outcomes", "prior_outcome_available_at"),
    )
    for feature, column in checks:
        if column not in campaigns.columns:
            continue
        bad = campaigns[column].notna() & (campaigns[column] > campaigns["entry_ts"])
        for row in campaigns.loc[bad, ["campaign_id", "entry_ts", column]].itertuples(index=False):
            rows.append(
                {
                    "campaign_id": row.campaign_id,
                    "feature": feature,
                    "available_at": getattr(row, column),
                    "entry_ts": row.entry_ts,
                    "violation": "feature_available_after_entry",
                }
            )
    return pd.DataFrame(
        rows,
        columns=["campaign_id", "feature", "available_at", "entry_ts", "violation"],
    )


def feature_availability_ledger() -> pd.DataFrame:
    rows = [
        {
            "family": "calendar",
            "features": "weekday/month/week-of-month",
            "availability_rule": "deterministic before session",
            "deployment_eligible": True,
        },
        {
            "family": "scheduled_macro",
            "features": "CPI/NFP/FOMC date",
            "availability_rule": "official scheduled calendar; verify live calendar before session",
            "deployment_eligible": True,
        },
        {
            "family": "fed_chair",
            "features": "speech/testimony archive date",
            "availability_rule": "archive date only; announcement timestamp not preserved",
            "deployment_eligible": False,
        },
        {
            "family": "daily_htf",
            "features": "RTH SMA/RSI/ATR/retest",
            "availability_rule": "latest genuine RTH bar plus one minute, merged backward",
            "deployment_eligible": True,
        },
        {
            "family": "entry_fill_diagnostic",
            "features": "realized entry distance from completed-session MA",
            "availability_rule": "realized tape entry price; submitted order level/time not proven",
            "deployment_eligible": False,
        },
        {
            "family": "strategy_streak",
            "features": "prior result/streak/trailing 5/10",
            "availability_rule": "only exits strictly earlier than current entry",
            "deployment_eligible": True,
        },
        {
            "family": "prohibited",
            "features": "full-sample qcut/rank/future outcome/current incomplete bar",
            "availability_rule": "not calculated",
            "deployment_eligible": False,
        },
    ]
    return pd.DataFrame(rows)


def _condition(
    key: str,
    family: str,
    mask: pd.Series,
    *,
    deployment_eligible: bool = True,
    detail: str = "",
    valid: Optional[pd.Series] = None,
) -> Dict[str, object]:
    if valid is None:
        valid_values = np.ones(len(mask), dtype=bool)
    else:
        valid_values = valid.fillna(False).astype(bool).to_numpy()
    return {
        "condition": key,
        "family": family,
        "mask": mask.fillna(False).astype(bool).to_numpy(),
        "valid": valid_values,
        "deployment_eligible": bool(deployment_eligible),
        "detail": detail,
    }


def build_conditions(campaigns: pd.DataFrame) -> List[Dict[str, object]]:
    conditions: List[Dict[str, object]] = []
    for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday"):
        conditions.append(
            _condition("weekday_%s" % day.lower(), "calendar", campaigns["day_of_week"] == day)
        )
    for week in range(1, 6):
        conditions.append(
            _condition(
                "week_of_month_%d" % week,
                "calendar",
                campaigns["week_of_month"] == week,
            )
        )
    for name in ("cpi", "nfp", "fomc", "scheduled_macro"):
        conditions.append(
            _condition("event_%s" % name, "scheduled_macro", campaigns["is_%s" % name])
        )
    conditions.append(
        _condition(
            "event_fed_chair_appearance",
            "fed_chair",
            campaigns["is_fed_chair_appearance"],
            deployment_eligible=False,
            detail="retrospective only; pre-session announcement timestamp unverified",
        )
    )

    for bucket in ("rsi_le30", "rsi_30_45", "rsi_45_55", "rsi_55_70", "rsi_ge70"):
        conditions.append(
            _condition(
                "daily_%s" % bucket,
                "daily_rsi",
                campaigns["rsi_bucket"] == bucket,
                valid=campaigns["rsi14"].notna(),
            )
        )
    conditions.extend(
        [
            _condition(
                "daily_rsi_reversal_align",
                "daily_rsi",
                campaigns["rsi_reversal_align"],
                valid=campaigns["rsi14"].notna(),
            ),
            _condition(
                "daily_rsi_momentum_align",
                "daily_rsi",
                campaigns["rsi_momentum_align"],
                valid=campaigns["rsi14"].notna(),
            ),
            _condition(
                "daily_atr_low_quartile",
                "daily_atr",
                campaigns["atr_percentile"] <= 0.25,
                valid=campaigns["atr_percentile"].notna(),
            ),
            _condition(
                "daily_atr_high_quartile",
                "daily_atr",
                campaigns["atr_percentile"] >= 0.75,
                valid=campaigns["atr_percentile"].notna(),
            ),
            _condition(
                "daily_sma_stack_bull",
                "daily_ma",
                campaigns["sma_stack_bull"],
                valid=campaigns["sma200"].notna(),
            ),
            _condition(
                "daily_sma_stack_bear",
                "daily_ma",
                campaigns["sma_stack_bear"],
                valid=campaigns["sma200"].notna(),
            ),
            _condition(
                "daily_ma200_side_align",
                "daily_ma",
                campaigns["ma200_side_align"],
                valid=campaigns["sma200"].notna(),
            ),
        ]
    )
    for length in (20, 50, 150, 200):
        conditions.append(
            _condition(
                "prior_session_retest_ma%d" % length,
                "daily_ma_retest",
                campaigns["prior_session_retest_ma%d" % length],
                valid=campaigns["prior_session_retest_ma%d_valid" % length],
            )
        )
        conditions.append(
            _condition(
                "entry_near_ma%d_025atr" % length,
                "entry_fill_diagnostic",
                campaigns["entry_near_ma%d" % length],
                deployment_eligible=False,
                detail="realized entry price; require submitted order level and timestamp for a live filter",
                valid=campaigns["sma%d" % length].notna() & campaigns["atr14"].notna(),
            )
        )

    conditions.extend(
        [
            _condition(
                "prior_campaign_loss",
                "strategy_streak",
                campaigns["prior_campaign_net"] < 0,
                valid=campaigns["prior_campaign_net"].notna(),
            ),
            _condition(
                "prior_campaign_win",
                "strategy_streak",
                campaigns["prior_campaign_net"] > 0,
                valid=campaigns["prior_campaign_net"].notna(),
            ),
            _condition("prior_loss_streak_ge2", "strategy_streak", campaigns["prior_loss_streak"] >= 2),
            _condition("prior_loss_streak_ge3", "strategy_streak", campaigns["prior_loss_streak"] >= 3),
            _condition("prior_win_streak_ge2", "strategy_streak", campaigns["prior_win_streak"] >= 2),
            _condition("prior_win_streak_ge3", "strategy_streak", campaigns["prior_win_streak"] >= 3),
            _condition(
                "trailing5_avg_negative",
                "strategy_streak",
                campaigns["trailing5_avg_net"] < 0,
                valid=campaigns["trailing5_avg_net"].notna(),
            ),
            _condition(
                "trailing10_avg_negative",
                "strategy_streak",
                campaigns["trailing10_avg_net"] < 0,
                valid=campaigns["trailing10_avg_net"].notna(),
            ),
            _condition(
                "trailing10_pf_below1",
                "strategy_streak",
                campaigns["trailing10_pf"] < 1.0,
                valid=campaigns["trailing10_pf"].notna(),
            ),
        ]
    )
    return conditions


def effect_size(values: np.ndarray, mask: np.ndarray) -> float:
    if mask.sum() == 0 or (~mask).sum() == 0:
        return np.nan
    return float(values[mask].mean() - values[~mask].mean())


def circular_shift_pvalue(
    values: np.ndarray,
    mask: np.ndarray,
    *,
    shifts: int,
    rng: np.random.RandomState,
) -> float:
    observed = effect_size(values, mask)
    if not np.isfinite(observed) or len(values) < 4:
        return 1.0
    possible = np.arange(1, len(values), dtype=int)
    if possible.size > shifts:
        possible = rng.choice(possible, size=shifts, replace=False)
    null = np.asarray([effect_size(values, np.roll(mask, int(offset))) for offset in possible])
    null = null[np.isfinite(null)]
    if null.size == 0:
        return 1.0
    return float((1 + np.sum(np.abs(null) >= abs(observed))) / (1 + null.size))


def block_bootstrap_ci(
    values: np.ndarray,
    mask: np.ndarray,
    *,
    samples: int,
    rng: np.random.RandomState,
) -> Tuple[float, float]:
    n = len(values)
    if n < 4 or mask.sum() == 0 or (~mask).sum() == 0 or samples <= 0:
        return np.nan, np.nan
    block = max(5, int(round(math.sqrt(n))))
    effects: List[float] = []
    for _ in range(samples):
        chunks: List[np.ndarray] = []
        while sum(len(chunk) for chunk in chunks) < n:
            start = int(rng.randint(0, n))
            chunks.append((start + np.arange(block)) % n)
        idx = np.concatenate(chunks)[:n]
        estimate = effect_size(values[idx], mask[idx])
        if np.isfinite(estimate):
            effects.append(float(estimate))
    if not effects:
        return np.nan, np.nan
    return float(np.percentile(effects, 2.5)), float(np.percentile(effects, 97.5))


def benjamini_hochberg(pvalues: Sequence[float]) -> np.ndarray:
    p = np.asarray(pvalues, dtype=float)
    if p.size == 0:
        return p
    order = np.argsort(p)
    ranked = p[order]
    adjusted = ranked * len(p) / np.arange(1, len(p) + 1)
    adjusted = np.minimum.accumulate(adjusted[::-1])[::-1]
    out = np.empty_like(adjusted)
    out[order] = np.minimum(adjusted, 1.0)
    return out


def _stable_seed(base: int, text: str) -> int:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return (base + int(digest[:8], 16)) % (2 ** 31 - 1)


def analyze_conditions(
    campaigns: pd.DataFrame,
    conditions: Sequence[Mapping[str, object]],
    *,
    split_date: pd.Timestamp,
    min_total: int,
    min_split: int,
    null_shifts: int,
    bootstrap_samples: int,
    seed: int,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    values = campaigns["net_usd"].to_numpy(float)
    discovery = (campaigns["entry_ts"] < split_date).to_numpy()
    holdout = ~discovery
    result_rows: List[Dict[str, object]] = []
    yearly_rows: List[Dict[str, object]] = []
    for item in conditions:
        name = str(item["condition"])
        all_mask = np.asarray(item["mask"], dtype=bool)
        valid = np.asarray(item.get("valid", np.ones(len(values))), dtype=bool)
        eligible_idx = np.flatnonzero(valid)
        local_values = values[eligible_idx]
        mask = all_mask[eligible_idx]
        local_discovery = discovery[eligible_idx]
        local_holdout = holdout[eligible_idx]
        local_years = campaigns.iloc[eligible_idx]["year"].to_numpy(int)
        true_score = score(local_values[mask])
        false_score = score(local_values[~mask])
        effect = effect_size(local_values, mask)
        disc_effect = effect_size(local_values[local_discovery], mask[local_discovery])
        hold_effect = effect_size(local_values[local_holdout], mask[local_holdout])
        action = "prefer_condition" if np.isfinite(disc_effect) and disc_effect > 0 else "sit_out_condition"
        oos_consistent = bool(
            np.isfinite(disc_effect)
            and np.isfinite(hold_effect)
            and disc_effect != 0
            and hold_effect != 0
            and np.sign(disc_effect) == np.sign(hold_effect)
        )
        sample_ok = bool(
            mask.sum() >= min_total
            and (~mask).sum() >= min_total
            and (mask & local_discovery).sum() >= min_split
            and ((~mask) & local_discovery).sum() >= min_split
            and (mask & local_holdout).sum() >= min_split
            and ((~mask) & local_holdout).sum() >= min_split
        )
        rng = np.random.RandomState(_stable_seed(seed, name))
        p_shift = circular_shift_pvalue(
            local_values, mask, shifts=null_shifts, rng=rng
        )
        ci_low, ci_high = block_bootstrap_ci(
            local_values,
            mask,
            samples=bootstrap_samples,
            rng=np.random.RandomState(_stable_seed(seed + 17, name)),
        )

        year_signs: List[bool] = []
        for year in sorted(set(local_years.tolist())):
            idx = np.flatnonzero(local_years == year)
            year_mask = mask[idx]
            year_effect = effect_size(local_values[idx], year_mask)
            if year_mask.sum() >= 3 and (~year_mask).sum() >= 3 and np.isfinite(year_effect):
                aligned = bool(
                    np.isfinite(disc_effect)
                    and disc_effect != 0
                    and np.sign(year_effect) == np.sign(disc_effect)
                )
                year_signs.append(aligned)
                yearly_rows.append(
                    {
                        "condition": name,
                        "year": int(year),
                        "n_condition": int(year_mask.sum()),
                        "n_complement": int((~year_mask).sum()),
                        "effect_avg_usd": float(year_effect),
                        "aligned_with_discovery": aligned,
                    }
                )
        year_consistency = float(np.mean(year_signs)) if year_signs else np.nan
        preferred = true_score if action == "prefer_condition" else false_score
        result_rows.append(
            {
                "condition": name,
                "family": item["family"],
                "detail": item.get("detail", ""),
                "deployment_eligible": bool(item["deployment_eligible"]),
                "action_from_discovery": action,
                "n_eligible": int(valid.sum()),
                "n_unavailable": int((~valid).sum()),
                "n_condition": int(mask.sum()),
                "n_complement": int((~mask).sum()),
                "coverage_pct": 100.0 * float(mask.mean()) if len(mask) else 0.0,
                "condition_net": true_score["net"],
                "condition_avg": true_score["avg"],
                "condition_wr_pct": 100.0 * true_score["wr"],
                "condition_pf": true_score["pf"],
                "condition_ns": true_score["ns"],
                "complement_net": false_score["net"],
                "complement_avg": false_score["avg"],
                "complement_wr_pct": 100.0 * false_score["wr"],
                "complement_pf": false_score["pf"],
                "complement_ns": false_score["ns"],
                "effect_avg_usd": effect,
                "discovery_effect_avg_usd": disc_effect,
                "holdout_effect_avg_usd": hold_effect,
                "effect_ci95_low": ci_low,
                "effect_ci95_high": ci_high,
                "circular_shift_p": p_shift,
                "oos_consistent": oos_consistent,
                "sample_ok": sample_ok,
                "years_tested": len(year_signs),
                "year_direction_consistency": year_consistency,
                "selected_book_net": preferred["net"],
                "selected_book_closed_dd": preferred["closed_dd"],
                "selected_book_ns": preferred["ns"],
            }
        )

    results = pd.DataFrame(result_rows)
    results["bh_q"] = benjamini_hochberg(results["circular_shift_p"].fillna(1.0).to_numpy())
    statuses: List[str] = []
    for row in results.itertuples(index=False):
        if not bool(row.deployment_eligible):
            status = "DIAGNOSTIC_ONLY"
        elif not bool(row.sample_ok):
            status = "LOW_SAMPLE"
        elif not bool(row.oos_consistent):
            status = "NOT_OOS_CONSISTENT"
        elif float(row.bh_q) > 0.10:
            status = "OOS_INTEREST_FDR_FAIL"
        elif int(row.years_tested) < 3 or float(row.year_direction_consistency) < 0.60:
            status = "OOS_INTEREST_YEAR_FAIL"
        else:
            status = "VALIDATED_HYPOTHESIS"
        statuses.append(status)
    results["status"] = statuses
    results = results.sort_values(
        ["status", "bh_q", "circular_shift_p", "condition"], ascending=[True, True, True, True]
    ).reset_index(drop=True)
    return results, pd.DataFrame(yearly_rows)


def choose_split(campaigns: pd.DataFrame, split_date: Optional[str]) -> pd.Timestamp:
    if split_date:
        stamp = pd.Timestamp(split_date)
        if stamp.tzinfo is None:
            stamp = stamp.tz_localize(NY)
        return stamp.tz_convert(NY)
    index = min(max(int(math.floor(len(campaigns) * 0.70)), 1), len(campaigns) - 1)
    day = pd.Timestamp(campaigns.iloc[index]["entry_ts"]).normalize()
    return day


def _markdown_table(
    frame: pd.DataFrame, columns: Sequence[str], limit: Optional[int] = None
) -> str:
    """Render a markdown table.

    Default is **no row cap** so SUMMARY.md keeps every condition even when
    none clear promotion gates (NOT_OOS / FDR fail / low sample).
    """
    if frame.empty:
        return "_none_"
    view = frame.loc[:, list(columns)]
    if limit is not None:
        view = view.head(int(limit))
    return view.to_markdown(index=False, floatfmt=".3f")


def write_report(
    output_root: Path,
    label: str,
    campaigns: pd.DataFrame,
    results: pd.DataFrame,
    violations: pd.DataFrame,
    split_date: pd.Timestamp,
    split_mode: str,
) -> None:
    baseline = score(campaigns["net_usd"].to_numpy(float))
    validated = results[results["status"] == "VALIDATED_HYPOTHESIS"]
    interests = results[
        results["status"].isin(["OOS_INTEREST_FDR_FAIL", "OOS_INTEREST_YEAR_FAIL"])
    ].sort_values(["bh_q", "circular_shift_p"])
    not_oos = results[results["status"] == "NOT_OOS_CONSISTENT"].sort_values(
        ["bh_q", "circular_shift_p", "condition"]
    )
    low_sample = results[results["status"] == "LOW_SAMPLE"].sort_values(
        ["bh_q", "circular_shift_p", "condition"]
    )
    events = results[results["family"].isin(["scheduled_macro", "fed_chair"])]
    diagnostics = results[~results["deployment_eligible"]].sort_values(
        ["bh_q", "circular_shift_p"]
    )
    streaks = results[results["family"] == "strategy_streak"].sort_values(
        ["bh_q", "circular_shift_p"]
    )
    status_counts = (
        results["status"].value_counts().rename_axis("status").reset_index(name="n")
        if not results.empty
        else pd.DataFrame(columns=["status", "n"])
    )
    full_cols = [
        "condition",
        "family",
        "status",
        "action_from_discovery",
        "deployment_eligible",
        "n_condition",
        "n_complement",
        "condition_avg",
        "complement_avg",
        "effect_avg_usd",
        "discovery_effect_avg_usd",
        "holdout_effect_avg_usd",
        "circular_shift_p",
        "bh_q",
        "oos_consistent",
        "years_tested",
        "year_direction_consistency",
        "selected_book_ns",
        "detail",
    ]
    full_cols = [c for c in full_cols if c in results.columns]
    lines = [
        "# %s causal condition deep-check" % label,
        "",
        "This report profiles an existing outcome tape; it does not modify or re-simulate trades.",
        "Campaign-close drawdown below is not the replay's intrabar stress drawdown.",
        "",
        "## Baseline",
        "",
        "| campaigns | net | closed DD | net/closed-DD | win rate | PF | split | split mode |",
        "|---:|---:|---:|---:|---:|---:|---|---|",
        "| %d | %.2f | %.2f | %.2f | %.2f%% | %.3f | %s | %s |"
        % (
            baseline["n"],
            baseline["net"],
            baseline["closed_dd"],
            baseline["ns"],
            100.0 * baseline["wr"],
            baseline["pf"],
            split_date.isoformat(),
            split_mode,
        ),
        "",
        "## Causality",
        "",
        "- Daily indicators use only completed RTH bars and become available one minute after the last actual bar.",
        "- Strategy streaks use only campaigns whose exits are strictly earlier than the current entry.",
        "- CPI, NFP, and FOMC flags come from official scheduled calendars.",
        "- Historical FOMC tags exclude unscheduled, cancelled, and notation-vote events.",
        "- Fed-chair appearances are retrospective diagnostics because archive pages do not preserve announcement timestamps.",
        "- Full-sample quantiles and current incomplete bars are prohibited.",
        "- Refreshes must reuse an explicit frozen split; an auto 70/30 split is first-pass discovery only.",
        "- Availability violations: **%d**." % len(violations),
        "",
        "## Status census",
        "",
        _markdown_table(status_counts, ["status", "n"]),
        "",
        "Every predeclared condition appears below (and in `condition_results.csv`) even when",
        "**zero** rows clear promotion gates.",
        "",
        "## Validated hypotheses",
        "",
        _markdown_table(
            validated,
            [
                "condition",
                "action_from_discovery",
                "n_condition",
                "effect_avg_usd",
                "discovery_effect_avg_usd",
                "holdout_effect_avg_usd",
                "bh_q",
                "year_direction_consistency",
            ],
        ),
        "",
        "A validated hypothesis still requires a frozen replay/null suite and paper parity; it is not a live rule.",
        "",
        "## OOS interests that failed a gate",
        "",
        _markdown_table(
            interests,
            [
                "condition",
                "status",
                "action_from_discovery",
                "n_condition",
                "effect_avg_usd",
                "discovery_effect_avg_usd",
                "holdout_effect_avg_usd",
                "circular_shift_p",
                "bh_q",
            ],
        ),
        "",
        "## Not OOS-consistent (full)",
        "",
        _markdown_table(
            not_oos,
            [
                "condition",
                "action_from_discovery",
                "n_condition",
                "effect_avg_usd",
                "discovery_effect_avg_usd",
                "holdout_effect_avg_usd",
                "circular_shift_p",
                "bh_q",
            ],
        ),
        "",
        "## Low sample (full)",
        "",
        _markdown_table(
            low_sample,
            [
                "condition",
                "family",
                "n_condition",
                "effect_avg_usd",
                "discovery_effect_avg_usd",
                "holdout_effect_avg_usd",
                "bh_q",
            ],
        ),
        "",
        "## Scheduled-event and chair diagnostics",
        "",
        _markdown_table(
            events.sort_values("condition"),
            [
                "condition",
                "status",
                "n_condition",
                "condition_avg",
                "complement_avg",
                "discovery_effect_avg_usd",
                "holdout_effect_avg_usd",
                "bh_q",
            ],
        ),
        "",
        "## Non-deployable diagnostics",
        "",
        _markdown_table(
            diagnostics,
            [
                "condition",
                "family",
                "n_condition",
                "effect_avg_usd",
                "discovery_effect_avg_usd",
                "holdout_effect_avg_usd",
                "bh_q",
                "detail",
            ],
        ),
        "",
        "## Streak diagnostics",
        "",
        _markdown_table(
            streaks,
            [
                "condition",
                "status",
                "action_from_discovery",
                "n_condition",
                "condition_avg",
                "complement_avg",
                "discovery_effect_avg_usd",
                "holdout_effect_avg_usd",
                "bh_q",
            ],
        ),
        "",
        "## Full condition results (unsorted dump)",
        "",
        "Complete table of all %d conditions — included even if none promote."
        % len(results),
        "",
        _markdown_table(results.sort_values(["status", "bh_q", "condition"]), full_cols),
        "",
        "## Statistical gates",
        "",
        "- Predeclared binary conditions only; thresholds are not optimized on this tape.",
        "- 70/30 chronological discovery/holdout unless an explicit split date is supplied.",
        "- Two-sided circular-shift null preserves the outcome path while breaking condition timing.",
        "- Benjamini-Hochberg q <= 0.10 controls the condition family; both periods must have the same effect sign.",
        "- At least three testable years and 60% yearly direction consistency are required.",
        "",
        "Artifacts: `annotated_campaigns.csv`, `condition_results.csv`, `condition_years.csv`,",
        "`feature_availability.csv`, `causality_violations.csv`, `rth_daily.csv`, `run_manifest.json`,",
        "`ALL_RESULTS.md` (same full dump).",
    ]
    summary_text = "\n".join(lines) + "\n"
    (output_root / "SUMMARY.md").write_text(summary_text, encoding="utf-8")
    all_lines = [
        "# %s — full condition results" % label,
        "",
        "Untruncated dump of every predeclared condition (n=%d). Status census:"
        % len(results),
        "",
        _markdown_table(status_counts, ["status", "n"]),
        "",
        _markdown_table(results.sort_values(["status", "bh_q", "condition"]), full_cols),
        "",
    ]
    (output_root / "ALL_RESULTS.md").write_text("\n".join(all_lines) + "\n", encoding="utf-8")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run(
    *,
    unit_trades: Path,
    event_calendar: Path,
    output_root: Path,
    label: str,
    market: str,
    minute_bars: Optional[Path] = None,
    daily_rth: Optional[Path] = None,
    split_date: Optional[str] = None,
    min_total: int = 30,
    min_split: int = 10,
    null_shifts: int = 499,
    bootstrap_samples: int = 500,
    seed: int = DEFAULT_SEED,
) -> Path:
    if minute_bars is None and daily_rth is None:
        raise ValueError("provide --minute-bars or --daily-rth")
    output_root.mkdir(parents=True, exist_ok=True)
    campaigns = load_campaigns(unit_trades)
    rth = build_rth_daily(minute_bars, market) if minute_bars is not None else load_rth_daily(daily_rth)  # type: ignore[arg-type]
    rth.to_csv(output_root / "rth_daily.csv", index=False)
    daily_features = build_daily_features(rth)
    annotated = attach_daily_features(campaigns, daily_features)
    annotated = attach_calendar_features(annotated, event_calendar)
    annotated = attach_completed_outcome_features(annotated)
    annotated = annotated.sort_values("entry_ts").reset_index(drop=True)
    violations = causality_violations(annotated)
    split = choose_split(annotated, split_date)
    split_mode = "explicit_frozen" if split_date else "auto_70_30"
    conditions = build_conditions(annotated)
    results, yearly = analyze_conditions(
        annotated,
        conditions,
        split_date=split,
        min_total=min_total,
        min_split=min_split,
        null_shifts=null_shifts,
        bootstrap_samples=bootstrap_samples,
        seed=seed,
    )

    annotated.to_csv(output_root / "annotated_campaigns.csv", index=False)
    results.to_csv(output_root / "condition_results.csv", index=False)
    yearly.to_csv(output_root / "condition_years.csv", index=False)
    violations.to_csv(output_root / "causality_violations.csv", index=False)
    feature_availability_ledger().to_csv(output_root / "feature_availability.csv", index=False)
    write_report(output_root, label, annotated, results, violations, split, split_mode)

    input_paths = [unit_trades, event_calendar]
    if minute_bars is not None:
        input_paths.append(minute_bars)
    if daily_rth is not None:
        input_paths.append(daily_rth)
    manifest = {
        "study": "prior_opposed_causal_deep_check_v1",
        "label": label,
        "market": market,
        "campaigns": int(len(annotated)),
        "start_entry": annotated["entry_ts"].min().isoformat(),
        "end_entry": annotated["entry_ts"].max().isoformat(),
        "split_date": split.isoformat(),
        "split_mode": split_mode,
        "parameters": {
            "min_total": min_total,
            "min_split": min_split,
            "null_shifts": null_shifts,
            "bootstrap_samples": bootstrap_samples,
            "seed": seed,
        },
        "inputs": [
            {"path": str(path.resolve()), "sha256": sha256_file(path)} for path in input_paths
        ],
        "causality_violations": int(len(violations)),
        "validated_hypotheses": results.loc[
            results["status"] == "VALIDATED_HYPOTHESIS", "condition"
        ].tolist(),
    }
    (output_root / "run_manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    print("Wrote %s" % (output_root / "SUMMARY.md"))
    return output_root


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--unit-trades", type=Path, required=True)
    parser.add_argument("--event-calendar", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--market", required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--minute-bars", type=Path)
    source.add_argument("--daily-rth", type=Path)
    parser.add_argument("--split-date", default=None)
    parser.add_argument("--min-total", type=int, default=30)
    parser.add_argument("--min-split", type=int, default=10)
    parser.add_argument("--null-shifts", type=int, default=499)
    parser.add_argument("--bootstrap-samples", type=int, default=500)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--email", action="store_true", help="Email SUMMARY via Resend.")
    args = parser.parse_args(argv)
    out = run(
        unit_trades=args.unit_trades,
        event_calendar=args.event_calendar,
        output_root=args.output_root,
        label=args.label,
        market=args.market,
        minute_bars=args.minute_bars,
        daily_rth=args.daily_rth,
        split_date=args.split_date,
        min_total=args.min_total,
        min_split=args.min_split,
        null_shifts=args.null_shifts,
        bootstrap_samples=args.bootstrap_samples,
        seed=args.seed,
    )
    if args.email:
        summary = (out / "SUMMARY.md").read_text(encoding="utf-8")
        email_body = (
            "potions: prior_opposed_causal_deep_check complete\n"
            "Hub: %s\nLabel: %s\n\n" % (out, args.label)
            + summary
        )
        (out / "EMAIL.txt").write_text(email_body, encoding="utf-8")
        from .notify_email import send_email

        send_email(
            subject="potions: HP/causal deep-check — %s" % args.label,
            body=email_body,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
