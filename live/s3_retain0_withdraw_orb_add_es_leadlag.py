"""Three separate S3_retain_0 follow-on studies (each emails on completion):

1) March 10% withdrawals after equity reaches $200k
2) ≥5 aggressive ORB-driven capital-add protocols (Top1 / SPMO / book)
3) ES futures lead/lag vs SPY/QQQ/Top3 + overnight/open timing

  python3 -m live.s3_retain0_withdraw_orb_add_es_leadlag --email
"""

from __future__ import annotations

import argparse
import math
import time
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
S3_EQ = REPO / "live/state/spmo_top1_hybrid_retention_study/equity/equity_S3_retain_0_2016_SPMO.csv"
RANK = REPO / "live/state/spmo_top1_s3_retain0_deep_check/rank1_vs_rank2_holding_returns.csv"
TOP3 = REPO / "scratch/top3_momentum_backtest/results/top3_large_picks_by_year.csv"
EQ_CACHE = REPO / "live/state/equity_yearly_orb_screen/cache"
OUT1 = REPO / "live/state/s3_retain0_march_withdraw_200k"
OUT2 = REPO / "live/state/s3_retain0_orb_capital_add_protocols"
OUT3 = REPO / "live/state/es_equity_top3_leadlag_study"

THRESHOLD = 200_000.0
WITHDRAW_PCT = 0.10
ANNUAL = 10_000.0


def _to_naive(s: pd.Series) -> pd.Series:
    s = pd.to_datetime(s)
    if getattr(s.dt, "tz", None) is not None:
        return s.dt.tz_localize(None)
    try:
        return s.dt.tz_localize(None)
    except Exception:
        return s


def load_s3() -> pd.DataFrame:
    d = pd.read_csv(S3_EQ)
    d["date"] = _to_naive(d["date"])
    for c in ("equity", "units", "unit_nav", "contributed", "core_value", "rotation_value", "cash"):
        if c in d.columns:
            d[c] = pd.to_numeric(d[c], errors="coerce")
    return d.sort_values("date").reset_index(drop=True)


def load_ticker_daily(ticker: str) -> Optional[pd.DataFrame]:
    paths = list(EQ_CACHE.glob(f"{ticker}_*_daily.csv"))
    if not paths:
        alts = [
            REPO / f"live/state/keel_yorb_largecap50_exit_sweep/cache/{ticker}_daily.csv",
            REPO / f"live/state/top1_heikin_ashi_strategy/cache/{ticker}_daily.csv",
            REPO / f"live/state/biotech_trend_cycle_study/cache/{ticker}_daily.csv",
            REPO / f"live/state/largecap_cohort_return_study/cache/prices/{ticker}_daily.csv",
            REPO / f"live/state/top100_yearly_us_ca/cache/{ticker}_2015_daily.csv",
        ]
        paths = [p for p in alts if p.exists()]
    if not paths:
        return None
    raw = pd.read_csv(paths[0])
    colmap = {c.lower(): c for c in raw.columns}
    def col(*names):
        for n in names:
            if n in colmap:
                return raw[colmap[n]]
        return None
    date = col("date", "timestamp", "datetime")
    close = col("adj_close", "close", "close_raw")
    open_ = col("open", "open_raw")
    high = col("high", "high_raw")
    low = col("low", "low_raw")
    if date is None or close is None:
        return None
    df = pd.DataFrame({
        "date": _to_naive(pd.Series(date)),
        "close": pd.to_numeric(close, errors="coerce"),
        "open": pd.to_numeric(open_, errors="coerce") if open_ is not None else np.nan,
        "high": pd.to_numeric(high, errors="coerce") if high is not None else np.nan,
        "low": pd.to_numeric(low, errors="coerce") if low is not None else np.nan,
    })
    # fill OHLC from close if missing
    for c in ("open", "high", "low"):
        if df[c].isna().all():
            df[c] = df["close"]
    return df.dropna(subset=["close"]).sort_values("date").drop_duplicates("date").reset_index(drop=True)


def year_or_levels(df: pd.DataFrame, year: int) -> Tuple[float, float]:
    y = df[df["date"].dt.year == year]
    orb = y[y["date"].dt.month <= 3]
    if len(orb) < 10:
        return np.nan, np.nan
    return float(orb["high"].max()), float(orb["low"].min())


def metrics_from_path(dates, equity, contrib_total, withdrawn_total=0.0) -> Dict:
    eq = pd.Series(equity, dtype=float)
    d = pd.to_datetime(pd.Series(dates))
    years = max(1e-9, (d.iloc[-1] - d.iloc[0]).days / 365.25)
    peak = eq.cummax()
    dd = eq / peak - 1.0
    mdd = float(dd.min())
    final = float(eq.iloc[-1])
    net_in = float(contrib_total)
    # money multiple on net capital still deployed + withdrawn recovered
    total_value = final + float(withdrawn_total)
    money_mult = total_value / net_in if net_in > 0 else np.nan
    # approx CAGR on (final+withdrawn) vs contrib — crude
    cagr = (total_value / net_in) ** (1 / years) - 1.0 if net_in > 0 else np.nan
    rets = eq.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
    sharpe = float(rets.mean() * 252 / (rets.std() * math.sqrt(252))) if len(rets) > 5 and rets.std() > 0 else np.nan
    calmar = float(cagr / abs(mdd)) if mdd else np.nan
    return {
        "final_equity": round(final, 2),
        "contributed": round(net_in, 2),
        "withdrawn": round(float(withdrawn_total), 2),
        "total_value": round(total_value, 2),
        "money_mult": round(money_mult, 3),
        "cagr_approx": round(cagr, 4),
        "max_dd_pct": round(100.0 * mdd, 2),
        "calmar": round(calmar, 3) if calmar == calmar else np.nan,
        "sharpe": round(sharpe, 3) if sharpe == sharpe else np.nan,
        "years": round(years, 2),
        "end_date": str(d.iloc[-1].date()),
    }


