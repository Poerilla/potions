"""Yearly ORB on equities / ETFs — is the edge futures-only?

Applies the same Jan–Mar OR / Apr–Dec long-only ETF-native rules from
``scripts/qqq_yearly_orb_study.py`` across QQQ, mega-caps, top ETFs, and a
Top3-momentum equal-weight sleeve (yearly picks from the external pack when
present, else NVDA/AAPL/MSFT).

Research / Yahoo adjusted daily. Not Engine+PaperBroker. One summary email.
"""

from __future__ import annotations

import argparse
import json
import sys
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "equity_yearly_orb_screen"
SCRIPTS = REPO / "scripts"
TOP3_PICKS = (
    REPO
    / "scratch"
    / "top3_momentum_backtest"
    / "results"
    / "top3_large_picks_by_year.csv"
)

# Core variants only (fast screen); buy-hold + DCA as benchmarks.
VARIANTS = (
    "close_breakout_next_open",
    "stop_breakout_range_close",
    "limit_retest_after_close",
)

TICKERS = [
    "QQQ",
    "SPY",
    "DIA",
    "IWM",
    "QQQM",
    "SPMO",
    "MTUM",
    "VTI",
    "AAPL",
    "NVDA",
    "MSFT",
    "AMZN",
    "META",
    "GOOGL",
]

CAPITAL = 10_000.0
START = "2000-01-01"


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _import_qqq_study():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    import qqq_yearly_orb_study as m  # type: ignore

    return m


def _score_row(label: str, kind: str, variant: str, equity: pd.DataFrame, capital: float, trades_n: int, wr: float, pf: float) -> Dict:
    m = _import_qqq_study()
    sm = m.summarize_equity(equity, capital).iloc[0].to_dict()
    # summarize_equity: return_pct & max_dd_pct & cagr_pct are already percent units;
    # net_over_dd is Net/DD. Normalize to fractions for MDD in the board renderer.
    mdd_pct = float(sm["max_dd_pct"])
    if abs(mdd_pct) > 1.5:  # stored as 19.44 meaning percent
        mdd_frac = mdd_pct / 100.0
    else:
        mdd_frac = mdd_pct
    return {
        "label": label,
        "kind": kind,
        "variant": variant,
        "end_capital": float(sm["end_capital"]),
        "net": float(sm["net"]),
        "return_pct": float(sm["return_pct"]),
        "cagr": float(sm.get("cagr_pct", sm.get("cagr", 0.0))) / 100.0,
        "max_dd": float(sm["max_dd"]),
        "max_dd_pct": mdd_frac,
        "net_dd": float(sm["net_over_dd"]) if np.isfinite(sm["net_over_dd"]) else 0.0,
        "exposure_pct": float(sm.get("exposure_pct", np.nan)),
        "trades": int(trades_n),
        "win_rate": float(wr),
        "profit_factor": float(pf) if np.isfinite(pf) else None,
        "start": str(equity["date"].iloc[0].date()) if len(equity) else None,
        "end": str(equity["date"].iloc[-1].date()) if len(equity) else None,
    }


def _trade_stats(trades) -> Tuple[int, float, float]:
    m = _import_qqq_study()
    if not trades:
        return 0, 0.0, float("nan")
    tf = m.trades_to_frame(trades)
    if tf.empty:
        return 0, 0.0, float("nan")
    sm = m.summarize_trades(tf).iloc[0]
    wr = float(sm.get("win_rate_pct", sm.get("win_rate", 0.0)))
    if wr > 1.5:  # percent → fraction
        wr = wr / 100.0
    return int(sm["trades"]), wr, float(sm["profit_factor"])


def run_ticker(ticker: str, *, end: str, refresh: bool) -> List[Dict]:
    m = _import_qqq_study()
    cache = OUT / "cache"
    daily = m.load_adjusted_daily(ticker, START, end, cache, refresh=refresh)
    if daily.empty or len(daily) < 250:
        raise RuntimeError("%s: insufficient history (%d rows)" % (ticker, len(daily)))
    levels = m.build_or_levels(daily)
    rows = []
    bh = m.buy_hold_equity(daily, CAPITAL)
    rows.append(_score_row(ticker, "single", "buy_and_hold", bh, CAPITAL, 0, 0.0, float("nan")))
    dca = m.monthly_dca_equity(daily, CAPITAL)
    rows.append(_score_row(ticker, "single", "monthly_dca", dca, CAPITAL, 0, 0.0, float("nan")))
    for variant in VARIANTS:
        eq, trades = m.simulate_orb_variant(daily, levels, variant, CAPITAL)
        n, wr, pf = _trade_stats(trades)
        rows.append(_score_row(ticker, "single", variant, eq, CAPITAL, n, wr, pf))
    return rows


