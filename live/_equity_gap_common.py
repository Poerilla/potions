"""Shared helpers for equity gap-plan research drivers (Tier 1–4)."""

from __future__ import annotations

import html as html_lib
import json
import time
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence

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


def progress(out: Path, msg: str) -> None:
    print(msg, flush=True)
    out.mkdir(parents=True, exist_ok=True)
    with (out / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def fmt_pct(x) -> str:
    return "n/a" if x is None or (not np.isfinite(x)) else f"{100.0 * float(x):.1f}%"


def fmt_num(x) -> str:
    return "n/a" if x is None or (not np.isfinite(x)) else f"{float(x):.2f}"


def safe_slug(label: str) -> str:
    s = "".join(ch if (ch.isalnum() or ch in ("_", "-", ".")) else "_" for ch in str(label))
    return s.strip("_").lower()


def finite_or_none(v):
    try:
        x = float(v)
    except Exception:
        return None
    return x if np.isfinite(x) else None


def equity_to_returns(eq: pd.DataFrame) -> pd.Series:
    d = eq.copy()
    d["date"] = pd.to_datetime(d["date"])
    d = d.sort_values("date")
    s = d.set_index("date")["equity"].astype(float)
    return s.pct_change().replace([np.inf, -np.inf], np.nan).fillna(0.0)


def returns_to_equity(r: pd.Series, *, capital: float = START_CAPITAL, exposure: Optional[pd.Series] = None) -> pd.DataFrame:
    rs = r.replace([np.inf, -np.inf], np.nan).fillna(0.0)
    eq = capital * (1.0 + rs).cumprod()
    out = pd.DataFrame({"date": eq.index, "equity": eq.values})
    if exposure is not None:
        out["exposure"] = exposure.reindex(eq.index).fillna(0.0).values
    return out


def series_from_csv(path: Path, symbol: str) -> Optional[pd.Series]:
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


def download_yf_series(symbol: str, *, retries: int = 3, start: str = "2007-01-01") -> Optional[pd.Series]:
    delay = 1.5
    for attempt in range(1, retries + 1):
        try:
            import yfinance as yf

            raw = yf.download(symbol, start=start, progress=False, auto_adjust=True)
            if raw is not None and len(raw):
                col = "Close" if "Close" in raw.columns else raw.columns[0]
                s = raw[col].astype(float).sort_index().dropna()
                s.name = symbol
                return s
        except Exception:
            pass
        if attempt < retries:
            time.sleep(delay)
            delay *= 2.0
    return None


def ensure_etf(md, symbol: str, out: Optional[Path] = None) -> bool:
    sym = str(symbol).upper().replace(".", "-")
    if sym in md.close.columns and len(md.close[sym].dropna()) >= 200:
        md.etf[sym] = md.close[sym].dropna()
        return True
    if sym in md.etf and len(md.etf[sym].dropna()) >= 200:
        return True
    for p in sorted((REPO / "live" / "state").glob(f"**/cache/{sym}_daily.csv")):
        s = series_from_csv(p, sym)
        if s is not None and len(s) >= 200:
            md.etf[sym] = s
            md.close[sym] = s.reindex(md.close.index)
            md.open[sym] = md.close[sym].shift(1).fillna(md.close[sym])
            return True
    s = download_yf_series(sym)
    if s is None or s.empty:
        return False
    cache = REPO / "live" / "state" / "annual_momentum_independent_validation" / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"date": s.index, "adj_close": s.values}).to_csv(cache / f"{sym}_daily.csv", index=False)
    md.etf[sym] = s
    md.close[sym] = s.reindex(md.close.index)
    md.open[sym] = md.close[sym].shift(1).fillna(md.close[sym])
    return True


def cash_returns(md, index: pd.DatetimeIndex) -> pd.Series:
    if "SHY" not in md.etf and "SHY" not in md.close.columns:
        raise RuntimeError("SHY required")
    s = md.etf["SHY"] if "SHY" in md.etf else md.close["SHY"]
    return s.pct_change().replace([np.inf, -np.inf], np.nan).reindex(index).fillna(0.0)


def load_md(etf_extra: Sequence[str], out: Path):
    md = load_panel(etf_extra=list(etf_extra))
    for sym in etf_extra:
        ensure_etf(md, sym, out)
    return md


def sim_topn(md, n: int, start: str, end: str, name: str):
    sel = make_momentum_select(md, univ_sp500(md), n, univ_label="sp500")
    return simulate_annual(
        md,
        name=name,
        causality="prior-year return rank; annual reselect",
        start=start,
        end=end,
        capital=START_CAPITAL,
        select_fn=sel,
        mode="reselect_annual",
        cost_bps=10.0,
    )


def window_bounds(md, quick: bool = False):
    start_year = 2016 if quick else 2011
    start = pd.Timestamp(f"{start_year}-01-01")
    end = pd.Timestamp(min(pd.Timestamp(md.close.index.max()), pd.Timestamp("2026-12-31")))
    return start, end


def plot_equity_log(series_map: Dict[str, pd.DataFrame], path: Path, title: str) -> None:
    fig, ax = plt.subplots(figsize=(11.5, 5.5))
    for name, eq in series_map.items():
        d = pd.to_datetime(eq["date"])
        ax.plot(d, eq["equity"], lw=1.2, label=name)
    ax.set_yscale("log")
    ax.set_title(title)
    ax.grid(True, alpha=0.25)
    ax.legend(fontsize=7, ncol=2)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=140)
    plt.close(fig)


