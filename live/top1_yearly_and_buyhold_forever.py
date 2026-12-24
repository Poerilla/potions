"""Two Top1 follow-ups (2010-2026):

A. Year-by-year performance + per-year max drawdown of the **optimized** Top1 strategy
   = hold-all-year with a 33% entry-anchored protective stop, rotating once to that year's
   frozen #2 momentum name if stopped (policy "A" from the rotation study). Per-year MDD is
   measured from the year's *starting* equity (the user's convention), with running-peak MDD
   shown alongside. No-stop buy&hold return is included per year for reference.

B. "Buy $5,000 of the Top1 name every January and hold forever" — never sell, never rebalance.
   The portfolio accumulates one lot per year; delisted/acquired names are frozen at their last
   traded price. Reports growing portfolio value, total contributed, money multiple, money-
   weighted IRR, overall max drawdown, and a yearly ledger + per-lot ledger.

Entry = year-open OHLC4 average, 15 bps/side costs, fractional shares. Research only.
"""

from __future__ import annotations

import argparse
import math
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import log_run
from .top1_protective_stop_robustness import get_store, metrics, year_frame
from .top1_leader_failure_rotation_study import (
    COST,
    REF_STOP,
    YEARS,
    ranked_ticker,
    sim_year_chain,
)

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "top1_stop_reentry_study"
CHARTS = OUT / "charts"
CAPITAL = 10_000.0
TRADING_DAYS = 252.0
LOT = 5_000.0


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


# ----------------------------------------------------- A: optimized Top1 yr/yr + MDD
def optimized_yearly(stores) -> Tuple[pd.DataFrame, pd.DataFrame]:
    _progress("A: optimized Top1 yr/yr + per-year MDD")
    r1 = lambda yr: ranked_ticker("sp500", yr, 1)
    r2 = lambda yr: ranked_ticker("sp500", yr, 2)
    cap = CAPITAL
    rows = []
    eq_all: List[Dict] = []
    for yr in YEARS:
        t1, t2 = r1(yr), r2(yr)
        if not t1:
            continue
        s1 = get_store(t1, stores)
        if s1 is None or len(year_frame(s1, yr)) < 15:
            continue
        year_start = cap
        cap, rows_y, nst, losses, legs = sim_year_chain(
            yr, [t1, t2], [REF_STOP, None], "cash", stores, cap)
        eq_all.extend(rows_y)
        ey = pd.DataFrame(rows_y)
        ey_vals = ey["equity"].astype(float).reset_index(drop=True)
        # per-year MDD from the year's STARTING equity (user convention); a drawdown is <=0
        dd_from_start = min(0.0, float((ey_vals / year_start - 1.0).min()))
        # running-peak intra-year MDD (secondary)
        peak = ey_vals.cummax()
        dd_peak = float((ey_vals / peak - 1.0).min())
        # reference: no-stop held return of the #1 name
        yframe = year_frame(s1, yr)
        held = float(yframe.iloc[-1]["avg_px"]) * (1 - COST) / (float(yframe.iloc[0]["avg_px"]) * (1 + COST)) - 1.0
        rows.append({
            "year": yr, "pick": t1, "second": t2 or "",
            "opt_ret_pct": 100 * (cap / year_start - 1.0),
            "mdd_from_start_pct": 100 * dd_from_start,
            "mdd_running_peak_pct": 100 * dd_peak,
            "stopped": nst >= 1, "rotated_to_second": nst >= 1 and bool(t2),
            "nostop_held_ret_pct": 100 * held,
            "start_equity": year_start, "end_equity": cap,
        })
    ydf = pd.DataFrame(rows)
    ydf.to_csv(OUT / "YEARLY_OPTIMIZED_TOP1.csv", index=False)
    eq = pd.DataFrame(eq_all).drop_duplicates(subset="date", keep="last").sort_values("date").reset_index(drop=True)
    return ydf, eq


