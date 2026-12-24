"""Core ETF × Top1 bake-off vs S3_retain_0 (SPMO 60 / US Top1 40 rotation).

Same unitized $10k Jan contribution engine as the hybrid retention study.
Compares alternative cores (SPY/QQQ/BlackRock/Vanguard/Canadian) and
US vs Canadian Top1 satellites.

  python -m live.core_etf_top1_bakeoff --email
  python -m live.core_etf_top1_bakeoff --email --quick
"""

from __future__ import annotations

import argparse
import json
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .sector_baskets_catalog import BASKETS_NEW, DROP
from .spmo_top1_hybrid_retention_study import (
    ANNUAL_CONTRIB,
    StratConfig,
    get_store,
    load_picks_window,
    master_calendar,
    metrics,
    simulate,
)
from .top1_protective_stop_robustness import add_avg
from .top1_heikin_ashi_strategy import load_yahoo_daily

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "core_etf_top1_bakeoff"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"

# Cores: (ticker, family, note)
US_CORES = [
    ("SPMO", "US_momentum", "Invesco S&P 500 Momentum — current baseline"),
    ("SPY", "US_broad", "SPDR S&P 500"),
    ("QQQ", "US_nasdaq", "Invesco Nasdaq-100"),
    ("IVV", "US_blackrock", "iShares Core S&P 500 (BlackRock)"),
    ("VOO", "US_vanguard", "Vanguard S&P 500"),
    ("MTUM", "US_blackrock_mom", "iShares MSCI USA Momentum Factor (BlackRock)"),
    ("QUAL", "US_blackrock_qual", "iShares MSCI USA Quality Factor (BlackRock)"),
]
CA_CORES = [
    ("XIU.TO", "CA_tsx60", "iShares S&P/TSX 60"),
    ("XIC.TO", "CA_composite", "iShares Core S&P/TSX Capped Composite"),
    ("VFV.TO", "CA_vanguard_spx", "Vanguard S&P 500 Index ETF (CAD-listed)"),
    ("ZSP.TO", "CA_bmo_spx", "BMO S&P 500 Index ETF"),
]


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _ca_universe() -> List[str]:
    tickers = set()
    for label, names in BASKETS_NEW.items():
        if not (label.startswith("CA ") or label.startswith("TSX")):
            continue
        for tk in names:
            if tk in DROP or not str(tk).endswith(".TO"):
                continue
            tickers.add(str(tk))
    return sorted(tickers)


