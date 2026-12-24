"""Cointegration pairs / market-neutral stat-arb (Engle-Granger lite).

  python -m live.pairs_statarb --email
"""

from __future__ import annotations

import argparse
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from ._equity_gap_common import (
    START_CAPITAL,
    buy_hold_etf,
    finish_run,
    fmt_num,
    fmt_pct,
    html_table,
    load_md,
    metrics_from_equity,
    plot_equity_log,
    progress,
    returns_to_equity,
    safe_slug,
    window_bounds,
    write_summary_md,
)

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "pairs_statarb"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"


def ols_beta(y: np.ndarray, x: np.ndarray) -> Tuple[float, np.ndarray]:
    x1 = np.column_stack([np.ones(len(x)), x])
    beta, _, _, _ = np.linalg.lstsq(x1, y, rcond=None)
    resid = y - x1 @ beta
    return float(beta[1]), resid


def adf_pvalue_proxy(resid: np.ndarray) -> float:
    """Rough ADF-like statistic on residual; return pseudo p (lower=more cointegrated)."""
    if len(resid) < 30:
        return 1.0
    dy = np.diff(resid)
    y1 = resid[:-1]
    # dy = a * y1 + e
    a = float(np.dot(y1, dy) / (np.dot(y1, y1) + 1e-12))
    # more negative a → more mean reverting
    return float(1.0 / (1.0 + max(-a, 0.0) * 50))  # map to (0,1]


def find_pairs(px: pd.DataFrame, lookback: int = 252, max_pairs: int = 20) -> List[Tuple[str, str, float]]:
    cols = list(px.columns)
    # correlation prefilter on last lookback
    sub = px.iloc[-lookback:].dropna(axis=1, how="any")
    if sub.shape[1] < 4:
        sub = px.iloc[-lookback:].dropna(axis=1, thresh=int(lookback * 0.8)).ffill().dropna(axis=1)
    cols = list(sub.columns)
    # sample pairs among high corr
    corr = sub.pct_change().corr()
    cands = []
    for i, a in enumerate(cols):
        for b in cols[i + 1 :]:
            c = corr.at[a, b] if a in corr.index and b in corr.columns else np.nan
            if np.isfinite(c) and c > 0.7:
                cands.append((a, b, float(c)))
    cands.sort(key=lambda x: -x[2])
    pairs = []
    for a, b, c in cands[:80]:
        y = np.log(sub[a].values)
        x = np.log(sub[b].values)
        beta, resid = ols_beta(y, x)
        p = adf_pvalue_proxy(resid)
        if p < 0.2:
            pairs.append((a, b, beta))
        if len(pairs) >= max_pairs:
            break
    return pairs


def backtest_pairs(md, pairs: List[Tuple[str, str, float]], start, end, *, z_entry=2.0, z_exit=0.0, z_stop=3.5) -> Dict:
    cal = md.close.index[(md.close.index >= start) & (md.close.index <= end)]
    cash = float(START_CAPITAL)
    # positions: list of dicts
    pos = None
    eq_rows = []
    trades = []
    # rolling spread stats
    logp = np.log(md.close.replace(0, np.nan))

    # re-estimate beta annually
    beta_map = {(a, b): beta for a, b, beta in pairs}
    pair_list = [(a, b) for a, b, _ in pairs]

    for i, dt in enumerate(cal):
        # manage existing
        if pos is not None:
            a, b = pos["a"], pos["b"]
            if a not in logp.columns or b not in logp.columns:
                pos = None
            else:
                beta = pos["beta"]
                spread = float(logp.at[dt, a] - beta * logp.at[dt, b]) if np.isfinite(logp.at[dt, a]) and np.isfinite(logp.at[dt, b]) else np.nan
                if np.isfinite(spread):
                    z = (spread - pos["mu"]) / pos["sd"] if pos["sd"] > 1e-8 else 0.0
                    exit_now = (pos["side"] > 0 and z <= z_exit) or (pos["side"] < 0 and z >= -z_exit) or (abs(z) >= z_stop)
                    # MTM dollar-neutral
                    pa = float(md.close.at[dt, a])
                    pb = float(md.close.at[dt, b])
                    mtm = pos["qa"] * pa + pos["qb"] * pb
                    if exit_now or i == len(cal) - 1:
                        cash += mtm
                        trades.append({"exit": dt, "a": a, "b": b, "pnl": cash - pos["cash_before"]})
                        pos = None
                    else:
                        eq_rows.append({"date": dt, "equity": cash + mtm, "n_pos": 1})
                        continue

        # entry: scan pairs for z
        if pos is None and i > 60:
            window = cal[max(0, i - 60) : i]
            for a, b in pair_list:
                if a not in logp.columns or b not in logp.columns:
                    continue
                sa = logp[a].reindex(window).dropna()
                sb = logp[b].reindex(window).dropna()
                common = sa.index.intersection(sb.index)
                if len(common) < 40:
                    continue
                beta, resid = ols_beta(sa.loc[common].values, sb.loc[common].values)
                mu, sd = float(np.mean(resid)), float(np.std(resid))
                if sd < 1e-6:
                    continue
                # today's spread
                if not (np.isfinite(logp.at[dt, a]) and np.isfinite(logp.at[dt, b])):
                    continue
                spread = float(logp.at[dt, a] - beta * logp.at[dt, b])
                z = (spread - mu) / sd
                if abs(z) >= z_entry:
                    # dollar neutral: long residual underweight
                    notional = cash * 0.5
                    pa = float(md.close.at[dt, a])
                    pb = float(md.close.at[dt, b])
                    if pa <= 0 or pb <= 0:
                        continue
                    if z > 0:
                        # short a long b
                        qa = -notional / pa
                        qb = notional / pb
                        side = -1
                    else:
                        qa = notional / pa
                        qb = -notional / pb
                        side = 1
                    cash_before = cash
                    cash -= qa * pa + qb * pb  # should ~0
                    pos = {"a": a, "b": b, "qa": qa, "qb": qb, "beta": beta, "mu": mu, "sd": sd, "side": side, "cash_before": cash_before}
                    break

        mtm = 0.0
        if pos is not None:
            pa = float(md.close.at[dt, pos["a"]])
            pb = float(md.close.at[dt, pos["b"]])
            mtm = pos["qa"] * pa + pos["qb"] * pb
        eq_rows.append({"date": dt, "equity": cash + mtm, "n_pos": 0 if pos is None else 1})

    eq = pd.DataFrame(eq_rows)
    return {"equity": eq, "trades": pd.DataFrame(trades), "n_pairs": len(pairs)}


