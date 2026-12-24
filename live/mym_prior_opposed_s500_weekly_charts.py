"""MYM prior-opposed S_5_0_0 — weekly Mon–Fri day charts + week expectancy.

Promote/best N/S book from the lean sizing sweep (Pure TP1, N/S 9.93).

Layout per traded ISO week::

  live/state/mym_prior_opposed_s500_weekly_charts/weeks/YYYY-Www/
    01_Mon_YYYY-MM-DD.png … 05_Fri_YYYY-MM-DD.png
    WEEK.md
    day_manifest.csv

Hub also writes ``week_metrics.csv``, ``EXPECTANCY.md``, ``INDEX.md``.

  PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src \\
    python -m live.mym_prior_opposed_s500_weekly_charts --email
"""

from __future__ import annotations

import argparse
import json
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
BOOK = "S_5_0_0"
STATE = (
    REPO
    / "live/state/mym_prior_opposed_sizing_sweep/books/S_5_0_0/states"
    / "mym_v2b_prior_opposed_stpmc_only_S_5_0_0"
)
HUB = REPO / "live/state/mym_prior_opposed_s500_weekly_charts"
MYM_1M = REPO / "mym/raw/mym_front_1m_latest.csv"
DOW_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri"]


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
    # py3.8/pandas: tuple (year, week, weekday); newer: named tuple with .year/.week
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


def _campaigns_for_session(campaigns: Sequence[Campaign], session: date) -> List[Campaign]:
    return [c for c in campaigns if c.session == session]


def _st_cols(df: pd.DataFrame) -> Tuple[Optional[str], Optional[str]]:
    st_col = "supertrend" if "supertrend" in df.columns else None
    dir_col = None
    for cand in ("supertrend_dir", "supertrend_trend", "st_dir"):
        if cand in df.columns:
            dir_col = cand
            break
    return st_col, dir_col


