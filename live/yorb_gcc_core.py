"""Shared YORB / Yorba research primitives for the generalized capital-cycle study.

Research / paper simulation only. Extends keel_exit_criteria_study exits with
protective-only, no-protect pct targets, hybrid partials, and richer metrics.
Preserves original score_row semantics and documents any assumption changes.
"""

from __future__ import annotations

import datetime as dt
import math
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
import requests

from .keel_exit_criteria_study import (
    EXIT_SPECS as BASE_EXIT_SPECS,
    add_atr,
    entry_signal,
    reason_breakdown,
    score_row,
)
from .keel_hype_cycle_long_study import CAPITAL, enrich, summarize_bt
from .keel_telecom_hype_analogue import parse_exa_markdown
from .keel_yorb_midcap50_exit_sweep import load_yahoo_daily as _mid_load_yahoo

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "yorb_generalized_capital_cycle_study"
CACHE = HUB / "cache"
UA = {"User-Agent": "Mozilla/5.0 (compatible; potions-research/1.0)"}

NO_TRADE_SENTINEL = -1e9
WINDOWS_Y = (3, 5, 10, 15, 20)

# Extended exit grid (Phase 3). protect=None → default (on for non-baseline).
EXTENDED_EXIT_SPECS: List[Dict] = list(BASE_EXIT_SPECS) + [
    {"exit_id": "pct_300", "family": "pct_gain", "desc": "+300% from entry", "pct": 3.00},
    {"exit_id": "pct_500", "family": "pct_gain", "desc": "+500% from entry", "pct": 5.00},
    {"exit_id": "rsi_ob_90", "family": "rsi_overbought", "desc": "RSI14 ≥ 90 take-profit", "level": 90.0},
    {
        "exit_id": "protect_st_only",
        "family": "protective",
        "desc": "Protective ST flip short only",
        "protect_mode": "st_only",
    },
    {
        "exit_id": "protect_atr_only",
        "family": "protective",
        "desc": "Protective 2·ATR stop only",
        "protect_mode": "atr_only",
    },
    {
        "exit_id": "protect_floor_only",
        "family": "protective",
        "desc": "Combined protective floor only (ST OR −2ATR)",
        "protect_mode": "floor",
    },
]

# Fixed-target exits also tested without protective floor
_PCT_BASE = [s for s in EXTENDED_EXIT_SPECS if s["family"] == "pct_gain"]
for _s in list(_PCT_BASE):
    EXTENDED_EXIT_SPECS.append(
        {
            **_s,
            "exit_id": _s["exit_id"] + "_noprotect",
            "family": "pct_gain_noprotect",
            "desc": _s["desc"] + " (no protective floor)",
            "protect_mode": "none",
        }
    )

# ---------------------------------------------------------------------------
# Universes (Phase 2)
# ---------------------------------------------------------------------------

KEEL_CLASS = ["BTBT", "KEEL", "MARA", "HIVE", "CORZ", "APLD", "IREN", "CIFR", "WULF", "CLSK", "RIOT", "HUT"]

POWER_GEN = ["CPN", "NRG", "AES", "DYN", "MIR", "WMB"]
SOLAR = ["FSLR", "SPWR", "STP", "LDK", "YGE", "CSIQ", "JKS"]
SHALE = ["CHK", "WLL", "OAS", "PXD", "EOG", "FANG", "CLR"]
LNG = ["LNG", "TELL", "GLNG"]
WIND = ["VWS.CO", "NDX1.DE", "SUZLON.NS"]
TECH_BUILD = ["DDD", "SSYS", "XONE", "VJET"]

# Yahoo aliases / successors where original tickers are dead or reused
YAHOO_ALIASES = {
    "CPN": "CPN",  # Calpine — may be unavailable; try anyway
    "DYN": "DYN",
    "STP": "STP",
    "LDK": "LDK",
    "YGE": "YGE",
    "WLL": "WLL",
    "OAS": "OAS",
    "PXD": "PXD",  # Pioneer → XOM; Yahoo may stub
    "XONE": "XONE",
    "VJET": "VJET",
}

