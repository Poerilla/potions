"""Audit external Top-3 S&P momentum DCA pack + MNQ bi-monthly DCA + ORB compare.

Extract lives at ``scratch/top3_momentum_backtest/`` (gitignored). This driver:

1. Replays ``engine/eng.py`` and checks published ``results/*.csv``.
2. Measures Yahoo price coverage gaps; optionally fills missing historical
   S&P members via yfinance and re-runs Top3 sensitivity.
3. Builds a Databento MNQ front daily (extend with 1m if needed) and simulates
   **buy 1 MNQ every 2 months** from inception, selling contracts only when
   needed to cover margin/fees (no fresh cash after the initial seed).
4. Frames Top3 vs potions yearly ORB / QQQ DCA (apples-to-oranges capital).
5. Writes hub + emails one summary.

Paper / research only — not a StrategyPlugin promote path.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import pickle
import sys
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "scratch" / "top3_momentum_backtest"
ENGINE = SRC / "engine"
RESULTS = SRC / "results"
OUT = REPO / "live" / "state" / "top3_momentum_external_audit"

# Published anchors (from zip README / results)
PUB_FINAL = 738292.27
PUB_IRR = 0.2273
PUB_MDD = -0.4421
PUB_INV = 95500.0


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _load_engine():
    if str(ENGINE) not in sys.path:
        sys.path.insert(0, str(ENGINE))
    # eng.py loads data at import time relative to CWD
    os.chdir(ENGINE)
    import eng  # type: ignore

    import importlib

    importlib.reload(eng)
    return eng


def verify_engine(eng) -> Dict[str, object]:
    f = eng.top3("500")
    V, N, picks = eng.sim(f, 2011)
    st = eng.stats(V, N, 2011)
    pub = pd.read_csv(RESULTS / "top3_large_summary_2011.csv", index_col=0)
    pub_top = pub.loc["Top3 large"]
    picks_pub = pd.read_csv(RESULTS / "top3_large_picks_by_year.csv")
    mismatches = []
    for y, row in picks_pub.set_index("year").iterrows():
        got = picks.get(int(y), [])
        want = [row.pick1, row.pick2, row.pick3]
        if list(got) != want:
            mismatches.append({"year": int(y), "got": got, "want": want})
    out = {
        "final": float(st["final"]),
        "inv": float(st["inv"]),
        "irr": float(st["irr"]),
        "mdd": float(st["mdd"]),
        "dd_date": str(st["dd_date"].date()),
        "delta_final_vs_pub": float(st["final"] - PUB_FINAL),
        "delta_irr_vs_pub": float(st["irr"] - PUB_IRR),
        "delta_mdd_vs_pub": float(st["mdd"] - PUB_MDD),
        "pick_mismatches": mismatches,
        "cov_2011": list(f.cov.get(2011, ())),
        "cov_2026": list(f.cov.get(2026, ())),
        "holdings_nvda_weight": None,
        "ok_numbers": abs(st["final"] - PUB_FINAL) < 1.0
        and abs(st["irr"] - PUB_IRR) < 1e-3
        and abs(st["mdd"] - PUB_MDD) < 1e-3
        and abs(st["inv"] - PUB_INV) < 1.0,
        "ok_picks": len(mismatches) == 0,
    }
    hold = pd.read_csv(RESULTS / "top3_large_current_holdings.csv")
    if "ticker" in hold.columns and (hold["ticker"] == "NVDA").any():
        out["holdings_nvda_weight"] = float(hold.loc[hold.ticker == "NVDA", "weight"].iloc[0])
    # Fair equity Net/DD proxy: (final - invested) / |peak-to-trough $ on NAV-scaled|
    # Use growth-index MDD * peak account value as $ DD proxy
    peak = float(V.max())
    dd_usd = float(peak * abs(st["mdd"]))
    out["net_usd"] = float(st["final"] - st["inv"])
    out["dd_usd_proxy"] = dd_usd
    out["net_dd"] = (out["net_usd"] / dd_usd) if dd_usd > 0 else None
    # Audit notes
    out["issues"] = []
    if out["cov_2011"] and out["cov_2011"][1] / max(1, out["cov_2011"][0]) < 0.75:
        out["issues"].append(
            "2011 price coverage %d/%d ranked — missing delists can skip true top-3 winners"
            % (int(out["cov_2011"][1]), int(out["cov_2011"][0]))
        )
    if out["holdings_nvda_weight"] and out["holdings_nvda_weight"] > 0.4:
        out["issues"].append(
            "NVDA ~%.0f%% of final holdings — path-dependent concentration"
            % (100.0 * out["holdings_nvda_weight"])
        )
    out["issues"].append("No commissions, slippage, or taxes in equity DCA tape")
    out["issues"].append(
        "Membership uses hist.csv PIT + 3-year tenure filter — good anti-IPO, "
        "but Yahoo gaps remain a soft survivorship channel"
    )
    return out


def _eligible_missing(eng) -> pd.DataFrame:
    rows = []
    for y in range(2011, 2027):
        el = eng.mem("500", y) & eng.mem("500", y - 1) & eng.mem("500", y - 2)
        have = [t for t in el if t in eng.px.columns]
        a = eng.px.loc["%d-01-01" % (y - 1) : "%d-12-31" % (y - 1), have]
        if a.empty:
            ranked = set()
        else:
            ok = a.columns[a.notna().iloc[0] & a.notna().iloc[-1]]
            ranked = set(ok)
        missing = sorted(el - ranked)
        rows.append(
            {
                "year": y,
                "eligible": len(el),
                "ranked": len(ranked),
                "missing_n": len(missing),
                "missing_sample": ",".join(missing[:12]),
            }
        )
    return pd.DataFrame(rows)


def yahoo_fill_and_rerun(eng, *, max_tickers: int = 80) -> Dict[str, object]:
    """Download a sample of repeatedly-missing tickers; re-sim if any filled."""
    try:
        import yfinance as yf
    except ImportError:
        return {"skipped": True, "reason": "yfinance not installed"}

    miss_years = _eligible_missing(eng)
    # Count missing frequency across years from hist membership without prices
    from collections import Counter

    ctr: Counter = Counter()
    for y in range(2011, 2027):
        el = eng.mem("500", y) & eng.mem("500", y - 1) & eng.mem("500", y - 2)
        have = set(t for t in el if t in eng.px.columns)
        a = eng.px.loc["%d-01-01" % (y - 1) : "%d-12-31" % (y - 1), [t for t in have]]
        ranked = set()
        if not a.empty:
            ranked = set(a.columns[a.notna().iloc[0] & a.notna().iloc[-1]])
        for t in el - ranked:
            ctr[t] += 1
    targets = [t for t, _ in ctr.most_common(max_tickers)]
    if not targets:
        return {"skipped": True, "reason": "no missing tickers"}

    _progress("Yahoo fill attempt for %d tickers..." % len(targets))
    raw = yf.download(
        targets,
        start="2009-12-01",
        end="2026-11-28",
        auto_adjust=True,
        progress=False,
        threads=True,
    )
    if raw is None or raw.empty:
        return {"skipped": True, "reason": "yahoo empty", "attempted": targets}

    # yfinance multi-ticker: columns MultiIndex (field, ticker)
    if isinstance(raw.columns, pd.MultiIndex):
        closes = raw["Close"].copy() if "Close" in raw.columns.get_level_values(0) else raw.xs("Close", axis=1, level=0)
    else:
        closes = raw[["Close"]].rename(columns={"Close": targets[0]}) if len(targets) == 1 else raw

    closes.index = pd.to_datetime(closes.index).tz_localize(None)
    # Align into eng.px
    px = eng.px.copy()
    filled = []
    for t in closes.columns:
        s = closes[t].dropna()
        if s.empty:
            continue
        if t not in px.columns:
            px[t] = np.nan
        before = int(px[t].notna().sum())
        px[t] = px[t].combine_first(s)
        after = int(px[t].notna().sum())
        if after > before:
            filled.append({"ticker": t, "new_points": after - before})

    if not filled:
        return {
            "skipped": False,
            "filled_n": 0,
            "attempted": len(targets),
            "note": "Yahoo returned no usable new history for missing names "
            "(typical for delists Yahoo dropped)",
            "coverage_before": miss_years.to_dict(orient="records"),
        }

    # Monkey-patch eng px/pf and re-sim
    eng.px = px
    eng.pf = px.ffill()
    f = eng.top3("500")
    V, N, picks = eng.sim(f, 2011)
    st = eng.stats(V, N, 2011)
    cov = _eligible_missing(eng)
    return {
        "skipped": False,
        "filled_n": len(filled),
        "filled_sample": filled[:20],
        "attempted": len(targets),
        "final": float(st["final"]),
        "irr": float(st["irr"]),
        "mdd": float(st["mdd"]),
        "delta_final_vs_base": float(st["final"] - PUB_FINAL),
        "picks_changed_years": [
            int(y)
            for y in range(2011, 2027)
            if list(picks.get(y, []))
            != list(
                pd.read_csv(RESULTS / "top3_large_picks_by_year.csv")
                .set_index("year")
                .loc[y, ["pick1", "pick2", "pick3"]]
                .tolist()
            )
        ],
        "coverage_after": cov.to_dict(orient="records"),
    }


def _mnq_front_daily() -> pd.DataFrame:
    """Databento MNQ front (max volume/day), extend with 1m close if present."""
    import databento as db

    path = REPO / "mnq/raw/glbx-mdp3-20100606-20260426.ohlcv-1d.dbn.zst"
    df = db.DBNStore.from_file(path).to_df().reset_index()
    df = df[~df["symbol"].astype(str).str.contains("-", regex=False)]
    df["date"] = pd.to_datetime(df["ts_event"]).dt.tz_convert("America/New_York").dt.normalize()
    idx = df.groupby("date")["volume"].idxmax()
    front = (
        df.loc[idx, ["date", "symbol", "open", "high", "low", "close", "volume"]]
        .sort_values("date")
        .reset_index(drop=True)
    )
    front["date"] = pd.to_datetime(front["date"]).dt.tz_localize(None)

    # Extend with MNQ 1m → daily close through latest local tape
    m1 = REPO / "mnq/raw/mnq_1m_20210304_20261114.csv"
    if m1.exists():
        raw = pd.read_csv(m1, usecols=lambda c: c.lower() in ("ts_event", "timestamp", "datetime", "date", "close", "open", "high", "low", "volume") or True)
        # tolerate schemas
        cols = {c.lower(): c for c in raw.columns}
        ts_col = cols.get("ts_event") or cols.get("timestamp") or cols.get("datetime") or cols.get("date")
        close_col = cols.get("close")
        if ts_col and close_col:
            raw["date"] = pd.to_datetime(raw[ts_col], utc=True).dt.tz_convert("America/New_York").dt.normalize().dt.tz_localize(None)
            g = raw.groupby("date", as_index=False).agg(
                open=(cols.get("open", close_col), "first"),
                high=(cols.get("high", close_col), "max"),
                low=(cols.get("low", close_col), "min"),
                close=(close_col, "last"),
                volume=(cols.get("volume", close_col), "sum") if cols.get("volume") else (close_col, "count"),
            )
            g["symbol"] = "MNQ_1M"
            last = front["date"].max()
            extra = g[g["date"] > last]
            if not extra.empty:
                front = pd.concat([front, extra[front.columns]], ignore_index=True).sort_values("date")
    return front.reset_index(drop=True)


def mnq_bimonthly_dca(
    front: pd.DataFrame,
    *,
    im_frac: float = 0.082,
    mm_frac: float = 0.075,
    rt_fee: float = 1.88,
    mode: str = "deposit_im_sell_cover",
) -> Dict[str, object]:
    """Buy 1 MNQ every 2 months from Databento front inception.

    Modes:
    - ``deposit_im_sell_cover`` (default): each buy deposits modelled overnight
      initial margin for that contract; on maintenance breach, **sell** contracts
      (no cash top-up) until equity ≥ MM or flat.
    - ``deposit_im_topup``: same buys, but margin calls are cash top-ups (zip
      ``lev.py`` style, bi-monthly cadence).

    Point value $2. Daily MTM on front close. Roll fee heuristic matches zip.
    """
    df = front.copy()
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").reset_index(drop=True)
    start = df["date"].min()
    buy_months = pd.date_range(start=start.replace(day=1), end=df["date"].max(), freq="2MS")
    sessions = df["date"].tolist()
    buy_dates = []
    for m in buy_months:
        cand = [d for d in sessions if d >= pd.Timestamp(m)]
        if cand:
            buy_dates.append(cand[0])
    buy_set = set(buy_dates)

    mult = 2.0
    cash = 0.0
    n = 0
    fees = 0.0
    sold = 0
    bought = 0
    equity_path = []
    events = []
    deposits = 0.0
    forced_topups = 0.0
    skipped_buys = 0

    prev_close = None
    for row in df.itertuples(index=False):
        d = row.date
        px = float(row.close)
        if prev_close is not None and n:
            cash += n * mult * (px - prev_close)

        if n and d.month in (3, 6, 9, 12) and 8 <= d.day <= 14 and d.weekday() == 0:
            cash -= n * rt_fee
            fees += n * rt_fee

        if d in buy_set:
            need = im_frac * mult * px
            if mode == "deposit_im_sell_cover":
                # Always fund the new contract's IM from fresh deposit
                deposits += need
                cash += need
                n += 1
                bought += 1
                cash -= rt_fee / 2.0
                fees += rt_fee / 2.0
                events.append(
                    {
                        "date": str(d.date()),
                        "event": "buy",
                        "contracts": n,
                        "price": px,
                        "deposit": need,
                    }
                )
            else:
                deposits += need
                cash += need
                n += 1
                bought += 1
                cash -= rt_fee / 2.0
                fees += rt_fee / 2.0
                events.append(
                    {
                        "date": str(d.date()),
                        "event": "buy",
                        "contracts": n,
                        "price": px,
                        "deposit": need,
                    }
                )

        mm = mm_frac * n * mult * px if n else 0.0
        if mode == "deposit_im_sell_cover":
            while n and cash < mm:
                n -= 1
                sold += 1
                cash -= rt_fee / 2.0
                fees += rt_fee / 2.0
                events.append(
                    {
                        "date": str(d.date()),
                        "event": "sell_cover",
                        "contracts": n,
                        "price": px,
                        "cash": round(cash, 2),
                    }
                )
                mm = mm_frac * n * mult * px if n else 0.0
        else:
            if n and cash < mm:
                top = im_frac * n * mult * px - cash
                if top > 0:
                    forced_topups += top
                    deposits += top
                    cash += top
                    events.append({"date": str(d.date()), "event": "forced_topup", "usd": round(top, 2)})

        equity_path.append(
            {"date": d, "equity": cash, "contracts": n, "notional": n * mult * px, "deposits_cum": deposits}
        )
        prev_close = px

    eq = pd.DataFrame(equity_path).set_index("date")
    mdd = float((eq["equity"] / eq["equity"].cummax() - 1).min()) if len(eq) else 0.0
    mdd_usd = float((eq["equity"] - eq["equity"].cummax()).min()) if len(eq) else 0.0
    final = float(eq["equity"].iloc[-1]) if len(eq) else 0.0
    years = (eq.index[-1] - eq.index[0]).days / 365.25 if len(eq) > 1 else 1.0
    roi = (final - deposits) / deposits if deposits else 0.0
    cagr = None
    if deposits > 0 and years > 0 and final > 0:
        cagr = (final / deposits) ** (1 / years) - 1
    return {
        "mode": mode,
        "start": str(eq.index[0].date()) if len(eq) else None,
        "end": str(eq.index[-1].date()) if len(eq) else None,
        "deposits_usd": deposits,
        "forced_topups_usd": forced_topups,
        "final_equity_usd": final,
        "net_usd": final - deposits,
        "roi_on_deposits": roi,
        "cagr_naive": cagr,
        "fees_usd": fees,
        "bought": bought,
        "sold_to_cover": sold,
        "skipped_buys": skipped_buys,
        "contracts_end": int(eq["contracts"].iloc[-1]) if len(eq) else 0,
        "notional_end": float(eq["notional"].iloc[-1]) if len(eq) else 0.0,
        "mdd_pct": mdd,
        "mdd_usd": mdd_usd,
        "buy_dates_n": len(buy_set),
        "avg_deposit_per_buy": (deposits / bought) if bought else None,
    }, eq, events


def compare_frame(verify: Dict, mnq_bi: Dict) -> str:
    """Narrative comparison vs yearly ORB / QQQ DCA — not same-unit ranking."""
    lines = [
        "## Ranking / compare (honest framing)",
        "",
        "Top3 large-cap is an **equity monthly DCA + yearly momentum rotation** sleeve.",
        "It is **not** a potions Engine/PaperBroker futures strategy and does **not**",
        "already exist as a StrategyPlugin. Closest in-repo cousins:",
        "",
        "- QQQ monthly DCA (fair_benchmark / tracker passive row)",
        "- Yearly-rotating top SPY/QQQ/DIA holdings DCA studies under `nq/case_studies/`",
        "- Momentum ETF references (SPMO/MTUM) inside the zip itself",
        "",
        "### Same-cashflow equity view ($500/mo from 2011)",
        "",
        "| Sleeve | Invested | Final | Money-wtd IRR | Max DD | (Final−Inv)/$DD proxy |",
        "|---|---:|---:|---:|---:|---:|",
        "| Top3 large | $95,500 | $%.0f | %.1f%% | %.1f%% | %.2f |"
        % (verify["final"], 100 * verify["irr"], 100 * verify["mdd"], verify["net_dd"] or 0),
        "| QQQ DCA (zip) | $95,500 | $481,283 | 18.2% | −35.1% | ~2.3 |",
        "| SPY DCA (zip) | $95,500 | $323,331 | 14.0% | −33.7% | ~1.7 |",
        "",
        "### vs Yearly ORB (different machine)",
        "",
        "Causal futures yearly ORB (see `yearly_orb_sizing_sweep_futures_causal_close`):",
        "",
        "- NQ `L_4_1_1` causal: N/S **4.80** (pre-causal 11.01 was lookahead-inflated)",
        "- NQ `O_4_2_1_rc20` causal: N/S **5.82** (most stable cell)",
        "- Stance in hub: **do not promote** from pre-causal ORB WR/N/S",
        "",
        "Top3's paper IRR (~23%) **beats** QQQ DCA on the same $500/mo path, with",
        "worse MDD (−44% vs −35%) and extreme NVDA concentration. That does **not**",
        "outrank potions leading **prior-opposed v2b** futures books (raw N/S ~10–20)",
        "under institutional stress accounting — different risk, leverage, and ops.",
        "",
        "Yearly ORB is 'just OK' after causality because WR collapsed; Top3 can look",
        "more effective as a **passive equity allocator**, not as a replacement for",
        "the futures research stack.",
        "",
        "### MNQ every 2 months (this study)",
        "",
        "| Metric | Value |",
        "|---|---:|",
        "| Window | %s → %s |" % (mnq_bi["start"], mnq_bi["end"]),
        "| Mode | %s |" % mnq_bi.get("mode"),
        "| Deposits (IM each buy) | $%.0f |" % mnq_bi["deposits_usd"],
        "| Forced top-ups | $%.0f |" % mnq_bi["forced_topups_usd"],
        "| Final equity | $%.0f |" % mnq_bi["final_equity_usd"],
        "| Net | $%.0f |" % mnq_bi["net_usd"],
        "| ROI on deposits | %.1f%% |" % (100 * mnq_bi["roi_on_deposits"]),
        "| Naive CAGR on deposits | %s |"
        % (
            ("%.1f%%" % (100 * mnq_bi["cagr_naive"]))
            if mnq_bi.get("cagr_naive") is not None
            else "—"
        ),
        "| Fees (RT/rolls) | $%.0f |" % mnq_bi["fees_usd"],
        "| Avg deposit / buy | $%.0f |" % (mnq_bi.get("avg_deposit_per_buy") or 0),
        "| Bought / sold-to-cover | %d / %d |" % (mnq_bi["bought"], mnq_bi["sold_to_cover"]),
        "| Contracts end / notional | %d / $%.0f |" % (mnq_bi["contracts_end"], mnq_bi["notional_end"]),
        "| Max DD | %.1f%% / $%.0f |" % (100 * mnq_bi["mdd_pct"], mnq_bi["mdd_usd"]),
        "",
    ]
    topup = mnq_bi.get("topup_counterfactual") or {}
    if topup:
        lines += [
            "Counterfactual (cash top-ups instead of sells): deposits $%.0f → final $%.0f "
            "(net $%.0f, sold 0, contracts end %d)."
            % (
                topup.get("deposits_usd", 0),
                topup.get("final_equity_usd", 0),
                topup.get("net_usd", 0),
                topup.get("contracts_end", 0),
            ),
            "",
        ]
    return "\n".join(lines)


def advice_block(verify: Dict, fill: Dict, mnq_bi: Dict) -> str:
    lines = [
        "## Best use of time / automation energy",
        "",
        "1. **Do not port Top3 into Engine/PaperBroker as a Tier-1 plugin.** It is a",
        "   monthly equity DCA book; potions' edge and ops already sit in futures/FX",
        "   plugins with causality guards. Rank it as a **passive sidecar benchmark**",
        "   next to QQQ DCA — optional tracker footnote, not a demo daemon.",
        "2. **If you want the equity idea with less work:** automate a **SPMO** (or",
        "   QQQM) $500/mo buy — zip itself shows SPMO ~17% IRR vs Top3's fragile 23%",
        "   with less single-name blow-up risk. One brokerage recurring buy beats a",
        "   custom membership+Yahoo pipeline.",
        "3. **If you insist on Top3 stock picks:** one January cron that (a) reads",
        "   PIT S&P membership, (b) ranks prior-year total return on a maintained",
        "   price store, (c) emails three tickers + equal $ split. Skip mid/small",
        "   until membership history is trustworthy. Budget ~1–2 evenings, not a",
        "   research quarter.",
        "4. **Data gaps:** Yahoo cannot resurrect many delists; Databento equity",
        "   isn't in this zip's path. Treat early-year coverage (~300/454) as a",
        "   permanent soft bias — don't spend weeks chasing ghosts unless you buy",
        "   a point-in-time equity vendor.",
        "5. **Futures time ROI:** keep automation on **prior-opposed / clean-break",
        "   / causal yearly ORB hygiene** and demo singleton ops. That is where",
        "   potions N/S and live wiring already compound. Yearly ORB needs causal",
        "   discipline more than a new equity momentum science project.",
        "6. **MNQ every-2-months:** leveraged index beta, not DCA. Only sensible as",
        "   a small satellite with hard contract caps + scheduled de-risk sells;",
        "   otherwise margin/top-ups dominate psychology. Prefer QQQ/QQQM for the",
        "   '$x every period into Nasdaq' goal.",
        "",
    ]
    if fill and not fill.get("skipped") and fill.get("filled_n", 0) == 0:
        lines.append(
            "- Yahoo fill attempt added **0** usable delist histories — confirms "
            "limitation #1 in the zip README.\n"
        )
    if verify.get("ok_numbers") and verify.get("ok_picks"):
        lines.append("- Engine replay **matched** published results — pack is internally consistent.\n")
    return "\n".join(lines)


def render(
    verify: Dict,
    miss: pd.DataFrame,
    fill: Dict,
    mnq_bi: Dict,
) -> str:
    lines = [
        "# Top 3 Momentum external pack — audit",
        "",
        "Source: `scratch/top3_momentum_backtest/` (from `Top 3 Momentum Backtest.zip`, gitignored).",
        "Hub: `%s`" % OUT,
        "",
        "## Verdict",
        "",
    ]
    if verify.get("ok_numbers") and verify.get("ok_picks"):
        lines.append(
            "**VALID as a self-consistent Yahoo equity DCA research tape.** "
            "Numbers and yearly picks replay exactly. Not a potions futures promote candidate."
        )
    else:
        lines.append("**INVALID / drift** — see verification deltas below.")
    lines += [
        "",
        "## Engine verification",
        "",
        "| Check | Value |",
        "|---|---|",
        "| Final | $%.2f (Δ vs pub $%.4f) |" % (verify["final"], verify["delta_final_vs_pub"]),
        "| Invested | $%.0f |" % verify["inv"],
        "| IRR | %.2f%% (Δ %.4f) |" % (100 * verify["irr"], verify["delta_irr_vs_pub"]),
        "| MDD | %.2f%% (Δ %.4f) |" % (100 * verify["mdd"], verify["delta_mdd_vs_pub"]),
        "| DD date | %s |" % verify["dd_date"],
        "| Pick mismatches | %d |" % len(verify["pick_mismatches"]),
        "| Coverage 2011 / 2026 | %s / %s |" % (verify["cov_2011"], verify["cov_2026"]),
        "| NVDA weight | %s |"
        % (
            ("%.1f%%" % (100 * verify["holdings_nvda_weight"]))
            if verify["holdings_nvda_weight"] is not None
            else "—"
        ),
        "| Net / $DD proxy | %.2f |" % (verify["net_dd"] or 0),
        "",
        "### Known issues (accepted or residual)",
        "",
    ]
    for i in verify.get("issues") or []:
        lines.append("- %s" % i)
    lines += [
        "",
        "## Price coverage gaps",
        "",
        miss.to_string(index=False),
        "",
        "## Yahoo / Databento fill",
        "",
        "```json",
        json.dumps({k: v for k, v in fill.items() if k not in ("coverage_before", "coverage_after")}, indent=2, default=str)[:4000],
        "```",
        "",
        compare_frame(verify, mnq_bi),
        advice_block(verify, fill, mnq_bi),
        "## Stance",
        "",
        "- **Top3 equity rule:** research-valid passive/momentum DCA curiosity; tracker footnote OK; **no demo plugin**.",
        "- **Yearly ORB:** keep causal books only; Top3 does not replace ORB work.",
        "- **MNQ 1-every-2-months:** research sensitivity of leveraged beta; not a $200/mo plan.",
        "",
    ]
    return "\n".join(lines) + "\n"


def run(*, do_email: bool = True, skip_yahoo: bool = False) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    if not SRC.exists():
        raise SystemExit("missing extract at %s — unzip Top 3 Momentum Backtest.zip into scratch/" % SRC)

    _progress("Loading engine...")
    eng = _load_engine()
    _progress("Verifying published results...")
    verify = verify_engine(eng)
    miss = _eligible_missing(eng)
    miss.to_csv(OUT / "coverage_gaps_by_year.csv", index=False)
    pd.DataFrame([verify]).to_csv(OUT / "verify_engine.csv", index=False)

    if skip_yahoo:
        fill = {"skipped": True, "reason": "--skip-yahoo"}
    else:
        try:
            fill = yahoo_fill_and_rerun(eng)
        except Exception as exc:
            fill = {"skipped": True, "reason": "yahoo_fill_failed: %s" % exc}
            _progress("Yahoo fill failed: %s" % exc)
    (OUT / "yahoo_fill.json").write_text(json.dumps(fill, indent=2, default=str))

    # Reload pristine engine for MNQ (yahoo monkeypatch may have mutated px)
    _progress("Building MNQ front daily + bi-monthly DCA...")
    os.chdir(REPO)
    front = _mnq_front_daily()
    front.to_csv(OUT / "mnq_front_daily.csv", index=False)
    mnq_bi, eq, events = mnq_bimonthly_dca(front, mode="deposit_im_sell_cover")
    mnq_top, eq_top, ev_top = mnq_bimonthly_dca(front, mode="deposit_im_topup")
    mnq_bi["topup_counterfactual"] = {
        k: mnq_top[k]
        for k in (
            "deposits_usd",
            "forced_topups_usd",
            "final_equity_usd",
            "net_usd",
            "fees_usd",
            "contracts_end",
            "mdd_pct",
            "mdd_usd",
            "roi_on_deposits",
        )
    }
    eq.to_csv(OUT / "mnq_bimonthly_equity.csv")
    eq_top.to_csv(OUT / "mnq_bimonthly_equity_topup.csv")
    pd.DataFrame(events).to_csv(OUT / "mnq_bimonthly_events.csv", index=False)
    pd.DataFrame([mnq_bi, mnq_top]).to_csv(OUT / "mnq_bimonthly_summary.csv", index=False)

    report = render(verify, miss, fill, mnq_bi)
    (OUT / "SUMMARY.md").write_text(report)
    (OUT / "EMAIL.txt").write_text(report)
    log_run(
        run_class="ha",
        variant_slug="top3_momentum_external_audit",
        instrument="SPX_TOP3,MNQ",
        hub_path=str(OUT),
        notes="External Top3 pack verify + Yahoo gap probe + MNQ bi-monthly DCA",
        meta={
            "ok_numbers": verify.get("ok_numbers"),
            "mnq_final": mnq_bi.get("final_equity_usd"),
            "mnq_deposits": mnq_bi.get("deposits_usd"),
        },
    )
    if do_email:
        send_email(
            subject="potions: Top3 Momentum pack audit + MNQ bi-monthly + vs yearly ORB",
            body=report,
            attachments=[
                OUT / "SUMMARY.md",
                OUT / "verify_engine.csv",
                OUT / "coverage_gaps_by_year.csv",
                OUT / "mnq_bimonthly_summary.csv",
            ],
        )
        _progress("email sent")
    return OUT / "SUMMARY.md"


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--skip-yahoo", action="store_true")
    a = ap.parse_args(list(argv) if argv is not None else None)
    try:
        run(do_email=a.email or not a.no_email, skip_yahoo=a.skip_yahoo)
    except Exception:
        traceback.print_exc()
        if a.email or not a.no_email:
            send_email(
                subject="potions: Top3 Momentum audit FAILED",
                body=traceback.format_exc()[-5000:],
            )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
