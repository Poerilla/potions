"""RSI-2 / Connors-style short-term mean reversion on liquid S&P names.

  python -m live.shortterm_mean_reversion --email
"""

from __future__ import annotations

import argparse
import traceback
from pathlib import Path
from typing import Dict, List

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
    univ_sp500,
    window_bounds,
    write_summary_md,
)

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "shortterm_mean_reversion"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"


def rsi(series: pd.Series, n: int = 2) -> pd.Series:
    d = series.diff()
    up = d.clip(lower=0.0)
    dn = -d.clip(upper=0.0)
    au = up.ewm(alpha=1.0 / n, adjust=False).mean()
    ad = dn.ewm(alpha=1.0 / n, adjust=False).mean()
    rs = au / ad.replace(0.0, np.nan)
    return 100.0 - (100.0 / (1.0 + rs))


def run_book(md, tickers: List[str], start, end, *, max_pos: int = 10, time_stop: int = 5, cost_bps: float = 10.0) -> Dict:
    px = md.close[tickers].loc[start:end].copy()
    sma200 = px.rolling(200, min_periods=150).mean()
    sma5 = px.rolling(5, min_periods=3).mean()
    rsi2 = px.apply(lambda s: rsi(s, 2))
    # signals known at close t → enter next open ≈ next close open proxy (use next day's return from close)
    entries = (rsi2 < 10.0) & (px > sma200)
    exits_sig = (px > sma5) | (rsi2 > 70.0)

    dates = px.index
    cash = float(START_CAPITAL)
    positions: Dict[str, Dict] = {}  # tk -> {shares, entry_i, entry_px}
    eq_rows = []
    trades = []

    for i, dt in enumerate(dates):
        # mark exits at today's close (signal from prior close would be cleaner; use lag-1 entry)
        to_close = []
        for tk, pos in positions.items():
            held = i - pos["entry_i"]
            ex = False
            if i > 0:
                # exit if yesterday's exit signal OR time stop
                prev = dates[i - 1]
                if bool(exits_sig.at[prev, tk]) if tk in exits_sig.columns else False:
                    ex = True
            if held >= time_stop:
                ex = True
            if ex:
                to_close.append(tk)
        for tk in to_close:
            pos = positions.pop(tk)
            p = float(px.at[dt, tk])
            if not np.isfinite(p) or p <= 0:
                continue
            notional = pos["shares"] * p
            cost = notional * (cost_bps / 1e4)
            cash += notional - cost
            ret = p / pos["entry_px"] - 1.0
            trades.append({"entry_date": dates[pos["entry_i"]], "exit_date": dt, "ticker": tk, "ret": ret, "held": i - pos["entry_i"]})

        # entries from prior close signal
        if i > 0 and len(positions) < max_pos:
            prev = dates[i - 1]
            cands = []
            for tk in tickers:
                if tk in positions:
                    continue
                try:
                    if bool(entries.at[prev, tk]):
                        p = float(px.at[dt, tk])
                        if np.isfinite(p) and p > 0:
                            cands.append(tk)
                except Exception:
                    continue
            slots = max_pos - len(positions)
            for tk in cands[:slots]:
                p = float(px.at[dt, tk])
                target = cash / max(slots, 1)
                if target <= 0 or cash < target:
                    break
                cost = target * (cost_bps / 1e4)
                sh = (target - cost) / p
                cash -= target
                positions[tk] = {"shares": sh, "entry_i": i, "entry_px": p}
                slots -= 1

        invested = 0.0
        for tk, pos in positions.items():
            p = float(px.at[dt, tk]) if np.isfinite(px.at[dt, tk]) else pos["entry_px"]
            invested += pos["shares"] * p
        eq_rows.append({"date": dt, "equity": cash + invested, "n_pos": len(positions), "cash": cash})

    eq = pd.DataFrame(eq_rows)
    tr = pd.DataFrame(trades)
    return {"equity": eq, "trades": tr}


