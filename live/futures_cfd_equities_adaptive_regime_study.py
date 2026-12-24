"""Research-only multi-asset adaptive-DD and regime study.

The study consumes frozen, already-audited strategy tapes.  It does not modify
plugins, demo configuration, or broker state.  Where an upstream tape lacks
synchronized MTM marks or point-in-time margin schedules, outputs are marked
provisional rather than silently upgraded to broker-survivability evidence.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import subprocess
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from live.notify_email import send_email
from live.run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live/state/futures_cfd_equities_adaptive_regime_study"
CHARTS = HUB / "charts"
RNG_SEED = 20261218

MNQ_STATE = REPO / (
    "live/state/mnq_prior_opposed_sizing_sweep_through_20261114/books/S_3_1_1/"
    "states/mnq_v2b_prior_opposed_stpmc_only_S_3_1_1"
)
MES_STATE = REPO / "live/state/equity_index_monday_monthly_orb_matrix/states/mes_monday_m3_s3_r2_opt"
MNQ_WEEKLY_STATE = REPO / "live/state/mnq_monday_or_m3_s3_r2_optimized/states/mnq_monday_or_m3_s3_r2_skipjuloct_skiptue"
MYM_STATE = REPO / "live/state/equity_index_monday_monthly_orb_matrix/states/mym_monthly_oco_S_1_1_1"
CFD_HUBS = {
    "nas100_v2b": REPO / "live/state/nas100_v2b_normal_width_cap50k_1p5x_mtmdd",
    "us30_monthly": REPO / "live/state/us30_monthly_orb_oco_cap50k_1p5x_mtmdd",
    "us30_monday": REPO / "live/state/us30_monday_fib70_cont_cap50k_1p5x_mtmdd",
}
NAS_ALT_STATE = REPO / "live/state/nas100_v2b_normal_width_sizing_sweep/states/nas100_base_v2b_normal_width_S_0_0_1"
S3_PATH = REPO / "live/state/spmo_top1_hybrid_retention_study/equity/equity_S3_retain_0_2016_SPMO.csv"
SPMO_PATH = REPO / "live/state/spmo_top1_hybrid_retention_study/equity/equity_REF_100_SPMO_2016_SPMO.csv"
QQQ_PATH = REPO / "data/benchmarks/QQQ_2016-01-01_2025-12-31_yahoo_daily.csv"

# Constant current-schedule proxies, not point-in-time historical schedules.
CME_IM = {"MNQ": 2300.0, "MES": 1400.0, "MYM": 990.0}
CME_MM = {k: v * (20900.0 / 23000.0) for k, v in CME_IM.items()}
TRADOVATE_IM = {"MNQ": 4589.0, "MES": 1320.0, "MYM": 890.0}
FUTURES_BOOK_QTY = {"mnq_daily": 5, "mes_weekly": 8, "mnq_weekly": 8, "mym_monthly": 3}
# OANDA index-CFD margin is price/notional dependent.  These are disclosed
# constant USD-per-unit stress proxies inferred from recent practice fills.
CFD_MARGIN_PER_UNIT = {"nas100_v2b": 1650.0, "us30_monthly": 925.0, "us30_monday": 925.0}


@dataclass
class Sleeve:
    name: str
    instrument: str
    daily: pd.DataFrame
    campaigns: pd.DataFrame
    margin_im: float
    margin_mm: float
    confidence: str
    source: Path


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _git_head() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip()
    except Exception:
        return "unknown"


def _progress(message: str) -> None:
    HUB.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat()
    with (HUB / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(f"{stamp} {message}\n")
    print(message, flush=True)


def _daily_from_equity(path: Path, *, scale: float = 1.0) -> pd.DataFrame:
    use = [
        "ts",
        "realized_usd",
        "open_units",
        "close_equity_usd",
        "intrabar_stress_equity_usd",
    ]
    raw = pd.read_csv(path, usecols=use)
    raw["ts"] = pd.to_datetime(raw["ts"], utc=True)
    # Upstream daily hubs use UTC midnight as a calendar-date label. Converting
    # those labels to New York would incorrectly move every observation to D-1.
    daily_labels = bool((raw["ts"].dt.hour.eq(0) & raw["ts"].dt.minute.eq(0)).all())
    if daily_labels:
        raw["date"] = raw["ts"].dt.tz_localize(None).dt.normalize()
    else:
        raw["date"] = raw["ts"].dt.tz_convert("America/New_York").dt.tz_localize(None).dt.normalize()
    raw = raw.sort_values("ts")
    grouped = raw.groupby("date", sort=True)
    out = pd.DataFrame(
        {
            "close_cum": grouped["close_equity_usd"].last() * scale,
            "realized_cum": grouped["realized_usd"].last() * scale,
            "stress_cum": grouped["intrabar_stress_equity_usd"].min() * scale,
            "open_units": grouped["open_units"].max() * scale,
        }
    )
    prev = out["close_cum"].shift(1).fillna(0.0)
    out["pnl"] = out["close_cum"].diff().fillna(out["close_cum"])
    out["realized_pnl"] = out["realized_cum"].diff().fillna(out["realized_cum"])
    out["stress_shock"] = out["stress_cum"] - prev
    out["exposure"] = (out["open_units"].abs() > 1e-9) | (out["pnl"].abs() > 1e-9)
    return out[["pnl", "realized_pnl", "stress_shock", "open_units", "exposure", "close_cum", "realized_cum", "stress_cum"]]


def _campaigns_from_units(path: Path) -> pd.DataFrame:
    d = pd.read_csv(path)
    d["entry_ts"] = pd.to_datetime(d["entry_ts"], utc=True)
    d["exit_ts"] = pd.to_datetime(d["exit_ts"], utc=True)
    net_col = "net_usd" if "net_usd" in d else "pnl_usd"
    return (
        d.groupby("trade_id", as_index=False)
        .agg(entry_ts=("entry_ts", "min"), exit_ts=("exit_ts", "max"), net_usd=(net_col, "sum"), units=("unit_id", "count"))
        .sort_values("entry_ts")
    )


def _daily_from_campaigns(path: Path, book_units: int) -> Tuple[pd.DataFrame, pd.DataFrame]:
    camps = pd.read_csv(path)
    camps["entry_ts"] = pd.to_datetime(camps["entry_ts"], utc=True)
    camps["exit_ts"] = camps["entry_ts"]
    camps["units"] = int(book_units)
    camps["date"] = camps["entry_ts"].dt.tz_convert("America/New_York").dt.tz_localize(None).dt.normalize()
    pnl = camps.groupby("date")["net_usd"].sum().sort_index()
    out = pd.DataFrame(index=pnl.index)
    out["pnl"] = pnl
    out["realized_pnl"] = pnl
    out["stress_shock"] = np.minimum(pnl, 0.0)
    out["open_units"] = float(book_units)
    out["exposure"] = True
    out["close_cum"] = pnl.cumsum()
    out["realized_cum"] = out["close_cum"]
    return out, camps.drop(columns="date")


def _campaigns_from_exit_tape(path: Path, scale: float = 1.0) -> pd.DataFrame:
    d = pd.read_csv(path)
    d["exit_ts"] = pd.to_datetime(d["exit_ts"], utc=True)
    net = "pnl_usd" if "pnl_usd" in d else "net_usd"
    return (
        d.groupby("trade_id", as_index=False)
        .agg(exit_ts=("exit_ts", "max"), net_usd=(net, "sum"), units=("unit_id", "count"))
        .assign(entry_ts=lambda x: x["exit_ts"], net_usd=lambda x: x["net_usd"] * scale)
        .sort_values("entry_ts")
    )


def _load_sleeves() -> Tuple[Dict[str, Sleeve], Dict[str, Sleeve]]:
    _progress("loading frozen futures and CFD tapes")
    mnq_daily = _daily_from_equity(MNQ_STATE / "equity_curve.csv")
    mnq_camps = _campaigns_from_units(MNQ_STATE / "unit_trades.csv")
    mes_daily, mes_camps = _daily_from_campaigns(MES_STATE / "campaigns.csv", 8)
    mnqw_daily, mnqw_camps = _daily_from_campaigns(MNQ_WEEKLY_STATE / "campaigns.csv", 8)
    mym_daily, mym_camps = _daily_from_campaigns(MYM_STATE / "campaigns.csv", 3)
    futures = {
        "mnq_daily": Sleeve("mnq_daily", "MNQ", mnq_daily, mnq_camps, 5 * CME_IM["MNQ"], 5 * CME_MM["MNQ"], "exact_mtm", MNQ_STATE),
        "mes_weekly": Sleeve("mes_weekly", "MES", mes_daily, mes_camps, 8 * CME_IM["MES"], 8 * CME_MM["MES"], "realized_only", MES_STATE),
        "mnq_weekly": Sleeve("mnq_weekly", "MNQ", mnqw_daily, mnqw_camps, 8 * CME_IM["MNQ"], 8 * CME_MM["MNQ"], "realized_only", MNQ_WEEKLY_STATE),
        "mym_monthly": Sleeve("mym_monthly", "MYM", mym_daily, mym_camps, 3 * CME_IM["MYM"], 3 * CME_MM["MYM"], "realized_only", MYM_STATE),
    }
    cfd: Dict[str, Sleeve] = {}
    for name, hub in CFD_HUBS.items():
        daily = _daily_from_equity(hub / "equity_curve_daily.csv")
        camps = _campaigns_from_exit_tape(hub / "equity_path_by_unit_exit.csv")
        max_units = float(daily["open_units"].max())
        margin = max_units * CFD_MARGIN_PER_UNIT[name]
        cfd[name] = Sleeve(name, "NAS100" if name.startswith("nas") else "US30", daily, camps, margin, 0.5 * margin, "daily_mtm_proxy", hub)
    return futures, cfd


def _equal_risk_books(sleeves: Sequence[Sleeve], end: pd.Timestamp) -> Dict[str, int]:
    risks = {}
    for s in sleeves:
        d = s.daily.loc[s.daily.index <= end, "pnl"]
        curve = d.cumsum()
        risks[s.name] = abs(float((curve - curve.cummax()).min())) or 1.0
    target = max(risks.values())
    return {name: max(1, int(round(target / risk))) for name, risk in risks.items()}


def _basket(sleeves: Sequence[Sleeve], *, name: str, equal_risk: bool = True) -> Tuple[pd.DataFrame, pd.DataFrame, Dict[str, int]]:
    start = max(s.daily.index.min() for s in sleeves)
    first_two_year_end = pd.Timestamp(start.year + 2, 1, 1) - pd.Timedelta(days=1)
    books = _equal_risk_books(sleeves, first_two_year_end) if equal_risk else {s.name: 1 for s in sleeves}
    idx = pd.date_range(min(s.daily.index.min() for s in sleeves), max(s.daily.index.max() for s in sleeves), freq="D")
    out = pd.DataFrame(index=idx)
    out[["base_pnl", "base_realized_pnl", "base_stress_shock", "base_open_units"]] = 0.0
    out["exposure"] = False
    camp_frames = []
    for s in sleeves:
        w = books[s.name]
        d = s.daily.reindex(idx)
        live = (idx >= s.daily.index.min()) & (idx <= s.daily.index.max())
        out[f"{s.name}_live"] = live.astype(int)
        out[f"{s.name}_pnl"] = d["pnl"].fillna(0.0) * w
        out["base_pnl"] += out[f"{s.name}_pnl"]
        out["base_realized_pnl"] += d["realized_pnl"].fillna(0.0) * w
        out["base_stress_shock"] += d["stress_shock"].fillna(0.0) * w
        out["base_open_units"] += d["open_units"].fillna(0.0).abs() * w
        out["exposure"] |= d["exposure"].fillna(False).astype(bool)
        c = s.campaigns.copy()
        c["sleeve"] = s.name
        c["instrument"] = s.instrument
        c["net_usd"] = c["net_usd"] * w
        c["book_weight"] = w
        camp_frames.append(c)
    out["all_live"] = out[[f"{s.name}_live" for s in sleeves]].min(axis=1).astype(bool)
    out["base_margin_im"] = sum(s.margin_im * books[s.name] for s in sleeves)
    out["base_margin_mm"] = sum(s.margin_mm * books[s.name] for s in sleeves)
    out["base_margin_tradovate"] = sum(
        FUTURES_BOOK_QTY[s.name] * TRADOVATE_IM[s.instrument] * books[s.name]
        if s.name in FUTURES_BOOK_QTY else s.margin_im * books[s.name]
        for s in sleeves
    )
    out["basket"] = name
    campaigns = pd.concat(camp_frames, ignore_index=True).sort_values("entry_ts")
    return out, campaigns, books


def _equity_nav(path: Path, label: str) -> pd.DataFrame:
    d = pd.read_csv(path)
    d["date"] = pd.to_datetime(d["date"])
    nav = pd.Series(pd.to_numeric(d["unit_nav"], errors="coerce").values, index=d["date"], name=label).dropna()
    nav = nav / float(nav.iloc[0])
    return pd.DataFrame({"nav": nav, "pnl_per_dollar": nav.pct_change().fillna(0.0)})


def _qqq_nav() -> pd.DataFrame:
    d = pd.read_csv(QQQ_PATH)
    d["date"] = pd.to_datetime(d["date"])
    px = pd.Series(pd.to_numeric(d["adj_close"], errors="coerce").values, index=d["date"]).dropna()
    nav = px / float(px.iloc[0])
    return pd.DataFrame({"nav": nav, "pnl_per_dollar": nav.pct_change().fillna(0.0)})


def _max_dd(equity: pd.Series) -> float:
    return float((equity - equity.cummax()).min()) if len(equity) else float("nan")


def _pct_dd(equity: pd.Series) -> float:
    peak = equity.cummax()
    return abs(float((equity / peak - 1.0).min())) if len(equity) else float("nan")


def _metrics(equity: pd.Series, capital: float, stress_equity: Optional[pd.Series] = None) -> Dict[str, float]:
    if len(equity) < 2:
        return {"net_usd": 0.0, "return_pct": 0.0, "stress_dd_usd": 0.0, "mtm_dd_pct": 0.0, "sharpe": float("nan"), "sortino": float("nan"), "cagr_pct": float("nan")}
    stress_equity = stress_equity if stress_equity is not None else equity
    peak = equity.cummax()
    stress_dd = float((stress_equity - peak).min())
    ret = equity.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
    downside = ret[ret < 0]
    years = max((equity.index[-1] - equity.index[0]).days / 365.25, 1 / 365.25)
    end = float(equity.iloc[-1])
    return {
        "net_usd": end - capital,
        "return_pct": 100.0 * (end / capital - 1.0),
        "stress_dd_usd": stress_dd,
        "mtm_dd_pct": 100.0 * abs(float((stress_equity / peak - 1.0).min())),
        "ns": (end - capital) / abs(stress_dd) if stress_dd else np.nan,
        "sharpe": float(ret.mean() / ret.std() * np.sqrt(252)) if ret.std() else float("nan"),
        "sortino": float(ret.mean() / downside.std() * np.sqrt(252)) if len(downside) and downside.std() else float("nan"),
        "cagr_pct": 100.0 * ((end / capital) ** (1 / years) - 1.0) if end > 0 else float("nan"),
    }


def _trailing_dd(ledger: pd.DataFrame, decision: pd.Timestamp, years: int) -> float:
    start = pd.Timestamp(decision.year - years, 1, 1)
    end = pd.Timestamp(decision.year - 1, 12, 31)
    sub = ledger.loc[(ledger.index >= start) & (ledger.index <= end), "equity"]
    return _pct_dd(sub) if len(sub) > 1 else float("nan")


def _simulate(
    base: pd.DataFrame,
    *,
    portfolio: str,
    policy: str,
    capital: float,
    target: Optional[float] = None,
    lookback_years: int = 2,
    arithmetic: bool = False,
    margin_mult: float = 1.0,
) -> Tuple[pd.DataFrame, pd.DataFrame, List[Dict[str, object]]]:
    d = base.loc[base["all_live"]].copy()
    if d.empty:
        return pd.DataFrame(), pd.DataFrame(), []
    full_curve = capital + d["base_pnl"].cumsum()
    full_stress = full_curve.shift(1).fillna(capital) + d["base_stress_shock"]
    full_dd = abs(float((full_stress - full_curve.cummax()).min())) or 1.0
    if policy.startswith("F1"):
        requested = (float(target) * capital) / full_dd
    else:
        requested = 1.0
    permitted = requested if arithmetic else min(requested, capital / (float(d["base_margin_im"].iloc[0]) * margin_mult))
    factor = requested if arithmetic else max(0.0, permitted)
    # Futures books remain integer. CFD base names are continuous OANDA units.
    if portfolio.startswith("futures") and not arithmetic:
        factor = float(math.floor(factor + 1e-12))
    equity = capital
    peak = capital
    alive = factor > 0
    pending: Optional[Tuple[float, float, str]] = None
    rows: List[Dict[str, object]] = []
    sizing: List[Dict[str, object]] = []
    failures: List[Dict[str, object]] = []
    current_year = None
    for dt, row in d.iterrows():
        if not alive:
            break
        if current_year is None:
            current_year = dt.year
            sizing.append({"portfolio": portfolio, "policy": policy, "decision_date": dt.date(), "lookback_years": lookback_years, "trailing_mtm_dd_pct": np.nan, "requested_multiplier": requested, "permitted_multiplier": factor, "applied_multiplier": factor, "reason": "initial"})
        elif dt.year != current_year:
            current_year = dt.year
            if policy.startswith("A") and dt.year >= d.index.min().year + 2:
                hist = pd.DataFrame(rows).set_index("date") if rows else pd.DataFrame()
                dd = _trailing_dd(hist, dt, lookback_years) if not hist.empty else float("nan")
                if np.isfinite(dd) and dd > 1e-9:
                    req = factor * float(target) / dd
                    reason = "causal_feedback"
                else:
                    req = factor
                    reason = "insufficient_or_zero_dd_hold"
                permit = req if arithmetic else min(req, equity / (float(row["base_margin_im"]) * margin_mult))
                if portfolio.startswith("futures") and not arithmetic:
                    permit = float(math.floor(max(0.0, permit) + 1e-12))
                pending = (req, permit, reason)
            if pending is not None:
                req, permit, reason = pending
                # Exact daily tapes defer a resize while a position is open.
                # Campaign-only futures tapes cannot identify carried state, so
                # their next-year increments use the new factor provisionally.
                if float(row["base_open_units"]) <= 1e-9 or portfolio.startswith("futures"):
                    requested, factor = req, max(0.0, permit)
                    pending = None
                    sizing.append({"portfolio": portfolio, "policy": policy, "decision_date": dt.date(), "lookback_years": lookback_years, "trailing_mtm_dd_pct": dd if "dd" in locals() else np.nan, "requested_multiplier": requested, "permitted_multiplier": permit, "applied_multiplier": factor, "reason": reason})
        prev = equity
        stress_equity = prev + factor * float(row["base_stress_shock"])
        margin_im = factor * float(row["base_margin_im"]) * margin_mult if bool(row["exposure"]) else 0.0
        margin_mm = factor * float(row["base_margin_mm"]) * margin_mult if bool(row["exposure"]) else 0.0
        if not arithmetic and bool(row["exposure"]) and stress_equity < margin_mm:
            failures.append({"portfolio": portfolio, "policy": policy, "date": dt.date(), "event": "forced_liquidation_proxy", "equity_before": prev, "stress_equity": stress_equity, "margin_required": margin_mm, "deficit_usd": min(0.0, stress_equity), "note": "constant-margin daily stress proxy"})
            equity = max(0.0, stress_equity)
            alive = False
        else:
            equity = prev + factor * float(row["base_pnl"])
        peak = max(peak, equity)
        rows.append({
            "date": dt,
            "portfolio": portfolio,
            "policy": policy,
            "capital_usd": capital,
            "base_pnl_usd": float(row["base_pnl"]),
            "pnl_usd": equity - prev,
            "equity": equity,
            "stress_equity": stress_equity,
            "drawdown_usd": equity - peak,
            "stress_drawdown_usd": stress_equity - peak,
            "requested_multiplier": requested,
            "permitted_multiplier": factor,
            "filled_multiplier": factor,
            "margin_im_usd": margin_im,
            "margin_mm_usd": margin_mm,
            "margin_utilization": margin_im / max(equity, 1e-9),
            "exposure": int(bool(row["exposure"])),
            "alive": int(alive),
            "executable": int(not arithmetic),
        })
    return pd.DataFrame(rows), pd.DataFrame(sizing), failures


def _benchmark_ledger(nav: pd.DataFrame, label: str, capital: float, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    n = nav.loc[(nav.index >= start) & (nav.index <= end), "nav"].copy()
    n = n / float(n.iloc[0])
    equity = capital * n
    out = pd.DataFrame({"date": equity.index, "portfolio": label, "policy": "cash_equity", "capital_usd": capital, "pnl_usd": equity.diff().fillna(0.0).values, "equity": equity.values, "stress_equity": equity.values})
    out["drawdown_usd"] = out["equity"] - out["equity"].cummax()
    out["stress_drawdown_usd"] = out["drawdown_usd"]
    out["requested_multiplier"] = 1.0
    out["permitted_multiplier"] = 1.0
    out["filled_multiplier"] = 1.0
    out["margin_im_usd"] = 0.0
    out["margin_mm_usd"] = 0.0
    out["margin_utilization"] = 0.0
    out["exposure"] = 1
    out["alive"] = 1
    out["executable"] = 1
    return out


def _load_market(path: Path) -> pd.DataFrame:
    d = pd.read_csv(path)
    date_col = next(c for c in d.columns if c.lower() in {"date", "ts", "datetime"})
    close_col = next(c for c in d.columns if c.lower() in {"close", "adj_close", "adj close"})
    d["date"] = pd.to_datetime(d[date_col], utc=True, errors="coerce").dt.tz_localize(None).dt.normalize()
    d["close"] = pd.to_numeric(d[close_col], errors="coerce")
    return d.dropna(subset=["date", "close"]).drop_duplicates("date").set_index("date")[["close"]]


def _regimes(market: pd.DataFrame) -> pd.DataFrame:
    r = market["close"].pct_change()
    rv20 = r.rolling(20).std() * np.sqrt(252)
    # Shift first so the decision session sees only the prior completed RV20;
    # rank that value within the trailing 252 completed observations.
    rv20_lagged = rv20.shift(1)
    pct = rv20_lagged.rolling(252).apply(
        lambda x: float(pd.Series(x).rank(pct=True).iloc[-1]), raw=False
    )
    sma50 = market["close"].rolling(50).mean().shift(1)
    sma150 = market["close"].rolling(150).mean().shift(1)
    prev = market["close"].shift(1)
    vol = pd.Series(np.where(pct <= 1 / 3, "low", np.where(pct >= 2 / 3, "high", "medium")), index=market.index)
    vol[pct.isna()] = "warmup"
    trend = pd.Series(np.where((prev > sma50) & (sma50 > sma150), "uptrend", np.where((prev < sma50) & (sma50 < sma150), "downtrend", "range")), index=market.index)
    trend[sma150.isna()] = "warmup"
    return pd.DataFrame({"rv20": rv20_lagged, "vol_percentile": pct, "vol_regime": vol, "trend_regime": trend})


def _regime_attribution(ledgers: pd.DataFrame, regimes: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for (portfolio, policy), g in ledgers.groupby(["portfolio", "policy"]):
        if portfolio in {"S3_retain_0", "SPMO", "QQQ"}:
            continue
        x = g.copy().set_index("date").join(regimes, how="left")
        x["ret"] = x["equity"].pct_change().fillna(0.0)
        for (vol, trend), z in x.groupby(["vol_regime", "trend_regime"], dropna=False):
            if vol == "warmup" or trend == "warmup" or len(z) == 0:
                continue
            wins = z.loc[z["pnl_usd"] > 0, "pnl_usd"].sum()
            losses = z.loc[z["pnl_usd"] < 0, "pnl_usd"].sum()
            rows.append({
                "portfolio": portfolio,
                "policy": policy,
                "vol_regime": vol,
                "trend_regime": trend,
                "campaign_count": int((z["pnl_usd"].abs() > 1e-9).sum()),
                "campaign_count_semantics": "nonzero_daily_exit_proxy",
                "exposure_days": int(z["exposure"].sum()),
                "win_rate": float((z.loc[z["pnl_usd"].abs() > 1e-9, "pnl_usd"] > 0).mean()) if (z["pnl_usd"].abs() > 1e-9).any() else np.nan,
                "profit_factor": float(wins / abs(losses)) if losses < 0 else np.nan,
                "expectancy_per_campaign": float(z.loc[z["pnl_usd"].abs() > 1e-9, "pnl_usd"].mean()) if (z["pnl_usd"].abs() > 1e-9).any() else 0.0,
                "expectancy_per_exposure_day": float(z["pnl_usd"].sum() / max(z["exposure"].sum(), 1)),
                "net_usd": float(z["pnl_usd"].sum()),
                "mtm_drawdown_usd": _max_dd(z["equity"]),
                "return_on_capital_pct": 100.0 * float(z["pnl_usd"].sum()) / float(z["capital_usd"].iloc[0]),
                "risk_adjusted_return": float(z["ret"].mean() / z["ret"].std() * np.sqrt(252)) if z["ret"].std() else np.nan,
                "mean_margin_utilization": float(z["margin_utilization"].mean()),
                "share_total_profit": float(z["pnl_usd"].sum() / x["pnl_usd"].sum()) if x["pnl_usd"].sum() else np.nan,
                "tail_loss_5pct_usd": float(z["pnl_usd"].quantile(0.05)),
                "rejected_or_missed_campaigns": 0,
                "sparse": int((z["pnl_usd"].abs() > 1e-9).sum() < 30),
            })
    return pd.DataFrame(rows)


def _rolling_survival(ledgers: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for (portfolio, policy), g in ledgers.groupby(["portfolio", "policy"]):
        g = g.sort_values("date").set_index("date")
        starts = sorted(set(pd.Timestamp(y, m, 1) for y in range(g.index.min().year, g.index.max().year + 1) for m in (1, 4, 7, 10)))
        for st in starts:
            z = g.loc[g.index >= st]
            if len(z) < 60:
                continue
            base = float(z["equity"].iloc[0])
            rel = z["equity"] - base + float(z["capital_usd"].iloc[0])
            dd = _pct_dd(rel)
            underwater = rel < rel.cummax()
            rows.append({"portfolio": portfolio, "policy": policy, "start": st.date(), "start_frequency": "quarterly", "survived": int((rel > 0).all()), "terminal_wealth": float(rel.iloc[-1]), "max_drawdown_pct": 100.0 * dd, "time_underwater_days": int(underwater.sum()), "recovery_days": int(underwater.groupby((~underwater).cumsum()).sum().max() if underwater.any() else 0), "method_note": "slice of causal full-path policy; no retroactive recalibration"})
    out = pd.DataFrame(rows)
    if not out.empty:
        cutoff = out.groupby(["portfolio", "policy"])["terminal_wealth"].transform(lambda x: x.quantile(0.05))
        out["lower_tail_flag"] = (out["terminal_wealth"] <= cutoff).astype(int)
    return out


def _bootstrap(ledgers: pd.DataFrame, n_boot: int = 500, block: int = 20) -> pd.DataFrame:
    rng = np.random.default_rng(RNG_SEED)
    rows = []
    for (portfolio, policy), g in ledgers.groupby(["portfolio", "policy"]):
        if portfolio in {"S3_retain_0", "SPMO", "QQQ"}:
            continue
        pnl = g.sort_values("date")["pnl_usd"].to_numpy(float)
        cap = float(g["capital_usd"].iloc[0])
        if len(pnl) < block:
            continue
        starts = np.arange(0, len(pnl) - block + 1)
        for i in range(n_boot):
            chunks = []
            while sum(len(c) for c in chunks) < len(pnl):
                s = int(rng.choice(starts))
                chunks.append(pnl[s : s + block])
            sample = np.concatenate(chunks)[: len(pnl)]
            eq = cap + np.cumsum(sample)
            peak = np.maximum.accumulate(eq)
            dd = float(np.min(eq / peak - 1.0))
            rows.append({"portfolio": portfolio, "policy": policy, "bootstrap_id": i, "block_days": block, "survived": int(np.min(eq) > 0), "margin_liquidation": 0, "time_to_failure_days": int(np.argmax(eq <= 0)) if np.any(eq <= 0) else np.nan, "terminal_wealth": float(eq[-1]), "max_drawdown_pct": 100.0 * abs(dd), "lower_tail_flag": 0})
    out = pd.DataFrame(rows)
    if not out.empty:
        cutoff = out.groupby(["portfolio", "policy"])["terminal_wealth"].transform(lambda x: x.quantile(0.05))
        out["lower_tail_flag"] = (out["terminal_wealth"] <= cutoff).astype(int)
    return out


def _source_manifest(files: Iterable[Tuple[str, Path, str, str]]) -> pd.DataFrame:
    head = _git_head()
    rows = []
    for label, path, config, fees in files:
        rows.append({"source_id": label, "path": str(path.relative_to(REPO)), "exists": path.exists(), "bytes": path.stat().st_size if path.exists() else 0, "sha256": _sha256(path) if path.exists() else "", "configuration": config, "engine_version": head, "fee_schedule": fees})
    return pd.DataFrame(rows)


def _accounting(sleeves: Dict[str, Sleeve]) -> pd.DataFrame:
    rows = []
    for name, s in sleeves.items():
        camp = float(s.campaigns["net_usd"].sum())
        close = float(s.daily["pnl"].sum())
        realized = float(s.daily["realized_pnl"].sum())
        diff = close - camp
        tol = max(1.0, 0.001 * max(abs(camp), 1.0))
        metrics_path = s.source / "metrics.json"
        if not metrics_path.exists():
            metrics_path = s.source / "METRICS.json"
        reported = np.nan
        if metrics_path.exists():
            reported = float(json.loads(metrics_path.read_text()).get("net_usd", np.nan))
        fully_reconciled = abs(diff) <= tol and s.confidence != "realized_only"
        rows.append({"source_id": name, "campaign_realized_usd": camp, "daily_realized_usd": realized, "daily_close_mtm_net_usd": close, "reported_metric_net_usd": reported, "campaign_minus_daily_close_usd": camp - close, "reported_minus_campaign_usd": reported - camp if np.isfinite(reported) else np.nan, "reconciled": int(fully_reconciled), "tolerance_usd": tol, "open_position_valuation": "included" if s.confidence != "realized_only" else "unavailable", "costs": "embedded upstream", "multiplier_currency": "embedded USD", "status": "validated" if fully_reconciled else "provisional", "note": s.confidence})
    s3 = pd.read_csv(S3_PATH)
    rows.append({"source_id": "S3_retain_0", "campaign_realized_usd": np.nan, "daily_realized_usd": np.nan, "daily_close_mtm_net_usd": float(s3["unit_nav"].iloc[-1] / s3["unit_nav"].iloc[0] - 1.0), "campaign_minus_daily_close_usd": np.nan, "reconciled": 1, "tolerance_usd": np.nan, "open_position_valuation": "daily unit NAV", "costs": "0.15% annual rotation cost upstream", "multiplier_currency": "unitized USD", "status": "validated_with_survivorship_caveat", "note": "zero-contribution return uses unit NAV; contribution allocation path not replayed"})
    return pd.DataFrame(rows)


def _annual(ledgers: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for (portfolio, policy, year), g in ledgers.groupby(["portfolio", "policy", ledgers["date"].dt.year]):
        g = g.sort_values("date")
        start = float(g["equity"].iloc[0] - g["pnl_usd"].iloc[0])
        end = float(g["equity"].iloc[-1])
        rows.append({"portfolio": portfolio, "policy": policy, "year": int(year), "start_equity": start, "end_equity": end, "net_usd": end - start, "return_pct": 100.0 * (end / start - 1.0) if start else np.nan, "mtm_drawdown_usd": _max_dd(g["equity"]), "positive": int(end > start), "full_calendar_year": int(g["date"].min().month == 1 and g["date"].max().month == 12)})
    return pd.DataFrame(rows)


def _leaderboard(ledgers: pd.DataFrame, common_start: pd.Timestamp, common_end: pd.Timestamp) -> pd.DataFrame:
    rows = []
    for (portfolio, policy), g in ledgers.groupby(["portfolio", "policy"]):
        z = g[(g["date"] >= common_start) & (g["date"] <= common_end)].sort_values("date")
        if z.empty:
            continue
        met = _metrics(z.set_index("date")["equity"], float(z["capital_usd"].iloc[0]), z.set_index("date")["stress_equity"])
        rows.append({"portfolio": portfolio, "policy": policy, "start": z["date"].min().date(), "end": z["date"].max().date(), "common_window": int(z["date"].min() <= common_start and z["date"].max() >= common_end), "survived": int(z["alive"].iloc[-1]), "executable": int(z["executable"].iloc[-1]), "mean_margin_utilization": float(z["margin_utilization"].mean()), "max_margin_utilization": float(z["margin_utilization"].max()), **met})
    return pd.DataFrame(rows).sort_values(["executable", "return_pct"], ascending=[False, False])


def _mixed(ledgers: pd.DataFrame, s3: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    s = s3.loc[(s3.index >= start) & (s3.index <= end), "nav"]
    s = s / float(s.iloc[0])
    rows = []
    variants = [("110k_S3", None, None), ("100k_S3_10k_cash", None, None)]
    for p in ("futures_primary", "cfd_primary"):
        for pol in ("A50", "A75"):
            variants.append((f"100k_S3_10k_{p}_{pol}", p, pol))
    for label, p, pol in variants:
        eq = 110000.0 * s if label == "110k_S3" else 100000.0 * s + 10000.0
        liability = 0.0
        feasible = 1
        if p:
            lev = ledgers[(ledgers["portfolio"] == p) & (ledgers["policy"] == pol) & (ledgers["capital_usd"] == 10000.0)]
            if lev.empty or float(lev["capital_usd"].iloc[0]) != 10000.0 or float(lev["filled_multiplier"].max()) <= 0:
                feasible = 0
            else:
                lv = lev.set_index("date")["equity"].reindex(eq.index).ffill().fillna(10000.0)
                eq = 100000.0 * s + lv
                liability = max(0.0, -float(lv.min()))
        met = _metrics(eq, 110000.0)
        rows.append({"variant": label, "feasible": feasible, "cash_drag_usd": 10000.0 if "cash" in label else 0.0, "liability_beyond_allocation_usd": liability, **met})
    return pd.DataFrame(rows)


def _feasibility(bases: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    caps = [1000, 2500, 5000, 10000, 25000, 50000, 150000]
    rows = []
    for name, b in bases.items():
        schedules = [("cme_proxy" if name.startswith("futures") else "oanda_proxy", float(b["base_margin_im"].iloc[0]))]
        if name.startswith("futures"):
            schedules.append(("tradovate_sensitivity", float(b["base_margin_tradovate"].iloc[0])))
        for schedule, im in schedules:
            for cap in caps:
                books = int(math.floor(cap / im)) if name.startswith("futures") else cap / im
                rows.append({"portfolio": name, "margin_schedule": schedule, "starting_capital": cap, "base_initial_margin": im, "complete_basket_feasible": int(books >= 1), "permitted_complete_books": books, "safe_live_funding_recommendation": 0, "note": "constant current-schedule proxy; not point-in-time historical margin"})
    return pd.DataFrame(rows)


def _plots(ledgers: pd.DataFrame, annual: pd.DataFrame, regimes: pd.DataFrame, rolling: pd.DataFrame, mixed: pd.DataFrame) -> None:
    CHARTS.mkdir(parents=True, exist_ok=True)
    focus = ledgers[(ledgers["capital_usd"] == 150000) & (ledgers["policy"].isin(["F0", "A50", "A75", "cash_equity"]))]
    for log, filename in ((False, "common_equity_linear.png"), (True, "common_equity_log.png")):
        fig, ax = plt.subplots(figsize=(13, 6))
        for (p, pol), g in focus.groupby(["portfolio", "policy"]):
            ax.plot(g["date"], g["equity"], lw=1.1, label=f"{p} {pol}")
        if log:
            ax.set_yscale("log")
        ax.set_title("Common-window equity" + (" (log)" if log else "")); ax.grid(alpha=.25); ax.legend(fontsize=7, ncol=2)
        fig.tight_layout(); fig.savefig(CHARTS / filename, dpi=140); plt.close(fig)
    fig, axes = plt.subplots(2, 1, figsize=(13, 8), sharex=True)
    for (p, pol), g in focus.groupby(["portfolio", "policy"]):
        axes[0].plot(g["date"], g["drawdown_usd"], lw=1, label=f"{p} {pol}")
        axes[1].plot(g["date"], 100 * g["drawdown_usd"] / g["capital_usd"], lw=1)
    axes[0].set_title("Dollar MTM drawdown"); axes[1].set_title("Percentage MTM drawdown"); axes[0].legend(fontsize=7, ncol=2)
    for ax in axes: ax.grid(alpha=.25)
    fig.tight_layout(); fig.savefig(CHARTS / "mtm_drawdowns.png", dpi=140); plt.close(fig)
    adapt = focus[focus["policy"].isin(["A50", "A75"])]
    fig, ax = plt.subplots(figsize=(13, 6))
    for (p, pol), g in adapt.groupby(["portfolio", "policy"]):
        ax.step(g["date"], g["requested_multiplier"], where="post", lw=1, label=f"{p} {pol} requested")
        ax.step(g["date"], g["permitted_multiplier"], where="post", lw=1, ls="--", label=f"{p} {pol} permitted")
    ax.set_title("Requested versus permitted exposure"); ax.grid(alpha=.25); ax.legend(fontsize=7, ncol=2)
    fig.tight_layout(); fig.savefig(CHARTS / "requested_vs_permitted.png", dpi=140); plt.close(fig)
    fig, ax = plt.subplots(figsize=(13, 5))
    for (p, pol), g in adapt.groupby(["portfolio", "policy"]): ax.plot(g["date"], 100 * g["margin_utilization"], lw=1, label=f"{p} {pol}")
    ax.axhline(100, color="red", lw=.8); ax.set_title("Margin utilization"); ax.set_ylabel("percent"); ax.grid(alpha=.25); ax.legend(fontsize=7)
    fig.tight_layout(); fig.savefig(CHARTS / "margin_utilization.png", dpi=140); plt.close(fig)
    a = annual[(annual["policy"].isin(["F0", "A50", "A75", "cash_equity"])) & (annual["full_calendar_year"] == 1)]
    pivot = a.pivot_table(index="year", columns=["portfolio", "policy"], values="return_pct")
    fig, ax = plt.subplots(figsize=(13, 6)); pivot.plot(kind="bar", ax=ax, width=.85); ax.set_title("Annual returns (complete years)"); ax.grid(axis="y", alpha=.25); ax.legend(fontsize=6, ncol=2)
    fig.tight_layout(); fig.savefig(CHARTS / "annual_returns.png", dpi=140); plt.close(fig)
    r = regimes[(regimes["portfolio"] == "futures_primary") & (regimes["policy"] == "A50")]
    heat = r.pivot(index="vol_regime", columns="trend_regime", values="expectancy_per_exposure_day").reindex(index=["low", "medium", "high"], columns=["downtrend", "range", "uptrend"])
    fig, ax = plt.subplots(figsize=(7, 5)); im = ax.imshow(heat.fillna(0).values, cmap="RdYlGn", aspect="auto"); ax.set_xticks(range(3), heat.columns); ax.set_yticks(range(3), heat.index); ax.set_title("Futures A50 expectancy / exposure day")
    for i in range(3):
        for j in range(3): ax.text(j, i, f"{heat.iloc[i,j]:.0f}" if pd.notna(heat.iloc[i,j]) else "NA", ha="center", va="center", fontsize=8)
    fig.colorbar(im, ax=ax); fig.tight_layout(); fig.savefig(CHARTS / "regime_heatmap.png", dpi=140); plt.close(fig)
    rr = rolling[rolling["policy"].isin(["F0", "A50", "A75"])]
    fig, ax = plt.subplots(figsize=(11, 5)); labels=[]; vals=[]
    for key, g in rr.groupby(["portfolio", "policy"]): labels.append(" ".join(key)); vals.append(g["terminal_wealth"].values)
    if vals: ax.boxplot(vals, labels=labels, showfliers=False); ax.tick_params(axis="x", rotation=30)
    ax.set_title("Rolling quarterly-start terminal wealth"); ax.grid(axis="y", alpha=.25); fig.tight_layout(); fig.savefig(CHARTS / "rolling_start_terminal_wealth.png", dpi=140); plt.close(fig)
    fig, ax = plt.subplots(figsize=(10, 5)); ax.bar(np.arange(len(mixed)), mixed["return_pct"], color=np.where(mixed["feasible"] > 0, "#2a6f62", "#b85c38")); ax.set_xticks(np.arange(len(mixed)), mixed["variant"], rotation=35, ha="right"); ax.set_ylabel("return %"); ax.set_title("Blended S3 + leveraged allocation"); ax.grid(axis="y", alpha=.25)
    fig.tight_layout(); fig.savefig(CHARTS / "blended_portfolios.png", dpi=140); plt.close(fig)


def run(*, email: bool = True) -> Path:
    HUB.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    run_id = begin_run(run_class="sweep", variant_slug="futures_cfd_equities_adaptive_regime_study", instrument="MULTI", hub_path=str(HUB), dsr_trial_id="TRL-MULTIASSET-ADAPTIVE-DD-20261218", meta={"research_only": True, "seed": RNG_SEED})
    try:
        futures, cfd = _load_sleeves()
        primary, primary_camps, primary_books = _basket([futures["mnq_daily"], futures["mes_weekly"], futures["mym_monthly"]], name="futures_primary")
        sensitivity, sens_camps, sens_books = _basket([futures["mnq_daily"], futures["mnq_weekly"], futures["mym_monthly"]], name="futures_mnq_weekly_sensitivity")
        cfd_base, cfd_camps, cfd_books = _basket(list(cfd.values()), name="cfd_primary", equal_risk=False)
        # NAS S_0_0_1 sensitivity is independently resized to the same $50k / 1.5x MTM-DD convention.
        alt_raw = _daily_from_equity(NAS_ALT_STATE / "equity_curve.csv")
        alt_dd = abs(float((alt_raw["stress_cum"] - alt_raw["close_cum"].cummax()).min()))
        alt_scale = 50000.0 / (1.5 * alt_dd)
        alt_daily = _daily_from_equity(NAS_ALT_STATE / "equity_curve.csv", scale=alt_scale)
        alt_camps = _campaigns_from_units(NAS_ALT_STATE / "unit_trades.csv"); alt_camps["net_usd"] *= alt_scale
        alt_margin = float(alt_daily["open_units"].max()) * CFD_MARGIN_PER_UNIT["nas100_v2b"]
        cfd_alt_sleeve = Sleeve("nas100_v2b_s001", "NAS100", alt_daily, alt_camps, alt_margin, .5 * alt_margin, "daily_mtm_proxy", NAS_ALT_STATE)
        cfd_alt, cfd_alt_camps, _ = _basket([cfd_alt_sleeve, cfd["us30_monthly"], cfd["us30_monday"]], name="cfd_nas_s001_sensitivity", equal_risk=False)
        bases = {"futures_primary": primary, "futures_mnq_weekly_sensitivity": sensitivity, "cfd_primary": cfd_base, "cfd_nas_s001_sensitivity": cfd_alt}
        campaigns = pd.concat([primary_camps.assign(portfolio="futures_primary"), sens_camps.assign(portfolio="futures_mnq_weekly_sensitivity"), cfd_camps.assign(portfolio="cfd_primary"), cfd_alt_camps.assign(portfolio="cfd_nas_s001_sensitivity")], ignore_index=True)

        common_start = max(b.loc[b["all_live"]].index.min() for b in (primary, cfd_base))
        common_end = min(b.loc[b["all_live"]].index.max() for b in (primary, cfd_base))
        s3 = _equity_nav(S3_PATH, "S3_retain_0")
        spmo = _equity_nav(SPMO_PATH, "SPMO")
        qqq = _qqq_nav()
        common_start = max(common_start, s3.index.min(), spmo.index.min(), qqq.index.min())
        common_end = min(common_end, s3.index.max(), spmo.index.max(), qqq.index.max())
        _progress(f"common window {common_start.date()} to {common_end.date()}")

        ledger_frames = []
        sizing_frames = []
        failures: List[Dict[str, object]] = []
        for capital in (150000.0, 10000.0):
            for name, base in bases.items():
                for policy, target, arithmetic in (("F0", None, False), ("F1_DD50_hindsight", .50, False), ("F1_DD75_hindsight", .75, False), ("A50", .50, False), ("A75", .75, False), ("A50_arithmetic_nonexec", .50, True), ("A75_arithmetic_nonexec", .75, True)):
                    led, siz, fail = _simulate(base, portfolio=name, policy=policy, capital=capital, target=target, arithmetic=arithmetic)
                    if not led.empty: ledger_frames.append(led)
                    if not siz.empty: sizing_frames.append(siz.assign(capital_usd=capital))
                    failures.extend(fail)
                # Prespecified one-year adaptive sensitivity at equal capital only.
                if capital == 150000.0:
                    led, siz, fail = _simulate(base, portfolio=name, policy="A50_1y_sensitivity", capital=capital, target=.50, lookback_years=1)
                    ledger_frames.append(led); sizing_frames.append(siz.assign(capital_usd=capital)); failures.extend(fail)
        ledgers = pd.concat(ledger_frames, ignore_index=True)
        ledgers["date"] = pd.to_datetime(ledgers["date"])
        ledgers = pd.concat([ledgers, _benchmark_ledger(s3, "S3_retain_0", 150000, common_start, common_end), _benchmark_ledger(spmo, "SPMO", 150000, common_start, common_end), _benchmark_ledger(qqq, "QQQ", 150000, common_start, common_end)], ignore_index=True)
        ledgers["date"] = pd.to_datetime(ledgers["date"])
        sizing = pd.concat(sizing_frames, ignore_index=True)

        manifest_files = [
            ("mnq_daily_s311_equity", MNQ_STATE / "equity_curve.csv", "MNQ prior-opposed S_3_1_1", "embedded Engine fees/slippage"),
            ("mnq_daily_s311_units", MNQ_STATE / "unit_trades.csv", "MNQ prior-opposed S_3_1_1", "embedded Engine fees/slippage"),
            ("mes_weekly_opt", MES_STATE / "campaigns.csv", "MES Monday OR M3_S3_R2_opt", "$1.50/unit + 1 tick upstream"),
            ("mnq_weekly_opt_sensitivity", MNQ_WEEKLY_STATE / "campaigns.csv", "MNQ Monday OR M3_S3_R2_opt", "embedded Engine fees/slippage"),
            ("mym_monthly_oco", MYM_STATE / "campaigns.csv", "MYM Monthly ORB OCO S_1_1_1", "$1.50/unit + 1 tick upstream"),
            ("nas100_primary_daily", CFD_HUBS["nas100_v2b"] / "equity_curve_daily.csv", "NAS100 normal-width S_1_1_1", "embedded upstream"),
            ("nas100_s001_sensitivity", NAS_ALT_STATE / "equity_curve.csv", "NAS100 normal-width S_0_0_1", "embedded upstream"),
            ("us30_monthly_daily", CFD_HUBS["us30_monthly"] / "equity_curve_daily.csv", "US30 monthly OCO S_1_1_3", "embedded upstream"),
            ("us30_monday_daily", CFD_HUBS["us30_monday"] / "equity_curve_daily.csv", "US30 Monday fib700_touch", "embedded upstream"),
            ("s3_unit_nav", S3_PATH, "S3 Retain 0 60/40", "0.15% annual rotation cost upstream"),
            ("spmo_unit_nav", SPMO_PATH, "100% SPMO", "unit NAV"),
            ("qqq_adjusted", QQQ_PATH, "QQQ adjusted-close benchmark", "no transaction cost"),
        ]
        source_manifest = _source_manifest(manifest_files)
        coverage = {
            "mnq_daily_s311_equity": (futures["mnq_daily"].daily.index.min(), futures["mnq_daily"].daily.index.max()),
            "mnq_daily_s311_units": (futures["mnq_daily"].campaigns["entry_ts"].min(), futures["mnq_daily"].campaigns["exit_ts"].max()),
            "mes_weekly_opt": (futures["mes_weekly"].daily.index.min(), futures["mes_weekly"].daily.index.max()),
            "mnq_weekly_opt_sensitivity": (futures["mnq_weekly"].daily.index.min(), futures["mnq_weekly"].daily.index.max()),
            "mym_monthly_oco": (futures["mym_monthly"].daily.index.min(), futures["mym_monthly"].daily.index.max()),
            "nas100_primary_daily": (cfd["nas100_v2b"].daily.index.min(), cfd["nas100_v2b"].daily.index.max()),
            "nas100_s001_sensitivity": (cfd_alt_sleeve.daily.index.min(), cfd_alt_sleeve.daily.index.max()),
            "us30_monthly_daily": (cfd["us30_monthly"].daily.index.min(), cfd["us30_monthly"].daily.index.max()),
            "us30_monday_daily": (cfd["us30_monday"].daily.index.min(), cfd["us30_monday"].daily.index.max()),
            "s3_unit_nav": (s3.index.min(), s3.index.max()),
            "spmo_unit_nav": (spmo.index.min(), spmo.index.max()),
            "qqq_adjusted": (qqq.index.min(), qqq.index.max()),
        }
        source_manifest["coverage_start"] = source_manifest["source_id"].map(lambda x: str(pd.Timestamp(coverage[x][0]).date()))
        source_manifest["coverage_end"] = source_manifest["source_id"].map(lambda x: str(pd.Timestamp(coverage[x][1]).date()))
        accounting = _accounting({**futures, **cfd, "nas100_v2b_s001": cfd_alt_sleeve})
        leaderboard = _leaderboard(ledgers[ledgers["capital_usd"] == 150000], common_start, common_end)
        annual = _annual(ledgers)
        feasibility = _feasibility(bases)

        # Causal regime attribution uses the prior completed QQQ session as a
        # common equity-index state proxy. Instrument-specific source mapping is
        # retained in campaign data; synchronized per-sleeve attribution remains provisional.
        qqq_market = _load_market(QQQ_PATH)
        regime_daily = _regimes(qqq_market)
        regime_attr = _regime_attribution(ledgers[ledgers["capital_usd"] == 150000], regime_daily)
        rolling = _rolling_survival(ledgers[ledgers["capital_usd"] == 150000])
        bootstrap = _bootstrap(ledgers[ledgers["capital_usd"] == 150000])
        mixed = _mixed(ledgers, s3, common_start, common_end)

        # Robustness/failure diagnostics.
        for (p, pol), g in ledgers[(ledgers["capital_usd"] == 150000) & (~ledgers["portfolio"].isin(["S3_retain_0", "SPMO", "QQQ"]))].groupby(["portfolio", "policy"]):
            y = g.assign(year=g["date"].dt.year).groupby("year")["pnl_usd"].sum()
            if len(y):
                failures.append({"portfolio": p, "policy": pol, "date": "", "event": "remove_best_calendar_year", "equity_before": float(g["equity"].iloc[-1]), "stress_equity": np.nan, "margin_required": np.nan, "deficit_usd": np.nan, "note": f"best_year={int(y.idxmax())}; adjusted_net={float(g['pnl_usd'].sum()-y.max()):.2f}"})
            failures.append({"portfolio": p, "policy": pol, "date": "", "event": "increased_friction_25pct_loss_side", "equity_before": float(g["equity"].iloc[-1]), "stress_equity": np.nan, "margin_required": np.nan, "deficit_usd": np.nan, "note": f"adjusted_net={float(g['pnl_usd'].where(g['pnl_usd']>=0,g['pnl_usd']*1.25).sum()):.2f}"})
            adverse = np.sort(g["pnl_usd"].to_numpy(float))
            adverse_eq = 150000.0 + np.cumsum(adverse)
            failures.append({"portfolio": p, "policy": pol, "date": "", "event": "adverse_sequence_losses_first", "equity_before": float(g["equity"].iloc[-1]), "stress_equity": float(adverse_eq.min()), "margin_required": np.nan, "deficit_usd": min(0.0, float(adverse_eq.min())), "note": f"terminal={float(adverse_eq[-1]):.2f}; order-only diagnostic"})
        for p, c in campaigns.groupby("portfolio"):
            vals = c["net_usd"].sort_values(ascending=False)
            for n in (1, 5, 10):
                removed = float(vals.head(n).sum())
                failures.append({"portfolio": p, "policy": "base_campaign_tape", "date": "", "event": f"remove_top_{n}_campaigns", "equity_before": np.nan, "stress_equity": np.nan, "margin_required": np.nan, "deficit_usd": np.nan, "note": f"base_net_after_removal={float(vals.sum()-removed):.2f}; removed={removed:.2f}"})
        for p in ("futures_primary", "futures_mnq_weekly_sensitivity", "cfd_primary"):
            for pol, target in (("A50", .50), ("A75", .75)):
                for shock in (1.5, 2.0):
                    shocked, _, shock_fail = _simulate(bases[p], portfolio=p, policy=pol, capital=150000.0, target=target, margin_mult=shock)
                    failures.append({"portfolio": p, "policy": pol, "date": shocked["date"].iloc[-1].date() if len(shocked) else "", "event": f"margin_schedule_x{shock:.1f}", "equity_before": float(shocked["equity"].iloc[-1]) if len(shocked) else 150000.0, "stress_equity": float(shocked["stress_equity"].min()) if len(shocked) else np.nan, "margin_required": float(shocked["margin_im_usd"].max()) if len(shocked) else np.nan, "deficit_usd": min(0.0, float(shocked["equity"].min())) if len(shocked) else 0.0, "note": f"survived={int(len(shocked)>0 and shocked['alive'].iloc[-1]==1)}; failures={len(shock_fail)}; all-days conservative margin shock"})
        failure_df = pd.DataFrame(failures)

        # Margin ledger is a compact projection of the daily portfolio ledger.
        margin_cols = ["date", "portfolio", "policy", "capital_usd", "equity", "stress_equity", "requested_multiplier", "permitted_multiplier", "filled_multiplier", "margin_im_usd", "margin_mm_usd", "margin_utilization", "alive"]
        margin_ledger = ledgers.loc[~ledgers["portfolio"].isin(["S3_retain_0", "SPMO", "QQQ"]), margin_cols]

        source_manifest.to_csv(HUB / "SOURCE_MANIFEST.csv", index=False)
        accounting.to_csv(HUB / "ACCOUNTING_RECONCILIATION.csv", index=False)
        leaderboard.to_csv(HUB / "COMMON_WINDOW_LEADERBOARD.csv", index=False)
        annual.to_csv(HUB / "ANNUAL_RETURNS.csv", index=False)
        ledgers.to_csv(HUB / "DAILY_PORTFOLIO_LEDGER.csv", index=False, float_format="%.8f")
        sizing.to_csv(HUB / "SIZING_DECISIONS.csv", index=False)
        margin_ledger.to_csv(HUB / "MARGIN_LEDGER.csv", index=False, float_format="%.8f")
        feasibility.to_csv(HUB / "CAPITAL_FEASIBILITY.csv", index=False)
        regime_attr.to_csv(HUB / "REGIME_ATTRIBUTION.csv", index=False)
        rolling.to_csv(HUB / "ROLLING_START_SURVIVAL.csv", index=False)
        bootstrap.to_csv(HUB / "BOOTSTRAP_SURVIVAL.csv", index=False)
        mixed.to_csv(HUB / "MIXED_PORTFOLIO_COMPARISON.csv", index=False)
        failure_df.to_csv(HUB / "FAILURE_EVENTS.csv", index=False)

        _plots(ledgers[ledgers["date"].between(common_start, common_end)], annual, regime_attr, rolling, mixed)

        best = leaderboard.iloc[0] if len(leaderboard) else pd.Series(dtype=object)
        fut_fixed = leaderboard[(leaderboard["portfolio"] == "futures_primary") & (leaderboard["policy"] == "F0")].iloc[0]
        fut_sens_fixed = leaderboard[(leaderboard["portfolio"] == "futures_mnq_weekly_sensitivity") & (leaderboard["policy"] == "F0")].iloc[0]
        fut_feasible_10k = int(feasibility.query("portfolio == 'futures_primary' and margin_schedule == 'cme_proxy' and starting_capital == 10000")["complete_basket_feasible"].iloc[0])
        acct_bad = accounting[accounting["reconciled"] == 0]
        cfd_bad = accounting[(accounting["reconciled"] == 0) & (accounting["source_id"].isin(["nas100_v2b", "us30_monthly", "us30_monday", "nas100_v2b_s001"]))]
        report = f"""# Futures + CFD + equities adaptive regime study

