"""Weekly Mon–Fri day charts + expectancy for best-N/S prior-opposed books.

Markets: MNQ / MES / YM / NQ / ES / MYM (best lean-sweep N/S book each).

Adds closed-drawdown risked stats (min / max / mean / median) on weekly
closed DD and full-book closed DD.

  PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src \\
    python -m live.prior_opposed_best_ns_weekly_charts --markets mnq,ym,es,mym --email
"""

from __future__ import annotations

import argparse
import csv
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .build_nq_1m_10am_open_sample_charts import plot_candles
from .build_ym_1m_atr_supertrend_sample import compute_supertrend
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .v2b_st_pmc_alignment_study import REPO
from .v2b_strategy_cross_market_replay import _rth_bars, load_1m_by_ny_date_any


NY = "America/New_York"
DOW_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri"]
CROSS_HUB = REPO / "live/state/prior_opposed_best_ns_weekly_charts"


def _resolve_best_book(market: str) -> Tuple[str, Path, Path]:
    """Return (book, state_root, one_m_path) for the best-N/S lean book."""
    market = market.lower()
    # Prefer finished lean sweep SUMMARY rank-1; fall back to known winners.
    sweep_candidates = [
        REPO / ("live/state/%s_prior_opposed_sizing_sweep_through_20261114" % market),
        REPO / ("live/state/%s_prior_opposed_sizing_sweep" % market),
    ]
    book = None
    sweep = None
    for hub in sweep_candidates:
        summary = hub / "SUMMARY.md"
        csv_path = hub / "summary.csv"
        if csv_path.exists():
            with csv_path.open(newline="") as f:
                rows = list(csv.DictReader(f))
            if rows:
                best = max(rows, key=lambda r: float(r["net_over_stress"]))
                book = str(best["book"])
                sweep = hub
                break
        if summary.exists():
            # parse first ranked `book` in table
            for line in summary.read_text(encoding="utf-8").splitlines():
                if line.startswith("| 1 |"):
                    parts = [p.strip() for p in line.split("|")]
                    # | 1 | `S_x_y_z` | ...
                    raw = parts[2].strip("` ") if len(parts) > 2 else ""
                    if raw.startswith("S_"):
                        book = raw
                        sweep = hub
                        break
            if book:
                break

    defaults = {
        "mnq": ("S_3_1_1", REPO / "live/state/mnq_prior_opposed_sizing_sweep_through_20261114"),
        "mym": ("S_5_0_0", REPO / "live/state/mym_prior_opposed_sizing_sweep"),
        "ym": ("S_0_5_0", REPO / "live/state/ym_prior_opposed_sizing_sweep"),
        "es": ("S_0_5_0", REPO / "live/state/es_prior_opposed_sizing_sweep"),
        "mes": ("S_0_5_0", REPO / "live/state/mes_prior_opposed_sizing_sweep"),
        "nq": ("S_1_1_3", REPO / "live/state/nq_prior_opposed_sizing_sweep_through_20261114"),
    }
    if book is None:
        book, sweep = defaults[market]

    # State root for the book
    state = sweep / "books" / book / "states" / ("%s_v2b_prior_opposed_stpmc_only_%s" % (market, book))
    if not (state / "unit_trades.csv").exists():
        # Promote seed may live only under promote hub for S_1_1_3
        alt = REPO / (
            "live/state/%s_v2b_prior_opposed_stpmc_resting_limit_through_20261114/states/%s_v2b_prior_opposed_stpmc_only_%s"
            % (market, market, book)
        )
        if (alt / "unit_trades.csv").exists():
            state = alt
        else:
            alt2 = REPO / (
                "live/state/%s_v2b_prior_opposed_stpmc_resting_limit/states/%s_v2b_prior_opposed_stpmc_only_%s"
                % (market, market, book)
            )
            if (alt2 / "unit_trades.csv").exists():
                state = alt2

    one_m = {
        "mnq": REPO / "mnq/raw/mnq_1m_20210304_20261114.csv",
        "nq": REPO / "nq/raw/nq_front_1m_20100606_20261114.csv",
        "ym": REPO / "ym/raw/ym_front_1m_latest.csv",
        "mym": REPO / "mym/raw/mym_front_1m_latest.csv",
        "es": REPO / "es/raw/es_front_1m_20100606_20261124.csv",
        "mes": REPO / "mes/raw/mes_front_1m_20190505_20261124.csv",
    }[market]
    return book, state, one_m


