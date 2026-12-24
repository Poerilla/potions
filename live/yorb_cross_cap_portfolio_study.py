"""YORBA cross-cap portfolio walk-forward & exceptional-winner study.

Hub: live/state/yorb_cross_cap_portfolio_study

Research / paper simulation only — do NOT promote.

Fixes GCC accounting gaps:
  - shared-capital executable portfolio (not NAV averaging of independent $10k sleeves)
  - no-trade periods held as cash (OOS aggregates never average −1e9 sentinels)
  - transaction costs / slippage / capital-utilization ledgers
  - causal walk-forward selection frozen before each test window
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .keel_exit_criteria_study import EXIT_SPECS, add_atr, entry_signal, score_row
from .keel_hype_cycle_long_study import CAPITAL, enrich, summarize_bt
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .yorb_gcc_core import (
    EXTENDED_EXIT_SPECS,
    NO_TRADE_SENTINEL,
    backtest_exit_ext,
    buy_hold_on,
    causal_behaviour_features,
    check_exit_ext,
    equity_metrics,
    is_no_trade,
    load_price,
    progress,
    wiki_table_symbols,
)

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "yorb_cross_cap_portfolio_study"
CACHE = HUB / "cache"
ENRICHED = HUB / "enriched"
PRIOR = {
    "large": REPO / "live" / "state" / "keel_yorb_largecap50_exit_sweep",
    "mid": REPO / "live" / "state" / "keel_yorb_midcap50_exit_sweep",
    "exit": REPO / "live" / "state" / "keel_exit_criteria_study",
    "hype": REPO / "live" / "state" / "keel_hype_cycle_long_study",
    "gcc": REPO / "live" / "state" / "yorb_generalized_capital_cycle_study",
}

PORTFOLIO_CAPITAL = 120_000.0  # shared book (not per-name $10k)
COST_BPS = 10.0
SLIP_BPS = 5.0

# ---------------------------------------------------------------------------
# Candidate universes (retrospective research labels — not PIT winners)
# ---------------------------------------------------------------------------

LARGE_CANDIDATES = [
    "AAPL", "NVDA", "AMD", "MU", "NFLX", "STX", "MRVL", "CAT", "MA", "LRCX",
    "COST", "AVGO", "HD", "PANW", "AMZN", "V", "NOW", "DELL",
]
MID_CANDIDATES = [
    "DINO", "CLF", "UTHR", "SGI", "GKOS", "MTSI", "FTI", "DOCU", "TRU", "USFD",
    "CDE", "NBIX", "HALO", "SNX",
]
SPECULATIVE_CANDIDATES = ["KEEL", "CORZ", "BTBT", "MARA", "HOOD", "WULF"]

# Fixed individual exit hypotheses (compare vs train-selected / univ Lose OR)
FIXED_EXIT_HYP = {
    "KEEL": "pct_100",
    "CORZ": "pct_25",
    "DOCU": "pct_100",
    "PANW": "pct_100",
    "MRVL": "pct_200",
    "AMD": "pct_25",
    "TRU": "pct_25",
    "CDE": "pct_200",
    "MTSI": "atr_sma_5",
    "USFD": "atr_sma_5",
    "NOW": "atr_sma_5",
    "DELL": "atr_entry_2",
    "NBIX": "atr_sma_3",
    "SGI": "rsi_ob_80",
}
# Primary Lose OR candidates (explicit)
LOSE_OR_PRIMARY = [
    "AAPL", "NVDA", "AMD", "MU", "NFLX", "STX", "DINO", "CLF", "UTHR", "FTI",
    "GKOS", "MA", "COST", "CAT", "AVGO",
]

SECTOR_MAP = {
    "AAPL": "IT", "NVDA": "IT_Semi", "AMD": "IT_Semi", "MU": "IT_Semi",
    "NFLX": "CommServices", "STX": "IT_Hardware", "MRVL": "IT_Semi",
    "CAT": "Industrials", "MA": "Financials", "LRCX": "IT_Semi",
    "COST": "ConsumerStaples", "AVGO": "IT_Semi", "HD": "ConsumerDisc",
    "PANW": "IT_Software", "AMZN": "ConsumerDisc", "V": "Financials",
    "NOW": "IT_Software", "DELL": "IT_Hardware",
    "DINO": "Energy", "CLF": "Materials", "UTHR": "HealthCare",
    "SGI": "IT_Hardware", "GKOS": "HealthCare", "MTSI": "IT_Semi",
    "FTI": "Energy", "DOCU": "IT_Software", "TRU": "Industrials",
    "USFD": "ConsumerStaples", "CDE": "Materials", "NBIX": "HealthCare",
    "HALO": "HealthCare", "SNX": "IT_Hardware",
    "KEEL": "Speculative", "CORZ": "Speculative", "BTBT": "Speculative",
    "MARA": "Speculative", "HOOD": "Financials", "WULF": "Speculative",
}

BEHAVIOUR_MAP = {
    "AAPL": "growth", "NVDA": "growth", "AMD": "growth", "MU": "cyclical",
    "NFLX": "growth", "STX": "cyclical", "MRVL": "growth", "CAT": "cyclical",
    "MA": "growth", "LRCX": "cyclical", "COST": "lower_dd", "AVGO": "growth",
    "HD": "lower_dd", "PANW": "growth", "AMZN": "growth", "V": "growth",
    "NOW": "growth", "DELL": "cyclical",
    "DINO": "cyclical", "CLF": "cyclical", "UTHR": "growth", "SGI": "cyclical",
    "GKOS": "growth", "MTSI": "lower_dd", "FTI": "cyclical", "DOCU": "growth",
    "TRU": "lower_dd", "USFD": "lower_dd", "CDE": "cyclical", "NBIX": "growth",
    "HALO": "growth", "SNX": "cyclical",
    "KEEL": "speculative", "CORZ": "speculative", "BTBT": "speculative",
    "MARA": "speculative", "HOOD": "growth", "WULF": "speculative",
}

SEMI_TECH = {"IT", "IT_Semi", "IT_Software", "IT_Hardware"}

PRIORITY_EXITS = [
    "base_lose_or",
    "pct_50",
    "pct_100",
    "protect_floor_only",
]

WF_SCHEMAS = [
    ("train5_test1", 5, 1),
    ("train10_test1", 10, 1),
    ("train10_test3", 10, 3),
]

VALID_EXIT_IDS = {s["exit_id"] for s in EXTENDED_EXIT_SPECS} | {s["exit_id"] for s in EXIT_SPECS}


# =============================================================================
# Helpers
# =============================================================================

def _plog(msg: str) -> None:
    progress(msg, HUB / "PROGRESS.log")


def _email(subject: str, body: str, atts: Optional[List[Path]] = None) -> None:
    (HUB / "EMAIL.txt").write_text(body)
    send_email(subject=subject, body=body, attachments=[p for p in (atts or []) if p and p.exists()])


def clean_score(row: Dict) -> float:
    """OOS-safe score: no-trade → 0.0 (cash), never −1e9 for aggregation."""
    if int(row.get("trades") or 0) < 1:
        return 0.0
    sc = score_row(row)
    if is_no_trade(sc):
        return 0.0
    return float(sc)


def oos_metrics(eq: pd.DataFrame, tr: pd.DataFrame, label: str, mode: str, *, capital: float) -> Dict:
    """Metrics that treat idle cash as a valid OOS outcome (no sentinel poison)."""
    if eq is None or eq.empty:
        return {
            "label": label,
            "mode": mode,
            "final": capital,
            "net": 0.0,
            "cagr": 0.0,
            "mdd": 0.0,
            "trades": 0,
            "sharpe": 0.0,
            "calmar": 0.0,
            "score": 0.0,
            "engine_score": NO_TRADE_SENTINEL,
            "no_trade": True,
            "score_clean": 0.0,
        }
    # Temporarily scale summarize_bt expectation: it assumes CAPITAL=$10k start.
    # Rebase to CAPITAL then rescale nets.
    e = eq.copy()
    e["date"] = pd.to_datetime(e["date"])
    start_eq = float(e["equity"].iloc[0])
    if start_eq <= 0:
        start_eq = capital
    scale = CAPITAL / start_eq
    e2 = e.copy()
    e2["equity"] = e2["equity"] * scale
    m = equity_metrics(e2, tr if tr is not None else pd.DataFrame(), label, mode)
    # Rescale monetary fields back to portfolio capital units
    factor = capital / CAPITAL
    for k in ("final", "net"):
        if k in m and m[k] is not None:
            m[k] = float(m[k]) * factor
    m["score_clean"] = 0.0 if m.get("no_trade") else clean_score(
        {"net": m.get("net", 0) / factor, "mdd": m.get("mdd"), "trades": m.get("trades")}
    )
    if m.get("no_trade"):
        m["score"] = 0.0  # aggregate-safe
        m["cagr"] = float(m.get("cagr") or 0.0)
    m["capital"] = capital
    return m


def ensure_dirs() -> None:
    for p in (HUB, CACHE, ENRICHED, HUB / "charts", HUB / "exports", HUB / "ledgers", HUB / "reports"):
        p.mkdir(parents=True, exist_ok=True)


# =============================================================================
# Data load / enrich cache
# =============================================================================

def load_enriched(ticker: str, *, force: bool = False) -> pd.DataFrame:
    path = ENRICHED / f"{ticker.replace('.', '_')}_enriched.parquet"
    if path.exists() and not force:
        return pd.read_parquet(path)
    # Prefer prior hub enriched CSVs when present
    for root in (PRIOR["large"], PRIOR["mid"], PRIOR["exit"], PRIOR["hype"], PRIOR["gcc"]):
        cand = root / f"{ticker}_enriched.csv"
        if cand.exists():
            df = pd.read_csv(cand, parse_dates=["date"])
            if "yorb_regime" in df.columns and len(df) >= 40:
                df = add_atr(df)
                df.to_parquet(path, index=False)
                return df
    raw = load_price(ticker, cache_dir=CACHE)
    en = enrich(raw)
    en = add_atr(en)
    en.to_parquet(path, index=False)
    return en


def _worker_sp600_rank(ticker: str) -> Optional[Dict]:
    """Process-pool worker: base_lose_or metrics for one SP600 name."""
    try:
        # Minimal local imports for spawn safety
        import pandas as pd
        from live.yorb_gcc_core import load_price, backtest_exit_ext, equity_metrics, HUB as _GCC
        from live.keel_hype_cycle_long_study import enrich
        from live.keel_exit_criteria_study import add_atr, score_row

        cache = Path("/home/tester/hsm/potions/live/state/yorb_cross_cap_portfolio_study/cache")
        en_path = Path("/home/tester/hsm/potions/live/state/yorb_cross_cap_portfolio_study/enriched") / (
            f"{ticker.replace('.', '_')}_enriched.parquet"
        )
        if en_path.exists():
            en = pd.read_parquet(en_path)
        else:
            raw = load_price(ticker, cache_dir=cache)
            en = add_atr(enrich(raw))
            en_path.parent.mkdir(parents=True, exist_ok=True)
            en.to_parquet(en_path, index=False)
        if len(en) < 252 * 5:
            return None
        # Liquidity proxy: median dollar volume if available, else median close*volume
        liq = np.nan
        if "volume" in en.columns:
            liq = float((en["close"].astype(float) * en["volume"].astype(float)).tail(252).median())
        eq, tr = backtest_exit_ext(en, exit_id="base_lose_or")
        m = equity_metrics(eq, tr, ticker, "base_lose_or")
        years = (pd.to_datetime(en["date"].iloc[-1]) - pd.to_datetime(en["date"].iloc[0])).days / 365.25
        return {
            "ticker": ticker,
            "n_bars": len(en),
            "hist_years": years,
            "median_dollar_vol": liq,
            "final": m.get("final"),
            "net": m.get("net"),
            "cagr": m.get("cagr"),
            "mdd": m.get("mdd"),
            "calmar": m.get("calmar"),
            "sharpe": m.get("sharpe"),
            "trades": m.get("trades"),
            "score": score_row(m) if int(m.get("trades") or 0) >= 1 else 0.0,
            "engine_score": score_row(m),
            "start": str(pd.Timestamp(en["date"].iloc[0]).date()),
            "end": str(pd.Timestamp(en["date"].iloc[-1]).date()),
        }
    except Exception as exc:
        return {"ticker": ticker, "error": str(exc)[:200]}


# =============================================================================
# Shared-capital portfolio simulator
# =============================================================================

@dataclass
class Position:
    ticker: str
    shares: float
    entry_px: float
    entry_date: pd.Timestamp
    entry_atr: float
    exit_id: str
    cost_basis: float


@dataclass
class PortResult:
    equity: pd.DataFrame
    trades: pd.DataFrame
    ledger: pd.DataFrame
    util: Dict


def _prep_feat(en: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame, pd.Series]:
    d = en.copy().reset_index(drop=True)
    d["date"] = pd.to_datetime(d["date"])
    if "atr14" not in d.columns:
        d = add_atr(d)
    feat = d.copy()
    for col in ("sma150", "rsi14", "st_dir", "supertrend", "yorb_regime", "or_high", "or_low", "above_sma150", "atr14"):
        if col in feat.columns:
            feat[col + "_p"] = feat[col].shift(1)
    rsi_os = feat["rsi14_p"].rolling(10, min_periods=1).min()
    return d, feat, rsi_os


def simulate_shared_capital(
    books: Dict[str, pd.DataFrame],
    exits: Dict[str, str],
    *,
    capital: float = PORTFOLIO_CAPITAL,
    start: Optional[pd.Timestamp] = None,
    end: Optional[pd.Timestamp] = None,
    alloc: str = "equal_sleeve",
    max_weight: float = 0.25,
    rebalance: str = "none",
    cost_bps: float = COST_BPS,
    slip_bps: float = SLIP_BPS,
    vol_lookback: int = 63,
) -> PortResult:
    """Executable multi-name YORB book with shared cash.

    alloc:
      equal_sleeve   — each name targets capital/n when entering (fixed sleeve)
      equal_active   — split free cash equally among today's new signals
      shared_signal  — same as equal_active (alias); competing signals share cash
      vol            — inverse-vol weights among new signals (clipped by max_weight)
    rebalance: none | annual | quarterly — trim/top-up open positions toward target weights
    """
    tickers = [t for t in books if t in exits]
    if not tickers:
        eq = pd.DataFrame({"date": [], "equity": [], "cash": [], "invested": [], "n_pos": [], "exposure": []})
        return PortResult(eq, pd.DataFrame(), pd.DataFrame(), {})

    prepared = {t: _prep_feat(books[t]) for t in tickers}
    # Union calendar
    all_dates = sorted(
        set().union(*[set(pd.to_datetime(prepared[t][0]["date"]).tolist()) for t in tickers])
    )
    if start is not None:
        start = pd.Timestamp(start)
        all_dates = [d for d in all_dates if d >= start]
    if end is not None:
        end = pd.Timestamp(end)
        all_dates = [d for d in all_dates if d < end]
    if not all_dates:
        eq = pd.DataFrame({"date": [], "equity": [], "cash": [], "invested": [], "n_pos": [], "exposure": []})
        return PortResult(eq, pd.DataFrame(), pd.DataFrame(), {})

    # Index maps date -> row i (vectorized)
    date_idx: Dict[str, Dict[pd.Timestamp, int]] = {}
    for t in tickers:
        dts = pd.to_datetime(prepared[t][0]["date"])
        date_idx[t] = {pd.Timestamp(d): i for i, d in enumerate(dts)}

    cash = float(capital)
    positions: Dict[str, Position] = {}
    trades: List[Dict] = []
    ledger: List[Dict] = []
    equity_rows: List[Dict] = []
    n = len(tickers)
    sleeve = capital / max(n, 1)
    last_rebal_key = None
    idle_cash_sum = 0.0
    exposure_sum = 0.0
    contested_days = 0

    def mtm(day: pd.Timestamp) -> Tuple[float, float]:
        invested = 0.0
        for t, pos in positions.items():
            i = date_idx[t].get(day)
            if i is None:
                continue
            px = float(prepared[t][0].iloc[i]["close"])
            invested += pos.shares * px
        return cash, invested

    def apply_cost(notional: float) -> float:
        return abs(notional) * (cost_bps + slip_bps) / 10_000.0

    def close_pos(t: str, day: pd.Timestamp, px: float, reason: str) -> None:
        nonlocal cash
        pos = positions.pop(t)
        proceeds = pos.shares * px
        fee = apply_cost(proceeds)
        cash += proceeds - fee
        ret = px / pos.entry_px - 1.0
        trades.append(
            {
                "ticker": t,
                "entry_date": str(pos.entry_date.date()),
                "exit_date": str(day.date()),
                "entry_px": pos.entry_px,
                "exit_px": px,
                "shares": pos.shares,
                "notional_entry": pos.cost_basis,
                "notional_exit": proceeds,
                "fee": fee,
                "ret": ret,
                "pnl": proceeds - fee - pos.cost_basis,
                "reason": reason,
                "exit_id": pos.exit_id,
                "hold_days": int((day - pos.entry_date).days),
            }
        )
        ledger.append(
            {
                "date": str(day.date()),
                "ticker": t,
                "side": "SELL",
                "px": px,
                "shares": pos.shares,
                "notional": proceeds,
                "fee": fee,
                "cash_after": cash,
                "reason": reason,
            }
        )

    def open_pos(t: str, day: pd.Timestamp, px: float, dollars: float, exit_id: str, atr: float) -> None:
        nonlocal cash
        if dollars <= 0 or cash <= 0:
            return
        dollars = min(dollars, cash)
        fee = apply_cost(dollars)
        spend = dollars - fee
        if spend <= 0:
            return
        shares = spend / px
        cash -= dollars
        positions[t] = Position(
            ticker=t,
            shares=shares,
            entry_px=px,
            entry_date=day,
            entry_atr=atr,
            exit_id=exit_id,
            cost_basis=spend,
        )
        ledger.append(
            {
                "date": str(day.date()),
                "ticker": t,
                "side": "BUY",
                "px": px,
                "shares": shares,
                "notional": dollars,
                "fee": fee,
                "cash_after": cash,
                "reason": "yorb_push",
            }
        )

    for day in all_dates:
        # --- exits at open ---
        for t in list(positions.keys()):
            i = date_idx[t].get(day)
            if i is None or i < 1:
                continue
            d, feat, _ = prepared[t]
            pos = positions[t]
            fr = feat.iloc[i]
            exit_sig, reason = check_exit_ext(
                exit_id=pos.exit_id,
                fr=fr,
                feat=feat,
                i=i,
                entry_px=pos.entry_px,
                entry_atr=pos.entry_atr,
            )
            if exit_sig:
                px = float(d.iloc[i]["open"]) * (1.0 - slip_bps / 10_000.0)
                close_pos(t, day, px, reason)

        # --- rebalance ---
        rebal_key = None
        if rebalance == "annual":
            rebal_key = day.year
        elif rebalance == "quarterly":
            rebal_key = (day.year, (day.month - 1) // 3)
        if rebalance != "none" and rebal_key != last_rebal_key and positions:
            last_rebal_key = rebal_key
            total_eq = cash + sum(
                positions[t].shares * float(prepared[t][0].iloc[date_idx[t][day]]["close"])
                for t in positions
                if day in date_idx[t]
            )
            target_w = min(max_weight, 1.0 / max(len(positions), 1))
            for t in list(positions.keys()):
                if day not in date_idx[t]:
                    continue
                px = float(prepared[t][0].iloc[date_idx[t][day]]["open"])
                cur_val = positions[t].shares * px
                tgt_val = total_eq * target_w
                if abs(cur_val - tgt_val) / max(total_eq, 1) < 0.02:
                    continue
                if cur_val > tgt_val:
                    sell_val = cur_val - tgt_val
                    sell_shares = sell_val / px
                    positions[t].shares -= sell_shares
                    fee = apply_cost(sell_val)
                    cash += sell_val - fee
                    ledger.append(
                        {
                            "date": str(day.date()),
                            "ticker": t,
                            "side": "SELL_REBAL",
                            "px": px,
                            "shares": sell_shares,
                            "notional": sell_val,
                            "fee": fee,
                            "cash_after": cash,
                            "reason": "rebalance",
                        }
                    )
                else:
                    buy_val = min(tgt_val - cur_val, cash)
                    if buy_val > 0:
                        fee = apply_cost(buy_val)
                        spend = buy_val - fee
                        add_sh = spend / px
                        positions[t].shares += add_sh
                        positions[t].cost_basis += spend
                        cash -= buy_val
                        ledger.append(
                            {
                                "date": str(day.date()),
                                "ticker": t,
                                "side": "BUY_REBAL",
                                "px": px,
                                "shares": add_sh,
                                "notional": buy_val,
                                "fee": fee,
                                "cash_after": cash,
                                "reason": "rebalance",
                            }
                        )

        # --- entries at open ---
        signals: List[Tuple[str, float, float]] = []  # ticker, open_px, atr
        for t in tickers:
            if t in positions:
                continue
            i = date_idx[t].get(day)
            if i is None or i < 2:
                continue
            d, feat, rsi_os = prepared[t]
            if not entry_signal(feat, d, i, "yorb_push", rsi_os):
                continue
            px = float(d.iloc[i]["open"]) * (1.0 + slip_bps / 10_000.0)
            atr = float(feat.iloc[i]["atr14_p"]) if pd.notna(feat.iloc[i]["atr14_p"]) else 0.0
            signals.append((t, px, atr))

        if len(signals) > 1:
            contested_days += 1

        if signals and cash > 0:
            total_eq_pre = cash + sum(
                positions[t].shares * float(prepared[t][0].iloc[date_idx[t][day]]["close"])
                for t in positions
                if day in date_idx[t]
            )
            max_dollars = total_eq_pre * max_weight

            if alloc in ("equal_sleeve",):
                budgets = {t: min(sleeve, cash / max(len(signals), 1), max_dollars) for t, _, _ in signals}
            elif alloc in ("equal_active", "shared_signal"):
                each = cash / len(signals)
                budgets = {t: min(each, max_dollars) for t, _, _ in signals}
            elif alloc == "vol":
                inv = []
                for t, _, _ in signals:
                    d = prepared[t][0]
                    i = date_idx[t][day]
                    rets = d["close"].astype(float).pct_change().iloc[max(0, i - vol_lookback) : i]
                    vol = float(rets.std()) if len(rets) > 5 else np.nan
                    inv.append(1.0 / vol if vol and vol > 1e-8 else 1.0)
                s = sum(inv) or 1.0
                budgets = {}
                for (t, _, _), w in zip(signals, inv):
                    budgets[t] = min(cash * (w / s), max_dollars)
            else:
                budgets = {t: min(cash / len(signals), max_dollars) for t, _, _ in signals}

            # Cap total budgets to available cash (no implicit leverage)
            total_budget = sum(budgets.values())
            if total_budget > cash and total_budget > 0:
                scale = cash / total_budget
                budgets = {t: v * scale for t, v in budgets.items()}

            for t, px, atr in signals:
                open_pos(t, day, px, budgets.get(t, 0.0), exits[t], atr)

        # --- mark to market ---
        c, inv = mtm(day)
        eq = c + inv
        n_pos = len(positions)
        exposure = inv / eq if eq > 0 else 0.0
        idle_cash_sum += c
        exposure_sum += exposure
        # weight diagnostics
        max_w = 0.0
        for t, pos in positions.items():
            if day in date_idx[t]:
                px = float(prepared[t][0].iloc[date_idx[t][day]]["close"])
                max_w = max(max_w, pos.shares * px / eq if eq > 0 else 0.0)
        equity_rows.append(
            {
                "date": day,
                "equity": eq,
                "cash": c,
                "invested": inv,
                "n_pos": n_pos,
                "exposure": exposure,
                "max_weight": max_w,
            }
        )

    # Flat remaining at last close
    if positions and all_dates:
        day = all_dates[-1]
        for t in list(positions.keys()):
            if day in date_idx[t]:
                px = float(prepared[t][0].iloc[date_idx[t][day]]["close"])
                close_pos(t, day, px, "eod_flat")
        if equity_rows:
            equity_rows[-1]["equity"] = cash
            equity_rows[-1]["cash"] = cash
            equity_rows[-1]["invested"] = 0.0
            equity_rows[-1]["n_pos"] = 0
            equity_rows[-1]["exposure"] = 0.0

    eq_df = pd.DataFrame(equity_rows)
    tr_df = pd.DataFrame(trades)
    led_df = pd.DataFrame(ledger)
    n_days = max(len(eq_df), 1)
    util = {
        "avg_cash": idle_cash_sum / n_days,
        "avg_exposure": exposure_sum / n_days,
        "contested_signal_days": contested_days,
        "n_trades": len(tr_df),
        "final_cash": cash,
        "capital": capital,
        "alloc": alloc,
        "max_weight": max_weight,
        "rebalance": rebalance,
    }
    return PortResult(eq_df, tr_df, led_df, util)


def passive_equal_hold(
    books: Dict[str, pd.DataFrame],
    *,
    capital: float,
    start: Optional[pd.Timestamp] = None,
    end: Optional[pd.Timestamp] = None,
    rebalance: str = "none",
) -> pd.DataFrame:
    """Buy-and-hold equal weight of identical securities (passive control)."""
    tickers = list(books.keys())
    if not tickers:
        return pd.DataFrame()
    frames = []
    for t in tickers:
        d = books[t][["date", "close"]].copy()
        d["date"] = pd.to_datetime(d["date"])
        d = d.set_index("date")["close"].rename(t)
        frames.append(d)
    wide = pd.concat(frames, axis=1).sort_index().ffill()
    if start is not None:
        wide = wide[wide.index >= pd.Timestamp(start)]
    if end is not None:
        wide = wide[wide.index < pd.Timestamp(end)]
    wide = wide.dropna(how="all")
    if wide.empty:
        return pd.DataFrame()
    # initial equal buy
    n = wide.shape[1]
    cash_per = capital / n
    shares = {t: cash_per / float(wide[t].iloc[0]) for t in wide.columns if np.isfinite(wide[t].iloc[0]) and wide[t].iloc[0] > 0}
    rows = []
    last_key = None
    for day, row in wide.iterrows():
        if rebalance in ("annual", "quarterly"):
            key = day.year if rebalance == "annual" else (day.year, (day.month - 1) // 3)
            if last_key is not None and key != last_key:
                # equalize
                vals = {t: shares.get(t, 0) * float(row[t]) for t in wide.columns if np.isfinite(row[t])}
                total = sum(vals.values())
                each = total / max(len(vals), 1)
                for t in vals:
                    px = float(row[t])
                    if px > 0:
                        shares[t] = each / px
            last_key = key
        eq = sum(shares.get(t, 0) * float(row[t]) for t in wide.columns if np.isfinite(row[t]))
        rows.append({"date": day, "equity": eq, "cash": 0.0, "invested": eq, "n_pos": len(shares), "exposure": 1.0})
    return pd.DataFrame(rows)


# =============================================================================
# Phase 0 — GCC accounting validation
# =============================================================================

def phase0_gcc_accounting() -> Path:
    out = HUB / "phase0_gcc_accounting"
    out.mkdir(parents=True, exist_ok=True)
    _plog("phase0: validate GCC accounting issues")
    lines = [
        "# Phase 0 — GCC accounting validation",
        "",
        "Prior hub: `yorb_generalized_capital_cycle_study`",
        "",
        "## Issues confirmed",
        "",
        "1. **No-trade sentinel contamination**: Phase 12 walk-forward averaged `score` including "
        "`−1e9` rows → mean scores like `−1.64e8`. Fix: `score_clean` / cash treatment (0.0).",
        "2. **Pseudo-portfolio**: Phase 13 averaged independent per-name NAV curves (each starting "
        f"at ${CAPITAL:,.0f}), which double-counts capital and cannot model competing signals or "
        "unused cash. Fix: `simulate_shared_capital` with one cash pool.",
        "3. **trades=0 / no_trade=True** on portfolio board despite multi-year equity growth — "
        "because trades were not passed through the combiner.",
        "",
    ]
    # Demonstrate sentinel vs clean on a short WF slice
    demo_rows = []
    for t in ["DINO", "KEEL", "AAPL"]:
        try:
            en = load_enriched(t)
            en["date"] = pd.to_datetime(en["date"])
            # last 1y window may or may not trade
            end = en["date"].iloc[-1]
            start = end - pd.DateOffset(years=1)
            test = en[(en["date"] >= start) & (en["date"] <= end)].reset_index(drop=True)
            eq, tr = backtest_exit_ext(test, exit_id="base_lose_or")
            raw = equity_metrics(eq, tr, t, "raw")
            clean = oos_metrics(eq, tr, t, "clean", capital=CAPITAL)
            demo_rows.append(
                {
                    "ticker": t,
                    "trades": raw.get("trades"),
                    "raw_score": raw.get("score"),
                    "clean_score": clean.get("score_clean"),
                    "no_trade": raw.get("no_trade"),
                }
            )
        except Exception as exc:
            demo_rows.append({"ticker": t, "error": str(exc)})
    demo = pd.DataFrame(demo_rows)
    demo.to_csv(out / "sentinel_demo.csv", index=False)

    # Shared vs averaged NAV on a 4-name sleeve
    sleeve = ["DINO", "UTHR", "MTSI", "CLF"]
    books = {}
    for t in sleeve:
        try:
            books[t] = load_enriched(t)
        except Exception:
            pass
    exits = {t: "base_lose_or" for t in books}
    shared = simulate_shared_capital(books, exits, capital=40_000.0, alloc="equal_sleeve", max_weight=0.35)
    # Averaged independent sleeves (GCC-style)
    eqs = []
    for t in books:
        eq, _ = backtest_exit_ext(books[t], exit_id="base_lose_or")
        s = eq.set_index(pd.to_datetime(eq["date"]))["equity"] / CAPITAL
        eqs.append(s.rename(t))
    wide = pd.concat(eqs, axis=1).sort_index().ffill()
    avg_nav = wide.mean(axis=1) * 40_000.0
    cmp = pd.DataFrame(
        {
            "shared_final": [float(shared.equity["equity"].iloc[-1]) if len(shared.equity) else np.nan],
            "shared_trades": [len(shared.trades)],
            "shared_avg_exposure": [shared.util.get("avg_exposure")],
            "avg_nav_final": [float(avg_nav.iloc[-1]) if len(avg_nav) else np.nan],
            "avg_nav_method": ["mean of independent $10k NAVs × 4"],
        }
    )
    cmp.to_csv(out / "shared_vs_averaged.csv", index=False)
    lines += [
        "## Sentinel demo",
        "",
        demo.to_string(index=False),
        "",
        "## Shared-capital vs averaged NAV (DINO/UTHR/MTSI/CLF, Lose OR)",
        "",
        cmp.to_string(index=False),
        "",
        "All subsequent phases use shared-capital + score_clean.",
        "",
    ]
    (out / "ACCOUNTING.md").write_text("\n".join(lines))
    _plog("phase0: done")
    return out / "ACCOUNTING.md"


# =============================================================================
# Phase 1 — Universes + SP600 ranking
# =============================================================================

def phase1_universes(*, max_sp600: Optional[int] = None, workers: int = 4) -> Path:
    out = HUB / "phase1_universes"
    out.mkdir(parents=True, exist_ok=True)
    _plog("phase1: universes + SP600 ranking")

    pit_notes = [
        "# Universe construction",
        "",
        "**Point-in-time index membership is NOT available.**",
        "S&P 600 list is current Wikipedia → **survivor-only**.",
        "Named large/mid/speculative lists are retrospective research candidates, "
        "not historically known winners at each train cutoff.",
        "Walk-forward security selection uses training-window metrics only; "
        "identity of exceptional OOS winners is measured after the fact for diagnostics.",
        "",
    ]

    # Load / refresh SP600 list
    sp600_path = out / "sp600_current.csv"
    gcc_sp = PRIOR["gcc"] / "phase2_universes" / "sp600_current.csv"
    try:
        sp600 = wiki_table_symbols("https://en.wikipedia.org/wiki/List_of_S%26P_600_companies")
        sp600.to_csv(sp600_path, index=False)
        pit_notes.append(f"- Fresh S&P 600 wiki pull: n={len(sp600)} (survivor-only).")
    except Exception as exc:
        if gcc_sp.exists():
            sp600 = pd.read_csv(gcc_sp)
            sp600.to_csv(sp600_path, index=False)
            pit_notes.append(f"- Wiki pull failed ({exc}); reused GCC list n={len(sp600)}.")
        else:
            sp600 = pd.DataFrame(columns=["symbol", "name", "sector"])
            pit_notes.append(f"- S&P 600 unavailable: {exc}")

    # Named candidates coverage
    named = []
    for cap, syms in (
        ("large", LARGE_CANDIDATES),
        ("mid", MID_CANDIDATES),
        ("speculative", SPECULATIVE_CANDIDATES),
    ):
        for t in syms:
            try:
                en = load_enriched(t)
                years = (pd.to_datetime(en["date"].iloc[-1]) - pd.to_datetime(en["date"].iloc[0])).days / 365.25
                named.append(
                    {
                        "ticker": t,
                        "cap_class": cap,
                        "sector": SECTOR_MAP.get(t, ""),
                        "behaviour": BEHAVIOUR_MAP.get(t, ""),
                        "n_bars": len(en),
                        "hist_years": years,
                        "start": str(pd.Timestamp(en["date"].iloc[0]).date()),
                        "end": str(pd.Timestamp(en["date"].iloc[-1]).date()),
                        "ok": True,
                    }
                )
            except Exception as exc:
                named.append({"ticker": t, "cap_class": cap, "ok": False, "error": str(exc)[:160]})
            _plog(f"phase1 named {t}")
    named_df = pd.DataFrame(named)
    named_df.to_csv(out / "named_candidates.csv", index=False)

    # SP600 complete ranking (base_lose_or)
    syms = sp600["symbol"].tolist() if len(sp600) else []
    if max_sp600 is not None:
        syms = syms[: max_sp600]
    rank_rows: List[Dict] = []
    _plog(f"phase1: SP600 rank n={len(syms)} workers={workers}")
    if syms:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(_worker_sp600_rank, t): t for t in syms}
            for fut in as_completed(futs):
                r = fut.result()
                if r:
                    rank_rows.append(r)
                if len(rank_rows) % 25 == 0:
                    _plog(f"phase1 SP600 progress {len(rank_rows)}/{len(syms)}")
    rank = pd.DataFrame(rank_rows)
    if len(rank) and "error" in rank.columns:
        errs = rank[rank["error"].notna()] if "error" in rank.columns else pd.DataFrame()
        ok = rank[rank.get("error").isna()] if "error" in rank.columns else rank
        # also drop rows that only have error
        ok = rank.dropna(subset=["cagr"]) if "cagr" in rank.columns else rank
        errs.to_csv(out / "sp600_load_errors.csv", index=False)
    else:
        ok = rank
    if len(ok):
        # Qualification: coverage, liquidity, positive train-like full-hist filter (research ranking)
        ok = ok.copy()
        ok["qualified"] = (
            (ok["hist_years"] >= 8)
            & (ok["cagr"] > 0)
            & (ok["trades"] >= 3)
            & (ok["score"] > 0)
        )
        if "median_dollar_vol" in ok.columns:
            med = ok["median_dollar_vol"].median()
            ok["qualified"] = ok["qualified"] & (
                ok["median_dollar_vol"].isna() | (ok["median_dollar_vol"] >= med * 0.25)
            )
        ok = ok.sort_values(["qualified", "score", "calmar", "cagr"], ascending=[False, False, False, False])
        ok.to_csv(out / "sp600_full_ranking.csv", index=False)
        # Merge sectors from wiki
        if "sector" in sp600.columns:
            ok = ok.merge(sp600.rename(columns={"symbol": "ticker"})[["ticker", "sector", "name"]], on="ticker", how="left")
            ok.to_csv(out / "sp600_full_ranking.csv", index=False)
        small_cands = ok[ok["qualified"]].head(30)
        small_cands.to_csv(out / "smallcap_candidates.csv", index=False)
        pit_notes.append(
            f"- SP600 ranked n_ok={len(ok)} qualified={int(ok['qualified'].sum())}; "
            f"top-30 candidates written (survivor-only)."
        )
    else:
        small_cands = pd.DataFrame()
        (out / "sp600_full_ranking.csv").write_text("")
        (out / "smallcap_candidates.csv").write_text("")
        pit_notes.append("- SP600 ranking empty.")

    # Retrospective P5 example smalls: two different sectors from qualified
    p5_small = []
    if len(small_cands):
        seen_sec = set()
        for _, r in small_cands.iterrows():
            sec = str(r.get("sector") or "Unknown")
            # avoid semi/tech heavy if possible for diversified example
            if sec in seen_sec:
                continue
            p5_small.append(str(r["ticker"]))
            seen_sec.add(sec)
            if len(p5_small) >= 2:
                break
        if len(p5_small) < 2:
            p5_small = small_cands["ticker"].head(2).tolist()

    universes = {
        "large": LARGE_CANDIDATES,
        "mid": MID_CANDIDATES,
        "speculative": SPECULATIVE_CANDIDATES,
        "small_candidates": small_cands["ticker"].tolist() if len(small_cands) else [],
        "p5_example": {
            "large": ["AAPL", "NVDA", "MRVL", "MA", "COST", "PANW"],
            "mid": ["DINO", "UTHR", "MTSI", "USFD"],
            "small": p5_small,
        },
        "pit_limitation": "survivor_only_no_pit_membership",
    }
    (out / "universes.json").write_text(json.dumps(universes, indent=2))
    pit_notes += ["", "## Named coverage", "", named_df.to_string(index=False), ""]
    (out / "UNIVERSES.md").write_text("\n".join(pit_notes))
    _plog("phase1: done")
    return out / "UNIVERSES.md"


# =============================================================================
# Phase 2 — Individual walk-forward leaderboard
# =============================================================================

def _train_select_exit(en: pd.DataFrame, exits: Sequence[str]) -> Tuple[str, float]:
    best_eid, best_sc = "base_lose_or", -1e18
    for eid in exits:
        if eid not in VALID_EXIT_IDS and eid != "protect_floor_only":
            continue
        eq, tr = backtest_exit_ext(en, exit_id=eid)
        m = equity_metrics(eq, tr, "train", eid)
        sc = clean_score(m)
        if sc > best_sc:
            best_sc, best_eid = sc, eid
    return best_eid, best_sc


def _worker_individual_wf(ticker: str) -> List[Dict]:
    """Process-pool worker: all WF schemas for one ticker."""
    import pandas as pd
    from live.yorb_gcc_core import backtest_exit_ext, buy_hold_on
    from live.yorb_cross_cap_portfolio_study import (
        LARGE_CANDIDATES,
        MID_CANDIDATES,
        SPECULATIVE_CANDIDATES,
        SECTOR_MAP,
        BEHAVIOUR_MAP,
        FIXED_EXIT_HYP,
        PRIORITY_EXITS,
        WF_SCHEMAS,
        CAPITAL,
        load_enriched,
        _train_select_exit,
        oos_metrics,
    )

    rows: List[Dict] = []
    try:
        en = load_enriched(ticker)
    except Exception as exc:
        return [{"ticker": ticker, "error": str(exc)[:160]}]
    en = en.copy()
    en["date"] = pd.to_datetime(en["date"])
    cap = (
        "large" if ticker in LARGE_CANDIDATES else
        "mid" if ticker in MID_CANDIDATES else
        "speculative" if ticker in SPECULATIVE_CANDIDATES else
        "small"
    )
    # Small-caps: two annual schemas only (skip overlapping train10_test3)
    schemas = WF_SCHEMAS if cap != "small" else [s for s in WF_SCHEMAS if s[0] != "train10_test3"]
    hyp = FIXED_EXIT_HYP.get(ticker)

    for schema, train_y, test_y in schemas:
        start = en["date"].iloc[0]
        end = en["date"].iloc[-1]
        cursor = start + pd.DateOffset(years=train_y)
        step = 1 if test_y == 1 else test_y
        while cursor + pd.DateOffset(years=test_y) <= end + pd.Timedelta(days=7):
            train = en[(en["date"] >= cursor - pd.DateOffset(years=train_y)) & (en["date"] < cursor)]
            test = en[(en["date"] >= cursor) & (en["date"] < cursor + pd.DateOffset(years=test_y))]
            if len(train) < 200 or len(test) < 40:
                cursor += pd.DateOffset(years=step)
                continue
            best_eid, best_sc = _train_select_exit(train, PRIORITY_EXITS)
            strategies = [(e, f"univ_{e}") for e in PRIORITY_EXITS]
            strategies.append((best_eid, "train_selected"))
            if hyp and hyp not in dict(strategies):
                strategies.append((hyp, "fixed_hypothesis"))
            for eid, tag in strategies:
                eq, tr = backtest_exit_ext(test, exit_id=eid)
                m = oos_metrics(eq, tr, ticker, tag, capital=CAPITAL)
                m.update(
                    {
                        "ticker": ticker,
                        "cap_class": cap,
                        "sector": SECTOR_MAP.get(ticker, ""),
                        "behaviour": BEHAVIOUR_MAP.get(ticker, ""),
                        "schema": schema,
                        "train_y": train_y,
                        "test_y": test_y,
                        "fold_start": str(cursor.date()),
                        "fold_end": str((cursor + pd.DateOffset(years=test_y)).date()),
                        "strategy": tag,
                        "exit_id": eid,
                        "train_best_score": best_sc,
                        "train_best_exit": best_eid,
                    }
                )
                rows.append(m)
            bh_m, _ = buy_hold_on(test, ticker)
            bh_m.update(
                {
                    "ticker": ticker,
                    "cap_class": cap,
                    "schema": schema,
                    "train_y": train_y,
                    "test_y": test_y,
                    "fold_start": str(cursor.date()),
                    "strategy": "buy_hold",
                    "exit_id": "buy_hold",
                    "score_clean": float(bh_m.get("score") or 0.0),
                }
            )
            rows.append(bh_m)
            cursor += pd.DateOffset(years=step)

    # Expanding annual: named large/mid/spec only (not small)
    if cap != "small":
        end = en["date"].iloc[-1]
        first_test = en["date"].iloc[0] + pd.DateOffset(years=5)
        for y in range(int(first_test.year), int(end.year)):
            cursor = pd.Timestamp(f"{y}-01-01")
            if cursor >= end:
                break
            train = en[en["date"] < cursor]
            test = en[(en["date"] >= cursor) & (en["date"] < cursor + pd.DateOffset(years=1))]
            if len(train) < 200 or len(test) < 40:
                continue
            best_eid, best_sc = _train_select_exit(train, PRIORITY_EXITS)
            for eid, tag in [(e, f"univ_{e}") for e in PRIORITY_EXITS] + [(best_eid, "train_selected")]:
                eq, tr = backtest_exit_ext(test, exit_id=eid)
                m = oos_metrics(eq, tr, ticker, tag, capital=CAPITAL)
                m.update(
                    {
                        "ticker": ticker,
                        "schema": "expanding_annual",
                        "train_y": "expanding",
                        "test_y": 1,
                        "fold_start": str(cursor.date()),
                        "strategy": tag,
                        "exit_id": eid,
                        "train_best_score": best_sc,
                        "train_best_exit": best_eid,
                        "cap_class": cap,
                        "sector": SECTOR_MAP.get(ticker, ""),
                        "behaviour": BEHAVIOUR_MAP.get(ticker, ""),
                    }
                )
                rows.append(m)
    return rows


def phase2_individual_wf(*, workers: int = 6) -> Path:
    out = HUB / "phase2_individual_wf"
    out.mkdir(parents=True, exist_ok=True)
    _plog("phase2: individual walk-forward (parallel)")

    uni_path = HUB / "phase1_universes" / "universes.json"
    if not uni_path.exists():
        phase1_universes()
    uni = json.loads(uni_path.read_text())
    tickers = list(
        dict.fromkeys(
            LARGE_CANDIDATES
            + MID_CANDIDATES
            + SPECULATIVE_CANDIDATES
            + uni.get("small_candidates", [])[:20]
        )
    )

    rows: List[Dict] = []
    done = 0
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_worker_individual_wf, t): t for t in tickers}
        for fut in as_completed(futs):
            t = futs[fut]
            try:
                part = fut.result()
            except Exception as exc:
                _plog(f"phase2 fail {t}: {exc}")
                continue
            rows.extend([r for r in part if "error" not in r or "cagr" in r])
            done += 1
            _plog(f"phase2 {t} ({done}/{len(tickers)})")

    wf = pd.DataFrame(rows)
    wf.to_csv(out / "individual_walkforward.csv", index=False)

    if len(wf):
        traded = wf.copy()
        agg = (
            traded.groupby(["ticker", "strategy", "cap_class"], dropna=False)
            .agg(
                mean_cagr=("cagr", "mean"),
                mean_calmar=("calmar", "mean"),
                mean_sharpe=("sharpe", "mean"),
                mean_mdd=("mdd", "mean"),
                mean_score_clean=("score_clean", "mean"),
                median_cagr=("cagr", "median"),
                n_folds=("fold_start", "count"),
                pos_fold_frac=("cagr", lambda s: float((s > 0).mean())),
            )
            .reset_index()
            .sort_values(["mean_score_clean", "mean_calmar"], ascending=False)
        )
        agg.to_csv(out / "individual_leaderboard.csv", index=False)
        cohort = (
            traded.groupby(["cap_class", "strategy"])
            .agg(
                mean_cagr=("cagr", "mean"),
                mean_calmar=("calmar", "mean"),
                mean_sharpe=("sharpe", "mean"),
                mean_mdd=("mdd", "mean"),
                mean_score_clean=("score_clean", "mean"),
                n=("ticker", "count"),
            )
            .reset_index()
            .sort_values("mean_score_clean", ascending=False)
        )
        cohort.to_csv(out / "cohort_leaderboard.csv", index=False)
        exit_pers = (
            traded[traded["strategy"].str.startswith("univ_") | (traded["strategy"] == "train_selected")]
            .groupby(["strategy", "schema"])
            .agg(mean_cagr=("cagr", "mean"), mean_score_clean=("score_clean", "mean"), mean_calmar=("calmar", "mean"))
            .reset_index()
        )
        exit_pers.to_csv(out / "exit_family_persistence.csv", index=False)
    else:
        agg = cohort = pd.DataFrame()

    lines = [
        "# Phase 2 — Individual-name walk-forward",
        "",
        "OOS metrics use `score_clean` (cash/0 for no-trade; never −1e9 in means).",
        "",
        "## Top individual (all schemas pooled)",
        "",
        (agg.head(40).to_string(index=False) if len(agg) else "_empty_"),
        "",
        "## Cohort leaderboard",
        "",
        (cohort.to_string(index=False) if len(cohort) else "_empty_"),
        "",
    ]
    (out / "INDIVIDUAL_WF.md").write_text("\n".join(lines))
    _plog("phase2: done")
    return out / "INDIVIDUAL_WF.md"


# =============================================================================
# Phase 3 — Portfolio construction & walk-forward
# =============================================================================

def _eligible_at(
    train_cutoff: pd.Timestamp,
    books: Dict[str, pd.DataFrame],
    *,
    min_years: float = 5.0,
) -> List[str]:
    out = []
    for t, en in books.items():
        d = pd.to_datetime(en["date"])
        hist = en[d < train_cutoff]
        if len(hist) < 252 * min_years:
            continue
        out.append(t)
    return out


def _train_metrics_map(
    books: Dict[str, pd.DataFrame],
    eligible: Sequence[str],
    train_start: pd.Timestamp,
    train_end: pd.Timestamp,
    exit_id: str = "base_lose_or",
) -> pd.DataFrame:
    rows = []
    for t in eligible:
        en = books[t]
        d = pd.to_datetime(en["date"])
        train = en[(d >= train_start) & (d < train_end)].reset_index(drop=True)
        if len(train) < 200:
            continue
        eq, tr = backtest_exit_ext(train, exit_id=exit_id)
        m = oos_metrics(eq, tr, t, exit_id, capital=CAPITAL)
        feats = causal_behaviour_features(en, asof=train_end - pd.Timedelta(days=1))
        rows.append(
            {
                "ticker": t,
                "cagr": m.get("cagr"),
                "calmar": m.get("calmar"),
                "sharpe": m.get("sharpe"),
                "score_clean": m.get("score_clean"),
                "engine_score": m.get("engine_score") if not m.get("no_trade") else 0.0,
                "mdd": m.get("mdd"),
                "trades": m.get("trades"),
                "sector": SECTOR_MAP.get(t, str(feats.get("sector") or "Unknown")),
                "behaviour": BEHAVIOUR_MAP.get(t, "unknown"),
                "cap_class": (
                    "large" if t in LARGE_CANDIDATES else
                    "mid" if t in MID_CANDIDATES else
                    "speculative" if t in SPECULATIVE_CANDIDATES else "small"
                ),
                "ann_vol": feats.get("ann_vol"),
            }
        )
    return pd.DataFrame(rows)


def select_basket(
    metrics: pd.DataFrame,
    method: str,
    *,
    n: int,
    rng: np.random.Generator,
    cap_targets: Optional[Dict[str, int]] = None,
    limit_semi_tech: bool = False,
) -> List[str]:
    if metrics.empty:
        return []
    df = metrics.copy()
    df = df[df["trades"].fillna(0) >= 1]
    if df.empty:
        df = metrics.copy()

    def take_diverse(sorted_df: pd.DataFrame, key: str) -> List[str]:
        picked = []
        seen = set()
        semi_count = 0
        for _, r in sorted_df.iterrows():
            t = str(r["ticker"])
            sec = str(r.get(key) or "")
            if limit_semi_tech and SECTOR_MAP.get(t, "") in SEMI_TECH:
                if semi_count >= max(2, n // 4):
                    continue
                semi_count += 1
            if method.endswith("diversified") or method in ("E_sector", "G_behaviour", "F_cap"):
                if sec in seen and len(picked) < n:
                    # allow later if needed
                    pass
                else:
                    seen.add(sec)
            picked.append(t)
            if len(picked) >= n:
                break
        return picked

    if method == "A_equal_broad":
        return df["ticker"].tolist()[:n]
    if method == "B_cagr":
        return df.sort_values("cagr", ascending=False)["ticker"].head(n).tolist()
    if method == "C_calmar":
        return df.sort_values("calmar", ascending=False)["ticker"].head(n).tolist()
    if method == "D_engine_score":
        return df.sort_values("engine_score", ascending=False)["ticker"].head(n).tolist()
    if method == "E_sector":
        return take_diverse(df.sort_values("score_clean", ascending=False), "sector")
    if method == "F_cap":
        # capitalization-diversified
        if cap_targets:
            picked = []
            for cap, k in cap_targets.items():
                sub = df[df["cap_class"] == cap].sort_values("score_clean", ascending=False)
                picked.extend(sub["ticker"].head(k).tolist())
            return picked[:n]
        return take_diverse(df.sort_values("score_clean", ascending=False), "cap_class")
    if method == "G_behaviour":
        return take_diverse(df.sort_values("score_clean", ascending=False), "behaviour")
    if method == "H_random":
        pool = df["ticker"].tolist()
        if len(pool) <= n:
            return pool
        return list(rng.choice(pool, size=n, replace=False))
    return df.sort_values("score_clean", ascending=False)["ticker"].head(n).tolist()


def _resolve_exits(
    basket: Sequence[str],
    exit_mode: str,
    books: Dict[str, pd.DataFrame],
    train_start: pd.Timestamp,
    train_end: pd.Timestamp,
    class_exit: Dict[str, str],
    cache: Dict[Tuple[str, str], str],
) -> Dict[str, str]:
    exits: Dict[str, str] = {}
    for t in basket:
        if exit_mode == "univ_base_lose_or":
            exits[t] = "base_lose_or"
        elif exit_mode == "univ_pct_50":
            exits[t] = "pct_50"
        elif exit_mode == "univ_pct_100":
            exits[t] = "pct_100"
        elif exit_mode == "univ_protect_floor_only":
            exits[t] = "protect_floor_only"
        elif exit_mode == "train_selected":
            key = (t, str(train_end.date()))
            if key not in cache:
                en = books[t]
                d = pd.to_datetime(en["date"])
                trn = en[(d >= train_start) & (d < train_end)].reset_index(drop=True)
                eid, _ = _train_select_exit(trn, PRIORITY_EXITS)
                cache[key] = eid
            exits[t] = cache[key]
        elif exit_mode == "behaviour_class":
            exits[t] = class_exit.get(BEHAVIOUR_MAP.get(t, ""), "base_lose_or")
        else:
            exits[t] = "base_lose_or"
    return exits


def _eval_port(
    books: Dict[str, pd.DataFrame],
    basket: Sequence[str],
    exits: Dict[str, str],
    *,
    label: str,
    method: str,
    exit_mode: str,
    alloc: str,
    reb: str,
    mw: float,
    schema: str,
    train_end: pd.Timestamp,
    test_end: pd.Timestamp,
) -> Dict:
    sub = {t: books[t] for t in basket if t in books}
    res = simulate_shared_capital(
        sub,
        {t: exits[t] for t in sub},
        capital=PORTFOLIO_CAPITAL,
        start=train_end,
        end=test_end,
        alloc=alloc,
        max_weight=mw,
        rebalance=reb,
    )
    m = oos_metrics(res.equity, res.trades, label, exit_mode, capital=PORTFOLIO_CAPITAL)
    bh = passive_equal_hold(sub, capital=PORTFOLIO_CAPITAL, start=train_end, end=test_end, rebalance=reb)
    bh_m = oos_metrics(bh, pd.DataFrame(), label, "passive_bh", capital=PORTFOLIO_CAPITAL) if len(bh) else {}
    return {
        **{k: m.get(k) for k in ("final", "net", "cagr", "mdd", "calmar", "sharpe", "trades", "score_clean", "no_trade")},
        "label": label,
        "method": method,
        "exit_mode": exit_mode,
        "alloc": alloc,
        "rebalance": reb,
        "max_weight": mw,
        "schema": schema,
        "fold_start": str(train_end.date()),
        "fold_end": str(test_end.date()),
        "n_names": len(sub),
        "basket": ",".join(sub.keys()),
        "avg_exposure": res.util.get("avg_exposure"),
        "avg_cash": res.util.get("avg_cash"),
        "contested_days": res.util.get("contested_signal_days"),
        "bh_cagr": bh_m.get("cagr"),
        "bh_mdd": bh_m.get("mdd"),
        "excess_cagr_vs_bh": (m.get("cagr") or 0) - (bh_m.get("cagr") or 0) if bh_m else np.nan,
        "_res": res,
    }


def phase3_portfolios(*, quick: bool = False, n_random: int = 20) -> Path:
    """Core WF grid + targeted sensitivity (avoids full combinatorial explosion)."""
    out = HUB / "phase3_portfolios"
    out.mkdir(parents=True, exist_ok=True)
    _plog("phase3: portfolio walk-forward")

    uni = json.loads((HUB / "phase1_universes" / "universes.json").read_text())
    small = uni.get("small_candidates", [])[:20]
    all_names = list(dict.fromkeys(LARGE_CANDIDATES + MID_CANDIDATES + SPECULATIVE_CANDIDATES + small))
    books: Dict[str, pd.DataFrame] = {}
    for t in all_names:
        try:
            books[t] = load_enriched(t)
        except Exception as exc:
            _plog(f"phase3 load skip {t}: {exc}")

    p5 = uni.get("p5_example", {})
    templates = {
        "P1_large12": {"fixed": LARGE_CANDIDATES[:12], "n": 12, "method": "fixed"},
        "P2_mid12": {"fixed": MID_CANDIDATES[:12], "n": 12, "method": "fixed"},
        "P3_small12": {"fixed": small[:12], "n": 12, "method": "fixed"},
        "P4_mix_4_4_4": {"fixed": None, "n": 12, "method": "F_cap", "cap_targets": {"large": 4, "mid": 4, "small": 4}},
        "P5_mix_6_4_2": {
            "fixed": list(p5.get("large", [])) + list(p5.get("mid", [])) + list(p5.get("small", [])),
            "n": 12,
            "method": "fixed_retrospective",
        },
        "P5_causal_6_4_2": {
            "fixed": None,
            "n": 12,
            "method": "F_cap",
            "cap_targets": {"large": 6, "mid": 4, "small": 2},
            "limit_semi": True,
        },
        "P6_spec_satellite": {
            "fixed": None,
            "n": 12,
            "method": "F_cap",
            "cap_targets": {"large": 5, "mid": 4, "small": 2, "speculative": 1},
        },
        "P20_expanded": {"fixed": None, "n": 20, "method": "E_sector", "limit_semi": True},
        "P30_expanded": {"fixed": None, "n": 30, "method": "E_sector", "limit_semi": True},
        "P20_unconstrained": {"fixed": None, "n": 20, "method": "B_cagr"},
    }

    methods = ["A_equal_broad", "B_cagr", "C_calmar", "D_engine_score", "E_sector", "F_cap", "G_behaviour"]
    exit_modes_core = [
        "univ_base_lose_or",
        "univ_pct_50",
        "univ_pct_100",
        "univ_protect_floor_only",
        "train_selected",
        "behaviour_class",
    ]
    if quick:
        methods = ["B_cagr", "C_calmar", "E_sector", "F_cap"]
        n_random = min(n_random, 8)
        exit_modes_core = ["univ_base_lose_or", "univ_pct_100", "train_selected"]
        templates = {k: v for k, v in templates.items() if k.startswith(("P1", "P2", "P3", "P4", "P5", "P6"))}

    schemas = WF_SCHEMAS if not quick else [("train5_test1", 5, 1), ("train10_test1", 10, 1)]
    port_rows: List[Dict] = []
    exit_cache: Dict[Tuple[str, str], str] = {}
    rng = np.random.default_rng(42)

    for schema, train_y, test_y in schemas:
        max_end = max(pd.to_datetime(b["date"]).max() for b in books.values())
        min_start = min(pd.to_datetime(b["date"]).min() for b in books.values())
        cursor = max(min_start + pd.DateOffset(years=train_y), pd.Timestamp("2008-01-01"))
        while cursor + pd.DateOffset(years=test_y) <= max_end + pd.Timedelta(days=7):
            train_start = cursor - pd.DateOffset(years=train_y)
            train_end = cursor
            test_end = cursor + pd.DateOffset(years=test_y)
            eligible = _eligible_at(train_end, books, min_years=min(train_y, 5))
            if len(eligible) < 8:
                cursor += pd.DateOffset(years=1)
                continue
            metrics = _train_metrics_map(books, eligible, train_start, train_end)
            if metrics.empty:
                cursor += pd.DateOffset(years=1)
                continue

            class_exit = {
                str(beh): ("pct_100" if beh == "speculative" else "base_lose_or")
                for beh, _ in metrics.groupby("behaviour")
            }

            run_list: List[Tuple[str, List[str], str]] = []
            for tname, tcfg in templates.items():
                if tcfg.get("method") in ("fixed", "fixed_retrospective"):
                    basket = [x for x in (tcfg.get("fixed") or []) if x in books and x in eligible]
                    if len(basket) < max(4, tcfg["n"] // 2):
                        continue
                    run_list.append(
                        (tname, basket, "fixed" if tcfg["method"] == "fixed" else "retrospective_p5")
                    )
                else:
                    basket = select_basket(
                        metrics,
                        tcfg["method"],
                        n=tcfg["n"],
                        rng=rng,
                        cap_targets=tcfg.get("cap_targets"),
                        limit_semi_tech=bool(tcfg.get("limit_semi")),
                    )
                    basket = [x for x in basket if x in books]
                    if len(basket) >= 4:
                        run_list.append((tname + "_" + tcfg["method"], basket, tcfg["method"]))

            for method in methods:
                basket = select_basket(
                    metrics,
                    method,
                    n=12,
                    rng=rng,
                    cap_targets={"large": 4, "mid": 4, "small": 4},
                    limit_semi_tech=(method == "E_sector"),
                )
                basket = [x for x in basket if x in books]
                if len(basket) >= 4:
                    run_list.append((f"M12_{method}", basket, method))

            for i in range(n_random):
                basket = select_basket(metrics, "H_random", n=12, rng=rng)
                basket = [x for x in basket if x in books]
                if len(basket) >= 4:
                    run_list.append((f"H_random_{i}", basket, "H_random"))

            # --- Core: equal_sleeve / no rebalance / 25% cap × exit modes ---
            for label, basket, method in run_list:
                modes = exit_modes_core
                if method == "H_random":
                    modes = ["univ_base_lose_or"]
                for exit_mode in modes:
                    exits = _resolve_exits(
                        basket, exit_mode, books, train_start, train_end, class_exit, exit_cache
                    )
                    row = _eval_port(
                        books,
                        basket,
                        exits,
                        label=label,
                        method=method,
                        exit_mode=exit_mode,
                        alloc="equal_sleeve",
                        reb="none",
                        mw=0.25,
                        schema=schema,
                        train_end=train_end,
                        test_end=test_end,
                    )
                    res = row.pop("_res")
                    port_rows.append(row)
                    if (
                        label in ("P5_mix_6_4_2", "P5_causal_6_4_2_F_cap", "P1_large12", "P2_mid12")
                        and exit_mode == "univ_base_lose_or"
                        and schema == "train10_test1"
                    ):
                        tag = f"{label}_{schema}_{train_end.date()}"
                        res.equity.to_csv(out / f"equity_{tag}.csv", index=False)
                        res.trades.to_csv(HUB / "ledgers" / f"trades_{tag}.csv", index=False)
                        res.ledger.to_csv(HUB / "ledgers" / f"ledger_{tag}.csv", index=False)

            # --- Sensitivity: alloc / rebalance / max_weight on causal P5 only ---
            sens_basket = select_basket(
                metrics,
                "F_cap",
                n=12,
                rng=rng,
                cap_targets={"large": 6, "mid": 4, "small": 2},
                limit_semi_tech=True,
            )
            sens_basket = [x for x in sens_basket if x in books]
            # Sensitivity only on train10_test1 and every other calendar year
            if (
                len(sens_basket) >= 4
                and schema == "train10_test1"
                and train_end.year % 2 == 0
            ):
                exits = _resolve_exits(
                    sens_basket, "univ_base_lose_or", books, train_start, train_end, class_exit, exit_cache
                )
                for alloc in ("equal_sleeve", "equal_active", "vol"):
                    for reb in ("none", "annual", "quarterly"):
                        for mw in ((0.10, 0.15, 0.20, 0.25) if not quick else (0.15, 0.25)):
                            if alloc != "equal_sleeve" and reb != "none" and mw not in (0.15, 0.25):
                                continue
                            row = _eval_port(
                                books,
                                sens_basket,
                                exits,
                                label="P5_causal_SENS",
                                method="F_cap",
                                exit_mode="univ_base_lose_or",
                                alloc=alloc,
                                reb=reb,
                                mw=mw,
                                schema=schema,
                                train_end=train_end,
                                test_end=test_end,
                            )
                            row.pop("_res", None)
                            port_rows.append(row)

            _plog(f"phase3 fold complete {schema} {train_end.date()} rows={len(port_rows)}")
            cursor += pd.DateOffset(years=1)

    # Expanding annual selection (Lose OR / F_cap 12 only)
    _plog("phase3: expanding annual schema")
    max_end = max(pd.to_datetime(b["date"]).max() for b in books.values())
    for y in range(2010, int(max_end.year)):
        train_end = pd.Timestamp(f"{y}-01-01")
        test_end = train_end + pd.DateOffset(years=1)
        if test_end > max_end:
            break
        eligible = _eligible_at(train_end, books, min_years=5)
        if len(eligible) < 8:
            continue
        # expanding train from earliest
        train_start = min(pd.to_datetime(books[t]["date"]).min() for t in eligible)
        metrics = _train_metrics_map(books, eligible, train_start, train_end)
        if metrics.empty:
            continue
        basket = select_basket(
            metrics, "F_cap", n=12, rng=rng, cap_targets={"large": 4, "mid": 4, "small": 4}
        )
        basket = [x for x in basket if x in books]
        if len(basket) < 4:
            continue
        class_exit = {"speculative": "pct_100"}
        for exit_mode in ("univ_base_lose_or", "train_selected"):
            exits = _resolve_exits(
                basket, exit_mode, books, train_start, train_end, class_exit, exit_cache
            )
            row = _eval_port(
                books,
                basket,
                exits,
                label="M12_F_cap_expanding",
                method="F_cap",
                exit_mode=exit_mode,
                alloc="equal_sleeve",
                reb="none",
                mw=0.25,
                schema="expanding_annual",
                train_end=train_end,
                test_end=test_end,
            )
            row.pop("_res", None)
            port_rows.append(row)
        _plog(f"phase3 expanding {y} rows={len(port_rows)}")

    board = pd.DataFrame(port_rows)
    board.to_csv(out / "portfolio_walkforward.csv", index=False)

    if len(board):
        lead = (
            board.groupby(["label", "method", "exit_mode", "alloc", "rebalance", "max_weight"], dropna=False)
            .agg(
                mean_cagr=("cagr", "mean"),
                mean_calmar=("calmar", "mean"),
                mean_sharpe=("sharpe", "mean"),
                mean_mdd=("mdd", "mean"),
                mean_score_clean=("score_clean", "mean"),
                mean_excess_bh=("excess_cagr_vs_bh", "mean"),
                mean_exposure=("avg_exposure", "mean"),
                pos_frac=("cagr", lambda s: float((s > 0).mean())),
                n_folds=("fold_start", "count"),
            )
            .reset_index()
            .sort_values(["mean_calmar", "mean_score_clean"], ascending=False)
        )
        lead.to_csv(out / "mixed_cap_leaderboard.csv", index=False)
        cohort = board[board["label"].str.startswith(("P1_", "P2_", "P3_"))].copy()
        if len(cohort):
            (
                cohort.groupby(["label", "exit_mode"])
                .agg(
                    mean_cagr=("cagr", "mean"),
                    mean_calmar=("calmar", "mean"),
                    mean_mdd=("mdd", "mean"),
                    n=("fold_start", "count"),
                )
                .reset_index()
                .to_csv(out / "cap_cohort_leaderboard.csv", index=False)
            )
        rnd = board[board["method"] == "H_random"]
        if len(rnd):
            rnd.groupby("schema")["cagr"].describe().to_csv(out / "random_cagr_distribution.csv")
        # Capital utilization report
        util = (
            board.groupby(["label", "alloc", "exit_mode"])
            .agg(
                mean_exposure=("avg_exposure", "mean"),
                mean_cash=("avg_cash", "mean"),
                mean_contested=("contested_days", "mean"),
            )
            .reset_index()
        )
        util.to_csv(out / "capital_utilization.csv", index=False)
    else:
        lead = pd.DataFrame()

    lines = [
        "# Phase 3 — Mixed-cap portfolio walk-forward",
        "",
        "Shared-capital simulation; selection frozen on training window only.",
        "Core grid: equal_sleeve / no-rebalance / 25% cap × exit modes; "
        "alloc/rebalance/max-weight sensitivity on causal P5; random controls under Lose OR.",
        "",
        "## Leaderboard (top 40)",
        "",
        (lead.head(40).to_string(index=False) if len(lead) else "_empty_"),
        "",
    ]
    (out / "PORTFOLIOS.md").write_text("\n".join(lines))
    _plog("phase3: done")
    return out / "PORTFOLIOS.md"


# =============================================================================
# Phase 4 — Exceptional-winner capture
# =============================================================================

def phase4_exceptional_winners() -> Path:
    out = HUB / "phase4_exceptional_winners"
    out.mkdir(parents=True, exist_ok=True)
    _plog("phase4: exceptional-winner capture")

    uni = json.loads((HUB / "phase1_universes" / "universes.json").read_text())
    small = uni.get("small_candidates", [])[:20]
    universe = list(dict.fromkeys(LARGE_CANDIDATES + MID_CANDIDATES + SPECULATIVE_CANDIDATES + small))
    books = {}
    for t in universe:
        try:
            books[t] = load_enriched(t)
        except Exception:
            pass

    board_path = HUB / "phase3_portfolios" / "portfolio_walkforward.csv"
    if not board_path.exists():
        (out / "WINNERS.md").write_text("Run phase3 first.\n")
        return out / "WINNERS.md"
    board = pd.read_csv(board_path)
    # Focus on Lose OR equal_sleeve none rebal 25% mw
    focus = board[
        (board["exit_mode"] == "univ_base_lose_or")
        & (board["alloc"] == "equal_sleeve")
        & (board["rebalance"] == "none")
        & (board["max_weight"] == 0.25)
    ].copy()

    rows = []
    for _, r in focus.iterrows():
        fold_start = pd.Timestamp(r["fold_start"])
        fold_end = pd.Timestamp(r["fold_end"])
        basket = str(r["basket"]).split(",")
        # Exceptional winners = top 10% OOS buy-hold return in eligible universe
        rets = []
        for t, en in books.items():
            d = pd.to_datetime(en["date"])
            w = en[(d >= fold_start) & (d < fold_end)]
            if len(w) < 20:
                continue
            ret = float(w["close"].iloc[-1]) / float(w["close"].iloc[0]) - 1.0
            rets.append((t, ret))
        if not rets:
            continue
        rets.sort(key=lambda x: -x[1])
        n_exc = max(1, int(math.ceil(0.10 * len(rets))))
        winners = rets[:n_exc]
        win_set = {t for t, _ in winners}
        held = [t for t in basket if t in win_set]
        # Appreciation captured: for held winners, YORB trade ret vs BH ret
        capture = []
        for t, bh_ret in winners:
            if t not in basket:
                continue
            en = books[t]
            d = pd.to_datetime(en["date"])
            w = en[(d >= fold_start) & (d < fold_end)].reset_index(drop=True)
            eq, tr = backtest_exit_ext(w, exit_id="base_lose_or")
            yret = float(eq["equity"].iloc[-1]) / float(eq["equity"].iloc[0]) - 1.0 if len(eq) else 0.0
            capture.append(
                {
                    "ticker": t,
                    "bh_ret": bh_ret,
                    "yorb_ret": yret,
                    "capture_ratio": (yret / bh_ret) if bh_ret else np.nan,
                    "held": True,
                }
            )
        rows.append(
            {
                "label": r["label"],
                "method": r["method"],
                "fold_start": r["fold_start"],
                "n_exceptional": n_exc,
                "exceptional": ",".join(t for t, _ in winners),
                "n_held": len(held),
                "held": ",".join(held),
                "pct_winners_held": len(held) / n_exc if n_exc else 0.0,
                "mean_capture_ratio": float(np.nanmean([c["capture_ratio"] for c in capture])) if capture else np.nan,
                "top_winner": winners[0][0],
                "top_winner_bh": winners[0][1],
                "top_held": winners[0][0] in basket,
                "port_cagr": r.get("cagr"),
                "n_names": r.get("n_names"),
            }
        )
        # detail
        if capture:
            pd.DataFrame(capture).to_csv(
                out / f"capture_{r['label']}_{r['fold_start']}.csv", index=False
            )

    cap = pd.DataFrame(rows)
    cap.to_csv(out / "exceptional_winner_capture.csv", index=False)

    # Broader vs concentrated
    summary = []
    if len(cap):
        for key, g in cap.groupby(cap["n_names"].apply(lambda x: "broad20+" if x >= 20 else ("mid12" if x >= 10 else "conc"))):
            summary.append(
                {
                    "basket_size_bucket": key,
                    "mean_pct_winners_held": g["pct_winners_held"].mean(),
                    "mean_capture": g["mean_capture_ratio"].mean(),
                    "frac_top_held": g["top_held"].mean(),
                    "n": len(g),
                }
            )
        # Dominant contributor identity change
        dom = cap.groupby("fold_start")["top_winner"].agg(lambda s: s.mode().iloc[0] if len(s) else "")
        persistence = (dom == dom.shift(1)).mean() if len(dom) > 1 else np.nan
    else:
        persistence = np.nan

    lines = [
        "# Phase 4 — Exceptional-winner capture",
        "",
        "Winners identified **after** each OOS period (evaluation only).",
        "",
        pd.DataFrame(summary).to_string(index=False) if summary else "_empty_",
        "",
        f"Dominant top-winner identity persistence across folds (same mode winner): {persistence}",
        "",
        "## Sample",
        "",
        (cap.head(30).to_string(index=False) if len(cap) else "_empty_"),
        "",
    ]
    (out / "WINNERS.md").write_text("\n".join(lines))
    _plog("phase4: done")
    return out / "WINNERS.md"


# =============================================================================
# Phase 5 — Concentration, LOO, rebalance sensitivity, passive benchmarks
# =============================================================================

def phase5_concentration_and_controls() -> Path:
    out = HUB / "phase5_concentration"
    out.mkdir(parents=True, exist_ok=True)
    _plog("phase5: concentration + controls")

    uni = json.loads((HUB / "phase1_universes" / "universes.json").read_text())
    p5 = uni.get("p5_example", {})
    basket = list(p5.get("large", [])) + list(p5.get("mid", [])) + list(p5.get("small", []))
    basket = [t for t in basket if t]
    books = {}
    for t in basket:
        try:
            books[t] = load_enriched(t)
        except Exception:
            pass
    exits = {t: FIXED_EXIT_HYP.get(t, "base_lose_or") for t in books}
    # Prefer lose OR for primary names
    for t in LOSE_OR_PRIMARY:
        if t in exits:
            exits[t] = "base_lose_or"

    res = simulate_shared_capital(
        books, exits, capital=PORTFOLIO_CAPITAL, alloc="equal_sleeve", max_weight=0.25, rebalance="none"
    )
    res.equity.to_csv(out / "equity_p5_full.csv", index=False)
    res.trades.to_csv(out / "trades_p5_full.csv", index=False)

    # Contribution shares
    if len(res.trades):
        contrib = res.trades.groupby("ticker")["pnl"].sum().sort_values(ascending=False)
        total = float(contrib.sum()) if contrib.sum() != 0 else np.nan
        conc_rows = {
            "n_names": len(books),
            "total_pnl": total,
            "top1_share": float(contrib.iloc[0] / total) if total and len(contrib) else np.nan,
            "top3_share": float(contrib.head(3).sum() / total) if total and len(contrib) else np.nan,
            "top5_share": float(contrib.head(5).sum() / total) if total and len(contrib) else np.nan,
            "top_ticker": contrib.index[0] if len(contrib) else "",
        }
        contrib.to_csv(out / "contribution_by_ticker.csv")
        # Leave-one-out
        loo = []
        for drop in list(books.keys()):
            sub = {k: v for k, v in books.items() if k != drop}
            ex = {k: exits[k] for k in sub}
            r2 = simulate_shared_capital(sub, ex, capital=PORTFOLIO_CAPITAL, alloc="equal_sleeve", max_weight=0.25)
            m2 = oos_metrics(r2.equity, r2.trades, "loo", drop, capital=PORTFOLIO_CAPITAL)
            loo.append({"dropped": drop, "cagr": m2.get("cagr"), "calmar": m2.get("calmar"), "mdd": m2.get("mdd"), "net": m2.get("net")})
        loo_df = pd.DataFrame(loo)
        loo_df.to_csv(out / "leave_one_out.csv", index=False)
        # Ex-largest
        if len(contrib):
            largest = contrib.index[0]
            sub = {k: v for k, v in books.items() if k != largest}
            r3 = simulate_shared_capital(sub, {k: exits[k] for k in sub}, capital=PORTFOLIO_CAPITAL, alloc="equal_sleeve", max_weight=0.25)
            ex_m = oos_metrics(r3.equity, r3.trades, "ex_largest", largest, capital=PORTFOLIO_CAPITAL)
        else:
            largest, ex_m = "", {}
        full_m = oos_metrics(res.equity, res.trades, "full", "p5", capital=PORTFOLIO_CAPITAL)
        pd.DataFrame([{**conc_rows, "full_cagr": full_m.get("cagr"), "ex_largest": largest, "ex_largest_cagr": ex_m.get("cagr")}]).to_csv(
            out / "concentration_summary.csv", index=False
        )
        # Largest trades
        res.trades.sort_values("pnl", ascending=False).head(20).to_csv(out / "largest_trades.csv", index=False)
    else:
        conc_rows = {}
        loo_df = pd.DataFrame()
        full_m = {}
        ex_m = {}
        largest = ""

    # Rebalance sensitivity
    reb_rows = []
    for reb in ("none", "annual", "quarterly"):
        for mw in (0.10, 0.15, 0.20, 0.25):
            for alloc in ("equal_sleeve", "equal_active", "vol"):
                r = simulate_shared_capital(
                    books, exits, capital=PORTFOLIO_CAPITAL, alloc=alloc, max_weight=mw, rebalance=reb
                )
                m = oos_metrics(r.equity, r.trades, "reb", f"{reb}_{alloc}_{mw}", capital=PORTFOLIO_CAPITAL)
                reb_rows.append(
                    {
                        "rebalance": reb,
                        "alloc": alloc,
                        "max_weight": mw,
                        "cagr": m.get("cagr"),
                        "calmar": m.get("calmar"),
                        "mdd": m.get("mdd"),
                        "sharpe": m.get("sharpe"),
                        "avg_exposure": r.util.get("avg_exposure"),
                        "avg_cash": r.util.get("avg_cash"),
                        "trades": m.get("trades"),
                    }
                )
    reb_df = pd.DataFrame(reb_rows)
    reb_df.to_csv(out / "rebalance_sensitivity.csv", index=False)

    # Passive benchmarks
    bh = passive_equal_hold(books, capital=PORTFOLIO_CAPITAL, rebalance="none")
    bh_a = passive_equal_hold(books, capital=PORTFOLIO_CAPITAL, rebalance="annual")
    # Market proxies
    bench_rows = []
    for sym, name in (("SPY", "cap_weight_proxy"), ("RSP", "equal_weight_proxy"), ("BIL", "tbill_proxy")):
        try:
            en = load_enriched(sym) if sym != "BIL" else load_enriched(sym)
            # BIL may fail — try load_price
            d = en.copy()
            d["date"] = pd.to_datetime(d["date"])
            shares = PORTFOLIO_CAPITAL / float(d["close"].iloc[0])
            eq = pd.DataFrame({"date": d["date"], "equity": shares * d["close"].astype(float)})
            m = oos_metrics(eq, pd.DataFrame(), name, sym, capital=PORTFOLIO_CAPITAL)
            bench_rows.append({"benchmark": name, "symbol": sym, **{k: m.get(k) for k in ("cagr", "mdd", "calmar", "sharpe", "final")}})
        except Exception as exc:
            bench_rows.append({"benchmark": name, "symbol": sym, "error": str(exc)[:120]})
    for name, eq in (("yorb_p5", res.equity), ("passive_bh", bh), ("passive_bh_annual", bh_a)):
        m = oos_metrics(eq, res.trades if name == "yorb_p5" else pd.DataFrame(), name, name, capital=PORTFOLIO_CAPITAL)
        bench_rows.append({"benchmark": name, "symbol": "basket", **{k: m.get(k) for k in ("cagr", "mdd", "calmar", "sharpe", "final")}})
    bench = pd.DataFrame(bench_rows)
    bench.to_csv(out / "passive_benchmarks.csv", index=False)

    # Charts
    if len(res.equity):
        fig, ax = plt.subplots(figsize=(10, 4))
        ax.plot(pd.to_datetime(res.equity["date"]), res.equity["equity"], label="YORB P5 shared")
        if len(bh):
            ax.plot(pd.to_datetime(bh["date"]), bh["equity"], label="Passive BH", alpha=0.8)
        ax.set_title("P5 retrospective basket — YORB vs passive")
        ax.legend()
        ax.grid(True, alpha=0.25)
        fig.tight_layout()
        fig.savefig(HUB / "charts" / "p5_yorb_vs_passive.png", dpi=120)
        plt.close(fig)
        peak = res.equity["equity"].cummax()
        dd = res.equity["equity"] / peak - 1.0
        fig, ax = plt.subplots(figsize=(10, 3))
        ax.fill_between(pd.to_datetime(res.equity["date"]), dd, 0, color="#c44", alpha=0.35)
        ax.set_title("P5 YORB drawdown")
        fig.tight_layout()
        fig.savefig(HUB / "charts" / "p5_drawdown.png", dpi=120)
        plt.close(fig)

    lines = [
        "# Phase 5 — Concentration, rebalance, passive controls",
        "",
        f"Basket: {basket}",
        "",
        f"Full CAGR={full_m.get('cagr')} Calmar={full_m.get('calmar')} MDD={full_m.get('mdd')}",
        f"Ex-largest ({largest}) CAGR={ex_m.get('cagr')}",
        "",
        "## Contribution",
        "",
        str(conc_rows),
        "",
        "## Benchmarks",
        "",
        bench.to_string(index=False),
        "",
        "## Rebalance sensitivity (head)",
        "",
        reb_df.head(20).to_string(index=False) if len(reb_df) else "_empty_",
        "",
        "Concentration is a diagnostic — winners are **not** excluded as a live rule.",
        "",
    ]
    (out / "CONCENTRATION.md").write_text("\n".join(lines))
    _plog("phase5: done")
    return out / "CONCENTRATION.md"


# =============================================================================
# Phase 6 — Reports, frozen list, answers
# =============================================================================

def phase6_reports() -> Path:
    out = HUB / "reports"
    out.mkdir(parents=True, exist_ok=True)
    _plog("phase6: final reports")

    # Frozen prospective candidate list (today)
    uni = json.loads((HUB / "phase1_universes" / "universes.json").read_text())
    frozen = {
        "asof": str(pd.Timestamp.today().date()),
        "stance": "research_paper_observation_only",
        "pit_note": "Named lists are retrospective; small-caps from survivor-only SP600 ranking.",
        "large": LARGE_CANDIDATES,
        "mid": MID_CANDIDATES,
        "speculative_satellite": SPECULATIVE_CANDIDATES,
        "small_qualified": uni.get("small_candidates", [])[:12],
        "p5_retrospective_example": uni.get("p5_example"),
        "default_exit": "base_lose_or",
        "fixed_exit_hypotheses": FIXED_EXIT_HYP,
        "priority_exit_grid": PRIORITY_EXITS,
        "portfolio_capital": PORTFOLIO_CAPITAL,
        "cost_bps": COST_BPS,
        "slip_bps": SLIP_BPS,
    }
    (out / "FROZEN_CANDIDATE_LIST.json").write_text(json.dumps(frozen, indent=2))
    (HUB / "FROZEN_CANDIDATE_LIST.json").write_text(json.dumps(frozen, indent=2))

    # Chronological OOS equity for best mixed book if available
    board_path = HUB / "phase3_portfolios" / "portfolio_walkforward.csv"
    answers = []
    lead = pd.DataFrame()
    if board_path.exists():
        board = pd.read_csv(board_path)
        lead = (
            board.groupby(["label", "exit_mode", "alloc", "rebalance"], dropna=False)
            .agg(
                mean_cagr=("cagr", "mean"),
                mean_calmar=("calmar", "mean"),
                mean_excess_bh=("excess_cagr_vs_bh", "mean"),
                mean_mdd=("mdd", "mean"),
                pos_frac=("cagr", "mean"),
                n=("fold_start", "count"),
            )
            .reset_index()
            .sort_values("mean_calmar", ascending=False)
        )
        lead.to_csv(out / "portfolio_leaderboard_compact.csv", index=False)

    def _ans(q: str, a: str) -> None:
        answers.append(f"### {q}\n\n{a}\n")

    # Build evidence-based answers
    ind_path = HUB / "phase2_individual_wf" / "cohort_leaderboard.csv"
    cap_path = HUB / "phase3_portfolios" / "cap_cohort_leaderboard.csv"
    win_path = HUB / "phase4_exceptional_winners" / "exceptional_winner_capture.csv"
    reb_path = HUB / "phase5_concentration" / "rebalance_sensitivity.csv"
    bench_path = HUB / "phase5_concentration" / "passive_benchmarks.csv"
    conc_path = HUB / "phase5_concentration" / "concentration_summary.csv"

    if cap_path.exists():
        cap = pd.read_csv(cap_path)
        _ans(
            "Does mixing market capitalization classes improve risk-adjusted returns?",
            "Compare P1/P2/P3 vs P4/P5 in phase3 leaderboards.\n\n" + cap.head(20).to_string(index=False),
        )
    else:
        _ans("Does mixing market capitalization classes improve risk-adjusted returns?", "See phase3 when available.")

    if len(lead):
        mix = lead[lead["label"].str.contains("P4|P5|P6|E_sector|F_cap", regex=True)].head(15)
        _ans(
            "Is industry diversification more important than market-cap diversification?",
            "Compare E_sector vs F_cap rows:\n\n" + mix.to_string(index=False),
        )
    if win_path.exists():
        w = pd.read_csv(win_path)
        if len(w):
            g = w.groupby(w["n_names"].apply(lambda x: "20+" if x >= 20 else ("12" if x >= 10 else "<10")))[
                "pct_winners_held"
            ].mean()
            _ans(
                "How many securities are required to reliably participate in exceptional performers?",
                "Mean pct exceptional winners held by basket size:\n\n" + g.to_string(),
            )
            _ans(
                "Does selecting historical high performers help identify future high performers?",
                "Compare method B_cagr / D_engine_score hold-rate vs H_random in capture table; "
                f"overall mean pct_winners_held={w['pct_winners_held'].mean():.2%} "
                f"top_held_frac={w['top_held'].mean():.2%}.",
            )
    if reb_path.exists():
        reb = pd.read_csv(reb_path)
        _ans(
            "Does letting winners run outperform periodic rebalancing?",
            reb.groupby("rebalance")[["cagr", "calmar", "mdd"]].mean().to_string(),
        )
        _ans(
            "Does volatility weighting improve returns or primarily suppress the largest winners?",
            reb.groupby("alloc")[["cagr", "calmar", "mdd", "avg_exposure"]].mean().to_string(),
        )
    if board_path.exists():
        b = pd.read_csv(board_path)
        lose = b[b["exit_mode"] == "univ_base_lose_or"]["cagr"].mean()
        pct = b[b["exit_mode"] == "univ_pct_100"]["cagr"].mean()
        _ans(
            "Does Lose OR capture more of the exceptional winners than fixed profit targets?",
            f"Mean OOS portfolio CAGR Lose OR={lose:.4f} vs univ_pct_100={pct:.4f}. "
            "See phase4 capture ratios by exit_mode when partitioned.",
        )
        _ans(
            "Can short-duration, low-exposure strategies improve shared-capital utilization?",
            f"Mean avg_exposure Lose OR={b[b['exit_mode']=='univ_base_lose_or']['avg_exposure'].mean():.3f}; "
            f"protect_floor={b[b['exit_mode']=='univ_protect_floor_only']['avg_exposure'].mean():.3f}. "
            "Lower exposure frees cash for overlapping signals (see contested_days).",
        )
    if bench_path.exists():
        bench = pd.read_csv(bench_path)
        _ans(
            "Does a mixed-cap YORB portfolio outperform an identical passive portfolio?",
            bench.to_string(index=False),
        )
    if ind_path.exists():
        ind = pd.read_csv(ind_path)
        _ans(
            "Are strong historical results persistent across unseen periods?",
            "Cohort OOS means (score_clean):\n\n"
            + ind.head(30).to_string(index=False)
            + "\n\nPersistence is mixed; prefer Calmar + pos_fold_frac over full-history scores.",
        )

    _ans(
        "Promotion gate",
        "**Do not promote.** Research/paper only until denser causal OOS shared-capital evidence "
        "shows persistent edge vs passive + random controls under PIT constraints.",
    )

    body = [
        "# YORBA cross-cap portfolio study — SUMMARY",
        "",
        f"Hub: `{HUB}`",
        "",
        "**Stance: research only. No promotion. No live execution.**",
        "",
        "## GCC accounting",
        "",
        "Phase 0 documents sentinel contamination and averaged-NAV pseudo-portfolios; "
        "this hub uses shared-capital + score_clean throughout.",
        "",
        "## Answers",
        "",
        "\n".join(answers),
        "",
        "## Deliverables map",
        "",
        "1. Individual WF leaderboard → `phase2_individual_wf/individual_leaderboard.csv`",
        "2. Cap cohort → `phase2_individual_wf/cohort_leaderboard.csv` + `phase3_portfolios/cap_cohort_leaderboard.csv`",
        "3. Mixed-cap portfolio → `phase3_portfolios/mixed_cap_leaderboard.csv`",
        "4. Equity/DD charts → `charts/`",
        "5–6. Exposure / utilization → portfolio_walkforward avg_exposure/avg_cash/contested_days",
        "7. Exceptional winners → `phase4_exceptional_winners/`",
        "8. Concentration → `phase5_concentration/`",
        "9. Rebalance sensitivity → `phase5_concentration/rebalance_sensitivity.csv`",
        "10. Exit persistence → `phase2_individual_wf/exit_family_persistence.csv`",
        "11. Passive benchmarks → `phase5_concentration/passive_benchmarks.csv`",
        "12. Ledgers → `ledgers/`",
        "13. Frozen list → `FROZEN_CANDIDATE_LIST.json`",
        "",
    ]
    summary = "\n".join(body)
    (HUB / "SUMMARY.md").write_text(summary)
    (HUB / "FINAL_REPORT.md").write_text(summary)
    (out / "ANSWERS.md").write_text("\n".join(answers))

    email = "\n".join(
        [
            "YORBA cross-cap portfolio walk-forward study COMPLETE (research only).",
            "",
            f"Hub: {HUB}",
            "",
            "Phase0 fixed GCC accounting (shared-capital + score_clean).",
            "Deliverables: SUMMARY.md, FROZEN_CANDIDATE_LIST.json, phase1–5 artifacts, ledgers/, charts/.",
            "",
            "Stance: DO NOT PROMOTE — paper observation only.",
            "",
            "Top portfolio rows (if any):",
            (lead.head(8).to_string(index=False) if len(lead) else "(see hub)"),
            "",
        ]
    )
    (HUB / "EMAIL.txt").write_text(email)
    (HUB / "RUN_COMPLETE.json").write_text(
        json.dumps({"status": "complete", "hub": str(HUB), "ts": str(pd.Timestamp.utcnow())}, indent=2)
    )
    _plog("phase6: done")
    return HUB / "SUMMARY.md"


# =============================================================================
# Driver
# =============================================================================

def run(
    *,
    phases: Sequence[str],
    do_email: bool,
    quick: bool,
    max_sp600: Optional[int],
    workers: int,
    n_random: int,
) -> Path:
    ensure_dirs()
    (HUB / "PROGRESS.log").write_text("")
    (HUB / "STUDY_PLAN.md").write_text(
        "# YORBA cross-cap portfolio study\n\nResearch only. Hub: `%s`\n\n%s\n"
        % (HUB, "Quick mode." if quick else "Full mode.")
    )
    rid = begin_run(
        run_class="walk_forward",
        variant_slug="yorb_cross_cap_portfolio_study",
        instrument="MULTI",
        hub_path=str(HUB),
        meta={"phases": list(phases), "quick": quick, "max_sp600": max_sp600},
    )
    try:
        if "0" in phases or "all" in phases:
            phase0_gcc_accounting()
        if "1" in phases or "all" in phases:
            phase1_universes(max_sp600=max_sp600, workers=workers)
        if "2" in phases or "all" in phases:
            phase2_individual_wf(workers=workers)
        if "3" in phases or "all" in phases:
            phase3_portfolios(quick=quick, n_random=n_random)
        if "4" in phases or "all" in phases:
            phase4_exceptional_winners()
        if "5" in phases or "all" in phases:
            phase5_concentration_and_controls()
        if "6" in phases or "all" in phases:
            summary = phase6_reports()
        else:
            summary = HUB / "SUMMARY.md"
            if not summary.exists():
                summary = phase6_reports()

        complete_run(rid, notes="YORB cross-cap portfolio study complete", hub_path=str(HUB))
        if do_email:
            _email(
                "potions: YORB cross-cap portfolio study COMPLETE (research only)",
                (HUB / "EMAIL.txt").read_text(),
                [
                    HUB / "EMAIL.txt",
                    HUB / "SUMMARY.md",
                    HUB / "FROZEN_CANDIDATE_LIST.json",
                    HUB / "phase0_gcc_accounting" / "ACCOUNTING.md",
                    HUB / "phase3_portfolios" / "mixed_cap_leaderboard.csv",
                    HUB / "phase5_concentration" / "passive_benchmarks.csv",
                ],
            )
        _plog("ALL DONE → %s" % summary)
        return summary
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        if do_email:
            _email("potions: YORB cross-cap portfolio study FAILED", traceback.format_exc()[-8000:])
        raise


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--phases", default="all", help="Comma list: all or 0,1,2,3,4,5,6")
    ap.add_argument("--quick", action="store_true", help="Reduced grids / fewer random baskets")
    ap.add_argument("--max-sp600", type=int, default=None, help="Cap SP600 ranking size (default: all)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--n-random", type=int, default=20)
    a = ap.parse_args(list(argv) if argv is not None else None)
    phases = [p.strip() for p in a.phases.split(",")]
    try:
        run(
            phases=phases,
            do_email=a.email or not a.no_email,
            quick=a.quick,
            max_sp600=a.max_sp600 if a.max_sp600 and a.max_sp600 > 0 else (80 if a.quick else None),
            workers=a.workers,
            n_random=a.n_random,
        )
    except Exception:
        traceback.print_exc()
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