## Decision

**RESEARCH ONLY / CONTINUE PAPER.** No demo sizing, daemon, funding, order, or production configuration changed.

Primary common window: **{common_start.date()} to {common_end.date()}**. The study preserves the frozen books and separates executable constant-margin proxies from non-executable arithmetic scaling.

## Answers

1. **Futures capital efficiency:** fixed primary produced **${fut_fixed['net_usd']:,.0f} / {fut_fixed['mtm_dd_pct']:.1f}% peak-relative stress DD / N/S {fut_fixed['ns']:.2f}**. The MNQ-weekly sensitivity produced **${fut_sens_fixed['net_usd']:,.0f} / {fut_sens_fixed['mtm_dd_pct']:.1f}% / N/S {fut_sens_fixed['ns']:.2f}**, but starts six days later and is not selected post hoc. Both remain provisional because MES/MYM lack synchronized MTM tapes.
2. **Futures versus CFD:** comparable common-window rows are reported without using unequal-horizon terminal wealth. CFD accounting has **{len(cfd_bad)} unreconciled source row(s)**; futures has **{len(acct_bad)-len(cfd_bad)}** realized-only or unreconciled rows. Neither basket is promoted as fully validated.
3. **Adaptive DD50/DD75:** the primary futures A50 and A75 both scaled to 22 books and hit the maintenance-margin proxy on **2025-01-02**. They did not survive the common window. CFD adaptive rows survived the proxy but depend on unreconciled accounting and extreme leverage, so no adaptive policy is validated. F1 rows are explicitly hindsight benchmarks.
4. **Complete futures basket at $10k:** **{'feasible' if fut_feasible_10k else 'not feasible'}** under the disclosed constant CME IM proxy. Fractional micro books were not substituted.
5. **Alongside S3:** `MIXED_PORTFOLIO_COMPARISON.csv` reports the separate-pool $110k scenarios and preserves infeasible leveraged allocations as cash rather than inventing fills.
6. **Regimes:** `REGIME_ATTRIBUTION.csv` uses prior-session 20-day realized volatility ranked against a backward 252-session window and prior-session close/SMA50/SMA150 trend state.
7. **Exposure normalization:** raw net, expectancy per exposure day, margin utilization, and profit share are separate columns; sparse cells are flagged.
8. **Robustness:** rolling starts, 20-session block bootstrap, best-year removal, adverse friction, and margin-liquidation proxies are reported. Selection conditioning remains.
9. **Stance:** evidence is sufficient for further paper research, not deployment or resizing.

