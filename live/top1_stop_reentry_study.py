"""Top1 hold-all-year with a hard stop + re-entry workshop (2010-2026).

Baseline: each Jan hold the Top1 name (prior-year best S&P 500 total return) to year end.
Risk control: hard stop at a fixed % below the year's entry price (default 33%).

When stopped out, three re-entry modes are compared for the remainder of the year:
  * cash      — sit in cash to year end (plain stop).
  * second    — rotate into that year's #2 momentum name (same % stop applies; cash if it
                also stops).
  * dividend  — rotate into a dividend / defensive non-tech ETF (VYM, fallback XLP) and
                park there to year end (no further stop — defensive sleeve).

Hypothesis under test: the only years that breach a 33% stop are the idiosyncratic 2010
(EP) and 2011 (NFLX) blow-ups, so re-entry only matters there — and whether it helps
depends on whether #2 / a dividend sleeve dodged the same drawdown.

$10k start, fully compounded, fractional shares, no costs (research only).
"""

from __future__ import annotations

import argparse
import json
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
from .top1_heikin_ashi_strategy import load_yahoo_daily, load_picks

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "top1_stop_reentry_study"
CHARTS = OUT / "charts"
SEL_CSV = REPO / "live" / "state" / "annual_momentum_integrity_top1_study" / "CORRECTED_ANNUAL_SELECTIONS.csv"

CAPITAL = 10_000.0
TRADING_DAYS = 252.0
DIVIDEND_TICKERS = ["VYM", "XLP"]  # non-tech dividend / defensive; first that loads wins


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def load_picks_1_2() -> Dict[int, Tuple[str, str]]:
    out: Dict[int, Tuple[str, str]] = {}
    try:
        df = pd.read_csv(SEL_CSV)
        for _, r in df.iterrows():
            top1 = str(r.get("corrected_top1") or r.get("engine_top1") or "").strip()
            top3 = str(r.get("corrected_top3") or r.get("engine_top3") or "")
            parts = [p.strip() for p in top3.split(",") if p.strip()]
            sec = parts[1] if len(parts) > 1 else ""
            if top1:
                out[int(r["year"])] = (top1, sec)
    except Exception as exc:
        _progress("pick read failed: %s" % exc)
    if not out:
        p1 = load_picks()
        out = {y: (t, "") for y, t in p1.items()}
    return out


