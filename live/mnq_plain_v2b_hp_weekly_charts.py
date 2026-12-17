"""MNQ plain v2b best-causal-HP weekly charts + survival.

Defaults to S_1_1_0 ``pack_retest_OR_nfp``. Pass ``--book S_0_1_0`` (etc.) after
the matching HP overlay broker validate finishes.

  PYTHONPATH=/home/tester/hsm:/home/tester/hsm/potions/v20-python/src \\
    python -m live.mnq_plain_v2b_hp_weekly_charts --email
  python -m live.mnq_plain_v2b_hp_weekly_charts --book S_0_1_0 --email
"""

from __future__ import annotations

import argparse
import html as html_lib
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
from .prior_opposed_best_ns_weekly_charts import (
    Campaign,
    DOW_NAMES,
    _campaigns_for_session,
    _dd_stats,
    _monday,
    _st_cols,
    _week_key,
    _week_metrics_from_campaigns,
    load_campaigns,
)
from .run_ledger import begin_run, complete_run, fail_run
from .v2b_strategy_cross_market_replay import _rth_bars, load_1m_by_ny_date_any


REPO = Path(__file__).resolve().parents[1]
NY = "America/New_York"
CHECK_HUB = REPO / "live/state/prior_opposed_causal_deep_check"
ONE_M = REPO / "mnq/raw/mnq_1m_20210304_20261114.csv"
TICK = 0.25
# Repo convention (mnq/case_studies/README.md): ~$2,100 overnight IM per MNQ.
IM_PER_CONTRACT = 2100.0
START_CAPITAL = 5000.0

# Mutable run config (set by configure_book / CLI).
HUB = REPO / "live/state/mnq_plain_v2b_s110_pack_retest_OR_nfp_weekly_charts"
HP_STATE = (
    CHECK_HUB
    / "plain_v2b_1_1_0_hp_overlay_broker_validate_rest"
    / "states"
    / "mnq_S_1_1_0_pack_retest_OR_nfp"
)
BASE_STATE = (
    CHECK_HUB
    / "plain_v2b_1_1_0_hp_overlay_broker_validate"
    / "states"
    / "mnq_S_1_1_0_baseline"
)
BOOK = "S_1_1_0"
OVERLAY = "pack_retest_OR_nfp"
ENTRY_QTY = 2  # S_1_1_0 entry book size
OVERLAY_NOTE = "retest MA150 **or** NFP"

BOOK_PRESETS: Dict[str, Dict[str, object]] = {
    "S_1_1_0": {
        "entry_qty": 2,
        "default_overlay": "pack_retest_OR_nfp",
        "validate_hub": CHECK_HUB / "plain_v2b_1_1_0_hp_overlay_broker_validate_rest",
        "baseline_hub": CHECK_HUB / "plain_v2b_1_1_0_hp_overlay_broker_validate",
        "overlay_note": "retest MA150 **or** NFP",
    },
    "S_0_1_0": {
        "entry_qty": 1,
        "default_overlay": "pack_retest_OR_nfp",
        "validate_hub": CHECK_HUB / "plain_v2b_0_1_0_hp_overlay_broker_validate_mnq",
        "baseline_hub": CHECK_HUB / "plain_v2b_0_1_0_hp_overlay_broker_validate_mnq",
        "overlay_note": (
            "least-harmful causal HP vs S_0_1_0 baseline — **does not lift N/S** "
            "(baseline 4.31 → 2.32, Δ−1.99); retest MA150 **or** NFP"
        ),
    },
}


def _book_slug_tag(book: str) -> str:
    # S_1_1_0 → s110 ; S_0_1_0 → s010
    parts = book.replace("S_", "").split("_")
    return "s" + "".join(parts)


def configure_book(
    book: str,
    *,
    overlay: Optional[str] = None,
    hub: Optional[Path] = None,
    hp_state: Optional[Path] = None,
    base_state: Optional[Path] = None,
) -> None:
    """Set module-level paths for a sizing book (mutates globals used by run())."""
    global HUB, HP_STATE, BASE_STATE, BOOK, OVERLAY, ENTRY_QTY, OVERLAY_NOTE
    book = book.strip().upper()
    if not book.startswith("S_"):
        book = "S_" + book
    preset = BOOK_PRESETS.get(book)
    if preset is None:
        raise ValueError(f"unsupported book {book}; known={sorted(BOOK_PRESETS)}")

    BOOK = book
    ENTRY_QTY = int(preset["entry_qty"])
    validate_hub = Path(preset["validate_hub"])  # type: ignore[arg-type]
    baseline_hub = Path(preset["baseline_hub"])  # type: ignore[arg-type]

    chosen = overlay
    if chosen is None and (validate_hub / "BEST.json").exists():
        best = json.loads((validate_hub / "BEST.json").read_text(encoding="utf-8"))
        chosen = str(best.get("overlay") or "")
    if not chosen:
        chosen = str(preset["default_overlay"])
    OVERLAY = chosen
    OVERLAY_NOTE = str(preset.get("overlay_note") or OVERLAY)

    if hp_state is not None:
        HP_STATE = Path(hp_state)
    else:
        HP_STATE = validate_hub / "states" / f"mnq_{book}_{OVERLAY}"
    if base_state is not None:
        BASE_STATE = Path(base_state)
    else:
        BASE_STATE = baseline_hub / "states" / f"mnq_{book}_baseline"
    if hub is not None:
        HUB = Path(hub)
    else:
        HUB = REPO / "live/state" / f"mnq_plain_v2b_{_book_slug_tag(book)}_{OVERLAY}_weekly_charts"


