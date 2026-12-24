"""Index-regime (GTAA / Faber) exposure gate on annual momentum books.

Research only:
  python -m live.index_regime_200dma_gate --email
  python -m live.index_regime_200dma_gate --email --quick
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import time
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .annual_momentum_engine import (
    START_CAPITAL,
    buy_hold_etf,
    load_panel,
    make_momentum_select,
    metrics_from_equity,
    simulate_annual,
    univ_sp500,
)
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "index_regime_200dma_gate"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _fmt_pct(x: float) -> str:
    return "n/a" if x is None or (not np.isfinite(x)) else f"{100.0 * float(x):.1f}%"


def _fmt_num(x: float) -> str:
    return "n/a" if x is None or (not np.isfinite(x)) else f"{float(x):.2f}"


def _safe_slug(label: str) -> str:
    s = "".join(ch if (ch.isalnum() or ch in ("_", "-", ".")) else "_" for ch in str(label))
    return s.strip("_").lower()


def _finite_or_none(v):
    try:
        x = float(v)
    except Exception:
        return None
    return x if np.isfinite(x) else None


def _equity_to_returns(eq: pd.DataFrame) -> pd.Series:
    d = eq.copy()
    d["date"] = pd.to_datetime(d["date"])
    d = d.sort_values("date")
    s = d.set_index("date")["equity"].astype(float)
    r = s.pct_change().replace([np.inf, -np.inf], np.nan).fillna(0.0)
    r.name = "ret"
    return r


def _returns_to_equity(
    r: pd.Series, *, capital: float = START_CAPITAL, exposure: Optional[pd.Series] = None
) -> pd.DataFrame:
    rs = r.copy().replace([np.inf, -np.inf], np.nan).fillna(0.0)
    eq = capital * (1.0 + rs).cumprod()
    out = pd.DataFrame({"date": eq.index, "equity": eq.values})
    if exposure is not None:
        ex = exposure.reindex(eq.index).fillna(0.0)
        out["exposure"] = ex.values
    return out


def _series_from_csv(path: Path, symbol: str) -> Optional[pd.Series]:
    try:
        df = pd.read_csv(path)
    except Exception:
        return None
    if df.empty:
        return None
    date_col = "date" if "date" in df.columns else df.columns[0]
    val_col = "adj_close" if "adj_close" in df.columns else ("close" if "close" in df.columns else df.columns[-1])
    try:
        df[date_col] = pd.to_datetime(df[date_col])
        s = df.set_index(date_col)[val_col].astype(float).sort_index()
    except Exception:
        return None
    s.name = symbol
    return s.dropna()


def _download_yf_series(symbol: str, *, retries: int = 4) -> Optional[pd.Series]:
    delay = 1.0
    for attempt in range(1, retries + 1):
        try:
            import yfinance as yf

            raw = yf.download(symbol, start="2007-01-01", progress=False, auto_adjust=True)
            if raw is not None and len(raw):
                col = "Close" if "Close" in raw.columns else raw.columns[0]
                s = raw[col].astype(float).sort_index().dropna()
                s.name = symbol
                return s
        except Exception as exc:
            _progress(f"yfinance {symbol} attempt {attempt}/{retries} failed: {exc}")
        if attempt < retries:
            time.sleep(delay)
            delay *= 2.0
    return None


def _ensure_etf_series(md, symbol: str) -> bool:
    sym = str(symbol).upper().replace(".", "-")
    if sym in md.close.columns:
        existing = md.close[sym].dropna()
        if len(existing) >= 300:
            md.etf[sym] = existing
            return True
    if sym in md.etf and len(md.etf[sym].dropna()) >= 300:
        return True

    cache_paths = [
        REPO / "live" / "state" / "biotech_trend_cycle_study" / "cache" / f"{sym}_daily.csv",
        REPO / "live" / "state" / "top1_heikin_ashi_strategy" / "cache" / f"{sym}_daily.csv",
        REPO / "live" / "state" / "yorb_cross_cap_portfolio_study" / "cache" / f"{sym}_daily.csv",
        REPO / "live" / "state" / "annual_momentum_independent_validation" / "cache" / f"{sym}_daily.csv",
        REPO / "live" / "state" / "vol_target_overlay" / "cache" / f"{sym}_daily.csv",
    ]
    for p in cache_paths:
        s = _series_from_csv(p, sym) if p.exists() else None
        if s is not None and len(s):
            md.etf[sym] = s
            md.close[sym] = s.reindex(md.close.index)
            md.open[sym] = md.close[sym].shift(1).fillna(md.close[sym])
            return True

    for p in sorted((REPO / "live" / "state").glob(f"**/cache/{sym}_daily.csv")):
        s = _series_from_csv(p, sym)
        if s is not None and len(s):
            md.etf[sym] = s
            md.close[sym] = s.reindex(md.close.index)
            md.open[sym] = md.close[sym].shift(1).fillna(md.close[sym])
            return True

    s = _download_yf_series(sym)
    if s is None or s.empty:
        return False
    out_cache = REPO / "live" / "state" / "annual_momentum_independent_validation" / "cache"
    out_cache.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"date": s.index, "adj_close": s.values}).to_csv(out_cache / f"{sym}_daily.csv", index=False)
    md.etf[sym] = s
    md.close[sym] = s.reindex(md.close.index)
    md.open[sym] = md.close[sym].shift(1).fillna(md.close[sym])
    return True


def _cash_returns(md, index: pd.DatetimeIndex) -> pd.Series:
    if "SHY" in md.etf:
        s = md.etf["SHY"].dropna().sort_index()
    elif "SHY" in md.close.columns:
        s = md.close["SHY"].dropna().sort_index()
    else:
        raise RuntimeError("SHY is required for cash return overlay but was not loaded.")
    r = s.pct_change().replace([np.inf, -np.inf], np.nan)
    return r.reindex(index).fillna(0.0)


def _px(md, symbol: str) -> pd.Series:
    sym = str(symbol).upper().replace(".", "-")
    if sym in md.etf and len(md.etf[sym].dropna()):
        return md.etf[sym].dropna().sort_index()
    if sym in md.close.columns:
        return md.close[sym].dropna().sort_index()
    raise RuntimeError(f"{sym} price series unavailable")


def regime_sma_daily(px: pd.Series, window: int, index: pd.DatetimeIndex) -> pd.Series:
    """Risk-on when price > SMA(window); lagged 1 day (causal)."""
    s = px.reindex(index.union(px.index)).sort_index().ffill()
    sma = s.rolling(window, min_periods=window).mean()
    on = (s > sma).astype(float)
    return on.reindex(index).shift(1).fillna(0.0)


def regime_sma_10mo(px: pd.Series, index: pd.DatetimeIndex) -> pd.Series:
    """Faber GTAA: month-end close > SMA of last 10 month-end closes → risk-on next month."""
    me = px.resample("M").last().dropna()
    sma10 = me.rolling(10, min_periods=10).mean()
    on_me = (me > sma10).astype(float)
    # Decision at month-end applies to NEXT month's sessions.
    on_next = on_me.shift(1)
    # Map to daily: for each day, use the prior month-end decision (already shifted).
    daily = on_next.reindex(index, method="ffill").fillna(0.0)
    return daily


def regime_spy_qqq_confirm(spy: pd.Series, qqq: pd.Series, window: int, index: pd.DatetimeIndex) -> pd.Series:
    a = regime_sma_daily(spy, window, index)
    b = regime_sma_daily(qqq, window, index)
    return (a * b).clip(0.0, 1.0)


def _n_switches(regime: pd.Series) -> int:
    r = regime.fillna(0.0).astype(float)
    if len(r) < 2:
        return 0
    return int((r.diff().abs() > 0).sum())


def _switch_rows(book: str, variant: str, regime: pd.Series) -> List[Dict]:
    r = regime.fillna(0.0).astype(float)
    d = r.diff()
    flips = d[d.abs() > 0]
    rows = []
    for dt, delta in flips.items():
        rows.append(
            {
                "book": book,
                "variant": variant,
                "date": pd.Timestamp(dt).date(),
                "year": int(pd.Timestamp(dt).year),
                "to_risk_on": bool(delta > 0),
            }
        )
    return rows


def _render_html(summary_df: pd.DataFrame, stance: str, window_label: str, caveats: Sequence[str]) -> str:
    head = (
        "<tr><th>Book</th><th>Variant</th><th>CAGR</th><th>MDD</th><th>Calmar</th>"
        "<th>Avg Exp</th><th>Switches</th><th>Time Cash</th></tr>"
    )
    rows = []
    for _, r in summary_df.iterrows():
        rows.append(
            "<tr>"
            f"<td>{html_lib.escape(str(r['book']))}</td>"
            f"<td>{html_lib.escape(str(r['variant']))}</td>"
            f"<td>{html_lib.escape(_fmt_pct(r['cagr']))}</td>"
            f"<td>{html_lib.escape(_fmt_pct(r['mdd']))}</td>"
            f"<td>{html_lib.escape(_fmt_num(r['calmar']))}</td>"
            f"<td>{html_lib.escape(_fmt_pct(r['avg_exposure']))}</td>"
            f"<td>{int(r['n_switches'])}</td>"
            f"<td>{html_lib.escape(_fmt_pct(r['time_in_cash_frac']))}</td>"
            "</tr>"
        )
    caveat_html = "".join(f"<li>{html_lib.escape(c)}</li>" for c in caveats) or "<li>none</li>"
    return f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; font-size: 14px; color: #1f2328; }}
    table {{ border-collapse: collapse; width: 100%; margin-top: 8px; }}
    th, td {{ border: 1px solid #d0d7de; padding: 6px 8px; text-align: left; }}
    th {{ background: #f6f8fa; }}
    code {{ background: #f6f8fa; padding: 1px 4px; border-radius: 4px; }}
  </style>
</head>
<body>
  <h2>Index regime 200DMA gate — research</h2>
  <p>Hub: <code>live/state/index_regime_200dma_gate/</code> · Window: {html_lib.escape(window_label)}</p>
  <table>
    {head}
    {''.join(rows)}
  </table>
  <p><strong>Stance:</strong> {html_lib.escape(stance)}</p>
  <p><strong>Data caveats</strong></p>
  <ul>{caveat_html}</ul>
</body>
</html>"""