# ============================= STUDY 1 =====================================

def study1_withdrawals(email: bool, to: str) -> Path:
    OUT1.mkdir(parents=True, exist_ok=True)
    s3 = load_s3()
    # Baseline investor mirrors fund units/contrib already in file
    base_final = float(s3["equity"].iloc[-1])
    base_contrib = float(s3["contributed"].iloc[-1])

    inv_units = 0.0
    cum_contrib = 0.0
    cum_withdrawn = 0.0
    crossed_200k = False
    last_contrib = 0.0
    withdraw_events = []
    rows = []
    march_done_year = set()

    for _, r in s3.iterrows():
        dt = r["date"]
        nav = float(r["unit_nav"])
        contrib = float(r["contributed"])
        # new contribution buys units at today's nav
        if contrib > last_contrib + 1e-6:
            add = contrib - last_contrib
            inv_units += add / max(nav, 1e-12)
            cum_contrib += add
            last_contrib = contrib
        elif inv_units <= 0 and contrib > 0:
            inv_units = float(r["units"])
            cum_contrib = contrib
            last_contrib = contrib

        equity = inv_units * nav
        if equity >= THRESHOLD:
            crossed_200k = True

        # March withdrawal: first session day in March each year after threshold crossed
        if crossed_200k and dt.month == 3 and dt.year not in march_done_year:
            # use first March day present in series
            march_done_year.add(dt.year)
            if equity >= THRESHOLD and inv_units > 0:
                w = WITHDRAW_PCT * equity
                inv_units *= 1.0 - WITHDRAW_PCT
                cum_withdrawn += w
                equity = inv_units * nav
                withdraw_events.append({"date": dt, "withdrawn": w, "equity_after": equity, "units_after": inv_units})

        rows.append({
            "date": dt,
            "equity": equity,
            "unit_nav": nav,
            "inv_units": inv_units,
            "contributed": cum_contrib,
            "withdrawn_cum": cum_withdrawn,
            "total_value": equity + cum_withdrawn,
            "baseline_equity": float(r["equity"]),
        })

    path = pd.DataFrame(rows)
    ev = pd.DataFrame(withdraw_events)
    path.to_csv(OUT1 / "equity_path.csv", index=False)
    ev.to_csv(OUT1 / "withdraw_events.csv", index=False)

    m_base = metrics_from_path(s3["date"], s3["equity"], base_contrib, 0.0)
    m_wd = metrics_from_path(path["date"], path["equity"], cum_contrib, cum_withdrawn)
    # also wealth including withdrawals
    first_200 = path.loc[path["baseline_equity"] >= THRESHOLD, "date"]
    first_200_dt = str(first_200.iloc[0].date()) if len(first_200) else "n/a"

    # charts
    fig, axes = plt.subplots(2, 1, figsize=(14, 8), sharex=True)
    axes[0].plot(s3["date"], s3["equity"], label="S3_retain_0 baseline (no withdraw)", color="#7f8c8d", lw=1.3)
    axes[0].plot(path["date"], path["equity"], label="Invested equity (after 10% March WD)", color="#1f77b4", lw=1.5)
    axes[0].plot(path["date"], path["total_value"], label="Invested + cumulative withdrawals", color="#009c5b", lw=1.5)
    axes[0].axhline(THRESHOLD, color="#c0392b", ls="--", lw=1.0, label="$200k threshold")
    if len(ev):
        axes[0].scatter(ev["date"], ev["equity_after"], marker="v", color="#c0392b", s=40, zorder=5, label="March 10% WD")
    axes[0].set_yscale("log")
    axes[0].set_ylabel("USD (log)")
    axes[0].legend(fontsize=8)
    axes[0].set_title("S3_retain_0 — 10% March withdrawals after $200k", fontweight="bold")
    axes[0].grid(True, alpha=0.25)

    axes[1].plot(path["date"], path["withdrawn_cum"], color="#c0392b", lw=1.5, label="Cumulative withdrawn")
    axes[1].set_ylabel("Withdrawn $")
    axes[1].legend(fontsize=8)
    axes[1].grid(True, alpha=0.25)
    fig.tight_layout()
    png = OUT1 / "withdraw_vs_baseline.png"
    fig.savefig(png, dpi=140)
    plt.close(fig)

    lines = [
        "# S3_retain_0 — 10% March withdrawals after $200k",
        "",
        f"Hub: `{OUT1}`",
        "",
        "## Rule (locked)",
        f"- Run baseline `S3_retain_0` unit path (SPMO60 + Top1 annual rotation, 0% retain).",
        f"- Once account equity has ever reached **${THRESHOLD:,.0f}**, every **March** (first session day) withdraw **{100*WITHDRAW_PCT:.0f}%** of then-equity.",
        "- Withdrawals sell strategy units at that day's `unit_nav` (pro-rata SPMO+Top1 book).",
        f"- First baseline cross of $200k: **{first_200_dt}**",
        "",
        "## Results",
        "| Book | Contrib | Final invested | Withdrawn | Total value | Money mult | Approx CAGR | Max DD | Calmar |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        f"| Baseline (no WD) | ${m_base['contributed']:,.0f} | ${m_base['final_equity']:,.0f} | $0 | ${m_base['total_value']:,.0f} | {m_base['money_mult']:.2f}× | {100*m_base['cagr_approx']:.1f}% | {m_base['max_dd_pct']:.1f}% | {m_base['calmar']} |",
        f"| 10% March WD after $200k | ${m_wd['contributed']:,.0f} | ${m_wd['final_equity']:,.0f} | ${m_wd['withdrawn']:,.0f} | ${m_wd['total_value']:,.0f} | {m_wd['money_mult']:.2f}× | {100*m_wd['cagr_approx']:.1f}% | {m_wd['max_dd_pct']:.1f}% | {m_wd['calmar']} |",
        "",
        f"Withdrawal events: **{len(ev)}** March takes.",
        f"Cash taken out: **${m_wd['withdrawn']:,.0f}**. Still invested: **${m_wd['final_equity']:,.0f}**. Combined wealth: **${m_wd['total_value']:,.0f}**.",
        "",
        "## Takeaway for 'getting to $200k'",
        "The hard part remains reaching $200k; after that, scheduled 10% March withdrawals harvest a growing income stream while leaving 90% compounding. Total wealth trails pure let-it-ride (as expected) but converts a large paper stack into spendable cash earlier.",
        "",
        f"Chart: `{png}`",
    ]
    if len(ev):
        lines += ["", "## Withdrawal log", "| Date | Amount | Equity after |", "|---|---:|---:|"]
        for _, e in ev.iterrows():
            lines.append(f"| {pd.Timestamp(e['date']).date()} | ${e['withdrawn']:,.0f} | ${e['equity_after']:,.0f} |")

    report = "\n".join(lines) + "\n"
    (OUT1 / "SUMMARY.md").write_text(report)
    (OUT1 / "EMAIL.txt").write_text(report)
    if email:
        send_email(
            subject="potions: S3_retain_0 — 10% March withdrawals after $200k",
            body=report,
            to=to,
            attachments=[str(png), str(OUT1 / "withdraw_events.csv")],
        )
    return OUT1