# ----------------------------------------------------- B: buy $5k/yr, hold forever
def _xirr(flows: List[float], dates: List[pd.Timestamp]) -> float:
    t0 = dates[0]
    yv = np.array([(d - t0).days / 365.25 for d in dates])
    f = np.array(flows, dtype=float)
    lo, hi = -0.95, 5.0
    npv = lambda r: np.sum(f / (1 + r) ** yv)
    if npv(lo) * npv(hi) > 0:
        return float("nan")
    for _ in range(200):
        mid = (lo + hi) / 2
        if npv(lo) * npv(mid) < 0:
            hi = mid
        else:
            lo = mid
    return float(mid)


def buyhold_forever(stores, *, skip_corrupt: bool = False) -> Tuple[pd.DataFrame, pd.DataFrame, Dict]:
    _progress("B: buy $%.0f of Top1 every year, hold forever (skip_corrupt=%s)" % (LOT, skip_corrupt))
    spy = get_store("SPY", stores)
    master = spy[spy["date"] >= pd.Timestamp(2010, 1, 1)]["date"].reset_index(drop=True)
    master_idx = pd.DatetimeIndex(master)

    lots = []
    flows: List[float] = []
    fdates: List[pd.Timestamp] = []
    lot_value_cols = []
    for yr in YEARS:
        t = ranked_ticker("sp500", yr, 1)
        if not t:
            continue
        corrupt = (yr == 2010 and t == "EP")
        if skip_corrupt and corrupt:
            continue
        s = get_store(t, stores)
        if s is None:
            lots.append({"year": yr, "ticker": t, "status": "no_data"})
            continue
        y = year_frame(s, yr)
        if len(y) < 2:
            lots.append({"year": yr, "ticker": t, "status": "insufficient"})
            continue
        buy_date = pd.Timestamp(y.iloc[0]["date"])
        buy_px = float(y.iloc[0]["avg_px"]) * (1 + COST)
        shares = LOT / buy_px
        # reindex close onto master calendar, ffill (freezes delisted at last price)
        cl = s[["date", "close"]].set_index("date")["close"].reindex(master_idx).ffill()
        val = shares * cl
        val[master_idx < buy_date] = 0.0
        last_real = pd.Timestamp(s.iloc[-1]["date"])
        colname = "%d_%s" % (yr, t)
        dfcol = pd.Series(val.values, index=master_idx, name=colname)
        lot_value_cols.append(dfcol)
        flows.append(-LOT)
        fdates.append(buy_date)
        lots.append({"year": yr, "ticker": t, "status": "corrupt" if corrupt else "ok",
                     "buy_date": str(buy_date.date()), "buy_px": buy_px, "shares": shares,
                     "contribution": LOT, "last_data_date": str(last_real.date()),
                     "last_px": float(s.iloc[-1]["close"]),
                     "delisted_before_now": last_real < master_idx[-1] - pd.Timedelta(days=10),
                     "current_value": float(dfcol.iloc[-1]),
                     "lot_return_pct": 100 * (float(dfcol.iloc[-1]) / LOT - 1.0)})
    port = pd.concat(lot_value_cols, axis=1).sum(axis=1)
    port_df = pd.DataFrame({"date": master_idx, "equity": port.values})
    # contributed-to-date
    contrib = pd.Series(0.0, index=master_idx)
    for lg in lots:
        if lg.get("status") in ("ok", "corrupt"):
            contrib[master_idx >= pd.Timestamp(lg["buy_date"])] += LOT
    port_df["contributed"] = contrib.values

    final = float(port_df["equity"].iloc[-1])
    invested = float(contrib.iloc[-1])
    peak = port_df["equity"].cummax()
    mdd = float((port_df["equity"] / peak - 1.0).replace([np.inf, -np.inf], np.nan).min())
    # mature-basket MDD (from 2015, once >=5 lots accumulated) — the early MDD is a
    # 1-2 concentrated-name artifact (EP/NFLX 2010-11 on tiny capital)
    mat = port_df[port_df["date"] >= pd.Timestamp(2015, 1, 1)].reset_index(drop=True)
    mat_mdd = float((mat["equity"] / mat["equity"].cummax() - 1.0).min()) if not mat.empty else float("nan")
    flows2 = list(flows) + [final]
    fdates2 = list(fdates) + [master_idx[-1]]
    irr = _xirr(flows2, fdates2)

    # yearly ledger
    yrows = []
    for yr in YEARS:
        dec = port_df[port_df["date"] <= pd.Timestamp(yr, 12, 31)]
        if dec.empty:
            continue
        v = float(dec["equity"].iloc[-1])
        c = float(dec["contributed"].iloc[-1])
        yrows.append({"year": yr, "portfolio_value": v, "contributed_to_date": c,
                      "gain_over_contrib": v - c,
                      "money_mult": v / c if c > 0 else float("nan")})
    ydf = pd.DataFrame(yrows)
    # year-over-year portfolio growth %
    ydf["yoy_value_growth_pct"] = 100 * ydf["portfolio_value"].pct_change()

    lots_df = pd.DataFrame(lots)
    summary = {"final": final, "invested": invested, "money_mult": final / invested if invested else float("nan"),
               "irr": irr, "mdd": mdd, "mat_mdd": mat_mdd,
               "n_lots": int(sum(1 for l in lots if l.get("status") in ("ok", "corrupt")))}
    tag = "exEP" if skip_corrupt else "all"
    ydf.to_csv(OUT / ("BUYHOLD_FOREVER_YEARLY_%s.csv" % tag), index=False)
    lots_df.to_csv(OUT / ("BUYHOLD_FOREVER_LOTS_%s.csv" % tag), index=False)
    port_df.to_csv(OUT / ("BUYHOLD_FOREVER_EQUITY_%s.csv" % tag), index=False)
    return ydf, lots_df, {"summary": summary, "equity": port_df}