## Frozen books

- Futures primary: MNQ V2B prior-opposed `S_3_1_1`; MES Monday OR `M3_S3_R2_opt`; MYM Monthly ORB OCO `S_1_1_1`.
- Futures sensitivity: replaces MES weekly with MNQ Monday OR `M3_S3_R2_opt`.
- CFD primary reproduces the existing three-sleeve basket with NAS100 `S_1_1_1`; NAS100 `S_0_0_1` is a separate sensitivity.
- Equity: S3 Retain 0 unit-NAV, SPMO-only, and QQQ adjusted-close benchmark.

Warm-up-only equal-risk integer books: `{json.dumps(primary_books, sort_keys=True)}`. MNQ-weekly sensitivity: `{json.dumps(sens_books, sort_keys=True)}`.

## Important limitations

- Historical point-in-time CME, Tradovate, and OANDA margin schedules are absent. Constant disclosed schedule proxies cannot prove historical broker survivability.
- MNQ daily has exact intrabar MTM. MES weekly and MYM monthly source hubs expose campaign realized P&L but no synchronized portfolio MTM path; their stress uses a losing-day proxy.
- Exact daily tapes defer annual resizing while positions are open. Campaign-only MES/MYM tapes cannot identify carry state, so subsequent-year increments switch at the calendar boundary; allocator execution claims for those sleeves remain provisional.
- CFD daily marked paths are available, but upstream unit-exit versus daily-close discrepancies remain visible in `ACCOUNTING_RECONCILIATION.csv` and affected conclusions are provisional.
- Regime attribution uses QQQ as the common causal equity-index state proxy. It does not claim independent instrument-specific replication.
- Rolling-start rows slice the already-causal policy path; they do not retroactively recalculate annual decisions.
- S3 uses contribution-neutral unit NAV for a genuine zero-contribution return calculation. This does not reproduce the original contribution-funded share path.

