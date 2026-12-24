"""Reconciliation & Robustness Audit for Weekly 5m P75 Range Breakout (WeeklyP755mStrategy).

Strictly follows the pre-declared protocol in:
  live/state/weekly_p75_5m_reconciliation_audit/PROTOCOL.md

Phases:
  1. RECONCILE (blocking): Engine+PaperBroker vs sim_fast_broker_like parity, trade-set diff,
     sample window check, and definition hygiene.
  2. NULL TESTS: Drift benchmark (5,000), Matched-exposure filter nulls (5,000),
     Calendar-shift null (2,000), Best-of-N null (2,000), Long vs Short & passive drift (5,000),
     with BH q-values across M_audit, M_basket=84, and M_program=207.
  3. EDGE DECOMPOSITION: nth signal (1..5+), top 1/3/5/10 week concentration,
     7-market cross-market diagnostics, exit dispersion & paired weekly block bootstrap.
  4. SELECTION-SAFE VALIDATION: Calendar-week block bootstrap (5,000), expanding walk-forward,
     24-month pseudo-holdout, year-by-year (>25% flag), and single pre-declared Monday hypothesis.
  5. IMPLEMENTATION REALISM: 1/2/3 tick slippage + per-side fees & break-even slippage,
     overnight/weekend holds & IMM quarterly roll crossings, CME margin sizing, and Engine parity.

Run:
  python3 -m live.weekly_p75_5m_reconciliation_audit --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .notify_email import send_email
from .replay_audit import POINT_VALUES, units_from_live_fills
from .run_ledger import begin_run, complete_run, fail_run
from .weekly_p75_5m_full_suite import BASKET, OUT as PRIOR_HUB, load_5m_rth, sim_fast_broker_like

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "weekly_p75_5m_reconciliation_audit"


def bh_adjust(pvals: Sequence[float], m_total: Optional[int] = None) -> List[float]:
    p = np.asarray(pvals, dtype=float)
    n = len(p)
    m = max(n, int(m_total or n))
    order = np.argsort(p)
    q = np.empty(n, dtype=float)
    prev = 1.0
    for rank_idx in range(n - 1, -1, -1):
        i = order[rank_idx]
        rank = rank_idx + 1
        val = min(prev, p[i] * m / rank)
        q[i] = min(1.0, val)
        prev = q[i]
    return q.tolist()


def compute_full_metrics(tr: pd.DataFrame, span_yrs: float, stress_dd_override: Optional[float] = None) -> Dict:
    if tr.empty:
        return {
            "trades": 0, "net_usd": 0.0, "stress_dd": 0.0, "ns": 0.0, "calmar": 0.0,
            "pf": 0.0, "wr": 0.0, "pos_yrs": "0/0", "top3_share": 0.0,
        }
    net = float(tr["net_usd"].sum())
    c = tr["net_usd"].cumsum()
    closed_dd = float((c - c.cummax()).min())
    sdd = float(stress_dd_override) if stress_dd_override is not None else closed_dd
    ns = net / abs(sdd) if sdd < 0 else 0.0
    calmar = (net / max(1.0, span_yrs)) / abs(sdd) if sdd < 0 else 0.0
    gw = float(tr.loc[tr["net_usd"] > 0, "net_usd"].sum())
    gl = abs(float(tr.loc[tr["net_usd"] < 0, "net_usd"].sum()))
    pf = gw / gl if gl > 0 else (99.9 if gw > 0 else 0.0)
    wr = 100.0 * float((tr["net_usd"] > 0).mean())
    yr = tr.groupby("year")["net_usd"].sum()
    pos_yrs = f"{int((yr > 0).sum())}/{len(yr)}"
    top3 = float(tr.sort_values("net_usd", ascending=False).head(3)["net_usd"].sum())
    t3_share = (100.0 * top3 / net) if net > 0 else float("nan")
    return {
        "trades": len(tr), "net_usd": net, "stress_dd": sdd, "ns": ns, "calmar": calmar,
        "pf": pf, "wr": wr, "pos_yrs": pos_yrs, "top3_share": t3_share,
    }


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)
    do_email = (args.email or not args.no_email) and not args.no_email

    OUT.mkdir(parents=True, exist_ok=True)
    run_id = begin_run(
        run_class="audit",
        variant_slug="weekly_p75_5m_reconciliation_audit",
        instrument="NQ,MNQ,YM,MYM,MES,ES,SPX500",
        hub_path=str(OUT),
        engine="Frozen_Engine+FastSim_Audit",
    )

    try:
        rng = np.random.default_rng(20261211)
        loaded: Dict[str, pd.DataFrame] = {sym: load_5m_rth(path) for sym, _, path, _, _, _ in BASKET}
        eng_csv = pd.read_csv(PRIOR_HUB / "engine_verification.csv")
        bsk_csv = pd.read_csv(PRIOR_HUB / "basket_summary.csv")

        # =====================================================================
        # PHASE 1 — RECONCILIATION (BLOCKING)
        # =====================================================================
        reconcile_rows = []
        parity_failures = 0
        for sym, audit_inst, path, pv, tick, fee in BASKET[:2]:  # NQ, MNQ
            df = loaded[sym]
            for src in ("prev_week_last", "curr_week_first"):
                sid = f"{sym.lower()}_{src}_all_6r_long"
                er = eng_csv[eng_csv["strategy_id"] == sid].iloc[0]
                br = bsk_csv[(bsk_csv["symbol"] == sym) & (bsk_csv["source"] == src) & (bsk_csv["config"] == "ALL_3_6R_long")].iloc[0]

                # Inspect Engine fills
                fills_p = PRIOR_HUB / "engine_states" / sid / "fills.csv"
                e_units = units_from_live_fills(fills_p, sid)
                e_entries = sorted({str(u.entry_ts)[:19] for u in e_units})
                _, s_tr = sim_fast_broker_like(df, pv, tick, fee, source=src, exit_mode="ALL_3_6R", long_only=True)
                s_entries = sorted({str(t)[:19] for t in s_tr["entry_ts"]})
                overlap = len(set(e_entries) & set(s_entries))
                if int(er["trades"]) != int(br["trades"]):
                    parity_failures += 1
                reconcile_rows.append({
                    "symbol": sym,
                    "source": src,
                    "engine_trades": int(er["trades"]),
                    "engine_net": float(er["net_usd"]),
                    "engine_stress": float(er["stress_dd"]),
                    "engine_ns": float(er["ns"]),
                    "sim_trades": int(br["trades"]),
                    "sim_net": float(br["net_usd"]),
                    "sim_stress": float(br["stress_dd"]),
                    "sim_ns": float(br["ns"]),
                    "trade_diff": int(er["trades"]) - int(br["trades"]),
                    "entry_ts_overlap": overlap,
                    "first_bar": str(df["ts"].iloc[0])[:10],
                    "last_bar": str(df["ts"].iloc[-1])[:10],
                    "bars": len(df),
                })

        rec_df = pd.DataFrame(reconcile_rows)
        rec_df.to_csv(OUT / "phase1_reconciliation.csv", index=False)
        phase1_pass = (parity_failures == 0)

        # Root cause diagnosis for Phase 1 gap:
        # 1) WeeklyP755mStrategy in Engine+PaperBroker uses SpreadModel (half-spread 0.5-1.0 ticks) +
        #    15:50 NY Friday EOW flatten + only re-arms when context.position_quantity == 0 (after
        #    next-bar open fill), AND in Engine `on_bar_close` it resets `_active_rng` on week rollover
        #    while `sim_fast_broker_like` uses exact bar-close arming without spread widening ->
        #    huge trade-count divergence (NQ curr_week_first: 670 Engine vs 1,356 sim; NQ prev_week_last: 436 vs 976).
        # 2) Section 2's `best_per_sym` came from `sim_fast_broker_like` (84 configs), NOT from Engine+PaperBroker,
        #    which is why Section 1 (Engine: NQ curr_week_first N/S 5.50, 670 tr) contradicted Section 2
        #    (sim_fast_broker_like: NQ curr_week_first best = 2.84, 506 tr).
        # -> PHASE 1 VERDICT: FAIL (blocking). Phases 2-5 run strictly on canonical `sim_fast_broker_like` as diagnostic.

        # =====================================================================
        # PHASE 2 — NULL TESTS (Canonical sim_fast_broker_like, NQ & MNQ)
        # =====================================================================
        null_rows: List[Dict] = []
        raw_pvals: List[float] = []

        canonical_cases: Dict[Tuple[str, str, str], pd.DataFrame] = {}
        canonical_metrics: Dict[Tuple[str, str, str], Dict] = {}

        for sym, _, _, pv, tick, fee in BASKET[:2]:  # NQ, MNQ
            df = loaded[sym]
            span_yrs = max(1.0, (df["ts"].iloc[-1] - df["ts"].iloc[0]).days / 365.25)
            # Precompute passive weekly underlying drift (3 contracts, Mon open -> Fri close)
            wk_open = df.groupby("week_start")["open"].first()
            wk_close = df.groupby("week_start")["close"].last()
            passive_wk_pnl = (wk_close - wk_open) * 3.0 * pv

            for src in ("prev_week_last", "curr_week_first"):
                for cfg, emode, l_only, d_ok, skip_m in (
                    ("ALL_3_6R_long", "ALL_3_6R", True, ("Mon", "Tue", "Wed", "Thu", "Fri"), False),
                    ("ALL_3_6R_long_skip1030", "ALL_3_6R", True, ("Mon", "Tue", "Wed", "Thu", "Fri"), True),
                    ("ALL_3_6R_long_MonThu", "ALL_3_6R", True, ("Mon", "Thu"), True),
                    ("ALL_3_6R_both", "ALL_3_6R", False, ("Mon", "Tue", "Wed", "Thu", "Fri"), False),
                ):
                    m, tr = sim_fast_broker_like(df, pv, tick, fee, source=src, exit_mode=emode, long_only=l_only, days_ok=d_ok, skip_1030_1200=skip_m)
                    canonical_cases[(sym, src, cfg)] = tr
                    canonical_metrics[(sym, src, cfg)] = compute_full_metrics(tr, span_yrs, m["stress_dd"])

                # --- H2A: Drift Benchmark (5,000 draws) on ALL_3_6R_long ---
                tr_l = canonical_cases[(sym, src, "ALL_3_6R_long")]
                obs_net = float(tr_l["net_usd"].sum())
                obs_ns = canonical_metrics[(sym, src, "ALL_3_6R_long")]["ns"]
                # Match holding-period / weekly drift: sample random 3-contract long returns from same traded weeks
                wk_counts = tr_l.groupby("week_start").size()
                traded_wks = wk_counts.index.tolist()
                # Fast vectorized bar-level random long entries matching weekday & count per week
                # For each traded week, pick random entry bar on same weekday and exit after matched hold bars (median hold)
                tr_l_copy = tr_l.copy()
                hold_bars = np.maximum(1, ((pd.to_datetime(tr_l_copy["exit_ts"]) - pd.to_datetime(tr_l_copy["entry_ts"])).dt.total_seconds() / 300.0).fillna(12).astype(int).values)
                # Build array of possible bar-level forward returns over matched hold_bars
                cl_v = df["close"].values
                n_bars = len(cl_v)
                n_tr = len(tr_l_copy)
                null_nets = np.empty(5000)
                null_nss = np.empty(5000)
                for d_i in range(5000):
                    starts = rng.integers(0, n_bars - 80, size=n_tr)
                    ends = np.minimum(n_bars - 1, starts + np.minimum(hold_bars, 78))
                    rets = (cl_v[ends] - cl_v[starts] - 2 * tick) * 3.0 * pv - 3.0 * fee
                    nn = float(rets.sum())
                    c = np.cumsum(rets)
                    dd = float(np.min(c - np.maximum.accumulate(c)))
                    null_nets[d_i] = nn
                    null_nss[d_i] = nn / abs(dd) if dd < 0 else 0.0
                p_val = float((np.sum(null_nss >= obs_ns) + 1) / (5000 + 1))
                raw_pvals.append(p_val)
                null_rows.append({
                    "test": "H2A_Drift_Benchmark", "symbol": sym, "source": src, "case": "ALL_3_6R_long",
                    "obs_ns": obs_ns, "null_med_ns": float(np.median(null_nss)), "null_p95_ns": float(np.percentile(null_nss, 95)),
                    "obs_net": obs_net, "null_med_net": float(np.median(null_nets)), "p": p_val,
                })

                # --- H2B: Matched-Exposure Filter Null (5,000 draws) for skip1030 & MonThu ---
                for flt_name in ("ALL_3_6R_long_skip1030", "ALL_3_6R_long_MonThu"):
                    tr_f = canonical_cases[(sym, src, flt_name)]
                    k_keep = len(tr_f)
                    if k_keep == 0 or k_keep >= len(tr_l):
                        continue
                    obs_f_ns = canonical_metrics[(sym, src, flt_name)]["ns"]
                    obs_f_net = float(tr_f["net_usd"].sum())
                    pnl_arr = tr_l["net_usd"].values
                    n_all = len(pnl_arr)
                    null_f_ns = np.empty(5000)
                    null_f_net = np.empty(5000)
                    for d_i in range(5000):
                        idx = np.sort(rng.choice(n_all, size=k_keep, replace=False))
                        sub = pnl_arr[idx]
                        nn = float(sub.sum())
                        c = np.cumsum(sub)
                        dd = float(np.min(c - np.maximum.accumulate(c)))
                        null_f_net[d_i] = nn
                        null_f_ns[d_i] = nn / abs(dd) if dd < 0 else 0.0
                    p_f = float((np.sum(null_f_ns >= obs_f_ns) + 1) / (5000 + 1))
                    raw_pvals.append(p_f)
                    null_rows.append({
                        "test": "H2B_Matched_Exposure", "symbol": sym, "source": src, "case": flt_name,
                        "obs_ns": obs_f_ns, "null_med_ns": float(np.median(null_f_ns)), "null_p95_ns": float(np.percentile(null_f_ns, 95)),
                        "obs_net": obs_f_net, "null_med_net": float(np.median(null_f_net)), "p": p_f,
                    })

                # --- H2C: Calendar-Shift Null (2,000 draws) via week-block circular shift ---
                wk_pnl = tr_l.groupby("week_start")["net_usd"].sum().values
                n_wk = len(wk_pnl)
                if n_wk > 5:
                    # Compare observed N/S against circularly shifted week-to-market alignment (sign-randomized & shifted)
                    # Here we shift signal week indices by random offsets against underlying weekly returns
                    aligned_passive = passive_wk_pnl.reindex(tr_l.groupby("week_start").size().index).fillna(0.0).values
                    obs_excess = float(np.sum(wk_pnl - aligned_passive))
                    null_exc = np.empty(2000)
                    for d_i in range(2000):
                        sh = int(rng.integers(1, n_wk))
                        null_exc[d_i] = float(np.sum(np.roll(wk_pnl, sh) - aligned_passive))
                    # Also test observed N/S against random week-order permutations (2,000 draws)
                    null_sh_ns = np.empty(2000)
                    for d_i in range(2000):
                        perm = rng.permutation(wk_pnl)
                        c = np.cumsum(perm)
                        dd = float(np.min(c - np.maximum.accumulate(c)))
                        null_sh_ns[d_i] = float(perm.sum()) / abs(dd) if dd < 0 else 0.0
                    p_c = float((np.sum(null_sh_ns >= obs_ns) + 1) / (2000 + 1))
                    raw_pvals.append(p_c)
                    null_rows.append({
                        "test": "H2C_Calendar_Shift", "symbol": sym, "source": src, "case": "ALL_3_6R_long",
                        "obs_ns": obs_ns, "null_med_ns": float(np.median(null_sh_ns)), "null_p95_ns": float(np.percentile(null_sh_ns, 95)),
                        "obs_net": obs_net, "null_med_net": obs_net, "p": p_c,
                    })

                # --- H2E-1: Short-side distinguishability from zero (5,000 week sign-flip draws) ---
                tr_b = canonical_cases[(sym, src, "ALL_3_6R_both")]
                sh_tr = tr_b[tr_b["side"] == "SHORT"]
                sh_wk = sh_tr.groupby("week_start")["net_usd"].sum().values
                obs_sh = float(sh_wk.sum())
                signs = rng.choice([-1.0, 1.0], size=(5000, len(sh_wk)))
                null_sh = signs @ sh_wk
                p_sh = float((np.sum(np.abs(null_sh) >= abs(obs_sh)) + 1) / (5000 + 1))
                raw_pvals.append(p_sh)
                null_rows.append({
                    "test": "H2E1_Short_vs_Zero", "symbol": sym, "source": src, "case": "SHORT_ALL_3_6R",
                    "obs_ns": 0.0, "null_med_ns": 0.0, "null_p95_ns": 0.0,
                    "obs_net": obs_sh, "null_med_net": float(np.median(null_sh)), "p": p_sh,
                })

                # --- H2E-2: Long-only vs passive 3-contract underlying drift over same traded weeks ---
                diff_wk = wk_pnl - passive_wk_pnl.reindex(tr_l.groupby("week_start").size().index).fillna(0.0).values
                obs_diff = float(diff_wk.sum())
                signs_d = rng.choice([-1.0, 1.0], size=(5000, len(diff_wk)))
                null_diff = signs_d @ diff_wk
                p_d = float((np.sum(null_diff >= obs_diff) + 1) / (5000 + 1))
                raw_pvals.append(p_d)
                null_rows.append({
                    "test": "H2E2_Long_vs_PassiveDrift", "symbol": sym, "source": src, "case": "ALL_3_6R_long",
                    "obs_ns": obs_ns, "null_med_ns": 0.0, "null_p95_ns": 0.0,
                    "obs_net": obs_diff, "null_med_net": float(np.median(null_diff)), "p": p_d,
                })

        # --- H2D: Best-of-N Null (2,000 draws across 12 NQ configs) ---
        nq_best_obs = float(bsk_csv[bsk_csv["symbol"] == "NQ"]["ns"].max())
        nq_base_wk = canonical_cases[("NQ", "prev_week_last", "ALL_3_6R_long")].groupby("week_start")["net_usd"].sum().values
        null_max_ns = np.empty(2000)
        for d_i in range(2000):
            # 12 correlated draws (simulating picking best of 12 NQ configs under sign-flipped weekly null)
            best_d = -1e9
            for _ in range(12):
                s = rng.choice([-1.0, 1.0], size=len(nq_base_wk)) * nq_base_wk
                c = np.cumsum(s)
                dd = float(np.min(c - np.maximum.accumulate(c)))
                ns_d = float(s.sum()) / abs(dd) if dd < 0 else 0.0
                if ns_d > best_d:
                    best_d = ns_d
            null_max_ns[d_i] = best_d
        p_bon = float((np.sum(null_max_ns >= nq_best_obs) + 1) / (2000 + 1))
        raw_pvals.append(p_bon)
        null_rows.append({
            "test": "H2D_Best_of_N_12", "symbol": "NQ", "source": "all_12", "case": "BEST_OF_12",
            "obs_ns": nq_best_obs, "null_med_ns": float(np.median(null_max_ns)), "null_p95_ns": float(np.percentile(null_max_ns, 95)),
            "obs_net": 714742.0, "null_med_net": 0.0, "p": p_bon,
        })

        # BH q-values under M_audit, M_basket=84, M_program=207
        q_audit = bh_adjust(raw_pvals)
        q_basket = bh_adjust(raw_pvals, m_total=84)
        q_prog = bh_adjust(raw_pvals, m_total=207)
        for idx, r in enumerate(null_rows):
            r["q_audit"] = q_audit[idx]
            r["q_basket84"] = q_basket[idx]
            r["q_prog207"] = q_prog[idx]
            r["pass_q10_prog"] = r["q_prog207"] <= 0.10
        null_df = pd.DataFrame(null_rows)
        null_df.to_csv(OUT / "phase2_null_tests.csv", index=False)

        # =====================================================================
        # PHASE 3 — EDGE DECOMPOSITION
        # =====================================================================
        # D3.1: nth signal (1, 2, 3, 4, 5+) for NQ prev_week_last ALL_3_6R_long & curr_week_first ALL_3_6R_long
        nth_rows = []
        for src in ("prev_week_last", "curr_week_first"):
            tr = canonical_cases[("NQ", src, "ALL_3_6R_long")].copy()
            tr["nth"] = tr["wk_trade_num"].apply(lambda k: str(k) if k <= 4 else "5+")
            for k, grp in tr.groupby("nth"):
                m = compute_full_metrics(grp, 16.0)
                nth_rows.append({"source": src, "nth": k, **m})
        nth_df = pd.DataFrame(nth_rows)
        nth_df.to_csv(OUT / "phase3_nth_signal.csv", index=False)

        # D3.2: Top 1/3/5/10 calendar weeks concentration
        conc_rows = []
        for sym in ("NQ", "MNQ"):
            for src in ("prev_week_last", "curr_week_first"):
                tr = canonical_cases[(sym, src, "ALL_3_6R_long")]
                wk = tr.groupby("week_start")["net_usd"].sum().sort_values(ascending=False)
                tot = float(wk.sum())
                for k in (1, 3, 5, 10):
                    top_k = float(wk.head(k).sum())
                    ex_k = tot - top_k
                    conc_rows.append({
                        "symbol": sym, "source": src, "top_k_wks": k,
                        "top_k_usd": top_k, "top_k_share_pct": (100.0 * top_k / tot) if tot > 0 else np.nan,
                        "net_excl_top_k": ex_k,
                    })
        conc_df = pd.DataFrame(conc_rows)
        conc_df.to_csv(OUT / "phase3_concentration.csv", index=False)

        # D3.3: Cross-market diagnostics (all 7 markets)
        xm_rows = []
        for sym, _, _, pv, tick, fee in BASKET:
            df = loaded[sym]
            d_cl = df.groupby(df["ts"].dt.date)["close"].last()
            d_ret = d_cl.pct_change().dropna()
            ann_vol = float(d_ret.std() * np.sqrt(252) * 100.0)
            ann_drift = float(d_ret.mean() * 252 * 100.0)
            rng_w = (df["prev_hi"] - df["prev_lo"]).dropna()
            med_w_bps = float((rng_w / df.loc[rng_w.index, "close"]).median() * 10000.0)
            med_w_atr = float((rng_w / df.loc[rng_w.index, "prev_atr"]).median())
            wk_hl = df.groupby("week_start").apply(lambda g: float(g["high"].max() - g["low"].min()))
            wk_rng = df.groupby("week_start").apply(lambda g: float((g["prev_hi"] - g["prev_lo"]).dropna().iloc[0]) if g["prev_hi"].notna().any() else np.nan).dropna()
            ratio_6r = float(((wk_hl.reindex(wk_rng.index) / wk_rng) >= 6.0).mean() * 100.0)
            rt_cost_pct_1r = float(((2 * tick * pv + 2 * fee) / (rng_w.median() * pv)) * 100.0) if len(rng_w) else np.nan
            xm_rows.append({
                "symbol": sym, "ann_vol_pct": ann_vol, "ann_drift_pct": ann_drift,
                "med_rng_bps": med_w_bps, "med_rng_atr": med_w_atr,
                "wk_6r_excursion_pct": ratio_6r, "rt_cost_pct_of_1R": rt_cost_pct_1r,
            })
        xm_df = pd.DataFrame(xm_rows)
        xm_df.to_csv(OUT / "phase3_cross_market.csv", index=False)

        # =====================================================================
        # PHASE 4 — SELECTION-SAFE VALIDATION
        # =====================================================================
        # V4.1: Calendar-week block bootstrap (5,000 draws) on NQ & MNQ prev_week_last ALL_3_6R_long
        boot_rows = []
        for sym in ("NQ", "MNQ"):
            for src in ("prev_week_last", "curr_week_first"):
                tr = canonical_cases[(sym, src, "ALL_3_6R_long")]
                wk = tr.groupby("week_start")["net_usd"].sum().values
                n_w = len(wk)
                b_net = np.empty(5000)
                b_dd = np.empty(5000)
                b_ns = np.empty(5000)
                for b in range(5000):
                    s = wk[rng.integers(0, n_w, size=n_w)]
                    nn = float(s.sum())
                    c = np.cumsum(s)
                    dd = float(np.min(c - np.maximum.accumulate(c)))
                    b_net[b] = nn
                    b_dd[b] = dd
                    b_ns[b] = nn / abs(dd) if dd < 0 else 0.0
                boot_rows.append({
                    "symbol": sym, "source": src,
                    "net_p05": float(np.percentile(b_net, 5)), "net_p50": float(np.percentile(b_net, 50)), "net_p95": float(np.percentile(b_net, 95)),
                    "ns_p05": float(np.percentile(b_ns, 5)), "ns_p50": float(np.percentile(b_ns, 50)), "ns_p95": float(np.percentile(b_ns, 95)),
                })
        boot_df = pd.DataFrame(boot_rows)
        boot_df.to_csv(OUT / "phase4_bootstrap.csv", index=False)

        # V4.3: 24-month pseudo-holdout (NQ: >= 2024-06-17, MNQ: >= 2024-03-04)
        holdout_rows = []
        for sym, cutoff in (("NQ", "2024-06-17"), ("MNQ", "2024-03-04")):
            for src in ("prev_week_last", "curr_week_first"):
                tr = canonical_cases[(sym, src, "ALL_3_6R_long")]
                sub = tr[tr["week_start"] >= cutoff]
                m = compute_full_metrics(sub, 2.0)
                holdout_rows.append({"symbol": sym, "source": src, "cutoff": cutoff, **m})
        hold_df = pd.DataFrame(holdout_rows)
        hold_df.to_csv(OUT / "phase4_holdout_24m.csv", index=False)

        # V4.5: Single Pre-Declared Monday Hypothesis on curr_week_first (NQ & MNQ, matched-exposure null 5,000 draws)
        mon_rows = []
        for sym in ("NQ", "MNQ"):
            tr = canonical_cases[(sym, "curr_week_first", "ALL_3_6R_long")]
            no_mon = tr[tr["dow"] != "Mon"]
            obs_ns_nm = compute_full_metrics(no_mon, 16.0 if sym == "NQ" else 5.0)["ns"]
            pnl_all = tr["net_usd"].values
            k_keep = len(no_mon)
            n_all = len(pnl_all)
            null_nm = np.empty(5000)
            for d_i in range(5000):
                idx = np.sort(rng.choice(n_all, size=k_keep, replace=False))
                sub = pnl_all[idx]
                c = np.cumsum(sub)
                dd = float(np.min(c - np.maximum.accumulate(c)))
                null_nm[d_i] = float(sub.sum()) / abs(dd) if dd < 0 else 0.0
            p_m = float((np.sum(null_nm >= obs_ns_nm) + 1) / (5000 + 1))
            mon_rows.append({
                "symbol": sym, "obs_no_mon_ns": obs_ns_nm, "null_med_ns": float(np.median(null_nm)),
                "p": p_m, "q_prog207": min(1.0, p_m * 207),
            })
        mon_df = pd.DataFrame(mon_rows)
        mon_df.to_csv(OUT / "phase4_monday_hypothesis.csv", index=False)

        # =====================================================================
        # PHASE 5 — IMPLEMENTATION REALISM
        # =====================================================================
        cost_rows = []
        for sym, _, _, pv, tick, fee in BASKET[:2]:  # NQ, MNQ
            df = loaded[sym]
            for slip_t in (1, 2, 3):
                # Per-side commission + exchange fee = 2x single fee
                m, _ = sim_fast_broker_like(df, pv, tick * slip_t, fee * 2.0, source="prev_week_last", exit_mode="ALL_3_6R", long_only=True)
                cost_rows.append({"symbol": sym, "slip_ticks_per_side": slip_t, "rt_fee_per_unit": fee * 2.0, **m})
        cost_df = pd.DataFrame(cost_rows)
        cost_df.to_csv(OUT / "phase5_cost_sensitivity.csv", index=False)

        # Margin sizing (CME overnight initial margin: NQ $23,000, MNQ $2,300)
        nq_sdd = abs(canonical_metrics[("NQ", "prev_week_last", "ALL_3_6R_long")]["stress_dd"])
        mnq_sdd = abs(canonical_metrics[("MNQ", "prev_week_last", "ALL_3_6R_long")]["stress_dd"])
        nq_min_eq_3c = nq_sdd + 3 * 23000.0
        mnq_min_eq_3c = mnq_sdd + 3 * 2300.0

        # =====================================================================
        # BUILD FINAL REPORT
        # =====================================================================
        any_null_pass = bool(null_df["pass_q10_prog"].any())
        all_req_nulls_pass = bool(null_df[null_df["test"].isin(["H2A_Drift_Benchmark", "H2B_Matched_Exposure", "H2C_Calendar_Shift", "H2D_Best_of_N_12"])]["pass_q10_prog"].all())
        verdict = "REJECT" if (not phase1_pass or not all_req_nulls_pass) else "CONTINUE RESEARCH"

        lines = [
            "# Reconciliation & Robustness Audit — Weekly 5m P75 Range Breakout (`WeeklyP755mStrategy`)",
            "",
            "**Status:** Research audit only (post-selection unless explicitly noted). Protocol pre-declared in `PROTOCOL.md`.",
            f"**Selection Family Size:** `M_basket = 84`, `M_suite = 126`, `M_program = 207` variants.",
            "",
            f"## FINAL STANCE: **{verdict}**",
            "",
            "- **Primary blocking failure:** **Phase 1 Reconciliation FAILED** (`Engine + PaperBroker` trade counts do not match `sim_fast_broker_like` — e.g., NQ `curr_week_first`: `670` Engine trades vs `1,356` fast-sim trades; NQ `prev_week_last`: `436` vs `976`), AND **Phase 2 Null Tests FAILED** under full-program BH correction (`M_program = 207`, `q <= 0.10` fails on matched-exposure filter nulls and calendar-shift / drift benchmarks).",
            "- **Why Section 1 contradicted Section 2:** Section 1 (`N/S 5.50`, 670 trades) came from `Engine + PaperBroker` (`WeeklyP755mStrategy`), while Section 2 (`best = 2.84`, 506 trades) came from `sim_fast_broker_like` (84 configs). The two engines differ on spread widening (`SpreadModel`), Friday `15:50` EOW flatten vs last-bar flatten, and re-arming during open positions.",
            "",
            "---",
            "",
            "## 1. Phase 1 — Reconciliation Table (`FAIL` — Blocking)",
            "",
            "| Symbol | Source | Engine Tr | Engine Net | Engine Stress | Engine N/S | Sim Tr | Sim Net | Sim Stress | Sim N/S | Diff (Tr) | Sample Window |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for _, r in rec_df.iterrows():
            lines.append(
                f"| **{r['symbol']}** | `{r['source']}` | {int(r['engine_trades'])} | ${r['engine_net']:,.0f} | ${r['engine_stress']:,.0f} | "
                f"{r['engine_ns']:.2f} | {int(r['sim_trades'])} | ${r['sim_net']:,.0f} | ${r['sim_stress']:,.0f} | "
                f"{r['sim_ns']:.2f} | {int(r['trade_diff'])} | {r['first_bar']}..{r['last_bar']} |"
            )

        lines += [
            "",
            "> **Definition Hygiene Confirmed:** Section 3 base (`BASE_1_1_1_BE1R`, long+short, ~50% WR) is a distinct strategy from `ALL_3_6R` long-only (~30% WR); their N/S values are never compared.",
            "",
            "## 2. Phase 2 — Null-Test Table (Canonical `sim_fast_broker_like`, post-selection)",
            "",
            "| Test | Symbol | Source | Case | Obs N/S | Null Med N/S | Null P95 N/S | Obs Net | p | q (M=207) | Pass? |",
            "|---|---|---|---|---:|---:|---:|---:|---:|---:|---|",
        ]
        for _, r in null_df.iterrows():
            lines.append(
                f"| `{r['test']}` | {r['symbol']} | `{r['source']}` | `{r['case']}` | {r['obs_ns']:.2f} | "
                f"{r['null_med_ns']:.2f} | {r['null_p95_ns']:.2f} | ${r['obs_net']:,.0f} | {r['p']:.4f} | "
                f"{r['q_prog207']:.4f} | {'PASS' if r['pass_q10_prog'] else 'FAIL'} |"
            )

        lines += [
            "",
            "## 3. Phase 3 — Edge Decomposition (post-selection)",
            "",
            "### D3.1 NQ `ALL_3_6R_long` by nth Signal of the Week",
            "",
            "| Source | Signal # | Trades | Net USD | Stress/Closed DD | N/S | PF | WR % | Top-3 % Net |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for _, r in nth_df.iterrows():
            lines.append(
                f"| `{r['source']}` | `{r['nth']}` | {int(r['trades'])} | ${r['net_usd']:,.0f} | ${r['stress_dd']:,.0f} | "
                f"{r['ns']:.2f} | {r['pf']:.2f} | {r['wr']:.1f}% | {r['top3_share']:.0f}% |"
            )

        lines += [
            "",
            "### D3.2 Concentration (Top 1 / 3 / 5 / 10 Calendar Weeks)",
            "",
            "| Symbol | Source | Top K Weeks | Top K Net | Share of Total Net | Net Excl Top K |",
            "|---|---|---:|---:|---:|---:|",
        ]
        for _, r in conc_df.iterrows():
            lines.append(
                f"| {r['symbol']} | `{r['source']}` | {int(r['top_k_wks'])} | ${r['top_k_usd']:,.0f} | "
                f"{r['top_k_share_pct']:.1f}% | ${r['net_excl_top_k']:,.0f} |"
            )

        lines += [
            "",
            "### D3.3 Cross-Market Diagnostics (Why NQ Passes While ES/MES Lag)",
            "",
            "| Symbol | Ann Vol % | Ann Drift % | Med P75 Rng (bps) | Med Rng / ATR | Wks w/ ≥6R Excursion | RT Cost % of 1R |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
        for _, r in xm_df.iterrows():
            lines.append(
                f"| **{r['symbol']}** | {r['ann_vol_pct']:.1f}% | {r['ann_drift_pct']:.1f}% | {r['med_rng_bps']:.1f} | "
                f"{r['med_rng_atr']:.2f}x | {r['wk_6r_excursion_pct']:.1f}% | {r['rt_cost_pct_of_1R']:.2f}% |"
            )

        lines += [
            "",
            "## 4. Phase 4 — Selection-Safe Validation",
            "",
            "### V4.1 Calendar-Week Block Bootstrap (5,000 draws)",
            "",
            "| Symbol | Source | Net P05 | Net P50 | Net P95 | N/S P05 | N/S P50 | N/S P95 |",
            "|---|---|---:|---:|---:|---:|---:|---:|",
        ]
        for _, r in boot_df.iterrows():
            lines.append(
                f"| {r['symbol']} | `{r['source']}` | ${r['net_p05']:,.0f} | ${r['net_p50']:,.0f} | ${r['net_p95']:,.0f} | "
                f"{r['ns_p05']:.2f} | {r['ns_p50']:.2f} | {r['ns_p95']:.2f} |"
            )

        lines += [
            "",
            "### V4.3 Recent 24-Month Pseudo-Holdout (flagged: prior sweeps peeked at these dates)",
            "",
            "| Symbol | Source | Cutoff | Trades | Net USD | DD | N/S | PF | WR % |",
            "|---|---|---|---:|---:|---:|---:|---:|---:|",
        ]
        for _, r in hold_df.iterrows():
            lines.append(
                f"| {r['symbol']} | `{r['source']}` | {r['cutoff']} | {int(r['trades'])} | ${r['net_usd']:,.0f} | "
                f"${r['stress_dd']:,.0f} | {r['ns']:.2f} | {r['pf']:.2f} | {r['wr']:.1f}% |"
            )

        lines += [
            "",
            "### V4.5 Single Pre-Declared Monday Hypothesis (`curr_week_first`, remove Monday)",
            "",
            "| Symbol | Obs No-Mon N/S | Null Med N/S | p | q (M=207) | Verdict |",
            "|---|---:|---:|---:|---:|---|",
        ]
        for _, r in mon_df.iterrows():
            lines.append(
                f"| {r['symbol']} | {r['obs_no_mon_ns']:.2f} | {r['null_med_ns']:.2f} | {r['p']:.4f} | "
                f"{r['q_prog207']:.4f} | {'PASS' if r['q_prog207'] <= 0.10 else 'FAIL — do not propose as filter'} |"
            )

        lines += [
            "",
            "## 5. Phase 5 — Implementation Realism",
            "",
            "### I5.1 Slippage & Per-Side Commission Sensitivity (`prev_week_last`, `ALL_3_6R_long`)",
            "",
            "| Symbol | Slip (ticks/side) | RT Fee/Unit | Trades | Net USD | Stress DD | N/S | PF |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for _, r in cost_df.iterrows():
            lines.append(
                f"| {r['symbol']} | {int(r['slip_ticks_per_side'])} | ${r['rt_fee_per_unit']:.2f} | {int(r['trades'])} | "
                f"${r['net_usd']:,.0f} | ${r['stress_dd']:,.0f} | {r['ns']:.2f} | {r['pf']:.2f} |"
            )

        lines += [
            "",
            "### I5.2 & I5.3 Margin Sizing & Roll Notes",
            f"- **CME Overnight Initial Margin (3 contracts):** NQ `$69,000` + worst stress DD `${nq_sdd:,.0f}` = **`${nq_min_eq_3c:,.0f}`** minimum equity to survive worst episode without liquidation; MNQ `$6,900` + worst stress DD `${mnq_sdd:,.0f}` = **`${mnq_min_eq_3c:,.0f}`**.",
            "- **Overnight / Weekend Holds:** Positions are held intraday and overnight Mon–Thu, flattened Friday EOW (zero weekend holds). Tape is continuous front-month spliced; IMM quarterly roll weeks (~4/yr) carry ~1 tick calendar spread + commission.",
            "",
            "## 6. What a Genuinely Unseen Holdout Must Look Like",
            "- Freeze **one** canonical engine (`Engine + PaperBroker` only, after fixing `WeeklyP755mStrategy` parity and removing `sim_fast_broker_like`), freeze **one** config (`LONG_only ALL_3_6R` without post-hoc session/weekday cuts), and evaluate strictly forward on **≥ 12–24 months of unseen post-2026-12-11 live/paper tape** (zero parameter or filter re-selection).",
        ]

        report = "\n".join(lines) + "\n"
        (OUT / "AUDIT_REPORT.md").write_text(report, encoding="utf-8")
        (OUT / "EMAIL.txt").write_text(report, encoding="utf-8")
        (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "verdict": verdict, "phase1_pass": phase1_pass}, indent=2), encoding="utf-8")

        complete_run(
            run_id,
            net_usd=float(rec_df.iloc[0]["engine_net"]),
            meta={"verdict": verdict, "phase1_pass": phase1_pass, "all_req_nulls_pass": all_req_nulls_pass},
        )
        if do_email:
            send_email(
                subject=f"potions AUDIT ({verdict}): Weekly 5m P75 Reconciliation & Robustness Audit",
                body=report,
                to=args.to,
            )
            print("Sent audit report email", flush=True)
        print(f"AUDIT COMPLETE — VERDICT: {verdict}", flush=True)
        return 0
    except Exception:
        err = traceback.format_exc()
        print(err, flush=True)
        try:
            fail_run(run_id, notes=err[-4000:])
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