def run(*, quick: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    md = load_md(["SPY"], OUT)
    start, end = window_bounds(md, quick=quick)
    progress(OUT, f"window {start.date()} -> {end.date()}")

    # universe: densest 80 names
    sub = md.close.loc[:start]
    dens = [(c, float(md.close[c].notna().mean())) for c in md.close.columns]
    dens.sort(key=lambda x: -x[1])
    tickers = [t for t, d in dens[: (50 if quick else 80)] if d > 0.9]
    px = md.close[tickers].loc[:start].dropna(axis=1, how="all")
    progress(OUT, f"finding pairs among {px.shape[1]} names…")
    pairs = find_pairs(px.ffill().dropna(axis=1), lookback=252, max_pairs=10 if quick else 20)
    pd.DataFrame(pairs, columns=["a", "b", "beta"]).to_csv(OUT / "pairs.csv", index=False)
    progress(OUT, f"pairs={len(pairs)}")

    bt = backtest_pairs(md, pairs, start, end)
    eq = bt["equity"]
    eq.to_csv(EQDIR / "pairs_mn.csv", index=False)
    bt["trades"].to_csv(OUT / "trades.csv", index=False)

    spy = buy_hold_etf(md, "SPY", str(start.date()), str(end.date()))
    rows = []
    m = metrics_from_equity(eq, START_CAPITAL) if len(eq) else {"cagr": np.nan, "mdd": np.nan, "calmar": np.nan, "sharpe": np.nan, "final": START_CAPITAL, "years": np.nan}
    # market beta of strategy daily returns vs SPY
    if len(eq) and not spy.empty:
        rs = eq.set_index(pd.to_datetime(eq["date"]))["equity"].pct_change().fillna(0.0)
        rsp = spy.set_index(pd.to_datetime(spy["date"]))["equity"].pct_change().fillna(0.0)
        common = rs.index.intersection(rsp.index)
        if len(common) > 10:
            beta = float(np.cov(rs.loc[common], rsp.loc[common])[0, 1] / (np.var(rsp.loc[common]) + 1e-12))
        else:
            beta = np.nan
    else:
        beta = np.nan
    rows.append({"book": "pairs_mn", "variant": "eg_z2", "cagr": m["cagr"], "mdd": m["mdd"], "calmar": m["calmar"],
                 "sharpe": m["sharpe"], "final": m["final"], "years": m["years"], "beta": beta, "n_pairs": len(pairs)})
    if not spy.empty:
        spy.to_csv(EQDIR / "spy_bh.csv", index=False)
        ms = metrics_from_equity(spy, START_CAPITAL)
        rows.append({"book": "spy_bh", "variant": "bh", "cagr": ms["cagr"], "mdd": ms["mdd"], "calmar": ms["calmar"],
                     "sharpe": ms["sharpe"], "final": ms["final"], "years": ms["years"], "beta": 1.0, "n_pairs": 0})

    summary = pd.DataFrame(rows)
    summary.to_csv(OUT / "summary.csv", index=False)
    plot_equity_log({"pairs_mn": eq, "spy_bh": spy} if not spy.empty else {"pairs_mn": eq}, CHARTS / "equity.png", "Pairs stat-arb")

    stance = (
        f"Pairs MN CAGR {fmt_pct(m['cagr'])} Sharpe {fmt_num(m['sharpe'])} beta≈{fmt_num(beta)}; "
        f"{len(pairs)} pairs. Capacity/costs not modelled — research only."
    )
    window = f"{start.date()} -> {end.date()}"
    caveats = ["Pairs selected from pre-start window only (no refit leakage into selection set).", "ADF proxy is simplified; costs/borrow ignored."]
    write_summary_md(
        OUT, "Pairs statistical arbitrage",
        ["Pairs fixed from data ≤ start.", "Entry |z|>2, exit 0, stop 3.5 on rolling 60d residual; dollar-neutral."],
        window, summary, stance, caveats, extra_cols=["beta", "n_pairs"],
    )
    body = f"pairs_statarb\n{window}\n\n{summary.to_string(index=False)}\n\nStance: {stance}\n"
    html = html_table("Pairs stat-arb", "live/state/pairs_statarb/", window, summary, stance,
                      ["book", "variant", "cagr", "mdd", "calmar", "beta", "final"])
    return {"summary": summary, "body": body, "html": html, "findings": {"stance": stance, "n_pairs": len(pairs), "beta": beta}}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    ap.add_argument("--quick", action="store_true")
    args = ap.parse_args()
    email = (args.email or not args.no_email) and not args.no_email
    try:
        payload = run(quick=args.quick)
        finish_run(out=OUT, variant_slug="pairs_statarb", subject="potions: pairs stat-arb — research",
                   summary=payload["summary"], body=payload["body"], html=payload["html"],
                   findings=payload["findings"], email=email, to=args.to, charts=[CHARTS / "equity.png"])
    except Exception:
        progress(OUT, traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