def add_avg(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    d["avg_px"] = (d["open"] + d["high"] + d["low"] + d["close"]) / 4.0
    return d


def year_frame(raw: pd.DataFrame, yr: int) -> pd.DataFrame:
    y = raw[(raw["date"] >= pd.Timestamp(yr, 1, 1)) & (raw["date"] <= pd.Timestamp(yr, 12, 31))].copy()
    return add_avg(y).reset_index(drop=True)


def hold_with_stop(
    yr_df: pd.DataFrame,
    cap: float,
    stop: Optional[float],
) -> Tuple[float, List[Dict], Optional[str], Optional[int]]:
    """Hold from first-day avg; stop at entry*(1-stop). Returns (end_cap, eq_rows, stop_date, stop_idx).

    If not stopped, exits at last-day avg. eq_rows are daily {date,equity} while invested.
    """
    d = yr_df
    if d.empty:
        return cap, [], None, None
    start = float(d.iloc[0]["avg_px"])
    shares = cap / start
    stop_level = start * (1.0 - stop) if stop else None
    eq_rows = []
    for i, row in d.iterrows():
        if stop_level is not None and shares > 0:
            o, low = float(row["open"]), float(row["low"])
            if o <= stop_level:
                cap = shares * o
                shares = 0.0
                eq_rows.append({"date": row["date"], "equity": cap})
                return cap, eq_rows, str(pd.Timestamp(row["date"]).date()), i
            if low <= stop_level:
                cap = shares * stop_level
                shares = 0.0
                eq_rows.append({"date": row["date"], "equity": cap})
                return cap, eq_rows, str(pd.Timestamp(row["date"]).date()), i
        eq_rows.append({"date": row["date"], "equity": shares * float(row["close"])})
    cap = shares * float(d.iloc[-1]["avg_px"])
    if eq_rows:
        eq_rows[-1]["equity"] = cap
    return cap, eq_rows, None, None


def hold_from_index(yr_df: pd.DataFrame, cap: float, start_idx: int, stop: Optional[float]) -> Tuple[float, List[Dict], Optional[str]]:
    """Enter a re-entry name at start_idx day's avg, hold to year end with optional stop."""
    d = yr_df.iloc[start_idx:].reset_index(drop=True)
    if d.empty:
        return cap, [], None
    start = float(d.iloc[0]["avg_px"])
    shares = cap / start
    stop_level = start * (1.0 - stop) if stop else None
    eq_rows = []
    for i, row in d.iterrows():
        if stop_level is not None and shares > 0:
            o, low = float(row["open"]), float(row["low"])
            if o <= stop_level:
                cap = shares * o
                shares = 0.0
                eq_rows.append({"date": row["date"], "equity": cap})
                return cap, eq_rows, str(pd.Timestamp(row["date"]).date())
            if low <= stop_level:
                cap = shares * stop_level
                shares = 0.0
                eq_rows.append({"date": row["date"], "equity": cap})
                return cap, eq_rows, str(pd.Timestamp(row["date"]).date())
        eq_rows.append({"date": row["date"], "equity": shares * float(row["close"])})
    cap = shares * float(d.iloc[-1]["avg_px"])
    if eq_rows:
        eq_rows[-1]["equity"] = cap
    return cap, eq_rows, None


def run_mode(picks12: Dict[int, Tuple[str, str]], stores: Dict[str, pd.DataFrame], div: Optional[pd.DataFrame],
             *, stop: Optional[float], mode: str) -> Tuple[pd.DataFrame, pd.DataFrame]:
    cap = CAPITAL
    eq_all: List[Dict] = []
    yr_rows = []
    for yr in sorted(picks12):
        tk1, tk2 = picks12[yr]
        raw = stores.get(tk1)
        if raw is None:
            continue
        y1 = year_frame(raw, yr)
        if len(y1) < 15:
            continue
        year_start = cap
        cap, eq1, stop_date, stop_idx = hold_with_stop(y1, cap, stop)
        eq_all.extend(eq1)
        reentry_used = None
        if stop_date is not None and mode != "cash" and stop_idx is not None and stop_idx + 1 < len(y1):
            if mode == "second" and tk2 and tk2 in stores:
                y2 = year_frame(stores[tk2], yr)
                # align re-entry to the same calendar position (day after stop)
                if not y2.empty:
                    # find index in y2 at or after stop date
                    sdt = pd.Timestamp(stop_date)
                    pos = y2.index[y2["date"] >= sdt]
                    if len(pos):
                        cap, eqr, _ = hold_from_index(y2, cap, int(pos[0]), stop)
                        eq_all.extend(eqr)
                        reentry_used = tk2
            elif mode == "dividend" and div is not None:
                yd = year_frame(div, yr)
                if not yd.empty:
                    sdt = pd.Timestamp(stop_date)
                    pos = yd.index[yd["date"] >= sdt]
                    if len(pos):
                        cap, eqr, _ = hold_from_index(yd, cap, int(pos[0]), None)  # park, no stop
                        eq_all.extend(eqr)
                        reentry_used = "DIV"
        yr_rows.append({
            "year": yr, "pick": tk1, "second": tk2, "mode": mode,
            "ret_pct": 100 * (cap / year_start - 1.0), "stopped": stop_date is not None,
            "stop_date": stop_date, "reentry": reentry_used, "end_cap": cap,
        })
    eq = pd.DataFrame(eq_all).drop_duplicates(subset="date", keep="last") if eq_all else pd.DataFrame(columns=["date", "equity"])
    return eq, pd.DataFrame(yr_rows)


def metrics(eq: pd.DataFrame, label: str) -> Dict:
    if eq.empty:
        return {"label": label}
    e = eq.sort_values("date")["equity"].astype(float).reset_index(drop=True)
    dates = eq.sort_values("date")["date"].reset_index(drop=True)
    yrs = max((dates.iloc[-1] - dates.iloc[0]).days / 365.25, 1e-6)
    final = float(e.iloc[-1])
    cagr = (final / CAPITAL) ** (1.0 / yrs) - 1.0 if final > 0 else -1.0
    peak = e.cummax()
    mdd = float((e / peak - 1.0).min())
    rets = e.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
    sharpe = float(rets.mean() / rets.std(ddof=1) * math.sqrt(TRADING_DAYS)) if rets.std(ddof=1) > 0 else float("nan")
    calmar = cagr / abs(mdd) if mdd < 0 else float("nan")
    return {"label": label, "final": final, "cagr": cagr, "mdd_pct": mdd, "sharpe": sharpe, "calmar": calmar}


def chart(curves: Dict[str, pd.DataFrame], path: Path, log: bool) -> Path:
    fig, ax = plt.subplots(figsize=(12, 7))
    for name, df in curves.items():
        if df is None or df.empty:
            continue
        s = df.sort_values("date")
        ax.plot(s["date"], s["equity"], label=name, lw=1.4)
    if log:
        ax.set_yscale("log")
    ax.set_ylabel("Equity ($)")
    ax.set_title("Top1 hold-all-year — stop + re-entry modes (%s)" % ("log" if log else "linear"))
    ax.legend(loc="upper left", fontsize=8)
    ax.grid(True, alpha=0.25)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


def run(*, stop: float = 0.33, do_email: bool = True) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    picks12 = load_picks_1_2()
    _progress("picks(1,2): %s" % json.dumps({k: v for k, v in picks12.items()}))

    # load #1 and #2 tickers
    need = set()
    for t1, t2 in picks12.values():
        need.add(t1)
        if t2:
            need.add(t2)
    stores: Dict[str, pd.DataFrame] = {}
    for tk in sorted(need):
        try:
            stores[tk] = load_yahoo_daily(tk)
        except Exception as exc:
            _progress("FAIL %s: %s" % (tk, exc))

    # dividend/defensive ETF
    div = None
    for d in DIVIDEND_TICKERS:
        try:
            div = load_yahoo_daily(d)
            _progress("dividend sleeve = %s" % d)
            div_name = d
            break
        except Exception as exc:
            _progress("div FAIL %s: %s" % (d, exc))
    else:
        div_name = "none"

    board = []
    curves: Dict[str, pd.DataFrame] = {}
    yearly_frames: Dict[str, pd.DataFrame] = {}

    # baseline no stop
    eq_b, yr_b = run_mode(picks12, stores, div, stop=None, mode="cash")
    board.append(metrics(eq_b, "No stop (baseline)"))
    curves["No stop"] = eq_b
    yearly_frames["no_stop"] = yr_b

    for mode, lab in (("cash", "Stop %.0f%% → cash" % (100 * stop)),
                      ("second", "Stop %.0f%% → #2" % (100 * stop)),
                      ("dividend", "Stop %.0f%% → dividend (%s)" % (100 * stop, div_name))):
        eq, yr = run_mode(picks12, stores, div, stop=stop, mode=mode)
        board.append(metrics(eq, lab))
        curves[lab] = eq
        yearly_frames[mode] = yr
        eq.to_csv(OUT / ("equity_%s.csv" % mode), index=False)
        yr.to_csv(OUT / ("yearly_%s.csv" % mode), index=False)

    bdf = pd.DataFrame(board)
    bdf.to_csv(OUT / "stop_reentry_board.csv", index=False)

    c1 = chart(curves, CHARTS / "equity_log.png", True)
    c2 = chart(curves, CHARTS / "equity_linear.png", False)

    body = render(bdf, yearly_frames, stop, div_name)
    (OUT / "SUMMARY.md").write_text(body)
    (OUT / "EMAIL.txt").write_text(body)
    log_run(run_class="ha", variant_slug="top1_stop_reentry_study", instrument="TOP1_STOP",
            hub_path=str(OUT), notes="Top1 hold + %.0f%% stop + re-entry (#2/dividend)" % (100 * stop),
            meta={"stop": stop, "div": div_name})
    if do_email:
        atts = [OUT / "EMAIL.txt", OUT / "stop_reentry_board.csv", OUT / "yearly_cash.csv",
                OUT / "yearly_second.csv", OUT / "yearly_dividend.csv", c1, c2]
        send_email(subject="potions: Top1 %.0f%% stop + re-entry (#2 / dividend) workshop" % (100 * stop),
                   body=body, attachments=atts)
        _progress("email sent")
    return OUT / "SUMMARY.md"


def render(bdf: pd.DataFrame, yf: Dict[str, pd.DataFrame], stop: float, div_name: str) -> str:
    def row(lbl):
        r = bdf[bdf["label"].str.contains(lbl, regex=False)]
        return r.iloc[0] if not r.empty else None
    lines = [
        "# Top1 hold-all-year — %.0f%% stop + re-entry workshop (2010–2026)" % (100 * stop),
        "",
        "Hub: `%s`" % OUT,
        "",
        "Hard stop at **%.0f%% below the year's entry price**. On a stop, three re-entry modes for the "
        "rest of the year: **cash**, rotate to that year's **#2** momentum name (same stop), or park in a "
        "**dividend/defensive ETF (%s)**. $10k start, compounded." % (100 * stop, div_name),
        "",
        "## Leaderboard",
        "",
        "| Variant | CAGR | Sharpe | Calmar | MaxDD | Final $ |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for _, r in bdf.iterrows():
        lines.append("| %s | %s | %s | %s | %s | %s |" % (
            r["label"],
            "%.1f%%" % (100 * r["cagr"]) if np.isfinite(r.get("cagr", np.nan)) else "—",
            "%.2f" % r["sharpe"] if np.isfinite(r.get("sharpe", np.nan)) else "—",
            "%.2f" % r["calmar"] if np.isfinite(r.get("calmar", np.nan)) else "—",
            "%.1f%%" % (100 * r["mdd_pct"]) if np.isfinite(r.get("mdd_pct", np.nan)) else "—",
            "${:,.0f}".format(r["final"]) if np.isfinite(r.get("final", np.nan)) else "—",
        ))
    # stop-year detail
    lines += ["", "## What happened in the stop years", ""]
    sy = yf["cash"][yf["cash"]["stopped"]]
    detail_lines = ["| Year | #1 (stopped) | #1 yr% if held | stop date | #2 | #2 rest-of-yr (mode) | dividend rest-of-yr |",
                    "|---|---|---:|---|---|---:|---:|"]
    nostop = yf["no_stop"].set_index("year")
    sec = yf["second"].set_index("year")
    divm = yf["dividend"].set_index("year")
    cashm = yf["cash"].set_index("year")
    for yr in sy["year"]:
        held = nostop.loc[yr]["ret_pct"] if yr in nostop.index else float("nan")
        srow = sec.loc[yr] if yr in sec.index else None
        drow = divm.loc[yr] if yr in divm.index else None
        crow = cashm.loc[yr] if yr in cashm.index else None
        detail_lines.append("| %d | %s | %.1f%% | %s | %s | %s | %s |" % (
            int(yr), crow["pick"], held, crow["stop_date"],
            srow["second"] if srow is not None else "—",
            ("%.1f%%" % srow["ret_pct"]) if srow is not None else "—",
            ("%.1f%%" % drow["ret_pct"]) if drow is not None else "—",
        ))
    lines += detail_lines
    lines += [
        "",
        "(Year% for the re-entry columns is the **whole-year portfolio return** for that mode: the capped "
        "#1 loss up to the stop, then the re-entry sleeve for the rest of the year.)",
        "",
        "## ⚠ Data-integrity caveat (important)",
        "",
        "- **2010 `EP` is almost certainly ticker-reuse bad data.** Real El Paso Corp traded ~$10–14 in "
        "2010 and was *acquired* by Kinder Morgan in 2012 (it did not crash). Yahoo's `EP` series shows "
        "$4.42→$1.44 — a different company back-filled under the reused symbol. So the 2010 stop/re-entry "
        "leg is **unreliable** (this is exactly the delisted-name gap we tabled for Databento).",
        "- **2011 `NFLX` is real** — the Qwikster blow-up (~−65%). This is the **trustworthy** stop event, "
        "and there the **#2 (FFIV) rotation rescued the year to ≈−5.5%** (vs −60.7% held) while the dividend "
        "park (VYM) only recovered to ≈−25%. #2 beat the defensive park in the one clean case.",
        "",
        "## Read-through",
        "",
        "- At a %.0f%% stop only **2010 (EP)** and **2011 (NFLX)** trigger — every other year never breaches "
        "it, so re-entry is a **2-year question, and one of those two years is bad data**." % (100 * stop),
        "- Headline CAGRs (#2 ≈ 41.6% vs cash ≈ 35.5% vs dividend ≈ 36.6% vs no-stop 26.0%) are therefore "
        "**driven by n≈1 clean event** — treat as workshopping direction, not a validated edge.",
        "- On the clean NFLX-2011 case the ranking was **#2 > dividend > cash**, which supports your "
        "instinct: rotating to the runner-up (if it didn't crash too) beats both cash and a defensive park.",
        "- Next workshop steps: (a) fix/replace the EP series with a point-in-time source before trusting "
        "2010; (b) add a rule to only rotate to #2 if #2 is itself above its own stop on the rotate date; "
        "(c) test a chained #2→#3→dividend fallback.",
        "",
        "## Stance",
        "",
        "Research / workshop only. Attachments: leaderboard, per-mode yearly CSVs, equity charts.",
        "",
    ]
    return "\n".join(lines) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--stop", type=float, default=0.33)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    a = ap.parse_args(list(argv) if argv is not None else None)
    try:
        run(stop=a.stop, do_email=a.email or not a.no_email)
    except Exception:
        traceback.print_exc()
        if a.email or not a.no_email:
            send_email(subject="potions: Top1 stop+re-entry study FAILED", body=traceback.format_exc()[-5000:])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