def _plot_v2b_or_to(ax, day: pd.DataFrame, *, tick: float = TICK) -> None:
    """Shade 09:30–09:45 OR and draw stops + TO1/TO2 measured moves."""
    if day.empty:
        return
    or_end = day.index[0] + pd.Timedelta(minutes=15)
    or_bars = day.loc[day.index < or_end]
    if len(or_bars) < 5:
        or_bars = day.iloc[:15]
    if or_bars.empty:
        return
    rh = float(or_bars["high"].max())
    rl = float(or_bars["low"].min())
    rv = rh - rl
    if not np.isfinite(rv) or rv <= 0:
        return
    t0 = day.index[0]
    t1 = min(or_end, day.index[-1])
    ax.axvspan(t0, t1, color="#facc15", alpha=0.14, zorder=0, label="09:30-09:45 OR")
    ax.axhline(rh, color="#2563eb", linewidth=1.3, label="OR high", zorder=4)
    ax.axhline(rl, color="#7c3aed", linewidth=1.3, label="OR low", zorder=4)
    ax.axhline(rh + tick, color="#16a34a", linestyle="--", linewidth=1.0, label="Long stop", zorder=4)
    ax.axhline(rl - tick, color="#dc2626", linestyle="--", linewidth=1.0, label="Short stop", zorder=4)
    ax.axhline(rh + rv, color="#16a34a", linestyle=":", linewidth=0.95, label="Long TO1", zorder=4)
    ax.axhline(rh + 2 * rv, color="#15803d", linestyle=":", linewidth=0.95, label="Long TO2", zorder=4)
    ax.axhline(rl - rv, color="#dc2626", linestyle=":", linewidth=0.95, label="Short TO1", zorder=4)
    ax.axhline(rl - 2 * rv, color="#991b1b", linestyle=":", linewidth=0.95, label="Short TO2", zorder=4)


def plot_v2b_session_chart(
    rth: pd.DataFrame,
    session: date,
    campaigns: Sequence[Campaign],
    out_png: Path,
    *,
    hub: Path,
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
    _plot_v2b_or_to(ax, day)
    if st_col is not None and dir_col is not None:
        ax.step(
            day.index,
            day[st_col].where(day[dir_col] == 1),
            where="post",
            color="#009c5b",
            lw=1.35,
            label="ST bull",
            zorder=5,
        )
        ax.step(
            day.index,
            day[st_col].where(day[dir_col] == -1),
            where="post",
            color="#d62728",
            lw=1.35,
            label="ST bear",
            zorder=5,
        )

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

    colors = np.where(day["close"].values >= day["open"].values, "#168a5a", "#c43d3d")
    vol_ax.bar(day.index, day["volume"], width=(1 / (24 * 60)) * 0.72, color=colors, alpha=0.45)
    vol_ax.xaxis.set_major_locator(mdates.MinuteLocator(byminute=[30, 0], tz=day.index.tz))
    vol_ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=day.index.tz))
    for lab in vol_ax.get_xticklabels():
        lab.set_rotation(90)
        lab.set_fontsize(7)
    ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
    ax.legend(loc="lower right", fontsize=8)
    ax.set_title(
        "MNQ plain v2b %s HP `%s`  ·  %s %s (%s)  ·  %d trade(s) net $%s"
        % (
            BOOK,
            OVERLAY,
            week_key,
            dow,
            session.isoformat(),
            len(campaigns),
            "{:,.0f}".format(day_net),
        ),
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


def _week_html(week_dir: Path, week_key: str, week_md: str, day_rows: Sequence[Dict[str, object]]) -> None:
    cards = []
    for r in day_rows:
        chart = str(r.get("chart") or "")
        name = Path(chart).name if chart else ""
        if not name or not (week_dir / name).exists():
            continue
        cards.append(
            "<div class='card'><div class='cap'><b>%s</b> · %s · $%s</div>"
            "<a href='%s' target='_blank'><img loading='lazy' src='%s'/></a></div>"
            % (
                html_lib.escape(name),
                html_lib.escape(str(r.get("dow"))),
                html_lib.escape(str(r.get("net_usd"))),
                html_lib.escape(name),
                html_lib.escape(name),
            )
        )
    body = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<title>MNQ HP {wk}</title>"
        "<style>"
        "body{{font-family:system-ui,sans-serif;margin:18px;background:#fafafa;color:#222}}"
        "a{{color:#0b57d0;text-decoration:none}}table{{border-collapse:collapse;width:100%;background:#fff}}"
        "th,td{{border:1px solid #ddd;padding:6px 8px;font-size:13px}}"
        ".card{{background:#fff;border:1px solid #ddd;border-radius:6px;padding:10px;margin-bottom:16px}}"
        "img{{width:100%;height:auto;display:block;border:1px solid #eee}}"
        "pre.meta{{white-space:pre-wrap;background:#fff;border:1px solid #ddd;padding:10px}}"
        "</style></head><body>"
        "<p><a href='../../index.html'>← MNQ HP weeks</a></p>"
        "<h2>MNQ plain v2b {book} HP · {wk}</h2>"
        "<pre class='meta'>{md}</pre><div>{cards}</div></body></html>"
    ).format(
        wk=html_lib.escape(week_key),
        book=html_lib.escape(BOOK),
        md=html_lib.escape(week_md),
        cards="".join(cards),
    )
    (week_dir / "index.html").write_text(body, encoding="utf-8")


def _render_week_worker(payload: Dict[str, object]) -> Dict[str, object]:
    week_key = str(payload["week_key"])
    week_mon = date.fromisoformat(str(payload["week_mon"]))
    week_dir = Path(str(payload["week_dir"]))
    hub = Path(str(payload["hub"]))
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
        row = plot_v2b_session_chart(
            rth,
            session,
            _campaigns_for_session(campaigns, session),
            out_png,
            hub=hub,
            week_key=week_key,
            dow=dow,
        )
        day_rows.append(row)
    pd.DataFrame(day_rows).to_csv(week_dir / "day_manifest.csv", index=False)
    week_net = float(sum(c.net_usd for c in campaigns))
    closed = _week_metrics_from_campaigns(week_key, week_mon, campaigns, None)
    lines = [
        "# %s — MNQ plain v2b `%s` HP `%s`" % (week_key, BOOK, OVERLAY),
        "",
        "Week Monday: **%s**. Campaigns: **%d**. Net: **$%.2f**. Closed DD: **$%.2f**. "
        "Return / |DD|: **%s**."
        % (
            week_mon.isoformat(),
            len(campaigns),
            week_net,
            float(closed["closed_dd_usd"]),
            (
                "%.2f" % (week_net / float(closed["closed_dd_risked_usd"]))
                if float(closed["closed_dd_risked_usd"]) > 0
                else "n/a"
            ),
        ),
        "",
        "| Day | Session | Trades | Net | Chart |",
        "|---|---|---:|---:|---|",
    ]
    for r in day_rows:
        lines.append(
            "| %s | %s | %s | $%s | %s |"
            % (r["dow"], r["session"], r["trades"], r["net_usd"], r.get("chart") or r.get("note") or "")
        )
    week_md = "\n".join(lines) + "\n"
    (week_dir / "WEEK.md").write_text(week_md, encoding="utf-8")
    _week_html(week_dir, week_key, week_md, day_rows)
    return {"week_key": week_key, "charts": sum(1 for r in day_rows if r.get("chart"))}


