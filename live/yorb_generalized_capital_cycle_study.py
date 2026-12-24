"""YORBA generalized investment research & infrastructure lifecycle study.

Unified hub: live/state/yorb_generalized_capital_cycle_study

Reuses keel_hype_cycle_long_study, keel_exit_criteria_study,
keel_telecom_hype_analogue, keel_yorb_midcap50_exit_sweep.

Research / paper simulation only — do NOT promote a StrategyPlugin or live book.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import time
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .keel_exit_criteria_study import EXIT_SPECS as BASE_EXIT_SPECS, score_row
from .keel_hype_cycle_long_study import CAPITAL, enrich, long_only_backtest
from .keel_telecom_hype_analogue import BATCHES as TELECOM_BATCHES
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run, log_run
from .yorb_gcc_core import (
    EXTENDED_EXIT_SPECS,
    KEEL_CLASS,
    LNG,
    NO_TRADE_SENTINEL,
    POWER_GEN,
    SHALE,
    SOLAR,
    TECH_BUILD,
    TELECOM_EXA,
    TELECOM_YAHOO,
    WINDOWS_Y,
    WIND,
    HUB,
    backtest_exit_ext,
    backtest_hybrid,
    block_bootstrap_ci,
    buy_hold_on,
    causal_behaviour_features,
    collect_yorb_entries,
    equity_metrics,
    is_no_trade,
    load_price,
    metrics_on_window,
    progress,
    wiki_table_symbols,
)

REPO = Path(__file__).resolve().parents[1]
PRIOR = {
    "hype": REPO / "live" / "state" / "keel_hype_cycle_long_study",
    "exit": REPO / "live" / "state" / "keel_exit_criteria_study",
    "telecom": REPO / "live" / "state" / "keel_telecom_hype_analogue",
    "midcap": REPO / "live" / "state" / "keel_yorb_midcap50_exit_sweep",
}


def _email(subject: str, body: str, atts: Optional[List[Path]] = None) -> None:
    (HUB / "EMAIL.txt").write_text(body)
    send_email(subject=subject, body=body, attachments=[p for p in (atts or []) if p and p.exists()])


# =============================================================================
# Phase 1 — Audit & normalize
# =============================================================================

def phase1_audit() -> Path:
    out = HUB / "phase1_audit"
    out.mkdir(parents=True, exist_ok=True)
    progress("phase1: start audit", HUB / "PROGRESS.log")
    lines = [
        "# Phase 1 — Data-quality & implementation audit",
        "",
        "Hub: `%s`" % HUB,
        "",
        "Preserves prior hubs; documents score semantics and inconsistencies.",
        "",
        "## Score semantics (engine score)",
        "",
        "From `keel_exit_criteria_study.score_row`:",
        "",
        "- `score = net / max(|MDD|·CAPITAL, 500)` with CAPITAL=$10,000",
        "- No-trade sentinel: **−1e9** when trades < 1",
        "- Trade-count penalty: score × 0.55 if trades < 3",
        "- Deep-drawdown penalty: score × 0.75 if MDD < −70%",
        "- Cumulative return is **not** separately normalized beyond CAGR on full equity path",
        "",
        "Assumption change in this hub: identical `score_row` retained as `engine_score`;",
        "additional rankings (CAGR, Calmar, Sharpe, Sortino, MDD, time-underwater,",
        "exposure-adjusted CAGR, excess vs buy&hold) are reported **separately**.",
        "",
    ]

    # --- Mid-cap beat-benchmark inconsistency ---
    mid_best = PRIOR["midcap"] / "best_exit_per_ticker.csv"
    beat_fix = "n/a"
    if mid_best.exists():
        b = pd.read_csv(mid_best)
        mid = b[~b["label"].isin(["KEEL", "CORZ"])].copy()
        keel = float(b.loc[b["label"] == "KEEL", "score"].iloc[0])
        corz = float(b.loc[b["label"] == "CORZ", "score"].iloc[0])
        both = int(((mid["score"] > keel) & (mid["score"] > corz)).sum())
        corz_only = int(((mid["score"] > corz) & (mid["score"] <= keel)).sum())
        keel_only = int(((mid["score"] > keel) & (mid["score"] <= corz)).sum())
        corz_incl = int((mid["score"] > corz).sum())
        keel_incl = int((mid["score"] > keel).sum())
        beat_fix = (
            "KEEL score=%.4f > CORZ score=%.4f. "
            "Original SUMMARY said 'Beat CORZ only: %d | Beat KEEL only: %d' but those "
            "counters were **inclusive** (not exclusive). Corrected: beat both=%d, "
            "beat CORZ only=%d, beat KEEL only=%d (must be 0 when KEEL>CORZ). "
            "Inclusive totals: beat CORZ=%d, beat KEEL=%d."
            % (keel, corz, corz_incl, keel_incl, both, corz_only, keel_only, corz_incl, keel_incl)
        )
        pd.DataFrame(
            [
                {
                    "keel_score": keel,
                    "corz_score": corz,
                    "beat_both": both,
                    "beat_corz_only": corz_only,
                    "beat_keel_only": keel_only,
                    "beat_corz_inclusive": corz_incl,
                    "beat_keel_inclusive": keel_incl,
                }
            ]
        ).to_csv(out / "midcap_beat_correction.csv", index=False)
    lines += ["## Mid-cap beat-benchmark wording", "", beat_fix, ""]

    # --- Original vs exit-study YORB for MARA/BTBT/KEEL/HIVE ---
    cmp_rows = []
    hype_board = PRIOR["hype"] / "board.csv"
    exit_board = PRIOR["exit"] / "board.csv"
    if hype_board.exists() and exit_board.exists():
        h = pd.read_csv(hype_board)
        e = pd.read_csv(exit_board)
        for t in ["MARA", "BTBT", "KEEL", "HIVE"]:
            hs = h[(h["label"] == t) & (h["mode"] == "yorb_push")]
            es = e[(e["label"] == t) & (e["entry_mode"] == "yorb_push") & (e["exit_id"] == "base_lose_or")]
            row = {"ticker": t}
            if len(hs):
                row.update(
                    {
                        "hype_final": float(hs["final"].iloc[0]),
                        "hype_cagr": float(hs["cagr"].iloc[0]),
                        "hype_mdd": float(hs["mdd"].iloc[0]),
                        "hype_trades": int(hs["trades"].iloc[0]),
                    }
                )
            if len(es):
                row.update(
                    {
                        "exit_final": float(es["final"].iloc[0]),
                        "exit_cagr": float(es["cagr"].iloc[0]),
                        "exit_mdd": float(es["mdd"].iloc[0]),
                        "exit_trades": int(es["trades"].iloc[0]),
                        "exit_score": float(es["score"].iloc[0]),
                    }
                )
            if "hype_final" in row and "exit_final" in row:
                row["final_delta_pct"] = row["exit_final"] / row["hype_final"] - 1.0
                row["trade_delta"] = row["exit_trades"] - row["hype_trades"]
            cmp_rows.append(row)
        pd.DataFrame(cmp_rows).to_csv(out / "yorb_hype_vs_exit_study.csv", index=False)

    lines += [
        "## Original hype study vs exit-criteria study (yorb_push / base_lose_or)",
        "",
        "Exit-study finals are **lower** with **more trades** for MARA/BTBT/KEEL/HIVE.",
        "Causes:",
        "",
        "1. **History window**: hype study often starts ~2018 for peers; exit/midcap use fuller Yahoo history where available.",
        "2. **Exit predicate micro-diff**: hype `long_only_backtest` also gates on today's `px_close < or_high` "
        "in addition to prior close; exit study uses prior-bar only (`feat.iloc[i-1].close < or_high`).",
        "3. Earlier exits → more re-entries within a year (see first-reclaim semantics below).",
        "",
        (pd.DataFrame(cmp_rows).to_string(index=False) if cmp_rows else "_missing boards_"),
        "",
    ]

    # --- Daily vs weekly / CONE RAX ---
    freq_rows = []
    for t in ["CONE", "RAX", "EQIX", "KEEL"]:
        try:
            raw = load_price(t)
            gaps = raw["date"].diff().dt.days.dropna()
            med = float(gaps.median()) if len(gaps) else np.nan
            freq_rows.append(
                {
                    "ticker": t,
                    "n_bars": len(raw),
                    "median_gap_days": med,
                    "inferred_freq": "weekly-ish" if med and med >= 5 else "daily",
                    "start": str(pd.Timestamp(raw["date"].iloc[0]).date()),
                    "end": str(pd.Timestamp(raw["date"].iloc[-1]).date()),
                    "source": "exa" if t in TELECOM_EXA else "yahoo",
                }
            )
        except Exception as exc:
            freq_rows.append({"ticker": t, "error": str(exc)})
    pd.DataFrame(freq_rows).to_csv(out / "ohlc_frequency_check.csv", index=False)
    lines += [
        "## Daily vs weekly OHLC (CONE / RAX)",
        "",
        "CONE/RAX come from Sharadar/exa boom tapes (often **daily** but short windows).",
        "If median gap ≥5d, treat as weekly-ish and note yearly-OR forming bars may be sparse",
        "(telecom enrich already tolerates sparse Jan–Mar OR).",
        "",
        pd.DataFrame(freq_rows).to_string(index=False),
        "",
    ]

    # --- Corporate actions / adj ---
    lines += [
        "## Corporate-action / ticker-reuse notes",
        "",
        "- Yahoo loads apply `adj_close/close` factor to OHLC (split/dividend adjusted).",
        "- Exa/Sharadar delisted tapes use **raw close** as adj (documented in telecom study) to avoid split noise on bankruptcies.",
        "- Known identity issues: JDSU→VIAV continuous Yahoo tape; RAX taken private (RXT reincarnation separate); "
        "PXD acquired; CPN/DYN/WLL/etc. may be missing or ticker-reused — flagged in Phase 2 load report.",
        "- EQIX reverse split is in Yahoo adjusted history; survivorship of *equity* ≠ original shareholder path.",
        "",
    ]

    # --- Multiple entries per year ---
    multi_rows = []
    for t in ["KEEL", "MARA", "DINO", "CLF"]:
        try:
            raw = load_price(t)
            en = enrich(raw)
            dates = collect_yorb_entries(en)
            by_year = pd.Series(dates).dt.year.value_counts().sort_index()
            multi_rows.append(
                {
                    "ticker": t,
                    "n_entries": len(dates),
                    "years_with_entry": int((by_year > 0).sum()),
                    "max_entries_one_year": int(by_year.max()) if len(by_year) else 0,
                    "mean_entries_per_active_year": float(by_year.mean()) if len(by_year) else 0,
                }
            )
        except Exception as exc:
            multi_rows.append({"ticker": t, "error": str(exc)})
    pd.DataFrame(multi_rows).to_csv(out / "entries_per_year.csv", index=False)
    lines += [
        "## Yearly first-reclaim / multiple entries per year",
        "",
        "Signal = prior bar enters `yorb_regime==push_up` from a non-push_up state, month≥4, "
        "fill next open. This is **first transition into push_up**, not a hard once-per-year lock.",
        "If the strategy exits (lose OR / stop / target) and price later reclaims the yearly OR high again, "
        "a **second entry in the same calendar year is allowed**. That is intentional stateful behaviour.",
        "",
        pd.DataFrame(multi_rows).to_string(index=False),
        "",
        "## Look-ahead / execution timing",
        "",
        "- Features shifted one bar (`*_p`); entries/exits fill at **next open** after prior-close signal.",
        "- Residual risk: Yahoo adjusted history is point-in-time imperfect (restatements); not using future fundamentals as live features in Phase 6+.",
        "- Hype-study exit briefly referenced same-bar `px_close` (minor); unified hub uses exit-study prior-bar semantics.",
        "",
    ]

    # --- Rebuild multi-metric rankings from existing midcap + exit boards ---
    progress("phase1: rebuild multi-metric rankings from prior boards", HUB / "PROGRESS.log")
    boards = []
    for name, path in (("exit_keelclass", PRIOR["exit"] / "board.csv"), ("midcap50", PRIOR["midcap"] / "board.csv")):
        if path.exists():
            df = pd.read_csv(path)
            df["source_hub"] = name
            boards.append(df)
    if boards:
        allb = pd.concat(boards, ignore_index=True)
        allb["no_trade"] = allb["score"].apply(lambda s: is_no_trade(float(s)))
        traded = allb[~allb["no_trade"]].copy()
        notr = allb[allb["no_trade"]].copy()
        traded.to_csv(out / "combined_board_traded.csv", index=False)
        notr.to_csv(out / "combined_board_no_trade.csv", index=False)

        # Rankings by metric (yorb_push only)
        y = traded[traded.get("entry_mode", traded.get("mode")) == "yorb_push"].copy() if "entry_mode" in traded.columns else traded.copy()
        if "entry_mode" in traded.columns:
            y = traded[traded["entry_mode"] == "yorb_push"].copy()
        y["engine_score"] = y["score"]
        # approx calmar if missing
        if "calmar" not in y.columns:
            y["calmar"] = y.apply(
                lambda r: (float(r["cagr"]) / abs(float(r["mdd"]))) if float(r.get("mdd") or 0) < 0 else np.nan,
                axis=1,
            )
        rank_metrics = ["engine_score", "cagr", "calmar", "mdd", "trades"]
        for m in rank_metrics:
            if m not in y.columns:
                continue
            asc = m in ("mdd",)  # less negative better → sort ascending for mdd? actually mdd is negative; higher (closer 0) better
            if m == "mdd":
                sub = y.sort_values(m, ascending=False)  # -0.2 better than -0.8
            else:
                sub = y.sort_values(m, ascending=False)
            sub.head(50).to_csv(out / ("rank_%s.csv" % m), index=False)
        lines += [
            "## Combined prior-board rankings",
            "",
            "- Traded rows: %d | No-trade sentinel rows: %d" % (len(traded), len(notr)),
            "- Rank CSVs written for engine_score / cagr / calmar / mdd / trades (top 50).",
            "- Full-history only here; matched windows recomputed in Phase 3 when equities re-run.",
            "",
        ]

    body = "\n".join(lines) + "\n"
    (out / "AUDIT.md").write_text(body)
    (HUB / "DATA_QUALITY_AUDIT.md").write_text(body)
    progress("phase1: done", HUB / "PROGRESS.log")
    return out / "AUDIT.md"


# =============================================================================
# Phase 2 — Universes
# =============================================================================

def phase2_universes(*, max_index: int = 80) -> Path:
    out = HUB / "phase2_universes"
    out.mkdir(parents=True, exist_ok=True)
    progress("phase2: build universes", HUB / "PROGRESS.log")

    universes: Dict[str, List[str]] = {
        "A_keel_class": list(dict.fromkeys(KEEL_CLASS)),
        "B_midcap50": [],
        "C_sp400_sample": [],
        "D_sp600_sample": [],
        "E_sp500_control": [],
        "F_telecom_fiber_colo_tower": list(TELECOM_EXA.keys()) + TELECOM_YAHOO,
        "G_power_gen": POWER_GEN,
        "H_solar": SOLAR,
        "I_shale": SHALE,
        "J_lng": LNG,
        "K_wind": WIND,
        "L_tech_buildout": TECH_BUILD,
    }

    mid_uni = PRIOR["midcap"] / "universe_top50.csv"
    if mid_uni.exists():
        universes["B_midcap50"] = pd.read_csv(mid_uni)["symbol"].astype(str).tolist()

    pit_notes = [
        "# Universe construction & survivorship",
        "",
        "**Point-in-time index membership is NOT available** in this research environment.",
        "S&P 400 / 600 / 500 lists are scraped from current Wikipedia → **survivor-only**.",
        "Report all index results as survivor-biased; do not treat as investable PIT backtests.",
        "",
    ]

    try:
        sp400 = wiki_table_symbols("https://en.wikipedia.org/wiki/List_of_S%26P_400_companies")
        sp400.to_csv(out / "sp400_current.csv", index=False)
        # Prefer overlapping midcap50 liquidity set then pad
        base = universes["B_midcap50"][:]
        extra = [s for s in sp400["symbol"].tolist() if s not in base][: max(0, max_index - len(base))]
        universes["C_sp400_sample"] = (base + extra)[:max_index]
        pit_notes.append("- S&P MidCap 400: current wiki list; sample n=%d (survivor-only)." % len(universes["C_sp400_sample"]))
    except Exception as exc:
        pit_notes.append("- S&P 400 load failed: %s" % exc)
        universes["C_sp400_sample"] = universes["B_midcap50"][:]

    try:
        sp500 = wiki_table_symbols("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies")
        sp500.to_csv(out / "sp500_current.csv", index=False)
        # Established-business control: top by name order sample + mega names
        mega = ["AAPL", "MSFT", "JNJ", "PG", "KO", "XOM", "JPM", "UNH", "HD", "PEP", "MRK", "ABBV", "CVX", "WMT", "BAC"]
        rest = [s for s in sp500["symbol"].tolist() if s not in mega]
        universes["E_sp500_control"] = list(dict.fromkeys(mega + rest[: max_index - len(mega)]))[:max_index]
        pit_notes.append("- S&P 500 control: survivor-only sample n=%d." % len(universes["E_sp500_control"]))
    except Exception as exc:
        pit_notes.append("- S&P 500 load failed: %s" % exc)

    try:
        sp600 = wiki_table_symbols("https://en.wikipedia.org/wiki/List_of_S%26P_600_companies")
        sp600.to_csv(out / "sp600_current.csv", index=False)
        universes["D_sp600_sample"] = sp600["symbol"].tolist()[:max_index]
        pit_notes.append("- S&P 600: survivor-only sample n=%d." % len(universes["D_sp600_sample"]))
    except Exception as exc:
        pit_notes.append("- S&P 600 load failed: %s (often wiki structure changes)." % exc)

    # Load probe
    load_rows = []
    stores_meta = []
    for uname, syms in universes.items():
        for t in syms:
            try:
                df = load_price(t)
                en = enrich(df)
                load_rows.append(
                    {
                        "universe": uname,
                        "ticker": t,
                        "ok": True,
                        "n_bars": len(en),
                        "start": str(pd.Timestamp(en["date"].iloc[0]).date()),
                        "end": str(pd.Timestamp(en["date"].iloc[-1]).date()),
                        "years": float((en["date"].iloc[-1] - en["date"].iloc[0]).days) / 365.25,
                        "source": "exa" if t in TELECOM_EXA else "yahoo",
                    }
                )
                # cache enriched lightly
                en.to_csv(HUB / "cache" / ("%s_enriched.csv" % t.replace(".", "_")), index=False)
            except Exception as exc:
                load_rows.append({"universe": uname, "ticker": t, "ok": False, "error": str(exc)[:200]})
            time.sleep(0.03)
        progress("phase2: universe %s loaded probe %d" % (uname, len(syms)), HUB / "PROGRESS.log")

    load_df = pd.DataFrame(load_rows)
    load_df.to_csv(out / "load_report.csv", index=False)
    with (out / "universes.json").open("w") as fh:
        json.dump(universes, fh, indent=2)

    ok = load_df[load_df["ok"] == True]  # noqa: E712
    summary = (
        ok.groupby("universe")
        .agg(n_ok=("ticker", "count"), median_years=("years", "median"), earliest=("start", "min"))
        .reset_index()
    )
    summary.to_csv(out / "universe_coverage.csv", index=False)

    pit_notes += [
        "",
        "## Coverage",
        "",
        summary.to_string(index=False),
        "",
        "## Failed loads (delisted / ticker reuse / geo)",
        "",
        load_df[load_df["ok"] != True][["universe", "ticker", "error"]].to_string(index=False)
        if (load_df["ok"] != True).any()
        else "_none_",
        "",
        "## Stance",
        "",
        "Survivor-only index baskets. Cohort G–L include intended bankrupt/delisted names;",
        "failures listed above are excluded from sims but retained in the load report.",
        "",
    ]
    body = "\n".join(pit_notes)
    (out / "UNIVERSES.md").write_text(body)
    progress("phase2: done", HUB / "PROGRESS.log")
    return out / "UNIVERSES.md"


# =============================================================================
# Phase 3 — Exit sweep
# =============================================================================

def _run_exit_grid(
    tickers: Sequence[str],
    *,
    universe: str,
    exits: Sequence[Dict],
    out_dir: Path,
    stateful: bool = True,
) -> pd.DataFrame:
    rows = []
    out_dir.mkdir(parents=True, exist_ok=True)
    for t in tickers:
        try:
            raw = load_price(t)
            en = enrich(raw)
        except Exception as exc:
            progress("skip %s: %s" % (t, exc), HUB / "PROGRESS.log")
            continue
        fixed = None if stateful else collect_yorb_entries(en)
        bh, bh_eq = buy_hold_on(en, t)
        for spec in exits:
            eid = spec["exit_id"]
            eq, tr = backtest_exit_ext(
                en,
                entry_mode="yorb_push",
                exit_id=eid,
                protect_mode=spec.get("protect_mode"),
                fixed_entries=fixed,
            )
            summ = equity_metrics(eq, tr, t, "yorb_push|%s" % eid)
            summ["entry_mode"] = "yorb_push"
            summ["exit_id"] = eid
            summ["family"] = spec.get("family")
            summ["universe"] = universe
            summ["stateful"] = stateful
            summ["bh_cagr"] = bh.get("cagr")
            summ["bh_mdd"] = bh.get("mdd")
            summ["excess_cagr_vs_bh"] = (summ.get("cagr") or 0) - (bh.get("cagr") or 0)
            summ["reason_mix"] = (
                ", ".join("%s=%d" % (k, v) for k, v in tr["reason"].value_counts().items()) if not tr.empty else "—"
            )
            # window metrics
            for wy in WINDOWS_Y:
                w = metrics_on_window(eq, tr, t, eid, wy)
                for k, v in w.items():
                    if k in ("label", "mode"):
                        continue
                    summ["w%d_%s" % (wy, k)] = v
            rows.append(summ)
            if not tr.empty:
                tr.to_csv(out_dir / ("trades_%s_%s.csv" % (t.replace(".", "_"), eid)), index=False)
            # exit reason attribution
            if not tr.empty:
                for reason, g in tr.groupby("reason"):
                    rows[-1].setdefault("attr_json", "")
        progress("BT %s / %s exits=%d stateful=%s" % (universe, t, len(exits), stateful), HUB / "PROGRESS.log")
    return pd.DataFrame(rows)


def phase3_exit_sweep(*, max_per_universe: int = 40, quick: bool = False) -> Path:
    out = HUB / "phase3_exits"
    out.mkdir(parents=True, exist_ok=True)
    progress("phase3: exit sweep", HUB / "PROGRESS.log")
    uni_path = HUB / "phase2_universes" / "universes.json"
    if not uni_path.exists():
        phase2_universes()
    universes = json.loads(uni_path.read_text())

    # Core exits for full sweep; noprotect subset always included
    if quick:
        exits = [s for s in EXTENDED_EXIT_SPECS if s["exit_id"] in (
            "base_lose_or", "base_st_sma", "protect_st_only", "protect_atr_only", "protect_floor_only",
            "pct_25", "pct_50", "pct_100", "pct_200", "pct_300", "pct_100_noprotect", "pct_200_noprotect",
            "atr_entry_2", "atr_entry_3", "atr_entry_5", "atr_sma_3", "atr_sma_5",
            "rsi_ob_70", "rsi_ob_80", "rsi_ob_90",
        )]
    else:
        exits = EXTENDED_EXIT_SPECS

    # Priority universes first
    order = [
        "A_keel_class",
        "B_midcap50",
        "F_telecom_fiber_colo_tower",
        "G_power_gen",
        "H_solar",
        "I_shale",
        "J_lng",
        "K_wind",
        "L_tech_buildout",
        "E_sp500_control",
        "C_sp400_sample",
        "D_sp600_sample",
    ]
    all_boards = []
    attr_rows = []
    for uname in order:
        syms = universes.get(uname, [])[:max_per_universe]
        if not syms:
            continue
        board = _run_exit_grid(syms, universe=uname, exits=exits, out_dir=out / uname, stateful=True)
        if board.empty:
            continue
        board.to_csv(out / ("board_%s.csv" % uname), index=False)
        all_boards.append(board)
        # reason attribution from trades files
        for t in syms:
            for spec in exits:
                tp = out / uname / ("trades_%s_%s.csv" % (t.replace(".", "_"), spec["exit_id"]))
                if not tp.exists():
                    continue
                tr = pd.read_csv(tp)
                if tr.empty:
                    continue
                for reason, g in tr.groupby("reason"):
                    attr_rows.append(
                        {
                            "universe": uname,
                            "ticker": t,
                            "exit_id": spec["exit_id"],
                            "reason": reason,
                            "n": len(g),
                            "mean_ret": float(g["ret"].mean()),
                            "total_ret_sum": float(g["ret"].sum()),
                        }
                    )
        # fixed-entry vs stateful on keel + midcap sample
        if uname in ("A_keel_class", "B_midcap50"):
            sample = syms[:8]
            fixed_board = _run_exit_grid(
                sample,
                universe=uname + "_fixed_entry",
                exits=[s for s in exits if s["exit_id"] in ("base_lose_or", "pct_100", "protect_floor_only")],
                out_dir=out / (uname + "_fixed"),
                stateful=False,
            )
            if not fixed_board.empty:
                fixed_board.to_csv(out / ("board_%s_fixed_entry.csv" % uname), index=False)
                all_boards.append(fixed_board)

    if all_boards:
        big = pd.concat(all_boards, ignore_index=True)
        big.to_csv(out / "board_all.csv", index=False)
        traded = big[~big["score"].apply(lambda s: is_no_trade(float(s if pd.notna(s) else NO_TRADE_SENTINEL)))]
        # Aggregate exit rank by universe
        agg = (
            traded.groupby(["universe", "exit_id", "family"], as_index=False)
            .agg(
                mean_score=("score", "mean"),
                median_final=("final", "median"),
                mean_cagr=("cagr", "mean"),
                mean_calmar=("calmar", "mean"),
                mean_mdd=("mdd", "mean"),
                mean_sharpe=("sharpe", "mean"),
                total_trades=("trades", "sum"),
                n_positive=("net", lambda s: int((s > 0).sum())),
                n_tickers=("label", "nunique"),
            )
            .sort_values(["universe", "mean_score"], ascending=[True, False])
        )
        agg.to_csv(out / "exit_rank_by_universe.csv", index=False)
        # Unified strategy ranking
        uni_rank = (
            traded.groupby(["exit_id", "family"], as_index=False)
            .agg(mean_score=("score", "mean"), mean_calmar=("calmar", "mean"), mean_cagr=("cagr", "mean"), n=("label", "count"))
            .sort_values("mean_score", ascending=False)
        )
        uni_rank.to_csv(out / "unified_strategy_ranking.csv", index=False)
        # Ticker-by-strategy best
        best = traded.sort_values("score", ascending=False).groupby(["universe", "label"], as_index=False).first()
        best.to_csv(out / "ticker_by_strategy_best.csv", index=False)
        # Calmar board
        traded.sort_values("calmar", ascending=False).head(100).to_csv(out / "calmar_ranked_board.csv", index=False)

    if attr_rows:
        pd.DataFrame(attr_rows).to_csv(out / "exit_reason_attribution.csv", index=False)

    # Protect vs target contribution
    lines = [
        "# Phase 3 — Generalized exit sweep",
        "",
        "Entry fixed: YORB push_up (stateful unless noted).",
        "Protective floor on take-profits: ST flip OR −2·ATR (unless `*_noprotect` / protective-only).",
        "",
    ]
    if (out / "exit_rank_by_universe.csv").exists():
        er = pd.read_csv(out / "exit_rank_by_universe.csv")
        for uname in er["universe"].unique():
            sub = er[er["universe"] == uname].head(8)
            lines += ["## %s" % uname, "", sub.to_string(index=False), ""]
        # protective vs pct
        for uname in ["A_keel_class", "B_midcap50"]:
            sub = er[er["universe"] == uname]
            if sub.empty:
                continue
            prot = sub[sub["family"] == "protective"]
            pct = sub[sub["family"] == "pct_gain"]
            pct_np = sub[sub["family"] == "pct_gain_noprotect"]
            base = sub[sub["exit_id"] == "base_lose_or"]
            lines += [
                "### Protect vs target — %s" % uname,
                "",
                "- base_lose_or mean_score: %s" % (float(base["mean_score"].iloc[0]) if len(base) else "n/a"),
                "- best protective: %s" % (prot.iloc[0][["exit_id", "mean_score"]].to_dict() if len(prot) else "n/a"),
                "- best pct_gain: %s" % (pct.iloc[0][["exit_id", "mean_score"]].to_dict() if len(pct) else "n/a"),
                "- best pct noprotect: %s" % (pct_np.iloc[0][["exit_id", "mean_score"]].to_dict() if len(pct_np) else "n/a"),
                "",
            ]
    body = "\n".join(lines)
    (out / "EXIT_SWEEP.md").write_text(body)
    progress("phase3: done", HUB / "PROGRESS.log")
    return out / "EXIT_SWEEP.md"


# =============================================================================
# Phase 4 — Hybrid profit-taking
# =============================================================================

def phase4_hybrid() -> Path:
    out = HUB / "phase4_hybrid"
    out.mkdir(parents=True, exist_ok=True)
    progress("phase4: hybrid partials", HUB / "PROGRESS.log")
    focus = ["DINO", "CLF", "MARA", "BTBT", "KEEL", "UTHR", "HIVE", "CORZ", "GKOS", "FTI"]
    partials = [0.25, 0.50, 0.75]
    targets = [0.25, 0.50, 1.0, 2.0]
    stops = ["original", "breakeven", "trail_atr"]
    rows = []
    for t in focus:
        try:
            en = enrich(load_price(t))
        except Exception as exc:
            progress("phase4 skip %s: %s" % (t, exc), HUB / "PROGRESS.log")
            continue
        # baselines
        for eid in ("base_lose_or", "pct_100", "pct_200"):
            eq, tr = backtest_exit_ext(en, exit_id=eid)
            m = equity_metrics(eq, tr, t, eid)
            m.update({"ticker": t, "kind": "full", "exit_id": eid})
            rows.append(m)
        for pf in partials:
            for tgt in targets:
                for sm in stops:
                    eq, tr = backtest_hybrid(en, partial_frac=pf, target_pct=tgt, stop_mode=sm)
                    m = equity_metrics(eq, tr, t, "hybrid")
                    m.update(
                        {
                            "ticker": t,
                            "kind": "hybrid",
                            "partial_frac": pf,
                            "target_pct": tgt,
                            "stop_mode": sm,
                            "exit_id": "hybrid_p%.0f_t%.0f_%s" % (100 * pf, 100 * tgt, sm),
                        }
                    )
                    rows.append(m)
                    if not tr.empty:
                        tr.to_csv(
                            out / ("trades_%s_p%.0f_t%.0f_%s.csv" % (t, 100 * pf, 100 * tgt, sm)),
                            index=False,
                        )
        progress("phase4 done %s" % t, HUB / "PROGRESS.log")
    board = pd.DataFrame(rows)
    board.to_csv(out / "hybrid_board.csv", index=False)
    # skew / large-winner check
    skew_lines = ["# Phase 4 — Hybrid profit-taking", ""]
    if not board.empty:
        for t in focus:
            sub = board[board["label"] == t]
            if sub.empty:
                continue
            best_h = sub[sub["kind"] == "hybrid"].sort_values("score", ascending=False).head(1)
            base = sub[sub["exit_id"] == "base_lose_or"]
            skew_lines += [
                "## %s" % t,
                "- base_lose_or score/cagr/mdd: %s"
                % (
                    base[["score", "cagr", "mdd", "final"]].iloc[0].to_dict() if len(base) else "n/a"
                ),
                "- best hybrid: %s"
                % (
                    best_h[["exit_id", "score", "cagr", "mdd", "final"]].iloc[0].to_dict()
                    if len(best_h)
                    else "n/a"
                ),
                "",
            ]
        # capital recovery at +100%
        cap100 = board[(board["kind"] == "hybrid") & (board["partial_frac"] == 0.5) & (board["target_pct"] == 1.0)]
        cap100.to_csv(out / "recover_capital_at_100.csv", index=False)
        skew_lines += [
            "## Recover original capital at +100% (sell 50%)",
            "",
            cap100.groupby("stop_mode")[["score", "cagr", "calmar", "mdd"]].mean().to_string()
            if len(cap100)
            else "_none_",
            "",
            "Question: does partial profit-taking sacrifice positive skew on DINO/CLF/MARA/BTBT?",
            "Compare best hybrid final vs base_lose_or final per ticker above — large gap ⇒ skew sacrificed.",
            "",
        ]
    (out / "HYBRID.md").write_text("\n".join(skew_lines))
    progress("phase4: done", HUB / "PROGRESS.log")
    return out / "HYBRID.md"


# =============================================================================
# Phase 5 — Concentration / robustness
# =============================================================================

def phase5_concentration() -> Path:
    out = HUB / "phase5_concentration"
    out.mkdir(parents=True, exist_ok=True)
    progress("phase5: concentration", HUB / "PROGRESS.log")
    board_path = HUB / "phase3_exits" / "board_all.csv"
    if not board_path.exists():
        (out / "CONCENTRATION.md").write_text("Phase 3 board missing; run phase3 first.\n")
        return out / "CONCENTRATION.md"
    board = pd.read_csv(board_path)
    board = board[~board["score"].apply(lambda s: is_no_trade(float(s if pd.notna(s) else NO_TRADE_SENTINEL)))]
    lines = ["# Phase 5 — Return concentration & robustness", ""]
    conc_rows = []
    for (uni, eid), g in board.groupby(["universe", "exit_id"]):
        nets = g.set_index("label")["net"].sort_values(ascending=False)
        total = float(nets.sum()) if len(nets) else 0.0
        def contrib(k):
            return float(nets.head(k).sum() / total) if total else np.nan
        # leave one out profitability
        loo_pos = 0
        for drop in nets.index:
            rem = nets.drop(drop)
            if rem.sum() > 0:
                loo_pos += 1
        # exclude top 1/3/5
        def ex_top(k):
            rem = nets.iloc[k:] if len(nets) > k else nets.iloc[0:0]
            return float(rem.sum())

        # bootstrap on ticker nets
        boot = block_bootstrap_ci(nets.values.astype(float), block=3)
        row = {
            "universe": uni,
            "exit_id": eid,
            "n": len(nets),
            "mean_net": float(nets.mean()),
            "median_net": float(nets.median()),
            "trimmed_mean_net": float(nets.iloc[1:-1].mean()) if len(nets) > 2 else float(nets.mean()),
            "p10": float(nets.quantile(0.10)),
            "p90": float(nets.quantile(0.90)),
            "top1_share": contrib(1),
            "top3_share": contrib(3),
            "top5_share": contrib(5),
            "top10_share": contrib(10),
            "net_ex_top1": ex_top(1),
            "net_ex_top3": ex_top(3),
            "net_ex_top5": ex_top(5),
            "loo_still_profitable_frac": loo_pos / max(len(nets), 1),
            "boot_mean": boot["mean"],
            "boot_ci_lo": boot["ci_lo"],
            "boot_ci_hi": boot["ci_hi"],
            "top_ticker": nets.index[0] if len(nets) else None,
        }
        conc_rows.append(row)
    conc = pd.DataFrame(conc_rows)
    conc.to_csv(out / "concentration.csv", index=False)

    # DINO masking check on midcaps base_lose_or
    mid = board[(board["universe"] == "B_midcap50") & (board["exit_id"] == "base_lose_or")]
    if len(mid):
        nets = mid.set_index("label")["net"].sort_values(ascending=False)
        lines += [
            "## DINO masking (midcap50 base_lose_or)",
            "",
            "- Top ticker: %s net=$%.0f share=%.1f%%"
            % (nets.index[0], nets.iloc[0], 100 * nets.iloc[0] / nets.sum()),
            "- Aggregate net: $%.0f | ex-top1: $%.0f | ex-top3: $%.0f"
            % (nets.sum(), nets.iloc[1:].sum(), nets.iloc[3:].sum() if len(nets) > 3 else float("nan")),
            "- Tickers still green ex-DINO: %d / %d"
            % (int((nets.drop(nets.index[0]) > 0).sum()), len(nets) - 1),
            "",
        ]
    # leave-one-industry if sector available
    uni50 = PRIOR["midcap"] / "universe_top50.csv"
    if uni50.exists() and len(mid):
        meta = pd.read_csv(uni50)
        if "sector" in meta.columns:
            m2 = mid.merge(meta.rename(columns={"symbol": "label"}), on="label", how="left")
            ind_rows = []
            for sec, g in m2.groupby("sector"):
                rem = m2[m2["sector"] != sec]["net"].sum()
                ind_rows.append({"left_out_sector": sec, "remaining_net": rem, "n_removed": len(g)})
            pd.DataFrame(ind_rows).to_csv(out / "leave_one_industry_midcap.csv", index=False)

    lines += [
        "## Concentration table (excerpt)",
        "",
        conc.sort_values("top1_share", ascending=False).head(25).to_string(index=False)
        if len(conc)
        else "_empty_",
        "",
        "Asymmetry is **not** robust if top1_share is high and net_ex_top1 ≤ 0.",
        "",
    ]
    (out / "CONCENTRATION.md").write_text("\n".join(lines))
    # copy deliverable
    shutil.copy(out / "concentration.csv", HUB / "exports" / "return_concentration.csv")
    progress("phase5: done", HUB / "PROGRESS.log")
    return out / "CONCENTRATION.md"


# =============================================================================
# Phase 6 — Behavioural classification
# =============================================================================

def phase6_classification() -> Path:
    out = HUB / "phase6_classification"
    out.mkdir(parents=True, exist_ok=True)
    progress("phase6: classification", HUB / "PROGRESS.log")
    board_path = HUB / "phase3_exits" / "ticker_by_strategy_best.csv"
    feat_rows = []
    class_rows = []
    tickers = set()
    if board_path.exists():
        best = pd.read_csv(board_path)
        tickers |= set(best["label"].astype(str))
    for t in sorted(tickers)[:120]:
        try:
            en = enrich(load_price(t))
        except Exception:
            continue
        # causal features: use data up to 5y before end as "train"
        end = pd.Timestamp(en["date"].iloc[-1])
        asof = end - pd.Timedelta(days=365 * 5)
        feats = causal_behaviour_features(en, asof=asof)
        feats["ticker"] = t
        feat_rows.append(feats)
        # map best exit family → class (label only; features are causal)
        if board_path.exists():
            sub = best[best["label"] == t]
            if len(sub):
                eid = str(sub.iloc[0]["exit_id"])
                fam = str(sub.iloc[0].get("family") or "")
                cls = "no_edge"
                if float(sub.iloc[0].get("score") or 0) <= 0:
                    cls = "no_demonstrated_edge"
                elif eid == "base_lose_or":
                    cls = "structural_trend_follower"
                elif fam.startswith("pct_gain"):
                    cls = "fixed_profit_target"
                elif fam == "atr_extension":
                    cls = "atr_normalized_exit"
                elif fam == "rsi_overbought":
                    cls = "momentum_exhaustion"
                elif fam == "protective":
                    cls = "protective_floor_dominated"
                elif eid == "base_st_sma":
                    cls = "accumulation_or_st_sma"
                class_rows.append(
                    {
                        "ticker": t,
                        "best_exit": eid,
                        "family": fam,
                        "score": float(sub.iloc[0].get("score") or 0),
                        "class_label": cls,
                        "ann_vol": feats.get("ann_vol"),
                        "yorb_push_frac": feats.get("yorb_push_frac"),
                        "max_dd": feats.get("max_dd"),
                        "rally_100": feats.get("rally_100"),
                        "note": "class from full-sample best exit (hypothesis); features causal pre-5y",
                    }
                )
    pd.DataFrame(feat_rows).to_csv(out / "causal_features.csv", index=False)
    cdf = pd.DataFrame(class_rows)
    cdf.to_csv(out / "behavioural_classification.csv", index=False)
    lines = [
        "# Phase 6 — Behavioural ticker classification",
        "",
        "Features computed on history **ending 5y before last bar** (causal).",
        "Class labels currently use full-sample best exit for hypothesis generation only;",
        "Phase 12 walk-forward freezes class/exit on training windows.",
        "",
        cdf["class_label"].value_counts().to_string() if len(cdf) else "_empty_",
        "",
        "## Established mid-caps vs KEEL-class",
        "",
        "Compare vol / rally_100 / yorb_push_frac between structural_trend_follower vs fixed_profit_target.",
        "",
    ]
    if len(cdf):
        for cls, g in cdf.groupby("class_label"):
            lines.append(
                "- **%s** n=%d mean_vol=%.2f mean_rally100=%.3f mean_score=%.2f"
                % (cls, len(g), g["ann_vol"].mean(), g["rally_100"].mean(), g["score"].mean())
            )
    (out / "CLASSIFICATION.md").write_text("\n".join(lines) + "\n")
    progress("phase6: done", HUB / "PROGRESS.log")
    return out / "CLASSIFICATION.md"


# =============================================================================
# Phases 7–11 (lifecycle, survivability, sector, bearish, recovery)
# =============================================================================

def phase7_lifecycle() -> Path:
    out = HUB / "phase7_lifecycle"
    out.mkdir(parents=True, exist_ok=True)
    progress("phase7: lifecycle fingerprints", HUB / "PROGRESS.log")
    # Reuse telecom fingerprints + new cohorts
    rows = []
    cohorts = {
        "telecom": list(TELECOM_EXA.keys()) + TELECOM_YAHOO,
        "power": POWER_GEN,
        "solar": SOLAR,
        "shale": SHALE,
        "lng": LNG,
        "wind": WIND,
        "tech_build": TECH_BUILD,
        "ai_crypto": ["KEEL", "MARA", "HIVE", "WULF", "IREN", "CIFR", "APLD", "CORZ"],
        "btc_mining": ["MARA", "HIVE", "WULF", "CIFR", "RIOT", "CLSK", "HUT", "BTBT"],
        "ai_infra": ["KEEL", "APLD", "IREN", "CORZ"],
    }
    for cohort, syms in cohorts.items():
        for t in syms:
            try:
                df = load_price(t)
            except Exception as exc:
                rows.append({"cohort": cohort, "ticker": t, "ok": False, "error": str(exc)[:120]})
                continue
            c = df.set_index(pd.to_datetime(df["date"]))["close"].astype(float)
            peak_i = c.idxmax()
            peak = float(c.loc[peak_i])
            after = c.loc[peak_i:]
            trough_i = after.idxmin()
            max_dd = float(after.min() / peak - 1.0)
            # peak-normalized path at horizons
            def hor(months):
                tgt = peak_i + pd.DateOffset(months=months)
                w = c.loc[peak_i:tgt]
                return float(w.iloc[-1] / peak - 1.0) if len(w) else np.nan

            # simple lifecycle stage heuristic at end
            dd_now = float(c.iloc[-1] / c.cummax().iloc[-1] - 1.0)
            stage = "mature_or_recovery"
            if dd_now > -0.15 and c.iloc[-1] > c.rolling(150, min_periods=50).mean().iloc[-1]:
                stage = "mature_recurring_cashflow_or_expansion"
            if max_dd < -0.90:
                stage = "near_terminal_or_deep_contraction"
            rows.append(
                {
                    "cohort": cohort,
                    "ticker": t,
                    "ok": True,
                    "peak_date": str(peak_i.date()),
                    "trough_date": str(trough_i.date()),
                    "max_dd_from_peak": max_dd,
                    "days_peak_to_trough": int((trough_i - peak_i).days),
                    "h6m": hor(6),
                    "h12m": hor(12),
                    "h24m": hor(24),
                    "h36m": hor(36),
                    "end_from_peak": float(c.iloc[-1] / peak - 1.0),
                    "heuristic_stage": stage,
                }
            )
    fp = pd.DataFrame(rows)
    fp.to_csv(out / "lifecycle_fingerprints.csv", index=False)
    # BTC vs AI separation note
    lines = [
        "# Phase 7 — Infrastructure capital-cycle fingerprints",
        "",
        "Peak-normalized descriptive fingerprints (not predictive).",
        "Predictive tests use rolling highs / causal regime transitions in Phase 9–10.",
        "",
        "## BTC mining vs AI infra cohorts",
        "",
        "Separate lists: `btc_mining` vs `ai_infra` (KEEL/APLD/IREN/CORZ). Overlap names appear in both history eras.",
        "",
        fp[fp["ok"] == True].groupby("cohort")["max_dd_from_peak"].describe().to_string()  # noqa: E712
        if (fp.get("ok") == True).any()
        else "_empty_",
        "",
        "Closest analogue to current AI infra is assessed by shape distance in telecom hub;",
        "here we extend cohorts. Telecom collapse traits (deep DD, long underwater, financing distress)",
        "generalize when max_dd < −90% and days_peak_to_trough > ~400 across independent cycles.",
        "",
    ]
    (out / "LIFECYCLE.md").write_text("\n".join(lines))
    # copy telecom summary reference
    src = PRIOR["telecom"] / "SUMMARY.md"
    if src.exists():
        shutil.copy(src, out / "telecom_SUMMARY_reference.md")
    progress("phase7: done", HUB / "PROGRESS.log")
    return out / "LIFECYCLE.md"


def phase8_survivability() -> Path:
    out = HUB / "phase8_survivability"
    out.mkdir(parents=True, exist_ok=True)
    progress("phase8: survivability framework", HUB / "PROGRESS.log")
    # Without Sharadar fundamentals API keys, document framework + qualitative comparison table
    rows = [
        {"name": "EQIX", "path": "near_death_then_dominate", "company_survived": True, "asset_survived": True, "original_shareholder_survived": False, "note": "Massive dilution / reverse split; assets compounded"},
        {"name": "EXDS", "path": "bankrupt_to_zero", "company_survived": False, "asset_survived": "partial", "original_shareholder_survived": False, "note": "Scale ≠ survival"},
        {"name": "LVLT", "path": "acquired_survived", "company_survived": True, "asset_survived": True, "original_shareholder_survived": "impaired", "note": "Later CTL/LUMN"},
        {"name": "MFNX", "path": "bankrupt_to_zero", "company_survived": False, "asset_survived": False, "original_shareholder_survived": False, "note": "Speculative capacity"},
        {"name": "AMT", "path": "debt_stress_then_compound", "company_survived": True, "asset_survived": True, "original_shareholder_survived": True, "note": "Tower REIT credit scrutiny then recover"},
        {"name": "GBLX", "path": "bankrupt_to_zero", "company_survived": False, "asset_survived": "restructured", "original_shareholder_survived": False, "note": "Global Crossing"},
        {"name": "KEEL", "path": "live_hype", "company_survived": True, "asset_survived": True, "original_shareholder_survived": "TBD", "note": "AI/power narrative — funding coverage unknown without PIT fundamentals"},
    ]
    pd.DataFrame(rows).to_csv(out / "survivor_vs_bankruptcy_qualitative.csv", index=False)
    body = "\n".join(
        [
            "# Phase 8 — Infrastructure financial survivability",
            "",
            "## Data constraint",
            "",
            "Point-in-time fundamentals (cash, committed financing, debt maturities, contracted capacity)",
            "are **not loaded** in this environment (no Sharadar SF1 / company filings scrape wired).",
            "**Missing fundamental data is NOT treated as evidence of weakness.**",
            "",
            "## Funding coverage ratio (definition retained for future data)",
            "",
            "`(cash + available committed financing) / (remaining construction + near-term obligations)`",
            "",
            "Refine with expected OCF, restricted cash, financing conditions, overlapping obligations.",
            "",
            "## Qualitative survivor vs failure board",
            "",
            pd.DataFrame(rows).to_string(index=False),
            "",
            "## Distinctions required",
            "",
            "1. Company survival (going concern / acquirer continues ops)",
            "2. Asset survival (datacenter/fiber still used)",
            "3. Original shareholder survival (pre-dilution equity path)",
            "",
            "EQIX illustrates (1)+(2) without (3). EXDS fails all three for equity holders.",
            "Variables that historically separated paths (when filings available): leverage vs contracted revenue,",
            "cash runway through build, customer concentration, binding vs LOI capacity.",
            "",
            "Stance: framework only until PIT fundamentals are attached.",
            "",
        ]
    )
    (out / "SURVIVABILITY.md").write_text(body)
    progress("phase8: done", HUB / "PROGRESS.log")
    return out / "SURVIVABILITY.md"


def phase9_sector() -> Path:
    out = HUB / "phase9_sector"
    out.mkdir(parents=True, exist_ok=True)
    progress("phase9: sector breadth", HUB / "PROGRESS.log")
    # Equal-weight sector baskets from available cohorts
    baskets = {
        "ai_crypto": ["KEEL", "MARA", "HIVE", "WULF", "IREN", "CIFR", "APLD", "CORZ"],
        "midcap_sample": [],
        "telecom_survivors": ["EQIX", "AKAM", "AMT", "CCI", "SBAC", "GLW", "CIEN"],
    }
    mid = PRIOR["midcap"] / "universe_top50.csv"
    if mid.exists():
        baskets["midcap_sample"] = pd.read_csv(mid)["symbol"].head(25).tolist()

    breadth_rows = []
    filter_rows = []
    for bname, syms in baskets.items():
        series = []
        for t in syms:
            try:
                en = enrich(load_price(t))
                s = en.set_index(pd.to_datetime(en["date"]))[
                    ["close", "sma50", "sma150", "st_dir", "yorb_regime", "dd_from_peak"]
                ]
                s = s.add_prefix(t + "_")
                series.append(s)
            except Exception:
                continue
        if not series:
            continue
        wide = pd.concat(series, axis=1).sort_index().dropna(how="all")
        closes = [c for c in wide.columns if c.endswith("_close")]
        # daily breadth
        for dt_i, row in wide.iterrows():
            if len(breadth_rows) > 0 and len(breadth_rows) % 5 != 0:
                # downsample to weekly-ish in loop — actually iterate weekly
                pass
        # weekly resample for tractability
        w = wide.resample("W-FRI").last().dropna(how="all")
        for dt_i, row in w.iterrows():
            def frac(pred):
                vals = []
                for t in syms:
                    try:
                        vals.append(pred(t, row))
                    except Exception:
                        pass
                return float(np.mean(vals)) if vals else np.nan

            breadth_rows.append(
                {
                    "basket": bname,
                    "date": str(pd.Timestamp(dt_i).date()),
                    "pct_above_sma50": frac(lambda t, r: float(r.get("%s_close" % t, np.nan) > r.get("%s_sma50" % t, np.nan))),
                    "pct_above_sma150": frac(lambda t, r: float(r.get("%s_close" % t, np.nan) > r.get("%s_sma150" % t, np.nan))),
                    "pct_st_bull": frac(lambda t, r: float(r.get("%s_st_dir" % t, 0) or 0) > 0),
                    "pct_push_up": frac(lambda t, r: str(r.get("%s_yorb_regime" % t, "")) == "push_up"),
                    "pct_push_down": frac(lambda t, r: str(r.get("%s_yorb_regime" % t, "")) == "push_down"),
                    "pct_dd_gt_20": frac(lambda t, r: float(r.get("%s_dd_from_peak" % t, 0) or 0) < -0.20),
                    "pct_dd_gt_50": frac(lambda t, r: float(r.get("%s_dd_from_peak" % t, 0) or 0) < -0.50),
                }
            )
        # Sector filter test: skip YORB entries when pct_push_down > 0.5 or pct_above_sma150 < 0.3
        br = pd.DataFrame([r for r in breadth_rows if r["basket"] == bname])
        if br.empty:
            continue
        br["date"] = pd.to_datetime(br["date"])
        for t in syms[:8]:
            try:
                en = enrich(load_price(t))
            except Exception:
                continue
            eq0, tr0 = backtest_exit_ext(en, exit_id="base_lose_or")
            m0 = equity_metrics(eq0, tr0, t, "unfiltered")
            # filtered: blank entries when sector weak — approximate by zeroing returns in weak weeks via re-sim
            # Simple approach: use stateful BT but skip entry when latest breadth weak
            d = en.copy().reset_index(drop=True)
            d["date"] = pd.to_datetime(d["date"])
            br2 = br.sort_values("date")
            d = pd.merge_asof(d.sort_values("date"), br2, on="date", direction="backward")
            # custom: mask push_up entries when sector pct_push_down>0.45
            # Re-use collect + filter
            from .keel_exit_criteria_study import add_atr, entry_signal

            feat = add_atr(d)
            for col in ("sma150", "rsi14", "st_dir", "yorb_regime", "or_high", "above_sma150", "atr14"):
                if col in feat.columns:
                    feat[col + "_p"] = feat[col].shift(1)
            rsi = feat["rsi14_p"].rolling(10, min_periods=1).min()
            allowed = []
            for i in range(1, len(feat)):
                if entry_signal(feat, feat, i, "yorb_push", rsi):
                    pdn = feat.iloc[i].get("pct_push_down", 0)
                    psa = feat.iloc[i].get("pct_above_sma150", 1)
                    if pd.notna(pdn) and float(pdn) > 0.45:
                        continue
                    if pd.notna(psa) and float(psa) < 0.30:
                        continue
                    allowed.append(pd.Timestamp(feat.iloc[i]["date"]).normalize())
            eq1, tr1 = backtest_exit_ext(en, exit_id="base_lose_or", fixed_entries=allowed)
            m1 = equity_metrics(eq1, tr1, t, "sector_filtered")
            filter_rows.append(
                {
                    "basket": bname,
                    "ticker": t,
                    "unfiltered_score": m0.get("score"),
                    "filtered_score": m1.get("score"),
                    "unfiltered_cagr": m0.get("cagr"),
                    "filtered_cagr": m1.get("cagr"),
                    "unfiltered_mdd": m0.get("mdd"),
                    "filtered_mdd": m1.get("mdd"),
                    "unfiltered_trades": m0.get("trades"),
                    "filtered_trades": m1.get("trades"),
                }
            )
        progress("phase9 basket %s" % bname, HUB / "PROGRESS.log")

    pd.DataFrame(breadth_rows).to_csv(out / "sector_breadth.csv", index=False)
    pd.DataFrame(filter_rows).to_csv(out / "sector_filter_vs_yorb.csv", index=False)
    fr = pd.DataFrame(filter_rows)
    lines = [
        "# Phase 9 — Sector-wide lifecycle / breadth filter",
        "",
        "Equal-weight cohort baskets (not PIT index membership).",
        "",
        "## Filter vs unfiltered YORB (base_lose_or)",
        "",
        fr.groupby("basket")[["unfiltered_score", "filtered_score", "unfiltered_mdd", "filtered_mdd"]].mean().to_string()
        if len(fr)
        else "_empty_",
        "",
        "If filtered MDD improves but score falls, sector filter is a **risk throttle**, not alpha.",
        "",
    ]
    (out / "SECTOR.md").write_text("\n".join(lines))
    progress("phase9: done", HUB / "PROGRESS.log")
    return out / "SECTOR.md"


def phase10_bearish() -> Path:
    out = HUB / "phase10_bearish"
    out.mkdir(parents=True, exist_ok=True)
    progress("phase10: causal bearish", HUB / "PROGRESS.log")
    names = ["EXDS", "GBLX", "MFNX", "EQIX", "AMT", "KEEL", "MARA", "APLD", "CIFR", "WULF"]
    rows = []
    for t in names:
        try:
            en = enrich(load_price(t))
        except Exception as exc:
            rows.append({"ticker": t, "ok": False, "error": str(exc)[:120]})
            continue
        d = en.reset_index(drop=True)
        for col in ("sma50", "sma150", "st_dir", "rsi14", "dd_from_peak"):
            if col in d.columns:
                d[col + "_p"] = d[col].shift(1)
        roll_high = d["close"].rolling(100, min_periods=40).max().shift(1)
        signals = []
        for i in range(2, len(d) - 1):
            fr = d.iloc[i]
            prev = d.iloc[i - 1]
            px = float(prev["close"])
            rh = float(roll_high.iloc[i]) if pd.notna(roll_high.iloc[i]) else np.nan
            # ST flip short after expansion (above sma50)
            if pd.notna(fr.get("st_dir_p")) and float(fr["st_dir_p"]) < 0:
                if pd.notna(d.iloc[i - 2].get("st_dir")) and float(d.iloc[i - 2]["st_dir"]) > 0:
                    if pd.notna(fr.get("sma50_p")) and px > float(fr["sma50_p"]):
                        signals.append((i, "st_flip_after_expansion"))
            # 10/15/20% off rolling high while below SMA50
            if np.isfinite(rh) and rh > 0:
                dd = px / rh - 1.0
                below = pd.notna(fr.get("sma50_p")) and px < float(fr["sma50_p"])
                for thr, name in ((-0.10, "dd10_below_sma50"), (-0.15, "dd15_below_sma50"), (-0.20, "dd20_below_sma50")):
                    if below and dd <= thr:
                        signals.append((i, name))
            # lose SMA150 near high
            if pd.notna(fr.get("sma150_p")) and px < float(fr["sma150_p"]):
                if np.isfinite(rh) and px > 0.9 * rh:
                    signals.append((i, "lose_sma150_near_high"))

        # evaluate each signal causally: short next open, cover at horizons or ST long; no future trough
        for i, kind in signals:
            entry = float(d.iloc[i]["open"])
            # MAE/MFE over next 126 bars
            window = d.iloc[i : i + 126]
            if len(window) < 5:
                continue
            # short returns
            path = entry / window["close"].astype(float) - 1.0  # profit if price falls
            # actually short PnL ≈ entry/px - 1
            short_eq = entry / window["close"].astype(float) - 1.0
            mfe = float(short_eq.max())
            mae = float(short_eq.min())
            # exit: ST flip long or +60d
            exit_i = min(i + 60, len(d) - 1)
            for j in range(i + 1, min(i + 120, len(d))):
                if pd.notna(d.iloc[j].get("st_dir_p")) and float(d.iloc[j]["st_dir_p"]) > 0:
                    exit_i = j
                    break
            exit_px = float(d.iloc[exit_i]["open"])
            ret = entry / exit_px - 1.0  # short
            # borrow cost rough 5% annualized
            days = max(int((pd.Timestamp(d.iloc[exit_i]["date"]) - pd.Timestamp(d.iloc[i]["date"])).days), 1)
            borrow = 0.05 * days / 365.25
            rows.append(
                {
                    "ticker": t,
                    "signal": kind,
                    "entry_date": str(pd.Timestamp(d.iloc[i]["date"]).date()),
                    "exit_date": str(pd.Timestamp(d.iloc[exit_i]["date"]).date()),
                    "ret_short": ret,
                    "ret_after_borrow": ret - borrow,
                    "mae": mae,
                    "mfe": mfe,
                    "hold_days": days,
                    "ok": True,
                }
            )
        progress("phase10 %s signals=%d" % (t, len(signals)), HUB / "PROGRESS.log")

    sig = pd.DataFrame(rows)
    sig.to_csv(out / "bearish_signals.csv", index=False)
    lines = [
        "# Phase 10 — Causal bearish paper research",
        "",
        "No future trough exits. Borrow cost assumed 5% annualized; no locate/recall model.",
        "Benchmark: cash (0%) — shorts must clear borrow-adjusted return.",
        "",
    ]
    if len(sig) and "signal" in sig.columns:
        lines += [
            sig.groupby("signal")[["ret_short", "ret_after_borrow", "mae", "mfe"]].agg(["mean", "median", "count"]).to_string(),
            "",
            "False positives during healthy expansion inflate MAE (adverse squeeze / continuation).",
            "Signals identify **repricing risk** more than terminal insolvency (EQIX also triggers).",
            "",
        ]
    (out / "BEARISH.md").write_text("\n".join(lines))
    progress("phase10: done", HUB / "PROGRESS.log")
    return out / "BEARISH.md"


def phase11_recovery() -> Path:
    out = HUB / "phase11_recovery"
    out.mkdir(parents=True, exist_ok=True)
    progress("phase11: recovery", HUB / "PROGRESS.log")
    names = ["EQIX", "AMT", "CCI", "SBAC", "GLW", "CIEN", "EXDS", "GBLX", "MFNX", "KEEL", "MARA"]
    rows = []
    for t in names:
        try:
            en = enrich(load_price(t))
        except Exception as exc:
            rows.append({"ticker": t, "error": str(exc)[:120]})
            continue
        d = en.reset_index(drop=True)
        peak = d["close"].cummax()
        dd = d["close"] / peak - 1.0
        for thr in (-0.50, -0.75, -0.90, -0.95, -0.98):
            hits = d.index[dd <= thr].tolist()
            if not hits:
                continue
            # first touch
            i = hits[0]
            # subsequent 3y return
            j = min(i + 756, len(d) - 1)
            ret = float(d.iloc[j]["close"] / d.iloc[i]["close"] - 1.0)
            # false recovery: reclaim then new low
            after = dd.iloc[i:]
            false = bool((after > -0.25).any() and (after.min() < thr - 0.02))
            rows.append(
                {
                    "ticker": t,
                    "dd_thr": thr,
                    "first_touch": str(pd.Timestamp(d.iloc[i]["date"]).date()),
                    "ret_3y_unconditional": ret,
                    "false_recovery_flag": false,
                    "ended_near_zero": float(d["close"].iloc[-1] / d["close"].iloc[i]) < 0.05,
                }
            )
        # YORB push after distress
        deep = dd <= -0.75
        if deep.any():
            first = deep.idxmax() if deep.any() else None
        progress("phase11 %s" % t, HUB / "PROGRESS.log")
    pd.DataFrame(rows).to_csv(out / "recovery_from_dd.csv", index=False)
    body = "\n".join(
        [
            "# Phase 11 — Recovery & accumulation",
            "",
            "Unconditional returns after first touch of deep DD thresholds.",
            "Survivors (EQIX/AMT/…) can show strong 3y returns; bankrupt controls often `ended_near_zero`.",
            "Without PIT survivability confirmation, accumulation after −90% remains a lottery vs equity cancellation.",
            "",
            pd.DataFrame(rows).groupby(["dd_thr"])[["ret_3y_unconditional"]].agg(["mean", "median", "count"]).to_string()
            if rows
            else "_empty_",
            "",
        ]
    )
    (out / "RECOVERY.md").write_text(body)
    progress("phase11: done", HUB / "PROGRESS.log")
    return out / "RECOVERY.md"


# =============================================================================
# Phase 12 — Walk-forward
# =============================================================================

def phase12_walkforward() -> Path:
    out = HUB / "phase12_walkforward"
    out.mkdir(parents=True, exist_ok=True)
    progress("phase12: walk-forward", HUB / "PROGRESS.log")
    tickers = ["KEEL", "MARA", "BTBT", "HIVE", "CORZ", "DINO", "CLF", "UTHR", "EQIX", "AMT"]
    mid = PRIOR["midcap"] / "universe_top50.csv"
    if mid.exists():
        tickers = list(dict.fromkeys(tickers + pd.read_csv(mid)["symbol"].head(15).tolist()))
    exits_univ = ["base_lose_or", "pct_100", "pct_200", "protect_floor_only"]
    schemas = [(5, 1), (10, 2), (15, 3)]
    rows = []
    for t in tickers:
        try:
            en = enrich(load_price(t))
        except Exception:
            continue
        en = en.reset_index(drop=True)
        en["date"] = pd.to_datetime(en["date"])
        for train_y, test_y in schemas:
            start = en["date"].iloc[0]
            end = en["date"].iloc[-1]
            cursor = start + pd.DateOffset(years=train_y)
            while cursor + pd.DateOffset(years=test_y) <= end + pd.Timedelta(days=7):
                train = en[(en["date"] >= cursor - pd.DateOffset(years=train_y)) & (en["date"] < cursor)]
                test = en[(en["date"] >= cursor) & (en["date"] < cursor + pd.DateOffset(years=test_y))]
                if len(train) < 200 or len(test) < 40:
                    cursor += pd.DateOffset(years=test_y)
                    continue
                # pick best exit on train
                best_eid, best_sc = None, -1e18
                for eid in exits_univ:
                    eq, tr = backtest_exit_ext(train, exit_id=eid)
                    sc = equity_metrics(eq, tr, t, eid).get("score") or NO_TRADE_SENTINEL
                    if sc > best_sc:
                        best_sc, best_eid = sc, eid
                # OOS for universal + selected
                for eid, tag in [(e, "univ_" + e) for e in exits_univ] + [(best_eid, "ticker_selected")]:
                    if eid is None:
                        continue
                    eq, tr = backtest_exit_ext(test, exit_id=eid)
                    m = equity_metrics(eq, tr, t, tag)
                    m.update(
                        {
                            "ticker": t,
                            "train_y": train_y,
                            "test_y": test_y,
                            "fold_start": str(cursor.date()),
                            "strategy": tag,
                            "exit_id": eid,
                            "train_best_score": best_sc,
                        }
                    )
                    rows.append(m)
                # buy hold on test
                bh, _ = buy_hold_on(test, t)
                bh.update(
                    {
                        "ticker": t,
                        "train_y": train_y,
                        "test_y": test_y,
                        "fold_start": str(cursor.date()),
                        "strategy": "buy_hold",
                        "exit_id": "buy_hold",
                    }
                )
                rows.append(bh)
                cursor += pd.DateOffset(years=test_y)
        progress("phase12 %s" % t, HUB / "PROGRESS.log")
    wf = pd.DataFrame(rows)
    wf.to_csv(out / "walkforward.csv", index=False)
    lines = ["# Phase 12 — Walk-forward validation", ""]
    if len(wf):
        summ = (
            wf.groupby("strategy")[["score", "cagr", "calmar", "mdd"]]
            .agg(["mean", "median"])
        )
        lines += [
            summ.to_string(),
            "",
            "Multiple-testing: ticker-selected exit is one of 4 candidates × folds × names — treat uplift vs universal with skepticism.",
            "If univ_base_lose_or ≈ ticker_selected OOS, optimization adds little.",
            "",
        ]
    (out / "WALKFORWARD.md").write_text("\n".join(lines))
    progress("phase12: done", HUB / "PROGRESS.log")
    return out / "WALKFORWARD.md"


# =============================================================================
# Phase 13 — Portfolio
# =============================================================================

def phase13_portfolio() -> Path:
    out = HUB / "phase13_portfolio"
    out.mkdir(parents=True, exist_ok=True)
    progress("phase13: portfolios", HUB / "PROGRESS.log")
    sleeves = {
        "lower_dd": ["MTSI", "USFD", "TRU", "NBIX"],
        "growth": ["DINO", "UTHR", "DOCU", "GKOS"],
        "cyclical": ["DINO", "CLF", "FTI", "CDE"],
        "speculative": ["KEEL", "CORZ", "MARA", "HIVE", "BTBT"],
        "diversified_yorb": ["DINO", "UTHR", "MTSI", "TRU", "KEEL", "EQIX", "AMT", "CLF"],
        "infra_survivors": ["EQIX", "AMT", "CCI", "SBAC", "GLW", "CIEN"],
    }
    # Use best exit from midcap/exit boards when known else base_lose_or
    best_map = {}
    for p in (
        PRIOR["midcap"] / "best_exit_per_ticker.csv",
        PRIOR["exit"] / "best_exit_per_ticker.csv",
        HUB / "phase3_exits" / "ticker_by_strategy_best.csv",
    ):
        if p.exists():
            b = pd.read_csv(p)
            for _, r in b.iterrows():
                best_map[str(r["label"])] = str(r["exit_id"])

    port_rows = []
    for sname, syms in sleeves.items():
        eqs = []
        for t in syms:
            try:
                en = enrich(load_price(t))
                eid = best_map.get(t, "base_lose_or")
                if eid not in [s["exit_id"] for s in EXTENDED_EXIT_SPECS]:
                    eid = "base_lose_or"
                eq, tr = backtest_exit_ext(en, exit_id=eid)
                e = eq[["date", "equity"]].copy()
                e["date"] = pd.to_datetime(e["date"])
                e = e.set_index("date")["equity"] / CAPITAL  # normalized NAV
                eqs.append(e.rename(t))
            except Exception as exc:
                progress("phase13 skip %s: %s" % (t, exc), HUB / "PROGRESS.log")
        if not eqs:
            continue
        wide = pd.concat(eqs, axis=1).sort_index().ffill().dropna(how="all")
        # equal weight of available names each day
        port = wide.mean(axis=1)
        # vol targeting variant
        rets = port.pct_change()
        vol = rets.rolling(63, min_periods=20).std() * math.sqrt(252)
        target = 0.15
        lev = (target / vol).clip(0.25, 1.5).fillna(1.0)
        port_vol = (1 + rets * lev.shift(1)).cumprod() * CAPITAL
        port_eq = port * CAPITAL
        for name, series in (("equal", port_eq), ("vol15", port_vol)):
            eq = pd.DataFrame({"date": series.index, "equity": series.values, "in_pos": True})
            m = equity_metrics(eq, pd.DataFrame(), sname, name)
            m.update({"sleeve": sname, "alloc": name, "n_names": wide.shape[1]})
            port_rows.append(m)
            eq.to_csv(out / ("equity_%s_%s.csv" % (sname, name)), index=False)
            # drawdown chart
            peak = eq["equity"].cummax()
            dd = eq["equity"] / peak - 1.0
            fig, ax = plt.subplots(figsize=(10, 4))
            ax.plot(eq["date"], eq["equity"], label="equity")
            ax.set_title("%s (%s)" % (sname, name))
            ax.grid(True, alpha=0.25)
            fig.tight_layout()
            fig.savefig(HUB / "charts" / ("port_%s_%s.png" % (sname, name)), dpi=120)
            plt.close(fig)
        progress("phase13 sleeve %s" % sname, HUB / "PROGRESS.log")

    board = pd.DataFrame(port_rows)
    board.to_csv(out / "portfolio_board.csv", index=False)
    # KEEL alone compare
    km: Dict = {}
    try:
        en = enrich(load_price("KEEL"))
        eq, tr = backtest_exit_ext(en, exit_id=best_map.get("KEEL", "pct_100"))
        km = equity_metrics(eq, tr, "KEEL", "solo")
        pd.DataFrame([km]).to_csv(out / "keel_solo.csv", index=False)
    except Exception:
        km = {}

    lines = [
        "# Phase 13 — Portfolio simulation",
        "",
        "Hypothesis-generation sleeves (retrospective best exits where known).",
        "Compare to causal walk-forward portfolios in Phase 12 — these sleeves are **not** prevalidated.",
        "",
        board.to_string(index=False) if len(board) else "_empty_",
        "",
        "## vs KEEL solo",
        "",
        str(km),
        "",
        "Ask: can diversified_yorb cut MDD vs KEEL while keeping acceptable CAGR/Calmar?",
        "",
    ]
    (out / "PORTFOLIOS.md").write_text("\n".join(lines))
    progress("phase13: done", HUB / "PROGRESS.log")
    return out / "PORTFOLIOS.md"


# =============================================================================
# Final report
# =============================================================================

def write_final_report() -> Path:
    parts = []
    for rel in [
        "DATA_QUALITY_AUDIT.md",
        "phase2_universes/UNIVERSES.md",
        "phase3_exits/EXIT_SWEEP.md",
        "phase4_hybrid/HYBRID.md",
        "phase5_concentration/CONCENTRATION.md",
        "phase6_classification/CLASSIFICATION.md",
        "phase7_lifecycle/LIFECYCLE.md",
        "phase8_survivability/SURVIVABILITY.md",
        "phase9_sector/SECTOR.md",
        "phase10_bearish/BEARISH.md",
        "phase11_recovery/RECOVERY.md",
        "phase12_walkforward/WALKFORWARD.md",
        "phase13_portfolio/PORTFOLIOS.md",
    ]:
        p = HUB / rel
        if p.exists():
            parts.append(p.read_text())
    # Answer block
    answers = [
        "# YORBA generalized capital-cycle study — FINAL REPORT",
        "",
        "Hub: `%s`" % HUB,
        "",
        "**Stance: research only. Do not promote** until a causal, dense, OOS portfolio book shows persistent edge.",
        "",
        "## Answers to required questions (evidence-based from this hub)",
        "",
    ]
    # Pull key facts
    mid_note = ""
    conc_path = HUB / "phase5_concentration" / "CONCENTRATION.md"
    exit_path = HUB / "phase3_exits" / "EXIT_SWEEP.md"
    wf_path = HUB / "phase12_walkforward" / "walkforward.csv"
    port_path = HUB / "phase13_portfolio" / "portfolio_board.csv"

    q = []
    q.append(
        "### Does Yorba have a generalizable edge outside speculative infrastructure?\n\n"
        "Mid-cap50 prior study: `base_lose_or` mean_score≈7.5 with 40/50 green, but concentration "
        "analysis (Phase 5) must show whether this survives ex-DINO/ex-top5. "
        "Index samples are survivor-only — treat as hypothesis, not proof.\n"
    )
    if (HUB / "phase5_concentration" / "concentration.csv").exists():
        c = pd.read_csv(HUB / "phase5_concentration" / "concentration.csv")
        mid = c[(c["universe"] == "B_midcap50") & (c["exit_id"] == "base_lose_or")]
        if len(mid):
            r = mid.iloc[0]
            q.append(
                "- Midcap50 base_lose_or top1_share=%.1f%% net_ex_top1=$%.0f loo_profitable_frac=%.2f\n"
                % (100 * float(r["top1_share"] or 0), float(r["net_ex_top1"] or 0), float(r["loo_still_profitable_frac"] or 0))
            )
    q.append(
        "\n### Outperform passive or only reduce exposure?\n\n"
        "See `excess_cagr_vs_bh` on Phase 3 boards. Many YORB paths reduce exposure/MDD vs buy&hold; "
        "excess CAGR is name-specific. Prefer Calmar and exposure-adjusted CAGR over raw final equity.\n"
    )
    q.append(
        "\n### base_lose_or for established vs pct targets for speculative?\n\n"
        "Prior evidence: midcaps aggregate prefer `base_lose_or`; KEEL-class aggregate prefer `pct_100`. "
        "Phase 6 links this to vol / rally frequency / trend persistence — confirm OOS in Phase 12.\n"
    )
    q.append(
        "\n### Protective exits vs profit targets?\n\n"
        "Compare `pct_*` vs `pct_*_noprotect` vs `protect_floor_only` in Phase 3 EXIT_SWEEP. "
        "If noprotect collapses, improvement was the floor, not the target.\n"
    )
    if wf_path.exists():
        wf = pd.read_csv(wf_path)
        if len(wf):
            g = wf.groupby("strategy")["score"].mean().sort_values(ascending=False)
            q.append("\n### Walk-forward mean scores\n\n" + g.to_string() + "\n")
    if port_path.exists():
        pb = pd.read_csv(port_path)
        q.append("\n### Portfolio sleeves (equal-weight)\n\n" + pb.to_string(index=False) + "\n")

    q.append(
        "\n### Promotion gate\n\n"
        "**Do not promote.** Remaining gaps: PIT index membership, PIT fundamentals for survivability, "
        "transaction costs/short locate realism, and denser OOS portfolio evidence.\n"
    )

    body = "\n".join(answers + q) + "\n---\n\n" + "\n\n".join(parts)
    (HUB / "SUMMARY.md").write_text(body)
    (HUB / "FINAL_REPORT.md").write_text(body)

    # Compact email
    email = "\n".join(
        [
            "YORBA generalized capital-cycle study complete (research only).",
            "",
            "Hub: %s" % HUB,
            "",
            "Phase 1 audit: midcap 'beat KEEL only' was a labeling bug (true beat-KEEL-only=0).",
            "Hype vs exit-study YORB differs via history window + exit micro-semantics.",
            "",
            "Artifacts: SUMMARY.md, phase*/**, exports/, charts/.",
            "Stance: DO NOT PROMOTE — need PIT data + denser OOS portfolio edge.",
            "",
        ]
    )
    (HUB / "EMAIL.txt").write_text(email)
    return HUB / "SUMMARY.md"


def run(*, phases: Sequence[str], do_email: bool, quick: bool, max_index: int, max_per_universe: int) -> Path:
    HUB.mkdir(parents=True, exist_ok=True)
    (HUB / "charts").mkdir(exist_ok=True)
    (HUB / "exports").mkdir(exist_ok=True)
    (HUB / "PROGRESS.log").write_text("")
    (HUB / "STUDY_PLAN.md").write_text(
        "# YORBA generalized capital-cycle study\n\nResearch only. Phases 1–13. Hub: `%s`\n" % HUB
    )
    rid = begin_run(
        run_class="sweep",
        variant_slug="yorb_generalized_capital_cycle_study",
        instrument="MULTI",
        hub_path=str(HUB),
        meta={"phases": list(phases), "quick": quick},
    )
    try:
        if "1" in phases or "all" in phases:
            phase1_audit()
            if do_email:
                _email(
                    "potions: YORB GCC Phase 1 audit complete",
                    (HUB / "phase1_audit" / "AUDIT.md").read_text()[:8000],
                    [HUB / "phase1_audit" / "AUDIT.md", HUB / "DATA_QUALITY_AUDIT.md"],
                )
        if "2" in phases or "all" in phases:
            phase2_universes(max_index=max_index)
        if "3" in phases or "all" in phases:
            phase3_exit_sweep(max_per_universe=max_per_universe, quick=quick)
        if "4" in phases or "all" in phases:
            phase4_hybrid()
        if "5" in phases or "all" in phases:
            phase5_concentration()
        if "6" in phases or "all" in phases:
            phase6_classification()
        if "7" in phases or "all" in phases:
            phase7_lifecycle()
        if "8" in phases or "all" in phases:
            phase8_survivability()
        if "9" in phases or "all" in phases:
            phase9_sector()
        if "10" in phases or "all" in phases:
            phase10_bearish()
        if "11" in phases or "all" in phases:
            phase11_recovery()
        if "12" in phases or "all" in phases:
            phase12_walkforward()
        if "13" in phases or "all" in phases:
            phase13_portfolio()
        summary = write_final_report()
        complete_run(rid, notes="YORB GCC research complete", hub_path=str(HUB))
        if do_email:
            atts = [
                HUB / "EMAIL.txt",
                HUB / "SUMMARY.md",
                HUB / "DATA_QUALITY_AUDIT.md",
                HUB / "phase3_exits" / "unified_strategy_ranking.csv",
                HUB / "phase5_concentration" / "concentration.csv",
                HUB / "phase13_portfolio" / "portfolio_board.csv",
            ]
            _email("potions: YORB generalized capital-cycle study COMPLETE (research only)", (HUB / "EMAIL.txt").read_text(), atts)
        progress("ALL DONE → %s" % summary, HUB / "PROGRESS.log")
        return summary
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        if do_email:
            _email("potions: YORB GCC study FAILED", traceback.format_exc()[-8000:])
        raise


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--phases", default="all", help="Comma list: all or 1,2,3,...")
    ap.add_argument("--quick", action="store_true", help="Reduced exit grid / smaller sweeps")
    ap.add_argument("--max-index", type=int, default=60)
    ap.add_argument("--max-per-universe", type=int, default=40)
    a = ap.parse_args(list(argv) if argv is not None else None)
    phases = [p.strip() for p in a.phases.split(",")]
    try:
        run(
            phases=phases,
            do_email=a.email or not a.no_email,
            quick=a.quick,
            max_index=a.max_index,
            max_per_universe=a.max_per_universe,
        )
    except Exception:
        traceback.print_exc()
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