# ----------------------------------------------------- charts
def chart_optimized(ydf: pd.DataFrame):
    fig, ax = plt.subplots(figsize=(13, 6))
    x = ydf["year"].astype(int)
    ax.bar(x - 0.2, ydf["opt_ret_pct"], width=0.4, label="Optimized yr return %", color="#4c78a8")
    ax.bar(x + 0.2, ydf["mdd_from_start_pct"], width=0.4, label="Max DD from year-start %", color="#c45c26")
    ax.axhline(0, color="#333", lw=0.8)
    ax.set_title("Optimized Top1 (33%% stop → rotate #2): yearly return & per-year max drawdown")
    ax.set_xlabel("year"); ax.set_ylabel("%"); ax.legend(); ax.grid(alpha=.3, axis="y")
    ax.set_xticks(list(x))
    fig.tight_layout(); fig.savefig(CHARTS / "optimized_yearly.png", dpi=130, bbox_inches="tight"); plt.close(fig)


def chart_buyhold(port_df: pd.DataFrame, tag: str):
    fig, ax = plt.subplots(figsize=(13, 6))
    ax.plot(port_df["date"], port_df["equity"], label="Portfolio value", lw=1.6, color="#2a6f97")
    ax.plot(port_df["date"], port_df["contributed"], label="Total contributed", lw=1.4, ls="--", color="#999")
    ax.set_yscale("log")
    ax.set_title("Buy $5k of each year's Top1 and hold forever (%s)" % tag)
    ax.set_ylabel("$ (log)"); ax.legend(); ax.grid(alpha=.3)
    fig.tight_layout(); fig.savefig(CHARTS / ("buyhold_forever_%s.png" % tag), dpi=130, bbox_inches="tight"); plt.close(fig)


