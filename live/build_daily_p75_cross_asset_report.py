"""Generate a single comprehensive cross-asset Markdown report for Daily P75 Range V2B.

Covers all 16 instruments tested across Futures (ES, MES, NQ, MNQ, YM, MYM),
Metals (XAGUSD, XAUUSD), CFDs (SPX500, NAS100, US30), and FX (GBPUSD, USDJPY, EURUSD, 6J, AUDJPY).

Output:
  live/state/daily_p75_range_v2b_cross_asset_summary.md
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd

from .replay_audit import POINT_VALUES, units_from_live_fills

REPO = Path(__file__).resolve().parents[1]
FUT_HUB = REPO / "live" / "state" / "daily_p75_range_v2b_sizing_sweep"
FX_HUB = REPO / "live" / "state" / "daily_p75_range_v2b_fx_cfd_metals"
OUT_MD = REPO / "live" / "state" / "daily_p75_range_v2b_cross_asset_summary.md"


def load_best_per_symbol(hub: Path, default_class: str) -> List[Tuple[Path, Dict]]:
    df = pd.read_csv(hub / "summary.csv")
    if "asset_class" not in df.columns:
        df["asset_class"] = default_class
    out: List[Tuple[Path, Dict]] = []
    for sym, grp in df.groupby("symbol"):
        g10 = grp[grp["trades"] >= 10]
        pick = g10.sort_values("ns", ascending=False).iloc[0] if len(g10) else grp.sort_values("ns", ascending=False).iloc[0]
        out.append((hub, pick.to_dict()))
    return out


def analyze_book(hub: Path, row: Dict) -> Dict:
    sid = str(row["strategy_id"])
    sym = str(row["symbol"])
    fills_path = hub / "states" / sid / "fills.csv"
    raw_units = units_from_live_fills(fills_path, sid)
    pv = float(POINT_VALUES[sym])

    u_df = pd.DataFrame(
        [
            {
                "entry_ts": u.entry_ts,
                "exit_ts": u.exit_ts,
                "entry_price": float(u.entry_price),
                "exit_price": float(u.exit_price),
                "net_usd": (float(u.exit_price) - float(u.entry_price))
                * (1.0 if str(getattr(u, "direction", "LONG")).upper() in ("LONG", "BUY", "1", "+1") else -1.0)
                * pv,
            }
            for u in raw_units
        ]
    )
    if u_df.empty:
        return {"row": row, "trades": pd.DataFrame(), "yearly": pd.DataFrame(), "pf": 0.0, "calmar": 0.0, "top3_pct": 0.0, "pos_yrs": "0/0", "streaks": "0W/0L"}

    trades = (
        u_df.groupby("entry_ts", as_index=False)
        .agg(
            exit_ts=("exit_ts", "max"),
            entry_price=("entry_price", "first"),
            exit_price=("exit_price", "mean"),
            net_usd=("net_usd", "sum"),
        )
        .sort_values("entry_ts")
        .reset_index(drop=True)
    )
    trades["year"] = pd.to_datetime(trades["entry_ts"], utc=True).dt.year
    trades["cum_net"] = trades["net_usd"].cumsum()
    trades["peak"] = trades["cum_net"].cummax()
    trades["running_dd"] = trades["cum_net"] - trades["peak"]
    trades["win"] = trades["net_usd"] > 0

    gross_win = float(trades.loc[trades["net_usd"] > 0, "net_usd"].sum())
    gross_loss = abs(float(trades.loc[trades["net_usd"] < 0, "net_usd"].sum()))
    pf = gross_win / gross_loss if gross_loss > 0 else (99.9 if gross_win > 0 else 0.0)

    # Span in years for Calmar (annualized Net / |Stress DD|)
    t0 = pd.to_datetime(trades["entry_ts"].iloc[0], utc=True)
    t1 = pd.to_datetime(trades["exit_ts"].iloc[-1], utc=True)
    span_yrs = max(1.0, (t1 - t0).days / 365.25)
    net_usd = float(row["net_usd"])
    stress_dd = abs(float(row["stress_dd_usd"]))
    ann_net = net_usd / span_yrs
    calmar = ann_net / stress_dd if stress_dd > 0 else 0.0

    # Concentration: top-3 winning trades share of total Net
    top3_sum = float(trades.sort_values("net_usd", ascending=False).head(3)["net_usd"].sum())
    top3_pct = (100.0 * top3_sum / net_usd) if net_usd > 0 else float("nan")

    # Yearly breakdown
    yr_rows = []
    for yr, grp in trades.groupby("year"):
        c = grp["net_usd"].cumsum()
        dd_y = float((c - c.cummax()).min())
        yr_rows.append(
            {
                "year": int(yr),
                "trades": len(grp),
                "net_usd": float(grp["net_usd"].sum()),
                "closed_dd": dd_y,
                "wr": 100.0 * float(grp["win"].mean()),
            }
        )
    yr_df = pd.DataFrame(yr_rows)
    pos_y = int((yr_df["net_usd"] > 0).sum())
    tot_y = len(yr_df)

    # Streaks
    mw = ml = cw = cl = 0
    for w in trades["win"]:
        if w:
            cw += 1
            cl = 0
            mw = max(mw, cw)
        else:
            cl += 1
            cw = 0
            ml = max(ml, cl)

    return {
        "row": row,
        "trades": trades,
        "yearly": yr_df,
        "pf": pf,
        "calmar": calmar,
        "span_yrs": span_yrs,
        "top3_pct": top3_pct,
        "pos_yrs": f"{pos_y}/{tot_y}",
        "pos_y_ratio": pos_y / tot_y if tot_y else 0.0,
        "streaks": f"{mw}W/{ml}L",
    }


def consistency_note(info: Dict) -> str:
    r = info["row"]
    ns = float(r["ns"])
    pf = info["pf"]
    t3 = info["top3_pct"]
    py = info["pos_yrs"]
    ratio = info["pos_y_ratio"]
    n_tr = int(r["trades"])

    if ns < 0:
        return f"**Negative expectancy (N/S {ns:.2f}, PF {pf:.2f}).** Long-only P75 breakout does not fit this market's mean-reverting/two-way regime; reject as standalone."
    if ns < 1.5:
        return f"**Weak / noisy edge (N/S {ns:.2f}, PF {pf:.2f}, {py} positive years).** High drawdown relative to net; not robust enough for standalone deployment."
    conc = (
        f"highly concentrated (top 3 trades = {t3:.0f}% of net)"
        if (not np.isnan(t3) and t3 >= 65)
        else f"moderately concentrated (top 3 trades = {t3:.0f}% of net)"
        if (not np.isnan(t3) and t3 >= 40)
        else f"well-distributed (top 3 trades = {t3:.0f}% of net)"
    )
    cons = "very consistent" if ratio >= 0.75 else ("solidly consistent" if ratio >= 0.60 else "lumpy year-to-year")
    sample = "small sample — monitor" if n_tr < 15 else "healthy multi-year sample"
    return f"**{cons.capitalize()} ({py} positive years, {info['streaks']} streaks)** and {conc} across {n_tr} trades ({sample})."


def main() -> int:
    books = load_best_per_symbol(FUT_HUB, "futures") + load_best_per_symbol(FX_HUB, "fx")
    analyzed = [analyze_book(h, r) for h, r in books]
    analyzed.sort(key=lambda x: float(x["row"]["ns"]), reverse=True)

    lines: List[str] = [
        "# Daily P75 Over-Extension Range V2B — Cross-Asset Summary (Futures, Metals, CFDs & FX)",
        "",
        "**Engine:** `Engine + PaperBroker` (`DailyP75RangeV2bStrategy`, strictly causal expanding P75 with `min_legs=10`, "
        "1-tick slippage + spread model + directional adverse path, intrabar MTM stress DD).",
        "",
        "**Data freshness:** Futures updated via Databento through `2026-12-08`; FX, CFDs, and Metals updated via OANDA v20 through `2026-12-08`.",
        "",
        "## 1. Master Cross-Asset Summary (Best Variant per Instrument)",
        "",
        "| Rank | Class | Symbol | Strategy ID | Trades | Net USD | Stress DD | Closed DD | **N/S** | **Calmar** | **PF** | Trade WR | Pos Yrs | Top-3 % Net | Streaks |",
        "|---:|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---|",
    ]

    for rk, info in enumerate(analyzed, start=1):
        r = info["row"]
        t3_s = f"{info['top3_pct']:.0f}%" if not np.isnan(info["top3_pct"]) else "n/a"
        twr = 100.0 * float(info["trades"]["win"].mean()) if len(info["trades"]) else 0.0
        lines.append(
            f"| {rk} | {r['asset_class']} | **{r['symbol']}** | `{r['strategy_id']}` | {int(r['trades'])} | "
            f"${r['net_usd']:,.0f} | ${r['stress_dd_usd']:,.0f} | ${r['closed_dd_usd']:,.0f} | "
            f"**{r['ns']:.2f}** | {info['calmar']:.2f} | {info['pf']:.2f} | {twr:.1f}% | "
            f"{info['pos_yrs']} | {t3_s} | {info['streaks']} |"
        )

    lines += [
        "",
        "> *Note on Calmar:* Computed as `(Net USD / Active Span Years) / |Intrabar Stress DD|`. "
        "USDJPY / AUDJPY dollar figures reflect unscaled JPY `POINT_VALUES` in `replay_audit.py`; N/S, Calmar, and PF are scale-invariant.",
        "",
        "## 2. How This Strategy Fits With Other Strategies (Signal, Filter & Portfolio Role)",
        "",
        "1. **Higher-Timeframe Trend-Continuation Filter (Intraday `v2b`, `ST+PMC`, `Monday OR`):**",
        "   - When price breaks above a causal daily P75 over-extension range (`close > rng_hi`), it signals that an already-extended trend has *re-accumulated and broken higher* rather than reversing. Use this as a **long-only bias or 1.25×–1.5× size-up gate** on intraday trend sleeves (`ES/MES`, `NQ/MNQ`, `SPX500`, `XAUUSD`, `XAGUSD`).",
        "2. **Over-Extension Compression / Sit-Out Gate:**",
        "   - While price is *inside* an active P75 range (`in_range == True`, before breakout), the daily leg is stretched past its 75th-percentile historical deviation and digesting. Intraday trend-breakout books can reduce size or require tighter confirmation during this digestion window, while mean-reversion / fade setups have a defined upper/lower daily box (`rng_lo`..`rng_hi`).",
        "3. **Low-Frequency, Uncorrelated Portfolio Sleeve:**",
        "   - With only **1–3 trades per year per instrument** and multi-week holding periods, this strategy has near-zero trade-level overlap with 1m/5m/15m intraday books. Pairing `ES/MES` + `XAGUSD` + `XAUUSD` + `GBPUSD` creates a diversified cross-asset tail-capture overlay that adds Calmar without adding intraday margin congestion.",
        "",
        "---",
        "",
        "## 3. Per-Instrument Breakdown (Concentration, Year-by-Year & Trade-by-Trade)",
        "",
    ]

    for info in analyzed:
        r = info["row"]
        sym = r["symbol"]
        sid = r["strategy_id"]
        t3_s = f"{info['top3_pct']:.0f}%" if not np.isnan(info["top3_pct"]) else "n/a"
        lines += [
            f"### {sym} ({r['asset_class'].upper()}) — `{sid}`",
            "",
            f"- **Metrics:** {int(r['trades'])} trades | Net `${r['net_usd']:,.0f}` | Stress DD `${r['stress_dd_usd']:,.0f}` | Closed DD `${r['closed_dd_usd']:,.0f}` | **N/S {r['ns']:.2f}** | **Calmar {info['calmar']:.2f}** | **PF {info['pf']:.2f}** | Top-3 Share: {t3_s}",
            f"- **Concentration & Consistency:** {consistency_note(info)}",
            "",
            "#### Year-by-Year",
            "",
            "| Year | Trades | Net USD | Closed DD | Trade WR % |",
            "|---:|---:|---:|---:|---:|",
        ]
        for _, yr in info["yearly"].iterrows():
            lines.append(
                f"| {int(yr['year'])} | {int(yr['trades'])} | ${yr['net_usd']:,.0f} | ${yr['closed_dd']:,.0f} | {yr['wr']:.1f}% |"
            )

        lines += [
            "",
            "#### Trade-by-Trade Outcomes & Drawdowns",
            "",
            "| # | Entry | Exit | Entry Px | Exit Px | Net USD | Cum Net | Running DD |",
            "|---:|---|---|---:|---:|---:|---:|---:|",
        ]
        for idx, (_, tr) in enumerate(info["trades"].iterrows(), start=1):
            lines.append(
                f"| {idx} | {str(tr['entry_ts'])[:10]} | {str(tr['exit_ts'])[:10]} | "
                f"{tr['entry_price']:.4g} | {tr['exit_price']:.4g} | "
                f"${tr['net_usd']:,.0f} | ${tr['cum_net']:,.0f} | ${tr['running_dd']:,.0f} |"
            )
        lines.append("")

    OUT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote {OUT_MD} ({len(lines)} lines, {len(analyzed)} instruments)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
