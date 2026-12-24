"""Dual-momentum cash filter research driver (GEM-style absolute gate).

Research-only study:
  python -m live.dual_momentum_cash_filter --email
  python -m live.dual_momentum_cash_filter --email --quick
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
    make_random_select,
    metrics_from_equity,
    simulate_annual,
    univ_sp500,
)
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "dual_momentum_cash_filter"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _norm_ticker(ticker: str) -> str:
    return str(ticker).strip().upper().replace(".", "-")


def _series_for(md, ticker: str) -> Optional[pd.Series]:
    tk = _norm_ticker(ticker)
    if tk in md.close.columns:
        return md.close[tk].dropna()
    if tk in md.etf:
        return md.etf[tk].dropna()
    return None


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
    sym = _norm_ticker(symbol)
    already = _series_for(md, sym)
    if already is not None and len(already) >= 300:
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

    # Last local fallback: scan cache files in study hubs.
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


def trailing_return(md, ticker: str, asof: pd.Timestamp, lookback_m: int) -> Optional[float]:
    """Return trailing ratio over ~lookback_m*21 sessions ending on/before asof."""
    s = _series_for(md, ticker)
    if s is None or s.empty:
        return None
    s = s[s.index <= pd.Timestamp(asof)]
    lookback_days = int(max(2, lookback_m * 21))
    if len(s) < lookback_days + 1:
        return None
    w = s.iloc[-(lookback_days + 1) :]
    a = float(w.iloc[0])
    b = float(w.iloc[-1])
    if (not np.isfinite(a)) or (not np.isfinite(b)) or a <= 0:
        return None
    return b / a - 1.0


def absolute_momentum_wrap(base_select, md, cash: str, lookback_m: int):
    """Wrap a relative-momentum SelectFn with absolute momentum vs cash ETF."""
    cash_tk = _norm_ticker(cash)

    def fn(year: int, asof: pd.Timestamp) -> Tuple[List[str], str]:
        picks, label = base_select(year, asof)
        cash_ret = trailing_return(md, cash_tk, asof, lookback_m)
        if cash_ret is None:
            # If cash series is unavailable at this decision date, do not force a gate.
            return picks, f"{label}+abs_na"
        kept = []
        for tk in picks:
            r = trailing_return(md, tk, asof, lookback_m)
            if r is not None and r > cash_ret:
                kept.append(tk)
        if not kept:
            return [cash_tk], f"{label}+abs_off"
        return kept, f"{label}+abs_on"

    return fn


def _safe_slug(label: str) -> str:
    s = "".join(ch if (ch.isalnum() or ch in ("_", "-", ".")) else "_" for ch in str(label))
    return s.strip("_").lower()


def _cash_years(sim, cash_symbol: str) -> List[int]:
    cash = _norm_ticker(cash_symbol)
    years: List[int] = []
    annual = sim.annual if sim is not None else pd.DataFrame()
    if annual is not None and not annual.empty and "selected" in annual.columns:
        for _, row in annual.iterrows():
            picks = [p.strip() for p in str(row.get("selected", "")).split(",") if p.strip()]
            if len(picks) == 1 and _norm_ticker(picks[0]) == cash:
                years.append(int(row["year"]))
    if (not years) and sim is not None and sim.holdings_annual is not None and (not sim.holdings_annual.empty):
        for y, grp in sim.holdings_annual.groupby("year"):
            uniq = sorted({_norm_ticker(t) for t in grp["ticker"].astype(str).tolist()})
            if len(uniq) == 1 and uniq[0] == cash:
                years.append(int(y))
    return sorted(set(years))


def _fmt_pct(x: float) -> str:
    return "n/a" if x is None or (not np.isfinite(x)) else f"{100.0 * float(x):.1f}%"


def _fmt_num(x: float) -> str:
    return "n/a" if x is None or (not np.isfinite(x)) else f"{float(x):.2f}"


def _render_html_table(df: pd.DataFrame, stance: str, window_label: str, caveats: Sequence[str]) -> str:
    head = (
        "<tr><th>Book</th><th>CAGR</th><th>MDD</th><th>Calmar</th>"
        "<th>Time In Cash</th><th>Years In Cash</th></tr>"
    )
    rows = []
    for _, r in df.iterrows():
        rows.append(
            "<tr>"
            f"<td>{html_lib.escape(str(r['book']))}</td>"
            f"<td>{html_lib.escape(_fmt_pct(r['cagr']))}</td>"
            f"<td>{html_lib.escape(_fmt_pct(r['mdd']))}</td>"
            f"<td>{html_lib.escape(_fmt_num(r['calmar']))}</td>"
            f"<td>{html_lib.escape(_fmt_pct(r['time_in_cash_frac']))}</td>"
            f"<td>{int(r['n_years_in_cash'])}</td>"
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
  <h2>Dual momentum cash filter — research</h2>
  <p>Hub: <code>live/state/dual_momentum_cash_filter/</code> · Window: {html_lib.escape(window_label)}</p>
  <table>
    {head}
    {''.join(rows)}
  </table>
  <p><strong>Stance:</strong> {html_lib.escape(stance)}</p>
  <p><strong>Data caveats</strong></p>
  <ul>{caveat_html}</ul>
</body>
</html>"""