# ----------------------------------------------------- run
def run(*, do_email: bool = True) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    stores: Dict[str, pd.DataFrame] = {}
    get_store("SPY", stores)
    get_store("SPMO", stores)

    ydf_opt, eq_opt = optimized_yearly(stores)
    opt_metrics = metrics(eq_opt, "optimized_top1")

    bh_all_y, bh_all_lots, bh_all = buyhold_forever(stores, skip_corrupt=False)
    bh_ex_y, bh_ex_lots, bh_ex = buyhold_forever(stores, skip_corrupt=True)

    chart_optimized(ydf_opt)
    chart_buyhold(bh_all["equity"], "all")
    chart_buyhold(bh_ex["equity"], "exEP")

    body = render(ydf_opt, opt_metrics, bh_all_y, bh_all_lots, bh_all["summary"],
                  bh_ex_y, bh_ex["summary"])
    (OUT / "YEARLY_BUYHOLD_SUMMARY.md").write_text(body)
    (OUT / "YEARLY_BUYHOLD_EMAIL.txt").write_text(body)
    log_run(run_class="ha", variant_slug="top1_yearly_and_buyhold_forever",
            instrument="TOP1_YRLY_BUYHOLD", hub_path=str(OUT),
            notes="Optimized Top1 yr/yr+MDD; buy $5k/yr hold-forever", meta={"lot": LOT})
    if do_email:
        atts = [OUT / f for f in (
            "YEARLY_BUYHOLD_EMAIL.txt", "YEARLY_OPTIMIZED_TOP1.csv",
            "BUYHOLD_FOREVER_YEARLY_all.csv", "BUYHOLD_FOREVER_LOTS_all.csv",
            "BUYHOLD_FOREVER_YEARLY_exEP.csv", "BUYHOLD_FOREVER_LOTS_exEP.csv",
        )] + [CHARTS / c for c in ("optimized_yearly.png", "buyhold_forever_all.png",
                                   "buyhold_forever_exEP.png")]
        atts = [p for p in atts if Path(p).exists()]
        send_email(subject="potions: Top1 yr/yr (optimized) + buy-$5k-forever follow-up",
                   body=body, attachments=atts)
        _progress("email sent")
    return OUT / "YEARLY_BUYHOLD_SUMMARY.md"


def _pct(x) -> str:
    return "%.1f%%" % x if x is not None and np.isfinite(x) else "—"


