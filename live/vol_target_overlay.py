"""Volatility-target overlay research driver.

Research-only study:
  python -m live.vol_target_overlay --email
  python -m live.vol_target_overlay --email --quick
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
OUT = REPO / "live" / "state" / "vol_target_overlay"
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


def _equity_to_returns(eq: pd.DataFrame) -> pd.Series:
    d = eq.copy()
    d["date"] = pd.to_datetime(d["date"])
    d = d.sort_values("date")
    s = d.set_index("date")["equity"].astype(float)
    r = s.pct_change().replace([np.inf, -np.inf], np.nan).fillna(0.0)
    r.name = "ret"
    return r


def _returns_to_equity(r: pd.Series, *, capital: float = START_CAPITAL, exposure: Optional[pd.Series] = None) -> pd.DataFrame:
    rs = r.copy().replace([np.inf, -np.inf], np.nan).fillna(0.0)
    eq = capital * (1.0 + rs).cumprod()
    out = pd.DataFrame({"date": eq.index, "equity": eq.values})
    if exposure is not None:
        ex = exposure.reindex(eq.index).fillna(0.0)
        out["exposure"] = ex.values
    return out


def _cash_returns(md, index: pd.DatetimeIndex) -> pd.Series:
    if "SHY" in md.etf:
        s = md.etf["SHY"].dropna().sort_index()
    elif "SHY" in md.close.columns:
        s = md.close["SHY"].dropna().sort_index()
    else:
        raise RuntimeError("SHY is required for cash return overlay but was not loaded.")
    r = s.pct_change().replace([np.inf, -np.inf], np.nan)
    return r.reindex(index).fillna(0.0)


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


def _vol_target_overlay(
    r_strat: pd.Series,
    r_cash: pd.Series,
    *,
    target_vol: float,
    win: int,
) -> Tuple[pd.Series, pd.Series]:
    rv = r_strat.rolling(win).std() * np.sqrt(252.0)
    w = (target_vol / rv.replace(0.0, np.nan)).replace([np.inf, -np.inf], np.nan)
    w = w.clip(lower=0.0, upper=1.0).shift(1).fillna(0.0)
    r_overlay = (w * r_strat) + ((1.0 - w) * r_cash.reindex(r_strat.index).fillna(0.0))
    return r_overlay, w


def _parse_annual_selected(annual_df: pd.DataFrame) -> Dict[int, List[str]]:
    out: Dict[int, List[str]] = {}
    if annual_df is None or annual_df.empty or "selected" not in annual_df.columns:
        return out
    for _, row in annual_df.iterrows():
        y = int(row["year"])
        picks = [p.strip().upper().replace(".", "-") for p in str(row.get("selected", "")).split(",") if p.strip()]
        out[y] = picks
    return out


def _top3_inverse_vol_returns(md, top3_sim: Dict) -> pd.Series:
    eq = top3_sim["equity"].copy()
    eq["date"] = pd.to_datetime(eq["date"])
    idx = pd.DatetimeIndex(eq["date"])
    idx = idx.sort_values()

    returns = md.close.pct_change().replace([np.inf, -np.inf], np.nan).reindex(idx)
    vols = returns.rolling(60).std().shift(1)
    picks_by_year = _parse_annual_selected(top3_sim["annual"])
    if not picks_by_year:
        raise RuntimeError("Top3 annual selections unavailable; cannot build inverse-vol sleeve.")

    out = pd.Series(0.0, index=idx, name="top3_invvol60_ret")
    for year, gidx in pd.Series(idx, index=idx).groupby(idx.year):
        picks = picks_by_year.get(int(year), [])
        picks = [p for p in picks if p in returns.columns]
        if not picks:
            continue
        sub_r = returns.loc[gidx.index, picks]
        sub_v = vols.loc[gidx.index, picks]
        inv = 1.0 / sub_v.replace(0.0, np.nan)
        w = inv.div(inv.sum(axis=1), axis=0)
        # If no valid inverse-vol weights (warmup / missing), fall back to equal-weight among available returns.
        bad = (w.sum(axis=1).fillna(0.0) <= 0.0)
        if bad.any():
            avail = sub_r.notna().astype(float)
            denom = avail.sum(axis=1).replace(0.0, np.nan)
            w_eq = avail.div(denom, axis=0).fillna(0.0)
            w.loc[bad, :] = w_eq.loc[bad, :]
        day_ret = (w.fillna(0.0) * sub_r.fillna(0.0)).sum(axis=1)
        out.loc[gidx.index] = day_ret.values
    return out.fillna(0.0)


def _render_html(summary_df: pd.DataFrame, stance: str, window_label: str, caveats: Sequence[str]) -> str:
    head = (
        "<tr><th>Book</th><th>Variant</th><th>Target Vol</th><th>Window</th>"
        "<th>CAGR</th><th>MDD</th><th>Calmar</th><th>Avg Exposure</th></tr>"
    )
    rows = []
    for _, r in summary_df.iterrows():
        rows.append(
            "<tr>"
            f"<td>{html_lib.escape(str(r['book']))}</td>"
            f"<td>{html_lib.escape(str(r['variant']))}</td>"
            f"<td>{html_lib.escape(str(r.get('target_vol_label', 'raw')))}</td>"
            f"<td>{html_lib.escape(str(r.get('vol_window_label', 'raw')))}</td>"
            f"<td>{html_lib.escape(_fmt_pct(r['cagr']))}</td>"
            f"<td>{html_lib.escape(_fmt_pct(r['mdd']))}</td>"
            f"<td>{html_lib.escape(_fmt_num(r['calmar']))}</td>"
            f"<td>{html_lib.escape(_fmt_pct(r['avg_exposure']))}</td>"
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
  <h2>Vol target overlay — research</h2>
  <p>Hub: <code>live/state/vol_target_overlay/</code> · Window: {html_lib.escape(window_label)}</p>
  <table>
    {head}
    {''.join(rows)}
  </table>
  <p><strong>Stance:</strong> {html_lib.escape(stance)}</p>
  <p><strong>Data caveats</strong></p>
  <ul>{caveat_html}</ul>
</body>
</html>"""


