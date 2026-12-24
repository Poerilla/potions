"""Frozen Engine validation of Regime Atlas Asia ADX and MNQ weekday leads."""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import json
import math
import os
import shutil
import sys
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .broker import DEFAULT_TICK_SIZE
from .engine import Engine
from .fx_data import load_fx_1m_by_ny_date
from .fx_or_markets import session_bars
from .fx_v2b_asia_range_london import LONDON, _spread
from .fx_v2b_london_ungated import JPY_USD, MARKETS
from .gmail_prompt_agent import gmail_service, load_env
from .hourly_st_pmc_retest_replay import DEFAULT_FEE_PER_UNIT, DEFAULT_SLIPPAGE_TICKS
from .mnq_monday_or_broker import INSTRUMENT as MNQ, PV as MNQ_PV, TICK as MNQ_TICK
from .mnq_monday_or_broker import _campaign_nets, _one_m_path, load_mnq_15m_rth
from .models import Bar, StrategyInstance, as_row
from .notifications import NullNotificationSink
from .regime_atlas_priority_followups import dmi_features
from .replay_audit import POINT_VALUES, Bar as AuditBar, audit_units, units_from_live_fills
from .run_ledger import begin_run, complete_run, fail_run
from .store import FlatFileStore
from .v2b_strategy_replay import fast_intraday_audit, units_from_v2b_fills
from .verification import QuietPaperVerificationProvider
from .replay_realism import hardened_replay_engine_kwargs


REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live/state/regime_atlas_engine_validation"
STATES = HUB / "states"
CHARTS = HUB / "charts"
PLAYBACKS = HUB / "playbacks"
DSR = REPO / "data/validation/dsr_trial_ledger.csv"
NY = "America/New_York"
REFRESH = pd.Timestamp("2024-01-01", tz="UTC")
SEED = 2026122401
ITERATIONS = 1999

ASIA_SOURCE = REPO / "live/state/fx_v2b_asia_range_london_usdjpy_filters/states/usdjpy_v2b_asia_range_london_S_3_1_3_flt"
MNQ_SOURCE = REPO / "live/state/mnq_monday_or_m3_s3_r2_optimized/states/mnq_monday_or_m3_s3_r2_skipjuloct_skiptue"

TRIALS = (
    (
        "TRL-REGIME-ATLAS-ASIA-ADX-ENGINE-20261224",
        "regime_atlas_asia_adx_engine",
        "USDJPY",
        "Frozen A0-A6 Engine comparison on certified Asia S_3_1_3_flt; A1 primary, A2 conservative; exact D-1 ADX25/18 participation and no threshold optimization.",
    ),
    (
        "TRL-REGIME-ATLAS-MNQ-WEDSHIFT-ENGINE-20261224",
        "regime_atlas_mnq_wednesday_shift_engine",
        "MNQ",
        "Frozen B0-B5 Engine comparison on optimized Monday OR; B1/B2 primary; causal Wednesday first-campaign shadow state and incumbent full-range shifted primary.",
    ),
)

ASIA_VARIANTS = {
    "A0": "original",
    "A1": "short_only_adx_ge_25",
    "A2": "short_half_below_25",
    "A3": "short_skip_adx_18_to_25",
    "A4": "both_only_adx_ge_25",
    "A5": "long_only",
    "A6": "short_only_adx_ge_25_no_longs",
}
MNQ_VARIANTS = {
    "B0": {},
    "B1": {"research_wednesday_first_treatment": "skip"},
    "B2": {"research_wednesday_first_treatment": "shift"},
    "B3": {"research_wednesday_first_treatment": "half"},
    "B4": {"research_all_wednesday_treatment": "skip"},
    "B5": {"research_all_wednesday_treatment": "shift"},
}


@dataclass
class Result:
    study: str
    variant: str
    strategy_id: str
    campaigns: int
    units: int
    net_usd: float
    gross_net_usd: float
    stress_dd_usd: float
    close_dd_usd: float
    ns: float
    gross_ns: float
    profit_factor: float
    sharpe: float
    win_rate: float
    expectancy_usd: float
    eligible_opportunities: int
    expectancy_per_opportunity: float
    expectancy_r: float
    underwater_days: int
    longest_recovery_days: int
    pre2024_net_usd: float
    refresh_net_usd: float
    rolling_1y_dd_usd: float
    rolling_2y_dd_usd: float
    max_open_units: int
    replay_start: str
    replay_end: str
    state_root: str


def _hash(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _read_config(path: Path) -> dict:
    csv.field_size_limit(sys.maxsize)
    with (path / "strategy_instances.csv").open(newline="", encoding="utf-8") as fh:
        row = next(csv.DictReader(fh))
    return json.loads(row["config_json"])


def freeze() -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    existing = list(csv.DictReader(DSR.open(encoding="utf-8")))
    ids = {r["trial_id"] for r in existing}
    with DSR.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["trial_id", "ts", "family", "instrument", "hypothesis", "status"])
        for trial_id, family, instrument, hypothesis in TRIALS:
            if trial_id not in ids:
                writer.writerow({
                    "trial_id": trial_id,
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "family": family,
                    "instrument": instrument,
                    "hypothesis": hypothesis,
                    "status": "peek_pending",
                })
    asia_cfg = _read_config(ASIA_SOURCE)
    mnq_cfg = _read_config(MNQ_SOURCE)
    frozen = {
        "frozen_at": datetime.now(timezone.utc).isoformat(),
        "iterations": ITERATIONS,
        "primary_candidates": ["A1", "B2"],
        "secondary_candidate": "A2",
        "asia_variants": ASIA_VARIANTS,
        "mnq_variants": MNQ_VARIANTS,
        "asia_half_size": {"entry_qty": 4, "tp1_qty": 2, "tp2_qty": 0, "runner_qty": 2},
        "decision": {
            "dual_lift": "net and MTM N/S both exceed baseline",
            "credible_engine_lift": "dual_lift and year-block bootstrap CI low > 0 and BH q <= 0.10",
            "refresh": "selection-conditioned; never sufficient alone",
        },
        "sources": {
            "asia_config": str(ASIA_SOURCE / "strategy_instances.csv"),
            "asia_config_sha256": _hash(ASIA_SOURCE / "strategy_instances.csv"),
            "asia_1m_sha256": _hash(REPO / "fx/usdjpy_1m.csv"),
            "asia_daily_sha256": _hash(REPO / "fx/usdjpy_daily.csv"),
            "mnq_config": str(MNQ_SOURCE / "strategy_instances.csv"),
            "mnq_config_sha256": _hash(MNQ_SOURCE / "strategy_instances.csv"),
            "mnq_1m": str(_one_m_path()),
            "mnq_1m_sha256": _hash(_one_m_path()),
        },
        "known_answers": {
            "A0": {"campaigns": 861, "net_usd": 178141.9181817877, "stress_dd_usd": -24627.14545454537, "ns": 7.233559346558718},
            "B0": {"campaigns": 552, "gross_net_usd": 57172.0, "stress_dd_usd": -12596.05, "ns": 4.5389},
        },
        "shift_formula": {
            "original": "completed 15m close beyond Monday H/L; market order live after that bar",
            "shifted": "after causal shadow primary reaches DD50, wait for completed close beyond opposite Monday extreme; market order live after that later bar",
            "risk": "same 1R-from-fill structural stop, 2R target, DD30/DD50; shifted S3 is 4/2/2",
            "expiration": "Friday 15:59 NY week-end cancellation/flatten or configured calendar/HTF/sit-out block",
            "future_information": False,
        },
        "certified_config_extract": {
            "asia": {k: asia_cfg.get(k) for k in ("entry_qty", "tp1_qty", "tp2_qty", "mode", "eod_cutoff")},
            "mnq": mnq_cfg,
        },
    }
    (HUB / "FROZEN_CONFIGS.json").write_text(json.dumps(frozen, indent=2, default=str) + "\n", encoding="utf-8")
    (HUB / "PREREGISTRATION.json").write_text(json.dumps({"trials": TRIALS, "variants": {"asia": ASIA_VARIANTS, "mnq": MNQ_VARIANTS}}, indent=2) + "\n", encoding="utf-8")


def _finish_trials() -> None:
    rows = list(csv.DictReader(DSR.open(encoding="utf-8")))
    ids = {x[0] for x in TRIALS}
    for row in rows:
        if row.get("trial_id") in ids:
            row["status"] = "peek_complete"
    with DSR.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["trial_id", "ts", "family", "instrument", "hypothesis", "status"])
        writer.writeheader()
        writer.writerows(rows)


