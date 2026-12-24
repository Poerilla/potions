"""US30 fib70_cont Monday OR + Monthly ORB chart packs.

Gate: do **not** emit fib70 trade charts unless a causal availability audit
passes on the equity-index matrix US30 Monday opt tape.

Also builds all Monthly ORB month charts for ``us30_monthly_oco_S_1_1_3``
(top US30 OCO cell in the equity-index matrix) and emails ~50 samples of each.

Usage::

  export PYTHONPATH="/home/tester/hsm:/home/tester/hsm/potions/v20-python/src"
  python -m live.us30_fib70_monthly_orb_chart_packs --email
  python -m live.us30_fib70_monthly_orb_chart_packs --causal-only
  python -m live.us30_fib70_monthly_orb_chart_packs --monthly-only --email
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import random
import shutil
import traceback
import zipfile
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.patches import Rectangle

from .build_nq_1m_10am_open_sample_charts import plot_candles
from .fx_data import load_fx_1m_by_ny_date
from .instrument_deep_check import load_campaigns, _resolve_paths
from .nasdaq_monday_monthly_native_or_width import Book, _score
from .nasdaq_monday_or_filter_variety import (
    NY,
    OR_SESSIONS,
    _asof,
    _build_weekly_st,
    _ensure_hourly,
    _load_campaigns as _load_filter_campaigns,
    _load_daily,
    _week_to_date_hl,
    annotate_book,
)
from .notify_email import send_email
from .nq_v2b_prior_opposed_15m_charts import FillTrade, _draw_v2b_trade, _load_v2b_fill_groups
from .run_ledger import begin_run, complete_run, fail_run, log_run


REPO = Path(__file__).resolve().parents[1]
MATRIX = REPO / "live/state/equity_index_monday_monthly_orb_matrix"
MONDAY_STATE = MATRIX / "states/us30_monday_m3_s3_r2_opt"
MONTHLY_STATE = MATRIX / "states/us30_monthly_oco_S_1_1_3"
OUT = MATRIX / "chart_packs"
FIB_OUT = OUT / "us30_monday_fib70_cont"
MONTHLY_OUT = OUT / "us30_monthly_oco_S_1_1_3"
CAUSAL_OUT = OUT / "us30_fib70_cont_causal"
EXPECTED = {
    "n": 632,
    "net_usd": 38509.0,
    "closed_ns": 7.33,
    "delta_ns": 4.19,
}
REALISM = (
    "Realism baseline: slippage=1 tick, fee=$1.50/RT, stop gap-through ON, "
    "stop-first same-bar, OCO-collapsed risk."
)


def _progress(msg: str) -> None:
    print(msg, flush=True)


# ---------------------------------------------------------------------------
# Causal gate
# ---------------------------------------------------------------------------


def _us30_monday_book() -> Book:
    return Book(
        "us30_monday_opt",
        "US30 Monday OR M3_S3_R2 opt",
        "monday",
        "US30",
        MONDAY_STATE,
        1.0,
        0.1,
        "replay",
    )


def run_fib70_causal_audit() -> Dict[str, Any]:
    CAUSAL_OUT.mkdir(parents=True, exist_ok=True)
    rid = begin_run(
        run_class="audit",
        variant_slug="us30_monday_fib70_cont_causal",
        instrument="US30",
        hub_path=str(CAUSAL_OUT.relative_to(REPO)),
        meta={"filter": "fib70_cont", "gate": "available_at<=entry_ts"},
    )
    try:
        book = _us30_monday_book()
        camps = _load_filter_campaigns(book)
        annotated = annotate_book(book, camps)
        annotated.to_csv(CAUSAL_OUT / "annotated_us30_monday_opt.csv", index=False)

        # Rebuild feature tables with explicit availability for violation checks.
        daily = _load_daily("US30")
        hourly = _ensure_hourly("US30")
        weekly_st = _build_weekly_st(daily)
        wtd = _week_to_date_hl(hourly)

        df = camps.copy()
        df["entry_ts"] = pd.to_datetime(df["entry_ts"], utc=True).dt.tz_convert(NY)
        weekly_feat = weekly_st.copy()
        weekly_feat["weekly_available_at"] = weekly_feat["available_at"]
        df = _asof(
            df,
            weekly_feat,
            ["st_side", "w_high", "w_low", "w_mid", "w_range", "weekly_available_at"],
        )
        wtd_feat = wtd.copy()
        wtd_feat["wtd_available_at"] = wtd_feat["available_at"]
        df = _asof(df, wtd_feat, ["wtd_high", "wtd_low", "wtd_available_at"])

        df["fib70_long"] = df["w_low"] + 0.70 * df["w_range"]
        df["fib70_short"] = df["w_high"] - 0.70 * df["w_range"]
        recomputed = (
            ((df["side"] == "long") & (df["wtd_high"] >= df["fib70_long"]))
            | ((df["side"] == "short") & (df["wtd_low"] <= df["fib70_short"]))
        ).fillna(False)
        annotated_flag = (
            annotated.set_index("trade_id")["fib70_cont"].reindex(df["trade_id"]).fillna(False).astype(bool).to_numpy()
        )
        mismatch = int((recomputed.to_numpy() != annotated_flag).sum())

        violations: List[Dict[str, Any]] = []
        for row in df.itertuples(index=False):
            entry = pd.Timestamp(row.entry_ts)
            for name, av in (
                ("weekly_st_prior_week", getattr(row, "weekly_available_at", pd.NaT)),
                ("wtd_hl", getattr(row, "wtd_available_at", pd.NaT)),
            ):
                if pd.isna(av):
                    violations.append(
                        {
                            "trade_id": row.trade_id,
                            "feature": name,
                            "entry_ts": str(entry),
                            "available_at": None,
                            "violation": "missing_available_at",
                        }
                    )
                    continue
                av_ts = pd.Timestamp(av)
                if av_ts.tzinfo is None:
                    av_ts = av_ts.tz_localize(NY)
                else:
                    av_ts = av_ts.tz_convert(NY)
                if av_ts > entry:
                    violations.append(
                        {
                            "trade_id": row.trade_id,
                            "feature": name,
                            "entry_ts": str(entry),
                            "available_at": str(av_ts),
                            "violation": "available_at_after_entry",
                        }
                    )

        # Independent truncate-at-entry check on a sample of keepers + rejects.
        hourly_ny = hourly.copy()
        hourly_ny["ts"] = pd.to_datetime(hourly_ny["ts"], utc=True).dt.tz_convert(NY)
        hourly_ny["available_at"] = hourly_ny["ts"] + pd.Timedelta(hours=1)
        hourly_ny = hourly_ny.sort_values("available_at")
        sample_ids = list(df.loc[recomputed, "trade_id"].head(80)) + list(
            df.loc[~recomputed, "trade_id"].head(40)
        )
        indep_mismatch = 0
        for tid in sample_ids:
            row = df.loc[df["trade_id"] == tid].iloc[0]
            entry = pd.Timestamp(row["entry_ts"])
            expected_keep = bool(recomputed.loc[df["trade_id"] == tid].iloc[0])
            prior = hourly_ny[hourly_ny["available_at"] <= entry]
            if prior.empty or pd.isna(row["w_high"]) or pd.isna(row["w_low"]):
                indep_mismatch += 1
                continue
            week_start = (entry.normalize() - pd.Timedelta(days=int(entry.dayofweek))).tz_localize(None)
            prior_dates = prior["ts"].dt.tz_convert(NY)
            prior_week_starts = (
                prior_dates.dt.normalize().dt.tz_localize(None)
                - pd.to_timedelta(prior_dates.dt.dayofweek, unit="D")
            )
            week = prior.loc[prior_week_starts == week_start]
            if week.empty:
                indep_mismatch += 1
                continue
            wtd_high = float(week["high"].max())
            wtd_low = float(week["low"].min())
            fib_long = float(row["w_low"]) + 0.70 * float(row["w_range"])
            fib_short = float(row["w_high"]) - 0.70 * float(row["w_range"])
            keep = (row["side"] == "long" and wtd_high >= fib_long) or (
                row["side"] == "short" and wtd_low <= fib_short
            )
            if bool(keep) != expected_keep:
                indep_mismatch += 1

        kept = annotated.loc[annotated["fib70_cont"].fillna(False)].copy()
        base = _score(annotated)
        filt = _score(kept if not kept.empty else annotated.iloc[0:0])
        engine_viol_path = MONDAY_STATE / "causality_violations.csv"
        engine_viol_n = 0
        if engine_viol_path.exists():
            eng = pd.read_csv(engine_viol_path)
            engine_viol_n = int(len(eng))

        metrics = {
            "n": int(filt["trades"]),
            "net_usd": float(filt["net_usd"]),
            "closed_ns": float(filt["closed_ns"]),
            "delta_ns": float(filt["closed_ns"] - base["closed_ns"]),
            "base_ns": float(base["closed_ns"]),
            "base_n": int(base["trades"]),
        }
        metric_ok = (
            metrics["n"] == EXPECTED["n"]
            and abs(metrics["net_usd"] - EXPECTED["net_usd"]) < 1.0
            and abs(metrics["closed_ns"] - EXPECTED["closed_ns"]) < 0.02
            and abs(metrics["delta_ns"] - EXPECTED["delta_ns"]) < 0.02
        )
        passed = (
            len(violations) == 0
            and mismatch == 0
            and indep_mismatch == 0
            and engine_viol_n == 0
            and metric_ok
        )
        report = {
            "passed": passed,
            "metrics": metrics,
            "expected": EXPECTED,
            "metric_ok": metric_ok,
            "availability_violations": len(violations),
            "annotation_recompute_mismatch": mismatch,
            "independent_sample_mismatch": indep_mismatch,
            "engine_causality_violations": engine_viol_n,
            "causality_rule": "event_ts <= available_at_ts <= entry_ts",
            "fib70_rule": "prior_week_HL_fib070_swept_in_current_week_before_entry (hourly WTD)",
            "state_root": str(MONDAY_STATE.relative_to(REPO)),
        }
        pd.DataFrame(violations).to_csv(CAUSAL_OUT / "availability_violations.csv", index=False)
        (CAUSAL_OUT / "CAUSAL_AUDIT.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        lines = [
            "# US30 Monday OR · fib70_cont causal audit",
            "",
            "**PASS**" if passed else "**FAIL**",
            "",
            "- Rule: `event_ts <= available_at_ts <= entry_ts`",
            "- Fib70: prior-week H/L fib0.70 swept in current week before entry (hourly WTD)",
            "- State: `%s`" % report["state_root"],
            "",
            "| Metric | Observed | Expected |",
            "|---|---:|---:|",
            "| n | %d | %d |" % (metrics["n"], EXPECTED["n"]),
            "| net | $%.0f | $%.0f |" % (metrics["net_usd"], EXPECTED["net_usd"]),
            "| closed N/S | %.2f | %.2f |" % (metrics["closed_ns"], EXPECTED["closed_ns"]),
            "| ΔN/S | %+.2f | %+.2f |" % (metrics["delta_ns"], EXPECTED["delta_ns"]),
            "",
            "- Availability violations: **%d**" % len(violations),
            "- Annotation recompute mismatch: **%d**" % mismatch,
            "- Independent sample mismatch: **%d**" % indep_mismatch,
            "- Engine causality_violations rows: **%d**" % engine_viol_n,
            "",
        ]
        text = "\n".join(lines)
        (CAUSAL_OUT / "CAUSAL_AUDIT.md").write_text(text + "\n", encoding="utf-8")
        (CAUSAL_OUT / "EMAIL.txt").write_text(text + "\n", encoding="utf-8")
        complete_run(
            rid,
            net_usd=metrics["net_usd"],
            ns=metrics["closed_ns"],
            trades=metrics["n"],
            notes="fib70_cont causal %s" % ("PASS" if passed else "FAIL"),
        )
        _progress("CAUSAL %s n=%d net=$%.0f N/S=%.2f Δ=%.2f viol=%d" % (
            "PASS" if passed else "FAIL",
            metrics["n"],
            metrics["net_usd"],
            metrics["closed_ns"],
            metrics["delta_ns"],
            len(violations),
        ))
        return report
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        raise


# ---------------------------------------------------------------------------
# Monday fib70 trade charts (sample-100 two-panel 1m)
# ---------------------------------------------------------------------------


def _day_frame(gby: Dict[date, pd.DataFrame], session: date) -> pd.DataFrame:
    frames = []
    for d in (session - timedelta(days=1), session, session + timedelta(days=1)):
        raw = gby.get(d)
        if raw is None or raw.empty:
            continue
        day = raw.copy()
        if day.index.tz is None:
            day.index = day.index.tz_localize(NY)
        else:
            day.index = day.index.tz_convert(NY)
        frames.append(day)
    if not frames:
        return pd.DataFrame()
    out = pd.concat(frames).sort_index()
    return out[~out.index.duplicated(keep="last")]


def _window_for_trade(entry_ts: pd.Timestamp, exit_ts: pd.Timestamp) -> Tuple[pd.Timestamp, pd.Timestamp]:
    """Entry-anchored chart window.

    Multi-day holds (e.g. week_end exit days later) must **not** stretch the x-axis
    to the far exit — that leaves a huge empty right margin. Same-day exits keep a
    short post-exit pad; cross-day exits clip to the entry session afternoon.
    """
    entry_ts = pd.Timestamp(entry_ts)
    exit_ts = pd.Timestamp(exit_ts)
    if entry_ts.tzinfo is None:
        entry_ts = entry_ts.tz_localize(NY)
    else:
        entry_ts = entry_ts.tz_convert(NY)
    if exit_ts.tzinfo is None:
        exit_ts = exit_ts.tz_localize(NY)
    else:
        exit_ts = exit_ts.tz_convert(NY)

    start = entry_ts - pd.Timedelta(minutes=60)
    same_day = entry_ts.date() == exit_ts.date()
    if same_day:
        # End at exit — no post-exit dead air on the right.
        end = max(entry_ts, exit_ts) + pd.Timedelta(minutes=2)
    else:
        # Multi-day / week_end: entry neighborhood only (exit is annotated, not plotted).
        end = entry_ts + pd.Timedelta(hours=2, minutes=30)
    if end - start > pd.Timedelta(hours=5):
        end = start + pd.Timedelta(hours=5)
    return start, end


def _clip_fills_to_window(fills: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    if fills is None or fills.empty:
        return fills
    out = fills.copy()
    ts = pd.to_datetime(out["ts"], utc=True)
    if start.tzinfo is not None:
        ts = ts.dt.tz_convert(start.tz)
    out = out.assign(_ts=ts)
    clipped = out[(out["_ts"] >= start) & (out["_ts"] <= end)].drop(columns=["_ts"])
    return clipped


def _level_near_price(
    candles: pd.DataFrame,
    level: float,
    *,
    trade_prices: Sequence[float] = (),
    pad_frac: float = 0.08,
) -> bool:
    """Keep a level only if price interacted with it or it sits near the visible trade range.

    Far prior-week / fib lines that sit hundreds of points off the candle window are
    dropped so the y-axis stays tight on the trade (no empty whitespace).
    """
    if candles is None or candles.empty or not np.isfinite(level):
        return False
    lo = float(candles["low"].min())
    hi = float(candles["high"].max())
    for px in trade_prices:
        if px is None or not np.isfinite(px):
            continue
        lo = min(lo, float(px))
        hi = max(hi, float(px))
    span = max(hi - lo, 1.0)
    pad = pad_frac * span
    if (lo - pad) <= level <= (hi + pad):
        return True
    # Any 1m bar whose range crossed the level counts as interaction.
    return bool(((candles["low"] <= level) & (candles["high"] >= level)).any())


def build_fib70_trade_charts(*, force: bool, limit: Optional[int] = None) -> Dict[str, Any]:
    if force and FIB_OUT.exists():
        shutil.rmtree(FIB_OUT)
    charts_dir = FIB_OUT / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)

    ann_path = CAUSAL_OUT / "annotated_us30_monday_opt.csv"
    if not ann_path.exists():
        ann_path = MATRIX / "annotated/us30_monday_opt.csv"
    annotated = pd.read_csv(ann_path)
    kept = annotated.loc[annotated["fib70_cont"].fillna(False)].copy()
    paths = _resolve_paths(MONDAY_STATE, None, "US30 Monday OR fib70_cont")
    campaigns = load_campaigns(paths)
    camps = campaigns[campaigns["trade_id"].isin(kept["trade_id"])].sort_values("entry_ts").reset_index(drop=True)
    if limit is not None:
        camps = camps.head(int(limit))

    one_m = REPO / "fx/us30_1m.csv"
    _progress("Loading US30 1m for %d fib70 charts..." % len(camps))
    gby = load_fx_1m_by_ny_date(one_m, "US30")
    fill_groups = _load_v2b_fill_groups(MONDAY_STATE / "fills.csv")

    # Overlay fib levels from annotated tape when present.
    fib_by_id = annotated.set_index("trade_id")

    manifest: List[Dict[str, Any]] = []
    for i, row in enumerate(camps.itertuples(index=False), start=1):
        session = date.fromisoformat(str(row.session))
        entry_ts = pd.Timestamp(row.entry_ts)
        exit_ts = pd.Timestamp(row.exit_ts)
        if entry_ts.tzinfo is None:
            entry_ts = entry_ts.tz_localize(NY)
        else:
            entry_ts = entry_ts.tz_convert(NY)
        if exit_ts.tzinfo is None:
            exit_ts = exit_ts.tz_localize(NY)
        else:
            exit_ts = exit_ts.tz_convert(NY)
        fills_df = fill_groups.get(str(row.trade_id))
        if fills_df is not None and not fills_df.empty:
            # Prefer fill tape times (campaign exit_ts can invert on scale-out books).
            entries = fills_df[fills_df["reason"].astype(str).isin(["entry", "runner_entry"])]
            exits = fills_df[~fills_df["reason"].astype(str).isin(["entry", "runner_entry"])]
            if not entries.empty:
                entry_ts = pd.Timestamp(entries["ts"].min())
                if entry_ts.tzinfo is None:
                    entry_ts = entry_ts.tz_localize("UTC").tz_convert(NY)
                else:
                    entry_ts = entry_ts.tz_convert(NY)
            if not exits.empty:
                exit_ts = pd.Timestamp(exits["ts"].max())
                if exit_ts.tzinfo is None:
                    exit_ts = exit_ts.tz_localize("UTC").tz_convert(NY)
                else:
                    exit_ts = exit_ts.tz_convert(NY)
            session = entry_ts.tz_convert(NY).date()
        day = _day_frame(gby, session)
        if day.empty:
            continue
        start, end = _window_for_trade(entry_ts, exit_ts)
        candles = day[(day.index >= start) & (day.index <= end)]
        if candles.empty:
            # Fallback: full session day frame.
            candles = day
        if candles.empty:
            continue
        # Same-day: drop trailing bars past exit so the right edge is the trade,
        # not empty post-exit grid. Multi-day windows are already entry-centered.
        if pd.Timestamp(exit_ts) <= pd.Timestamp(candles.index[-1]) + pd.Timedelta(minutes=1):
            last_event = max(pd.Timestamp(entry_ts), pd.Timestamp(exit_ts))
            if last_event.tzinfo is None and candles.index.tz is not None:
                last_event = last_event.tz_localize(candles.index.tz)
            elif last_event.tzinfo is not None and candles.index.tz is not None:
                last_event = last_event.tz_convert(candles.index.tz)
            trimmed = candles[candles.index <= last_event + pd.Timedelta(minutes=2)]
            if not trimmed.empty:
                candles = trimmed
        outcome = "win" if float(row.net_usd) > 0 else "loss"
        fname = "%04d_%s_%s_%s.png" % (i, session.isoformat(), row.side, outcome)
        out_path = charts_dir / fname
        if force or not out_path.exists():
            # Price-only panel (no empty volume box) so the trade fills the frame.
            fig, ax = plt.subplots(figsize=(18, 8.5))
            candle_width = (1 / (24 * 60)) * 0.72
            plot_candles(ax, candles, width_days=candle_width)
            # Same x encoding as plot_candles (date2num on index datetimes).
            xnums = mdates.date2num(candles.index.to_pydatetime())

            x0 = pd.Timestamp(candles.index[0])
            x1 = pd.Timestamp(candles.index[-1])
            exit_beyond = pd.Timestamp(exit_ts) > x1 + pd.Timedelta(minutes=1)

            exit_price = float(row.entry_price)
            fills_draw = _clip_fills_to_window(fills_df, x0, x1) if fills_df is not None else None
            if fills_df is not None and not fills_df.empty:
                exits_all = fills_df[fills_df["reason"].astype(str) != "entry"]
                if not exits_all.empty:
                    exit_price = float(exits_all.iloc[-1]["price"])

            color = "#006dce" if str(row.side) == "long" else "#7b3fb2"
            marker = "^" if str(row.side) == "long" else "v"
            if exit_beyond:
                # Entry-only markers — do not plant an exit vline on the right edge.
                ax.scatter([entry_ts], [float(row.entry_price)], s=115, color=color, marker=marker, zorder=11)
                ax.axvline(entry_ts, color=color, linewidth=1.5, alpha=0.85)
                if fills_draw is not None and not fills_draw.empty:
                    for _, fr in fills_draw[fills_draw["reason"].astype(str) != "entry"].iterrows():
                        ax.scatter(
                            [pd.Timestamp(fr["ts"])],
                            [float(fr["price"])],
                            s=58,
                            color=color,
                            marker="x",
                            zorder=10,
                        )
                ax.annotate(
                    "exit later\n(%s)" % (pd.Timestamp(exit_ts).tz_convert(NY).strftime("%m-%d %H:%M"),),
                    xy=(x1, float(row.entry_price)),
                    xytext=(-6, 16),
                    textcoords="offset points",
                    fontsize=7,
                    color="#475569",
                    ha="right",
                    va="bottom",
                )
            else:
                draw_exit_ts = min(pd.Timestamp(exit_ts), x1)
                if draw_exit_ts.tzinfo is None and x1.tzinfo is not None:
                    draw_exit_ts = draw_exit_ts.tz_localize(x1.tz)
                elif draw_exit_ts.tzinfo is not None and x1.tzinfo is not None:
                    draw_exit_ts = draw_exit_ts.tz_convert(x1.tz)
                trade = FillTrade(
                    trade_id=str(row.trade_id),
                    side=str(row.side),
                    entry_ts=entry_ts,
                    entry_price=float(row.entry_price),
                    exit_ts=draw_exit_ts,
                    exit_price=exit_price,
                    net_usd=float(row.net_usd),
                )
                if fills_draw is not None and not fills_draw.empty:
                    _draw_v2b_trade(ax, trade, fills_draw)
                else:
                    ax.scatter([trade.entry_ts], [trade.entry_price], s=115, color=color, marker=marker, zorder=11)
                    ax.scatter([draw_exit_ts], [exit_price], s=90, color=color, marker="x", zorder=11)
                    ax.axvline(trade.entry_ts, color=color, linewidth=1.5, alpha=0.85)

            y_vals = [
                float(candles["low"].min()),
                float(candles["high"].max()),
                float(row.entry_price),
                float(exit_price),
            ]
            # Fib70 / prior-week levels: only those near or interacting with this window.
            if str(row.trade_id) in fib_by_id.index:
                fr = fib_by_id.loc[str(row.trade_id)]
                for col, lvl_color, label in (
                    ("fib70_long", "#0057b8", "fib70 long"),
                    ("fib70_short", "#7b3fb2", "fib70 short"),
                    ("w_high", "#455a64", "prior W high"),
                    ("w_low", "#455a64", "prior W low"),
                ):
                    if col not in fr or pd.isna(fr[col]):
                        continue
                    lvl = float(fr[col])
                    if not _level_near_price(
                        candles,
                        lvl,
                        trade_prices=(float(row.entry_price), exit_price),
                    ):
                        continue
                    ax.axhline(
                        lvl,
                        color=lvl_color,
                        linewidth=0.9,
                        alpha=0.7,
                        linestyle="--" if "fib" in col else ":",
                    )
                    ax.text(candles.index[0], lvl, " " + label, color=lvl_color, fontsize=7, va="bottom")
                    y_vals.append(lvl)

            y_lo, y_hi = min(y_vals), max(y_vals)
            pad = max(0.04 * (y_hi - y_lo), 5.0)
            ax.set_ylim(y_lo - pad, y_hi + pad)
            ax.set_title(
                "US30 Monday OR M3_S3_R2 opt · fib70_cont | %s %s | %s | net %+.0f | %s"
                % (session.isoformat(), row.side, outcome.upper(), float(row.net_usd), row.exit_reasons)
            )
            ax.grid(True, color="#e2e2e2", linewidth=0.55, alpha=0.75)
            handles, labels = ax.get_legend_handles_labels()
            if handles:
                ax.legend(loc="upper left", fontsize=8)
            ax.xaxis.set_major_locator(mdates.MinuteLocator(byminute=[0, 30], tz=candles.index.tz))
            ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=candles.index.tz))
            for label in ax.get_xticklabels():
                label.set_rotation(90)
                label.set_fontsize(7)
            # Flush x to the plotted candle x-values (include half bar width).
            half = candle_width / 2.0
            ax.set_autoscalex_on(False)
            ax.set_xlim(float(xnums[0]) - half, float(xnums[-1]) + half)
            ax.margins(x=0.0)
            ax.set_xmargin(0.0)
            fig.text(0.01, 0.005, REALISM + " | causal fib70_cont sit-out on Monday OR opt tape", fontsize=6.5, color="#475569")
            fig.subplots_adjust(left=0.06, right=0.995, top=0.93, bottom=0.12)
            fig.savefig(out_path, dpi=135)
            plt.close(fig)
        manifest.append(
            {
                "idx": i,
                "session": session.isoformat(),
                "trade_id": str(row.trade_id),
                "side": row.side,
                "outcome": outcome,
                "net_usd": float(row.net_usd),
                "entry_ts": str(entry_ts),
                "exit_ts": str(exit_ts),
                "chart": "charts/%s" % fname,
            }
        )
        if i % 25 == 0:
            _progress("  fib70 charted %d/%d" % (i, len(camps)))

    pd.DataFrame(manifest).to_csv(FIB_OUT / "chart_manifest.csv", index=False)
    lines = [
        "# US30 Monday OR · fib70_cont trade charts",
        "",
        "- Filter: prior-week fib0.70 continuation sweep (causal WTD)",
        "- Book: `us30_monday_m3_s3_r2_opt`",
        "- Trades charted: **%d** / expected 632" % len(manifest),
        "- Net on charted set: **$%.0f**" % sum(r["net_usd"] for r in manifest),
        "",
        "| # | session | side | out | net | chart |",
        "|---:|---|---|---|---:|---|",
    ]
    for r in manifest:
        lines.append(
            "| %d | %s | %s | %s | %+.0f | [%s](%s) |"
            % (r["idx"], r["session"], r["side"], r["outcome"], r["net_usd"], Path(r["chart"]).name, r["chart"])
        )
    (FIB_OUT / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    zip_path = FIB_OUT / "us30_fib70_cont_all_charts.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(FIB_OUT / "INDEX.md", arcname="INDEX.md")
        zf.write(FIB_OUT / "chart_manifest.csv", arcname="chart_manifest.csv")
        for r in manifest:
            zf.write(FIB_OUT / r["chart"], arcname=r["chart"])
    meta = {"charts": len(manifest), "hub": str(FIB_OUT), "zip": str(zip_path), "net_usd": sum(r["net_usd"] for r in manifest)}
    (FIB_OUT / "RUN_META.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    _progress("Wrote %d fib70 charts → %s" % (len(manifest), FIB_OUT))
    return meta


# ---------------------------------------------------------------------------
# Monthly ORB charts (daily candles / month)
# ---------------------------------------------------------------------------


class _Bar:
    __slots__ = ("ts", "open", "high", "low", "close", "volume")

    def __init__(self, ts: str, open: float, high: float, low: float, close: float, volume: float):
        self.ts = ts
        self.open = open
        self.high = high
        self.low = low
        self.close = close
        self.volume = volume

    @property
    def day(self) -> date:
        return datetime.fromisoformat(str(self.ts).replace("Z", "+00:00")[:10]).date()


class _Fill:
    __slots__ = ("trade_id", "side", "quantity", "price", "ts", "reason")

    def __init__(self, trade_id: str, side: str, quantity: int, price: float, ts: str, reason: str):
        self.trade_id = trade_id
        self.side = side
        self.quantity = quantity
        self.price = price
        self.ts = ts
        self.reason = reason

    @property
    def is_entry(self) -> bool:
        return self.reason in {"entry", "runner_entry"}

    @property
    def month_key(self) -> str:
        d = datetime.fromisoformat(str(self.ts).replace("Z", "+00:00")[:10]).date()
        return "%04d-%02d" % (d.year, d.month)


def _load_daily_bars(path: Path) -> List[_Bar]:
    rows = list(csv.DictReader(path.open(encoding="utf-8")))
    bars = [
        _Bar(
            ts=str(r.get("ts") or r.get("ts_event") or ""),
            open=float(r["open"]),
            high=float(r["high"]),
            low=float(r["low"]),
            close=float(r["close"]),
            volume=float(r.get("volume") or 0.0),
        )
        for r in rows
    ]
    bars.sort(key=lambda b: b.ts)
    return bars


def _load_fills_list(path: Path) -> List[_Fill]:
    rows = list(csv.DictReader(path.open(encoding="utf-8")))
    fills = [
        _Fill(
            trade_id=str(r["trade_id"]),
            side=str(r["side"]),
            quantity=int(float(r["quantity"] or 0)),
            price=float(r["price"] or 0),
            ts=str(r["ts"]),
            reason=str(r["reason"]),
        )
        for r in rows
    ]
    fills.sort(key=lambda f: (f.ts, f.trade_id, f.reason))
    return fills


def _plot_month_candles(ax: Any, bars: Sequence[_Bar]) -> Dict[str, int]:
    x_map: Dict[str, int] = {}
    width = 0.62 if len(bars) > 40 else 0.72
    if bars:
        price_span = max(b.high for b in bars) - min(b.low for b in bars)
        min_body = max(price_span * 0.001, 1e-8)
    else:
        min_body = 1e-8
    for idx, bar in enumerate(bars):
        key = bar.ts[:10]
        x_map[key] = idx
        up = bar.close >= bar.open
        color = "#089981" if up else "#f23645"
        ax.vlines(idx, bar.low, bar.high, color=color, linewidth=1.0, alpha=0.95)
        lower = min(bar.open, bar.close)
        height = max(abs(bar.close - bar.open), max((bar.high - bar.low) * 0.015, min_body))
        ax.add_patch(
            Rectangle(
                (idx - width / 2.0, lower),
                width,
                height,
                facecolor=color,
                edgecolor=color,
                linewidth=0.7,
                alpha=0.9,
            )
        )
    ax.set_xlim(-1, max(len(bars), 1))
    return x_map


def _plot_month_fills(ax: Any, x_map: Dict[str, int], fills: Sequence[_Fill]) -> None:
    y_span = ax.get_ylim()[1] - ax.get_ylim()[0]
    bump = y_span * 0.018 if y_span else 1.0
    for fill in fills:
        key = fill.ts[:10]
        if key not in x_map:
            continue
        x = x_map[key]
        marker = "^" if fill.side == "buy" else "v"
        color = "#16a34a" if fill.is_entry else "#dc2626"
        if fill.side == "sell" and fill.is_entry:
            color = "#9333ea"
        if fill.side == "buy" and not fill.is_entry:
            color = "#f97316"
        y = fill.price + (bump if marker == "^" else -bump)
        ax.scatter([x], [fill.price], marker=marker, s=52, color=color, edgecolor="black", linewidth=0.35, zorder=5)
        ax.text(
            x,
            y,
            "%s%d %s" % (fill.side[0].upper(), fill.quantity, fill.reason[:7]),
            fontsize=6,
            ha="center",
            va="bottom" if marker == "^" else "top",
            color=color,
        )


def build_monthly_orb_charts(*, force: bool, limit: Optional[int] = None) -> Dict[str, Any]:
    if force and MONTHLY_OUT.exists():
        shutil.rmtree(MONTHLY_OUT)
    charts_dir = MONTHLY_OUT / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)

    bars = _load_daily_bars(MONTHLY_STATE / "bars/US30_D.csv")
    fills = _load_fills_list(MONTHLY_STATE / "fills.csv")
    campaigns = {}
    camp_path = MONTHLY_STATE / "campaigns.csv"
    if camp_path.exists():
        for row in csv.DictReader(camp_path.open(encoding="utf-8")):
            campaigns[str(row["trade_id"])] = {
                "net_usd": float(row.get("net_usd") or 0.0),
                "session_date": str(row.get("session_date") or ""),
            }
    trade_month = {tid: str(meta.get("session_date") or "")[:7] for tid, meta in campaigns.items()}
    # Prefer campaign session month; fall back to fill calendar month.
    fills_by_month: Dict[str, List[_Fill]] = defaultdict(list)
    for fill in fills:
        mk = trade_month.get(fill.trade_id) or fill.month_key
        if len(mk) >= 7:
            mk = mk[:7]
        fills_by_month[mk].append(fill)

    active = sorted(fills_by_month)
    if limit is not None:
        active = active[: max(int(limit), 0)]

    manifest: List[Dict[str, Any]] = []
    built: List[Path] = []
    for month_key in active:
        year_s, month_s = month_key.split("-")
        year, month = int(year_s), int(month_s)
        month_bars = [b for b in bars if b.day.year == year and b.day.month == month]
        if not month_bars:
            continue
        month_fills = fills_by_month.get(month_key, [])
        month_trade_ids = {f.trade_id for f in month_fills}
        month_net = float(sum(float(campaigns[tid]["net_usd"]) for tid in month_trade_ids if tid in campaigns))
        rel = Path("charts") / year_s / ("%s.png" % month_key)
        out = MONTHLY_OUT / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        if force or not out.exists():
            fig, ax = plt.subplots(figsize=(14, 7))
            x_map = _plot_month_candles(ax, month_bars)
            range_bars = list(month_bars[:OR_SESSIONS])
            if range_bars:
                rh = max(b.high for b in range_bars)
                rl = min(b.low for b in range_bars)
                rv = rh - rl
                ax.axhline(rh, color="#2563eb", linewidth=1.5, label="OR high")
                ax.axhline(rl, color="#9333ea", linewidth=1.5, label="OR low")
                ax.axhline(rh + rv, color="#2563eb", linestyle=":", linewidth=1.0, label="Long TP1")
                ax.axhline(rl - rv, color="#9333ea", linestyle=":", linewidth=1.0, label="Short TP1")
                if len(range_bars) < len(month_bars):
                    ax.axvline(len(range_bars) - 0.5, color="#64748b", linewidth=1.0, alpha=0.7)
            _plot_month_fills(ax, x_map, month_fills)
            ax.set_title(
                "US30 Monthly ORB OCO S_1_1_3 · %s · trades=%d · month net $%.0f"
                % (month_key, len(month_trade_ids), month_net)
            )
            ax.set_ylabel("US30")
            ax.legend(loc="upper left", fontsize=8)
            ax.grid(True, alpha=0.18)
            step = max(len(month_bars) // 8, 1)
            ticks = list(range(0, len(month_bars), step))
            if ticks and ticks[-1] != len(month_bars) - 1:
                ticks.append(len(month_bars) - 1)
            ax.set_xticks(ticks)
            ax.set_xticklabels([month_bars[i].ts[:10] for i in ticks], rotation=30, ha="right", fontsize=8)
            fig.tight_layout()
            fig.text(0.01, 0.005, REALISM + " | equity-index matrix monthly OCO S_1_1_3", fontsize=6.5, color="#475569")
            fig.savefig(out, dpi=150)
            plt.close(fig)
        built.append(out)
        manifest.append(
            {
                "month": month_key,
                "trades": len(month_trade_ids),
                "net_usd": month_net,
                "chart": rel.as_posix(),
            }
        )

    with (MONTHLY_OUT / "chart_manifest.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["month", "trades", "net_usd", "chart"])
        writer.writeheader()
        writer.writerows(manifest)

    lines = [
        "# US30 Monthly ORB OCO S_1_1_3 charts",
        "",
        "- Hub: `live/state/equity_index_monday_monthly_orb_matrix`",
        "- Book: `us30_monthly_oco_S_1_1_3` (top US30 OCO cell; N/S 3.57, net $106k, 157 trades)",
        "- Charts: **%d** months" % len(manifest),
        "- Sum of month nets: **$%.0f**" % sum(r["net_usd"] for r in manifest),
        "",
        "| Month | Trades | Net | Chart |",
        "|---|---:|---:|---|",
    ]
    for row in manifest:
        lines.append(
            "| {month} | {trades} | ${net_usd:,.0f} | [{month}]({chart}) |".format(**row)
        )
    (MONTHLY_OUT / "INDEX.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    zip_path = MONTHLY_OUT / "us30_monthly_oco_S_1_1_3_all_charts.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(MONTHLY_OUT / "INDEX.md", arcname="INDEX.md")
        zf.write(MONTHLY_OUT / "chart_manifest.csv", arcname="chart_manifest.csv")
        for path in built:
            zf.write(path, arcname=path.relative_to(MONTHLY_OUT).as_posix())
    meta = {
        "charts": len(built),
        "hub": str(MONTHLY_OUT),
        "zip": str(zip_path),
        "net_usd": sum(r["net_usd"] for r in manifest),
        "trades": int(sum(r["trades"] for r in manifest)),
    }
    (MONTHLY_OUT / "RUN_META.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    metrics_path = MONTHLY_STATE / "metrics.json"
    if metrics_path.exists():
        m = json.loads(metrics_path.read_text(encoding="utf-8"))
        log_run(
            run_class="chart_pack",
            variant_slug="us30_monthly_oco_S_1_1_3_charts",
            instrument="US30",
            hub_path=str(MONTHLY_OUT.relative_to(REPO)),
            net_usd=m.get("net_usd"),
            stress_dd_usd=m.get("stress_dd_usd"),
            ns=m.get("ns"),
            trades=m.get("trades"),
            notes="monthly ORB all-month charts",
        )
    _progress("Wrote %d monthly charts → %s" % (len(built), MONTHLY_OUT))
    return meta


# ---------------------------------------------------------------------------
# Email samples (~50 from a random contiguous window)
# ---------------------------------------------------------------------------


def _sample_contiguous(paths: Sequence[Path], n: int, *, seed: int) -> List[Path]:
    if not paths:
        return []
    if len(paths) <= n:
        return list(paths)
    rng = random.Random(seed)
    start = rng.randint(0, len(paths) - n)
    return list(paths[start : start + n])


def _email_sample(
    *,
    subject: str,
    body: str,
    chart_paths: Sequence[Path],
    hub: Path,
    n: int,
    seed: int,
) -> None:
    sample = _sample_contiguous(list(chart_paths), n, seed=seed)
    batch_zip = hub / ("email_sample_%d_seed%d.zip" % (len(sample), seed))
    with zipfile.ZipFile(batch_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sample:
            zf.write(path, arcname=path.name)
    atts = [batch_zip] if batch_zip.stat().st_size < 18 * 1024 * 1024 else []
    # If zip too big, attach first chunk of individual PNGs under size budget.
    if not atts:
        size = 0
        for path in sample:
            nbytes = path.stat().st_size
            if size + nbytes > 18 * 1024 * 1024:
                break
            atts.append(path)
            size += nbytes
    full_body = body + "\n\nSample window: %d charts (seed=%d)\nHub: %s\n" % (len(sample), seed, hub)
    (hub / "EMAIL.txt").write_text(full_body + "\n", encoding="utf-8")
    send_email(subject=subject, body=full_body, attachments=atts or None)
    _progress("Emailed %s (%d attachments)" % (subject, len(atts)))


def run(
    *,
    email: bool,
    force: bool,
    causal_only: bool,
    monthly_only: bool,
    fib_only: bool,
    sample_n: int,
    seed: int,
    limit: Optional[int],
) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    fib_meta = None
    monthly_meta = None
    causal = None

    if not monthly_only:
        causal = run_fib70_causal_audit()
        if email:
            send_email(
                subject="potions: US30 fib70_cont causal %s" % ("PASS" if causal["passed"] else "FAIL"),
                body=(CAUSAL_OUT / "EMAIL.txt").read_text(encoding="utf-8"),
                attachments=[CAUSAL_OUT / "CAUSAL_AUDIT.json", CAUSAL_OUT / "availability_violations.csv"],
            )
        if causal_only:
            return 0 if causal["passed"] else 2
        if not causal["passed"]:
            _progress("SKIP fib70 charts — causal audit FAILED")
            if email:
                send_email(
                    subject="potions: US30 fib70 charts SKIPPED (causal FAIL)",
                    body="Causal audit failed; no fib70 trade charts generated.\nHub: %s\n" % CAUSAL_OUT,
                )
        else:
            fib_meta = build_fib70_trade_charts(force=force, limit=limit)
            log_run(
                run_class="chart_pack",
                variant_slug="us30_monday_fib70_cont_charts",
                instrument="US30",
                hub_path=str(FIB_OUT.relative_to(REPO)),
                net_usd=fib_meta.get("net_usd"),
                trades=fib_meta.get("charts"),
                ns=EXPECTED["closed_ns"],
                notes="all fib70_cont trade charts after causal PASS",
            )
            if email:
                charts = sorted((FIB_OUT / "charts").glob("*.png"))
                _email_sample(
                    subject="potions: US30 fib70_cont ~%d trade charts (of %d)"
                    % (min(sample_n, len(charts)), len(charts)),
                    body=(
                        "US30 Monday OR fib70_cont charts ready.\n"
                        "Causal PASS. Metrics: n=632 net=$38,509 closed N/S=7.33 ΔN/S=+4.19\n"
                        "All trades charted under hub; attaching a random contiguous ~%d sample.\n"
                        "Full hub: %s\n" % (sample_n, FIB_OUT)
                    ),
                    chart_paths=charts,
                    hub=FIB_OUT,
                    n=sample_n,
                    seed=seed,
                )

    if not fib_only:
        monthly_meta = build_monthly_orb_charts(force=force, limit=limit)
        if email:
            charts = sorted((MONTHLY_OUT / "charts").rglob("*.png"))
            _email_sample(
                subject="potions: US30 Monthly ORB OCO S_1_1_3 ~%d month charts (of %d)"
                % (min(sample_n, len(charts)), len(charts)),
                body=(
                    "US30 Monthly ORB OCO S_1_1_3 charts ready.\n"
                    "Matrix top OCO cell: 157 trades, net ~$106k, N/S 3.57.\n"
                    "All traded months charted; attaching a random contiguous ~%d sample.\n"
                    "Full hub: %s\n" % (sample_n, MONTHLY_OUT)
                ),
                chart_paths=charts,
                hub=MONTHLY_OUT,
                n=sample_n,
                seed=seed + 1,
            )

    summary = {
        "causal": causal,
        "fib70_charts": fib_meta,
        "monthly_charts": monthly_meta,
    }
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps(summary, indent=2, default=str) + "\n", encoding="utf-8")
    return 0 if (causal is None or causal.get("passed")) else 2


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--causal-only", action="store_true")
    ap.add_argument("--monthly-only", action="store_true")
    ap.add_argument("--fib-only", action="store_true")
    ap.add_argument("--sample-n", type=int, default=50)
    ap.add_argument("--seed", type=int, default=20261217)
    ap.add_argument("--limit", type=int, default=None, help="Debug: cap charts")
    args = ap.parse_args(list(argv) if argv is not None else None)
    try:
        return run(
            email=args.email,
            force=args.force,
            causal_only=args.causal_only,
            monthly_only=args.monthly_only,
            fib_only=args.fib_only,
            sample_n=args.sample_n,
            seed=args.seed,
            limit=args.limit,
        )
    except Exception:
        tb = traceback.format_exc()
        _progress(tb)
        if args.email:
            send_email(subject="potions: US30 fib70/monthly chart packs FAILED", body=tb[-4000:])
        raise


if __name__ == "__main__":
    raise SystemExit(main())