def _streak_stats(nets: np.ndarray) -> Dict[str, object]:
    win_weeks = int((nets > 0).sum())
    lose_weeks = int((nets < 0).sum())
    flat_weeks = int((nets == 0).sum())
    max_win = max_lose = cur_w = cur_l = 0
    n_win_streaks = n_lose_streaks = 0
    for v in nets:
        if v > 0:
            if cur_l > 0:
                n_lose_streaks += 1
            cur_l = 0
            cur_w += 1
            max_win = max(max_win, cur_w)
        elif v < 0:
            if cur_w > 0:
                n_win_streaks += 1
            cur_w = 0
            cur_l += 1
            max_lose = max(max_lose, cur_l)
        else:
            if cur_w > 0:
                n_win_streaks += 1
            if cur_l > 0:
                n_lose_streaks += 1
            cur_w = cur_l = 0
    if cur_w > 0:
        n_win_streaks += 1
    if cur_l > 0:
        n_lose_streaks += 1
    return {
        "winning_weeks": win_weeks,
        "losing_weeks": lose_weeks,
        "flat_weeks": flat_weeks,
        "max_win_streak": max_win,
        "max_lose_streak": max_lose,
        "n_win_streaks": n_win_streaks,
        "n_lose_streaks": n_lose_streaks,
    }


def _daily_pnl(unit_trades: Path) -> pd.Series:
    ut = pd.read_csv(unit_trades)
    ut["entry_ts"] = pd.to_datetime(ut["entry_ts"], utc=True).dt.tz_convert(NY)
    ut["net_usd"] = pd.to_numeric(ut["net_usd"], errors="coerce").fillna(0.0)
    ut["day"] = ut["entry_ts"].dt.date
    return ut.groupby("day")["net_usd"].sum().sort_index()


