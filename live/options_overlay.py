"""Synthetic covered-call / collar / PMCC overlays on Top1 (Black-Scholes approx).

  python -m live.options_overlay --email
"""

from __future__ import annotations

import argparse
import math
import traceback
from pathlib import Path
from typing import Dict

import numpy as np
import pandas as pd

from ._equity_gap_common import (
    START_CAPITAL,
    equity_to_returns,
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
    sim_topn,
    window_bounds,
    write_summary_md,
)

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "options_overlay"
CHARTS = OUT / "charts"
EQDIR = OUT / "equity"


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(S, K, T, r, sigma, call=True) -> float:
    if T <= 0 or sigma <= 0 or S <= 0 or K <= 0:
        return max(S - K, 0.0) if call else max(K - S, 0.0)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if call:
        return S * _norm_cdf(d1) - K * math.exp(-r * T) * _norm_cdf(d2)
    return K * math.exp(-r * T) * _norm_cdf(-d2) - S * _norm_cdf(-d1)


def bs_delta(S, K, T, r, sigma, call=True) -> float:
    if T <= 0 or sigma <= 0 or S <= 0:
        return 1.0 if call and S > K else 0.0
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    return _norm_cdf(d1) if call else _norm_cdf(d1) - 1.0


def strike_for_delta(S, T, r, sigma, target_delta=0.30, call=True) -> float:
    # binary search strike
    lo, hi = S * 0.5, S * 1.5
    for _ in range(40):
        mid = 0.5 * (lo + hi)
        d = bs_delta(S, mid, T, r, sigma, call=call)
        if call:
            if d > target_delta:
                lo = mid
            else:
                hi = mid
        else:
            # put delta negative; target -0.30
            if d < -abs(target_delta):
                hi = mid
            else:
                lo = mid
    return 0.5 * (lo + hi)


def overlay_path(px: pd.Series, mode: str, *, rf: float = 0.02) -> pd.Series:
    """Monthly option overlay on a single-name price series; return daily strategy returns."""
    px = px.dropna().sort_index()
    r_asset = px.pct_change().fillna(0.0)
    # realized vol 20d annualized
    vol = r_asset.rolling(20).std().shift(1) * np.sqrt(252)
    vol = vol.fillna(0.3).clip(0.1, 1.5)

    # month starts
    months = px.groupby([px.index.year, px.index.month]).apply(lambda s: s.index[0])
    prem = pd.Series(0.0, index=px.index)
    capped = pd.Series(0.0, index=px.index)  # upside given up / put payoff approx daily

    for (y, m), dt0 in months.items():
        if dt0 not in px.index:
            continue
        i0 = px.index.get_loc(dt0)
        # expiry ~21 sessions ahead
        i1 = min(i0 + 21, len(px) - 1)
        S = float(px.iloc[i0])
        sig = float(vol.iloc[i0]) if np.isfinite(vol.iloc[i0]) else 0.3
        T = 21 / 252.0
        if mode == "covered_call":
            K = strike_for_delta(S, T, rf, sig, 0.30, call=True)
            p = bs_price(S, K, T, rf, sig, call=True)
            # credit today
            prem.iloc[i0] += p / S
            # at expiry, short call payoff
            ST = float(px.iloc[i1])
            payoff = max(ST - K, 0.0) / S
            capped.iloc[i1] -= payoff
        elif mode == "collar":
            Kc = strike_for_delta(S, T, rf, sig, 0.30, call=True)
            Kp = strike_for_delta(S, T, rf, sig, 0.30, call=False)
            pc = bs_price(S, Kc, T, rf, sig, call=True)
            pp = bs_price(S, Kp, T, rf, sig, call=False)
            prem.iloc[i0] += (pc - pp) / S
            ST = float(px.iloc[i1])
            capped.iloc[i1] -= max(ST - Kc, 0.0) / S
            capped.iloc[i1] += max(Kp - ST, 0.0) / S
        elif mode == "pmcc":
            # poor man's covered call: long deep ITM LEAP (~0.8 delta) + short 30d call — approximate as 0.7*asset + covered call on reduced notional
            Kc = strike_for_delta(S, T, rf, sig, 0.30, call=True)
            p = bs_price(S, Kc, T, rf, sig, call=True)
            # financed: hold 70% delta exposure
            # we'll scale asset return later; credit on full
            prem.iloc[i0] += 0.7 * p / S
            ST = float(px.iloc[i1])
            capped.iloc[i1] -= 0.7 * max(ST - Kc, 0.0) / S

    if mode == "pmcc":
        r = 0.7 * r_asset + prem + capped
    else:
        r = r_asset + prem + capped
    return r.replace([np.inf, -np.inf], np.nan).fillna(0.0)