TELECOM_EXA = {
    "LVLT": "LVLT.txt",
    "GBLX": "GBLX_GX.txt",
    "Q": "Q_Q1.txt",
    "MFNX": "MFNX_MFNXQ.txt",
    "WCG": "WCG_WCG1.txt",
    "GENU": "GENU_GENUQ.txt",
    "NT": "NT_NRTLQ.txt",
    "EXDS": "EXDS.txt",
    "SVVS": "SVVS.txt",
    "NAVI": "NAVI_NAVI1.txt",
    "ISLD": "ISLD.txt",
    "CONE": "CONE.txt",
    "RAX": "RAX.txt",
}
TELECOM_YAHOO = ["GLW", "CIEN", "VIAV", "EQIX", "AKAM", "AMT", "CCI", "SBAC"]
EXA_RAW_DIRS = [
    REPO / "live" / "state" / "keel_telecom_hype_analogue" / "cache" / "exa_raw",
    CACHE / "exa_raw",
]


def progress(msg: str, log: Optional[Path] = None) -> None:
    print(msg, flush=True)
    path = log or (HUB / "PROGRESS.log")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def is_no_trade(score: float) -> bool:
    return (not np.isfinite(score)) or score <= NO_TRADE_SENTINEL / 10.0


def load_price(
    ticker: str,
    *,
    start: str = "1995-01-01",
    cache_dir: Optional[Path] = None,
    prefer_exa: bool = True,
) -> pd.DataFrame:
    """Load daily OHLC with adj-close factor; reuse study caches when present."""
    cache_dir = cache_dir or CACHE
    cache_dir.mkdir(parents=True, exist_ok=True)
    # Prefer existing midcap / exit / hype caches (symlink-style copy-on-read)
    for root in (
        REPO / "live" / "state" / "keel_yorb_midcap50_exit_sweep" / "cache",
        REPO / "live" / "state" / "keel_exit_criteria_study" / "cache",
        REPO / "live" / "state" / "keel_hype_cycle_long_study" / "cache",
        REPO / "live" / "state" / "keel_telecom_hype_analogue" / "cache",
        cache_dir,
    ):
        for name in (
            "%s_daily.csv" % ticker.replace(".", "_"),
            "%s_yahoo_daily.csv" % ticker.replace(".", "_"),
            "%s.csv" % ticker.replace(".", "_"),
        ):
            p = root / name
            if p.exists():
                df = pd.read_csv(p, parse_dates=["date"])
                if len(df) >= 40:
                    return df

    if prefer_exa and ticker in TELECOM_EXA:
        for d in EXA_RAW_DIRS:
            path = d / TELECOM_EXA[ticker]
            if path.exists():
                raw = parse_exa_markdown(path, ticker)
                out = cache_dir / ("%s_daily.csv" % ticker)
                raw.to_csv(out, index=False)
                return raw

    yahoo = YAHOO_ALIASES.get(ticker, ticker)
    return _mid_load_yahoo(yahoo, start=start, cache_dir=cache_dir)


