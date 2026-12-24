"""Generate 100 losing-trade 3m SuperTrend charts per entry clock for NQ and MNQ.

Reads broker-like fills from ``live/state/st3m_session_trend/audits/<sid>/<sid>/unit_fills.csv``
and renders 100 evenly-spaced losing trades per book (8 × 100 = 800 charts) with
3m candles, Wilder RMA SuperTrend (14 × 3.0), entry/exit markers, and HTML galleries.

  python -m live.st3m_losing_trade_charts --email
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import traceback
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .st3m_session_trend_broker import (
    DEFAULT_ENTRIES,
    DEFAULT_MARKETS,
    FEE_PER_UNIT,
    OUT as HUB,
    _slug_entry,
    resample_3m,
)
from .v2b_strategy_cross_market_replay import MARKETS, load_1m_by_ny_date_any

OUT = HUB / "losing_charts"


def _load_3m_df(market: str) -> pd.DataFrame:
    cfg = MARKETS[market]
    by_day = load_1m_by_ny_date_any(cfg.dbn_path.resolve(), cfg.market)
    frames: List[pd.DataFrame] = []
    for session in sorted(by_day.keys()):
        raw = by_day.get(session)
        if raw is None or raw.empty:
            continue
        df = raw.copy()
        if not isinstance(df.index, pd.DatetimeIndex):
            df.index = pd.to_datetime(df.index, utc=True)
        if df.index.tz is None:
            df.index = df.index.tz_localize("UTC").tz_convert("America/New_York")
        else:
            df.index = df.index.tz_convert("America/New_York")
        keep = [c for c in ("open", "high", "low", "close", "volume") if c in df.columns]
        frames.append(df[keep])
    tape = pd.concat(frames)
    tape = tape[~tape.index.duplicated(keep="last")].sort_index()
    sig = resample_3m(tape)
    return sig


def _compute_st_wilder(df: pd.DataFrame, atr_len: int = 14, atr_mult: float = 3.0) -> Tuple[np.ndarray, np.ndarray]:
    """Wilder RMA SuperTrend matching St3mSessionTrendStrategy."""
    h = df["high"].to_numpy(float)
    l = df["low"].to_numpy(float)
    c = df["close"].to_numpy(float)
    n = len(df)
    st = np.full(n, np.nan, dtype=float)
    trend = np.ones(n, dtype=np.int8)
    if n < atr_len:
        return st, trend

    prev_c = np.empty(n, dtype=float)
    prev_c[0] = c[0]
    prev_c[1:] = c[:-1]
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev_c), np.abs(l - prev_c)))
    tr[0] = h[0] - l[0]

    atr = float(np.mean(tr[:atr_len]))
    hl2 = 0.5 * (h + l)
    fu = hl2[atr_len - 1] + atr_mult * atr
    fl = hl2[atr_len - 1] - atr_mult * atr
    trd = 1 if c[atr_len - 1] >= hl2[atr_len - 1] else -1
    st[atr_len - 1] = fl if trd == 1 else fu
    trend[atr_len - 1] = trd

    for i in range(atr_len, n):
        atr = (atr * (atr_len - 1) + tr[i]) / float(atr_len)
        bu = hl2[i] + atr_mult * atr
        bl = hl2[i] - atr_mult * atr
        pc = c[i - 1]
        if bu < fu or pc > fu:
            fu = bu
        if bl > fl or pc < fl:
            fl = bl
        if trd == 1 and c[i] < fl:
            trd = -1
        elif trd == -1 and c[i] > fu:
            trd = 1
        st[i] = fl if trd == 1 else fu
        trend[i] = trd
    return st, trend


def _plot_trade(
    win: pd.DataFrame,
    st_win: np.ndarray,
    tr_win: np.ndarray,
    row: pd.Series,
    market: str,
    entry_start: str,
    out_png: Path,
) -> None:
    n = len(win)
    xs = np.arange(n)
    o = win["open"].to_numpy(float)
    h = win["high"].to_numpy(float)
    l = win["low"].to_numpy(float)
    c = win["close"].to_numpy(float)
    idx = win.index

    fig, ax = plt.subplots(figsize=(9.2, 4.3))
    up = c >= o
    colors = np.where(up, "#26a69a", "#ef5350")
    ax.vlines(xs, l, h, color=colors, lw=0.8, zorder=2)
    body_lo = np.minimum(o, c)
    body_hi = np.maximum(o, c)
    body_h = np.maximum(body_hi - body_lo, 0.25)
    ax.bar(xs, body_h, bottom=body_lo, width=0.6, color=colors, edgecolor=colors, lw=0.4, zorder=3)

    # SuperTrend segments
    bull = np.where(tr_win == 1, st_win, np.nan)
    bear = np.where(tr_win == -1, st_win, np.nan)
    ax.plot(xs, bull, color="#1b5e20", lw=1.2, label="ST bull", zorder=4)
    ax.plot(xs, bear, color="#b71c1c", lw=1.2, label="ST bear", zorder=4)

    # Locate entry and exit bars
    ets = pd.Timestamp(row["entry_ts"]).tz_convert("America/New_York")
    xts = pd.Timestamp(row["exit_ts"]).tz_convert("America/New_York")
    ei = int(idx.searchsorted(ets))
    ei = min(max(ei, 0), n - 1)
    xi = int(idx.searchsorted(xts))
    xi = min(max(xi, 0), n - 1)

    epx = float(row["entry_price"])
    xpx = float(row["exit_price"])
    is_long = str(row["direction"]).lower().startswith("l")
    ax.scatter(
        [ei],
        [epx],
        marker="^" if is_long else "v",
        s=75,
        color="#1565c0",
        edgecolors="white",
        lw=0.6,
        zorder=6,
        label=f"Entry {row['direction']} @ {epx:.2f}",
    )
    ax.scatter(
        [xi],
        [xpx],
        marker="X",
        s=75,
        color="#ff6f00",
        edgecolors="black",
        lw=0.5,
        zorder=6,
        label=f"Exit ({row['exit_reason']}) @ {xpx:.2f}",
    )
    ax.plot([ei, xi], [epx, xpx], ls="--", lw=0.9, color="#424242", alpha=0.8, zorder=5)

    # X-axis ticks (NY HH:MM)
    step = max(1, n // 10)
    tick_pos = list(range(0, n, step))
    ax.set_xticks(tick_pos)
    ax.set_xticklabels([idx[i].strftime("%H:%M") for i in tick_pos], fontsize=7.5, rotation=30, ha="right")

    net_usd = float(row["usd"]) - FEE_PER_UNIT
    pts = float(row["points"])
    ax.set_title(
        f"{market.upper()} 3m ST (entry≥{entry_start}) · {row['trade_id']} · {ets.strftime('%Y-%m-%d %H:%M')}→{xts.strftime('%H:%M')} ET · "
        f"{row['direction']} {pts:+.2f} pts (${net_usd:+,.2f}) [{row['exit_reason']}]",
        fontsize=8.5,
    )
    ax.grid(True, alpha=0.2)
    ax.legend(loc="best", fontsize=7.5, framealpha=0.85)
    fig.tight_layout()
    fig.savefig(out_png, dpi=100)
    plt.close(fig)


def generate_all(
    *,
    markets: Sequence[str] = DEFAULT_MARKETS,
    entries: Sequence[str] = DEFAULT_ENTRIES,
    n_per_book: int = 100,
) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    master_rows: List[Dict] = []

    for market in markets:
        print(f"Loading {market.upper()} 3m bars + SuperTrend…", flush=True)
        df3 = _load_3m_df(market)
        st, tr = _compute_st_wilder(df3, atr_len=14, atr_mult=3.0)
        idx = df3.index

        for entry in entries:
            sid = f"{market}_st3m_entry{_slug_entry(entry)}"
            uf_path = HUB / "audits" / sid / sid / "unit_fills.csv"
            if not uf_path.exists():
                print(f"MISSING {uf_path}", flush=True)
                continue
            uf = pd.read_csv(uf_path)
            uf["net_usd"] = uf["usd"].astype(float) - FEE_PER_UNIT
            losers = uf[uf["net_usd"] < 0].copy().reset_index(drop=True)
            total_losers = len(losers)
            if total_losers == 0:
                continue

            # Evenly-spaced sample across chronological losing trades
            if total_losers > n_per_book:
                picks = np.linspace(0, total_losers - 1, n_per_book, dtype=int)
                sample = losers.iloc[picks].reset_index(drop=True)
            else:
                sample = losers

            book_dir = OUT / sid
            book_dir.mkdir(parents=True, exist_ok=True)
            cards: List[str] = []

            for k, row in sample.iterrows():
                ets = pd.Timestamp(row["entry_ts"]).tz_convert("America/New_York")
                xts = pd.Timestamp(row["exit_ts"]).tz_convert("America/New_York")
                i0 = max(0, int(idx.searchsorted(ets)) - 25)
                i1 = min(len(df3), int(idx.searchsorted(xts)) + 15)
                if i1 <= i0 + 5:
                    i1 = min(len(df3), i0 + 40)
                fname = f"{k + 1:03d}_{row['trade_id']}.png"
                _plot_trade(df3.iloc[i0:i1], st[i0:i1], tr[i0:i1], row, market, entry, book_dir / fname)
                net_usd = float(row["net_usd"])
                cards.append(
                    f"<div class='card'><div class='cap'>#{k+1:03d} {html_lib.escape(str(row['trade_id']))} · "
                    f"{ets.strftime('%Y-%m-%d %H:%M')} · {row['direction']} · ${net_usd:+,.2f} ({row['exit_reason']})</div>"
                    f"<a href='{fname}' target='_blank'><img loading='lazy' src='{fname}'/></a></div>"
                )

            gallery = f"""<!doctype html><html><head><meta charset="utf-8">