def run(*, quick: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    md = load_panel(etf_extra=["SHY", "SPY", "QQQ", "SPMO"])
    for sym in ("SHY", "SPY"):
        if not _ensure_etf_series(md, sym):
            raise RuntimeError(f"Unable to load {sym} after cache lookup + yfinance retries.")
    qqq_ok = _ensure_etf_series(md, "QQQ")
    spmo_ok = _ensure_etf_series(md, "SPMO")

    start_year = 2016 if quick else 2011
    start = pd.Timestamp(f"{start_year}-01-01")
    end_ts = pd.Timestamp(md.close.index.max())
    end = pd.Timestamp(min(end_ts, pd.Timestamp("2026-12-31")))
    if end <= start:
        raise RuntimeError("No usable panel window for index_regime_200dma_gate.")
    _progress(f"window {start.date()} -> {end.date()}")

    u500 = univ_sp500(md)
    top1_select = make_momentum_select(md, u500, 1, univ_label="sp500")
    top3_select = make_momentum_select(md, u500, 3, univ_label="sp500")

    base_books: Dict[str, pd.DataFrame] = {}
    for name, select_fn in (("top1_raw", top1_select), ("top3_raw", top3_select)):
        _progress(f"simulate {name}")
        sim = simulate_annual(
            md,
            name=name,
            causality="annual rank uses prior-year returns; yearly reselect at year open",
            start=str(start.date()),
            end=str(end.date()),
            capital=START_CAPITAL,
            select_fn=select_fn,
            mode="reselect_annual",
            cost_bps=10.0,
        )
        if sim.equity.empty:
            raise RuntimeError(f"{name} returned empty equity.")
        base_books[name] = sim.equity.copy()

    spy_bh = buy_hold_etf(md, "SPY", str(start.date()), str(end.date()), capital=START_CAPITAL)
    if not spy_bh.empty:
        base_books["spy_bh"] = spy_bh
    if spmo_ok:
        spmo_bh = buy_hold_etf(md, "SPMO", str(start.date()), str(end.date()), capital=START_CAPITAL)
        if not spmo_bh.empty:
            base_books["spmo_bh"] = spmo_bh

    spy = _px(md, "SPY")
    qqq = _px(md, "QQQ") if qqq_ok else None
    caveats: List[str] = []
    if not qqq_ok:
        caveats.append("QQQ unavailable — skipped SPY+QQQ confirm variant.")
    if not spmo_ok:
        caveats.append("SPMO unavailable — skipped SPMO B&H baseline.")

    # Regime variants keyed by label → factory(index) -> Series
    def build_regimes(index: pd.DatetimeIndex) -> Dict[str, pd.Series]:
        regs = {
            "sma150": regime_sma_daily(spy, 150, index),
            "sma200": regime_sma_daily(spy, 200, index),
            "sma10mo": regime_sma_10mo(spy, index),
        }
        if qqq is not None:
            regs["sma200_qqq_confirm"] = regime_spy_qqq_confirm(spy, qqq, 200, index)
        return regs

    overlay_books = ["top1_raw", "top3_raw"]
    if "spy_bh" in base_books:
        overlay_books.append("spy_bh")  # GTAA reference

    summary_rows: List[Dict] = []
    switch_rows: List[Dict] = []
    all_equity: Dict[str, pd.DataFrame] = {}
    regime_for_chart: Optional[Tuple[str, pd.Series]] = None

    for book, eq0 in base_books.items():
        eq = eq0.copy()
        eq["date"] = pd.to_datetime(eq["date"])
        eq = eq.sort_values("date")
        all_equity[book] = eq[["date", "equity"]].copy()
        eq.to_csv(EQDIR / f"{_safe_slug(book)}.csv", index=False)

        m = metrics_from_equity(eq, START_CAPITAL)
        summary_rows.append(
            {
                "book": book,
                "variant": "raw",
                "cagr": float(m.get("cagr", np.nan)),
                "mdd": float(m.get("mdd", np.nan)),
                "calmar": float(m.get("calmar", np.nan)),
                "sharpe": float(m.get("sharpe", np.nan)),
                "sortino": float(m.get("sortino", np.nan)),
                "final": float(m.get("final", np.nan)),
                "years": float(m.get("years", np.nan)),
                "avg_exposure": 1.0,
                "n_switches": 0,
                "time_in_cash_frac": 0.0,
            }
        )

        if book not in overlay_books:
            continue

        r_strat = _equity_to_returns(eq)
        r_cash = _cash_returns(md, r_strat.index)
        regimes = build_regimes(r_strat.index)
        if regime_for_chart is None and "sma200" in regimes:
            regime_for_chart = ("sma200", regimes["sma200"])

        for vname, regime in regimes.items():
            r_ov = regime * r_strat + (1.0 - regime) * r_cash
            eq_ov = _returns_to_equity(r_ov, exposure=regime)
            label = f"{book}__{vname}"
            all_equity[label] = eq_ov[["date", "equity"]].copy()

            out_df = pd.DataFrame(
                {
                    "date": eq_ov["date"],
                    "equity": eq_ov["equity"],
                    "ret_overlay": r_ov.reindex(pd.to_datetime(eq_ov["date"])).values,
                    "exposure": regime.reindex(pd.to_datetime(eq_ov["date"])).values,
                }
            )
            out_df.to_csv(EQDIR / f"{_safe_slug(label)}.csv", index=False)

            mm = metrics_from_equity(eq_ov, START_CAPITAL)
            n_sw = _n_switches(regime)
            switch_rows.extend(_switch_rows(book, vname, regime))
            summary_rows.append(
                {
                    "book": book,
                    "variant": vname,
                    "cagr": float(mm.get("cagr", np.nan)),
                    "mdd": float(mm.get("mdd", np.nan)),
                    "calmar": float(mm.get("calmar", np.nan)),
                    "sharpe": float(mm.get("sharpe", np.nan)),
                    "sortino": float(mm.get("sortino", np.nan)),
                    "final": float(mm.get("final", np.nan)),
                    "years": float(mm.get("years", np.nan)),
                    "avg_exposure": float(regime.mean()),
                    "n_switches": n_sw,
                    "time_in_cash_frac": float(1.0 - regime.mean()),
                }
            )

    summary = pd.DataFrame(summary_rows)
    summary = summary.sort_values(["book", "variant"]).reset_index(drop=True)
    summary.to_csv(OUT / "summary.csv", index=False)

    switches = pd.DataFrame(switch_rows)
    if len(switches):
        switches = switches.sort_values(["variant", "date"]).reset_index(drop=True)
    switches.to_csv(OUT / "switches.csv", index=False)

    # Equity chart: raw Top1/Top3 + sma200 overlays
    fig, ax = plt.subplots(figsize=(11.5, 5.5))
    for book in ("top1_raw", "top3_raw", "spy_bh"):
        if book not in all_equity:
            continue
        eq = all_equity[book]
        ax.plot(pd.to_datetime(eq["date"]), eq["equity"], lw=1.4, label=book)
        rep = f"{book}__sma200"
        if rep in all_equity:
            ov = all_equity[rep]
            ax.plot(pd.to_datetime(ov["date"]), ov["equity"], lw=1.0, ls="--", label=rep)
    ax.set_yscale("log")
    ax.set_title("Index-regime gate equity (raw vs SMA200)")
    ax.grid(True, alpha=0.25)
    ax.legend(fontsize=8, ncol=2)
    fig.tight_layout()
    fig.savefig(CHARTS / "equity.png", dpi=140)
    plt.close(fig)

    # Regime chart: SPY vs SMA200 with risk-off shading
    fig, ax = plt.subplots(figsize=(11.5, 4.8))
    spy_w = spy.loc[start:end]
    sma200 = spy_w.rolling(200, min_periods=200).mean()
    ax.plot(spy_w.index, spy_w.values, color="#0969da", lw=1.1, label="SPY")
    ax.plot(sma200.index, sma200.values, color="#bf8700", lw=1.0, label="SMA200")
    if regime_for_chart is not None:
        reg = regime_for_chart[1].reindex(spy_w.index).fillna(0.0)
        off = reg < 0.5
        # shade contiguous off regions
        in_off = False
        start_off = None
        for dt, is_off in off.items():
            if is_off and not in_off:
                in_off = True
                start_off = dt
            elif (not is_off) and in_off:
                ax.axvspan(start_off, dt, color="#cf222e", alpha=0.12)
                in_off = False
        if in_off and start_off is not None:
            ax.axvspan(start_off, spy_w.index[-1], color="#cf222e", alpha=0.12)
    ax.set_title("SPY vs SMA200 (red = risk-off regime, lagged)")
    ax.grid(True, alpha=0.25)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(CHARTS / "regime.png", dpi=140)
    plt.close(fig)

    # Exposure bars
    exp = summary[summary["variant"] != "raw"].copy()
    if len(exp):
        exp["cfg"] = exp["book"] + " / " + exp["variant"]
        fig, ax = plt.subplots(figsize=(12, 5.0))
        ax.bar(np.arange(len(exp)), exp["avg_exposure"].values, color="#0969da")
        ax.set_xticks(np.arange(len(exp)))
        ax.set_xticklabels(exp["cfg"].tolist(), rotation=65, ha="right", fontsize=8)
        ax.set_ylim(0.0, 1.02)
        ax.set_ylabel("Average exposure")
        ax.set_title("Index-regime average exposure")
        ax.grid(True, axis="y", alpha=0.25)
        fig.tight_layout()
        fig.savefig(CHARTS / "exposure.png", dpi=140)
        plt.close(fig)

    # Stance vs raw Top1 and vs prior vol-target result
    stance_lines: List[str] = []
    for book in ("top1_raw", "top3_raw"):
        raw = summary[(summary["book"] == book) & (summary["variant"] == "raw")]
        ov = summary[(summary["book"] == book) & (summary["variant"] != "raw")]
        if raw.empty or ov.empty:
            continue
        raw_row = raw.iloc[0]
        best = ov.sort_values("calmar", ascending=False).iloc[0]
        stance_lines.append(
            "%s: best %s Calmar %s (raw %s); MDD %s→%s; CAGR %s→%s; avg exp %s; switches %d"
            % (
                book,
                best["variant"],
                _fmt_num(best["calmar"]),
                _fmt_num(raw_row["calmar"]),
                _fmt_pct(raw_row["mdd"]),
                _fmt_pct(best["mdd"]),
                _fmt_pct(raw_row["cagr"]),
                _fmt_pct(best["cagr"]),
                _fmt_pct(best["avg_exposure"]),
                int(best["n_switches"]),
            )
        )
    t1_raw = summary[(summary["book"] == "top1_raw") & (summary["variant"] == "raw")]
    t1_ov = summary[(summary["book"] == "top1_raw") & (summary["variant"] != "raw")]
    if len(t1_raw) and len(t1_ov):
        rr = t1_raw.iloc[0]
        bb = t1_ov.sort_values("calmar", ascending=False).iloc[0]
        mdd_cut = abs(float(rr["mdd"])) - abs(float(bb["mdd"]))
        cagr_drag = float(rr["cagr"]) - float(bb["cagr"])
        if mdd_cut > 0.15 and cagr_drag < 0.12:
            stance = (
                "Index regime cuts Top1 drawdown meaningfully with moderate CAGR give-up "
                "(compare vs vol-target which cut more DD but with larger CAGR drag)."
            )
        elif mdd_cut > 0.05:
            stance = "Index regime reduces Top1 MDD some; whipsaw/CAGR trade-off is mixed vs vol-target."
        else:
            stance = "Index regime does not reliably tame Top1 MDD in this window."
    else:
        stance = "Insufficient Top1 overlay comparisons."

    lines = [
        "# Index regime 200DMA gate",
        "",
        "Research only. Portfolio-level SPY trend filter (GTAA / Faber-style) overlaid on",
        "annual relative-momentum books. Cash proxy = SHY.",
        "",
        "## Causality handling",
        "",
        "- Daily SMA150/SMA200: computed from prices ≤ t; regime applied with `.shift(1)` so",
        "  today's return uses yesterday's on/off decision.",
        "- 10-month Faber: month-end close vs SMA of last 10 month-end closes; decision shifted",
        "  one month and forward-filled to sessions of the *next* month (no same-month lookahead).",
        "- SPY+QQQ confirm: both must be risk-on (each lagged) to stay invested.",
        "",
        f"Window: {start.date()} -> {end.date()}",
        "",
        "## Results",
        "",
        "| Book | Variant | CAGR | MDD | Calmar | Sharpe | Avg Exp | Switches | Time Cash | Final | Years |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in summary.iterrows():
        lines.append(
            "| %s | %s | %s | %s | %s | %s | %s | %d | %s | $%.0f | %.2f |"
            % (
                r["book"],
                r["variant"],
                _fmt_pct(r["cagr"]),
                _fmt_pct(r["mdd"]),
                _fmt_num(r["calmar"]),
                _fmt_num(r["sharpe"]),
                _fmt_pct(r["avg_exposure"]),
                int(r["n_switches"]),
                _fmt_pct(r["time_in_cash_frac"]),
                float(r["final"]),
                float(r["years"]),
            )
        )
    lines += ["", "## Stance", "", f"- {stance}"]
    if stance_lines:
        lines.append("")
        lines.extend(f"- {s}" for s in stance_lines)
    lines += ["", "## Data caveats", ""]
    if caveats:
        lines.extend(f"- {c}" for c in caveats)
    else:
        lines.append("- none")
    lines += [
        "",
        "## Artifacts",
        "",
        "- summary.csv, switches.csv, charts/equity.png, charts/regime.png, charts/exposure.png, equity/*.csv",
        "",
    ]
    (OUT / "SUMMARY.md").write_text("\n".join(lines), encoding="utf-8")

    mail_df = summary[
        ["book", "variant", "cagr", "mdd", "calmar", "avg_exposure", "n_switches", "time_in_cash_frac"]
    ].copy()
    mail_df["cagr"] = mail_df["cagr"].map(_fmt_pct)
    mail_df["mdd"] = mail_df["mdd"].map(_fmt_pct)
    mail_df["calmar"] = mail_df["calmar"].map(_fmt_num)
    mail_df["avg_exposure"] = mail_df["avg_exposure"].map(_fmt_pct)
    mail_df["time_in_cash_frac"] = mail_df["time_in_cash_frac"].map(_fmt_pct)
    body = "\n".join(
        [
            "index_regime_200dma_gate — research",
            "Hub: live/state/index_regime_200dma_gate/",
            f"Window: {start.date()} -> {end.date()}",
            "",
            mail_df.to_string(index=False),
            "",
            f"Stance: {stance}",
            "",
            "Causality: SMA decisions lagged 1 day; 10mo Faber decision applies to next month only.",
        ]
    )
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    html_body = _render_html(summary, stance=stance, window_label=f"{start.date()} -> {end.date()}", caveats=caveats)
    (OUT / "EMAIL.html").write_text(html_body, encoding="utf-8")

    findings = {
        "window": [str(start.date()), str(end.date())],
        "stance": stance,
        "stance_lines": stance_lines,
        "caveats": caveats,
    }
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps({"ok": True, "findings": findings}, indent=2, default=str), encoding="utf-8"
    )
    return {"summary": summary, "body": body, "html": html_body, "findings": findings}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    ap.add_argument("--quick", action="store_true")
    args = ap.parse_args()

    email = bool(args.email) and not args.no_email
    if (not args.email) and (not args.no_email):
        email = True

    run_id = begin_run(
        run_class="backtest",
        variant_slug="index_regime_200dma_gate",
        instrument="EQUITIES_US",
        hub_path=str(OUT),
        engine="annual_momentum_engine",
    )
    try:
        payload = run(quick=args.quick)
        summary = payload["summary"]
        primary = summary[(summary["book"] == "top1_raw") & (summary["variant"] == "raw")]
        if primary.empty:
            primary = summary.iloc[[0]]
        p = primary.iloc[0]
        complete_run(
            run_id,
            net_usd=_finite_or_none(float(p["final"]) - START_CAPITAL),
            sharpe=_finite_or_none(p["sharpe"]),
            calmar=_finite_or_none(p["calmar"]),
            n_years=_finite_or_none(p["years"]),
            meta=payload["findings"],
        )
        if email:
            attachments = [CHARTS / "equity.png"] if (CHARTS / "equity.png").exists() else None
            rid = send_email(
                subject="potions: index regime 200DMA gate — research",
                body=payload["body"],
                html=payload["html"],
                to=args.to,
                attachments=attachments,
            )
            _progress(f"email sent: {rid}")
        _progress("done")
    except Exception:
        err = traceback.format_exc()
        _progress(err)
        try:
            fail_run(run_id, notes=err[-4000:])
        except Exception:
            pass
        try:
            send_email(subject="potions: index regime 200DMA gate FAILED", body=err[-4000:], to=args.to)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