def run(*, quick: bool = False) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    EQDIR.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    md = load_md(["SPY", "SHY"], OUT)
    start, end = window_bounds(md, quick=quick)
    progress(OUT, f"window {start.date()} -> {end.date()}")

    sim = sim_topn(md, 1, str(start.date()), str(end.date()), "top1_raw")
    eq0 = sim.equity.copy()
    eq0.to_csv(EQDIR / "top1_raw.csv", index=False)
    # reconstruct Top1 price path from holdings annually → stitch ticker prices
    holdings = sim.holdings_annual
    cal = pd.to_datetime(eq0["date"])
    # Use strategy equity returns as underlying proxy for option overlay (portfolio-as-asset)
    # More accurate: use stitched ticker series
    px_parts = []
    for _, h in holdings.iterrows():
        if h.get("event") not in ("rebalance", "year_open"):
            continue
        y = int(h["year"])
        tk = str(h["ticker"])
        if tk not in md.close.columns:
            continue
        yr = md.close.index[(md.close.index.year == y) & (md.close.index >= start) & (md.close.index <= end)]
        s = md.close[tk].reindex(yr).dropna()
        if len(s):
            # normalize to continue path
            px_parts.append(s)
    if px_parts:
        # stitch by cumulative returns year by year
        path = []
        level = 100.0
        for s in px_parts:
            r = s.pct_change().fillna(0.0)
            seg = level * (1 + r).cumprod()
            level = float(seg.iloc[-1])
            path.append(seg)
        under = pd.concat(path)
        under = under[~under.index.duplicated(keep="first")].sort_index()
    else:
        under = eq0.set_index(pd.to_datetime(eq0["date"]))["equity"]

    rows = []
    eqmap = {"top1_raw": eq0}
    m0 = metrics_from_equity(eq0, START_CAPITAL)
    rows.append({"book": "top1", "variant": "raw", "cagr": m0["cagr"], "mdd": m0["mdd"], "calmar": m0["calmar"],
                 "sharpe": m0["sharpe"], "final": m0["final"], "years": m0["years"]})

    modes = ["covered_call", "collar"] if quick else ["covered_call", "collar", "pmcc"]
    caveats = ["Synthetic BS pricing on realized vol — not live option marks.", "Monthly 30-delta approx; transaction frictions ignored beyond engine costs on underlying."]
    for mode in modes:
        progress(OUT, f"overlay {mode}")
        r = overlay_path(under.loc[start:end], mode)
        # align to eq calendar
        r = r.reindex(pd.to_datetime(eq0["date"])).fillna(0.0)
        eq = returns_to_equity(r)
        eq.to_csv(EQDIR / f"{safe_slug(mode)}.csv", index=False)
        eqmap[mode] = eq
        mm = metrics_from_equity(eq, START_CAPITAL)
        rows.append({"book": "top1", "variant": mode, "cagr": mm["cagr"], "mdd": mm["mdd"], "calmar": mm["calmar"],
                     "sharpe": mm["sharpe"], "final": mm["final"], "years": mm["years"]})

    summary = pd.DataFrame(rows)
    summary.to_csv(OUT / "summary.csv", index=False)
    plot_equity_log(eqmap, CHARTS / "equity.png", "Options overlays on Top1 (synthetic)")

    cc = summary[summary["variant"] == "covered_call"].iloc[0]
    stance = (
        f"Covered call MDD {fmt_pct(cc['mdd'])} vs raw {fmt_pct(m0['mdd'])}; "
        f"CAGR {fmt_pct(cc['cagr'])} vs {fmt_pct(m0['cagr'])}. Synthetic — exploratory DD shaping."
    )
    window = f"{start.date()} -> {end.date()}"
    write_summary_md(
        OUT, "Options overlay (synthetic BS)",
        ["Monthly option layer on stitched Top1 price path.", "Premium/payoff applied on decision/expiry sessions; vol=lagged 20d realized."],
        window, summary, stance, caveats,
    )
    body = f"options_overlay\n{window}\n\n{summary.to_string(index=False)}\n\nStance: {stance}\n"
    html = html_table("Options overlay", "live/state/options_overlay/", window, summary, stance,
                      ["book", "variant", "cagr", "mdd", "calmar", "final"])
    return {"summary": summary, "body": body, "html": html, "findings": {"stance": stance, "caveats": caveats}}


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
        finish_run(out=OUT, variant_slug="options_overlay", subject="potions: options overlay — research",
                   summary=payload["summary"], body=payload["body"], html=payload["html"],
                   findings=payload["findings"], email=email, to=args.to, charts=[CHARTS / "equity.png"])
    except Exception:
        progress(OUT, traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