@dataclass(frozen=True)
class Campaign:
    trade_id: str
    side: str
    entry_ts: pd.Timestamp
    entry_price: float
    exit_ts: pd.Timestamp
    exit_price: float
    exit_reason: str
    units: int
    net_usd: float
    session: date
    week_mon: date
    week_key: str


def _monday(ts: pd.Timestamp) -> date:
    t = pd.Timestamp(ts).tz_convert(NY)
    return (t - pd.Timedelta(days=int(t.weekday()))).date()


def _week_key(monday: date) -> str:
    iso = pd.Timestamp(monday).isocalendar()
    if hasattr(iso, "year"):
        year, week = int(iso.year), int(iso.week)
    else:
        year, week = int(iso[0]), int(iso[1])
    return "%04d-W%02d" % (year, week)


def load_campaigns(unit_trades: Path) -> List[Campaign]:
    ut = pd.read_csv(unit_trades)
    ut["entry_ts"] = pd.to_datetime(ut["entry_ts"], utc=True).dt.tz_convert(NY)
    ut["exit_ts"] = pd.to_datetime(ut["exit_ts"], utc=True).dt.tz_convert(NY)
    ut["net_usd"] = pd.to_numeric(ut["net_usd"], errors="coerce").fillna(0.0)
    out: List[Campaign] = []
    for trade_id, g in ut.groupby("trade_id"):
        g = g.sort_values("entry_ts")
        entry = g.iloc[0]
        exit_row = g.loc[g["exit_ts"].idxmax()]
        et = pd.Timestamp(entry["entry_ts"])
        monday = _monday(et)
        side = str(entry["direction"]).lower()
        if side.startswith("l"):
            side = "long"
        elif side.startswith("s"):
            side = "short"
        out.append(
            Campaign(
                trade_id=str(trade_id),
                side=side,
                entry_ts=et,
                entry_price=float(entry["entry_price"]),
                exit_ts=pd.Timestamp(exit_row["exit_ts"]),
                exit_price=float(exit_row["exit_price"]),
                exit_reason=str(exit_row["exit_reason"]),
                units=int(len(g)),
                net_usd=float(g["net_usd"].sum()),
                session=et.date(),
                week_mon=monday,
                week_key=_week_key(monday),
            )
        )
    out.sort(key=lambda c: c.entry_ts)
    return out


def _st_cols(df: pd.DataFrame) -> Tuple[Optional[str], Optional[str]]:
    st_col = "supertrend" if "supertrend" in df.columns else None
    dir_col = None
    for cand in ("supertrend_dir", "supertrend_trend", "st_dir"):
        if cand in df.columns:
            dir_col = cand
            break
    return st_col, dir_col


def _campaigns_for_session(campaigns: Sequence[Campaign], session: date) -> List[Campaign]:
    return [c for c in campaigns if c.session == session]