def check_exit_ext(
    *,
    exit_id: str,
    fr: pd.Series,
    feat: pd.DataFrame,
    i: int,
    entry_px: float,
    entry_atr: float,
    protect_mode: Optional[str] = None,
) -> Tuple[bool, str]:
    """Prior-bar causal exit. protect_mode: None=default, none|st_only|atr_only|floor."""
    # Normalize noprotect suffix before family parsing (pct_100_noprotect → pct_100)
    if exit_id.endswith("_noprotect"):
        exit_id = exit_id[: -len("_noprotect")]
        if protect_mode is None:
            protect_mode = "none"
    baseline = exit_id in ("base_lose_or", "base_st_sma") or exit_id.startswith("protect_")
    mode = protect_mode
    if mode is None:
        mode = "none" if baseline else "floor"
        if exit_id.startswith("protect_"):
            mode = {
                "protect_st_only": "st_only",
                "protect_atr_only": "atr_only",
                "protect_floor_only": "floor",
            }.get(exit_id, "floor")

    if mode in ("floor", "st_only", "atr_only") and not exit_id.startswith("protect_"):
        if mode in ("floor", "st_only") and pd.notna(fr["st_dir_p"]) and float(fr["st_dir_p"]) < 0:
            return True, "protect_st_flip"
        if mode in ("floor", "atr_only") and entry_atr > 0:
            if float(feat.iloc[i - 1]["close"]) <= entry_px - 2.0 * entry_atr:
                return True, "protect_atr_stop"

    if exit_id.startswith("protect_"):
        # protective-only: already handled above when mode set; for protect_* as sole exit
        if mode == "st_only" and pd.notna(fr["st_dir_p"]) and float(fr["st_dir_p"]) < 0:
            return True, "protect_st_flip"
        if mode == "atr_only" and entry_atr > 0 and float(feat.iloc[i - 1]["close"]) <= entry_px - 2.0 * entry_atr:
            return True, "protect_atr_stop"
        if mode == "floor":
            if pd.notna(fr["st_dir_p"]) and float(fr["st_dir_p"]) < 0:
                return True, "protect_st_flip"
            if entry_atr > 0 and float(feat.iloc[i - 1]["close"]) <= entry_px - 2.0 * entry_atr:
                return True, "protect_atr_stop"
        return False, ""

    if exit_id == "base_lose_or":
        or_high = float(fr["or_high_p"]) if pd.notna(fr["or_high_p"]) else 0.0
        if fr["yorb_regime_p"] in ("push_down", "range") and feat.iloc[i - 1]["close"] < or_high:
            return True, "lose_or_high"
        return False, ""

    if exit_id == "base_st_sma":
        if pd.notna(fr["st_dir_p"]) and float(fr["st_dir_p"]) < 0:
            return True, "st_flip_short"
        if fr["above_sma150_p"] is False:
            return True, "lose_sma150"
        return False, ""

    prev_close = float(feat.iloc[i - 1]["close"])
    if exit_id.startswith("atr_entry_"):
        k = float(exit_id.split("_")[-1])
        if entry_atr > 0 and prev_close >= entry_px + k * entry_atr:
            return True, "atr_entry_ext"
        return False, ""

    if exit_id.startswith("atr_sma_"):
        k = float(exit_id.split("_")[-1])
        sma = float(fr["sma150_p"]) if pd.notna(fr["sma150_p"]) else np.nan
        atr = float(fr["atr14_p"]) if pd.notna(fr["atr14_p"]) else entry_atr
        if np.isfinite(sma) and atr > 0 and prev_close >= sma + k * atr:
            return True, "atr_sma_ext"
        return False, ""

    if exit_id.startswith("rsi_ob_"):
        level = float(exit_id.split("_")[-1])
        if pd.notna(fr["rsi14_p"]) and float(fr["rsi14_p"]) >= level:
            return True, "rsi_overbought"
        return False, ""

    if exit_id.startswith("pct_"):
        # pct_100 / pct_100_noprotect → token index 1 is the percent (never suffix)
        pct = float(exit_id.split("_")[1]) / 100.0
        if prev_close >= entry_px * (1.0 + pct):
            return True, "pct_target"
        return False, ""

    return False, ""