def write_hp_skip(hub: Path) -> Dict[str, object]:
    base = _daily_pnl(BASE_STATE / "unit_trades.csv")
    hp = _daily_pnl(HP_STATE / "unit_trades.csv")
    base_days = set(base.index)
    hp_days = set(hp.index)
    skipped = sorted(base_days - hp_days)
    taken = sorted(hp_days)
    skip_pnl = base.reindex(skipped).fillna(0.0)
    taken_base = base.reindex(taken).fillna(0.0)
    base_stress = float(pd.read_csv(BASE_STATE / "equity_curve.csv")["intrabar_stress_dd_usd"].min())
    hp_stress = float(pd.read_csv(HP_STATE / "equity_curve.csv")["intrabar_stress_dd_usd"].min())
    stats = {
        "baseline_days": len(base_days),
        "hp_days": len(hp_days),
        "skipped_days": len(skipped),
        "skip_frac": len(skipped) / len(base_days) if base_days else 0.0,
        "baseline_net": float(base.sum()),
        "hp_net": float(hp.sum()),
        "pnl_sacrificed": float(base.sum() - hp.sum()),
        "skip_days_net": float(skip_pnl.sum()),
        "skip_days_wins": float(skip_pnl[skip_pnl > 0].sum()),
        "skip_days_losses": float(skip_pnl[skip_pnl < 0].sum()),
        "skip_win_days": int((skip_pnl > 0).sum()),
        "skip_lose_days": int((skip_pnl < 0).sum()),
        "baseline_stress_dd": base_stress,
        "hp_stress_dd": hp_stress,
        "protection_dd": float(abs(base_stress) - abs(hp_stress)),
        "taken_days_net_vs_base": float(taken_base.sum()),
    }
    lines = [
        "# HP skip vs baseline — MNQ plain v2b `%s`" % BOOK,
        "",
        "HP overlay: **`%s`** (%s)."
        % (OVERLAY, OVERLAY_NOTE),
        "",
        "| Metric | Value |",
        "|---|---:|",
        "| Baseline traded days | %d |" % stats["baseline_days"],
        "| HP traded days | %d |" % stats["hp_days"],
        "| Days skipped by HP | **%d** (%.1f%%) |" % (stats["skipped_days"], 100.0 * stats["skip_frac"]),
        "| Baseline net | $%.2f |" % stats["baseline_net"],
        "| HP net | $%.2f |" % stats["hp_net"],
        "| PnL sacrificed (baseline − HP) | **$%.2f** |" % stats["pnl_sacrificed"],
        "| Net on skipped days | $%.2f |" % stats["skip_days_net"],
        "| Skipped-day wins (count / $) | %d / $%.2f |" % (stats["skip_win_days"], stats["skip_days_wins"]),
        "| Skipped-day losses (count / $) | %d / $%.2f |" % (stats["skip_lose_days"], stats["skip_days_losses"]),
        "| Baseline stress DD | $%.2f |" % stats["baseline_stress_dd"],
        "| HP stress DD | $%.2f |" % stats["hp_stress_dd"],
        "| Protection (|baseline DD| − |HP DD|) | **$%.2f** |" % stats["protection_dd"],
        "",
        "### Reading",
        "",
        "- HP sits out **%d** of **%d** baseline days."
        % (stats["skipped_days"], stats["baseline_days"]),
        "- Absolute net drops **$%.0f** while peak intrabar stress improves by **$%.0f**."
        % (stats["pnl_sacrificed"], stats["protection_dd"]),
        "- Skipped days mix large wins ($%.0f) and large losses ($%.0f)."
        % (stats["skip_days_wins"], abs(stats["skip_days_losses"])),
        (
            "- On this book the filter **lowers** N/S vs baseline — prefer ungated."
            if stats["hp_stress_dd"] and abs(stats["baseline_stress_dd"]) > 0
            and (stats["hp_net"] / abs(stats["hp_stress_dd"]))
            < (stats["baseline_net"] / abs(stats["baseline_stress_dd"]))
            else "- Filter can raise N/S even when absolute dollars fall."
        ),
        "",
    ]
    (hub / "HP_SKIP.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    pd.DataFrame([stats]).to_csv(hub / "hp_skip_summary.csv", index=False)
    pd.DataFrame({"session": skipped, "baseline_net_usd": [float(skip_pnl.loc[d]) for d in skipped]}).to_csv(
        hub / "hp_skipped_days.csv", index=False
    )
    return stats


@dataclass
class SurvivalEvent:
    day: date
    equity: float
    stress_equity: float
    margin: float
    daily_pnl: float
    reason: str


def _equity_daily_stress(eq_path: Path) -> pd.DataFrame:
    eq = pd.read_csv(eq_path)
    eq["ts"] = pd.to_datetime(eq["ts"], utc=True).dt.tz_convert(NY)
    eq["day"] = eq["ts"].dt.date
    g = (
        eq.groupby("day")
        .agg(
            close_equity_usd=("close_equity_usd", "last"),
            stress_min=("intrabar_stress_equity_usd", "min"),
            open_units_max=("open_units", "max"),
        )
        .sort_index()
    )
    return g


def _segment_id(d: date, mode: str) -> Tuple[int, int]:
    """Bucket id for capital resets: (year, 0) or (year, half)."""
    if mode == "year":
        return (d.year, 0)
    return (d.year, 0 if d.month < 7 else 1)


def _reset_bounds(days: Sequence[date], mode: str) -> List[date]:
    """First observed day of each capital-reset segment (year or half-year)."""
    if not days:
        return []
    out = [days[0]]
    prev = _segment_id(days[0], mode)
    for d in days[1:]:
        cur = _segment_id(d, mode)
        if cur != prev:
            out.append(d)
            prev = cur
    return out


def _day_broker_move(eq_daily: pd.DataFrame, d: date, prev_broker_close: float) -> Tuple[float, float, float]:
    """Return (realized_day, stress_from_open, new_broker_close) from the broker tape."""
    if d not in eq_daily.index:
        return 0.0, 0.0, prev_broker_close
    close_eq = float(eq_daily.loc[d, "close_equity_usd"])
    stress_min = float(eq_daily.loc[d, "stress_min"])
    realized = close_eq - prev_broker_close
    stress_from_open = min(0.0, stress_min - prev_broker_close)
    return realized, stress_from_open, close_eq


def simulate_survival(
    daily_pnl: pd.Series,
    eq_daily: pd.DataFrame,
    *,
    start: float,
    mode: str,
    im_per: float = IM_PER_CONTRACT,
    entry_qty: int = ENTRY_QTY,
) -> Dict[str, object]:
    days = sorted(set(daily_pnl.index) | set(eq_daily.index))
    resets = set(_reset_bounds(days, mode))
    equity = float(start)
    broker_close = 0.0
    events: List[SurvivalEvent] = []
    path_rows = []
    blown = False
    for d in days:
        if d in resets:
            equity = float(start)
            blown = False
            # Keep broker tape continuous; account resets independently.
        if blown:
            # Still advance broker cursor so stress mapping stays aligned after reset clears blown.
            _, _, broker_close = _day_broker_move(eq_daily, d, broker_close)
            path_rows.append(
                {
                    "day": d.isoformat(),
                    "equity": equity,
                    "margin": 0.0,
                    "daily_pnl": float(daily_pnl.get(d, 0.0)),
                    "blown": True,
                    "reset": d in resets,
                }
            )
            continue
        realized_tape, stress_from_open, broker_close = _day_broker_move(eq_daily, d, broker_close)
        pnl = float(daily_pnl.get(d, realized_tape))
        open_u = float(eq_daily.loc[d, "open_units_max"]) if d in eq_daily.index else 0.0
        if d in daily_pnl.index and abs(pnl) > 0:
            open_u = max(open_u, float(entry_qty))
        margin = max(0.0, open_u) * im_per
        equity_open = equity
        equity_stress = equity_open + stress_from_open
        equity_close = equity_open + pnl
        fail = False
        reason = ""
        if margin > 0 and equity_stress < margin:
            fail = True
            reason = "stress_equity_below_margin"
        if margin > 0 and equity_close < margin:
            fail = True
            reason = reason or "close_equity_below_margin"
        if equity_close <= 0:
            fail = True
            reason = "equity_nonpositive"
        equity = equity_close
        if fail:
            blown = True
            events.append(
                SurvivalEvent(
                    day=d,
                    equity=equity_close,
                    stress_equity=equity_stress,
                    margin=margin,
                    daily_pnl=pnl,
                    reason=reason,
                )
            )
        path_rows.append(
            {
                "day": d.isoformat(),
                "equity": equity,
                "equity_stress": equity_stress,
                "margin": margin,
                "daily_pnl": pnl,
                "blown": blown,
                "reset": d in resets,
            }
        )
    return {
        "mode": mode,
        "start": start,
        "n_blowouts": len(events),
        "blowout_days": [e.day.isoformat() for e in events],
        "blowout_reasons": [e.reason for e in events],
        "events": events,
        "path": pd.DataFrame(path_rows),
        "final_equity": float(path_rows[-1]["equity"]) if path_rows else start,
    }


def _min_capital_to_survive_segment(
    days: Sequence[date],
    daily_pnl: pd.Series,
    eq_daily: pd.DataFrame,
    *,
    im_per: float,
    entry_qty: int,
) -> Tuple[float, Optional[date], str]:
    """Binary-search starting capital so segment never blows; return (min_cap, worst_day, reason)."""

    def blows(cap: float) -> Tuple[bool, Optional[date], str]:
        equity = cap
        broker_close = 0.0
        prior = [x for x in eq_daily.index if x < days[0]]
        if prior:
            broker_close = float(eq_daily.loc[prior[-1], "close_equity_usd"])
        for d in days:
            realized_tape, stress_from_open, broker_close = _day_broker_move(eq_daily, d, broker_close)
            pnl = float(daily_pnl.get(d, realized_tape))
            open_u = float(eq_daily.loc[d, "open_units_max"]) if d in eq_daily.index else 0.0
            if d in daily_pnl.index and abs(pnl) > 0:
                open_u = max(open_u, float(entry_qty))
            margin = max(0.0, open_u) * im_per
            equity_stress = equity + stress_from_open
            equity_close = equity + pnl
            if (margin > 0 and equity_stress < margin) or (margin > 0 and equity_close < margin) or equity_close <= 0:
                if equity_close <= 0:
                    reason = "equity_nonpositive"
                elif equity_stress < margin:
                    reason = "stress_equity_below_margin"
                else:
                    reason = "close_equity_below_margin"
                return True, d, reason
            equity = equity_close
        return False, None, ""

    lo, hi = 0.0, 250000.0
    bad, _, _ = blows(hi)
    if bad:
        return hi, None, "needs_gt_250k"
    for _ in range(40):
        mid = 0.5 * (lo + hi)
        bad, _, _ = blows(mid)
        if bad:
            lo = mid
        else:
            hi = mid
    _, worst, reason = blows(hi)
    return float(np.ceil(hi / 25.0) * 25.0), worst, reason


def write_survival(hub: Path, daily_pnl: pd.Series) -> Dict[str, object]:
    eq_daily = _equity_daily_stress(HP_STATE / "equity_curve.csv")
    days = sorted(set(daily_pnl.index) | set(eq_daily.index))
    results = {}
    critical_rows = []
    for mode in ("year", "six_months"):
        sim = simulate_survival(daily_pnl, eq_daily, start=START_CAPITAL, mode=mode)
        results[mode] = sim
        sim["path"].to_csv(hub / ("survival_path_%s.csv" % mode), index=False)
        # Per-segment min capital + critical day (segments = observed reset starts)
        resets = _reset_bounds(days, mode)
        for i, seg_start in enumerate(resets):
            seg_end = resets[i + 1] if i + 1 < len(resets) else (days[-1] + timedelta(days=1))
            seg = [d for d in days if seg_start <= d < seg_end]
            if not seg:
                continue
            min_cap, _, _ = _min_capital_to_survive_segment(
                seg, daily_pnl, eq_daily, im_per=IM_PER_CONTRACT, entry_qty=ENTRY_QTY
            )

            def _first_fail(cap: float) -> Tuple[Optional[date], str]:
                equity = cap
                broker_close = 0.0
                prior = [x for x in eq_daily.index if x < seg[0]]
                if prior:
                    broker_close = float(eq_daily.loc[prior[-1], "close_equity_usd"])
                for d in seg:
                    realized_tape, stress_from_open, broker_close = _day_broker_move(eq_daily, d, broker_close)
                    pnl = float(daily_pnl.get(d, realized_tape))
                    open_u = float(eq_daily.loc[d, "open_units_max"]) if d in eq_daily.index else 0.0
                    if d in daily_pnl.index and abs(pnl) > 0:
                        open_u = max(open_u, float(ENTRY_QTY))
                    margin = max(0.0, open_u) * IM_PER_CONTRACT
                    equity_stress = equity + stress_from_open
                    equity_close = equity + pnl
                    if (margin > 0 and equity_stress < margin) or (margin > 0 and equity_close < margin) or equity_close <= 0:
                        reason2 = (
                            "equity_nonpositive"
                            if equity_close <= 0
                            else ("stress_equity_below_margin" if equity_stress < margin else "close_equity_below_margin")
                        )
                        return d, reason2
                    equity = equity_close
                return None, ""

            # Day that blows when funded just under the survival minimum.
            under_day, under_reason = _first_fail(max(0.0, min_cap - 25.0))
            critical_rows.append(
                {
                    "mode": mode,
                    "segment_start": seg[0].isoformat(),
                    "segment_end": seg[-1].isoformat(),
                    "min_start_capital_usd": min_cap,
                    "critical_day": under_day.isoformat() if under_day else "",
                    "critical_reason": under_reason,
                    "survives_at_5k": min_cap <= START_CAPITAL,
                }
            )
    crit = pd.DataFrame(critical_rows)
    crit.to_csv(hub / "survival_critical_segments.csv", index=False)

    # Monthly underfunded blowout probability
    month_rows = []
    underfunded_levels = [3000.0, 3500.0, 4000.0, 4500.0, 5000.0, 6000.0, 7500.0, 10000.0]
    months = sorted({date(d.year, d.month, 1) for d in days})
    for m0 in months:
        if m0.month == 12:
            m1 = date(m0.year + 1, 1, 1)
        else:
            m1 = date(m0.year, m0.month + 1, 1)
        seg = [d for d in days if m0 <= d < m1]
        if not seg:
            continue
        for cap in underfunded_levels:
            equity = cap
            blown = False
            blow_d = ""
            broker_close = 0.0
            prior = [x for x in eq_daily.index if x < seg[0]]
            if prior:
                broker_close = float(eq_daily.loc[prior[-1], "close_equity_usd"])
            for d in seg:
                realized_tape, stress_from_open, broker_close = _day_broker_move(eq_daily, d, broker_close)
                pnl = float(daily_pnl.get(d, realized_tape))
                open_u = float(eq_daily.loc[d, "open_units_max"]) if d in eq_daily.index else 0.0
                if d in daily_pnl.index and abs(pnl) > 0:
                    open_u = max(open_u, float(ENTRY_QTY))
                margin = max(0.0, open_u) * IM_PER_CONTRACT
                equity_stress = equity + stress_from_open
                equity_close = equity + pnl
                if (margin > 0 and equity_stress < margin) or (margin > 0 and equity_close < margin) or equity_close <= 0:
                    blown = True
                    blow_d = d.isoformat()
                    break
                equity = equity_close
            month_rows.append(
                {
                    "month": m0.isoformat()[:7],
                    "start_capital": cap,
                    "blown": blown,
                    "blowout_day": blow_d,
                    "n_trade_days": int(sum(1 for d in seg if d in daily_pnl.index)),
                }
            )
    month_df = pd.DataFrame(month_rows)
    month_df.to_csv(hub / "monthly_underfunded_blowouts.csv", index=False)
    rates = (
        month_df.groupby("start_capital")["blown"]
        .agg(n_months="count", n_blow="sum", blowout_pct=lambda s: 100.0 * float(s.mean()))
        .reset_index()
    )
    rates.to_csv(hub / "monthly_blowout_rates.csv", index=False)

    # Blowout calendar events at $5k
    event_rows = []
    for mode, sim in results.items():
        for e in sim["events"]:
            event_rows.append(
                {
                    "mode": mode,
                    "day": e.day.isoformat(),
                    "equity": e.equity,
                    "stress_equity": e.stress_equity,
                    "margin": e.margin,
                    "daily_pnl": e.daily_pnl,
                    "reason": e.reason,
                }
            )
    pd.DataFrame(event_rows).to_csv(hub / "survival_blowout_events.csv", index=False)

    lines = [
        "# Survival / blowout — MNQ plain v2b HP `%s`" % OVERLAY,
        "",
        "Assumptions: start **$%.0f**; overnight IM **$%.0f/contract**; "
        "book size **%d** contracts when a session trades; blowout if "
        "intrabar stress equity or close equity < margin, or equity ≤ 0."
        % (START_CAPITAL, IM_PER_CONTRACT, ENTRY_QTY),
        "",
        "## $5k restart schedules",
        "",
        "| Schedule | Blowouts | Survives all segments? | Final equity (last segment) | Blowout days |",
        "|---|---:|---|---:|---|",
    ]
    for mode, sim in results.items():
        seg_ok = bool(crit.loc[crit["mode"] == mode, "survives_at_5k"].all()) if len(crit) else True
        path_ok = int(sim["n_blowouts"]) == 0
        lines.append(
            "| %s | %d | %s | $%.2f | %s |"
            % (
                "every year" if mode == "year" else "every 6 months",
                int(sim["n_blowouts"]),
                "YES" if (seg_ok and path_ok) else "NO",
                float(sim["final_equity"]),
                ", ".join(sim["blowout_days"]) if sim["blowout_days"] else "—",
            )
        )
    lines.extend(
        [
            "",
            "### Just-enough capital by segment",
            "",
            "If each segment is funded with the **minimum** capital that still survives "
            "(including daily margin), the critical day is the binding constraint.",
            "",
            "| Mode | Segment | Min start $ | Survives @5k? | Critical day | Reason |",
            "|---|---|---:|---|---|---|",
        ]
    )
    for _, r in crit.iterrows():
        lines.append(
            "| %s | %s → %s | $%.0f | %s | %s | %s |"
            % (
                r["mode"],
                r["segment_start"],
                r["segment_end"],
                float(r["min_start_capital_usd"]),
                "Y" if r["survives_at_5k"] else "N",
                r["critical_day"] or "—",
                r["critical_reason"] or "—",
            )
        )
    lines.extend(
        [
            "",
            "## Chance of blowout in a random month if underfunded",
            "",
            "Each calendar month simulated in isolation (no carry). "
            "Blowout %% = share of months that hit margin/equity failure.",
            "",
            "| Start capital | Months | Blowouts | Blowout % |",
            "|---:|---:|---:|---:|",
        ]
    )
    for _, r in rates.iterrows():
        lines.append(
            "| $%.0f | %d | %d | **%.1f%%** |"
            % (float(r["start_capital"]), int(r["n_months"]), int(r["n_blow"]), float(r["blowout_pct"]))
        )
    # Highlight months that blow at 5k
    blown5 = month_df[(month_df["start_capital"] == START_CAPITAL) & (month_df["blown"])]
    if len(blown5):
        lines.extend(["", "### Months that blow at $5k", ""])
        for _, r in blown5.iterrows():
            lines.append("- **%s** (day %s)" % (r["month"], r["blowout_day"]))
    else:
        lines.extend(["", "No calendar month blows out when started at **$5k** in isolation.", ""])
    (hub / "SURVIVAL.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {
        "year": results["year"],
        "six_months": results["six_months"],
        "critical": crit,
        "rates": rates,
        "blown5": blown5,
    }


def plot_equity_overview(hub: Path, week_df: pd.DataFrame) -> Path:
    eq = pd.read_csv(HP_STATE / "equity_curve.csv")
    eq["ts"] = pd.to_datetime(eq["ts"], utc=True).dt.tz_convert(NY)
    fig, (ax, dd_ax) = plt.subplots(2, 1, figsize=(15, 7), sharex=True, gridspec_kw={"height_ratios": [3, 1]})
    ax.plot(eq["ts"], eq["close_equity_usd"], color="#0891b2", lw=1.5, label="Close equity")
    ax.plot(
        eq["ts"],
        eq["intrabar_stress_equity_usd"],
        color="#f97316",
        lw=0.8,
        alpha=0.65,
        label="Intrabar stress equity",
    )
    ax.set_title(
        "MNQ plain v2b %s HP `%s` — equity overview\n"
        "weeks %d · net $%s · max stress DD $%s"
        % (
            BOOK,
            OVERLAY,
            len(week_df),
            "{:,.0f}".format(float(week_df["net_usd"].sum())),
            "{:,.0f}".format(float(eq["intrabar_stress_dd_usd"].min())),
        )
    )
    ax.set_ylabel("Equity USD")
    ax.grid(True, alpha=0.18)
    ax.legend(loc="lower right", fontsize=8)
    dd_ax.fill_between(eq["ts"], eq["intrabar_stress_dd_usd"], 0, color="#ef4444", alpha=0.35)
    dd_ax.set_ylabel("Stress DD")
    dd_ax.grid(True, alpha=0.18)
    dd_ax.xaxis.set_major_locator(mdates.YearLocator())
    dd_ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    # Weekly equity step overlay annotation
    if len(week_df):
        wxs = pd.to_datetime(week_df["week_monday"])
        ax.step(wxs, week_df["equity_usd"], where="post", color="#334155", lw=1.0, alpha=0.7, label="Week close equity")
        handles, labels = ax.get_legend_handles_labels()
        by = dict(zip(labels, handles))
        ax.legend(by.values(), by.keys(), loc="lower right", fontsize=8)
    fig.tight_layout()
    out = hub / "equity_overview.png"
    fig.savefig(out, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return out


def write_expectancy_and_streaks(week_df: pd.DataFrame, hub: Path) -> Dict[str, object]:
    nets = week_df["net_usd"].astype(float).to_numpy()
    closed = week_df["closed_dd_usd"].astype(float)
    risked = week_df["closed_dd_risked_usd"].astype(float)
    ret_risk = week_df["net_usd"].astype(float) / risked.replace(0, np.nan)
    st_net = _dd_stats(pd.Series(nets))
    st_dd = _dd_stats(closed)
    st_risk = _dd_stats(risked)
    st_rr = _dd_stats(ret_risk.dropna())
    streaks = _streak_stats(nets)
    lines = [
        "# MNQ plain v2b `%s` HP `%s` — weekly expectancy" % (BOOK, OVERLAY),
        "",
        "## Return per week",
        "",
        "| Stat | Week net $ | Closed DD $ | |DD| risked $ | Net / |DD| |",
        "|---|---:|---:|---:|---:|",
        "| Min | $%.2f | $%.2f | $%.2f | %.2f |"
        % (st_net["min"], st_dd["min"], st_risk["min"], st_rr["min"]),
        "| Max | $%.2f | $%.2f | $%.2f | %.2f |"
        % (st_net["max"], st_dd["max"], st_risk["max"], st_rr["max"]),
        "| Mean | **$%.2f** | $%.2f | **$%.2f** | **%.2f** |"
        % (st_net["mean"], st_dd["mean"], st_risk["mean"], st_rr["mean"]),
        "| Median | **$%.2f** | $%.2f | **$%.2f** | **%.2f** |"
        % (st_net["median"], st_dd["median"], st_risk["median"], st_rr["median"]),
        "",
        "## Win / lose weeks & streaks",
        "",
        "| Metric | Value |",
        "|---|---:|",
        "| Winning weeks | **%d** |" % streaks["winning_weeks"],
        "| Losing weeks | **%d** |" % streaks["losing_weeks"],
        "| Flat weeks | %d |" % streaks["flat_weeks"],
        "| Max win streak (weeks) | **%d** |" % streaks["max_win_streak"],
        "| Max lose streak (weeks) | **%d** |" % streaks["max_lose_streak"],
        "| Number of win streaks | %d |" % streaks["n_win_streaks"],
        "| Number of lose streaks | %d |" % streaks["n_lose_streaks"],
        "| Win-week rate | %.1f%% |" % (100.0 * streaks["winning_weeks"] / len(nets) if len(nets) else 0.0),
        "",
    ]
    (hub / "EXPECTANCY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    summary = {
        **{("net_" + k): v for k, v in st_net.items()},
        **{("dd_" + k): v for k, v in st_dd.items()},
        **{("risked_" + k): v for k, v in st_risk.items()},
        **{("ret_risk_" + k): v for k, v in st_rr.items()},
        **streaks,
        "n_weeks": len(nets),
    }
    pd.DataFrame([summary]).to_csv(hub / "risk_summary.csv", index=False)
    return summary


def _hub_index_html(hub: Path, week_keys: Sequence[str]) -> None:
    links = "".join(
        "<li><a href='weeks/%s/index.html'>%s</a></li>" % (html_lib.escape(w), html_lib.escape(w))
        for w in week_keys
    )
    body = (
        "<!doctype html><html><head><meta charset='utf-8'><title>MNQ v2b HP weeks</title></head>"
        "<body style='font-family:system-ui;margin:18px'>"
        "<h2>MNQ plain v2b %s HP `%s` weeks</h2>"
        "<p><a href='equity_overview.png'>equity_overview.png</a> · "
        "<a href='SUMMARY.md'>SUMMARY.md</a> · <a href='SURVIVAL.md'>SURVIVAL.md</a> · "
        "<a href='HP_SKIP.md'>HP_SKIP.md</a></p>"
        "<ol>%s</ol></body></html>"
        % (html_lib.escape(BOOK), html_lib.escape(OVERLAY), links)
    )
    (hub / "index.html").write_text(body, encoding="utf-8")


def run(*, workers: int = 4, max_weeks: Optional[int] = None, skip_charts: bool = False, email: bool = False) -> Path:
    hub = HUB
    hub.mkdir(parents=True, exist_ok=True)
    weeks_root = hub / "weeks"
    weeks_root.mkdir(parents=True, exist_ok=True)

    rid = begin_run(
        run_class="other",
        variant_slug=hub.name,
        instrument="MNQ",
        hub_path=hub,
        notes="v2b OR/TO weekly charts + HP skip + $5k survival",
        meta={"book": BOOK, "overlay": OVERLAY, "entry_qty": ENTRY_QTY},
    )
    try:
        if not (HP_STATE / "unit_trades.csv").exists():
            raise FileNotFoundError(HP_STATE / "unit_trades.csv")
        campaigns = load_campaigns(HP_STATE / "unit_trades.csv")
        print("HP campaigns=%d state=%s" % (len(campaigns), HP_STATE), flush=True)

        equity = None
        eq_path = HP_STATE / "equity_curve.csv"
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
            if not ONE_M.exists():
                raise FileNotFoundError(ONE_M)
            print("loading 1m %s …" % ONE_M.name, flush=True)
            gby = load_1m_by_ny_date_any(ONE_M.resolve(), "mnq")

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
                    recs = []
                    for ts, row in df.iterrows():
                        recs.append(
                            {
                                "ts": pd.Timestamp(ts).isoformat(),
                                "open": float(row["open"]),
                                "high": float(row["high"]),
                                "low": float(row["low"]),
                                "close": float(row["close"]),
                                "volume": float(row.get("volume", 0.0)),
                            }
                        )
                    session_frames[session.isoformat()] = recs
                return {
                    "week_key": wk,
                    "week_mon": monday.isoformat(),
                    "week_dir": str(week_dir),
                    "hub": str(hub),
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
                        print("charted %d/%d" % (done, len(week_keys)), flush=True)
                else:
                    with ProcessPoolExecutor(max_workers=workers_n) as pool:
                        futs = [pool.submit(_render_week_worker, p) for p in payloads]
                        for fut in as_completed(futs):
                            fut.result()
                            done += 1
                            if done % 5 == 0 or done == len(week_keys):
                                print("charted %d/%d" % (done, len(week_keys)), flush=True)

        week_df = pd.DataFrame(week_metric_rows).sort_values("week_monday")
        week_df["equity_usd"] = week_df["net_usd"].astype(float).cumsum()
        peak = week_df["equity_usd"].cummax()
        week_df["equity_dd_usd"] = week_df["equity_usd"] - peak
        risked = week_df["closed_dd_risked_usd"].astype(float)
        week_df["return_per_risk"] = week_df["net_usd"].astype(float) / risked.replace(0, np.nan)
        week_df.to_csv(hub / "week_metrics.csv", index=False)

        exp = write_expectancy_and_streaks(week_df, hub)
        skip = write_hp_skip(hub)
        daily = _daily_pnl(HP_STATE / "unit_trades.csv")
        surv = write_survival(hub, daily)
        plot_equity_overview(hub, week_df)
        _hub_index_html(hub, week_keys)

        year_ok = int(surv["year"]["n_blowouts"]) == 0 and bool(
            surv["critical"].loc[surv["critical"]["mode"] == "year", "survives_at_5k"].all()
        )
        half_ok = int(surv["six_months"]["n_blowouts"]) == 0 and bool(
            surv["critical"].loc[surv["critical"]["mode"] == "six_months", "survives_at_5k"].all()
        )
        blow5 = float(surv["rates"].loc[surv["rates"]["start_capital"] == START_CAPITAL, "blowout_pct"].iloc[0])

        lines = [
            "# MNQ plain v2b `%s` HP `%s` — weekly charts" % (BOOK, OVERLAY),
            "",
            "Best causal broker HP overlay (`%s`: %s). "
            "Each traded ISO week folder has Mon–Fri RTH 1m charts in **v2b OR + TO** style "
            "(legend lower-right)."
            % (OVERLAY, OVERLAY_NOTE),
            "",
            "| Weeks | Campaigns | Total net | Mean week | Median week | Win weeks | Lose weeks | Max lose streak |",
            "|---:|---:|---:|---:|---:|---:|---:|---:|",
            "| %d | %d | $%.2f | $%.2f | $%.2f | %d | %d | %d |"
            % (
                len(week_df),
                int(week_df["campaigns"].sum()),
                float(week_df["net_usd"].sum()),
                float(exp["net_mean"]),
                float(exp["net_median"]),
                int(exp["winning_weeks"]),
                int(exp["losing_weeks"]),
                int(exp["max_lose_streak"]),
            ),
            "",
            "## Week return & drawdown (all traded weeks)",
            "",
            "| Stat | Net $ | Closed DD $ | |DD| risked | Net/|DD| |",
            "|---|---:|---:|---:|---:|",
            "| Min | $%.2f | $%.2f | $%.2f | %.2f |"
            % (exp["net_min"], exp["dd_min"], exp["risked_min"], exp["ret_risk_min"]),
            "| Max | $%.2f | $%.2f | $%.2f | %.2f |"
            % (exp["net_max"], exp["dd_max"], exp["risked_max"], exp["ret_risk_max"]),
            "| Mean | $%.2f | $%.2f | $%.2f | %.2f |"
            % (exp["net_mean"], exp["dd_mean"], exp["risked_mean"], exp["ret_risk_mean"]),
            "| Median | $%.2f | $%.2f | $%.2f | %.2f |"
            % (exp["net_median"], exp["dd_median"], exp["risked_median"], exp["ret_risk_median"]),
            "",
            "## HP skip vs protection",
            "",
            "- Skipped **%d** / %d baseline days (%.1f%%)."
            % (skip["skipped_days"], skip["baseline_days"], 100.0 * skip["skip_frac"]),
            "- PnL sacrificed: **$%.0f** (baseline $%.0f → HP $%.0f)."
            % (skip["pnl_sacrificed"], skip["baseline_net"], skip["hp_net"]),
            "- Stress DD protection: **$%.0f** (baseline $%.0f → HP $%.0f)."
            % (skip["protection_dd"], skip["baseline_stress_dd"], skip["hp_stress_dd"]),
            "",
            "## $5k survival",
            "",
            "- Restart every year: **%s** (segment min-cap ≤ $5k)." % ("SURVIVES" if year_ok else "AT RISK"),
            "- Restart every 6 months: **%s**." % ("SURVIVES" if half_ok else "AT RISK"),
            "- Isolated-month blowout rate at $5k: **%.1f%%**." % blow5,
            "",
            "- State: `%s`" % HP_STATE.relative_to(REPO),
            "- [`equity_overview.png`](equity_overview.png) · [`week_metrics.csv`](week_metrics.csv) · "
            "[`EXPECTANCY.md`](EXPECTANCY.md) · [`HP_SKIP.md`](HP_SKIP.md) · [`SURVIVAL.md`](SURVIVAL.md)",
            "",
        ]
        (hub / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        (hub / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

        email_body = "\n".join(
            [
                "MNQ plain v2b %s HP %s weekly charts complete." % (BOOK, OVERLAY),
                "Hub: %s" % hub,
                "Weeks: %d | Net: $%.0f | Mean/median week: $%.0f / $%.0f"
                % (len(week_df), float(week_df["net_usd"].sum()), exp["net_mean"], exp["net_median"]),
                "Win/lose weeks: %d / %d | max lose streak: %d"
                % (exp["winning_weeks"], exp["losing_weeks"], exp["max_lose_streak"]),
                "HP skips %d/%d days; sacrificed $%.0f net; stress protection $%.0f"
                % (skip["skipped_days"], skip["baseline_days"], skip["pnl_sacrificed"], skip["protection_dd"]),
                "$5k year/6mo: %s / %s | monthly blowout@5k: %.1f%%"
                % ("OK" if year_ok else "RISK", "OK" if half_ok else "RISK", blow5),
            ]
        )
        (hub / "EMAIL.txt").write_text(email_body + "\n", encoding="utf-8")
        complete_run(
            rid,
            hub_path=hub,
            net_usd=float(week_df["net_usd"].sum()),
            stress_dd_usd=float(skip["hp_stress_dd"]),
            trades=int(week_df["campaigns"].sum()),
            notes="weeks=%d mean_week=%.2f" % (len(week_df), float(exp["net_mean"])),
            meta={"overlay": OVERLAY, "n_weeks": len(week_df)},
        )
        if email:
            send_email(
                subject="potions: MNQ v2b HP weekly charts (mean week $%.0f)" % float(exp["net_mean"]),
                body=email_body + "\n",
            )
        print("wrote %s" % (hub / "SUMMARY.md"), flush=True)
        return hub
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        err = traceback.format_exc()
        (hub / "FAILED.txt").write_text(err, encoding="utf-8")
        if email:
            send_email(subject="potions: MNQ v2b HP weekly charts FAILED", body=err[-4000:])
        raise


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--book", default="S_1_1_0", help="Sizing book, e.g. S_1_1_0 or S_0_1_0")
    ap.add_argument("--overlay", default=None, help="HP overlay slug (default: BEST.json or preset)")
    ap.add_argument("--hub", type=Path, default=None)
    ap.add_argument("--hp-state", type=Path, default=None)
    ap.add_argument("--base-state", type=Path, default=None)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--max-weeks", type=int, default=None)
    ap.add_argument("--skip-charts", action="store_true")
    ap.add_argument("--email", action="store_true")
    args = ap.parse_args(argv)
    configure_book(
        str(args.book),
        overlay=args.overlay,
        hub=args.hub,
        hp_state=args.hp_state,
        base_state=args.base_state,
    )
    print(
        "configured book=%s overlay=%s entry_qty=%d\n  hub=%s\n  hp=%s\n  base=%s"
        % (BOOK, OVERLAY, ENTRY_QTY, HUB, HP_STATE, BASE_STATE),
        flush=True,
    )
    run(
        workers=int(args.workers),
        max_weeks=args.max_weeks,
        skip_charts=bool(args.skip_charts),
        email=bool(args.email),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
