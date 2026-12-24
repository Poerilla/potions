"""MNQ prior-opposed investor report (2026-11-15).

- Why MNQ is / is not a small-scale candidate in the ST+PMC prior-opposed class.
- Incremental update (MNQ tape was frozen at 2026-03-03).
- $50k invested at the start of each active year, held to today (fixed size and compounding).
- Footnote 1: minimum investment for an NQ-only CTA vehicle.
- Footnote 2: last two months NQ / MNQ (replay) vs the 3 live OANDA books, dollar for dollar.

Sizing convention throughout: one book needs 3x its worst intrabar stress drawdown as
reference capital (same as live/state/institutional_strategy_metrics).
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
NY = "America/New_York"
OUT = REPO / "live" / "state" / "mnq_po_investor_report_20261115"
MNQ_NEW = REPO / "live/state/mnq_v2b_prior_opposed_stpmc_resting_limit_through_20261114"
MNQ_OLD = REPO / "live/state/mnq_v2b_prior_opposed_stpmc_resting_limit"
NQ_NEW = REPO / "live/state/nq_v2b_prior_opposed_stpmc_resting_limit_through_20261114"
OANDA_JSON = Path("/tmp/oanda_2m.json")
REF_MULT = 3.0
START_CASH = 50_000.0
WIN_START, WIN_END = "2026-09-14", "2026-11-13"
NQ_MARGIN_PER_CONTRACT = 31_000.0  # assumption; confirm with the FCM before quoting


def _units(hub: Path) -> pd.DataFrame:
    path = next((hub / "states").glob("*/unit_trades.csv"))
    u = pd.read_csv(path)
    ts = pd.to_datetime(u["entry_ts"], utc=True).dt.tz_convert(NY)
    u["session"] = ts.dt.date.astype(str)
    return u


def _campaigns(u: pd.DataFrame) -> pd.DataFrame:
    g = u.groupby("trade_id", sort=False)
    c = pd.DataFrame({"session": g.session.first(), "net": g.net_usd.sum(), "units": g.size()}).reset_index()
    return c.sort_values("session").reset_index(drop=True)


def _summary(hub: Path) -> dict:
    return pd.read_csv(hub / "summary.csv").iloc[0].to_dict()


def _max_dd(equity: pd.Series) -> float:
    peak = equity.cummax()
    return float(((equity - peak) / peak).min())


def scenario(camps: pd.DataFrame, start: str, book_cap: float, book_units: int, compound: bool) -> dict:
    sub = camps[camps.session >= start]
    eq = START_CASH
    books_fixed = max(0, int(START_CASH // book_cap))
    path = [eq]
    skipped = 0
    for _, r in sub.iterrows():
        books = int(eq // book_cap) if compound else books_fixed
        if books <= 0:
            skipped += 1
            path.append(eq)
            continue
        eq += r.net / r.units * book_units * books
        path.append(eq)
    first = pd.Timestamp(sub.session.iloc[0]) if len(sub) else pd.Timestamp(start)
    last = pd.Timestamp(camps.session.iloc[-1])
    years = max((last - first).days / 365.25, 1e-9)
    return {
        "start": start,
        "first_trade": str(first.date()),
        "years": years,
        "campaigns": len(sub),
        "start_books": books_fixed,
        "end_books": int(eq // book_cap) if compound else books_fixed,
        "end_equity": eq,
        "total_return": eq / START_CASH - 1.0,
        "cagr": (eq / START_CASH) ** (1.0 / years) - 1.0 if eq > 0 else -1.0,
        "max_dd": _max_dd(pd.Series(path)),
        "skipped": skipped,
    }


def window(camps: pd.DataFrame) -> dict:
    w = camps[(camps.session >= WIN_START) & (camps.session <= WIN_END)]
    daily = w.groupby("session").net.sum()
    eq = daily.cumsum()
    dd = float((eq - eq.cummax()).min()) if len(eq) else 0.0
    return {"pnl": float(w.net.sum()), "n": len(w), "win": float((w.net > 0).mean()) if len(w) else 0.0, "dd": min(dd, 0.0)}


def fmt_money(x: float) -> str:
    return ("-$" if x < 0 else "$") + "{:,.0f}".format(abs(x))


def pct(x: float) -> str:
    return "{:+.1f}%".format(100 * x)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    mnq_old, mnq_new, nq_new = _summary(MNQ_OLD), _summary(MNQ_NEW), _summary(NQ_NEW)
    mnq_c = _campaigns(_units(MNQ_NEW))
    nq_c = _campaigns(_units(NQ_NEW))
    mnq_stress = abs(float(mnq_new["intrabar_stress_dd_usd"]))
    nq_stress = abs(float(nq_new["intrabar_stress_dd_usd"]))
    mnq_cap = REF_MULT * mnq_stress
    nq_cap = REF_MULT * nq_stress
    inc = mnq_c[mnq_c.session > "2026-03-03"]

    first_year = int(mnq_c.session.iloc[0][:4])
    last_year = int(mnq_c.session.iloc[-1][:4])
    starts = [mnq_c.session.iloc[0]] + ["%d-01-01" % y for y in range(first_year + 1, last_year + 1)]
    rows = []
    for i, s in enumerate(starts):
        fx = scenario(mnq_c, s, mnq_cap, 5, compound=False)
        cp = scenario(mnq_c, s, mnq_cap, 5, compound=True)
        rows.append((i, fx, cp))

    yearly = mnq_c.assign(y=mnq_c.session.str[:4]).groupby("y").net.agg(["sum", "count"])
    nq_yearly = nq_c.assign(y=nq_c.session.str[:4]).groupby("y").net.sum()

    L = []
    L += [
        "# MNQ prior-opposed: candidate status, update, $50k scenarios (2026-11-15)",
        "",
        "Strategy: v2b opening-range breakout, armed only after the same-session opposite hourly ST+PMC 25/75 limit is knowably resting (hour-complete resting-limit gate). Book `S_1_1_3`: 5 contracts in, TP1 1, TP2 1, 3-contract runner to 15:59. Engine + PaperBroker 1m replay, fees and 1-tick slippage, 0 causality violations.",
        "",
        "## 1. Is MNQ a smaller-scale candidate?",
        "",
        "**Yes on the evidence: MNQ is the small-account expression of the same edge, not a rejected strategy.** It has never been put forward on its own for three reasons, none of which is about edge:",
        "",
        "1. **It is the same signal as NQ at 1/10 size.** Same index, same gate, same entries ({} of {} MNQ campaigns land on an NQ campaign day). It adds no diversification next to NQ, and the futures deployment plan forbids micro+full stacking on the same index (one NQ-family sleeve per session).".format(
            int(mnq_c.session.isin(set(nq_c.session)).sum()), len(mnq_c)
        ),
        "2. **Its tape was stale.** The MNQ book was last replayed on data ending 2026-03-03; the NQ book was refreshed in October. It was never re-validated on 2026 data until today.",
        "3. **Costs bite a little harder.** Fees and slippage are per contract, so the micro keeps slightly less than 1/10 of NQ: MNQ net {} vs NQ/10 {} on the same window.".format(
            fmt_money(float(mnq_new["net_usd"])), fmt_money(float(nq_new["net_usd"]) / 10)
        ),
        "",
        "What makes it a candidate: it fits accounts NQ cannot. One MNQ book needs **{}** of reference capital (3x stress), against **{}** for one NQ book.".format(fmt_money(mnq_cap), fmt_money(nq_cap)),
        "",
        "## 2. Incremental update (MNQ data extended 2026-03-04 to 2026-11-13 from Databento)",
        "",
        "| Run | Trades | Net | Stress DD | Win % | PF | N/S |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name, s in [("Through 2026-03-03 (previous)", mnq_old), ("Through 2026-11-13 (now)", mnq_new), ("NQ through 2026-11-13 (reference)", nq_new)]:
        L.append(
            "| %s | %s | %s | %s | %.1f | %.2f | %.2f |"
            % (name, s["trades"], fmt_money(float(s["net_usd"])), fmt_money(float(s["intrabar_stress_dd_usd"])),
               float(s["win_rate_pct"]), float(s["profit_factor"]), float(s["net_over_stress"]))
        )
    L += [
        "",
        "Since the last MNQ update: **{} campaigns, {} net, win rate {:.0f}%** (5 MNQ book).".format(
            len(inc), fmt_money(float(inc.net.sum())), 100 * float((inc.net > 0).mean()) if len(inc) else 0
        ),
        "",
        "| Year | Campaigns | MNQ net (5-lot book) | NQ net (5-lot book) |",
        "|---|---:|---:|---:|",
    ]
    for y, r in yearly.iterrows():
        L.append("| %s | %d | %s | %s |" % (y, r["count"], fmt_money(r["sum"]), fmt_money(float(nq_yearly.get(y, 0.0)))))
    L += [
        "",
        "## 3. $50k invested at the start of each active year, held to 2026-11-13",
        "",
        "Sizing: one book (5 MNQ) per **{}** of equity (3x the worst stress drawdown). $50k buys **{}** books at the start.".format(fmt_money(mnq_cap), int(START_CASH // mnq_cap)),
        "",
        "- **Fixed**: books set once from the $50k and never changed; profits sit in cash.",
        "- **Compounding**: books recomputed before every campaign from current equity (whole books only).",
        "",
        "Drawdown is on closed-campaign equity; intrabar dips are deeper by roughly the stress-vs-closed gap (small for this book).",
        "",
        "| Scenario | Start | Years | Campaigns | Fixed end | Fixed return | Fixed CAGR | Fixed max DD | Comp. end | Comp. return | Comp. CAGR | Comp. max DD | End books |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for i, fx, cp in rows:
        L.append(
            "| Year %d | %s | %.1f | %d | %s | %s | %s | %s | %s | %s | %s | %s | %d |"
            % (i, fx["first_trade"], fx["years"], fx["campaigns"], fmt_money(fx["end_equity"]), pct(fx["total_return"]),
               pct(fx["cagr"]), pct(fx["max_dd"]), fmt_money(cp["end_equity"]), pct(cp["total_return"]), pct(cp["cagr"]),
               pct(cp["max_dd"]), cp["end_books"])
        )
    L += [
        "",
        "Caveats: replay results, not live fills. The 3x-stress sizing uses the full-sample worst drawdown, so it carries some hindsight. Year 5 covers about 10.5 months, so its CAGR is annualised from under a year and should not be read as a forecast. 2026 has been the book's weakest stretch (closed-equity trough 2026-10-09), which is why later start years show deeper drawdowns.",
        "",
    ]

    # Footnote 1
    nq_years = (pd.Timestamp(nq_c.session.iloc[-1]) - pd.Timestamp(nq_c.session.iloc[0])).days / 365.25
    nq_annual = float(nq_new["net_usd"]) / nq_years
    margin = 5 * NQ_MARGIN_PER_CONTRACT
    floor_cap = nq_stress + margin
    tiers = [
        ("Survival floor", floor_cap, "covers the worst historical drawdown plus exchange margin for 5 NQ; a repeat of the worst drawdown leaves only margin"),
        ("Aggressive (worst DD = 40% of capital)", nq_stress / 0.40, "drawdown tolerance typical of aggressive single-strategy CTA sleeves"),
        ("House standard (3x stress)", nq_cap, "same convention as every ranking in this repo; worst DD = 33%"),
        ("Moderate (worst DD = 20%)", nq_stress / 0.20, "for investors who want a smoother ride"),
    ]
    L += [
        "## Footnote 1: minimum investment for an NQ-only CTA vehicle",
        "",
        "The NQ book trades in whole sets of 5 NQ (1/1/3 ladder), so capital comes in steps of one book. Fewer contracts break the ladder that produces the result. Worst intrabar stress drawdown on 5 NQ (2021-03 to 2026-11): **{}**, trough 2026-08-05 (recent). Average net per year at one book: **{}**. Exchange margin assumed at {} per NQ ({} for 5); confirm with the FCM.".format(
            fmt_money(nq_stress), fmt_money(nq_annual), fmt_money(NQ_MARGIN_PER_CONTRACT), fmt_money(margin)
        ),
        "",
        "| Tier | Capital per book | Worst DD as % of capital | Avg yearly net as % of capital | Read |",
        "|---|---:|---:|---:|---|",
    ]
    for name, cap, read in tiers:
        L.append("| %s | %s | %.0f%% | %.0f%% | %s |" % (name, fmt_money(cap), 100 * nq_stress / cap, 100 * nq_annual / cap, read))
    L += [
        "",
        "**Recommendation: minimum subscription about $325k (aggressive tier), and $400k as the standard ticket (3x stress, one 5-NQ book).** Below roughly $280k one repeat of the worst drawdown would leave only enough for margin, so the vehicle would have to stop trading. Above $400k, scale in whole-book steps (about $380k each). The strategy is intraday and flat by 15:59, so there is no overnight gap risk on top of these numbers. Its correlation with QQQ is about -0.1 (repo institutional metrics), which supports the market-independent pitch.",
        "",
    ]

    # Footnote 2
    oanda = json.loads(OANDA_JSON.read_text())
    books = [
        ("NQ prior-opposed (replay, 5 NQ)", window(nq_c), nq_stress, float(nq_new["net_usd"]) / nq_years, "replay"),
        ("MNQ prior-opposed (replay, 5 MNQ)", window(mnq_c), mnq_stress,
         float(mnq_new["net_usd"]) / ((pd.Timestamp(mnq_c.session.iloc[-1]) - pd.Timestamp(mnq_c.session.iloc[0])).days / 365.25), "replay"),
    ]
    live_meta = {
        "101-002-39860312-003": ("NAS100 clean-break (live OANDA, 10/30 lots)", 15_284.0, 94_494.0 / 8.87),
        "101-002-39860312-004": ("USDJPY Asia-range (live OANDA, 700k)", 24_627.0, 191_141.0 / 11.05),
        "101-002-39860312-005": ("USDJPY Monday OR (live OANDA, 300k; since 2026-10-01)", 27_000.0, 222_000.0 / 22.9),
    }
    for acct, (name, stress, annual) in live_meta.items():
        v = oanda[acct]
        daily = pd.Series(v["daily"]).sort_index()
        eq = daily.cumsum()
        dd = float((eq - eq.cummax()).min()) if len(eq) else 0.0
        pnl = float(v["fill_pl"]) + float(v["financing"])
        books.append((name, {"pnl": pnl, "n": int(v["closing_fills"]), "win": float("nan"), "dd": min(dd, 0.0)}, stress, annual, "live"))
    L += [
        "## Footnote 2: last two months ({} to {}), NQ/MNQ vs the 3 live OANDA books".format(WIN_START, WIN_END),
        "",
        "Dollar for dollar: every book is put on the same risk footing by allocating 3x its research worst stress drawdown at the size it actually trades. Return on that capital is the comparable number. 'Expected' is the research average for two months at the same size.",
        "",
        "| Book | Source | Ref capital (3x stress) | 2-month P&L | Return on ref capital | Expected 2-month return | Window drawdown | Per $100k at equal risk |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name, w, stress, annual, src in books:
        cap = REF_MULT * stress
        ret = w["pnl"] / cap
        exp = annual * 2 / 12 / cap
        L.append(
            "| %s | %s | %s | %s | %s | %s | %s | %s |"
            % (name, src, fmt_money(cap), fmt_money(w["pnl"]), pct(ret), pct(exp), fmt_money(w["dd"]), fmt_money(ret * 100_000))
        )
    L += [
        "",
        "**Flags.** NAS100 clean-break's live two-month drawdown (−$16.0k) already exceeds its research worst stress at the current 30-lot cap (−$15.3k over 9 years). Part of the window ran at the older 40-lot cap (about −$20k research stress), so it is inside that envelope but at the edge; worth watching. Asia's window drawdown (−$20.9k) is close to its research worst (−$24.6k). Both live books are below expectation; the prior-opposed family (replay) is above it.",
        "",
        "Read: the NQ/MNQ rows are Engine+PaperBroker replays on Databento bars (same code path the live demos use, but not live fills). OANDA rows are realized practice-account P&L including financing. Monday OR's account only started trading 2026-10-01, so its window is about six weeks. Live OANDA risk inputs: NAS = 10x the 1m-fill validation stress (cap 30), Asia = the 0/0/7 live-effective ladder, Monday OR = Phase 2 research lot.",
        "",
        "Hubs: `{}`, `{}`, `{}`.".format(MNQ_NEW.relative_to(REPO), NQ_NEW.relative_to(REPO), OUT.relative_to(REPO)),
    ]
    text = "\n".join(L)
    (OUT / "REPORT.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