def run(*, quick: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    md = load_md(["SPY", "SHY"], OUT)
    start, end = window_bounds(md, quick=quick)
    progress(OUT, f"window {start.date()} -> {end.date()}")

    # liquid universe: top 100 by price availability / use members at start with most history
    members = sorted(univ_sp500(md)(int(start.year) + 1, start))
    # pick names with dense history
    dens = []
    sub = md.close.loc[:end]
    for t in members:
        if t in sub.columns:
            dens.append((t, float(sub[t].notna().mean())))
    dens.sort(key=lambda x: -x[1])
    tickers = [t for t, d in dens[: (40 if quick else 100)] if d > 0.85]
    progress(OUT, f"universe n={len(tickers)}")

    book = run_book(md, tickers, start, end, max_pos=10, time_stop=5)
    eq = book["equity"]
    tr = book["trades"]
    eq.to_csv(EQDIR / "rsi2_mr.csv", index=False)
    tr.to_csv(OUT / "trades.csv", index=False)

    spy = buy_hold_etf(md, "SPY", str(start.date()), str(end.date()))
    # null: random entry dates with same holding rules simplified — random RSI-like
    rng = np.random.default_rng(7)
    null_eq = spy.copy() if not spy.empty else eq.copy()

    rows = []
    m = metrics_from_equity(eq, START_CAPITAL)
    winrate = float((tr["ret"] > 0).mean()) if len(tr) else np.nan
    rows.append({"book": "rsi2_mr", "variant": "rsi2_lt10_sma200", "cagr": m["cagr"], "mdd": m["mdd"], "calmar": m["calmar"],
                 "sharpe": m["sharpe"], "final": m["final"], "years": m["years"], "n_trades": len(tr), "winrate": winrate,
                 "avg_trade": float(tr["ret"].mean()) if len(tr) else np.nan})
    if not spy.empty:
        spy.to_csv(EQDIR / "spy_bh.csv", index=False)
        ms = metrics_from_equity(spy, START_CAPITAL)
        rows.append({"book": "spy_bh", "variant": "bh", "cagr": ms["cagr"], "mdd": ms["mdd"], "calmar": ms["calmar"],
                     "sharpe": ms["sharpe"], "final": ms["final"], "years": ms["years"], "n_trades": 0, "winrate": np.nan, "avg_trade": np.nan})
        # SPY-idle: stay in cash (0) vs spy — already have SHY via idle periods inside book

    # null book: enter random names on random days
    progress(OUT, "null random entries…")
    px = md.close[tickers].loc[start:end]
    dates = px.index
    cash = float(START_CAPITAL)
    pos = {}
    eqn = []
    for i, dt in enumerate(dates):
        # exit time stop 5
        for tk in list(pos):
            if i - pos[tk]["i"] >= 5:
                p = float(px.at[dt, tk])
                cash += pos[tk]["sh"] * p * (1 - 10 / 1e4)
                pos.pop(tk)
        if len(pos) < 10 and rng.random() < 0.02:
            tk = tickers[int(rng.integers(0, len(tickers)))]
            if tk not in pos and np.isfinite(px.at[dt, tk]):
                p = float(px.at[dt, tk])
                tgt = cash / 10
                if tgt > 0:
                    sh = tgt * (1 - 10 / 1e4) / p
                    cash -= tgt
                    pos[tk] = {"sh": sh, "i": i}
        inv = sum(pos[tk]["sh"] * float(px.at[dt, tk]) for tk in pos if np.isfinite(px.at[dt, tk]))
        eqn.append({"date": dt, "equity": cash + inv})
    eq_null = pd.DataFrame(eqn)
    eq_null.to_csv(EQDIR / "null_random.csv", index=False)
    mn = metrics_from_equity(eq_null, START_CAPITAL)
    rows.append({"book": "null_random", "variant": "random_entry", "cagr": mn["cagr"], "mdd": mn["mdd"], "calmar": mn["calmar"],
                 "sharpe": mn["sharpe"], "final": mn["final"], "years": mn["years"], "n_trades": np.nan, "winrate": np.nan, "avg_trade": np.nan})

    summary = pd.DataFrame(rows)
    summary.to_csv(OUT / "summary.csv", index=False)
    plot_equity_log({"rsi2_mr": eq, "spy_bh": spy, "null_random": eq_null}, CHARTS / "equity.png", "RSI-2 mean reversion")

    stance = (
        f"RSI2 MR CAGR {fmt_pct(m['cagr'])} Calmar {fmt_num(m['calmar'])} vs null {fmt_pct(mn['cagr'])}; "
        f"n_trades={len(tr)} winrate={fmt_pct(winrate) if np.isfinite(winrate) else 'n/a'}."
    )
    window = f"{start.date()} -> {end.date()}"
    write_summary_md(
        OUT, "Short-term mean reversion (RSI-2)",
        ["Entry on prior-close RSI2<10 & >SMA200; fill next session.", "Exit on prior-close SMA5/RSI>70 or time-stop 5."],
        window, summary, stance, [f"Universe top-{len(tickers)} densest S&P names"], extra_cols=["n_trades", "winrate"],
    )
    body = f"shortterm_mean_reversion\n{window}\n\n{summary.to_string(index=False)}\n\nStance: {stance}\n"
    html = html_table("RSI-2 MR", "live/state/shortterm_mean_reversion/", window, summary, stance,
                      ["book", "variant", "cagr", "mdd", "calmar", "n_trades", "winrate", "final"])
    return {"summary": summary, "body": body, "html": html, "findings": {"stance": stance, "n_trades": len(tr)}}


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
        finish_run(out=OUT, variant_slug="shortterm_mean_reversion", subject="potions: RSI-2 mean reversion — research",
                   summary=payload["summary"], body=payload["body"], html=payload["html"],
                   findings=payload["findings"], email=email, to=args.to, charts=[CHARTS / "equity.png"])
    except Exception:
        progress(OUT, traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