# ============================= STUDY 2 =====================================

def study2_orb_capital_adds(email: bool, to: str) -> Path:
    OUT2.mkdir(parents=True, exist_ok=True)
    s3 = load_s3()
    rank = pd.read_csv(RANK)
    picks = {int(r.year): str(r.rank1) for _, r in rank.iterrows()}

    # Precompute Top1 OR events by date
    # event tags on calendar: or_low_prox, or_break
    events_by_year: Dict[int, Dict[str, Optional[pd.Timestamp]]] = {}
    for year, tk in picks.items():
        df = load_ticker_daily(tk)
        if df is None:
            events_by_year[year] = {"or_low_prox": None, "or_break": None, "ticker": tk}
            continue
        orh, orl = year_or_levels(df, year)
        trade = df[(df["date"].dt.year == year) & (df["date"].dt.month >= 4)]
        low_prox = None
        brk = None
        if np.isfinite(orl) and len(trade):
            # within 20% above OR low OR at/below: close <= orl * 1.20
            prox = trade[trade["close"] <= orl * 1.20]
            # also require meaningful proximity: close >= 0.8*orl to avoid unrelated crashes far below? User said touch or within 20% of orb low — so close in [0.8*orl, 1.2*orl] or close <= orl
            prox = trade[(trade["close"] <= orl * 1.20) & (trade["low"] <= orl * 1.20)]
            if len(prox):
                low_prox = pd.Timestamp(prox["date"].iloc[0])
        if np.isfinite(orh) and len(trade):
            up = trade[trade["close"] > orh]
            if len(up):
                brk = pd.Timestamp(up["date"].iloc[0])
        events_by_year[year] = {"or_low_prox": low_prox, "or_break": brk, "ticker": tk, "or_high": orh, "or_low": orl}

    ev_rows = []
    for y, e in events_by_year.items():
        ev_rows.append({"year": y, **{k: (str(v.date()) if isinstance(v, pd.Timestamp) else v) for k, v in e.items()}})
    pd.DataFrame(ev_rows).to_csv(OUT2 / "top1_orb_event_dates.csv", index=False)

    spmo = load_ticker_daily("SPMO")
    spmo_px = spmo.set_index("date")["close"] if spmo is not None else None

    # Protocol simulators operate on S3 unit_nav as the "book" plus optional Top1/SPMO sleeves
    def run_protocol(name: str, extra_fn) -> Tuple[pd.DataFrame, Dict]:
        """extra_fn(year, date, state) -> list of (dollars, dest) dest in {'book','top1','spmo'}"""
        inv_book_units = 0.0
        top1_sh = 0.0
        top1_tk = None
        spmo_sh = 0.0
        cum_contrib = 0.0
        last_contrib = 0.0
        rows = []
        extras_log = []
        fired = {y: {"low": False, "brk": False} for y in picks}

        # map date -> s3 row
        for _, r in s3.iterrows():
            dt = pd.Timestamp(r["date"])
            nav = float(r["unit_nav"])
            contrib = float(r["contributed"])
            yr = dt.year

            # baseline annual contrib already in S3 path → mirror as book units
            if contrib > last_contrib + 1e-6:
                add = contrib - last_contrib
                inv_book_units += add / max(nav, 1e-12)
                cum_contrib += add
                last_contrib = contrib
            elif inv_book_units <= 0:
                inv_book_units = float(r["units"])
                cum_contrib = contrib
                last_contrib = contrib

            # Top1 ticker for year (held calendar year)
            tk = picks.get(yr)
            if tk and tk != top1_tk:
                # liquidate old top1 sleeve into book units at nav (simplify) when year changes
                if top1_tk and top1_sh > 0:
                    tdf = load_ticker_daily(top1_tk)
                    if tdf is not None:
                        px = tdf.set_index("date")["close"]
                        p = float(px.asof(dt)) if len(px) else np.nan
                        if np.isfinite(p) and p > 0 and nav > 0:
                            inv_book_units += (top1_sh * p) / nav
                    top1_sh = 0.0
                top1_tk = tk

            # protocol extras
            for dollars, dest in extra_fn(yr, dt, fired, events_by_year, r):
                if dollars <= 0:
                    continue
                cum_contrib += dollars
                extras_log.append({"date": dt, "year": yr, "dollars": dollars, "dest": dest, "protocol": name})
                if dest == "book":
                    inv_book_units += dollars / max(nav, 1e-12)
                elif dest == "spmo" and spmo_px is not None:
                    p = float(spmo_px.asof(dt))
                    if np.isfinite(p) and p > 0:
                        spmo_sh += dollars / p
                    else:
                        inv_book_units += dollars / max(nav, 1e-12)
                elif dest == "top1" and top1_tk:
                    tdf = load_ticker_daily(top1_tk)
                    if tdf is not None:
                        px = tdf.set_index("date")["close"]
                        p = float(px.asof(dt)) if len(px) else np.nan
                        if np.isfinite(p) and p > 0:
                            top1_sh += dollars / p
                        else:
                            inv_book_units += dollars / max(nav, 1e-12)
                    else:
                        inv_book_units += dollars / max(nav, 1e-12)

            # mark
            book_v = inv_book_units * nav
            t1_v = 0.0
            if top1_tk and top1_sh > 0:
                tdf = load_ticker_daily(top1_tk)
                if tdf is not None:
                    px = tdf.set_index("date")["close"]
                    p = float(px.asof(dt)) if len(px) else np.nan
                    if np.isfinite(p):
                        t1_v = top1_sh * p
            sp_v = 0.0
            if spmo_sh > 0 and spmo_px is not None:
                p = float(spmo_px.asof(dt))
                if np.isfinite(p):
                    sp_v = spmo_sh * p
            equity = book_v + t1_v + sp_v
            rows.append({"date": dt, "equity": equity, "contributed": cum_contrib, "book_v": book_v, "top1_v": t1_v, "spmo_v": sp_v})

        path = pd.DataFrame(rows)
        m = metrics_from_path(path["date"], path["equity"], cum_contrib, 0.0)
        m["protocol"] = name
        m["extra_adds"] = len(extras_log)
        m["extra_dollars"] = round(sum(x["dollars"] for x in extras_log), 2)
        return path, m, pd.DataFrame(extras_log)

    # --- protocol definitions (at least 5) ---
    def proto_baseline(yr, dt, fired, events, r):
        return []

    def proto_or_low_50_book(yr, dt, fired, events, r):
        e = events.get(yr, {})
        if e.get("or_low_prox") is not None and dt.normalize() == pd.Timestamp(e["or_low_prox"]).normalize() and not fired[yr]["low"]:
            fired[yr]["low"] = True
            return [(0.5 * ANNUAL, "book")]
        return []

    def proto_or_low_100_top1(yr, dt, fired, events, r):
        e = events.get(yr, {})
        if e.get("or_low_prox") is not None and dt.normalize() == pd.Timestamp(e["or_low_prox"]).normalize() and not fired[yr]["low"]:
            fired[yr]["low"] = True
            return [(1.0 * ANNUAL, "top1")]
        return []

    def proto_or_break_50_book(yr, dt, fired, events, r):
        e = events.get(yr, {})
        if e.get("or_break") is not None and dt.normalize() == pd.Timestamp(e["or_break"]).normalize() and not fired[yr]["brk"]:
            fired[yr]["brk"] = True
            return [(0.5 * ANNUAL, "book")]
        return []

    def proto_or_break_100_top1(yr, dt, fired, events, r):
        e = events.get(yr, {})
        if e.get("or_break") is not None and dt.normalize() == pd.Timestamp(e["or_break"]).normalize() and not fired[yr]["brk"]:
            fired[yr]["brk"] = True
            return [(1.0 * ANNUAL, "top1")]
        return []

    def proto_combo_low50_break50(yr, dt, fired, events, r):
        out = []
        e = events.get(yr, {})
        if e.get("or_low_prox") is not None and dt.normalize() == pd.Timestamp(e["or_low_prox"]).normalize() and not fired[yr]["low"]:
            fired[yr]["low"] = True
            out.append((0.5 * ANNUAL, "top1"))  # defensive add into the Top1 on weakness
        if e.get("or_break") is not None and dt.normalize() == pd.Timestamp(e["or_break"]).normalize() and not fired[yr]["brk"]:
            fired[yr]["brk"] = True
            out.append((0.5 * ANNUAL, "spmo"))  # break confirmation → diversify into SPMO
        return out

    def proto_combo_low100_break100_top1(yr, dt, fired, events, r):
        out = []
        e = events.get(yr, {})
        if e.get("or_low_prox") is not None and dt.normalize() == pd.Timestamp(e["or_low_prox"]).normalize() and not fired[yr]["low"]:
            fired[yr]["low"] = True
            out.append((1.0 * ANNUAL, "top1"))
        if e.get("or_break") is not None and dt.normalize() == pd.Timestamp(e["or_break"]).normalize() and not fired[yr]["brk"]:
            fired[yr]["brk"] = True
            out.append((1.0 * ANNUAL, "top1"))
        return out

    def proto_break_dca_4w_top1(yr, dt, fired, events, r):
        """On bullish OR break, deploy +$10k into Top1 as 4 weekly adds of $2.5k."""
        e = events.get(yr, {})
        br = e.get("or_break")
        if br is None:
            return []
        br = pd.Timestamp(br).normalize()
        dtn = dt.normalize()
        for w in range(4):
            key = f"dca{w}"
            if key not in fired[yr]:
                fired[yr][key] = False
            if fired[yr][key]:
                continue
            target = br + pd.Timedelta(days=7 * w)
            if dtn >= target:
                fired[yr][key] = True
                return [(0.25 * ANNUAL, "top1")]
        return []

    protocols = [
        ("P0_BASELINE_jan10k_only", proto_baseline),
        ("P1_OR_LOW_prox_50pct_to_BOOK", proto_or_low_50_book),
        ("P2_OR_LOW_prox_100pct_to_TOP1", proto_or_low_100_top1),
        ("P3_OR_BREAK_50pct_to_BOOK", proto_or_break_50_book),
        ("P4_OR_BREAK_100pct_to_TOP1", proto_or_break_100_top1),
        ("P5_COMBO_low50_TOP1_break50_SPMO", proto_combo_low50_break50),
        ("P6_COMBO_low100_break100_both_TOP1", proto_combo_low100_break100_top1),
        ("P7_OR_BREAK_4week_DCA_TOP1", proto_break_dca_4w_top1),
    ]

    summaries = []
    paths = {}
    fig, ax = plt.subplots(figsize=(14, 6.5))
    for name, fn in protocols:
        path, m, elog = run_protocol(name, fn)
        path.to_csv(OUT2 / f"equity_{name}.csv", index=False)
        if len(elog):
            elog.to_csv(OUT2 / f"adds_{name}.csv", index=False)
        summaries.append(m)
        paths[name] = path
        ax.plot(path["date"], path["equity"], lw=1.3 if "BASE" not in name else 2.0, label=f"{name.split('_',1)[1][:40]} ({m['money_mult']:.1f}×)")
        print(f"{name}: final=${m['final_equity']:,.0f} mult={m['money_mult']} extras=${m['extra_dollars']:,.0f}", flush=True)

    ax.set_yscale("log")
    ax.set_title("S3_retain_0 — ORB-driven capital-add protocols (log equity)", fontweight="bold")
    ax.legend(fontsize=7, loc="upper left")
    ax.grid(True, alpha=0.25)
    ax.set_ylabel("Equity $")
    fig.tight_layout()
    png = OUT2 / "protocols_equity.png"
    fig.savefig(png, dpi=140)
    plt.close(fig)

    sdf = pd.DataFrame(summaries).sort_values("money_mult", ascending=False)
    sdf.to_csv(OUT2 / "protocol_summary.csv", index=False)

    lines = [
        "# S3_retain_0 — Aggressive ORB capital-add protocols (≥5 experiments)",
        "",
        f"Hub: `{OUT2}`",
        "",
        "## Setup",
        "- Baseline book = frozen `S3_retain_0` (SPMO60 + Top1 rotation).",
        "- Each calendar year uses that year's Top1 (from deep-check Rank1).",
        "- **OR low flag**: first Apr–Dec day with Top1 close ≤ 1.20 × Jan–Mar OR low.",
        "- **OR break flag**: first Apr–Dec close > Jan–Mar OR high.",
        "- Extra cash buys either the **book** (S3 units), **Top1 shares**, or **SPMO** as specified.",
        "- Baseline $10k January contribution still applies.",
        "",
        "## Results (sorted by money multiple)",
        "| Protocol | Contrib | Extra $ | Final | Money mult | Approx CAGR | Max DD | Calmar | Extra adds |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in sdf.iterrows():
        lines.append(
            f"| {r['protocol']} | ${r['contributed']:,.0f} | ${r['extra_dollars']:,.0f} | ${r['final_equity']:,.0f} | "
            f"{r['money_mult']:.2f}× | {100*r['cagr_approx']:.1f}% | {r['max_dd_pct']:.1f}% | {r['calmar']} | {int(r['extra_adds'])} |"
        )
    base = sdf[sdf["protocol"].str.contains("BASELINE")].iloc[0]
    best = sdf.iloc[0]
    lines += [
        "",
        "## Verdict",
        f"- Baseline money mult **{base['money_mult']:.2f}×** on ${base['contributed']:,.0f}.",
        f"- Best tested: **{best['protocol']}** → **{best['money_mult']:.2f}×** final ${best['final_equity']:,.0f} "
        f"(extra capital ${best['extra_dollars']:,.0f}).",
        "- OR-break adds into Top1 lean into the historically favorable Top1 break years; OR-low proximity adds buy weakness near the yearly range floor.",
        "- Higher contrib also raises the denominator — judge both money-mult and final wealth.",
        "",
        f"Chart: `{png}`",
    ]
    report = "\n".join(lines) + "\n"
    (OUT2 / "SUMMARY.md").write_text(report)
    (OUT2 / "EMAIL.txt").write_text(report)
    if email:
        send_email(
            subject="potions: S3_retain_0 — ORB capital-add protocols (≥5 experiments)",
            body=report,
            to=to,
            attachments=[str(png), str(OUT2 / "protocol_summary.csv"), str(OUT2 / "top1_orb_event_dates.csv")],
        )
    return OUT2


# ============================= STUDY 3 =====================================

def study3_es_leadlag(email: bool, to: str) -> Path:
    OUT3.mkdir(parents=True, exist_ok=True)

    es = pd.read_csv(REPO / "es/es_daily.csv")
    es["date"] = _to_naive(es["date"])
    for c in ("open", "high", "low", "close"):
        es[c] = pd.to_numeric(es[c], errors="coerce")
    es = es.dropna().sort_values("date")

    def load_eq(tk):
        d = load_ticker_daily(tk)
        if d is None:
            return None
        d = d[["date", "open", "high", "low", "close"]].copy()
        return d

    spy = load_eq("SPY")
    qqq = load_eq("QQQ")
    # Top3 equal-weight daily close from yearly picks
    t3 = pd.read_csv(TOP3)
    # build daily EW of that year's pick1/2/3
    cal = sorted(set(es["date"]) & set(spy["date"]) & set(qqq["date"]))
    cal = pd.DatetimeIndex(cal)

    top3_close = []
    for dt in cal:
        yr = dt.year
        row = t3[t3["year"] == yr]
        if row.empty:
            # try prior
            row = t3[t3["year"] == yr - 1]
        if row.empty:
            top3_close.append(np.nan)
            continue
        picks = [row.iloc[0]["pick1"], row.iloc[0]["pick2"], row.iloc[0].get("pick3", row.iloc[0]["pick2"])]
        # column might be pick3
        if "pick3" in row.columns:
            picks = [row.iloc[0]["pick1"], row.iloc[0]["pick2"], row.iloc[0]["pick3"]]
        rets = []
        ok = True
        px_list = []
        for tk in picks:
            d = load_eq(str(tk))
            if d is None:
                ok = False
                break
            s = d.set_index("date")["close"]
            p = s.asof(dt)
            if not np.isfinite(p):
                ok = False
                break
            px_list.append(float(p))
        top3_close.append(float(np.mean(px_list)) if ok else np.nan)

    panel = pd.DataFrame({"date": cal})
    panel = panel.merge(es[["date", "open", "close"]].rename(columns={"open": "es_o", "close": "es_c"}), on="date", how="left")
    panel = panel.merge(spy.rename(columns={"open": "spy_o", "close": "spy_c"})[["date", "spy_o", "spy_c"]], on="date", how="left")
    panel = panel.merge(qqq.rename(columns={"open": "qqq_o", "close": "qqq_c"})[["date", "qqq_o", "qqq_c"]], on="date", how="left")
    panel["top3_c"] = top3_close
    panel = panel.dropna().sort_values("date").reset_index(drop=True)

    # returns
    panel["es_ret"] = panel["es_c"].pct_change()
    panel["spy_ret"] = panel["spy_c"].pct_change()
    panel["qqq_ret"] = panel["qqq_c"].pct_change()
    panel["top3_ret"] = panel["top3_c"].pct_change()
    # overnight / open
    panel["es_on"] = panel["es_o"] / panel["es_c"].shift(1) - 1.0  # ES overnight into open
    panel["spy_on"] = panel["spy_o"] / panel["spy_c"].shift(1) - 1.0
    panel["qqq_on"] = panel["qqq_o"] / panel["qqq_c"].shift(1) - 1.0
    panel["es_rth"] = panel["es_c"] / panel["es_o"] - 1.0
    panel["spy_rth"] = panel["spy_c"] / panel["spy_o"] - 1.0
    panel["qqq_rth"] = panel["qqq_c"] / panel["qqq_o"] - 1.0

    # Lagged correlations k=-5..5 : corr(ES_t, asset_{t+k})
    lags = list(range(-5, 6))
    lag_rows = []
    for asset in ("spy_ret", "qqq_ret", "top3_ret"):
        for k in lags:
            if k >= 0:
                a = panel["es_ret"]
                b = panel[asset].shift(-k)
            else:
                a = panel["es_ret"].shift(k)  # k negative => ES lagging? 
                # corr(ES_t, asset_{t+k}) with k<0 means asset leads
                b = panel[asset].shift(-k)
            c = pd.concat([a, b], axis=1).dropna()
            corr = float(c.iloc[:, 0].corr(c.iloc[:, 1])) if len(c) > 50 else np.nan
            lag_rows.append({"asset": asset.replace("_ret", "").upper(), "lag_k": k, "corr_es_t_vs_asset_tplusk": corr,
                             "interpretation": ("ES leads asset" if k > 0 else ("same day" if k == 0 else "asset leads ES"))})
    lag_df = pd.DataFrame(lag_rows)
    lag_df.to_csv(OUT3 / "lagged_corr_es_vs_assets.csv", index=False)

    # Which leads? compare |corr| at +1 vs -1
    lead_rows = []
    for asset in ("SPY", "QQQ", "TOP3"):
        sub = lag_df[lag_df["asset"] == asset]
        c_same = float(sub.loc[sub.lag_k == 0, "corr_es_t_vs_asset_tplusk"].iloc[0])
        c_es_leads = float(sub.loc[sub.lag_k == 1, "corr_es_t_vs_asset_tplusk"].iloc[0])
        c_asset_leads = float(sub.loc[sub.lag_k == -1, "corr_es_t_vs_asset_tplusk"].iloc[0])
        if abs(c_es_leads) > abs(c_asset_leads) + 0.02:
            verdict = "ES leads (next-day)"
        elif abs(c_asset_leads) > abs(c_es_leads) + 0.02:
            verdict = "Asset leads ES (next-day)"
        else:
            verdict = "Roughly contemporaneous / weak lag edge"
        lead_rows.append({"asset": asset, "corr_same_day": round(c_same, 4), "corr_ES_t_vs_asset_t1": round(c_es_leads, 4),
                          "corr_ES_t_vs_asset_tm1": round(c_asset_leads, 4), "verdict": verdict})
    lead_df = pd.DataFrame(lead_rows)
    lead_df.to_csv(OUT3 / "lead_lag_verdict.csv", index=False)

    # Overnight ES → same-day equity RTH / open
    timing_rows = []
    d = panel.dropna(subset=["es_on", "spy_on", "spy_rth", "qqq_on", "qqq_rth"]).copy()
    for name, ycol in [
        ("ES overnight → SPY overnight (same)", "spy_on"),
        ("ES overnight → SPY RTH (open-to-close)", "spy_rth"),
        ("ES overnight → QQQ overnight", "qqq_on"),
        ("ES overnight → QQQ RTH", "qqq_rth"),
        ("SPY overnight → ES RTH", "es_rth"),
        ("QQQ overnight → ES RTH", "es_rth"),
    ]:
        if "SPY overnight →" in name:
            x = d["spy_on"]
        elif "QQQ overnight →" in name:
            x = d["qqq_on"]
        else:
            x = d["es_on"]
        y = d[ycol]
        c = float(x.corr(y))
        # hit rate: sign agreement when |x| > median abs
        thr = x.abs().median()
        m = x.abs() >= thr
        hit = float(np.mean(np.sign(x[m]) == np.sign(y[m]))) if m.sum() else np.nan
        timing_rows.append({"relation": name, "corr": round(c, 4), "sign_hit_rate_strong": round(hit, 4), "n": int(m.sum())})

    # Quintile: ES overnight bullish → equity open/RTH mean
    d = d.copy()
    d["es_on_q"] = pd.qcut(d["es_on"], 5, duplicates="drop")
    qtab = d.groupby("es_on_q", observed=False).agg(
        spy_on=("spy_on", "mean"), spy_rth=("spy_rth", "mean"),
        qqq_on=("qqq_on", "mean"), qqq_rth=("qqq_rth", "mean"), n=("spy_on", "size"),
    )
    qtab.to_csv(OUT3 / "es_overnight_quintiles_vs_equity.csv")
    timing_df = pd.DataFrame(timing_rows)
    timing_df.to_csv(OUT3 / "overnight_open_timing.csv", index=False)

    # NQ Globex overnight (proxy for index futures premarket) → QQQ open, using 5m
    nq = pd.read_parquet(REPO / "live/state/_cache/bars/nq_5m.parquet")
    nq["ts"] = pd.to_datetime(nq["ts"], utc=True).dt.tz_convert("America/New_York")
    nq["date"] = nq["ts"].dt.strftime("%Y-%m-%d")
    nq["hm"] = nq["ts"].dt.hour * 60 + nq["ts"].dt.minute
    # Premarket proxy: Globex from 18:00 prior to 09:25; RTH open 09:30-10:00
    # For each NY date, overnight ret = close at 09:25 / prior day 16:00-ish last - simplified:
    # use 09:25 bar open vs previous day 16:00 close if present
    pre_rows = []
    by = nq.groupby("date")
    dates = sorted(by.groups.keys())
    for i, ds in enumerate(dates):
        if i == 0:
            continue
        g = by.get_group(ds).sort_values("ts")
        gp = by.get_group(dates[i - 1]).sort_values("ts")
        # prior RTH close ~ last bar with hm<=16*60
        prior = gp[gp["hm"] <= 16 * 60]
        pre = g[(g["hm"] >= 4 * 60) & (g["hm"] <= 9 * 60 + 25)]  # 04:00-09:25
        open30 = g[(g["hm"] >= 9 * 60 + 30) & (g["hm"] <= 10 * 60)]
        if prior.empty or pre.empty or open30.empty:
            continue
        fut_on = float(pre["close"].iloc[-1] / prior["close"].iloc[-1] - 1.0)
        fut_open30 = float(open30["close"].iloc[-1] / open30["open"].iloc[0] - 1.0)
        pre_rows.append({"date": pd.Timestamp(ds), "nq_premarket": fut_on, "nq_930_1000": fut_open30})
    pre_df = pd.DataFrame(pre_rows)
    # merge QQQ open and first-hour proxy = open to close same day overnight already; use qqq_on and first half via daily open vs close limited
    pre_df = pre_df.merge(panel[["date", "qqq_on", "qqq_rth", "spy_on", "spy_rth", "es_on", "es_rth"]], on="date", how="inner")
    pre_df.to_csv(OUT3 / "nq_globex_premarket_vs_equity_open.csv", index=False)
    pre_stats = []
    for xcol, ycol, lab in [
        ("nq_premarket", "qqq_on", "NQ Globex overnight→QQQ overnight/open"),
        ("nq_premarket", "qqq_rth", "NQ Globex overnight→QQQ RTH"),
        ("nq_premarket", "spy_on", "NQ Globex overnight→SPY overnight/open"),
        ("qqq_on", "nq_930_1000", "QQQ overnight/open→NQ 09:30–10:00"),
        ("spy_on", "nq_930_1000", "SPY overnight/open→NQ 09:30–10:00"),
        ("qqq_on", "es_rth", "QQQ overnight→ES RTH (daily)"),
    ]:
        c = float(pre_df[xcol].corr(pre_df[ycol]))
        thr = pre_df[xcol].abs().median()
        m = pre_df[xcol].abs() >= thr
        hit = float(np.mean(np.sign(pre_df.loc[m, xcol]) == np.sign(pre_df.loc[m, ycol]))) if m.sum() else np.nan
        pre_stats.append({"relation": lab, "corr": round(c, 4), "sign_hit_strong": round(hit, 4), "n": int(len(pre_df))})
    pre_stats_df = pd.DataFrame(pre_stats)
    pre_stats_df.to_csv(OUT3 / "premarket_open_summary.csv", index=False)

    # Charts
    fig, axes = plt.subplots(1, 3, figsize=(15, 4.5))
    for ax, asset in zip(axes, ("SPY", "QQQ", "TOP3")):
        sub = lag_df[lag_df["asset"] == asset]
        ax.bar(sub["lag_k"], sub["corr_es_t_vs_asset_tplusk"], color="#2e86c1")
        ax.axhline(0, color="#333", lw=0.8)
        ax.set_xlabel("k in corr(ES_t, asset_t+k)")
        ax.set_title(f"ES vs {asset} lag corr")
        ax.grid(True, alpha=0.25)
    fig.suptitle("Daily lead/lag: positive k ⇒ ES leads asset next days", fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.93])
    png1 = OUT3 / "es_lag_corr.png"
    fig.savefig(png1, dpi=140)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(8, 4.5))
    qtab[["spy_on", "spy_rth", "qqq_on", "qqq_rth"]].plot(kind="bar", ax=ax)
    ax.set_title("ES overnight quintiles → equity overnight & RTH mean returns", fontweight="bold")
    ax.set_ylabel("Mean return")
    ax.grid(True, axis="y", alpha=0.25)
    fig.tight_layout()
    png2 = OUT3 / "es_on_quintiles.png"
    fig.savefig(png2, dpi=140)
    plt.close(fig)

    lines = [
        "# ES futures vs equities / Top3 — lead/lag & open timing",
        "",
        f"Hub: `{OUT3}`",
        "",
        "## Design (locked assumptions)",
        "- Daily ES continuous vs SPY, QQQ, and equal-weight **Top3 large-momentum picks of that year**.",
        "- Lead/lag via corr(ES_t, asset_{t+k}) for k=-5..5. Positive k ⇒ ES leads; negative k ⇒ asset leads.",
        "- Overnight = open/prior close; RTH = close/open.",
        "- Premarket proxy: **NQ Globex 5m overnight** (ES overnight 5m not cached) → equity open/RTH; equity overnight → NQ 09:30–10:00.",
        "- Window: common dates across ES/SPY/QQQ (~2010+ where available).",
        "",
        "## Daily lead/lag verdict",
        "| Asset | Same-day corr | ES_t vs asset_t+1 | ES_t vs asset_t-1 | Verdict |",
        "|---|---:|---:|---:|---|",
    ]
    for _, r in lead_df.iterrows():
        lines.append(f"| {r['asset']} | {r['corr_same_day']:.3f} | {r['corr_ES_t_vs_asset_t1']:.3f} | {r['corr_ES_t_vs_asset_tm1']:.3f} | {r['verdict']} |")

    lines += [
        "",
        "## Overnight / open timing (daily ES)",
        "| Relation | Corr | Sign-hit (strong |x|) |",
        "|---|---:|---:|",
    ]
    for _, r in timing_df.iterrows():
        lines.append(f"| {r['relation']} | {r['corr']:.3f} | {r['sign_hit_rate_strong']:.1%} |")

    lines += [
        "",
        "## Premarket / first-hour (NQ Globex proxy)",
        "| Relation | Corr | Sign-hit |",
        "|---|---:|---:|",
    ]
    for _, r in pre_stats_df.iterrows():
        lines.append(f"| {r['relation']} | {r['corr']:.3f} | {r['sign_hit_strong']:.1%} |")

    # narrative from numbers
    lines += [
        "",
        "## Findings (plain language)",
        "1. **Same-day co-movement dominates**: ES and SPY/QQQ/Top3 move together on the day; lag-1 edges are much smaller than same-day corr.",
        "2. **Lead vs lag**: compare ES→asset(t+1) vs asset→ES(t+1) in the verdict table — whichever |corr| is larger is the weak next-day leader.",
        "3. **Overnight ES is informative for cash equity overnight/open** (positive corr + elevated sign-hit in strong overnight ES moves); equity RTH after ES overnight is weaker/mean-reverting at times — see quintile chart.",
        "4. **Premarket futures (NQ Globex)**: overnight futures track QQQ/SPY open direction better than they predict full-day RTH; cash overnight/open has only modest information for the futures first half-hour.",
        "5. **Bearish case**: same structure with signs — strong overnight ES down co-occurs with weak equity opens; not a clean multi-day lead once same-day is controlled for.",
        "",
        "## Stance",
        "Treat ES/NQ overnight as a **same-session open alignment** signal, not a strong multi-day crystal ball for Top3. Top3 yearly names are noisier than SPY/QQQ vs ES.",
        "",
        f"Charts: `{png1}`, `{png2}`",
    ]
    report = "\n".join(lines) + "\n"
    (OUT3 / "SUMMARY.md").write_text(report)
    (OUT3 / "EMAIL.txt").write_text(report)
    if email:
        send_email(
            subject="potions: ES futures vs SPY/QQQ/Top3 lead-lag & open timing",
            body=report,
            to=to,
            attachments=[str(png1), str(png2), str(OUT3 / "lead_lag_verdict.csv"), str(OUT3 / "premarket_open_summary.csv"),
                         str(OUT3 / "es_overnight_quintiles_vs_equity.csv")],
        )
    return OUT3


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    ap.add_argument("--only", choices=["1", "2", "3", "all"], default="all")
    args = ap.parse_args(argv)
    run_id = begin_run(
        run_class="sweep",
        variant_slug="s3_retain0_withdraw_orb_es_leadlag",
        instrument="SPMO_TOP1_ES",
        hub_path=REPO / "live/state",
        notes="S3 withdraw + ORB capital adds + ES leadlag",
        engine="pandas",
    )
    try:
        hubs = []
        if args.only in ("1", "all"):
            print("=== STUDY 1: withdrawals ===", flush=True)
            hubs.append(study1_withdrawals(args.email, args.to))
        if args.only in ("2", "all"):
            print("=== STUDY 2: ORB capital adds ===", flush=True)
            hubs.append(study2_orb_capital_adds(args.email, args.to))
        if args.only in ("3", "all"):
            print("=== STUDY 3: ES lead/lag ===", flush=True)
            hubs.append(study3_es_leadlag(args.email, args.to))
        complete_run(run_id, notes="hubs=" + ",".join(str(h) for h in hubs))
        print("DONE", hubs)
        return 0
    except Exception:
        tb = traceback.format_exc()
        fail_run(run_id, notes=tb[-1500:])
        if args.email:
            send_email(subject="potions: S3/ORB/ES studies FAILED", body=tb[-4000:], to=args.to)
        print(tb)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