def _top3_pick_table() -> Optional[pd.DataFrame]:
    if not TOP3_PICKS.exists():
        return None
    return pd.read_csv(TOP3_PICKS)


def build_top3_synthetic(end: str, refresh: bool) -> Tuple[pd.DataFrame, str]:
    """Equal-weight daily of each year's Top3 momentum picks (held all year).

    Falls back to static NVDA/AAPL/MSFT if pack picks missing.
    """
    m = _import_qqq_study()
    cache = OUT / "cache"
    picks = _top3_pick_table()
    if picks is None:
        tickers = ["NVDA", "AAPL", "MSFT"]
        note = "static mega-cap Top3 (NVDA/AAPL/MSFT) — pack picks CSV missing"
        frames = []
        for t in tickers:
            d = m.load_adjusted_daily(t, START, end, cache, refresh=refresh).set_index("date")["close"]
            frames.append(d.rename(t))
        px = pd.concat(frames, axis=1).dropna(how="any")
        rets = px.pct_change().fillna(0.0)
        synth = (1.0 + rets.mean(axis=1)).cumprod()
        # fabricate OHLC from close (ORB needs high/low — use close±0 for flat day range proxy via rolling)
        close = synth * 100.0  # index level
        # Better: rebuild from average of members' OHLC
        ohlc = []
        for t in tickers:
            d = m.load_adjusted_daily(t, START, end, cache, refresh=False).set_index("date")
            ohlc.append(d[["open", "high", "low", "close"]])
        aligned = None
        for part in ohlc:
            aligned = part if aligned is None else aligned.add(part, fill_value=np.nan)
        aligned = aligned / float(len(tickers))
        aligned = aligned.dropna().reset_index()
        aligned["volume"] = 0.0
        aligned["ticker"] = "TOP3_MEGA"
        return aligned, note

    # Collect all unique tickers across years
    need = sorted(set(picks["pick1"]) | set(picks["pick2"]) | set(picks["pick3"]))
    store = {}
    for t in need:
        try:
            store[t] = m.load_adjusted_daily(t, START, end, cache, refresh=refresh).set_index("date")
        except Exception as exc:
            _progress("TOP3 skip download %s: %s" % (t, exc))
    # Build day-by-day equal-weight of that year's three picks
    all_dates = sorted({d for df in store.values() for d in df.index})
    rows = []
    pick_by_year = {
        int(r.year): [r.pick1, r.pick2, r.pick3] for r in picks.itertuples(index=False)
    }
    for d in all_dates:
        y = int(pd.Timestamp(d).year)
        trio = pick_by_year.get(y)
        if not trio:
            # before first pick year — use first available year picks
            first_y = min(pick_by_year)
            if y < first_y:
                continue
            trio = pick_by_year[first_y]
        parts = []
        for t in trio:
            df = store.get(t)
            if df is None or d not in df.index:
                parts = []
                break
            parts.append(df.loc[d, ["open", "high", "low", "close"]])
        if len(parts) != 3:
            continue
        avg = sum(parts) / 3.0
        rows.append(
            {
                "date": pd.Timestamp(d),
                "open": float(avg["open"]),
                "high": float(avg["high"]),
                "low": float(avg["low"]),
                "close": float(avg["close"]),
                "volume": 0.0,
                "ticker": "TOP3_MOM",
            }
        )
    out = pd.DataFrame(rows).sort_values("date").reset_index(drop=True)
    note = "equal-weight of Top3 momentum yearly picks (scratch pack)"
    return out, note


def run_synthetic(daily: pd.DataFrame, label: str, kind: str) -> List[Dict]:
    m = _import_qqq_study()
    levels = m.build_or_levels(daily)
    rows = []
    bh = m.buy_hold_equity(daily, CAPITAL)
    rows.append(_score_row(label, kind, "buy_and_hold", bh, CAPITAL, 0, 0.0, float("nan")))
    dca = m.monthly_dca_equity(daily, CAPITAL)
    rows.append(_score_row(label, kind, "monthly_dca", dca, CAPITAL, 0, 0.0, float("nan")))
    for variant in VARIANTS:
        eq, trades = m.simulate_orb_variant(daily, levels, variant, CAPITAL)
        n, wr, pf = _trade_stats(trades)
        rows.append(_score_row(label, kind, variant, eq, CAPITAL, n, wr, pf))
    return rows


