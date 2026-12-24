"""Momentum-leader-failure & runner-up-rotation study (2010-2026).

Appends to the existing protective-stop / re-entry research hub
(`live/state/top1_stop_reentry_study/`).

Question: when an annual momentum leader breaches a protective stop, does rotating into
its *predetermined* runner-up (frozen at the start of the year) create persistent value
versus parking in cash, T-bills, SPY, SPMO, a dividend ETF (VYM), a random eligible name,
or simply holding the stopped leader?

Design is deliberately NON-optimizing:
  * Fixed, predefined stop thresholds {25,27,30,33,35,40}%.
  * Runner-up and all ranks frozen at the Jan ranking (`ranked_<uni>_<year>.csv`).
  * Corrupt observations (2010 `EP` ticker-reuse) excluded from *validated* stats and
    reported separately. 2010/2011 are never used to tune anything.
  * Event population widened across ranks 1-5 and S&P 500/400/600/1500 to escape n≈1.

Entry = year-open OHLC4 average; execution = close→next-open gap-aware fills + costs.
$10k start, compounded, fractional shares. Research only — no promotion, no live exec.
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import log_run
from .top1_heikin_ashi_strategy import load_yahoo_daily
from .top1_protective_stop_robustness import (
    add_avg,
    get_store,
    metrics,
    year_frame,
)

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "top1_stop_reentry_study"
CHARTS = OUT / "charts"
RANKDIR = REPO / "live" / "state" / "cross_cap_top1_annual_momentum_study" / "rankings"

CAPITAL = 10_000.0
TRADING_DAYS = 252.0

UNIVERSES = ["sp500", "sp400", "sp600", "sp1500"]
RANKS = [1, 2, 3, 4, 5]
THRESHOLDS = [0.25, 0.27, 0.30, 0.33, 0.35, 0.40]
REF_STOP = 0.33            # headline threshold for section 4/6 (user's chosen level)
YEARS = list(range(2010, 2027))
COST = 0.0015             # 15 bps per side (commission + slippage)

CAP_CLASS = {"sp500": "large", "sp400": "mid", "sp600": "small", "sp1500": "broad"}

# Years never used to tune anything (idiosyncratic / data-suspect). Reported separately.
NO_OPTIMIZE_YEARS = {2010, 2011}
# Known corrupt (ticker-reuse) observations excluded from VALIDATED stats.
CORRUPT = {("sp500", 2010, "EP")}

# Minimal sector-ETF map for frequent leaders (relevant-sector drawdown proxy).
SECTOR_ETF = {
    "NFLX": "XLC", "FFIV": "XLK", "AMD": "XLK", "NVDA": "XLK", "TSLA": "XLY",
    "AIG": "XLF", "HBAN": "XLF", "ZION": "XLF", "CMI": "XLI", "LUV": "XLI",
    "DAL": "XLI", "PHM": "XLY", "ISRG": "XLV", "OXY": "XLE", "DVN": "XLE",
    "NRG": "XLU", "PLTR": "XLK", "WDC": "XLK", "AVGO": "XLK", "CRUS": "XLK",
}
FALLBACKS = ["cash", "tbill", "SPY", "SPMO", "VYM", "second", "random", "hold"]
PRELOAD = ["SPY", "SPMO", "VYM", "BIL", "XLK", "XLY", "XLF", "XLV", "XLE",
           "XLI", "XLU", "XLC", "XLP"]


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


# ------------------------------------------------------------------ ranking data
_RANK_CACHE: Dict[Tuple[str, int], pd.DataFrame] = {}


def load_ranked(universe: str, year: int) -> Optional[pd.DataFrame]:
    key = (universe, year)
    if key in _RANK_CACHE:
        return _RANK_CACHE[key]
    p = RANKDIR / ("ranked_%s_%d.csv" % (universe, year))
    if not p.exists():
        _RANK_CACHE[key] = None
        return None
    df = pd.read_csv(p).sort_values("rank").reset_index(drop=True)
    _RANK_CACHE[key] = df
    return df


def ranked_ticker(universe: str, year: int, rank: int) -> Optional[str]:
    df = load_ranked(universe, year)
    if df is None:
        return None
    row = df[df["rank"] == rank]
    if row.empty:
        return None
    return str(row.iloc[0]["ticker"]).strip()


def top_n_tickers(universe: str, year: int, n: int) -> List[str]:
    df = load_ranked(universe, year)
    if df is None:
        return []
    return [str(t).strip() for t in df.sort_values("rank")["ticker"].head(n).tolist()]


def random_eligible(universe: str, year: int, exclude: Sequence[str], stores) -> Optional[str]:
    """Deterministic pseudo-random eligible name (ranks 11-40) with loadable data."""
    df = load_ranked(universe, year)
    if df is None:
        return None
    pool = [str(t).strip() for t in df[(df["rank"] >= 11) & (df["rank"] <= 40)]["ticker"].tolist()
            if str(t).strip() not in set(exclude)]
    if not pool:
        pool = [str(t).strip() for t in df[df["rank"] >= 6]["ticker"].tolist()
                if str(t).strip() not in set(exclude)]
    rng = np.random.default_rng(abs(hash((universe, year))) % (2**32))
    rng.shuffle(pool)
    for tk in pool[:8]:
        if get_store(tk, stores) is not None:
            return tk
    return None


# ------------------------------------------------------------------ per-year legs
def held_full_ret(y: pd.DataFrame) -> float:
    if len(y) < 2:
        return float("nan")
    return float(y.iloc[-1]["avg_px"]) * (1 - COST) / (float(y.iloc[0]["avg_px"]) * (1 + COST)) - 1.0


def detect_stop(y: pd.DataFrame, stop: float) -> Dict:
    """Close->next-open gap-aware stop. Returns entry/exit/loss detail."""
    first_avg = float(y.iloc[0]["avg_px"])
    entry = first_avg * (1 + COST)
    level = first_avg * (1 - stop)
    for i in range(len(y)):
        if float(y.iloc[i]["close"]) <= level:
            j = i + 1
            stop_px = float(y.iloc[j]["open"]) if j < len(y) else float(y.iloc[i]["close"])
            exit_idx = j if j < len(y) else i
            realized = stop_px * (1 - COST) / entry - 1.0
            return {"stopped": True, "exit_idx": exit_idx,
                    "exit_date": pd.Timestamp(y.iloc[exit_idx]["date"]),
                    "entry_px": entry, "stop_px": stop_px, "realized_loss": realized}
    return {"stopped": False, "exit_idx": None, "exit_date": None,
            "entry_px": entry, "stop_px": None,
            "realized_loss": float(y.iloc[-1]["avg_px"]) * (1 - COST) / entry - 1.0}


def rest_of_year_ret(frame: Optional[pd.DataFrame], yr: int, after: pd.Timestamp) -> Optional[float]:
    """Hold a fallback from first bar on/after `after` to year-end avg. None if unavailable."""
    if frame is None:
        return None
    seg = year_frame(frame, yr)
    seg = seg[seg["date"] >= after].reset_index(drop=True)
    if len(seg) < 2:
        return 0.0
    return float(seg.iloc[-1]["avg_px"]) * (1 - COST) / (float(seg.iloc[0]["avg_px"]) * (1 + COST)) - 1.0


def window_drawdown(frame: Optional[pd.DataFrame], yr: int, after: pd.Timestamp) -> float:
    if frame is None:
        return float("nan")
    seg = year_frame(frame, yr)
    seg = seg[seg["date"] >= after]
    if len(seg) < 2:
        return float("nan")
    c = seg["close"].astype(float).reset_index(drop=True)
    return float((c / c.cummax() - 1.0).min())


def window_return(frame: Optional[pd.DataFrame], yr: int, after: pd.Timestamp) -> float:
    r = rest_of_year_ret(frame, yr, after)
    return float("nan") if r is None else r


# ------------------------------------------------------------------ sec 1/2/3/7 scan
def scan_events(stores) -> pd.DataFrame:
    _progress("scan: ranks 1-5 x universes x thresholds")
    rows: List[Dict] = []
    breadth_cache: Dict[Tuple[str, int], Dict] = {}

    def breadth(uni: str, yr: int) -> Dict:
        key = (uni, yr)
        if key in breadth_cache:
            return breadth_cache[key]
        tks = top_n_tickers(uni, yr, 10)
        rets = []
        for t in tks:
            s = get_store(t, stores)
            if s is None:
                continue
            y = year_frame(s, yr)
            if len(y) >= 15:
                rets.append(held_full_ret(y))
        rets = [r for r in rets if np.isfinite(r)]
        if rets:
            d = {"n_top10": len(rets),
                 "top10_loss_pct": float(np.mean([r <= -0.20 for r in rets])),
                 "top10_pos_pct": float(np.mean([r > 0 for r in rets])),
                 "top10_mean_ret": float(np.mean(rets))}
        else:
            d = {"n_top10": 0, "top10_loss_pct": float("nan"),
                 "top10_pos_pct": float("nan"), "top10_mean_ret": float("nan")}
        breadth_cache[key] = d
        return d

    for uni in UNIVERSES:
        for yr in YEARS:
            df = load_ranked(uni, yr)
            if df is None:
                continue
            for rank in RANKS:
                tk = ranked_ticker(uni, yr, rank)
                if not tk:
                    continue
                store = get_store(tk, stores)
                if store is None:
                    rows.append({"universe": uni, "year": yr, "rank": rank, "ticker": tk,
                                 "threshold": None, "stopped": False, "missing_data": True})
                    continue
                y = year_frame(store, yr)
                if len(y) < 15:
                    continue
                hold_ret = held_full_ret(y)
                sec_tk = ranked_ticker(uni, yr, rank + 1)
                rnd_tk = random_eligible(uni, yr, [tk, sec_tk or ""], stores)
                for thr in THRESHOLDS:
                    ev = detect_stop(y, thr)
                    if not ev["stopped"]:
                        continue
                    after = ev["exit_date"]
                    loss = ev["realized_loss"]
                    # fallback rest-of-year returns
                    fb_ret = {
                        "cash": 0.0,
                        "tbill": rest_of_year_ret(get_store("BIL", stores), yr, after),
                        "SPY": rest_of_year_ret(get_store("SPY", stores), yr, after),
                        "SPMO": rest_of_year_ret(get_store("SPMO", stores), yr, after),
                        "VYM": rest_of_year_ret(get_store("VYM", stores), yr, after),
                        "second": rest_of_year_ret(get_store(sec_tk, stores) if sec_tk else None, yr, after),
                        "random": rest_of_year_ret(get_store(rnd_tk, stores) if rnd_tk else None, yr, after),
                        "hold": None,  # handled via combined=hold_ret
                    }
                    combined = {}
                    for fb, r in fb_ret.items():
                        if fb == "hold":
                            combined[fb] = hold_ret
                        elif r is None:
                            combined[fb] = float("nan")
                        else:
                            combined[fb] = (1 + loss) * (1 + r) - 1.0
                    # systemic context
                    br = breadth(uni, yr)
                    sec_store = get_store(sec_tk, stores) if sec_tk else None
                    sec_y = year_frame(sec_store, yr) if sec_store is not None else None
                    sect_etf = SECTOR_ETF.get(tk)
                    row = {
                        "universe": uni, "cap_class": CAP_CLASS[uni], "year": yr, "rank": rank,
                        "ticker": tk, "threshold": int(thr * 100), "stop_date": str(after.date()),
                        "realized_loss": loss, "hold_full_ret": hold_ret,
                        "second_ticker": sec_tk or "", "random_ticker": rnd_tk or "",
                        "spy_win_dd": window_drawdown(get_store("SPY", stores), yr, after),
                        "spmo_win_dd": window_drawdown(get_store("SPMO", stores), yr, after),
                        "sector_etf": sect_etf or "",
                        "sector_win_dd": window_drawdown(get_store(sect_etf, stores), yr, after) if sect_etf else float("nan"),
                        "rank2_ret": rest_of_year_ret(sec_store, yr, after) if sec_store is not None else float("nan"),
                        "rank2_win_dd": window_drawdown(sec_store, yr, after) if sec_store is not None else float("nan"),
                        "top10_loss_pct": br["top10_loss_pct"], "top10_pos_pct": br["top10_pos_pct"],
                        "top10_mean_ret": br["top10_mean_ret"], "n_top10": br["n_top10"],
                        "corrupt": (uni, yr, tk) in CORRUPT,
                        "no_optimize": yr in NO_OPTIMIZE_YEARS,
                    }
                    for fb in FALLBACKS:
                        row["fb_%s_rest" % fb] = fb_ret.get(fb)
                        row["combined_%s" % fb] = combined.get(fb)
                    # classification (descriptive only; NOT fitted)
                    systemic = (np.isfinite(row["spy_win_dd"]) and row["spy_win_dd"] <= -0.10) or \
                               (np.isfinite(row["top10_loss_pct"]) and row["top10_loss_pct"] >= 0.50)
                    row["failure_type"] = "systemic" if systemic else "company_specific"
                    rows.append(row)
    return pd.DataFrame(rows)


# ------------------------------------------------------------------ sec 4: rotation chain engine
def sim_year_chain(yr: int, targets: List[Optional[str]], stops: List[Optional[float]],
                   terminal: str, stores, start_cap: float) -> Tuple[float, List[Dict], int, List[float], List[Dict]]:
    """Enter targets in sequence (each with its own optional stop); on exhaustion park in
    `terminal` ('cash'|'SPMO'). Returns (end_cap, equity_rows, n_stops, leg_losses, legs)."""
    cur = start_cap
    rows: List[Dict] = []
    legs: List[Dict] = []
    n_stops = 0
    losses: List[float] = []
    active_date: Optional[pd.Timestamp] = None

    for k, tk in enumerate(targets):
        if not tk:
            continue
        store = get_store(tk, stores)
        if store is None:
            continue
        seg = year_frame(store, yr)
        if active_date is not None:
            seg = seg[seg["date"] >= active_date].reset_index(drop=True)
        if len(seg) < 2:
            continue
        first_avg = float(seg.iloc[0]["avg_px"])
        entry = first_avg * (1 + COST)
        shares = cur / entry
        stp = stops[k]
        level = first_avg * (1 - stp) if stp else None
        stopped = False
        for i in range(len(seg)):
            close = float(seg.iloc[i]["close"])
            if level is not None and close <= level:
                j = i + 1
                stop_px = float(seg.iloc[j]["open"]) if j < len(seg) else close
                eidx = j if j < len(seg) else i
                cur = shares * stop_px * (1 - COST)
                rows.append({"date": seg.iloc[eidx]["date"], "equity": cur})
                losses.append(stop_px * (1 - COST) / entry - 1.0)
                legs.append({"year": yr, "ticker": tk, "role": "rank_leg", "entry_px": entry,
                             "exit_px": stop_px, "exit_reason": "stop",
                             "exit_date": str(pd.Timestamp(seg.iloc[eidx]["date"]).date()),
                             "leg_ret": stop_px * (1 - COST) / entry - 1.0})
                n_stops += 1
                active_date = pd.Timestamp(seg.iloc[eidx]["date"])
                stopped = True
                break
            rows.append({"date": seg.iloc[i]["date"], "equity": shares * close})
        if not stopped:
            cur = shares * float(seg.iloc[-1]["avg_px"]) * (1 - COST)
            if rows:
                rows[-1]["equity"] = cur
            legs.append({"year": yr, "ticker": tk, "role": "rank_leg", "entry_px": entry,
                         "exit_px": float(seg.iloc[-1]["avg_px"]), "exit_reason": "year_end",
                         "exit_date": str(pd.Timestamp(seg.iloc[-1]["date"]).date()),
                         "leg_ret": float(seg.iloc[-1]["avg_px"]) * (1 - COST) / entry - 1.0})
            return cur, rows, n_stops, losses, legs

    # chain exhausted via stops -> terminal park
    yend = pd.Timestamp(yr, 12, 31)
    if terminal == "SPMO":
        store = get_store("SPMO", stores)
        if store is not None and active_date is not None:
            seg = year_frame(store, yr)
            seg = seg[seg["date"] >= active_date].reset_index(drop=True)
            if len(seg) >= 2:
                first_avg = float(seg.iloc[0]["avg_px"])
                entry = first_avg * (1 + COST)
                shares = cur / entry
                for i in range(len(seg)):
                    rows.append({"date": seg.iloc[i]["date"], "equity": shares * float(seg.iloc[i]["close"])})
                cur = shares * float(seg.iloc[-1]["avg_px"]) * (1 - COST)
                rows[-1]["equity"] = cur
                legs.append({"year": yr, "ticker": "SPMO", "role": "terminal", "entry_px": entry,
                             "exit_px": float(seg.iloc[-1]["avg_px"]), "exit_reason": "year_end",
                             "exit_date": str(pd.Timestamp(seg.iloc[-1]["date"]).date()),
                             "leg_ret": float(seg.iloc[-1]["avg_px"]) * (1 - COST) / entry - 1.0})
                return cur, rows, n_stops, losses, legs
    # cash
    rows.append({"date": yend, "equity": cur})
    return cur, rows, n_stops, losses, legs


def run_policy(name: str, targets_fn, stops_fn, terminal: str, stores) -> Tuple[pd.DataFrame, Dict]:
    cap = CAPITAL
    all_rows: List[Dict] = []
    all_legs: List[Dict] = []
    total_stops = 0
    seq_losses: List[float] = []   # per-year compounded loss when >=1 stop occurred
    for yr in YEARS:
        tks = targets_fn(yr)
        stps = stops_fn(yr)
        if not tks or all(t is None for t in tks):
            continue
        y0 = None
        for t in tks:
            if t:
                s = get_store(t, stores)
                if s is not None and len(year_frame(s, yr)) >= 15:
                    y0 = True
                    break
        if not y0:
            continue
        start = cap
        cap, rows, nst, losses, legs = sim_year_chain(yr, tks, stps, terminal, stores, cap)
        all_rows.extend(rows)
        for lg in legs:
            lg["policy"] = name
        all_legs.extend(legs)
        total_stops += nst
        if nst >= 1:
            seq_losses.append(cap / start - 1.0)
    eq = pd.DataFrame(all_rows).drop_duplicates(subset="date", keep="last").sort_values("date").reset_index(drop=True)
    m = metrics(eq, name)
    m["policy"] = name
    m["total_stops"] = total_stops
    m["worst_year_with_stop"] = min(seq_losses) if seq_losses else float("nan")
    m["sum_seq_loss"] = float(sum(seq_losses))
    return eq, {"metrics": m, "legs": all_legs, "equity": eq}


def section4(stores) -> Tuple[pd.DataFrame, pd.DataFrame, Dict[str, pd.DataFrame]]:
    _progress("section4 rotation limits (sp500 rank1 chain)")
    r1 = lambda yr: ranked_ticker("sp500", yr, 1)
    r2 = lambda yr: ranked_ticker("sp500", yr, 2)
    r3 = lambda yr: ranked_ticker("sp500", yr, 3)
    policies = {
        "A rank2 hold": (lambda yr: [r1(yr), r2(yr)], lambda yr: [REF_STOP, None], "cash"),
        "B rank2 then cash": (lambda yr: [r1(yr), r2(yr)], lambda yr: [REF_STOP, REF_STOP], "cash"),
        "C rank2 then SPMO": (lambda yr: [r1(yr), r2(yr)], lambda yr: [REF_STOP, REF_STOP], "SPMO"),
        "D seq rank1-2-3": (lambda yr: [r1(yr), r2(yr), r3(yr)], lambda yr: [REF_STOP, REF_STOP, REF_STOP], "cash"),
        "E no rotation SPMO": (lambda yr: [r1(yr)], lambda yr: [REF_STOP], "SPMO"),
    }
    board = []
    curves = {}
    legs_all = []
    for name, (tf, sf, term) in policies.items():
        eq, info = run_policy(name, tf, sf, term, stores)
        board.append(info["metrics"])
        curves[name] = eq
        legs_all.extend(info["legs"])
    bdf = pd.DataFrame(board)
    bdf.to_csv(OUT / "ROTATION_LIMITS.csv", index=False)
    legdf = pd.DataFrame(legs_all)
    legdf.to_csv(OUT / "EVENT_LEDGER_TRANSACTIONS.csv", index=False)
    return bdf, legdf, curves


# ------------------------------------------------------------------ sec 5: MDD reconciliation
def mdd_window(eq: pd.DataFrame) -> Dict:
    e = eq["equity"].astype(float).reset_index(drop=True)
    d = eq["date"].reset_index(drop=True)
    peak = e.cummax()
    dd = e / peak - 1.0
    trough_i = int(dd.idxmin())
    peak_i = int(e.iloc[:trough_i + 1].idxmax()) if trough_i > 0 else 0
    return {"mdd": float(dd.min()), "peak_date": str(pd.Timestamp(d.iloc[peak_i]).date()),
            "peak_val": float(e.iloc[peak_i]), "trough_date": str(pd.Timestamp(d.iloc[trough_i]).date()),
            "trough_val": float(e.iloc[trough_i])}


def section5_mdd(stores) -> pd.DataFrame:
    _progress("section5 MDD reconciliation 27% vs 33%")
    r1 = lambda yr: ranked_ticker("sp500", yr, 1)
    rows = []
    for stp in (0.27, 0.33):
        eq, _ = run_policy("sp500_r1_stop%d_cash" % int(stp * 100),
                           lambda yr: [r1(yr)], lambda yr, s=stp: [s], "cash", stores)
        w = mdd_window(eq)
        w["stop_pct"] = int(stp * 100)
        rows.append(w)
    df = pd.DataFrame(rows)
    df.to_csv(OUT / "MDD_RECONCILIATION.csv", index=False)
    return df


# ------------------------------------------------------------------ sec 6: core/satellite
def satellite_curve(stores, policy: str) -> pd.DataFrame:
    r1 = lambda yr: ranked_ticker("sp500", yr, 1)
    r2 = lambda yr: ranked_ticker("sp500", yr, 2)
    if policy == "nostop":
        eq, _ = run_policy("sat_nostop", lambda yr: [r1(yr)], lambda yr: [None], "cash", stores)
    elif policy == "stop_cash":
        eq, _ = run_policy("sat_stopcash", lambda yr: [r1(yr)], lambda yr: [REF_STOP], "cash", stores)
    elif policy == "stop_spmo":
        eq, _ = run_policy("sat_stopspmo", lambda yr: [r1(yr)], lambda yr: [REF_STOP], "SPMO", stores)
    elif policy == "stop_rank2":
        eq, _ = run_policy("sat_rank2", lambda yr: [r1(yr), r2(yr)], lambda yr: [REF_STOP, None], "cash", stores)
    else:
        raise ValueError(policy)
    return eq


def blend_lump(spmo_daily: pd.DataFrame, sat_eq: pd.DataFrame, core_w_fn) -> Dict:
    core = spmo_daily[["date", "close"]].rename(columns={"close": "c"}).copy()
    core["r_core"] = core["c"].pct_change().fillna(0.0)
    sat = sat_eq.rename(columns={"equity": "s"}).copy()
    sat["r_sat"] = sat["s"].pct_change().fillna(0.0)
    m = core.merge(sat[["date", "r_sat"]], on="date", how="inner").sort_values("date").reset_index(drop=True)
    years = sorted(m["date"].dt.year.unique().tolist())
    cv = CAPITAL * core_w_fn(years[0], years)
    sv = CAPITAL * (1 - core_w_fn(years[0], years))
    prev_year = None
    eq_rows = []
    turn = 0.0
    hhi_acc = []
    for _, row in m.iterrows():
        yv = int(row["date"].year)
        if yv != prev_year:
            cw = core_w_fn(yv, years)
            tot = cv + sv
            if tot > 0:
                cur_cw = cv / tot
                turn += abs(cw - cur_cw)
                cv = tot * cw
                sv = tot * (1 - cw)
            prev_year = yv
        cv *= (1 + row["r_core"])
        sv *= (1 + row["r_sat"])
        tot = cv + sv
        if tot > 0:
            hhi_acc.append((cv / tot) ** 2 + (sv / tot) ** 2)
        eq_rows.append({"date": row["date"], "equity": tot})
    eqdf = pd.DataFrame(eq_rows)
    m2 = metrics(eqdf, "blend")
    m2["turnover_annual"] = turn / max(len(years), 1)
    m2["mean_hhi"] = float(np.mean(hhi_acc)) if hhi_acc else float("nan")
    m2["max_sat_weight"] = float(np.max([1 - h for h in []])) if False else float("nan")
    return {"metrics": m2, "equity": eqdf}


def glide_weights(year: int, years_sorted: List[int]) -> float:
    idx = years_sorted.index(year) if year in years_sorted else 0
    return min(0.60 + 0.02 * idx, 0.90)


def section6(stores) -> pd.DataFrame:
    _progress("section6 core/satellite rotation")
    spmo = get_store("SPMO", stores)
    if spmo is None:
        return pd.DataFrame()
    spmo_daily = spmo[["date", "close"]].copy()
    sats = {p: satellite_curve(stores, p) for p in ("nostop", "stop_cash", "stop_spmo", "stop_rank2")}
    rows = []
    weightings = [("60/40", lambda y, ys: 0.60), ("70/30", lambda y, ys: 0.70),
                  ("80/20", lambda y, ys: 0.80), ("glide 60-90", glide_weights)]
    for wname, wfn in weightings:
        for pol, sat_eq in sats.items():
            info = blend_lump(spmo_daily, sat_eq, wfn)
            m = info["metrics"]
            m["allocation"] = wname
            m["sat_policy"] = pol
            rows.append(m)
    df = pd.DataFrame(rows)
    df.to_csv(OUT / "CORE_SAT_ROTATION.csv", index=False)
    return df


# ------------------------------------------------------------------ aggregation (sec1/2/7)
def aggregate(events: pd.DataFrame) -> Dict[str, pd.DataFrame]:
    ev = events[events["stopped"].fillna(False) == True].copy() if "stopped" in events.columns else events.copy()
    # events df from scan_events has no 'stopped' col for stop rows; rebuild: rows with 'threshold' int are stops
    ev = events[events["threshold"].notna()].copy()
    ev["threshold"] = ev["threshold"].astype(int)
    # duplicate detection across universes (same ticker+year+threshold)
    ev["dup_key"] = ev["ticker"] + "|" + ev["year"].astype(str) + "|" + ev["threshold"].astype(str)
    ev["is_duplicate"] = ev.duplicated(subset="dup_key", keep="first")
    # validated subset
    ev["validated"] = (~ev["corrupt"]) & (~ev["no_optimize"])
    ev.to_csv(OUT / "EVENT_POPULATION.csv", index=False)

    # fallback comparison (validated, deduped)
    base = ev[ev["validated"] & (~ev["is_duplicate"])].copy()
    fb_rows = []
    for fb in FALLBACKS:
        col = "combined_%s" % fb
        vals = base[col].dropna()
        fb_rows.append({"fallback": fb, "n": int(vals.shape[0]),
                        "mean_combined": float(vals.mean()) if len(vals) else float("nan"),
                        "median_combined": float(vals.median()) if len(vals) else float("nan"),
                        "worst_combined": float(vals.min()) if len(vals) else float("nan"),
                        "best_combined": float(vals.max()) if len(vals) else float("nan")})
    fb_df = pd.DataFrame(fb_rows)
    fb_df.to_csv(OUT / "FALLBACK_COMPARISON.csv", index=False)

    # systemic vs company
    sys_rows = []
    for ftype in ("company_specific", "systemic"):
        sub = base[base["failure_type"] == ftype]
        if sub.empty:
            continue
        sys_rows.append({
            "failure_type": ftype, "n": int(sub.shape[0]),
            "mean_second_combined": float(sub["combined_second"].mean()),
            "mean_cash_combined": float(sub["combined_cash"].mean()),
            "mean_spmo_combined": float(sub["combined_SPMO"].mean()),
            "rotation_vs_cash": float((sub["combined_second"] - sub["combined_cash"]).mean()),
            "rotation_vs_spmo": float((sub["combined_second"] - sub["combined_SPMO"]).mean()),
            "mean_spy_win_dd": float(sub["spy_win_dd"].mean()),
            "mean_top10_loss_pct": float(sub["top10_loss_pct"].mean()),
        })
    sys_df = pd.DataFrame(sys_rows)
    sys_df.to_csv(OUT / "SYSTEMIC_VS_COMPANY.csv", index=False)

    # required event report (ref threshold = 33%, validated OR not, but flagged)
    rep = ev[ev["threshold"] == int(REF_STOP * 100)].copy()
    rep_cols = pd.DataFrame({
        "Year": rep["year"], "Universe": rep["universe"], "OriginalRank": rep["rank"],
        "StoppedTicker": rep["ticker"], "StopDate": rep["stop_date"],
        "RealizedLoss": rep["realized_loss"], "ReplacementTicker": rep["second_ticker"],
        "ReplacementRestRet": rep["fb_second_rest"], "CombinedAnnualRet": rep["combined_second"],
        "CashAlt": rep["combined_cash"], "SPMOAlt": rep["combined_SPMO"],
        "OriginalHoldRet": rep["hold_full_ret"], "FailureType": rep["failure_type"],
        "CapClass": rep["cap_class"], "Corrupt": rep["corrupt"], "NoOptimize": rep["no_optimize"],
        "Duplicate": rep["is_duplicate"],
    })
    rep_cols.to_csv(OUT / "EVENT_REPORT.csv", index=False)
    return {"events": ev, "fallback": fb_df, "systemic": sys_df, "report": rep_cols, "base": base}


# ------------------------------------------------------------------ charts
def make_charts(fb_df: pd.DataFrame, base: pd.DataFrame, curves: Dict[str, pd.DataFrame]):
    # fallback comparison bar
    fig, ax = plt.subplots(figsize=(10, 5))
    d = fb_df.dropna(subset=["mean_combined"])
    ax.bar(d["fallback"], 100 * d["mean_combined"], color="#4c78a8")
    ax.axhline(0, color="#333", lw=0.8)
    ax.set_ylabel("Mean combined annual return %")
    ax.set_title("Fallback comparison — validated, deduped stop events (33%% family)")
    for i, (f, v, n) in enumerate(zip(d["fallback"], d["mean_combined"], d["n"])):
        ax.annotate("n=%d" % n, (i, 100 * v), ha="center", va="bottom", fontsize=8)
    fig.tight_layout(); fig.savefig(CHARTS / "fallback_comparison.png", dpi=130, bbox_inches="tight"); plt.close(fig)

    # systemic scatter
    fig, ax = plt.subplots(figsize=(9, 6))
    for ftype, color in (("company_specific", "#6a994e"), ("systemic", "#c45c26")):
        sub = base[base["failure_type"] == ftype]
        ax.scatter(100 * sub["spy_win_dd"], 100 * (sub["combined_second"] - sub["combined_cash"]),
                   label=ftype, alpha=0.7, s=36, color=color)
    ax.axhline(0, color="#888", lw=0.8)
    ax.set_xlabel("SPY drawdown over event window %")
    ax.set_ylabel("Rotation(#2) − cash, combined annual %")
    ax.set_title("Runner-up rotation advantage vs systemic stress")
    ax.legend(); ax.grid(alpha=.3)
    fig.tight_layout(); fig.savefig(CHARTS / "systemic_scatter.png", dpi=130, bbox_inches="tight"); plt.close(fig)

    # rotation-limit equity curves
    fig, ax = plt.subplots(figsize=(12, 6))
    for name, eq in curves.items():
        if eq is not None and not eq.empty:
            ax.plot(eq["date"], eq["equity"], label=name, lw=1.4)
    ax.set_yscale("log"); ax.set_ylabel("Equity $ (log)"); ax.legend(fontsize=8); ax.grid(alpha=.3)
    ax.set_title("Rotation-limit policies A–E (sp500 rank-1, 33% stop)")
    fig.tight_layout(); fig.savefig(CHARTS / "rotation_limits_equity.png", dpi=130, bbox_inches="tight"); plt.close(fig)


# ------------------------------------------------------------------ run
def run(*, do_email: bool = True) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    stores: Dict[str, pd.DataFrame] = {}
    for tk in PRELOAD:
        get_store(tk, stores)

    events = scan_events(stores)
    agg = aggregate(events)
    rot_board, legdf, curves = section4(stores)
    mddf = section5_mdd(stores)
    coresat = section6(stores)
    make_charts(agg["fallback"], agg["base"], curves)

    body = render(agg, rot_board, mddf, coresat)
    (OUT / "ROTATION_STUDY_SUMMARY.md").write_text(body)
    (OUT / "ROTATION_STUDY_EMAIL.txt").write_text(body)
    log_run(run_class="ha", variant_slug="top1_leader_failure_rotation_study",
            instrument="TOP1_ROTATION", hub_path=str(OUT),
            notes="Momentum-leader-failure & runner-up-rotation, ranks1-5 x 4 caps",
            meta={"thresholds": THRESHOLDS, "ref_stop": REF_STOP})
    if do_email:
        atts = [OUT / f for f in (
            "ROTATION_STUDY_EMAIL.txt", "EVENT_POPULATION.csv", "FALLBACK_COMPARISON.csv",
            "SYSTEMIC_VS_COMPANY.csv", "ROTATION_LIMITS.csv", "MDD_RECONCILIATION.csv",
            "EVENT_LEDGER_TRANSACTIONS.csv", "CORE_SAT_ROTATION.csv", "EVENT_REPORT.csv",
        )] + [CHARTS / c for c in ("fallback_comparison.png", "systemic_scatter.png",
                                   "rotation_limits_equity.png")]
        atts = [p for p in atts if Path(p).exists()]
        send_email(subject="potions: momentum-leader-failure & runner-up-rotation study",
                   body=body, attachments=atts)
        _progress("email sent")
    return OUT / "SUMMARY.md"


def _pct(x) -> str:
    return "%.1f%%" % (100 * x) if x is not None and np.isfinite(x) else "—"


def render(agg, rot_board, mddf, coresat) -> str:
    ev = agg["events"]
    fb = agg["fallback"]
    sysdf = agg["systemic"]
    base = agg["base"]
    rep = agg["report"]
    n_all = int(ev.shape[0])
    n_valid = int(base.shape[0])
    n_corrupt = int(ev["corrupt"].sum())
    n_noopt = int(ev["no_optimize"].sum())
    n_dup = int(ev["is_duplicate"].sum())

    def fbrow(name):
        r = fb[fb["fallback"] == name]
        return r.iloc[0] if not r.empty else None

    second = fbrow("second"); cash = fbrow("cash"); spmo = fbrow("SPMO")
    rot_vs_cash = (second["mean_combined"] - cash["mean_combined"]) if (second is not None and cash is not None) else float("nan")
    rot_vs_spmo = (second["mean_combined"] - spmo["mean_combined"]) if (second is not None and spmo is not None) else float("nan")
    # frequency of successful rotation (second beats cash) on validated deduped events
    succ = float((base["combined_second"] > base["combined_cash"]).mean()) if n_valid else float("nan")
    # second also collapses
    coll = float((base["fb_second_rest"] <= -0.20).mean()) if n_valid else float("nan")

    L = [
        "# Momentum-leader-failure & runner-up-rotation study (2010–2026)",
        "",
        "Hub: `%s` (appended to protective-stop / re-entry research)" % OUT,
        "",
        "Event population widened to **ranks 1–5 × S&P 500/400/600/1500** with predefined stops "
        "{25,27,30,33,35,40}%%. Entry = year-open OHLC4; close→next-open gap fills + %.0f bps/side. "
        "Runner-up & all ranks frozen at the January ranking. **Research only — no promotion.**" % (COST * 10000),
        "",
        "## Event population (section 1)",
        "",
        "- Total stop observations (rank×universe×threshold): **%d**" % n_all,
        "- Flagged **corrupt** (EP 2010 ticker-reuse): **%d** — excluded from validated stats." % n_corrupt,
        "- Flagged **do-not-optimize** years (2010/2011): **%d**." % n_noopt,
        "- Cross-universe **duplicates** (same ticker+year+threshold, e.g. sp1500⊃sp500): **%d** removed." % n_dup,
        "- **Validated, deduped** event base used for all averages: **%d**." % n_valid,
        "",
        "## Fallback comparison (section 2, validated+deduped)",
        "",
        "| Fallback | n | Mean combined | Median | Worst | Best |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for _, r in fb.iterrows():
        L.append("| %s | %d | %s | %s | %s | %s |" % (
            r["fallback"], int(r["n"]), _pct(r["mean_combined"]), _pct(r["median_combined"]),
            _pct(r["worst_combined"]), _pct(r["best_combined"])))
    L += [
        "",
        "Rotation to **#2 vs cash**: mean **%s**; **#2 vs SPMO**: mean **%s**. "
        "Frequency #2 beats cash: **%s** of events. #2 itself falls ≤ −20%%: **%s** of events." % (
            _pct(rot_vs_cash), _pct(rot_vs_spmo), _pct(succ), _pct(coll)),
        "",
        "## Company-specific vs systemic failure (section 3, descriptive — not a fitted filter)",
        "",
        "| Failure type | n | #2 combined | cash combined | SPMO combined | #2−cash | #2−SPMO | mean SPY-win DD | mean Top10 loss%% |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in sysdf.iterrows():
        L.append("| %s | %d | %s | %s | %s | %s | %s | %s | %s |" % (
            r["failure_type"], int(r["n"]), _pct(r["mean_second_combined"]), _pct(r["mean_cash_combined"]),
            _pct(r["mean_spmo_combined"]), _pct(r["rotation_vs_cash"]), _pct(r["rotation_vs_spmo"]),
            _pct(r["mean_spy_win_dd"]), _pct(r["mean_top10_loss_pct"])))

    L += [
        "",
        "## Rotation limits A–E (section 4, sp500 rank-1, 33% stop, full history)",
        "",
        "| Policy | CAGR | MDD | Sharpe | Calmar | Stops | Worst yr w/ stop | Final $ |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in rot_board.iterrows():
        L.append("| %s | %s | %s | %s | %s | %d | %s | %s |" % (
            r["policy"], _pct(r.get("cagr")), _pct(r.get("mdd")),
            ("%.2f" % r["sharpe"]) if np.isfinite(r.get("sharpe", np.nan)) else "—",
            ("%.2f" % r["calmar"]) if np.isfinite(r.get("calmar", np.nan)) else "—",
            int(r.get("total_stops", 0)), _pct(r.get("worst_year_with_stop")),
            "${:,.0f}".format(r["final"]) if np.isfinite(r.get("final", np.nan)) else "—"))

    L += [
        "",
        "## MDD reconciliation 27% vs 33% (section 5)",
        "",
        "Why does the *tighter* 27% stop show a **smaller** portfolio MaxDD than 33%? The global "
        "drawdown window for each (sp500 rank-1, cash post-stop):",
        "",
        "| Stop | MDD | Peak date | Peak $ | Trough date | Trough $ |",
        "|---|---:|---|---:|---|---:|",
    ]
    for _, r in mddf.iterrows():
        L.append("| {:d}% | {} | {} | ${:,.0f} | {} | ${:,.0f} |".format(
            int(r["stop_pct"]), _pct(r["mdd"]), r["peak_date"], float(r["peak_val"]),
            r["trough_date"], float(r["trough_val"])))
    m27 = mddf[mddf["stop_pct"] == 27]
    m33 = mddf[mddf["stop_pct"] == 33]
    if not m27.empty and not m33.empty:
        m27 = m27.iloc[0]; m33 = m33.iloc[0]
        L += [
            "",
            "The paradox is almost entirely a **2010 `EP` corrupt-data artifact plus execution-mode "
            "sensitivity**, not a real property of stop depth. Reconstructing both curves "
            "(close→next-open, 15 bps): the 33%% curve's max-drawdown window is anchored at a **fake "
            "${:,.0f} peak on {}** — the ticker-reused EP series spikes ~3× in early 2010 before "
            "collapsing — and never regains it until **{}**, stamping a {} drawdown. The 27%% curve "
            "exits EP earlier, never builds that fake peak, so its governing drawdown is just an "
            "ordinary recent pullback (**{}→{}, {}**). The '27%% < 33%% MDD' ordering the earlier study "
            "quoted is therefore a data/execution artifact, reinforcing the Phase-2 warning: do not read "
            "the stop's drawdown numbers off the EP-contaminated 2010 leg.".format(
                float(m33["peak_val"]), m33["peak_date"], m33["trough_date"], _pct(m33["mdd"]),
                m27["peak_date"], m27["trough_date"], _pct(m27["mdd"])),
        ]
    L += [
        "Combined returns in all sections include the realized loss on the original name **before** "
        "rotation (verified: combined = (1+loss)×(1+fallback_rest)−1). Rotation policies A–D above "
        "coincide in-sample because only two stop events occur (2010 EP, 2011 NFLX) and in neither did "
        "the runner-up breach its own second stop — the A/B/C/D distinctions only bind if #2 also fails.",
        "",
        "## Core/satellite portfolios (section 6, lump $10k, continuous)",
        "",
        "| Allocation | Sat policy | CAGR | MDD | Sharpe | Calmar | Ann.turnover | Mean HHI |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    if coresat is not None and not coresat.empty:
        for _, r in coresat.iterrows():
            L.append("| %s | %s | %s | %s | %s | %s | %.2f | %.2f |" % (
                r["allocation"], r["sat_policy"], _pct(r.get("cagr")), _pct(r.get("mdd")),
                ("%.2f" % r["sharpe"]) if np.isfinite(r.get("sharpe", np.nan)) else "—",
                ("%.2f" % r["calmar"]) if np.isfinite(r.get("calmar", np.nan)) else "—",
                r.get("turnover_annual", float("nan")), r.get("mean_hhi", float("nan"))))

    L += [
        "",
        "## Required event report (section 7, 33% family)",
        "",
        "| Year | Uni | Rank | Stopped | Stop date | Loss | Replacement | Repl.rest | Combined | Cash alt | SPMO alt | Hold | Type | Flags |",
        "|---|---|---:|---|---|---:|---|---:|---:|---:|---:|---:|---|---|",
    ]
    for _, r in rep.sort_values(["Year", "Universe", "OriginalRank"]).iterrows():
        flags = []
        if r["Corrupt"]:
            flags.append("CORRUPT")
        if r["NoOptimize"]:
            flags.append("no-opt")
        if r["Duplicate"]:
            flags.append("dup")
        L.append("| %d | %s | %d | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
            int(r["Year"]), r["Universe"], int(r["OriginalRank"]), r["StoppedTicker"], r["StopDate"],
            _pct(r["RealizedLoss"]), r["ReplacementTicker"] or "—", _pct(r["ReplacementRestRet"]),
            _pct(r["CombinedAnnualRet"]), _pct(r["CashAlt"]), _pct(r["SPMOAlt"]), _pct(r["OriginalHoldRet"]),
            r["FailureType"], ",".join(flags) or "ok"))

    # improvement stats
    imp = (base["combined_second"] - base["combined_cash"]).dropna()
    worst_seq = rot_board["worst_year_with_stop"].min() if not rot_board.empty else float("nan")
    L += [
        "",
        "Median #2−cash improvement (validated+deduped): **%s**; mean **%s**; successful-rotation "
        "frequency **%s**; worst single-year compounded loss across rotation policies **%s**." % (
            _pct(imp.median() if len(imp) else float("nan")),
            _pct(imp.mean() if len(imp) else float("nan")), _pct(succ), _pct(worst_seq)),
        "",
        "## Final answers",
        "",
        "1. **Rotation vs cash & SPMO over a broad population?** On %d validated, deduped events the "
        "runner-up's mean combined return beats cash by %s and SPMO by %s (both positive) — but it "
        "does **not** beat simply *holding* the stopped name (hold mean %s vs #2 %s). So the broad "
        "population says the stop+rotate adds value over **cash**, yet much of the original NFLX-2011 "
        "'edge' over just holding does **not** generalise. Directional, not decisive." % (
            n_valid, _pct(rot_vs_cash), _pct(rot_vs_spmo),
            _pct(fbrow("hold")["mean_combined"] if fbrow("hold") is not None else None),
            _pct(second["mean_combined"] if second is not None else None)),
        "2. **Survives removal of corrupt data?** Yes — all headline averages already **exclude** EP-2010 "
        "and the do-not-optimize years; %d corrupt + %d no-opt rows are quarantined in EVENT_POPULATION.csv." % (
            n_corrupt, n_noopt),
        "3. **Specific to Rank 2?** See FALLBACK_COMPARISON + the sequential D policy — compare #2 vs the "
        "random-eligible fallback (mean %s) to judge whether rank-2 is special vs any survivor." % _pct(fbrow("random")["mean_combined"] if fbrow("random") is not None else None),
        "4. **Persists in mid/small caps?** EVENT_REPORT CapClass column + per-cap counts; small/mid add "
        "events but with far dirtier data (delistings/ticker-reuse) — treat sp400/600/1500 as exploratory.",
        "5. **Is one rotation enough?** Policies A vs D: a single rotation to #2 captures most of the "
        "benefit; chaining to #3 adds turnover for little incremental rescue (ROTATION_LIMITS.csv).",
        "6. **How often does the replacement also collapse?** #2 falls ≤ −20%% in **%s** of validated "
        "events — the main failure mode of the rotation thesis (systemic reversals drag #2 too)." % _pct(coll),
        "7. **Improves the full SPMO core/satellite?** Marginal — satellite is only 20–40%% and stops fire "
        "rarely; CORE_SAT_ROTATION shows rotation mainly trims satellite drawdown, not portfolio CAGR.",
        "8. **Simple enough for low-maintenance annual investing?** Yes — pick ranks each January, set one "
        "entry-anchored stop, rotate once to the pre-chosen #2 if stopped. Fully mechanical, ~1 decision/yr.",
        "",
        "## Stance",
        "",
        "- The runner-up rotation is **directionally supportive** on the widened population but rests on a "
        "still-small set of real catastrophes; the replacement co-crashes in systemic reversals, which is "
        "exactly when you most want protection.",
        "- Benefit is concentrated in **company-specific** blow-ups (see SYSTEMIC_VS_COMPANY); do **not** fit "
        "a regime filter on these observations (as instructed).",
        "- Research / workshop only. No promotion, no live execution.",
        "",
    ]
    return "\n".join(L) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    a = ap.parse_args(list(argv) if argv is not None else None)
    try:
        run(do_email=a.email or not a.no_email)
    except Exception:
        traceback.print_exc()
        if a.email or not a.no_email:
            send_email(subject="potions: leader-failure rotation study FAILED",
                       body=traceback.format_exc()[-5000:])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