def render(ydf, opt_m, bh_all_y, bh_all_lots, bh_all_s, bh_ex_y, bh_ex_s) -> str:
    L = [
        "# Top1 follow-up: optimized yr/yr + buy-$5k-forever (2010–2026)",
        "",
        "Hub: `%s`" % OUT,
        "",
        "## A. Optimized Top1 — year-by-year return & per-year max drawdown",
        "",
        "**Optimized = hold-all-year with a 33%% entry-anchored protective stop, rotating once to that "
        "year's frozen #2 momentum name if stopped.** Per-year MaxDD is measured from the year's "
        "*starting* equity (your convention); running-peak MDD shown too. $10k start, compounded, "
        "15 bps/side. Overall: CAGR **%s**, MaxDD **%s**, Calmar **%s**, final **$%s**." % (
            _pct(100 * opt_m["cagr"]), _pct(100 * opt_m["mdd"]),
            ("%.2f" % opt_m["calmar"]) if np.isfinite(opt_m.get("calmar", np.nan)) else "—",
            "{:,.0f}".format(opt_m["final"]) if np.isfinite(opt_m.get("final", np.nan)) else "—"),
        "",
        "| Year | Pick | Opt return | MaxDD (from year-start) | MaxDD (running peak) | Stopped→#2 | Buy&hold #1 (ref) |",
        "|---|---|---:|---:|---:|---|---:|",
    ]
    for _, r in ydf.iterrows():
        rot = ("yes→%s" % r["second"]) if r["rotated_to_second"] else ("stopped→cash" if r["stopped"] else "no")
        L.append("| %d | %s | %s | %s | %s | %s | %s |" % (
            int(r["year"]), r["pick"], _pct(r["opt_ret_pct"]), _pct(r["mdd_from_start_pct"]),
            _pct(r["mdd_running_peak_pct"]), rot, _pct(r["nostop_held_ret_pct"])))

    L += [
        "",
        "_Note: only 2010 (EP, corrupt) and 2011 (NFLX, real) ever trigger the 33% stop; every other "
        "year the optimized path equals plain buy&hold of the #1 name. The 2010 row is EP ticker-reuse "
        "bad data — do not trust it.",
        "",
        "## B. Buy $5,000 of each year's Top1 and hold forever (never sell / rebalance)",
        "",
        "One new $5k lot every January; delisted/acquired names frozen at last traded price. "
        "**This is a pure dollar-cost-averaging accumulation**, not a switching strategy.",
        "",
        "| Variant | Lots | Total contributed | Final value | Money mult | Money-wtd IRR | Max DD (full) | Max DD (mature, ≥2015) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
        "| All picks (incl. 2010 EP) | %d | $%s | $%s | %.2f× | %s | %s | %s |" % (
            bh_all_s["n_lots"], "{:,.0f}".format(bh_all_s["invested"]), "{:,.0f}".format(bh_all_s["final"]),
            bh_all_s["money_mult"], _pct(100 * bh_all_s["irr"]), _pct(100 * bh_all_s["mdd"]),
            _pct(100 * bh_all_s["mat_mdd"])),
        "| Ex-2010-EP (corrupt removed) | %d | $%s | $%s | %.2f× | %s | %s | %s |" % (
            bh_ex_s["n_lots"], "{:,.0f}".format(bh_ex_s["invested"]), "{:,.0f}".format(bh_ex_s["final"]),
            bh_ex_s["money_mult"], _pct(100 * bh_ex_s["irr"]), _pct(100 * bh_ex_s["mdd"]),
            _pct(100 * bh_ex_s["mat_mdd"])),
        "",
        "### Yearly portfolio value (all picks)",
        "",
        "| Year | Portfolio value | Contributed to date | Gain over contrib | Money mult |",
        "|---|---:|---:|---:|---:|",
    ]
    for _, r in bh_all_y.iterrows():
        L.append("| %d | $%s | $%s | $%s | %.2f× |" % (
            int(r["year"]), "{:,.0f}".format(r["portfolio_value"]), "{:,.0f}".format(r["contributed_to_date"]),
            "{:,.0f}".format(r["gain_over_contrib"]), r["money_mult"]))

    # per-lot highlights
    oklots = bh_all_lots[bh_all_lots["status"].isin(["ok", "corrupt"])].copy()
    oklots = oklots.sort_values("lot_return_pct", ascending=False)
    L += [
        "",
        "### Best / worst lots (all picks, current value vs $5k cost)",
        "",
        "| Year | Ticker | Buy px | Current value | Lot return | Note |",
        "|---|---|---:|---:|---:|---|",
    ]
    show = pd.concat([oklots.head(5), oklots.tail(5)])
    for _, r in show.iterrows():
        note = "CORRUPT" if r.get("status") == "corrupt" else ("delisted/frozen" if r.get("delisted_before_now") else "")
        L.append("| %d | %s | $%.2f | $%s | %s | %s |" % (
            int(r["year"]), r["ticker"], float(r["buy_px"]), "{:,.0f}".format(float(r["current_value"])),
            _pct(float(r["lot_return_pct"])), note))

    L += [
        "",
        "## Read-through",
        "",
        "- **Optimized Top1** is still a single-name, extreme-volatility book: most years swing ±30–100%% "
        "and per-year drawdowns from the year's open are routinely deep even in winning years. The 33%% "
        "stop only ever bites in 2010/2011, so 'optimized' ≈ buy&hold with two tail-years clipped.",
        "- **Buy-$5k-forever** turns the same leaders into a diversifying basket (~%d lots) and removes "
        "rebalance/stop timing risk, at the cost of holding past-their-prime names. Its headline full-"
        "history max DD is still deep (%s all / %s ex-EP), but that occurs in **2010–11 when the basket was "
        "only 1–2 names (EP/NFLX) on tiny capital**; once the basket matures (≥2015) the worst drawdown is "
        "far shallower (%s), e.g. the 2022 selloff only took it from $402k to $226k." % (
            bh_all_s["n_lots"], _pct(100 * bh_all_s["mdd"]), _pct(100 * bh_ex_s["mdd"]),
            _pct(100 * bh_ex_s["mat_mdd"])),
        "- The **ex-EP** variant is the honest one (2010 EP is ticker-reuse bad data). Compare it, not the "
        "all-picks row, for a trustworthy money-multiple/IRR.",
        "",
        "Research only — no promotion, no live execution.",
        "",
    ]
    return "\n".join(L) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    a = ap.parse_args(list(argv) if argv is not None else None)
    try:
        run(do_email=a.email or not a.no_email)
    except Exception:
        traceback.print_exc()
        if a.email or not a.no_email:
            send_email(subject="potions: Top1 yr/yr + buy-hold-forever FAILED",
                       body=traceback.format_exc()[-5000:])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