def _progress(message: str) -> None:
    print(message, flush=True)
    HUB.mkdir(parents=True, exist_ok=True)
    with (HUB / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write("%s %s\n" % (datetime.now(timezone.utc).isoformat(), message))


def _campaigns_from_units(units, point_value: float, fee: float, scale: float = 1.0) -> pd.DataFrame:
    rows = []
    for u in units:
        rows.append({
            "trade_id": u.trade_id,
            "entry_ts": pd.Timestamp(u.entry_ts),
            "exit_ts": pd.Timestamp(u.exit_ts),
            "direction": u.direction,
            "entry_price": float(u.entry_price),
            "exit_price": float(u.exit_price),
            "exit_reason": u.exit_reason,
            "net_usd": (float(u.points) * point_value - fee) * scale,
        })
    d = pd.DataFrame(rows)
    if d.empty:
        return d
    return d.groupby("trade_id", as_index=False).agg(
        entry_ts=("entry_ts", "min"), exit_ts=("exit_ts", "max"),
        direction=("direction", "first"), entry_price=("entry_price", "first"),
        net_usd=("net_usd", "sum"), units=("trade_id", "size"),
        exit_reasons=("exit_reason", lambda x: "|".join(sorted(set(map(str, x))))),
    ).sort_values("entry_ts").reset_index(drop=True)


def _attach_initial_risk(campaigns: pd.DataFrame, state_root: Path, point_value: float, scale: float) -> pd.DataFrame:
    if campaigns.empty:
        return campaigns
    fills = pd.read_csv(state_root / "fills.csv")
    fills = fills[fills.reason.eq("entry")].copy()
    fills["weighted"] = pd.to_numeric(fills.price) * pd.to_numeric(fills.quantity)
    entries = fills.groupby("trade_id").agg(entry_qty=("quantity", "sum"), weighted=("weighted", "sum")).reset_index()
    entries["actual_entry"] = entries.weighted / entries.entry_qty
    intents = pd.read_csv(state_root / "order_intents.csv")
    known = set(intents.reason.astype(str))
    roles = [
        x for x in ("v2b_wide_stop", "wide_stop", "dd30", "dd50", "stop")
        if x in known
    ]
    stops = intents[intents.reason.isin(roles)].copy()
    stops["quantity"] = pd.to_numeric(stops.quantity)
    stops["stop_price"] = pd.to_numeric(stops.stop_price)
    first = stops.sort_values("created_at").drop_duplicates(["trade_id", "reason"])
    emap = entries.set_index("trade_id")
    risk_rows = []
    for tid, g in first.groupby("trade_id"):
        if tid not in emap.index:
            continue
        ep = float(emap.loc[tid, "actual_entry"])
        risk = float((g.quantity * (ep - g.stop_price).abs() * point_value * scale).sum())
        risk_rows.append({"trade_id": tid, "initial_risk_usd": risk, "risk_legs": len(g), "entry_qty": float(emap.loc[tid, "entry_qty"])})
    risk_frame = pd.DataFrame(
        risk_rows,
        columns=["trade_id", "initial_risk_usd", "risk_legs", "entry_qty"],
    )
    out = campaigns.merge(risk_frame, on="trade_id", how="left")
    out["r_multiple"] = out.net_usd / out.initial_risk_usd
    return out


def _attach_excursions(
    campaigns: pd.DataFrame, bars: Sequence[Bar], point_value: float, scale: float
) -> pd.DataFrame:
    """Attach campaign MAE/MFE from the exact Engine bars, normalized by 1R."""
    if campaigns.empty or not bars:
        return campaigns
    ts = pd.to_datetime([bar.ts for bar in bars], utc=True).view("int64")
    highs = np.asarray([float(bar.high) for bar in bars])
    lows = np.asarray([float(bar.low) for bar in bars])
    out = campaigns.copy()
    mae_price, mfe_price, mae_r, mfe_r = [], [], [], []
    for row in out.itertuples():
        left = int(np.searchsorted(ts, pd.Timestamp(row.entry_ts).value, side="left"))
        right = int(np.searchsorted(ts, pd.Timestamp(row.exit_ts).value, side="right"))
        if right <= left:
            mae_price.append(np.nan); mfe_price.append(np.nan)
            mae_r.append(np.nan); mfe_r.append(np.nan)
            continue
        entry = float(row.entry_price)
        if str(row.direction).lower() == "long":
            adverse = max(0.0, entry - float(lows[left:right].min()))
            favorable = max(0.0, float(highs[left:right].max()) - entry)
        else:
            adverse = max(0.0, float(highs[left:right].max()) - entry)
            favorable = max(0.0, entry - float(lows[left:right].min()))
        qty = float(getattr(row, "entry_qty", np.nan))
        risk = float(getattr(row, "initial_risk_usd", np.nan))
        risk_distance = risk / (qty * point_value * scale) if qty > 0 and risk > 0 else np.nan
        mae_price.append(adverse); mfe_price.append(favorable)
        mae_r.append(adverse / risk_distance if risk_distance > 0 else np.nan)
        mfe_r.append(favorable / risk_distance if risk_distance > 0 else np.nan)
    out["mae_price"] = mae_price
    out["mfe_price"] = mfe_price
    out["mae_r"] = mae_r
    out["mfe_r"] = mfe_r
    return out


def _equity_stats(path: Path, scale: float) -> dict:
    e = pd.read_csv(path)
    e["ts"] = pd.to_datetime(e.ts, utc=True)
    if "close_equity_usd" in e:
        col = "close_equity_usd"
    elif "close_equity_points" in e:
        col = "close_equity_points"
    else:
        col = "close_equity"
    e["equity"] = pd.to_numeric(e[col]) * scale
    daily = e.set_index("ts").equity.resample("1D").last().dropna()
    pnl = daily.diff().fillna(daily.iloc[0] if len(daily) else 0.0)
    sharpe = float(pnl.mean() / pnl.std(ddof=1) * math.sqrt(252)) if len(pnl) > 1 and pnl.std(ddof=1) else 0.0
    peak = daily.cummax()
    underwater = daily < peak
    runs = underwater.groupby((underwater != underwater.shift()).cumsum()).sum()
    longest = int(runs.max()) if len(runs) else 0
    def rolling_dd(window: int) -> float:
        roll_peak = daily.rolling(window, min_periods=1).max()
        return float((daily - roll_peak).min()) if len(daily) else 0.0
    return {"sharpe": sharpe, "underwater_days": int(underwater.sum()), "longest_recovery_days": longest,
            "rolling_1y_dd_usd": rolling_dd(365), "rolling_2y_dd_usd": rolling_dd(730), "daily": daily}


def _result(study: str, variant: str, strategy_id: str, campaigns: pd.DataFrame, audit: dict,
            state_root: Path, audit_scale: float, equity_scale: float,
            opportunities: int, gross_net: float, max_open: int) -> Result:
    stats = _equity_stats(state_root / "equity_curve.csv", equity_scale)
    net = float(campaigns.net_usd.sum())
    stress = float(audit["intrabar_stress_dd_usd"]) * audit_scale
    close = float(audit["closed_dd_usd"]) * audit_scale
    gains = float(campaigns.loc[campaigns.net_usd > 0, "net_usd"].sum())
    losses = abs(float(campaigns.loc[campaigns.net_usd < 0, "net_usd"].sum()))
    pf = gains / losses if losses else math.inf
    pre = campaigns.entry_ts < REFRESH
    return Result(
        study, variant, strategy_id, len(campaigns), int(campaigns.units.sum()), net, gross_net,
        stress, close, net / abs(stress) if stress else 0.0,
        gross_net / abs(stress) if stress else 0.0, pf, stats["sharpe"],
        float((campaigns.net_usd > 0).mean()) if len(campaigns) else 0.0,
        float(campaigns.net_usd.mean()) if len(campaigns) else 0.0, opportunities,
        net / opportunities if opportunities else 0.0,
        float(campaigns.r_multiple.mean()) if "r_multiple" in campaigns and campaigns.r_multiple.notna().any() else float("nan"),
        stats["underwater_days"], stats["longest_recovery_days"],
        float(campaigns.loc[pre, "net_usd"].sum()), float(campaigns.loc[~pre, "net_usd"].sum()),
        stats["rolling_1y_dd_usd"], stats["rolling_2y_dd_usd"], max_open,
        str(campaigns.entry_ts.min()), str(campaigns.exit_ts.max()), str(state_root),
    )


def _asia_direction_overrides(variant: str, sessions: Sequence[str], features: pd.DataFrame) -> Dict[str, dict]:
    if variant == "A0":
        return {}
    fmap = {str(r.session): r for r in features.itertuples()}
    base = {"entry_qty": 7, "tp1_qty": 3, "tp2_qty": 1}
    half = {"entry_qty": 4, "tp1_qty": 2, "tp2_qty": 0}
    out: Dict[str, dict] = {}
    for session in sessions:
        row = fmap.get(str(session))
        available = str(row.effective_ts) if row is not None else ""
        adx = float(row.adx_d1) if row is not None and pd.notna(row.adx_d1) else None
        common = {"available_at_ts": available, "feature_session_date": str(session), "feature": "adx14_d1", "value": adx}
        def enabled(sizing: dict, policy: str) -> dict:
            return {**common, **sizing, "enabled": True, "policy": policy}
        def disabled(policy: str) -> dict:
            return {**common, "enabled": False, "policy": policy}
        cell: Dict[str, dict] = {}
        if variant == "A1":
            cell["Short"] = enabled(base, "adx_ge_25") if adx is not None and adx >= 25 else disabled("adx_ge_25")
        elif variant == "A2":
            cell["Short"] = enabled(base if adx is not None and adx >= 25 else half, "half_below_25") if adx is not None else disabled("missing_adx")
        elif variant == "A3":
            cell["Short"] = disabled("skip_18_le_adx_lt_25") if adx is not None and 18 <= adx < 25 else enabled(base, "outside_transition") if adx is not None else disabled("missing_adx")
        elif variant == "A4":
            for side in ("Long", "Short"):
                cell[side] = enabled(base, "adx_ge_25") if adx is not None and adx >= 25 else disabled("adx_ge_25")
        elif variant == "A5":
            cell["Short"] = disabled("short_disabled")
        elif variant == "A6":
            cell["Long"] = disabled("long_disabled")
            cell["Short"] = enabled(base, "adx_ge_25") if adx is not None and adx >= 25 else disabled("adx_ge_25")
        out[str(session)] = cell
    return out


def _asia_features(sessions: Sequence[str]) -> pd.DataFrame:
    d = dmi_features("USDJPY").sort_values("effective_ts").copy()
    d["effective_ts"] = pd.to_datetime(d.effective_ts, utc=True)
    decisions = pd.DataFrame({"session": list(map(str, sessions))})
    decisions["decision_ts"] = pd.to_datetime(
        decisions.session + " 03:00:00", format="%Y-%m-%d %H:%M:%S"
    ).dt.tz_localize(NY).dt.tz_convert("UTC")
    out = pd.merge_asof(
        decisions.sort_values("decision_ts"), d,
        left_on="decision_ts", right_on="effective_ts", direction="backward",
    )
    out["dmi_direction"] = np.where(
        out.plus_di_d1 > out.minus_di_d1, "Long", "Short"
    )
    daily = pd.read_csv(REPO / "fx/usdjpy_daily.csv")
    daily["date"] = pd.to_datetime(daily["date"])
    for col in ("high", "low", "close"):
        daily[col] = pd.to_numeric(daily[col], errors="coerce")
    prev_close = daily.close.shift(1)
    tr = pd.concat(
        [daily.high - daily.low, (daily.high - prev_close).abs(), (daily.low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    daily["atr14_d1"] = tr.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean().shift(1)
    daily["drift50_d1"] = daily.close.pct_change(50).shift(1)
    daily["daily_effective_ts"] = daily.date.dt.tz_localize(NY).dt.tz_convert("UTC")
    out = pd.merge_asof(
        out.sort_values("decision_ts"),
        daily[["daily_effective_ts", "atr14_d1", "drift50_d1"]].sort_values("daily_effective_ts"),
        left_on="decision_ts", right_on="daily_effective_ts", direction="backward",
    )
    return out


def _asia_opportunity_count(variant: str, features: pd.DataFrame) -> int:
    adx = pd.to_numeric(features.adx_d1, errors="coerce")
    total = len(features)
    high = int(adx.ge(25).sum())
    transition = int(adx.ge(18).mul(adx.lt(25)).sum())
    if variant == "A0" or variant == "A2":
        return 2 * total
    if variant == "A1":
        return total + high
    if variant == "A3":
        return 2 * total - transition
    if variant == "A4":
        return 2 * high
    if variant == "A5":
        return total
    if variant == "A6":
        return high
    raise KeyError(variant)


def _causality_row(study: str, variant: str, state_root: Path) -> dict:
    violations = pd.read_csv(state_root / "causality_violations.csv") if (state_root / "causality_violations.csv").stat().st_size > 0 else pd.DataFrame()
    if len(violations) == 0 or set(violations.columns) == {"strategy_id", "feature_name", "reason"}:
        violation_n = len(violations)
    else:
        violation_n = len(violations)
    features = pd.read_csv(state_root / "feature_snapshots.csv")
    causal = True
    if len(features):
        available = pd.to_datetime(features.available_at_ts, utc=True, errors="coerce")
        current = pd.to_datetime(features.current_bar_ts, utc=True, errors="coerce")
        causal = bool((available <= current).all())
    fills = pd.read_csv(state_root / "fills.csv")
    intents = pd.read_csv(state_root / "order_intents.csv")
    entry_fills = fills[fills.reason.eq("entry")].merge(
        intents[["intent_id", "live_after_ts"]], on="intent_id", how="left"
    )
    fill_after = True
    if len(entry_fills):
        fill_after = bool((pd.to_datetime(entry_fills.ts, utc=True) > pd.to_datetime(entry_fills.live_after_ts, utc=True)).all())
    return {
        "study": study, "variant": variant, "causality_violations": violation_n,
        "feature_available_before_decision": causal, "entry_fills_strictly_after_live_after": fill_after,
        "feature_rows": len(features), "entry_fills": len(entry_fills),
    }


def run_asia(*, force: bool = False) -> Tuple[List[Result], Dict[str, pd.DataFrame], List[dict]]:
    source_cfg = _read_config(ASIA_SOURCE)
    sessions = list(map(str, source_cfg["regime_dates"]))
    features = _asia_features(sessions)
    ranges = source_cfg.get("session_or_ranges") or {}
    features["asia_range_width"] = features.session.map(
        lambda s: float((ranges.get(str(s)) or {}).get("range") or np.nan)
    )
    features["asia_range_atr14"] = features.asia_range_width / features.atr14_d1
    features.to_csv(HUB / "ASIA_D1_FEATURES.csv", index=False)
    market = MARKETS["USDJPY"]
    POINT_VALUES[market.symbol] = market.point_value
    DEFAULT_TICK_SIZE[market.symbol] = market.tick
    gby = load_fx_1m_by_ny_date(REPO / "fx/usdjpy_1m.csv", market.symbol)
    frames = {}
    for s in sessions:
        day = date.fromisoformat(s)
        frame = session_bars(gby.get(day), day, LONDON, dense=True)
        raw = gby.get(day)
        if raw is not None and not raw.empty:
            later = raw[
                raw.index.map(
                    lambda ts: ts.date() == day and ts.time() >= pd.Timestamp("12:00").time()
                )
            ].sort_index().head(1)
            if not later.empty:
                frame = pd.concat([frame, later]).sort_index()
        frames[day] = frame
    audit_bars: List[AuditBar] = []
    engine_bars: List[Bar] = []
    for s in sessions:
        df = frames.get(date.fromisoformat(s))
        if df is None or df.empty:
            continue
        for ts, row in df.iterrows():
            if pd.isna(row.get("close")):
                continue
            ts_s = pd.Timestamp(ts).isoformat()
            bar = Bar(market.symbol, "1m", ts_s, float(row.open), float(row.high), float(row.low), float(row.close), float(row.get("volume", 0.0) or 0.0), True, str(REPO / "fx/usdjpy_1m.csv"))
            engine_bars.append(bar)
            audit_bars.append(AuditBar(ts_s, bar.open, bar.high, bar.low, bar.close))
    results: List[Result] = []
    campaigns_by_variant: Dict[str, pd.DataFrame] = {}
    causal_rows: List[dict] = []
    for variant in ASIA_VARIANTS:
        strategy_id = "regime_atlas_asia_%s" % variant.lower()
        state_root = STATES / strategy_id
        rid = begin_run(run_class="broker_like", variant_slug=strategy_id, instrument="USDJPY", hub_path=HUB,
                        dsr_trial_id=TRIALS[0][0], meta={"frozen_variant": variant, "primary": variant == "A1"})
        try:
            if force and state_root.exists():
                shutil.rmtree(state_root)
            if state_root.exists() and (state_root / "metrics.json").exists() and not force:
                row = Result(**json.loads((state_root / "metrics.json").read_text()))
                row.eligible_opportunities = _asia_opportunity_count(variant, features)
                row.expectancy_per_opportunity = (
                    row.net_usd / row.eligible_opportunities if row.eligible_opportunities else 0.0
                )
                (state_root / "metrics.json").write_text(
                    json.dumps(asdict(row), indent=2, default=str) + "\n"
                )
                results.append(row)
                campaigns_by_variant[variant] = pd.read_csv(state_root / "campaigns.csv", parse_dates=["entry_ts", "exit_ts"])
                causal_rows.append(_causality_row("asia", variant, state_root))
                continue
            replay_complete = (
                (state_root / "fills.csv").exists()
                and (state_root / "fills.csv").stat().st_size > 200
                and (state_root / "equity_curve.csv").exists()
            )
            if not replay_complete:
                cfg = dict(source_cfg)
                cfg["session_direction_sizing_overrides"] = _asia_direction_overrides(variant, sessions, features)
                store = FlatFileStore(state_root, defer_table_writes=True)
                store.ensure()
                instance = StrategyInstance(strategy_id, "v2b_scaleout", "v1", market.symbol, market.symbol, "paper", True, "1m", 7, 64, json.dumps(cfg, sort_keys=True))
                store.write_table("strategy_instances", [as_row(instance)])
                engine = Engine(store=store, persist_bars=False, persist_health=False, tick_size={market.symbol: market.tick},
                                notification_sink=NullNotificationSink(), verification_provider=QuietPaperVerificationProvider(),
                                emit_order_alerts=False, broker_log_events=False, broker_persist_modifications=False,
                                **hardened_replay_engine_kwargs(slippage_ticks=1.0, spread_model=_spread(market.tick, market.family)))
                _progress("ASIA %s START bars=%d" % (variant, len(engine_bars)))
                for i, bar in enumerate(engine_bars, 1):
                    engine.process_bar(bar)
                    if i % 250000 == 0:
                        _progress("ASIA %s %d/%d" % (variant, i, len(engine_bars)))
                if hasattr(engine.broker, "flush_state"):
                    engine.broker.flush_state()
                store.flush_tables()
            else:
                _progress("ASIA %s REUSE completed fill tape" % variant)
            units = units_from_v2b_fills(state_root / "fills.csv", strategy_id)
            audit = fast_intraday_audit(strategy_id=strategy_id, state_root=state_root, bars=audit_bars, units=units,
                                        instrument=market.symbol, fee_per_unit=market.fee_per_unit)
            campaigns = _campaigns_from_units(units, market.point_value, market.fee_per_unit, 1.0 / JPY_USD)
            campaigns = _attach_initial_risk(campaigns, state_root, market.point_value, 1.0 / JPY_USD)
            campaigns = _attach_excursions(
                campaigns, engine_bars, market.point_value, 1.0 / JPY_USD
            )
            campaigns["variant"] = variant
            opportunities = _asia_opportunity_count(variant, features)
            gross = sum(float(u.points) * market.point_value / JPY_USD for u in units)
            result = _result(
                "asia", variant, strategy_id, campaigns, audit, state_root,
                1.0 / JPY_USD, 1.0 / JPY_USD, opportunities, gross,
                int(audit["max_open_units"]),
            )
            campaigns.to_csv(state_root / "campaigns.csv", index=False)
            (state_root / "metrics.json").write_text(json.dumps(asdict(result), indent=2, default=str) + "\n")
            complete_run(rid, net_usd=result.net_usd, stress_dd_usd=result.stress_dd_usd, close_mtm_dd_usd=result.close_dd_usd,
                         ns=result.ns, sharpe=result.sharpe, trades=result.campaigns, units=result.units,
                         replay_start=result.replay_start, replay_end=result.replay_end, equity_curve_path=state_root / "equity_curve.csv",
                         notes="Frozen Regime Atlas Asia ADX Engine variant %s." % variant, meta=asdict(result))
            results.append(result)
            campaigns_by_variant[variant] = campaigns
            causal_rows.append(_causality_row("asia", variant, state_root))
            _progress("ASIA %s DONE camps=%d net=$%.0f stress=$%.0f NS=%.2f" % (variant, result.campaigns, result.net_usd, result.stress_dd_usd, result.ns))
        except Exception as exc:
            fail_run(rid, notes="%s: %s" % (type(exc).__name__, exc))
            raise
    return results, campaigns_by_variant, causal_rows


def run_mnq(*, force: bool = False) -> Tuple[List[Result], Dict[str, pd.DataFrame], List[dict]]:
    source_cfg = _read_config(MNQ_SOURCE)
    bars = load_mnq_15m_rth(_one_m_path())
    audit_bars = [AuditBar(b.ts, b.open, b.high, b.low, b.close) for b in bars]
    POINT_VALUES[MNQ] = MNQ_PV
    DEFAULT_TICK_SIZE[MNQ] = MNQ_TICK
    results: List[Result] = []
    campaigns_by_variant: Dict[str, pd.DataFrame] = {}
    causal_rows: List[dict] = []
    for variant, overrides in MNQ_VARIANTS.items():
        strategy_id = "regime_atlas_mnq_%s" % variant.lower()
        state_root = STATES / strategy_id
        rid = begin_run(run_class="broker_like", variant_slug=strategy_id, instrument="MNQ", hub_path=HUB,
                        dsr_trial_id=TRIALS[1][0], meta={"frozen_variant": variant, "primary": variant in {"B1", "B2"}})
        try:
            if force and state_root.exists():
                shutil.rmtree(state_root)
            if state_root.exists() and (state_root / "metrics.json").exists() and not force:
                result = Result(**json.loads((state_root / "metrics.json").read_text()))
                results.append(result)
                campaigns_by_variant[variant] = pd.read_csv(state_root / "campaigns.csv", parse_dates=["entry_ts", "exit_ts"])
                causal_rows.append(_causality_row("mnq", variant, state_root))
                continue
            cfg = {**source_cfg, **overrides}
            store = FlatFileStore(state_root, defer_table_writes=True)
            store.ensure()
            instance = StrategyInstance(strategy_id, "monday_or_breakout", "v1", MNQ, MNQ, "paper", True, "15m", 6, 24, json.dumps(cfg, sort_keys=True))
            store.write_table("strategy_instances", [as_row(instance)])
            engine = Engine(store=store, persist_bars=False, persist_health=False, slippage_ticks=DEFAULT_SLIPPAGE_TICKS,
                            tick_size={MNQ: MNQ_TICK}, notification_sink=NullNotificationSink(),
                            verification_provider=QuietPaperVerificationProvider(), emit_order_alerts=False,
                            broker_log_events=False, broker_persist_modifications=False)
            _progress("MNQ %s START bars=%d" % (variant, len(bars)))
            for bar in bars:
                engine.process_bar(bar)
            if hasattr(engine.broker, "flush_state"):
                engine.broker.flush_state()
            store.flush_tables()
            units = units_from_live_fills(state_root / "fills.csv", strategy_id)
            audit_root = HUB / "audits"
            audit = audit_units(name="MNQ Regime Atlas %s" % variant, slug=strategy_id, source=state_root / "fills.csv",
                                bar_source=_one_m_path(), bars=audit_bars, units=units, instrument=MNQ,
                                notes="Frozen optimized M3_S3_R2 variant %s; fee $1.50/unit." % variant,
                                output_root=audit_root, fee_per_unit=DEFAULT_FEE_PER_UNIT)
            audit_state = audit_root / strategy_id
            shutil.copy2(audit_state / "equity_curve.csv", state_root / "equity_curve.csv")
            campaigns = _campaigns_from_units(units, MNQ_PV, DEFAULT_FEE_PER_UNIT, 1.0)
            campaigns = _attach_initial_risk(campaigns, state_root, MNQ_PV, 1.0)
            campaigns = _attach_excursions(campaigns, bars, MNQ_PV, 1.0)
            campaigns["variant"] = variant
            feat = pd.read_csv(state_root / "feature_snapshots.csv")
            opp = feat[feat.feature_name.eq("monday_or_breakout_gate")][["current_bar_ts", "value_ref"]].drop_duplicates()
            gross = sum(float(u.points) * MNQ_PV for u in units)
            audit_dict = {"intrabar_stress_dd_usd": audit.intrabar_mtm_dd_usd, "closed_dd_usd": audit.close_mtm_dd_usd}
            result = _result(
                "mnq", variant, strategy_id, campaigns, audit_dict, state_root,
                1.0, MNQ_PV, len(opp), gross, audit.max_open_units,
            )
            campaigns.to_csv(state_root / "campaigns.csv", index=False)
            (state_root / "metrics.json").write_text(json.dumps(asdict(result), indent=2, default=str) + "\n")
            complete_run(rid, net_usd=result.net_usd, stress_dd_usd=result.stress_dd_usd, close_mtm_dd_usd=result.close_dd_usd,
                         ns=result.ns, sharpe=result.sharpe, trades=result.campaigns, units=result.units,
                         replay_start=result.replay_start, replay_end=result.replay_end, equity_curve_path=state_root / "equity_curve.csv",
                         notes="Frozen Regime Atlas MNQ Wednesday Engine variant %s." % variant, meta=asdict(result))
            results.append(result)
            campaigns_by_variant[variant] = campaigns
            causal_rows.append(_causality_row("mnq", variant, state_root))
            _progress("MNQ %s DONE camps=%d net=$%.0f stress=$%.0f NS=%.2f" % (variant, result.campaigns, result.net_usd, result.stress_dd_usd, result.ns))
        except Exception as exc:
            fail_run(rid, notes="%s: %s" % (type(exc).__name__, exc))
            raise
    return results, campaigns_by_variant, causal_rows


def _bh_adjust(pvalues: Sequence[float]) -> np.ndarray:
    p = np.asarray(pvalues, dtype=float)
    out = np.full(len(p), np.nan)
    valid = np.flatnonzero(np.isfinite(p))
    if not len(valid):
        return out
    order = valid[np.argsort(p[valid])]
    ranked = p[order] * len(valid) / np.arange(1, len(valid) + 1)
    ranked = np.minimum.accumulate(ranked[::-1])[::-1]
    out[order] = np.minimum(1.0, ranked)
    return out


def _annual_results(campaigns: Dict[str, pd.DataFrame], study: str) -> pd.DataFrame:
    rows = []
    for variant, d in campaigns.items():
        x = d.copy()
        x["year"] = pd.to_datetime(x.entry_ts, utc=True).dt.year
        for year, g in x.groupby("year"):
            rows.append({
                "study": study, "variant": variant, "year": int(year),
                "campaigns": len(g), "units": int(g.units.sum()),
                "net_usd": float(g.net_usd.sum()),
                "win_rate": float((g.net_usd > 0).mean()),
                "expectancy_usd": float(g.net_usd.mean()),
                "expectancy_r": float(g.r_multiple.mean()) if g.r_multiple.notna().any() else np.nan,
            })
    return pd.DataFrame(rows)


def _robustness(
    study: str, results: Sequence[Result], campaigns: Dict[str, pd.DataFrame]
) -> pd.DataFrame:
    baseline_id = "A0" if study == "asia" else "B0"
    baseline_result = next(r for r in results if r.variant == baseline_id)
    base = campaigns[baseline_id].copy()
    base["year"] = pd.to_datetime(base.entry_ts, utc=True).dt.year
    base["week"] = pd.to_datetime(base.entry_ts, utc=True).dt.strftime("%G-W%V")
    block_col = "year" if study == "asia" else "week"
    rng = np.random.default_rng(SEED + (0 if study == "asia" else 1000))
    rows = []
    for result in results:
        if result.variant == baseline_id:
            continue
        candidate = campaigns[result.variant].copy()
        candidate["year"] = pd.to_datetime(candidate.entry_ts, utc=True).dt.year
        candidate["week"] = pd.to_datetime(candidate.entry_ts, utc=True).dt.strftime("%G-W%V")
        blocks = sorted(set(base[block_col]).union(candidate[block_col]))
        bsum = base.groupby(block_col).net_usd.sum()
        csum = candidate.groupby(block_col).net_usd.sum()
        deltas = np.asarray([float(csum.get(k, 0.0) - bsum.get(k, 0.0)) for k in blocks])
        boots = np.asarray([
            float(rng.choice(deltas, size=len(deltas), replace=True).sum())
            for _ in range(ITERATIONS)
        ])
        observed = float(result.net_usd - baseline_result.net_usd)
        n = min(len(candidate), len(base))
        null = []
        for _ in range(ITERATIONS):
            chosen = base.iloc[rng.choice(len(base), size=n, replace=False)]
            chosen_units = float(chosen.units.sum())
            scale = float(result.units) / chosen_units if chosen_units else 0.0
            null.append(float(chosen.net_usd.sum()) * scale)
        null = np.asarray(null)
        matched_p = float((1 + np.sum(null >= result.net_usd)) / (ITERATIONS + 1))

        # A circular timing null is valid only when the variant is substantially
        # a retained subset of baseline campaigns. Execution-changing variants
        # are intentionally marked not applicable rather than forced into it.
        key_cols = ["entry_ts", "direction"]
        bkeys = base[key_cols].astype(str).agg("|".join, axis=1)
        ckeys = set(candidate[key_cols].astype(str).agg("|".join, axis=1))
        mask = bkeys.isin(ckeys).to_numpy()
        overlap = float(mask.sum() / len(candidate)) if len(candidate) else 0.0
        shift_p = np.nan
        if overlap >= 0.90 and 0 < mask.sum() < len(mask):
            shifted = []
            pnl = base.net_usd.to_numpy(float)
            for offset in rng.integers(1, len(mask), size=ITERATIONS):
                shifted.append(float(pnl[np.roll(mask, int(offset))].sum()))
            shifted = np.asarray(shifted)
            retained_net = float(pnl[mask].sum())
            shift_p = float((1 + np.sum(shifted >= retained_net)) / (ITERATIONS + 1))

        years = sorted(set(base.year).union(candidate.year))
        annual_delta = {
            year: float(candidate.loc[candidate.year.eq(year), "net_usd"].sum()
                        - base.loc[base.year.eq(year), "net_usd"].sum())
            for year in years
        }
        loyo = [sum(v for y, v in annual_delta.items() if y != left) for left in years]
        positive = candidate.loc[candidate.net_usd > 0, "net_usd"].sort_values(ascending=False)
        top_share = float(positive.head(10).sum() / positive.sum()) if positive.sum() else np.nan
        dual = result.net_usd > baseline_result.net_usd and result.ns > baseline_result.ns
        defensive = result.stress_dd_usd > baseline_result.stress_dd_usd and result.net_usd >= 0.9 * baseline_result.net_usd
        rows.append({
            "study": study, "variant": result.variant, "baseline": baseline_id,
            "net_delta_usd": observed, "ns_delta": result.ns - baseline_result.ns,
            "stress_delta_usd": result.stress_dd_usd - baseline_result.stress_dd_usd,
            "dual_lift": dual, "defensive_lift": defensive,
            "block_type": block_col, "block_bootstrap_ci_low": float(np.quantile(boots, .025)),
            "block_bootstrap_ci_high": float(np.quantile(boots, .975)),
            "block_bootstrap_p": float((1 + np.sum(boots <= 0)) / (ITERATIONS + 1)),
            "matched_random_p": matched_p, "circular_shift_p": shift_p,
            "subset_overlap": overlap, "loyo_min_delta_usd": float(min(loyo)) if loyo else np.nan,
            "loyo_positive_share": float(np.mean(np.asarray(loyo) > 0)) if loyo else np.nan,
            "top10_positive_profit_share": top_share,
            "pre2024_delta_usd": result.pre2024_net_usd - baseline_result.pre2024_net_usd,
            "refresh_delta_usd": result.refresh_net_usd - baseline_result.refresh_net_usd,
            "iterations": ITERATIONS,
        })
    out = pd.DataFrame(rows)
    if len(out):
        out["matched_q_bh"] = _bh_adjust(out.matched_random_p)
        out["bootstrap_q_bh"] = _bh_adjust(out.block_bootstrap_p)
        out["credible_engine_lift"] = (
            out.dual_lift & out.block_bootstrap_ci_low.gt(0)
            & out.matched_q_bh.le(0.10) & out.bootstrap_q_bh.le(0.10)
        )
        verdict = []
        for r in out.itertuples():
            if r.credible_engine_lift:
                verdict.append("Dual lift")
            elif r.dual_lift and (r.loyo_min_delta_usd <= 0 or r.top10_positive_profit_share > 0.50):
                verdict.append("Fragile lift")
            elif r.defensive_lift:
                verdict.append("Defensive lift")
            elif r.net_delta_usd > 0:
                verdict.append("Expectancy lift only")
            else:
                verdict.append("Reject")
        out["verdict"] = verdict
    return out


def _campaign_sequence(campaigns: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    rows = []
    for variant, d in campaigns.items():
        x = d.copy().sort_values("entry_ts")
        local = pd.to_datetime(x.entry_ts, utc=True).dt.tz_convert(NY)
        x["week"] = local.dt.strftime("%G-W%V")
        x["weekday"] = local.dt.day_name()
        x["weekly_campaign_sequence"] = x.groupby("week").cumcount() + 1
        x["variant"] = variant
        rows.append(x)
    return pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()


def _r_normalized(
    asia: Dict[str, pd.DataFrame], mnq: Dict[str, pd.DataFrame], asia_features: pd.DataFrame
) -> pd.DataFrame:
    rows = []
    for study, books in (("asia", asia), ("mnq", mnq)):
        for variant, raw in books.items():
            d = raw.copy()
            if study == "asia":
                d["session"] = pd.to_datetime(d.entry_ts, utc=True).dt.tz_convert(NY).dt.strftime("%Y-%m-%d")
                d = d.merge(asia_features, on="session", how="left", suffixes=("", "_feature"))
                d["regime"] = np.select(
                    [d.adx_d1.ge(25), d.adx_d1.ge(18)], ["adx_ge_25", "adx_18_to_25"],
                    default="adx_lt_18",
                )
                d["dmi_alignment"] = np.where(d.direction.eq(d.dmi_direction), "aligned", "opposed")
            else:
                d["regime"] = pd.to_datetime(d.entry_ts, utc=True).dt.tz_convert(NY).dt.day_name()
                d["dmi_alignment"] = "n/a"
            d["full_stop"] = d.exit_reasons.astype(str).str.contains("wide_stop|dd50|(?:^|\\|)stop(?:\\||$)")
            for (direction, regime, alignment), g in d.groupby(["direction", "regime", "dmi_alignment"], dropna=False):
                rows.append({
                    "study": study, "variant": variant, "direction": direction,
                    "regime": regime, "dmi_alignment": alignment, "campaigns": len(g),
                    "units": int(g.units.sum()), "net_usd": float(g.net_usd.sum()),
                    "win_rate": float((g.net_usd > 0).mean()),
                    "expectancy_usd": float(g.net_usd.mean()),
                    "average_initial_risk_usd": float(g.initial_risk_usd.mean()),
                    "expectancy_r": float(g.r_multiple.mean()),
                    "average_mae_r": float(g.mae_r.mean()), "average_mfe_r": float(g.mfe_r.mean()),
                    "full_stop_frequency": float(g.full_stop.mean()),
                    "asia_range_atr14": float(g.asia_range_atr14.mean()) if "asia_range_atr14" in g else np.nan,
                    "persistent_drift50": float(g.drift50_d1.mean()) if "drift50_d1" in g else np.nan,
                })
    return pd.DataFrame(rows)


def _opportunity_accounting(results: Sequence[Result]) -> pd.DataFrame:
    rows = []
    for result in results:
        root = Path(result.state_root)
        counts = {"blocked": 0, "shadow": 0, "entry": 0}
        if result.study == "asia":
            # The disabled-side diagnostic controls intentionally snapshot a
            # fail-closed gate on every later bar. Count frozen session-side
            # opportunities instead of scanning those repeated diagnostics.
            counts["entry"] = 1886
            counts["blocked"] = max(0, 1886 - result.eligible_opportunities)
        else:
            for chunk in pd.read_csv(
                root / "feature_snapshots.csv", usecols=["feature_name"], chunksize=10000
            ):
                names = chunk.feature_name.astype(str)
                counts["blocked"] += int(names.str.contains("operational_gate|shadow_campaign").sum())
                counts["shadow"] += int(names.eq("monday_or_shadow_campaign").sum())
                counts["entry"] += int(names.str.contains("entry_gate|breakout_gate").sum())
        rows.append({
            "study": result.study, "variant": result.variant,
            "eligible_opportunities": result.eligible_opportunities,
            "executed_campaigns": result.campaigns, "executed_units": result.units,
            "blocked_or_shadow_events": counts["blocked"],
            "shadow_completions": counts["shadow"],
            "entry_gate_rows": counts["entry"],
            "campaign_fill_rate": result.campaigns / result.eligible_opportunities if result.eligible_opportunities else np.nan,
            "expectancy_per_opportunity": result.expectancy_per_opportunity,
        })
    return pd.DataFrame(rows)


def _write_charts(results: Sequence[Result]) -> None:
    CHARTS.mkdir(parents=True, exist_ok=True)
    for study in ("asia", "mnq"):
        selected = [r for r in results if r.study == study]
        fig, axes = plt.subplots(2, 1, figsize=(13, 8), sharex=False)
        for result in selected:
            campaigns = pd.read_csv(Path(result.state_root) / "campaigns.csv", parse_dates=["entry_ts"])
            axes[0].plot(campaigns.entry_ts, campaigns.net_usd.cumsum(), label=result.variant, linewidth=1.2)
            eq = pd.read_csv(Path(result.state_root) / "equity_curve.csv")
            eq["ts"] = pd.to_datetime(eq.ts, utc=True)
            if "intrabar_stress_dd_usd" in eq:
                dd = pd.to_numeric(eq.intrabar_stress_dd_usd) * (1 / JPY_USD if study == "asia" else 1)
            else:
                dd = pd.to_numeric(eq.intrabar_dd_usd)
            step = max(1, len(eq) // 8000)
            axes[1].plot(eq.ts.iloc[::step], dd.iloc[::step], label=result.variant, linewidth=.9)
        axes[0].set_title("%s Engine campaign equity (fee-adjusted USD)" % study.upper())
        axes[0].set_ylabel("Cumulative net USD")
        axes[1].set_title("Intrabar MTM stress drawdown")
        axes[1].set_ylabel("USD")
        for ax in axes:
            ax.grid(alpha=.2); ax.legend(ncol=4, fontsize=8)
        fig.tight_layout()
        fig.savefig(CHARTS / ("%s_equity_stress.png" % study), dpi=150)
        plt.close(fig)


def _write_mnq_playbacks(campaigns: Dict[str, pd.DataFrame]) -> None:
    PLAYBACKS.mkdir(parents=True, exist_ok=True)
    candidates = []
    b0 = campaigns["B0"].copy()
    day = pd.to_datetime(b0.entry_ts, utc=True).dt.tz_convert(NY).dt.day_name()
    wed = b0[day.eq("Wednesday")]
    if len(wed[wed.net_usd > 0]): candidates.append(("ordinary_wednesday_winner", wed[wed.net_usd > 0].iloc[0]))
    if len(wed[wed.net_usd < 0]): candidates.append(("ordinary_wednesday_loser", wed[wed.net_usd < 0].iloc[0]))
    b1_features = pd.read_csv(STATES / "regime_atlas_mnq_b1" / "feature_snapshots.csv")
    skipped = b1_features[b1_features.feature_name.eq("monday_or_shadow_campaign")].copy()
    skipped["shadow"] = skipped.metadata_json.map(json.loads)
    for outcome in ("dd50", "target"):
        group = skipped[skipped.shadow.map(lambda value: value.get("outcome") == outcome)]
        if len(group):
            shadow = group.iloc[0].shadow
            candidates.append((f"skipped_{outcome}", shadow, "B1-shadow"))

    # Shifted fills keep ordinary trade ids. Join a completed shadow DD50 to
    # the first later opposite-side campaign in the same NY week.
    b2 = campaigns["B2"].copy()
    b2["entry_ts_dt"] = pd.to_datetime(b2.entry_ts, utc=True)
    b2["week_key"] = b2.entry_ts_dt.dt.tz_convert(NY).dt.strftime("%G-%V")
    b2_features = pd.read_csv(STATES / "regime_atlas_mnq_b2" / "feature_snapshots.csv")
    shifted_shadows = b2_features[b2_features.feature_name.eq("monday_or_shadow_campaign")].copy()
    shifted_shadows["shadow"] = shifted_shadows.metadata_json.map(json.loads)
    shifted_shadows = shifted_shadows[
        shifted_shadows.shadow.map(lambda value: value.get("outcome") == "dd50" and bool(value.get("pending_shift_side")))
    ]
    shifted_matches = []
    for shadow in shifted_shadows.shadow:
        completion = pd.Timestamp(shadow["completion_ts"])
        week_key = completion.tz_convert(NY).strftime("%G-%V")
        group = b2[
            b2.entry_ts_dt.gt(completion)
            & b2.week_key.eq(week_key)
            & b2.direction.eq(shadow["pending_shift_side"])
        ].sort_values("entry_ts_dt")
        if len(group):
            row = group.iloc[0].copy()
            row["shadow_completion_ts"] = completion.isoformat()
            shifted_matches.append(row)
    if shifted_matches:
        shifted = pd.DataFrame(shifted_matches).drop_duplicates("trade_id")
        for label, group in (("shifted_winner", shifted[shifted.net_usd > 0]), ("shifted_loser", shifted[shifted.net_usd < 0])):
            if len(group): candidates.append((label, group.iloc[0], "B2"))

    candidates = [item if len(item) == 3 else (item[0], item[1], "B0") for item in candidates]

    # A full-tape load is several GB after grouping. Read only the NY dates
    # needed by the selected playback windows, while preserving daily
    # front-contract selection by total volume.
    wanted_dates = set()
    for _, row, source in candidates:
        entry_ts = pd.Timestamp(row["entry_ts"] if source == "B1-shadow" else row.entry_ts)
        exit_ts = pd.Timestamp(row["completion_ts"] if source == "B1-shadow" else row.exit_ts)
        start_day = (entry_ts - pd.Timedelta(hours=12)).tz_convert(NY).date()
        end_day = (exit_ts + pd.Timedelta(hours=6)).tz_convert(NY).date()
        wanted_dates.update(pd.date_range(start_day, end_day, freq="D").date)
    chunks = []
    for chunk in pd.read_csv(
        _one_m_path(),
        usecols=["ts_event", "open", "high", "low", "close", "volume", "symbol"],
        chunksize=250_000,
    ):
        ts = pd.to_datetime(chunk.ts_event, utc=True)
        keep = ts.dt.tz_convert(NY).dt.date.isin(wanted_dates)
        if keep.any():
            selected = chunk.loc[keep].copy()
            selected["ts"] = ts.loc[keep]
            chunks.append(selected)
    raw = pd.concat(chunks, ignore_index=True)
    raw = raw[~raw.symbol.astype(str).str.contains("-", na=False)]
    raw = raw[raw.symbol.astype(str).str.startswith("MNQ")].copy()
    raw["ts_ny"] = raw.ts.dt.tz_convert(NY)
    raw["session_date"] = raw.ts_ny.dt.date
    front = (
        raw.groupby(["session_date", "symbol"]).volume.sum()
        .groupby(level="session_date").idxmax().map(lambda value: value[1]).to_dict()
    )
    raw = raw[raw.apply(lambda row: row.symbol == front.get(row.session_date), axis=1)]
    frames = []
    for _, day in raw.groupby("session_date"):
        day = day.set_index("ts_ny").sort_index().between_time("09:30", "15:59")
        ohlc = day.resample("15min", label="left", closed="left").agg(
            {"open": "first", "high": "max", "low": "min", "close": "last"}
        ).dropna()
        frames.append(ohlc)
    frame = pd.concat(frames).sort_index()
    frame.index = frame.index.tz_convert("UTC")
    index = []
    for label, row, source in candidates:
        is_shadow = source == "B1-shadow"
        entry_ts = pd.Timestamp(row["entry_ts"] if is_shadow else row.entry_ts)
        exit_ts = pd.Timestamp(row["completion_ts"] if is_shadow else row.exit_ts)
        entry_price = float(row["entry_price"] if is_shadow else row.entry_price)
        start = entry_ts - pd.Timedelta(hours=12)
        end = exit_ts + pd.Timedelta(hours=6)
        clip = frame.loc[start:end].copy()
        clip.to_csv(PLAYBACKS / (label + ".csv"))
        fig, ax = plt.subplots(figsize=(12, 4))
        ax.plot(clip.index, clip.close, color="#17324d", linewidth=1.1)
        ax.axvline(entry_ts, color="#d1495b", linestyle="--", label="shadow entry" if is_shadow else "entry")
        ax.axvline(exit_ts, color="#2a9d8f", linestyle="--", label="shadow completion" if is_shadow else "exit")
        ax.axhline(entry_price, color="#d1495b", alpha=.5)
        if is_shadow:
            title_detail = "%s shadow | %s" % (row["direction"], row["outcome"])
        else:
            title_detail = "%s | net $%.0f" % (row.trade_id, row.net_usd)
            if "shadow_completion_ts" in row:
                ax.axvline(pd.Timestamp(row.shadow_completion_ts), color="#e9c46a", linestyle=":", label="prior shadow DD50")
        ax.set_title("%s | %s" % (label.replace("_", " ").title(), title_detail))
        ax.grid(alpha=.2); ax.legend(); fig.tight_layout()
        fig.savefig(PLAYBACKS / (label + ".png"), dpi=140)
        plt.close(fig)
        index.append({
            "example": label,
            "variant": source,
            "trade_id": "virtual_shadow" if is_shadow else row.trade_id,
            "net_usd": np.nan if is_shadow else row.net_usd,
            "entry_ts": entry_ts,
            "exit_ts": exit_ts,
            "outcome": row["outcome"] if is_shadow else "executed",
        })
    pd.DataFrame(index).to_csv(PLAYBACKS / "INDEX.csv", index=False)


def _send_gmail(study: str, subject: str, plain: str, html: str, attachments: Sequence[Path]) -> str:
    load_env()
    recipient = os.environ.get("NOTIFY_TO", "tshepok13@gmail.com")
    msg = EmailMessage()
    msg["To"] = recipient
    msg["From"] = os.environ.get("GMAIL_USER", "me")
    msg["Subject"] = subject
    msg.set_content(plain)
    msg.add_alternative(html, subtype="html")
    for path in attachments:
        if not path.exists():
            continue
        maintype, subtype = ("image", "png") if path.suffix.lower() == ".png" else ("text", "plain")
        payload = path.read_bytes()
        msg.add_attachment(payload, maintype=maintype, subtype=subtype, filename=path.name)
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
    sent = gmail_service().users().messages().send(userId="me", body={"raw": raw}).execute()
    message_id = str(sent.get("id") or "")
    (HUB / ("GMAIL_%s_SENT.json" % study.upper())).write_text(
        json.dumps({"message_id": message_id, "to": recipient, "subject": subject, "sent_at": datetime.now(timezone.utc).isoformat()}, indent=2) + "\n"
    )
    return message_id


def _known_answer_reconciliation(results: Sequence[Result]) -> pd.DataFrame:
    rows = []
    archived_asia = json.loads((ASIA_SOURCE / "metrics.json").read_text())
    archived_mnq = json.loads((MNQ_SOURCE / "metrics.json").read_text())
    rows.append({
        "study": "asia", "book": "archived certified A0", "status": "archive_matches_manifest",
        "campaigns": archived_asia.get("trades"), "net_usd": archived_asia.get("net_usd"),
        "stress_dd_usd": archived_asia.get("stress_dd_usd"), "ns": archived_asia.get("net_over_stress"),
        "reconciliation": "Archived tape is the published 861 / $178,142 / -$24,627 / 7.23 known answer.",
    })
    failed = STATES / "failed_known_answer_regime_atlas_asia_a0" / "metrics.json"
    if failed.exists():
        f = json.loads(failed.read_text())
        rows.append({
            "study": "asia", "book": "current-plugin attempted A0 without post-cutoff bar", "status": "failed",
            "campaigns": f["campaigns"], "net_usd": f["net_usd"], "stress_dd_usd": f["stress_dd_usd"], "ns": f["ns"],
            "reconciliation": "Archived OCO overwrite emitted effective 1/1/5 and same-bar market_close; fixed plugin emitted intended 3/1/3 and ordinary market waited until next supplied bar.",
        })
    for result in results:
        if result.variant == "A0":
            rows.append({
                "study": "asia", "book": "causal fixed A0", "status": "new_comparison_baseline",
                "campaigns": result.campaigns, "net_usd": result.net_usd,
                "stress_dd_usd": result.stress_dd_usd, "ns": result.ns,
                "reconciliation": "Intended 3/1/3 sizing; 11:59 decision fills on first real post-cutoff bar. Not claimed as reproduction of the archived 7.23 book.",
            })
        if result.variant == "B0":
            net_ok = abs(result.net_usd - float(archived_mnq["net_usd"])) <= 1e-6
            stress_ok = abs(result.stress_dd_usd - float(archived_mnq["stress_dd_usd"])) <= .01
            rows.append({
                "study": "mnq", "book": "current B0", "status": "pass" if net_ok and stress_ok else "failed",
                "campaigns": result.campaigns, "net_usd": result.net_usd,
                "stress_dd_usd": result.stress_dd_usd, "ns": result.ns,
                "reconciliation": "Fee-adjusted known-answer parity=%s; pre-fee gross is reported separately." % (net_ok and stress_ok),
            })
    out = pd.DataFrame(rows)
    out.to_csv(HUB / "KNOWN_ANSWER_RECONCILIATION.csv", index=False)
    return out


def _protocol_amendment() -> None:
    amendment = {
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "trigger": "A0 known-answer replay failed before any modified Asia variant completed",
        "observed": {
            "campaigns": 861, "fee_adjusted_net_usd": 198579.0,
            "stress_dd_usd": -115710.0,
        },
        "root_causes": [
            "Archived S_3_1_3 OCO tape actually emitted 1/1/5 exits because sibling direction sizing overwrote the shared record.",
            "Archived EOD used same-completed-bar market_close; current causal market orders require a later broker pass, but the old driver ended at 11:59.",
        ],
        "amendment": [
            "Preserve the failed replay under states/failed_known_answer_regime_atlas_asia_a0.",
            "Use intended explicit 3/1/3 sizing for A0-A6.",
            "Append the first observed post-11:59 bar solely to execute the already-submitted close causally.",
            "Treat resulting A0 as a new fixed comparison baseline, never as the published 7.23 known answer.",
            "No ADX threshold, candidate hierarchy or decision criterion changed.",
        ],
    }
    (HUB / "PROTOCOL_AMENDMENT_01.json").write_text(json.dumps(amendment, indent=2) + "\n")


def _basket_followup() -> pd.DataFrame:
    """Substitute A1 only into frozen shortlist trios at their original scales."""
    import gc
    from . import certified_exhaustive_baskets as basket

    files = [
        REPO / "live/state/frozen_portfolio_research_shortlists/SHORTLIST_A_OVERALL_CFD_FX_METALS.csv",
        REPO / "live/state/frozen_portfolio_research_shortlists/SHORTLIST_B_EXCLUSIONS_CFD_FX_METALS.csv",
    ]
    selected = []
    for path in files:
        d = pd.read_csv(path)
        selected.append(d[d.basket_id.astype(str).str.contains("usdjpy_asia_range")])
    frozen = pd.concat(selected, ignore_index=True).drop_duplicates("basket_id").reset_index(drop=True)
    specs = {spec.book_id: spec for spec in basket.cfd_catalog()}
    needed = set(sum([str(x).split("+") for x in frozen.basket_id], []))
    needed.remove("usdjpy_asia_range")
    partners = {key: basket.load_book(specs[key]) for key in needed}

    def calculate(asia_book) -> List[dict]:
        output = []
        for row in frozen.itertuples():
            keys = str(row.basket_id).split("+")
            scales = json.loads(row.dd50_scales)
            start = pd.Timestamp(row.common_window_start)
            end = pd.Timestamp(row.common_window_end)
            books = {key: asia_book if key == "usdjpy_asia_range" else partners[key] for key in keys}
            calendar = basket._align_intersection(books, keys, start, end)
            arrays = [basket._sleeve_arrays(books[key], calendar, float(scales[key])) for key in keys]
            combined = basket._combine(arrays)
            metrics = basket._metrics_from_path(
                combined["close"], combined["stress"], combined["realized"],
                50000.0 * len(keys), calendar,
            )
            holdout = calendar[calendar >= pd.Timestamp(row.holdout_start)]
            holdout_metrics = None
            if len(holdout):
                h_arrays = [basket._sleeve_arrays(books[key], holdout, float(scales[key])) for key in keys]
                h_combined = basket._combine(h_arrays)
                holdout_metrics = basket._metrics_from_path(
                    h_combined["close"], h_combined["stress"], h_combined["realized"],
                    50000.0 * len(keys), holdout,
                )
            output.append({
                "days": len(calendar), "net_usd": metrics["net_usd"],
                "stress_dd_usd": metrics["stress_dd_usd"], "ns": metrics["ns"],
                "holdout_ns": holdout_metrics["ns"] if holdout_metrics else np.nan,
            })
        return output

    baseline_asia = basket.load_book(specs["usdjpy_asia_range"])
    baseline = calculate(baseline_asia)
    del baseline_asia
    gc.collect()
    a1_spec = basket.BookSpec(
        "usdjpy_asia_range", "USDJPY Asia A1 fixed", "USDJPY", "fx",
        "asia_range", "A1", "1m", "15m", "JPY",
        STATES / "regime_atlas_asia_a1/equity_curve.csv",
    )
    candidate = calculate(basket.load_book(a1_spec))
    rows = []
    for i, source in frozen.iterrows():
        base, cand = baseline[i], candidate[i]
        rows.append({
            "basket_id": source.basket_id, "members": source.members,
            "sizing": source.sizing, "dd50_scales": source.dd50_scales,
            "common_window_start": source.common_window_start,
            "common_window_end": source.common_window_end, "days": base["days"],
            "baseline_net_usd": base["net_usd"], "baseline_stress_dd_usd": base["stress_dd_usd"],
            "baseline_ns": base["ns"], "published_baseline_ns": source.source_common_ns,
            "baseline_parity": abs(base["ns"] - float(source.source_common_ns)) < 1e-4,
            "a1_net_usd": cand["net_usd"], "a1_stress_dd_usd": cand["stress_dd_usd"],
            "a1_ns": cand["ns"], "delta_ns": cand["ns"] - base["ns"],
            "baseline_holdout_ns": base["holdout_ns"], "a1_holdout_ns": cand["holdout_ns"],
            "delta_holdout_ns": cand["holdout_ns"] - base["holdout_ns"],
            "stance": "research_only_no_promotion",
        })
    out = pd.DataFrame(rows)
    out.to_csv(HUB / "BASKET_COMPARISON.csv", index=False)
    rid = begin_run(
        run_class="sidecar", variant_slug="regime_atlas_asia_a1_frozen_basket_substitution",
        instrument="MULTI", hub_path=HUB, dsr_trial_id=TRIALS[0][0],
        meta={"baskets": len(out), "search": False, "frozen_scales": True},
    )
    best = out.sort_values("a1_ns", ascending=False).iloc[0]
    complete_run(
        rid, net_usd=float(best.a1_net_usd), stress_dd_usd=float(best.a1_stress_dd_usd),
        ns=float(best.a1_ns), trades=len(out), replay_start=str(out.common_window_start.min()),
        replay_end=str(out.common_window_end.max()), hub_path=HUB,
        notes="Bounded A1 substitution into five existing frozen CFD/FX/metals shortlist trios; no search or promotion.",
        meta={"rows": out.to_dict("records")},
    )
    return out


def _write_reports(
    asia_results: Sequence[Result], asia_campaigns: Dict[str, pd.DataFrame], asia_causal: Sequence[dict],
    mnq_results: Sequence[Result], mnq_campaigns: Dict[str, pd.DataFrame], mnq_causal: Sequence[dict],
    *, rebuild_visuals: bool = True, rebuild_basket: bool = True,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    all_results = list(asia_results) + list(mnq_results)
    engine = pd.DataFrame([asdict(r) for r in all_results])
    engine.to_csv(HUB / "ENGINE_RESULTS.csv", index=False)
    annual = pd.concat([
        _annual_results(asia_campaigns, "asia"),
        _annual_results(mnq_campaigns, "mnq"),
    ], ignore_index=True)
    annual.to_csv(HUB / "YEARLY_RESULTS.csv", index=False)
    sequence = _campaign_sequence(mnq_campaigns)
    sequence.to_csv(HUB / "CAMPAIGN_SEQUENCE.csv", index=False)
    asia_features = pd.read_csv(HUB / "ASIA_D1_FEATURES.csv")
    rnorm = _r_normalized(asia_campaigns, mnq_campaigns, asia_features)
    rnorm.to_csv(HUB / "R_NORMALIZED_RESULTS.csv", index=False)
    _opportunity_accounting(all_results).to_csv(HUB / "OPPORTUNITY_ACCOUNTING.csv", index=False)
    robustness = pd.concat([
        _robustness("asia", asia_results, asia_campaigns),
        _robustness("mnq", mnq_results, mnq_campaigns),
    ], ignore_index=True)
    robustness.to_csv(HUB / "ROBUSTNESS_RESULTS.csv", index=False)
    pd.DataFrame(list(asia_causal) + list(mnq_causal)).to_csv(HUB / "CAUSALITY_AUDIT.csv", index=False)
    reconciliation = _known_answer_reconciliation(all_results)
    if rebuild_visuals:
        _write_charts(all_results)
        _write_mnq_playbacks(mnq_campaigns)

    credible = robustness[robustness.credible_engine_lift.fillna(False)]
    basket_comparison = pd.DataFrame()
    if bool(((credible.study == "asia") & (credible.variant == "A1")).any()):
        if rebuild_basket or not (HUB / "BASKET_COMPARISON.csv").exists():
            basket_comparison = _basket_followup()
        else:
            basket_comparison = pd.read_csv(HUB / "BASKET_COMPARISON.csv")

    display_cols = ["study", "variant", "campaigns", "units", "net_usd", "stress_dd_usd", "ns", "profit_factor", "win_rate", "expectancy_usd", "expectancy_r", "pre2024_net_usd", "refresh_net_usd"]
    robust_cols = ["study", "variant", "net_delta_usd", "ns_delta", "block_bootstrap_ci_low", "block_bootstrap_ci_high", "matched_q_bh", "bootstrap_q_bh", "loyo_min_delta_usd", "verdict"]
    primary = robustness[robustness.variant.isin(["A1", "A2", "B1", "B2"])]
    a0 = engine[(engine.study == "asia") & (engine.variant == "A0")].iloc[0]
    b0 = engine[(engine.study == "mnq") & (engine.variant == "B0")].iloc[0]
    lines = [
        "# Regime Atlas Engine validation",
        "",
        "Frozen Engine+PaperBroker research only. No demo, daemon, production, funding, or incumbent configuration changed.",
        "",
        "## Research stance",
        "",
        "- The archived Asia N/S 7.23 book is **not reproducible under the corrected causal engine contract**. Its tape used effective 1/1/5 exits despite the S_3_1_3 label and same-completed-bar EOD fills. A0-A6 therefore use a clearly separated fixed 3/1/3 baseline with a real later close fill.",
        "- Asia fixed A0: %d campaigns, fee-adjusted net $%s, stress $%s, N/S %.2f." % (a0.campaigns, f"{a0.net_usd:,.0f}", f"{a0.stress_dd_usd:,.0f}", a0.ns),
        "- MNQ B0: %d campaigns, fee-adjusted net $%s, gross $%s, stress $%s, fee-adjusted N/S %.2f." % (b0.campaigns, f"{b0.net_usd:,.0f}", f"{b0.gross_net_usd:,.0f}", f"{b0.stress_dd_usd:,.0f}", b0.ns),
        "- Primary candidates remain research-only unless `credible_engine_lift=true`; 2024+ is selection-conditioned and cannot promote a result.",
        "- A1 clears the frozen standalone criterion. Its bounded substitution improves N/S in %d/%d existing shortlist trios; this is supportive sidecar evidence, not automatic promotion." % (int((basket_comparison.delta_ns > 0).sum()), len(basket_comparison)) if len(basket_comparison) else "- No basket substitution was warranted by the frozen standalone criterion.",
        "",
        "## Engine results",
        "",
        engine[display_cols].to_markdown(index=False, floatfmt=".3f"),
        "",
        "## Primary robustness",
        "",
        primary[robust_cols].to_markdown(index=False, floatfmt=".3f"),
        "",
        "## Known-answer reconciliation",
        "",
        reconciliation.to_markdown(index=False, floatfmt=".3f"),
        "",
        "## Execution and causality",
        "",
        "- ADX/DMI/ATR/drift features are D-1 values available before the 03:00 NY decision. Explicit missing/future direction rows fail closed.",
        "- Direction eligibility is resolved before OCO creation, so one eligible side creates a single stop rather than a false two-sided OCO.",
        "- Wednesday shadow campaigns enter only on a bar after the completed breakout signal, advance sequence once, use stop-first DD50/target resolution, and arm a shifted order only after a causal DD50 completion.",
        "- Shifted orders still require a later completed close beyond the opposite Monday extreme and then fill on a later broker bar. No new shift distance was searched.",
        "- B2a (original structural SL/TP) is not mechanically available in the incumbent plugin without defining a new unbanked risk model; B2 is the incumbent equal-risk B2b path.",
        "",
        "## Artifacts",
        "",
        "`ENGINE_RESULTS.csv`, `YEARLY_RESULTS.csv`, `CAMPAIGN_SEQUENCE.csv`, `R_NORMALIZED_RESULTS.csv`, `OPPORTUNITY_ACCOUNTING.csv`, `ROBUSTNESS_RESULTS.csv`, `CAUSALITY_AUDIT.csv`, charts, playbacks, frozen manifests, and the protocol amendment are in this hub.",
    ]
    (HUB / "SUMMARY.md").write_text("\n".join(lines) + "\n")
    return engine, robustness


def _study_email(study: str, engine: pd.DataFrame, robustness: pd.DataFrame) -> Tuple[str, str]:
    e = engine[engine.study.eq(study)].copy()
    r = robustness[robustness.study.eq(study)].copy()
    title = "USDJPY Asia ADX Engine validation" if study == "asia" else "MNQ Wednesday entry Engine validation"
    primary_ids = ["A1", "A2"] if study == "asia" else ["B1", "B2"]
    p = r[r.variant.isin(primary_ids)]
    plain = "\n".join([
        title,
        "Research only; no live/demo/funding changes.",
        "",
        e[["variant", "campaigns", "units", "net_usd", "stress_dd_usd", "ns", "win_rate", "expectancy_r"]].to_string(index=False),
        "",
        p[["variant", "net_delta_usd", "ns_delta", "block_bootstrap_ci_low", "block_bootstrap_ci_high", "matched_q_bh", "bootstrap_q_bh", "verdict"]].to_string(index=False),
        "",
        "Asia caveat: the archived 7.23 tape could not be reproduced with corrected OCO/EOD mechanics; fixed A0 is the comparison baseline." if study == "asia" else "MNQ reports both gross known-answer parity and fee-adjusted economics.",
        "Full report: %s" % (HUB / "SUMMARY.md"),
    ])
    html = """<!doctype html><html><body style='font-family:Arial,sans-serif;color:#172033'>
<h2>%s</h2><p><b>Research only.</b> No live, demo, funding, or incumbent change.</p>
%s<h3>Primary robustness</h3>%s
<p>%s</p><p>Full numerical CSVs and charts are attached.</p></body></html>""" % (
        title,
        e[["variant", "campaigns", "units", "net_usd", "stress_dd_usd", "ns", "win_rate", "expectancy_r"]].to_html(index=False, float_format=lambda x: f"{x:,.3f}"),
        p[["variant", "net_delta_usd", "ns_delta", "block_bootstrap_ci_low", "block_bootstrap_ci_high", "matched_q_bh", "bootstrap_q_bh", "verdict"]].to_html(index=False, float_format=lambda x: f"{x:,.3f}"),
        "The archived Asia tape is separated from the corrected causal baseline." if study == "asia" else "Gross and fee-adjusted MNQ figures are reconciled separately.",
    )
    return plain, html


def run(*, email: bool = False, force: bool = False) -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    STATES.mkdir(parents=True, exist_ok=True)
    _protocol_amendment()
    asia_results, asia_campaigns, asia_causal = run_asia(force=force)
    mnq_results, mnq_campaigns, mnq_causal = run_mnq(force=force)
    engine, robustness = _write_reports(
        asia_results, asia_campaigns, asia_causal,
        mnq_results, mnq_campaigns, mnq_causal,
    )
    _finish_trials()
    meta = {
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "iterations": ITERATIONS, "engine_variants": len(engine),
        "causality_violations": int(pd.read_csv(HUB / "CAUSALITY_AUDIT.csv").causality_violations.sum()),
        "live_changes": 0, "automatic_promotions": 0,
    }
    (HUB / "RUN_COMPLETE.json").write_text(json.dumps(meta, indent=2) + "\n")
    if email:
        for study in ("asia", "mnq"):
            plain, html = _study_email(study, engine, robustness)
            attachments = [
                HUB / "SUMMARY.md", HUB / "ENGINE_RESULTS.csv", HUB / "ROBUSTNESS_RESULTS.csv",
                HUB / "CAUSALITY_AUDIT.csv", HUB / "KNOWN_ANSWER_RECONCILIATION.csv",
                CHARTS / (study + "_equity_stress.png"),
            ]
            if study == "asia":
                attachments.extend([HUB / "R_NORMALIZED_RESULTS.csv", HUB / "OPPORTUNITY_ACCOUNTING.csv", HUB / "BASKET_COMPARISON.csv"])
            else:
                attachments.extend([HUB / "CAMPAIGN_SEQUENCE.csv", HUB / "R_NORMALIZED_RESULTS.csv", HUB / "OPPORTUNITY_ACCOUNTING.csv", PLAYBACKS / "INDEX.csv"])
                attachments.extend(sorted(PLAYBACKS.glob("*.png")))
            _send_gmail(
                study,
                "potions: %s complete" % ("USDJPY Asia ADX Engine validation" if study == "asia" else "MNQ Wednesday Engine validation"),
                plain, html, attachments,
            )
    print(json.dumps(meta, indent=2))


def send_existing_emails() -> None:
    """Send completed artifacts without rerunning any Engine replay."""
    engine = pd.read_csv(HUB / "ENGINE_RESULTS.csv")
    robustness = pd.read_csv(HUB / "ROBUSTNESS_RESULTS.csv")
    for study in ("asia", "mnq"):
        plain, html = _study_email(study, engine, robustness)
        attachments = [
            HUB / "SUMMARY.md", HUB / "ENGINE_RESULTS.csv", HUB / "YEARLY_RESULTS.csv",
            HUB / "ROBUSTNESS_RESULTS.csv", HUB / "CAUSALITY_AUDIT.csv",
            HUB / "KNOWN_ANSWER_RECONCILIATION.csv", CHARTS / (study + "_equity_stress.png"),
        ]
        if study == "asia":
            attachments.extend([HUB / "R_NORMALIZED_RESULTS.csv", HUB / "OPPORTUNITY_ACCOUNTING.csv", HUB / "BASKET_COMPARISON.csv"])
        else:
            attachments.extend([HUB / "CAMPAIGN_SEQUENCE.csv", HUB / "R_NORMALIZED_RESULTS.csv", HUB / "OPPORTUNITY_ACCOUNTING.csv", PLAYBACKS / "INDEX.csv"])
            attachments.extend(sorted(PLAYBACKS.glob("*.png")))
        message_id = _send_gmail(
            study,
            "potions: %s complete" % ("USDJPY Asia ADX Engine validation" if study == "asia" else "MNQ Wednesday Engine validation"),
            plain, html, attachments,
        )
        print("%s:%s" % (study, message_id))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--freeze-only", action="store_true")
    parser.add_argument("--email-only", action="store_true")
    args = parser.parse_args()
    if args.freeze_only:
        freeze()
        return
    if args.email_only:
        send_existing_emails()
        return
    run(email=args.email, force=args.force)


if __name__ == "__main__":
    main()