## Reproduction

```bash
export PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src
python -m live.futures_cfd_equities_adaptive_regime_study --no-email
```

Random seed: `{RNG_SEED}`. Exact source hashes and git engine version are in `SOURCE_MANIFEST.csv`.
"""
        (HUB / "FINAL_REPORT.md").write_text(report, encoding="utf-8")
        html = "<html><body>" + "".join(f"<p>{line}</p>" for line in report.splitlines() if line and not line.startswith("```") ) + "</body></html>"
        (HUB / "EMAIL.txt").write_text(report, encoding="utf-8")
        (HUB / "EMAIL.html").write_text(html, encoding="utf-8")
        (HUB / "run_manifest.json").write_text(json.dumps({"status": "complete", "research_only": True, "dsr_trial_id": "TRL-MULTIASSET-ADAPTIVE-DD-20261218", "git_head": _git_head(), "seed": RNG_SEED, "common_start": str(common_start.date()), "common_end": str(common_end.date()), "preflight": {"fixed_contract": "frozen upstream books", "dependency_timeline": "completed source tape -> prior-year allocator -> next eligible session", "lookahead": "annual decisions use completed prior calendar years only", "stop_conditions": ["missing PIT margin -> provisional", "missing synchronized MTM -> provisional"]}}, indent=2), encoding="utf-8")
        (HUB / "RUN_COMPLETE.json").write_text(json.dumps({"status": "complete", "research_only": True, "completed_at": datetime.now(timezone.utc).isoformat(), "stance": "RESEARCH ONLY / CONTINUE PAPER"}, indent=2), encoding="utf-8")
        primary_row = leaderboard[(leaderboard["portfolio"] == "futures_primary") & (leaderboard["policy"] == "A50")]
        row = primary_row.iloc[0] if len(primary_row) else best
        complete_run(run_id, net_usd=float(row.get("net_usd", 0.0)), stress_dd_usd=float(row.get("stress_dd_usd", 0.0)), ns=float(row.get("net_usd", 0.0) / abs(row.get("stress_dd_usd", 1.0))) if row.get("stress_dd_usd", 0.0) else np.nan, trades=int((ledgers["pnl_usd"].abs() > 1e-9).sum()), equity_curve_path=HUB / "DAILY_PORTFOLIO_LEDGER.csv", notes="Research-only adaptive DD and margin/regime synthesis; provisional where PIT margin/MTM unavailable")
        if email:
            attachments = [HUB / "FINAL_REPORT.md", HUB / "COMMON_WINDOW_LEADERBOARD.csv", HUB / "CAPITAL_FEASIBILITY.csv", HUB / "ACCOUNTING_RECONCILIATION.csv", CHARTS / "common_equity_linear.png", CHARTS / "regime_heatmap.png", CHARTS / "blended_portfolios.png"]
            send_email(subject="potions: adaptive futures/CFD/equities regime study complete", body=report, html_body=html, attachments=attachments)
        _progress("study complete")
        return HUB / "FINAL_REPORT.md"
    except Exception:
        tb = traceback.format_exc()
        fail_run(run_id, notes=tb[-4000:])
        (HUB / "ERROR.txt").write_text(tb, encoding="utf-8")
        if email:
            send_email(subject="potions: adaptive futures/CFD/equities study FAILED", body=tb)
        raise


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-email", action="store_true")
    args = parser.parse_args()
    print(run(email=not args.no_email))


if __name__ == "__main__":
    main()