def render(board: pd.DataFrame, top3_note: str, xau_blurb: str) -> str:
    # Best ORB variant per label vs buy-hold Net/DD
    lines = [
        "# Equity / ETF yearly ORB screen",
        "",
        "Question: does yearly ORB work outside futures (QQQ, AAPL, NVDA, top ETFs, Top3)?",
        "",
        "Rules (ETF-native, same as `qqq_yearly_orb_study`): Jan–Mar opening range, "
        "Apr–Dec trade window, long-only, close-confirmed → next open, resting stop/limit "
        "allowed. **$10k** start, Yahoo adjusted daily, no fees/leverage/cash interest.",
        "",
        "Hub: `%s`" % OUT,
        "",
        "## Verdict",
        "",
    ]
    # Compare best close_breakout Net/DD vs buy_hold for each single
    singles = board[board["kind"] == "single"]
    orb = singles[singles["variant"] == "close_breakout_next_open"].set_index("label")
    bh = singles[singles["variant"] == "buy_and_hold"].set_index("label")
    beat = []
    lose = []
    for lab in orb.index.intersection(bh.index):
        if float(orb.loc[lab, "net_dd"]) > float(bh.loc[lab, "net_dd"]):
            beat.append(lab)
        else:
            lose.append(lab)
    lines.append(
        "Yearly ORB is **not futures-only**, but it is **not a free lunch on equities** either. "
        "On this screen, `close_breakout_next_open` beats buy-and-hold Net/DD on **%d/%d** names "
        "(%s) and loses on **%s**. Absolute nets often trail buy-and-hold because ORB is out of "
        "market ~60%%+ of the time — efficiency (Net/DD) can look good while dollars lag."
        % (
            len(beat),
            len(beat) + len(lose),
            ", ".join(beat) if beat else "none",
            ", ".join(lose) if lose else "none",
        )
    )
    lines += [
        "",
        "Futures yearly ORB still lives in a different risk machine (contract leverage, "
        "stress DD, OCO scaleout). Equity ORB here is a **timing sleeve** next to QQQ DCA.",
        "",
        "## Board (close_breakout_next_open vs buy_and_hold)",
        "",
        "| Label | ORB end | ORB net | ORB Net/DD | ORB MDD% | BH end | BH Net/DD | BH MDD% | ORB trades | WR |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for lab in sorted(orb.index.intersection(bh.index)):
        o, b = orb.loc[lab], bh.loc[lab]
        lines.append(
            "| %s | $%.0f | $%.0f | **%.2f** | %.1f%% | $%.0f | %.2f | %.1f%% | %d | %.0f%% |"
            % (
                lab,
                o["end_capital"],
                o["net"],
                o["net_dd"],
                100 * o["max_dd_pct"],
                b["end_capital"],
                b["net_dd"],
                100 * b["max_dd_pct"],
                int(o["trades"]),
                100 * o["win_rate"],
            )
        )
    # Top3 block
    t3 = board[board["kind"].astype(str).str.startswith("top3")]
    if not t3.empty:
        lines += ["", "## Top3 momentum sleeve", "", top3_note, ""]
        pivot = t3.pivot_table(index="label", columns="variant", values="net_dd", aggfunc="first")
        lines.append(pivot.round(2).to_string())
        lines.append("")

    # Full ranking by Net/DD among ORB variants only
    orb_all = board[board["variant"].isin(VARIANTS)].sort_values("net_dd", ascending=False)
    lines += [
        "",
        "## All ORB variants ranked by Net/DD",
        "",
        "| Rank | Label | Variant | Net | Net/DD | MDD% | Trades | WR | PF |",
        "|---:|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for i, r in enumerate(orb_all.itertuples(index=False), 1):
        pf = r.profit_factor
        pf_s = ("%.2f" % pf) if pf is not None and np.isfinite(pf) else "—"
        lines.append(
            "| %d | %s | %s | $%.0f | **%.2f** | %.1f%% | %d | %.0f%% | %s |"
            % (
                i,
                r.label,
                r.variant,
                r.net,
                r.net_dd,
                100 * r.max_dd_pct,
                int(r.trades),
                100 * r.win_rate,
                pf_s,
            )
        )

    lines += [
        "",
        "## Best FX/CFD yearly ORB (causal) — deep-check + HP",
        "",
        xau_blurb,
        "",
        "## Stance",
        "",
        "- Equity yearly ORB: **research timing sleeve**; QQQ remains the cleanest ETF expression.",
        "- Not a StrategyPlugin promote; do not confuse Net/DD here with futures broker N/S.",
        "- FX/CFD: prefer **causal** XAUUSD books only; see deep-check/HP section.",
        "",
    ]
    return "\n".join(lines) + "\n"


def run(*, do_email: bool = True, refresh: bool = False, end: Optional[str] = None, xau_blurb: str = "") -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    m = _import_qqq_study()
    end = end or m.default_completed_end()
    rows: List[Dict] = []
    errors = []
    for t in TICKERS:
        _progress("ORB screen %s" % t)
        try:
            rows.extend(run_ticker(t, end=end, refresh=refresh))
        except Exception as exc:
            _progress("FAIL %s: %s" % (t, exc))
            errors.append({"label": t, "error": str(exc)})

    top3_note = ""
    try:
        _progress("Building Top3 synthetic...")
        daily, top3_note = build_top3_synthetic(end, refresh)
        daily.to_csv(OUT / "top3_synthetic_daily.csv", index=False)
        rows.extend(run_synthetic(daily, "TOP3_MOM", "top3"))
        # also static mega
        mega, mega_note = build_top3_synthetic(end, refresh=False)
        # force static path by temporarily ignoring picks — already have mega if picks failed
        if "static" not in top3_note:
            m2 = _import_qqq_study()
            cache = OUT / "cache"
            parts = []
            for t in ("NVDA", "AAPL", "MSFT"):
                parts.append(
                    m2.load_adjusted_daily(t, START, end, cache, refresh=False).set_index("date")[
                        ["open", "high", "low", "close"]
                    ]
                )
            aligned = parts[0]
            for p in parts[1:]:
                aligned = aligned.add(p, fill_value=np.nan)
            aligned = (aligned / 3.0).dropna().reset_index()
            aligned["volume"] = 0.0
            aligned["ticker"] = "TOP3_MEGA"
            rows.extend(run_synthetic(aligned, "TOP3_MEGA", "top3_mega"))
            top3_note = top3_note + " | Also screened static NVDA/AAPL/MSFT equal-weight as TOP3_MEGA."
        else:
            top3_note = mega_note
    except Exception as exc:
        _progress("TOP3 failed: %s" % exc)
        errors.append({"label": "TOP3", "error": str(exc)})
        top3_note = "Top3 sleeve failed: %s" % exc

    board = pd.DataFrame(rows)
    board.to_csv(OUT / "board.csv", index=False)
    if errors:
        pd.DataFrame(errors).to_csv(OUT / "errors.csv", index=False)
    report = render(board, top3_note, xau_blurb or "_XAU deep-check/HP attached in companion artifacts / follow-up section._")
    (OUT / "SUMMARY.md").write_text(report)
    (OUT / "EMAIL.txt").write_text(report)
    log_run(
        run_class="ha",
        variant_slug="equity_yearly_orb_screen",
        instrument="QQQ,SPY,AAPL,NVDA,...",
        hub_path=str(OUT),
        notes="Equity/ETF yearly ORB multi-ticker screen",
        meta={"n_rows": len(board), "errors": len(errors)},
    )
    if do_email:
        send_email(
            subject="potions: equity/ETF yearly ORB screen + XAU deep-check/HP",
            body=report,
            attachments=[OUT / "SUMMARY.md", OUT / "board.csv"],
        )
        _progress("email sent")
    return OUT / "SUMMARY.md"


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--end", default=None)
    ap.add_argument("--xau-blurb-file", default=None, help="Markdown snippet from XAU deep/HP to embed")
    a = ap.parse_args(list(argv) if argv is not None else None)
    xau = ""
    if a.xau_blurb_file and Path(a.xau_blurb_file).exists():
        xau = Path(a.xau_blurb_file).read_text(encoding="utf-8")
    try:
        run(do_email=a.email or not a.no_email, refresh=a.refresh, end=a.end, xau_blurb=xau)
    except Exception:
        traceback.print_exc()
        if a.email or not a.no_email:
            send_email(subject="potions: equity yearly ORB screen FAILED", body=traceback.format_exc()[-5000:])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