def backtest_exit_ext(
    df: pd.DataFrame,
    *,
    entry_mode: str = "yorb_push",
    exit_id: str,
    protect_mode: Optional[str] = None,
    fixed_entries: Optional[Sequence[pd.Timestamp]] = None,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Stateful YORB backtest. If fixed_entries given, only those entry dates (event replay)."""
    d = add_atr(df).copy().reset_index(drop=True)
    feat = d.copy()
    for col in (
        "sma150",
        "rsi14",
        "st_dir",
        "supertrend",
        "yorb_regime",
        "or_high",
        "or_low",
        "above_sma150",
        "atr14",
    ):
        if col in feat.columns:
            feat[col + "_p"] = feat[col].shift(1)

    spec = next((s for s in EXTENDED_EXIT_SPECS if s["exit_id"] == exit_id), {})
    pmode = protect_mode if protect_mode is not None else spec.get("protect_mode")

    cash = CAPITAL
    shares = 0.0
    entry_px = None
    entry_i = None
    entry_atr = None
    equity_rows = []
    trades = []
    rsi_recent_os = feat["rsi14_p"].rolling(10, min_periods=1).min()
    fixed_set = None
    if fixed_entries is not None:
        fixed_set = {pd.Timestamp(x).normalize() for x in fixed_entries}

    for i in range(1, len(d)):
        row = d.iloc[i]
        fr = feat.iloc[i]
        px_open = float(row["open"])
        px_close = float(row["close"])
        equity_rows.append({"date": row["date"], "equity": cash + shares * px_close, "in_pos": shares > 0})

        if shares > 0 and entry_px is not None:
            exit_sig, reason = check_exit_ext(
                exit_id=exit_id,
                fr=fr,
                feat=feat,
                i=i,
                entry_px=entry_px,
                entry_atr=float(entry_atr or 0.0),
                protect_mode=pmode,
            )
            if exit_sig:
                trades.append(
                    {
                        "entry_date": str(pd.Timestamp(d.iloc[entry_i]["date"]).date()),
                        "exit_date": str(pd.Timestamp(row["date"]).date()),
                        "entry_px": entry_px,
                        "exit_px": px_open,
                        "ret": px_open / entry_px - 1.0,
                        "reason": reason,
                        "entry_mode": entry_mode,
                        "exit_id": exit_id,
                        "hold_days": int(
                            (pd.Timestamp(row["date"]) - pd.Timestamp(d.iloc[entry_i]["date"])).days
                        ),
                    }
                )
                cash = shares * px_open
                shares = 0.0
                entry_px = entry_i = entry_atr = None
                continue

        if shares > 0:
            continue

        allow = True
        if fixed_set is not None:
            allow = pd.Timestamp(row["date"]).normalize() in fixed_set
        elif not entry_signal(feat, d, i, entry_mode, rsi_recent_os):
            allow = False

        if allow:
            shares = cash / px_open
            entry_px = px_open
            entry_i = i
            entry_atr = float(fr["atr14_p"]) if pd.notna(fr["atr14_p"]) else float(row.get("atr14") or 0.0)
            cash = 0.0

    if shares > 0 and entry_px is not None:
        last = d.iloc[-1]
        trades.append(
            {
                "entry_date": str(pd.Timestamp(d.iloc[entry_i]["date"]).date()),
                "exit_date": str(pd.Timestamp(last["date"]).date()),
                "entry_px": entry_px,
                "exit_px": float(last["close"]),
                "ret": float(last["close"]) / entry_px - 1.0,
                "reason": "eod_flat",
                "entry_mode": entry_mode,
                "exit_id": exit_id,
                "hold_days": int((pd.Timestamp(last["date"]) - pd.Timestamp(d.iloc[entry_i]["date"])).days),
            }
        )
        cash = shares * float(last["close"])
        shares = 0.0
        if equity_rows:
            equity_rows[-1]["equity"] = cash
            equity_rows[-1]["in_pos"] = False

    return pd.DataFrame(equity_rows), pd.DataFrame(trades)


def backtest_hybrid(
    df: pd.DataFrame,
    *,
    partial_frac: float,
    target_pct: float,
    remainder_exit: str = "base_lose_or",
    stop_mode: str = "original",  # original | breakeven | trail_atr
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Partial take-profit then structural remainder exit."""
    d = add_atr(enrich(df) if "yorb_regime" not in df.columns else df).copy().reset_index(drop=True)
    if "atr14" not in d.columns:
        d = add_atr(d)
    feat = d.copy()
    for col in ("sma150", "rsi14", "st_dir", "yorb_regime", "or_high", "above_sma150", "atr14"):
        if col in feat.columns:
            feat[col + "_p"] = feat[col].shift(1)

    cash = CAPITAL
    shares = 0.0
    entry_px = None
    entry_i = None
    entry_atr = None
    partial_done = False
    trail = None
    equity_rows = []
    trades = []
    rsi_recent_os = feat["rsi14_p"].rolling(10, min_periods=1).min()

    def _close_all(i_row, reason, px):
        nonlocal cash, shares, entry_px, entry_i, entry_atr, partial_done, trail
        if shares <= 0 or entry_px is None:
            return
        trades.append(
            {
                "entry_date": str(pd.Timestamp(d.iloc[entry_i]["date"]).date()),
                "exit_date": str(pd.Timestamp(d.iloc[i_row]["date"]).date()),
                "entry_px": entry_px,
                "exit_px": px,
                "ret": px / entry_px - 1.0,
                "reason": reason,
                "shares_frac": 1.0,
                "hold_days": int((pd.Timestamp(d.iloc[i_row]["date"]) - pd.Timestamp(d.iloc[entry_i]["date"])).days),
            }
        )
        cash += shares * px
        shares = 0.0
        entry_px = entry_i = entry_atr = None
        partial_done = False
        trail = None

    for i in range(1, len(d)):
        row = d.iloc[i]
        fr = feat.iloc[i]
        px_open = float(row["open"])
        px_close = float(row["close"])
        equity_rows.append({"date": row["date"], "equity": cash + shares * px_close, "in_pos": shares > 0})
        prev_close = float(feat.iloc[i - 1]["close"])

        if shares > 0 and entry_px is not None:
            # protective / stop
            stop_hit = False
            stop_reason = ""
            if stop_mode == "original" and entry_atr and entry_atr > 0:
                if prev_close <= entry_px - 2.0 * entry_atr:
                    stop_hit, stop_reason = True, "protect_atr_stop"
            elif stop_mode == "breakeven" and partial_done:
                if prev_close <= entry_px:
                    stop_hit, stop_reason = True, "breakeven_stop"
            elif stop_mode == "trail_atr" and entry_atr and trail is not None:
                trail = max(trail, prev_close - 2.0 * float(fr["atr14_p"] or entry_atr))
                if prev_close <= trail:
                    stop_hit, stop_reason = True, "trail_atr_stop"
            if pd.notna(fr["st_dir_p"]) and float(fr["st_dir_p"]) < 0 and stop_mode == "original" and not partial_done:
                # ST protect before partial only when still full size under original floor
                pass
            if stop_hit:
                _close_all(i, stop_reason, px_open)
                continue

            # partial target
            if (not partial_done) and prev_close >= entry_px * (1.0 + target_pct):
                sell = shares * partial_frac
                cash += sell * px_open
                shares -= sell
                trades.append(
                    {
                        "entry_date": str(pd.Timestamp(d.iloc[entry_i]["date"]).date()),
                        "exit_date": str(pd.Timestamp(row["date"]).date()),
                        "entry_px": entry_px,
                        "exit_px": px_open,
                        "ret": px_open / entry_px - 1.0,
                        "reason": "partial_pct_target",
                        "shares_frac": partial_frac,
                        "hold_days": int((pd.Timestamp(row["date"]) - pd.Timestamp(d.iloc[entry_i]["date"])).days),
                    }
                )
                partial_done = True
                if stop_mode == "breakeven":
                    trail = entry_px
                elif stop_mode == "trail_atr":
                    trail = px_open - 2.0 * float(entry_atr or 0)
                if shares <= 1e-12:
                    shares = 0.0
                    entry_px = entry_i = entry_atr = None
                    partial_done = False
                    trail = None
                continue

            # remainder structural exit
            exit_sig, reason = check_exit_ext(
                exit_id=remainder_exit,
                fr=fr,
                feat=feat,
                i=i,
                entry_px=entry_px,
                entry_atr=float(entry_atr or 0.0),
                protect_mode="none" if remainder_exit in ("base_lose_or", "base_st_sma") else "floor",
            )
            if exit_sig:
                _close_all(i, reason if not partial_done else "remainder_" + reason, px_open)
                continue

        if shares > 0:
            continue
        if entry_signal(feat, d, i, "yorb_push", rsi_recent_os):
            shares = cash / px_open
            entry_px = px_open
            entry_i = i
            entry_atr = float(fr["atr14_p"]) if pd.notna(fr["atr14_p"]) else float(row.get("atr14") or 0.0)
            cash = 0.0
            partial_done = False
            trail = None

    if shares > 0 and entry_px is not None:
        _close_all(len(d) - 1, "eod_flat", float(d.iloc[-1]["close"]))
        if equity_rows:
            equity_rows[-1]["equity"] = cash
            equity_rows[-1]["in_pos"] = False

    return pd.DataFrame(equity_rows), pd.DataFrame(trades)


def equity_metrics(eq: pd.DataFrame, tr: pd.DataFrame, label: str, mode: str) -> Dict:
    """Richer metrics on top of summarize_bt."""
    base = summarize_bt(eq, tr, label, mode)
    if eq is None or eq.empty:
        base["score"] = NO_TRADE_SENTINEL
        base["no_trade"] = True
        return base

    e = eq.copy()
    e["date"] = pd.to_datetime(e["date"])
    rets = e["equity"].pct_change().dropna()
    peak = e["equity"].cummax()
    dd = e["equity"] / peak - 1.0
    underwater = dd < 0
    # time underwater: fraction of bars below peak
    tu = float(underwater.mean()) if len(underwater) else np.nan
    # max underwater spell (days)
    spell = 0
    max_spell = 0
    for v in underwater.tolist():
        if v:
            spell += 1
            max_spell = max(max_spell, spell)
        else:
            spell = 0

    excess_bh = np.nan
    if "close" in e.columns:
        pass
    # Sharpe / Sortino on daily equity returns (rf~0)
    vol = float(rets.std()) if len(rets) > 5 else np.nan
    mean = float(rets.mean()) if len(rets) > 5 else np.nan
    sharpe = (mean / vol * math.sqrt(252)) if vol and vol > 0 else np.nan
    downside = rets[rets < 0]
    dvol = float(downside.std()) if len(downside) > 5 else np.nan
    sortino = (mean / dvol * math.sqrt(252)) if dvol and dvol > 0 else np.nan
    cagr = float(base.get("cagr") or 0.0)
    mdd = float(base.get("mdd") or 0.0)
    calmar = (cagr / abs(mdd)) if mdd < 0 else np.nan
    exposure = float(base.get("exposure") or 0.0)
    exp_adj = (cagr / exposure) if exposure and exposure > 0 else np.nan
    score = score_row(base)
    base.update(
        {
            "sharpe": sharpe,
            "sortino": sortino,
            "calmar": calmar,
            "time_underwater": tu,
            "max_underwater_bars": max_spell,
            "exposure_adj_cagr": exp_adj,
            "score": score,
            "no_trade": bool(int(base.get("trades") or 0) < 1),
            "engine_score": score,
        }
    )
    return base


def metrics_on_window(eq: pd.DataFrame, tr: pd.DataFrame, label: str, mode: str, years: int) -> Dict:
    if eq is None or eq.empty:
        return {"label": label, "mode": mode, "window_y": years, "no_trade": True, "score": NO_TRADE_SENTINEL}
    e = eq.copy()
    e["date"] = pd.to_datetime(e["date"])
    end = e["date"].iloc[-1]
    start = end - pd.Timedelta(days=int(365.25 * years))
    e2 = e[e["date"] >= start].reset_index(drop=True)
    if len(e2) < 40:
        return {"label": label, "mode": mode, "window_y": years, "insufficient": True, "score": np.nan}
    # rebase equity to CAPITAL at window start
    e2 = e2.copy()
    scale = CAPITAL / float(e2["equity"].iloc[0])
    e2["equity"] = e2["equity"] * scale
    if tr is not None and not tr.empty:
        t2 = tr.copy()
        t2["exit_date"] = pd.to_datetime(t2["exit_date"])
        t2 = t2[t2["exit_date"] >= start]
    else:
        t2 = tr
    out = equity_metrics(e2, t2 if t2 is not None else pd.DataFrame(), label, mode)
    out["window_y"] = years
    return out


def buy_hold_on(df: pd.DataFrame, label: str) -> Dict:
    d = df.copy().reset_index(drop=True)
    c0 = float(d["close"].iloc[0])
    shares = CAPITAL / c0
    eq = pd.DataFrame(
        {
            "date": d["date"],
            "equity": shares * d["close"].astype(float),
            "in_pos": True,
        }
    )
    tr = pd.DataFrame()
    m = equity_metrics(eq, tr, label, "buy_hold")
    # force trades=0 sentinel handling: BH is not a no-trade strategy
    m["trades"] = 0
    m["no_trade"] = False
    m["score"] = (m["net"] / max(abs(m["mdd"]) * CAPITAL, 500.0)) if m.get("mdd") else np.nan
    return m, eq


def collect_yorb_entries(df: pd.DataFrame) -> List[pd.Timestamp]:
    d = add_atr(enrich(df) if "yorb_regime" not in df.columns else df).reset_index(drop=True)
    feat = d.copy()
    for col in ("sma150", "rsi14", "st_dir", "yorb_regime", "or_high", "above_sma150", "atr14"):
        if col in feat.columns:
            feat[col + "_p"] = feat[col].shift(1)
    rsi_recent_os = feat["rsi14_p"].rolling(10, min_periods=1).min()
    dates = []
    for i in range(1, len(d)):
        if entry_signal(feat, d, i, "yorb_push", rsi_recent_os):
            dates.append(pd.Timestamp(d.iloc[i]["date"]).normalize())
    return dates


def wiki_table_symbols(url: str, symbol_col: str = "Symbol") -> pd.DataFrame:
    r = requests.get(url, headers=UA, timeout=60)
    r.raise_for_status()
    tables = pd.read_html(r.text)
    raw = tables[0].copy()
    col = symbol_col if symbol_col in raw.columns else raw.columns[0]
    raw["symbol"] = (
        raw[col].astype(str).str.strip().str.replace(".", "-", regex=False).str.upper()
    )
    name_col = "Security" if "Security" in raw.columns else ("Company" if "Company" in raw.columns else None)
    raw["name"] = raw[name_col].astype(str) if name_col else raw["symbol"]
    sector_col = "GICS Sector" if "GICS Sector" in raw.columns else None
    raw["sector"] = raw[sector_col].astype(str) if sector_col else ""
    return raw[["symbol", "name", "sector"]].drop_duplicates("symbol")


def block_bootstrap_ci(trade_rets: np.ndarray, *, n_boot: int = 500, block: int = 5, alpha: float = 0.05) -> Dict:
    """Mean return CI via circular block bootstrap (dependence-aware)."""
    x = np.asarray(trade_rets, dtype=float)
    x = x[np.isfinite(x)]
    if len(x) < max(block, 3):
        return {"mean": float(np.mean(x)) if len(x) else np.nan, "ci_lo": np.nan, "ci_hi": np.nan, "n": len(x)}
    rng = np.random.default_rng(42)
    n = len(x)
    means = []
    n_blocks = int(math.ceil(n / block))
    for _ in range(n_boot):
        starts = rng.integers(0, n, size=n_blocks)
        pieces = [x[s : s + block] if s + block <= n else np.concatenate([x[s:], x[: (s + block) - n]]) for s in starts]
        sample = np.concatenate(pieces)[:n]
        means.append(float(sample.mean()))
    lo, hi = np.quantile(means, [alpha / 2, 1 - alpha / 2])
    return {"mean": float(x.mean()), "ci_lo": float(lo), "ci_hi": float(hi), "n": n}


def causal_behaviour_features(df: pd.DataFrame, asof: Optional[pd.Timestamp] = None) -> Dict[str, float]:
    """Pre-period features only (truncate at asof)."""
    d = df.copy()
    d["date"] = pd.to_datetime(d["date"])
    if asof is not None:
        d = d[d["date"] <= pd.Timestamp(asof)]
    if len(d) < 60:
        return {"n_bars": float(len(d))}
    if "yorb_regime" not in d.columns:
        d = enrich(d)
    c = d["close"].astype(float)
    rets = c.pct_change().dropna()
    peak = c.cummax()
    dd = c / peak - 1.0
    # rally frequency
    roll_max = c.rolling(252, min_periods=60).max()
    from_low = c / c.rolling(252, min_periods=60).min() - 1.0

    def rally_hit(thresh: float) -> float:
        # count episodes where 1y return from local trough exceeds thresh
        return float((from_low >= thresh).sum() / max(len(from_low.dropna()), 1))

    st_flip = 0
    if "st_dir" in d.columns:
        st_flip = float((d["st_dir"].diff().abs() > 0).sum() / max(len(d), 1))
    yorb_persist = np.nan
    if "yorb_regime" in d.columns:
        yorb_persist = float((d["yorb_regime"] == "push_up").mean())
    return {
        "n_bars": float(len(d)),
        "ann_vol": float(rets.std() * math.sqrt(252)),
        "skew": float(rets.skew()) if len(rets) > 30 else np.nan,
        "max_dd": float(dd.min()),
        "pct_under_20dd": float((dd < -0.20).mean()),
        "rally_25": rally_hit(0.25),
        "rally_50": rally_hit(0.50),
        "rally_100": rally_hit(1.0),
        "rally_200": rally_hit(2.0),
        "trend_persist": float((c > c.rolling(150, min_periods=50).mean()).mean()) if len(d) > 50 else np.nan,
        "st_flip_freq": st_flip,
        "yorb_push_frac": yorb_persist,
        "sma150_above_frac": float(d["above_sma150"].mean()) if "above_sma150" in d.columns else np.nan,
    }