def _finite_or_none(v):
    try:
        x = float(v)
    except Exception:
        return None
    return x if np.isfinite(x) else None


def run(*, quick: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    md = load_panel(etf_extra=["SHY"])
    if not _ensure_etf_series(md, "SHY"):
        raise RuntimeError("Unable to load SHY after cache lookup + yfinance retries.")
    start_year = 2016 if quick else 2011
    start = pd.Timestamp(f"{start_year}-01-01")
    end_ts = pd.Timestamp(md.close.index.max())
    end = pd.Timestamp(min(end_ts, pd.Timestamp("2026-12-31")))
    if end <= start:
        raise RuntimeError("No usable panel window for vol_target_overlay.")
    _progress(f"window {start.date()} -> {end.date()}")

    u500 = univ_sp500(md)
    top1_select = make_momentum_select(md, u500, 1, univ_label="sp500")
    top3_select = make_momentum_select(md, u500, 3, univ_label="sp500")

    base_books: Dict[str, Dict] = {}
    for name, select_fn in (("top1_raw", top1_select), ("top3_raw", top3_select)):
        _progress(f"simulate {name}")
        sim = simulate_annual(
            md,
            name=name,
            causality="annual rank uses prior-year returns only; yearly reselect at year open",
            start=str(start.date()),
            end=str(end.date()),
            capital=START_CAPITAL,
            select_fn=select_fn,
            mode="reselect_annual",
            cost_bps=10.0,
        )
        if sim.equity.empty:
            raise RuntimeError(f"{name} returned empty equity.")
        base_books[name] = {"equity": sim.equity.copy(), "annual": sim.annual.copy(), "holdings_annual": sim.holdings_annual.copy()}

    # Optional easy blend requested in spec.
    qqq_eq = buy_hold_etf(md, "QQQ", str(start.date()), str(end.date()), capital=START_CAPITAL)
    if not qqq_eq.empty:
        r_q = _equity_to_returns(qqq_eq)
        r_t1 = _equity_to_returns(base_books["top1_raw"]["equity"])
        idx = r_t1.index.intersection(r_q.index)
        r_blend = 0.6 * r_q.reindex(idx).fillna(0.0) + 0.4 * r_t1.reindex(idx).fillna(0.0)
        eq_blend = _returns_to_equity(r_blend)
        base_books["qqq_top1_60_40_raw"] = {"equity": eq_blend, "annual": pd.DataFrame(), "holdings_annual": pd.DataFrame()}
        _progress("built qqq_top1_60_40_raw")

    caveats: List[str] = []
    # (b) inverse-vol sleeve sizing approximation for Top3.
    try:
        r_inv = _top3_inverse_vol_returns(md, base_books["top3_raw"])
        eq_inv = _returns_to_equity(r_inv.reindex(pd.to_datetime(base_books["top3_raw"]["equity"]["date"])).fillna(0.0))
        base_books["top3_invvol60_raw"] = {"equity": eq_inv, "annual": pd.DataFrame(), "holdings_annual": pd.DataFrame()}
        _progress("built top3_invvol60_raw")
    except Exception as exc:
        caveats.append(f"Inverse-vol Top3 sleeve skipped: {exc}")

    target_vols = [0.15] if quick else [0.10, 0.15, 0.20]
    vol_windows = [60] if quick else [20, 60]

    summary_rows: List[Dict] = []
    overlays: Dict[str, Dict] = {}
    all_equity: Dict[str, pd.DataFrame] = {}
    exposure_tracks: Dict[str, pd.Series] = {}

    for book, payload in base_books.items():
        eq = payload["equity"].copy()
        eq["date"] = pd.to_datetime(eq["date"])
        eq = eq.sort_values("date")
        all_equity[book] = eq[["date", "equity"]].copy()
        eq.to_csv(EQDIR / f"{_safe_slug(book)}.csv", index=False)

        m = metrics_from_equity(eq, START_CAPITAL)
        summary_rows.append(
            {
                "book": book,
                "variant": "raw",
                "target_vol": np.nan,
                "target_vol_label": "raw",
                "vol_window": np.nan,
                "vol_window_label": "raw",
                "avg_exposure": 1.0,
                "cagr": float(m.get("cagr", np.nan)),
                "mdd": float(m.get("mdd", np.nan)),
                "calmar": float(m.get("calmar", np.nan)),
                "sharpe": float(m.get("sharpe", np.nan)),
                "sortino": float(m.get("sortino", np.nan)),
                "final": float(m.get("final", np.nan)),
                "years": float(m.get("years", np.nan)),
            }
        )

        r_strat = _equity_to_returns(eq)
        r_cash = _cash_returns(md, r_strat.index)
        for tv in target_vols:
            for win in vol_windows:
                r_overlay, w = _vol_target_overlay(r_strat, r_cash, target_vol=tv, win=win)
                eq_overlay = _returns_to_equity(r_overlay, exposure=w)
                label = f"{book}__vt{int(tv * 100)}_w{win}"
                all_equity[label] = eq_overlay[["date", "equity"]].copy()
                overlays[label] = {"book": book, "target_vol": tv, "vol_window": win, "exposure": w}
                exposure_tracks[label] = w

                out_df = pd.DataFrame(
                    {
                        "date": eq_overlay["date"],
                        "equity": eq_overlay["equity"],
                        "ret_overlay": r_overlay.reindex(pd.to_datetime(eq_overlay["date"])).values,
                        "exposure": w.reindex(pd.to_datetime(eq_overlay["date"])).values,
                    }
                )
                out_df.to_csv(EQDIR / f"{_safe_slug(label)}.csv", index=False)

                mm = metrics_from_equity(eq_overlay, START_CAPITAL)
                summary_rows.append(
                    {
                        "book": book,
                        "variant": "vol_target",
                        "target_vol": float(tv),
                        "target_vol_label": f"{int(tv * 100)}%",
                        "vol_window": int(win),
                        "vol_window_label": str(int(win)),
                        "avg_exposure": float(w.mean()),
                        "cagr": float(mm.get("cagr", np.nan)),
                        "mdd": float(mm.get("mdd", np.nan)),
                        "calmar": float(mm.get("calmar", np.nan)),
                        "sharpe": float(mm.get("sharpe", np.nan)),
                        "sortino": float(mm.get("sortino", np.nan)),
                        "final": float(mm.get("final", np.nan)),
                        "years": float(mm.get("years", np.nan)),
                    }
                )

    summary = pd.DataFrame(summary_rows)
    summary = summary.sort_values(["book", "variant", "target_vol", "vol_window"], na_position="first").reset_index(drop=True)
    summary.to_csv(OUT / "summary.csv", index=False)

    # Equity chart: each raw plus representative vt15/w60 overlay when present.
    fig, ax = plt.subplots(figsize=(11.5, 5.5))
    for book in sorted(base_books.keys()):
        eq = all_equity[book]
        ax.plot(pd.to_datetime(eq["date"]), eq["equity"], lw=1.3, label=book)
        rep = f"{book}__vt15_w60"
        if rep in all_equity:
            ov = all_equity[rep]
            ax.plot(pd.to_datetime(ov["date"]), ov["equity"], lw=1.0, ls="--", label=rep)
    ax.set_yscale("log")
    ax.set_title("Vol-target overlay equity (raw vs vt15/w60 representative)")
    ax.grid(True, alpha=0.25)
    ax.legend(fontsize=7, ncol=2)
    fig.tight_layout()
    fig.savefig(CHARTS / "equity.png", dpi=140)
    plt.close(fig)

    # Exposure chart: average exposure bars for each overlay configuration.
    exp = summary[summary["variant"] == "vol_target"].copy()
    exp["cfg"] = exp.apply(lambda r: f"{r['book']} vt{int(round(100 * float(r['target_vol'])))} w{int(r['vol_window'])}", axis=1)
    fig, ax = plt.subplots(figsize=(12, 5.0))
    ax.bar(np.arange(len(exp)), exp["avg_exposure"].values, color="#0969da")
    ax.set_xticks(np.arange(len(exp)))
    ax.set_xticklabels(exp["cfg"].tolist(), rotation=65, ha="right", fontsize=8)
    ax.set_ylim(0.0, 1.02)
    ax.set_ylabel("Average exposure")
    ax.set_title("Vol-target average exposure by configuration")
    ax.grid(True, axis="y", alpha=0.25)
    fig.tight_layout()
    fig.savefig(CHARTS / "exposure.png", dpi=140)
    plt.close(fig)

    # Stance: compare best-calmar overlay per book vs raw.
    stance_lines: List[str] = []
    stance_data: List[Dict] = []
    for book in sorted(base_books.keys()):
        raw = summary[(summary["book"] == book) & (summary["variant"] == "raw")]
        ov = summary[(summary["book"] == book) & (summary["variant"] == "vol_target")]
        if raw.empty or ov.empty:
            continue
        raw_row = raw.iloc[0]
        best = ov.sort_values("calmar", ascending=False).iloc[0]
        mdd_improve_pp = 100.0 * (abs(float(raw_row["mdd"])) - abs(float(best["mdd"])))
        cagr_delta_pp = 100.0 * (float(best["cagr"]) - float(raw_row["cagr"]))
        stance_data.append(
            {
                "book": book,
                "best_cfg": f"vt{int(round(100 * float(best['target_vol'])))}_w{int(best['vol_window'])}",
                "mdd_improve_pp": mdd_improve_pp,
                "cagr_delta_pp": cagr_delta_pp,
                "avg_exposure": float(best["avg_exposure"]),
            }
        )
        stance_lines.append(
            f"{book}: best {stance_data[-1]['best_cfg']} improves MDD by {mdd_improve_pp:.1f}pp "
            f"with CAGR delta {cagr_delta_pp:+.1f}pp (avg exp {_fmt_pct(float(best['avg_exposure']))})."
        )
    if stance_data:
        mean_improve = float(np.mean([x["mdd_improve_pp"] for x in stance_data]))
        mean_cagr_delta = float(np.mean([x["cagr_delta_pp"] for x in stance_data]))
        if (mean_improve > 8.0) and (mean_cagr_delta > -2.5):
            stance = "Overlay meaningfully reduces MDD with acceptable CAGR give-up."
        elif mean_improve > 0.0:
            stance = "Overlay reduces MDD, but CAGR drag is material in some books."
        else:
            stance = "Overlay does not improve drawdown enough versus CAGR trade-off."
    else:
        stance = "Insufficient overlay comparisons to form stance."

    lines = [
        "# Vol target overlay",
        "",
        "Research only. Daily volatility targeting overlay applied to annual momentum books.",
        "",
        "## Causality handling",
        "",
        "- Strategy returns are derived from finished daily equity curves.",
        "- Realized vol uses trailing rolling windows; exposure is lagged one day (`shift(1)`).",
        "- Exposure is clipped to [0, 1] (no leverage). Residual allocation earns SHY cash return.",
        "- Inverse-vol Top3 sleeve uses trailing 60-day vol shifted one day for per-name weights.",
        "",
        f"Window: {start.date()} -> {end.date()}",
        "",
        "## Results",
        "",
        "| Book | Variant | Target Vol | Window | CAGR | MDD | Calmar | Sharpe | Sortino | Avg Exposure | Final | Years |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in summary.iterrows():
        lines.append(
            "| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | $%.0f | %.2f |"
            % (
                r["book"],
                r["variant"],
                r["target_vol_label"],
                r["vol_window_label"],
                _fmt_pct(r["cagr"]),
                _fmt_pct(r["mdd"]),
                _fmt_num(r["calmar"]),
                _fmt_num(r["sharpe"]),
                _fmt_num(r["sortino"]),
                _fmt_pct(r["avg_exposure"]),
                float(r["final"]),
                float(r["years"]),
            )
        )
    lines += [
        "",
        "## Stance",
        "",
        f"- {stance}",
    ]
    if stance_lines:
        lines.append("")
        lines.extend(f"- {s}" for s in stance_lines)
    lines += [
        "",
        "## Data caveats",
        "",
    ]
    if caveats:
        lines.extend(f"- {c}" for c in caveats)
    else:
        lines.append("- none")
    lines += [
        "",
        "## Artifacts",
        "",
        "- summary.csv, charts/equity.png, charts/exposure.png, equity/*.csv",
        "",
    ]
    summary_md = "\n".join(lines)
    (OUT / "SUMMARY.md").write_text(summary_md, encoding="utf-8")

    mail_df = summary[["book", "variant", "target_vol_label", "vol_window_label", "cagr", "mdd", "calmar", "avg_exposure"]].copy()
    mail_df["cagr"] = mail_df["cagr"].map(_fmt_pct)
    mail_df["mdd"] = mail_df["mdd"].map(_fmt_pct)
    mail_df["calmar"] = mail_df["calmar"].map(_fmt_num)
    mail_df["avg_exposure"] = mail_df["avg_exposure"].map(_fmt_pct)
    body = "\n".join(
        [
            "vol_target_overlay — research",
            "Hub: live/state/vol_target_overlay/",
            f"Window: {start.date()} -> {end.date()}",
            "",
            mail_df.to_string(index=False),
            "",
            f"Stance: {stance}",
            "",
            "Causality: realized-vol and sleeve weights are lagged one day; no leverage > 1.",
        ]
    )
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    html_body = _render_html(summary, stance=stance, window_label=f"{start.date()} -> {end.date()}", caveats=caveats)
    (OUT / "EMAIL.html").write_text(html_body, encoding="utf-8")

    findings = {
        "window": [str(start.date()), str(end.date())],
        "stance": stance,
        "stance_lines": stance_lines,
        "stance_data": stance_data,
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
        variant_slug="vol_target_overlay",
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
                subject="potions: vol target overlay — research",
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
            send_email(subject="potions: vol target overlay FAILED", body=err[-4000:], to=args.to)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