def plot_session_chart(
    rth: pd.DataFrame,
    session: date,
    campaigns: Sequence[Campaign],
    out_png: Path,
    *,
    hub: Path,
    market: str,
    book: str,
    week_key: str,
    dow: str,
) -> Dict[str, object]:
    fig, (ax, vol_ax) = plt.subplots(
        2, 1, figsize=(18, 8.5), sharex=True, gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04}
    )
    day = rth.copy()
    st_col, dir_col = _st_cols(day)
    if st_col is None:
        st = compute_supertrend(day, atr_len=10, multiplier=3.0)
        day = day.join(st[[c for c in st.columns if c not in day.columns]], how="left")
        st_col, dir_col = _st_cols(day)
    plot_candles(ax, day, width_days=(1 / (24 * 60)) * 0.72)
    if st_col is not None and dir_col is not None:
        ax.step(day.index, day[st_col].where(day[dir_col] == 1), where="post", color="#009c5b", lw=1.35, label="ST bull", zorder=5)
        ax.step(day.index, day[st_col].where(day[dir_col] == -1), where="post", color="#d62728", lw=1.35, label="ST bear", zorder=5)

    day_net = 0.0
    for c in campaigns:
        color = "#006dce" if c.side == "long" else "#7b3fb2"
        ax.scatter([c.entry_ts], [c.entry_price], marker="^" if c.side == "long" else "v", s=115, color=color, zorder=11)
        ax.scatter([c.exit_ts], [c.exit_price], marker="x", s=90, color=color, zorder=11)
        ax.plot([c.entry_ts, c.exit_ts], [c.entry_price, c.exit_price], color=color, linewidth=1.2, alpha=0.8, zorder=9)
        ax.annotate(
            "%d %s $%.0f\n%s" % (c.units, c.side, c.net_usd, c.exit_reason),
            xy=(c.entry_ts, c.entry_price),
            xytext=(8, 22 if c.side == "long" else -28),
            textcoords="offset points",
            fontsize=8,
            weight="bold",
            color=color,
            arrowprops={"arrowstyle": "->", "color": color, "lw": 0.8},
            zorder=12,
        )
        day_net += float(c.net_usd)
    if campaigns:
        ax.scatter([], [], marker="^", s=90, color="#006dce", label="Long entry")
        ax.scatter([], [], marker="v", s=90, color="#7b3fb2", label="Short entry")
        ax.scatter([], [], marker="x", s=70, color="#333333", label="Exit")
    ax.axvline(day.index[0], color="#0057b8", ls="--", lw=0.9, alpha=0.55)
    ax.axvline(day.index[-1], color="#333333", ls="--", lw=0.9, alpha=0.55)
    colors = np.where(day["close"].values >= day["open"].values, "#168a5a", "#c43d3d")
    vol_ax.bar(day.index, day["volume"], width=(1 / (24 * 60)) * 0.72, color=colors, alpha=0.45)
    vol_ax.xaxis.set_major_locator(mdates.MinuteLocator(byminute=[30, 0], tz=day.index.tz))
    vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=day.index.tz))
    for lab in vol_ax.get_xticklabels():
        lab.set_rotation(90)
        lab.set_fontsize(7)
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    ax.legend(loc="upper left", fontsize=8)
    ax.set_title(
        "%s prior-opposed %s  ·  %s %s (%s)  ·  %d trade(s) net $%s"
        % (market.upper(), book, week_key, dow, session.isoformat(), len(campaigns), "{:,.0f}".format(day_net)),
        fontsize=12,
    )
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=135, bbox_inches="tight")
    plt.close(fig)
    return {
        "session": session.isoformat(),
        "dow": dow,
        "trades": len(campaigns),
        "net_usd": round(day_net, 2),
        "chart": str(out_png.relative_to(hub)),
    }


def _week_metrics_from_campaigns(
    week_key: str,
    week_mon: date,
    camps: Sequence[Campaign],
    equity: Optional[pd.DataFrame],
) -> Dict[str, object]:
    nets = np.array([c.net_usd for c in camps], dtype=float)
    wins = int((nets > 0).sum())
    losses = int((nets < 0).sum())
    net = float(nets.sum()) if len(nets) else 0.0
    gross_win = float(nets[nets > 0].sum()) if wins else 0.0
    gross_loss = float((-nets[nets < 0]).sum()) if losses else 0.0
    pf = (gross_win / gross_loss) if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)
    cum = np.cumsum(nets) if len(nets) else np.array([0.0])
    peak = np.maximum.accumulate(cum)
    dd = cum - peak
    closed_dd = float(dd.min()) if len(dd) else 0.0
    stress_dd = closed_dd
    if equity is not None and not equity.empty:
        mask = (equity["session_date"] >= week_mon) & (equity["session_date"] <= week_mon + timedelta(days=4))
        w = equity.loc[mask]
        if not w.empty and "intrabar_stress_equity_usd" in w.columns:
            eq = w["intrabar_stress_equity_usd"].astype(float)
            stress_dd = float(eq.min() - w["close_equity_usd"].astype(float).max())
            if stress_dd > 0:
                stress_dd = 0.0
    ns = (net / abs(stress_dd)) if stress_dd < 0 else (0.0 if net == 0 else float("inf"))
    return {
        "week_key": week_key,
        "week_monday": week_mon.isoformat(),
        "campaigns": len(camps),
        "units": int(sum(c.units for c in camps)),
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round(100.0 * wins / len(camps), 2) if camps else 0.0,
        "net_usd": round(net, 2),
        "closed_dd_usd": round(closed_dd, 2),
        "closed_dd_risked_usd": round(abs(closed_dd), 2),
        "stress_dd_usd": round(float(stress_dd), 2),
        "net_over_stress": round(float(ns), 3) if np.isfinite(ns) else None,
        "calmar_week": round(float(ns), 3) if np.isfinite(ns) else None,
        "profit_factor": round(float(pf), 3) if np.isfinite(pf) else None,
        "avg_trade_usd": round(net / len(camps), 2) if camps else 0.0,
        "longs": int(sum(1 for c in camps if c.side == "long")),
        "shorts": int(sum(1 for c in camps if c.side == "short")),
    }