def _choose_cash_symbol(md, requested_cash: str, asof: pd.Timestamp, lookback_m: int) -> Tuple[str, Optional[str]]:
    req = _norm_ticker(requested_cash)
    if req != "BIL":
        return req, None
    tr = trailing_return(md, req, asof, lookback_m)
    if tr is not None:
        return req, None
    return "SHY", "BIL history insufficient for absolute gate at study start; used SHY fallback."


def run(*, quick: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    md = load_panel(etf_extra=["SHY", "BIL"])
    preload_caveats: List[str] = []
    shy_ok = _ensure_etf_series(md, "SHY")
    bil_ok = _ensure_etf_series(md, "BIL")
    if not shy_ok:
        raise RuntimeError("Unable to load SHY after cache lookup + yfinance retries.")
    if not bil_ok:
        preload_caveats.append("BIL unavailable after retries; all BIL-requested gates use SHY fallback.")
    start_year = 2016 if quick else 2011
    start = pd.Timestamp(f"{start_year}-01-01")
    end_ts = pd.Timestamp(md.close.index.max())
    end = pd.Timestamp(min(end_ts, pd.Timestamp("2026-12-31")))
    if end <= start:
        raise RuntimeError("No usable panel window for dual_momentum_cash_filter.")

    prior_sessions = md.close.index[md.close.index < start]
    if len(prior_sessions) == 0:
        raise RuntimeError("No prior session available to form causal first selection.")
    first_asof = pd.Timestamp(prior_sessions[-1])
    _progress(f"window {start.date()} -> {end.date()} (asof seed {first_asof.date()})")

    u500 = univ_sp500(md)
    top1_base = make_momentum_select(md, u500, 1, univ_label="sp500")
    top3_base = make_momentum_select(md, u500, 3, univ_label="sp500")

    books: List[Dict] = [
        {"book": "top1_raw", "kind": "strategy", "cash_symbol": None, "select_fn": top1_base},
        {"book": "top3_raw", "kind": "strategy", "cash_symbol": None, "select_fn": top3_base},
        {"book": "spy_bh", "kind": "benchmark", "symbol": "SPY"},
        {"book": "spmo_bh", "kind": "benchmark", "symbol": "SPMO"},
    ]

    caveats: List[str] = list(preload_caveats)
    fallback_used = False
    for base_name, base_fn in (("top1", top1_base), ("top3", top3_base)):
        for lookback_m in (6, 12):
            for req_cash in ("BIL", "SHY"):
                cash_symbol, note = _choose_cash_symbol(md, req_cash, first_asof, lookback_m)
                if note:
                    fallback_used = True
                    caveats.append(note)
                books.append(
                    {
                        "book": f"{base_name}_abs{lookback_m}m_{req_cash.lower()}",
                        "kind": "gated",
                        "lookback_m": lookback_m,
                        "requested_cash": req_cash,
                        "cash_symbol": cash_symbol,
                        "select_fn": absolute_momentum_wrap(base_fn, md, cash_symbol, lookback_m),
                    }
                )

    seeds = [7] if quick else [7, 42, 99]
    for seed in seeds:
        base = make_random_select(md, u500, 1, seed=seed, univ_label="sp500")
        books.append(
            {
                "book": f"random_seed{seed}_abs12m_shy",
                "kind": "null",
                "lookback_m": 12,
                "cash_symbol": "SHY",
                "select_fn": absolute_momentum_wrap(base, md, "SHY", 12),
            }
        )

    equity_curves: Dict[str, pd.DataFrame] = {}
    summary_rows: List[Dict] = []
    years_in_cash_rows: List[Dict] = []

    for cfg in books:
        book = cfg["book"]
        _progress(f"simulate {book}")
        if cfg["kind"] == "benchmark":
            eq = buy_hold_etf(md, cfg["symbol"], str(start.date()), str(end.date()), capital=START_CAPITAL)
            if eq.empty:
                _progress(f"  skipped {book}: no data")
                continue
            sim_metrics = metrics_from_equity(eq, START_CAPITAL)
            years_cash: List[int] = []
        else:
            sim = simulate_annual(
                md,
                name=book,
                causality=(
                    "yearly rank uses prior calendar year returns; absolute gate uses "
                    "trailing returns ending at last session <= decision asof"
                ),
                start=str(start.date()),
                end=str(end.date()),
                capital=START_CAPITAL,
                select_fn=cfg["select_fn"],
                mode="reselect_annual",
                cost_bps=10.0,
            )
            eq = sim.equity.copy()
            sim_metrics = metrics_from_equity(eq, START_CAPITAL)
            years_cash = _cash_years(sim, cfg.get("cash_symbol") or "")
            if cfg["kind"] == "gated":
                for y in years_cash:
                    years_in_cash_rows.append(
                        {"book": book, "year": int(y), "cash_symbol": _norm_ticker(cfg["cash_symbol"])}
                    )
        if eq.empty:
            _progress(f"  skipped {book}: empty equity")
            continue

        slug = _safe_slug(book)
        eq.to_csv(EQDIR / f"{slug}.csv", index=False)
        equity_curves[book] = eq[["date", "equity"]].copy()

        n_years = int(len(pd.Series(pd.to_datetime(eq["date"]).dt.year.unique())))
        n_cash_years = int(len(years_cash))
        time_cash = (n_cash_years / n_years) if n_years > 0 else 0.0
        row = {
            "book": book,
            "kind": cfg["kind"],
            "cagr": float(sim_metrics.get("cagr", np.nan)),
            "mdd": float(sim_metrics.get("mdd", np.nan)),
            "calmar": float(sim_metrics.get("calmar", np.nan)),
            "sharpe": float(sim_metrics.get("sharpe", np.nan)),
            "sortino": float(sim_metrics.get("sortino", np.nan)),
            "final": float(sim_metrics.get("final", np.nan)),
            "years": float(sim_metrics.get("years", np.nan)),
            "time_in_cash_frac": float(time_cash),
            "n_years_in_cash": int(n_cash_years),
            "years_in_cash": ";".join(str(y) for y in years_cash),
            "cash_symbol": _norm_ticker(cfg["cash_symbol"]) if cfg.get("cash_symbol") else "",
        }
        summary_rows.append(row)
        _progress(
            "  done %s CAGR=%s MDD=%s Calmar=%s cash=%s"
            % (book, _fmt_pct(row["cagr"]), _fmt_pct(row["mdd"]), _fmt_num(row["calmar"]), _fmt_pct(time_cash))
        )

    if not summary_rows:
        raise RuntimeError("No books produced output.")

    summary = pd.DataFrame(summary_rows).sort_values("book").reset_index(drop=True)
    summary.to_csv(OUT / "summary.csv", index=False)
    pd.DataFrame(years_in_cash_rows, columns=["book", "year", "cash_symbol"]).to_csv(
        OUT / "years_in_cash.csv", index=False
    )

    fig, ax = plt.subplots(figsize=(11.5, 5.5))
    for book, eq in equity_curves.items():
        d = pd.to_datetime(eq["date"])
        ax.plot(d, eq["equity"], lw=1.15, label=book)
    ax.set_yscale("log")
    ax.set_title("Dual momentum cash filter — log equity")
    ax.grid(True, alpha=0.25)
    ax.legend(fontsize=7, ncol=2)
    fig.tight_layout()
    fig.savefig(CHARTS / "equity.png", dpi=140)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(11.5, 5.0))
    for book, eq in equity_curves.items():
        e = pd.Series(eq["equity"].astype(float).values, index=pd.to_datetime(eq["date"]))
        dd = e / e.cummax() - 1.0
        ax.plot(dd.index, dd.values, lw=1.05, label=book)
    ax.set_title("Dual momentum cash filter — drawdown")
    ax.grid(True, alpha=0.25)
    ax.legend(fontsize=7, ncol=2)
    fig.tight_layout()
    fig.savefig(CHARTS / "dd.png", dpi=140)
    plt.close(fig)

    top1_raw = summary[summary["book"] == "top1_raw"]
    top1_gated = summary[summary["book"].str.startswith("top1_abs")]
    stance = "Gate did not improve Top1 drawdown enough to justify use."
    stance_data = {}
    if len(top1_raw) and len(top1_gated):
        raw = top1_raw.iloc[0]
        best = top1_gated.sort_values("calmar", ascending=False).iloc[0]
        mdd_improve_pp = 100.0 * (abs(float(raw["mdd"])) - abs(float(best["mdd"])))
        cagr_delta_pp = 100.0 * (float(best["cagr"]) - float(raw["cagr"]))
        if (mdd_improve_pp > 20.0) and (cagr_delta_pp > -3.0):
            stance = "Gate materially reduced Top1 MDD with acceptable CAGR give-up."
        elif mdd_improve_pp > 0:
            stance = "Gate reduced Top1 MDD, but CAGR give-up is meaningful."
        else:
            stance = "Gate failed to reduce Top1 MDD versus raw Top1."
        stance_data = {
            "raw_top1": raw["book"],
            "best_gated_top1": best["book"],
            "mdd_improve_pp": mdd_improve_pp,
            "cagr_delta_pp": cagr_delta_pp,
        }
    if fallback_used:
        caveats.append("At least one requested BIL gate used SHY fallback due to early-history coverage.")
    caveats = sorted(set(caveats))

    lines = [
        "# Dual momentum cash filter",
        "",
        "Research only. Annual relative momentum (Top1/Top3 S&P 500) wrapped with",
        "a causal absolute-momentum gate versus cash proxy.",
        "",
        "## Causality handling",
        "",
        "- Relative rank uses prior calendar-year return (`year-1`) with PIT universe membership.",
        "- Absolute gate compares trailing return windows ending at the last session <= decision asof.",
        "- No intrayear lookahead; strategy reselects annually at year open (`reselect_annual`).",
        "",
        f"Window: {start.date()} -> {end.date()}",
        "",
        "## Results",
        "",
        "| Book | CAGR | MDD | Calmar | Sharpe | Sortino | Final | Years | Time In Cash | Cash Years |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in summary.iterrows():
        lines.append(
            "| %s | %s | %s | %s | %s | %s | $%.0f | %.2f | %s | %d |"
            % (
                r["book"],
                _fmt_pct(r["cagr"]),
                _fmt_pct(r["mdd"]),
                _fmt_num(r["calmar"]),
                _fmt_num(r["sharpe"]),
                _fmt_num(r["sortino"]),
                float(r["final"]),
                float(r["years"]),
                _fmt_pct(r["time_in_cash_frac"]),
                int(r["n_years_in_cash"]),
            )
        )
    lines += [
        "",
        "## Stance",
        "",
        f"- {stance}",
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
        "- summary.csv, years_in_cash.csv, charts/equity.png, charts/dd.png, equity/*.csv",
        "",
    ]
    summary_md = "\n".join(lines)
    (OUT / "SUMMARY.md").write_text(summary_md, encoding="utf-8")

    mail_df = summary[["book", "cagr", "mdd", "calmar", "time_in_cash_frac", "n_years_in_cash"]].copy()
    for col in ("cagr", "mdd", "time_in_cash_frac"):
        mail_df[col] = mail_df[col].map(_fmt_pct)
    mail_df["calmar"] = mail_df["calmar"].map(_fmt_num)

    body = "\n".join(
        [
            "dual_momentum_cash_filter — research",
            "Hub: live/state/dual_momentum_cash_filter/",
            f"Window: {start.date()} -> {end.date()}",
            "",
            mail_df.to_string(index=False),
            "",
            f"Stance: {stance}",
            "",
            "Causality: gate + ranking only use data available at decision time.",
        ]
    )
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    html_body = _render_html_table(summary, stance=stance, window_label=f"{start.date()} -> {end.date()}", caveats=caveats)
    (OUT / "EMAIL.html").write_text(html_body, encoding="utf-8")

    findings = {
        "window": [str(start.date()), str(end.date())],
        "stance": stance,
        "stance_data": stance_data,
        "fallback_used": fallback_used,
        "caveats": caveats,
        "books": summary_rows,
    }
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps({"ok": True, "findings": findings}, indent=2, default=str), encoding="utf-8"
    )
    return {"summary": summary, "body": body, "html": html_body, "findings": findings}


def _finite_or_none(v):
    try:
        x = float(v)
    except Exception:
        return None
    return x if np.isfinite(x) else None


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
        variant_slug="dual_momentum_cash_filter",
        instrument="EQUITIES_US",
        hub_path=str(OUT),
        engine="annual_momentum_engine",
    )
    try:
        payload = run(quick=args.quick)
        summary = payload["summary"]
        primary = summary[summary["book"] == "top1_raw"].iloc[0] if len(summary[summary["book"] == "top1_raw"]) else summary.iloc[0]
        complete_run(
            run_id,
            net_usd=_finite_or_none(float(primary["final"]) - START_CAPITAL),
            sharpe=_finite_or_none(primary["sharpe"]),
            calmar=_finite_or_none(primary["calmar"]),
            n_years=_finite_or_none(primary["years"]),
            meta=payload["findings"],
        )
        if email:
            attachments = [CHARTS / "equity.png"] if (CHARTS / "equity.png").exists() else None
            rid = send_email(
                subject="potions: dual momentum cash filter — research",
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
            send_email(
                subject="potions: dual momentum cash filter FAILED",
                body=err[-4000:],
                to=args.to,
            )
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