def plot_session_chart(
    rth: pd.DataFrame,
    session: date,
    campaigns: Sequence[Campaign],
    out_png: Path,
    *,
    week_key: str,
    dow: str,
) -> Dict[str, object]:
    fig, (ax, vol_ax) = plt.subplots(
        2,
        1,
        figsize=(18, 8.5),
        sharex=True,
        gridspec_kw={"height_ratios": [4, 1], "hspace": 0.04},
    )
    day = rth.copy()
    st_col, dir_col = _st_cols(day)
    if st_col is None:
        st = compute_supertrend(day, atr_len=10, multiplier=3.0)
        day = day.join(st[[c for c in st.columns if c not in day.columns]], how="left")
        st_col, dir_col = _st_cols(day)
    plot_candles(ax, day, width_days=(1 / (24 * 60)) * 0.72)
    if st_col is not None and dir_col is not None:
        bull = day[st_col].where(day[dir_col] == 1)
        bear = day[st_col].where(day[dir_col] == -1)
        ax.step(day.index, bull, where="post", color="#009c5b", lw=1.35, label="ST bull", zorder=5)
        ax.step(day.index, bear, where="post", color="#d62728", lw=1.35, label="ST bear", zorder=5)

    day_net = 0.0
    for c in campaigns:
        color = "#006dce" if c.side == "long" else "#7b3fb2"
        ax.scatter(
            [c.entry_ts],
            [c.entry_price],
            marker="^" if c.side == "long" else "v",
            s=115,
            color=color,
            zorder=11,
        )
        ax.scatter([c.exit_ts], [c.exit_price], marker="x", s=90, color=color, zorder=11)
        ax.plot(
            [c.entry_ts, c.exit_ts],
            [c.entry_price, c.exit_price],
            color=color,
            linewidth=1.2,
            alpha=0.8,
            zorder=9,
        )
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
        "MYM prior-opposed %s  ·  %s %s (%s)  ·  %d trade(s) net $%s"
        % (BOOK, week_key, dow, session.isoformat(), len(campaigns), "{:,.0f}".format(day_net)),
        fontsize=12,
    )
    vol_ax.set_ylabel("Vol", fontsize=8)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=135, bbox_inches="tight")
    plt.close(fig)
    return {
        "session": session.isoformat(),
        "dow": dow,
        "trades": len(campaigns),
        "net_usd": round(day_net, 2),
        "chart": str(out_png.relative_to(HUB)),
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
    # Closed equity path within the week's campaigns (entry-order).
    cum = np.cumsum(nets) if len(nets) else np.array([0.0])
    peak = np.maximum.accumulate(cum)
    dd = cum - peak
    closed_dd = float(dd.min()) if len(dd) else 0.0
    # Stress from broker equity curve timestamps in the week window when available.
    stress_dd = closed_dd
    week_end = week_mon + timedelta(days=5)  # Sat 00:00 exclusive Fri
    if equity is not None and not equity.empty:
        mask = (equity["session_date"] >= week_mon) & (equity["session_date"] <= week_mon + timedelta(days=4))
        w = equity.loc[mask]
        if not w.empty:
            # Peak-to-trough on intrabar stress equity inside the week.
            eq = w["intrabar_stress_equity_usd"].astype(float)
            start = float(w["close_equity_usd"].iloc[0])
            # Relative drawdown vs week start equity (using stress equity series).
            rel = eq - float(eq.iloc[0])
            stress_dd = float(rel.min()) if len(rel) else closed_dd
            # Prefer broker close_dd delta if deeper.
            if "intrabar_stress_dd_usd" in w.columns:
                # Global curve DD is cumulative; week-local: min stress equity - max close equity in week
                stress_dd = float(eq.min() - w["close_equity_usd"].astype(float).max())
                if stress_dd > 0:
                    stress_dd = 0.0
    ns = (net / abs(stress_dd)) if stress_dd < 0 else (0.0 if net == 0 else float("inf"))
    # Week Calmar proxy: week_net / abs(week_stress) — same as N/S for a 1-week window.
    calmar_week = ns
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
        "stress_dd_usd": round(float(stress_dd), 2),
        "net_over_stress": round(float(ns), 3) if np.isfinite(ns) else None,
        "calmar_week": round(float(calmar_week), 3) if np.isfinite(calmar_week) else None,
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
        sample = rng.choice(x, size=len(x), replace=True)
        means[i] = float(sample.mean())
    lo, hi = np.quantile(means, [0.025, 0.975])
    return float(x.mean()), float(lo), float(hi)


def write_expectancy(week_df: pd.DataFrame, hub: Path) -> Path:
    nets = week_df["net_usd"].astype(float).to_numpy()
    mean, lo, hi = _bootstrap_mean_ci(nets)
    pos = float((nets > 0).mean()) if len(nets) else 0.0
    med = float(np.median(nets)) if len(nets) else 0.0
    std = float(nets.std(ddof=1)) if len(nets) > 1 else 0.0
    sharpe_w = (mean / std) if std > 0 else 0.0  # weekly Sharpe (not annualized)
    # ISO week-of-year seasonality (expectancy by calendar week number).
    week_df = week_df.copy()
    week_df["iso_week"] = week_df["week_key"].str.split("-W").str[1].astype(int)
    by_woy = (
        week_df.groupby("iso_week")
        .agg(
            n_years=("net_usd", "count"),
            mean_net=("net_usd", "mean"),
            median_net=("net_usd", "median"),
            win_week_pct=("net_usd", lambda s: 100.0 * float((s > 0).mean())),
            std_net=("net_usd", "std"),
        )
        .reset_index()
        .sort_values("iso_week")
    )
    by_woy.to_csv(hub / "expectancy_by_iso_week.csv", index=False)

    # Campaigns-per-week buckets.
    week_df["camp_bucket"] = pd.cut(
        week_df["campaigns"].astype(int),
        bins=[0, 1, 2, 3, 5, 100],
        labels=["1", "2", "3", "4-5", "6+"],
        right=True,
    )
    by_n = (
        week_df.groupby("camp_bucket", observed=True)
        .agg(
            n_weeks=("net_usd", "count"),
            mean_net=("net_usd", "mean"),
            win_week_pct=("net_usd", lambda s: 100.0 * float((s > 0).mean())),
        )
        .reset_index()
    )
    by_n.to_csv(hub / "expectancy_by_campaign_count.csv", index=False)

    lines = [
        "# MYM prior-opposed `%s` — weekly expectancy" % BOOK,
        "",
        "Campaigns attributed to the **ISO week of entry**. Charts: Mon–Fri RTH day packs under `weeks/`.",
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
        "| Best week | $%.2f (%s) |"
        % (
            float(week_df["net_usd"].max()),
            week_df.loc[week_df["net_usd"].idxmax(), "week_key"],
        ),
        "| Worst week | $%.2f (%s) |"
        % (
            float(week_df["net_usd"].min()),
            week_df.loc[week_df["net_usd"].idxmin(), "week_key"],
        ),
        "",
        "### Reading",
        "",
        "- **Any given traded week** (unconditional on seasonality): expect about **$%.0f** "
        "realized, with ~%.0f%% chance the week finishes green."
        % (mean, 100.0 * pos),
        "- Bootstrap 95%% CI on the mean: **[$%.0f, $%.0f]** — sampling uncertainty across %d weeks."
        % (lo, hi, len(nets)),
        "- This is **not** a guarantee for the next calendar week; it is the empirical mean of "
        "historical weeks that had at least one prior-opposed `%s` campaign." % BOOK,
        "",
        "## By campaign count in the week",
        "",
        "| Campaigns | Weeks | Mean net | Win-week % |",
        "|---:|---:|---:|---:|",
    ]
    for _, r in by_n.iterrows():
        lines.append(
            "| %s | %d | $%.2f | %.1f |"
            % (r["camp_bucket"], int(r["n_weeks"]), float(r["mean_net"]), float(r["win_week_pct"]))
        )
    lines.extend(
        [
            "",
            "## Seasonality sketch (ISO week-of-year)",
            "",
            "See `expectancy_by_iso_week.csv`. Only weeks with history are shown; treat thin `n_years` as noisy.",
            "",
            "Top mean ISO weeks (n≥3):",
            "",
            "| ISO week | n | Mean net | Win-week % |",
            "|---:|---:|---:|---:|",
        ]
    )
    solid = by_woy[by_woy["n_years"] >= 3].sort_values("mean_net", ascending=False).head(8)
    for _, r in solid.iterrows():
        lines.append(
            "| %d | %d | $%.2f | %.1f |"
            % (int(r["iso_week"]), int(r["n_years"]), float(r["mean_net"]), float(r["win_week_pct"]))
        )
    lines.extend(
        [
            "",
            "Weakest mean ISO weeks (n≥3):",
            "",
            "| ISO week | n | Mean net | Win-week % |",
            "|---:|---:|---:|---:|",
        ]
    )
    weak = by_woy[by_woy["n_years"] >= 3].sort_values("mean_net", ascending=True).head(8)
    for _, r in weak.iterrows():
        lines.append(
            "| %d | %d | $%.2f | %.1f |"
            % (int(r["iso_week"]), int(r["n_years"]), float(r["mean_net"]), float(r["win_week_pct"]))
        )
    path = hub / "EXPECTANCY.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _render_week_worker(payload: Dict[str, object]) -> Dict[str, object]:
    """Process-pool worker: render 5 day charts for one week."""
    week_key = str(payload["week_key"])
    week_mon = date.fromisoformat(str(payload["week_mon"]))
    week_dir = Path(str(payload["week_dir"]))
    camps_raw = payload["campaigns"]
    by_day_sessions = payload["session_frames"]  # session iso -> records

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
        for c in camps_raw
    ]
    day_rows: List[Dict[str, object]] = []
    for i, dow in enumerate(DOW_NAMES):
        session = week_mon + timedelta(days=i)
        key = session.isoformat()
        frame = by_day_sessions.get(key)
        out_png = week_dir / ("%02d_%s_%s.png" % (i + 1, dow, session.isoformat()))
        if not frame:
            # No RTH tape — write a stub note instead of empty PNG.
            day_rows.append(
                {
                    "session": key,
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
        day_camps = _campaigns_for_session(campaigns, session)
        row = plot_session_chart(
            rth,
            session,
            day_camps,
            out_png,
            week_key=week_key,
            dow=dow,
        )
        day_rows.append(row)

    pd.DataFrame(day_rows).to_csv(week_dir / "day_manifest.csv", index=False)
    week_net = float(sum(c.net_usd for c in campaigns))
    lines = [
        "# %s — MYM prior-opposed `%s`" % (week_key, BOOK),
        "",
        "Week Monday: **%s**. Campaigns: **%d**. Net: **$%.2f**."
        % (week_mon.isoformat(), len(campaigns), week_net),
        "",
        "| Day | Session | Trades | Net | Chart |",
        "|---|---|---:|---:|---|",
    ]
    for r in day_rows:
        chart = r.get("chart") or r.get("note") or ""
        lines.append(
            "| %s | %s | %s | $%s | %s |"
            % (r["dow"], r["session"], r["trades"], r["net_usd"], chart)
        )
    (week_dir / "WEEK.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"week_key": week_key, "days": len(day_rows), "charts": sum(1 for r in day_rows if r.get("chart"))}


def run(*, workers: int = 4, max_weeks: Optional[int] = None, email: bool = False) -> Path:
    HUB.mkdir(parents=True, exist_ok=True)
    weeks_root = HUB / "weeks"
    weeks_root.mkdir(parents=True, exist_ok=True)
    rid = begin_run(
        run_class="other",
        variant_slug="mym_prior_opposed_s500_weekly_charts",
        instrument="MYM",
        hub_path=HUB,
        notes="weekly Mon-Fri day charts + expectancy for S_5_0_0",
        meta={"book": BOOK},
    )
    try:
        print("Loading campaigns…", flush=True)
        campaigns = load_campaigns(STATE / "unit_trades.csv")
        print("  %d campaigns" % len(campaigns), flush=True)

        print("Loading MYM 1m…", flush=True)
        gby = load_1m_by_ny_date_any(MYM_1M.resolve(), "mym")

        equity = pd.read_csv(STATE / "equity_curve.csv")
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
        print("  %d weeks to chart" % len(week_keys), flush=True)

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

        week_metric_rows: List[Dict[str, object]] = []
        for wk in week_keys:
            monday = week_mon_map[wk]
            week_metric_rows.append(
                _week_metrics_from_campaigns(wk, monday, by_week[wk], equity)
            )

        # Render charts in batches (avoid holding every week's 1m frames in RAM).
        workers = max(1, int(workers))
        batch_size = max(4, workers * 2)
        done = 0
        for start in range(0, len(week_keys), batch_size):
            batch_keys = week_keys[start : start + batch_size]
            payloads = [_payload_for_week(wk) for wk in batch_keys]
            if workers == 1 or len(payloads) <= 1:
                for payload in payloads:
                    _render_week_worker(payload)
                    done += 1
                    if done % 10 == 0 or done == len(week_keys):
                        print("  charted %d/%d weeks" % (done, len(week_keys)), flush=True)
            else:
                with ProcessPoolExecutor(max_workers=workers) as pool:
                    futs = [pool.submit(_render_week_worker, p) for p in payloads]
                    for fut in as_completed(futs):
                        fut.result()
                        done += 1
                        if done % 10 == 0 or done == len(week_keys):
                            print("  charted %d/%d weeks" % (done, len(week_keys)), flush=True)

        week_df = pd.DataFrame(week_metric_rows).sort_values("week_monday")
        # Running equity of weekly nets.
        week_df["equity_usd"] = week_df["net_usd"].astype(float).cumsum()
        peak = week_df["equity_usd"].cummax()
        week_df["equity_dd_usd"] = week_df["equity_usd"] - peak
        week_df.to_csv(HUB / "week_metrics.csv", index=False)

        exp_path = write_expectancy(week_df, HUB)

        # INDEX
        mean_net = float(week_df["net_usd"].mean()) if len(week_df) else 0.0
        pos = float((week_df["net_usd"] > 0).mean()) if len(week_df) else 0.0
        lines = [
            "# MYM prior-opposed `%s` weekly day charts" % BOOK,
            "",
            "Best N/S book from lean sizing sweep (Pure TP1). Each traded ISO week folder has **5** Mon–Fri RTH 1m charts.",
            "",
            "| Weeks | Campaigns | Total net | Mean week net | Win-week % |",
            "|---:|---:|---:|---:|---:|",
            "| %d | %d | $%.2f | $%.2f | %.1f%% |"
            % (
                len(week_df),
                int(week_df["campaigns"].sum()),
                float(week_df["net_usd"].sum()),
                mean_net,
                100.0 * pos,
            ),
            "",
            "- State: `%s`" % STATE.relative_to(REPO),
            "- Metrics: [`week_metrics.csv`](week_metrics.csv)",
            "- Expectancy: [`EXPECTANCY.md`](EXPECTANCY.md)",
            "- Weeks: [`weeks/`](weeks/)",
            "",
            "## Recent weeks",
            "",
            "| Week | Campaigns | Net | Stress | N/S | Calmar(w) | Equity |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
        for _, r in week_df.tail(15).iterrows():
            lines.append(
                "| [%s](weeks/%s/WEEK.md) | %d | $%.2f | $%.2f | %s | %s | $%.2f |"
                % (
                    r["week_key"],
                    r["week_key"],
                    int(r["campaigns"]),
                    float(r["net_usd"]),
                    float(r["stress_dd_usd"]),
                    r["net_over_stress"] if pd.notna(r["net_over_stress"]) else "—",
                    r["calmar_week"] if pd.notna(r["calmar_week"]) else "—",
                    float(r["equity_usd"]),
                )
            )
        (HUB / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (HUB / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

        email_body = "\n".join(
            [
                "MYM prior-opposed S_5_0_0 weekly charts + expectancy complete.",
                "",
                "Hub: %s" % HUB,
                "Weeks charted: %d" % len(week_df),
                "Campaigns: %d" % int(week_df["campaigns"].sum()),
                "Mean week net (expectancy): $%.2f" % mean_net,
                "Win-week rate: %.1f%%" % (100.0 * pos),
                "Total net: $%.2f" % float(week_df["net_usd"].sum()),
                "",
                "See EXPECTANCY.md for bootstrap CI + seasonality.",
                "INDEX: %s" % (HUB / "INDEX.md"),
                "Expectancy: %s" % exp_path,
            ]
        )
        (HUB / "EMAIL.txt").write_text(email_body + "\n", encoding="utf-8")
        complete_run(
            rid,
            hub_path=HUB,
            net_usd=float(week_df["net_usd"].sum()),
            ns=float(week_df["net_over_stress"].replace([np.inf, -np.inf], np.nan).median(skipna=True) or 0.0),
            trades=int(week_df["campaigns"].sum()),
            notes="weekly charts+expectancy S_5_0_0 mean_week=%.2f win_week=%.1f%%"
            % (mean_net, 100.0 * pos),
            meta={
                "book": BOOK,
                "n_weeks": len(week_df),
                "mean_week_net": mean_net,
                "win_week_pct": 100.0 * pos,
            },
        )
        if email:
            send_email(
                subject="potions: MYM S_5_0_0 weekly charts + expectancy (mean week $%.0f)" % mean_net,
                body=email_body + "\n",
            )
        print("Wrote %s" % (HUB / "INDEX.md"), flush=True)
        return HUB
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        err = traceback.format_exc()
        (HUB / "FAILED.txt").write_text(err, encoding="utf-8")
        if email:
            send_email(subject="potions: MYM S_5_0_0 weekly charts FAILED", body=err[-4000:])
        raise


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--max-weeks", type=int, default=None, help="Smoke: limit number of weeks.")
    ap.add_argument("--email", action="store_true")
    args = ap.parse_args(argv)
    run(workers=int(args.workers), max_weeks=args.max_weeks, email=bool(args.email))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