def _bootstrap_mean_ci(x: np.ndarray, *, n: int = 5000, seed: int = 7) -> Tuple[float, float, float]:
    rng = np.random.default_rng(seed)
    if len(x) == 0:
        return 0.0, 0.0, 0.0
    means = np.empty(n, dtype=float)
    for i in range(n):
        means[i] = float(rng.choice(x, size=len(x), replace=True).mean())
    lo, hi = np.quantile(means, [0.025, 0.975])
    return float(x.mean()), float(lo), float(hi)


def _dd_stats(series: pd.Series) -> Dict[str, float]:
    x = series.astype(float).to_numpy()
    if len(x) == 0:
        return {"min": 0.0, "max": 0.0, "mean": 0.0, "median": 0.0}
    return {
        "min": float(np.min(x)),
        "max": float(np.max(x)),
        "mean": float(np.mean(x)),
        "median": float(np.median(x)),
    }


def write_expectancy(week_df: pd.DataFrame, hub: Path, *, market: str, book: str, full_closed_dd: Optional[float]) -> Path:
    nets = week_df["net_usd"].astype(float).to_numpy()
    mean, lo, hi = _bootstrap_mean_ci(nets)
    pos = float((nets > 0).mean()) if len(nets) else 0.0
    med = float(np.median(nets)) if len(nets) else 0.0
    std = float(nets.std(ddof=1)) if len(nets) > 1 else 0.0
    sharpe_w = (mean / std) if std > 0 else 0.0

    closed = week_df["closed_dd_usd"].astype(float)
    risked = week_df["closed_dd_risked_usd"].astype(float) if "closed_dd_risked_usd" in week_df.columns else closed.abs()
    st_closed = _dd_stats(closed)
    st_risked = _dd_stats(risked)
    risked_nz = risked[risked > 0]
    st_risked_nz = _dd_stats(risked_nz)

    week_df = week_df.copy()
    week_df["iso_week"] = week_df["week_key"].str.split("-W").str[1].astype(int)
    by_woy = (
        week_df.groupby("iso_week")
        .agg(n_years=("net_usd", "count"), mean_net=("net_usd", "mean"), win_week_pct=("net_usd", lambda s: 100.0 * float((s > 0).mean())))
        .reset_index()
        .sort_values("iso_week")
    )
    by_woy.to_csv(hub / "expectancy_by_iso_week.csv", index=False)

    lines = [
        "# %s prior-opposed `%s` — weekly expectancy" % (market.upper(), book),
        "",
        "Campaigns attributed to the **ISO week of entry**. Charts: Mon–Fri RTH 1m packs under `weeks/`.",
        "",
        "## Unconditional week expectancy",
        "",
        "| Metric | Value |",
        "|---|---:|",
        "| Weeks with ≥1 campaign | %d |" % len(nets),
        "| Mean week net (expectancy) | **$%.2f** |" % mean,
        "| 95%% bootstrap CI | $%.2f … $%.2f |" % (lo, hi),
        "| Median week net | $%.2f |" % med,
        "| Std (week) | $%.2f |" % std,
        "| Win-week rate | **%.1f%%** |" % (100.0 * pos),
        "| Weekly Sharpe (mean/std) | %.2f |" % sharpe_w,
        "",
        "## Closed drawdown risked (weekly)",
        "",
        "Within each traded week, closed DD is the peak-to-trough of the campaign equity path (entry order).",
        "**Amount risked** = `|closed_dd|`.",
        "",
        "| Stat | Closed DD (signed) | Amount risked (|DD|) |",
        "|---|---:|---:|",
        "| Min | $%.2f | $%.2f |" % (st_closed["min"], st_risked["min"]),
        "| Max | $%.2f | $%.2f |" % (st_closed["max"], st_risked["max"]),
        "| Mean | $%.2f | **$%.2f** |" % (st_closed["mean"], st_risked["mean"]),
        "| Median | $%.2f | **$%.2f** |" % (st_closed["median"], st_risked["median"]),
        "",
        "Among weeks with closed DD < 0 (n=%d): |DD| min/max/mean/median = "
        "$%.0f / $%.0f / $%.0f / $%.0f."
        % (
            int(len(risked_nz)),
            st_risked_nz["min"],
            st_risked_nz["max"],
            st_risked_nz["mean"],
            st_risked_nz["median"],
        ),
        "",
    ]
    if full_closed_dd is not None:
        lines.extend(
            [
                "Full-book closed DD (broker summary): **$%.2f** (risked $%.2f)."
                % (float(full_closed_dd), abs(float(full_closed_dd))),
                "",
            ]
        )
    lines.extend(
        [
            "### Reading",
            "",
            "- Any given traded week: expect about **$%.0f** net, ~%.0f%% green weeks."
            % (mean, 100.0 * pos),
            "- All weeks mean |DD| risked **$%.0f** (median **$%.0f**, often $0 when the week never dips)."
            % (st_risked["mean"], st_risked["median"]),
            "- Conditional on a week drawdown: median |DD| **$%.0f**, mean **$%.0f**."
            % (st_risked_nz["median"], st_risked_nz["mean"]),
            "",
        ]
    )
    path = hub / "EXPECTANCY.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    # machine-readable risk summary
    pd.DataFrame(
        [
            {
                "market": market,
                "book": book,
                "n_weeks": len(nets),
                "mean_week_net": mean,
                "ci_lo": lo,
                "ci_hi": hi,
                "win_week_pct": 100.0 * pos,
                "closed_dd_min": st_closed["min"],
                "closed_dd_max": st_closed["max"],
                "closed_dd_mean": st_closed["mean"],
                "closed_dd_median": st_closed["median"],
                "risked_min": st_risked["min"],
                "risked_max": st_risked["max"],
                "risked_mean": st_risked["mean"],
                "risked_median": st_risked["median"],
                "risked_nz_n": int(len(risked_nz)),
                "risked_nz_min": st_risked_nz["min"],
                "risked_nz_max": st_risked_nz["max"],
                "risked_nz_mean": st_risked_nz["mean"],
                "risked_nz_median": st_risked_nz["median"],
                "full_book_closed_dd": full_closed_dd,
            }
        ]
    ).to_csv(hub / "risk_summary.csv", index=False)
    return path


