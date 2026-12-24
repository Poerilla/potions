"""Honest validation for young/mature trend rotation (critique follow-ups).

Implements the frozen-holdout / walk-forward / random-pick null / SPY-idle /
SuperTrend-exit / PIT-universe / bootstrap-CI checklist. Discards calendar HP
sit-outs and exit-reason lookahead filters.

  python -m live.trend_rotation_validation --email
  python -m live.trend_rotation_validation --email --quick
  python -m live.trend_rotation_validation --email --n-random 1000
"""

from __future__ import annotations

import argparse
import json
import traceback
from dataclasses import replace
from pathlib import Path
from typing import Dict, List, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .trend_entry_gates import BOOKS, GATE_BLURBS
from .young_trend_rotation import (
    CAPITAL,
    Params,
    _build_pit_membership,
    _build_regime,
    _load_panel,
    _load_spy_ohlc,
    _metrics,
    _sector_trending_map,
    _spy_bh,
    _universe,
    bootstrap_cagr_diff,
    build_candidate_cache,
    simulate,
    spy_same_gate_equity,
)

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "trend_rotation_validation"

TRAIN_END = pd.Timestamp("2024-12-31")
OOS_START = pd.Timestamp("2025-01-01")
FIT_GATES = [
    "none",
    "spy_sma150",
    "spy_3ma",
    "spy_sma150_slope",
    "sector_sma150",
    "sector_3ma",
    "stock_3ma",
    "spy_sma150_stock_3ma",
    "spy_3ma_sector_sma150",
]


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _years(d0: pd.Timestamp, d1: pd.Timestamp) -> float:
    return max((d1 - d0).days / 365.25, 1e-9)


def _eq_df(sim: Dict) -> pd.DataFrame:
    return pd.DataFrame(sim.get("equity") or [])


def _pick_best_gate(grid: pd.DataFrame, book: str) -> Dict:
    sub = grid[grid["book"] == book]
    if sub.empty:
        return {}
    cand = sub[sub["n_trades"] >= 15]
    if cand.empty:
        cand = sub
    # Prefer Sharpe, then CAGR, then less-severe MDD
    pick = cand.sort_values(["sharpe", "cagr", "mdd"], ascending=[False, False, False]).iloc[0]
    return pick.to_dict()


def _base_params(book: str, gate: str = "none", **kwargs) -> Params:
    b = BOOKS[book]
    kw = dict(kwargs)
    label = kw.pop("label", "%s__%s" % (book, gate))
    measure_gate_blocks = kw.pop("measure_gate_blocks", False)
    return replace(
        b,
        entry_gate=gate,
        measure_gate_blocks=measure_gate_blocks,
        label=label,
        **kw,
    )


def _run_sim(
    frames,
    ticker_sector,
    sector_trend,
    p: Params,
    regime,
    *,
    date_start=None,
    date_end=None,
    pit=None,
    cache=None,
    spy_ohlc=None,
) -> Tuple[Dict, Dict]:
    sim = simulate(
        frames,
        ticker_sector,
        sector_trend,
        p,
        date_start=date_start,
        date_end=date_end,
        regime=regime,
        pit_membership=pit,
        candidate_cache=cache,
        spy_ohlc=spy_ohlc,
    )
    dates = [r["date"] for r in sim.get("equity") or []]
    if len(dates) >= 2:
        yrs = _years(pd.Timestamp(dates[0]), pd.Timestamp(dates[-1]))
    else:
        yrs = 1.0
    return sim, _metrics(sim, yrs)


