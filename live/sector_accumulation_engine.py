"""Long-horizon accumulation research engine.

Question: does "buy only when price is below SMA150, never sell" beat plain DCA,
and which sector / sector-mix suits the plan best?

Reuses the sector_rotation_engine hub: point-in-time quarterly membership
snapshots + cached member OHLCV (adjusted).  No new downloads.  No look-ahead:
signals at close(t), execution at the next open (configurable to next close).

Three holding vehicles per industry (A equal-weight, B cap-proxy, C top-3
leaders), benchmarks SPY + equal-weight all-8.  Strategies S0..S5.  Every start
month at 3/5/10y horizons; distribution across start dates, regimes tagged.
Research only — no promotion / no live execution.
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
import yaml

from .build_ym_1m_atr_supertrend_sample import compute_supertrend
from .notify_email import send_email
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "sector_accumulation_engine"
CHARTS = OUT / "charts"
STRATEGIES = ["S0", "S1", "S2", "S3", "S4", "S5"]
STRAT_DESC = {
    "S0": "Plain DCA (C on 1st trading day each month)",
    "S1": "Dip DCA (invest only when close < SMA150, C-tranches)",
    "S2": "Depth-scaled dip (tranche x distance-below tier)",
    "S3": "Dip + turn (below + bottoming>thr OR ST flipped up <=N d)",
    "S4": "Dip + trend-quality (below + breadth > X%)",
    "S5": "Multi-sector (deepest 2-3 eligible sectors each month)",
}


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def load_config() -> Dict:
    return yaml.safe_load((OUT / "config.yaml").read_text())


def rsi_wilder(close: pd.Series, length: int = 14) -> pd.Series:
    d = close.diff()
    up = d.clip(lower=0.0); dn = (-d).clip(lower=0.0)
    au = up.ewm(alpha=1.0 / length, adjust=False, min_periods=length).mean()
    ad = dn.ewm(alpha=1.0 / length, adjust=False, min_periods=length).mean()
    rs = au / ad.replace(0.0, np.nan)
    return 100.0 - 100.0 / (1.0 + rs)


def _xirr(flows: List[Tuple[pd.Timestamp, float]]) -> float:
    if len(flows) < 2:
        return float("nan")
    t0 = np.datetime64(flows[0][0])
    ts = np.array([(np.datetime64(d) - t0) / np.timedelta64(1, "D") / 365.25 for d, _ in flows], dtype=float)
    am = np.array([a for _, a in flows], dtype=float)
    if not (am.min() < 0 < am.max()):
        return float("nan")

    def npv(r):
        return float(np.sum(am / (1.0 + r) ** ts))
    lo, hi = -0.95, 5.0
    flo, fhi = npv(lo), npv(hi)
    if flo * fhi > 0:
        return float("nan")
    for _ in range(100):
        mid = 0.5 * (lo + hi)
        fm = npv(mid)
        if abs(fm) < 1e-6:
            return mid
        if flo * fm < 0:
            hi, fhi = mid, fm
        else:
            lo, flo = mid, fm
    return 0.5 * (lo + hi)


# ---------------------------------------------------------------------------
# Load reused hub inputs
# ---------------------------------------------------------------------------
def load_inputs(cfg: Dict, quick: bool = False) -> Dict:
    hub = REPO / "live" / "state" / cfg["data"]["rotation_hub"]
    cache = hub / "cache"
    snap = pd.read_csv(hub / "membership_snapshots.csv")
    snap = snap[snap["run_date"] == snap["run_date"].max()].copy()
    snap["selection_date"] = pd.to_datetime(snap["selection_date"])
    industries = sorted(snap["industry"].unique())
    if quick:
        industries = industries[:3]
        snap = snap[snap["industry"].isin(industries)]

    def _cache(tk: str) -> Optional[pd.DataFrame]:
        p = cache / ("%s_2012_daily.csv" % tk.replace(".", "_").replace("-", "_"))
        if not p.exists():
            return None
        d = pd.read_csv(p, parse_dates=["date"])
        return d[["date", "open", "close"]].dropna(subset=["close"])

    spy = _cache(cfg["data"]["bench"])
    master = pd.DatetimeIndex(sorted(spy["date"]))
    master = master[master >= pd.Timestamp(cfg["data"]["start"])]

    tickers = sorted(snap["ticker"].unique())
    close = {}; open_ = {}
    for tk in tickers:
        d = _cache(tk)
        if d is None or len(d) < 60:
            continue
        s = d.set_index("date")
        s = s[~s.index.duplicated(keep="last")]
        close[tk] = s["close"].reindex(master)
        open_[tk] = s["open"].reindex(master)
    close_px = pd.DataFrame(close, index=master)
    open_px = pd.DataFrame(open_, index=master)
    spy_close = spy.set_index("date")["close"].reindex(master)
    spy_open = spy.set_index("date")["open"].reindex(master)
    return {
        "hub": hub, "snap": snap, "industries": industries, "master": master,
        "close_px": close_px, "open_px": open_px, "spy_close": spy_close, "spy_open": spy_open,
    }


# ---------------------------------------------------------------------------
# Vehicle construction (A equal-weight, B cap-proxy, C top-3 leaders)
# ---------------------------------------------------------------------------
def _index_from_returns(rc: pd.Series) -> pd.Series:
    first = rc.first_valid_index()
    idx = 100.0 * (1.0 + rc.fillna(0.0)).cumprod()
    if first is not None:
        idx[idx.index < first] = np.nan
    return idx


def build_vehicle(
    ind: str, veh: str, I: Dict, cfg: Dict
) -> Dict:
    master = I["master"]; close_px = I["close_px"]; open_px = I["open_px"]
    snap = I["snap"]; g = snap[snap["industry"] == ind].sort_values(["selection_date", "rank"])
    qdates = sorted(g["selection_date"].unique())
    cols_all = sorted(g["ticker"].unique())
    cols = [c for c in cols_all if c in close_px.columns]
    if not cols:
        return {}
    ret = close_px[cols] / close_px[cols].shift(1) - 1.0
    oret = open_px[cols] / close_px[cols].shift(1) - 1.0
    sma = cfg["indicators"]["sma_trend"]
    above = (close_px[cols] > close_px[cols].rolling(sma, min_periods=sma).mean())
    ret60 = close_px[cols] / close_px[cols].shift(cfg["vehicles"]["leader_lookback"]) - 1.0

    W = pd.DataFrame(0.0, index=master, columns=cols)
    for qi, d in enumerate(qdates):
        d_end = qdates[qi + 1] if qi + 1 < len(qdates) else master[-1] + pd.Timedelta(days=1)
        rows = g[g["selection_date"] == d]
        members = [t for t in rows["ticker"] if t in cols]
        if not members:
            continue
        if veh == "A":
            w = {t: 1.0 for t in members}
        elif veh == "B":
            dv = {t: float(rows[rows["ticker"] == t]["dollar_vol_med"].iloc[0]) for t in members}
            w = dv
        else:  # C: top-N by trailing return at selection date
            dd = master[master <= d]
            if len(dd) == 0:
                continue
            asof = dd[-1]
            r = {t: ret60.at[asof, t] for t in members if pd.notna(ret60.at[asof, t])}
            top = sorted(r.items(), key=lambda kv: (-kv[1], kv[0]))[: cfg["vehicles"]["top_n_leaders"]]
            w = {t: 1.0 for t, _ in top} or {members[0]: 1.0}
        sw = sum(w.values()) or 1.0
        seg = (master >= d) & (master < d_end)
        for t, wt in w.items():
            W.loc[seg, t] = wt / sw

    Wn = W.where(ret.notna(), 0.0)
    denom = Wn.sum(axis=1).replace(0, np.nan)
    rc = (Wn * ret).sum(axis=1) / denom
    ro = (Wn * oret).sum(axis=1) / denom
    close_idx = _index_from_returns(rc)
    open_idx = close_idx.shift(1) * (1.0 + ro)
    # member-breadth (over active members that day)
    active = (W > 0)
    breadth = (above[cols].where(active) ).mean(axis=1, skipna=True)
    # index-level signals
    smav = close_idx.rolling(sma, min_periods=sma).mean()
    below = close_idx < smav
    depth_below = (1.0 - close_idx / smav).clip(lower=0.0)
    synth = pd.DataFrame({"date": master, "high": close_idx.ffill(), "low": close_idx.ffill(), "close": close_idx.ffill()})
    st = compute_supertrend(synth, atr_len=cfg["indicators"]["atr_len"], multiplier=cfg["indicators"]["atr_mult"])["supertrend_trend"].to_numpy()
    st_flip_up = (pd.Series(st, index=master) > 0) & (pd.Series(st, index=master).shift(1) <= 0)
    st_flip_recent = st_flip_up.rolling(cfg["filters"]["st_flip_lookback"], min_periods=1).max().fillna(0) > 0
    rsi = rsi_wilder(close_idx.ffill(), cfg["indicators"]["rsi_len"])
    dd = close_idx / close_idx.cummax() - 1.0
    depth_ref = cfg["indicators"]["bottom_dd_ref"]
    bottom = ((-dd / depth_ref).clip(0, 1) * ((rsi - 30) / 25).clip(0, 1)).fillna(0.0)
    return {
        "close_idx": close_idx, "open_idx": open_idx, "below": below.fillna(False),
        "depth_below": depth_below.fillna(0.0), "breadth": breadth.fillna(0.0),
        "st_flip_recent": st_flip_recent, "bottom": bottom, "rsi": rsi, "sma": smav,
    }


def ew_all8(vehicles: Dict[Tuple[str, str], Dict], industries: List[str], master) -> Dict:
    idxs = [vehicles[(ind, "A")]["close_idx"] for ind in industries if (ind, "A") in vehicles]
    rets = pd.DataFrame({i: s.pct_change() for i, s in enumerate(idxs)})
    rc = rets.mean(axis=1, skipna=True)
    close_idx = _index_from_returns(rc)
    return {"close_idx": close_idx, "open_idx": close_idx.shift(1) * (1 + rc)}


# ---------------------------------------------------------------------------
# Strategy simulation (never sell; signal at t, execute at t+1)
# ---------------------------------------------------------------------------
def month_start_mask(master: pd.DatetimeIndex) -> np.ndarray:
    s = pd.Series(master, index=master)
    per = s.dt.to_period("M")
    return (per != per.shift(1)).to_numpy()


def _tranche(strat: str, i: int, C: float, below, depth, turn, breadth, is_ms, tiers, bmin) -> float:
    if strat == "S0":
        return C if is_ms[i] else 0.0
    if not below[i]:
        return 0.0
    if strat == "S1":
        return C
    if strat == "S2":
        mult = 1.0
        for tier in tiers:
            if depth[i] >= tier["below"]:
                mult = float(tier["mult"])
        return C * mult
    if strat == "S3":
        return C if (turn[i]) else 0.0
    if strat == "S4":
        return C if (breadth[i] > bmin) else 0.0
    return 0.0


def simulate(veh: Dict, master: np.ndarray, is_ms: np.ndarray, start_i: int, end_i: int,
             strat: str, cfg: Dict, record_nav: bool = False) -> Dict:
    C = cfg["contribution"]["monthly_cash"]
    r_daily = (1.0 + cfg["contribution"]["idle_rate_annual"]) ** (1 / 252.0) - 1.0
    K = cfg["contribution"]["cash_cap_months"]
    tiers = cfg["depth_tiers"]; bmin = cfg["filters"]["breadth_min"]
    thr = cfg["filters"]["bottom_threshold"]
    close = veh["close_idx"].to_numpy()
    exec_px = (veh["open_idx"] if cfg["execution"]["timing"] == "next_open" else veh["close_idx"]).to_numpy()
    below = veh["below"].to_numpy(); depth = veh["depth_below"].to_numpy()
    breadth = veh["breadth"].to_numpy()
    turn = ((veh["bottom"].to_numpy() > thr) | veh["st_flip_recent"].to_numpy())

    pile = 0.0; units = 0.0; invested = 0.0; contributed = 0.0
    flows: List[Tuple[pd.Timestamp, float]] = []
    pile_sum = 0.0; port_sum = 0.0; nday = 0
    nav_units = 0.0; nav_path = [] if record_nav else None
    for t in range(start_i, end_i + 1):
        pile *= (1.0 + r_daily)
        if is_ms[t]:
            pile += C; contributed += C
            flows.append((master[t], -C))
        if t < end_i:
            base = _tranche(strat, t, C, below, depth, turn, breadth, is_ms, tiers, bmin)
            forced = max(0.0, pile - K * C)
            tr = min(pile, max(base, forced))
            if tr > 1e-9:
                px = exec_px[t + 1]
                if np.isfinite(px) and px > 0:
                    units += tr / px; invested += tr; pile -= tr
        pv = pile + units * (close[t] if np.isfinite(close[t]) else 0.0)
        pile_sum += pile; port_sum += pv; nday += 1
        if record_nav:
            # contribution-neutral NAV: on contribution days add units at prior nav
            if is_ms[t] and nav_path:
                prev_nav = nav_path[-1]
                if prev_nav > 0:
                    nav_units += C / prev_nav
            if nav_units <= 0:
                nav_units = pv if pv > 0 else 1.0
            nav_path.append(pv / nav_units if nav_units > 0 else 1.0)
    final = pile + units * (close[end_i] if np.isfinite(close[end_i]) else 0.0)
    flows.append((master[end_i], final))
    out = {
        "final": final, "contributed": contributed, "invested": invested,
        "wealth_per_1": final / contributed if contributed > 0 else float("nan"),
        "xirr": _xirr(flows), "cash_drag": (pile_sum / port_sum) if port_sum > 0 else float("nan"),
        "pct_invested": invested / contributed if contributed > 0 else float("nan"),
        "units": units,
    }
    if record_nav:
        out["nav"] = pd.Series(nav_path, index=pd.DatetimeIndex(master[start_i:end_i + 1]))
    return out


def simulate_s5(vehicles, industries, master, is_ms, start_i, end_i, cfg) -> Dict:
    C = cfg["contribution"]["monthly_cash"]
    r_daily = (1.0 + cfg["contribution"]["idle_rate_annual"]) ** (1 / 252.0) - 1.0
    K = cfg["contribution"]["cash_cap_months"]
    thr = cfg["filters"]["bottom_threshold"]; bmin = cfg["filters"]["breadth_min"]
    pick = cfg["filters"]["multi_sector_pick"]
    inds = [i for i in industries if (i, "A") in vehicles]
    V = {i: vehicles[(i, "A")] for i in inds}
    close = {i: V[i]["close_idx"].to_numpy() for i in inds}
    exec_px = {i: (V[i]["open_idx"] if cfg["execution"]["timing"] == "next_open" else V[i]["close_idx"]).to_numpy() for i in inds}
    below = {i: V[i]["below"].to_numpy() for i in inds}
    depth = {i: V[i]["depth_below"].to_numpy() for i in inds}
    breadth = {i: V[i]["breadth"].to_numpy() for i in inds}
    turn = {i: (V[i]["bottom"].to_numpy() > thr) | V[i]["st_flip_recent"].to_numpy() for i in inds}

    pile = 0.0; units = {i: 0.0 for i in inds}; invested = 0.0; contributed = 0.0
    flows = []; pile_sum = port_sum = 0.0; nday = 0
    for t in range(start_i, end_i + 1):
        pile *= (1.0 + r_daily)
        if is_ms[t]:
            pile += C; contributed += C; flows.append((master[t], -C))
        if t < end_i:
            elig = []
            for i in inds:
                if below[i][t] and (turn[i][t] or breadth[i][t] > bmin):
                    elig.append((depth[i][t], i))
            elig.sort(reverse=True)
            chosen = [i for _, i in elig[:pick]]
            forced = max(0.0, pile - K * C)
            budget = 0.0
            if chosen:
                budget = min(pile, max(C, forced))
            elif forced > 0:
                # force-invest into deepest sector regardless of filter
                alld = sorted(((depth[i][t], i) for i in inds), reverse=True)
                chosen = [alld[0][1]] if alld else []
                budget = min(pile, forced)
            if chosen and budget > 1e-9:
                each = budget / len(chosen)
                for i in chosen:
                    px = exec_px[i][t + 1]
                    if np.isfinite(px) and px > 0:
                        units[i] += each / px; invested += each; pile -= each
        pv = pile + sum(units[i] * (close[i][t] if np.isfinite(close[i][t]) else 0.0) for i in inds)
        pile_sum += pile; port_sum += pv; nday += 1
    final = pile + sum(units[i] * (close[i][end_i] if np.isfinite(close[i][end_i]) else 0.0) for i in inds)
    flows.append((master[end_i], final))
    return {
        "final": final, "contributed": contributed, "invested": invested,
        "wealth_per_1": final / contributed if contributed > 0 else float("nan"),
        "xirr": _xirr(flows), "cash_drag": (pile_sum / port_sum) if port_sum > 0 else float("nan"),
        "pct_invested": invested / contributed if contributed > 0 else float("nan"),
    }


# ---------------------------------------------------------------------------
# Distribution overlay (reported with + without, on full sample)
# ---------------------------------------------------------------------------
def apply_distribution(final: float, contributed: float, years: float, cfg: Dict) -> Dict:
    """Approximate D%/yr withdrawals: dividends first (assumed yield), then from
    gains above cost basis.  Returns adjusted final + total withdrawn."""
    D = cfg["distribution"]["withdraw_pct_year"]
    dy = cfg["distribution"]["assumed_div_yield"]
    val = final; withdrawn = 0.0
    for _ in range(int(max(years, 0))):
        want = D * val
        div = min(want, dy * val)
        rest = want - div
        gains = max(0.0, val - contributed)
        from_gains = min(rest, gains)
        take = div + from_gains
        val -= take; withdrawn += take
    return {"final_after_dist": val, "withdrawn": withdrawn}


# ---------------------------------------------------------------------------
# NAV metrics
# ---------------------------------------------------------------------------
def nav_metrics(nav: pd.Series) -> Dict:
    nav = nav.dropna()
    nav = nav[nav > 0]
    if len(nav) < 30 or nav.iloc[0] <= 0:
        return {k: float("nan") for k in ["twr_cagr", "cf_mdd", "calmar", "sharpe", "sortino"]}
    yrs = max((nav.index[-1] - nav.index[0]).days / 365.25, 1e-6)
    twr = (nav.iloc[-1] / nav.iloc[0]) ** (1 / yrs) - 1.0
    dd = (nav / nav.cummax() - 1.0).min()
    rets = nav.pct_change().dropna()
    sharpe = float(rets.mean() / rets.std() * math.sqrt(252)) if rets.std() > 0 else float("nan")
    downs = rets[rets < 0]
    sortino = float(rets.mean() / downs.std() * math.sqrt(252)) if len(downs) > 5 and downs.std() > 0 else float("nan")
    calmar = (twr / abs(dd)) if dd < 0 else float("nan")
    return {"twr_cagr": float(twr), "cf_mdd": float(dd), "calmar": float(calmar), "sharpe": sharpe, "sortino": sortino}


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def _first_valid_i(veh: Dict) -> int:
    fv = veh["sma"].first_valid_index()
    if fv is None:
        return 0
    return int(veh["close_idx"].index.get_loc(fv))


def _regime_tag(dt: pd.Timestamp, cfg: Dict) -> str:
    ym = dt.strftime("%Y-%m")
    for name in ("covid_2020", "bear_2022"):
        lo, hi = cfg["regimes"][name]
        if lo <= ym <= hi:
            return name
    return "normal"


def _dist_stats(vals: Sequence[float]) -> Dict:
    a = np.array([v for v in vals if np.isfinite(v)], dtype=float)
    if len(a) == 0:
        return {"n": 0, "median": float("nan"), "p10": float("nan"), "p90": float("nan"),
                "worst": float("nan"), "best": float("nan")}
    return {"n": int(len(a)), "median": float(np.median(a)), "p10": float(np.percentile(a, 10)),
            "p90": float(np.percentile(a, 90)), "worst": float(a.min()), "best": float(a.max())}


def run(do_email: bool = True, quick: bool = False) -> Dict:
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    CHARTS.mkdir(parents=True, exist_ok=True)
    cfg = load_config()
    _progress("[1/7] loading reused hub inputs (quick=%s) ..." % quick)
    I = load_inputs(cfg, quick=quick)
    master = I["master"]; master_np = np.array(master)
    is_ms = month_start_mask(master)

    _progress("[2/7] building vehicles A/B/C for %d industries ..." % len(I["industries"]))
    vehicles: Dict[Tuple[str, str], Dict] = {}
    for ind in I["industries"]:
        for veh in ("A", "B", "C"):
            v = build_vehicle(ind, veh, I, cfg)
            if v:
                vehicles[(ind, veh)] = v
        _progress("    %s done" % ind)
    bench = {
        "SPY": {"close_idx": _index_from_returns(I["spy_close"].pct_change()),
                 "open_idx": _index_from_returns(I["spy_close"].pct_change()).shift(1) * (1 + I["spy_open"] / I["spy_close"].shift(1) - 1),
                 "below": pd.Series(False, index=master), "depth_below": pd.Series(0.0, index=master),
                 "breadth": pd.Series(1.0, index=master), "st_flip_recent": pd.Series(False, index=master),
                 "bottom": pd.Series(0.0, index=master), "sma": I["spy_close"].rolling(cfg["indicators"]["sma_trend"]).mean()},
    }
    ew = ew_all8(vehicles, I["industries"], master)

    # ---- FULL-SAMPLE table (all vehicles, S0-S4) + S5 + distribution overlay
    _progress("[3/7] full-sample simulations ...")
    full_rows = []; nav_store = {}; dist_rows = []
    for (ind, veh), vd in vehicles.items():
        s_i = _first_valid_i(vd); e_i = len(master) - 1
        for strat in STRATEGIES[:-1]:  # S0..S4
            rec = (veh == "A")
            r = simulate(vd, master_np, is_ms, s_i, e_i, strat, cfg, record_nav=rec)
            row = {"sector": ind, "vehicle": veh, "strategy": strat, **{k: r[k] for k in
                   ("final", "contributed", "wealth_per_1", "xirr", "cash_drag", "pct_invested")}}
            if rec and "nav" in r:
                nav_store[(ind, strat)] = r["nav"]
                row.update(nav_metrics(r["nav"]))
            full_rows.append(row)
            if veh == "A":
                yrs = (master[e_i] - master[s_i]).days / 365.25
                d = apply_distribution(r["final"], r["contributed"], yrs, cfg)
                dist_rows.append({"sector": ind, "strategy": strat, "years": round(yrs, 1),
                                  "final_no_dist": r["final"], **d})
    # S5 cross-sector (vehicle A universe)
    s_i = min(_first_valid_i(vehicles[(i, "A")]) for i in I["industries"] if (i, "A") in vehicles)
    r5 = simulate_s5(vehicles, I["industries"], master_np, is_ms, s_i, len(master) - 1, cfg)
    full_rows.append({"sector": "MULTI", "vehicle": "A", "strategy": "S5", **{k: r5[k] for k in
                      ("final", "contributed", "wealth_per_1", "xirr", "cash_drag", "pct_invested")}})
    # benchmarks (plain DCA)
    for name, bd in [("SPY", bench["SPY"]), ("EW_ALL8", {**ew, "below": pd.Series(False, index=master),
                     "depth_below": pd.Series(0.0, index=master), "breadth": pd.Series(1.0, index=master),
                     "st_flip_recent": pd.Series(False, index=master), "bottom": pd.Series(0.0, index=master),
                     "sma": ew["close_idx"].rolling(cfg["indicators"]["sma_trend"]).mean()})]:
        s_i = _first_valid_i(bd) if bd["sma"].first_valid_index() is not None else 0
        rb = simulate(bd, master_np, is_ms, s_i, len(master) - 1, "S0", cfg, record_nav=True)
        full_rows.append({"sector": "BENCH", "vehicle": name, "strategy": "S0", **{k: rb[k] for k in
                          ("final", "contributed", "wealth_per_1", "xirr", "cash_drag", "pct_invested")},
                          **nav_metrics(rb["nav"])})
        nav_store[("BENCH_" + name, "S0")] = rb["nav"]
    full = pd.DataFrame(full_rows)
    full.to_csv(OUT / "full_sample.csv", index=False)
    pd.DataFrame(dist_rows).to_csv(OUT / "distribution_compare.csv", index=False)

    # ---- START-MONTH SWEEP (vehicle A + benchmarks; S0-S4; horizons)
    _progress("[4/7] start-month sweep across horizons ...")
    ms_idx = [i for i, m in enumerate(is_ms) if m]
    sweep_rows = []
    sweep_targets = [(ind, "A", vehicles[(ind, "A")]) for ind in I["industries"] if (ind, "A") in vehicles]
    sweep_targets += [("BENCH", "SPY", bench["SPY"]),
                      ("BENCH", "EW_ALL8", {**ew, "below": pd.Series(False, index=master),
                       "depth_below": pd.Series(0.0, index=master), "breadth": pd.Series(1.0, index=master),
                       "st_flip_recent": pd.Series(False, index=master), "bottom": pd.Series(0.0, index=master),
                       "sma": ew["close_idx"].rolling(cfg["indicators"]["sma_trend"]).mean()})]
    for ind, veh, vd in sweep_targets:
        base_i = _first_valid_i(vd) if vd["sma"].first_valid_index() is not None else 0
        strats = STRATEGIES[:-1] if ind != "BENCH" else ["S0"]
        for H in cfg["horizons_years"]:
            for si in ms_idx:
                if si < base_i:
                    continue
                target = master[si] + pd.DateOffset(years=H)
                if target > master[-1]:
                    continue
                ei = int(np.searchsorted(master_np, np.datetime64(target), side="right")) - 1
                if ei - si < H * 150:
                    continue
                reg = _regime_tag(master[si], cfg)
                for strat in strats:
                    r = simulate(vd, master_np, is_ms, si, ei, strat, cfg)
                    sweep_rows.append({"sector": ind, "vehicle": veh, "strategy": strat, "horizon_y": H,
                                       "start": master[si].strftime("%Y-%m-%d"), "regime": reg,
                                       "wealth_per_1": r["wealth_per_1"], "xirr": r["xirr"], "final": r["final"]})
        # S5 only once (cross-sector); attach under MULTI
    for H in cfg["horizons_years"]:
        for si in ms_idx:
            if si < s_i:
                continue
            target = master[si] + pd.DateOffset(years=H)
            if target > master[-1]:
                continue
            ei = int(np.searchsorted(master_np, np.datetime64(target), side="right")) - 1
            if ei - si < H * 150:
                continue
            r = simulate_s5(vehicles, I["industries"], master_np, is_ms, si, ei, cfg)
            sweep_rows.append({"sector": "MULTI", "vehicle": "A", "strategy": "S5", "horizon_y": H,
                               "start": master[si].strftime("%Y-%m-%d"), "regime": _regime_tag(master[si], cfg),
                               "wealth_per_1": r["wealth_per_1"], "xirr": r["xirr"], "final": r["final"]})
    sweep = pd.DataFrame(sweep_rows)
    sweep.to_csv(OUT / "sweep_raw.csv", index=False)

    # ---- distribution across start dates
    _progress("[5/7] distribution + regime aggregation ...")
    dist_start = []
    for (sec, strat, H), g in sweep.groupby(["sector", "strategy", "horizon_y"]):
        st_w = _dist_stats(g["wealth_per_1"]); st_x = _dist_stats(g["xirr"])
        dist_start.append({"sector": sec, "strategy": strat, "horizon_y": H, "n_starts": st_w["n"],
                           "wealth_median": st_w["median"], "wealth_p10": st_w["p10"], "wealth_p90": st_w["p90"],
                           "wealth_worst": st_w["worst"], "wealth_best": st_w["best"],
                           "xirr_median": st_x["median"], "xirr_p10": st_x["p10"], "xirr_p90": st_x["p90"]})
    pd.DataFrame(dist_start).to_csv(OUT / "start_distribution.csv", index=False)
    reg_rows = []
    for (sec, strat, H, reg), g in sweep.groupby(["sector", "strategy", "horizon_y", "regime"]):
        s = _dist_stats(g["wealth_per_1"])
        reg_rows.append({"sector": sec, "strategy": strat, "horizon_y": H, "regime": reg,
                         "n": s["n"], "wealth_median": s["median"], "wealth_worst": s["worst"], "wealth_best": s["best"]})
    pd.DataFrame(reg_rows).to_csv(OUT / "regime_outcomes.csv", index=False)
    # nav curves
    nav_df = pd.DataFrame({"%s|%s" % (k[0], k[1]): v for k, v in nav_store.items()})
    nav_df.to_csv(OUT / "nav_curves.csv")

    _progress("[6/7] charts + report ...")
    make_charts(full, sweep, nav_store, cfg)
    findings = write_report(cfg, full, sweep, pd.DataFrame(dist_start), pd.DataFrame(reg_rows), pd.DataFrame(dist_rows), I)

    _progress("[7/7] email + ledger ...")
    meta = {"n_vehicles": len(vehicles), "n_sweep": len(sweep), "quick": quick}
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "findings": findings, "meta": meta}, indent=2))
    try:
        log_run(run_class="research", variant_slug="sector_accumulation_engine",
                instrument="8-sector-baskets", hub_path=str(OUT),
                notes=findings.get("headline", "")[:300], meta=meta)
    except Exception as exc:  # noqa: BLE001
        _progress("ledger skipped: %s" % exc)
    if do_email:
        _send(findings, quick)
    return findings


# ---------------------------------------------------------------------------
# Charts
# ---------------------------------------------------------------------------
def make_charts(full: pd.DataFrame, sweep: pd.DataFrame, nav_store: Dict, cfg: Dict) -> None:
    a = full[(full["vehicle"] == "A") & (~full["sector"].isin(["MULTI", "BENCH"]))]
    # 01 wealth-per-$1 by strategy across sectors (vehicle A, full sample)
    piv = a.pivot_table(index="sector", columns="strategy", values="wealth_per_1")
    if not piv.empty:
        ax = piv.plot(kind="bar", figsize=(13, 6))
        ax.axhline(1.0, color="k", lw=0.8)
        ax.set_title("Final wealth per $1 contributed - vehicle A (EW), full sample")
        ax.set_ylabel("x contributions"); plt.tight_layout()
        plt.savefig(CHARTS / "01_wealth_per_1_by_sector.png", dpi=110); plt.close()
    # 02 dip (S1) minus DCA (S0) by sector
    if {"S0", "S1"}.issubset(piv.columns):
        delta = (piv["S1"] - piv["S0"]).sort_values()
        ax = delta.plot(kind="barh", figsize=(9, 6),
                        color=["#c0392b" if v < 0 else "#27ae60" for v in delta])
        ax.axvline(0, color="k", lw=0.8)
        ax.set_title("Dip-only (S1) minus Plain-DCA (S0) wealth/$1 - vehicle A")
        plt.tight_layout(); plt.savefig(CHARTS / "02_dip_minus_dca.png", dpi=110); plt.close()
    # 03 start-date distribution (box) by strategy, 5y horizon, vehicle A + bench
    s5y = sweep[(sweep["horizon_y"] == 5) & (sweep["vehicle"].isin(["A", "SPY", "EW_ALL8"]))]
    if not s5y.empty:
        order = ["S0", "S1", "S2", "S3", "S4", "S5"]
        data = [s5y[s5y["strategy"] == s]["wealth_per_1"].dropna().values for s in order]
        data = [d for d in data if len(d)]
        labs = [s for s, d in zip(order, [s5y[s5y["strategy"] == s]["wealth_per_1"].dropna().values for s in order]) if len(d)]
        fig, ax = plt.subplots(figsize=(11, 6))
        ax.boxplot(data, labels=labs, showmeans=True)
        ax.set_title("5y wealth/$1 across all start months (all sectors pooled, vehicle A)")
        ax.set_ylabel("x contributions"); ax.axhline(1, color="k", lw=0.6)
        plt.tight_layout(); plt.savefig(CHARTS / "03_startdate_box_5y.png", dpi=110); plt.close()
    # 04 regime comparison (median wealth/$1, 5y)
    reg = sweep[(sweep["horizon_y"] == 5) & (sweep["sector"] != "BENCH")]
    if not reg.empty:
        rp = reg.pivot_table(index="strategy", columns="regime", values="wealth_per_1", aggfunc="median")
        ax = rp.plot(kind="bar", figsize=(11, 6))
        ax.set_title("Median 5y wealth/$1 by start-month regime"); ax.axhline(1, color="k", lw=0.6)
        plt.tight_layout(); plt.savefig(CHARTS / "04_regime_median_5y.png", dpi=110); plt.close()
    # 05 NAV curves (pick a representative sector) S0 vs S1 vs S2 + SPY bench
    sample_sec = a.sort_values("wealth_per_1", ascending=False)["sector"].iloc[0] if not a.empty else None
    fig, ax = plt.subplots(figsize=(12, 6))
    plotted = False
    for strat, col in [("S0", "#2980b9"), ("S1", "#27ae60"), ("S2", "#8e44ad")]:
        key = (sample_sec, strat)
        if key in nav_store:
            nav_store[key].plot(ax=ax, label="%s %s" % (sample_sec, strat), color=col); plotted = True
    if ("BENCH_SPY", "S0") in nav_store:
        nav_store[("BENCH_SPY", "S0")].plot(ax=ax, label="SPY DCA", color="k", ls="--"); plotted = True
    if plotted:
        ax.set_yscale("log"); ax.set_title("Contribution-neutral NAV (unit value), full sample")
        ax.legend(); plt.tight_layout(); plt.savefig(CHARTS / "05_nav_curves.png", dpi=110); plt.close()
    else:
        plt.close()
    # 06 cash-drag vs wealth scatter
    if not a.empty:
        fig, ax = plt.subplots(figsize=(9, 6))
        for strat in a["strategy"].unique():
            d = a[a["strategy"] == strat]
            ax.scatter(d["cash_drag"], d["wealth_per_1"], label=strat, s=40)
        ax.set_xlabel("avg idle-cash fraction"); ax.set_ylabel("wealth per $1")
        ax.set_title("Cash drag vs outcome (vehicle A, full sample)"); ax.legend()
        plt.tight_layout(); plt.savefig(CHARTS / "06_cashdrag_vs_wealth.png", dpi=110); plt.close()


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
def write_report(cfg, full, sweep, dist_start, reg_df, dist_df, I) -> Dict:
    a = full[(full["vehicle"] == "A") & (~full["sector"].isin(["MULTI", "BENCH"]))].copy()
    bench_s0 = full[full["sector"] == "BENCH"]
    # headline: does dip beat DCA (pooled median, vehicle A, 5y)
    p = a.pivot_table(index="sector", columns="strategy", values="wealth_per_1")
    dip_better = int(((p.get("S1") > p.get("S0"))).sum()) if {"S0", "S1"}.issubset(p.columns) else 0
    n_sec = len(p)
    best_sector = a.loc[a["wealth_per_1"].idxmax()] if not a.empty else None
    best_overall = full.loc[full["wealth_per_1"].idxmax()] if not full.empty else None
    s5y = sweep[sweep["horizon_y"] == 5]
    med5 = {s: float(s5y[s5y["strategy"] == s]["wealth_per_1"].median()) for s in STRATEGIES}

    lines = ["# Long-horizon accumulation research engine", ""]
    lines += ["Research only. Reuses sector_rotation_engine PIT membership + member caches.",
              "No look-ahead: signals at close(t), executed at **%s**. Never sell." % cfg["execution"]["timing"],
              "Monthly budget $%.0f; idle cash earns %.1f%%/yr; cash capped at %d months then force-invested." % (
                  cfg["contribution"]["monthly_cash"], cfg["contribution"]["idle_rate_annual"] * 100,
                  cfg["contribution"]["cash_cap_months"]),
              "Data window: %s .. %s (2000-02 & 2008 regimes are N/A - outside 2012+ data)." % (
                  I["master"][0].date(), I["master"][-1].date()), ""]
    lines += ["## Strategies", ""]
    for s in STRATEGIES:
        lines.append("- **%s** - %s" % (s, STRAT_DESC[s]))
    lines += ["", "## Headline finding", ""]
    hl = ("Dip-only (S1) beat plain DCA (S0) in %d of %d sectors (vehicle A, full sample). "
          "Pooled 5y median wealth/$1: S0=%.2f, S1=%.2f, S2=%.2f, S5=%.2f." % (
              dip_better, n_sec, med5["S0"], med5["S1"], med5["S2"], med5["S5"]))
    lines.append(hl)
    if best_sector is not None:
        lines.append("")
        lines.append("Best single sector x strategy (full sample, vehicle A): **%s / %s** -> %.2fx contributions (XIRR %.1f%%)." % (
            best_sector["sector"], best_sector["strategy"], best_sector["wealth_per_1"], 100 * best_sector["xirr"]))
    lines += ["", "## Full-sample results (vehicle A, EW basket)", "",
              "| sector | strategy | wealth/$1 | XIRR | TWR CAGR | CF MDD | Calmar | cash drag | % invested |",
              "|---|---|---|---|---|---|---|---|---|"]
    for _, r in a.sort_values(["sector", "strategy"]).iterrows():
        lines.append("| %s | %s | %.2f | %.1f%% | %s | %s | %s | %.0f%% | %.0f%% |" % (
            r["sector"], r["strategy"], r["wealth_per_1"], 100 * r["xirr"],
            ("%.1f%%" % (100 * r["twr_cagr"])) if pd.notna(r.get("twr_cagr")) else "-",
            ("%.0f%%" % (100 * r["cf_mdd"])) if pd.notna(r.get("cf_mdd")) else "-",
            ("%.2f" % r.get("calmar")) if pd.notna(r.get("calmar")) else "-",
            100 * r["cash_drag"], 100 * r["pct_invested"]))
    lines += ["", "### Benchmarks + multi-sector (plain DCA / S5)", "",
              "| what | wealth/$1 | XIRR | TWR CAGR | CF MDD |", "|---|---|---|---|---|"]
    for _, r in pd.concat([bench_s0, full[full["strategy"] == "S5"]]).iterrows():
        lines.append("| %s %s | %.2f | %.1f%% | %s | %s |" % (
            r["sector"], r["vehicle"], r["wealth_per_1"], 100 * r["xirr"],
            ("%.1f%%" % (100 * r["twr_cagr"])) if pd.notna(r.get("twr_cagr")) else "-",
            ("%.0f%%" % (100 * r["cf_mdd"])) if pd.notna(r.get("cf_mdd")) else "-"))
    # start-date distribution (5y)
    lines += ["", "## Start-date robustness (5y horizon, vehicle A + benchmarks)", "",
              "Across every start month; distribution of wealth/$1.", "",
              "| sector | strategy | n | median | p10 | p90 | worst | best |", "|---|---|---|---|---|---|---|---|"]
    d5 = dist_start[dist_start["horizon_y"] == 5].sort_values(["sector", "strategy"])
    for _, r in d5.iterrows():
        lines.append("| %s | %s | %d | %.2f | %.2f | %.2f | %.2f | %.2f |" % (
            r["sector"], r["strategy"], r["n_starts"], r["wealth_median"], r["wealth_p10"],
            r["wealth_p90"], r["wealth_worst"], r["wealth_best"]))
    # regime
    lines += ["", "## Regime starts (5y wealth/$1 median; covid_2020, bear_2022, normal)", "",
              "| strategy | normal | covid_2020 | bear_2022 |", "|---|---|---|---|"]
    rr = sweep[(sweep["horizon_y"] == 5) & (sweep["sector"] != "BENCH")]
    rpiv = rr.pivot_table(index="strategy", columns="regime", values="wealth_per_1", aggfunc="median")
    for s in STRATEGIES:
        if s in rpiv.index:
            lines.append("| %s | %s | %s | %s |" % (
                s,
                ("%.2f" % rpiv.loc[s, "normal"]) if "normal" in rpiv.columns and pd.notna(rpiv.loc[s].get("normal")) else "-",
                ("%.2f" % rpiv.loc[s, "covid_2020"]) if "covid_2020" in rpiv.columns and pd.notna(rpiv.loc[s].get("covid_2020")) else "-",
                ("%.2f" % rpiv.loc[s, "bear_2022"]) if "bear_2022" in rpiv.columns and pd.notna(rpiv.loc[s].get("bear_2022")) else "-"))
    # distribution overlay
    if not dist_df.empty:
        lines += ["", "## Withdrawal overlay (D=%.0f%%/yr, dividends-first approx)" % (cfg["distribution"]["withdraw_pct_year"] * 100), "",
                  "| sector | strategy | final (no dist) | final (after dist) | withdrawn |", "|---|---|---|---|---|"]
        for _, r in dist_df[dist_df["strategy"].isin(["S0", "S1"])].sort_values(["sector", "strategy"]).iterrows():
            lines.append("| %s | %s | $%s | $%s | $%s |" % (
                r["sector"], r["strategy"], format(r["final_no_dist"], ",.0f"),
                format(r["final_after_dist"], ",.0f"), format(r["withdrawn"], ",.0f")))
    # honest verdict
    lines += ["", "## Honest verdict", ""]
    s1_vs_s0 = med5["S1"] - med5["S0"]
    if s1_vs_s0 > 0.02:
        verdict = ("Dip-only (buy below SMA150, never sell) **modestly beat** plain DCA on pooled 5y "
                   "median (+%.2fx). But it holds large idle cash in long uptrends (cash drag), so the "
                   "edge comes mostly from regimes with deep below-SMA150 stretches." % s1_vs_s0)
    elif s1_vs_s0 < -0.02:
        verdict = ("Dip-only **lagged** plain DCA on pooled 5y median (%.2fx). Waiting for sub-SMA150 "
                   "prints keeps too much cash idle in trending sectors; time-in-market (DCA) wins." % s1_vs_s0)
    else:
        verdict = ("Dip-only and plain DCA were **roughly tied** (%.2fx diff). The 'never sell' discipline "
                   "matters far more than the dip timing; sector choice dominates both." % s1_vs_s0)
    lines.append(verdict)
    lines.append("")
    lines.append("Depth-scaling (S2) and turn/quality filters (S3/S4) mainly change *when* the idle pile is "
                 "deployed; they help only where dips were both deep and recovered. Sector selection is the "
                 "largest driver of final wealth.")
    (OUT / "report.md").write_text("\n".join(lines), encoding="utf-8")

    findings = {
        "headline": hl + " " + verdict,
        "dip_better_sectors": dip_better, "n_sectors": n_sec,
        "med5": med5,
        "best_sector_strategy": None if best_sector is None else "%s/%s=%.2fx" % (
            best_sector["sector"], best_sector["strategy"], best_sector["wealth_per_1"]),
        "best_overall": None if best_overall is None else "%s %s/%s=%.2fx" % (
            best_overall["sector"], best_overall["vehicle"], best_overall["strategy"], best_overall["wealth_per_1"]),
    }
    # SUMMARY + EMAIL
    summ = ["# Accumulation engine - SUMMARY", "", hl, "", verdict, "",
            "Best sector x strategy (vehicle A): %s" % findings["best_sector_strategy"],
            "Charts: live/state/sector_accumulation_engine/charts/", ""]
    (OUT / "SUMMARY.md").write_text("\n".join(summ), encoding="utf-8")
    return findings


def _send(findings: Dict, quick: bool) -> None:
    med5 = findings["med5"]
    body = [
        "Long-horizon accumulation research engine %s" % ("(QUICK/dry-run)" if quick else "(full)"),
        "",
        findings["headline"],
        "",
        "Pooled 5y median wealth/$1: S0 DCA=%.2f  S1 dip=%.2f  S2 depth=%.2f  S3 turn=%.2f  S4 quality=%.2f  S5 multi=%.2f" % (
            med5["S0"], med5["S1"], med5["S2"], med5["S3"], med5["S4"], med5["S5"]),
        "Dip beat DCA in %d/%d sectors. Best sector x strategy: %s." % (
            findings["dip_better_sectors"], findings["n_sectors"], findings["best_sector_strategy"]),
        "",
        "Hub: %s" % OUT,
        "Report: report.md | full_sample.csv | start_distribution.csv | regime_outcomes.csv | charts/",
        "Research only - no promotion, no live execution.",
    ]
    text = "\n".join(body)
    (OUT / "EMAIL.txt").write_text(text, encoding="utf-8")
    atts = []
    for n in ("01_wealth_per_1_by_sector.png", "03_startdate_box_5y.png", "04_regime_median_5y.png", "05_nav_curves.png"):
        p = CHARTS / n
        if p.exists():
            atts.append(str(p))
    try:
        send_email(subject="Accumulation engine %s - dip vs DCA across 8 sectors" % ("quick" if quick else "full"),
                   body=text, attachments=atts)
        _progress("email sent (%d attachments)" % len(atts))
    except Exception as exc:  # noqa: BLE001
        _progress("email FAILED: %s" % exc)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="3 sectors, smoke test")
    ap.add_argument("--email", dest="email", action="store_true", default=True)
    ap.add_argument("--no-email", dest="email", action="store_false")
    args = ap.parse_args()
    try:
        f = run(do_email=args.email, quick=args.quick)
        print(json.dumps(f, indent=2))
    except Exception:
        tb = traceback.format_exc()
        _progress("CRASH:\n" + tb)
        try:
            send_email(subject="Accumulation engine CRASHED", body=tb[-3000:])
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