def write_summary_md(out: Path, title: str, causality: List[str], window: str, summary: pd.DataFrame, stance: str, caveats: List[str], extra_cols: Optional[List[str]] = None) -> str:
    cols = ["book", "variant", "cagr", "mdd", "calmar", "sharpe", "final", "years"]
    if extra_cols:
        for c in extra_cols:
            if c in summary.columns and c not in cols:
                cols.insert(-2, c)
    lines = [f"# {title}", "", "Research only.", "", "## Causality", ""]
    lines.extend(f"- {c}" for c in causality)
    lines += ["", f"Window: {window}", "", "## Results", ""]
    header = "| " + " | ".join(cols) + " |"
    sep = "|" + "|".join(["---" if c in ("book", "variant") else "---:" for c in cols]) + "|"
    lines += [header, sep]
    for _, r in summary.iterrows():
        cells = []
        for c in cols:
            v = r.get(c, np.nan)
            if c in ("cagr", "mdd") or "frac" in c or c.endswith("_pct") or c in ("avg_exposure", "time_in_cash_frac"):
                cells.append(fmt_pct(v) if np.isfinite(v) else str(v))
            elif c in ("calmar", "sharpe", "sortino", "years", "beta"):
                cells.append(fmt_num(v))
            elif c == "final":
                cells.append(f"${float(v):.0f}" if np.isfinite(v) else "n/a")
            else:
                cells.append(str(v))
        lines.append("| " + " | ".join(cells) + " |")
    lines += ["", "## Stance", "", f"- {stance}", "", "## Data caveats", ""]
    lines.extend(f"- {c}" for c in (caveats or ["none"]))
    lines += ["", "## Artifacts", "", "- summary.csv, SUMMARY.md, charts/, equity/", ""]
    text = "\n".join(lines)
    (out / "SUMMARY.md").write_text(text, encoding="utf-8")
    return text


def html_table(title: str, hub: str, window: str, summary: pd.DataFrame, stance: str, cols: Sequence[str]) -> str:
    head = "".join(f"<th>{html_lib.escape(c)}</th>" for c in cols)
    rows = []
    for _, r in summary.iterrows():
        tds = []
        for c in cols:
            v = r.get(c, "")
            if c in ("cagr", "mdd", "avg_exposure", "time_in_cash_frac"):
                tds.append(f"<td>{html_lib.escape(fmt_pct(v))}</td>")
            elif c in ("calmar", "sharpe", "sortino", "years", "beta"):
                tds.append(f"<td>{html_lib.escape(fmt_num(v))}</td>")
            elif c == "final":
                tds.append(f"<td>${float(v):.0f}</td>" if np.isfinite(v) else "<td>n/a</td>")
            else:
                tds.append(f"<td>{html_lib.escape(str(v))}</td>")
        rows.append("<tr>" + "".join(tds) + "</tr>")
    return f"""<!doctype html><html><body>
    <h2>{html_lib.escape(title)}</h2>
    <p>Hub: <code>{html_lib.escape(hub)}</code> · Window: {html_lib.escape(window)}</p>
    <table border="1" cellpadding="4" cellspacing="0"><tr>{head}</tr>{''.join(rows)}</table>
    <p><strong>Stance:</strong> {html_lib.escape(stance)}</p>
    </body></html>"""


def finish_run(
    *,
    out: Path,
    variant_slug: str,
    subject: str,
    summary: pd.DataFrame,
    body: str,
    html: str,
    findings: Dict,
    email: bool,
    to: str,
    charts: Optional[List[Path]] = None,
) -> None:
    (out / "EMAIL.txt").write_text(body, encoding="utf-8")
    (out / "EMAIL.html").write_text(html, encoding="utf-8")
    (out / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "findings": findings}, indent=2, default=str), encoding="utf-8")
    run_id = begin_run(
        run_class="backtest",
        variant_slug=variant_slug,
        instrument="EQUITIES_US",
        hub_path=str(out),
        engine="annual_momentum_engine",
    )
    try:
        primary = summary.iloc[0]
        complete_run(
            run_id,
            net_usd=finite_or_none(float(primary.get("final", np.nan)) - START_CAPITAL) if "final" in summary.columns else None,
            sharpe=finite_or_none(primary.get("sharpe")) if "sharpe" in summary.columns else None,
            calmar=finite_or_none(primary.get("calmar")) if "calmar" in summary.columns else None,
            n_years=finite_or_none(primary.get("years")) if "years" in summary.columns else None,
            meta=findings,
        )
        if email:
            atts = [p for p in (charts or []) if p is not None and p.exists()]
            rid = send_email(subject=subject, body=body, html=html, to=to, attachments=atts or None)
            progress(out, f"email sent: {rid}")
        progress(out, "done")
    except Exception:
        err = traceback.format_exc()
        try:
            fail_run(run_id, notes=err[-4000:])
        except Exception:
            pass
        try:
            send_email(subject=f"{subject} FAILED", body=err[-4000:], to=to)
        except Exception:
            pass
        raise


# re-exports used by drivers
__all__ = [
    "REPO",
    "START_CAPITAL",
    "buy_hold_etf",
    "load_panel",
    "make_momentum_select",
    "metrics_from_equity",
    "simulate_annual",
    "univ_sp500",
    "progress",
    "fmt_pct",
    "fmt_num",
    "safe_slug",
    "finite_or_none",
    "equity_to_returns",
    "returns_to_equity",
    "ensure_etf",
    "cash_returns",
    "load_md",
    "sim_topn",
    "window_bounds",
    "plot_equity_log",
    "write_summary_md",
    "html_table",
    "finish_run",
    "send_email",
    "begin_run",
    "complete_run",
    "fail_run",
]