def _render_week_worker(payload: Dict[str, object]) -> Dict[str, object]:
    week_key = str(payload["week_key"])
    week_mon = date.fromisoformat(str(payload["week_mon"]))
    week_dir = Path(str(payload["week_dir"]))
    hub = Path(str(payload["hub"]))
    market = str(payload["market"])
    book = str(payload["book"])
    campaigns = [
        Campaign(
            trade_id=str(c["trade_id"]),
            side=str(c["side"]),
            entry_ts=pd.Timestamp(c["entry_ts"]),
            entry_price=float(c["entry_price"]),
            exit_ts=pd.Timestamp(c["exit_ts"]),
            exit_price=float(c["exit_price"]),
            exit_reason=str(c["exit_reason"]),
            units=int(c["units"]),
            net_usd=float(c["net_usd"]),
            session=date.fromisoformat(str(c["session"])),
            week_mon=week_mon,
            week_key=week_key,
        )
        for c in payload["campaigns"]
    ]
    day_rows: List[Dict[str, object]] = []
    for i, dow in enumerate(DOW_NAMES):
        session = week_mon + timedelta(days=i)
        frame = payload["session_frames"].get(session.isoformat())
        out_png = week_dir / ("%02d_%s_%s.png" % (i + 1, dow, session.isoformat()))
        if not frame:
            day_rows.append(
                {
                    "session": session.isoformat(),
                    "dow": dow,
                    "trades": len(_campaigns_for_session(campaigns, session)),
                    "net_usd": round(sum(c.net_usd for c in _campaigns_for_session(campaigns, session)), 2),
                    "chart": "",
                    "note": "no_rth_bars",
                }
            )
            continue
        rth = pd.DataFrame(frame)
        rth["ts"] = pd.to_datetime(rth["ts"], utc=True).dt.tz_convert(NY)
        rth = rth.set_index("ts").sort_index()
        for col in ("open", "high", "low", "close", "volume"):
            rth[col] = pd.to_numeric(rth[col], errors="coerce")
        if "supertrend" in rth.columns:
            rth["supertrend"] = pd.to_numeric(rth["supertrend"], errors="coerce")
        if "supertrend_dir" in rth.columns:
            rth["supertrend_dir"] = pd.to_numeric(rth["supertrend_dir"], errors="coerce")
        row = plot_session_chart(
            rth,
            session,
            _campaigns_for_session(campaigns, session),
            out_png,
            hub=hub,
            market=market,
            book=book,
            week_key=week_key,
            dow=dow,
        )
        day_rows.append(row)
    pd.DataFrame(day_rows).to_csv(week_dir / "day_manifest.csv", index=False)
    week_net = float(sum(c.net_usd for c in campaigns))
    lines = [
        "# %s — %s prior-opposed `%s`" % (week_key, market.upper(), book),
        "",
        "Week Monday: **%s**. Campaigns: **%d**. Net: **$%.2f**."
        % (week_mon.isoformat(), len(campaigns), week_net),
        "",
        "| Day | Session | Trades | Net | Chart |",
        "|---|---|---:|---:|---|",
    ]
    for r in day_rows:
        lines.append(
            "| %s | %s | %s | $%s | %s |"
            % (r["dow"], r["session"], r["trades"], r["net_usd"], r.get("chart") or r.get("note") or "")
        )
    (week_dir / "WEEK.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"week_key": week_key, "charts": sum(1 for r in day_rows if r.get("chart"))}


def run_market(
    market: str,
    *,
    workers: int = 4,
    max_weeks: Optional[int] = None,
    skip_charts: bool = False,
    email: bool = False,
) -> Path:
    book, state, one_m = _resolve_best_book(market)
    if not (state / "unit_trades.csv").exists():
        raise FileNotFoundError("missing unit_trades for %s %s: %s" % (market, book, state))
    if not one_m.exists():
        raise FileNotFoundError(one_m)

    hub = REPO / ("live/state/%s_prior_opposed_%s_weekly_charts" % (market, book.lower()))
    # Keep MYM prior hub name for continuity
    if market == "mym" and book == "S_5_0_0":
        hub = REPO / "live/state/mym_prior_opposed_s500_weekly_charts"
    hub.mkdir(parents=True, exist_ok=True)
    weeks_root = hub / "weeks"
    weeks_root.mkdir(parents=True, exist_ok=True)

    rid = begin_run(
        run_class="other",
        variant_slug="%s_prior_opposed_%s_weekly_charts" % (market, book.lower()),
        instrument=market.upper(),
        hub_path=hub,
        notes="weekly charts+expectancy+closed-DD risk stats",
        meta={"book": book, "market": market},
    )
    try:
        print("[%s] book=%s state=%s" % (market, book, state), flush=True)
        campaigns = load_campaigns(state / "unit_trades.csv")
        print("[%s] %d campaigns" % (market, len(campaigns)), flush=True)

        full_closed_dd = None
        summary = state.parent.parent / "summary.csv" if "books" in str(state) else state.parent / "summary.csv"
        # Prefer book summary next to states
        for cand in [
            state.parent.parent / "summary.csv",  # books/S_x/summary.csv
            state.parent / "summary.csv",
        ]:
            if cand.exists():
                with cand.open(newline="") as f:
                    row = next(csv.DictReader(f))
                full_closed_dd = float(row.get("closed_dd_usd", 0.0))
                break

        equity = None
        eq_path = state / "equity_curve.csv"
        if eq_path.exists():
            equity = pd.read_csv(eq_path)
            equity["ts"] = pd.to_datetime(equity["ts"], utc=True).dt.tz_convert(NY)
            equity["session_date"] = equity["ts"].dt.date

        by_week: Dict[str, List[Campaign]] = {}
        week_mon_map: Dict[str, date] = {}
        for c in campaigns:
            by_week.setdefault(c.week_key, []).append(c)
            week_mon_map[c.week_key] = c.week_mon
        week_keys = sorted(by_week.keys(), key=lambda k: week_mon_map[k])
        if max_weeks is not None:
            week_keys = week_keys[: int(max_weeks)]

        week_metric_rows = [
            _week_metrics_from_campaigns(wk, week_mon_map[wk], by_week[wk], equity) for wk in week_keys
        ]

        if not skip_charts:
            print("[%s] loading 1m %s …" % (market, one_m.name), flush=True)
            gby = load_1m_by_ny_date_any(one_m.resolve(), market)

            def _payload_for_week(wk: str) -> Dict[str, object]:
                monday = week_mon_map[wk]
                camps = by_week[wk]
                week_dir = weeks_root / wk
                week_dir.mkdir(parents=True, exist_ok=True)
                session_frames: Dict[str, List[Dict[str, object]]] = {}
                for i in range(5):
                    session = monday + timedelta(days=i)
                    raw = gby.get(session)
                    rth = _rth_bars(raw, session) if raw is not None else pd.DataFrame()
                    if rth is None or rth.empty:
                        continue
                    df = rth.copy()
                    st_col, dir_col = _st_cols(df)
                    if st_col is None:
                        try:
                            st = compute_supertrend(df, atr_len=10, multiplier=3.0)
                            df = df.join(st[[c for c in st.columns if c not in df.columns]], how="left")
                            st_col, dir_col = _st_cols(df)
                        except Exception:
                            st_col, dir_col = None, None
                    recs = []
                    for ts, row in df.iterrows():
                        rec = {
                            "ts": pd.Timestamp(ts).isoformat(),
                            "open": float(row["open"]),
                            "high": float(row["high"]),
                            "low": float(row["low"]),
                            "close": float(row["close"]),
                            "volume": float(row.get("volume", 0.0)),
                        }
                        if st_col is not None:
                            rec["supertrend"] = float(row[st_col]) if pd.notna(row[st_col]) else None
                        if dir_col is not None:
                            rec["supertrend_dir"] = int(row[dir_col]) if pd.notna(row[dir_col]) else None
                        recs.append(rec)
                    session_frames[session.isoformat()] = recs
                return {
                    "week_key": wk,
                    "week_mon": monday.isoformat(),
                    "week_dir": str(week_dir),
                    "hub": str(hub),
                    "market": market,
                    "book": book,
                    "campaigns": [
                        {
                            "trade_id": c.trade_id,
                            "side": c.side,
                            "entry_ts": c.entry_ts.isoformat(),
                            "entry_price": c.entry_price,
                            "exit_ts": c.exit_ts.isoformat(),
                            "exit_price": c.exit_price,
                            "exit_reason": c.exit_reason,
                            "units": c.units,
                            "net_usd": c.net_usd,
                            "session": c.session.isoformat(),
                        }
                        for c in camps
                    ],
                    "session_frames": session_frames,
                }

            workers_n = max(1, int(workers))
            batch_size = max(4, workers_n * 2)
            done = 0
            for start in range(0, len(week_keys), batch_size):
                batch = week_keys[start : start + batch_size]
                payloads = [_payload_for_week(wk) for wk in batch]
                if workers_n == 1 or len(payloads) <= 1:
                    for p in payloads:
                        _render_week_worker(p)
                        done += 1
                        if done % 10 == 0 or done == len(week_keys):
                            print("[%s] charted %d/%d" % (market, done, len(week_keys)), flush=True)
                else:
                    with ProcessPoolExecutor(max_workers=workers_n) as pool:
                        futs = [pool.submit(_render_week_worker, p) for p in payloads]
                        for fut in as_completed(futs):
                            fut.result()
                            done += 1
                            if done % 10 == 0 or done == len(week_keys):
                                print("[%s] charted %d/%d" % (market, done, len(week_keys)), flush=True)

        week_df = pd.DataFrame(week_metric_rows).sort_values("week_monday")
        week_df["equity_usd"] = week_df["net_usd"].astype(float).cumsum()
        peak = week_df["equity_usd"].cummax()
        week_df["equity_dd_usd"] = week_df["equity_usd"] - peak
        week_df.to_csv(hub / "week_metrics.csv", index=False)
        exp_path = write_expectancy(week_df, hub, market=market, book=book, full_closed_dd=full_closed_dd)

        mean_net = float(week_df["net_usd"].mean()) if len(week_df) else 0.0
        pos = float((week_df["net_usd"] > 0).mean()) if len(week_df) else 0.0
        risked = week_df["closed_dd_risked_usd"].astype(float)
        lines = [
            "# %s prior-opposed `%s` weekly day charts" % (market.upper(), book),
            "",
            "Best N/S lean book. Each traded ISO week folder has **5** Mon–Fri RTH 1m charts.",
            "",
            "| Weeks | Campaigns | Total net | Mean week | Win-week % | Median |DD| risked | Mean |DD| risked |",
            "|---:|---:|---:|---:|---:|---:|---:|",
            "| %d | %d | $%.2f | $%.2f | %.1f%% | $%.2f | $%.2f |"
            % (
                len(week_df),
                int(week_df["campaigns"].sum()),
                float(week_df["net_usd"].sum()),
                mean_net,
                100.0 * pos,
                float(risked.median()) if len(risked) else 0.0,
                float(risked.mean()) if len(risked) else 0.0,
            ),
            "",
            "- State: `%s`" % state.relative_to(REPO),
            "- [`week_metrics.csv`](week_metrics.csv) · [`EXPECTANCY.md`](EXPECTANCY.md) · [`risk_summary.csv`](risk_summary.csv)",
            "",
        ]
        (hub / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (hub / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        email_body = "\n".join(
            [
                "%s prior-opposed %s weekly charts + expectancy complete." % (market.upper(), book),
                "Hub: %s" % hub,
                "Weeks: %d | Campaigns: %d | Mean week: $%.2f | Win-week: %.1f%%"
                % (len(week_df), int(week_df["campaigns"].sum()), mean_net, 100.0 * pos),
                "Closed |DD| risked — min/max/mean/median: $%.0f / $%.0f / $%.0f / $%.0f"
                % (
                    float(risked.min()) if len(risked) else 0.0,
                    float(risked.max()) if len(risked) else 0.0,
                    float(risked.mean()) if len(risked) else 0.0,
                    float(risked.median()) if len(risked) else 0.0,
                ),
                "Expectancy: %s" % exp_path,
            ]
        )
        (hub / "EMAIL.txt").write_text(email_body + "\n", encoding="utf-8")
        complete_run(
            rid,
            hub_path=hub,
            net_usd=float(week_df["net_usd"].sum()),
            trades=int(week_df["campaigns"].sum()),
            notes="mean_week=%.2f risked_median=%.2f" % (mean_net, float(risked.median()) if len(risked) else 0.0),
            meta={"book": book, "n_weeks": len(week_df), "mean_week_net": mean_net},
        )
        if email:
            send_email(
                subject="potions: %s %s weekly charts (mean week $%.0f)" % (market.upper(), book, mean_net),
                body=email_body + "\n",
            )
        print("[%s] wrote %s" % (market, hub / "INDEX.md"), flush=True)
        return hub
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        err = traceback.format_exc()
        (hub / "FAILED.txt").write_text(err, encoding="utf-8")
        if email:
            send_email(subject="potions: %s weekly charts FAILED" % market, body=err[-4000:])
        raise


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--markets", default="mnq,mes,ym,nq,es,mym")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--max-weeks", type=int, default=None)
    ap.add_argument("--skip-charts", action="store_true", help="Metrics/expectancy only.")
    ap.add_argument("--email", action="store_true")
    args = ap.parse_args(argv)
    markets = [m.strip().lower() for m in str(args.markets).split(",") if m.strip()]
    CROSS_HUB.mkdir(parents=True, exist_ok=True)
    rows = []
    for market in markets:
        hub = run_market(
            market,
            workers=int(args.workers),
            max_weeks=args.max_weeks,
            skip_charts=bool(args.skip_charts),
            email=bool(args.email),
        )
        risk = hub / "risk_summary.csv"
        if risk.exists():
            rows.append(pd.read_csv(risk).iloc[0].to_dict())
    if rows:
        cross = pd.DataFrame(rows)
        cross.to_csv(CROSS_HUB / "cross_market_risk_summary.csv", index=False)
        lines = [
            "# Prior-opposed best-N/S weekly expectancy (cross-market)",
            "",
            "| Market | Book | Weeks | Mean week | Win-week % | |DD| min | |DD| max | |DD| mean | |DD| median | Full closed DD |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for _, r in cross.iterrows():
            lines.append(
                "| %s | `%s` | %d | $%.2f | %.1f | $%.0f | $%.0f | $%.0f | $%.0f | $%.0f |"
                % (
                    str(r["market"]).upper(),
                    r["book"],
                    int(r["n_weeks"]),
                    float(r["mean_week_net"]),
                    float(r["win_week_pct"]),
                    float(r["risked_min"]),
                    float(r["risked_max"]),
                    float(r["risked_mean"]),
                    float(r["risked_median"]),
                    abs(float(r["full_book_closed_dd"])) if pd.notna(r["full_book_closed_dd"]) else 0.0,
                )
            )
        body = "\n".join(lines) + "\n"
        (CROSS_HUB / "SUMMARY.md").write_text(body, encoding="utf-8")
        (CROSS_HUB / "EMAIL.txt").write_text(body, encoding="utf-8")
        if args.email:
            send_email(subject="potions: prior-opposed best-N/S weekly charts cross-market", body=body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