def run(quick: bool = False, refresh: bool = False, n_random: int = 1000, n_boot: int = 2000) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    (OUT / "charts").mkdir(exist_ok=True)

    if quick:
        n_random = min(n_random, 50)
        n_boot = min(n_boot, 400)
        books = ["young", "mature"]
        gates = ["none", "spy_sma150", "spy_3ma", "spy_sma150_slope"]
    else:
        books = list(BOOKS.keys())
        gates = list(FIT_GATES)

    ticker_sector = _universe()
    frames, failed = _load_panel(list(ticker_sector.keys()), refresh=refresh)
    ticker_sector = {t: s for t, s in ticker_sector.items() if t in frames}
    (OUT / "failed_tickers.txt").write_text("\n".join(failed), encoding="utf-8")
    _progress("loaded %d failed %d" % (len(frames), len(failed)))

    sector_trend = _sector_trending_map(frames, ticker_sector, allow_accumulate=False)
    regime = _build_regime(frames, ticker_sector)
    all_dates = sorted({d for df in frames.values() for d in df["date"].tolist()})
    spy_ohlc = _load_spy_ohlc(all_dates)
    pit = _build_pit_membership(frames, ticker_sector, n_per_sector=12)
    pit_n = sum(1 for s in pit.values() if s)
    _progress("PIT membership: %d tickers with ≥1 member-day" % pit_n)

    train_dates = [d for d in all_dates if d <= TRAIN_END]
    oos_dates = [d for d in all_dates if d >= OOS_START]
    _progress("train ≤ %s (%d days) · OOS ≥ %s (%d days)" % (TRAIN_END.date(), len(train_dates), OOS_START.date(), len(oos_dates)))

    # ------------------------------------------------------------------
    # 1) Fit gates on 2020–2024 (hindsight catalog, TP10/SL10 matched books)
    # ------------------------------------------------------------------
    fit_rows: List[Dict] = []
    for book in books:
        for gate in gates:
            p = _base_params(book, gate, label="%s__%s__train" % (book, gate))
            _progress("fit %s" % p.label)
            cache = build_candidate_cache(
                frames, ticker_sector, sector_trend, p, train_dates, regime=regime, pit_membership=None
            )
            sim, met = _run_sim(
                frames, ticker_sector, sector_trend, p, regime,
                date_start=None, date_end=TRAIN_END, cache=cache, spy_ohlc=spy_ohlc,
            )
            fit_rows.append({**met, "book": book, "gate": gate, "window": "train_2020_2024", "label": p.label})
            _progress(
                "  train final=$%.0f CAGR=%.1f%% MDD=%.1f%% n=%d"
                % (met["final"], 100 * met["cagr"], 100 * met["mdd"], met["n_trades"])
            )
    fit_df = pd.DataFrame(fit_rows)
    fit_df.to_csv(OUT / "gate_fit_train.csv", index=False)
    frozen = {book: _pick_best_gate(fit_df, book) for book in books}
    (OUT / "frozen_gates.json").write_text(json.dumps(frozen, indent=2, default=str), encoding="utf-8")
    for book, b in frozen.items():
        _progress("frozen %s gate=%s (train Sharpe=%.2f CAGR=%.1f%%)" % (book, b.get("gate"), b.get("sharpe", 0), 100 * b.get("cagr", 0)))

    # ------------------------------------------------------------------
    # 2) OOS 2025–2026 with frozen gates (+ none / SPY benchmarks)
    # ------------------------------------------------------------------
    oos_rows: List[Dict] = []
    oos_sims: Dict[str, Dict] = {}
    for book in books:
        gate = str(frozen[book].get("gate") or "none")
        for tag, g, pit_flag, exit_mode, idle, sl, tp, tstop, tb, sb in (
            ("frozen_tp10", gate, False, "tp_sl", "cash", 0.10, 0.10, 60, True, True),
            ("none_tp10", "none", False, "tp_sl", "cash", 0.10, 0.10, 60, True, True),
            ("frozen_spy_idle", gate, False, "tp_sl", "spy", 0.10, 0.10, 60, True, True),
            # Pure ATR SuperTrend trail: no fixed TP, no time stop, no sector/trend-break overlays.
            ("frozen_st_exit", gate, False, "supertrend", "cash", None, None, None, False, False),
            ("frozen_st_spy_idle", gate, False, "supertrend", "spy", None, None, None, False, False),
            ("frozen_pit_tp10", gate, True, "tp_sl", "cash", 0.10, 0.10, 60, True, True),
            ("frozen_pit_st", gate, True, "supertrend", "cash", None, None, None, False, False),
        ):
            p = _base_params(
                book,
                g,
                exit_mode=exit_mode,
                idle_invest=idle,
                sl=sl,
                tp=tp,
                time_stop=tstop,
                trend_break_exit=tb,
                sector_break_exit=sb,
                use_pit_membership=pit_flag,
                label="%s__%s__oos" % (book, tag),
            )
            use_pit = pit if pit_flag else None
            dates_for_cache = oos_dates
            # include a little pre-window so warmup/cooldown state is closer to continuity
            cache_dates = [d for d in all_dates if d >= OOS_START - pd.Timedelta(days=400)]
            cache = build_candidate_cache(
                frames, ticker_sector, sector_trend, p, cache_dates, regime=regime, pit_membership=use_pit
            )
            _progress("oos %s" % p.label)
            sim, met = _run_sim(
                frames, ticker_sector, sector_trend, p, regime,
                date_start=OOS_START, date_end=None, pit=use_pit, cache=cache, spy_ohlc=spy_ohlc,
            )
            row = {
                **met,
                "book": book,
                "gate": g,
                "tag": tag,
                "exit_mode": exit_mode,
                "idle_invest": idle,
                "pit": pit_flag,
                "window": "oos_2025_2026",
                "label": p.label,
            }
            oos_rows.append(row)
            oos_sims[p.label] = sim
            _progress(
                "  oos final=$%.0f CAGR=%.1f%% MDD=%.1f%% n=%d idle=%d"
                % (met["final"], 100 * met["cagr"], 100 * met["mdd"], met["n_trades"], met["idle_days"])
            )

        # Same-gate SPY benchmark on OOS
        if spy_ohlc is not None and oos_dates:
            eq_spy_gate = spy_same_gate_equity(oos_dates, regime, gate, spy_ohlc, CAPITAL)
            eq_spy_gate.to_csv(OUT / ("spy_same_gate_%s_oos.csv" % book), index=False)
            yrs = _years(oos_dates[0], oos_dates[-1])
            final = float(eq_spy_gate["equity"].iloc[-1])
            cagr = (final / CAPITAL) ** (1 / yrs) - 1.0 if final > 0 else -1.0
            peak = eq_spy_gate["equity"].cummax()
            mdd = float((eq_spy_gate["equity"] / peak - 1.0).min())
            oos_rows.append(
                {
                    "book": book,
                    "gate": gate,
                    "tag": "spy_same_gate",
                    "exit_mode": "bh",
                    "idle_invest": "n/a",
                    "pit": False,
                    "window": "oos_2025_2026",
                    "label": "%s__spy_same_gate__oos" % book,
                    "final": final,
                    "cagr": cagr,
                    "mdd": mdd,
                    "sharpe": 0.0,
                    "n_trades": 0,
                    "idle_days": 0,
                    "gate_block_days": 0,
                    "profit_factor": 0.0,
                    "win_rate": 0.0,
                    "total_ret": final / CAPITAL - 1.0,
                    "weak_sample": True,
                }
            )

    oos_df = pd.DataFrame(oos_rows)
    oos_df.to_csv(OUT / "oos_results.csv", index=False)

    # Full-sample SPY B&H for reference
    spy_full = _spy_bh(all_dates)
    spy_oos = _spy_bh(oos_dates) if oos_dates else {}

    # ------------------------------------------------------------------
    # 3) Walk-forward: fit gate on data before year Y, test calendar year Y
    # ------------------------------------------------------------------
    wf_years = [2022, 2023, 2024, 2025, 2026] if not quick else [2024, 2025, 2026]
    wf_rows: List[Dict] = []
    for book in books:
        for year in wf_years:
            train_end = pd.Timestamp("%d-12-31" % (year - 1))
            test_start = pd.Timestamp("%d-01-01" % year)
            test_end = pd.Timestamp("%d-12-31" % year)
            train_d = [d for d in all_dates if d <= train_end]
            test_d = [d for d in all_dates if test_start <= d <= test_end]
            if len(train_d) < 200 or len(test_d) < 40:
                continue
            # fit among gates on train
            fit_local = []
            for gate in gates:
                p = _base_params(book, gate)
                cache = build_candidate_cache(
                    frames, ticker_sector, sector_trend, p, train_d, regime=regime
                )
                _, met = _run_sim(
                    frames, ticker_sector, sector_trend, p, regime,
                    date_end=train_end, cache=cache, spy_ohlc=spy_ohlc,
                )
                fit_local.append({**met, "book": book, "gate": gate})
            best = _pick_best_gate(pd.DataFrame(fit_local), book)
            gate = str(best.get("gate") or "none")
            p_oos = _base_params(book, gate, label="%s__wf_%d" % (book, year))
            cache = build_candidate_cache(
                frames, ticker_sector, sector_trend, p_oos, test_d, regime=regime
            )
            sim, met = _run_sim(
                frames, ticker_sector, sector_trend, p_oos, regime,
                date_start=test_start, date_end=test_end, cache=cache, spy_ohlc=spy_ohlc,
            )
            wf_rows.append(
                {
                    **met,
                    "book": book,
                    "year": year,
                    "frozen_gate": gate,
                    "train_end": str(train_end.date()),
                    "n_test_days": len(test_d),
                }
            )
            _progress(
                "wf %s %d gate=%s CAGR=%.1f%% n=%d"
                % (book, year, gate, 100 * met["cagr"], met["n_trades"])
            )
    wf_df = pd.DataFrame(wf_rows)
    wf_df.to_csv(OUT / "walk_forward.csv", index=False)

    # ------------------------------------------------------------------
    # 4) Random-pick nulls (1000) — same gate + exits as frozen TP10 book
    # ------------------------------------------------------------------
    null_summary: Dict[str, Dict] = {}
    for book in books:
        gate = str(frozen[book].get("gate") or "none")
        p_strat = _base_params(book, gate, pick_mode="rank", measure_gate_blocks=False, label="%s__null_base" % book)
        # Use full sample for null power (critique asked whether strategy beats chance)
        cache = build_candidate_cache(
            frames, ticker_sector, sector_trend, p_strat, all_dates, regime=regime
        )
        sim_s, met_s = _run_sim(
            frames, ticker_sector, sector_trend, p_strat, regime, cache=cache, spy_ohlc=spy_ohlc
        )
        _progress("%s strategy CAGR=%.1f%% — running %d random-pick nulls" % (book, 100 * met_s["cagr"], n_random))
        null_cagrs = []
        null_finals = []
        for i in range(n_random):
            p_r = replace(p_strat, pick_mode="random", rng_seed=10_000 + i, label="%s__rand_%d" % (book, i))
            sim_r, met_r = _run_sim(
                frames, ticker_sector, sector_trend, p_r, regime, cache=cache, spy_ohlc=spy_ohlc
            )
            null_cagrs.append(met_r["cagr"])
            null_finals.append(met_r["final"])
            if (i + 1) % max(1, n_random // 10) == 0:
                _progress("  nulls %d/%d" % (i + 1, n_random))
        arr = np.asarray(null_cagrs, dtype=float)
        p95 = float(np.quantile(arr, 0.95))
        beat = bool(met_s["cagr"] > p95)
        pct_rank = float((arr < met_s["cagr"]).mean())
        null_summary[book] = {
            "gate": gate,
            "strategy_cagr": float(met_s["cagr"]),
            "strategy_final": float(met_s["final"]),
            "strategy_n": int(met_s["n_trades"]),
            "null_mean_cagr": float(arr.mean()),
            "null_p50_cagr": float(np.quantile(arr, 0.50)),
            "null_p95_cagr": p95,
            "beats_p95": beat,
            "percentile_rank": pct_rank,
            "n_random": int(n_random),
        }
        pd.DataFrame({"cagr": null_cagrs, "final": null_finals}).to_csv(OUT / ("nulls_%s.csv" % book), index=False)
        # chart
        fig, ax = plt.subplots(figsize=(8, 4))
        ax.hist(100 * arr, bins=30, color="#0969da", alpha=0.75, edgecolor="white")
        ax.axvline(100 * met_s["cagr"], color="#cf222e", lw=1.6, label="strategy")
        ax.axvline(100 * p95, color="#57606a", ls="--", lw=1.2, label="null 95th")
        ax.set_title("%s random-pick nulls (n=%d) — same gate/exits" % (book, n_random))
        ax.set_xlabel("CAGR %")
        ax.legend(fontsize=8)
        ax.grid(True, alpha=0.25)
        fig.tight_layout()
        fig.savefig(OUT / "charts" / ("nulls_%s.png" % book), dpi=140)
        plt.close()
        _progress(
            "%s nulls: strat CAGR %.1f%% vs p95 %.1f%% → beats_p95=%s (pct=%.2f)"
            % (book, 100 * met_s["cagr"], 100 * p95, beat, pct_rank)
        )

    (OUT / "null_summary.json").write_text(json.dumps(null_summary, indent=2), encoding="utf-8")

    # ------------------------------------------------------------------
    # 5) Bootstrap CI: strategy CAGR − SPY CAGR (full sample frozen books)
    # ------------------------------------------------------------------
    boot_rows: List[Dict] = []
    for book in books:
        gate = str(frozen[book].get("gate") or "none")
        # primary honest book: frozen gate + TP10, cash idle
        p = _base_params(book, gate, label="%s__boot_base" % book)
        cache = build_candidate_cache(frames, ticker_sector, sector_trend, p, all_dates, regime=regime)
        sim, met = _run_sim(frames, ticker_sector, sector_trend, p, regime, cache=cache, spy_ohlc=spy_ohlc)
        eq_s = _eq_df(sim)
        if spy_ohlc is not None and not eq_s.empty:
            # SPY buy&hold equity on same dates
            d0, d1 = pd.Timestamp(eq_s["date"].iloc[0]), pd.Timestamp(eq_s["date"].iloc[-1])
            spy_dates = [d for d in all_dates if d0 <= d <= d1]
            eq_spy = spy_same_gate_equity(spy_dates, regime, "none", spy_ohlc, CAPITAL)
            eq_spy_g = spy_same_gate_equity(spy_dates, regime, gate, spy_ohlc, CAPITAL)
            for tag, eq_b in (("spy_bh", eq_spy), ("spy_same_gate", eq_spy_g)):
                ci = bootstrap_cagr_diff(eq_s, eq_b, n_boot=n_boot, seed=42)
                boot_rows.append({"book": book, "gate": gate, "vs": tag, **ci, "strategy_cagr": met["cagr"]})
                _progress(
                    "boot %s vs %s: ΔCAGR %.1fpp CI[%.1f, %.1f] p(≤0)=%.2f"
                    % (book, tag, 100 * ci["diff_cagr"], 100 * ci["ci_lo"], 100 * ci["ci_hi"], ci["p_le_zero"])
                )
            # also SPY-idle variant CI vs SPY B&H
            p_idle = replace(p, idle_invest="spy", label="%s__boot_spy_idle" % book)
            sim_i, met_i = _run_sim(
                frames, ticker_sector, sector_trend, p_idle, regime, cache=cache, spy_ohlc=spy_ohlc
            )
            ci_i = bootstrap_cagr_diff(_eq_df(sim_i), eq_spy, n_boot=n_boot, seed=43)
            boot_rows.append(
                {"book": book, "gate": gate, "vs": "spy_bh_from_spy_idle_book", **ci_i, "strategy_cagr": met_i["cagr"]}
            )
    boot_df = pd.DataFrame(boot_rows)
    boot_df.to_csv(OUT / "bootstrap_cagr_ci.csv", index=False)

    # ------------------------------------------------------------------
    # 6) Charts — OOS equity overlays
    # ------------------------------------------------------------------
    for book in books:
        fig, ax = plt.subplots(figsize=(10, 4))
        for tag, color in (
            ("frozen_tp10", "#0969da"),
            ("frozen_spy_idle", "#1a7f37"),
            ("frozen_st_exit", "#9a6700"),
            ("frozen_pit_tp10", "#8250df"),
            ("spy_same_gate", "#57606a"),
        ):
            lab = "%s__%s__oos" % (book, tag)
            if tag == "spy_same_gate":
                path = OUT / ("spy_same_gate_%s_oos.csv" % book)
                if path.exists():
                    eq = pd.read_csv(path, parse_dates=["date"])
                    ax.plot(eq["date"], eq["equity"], color=color, lw=1.2, label=tag)
                continue
            sim = oos_sims.get(lab)
            if not sim:
                continue
            eq = _eq_df(sim)
            if eq.empty:
                continue
            ax.plot(pd.to_datetime(eq["date"]), eq["equity"], color=color, lw=1.3, label=tag)
        ax.axhline(CAPITAL, color="#8b949e", ls="--", lw=0.8)
        ax.set_title("%s OOS 2025–2026 (frozen train gate)" % book)
        ax.legend(fontsize=7, ncol=2)
        ax.grid(True, alpha=0.25)
        fig.tight_layout()
        fig.savefig(OUT / "charts" / ("oos_%s.png" % book), dpi=140)
        plt.close()

    # ------------------------------------------------------------------
    # Report
    # ------------------------------------------------------------------
    lines = [
        "# Trend rotation validation — holdout / nulls / SPY-idle / ST exit / PIT / CI",
        "",
        "Research only. **No tradable edge claimed.** Calendar HP sit-outs and",
        "`drop exit_reason=…` filters are discarded as data-mining / lookahead.",
        "",
        "## Protocol",
        "",
        "1. Fit entry gates on **2020-01-01 → 2024-12-31** (nine gates, matched TP10/SL10).",
        "2. Freeze the best train gate per book; evaluate **2025-01-01 → sample end** only.",
        "3. Walk-forward: each calendar year, refit gate on prior history, test that year.",
        "4. 1,000 random-pick nulls with the **same** frozen gate + exits (full sample).",
        "5. SPY-when-idle rotation + same-gate SPY benchmark.",
        "6. ATR SuperTrend exit (no fixed TP) vs TP10.",
        "7. Point-in-time quarterly top-12 $-vol membership within each sector.",
        "8. Bootstrap 95% CI for CAGR(strategy) − CAGR(SPY).",
        "",
        "## Frozen gates (train 2020–2024)",
        "",
    ]
    for book, b in frozen.items():
        lines.append(
            "- **%s**: `%s` — train CAGR %.1f%% Sharpe %.2f n=%d — %s"
            % (
                book,
                b.get("gate"),
                100 * float(b.get("cagr") or 0),
                float(b.get("sharpe") or 0),
                int(b.get("n_trades") or 0),
                GATE_BLURBS.get(str(b.get("gate")), ""),
            )
        )
    lines += ["", "## OOS 2025–2026", "", "| Book | Tag | Gate | Final | CAGR | MDD | N | Idle | PIT | Exit |", "|---|---|---|---:|---:|---:|---:|---:|---|---|"]
    for _, r in oos_df.iterrows():
        lines.append(
            "| %s | %s | %s | $%.0f | %.1f%% | %.1f%% | %d | %d | %s | %s |"
            % (
                r["book"],
                r["tag"],
                r["gate"],
                r.get("final", 0),
                100 * r.get("cagr", 0),
                100 * r.get("mdd", 0),
                int(r.get("n_trades") or 0),
                int(r.get("idle_days") or 0),
                r.get("pit"),
                r.get("exit_mode"),
            )
        )
    if spy_oos:
        lines += ["", "SPY B&H OOS: $%.0f CAGR %.1f%%" % (spy_oos["final"], 100 * spy_oos["cagr"])]
    if spy_full:
        lines += ["SPY B&H full sample: $%.0f CAGR %.1f%%" % (spy_full["final"], 100 * spy_full["cagr"])]

    lines += ["", "## Walk-forward", ""]
    if len(wf_df):
        lines += ["| Book | Year | Gate | CAGR | MDD | N |", "|---|---:|---|---:|---:|---:|"]
        for _, r in wf_df.iterrows():
            lines.append(
                "| %s | %d | %s | %.1f%% | %.1f%% | %d |"
                % (r["book"], int(r["year"]), r["frozen_gate"], 100 * r["cagr"], 100 * r["mdd"], int(r["n_trades"]))
            )
    else:
        lines.append("_insufficient history_")

    lines += ["", "## Random-pick nulls (same gate + exits)", ""]
    for book, s in null_summary.items():
        lines.append(
            "- **%s** gate=`%s`: strategy CAGR %.1f%% vs null p95 %.1f%% → **beats_p95=%s** (percentile %.0f%%, n_random=%d)"
            % (
                book,
                s["gate"],
                100 * s["strategy_cagr"],
                100 * s["null_p95_cagr"],
                s["beats_p95"],
                100 * s["percentile_rank"],
                s["n_random"],
            )
        )

    lines += ["", "## Bootstrap CI — CAGR(strategy) − CAGR(benchmark)", ""]
    if len(boot_df):
        lines += ["| Book | vs | ΔCAGR | 95% CI | p(Δ≤0) |", "|---|---|---:|---|---:|"]
        for _, r in boot_df.iterrows():
            lines.append(
                "| %s | %s | %+.1fpp | [%+.1f, %+.1f] | %.2f |"
                % (
                    r["book"],
                    r["vs"],
                    100 * r["diff_cagr"],
                    100 * r["ci_lo"],
                    100 * r["ci_hi"],
                    r["p_le_zero"],
                )
            )

    lines += [
        "",
        "## Stance",
        "",
        "- In-sample gate lift is **not** treated as evidence; only frozen-gate OOS + walk-forward count.",
        "- If nulls fail to clear the 95th percentile, or bootstrap CI includes 0 vs SPY, **reject** promotion.",
        "- HP month/wom/dow sit-outs and `drop trend_break` are **out of scope** (lookahead / mining).",
        "",
        "## Artifacts",
        "",
        "- gate_fit_train.csv, frozen_gates.json, oos_results.csv, walk_forward.csv",
        "- nulls_*.csv, null_summary.json, bootstrap_cagr_ci.csv",
        "- charts/oos_*.png, charts/nulls_*.png",
        "",
    ]
    report = "\n".join(lines)
    (OUT / "report.md").write_text(report, encoding="utf-8")
    (OUT / "README.md").write_text(
        "Driver: `python -m live.trend_rotation_validation --email`\n\nSee report.md.\n",
        encoding="utf-8",
    )

    # Email body
    email = [
        "Trend rotation VALIDATION (holdout / nulls / SPY-idle / ST / PIT / CI)",
        "Hub: live/state/trend_rotation_validation/",
        "",
        "Discarded: calendar HP sit-outs + exit-reason lookahead filters.",
        "",
        "Frozen gates (fit 2020–2024):",
    ]
    for book, b in frozen.items():
        email.append("  %s → %s (train CAGR %.1f%%)" % (book, b.get("gate"), 100 * float(b.get("cagr") or 0)))
    email.append("")
    email.append("OOS 2025–2026 (frozen_tp10):")
    for book in books:
        sub = oos_df[(oos_df["book"] == book) & (oos_df["tag"] == "frozen_tp10")]
        if len(sub):
            r = sub.iloc[0]
            email.append(
                "  %s: $%.0f CAGR %.1f%% MDD %.1f%% n=%d"
                % (book, r["final"], 100 * r["cagr"], 100 * r["mdd"], int(r["n_trades"]))
            )
        sg = oos_df[(oos_df["book"] == book) & (oos_df["tag"] == "spy_same_gate")]
        if len(sg):
            r = sg.iloc[0]
            email.append("  %s spy_same_gate: $%.0f CAGR %.1f%%" % (book, r["final"], 100 * r["cagr"]))
    email.append("")
    email.append("Random-pick nulls:")
    for book, s in null_summary.items():
        email.append(
            "  %s: strat %.1f%% vs null p95 %.1f%% → beats_p95=%s (pct %.0f%%)"
            % (book, 100 * s["strategy_cagr"], 100 * s["null_p95_cagr"], s["beats_p95"], 100 * s["percentile_rank"])
        )
    email.append("")
    email.append("Bootstrap ΔCAGR vs SPY (expect CI to include 0):")
    for _, r in boot_df.iterrows():
        if r["vs"] != "spy_bh":
            continue
        email.append(
            "  %s: %+.1fpp CI[%+.1f, %+.1f] p(≤0)=%.2f"
            % (r["book"], 100 * r["diff_cagr"], 100 * r["ci_lo"], 100 * r["ci_hi"], r["p_le_zero"])
        )
    # Promote / reject
    reject_reasons = []
    for book, s in null_summary.items():
        if not s["beats_p95"]:
            reject_reasons.append("%s fails null p95" % book)
    for _, r in boot_df.iterrows():
        if r["vs"] == "spy_bh" and r["ci_lo"] <= 0:
            reject_reasons.append("%s bootstrap CI includes 0 vs SPY" % r["book"])
    stance = "REJECT — no tradable edge under honest tests" if reject_reasons else "RETAIN research — edge unclear / thin"
    email += ["", "Stance: %s" % stance]
    if reject_reasons:
        email.append("Reasons: " + "; ".join(reject_reasons))
    email.append("")
    email.append("See report.md for walk-forward, ST-exit, PIT, SPY-idle tables.")
    text = "\n".join(email)
    (OUT / "EMAIL.txt").write_text(text, encoding="utf-8")

    findings = {
        "frozen": {k: {"gate": v.get("gate"), "cagr": v.get("cagr"), "sharpe": v.get("sharpe"), "n_trades": v.get("n_trades")} for k, v in frozen.items()},
        "null_summary": null_summary,
        "stance": stance,
        "reject_reasons": reject_reasons,
        "spy_oos": spy_oos,
        "n_random": n_random,
        "n_boot": n_boot,
    }
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "findings": findings}, indent=2, default=str), encoding="utf-8")
    return {"findings": findings, "text": text, "out": OUT, "report": report}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--n-random", type=int, default=1000)
    ap.add_argument("--n-boot", type=int, default=2000)
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args()
    email = bool(args.email) and not args.no_email
    if not args.email and not args.no_email:
        email = True
    run_id = begin_run(
        run_class="walk_forward",
        variant_slug="trend_rotation_validation",
        instrument="EQUITIES_MULTISECTOR",
        hub_path=str(OUT.relative_to(REPO)),
        notes="holdout+nulls+SPY-idle+ST-exit+PIT+bootstrap CI",
    )
    try:
        payload = run(quick=args.quick, refresh=args.refresh, n_random=args.n_random, n_boot=args.n_boot)
        complete_run(run_id, meta=payload["findings"])
        if email:
            atts = []
            for name in (
                "oos_young.png",
                "oos_mature.png",
                "nulls_young.png",
                "nulls_mature.png",
            ):
                p = OUT / "charts" / name
                if p.exists():
                    atts.append(p)
            rid = send_email(
                subject="potions: trend rotation validation (holdout/nulls/CI) — %s"
                % payload["findings"]["stance"].split("—")[0].strip(),
                body=payload["text"],
                to=args.to,
                attachments=atts or None,
            )
            _progress("email sent: %s" % rid)
        _progress("done")
    except Exception:
        err = traceback.format_exc()
        _progress(err)
        try:
            fail_run(run_id, notes=err[-1500:])
        except Exception:
            pass
        try:
            send_email(subject="potions: trend rotation validation FAILED", body=err[-4000:], to=args.to)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