<title>{sid} — {len(sample)} losing trades</title>
<style>
body{{font-family:system-ui,sans-serif;margin:16px;background:#fafafa;color:#222}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(460px,1fr));gap:14px}}
.card{{background:#fff;border:1px solid #ddd;border-radius:6px;padding:8px}}
.cap{{font-size:12px;margin-bottom:6px;color:#333}}
img{{width:100%;height:auto;display:block}}
</style></head><body>
<h2>{sid} — {len(sample)} losing trades (of {total_losers:,} total losers)</h2>
<p><a href="../index.html">← All 8 books</a></p>
<div class="grid">{''.join(cards)}</div></body></html>"""
            (book_dir / "index.html").write_text(gallery, encoding="utf-8")
            print(f"  {sid}: wrote {len(sample)} charts → {book_dir}", flush=True)
            master_rows.append(
                {
                    "market": market.upper(),
                    "entry_start": entry,
                    "strategy_id": sid,
                    "charts": len(sample),
                    "total_losers": total_losers,
                    "avg_loss_usd": float(sample["net_usd"].mean()),
                    "worst_loss_usd": float(sample["net_usd"].min()),
                    "gallery": f"{sid}/index.html",
                }
            )

    # Master index
    rows_html = []
    for r in master_rows:
        rows_html.append(
            f"<tr><td>{r['market']}</td><td>{r['entry_start']}</td>"
            f"<td><a href='{r['gallery']}'>{r['strategy_id']}</a></td>"
            f"<td>{r['charts']}</td><td>{r['total_losers']:,}</td>"
            f"<td>${r['avg_loss_usd']:,.2f}</td><td>${r['worst_loss_usd']:,.2f}</td></tr>"
        )
    master_html = f"""<!doctype html><html><head><meta charset="utf-8">
<title>3m ST losing trade charts (800)</title>
<style>body{{font-family:system-ui,sans-serif;margin:20px}}table{{border-collapse:collapse}}th,td{{border:1px solid #ccc;padding:6px 10px;text-align:right}}th{{background:#f0f0f0}}</style>
</head><body><h2>3m SuperTrend — 100 losing trades per entry clock (NQ &amp; MNQ)</h2>
<table><tr><th>Market</th><th>Entry</th><th>Gallery</th><th>Charts</th><th>Total Losers</th><th>Sample Avg</th><th>Sample Worst</th></tr>
{''.join(rows_html)}</table></body></html>"""
    (OUT / "index.html").write_text(master_html, encoding="utf-8")
    pd.DataFrame(master_rows).to_csv(OUT / "manifest.csv", index=False)
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "books": master_rows}, indent=2), encoding="utf-8")
    return {"books": master_rows, "total_charts": sum(r["charts"] for r in master_rows)}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    ap.add_argument("--n", type=int, default=100)
    args = ap.parse_args(argv)
    email = (args.email or not args.no_email) and not args.no_email

    run_id = begin_run(
        run_class="other",
        variant_slug="st3m_losing_trade_charts",
        instrument="MNQ,NQ",
        hub_path=str(OUT),
        engine="st3m_losing_trade_charts",
    )
    try:
        res = generate_all(n_per_book=args.n)
        complete_run(run_id, meta={"total_charts": res["total_charts"], "n_books": len(res["books"])})
        body = (
            f"Generated {res['total_charts']} losing-trade 3m ST charts ({len(res['books'])} books × {args.n}).\n"
            f"Master gallery: live/state/st3m_session_trend/losing_charts/index.html\n\n"
            + "\n".join(
                f"  {r['strategy_id']}: {r['charts']} charts (of {r['total_losers']:,} losers, avg ${r['avg_loss_usd']:,.2f})"
                for r in res["books"]
            )
        )
        (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
        if email:
            rid = send_email(
                subject=f"potions: 3m ST losing trade charts ({res['total_charts']} PNGs)",
                body=body,
                to=args.to,
            )
            print(f"email sent: {rid}", flush=True)
        print("done", flush=True)
        return 0
    except Exception:
        err = traceback.format_exc()
        print(err, flush=True)
        try:
            fail_run(run_id, notes=err[-4000:])
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