def _usd_store(tk: str, stores: Dict, cad_usd: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
    """Load ticker; convert .TO OHLCV to USD via CAD=X (USD per CAD)."""
    raw = get_store(tk, stores)
    if raw is None or not tk.endswith(".TO") or cad_usd is None:
        return raw
    # already converted?
    if raw.attrs.get("usd_converted"):
        return raw
    d = raw.copy()
    cad = cad_usd.set_index("date")["close"].rename("cadusd")
    d = d.merge(cad, left_on="date", right_index=True, how="left")
    d["cadusd"] = d["cadusd"].ffill()
    for col in ("open", "high", "low", "close", "adj_close"):
        if col in d.columns:
            d[col] = d[col] * d["cadusd"]
    d = add_avg(d)
    d.attrs["usd_converted"] = True
    stores[tk] = d
    return d


def build_ca_top1(
    tickers: Sequence[str],
    stores: Dict,
    years: Sequence[int],
    cad_usd: Optional[pd.DataFrame],
) -> Dict[int, str]:
    """Prior-calendar-year total-return Top1 among CA universe (PIT score, hindsight membership)."""
    frames = {}
    for tk in tickers:
        df = _usd_store(tk, stores, cad_usd)
        if df is None or len(df) < 200:
            continue
        frames[tk] = df.set_index("date")["close"].sort_index()
    picks = {}
    for y in years:
        start = pd.Timestamp(y - 1, 1, 1)
        end = pd.Timestamp(y - 1, 12, 31)
        best_tk, best_ret = None, -1e18
        for tk, ser in frames.items():
            a = ser[(ser.index >= start) & (ser.index <= end)].dropna()
            if len(a) < 40:
                continue
            ret = float(a.iloc[-1] / a.iloc[0] - 1.0)
            if ret > best_ret:
                best_ret, best_tk = ret, tk
        if best_tk:
            picks[int(y)] = best_tk
    return picks


def _label(core: Optional[str], sat: str) -> str:
    c = core or "NONE"
    return "60_%s__40_%s" % (c.replace(".", "_"), sat)


def run(quick: bool = False, refresh: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(exist_ok=True)
    EQDIR.mkdir(exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    stores: Dict[str, Optional[pd.DataFrame]] = {}
    # CADUSD
    try:
        cad_raw = add_avg(load_yahoo_daily("CAD=X"))
        stores["CAD=X"] = cad_raw
        cad_usd = cad_raw
    except Exception as exc:  # noqa: BLE001
        _progress("CAD=X load failed: %s" % exc)
        cad_usd = None

    us_cores = US_CORES if not quick else [c for c in US_CORES if c[0] in ("SPMO", "SPY", "QQQ", "IVV", "VOO")]
    ca_cores = CA_CORES if not quick else [c for c in CA_CORES if c[0] in ("XIU.TO", "VFV.TO")]

    for tk, _fam, _note in us_cores + ca_cores:
        get_store(tk, stores)
        if tk.endswith(".TO"):
            _usd_store(tk, stores, cad_usd)

    us_picks = load_picks_window(skip_corrupt=True)
    for tk in set(us_picks.values()):
        get_store(tk, stores)

    ca_uni = _ca_universe()
    _progress("CA universe %d names" % len(ca_uni))
    for tk in ca_uni:
        _usd_store(tk, stores, cad_usd)

    spy = get_store("SPY", stores)
    end = min(pd.Timestamp(2026, 11, 28), pd.Timestamp(spy.iloc[-1]["date"]))
    cal16 = master_calendar(stores, "SPY", pd.Timestamp(2016, 1, 1), end)
    cal11 = master_calendar(stores, "SPY", pd.Timestamp(2011, 1, 1), end)
    years16 = [y for y in range(2016, end.year + 1) if y in us_picks]
    years11 = [y for y in range(2011, end.year + 1) if y in us_picks]

    ca_picks16 = build_ca_top1(ca_uni, stores, years16, cad_usd)
    ca_picks11 = build_ca_top1(ca_uni, stores, years11, cad_usd)
    pd.DataFrame([{"year": y, "ticker": t} for y, t in sorted(ca_picks16.items())]).to_csv(
        OUT / "ca_top1_picks.csv", index=False
    )
    pd.DataFrame([{"year": y, "ticker": t} for y, t in sorted(us_picks.items()) if y >= 2016]).to_csv(
        OUT / "us_top1_picks.csv", index=False
    )
    _progress("CA Top1 picks 2016+: %s" % ca_picks16)

    rows = []
    sims = {}

    def add_book(
        core: Optional[str],
        sat_name: str,
        picks: Dict[int, str],
        cal,
        years,
        window: str,
        family: str,
        note: str,
        core_only: bool = False,
    ) -> None:
        if core_only:
            lab = "100_%s" % (core.replace(".", "_") if core else "NONE")
            cfg = StratConfig(lab, core, 1.0, 0.0, 0.0)
        else:
            lab = _label(core, sat_name)
            cfg = StratConfig(lab, core, 0.6, 0.4, 0.0, retention_mode="none", retention_frac=0.0)
        if core and get_store(core, stores) is None:
            _progress("SKIP %s — core %s missing" % (lab, core))
            return
        # filter years with available pick price (core-only needs dummy pick keys)
        yrs = []
        use_picks: Dict[int, str] = {}
        for y in years:
            if core_only:
                yrs.append(y)
                use_picks[y] = core or "SPY"
                continue
            tk = picks.get(y)
            if not tk or get_store(tk, stores) is None:
                continue
            yrs.append(y)
            use_picks[y] = tk
        if len(yrs) < 3:
            _progress("SKIP %s — too few years (%d)" % (lab, len(yrs)))
            return
        _progress("sim %s window=%s n_years=%d" % (lab, window, len(yrs)))
        sim = simulate(cfg, stores, cal, use_picks, yrs)
        m = metrics(sim)
        m.update(
            {
                "label": lab,
                "core": core or "",
                "satellite": sat_name if not core_only else "none",
                "family": family,
                "note": note,
                "window": window,
                "n_years": len(yrs),
            }
        )
        rows.append(m)
        sims[lab + "|" + window] = sim
        sim.daily.to_csv(EQDIR / ("equity_%s_%s.csv" % (lab, window)), index=False)

    # --- 2016+ primary (SPMO-comparable) ---
    _progress("=== Window 2016+ (primary) ===")
    # refs
    for core, fam, note in us_cores:
        add_book(core, "none", us_picks, cal16, years16, "2016", fam + "_bh", note + " B&H", core_only=True)
    for core, fam, note in ca_cores:
        add_book(core, "none", us_picks, cal16, years16, "2016", fam + "_bh", note + " B&H USD", core_only=True)

    # 60/40 US Top1
    for core, fam, note in us_cores + ca_cores:
        add_book(core, "US_Top1", us_picks, cal16, years16, "2016", fam, note)

    # 60/40 CA Top1
    for core, fam, note in us_cores + ca_cores:
        add_book(core, "CA_Top1", ca_picks16, cal16, years16, "2016", fam + "_ca_sat", note + " + CA Top1")

    # 100% Top1 rotation (no core)
    cfg = StratConfig("100_US_Top1_rotation", None, 0.0, 1.0, 0.0)
    sim = simulate(cfg, stores, cal16, us_picks, years16)
    m = metrics(sim)
    m.update(
        {
            "label": "100_US_Top1_rotation",
            "core": "",
            "satellite": "US_Top1",
            "family": "sat_only",
            "note": "100% annual US Top1 rotation",
            "window": "2016",
            "n_years": len(years16),
        }
    )
    rows.append(m)
    sims["100_US_Top1_rotation|2016"] = sim
    sim.daily.to_csv(EQDIR / "equity_100_US_Top1_rotation_2016.csv", index=False)

    cfg = StratConfig("100_CA_Top1_rotation", None, 0.0, 1.0, 0.0)
    sim = simulate(cfg, stores, cal16, ca_picks16, [y for y in years16 if y in ca_picks16])
    m = metrics(sim)
    m.update(
        {
            "label": "100_CA_Top1_rotation",
            "core": "",
            "satellite": "CA_Top1",
            "family": "sat_only_ca",
            "note": "100% annual CA Top1 rotation (hindsight CA universe)",
            "window": "2016",
            "n_years": len([y for y in years16 if y in ca_picks16]),
        }
    )
    rows.append(m)
    sims["100_CA_Top1_rotation|2016"] = sim
    sim.daily.to_csv(EQDIR / "equity_100_CA_Top1_rotation_2016.csv", index=False)

    # --- 2011+ extended (no SPMO / MTUM may be short) ---
    if not quick:
        _progress("=== Window 2011+ (extended, no SPMO required) ===")
        early_cores = [c for c in us_cores + ca_cores if c[0] not in ("SPMO",)]  # SPMO 2015-
        for core, fam, note in early_cores:
            # skip if series too short
            s = get_store(core, stores)
            if s is None or pd.Timestamp(s.iloc[0]["date"]) > pd.Timestamp(2012, 6, 1):
                _progress("SKIP early %s — late inception" % core)
                continue
            add_book(core, "US_Top1", us_picks, cal11, years11, "2011", fam + "_long", note)
            add_book(core, "CA_Top1", ca_picks11, cal11, years11, "2011", fam + "_long_ca", note + " + CA Top1")

    grid = pd.DataFrame(rows)
    grid.to_csv(OUT / "bakeoff_grid.csv", index=False)

    # Rank primary 60/40 books on 2016 window (exclude 100% satellite-only)
    primary = grid[
        (grid["window"] == "2016")
        & (grid["satellite"].isin(["US_Top1", "CA_Top1"]))
        & (grid["core"].astype(str).str.len() > 0)
    ].copy()
    primary = primary.replace([np.inf, -np.inf], np.nan)
    primary = primary.dropna(subset=["twr_cagr"]).sort_values(["twr_cagr", "calmar_cf"], ascending=False)
    baseline = primary[primary["label"] == "60_SPMO__40_US_Top1"]
    base_twr = float(baseline.iloc[0]["twr_cagr"]) if len(baseline) else np.nan

    # Charts
    fig, ax = plt.subplots(figsize=(10, 5.5))
    show = primary.head(14)
    colors = []
    for _, r in show.iterrows():
        if r["label"] == "60_SPMO__40_US_Top1":
            colors.append("#0969da")
        elif r["satellite"] == "CA_Top1":
            colors.append("#bf8700")
        else:
            colors.append("#1a7f37")
    ax.barh(show["label"], 100 * show["twr_cagr"], color=colors)
    ax.axvline(100 * base_twr if np.isfinite(base_twr) else 0, color="#0969da", ls="--", lw=1, label="SPMO/US Top1")
    ax.set_xlabel("TWR CAGR %")
    ax.set_title("60/40 core×Top1 bake-off (2016+) — unitized TWR")
    ax.invert_yaxis()
    fig.tight_layout()
    fig.savefig(CHARTS / "twr_rank.png", dpi=140)
    plt.close()

    # Overlay equities for top US-sat books + baseline
    fig, ax = plt.subplots(figsize=(10, 4.5))
    overlay_labs = [
        "60_SPMO__40_US_Top1",
        "60_SPY__40_US_Top1",
        "60_QQQ__40_US_Top1",
        "60_IVV__40_US_Top1",
        "60_VOO__40_US_Top1",
        "60_MTUM__40_US_Top1",
        "60_VFV_TO__40_US_Top1",
        "60_XIU_TO__40_CA_Top1",
    ]
    for lab, color in zip(
        overlay_labs,
        ["#0969da", "#57606a", "#8250df", "#1a7f37", "#0550ae", "#cf222e", "#bf8700", "#9a6700"],
    ):
        key = lab + "|2016"
        if key not in sims:
            continue
        d = sims[key].daily
        ax.plot(pd.to_datetime(d["date"]), d["unit_nav"], label=lab, lw=1.2, color=color)
    ax.set_yscale("log")
    ax.set_title("Unit NAV overlay (2016+) — log scale")
    ax.legend(fontsize=7, loc="upper left")
    ax.grid(True, alpha=0.25)
    fig.tight_layout()
    fig.savefig(CHARTS / "nav_overlay.png", dpi=140)
    plt.close()

    # MDD vs TWR scatter
    fig, ax = plt.subplots(figsize=(8, 5))
    for _, r in primary.iterrows():
        c = "#0969da" if r["label"] == "60_SPMO__40_US_Top1" else ("#bf8700" if r["satellite"] == "CA_Top1" else "#1a7f37")
        ax.scatter(100 * abs(r["cf_adj_mdd"]), 100 * r["twr_cagr"], color=c, s=40)
        if r["label"] in overlay_labs or r["label"] == "60_SPMO__40_US_Top1":
            ax.annotate(r["core"] or "sat", (100 * abs(r["cf_adj_mdd"]), 100 * r["twr_cagr"]), fontsize=7)
    ax.set_xlabel("|CF-MDD| %")
    ax.set_ylabel("TWR CAGR %")
    ax.set_title("Risk–return: 60/40 books 2016+")
    ax.grid(True, alpha=0.25)
    fig.tight_layout()
    fig.savefig(CHARTS / "risk_return.png", dpi=140)
    plt.close()

    # Report
    def _p(x):
        return "%.1f%%" % (100 * x) if x is not None and np.isfinite(x) else "n/a"

    def _u(x):
        return "$%s%.0f" % ("-" if x < 0 else "", abs(x))

    best = primary.iloc[0] if len(primary) else None
    vs_spmo = []
    if len(baseline) and len(primary):
        b = baseline.iloc[0]
        for _, r in primary.iterrows():
            vs_spmo.append(
                {
                    "label": r["label"],
                    "delta_twr_pp": 100 * (r["twr_cagr"] - b["twr_cagr"]),
                    "delta_mdd_pp": 100 * (r["cf_adj_mdd"] - b["cf_adj_mdd"]),
                    "beats_spmo_twr": bool(r["twr_cagr"] > b["twr_cagr"]),
                    "beats_spmo_calmar": bool(r["calmar_cf"] > b["calmar_cf"]) if np.isfinite(r["calmar_cf"]) and np.isfinite(b["calmar_cf"]) else False,
                }
            )
    pd.DataFrame(vs_spmo).to_csv(OUT / "vs_spmo_baseline.csv", index=False)

    lines = [
        "# Core ETF × Top1 bake-off",
        "",
        "Research only. Matched to **S3_retain_0** structure: 60% core / 40% annual Top1 rotation,",
        "retain=0, $10k Jan contributions, **unitized TWR / CF-MDD**.",
        "",
        "CA Top1 = prior-year total-return winner in today’s CA sector/TSX60 catalog (hindsight universe).",
        "CAD ETFs converted to USD via CAD=X for a common ledger.",
        "",
        "## Verdict vs SPMO / US Top1",
        "",
    ]
    if best is not None and len(baseline):
        b = baseline.iloc[0]
        if best["label"] == b["label"]:
            lines.append(
                "**SPMO 60 / US Top1 40 remains the top 60/40 book on unitized TWR** in the 2016+ window "
                "(TWR %s, CF-MDD %s, final %s)."
                % (_p(b["twr_cagr"]), _p(b["cf_adj_mdd"]), _u(b["final"]))
            )
        else:
            lines.append(
                "Best 60/40 on TWR: **%s** (TWR %s) vs SPMO/US Top1 (TWR %s, Δ %+0.1f pp)."
                % (
                    best["label"],
                    _p(best["twr_cagr"]),
                    _p(b["twr_cagr"]),
                    100 * (best["twr_cagr"] - b["twr_cagr"]),
                )
            )
    lines += [
        "",
        "## 60/40 leaderboard (2016+)",
        "",
        "| Rank | Book | Core | Sat | Final | TWR | CF-MDD | Calmar | Sharpe | ΔTWR vs SPMO |",
        "|---:|---|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for i, (_, r) in enumerate(primary.iterrows(), 1):
        dtwr = ""
        if len(baseline):
            dtwr = "%+0.1fpp" % (100 * (r["twr_cagr"] - float(baseline.iloc[0]["twr_cagr"])))
        lines.append(
            "| %d | %s | %s | %s | %s | %s | %s | %.2f | %.2f | %s |"
            % (
                i,
                r["label"],
                r["core"],
                r["satellite"],
                _u(r["final"]),
                _p(r["twr_cagr"]),
                _p(r["cf_adj_mdd"]),
                r["calmar_cf"] if np.isfinite(r["calmar_cf"]) else 0,
                r["sharpe"] if np.isfinite(r["sharpe"]) else 0,
                dtwr,
            )
        )

    # BH refs table
    bh = grid[(grid["window"] == "2016") & (grid["satellite"] == "none")].sort_values("twr_cagr", ascending=False)
    lines += [
        "",
        "## Core B&H refs (2016+, no Top1)",
        "",
        "| ETF | Final | TWR | CF-MDD |",
        "|---|---:|---:|---:|",
    ]
    for _, r in bh.iterrows():
        lines.append("| %s | %s | %s | %s |" % (r["core"], _u(r["final"]), _p(r["twr_cagr"]), _p(r["cf_adj_mdd"])))

    sat_only = grid[grid["label"].isin(["100_US_Top1_rotation", "100_CA_Top1_rotation"])]
    if len(sat_only):
        lines += ["", "## Satellite-only", ""]
        for _, r in sat_only.iterrows():
            lines.append("- %s: final %s TWR %s CF-MDD %s" % (r["label"], _u(r["final"]), _p(r["twr_cagr"]), _p(r["cf_adj_mdd"])))

    long = grid[grid["window"] == "2011"].copy()
    if len(long):
        long60 = long[long["satellite"].isin(["US_Top1", "CA_Top1"])].sort_values("twr_cagr", ascending=False)
        lines += [
            "",
            "## Extended window 2011+ (no SPMO)",
            "",
            "| Book | TWR | CF-MDD | Final |",
            "|---|---:|---:|---:|",
        ]
        for _, r in long60.head(12).iterrows():
            lines.append("| %s | %s | %s | %s |" % (r["label"], _p(r["twr_cagr"]), _p(r["cf_adj_mdd"]), _u(r["final"])))

    lines += [
        "",
        "## Notes",
        "",
        "- SPMO inception Oct 2015 → primary bake-off starts Jan 2016.",
        "- IVV ≈ VOO ≈ SPY economically (S&P 500); small gaps = fees/tracking.",
        "- MTUM is the closest BlackRock factor peer to SPMO.",
        "- CA Top1 membership is hindsight (today’s catalog); treat CA_sat books as exploratory.",
        "- Stance: research ranking for *your* paper portfolio core choice — not a live promote.",
        "",
        "## Artifacts",
        "",
        "- bakeoff_grid.csv, vs_spmo_baseline.csv, ca_top1_picks.csv, us_top1_picks.csv",
        "- charts/twr_rank.png, nav_overlay.png, risk_return.png",
        "",
    ]
    (OUT / "report.md").write_text("\n".join(lines), encoding="utf-8")
    (OUT / "README.md").write_text(
        "Driver: `python -m live.core_etf_top1_bakeoff --email`\n\nSee report.md.\n", encoding="utf-8"
    )

    # Email
    email = [
        "Core ETF × Top1 bake-off vs SPMO/Top1 (S3_retain_0 structure)",
        "Hub: live/state/core_etf_top1_bakeoff/",
        "",
        "Matched: 60% core / 40% annual Top1 rotation, retain=0, $10k/yr, unitized TWR.",
        "",
    ]
    if len(baseline):
        b = baseline.iloc[0]
        email.append(
            "Baseline SPMO/US Top1: final %s TWR %s CF-MDD %s"
            % (_u(b["final"]), _p(b["twr_cagr"]), _p(b["cf_adj_mdd"]))
        )
    email.append("")
    email.append("Top 60/40 books (2016+):")
    for i, (_, r) in enumerate(primary.head(10).iterrows(), 1):
        mark = " ← baseline" if r["label"] == "60_SPMO__40_US_Top1" else ""
        email.append(
            "  %d. %s  TWR %s  MDD %s  final %s%s"
            % (i, r["label"], _p(r["twr_cagr"]), _p(r["cf_adj_mdd"]), _u(r["final"]), mark)
        )
    # Headlines for the user's specific questions
    email += ["", "Direct answers:"]
    def _twr(lab):
        hit = primary[primary["label"] == lab]
        return float(hit.iloc[0]["twr_cagr"]) if len(hit) else float("nan")

    pairs = [
        ("SPY/Top1", "60_SPY__40_US_Top1"),
        ("QQQ/Top1", "60_QQQ__40_US_Top1"),
        ("IVV BlackRock S&P/Top1", "60_IVV__40_US_Top1"),
        ("VOO Vanguard S&P/Top1", "60_VOO__40_US_Top1"),
        ("MTUM BlackRock mom/Top1", "60_MTUM__40_US_Top1"),
        ("QUAL BlackRock/Top1", "60_QUAL__40_US_Top1"),
        ("VFV.TO (CAD SPX)/US Top1", "60_VFV_TO__40_US_Top1"),
        ("XIU.TO/US Top1", "60_XIU_TO__40_US_Top1"),
        ("XIU.TO/CA Top1", "60_XIU_TO__40_CA_Top1"),
        ("XIC.TO/CA Top1", "60_XIC_TO__40_CA_Top1"),
    ]
    bt = _twr("60_SPMO__40_US_Top1")
    for name, lab in pairs:
        t = _twr(lab)
        if np.isfinite(t) and np.isfinite(bt):
            email.append("  %s: TWR %s (Δ %+0.1f pp vs SPMO)" % (name, _p(t), 100 * (t - bt)))
        else:
            email.append("  %s: n/a" % name)
    email += [
        "",
        "CA Top1 = exploratory (hindsight universe). Full table: report.md",
        "Research only — not promotion.",
    ]
    text = "\n".join(email)
    (OUT / "EMAIL.txt").write_text(text, encoding="utf-8")

    findings = {
        "baseline": baseline.iloc[0].to_dict() if len(baseline) else None,
        "best_60_40": best.to_dict() if best is not None else None,
        "n_books": len(grid),
        "ca_picks": ca_picks16,
    }
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "findings": findings}, indent=2, default=str), encoding="utf-8")
    return {"text": text, "findings": findings, "out": OUT}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args()
    email = bool(args.email) and not args.no_email
    if not args.email and not args.no_email:
        email = True
    run_id = begin_run(
        run_class="pandas",
        variant_slug="core_etf_top1_bakeoff",
        instrument="SPMO_TOP1_CORE_BAKEOFF",
        hub_path=str(OUT.relative_to(REPO)),
        notes="core ETF x Top1 bake-off vs S3_retain_0",
    )
    try:
        payload = run(quick=args.quick)
        complete_run(run_id, meta=payload["findings"])
        if email:
            atts = [CHARTS / n for n in ("twr_rank.png", "nav_overlay.png", "risk_return.png") if (CHARTS / n).exists()]
            rid = send_email(
                subject="potions: core ETF × Top1 bake-off vs SPMO/Top1",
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
            send_email(subject="potions: core ETF Top1 bake-off FAILED", body=err[-4000:], to=args.to)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
