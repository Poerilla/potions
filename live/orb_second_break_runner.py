"""1_0_1 runner on the tracked second-break cell.

The cell is b2 (5-minute close outside, then a retrace past the midpoint),
stop entry at the opening-range boundary, stop half a range from the fill.
Two contracts enter. One leaves at TP1, one range beyond the broken boundary.
The runner is resimulated on the 1-minute path to k ranges or the cash close,
the same way ``live/st_pmc_runner_length_sweep.py`` resimulates a runner leg.
The half-range stop stays on whichever contract is still open.

k = 3 is the book. The other k values are the length experiment.

  python -m live.orb_second_break_runner --email
"""

from __future__ import annotations

import argparse
import json
from datetime import date, time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .intraday_condition_profile import annotate_campaigns, obv, profile_book, rsi, _resample_ohlcv
from .orb_second_break_study import FEE, TICK, _between, _gap_or_level, _slip, _tick
from .run_ledger import begin_run, complete_run, fail_run
from .sma150_or_touch_replay import MARKETS, load_front

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "orb_second_break"
OUT = HUB / "runner_1_0_1"
DSR = "TRL-2026-00209"
PARENT = "TRL-2026-00208"
NY = "America/New_York"
# None is the cash-close runner, the indefinite leg of the length sweep.
K_GRID = (2.0, 3.0, 4.0, 5.0, None)
PRIMARY_K = 3.0
CELL = {"fail": "b2", "entry": "stop", "risk": "0.5r"}


def _append_dsr() -> None:
    path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
    if any(ln.startswith(DSR + ",") for ln in path.read_text().splitlines()):
        return
    header = next(ln for ln in path.read_text().splitlines() if ln.startswith("trial_id,"))
    fields = header.split(",")
    row = {key: "" for key in fields}
    row.update(
        {
            "trial_id": DSR,
            "entry_date": date.today().isoformat(),
            "analyst": "cursor",
            "trial_class": "EXECUTION_VARIANT",
            "trial_subclass": "orb_second_break_runner_1_0_1",
            "parent_trial_id": PARENT,
            "is_independent": "FALSE",
            "market": "NQ,MNQ",
            "replay_window_start": "2010-06-06",
            "replay_window_end": "2026-11-23",
            "replay_type": "FULL_HISTORY",
            "is_oos": "FALSE",
            "parameters_json": json.dumps({"book": "1_0_1", "cell": CELL, "runner_k": [2, 3, 4, 5, "eod"], "parent": PARENT}),
            "fixed_parameters_ref": "live/orb_second_break_runner.py",
            "num_params_varied": "1",
            "counts_toward_dsr": "TRUE",
            "counts_toward_permutation_test": "FALSE",
            "dsr_weight": "1.00",
            "status": "PENDING",
            "notes": "Post-selection 1_0_1 runner on the b2 stop half-range cell. Runner length sweep. Not an independent trial.",
            "disclosure_review": "FALSE",
        }
    )
    import csv
    with path.open("a", newline="") as fh:
        csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore").writerow(row)


def _mark_dsr_complete() -> None:
    path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
    out = []
    for ln in path.read_text().splitlines():
        if ln.startswith(DSR + ",") and ",PENDING," in ln:
            ln = ln.replace(",PENDING,", ",COMPLETE,", 1)
        out.append(ln)
    path.write_text("\n".join(out) + "\n")


def _path(bar) -> Tuple[float, float, float, float]:
    o, h, l, c = float(bar.open), float(bar.high), float(bar.low), float(bar.close)
    return (o, l, h, c) if c >= o else (o, h, l, c)


def _segments_after_fill(frame: pd.DataFrame, fill_ts: pd.Timestamp, boundary: float, up: bool) -> List[Tuple[float, float, bool]]:
    """Path after the stop fill.

    The parent study opens the position at the end of the segment that crosses
    the opening-range boundary, so that same segment is not an exit. Management
    starts on the next point.
    """
    segs = []  # type: List[Tuple[float, float, bool]]
    prev = None  # type: Optional[float]
    started = False
    rows = list(frame.itertuples(index=False))
    last_i = len(rows) - 1
    for i, bar in enumerate(rows):
        if bar.ts < fill_ts:
            prev = float(bar.close)
            continue
        points = _path(bar)
        for pi, price in enumerate(points):
            price = float(price)
            is_last = i == last_i and pi == len(points) - 1
            if prev is None:
                prev = price
                continue
            if not started:
                if _gap_or_level(prev, price, boundary, up, pi == 0) is not None:
                    started = True
                prev = price
                continue
            segs.append((prev, price, is_last))
            prev = price
    return segs


def _first(prev: float, price: float, levels: Sequence[Tuple[str, float]]) -> Optional[Tuple[str, float]]:
    best = None  # type: Optional[Tuple[float, str, float]]
    for name, level in levels:
        if not _between(prev, price, level):
            continue
        dist = abs(level - prev)
        if best is None or dist < best[0] - 1e-9 or (abs(dist - best[0]) <= 1e-9 and name == "stop"):
            best = (dist, name, level)
    if best is None:
        return None
    return best[1], best[2]


def _unit_pnl(up: bool, entry: float, exit_px: float, point: float) -> float:
    slipped = _slip(exit_px, buy=not up)
    points = (slipped - entry) if up else (entry - slipped)
    return points * point - FEE


def simulate(frame: pd.DataFrame, fill_ts: pd.Timestamp, side: str, fill: float, orh: float, orl: float, k: Optional[float], point: float) -> dict:
    up = side == "long"
    width = orh - orl
    stop = _tick(fill - 0.5 * width if up else fill + 0.5 * width)
    stop = min(stop, fill - TICK) if up else max(stop, fill + TICK)
    tp1 = _tick((orh + width) if up else (orl - width))
    runner_px = None if k is None else _tick((orh + k * width) if up else (orl - k * width))
    boundary = orh if up else orl
    segs = _segments_after_fill(frame, fill_ts, boundary, up)
    tp1_done = False
    runner_done = False
    net = 0.0
    mae = 0.0
    open_qty = 2
    worst = 0.0
    last_price = fill
    tp1_reason = ""
    runner_reason = ""

    def mark(price: float) -> None:
        nonlocal worst
        adv = (fill - price) if up else (price - fill)
        worst = max(worst, adv * open_qty)

    def flatten(price: float) -> None:
        nonlocal open_qty, tp1_done, runner_done, net, tp1_reason, runner_reason
        if not tp1_done:
            net += _unit_pnl(up, fill, price, point)
            tp1_reason = "eod"
            open_qty -= 1
            tp1_done = True
        if open_qty:
            net += _unit_pnl(up, fill, price, point) * open_qty
            runner_reason = "eod"
            open_qty = 0
        runner_done = True

    for prev, price, is_last in segs:
        last_price = price
        mark(stop if _between(prev, price, stop) else price)
        while open_qty:
            levels = [("stop", stop)]
            if not tp1_done:
                levels.append(("tp1", tp1))
            elif runner_px is not None:
                levels.append(("runner", runner_px))
            hit = _first(prev, price, levels)
            if hit is None:
                break
            name, level = hit
            if name == "stop":
                net += _unit_pnl(up, fill, level, point) * open_qty
                if not tp1_done:
                    tp1_reason = "stop"
                runner_reason = "stop"
                open_qty = 0
                tp1_done = runner_done = True
            elif name == "tp1":
                net += _unit_pnl(up, fill, level, point)
                tp1_done = True
                tp1_reason = "tp1"
                open_qty = 1
                prev = level
            else:
                net += _unit_pnl(up, fill, level, point)
                runner_done = True
                runner_reason = "runner_%s" % (("%.0f" % k) if k is not None else "eod")
                open_qty = 0
        if open_qty == 0:
            break
        if is_last and open_qty:
            flatten(price)
    if open_qty:
        last_price = float(frame.iloc[-1]["close"])
        mark(last_price)
        flatten(last_price)
    mae = worst * point
    return {
        "net": net,
        "mae": mae,
        "tp1": tp1_reason,
        "runner": runner_reason,
        "win": int(net > 0),
        "last": last_price,
    }


def _metrics(frame: pd.DataFrame) -> dict:
    if frame.empty:
        return {"trades": 0, "win_rate": 0.0, "tp1_rate": 0.0, "runner_target_rate": 0.0, "net": 0.0, "stress": 0.0, "ns": 0.0}
    equity = peak = 0.0
    stress = 0.0
    ordered = frame.sort_values(["day", "ts"])
    for net, mae in zip(ordered["net"], ordered["mae"]):
        dipped = equity - float(mae)
        stress = min(stress, dipped - peak)
        equity += float(net)
        peak = max(peak, equity)
        stress = min(stress, equity - peak)
    n = len(frame)
    tp1 = int((frame["tp1"] == "tp1").sum())
    targeted = int(frame["runner"].astype(str).str.startswith("runner_").sum())
    return {
        "trades": n,
        "win_rate": float(frame["win"].mean()),
        "tp1_rate": tp1 / float(n),
        "runner_target_rate": targeted / float(n),
        "net": float(frame["net"].sum()),
        "stress": stress,
        "ns": (float(frame["net"].sum()) / abs(stress)) if stress else 0.0,
    }


def _feature_frames(minutes: pd.DataFrame) -> Dict[str, pd.DataFrame]:
    """Same causal frames as the intraday condition profile, built from the front minutes."""
    h = _resample_ohlcv(minutes, "1h")
    d = _resample_ohlcv(minutes, "1D")
    m = _resample_ohlcv(minutes, "5min")
    h["rsi14"] = rsi(h["close"], 14)
    h["obv"] = obv(h["close"], h["volume"])
    h["obv_ma20"] = h["obv"].rolling(20).mean()
    h["obv_cross"] = np.where(h["obv"] > h["obv_ma20"], "obv_above_ma", np.where(h["obv"] < h["obv_ma20"], "obv_below_ma", "obv_flat"))
    h["rsi_bucket"] = pd.cut(h["rsi14"], bins=[-0.1, 30, 45, 55, 70, 100.1], labels=["rsi_le30", "rsi_30_45", "rsi_45_55", "rsi_55_70", "rsi_gt70"]).astype(str)
    h_feat = h[["ts", "rsi14", "rsi_bucket", "obv_cross"]].copy()
    h_feat["ts"] = h_feat["ts"] + pd.Timedelta(hours=1)
    prev = d[["high", "low", "close"]].shift(1)
    d["prev_day_mid"] = (prev["high"] + prev["low"]) / 2.0
    tr = pd.concat([(d["high"] - d["low"]), (d["high"] - d["close"].shift(1)).abs(), (d["low"] - d["close"].shift(1)).abs()], axis=1).max(axis=1)
    d["atr14"] = tr.rolling(14).mean().shift(1)
    d["week"] = d["ts"].dt.to_period("W-SUN")
    d["month"] = d["ts"].dt.to_period("M")
    d = d.join(d.groupby("week", sort=False).agg(w_high=("high", "max"), w_low=("low", "min")).shift(1), on="week")
    d = d.join(d.groupby("month", sort=False).agg(m_high=("high", "max"), m_low=("low", "min")).shift(1), on="month")
    d["prev_week_mid"] = (d["w_high"] + d["w_low"]) / 2.0
    d["prev_month_mid"] = (d["m_high"] + d["m_low"]) / 2.0
    d_feat = d[["ts", "prev_day_mid", "prev_week_mid", "w_high", "w_low", "prev_month_mid", "m_high", "m_low", "atr14"]].copy()
    d_feat["ts"] = d_feat["ts"].dt.normalize() + pd.Timedelta(days=1)
    m["sma9"] = m["close"].rolling(9).mean()
    m["sma21"] = m["close"].rolling(21).mean()
    m["ma_state"] = np.where(m["sma9"] > m["sma21"], "ma_bull", np.where(m["sma9"] < m["sma21"], "ma_bear", "ma_flat"))
    prev_state = pd.Series(m["ma_state"], index=m.index).shift(1)
    m["ma_cross"] = np.where(
        (m["ma_state"] == "ma_bull") & (prev_state != "ma_bull"),
        "ma_cross_up",
        np.where((m["ma_state"] == "ma_bear") & (prev_state != "ma_bear"), "ma_cross_down", "ma_no_cross"),
    )
    m_feat = m[["ts", "ma_state", "ma_cross"]].copy()
    m_feat["ts"] = m_feat["ts"] + pd.Timedelta(minutes=5)
    return {"h1": h_feat.sort_values("ts"), "d1": d_feat.sort_values("ts"), "m5": m_feat.sort_values("ts")}


def _run_market(market: str, minutes: pd.DataFrame, trades: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    point = float(MARKETS[market]["point"])
    clock = minutes["ts"].dt.time
    rth = minutes.loc[(clock >= time(9, 30)) & (clock < time(16, 0))].copy()
    chosen = trades.loc[(trades["market"] == market.upper()) & (trades["fail"] == "b2") & (trades["entry"] == "stop") & (trades["risk"] == "0.5r")].copy()
    chosen["day"] = pd.to_datetime(chosen["day"]).dt.date
    by_day = {day: frame for day, frame in rth.groupby(rth["ts"].dt.date, sort=True)}
    campaigns = []
    print("%s b2 stop trades %d" % (market, len(chosen)), flush=True)
    for i, trade in enumerate(chosen.sort_values("day").itertuples(index=False)):
        day = trade.day
        frame = by_day.get(day)
        if frame is None:
            continue
        orb = frame.loc[(frame["ts"].dt.time >= time(9, 30)) & (frame["ts"].dt.time < time(9, 45))]
        if orb.empty:
            continue
        fill_ts = pd.Timestamp(trade.ts)
        if fill_ts.tzinfo is None:
            fill_ts = fill_ts.tz_localize(NY)
        orh = float(orb["high"].max())
        orl = float(orb["low"].min())
        for k in K_GRID:
            sim = simulate(frame, fill_ts, trade.side, float(trade.fill), orh, orl, k, point)
            campaigns.append(
                {
                    "market": market.upper(),
                    "day": day.isoformat(),
                    "ts": str(fill_ts),
                    "side": trade.side,
                    "fill": float(trade.fill),
                    "orig_tp1": int(trade.outcome == "tp1"),
                    "k": "eod" if k is None else ("%.0f" % k),
                    **sim,
                }
            )
        if (i + 1) % 400 == 0 or i + 1 == len(chosen):
            print("  %s %d/%d" % (market, i + 1, len(chosen)), flush=True)
    all_rows = pd.DataFrame(campaigns)
    primary = all_rows.loc[all_rows["k"] == "3"].copy()
    summary_rows = []
    for k, grp in all_rows.groupby("k"):
        summary_rows.append({"market": market.upper(), "book": "1_0_1", "runner": k, **_metrics(grp)})
    return all_rows, primary, pd.DataFrame(summary_rows)


def _write(summary: pd.DataFrame, profiles: Dict[str, pd.DataFrame]) -> str:
    lines = [
        "# Second-break 1_0_1 runner",
        "",
        "Tracked cell: b2, stop entry at the opening-range boundary, stop half a range from the fill. Book 1_0_1 enters two contracts. One exits at TP1 (one range beyond the broken boundary). The runner exits at k ranges or at the cash close. The half-range stop stays on any contract still open. k = 3 is the named book. The other rows are the runner-length experiment, the same resim the ST+PMC length sweep uses.",
        "",
        "The cell was chosen after the 72-combination grid. This is not an independent test.",
        "",
        "| Market | Book | Runner | Trades | Win% | TP1% | Runner target% | Net | Stress | N/S |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    order = {"2": 2, "3": 3, "4": 4, "5": 5, "eod": 9}
    view = summary.copy()
    view["_o"] = view["runner"].map(lambda v: order.get(str(v), 8))
    for row in view.sort_values(["market", "_o"]).itertuples(index=False):
        lines.append(
            "| %s | %s | %s | %d | %.1f%% | %.1f%% | %.1f%% | %.0f | %.0f | %.2f |"
            % (row.market, row.book, row.runner, row.trades, 100 * row.win_rate, 100 * row.tp1_rate, 100 * row.runner_target_rate, row.net, row.stress, row.ns)
        )
    lines.extend(
        [
            "",
            "## Win-rate conditions on the 3R book",
            "",
            "Same causal features as the intraday condition profile: day of week, week of month, entry hour, 5-minute SMA9/21, hourly RSI14, hourly OBV versus its 20-hour average, daily ATR14 quartile, and prior day/week/month range half. A bucket needs at least 40 campaigns. A row is listed when win rate and average net are both above the 3R book and the win-rate lift is at least 3 points. Diagnostic only. Not a sit-out rule.",
            "",
        ]
    )
    any_lift = False
    for market, prof in profiles.items():
        lines.append("### %s" % market)
        lines.append("")
        base = float(prof["baseline_wr"].iloc[0]) if not prof.empty and "baseline_wr" in prof.columns else 0.0
        lines.append("3R campaign win rate %.1f%%." % (100 * base))
        lines.append("")
        lifted = prof.loc[(prof["wr_lift_pp"] >= 3.0) & (prof["avg_lift"] > 0)] if not prof.empty else prof
        if lifted.empty:
            lines.append("No bucket clears 40 campaigns with a 3-point win-rate lift and a higher average net.")
            lines.append("")
            continue
        any_lift = True
        lines.append("| Feature | Bucket | N | Win% | Lift | Avg net | Avg lift | z |")
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
        for row in lifted.sort_values(["wr_lift_pp", "n"], ascending=[False, False]).head(12).itertuples(index=False):
            lines.append(
                "| %s | %s | %d | %.1f%% | %+.1f pp | %.1f | %+.1f | %.2f |"
                % (row.condition, row.bucket, row.n, 100 * row.wr, row.wr_lift_pp, row.avg_net, row.avg_lift, row.z_wr)
            )
        lines.append("")
    if not any_lift:
        lines.append("Across both markets, no single condition clears that bar.")
        lines.append("")
    lines.append("Research record. Hub: `live/state/orb_second_break/runner_1_0_1`. The tracked one-lot cell stays the research note. This runner is not a live size.")
    lines.append("")
    return "\n".join(lines)


def _self_check() -> None:
    idx = pd.date_range("2024-06-03 10:00", periods=2, freq="1min", tz=NY)
    hit = pd.DataFrame({"ts": idx, "open": [102.0, 98.0], "high": [103.0, 98.0], "low": [98.0, 70.0], "close": [99.0, 70.0]})
    fill = _slip(100.0, buy=False)
    sim = simulate(hit, idx[0], "short", fill, 110.0, 100.0, 3.0, 2.0)
    if sim["tp1"] != "tp1" or not str(sim["runner"]).startswith("runner_"):
        raise RuntimeError("runner self-check failed: %s" % sim)
    stopped = hit.copy()
    stopped.loc[1, ["open", "high", "low", "close"]] = [98.0, 110.0, 97.0, 108.0]
    sim_s = simulate(stopped, idx[0], "short", fill, 110.0, 100.0, 3.0, 2.0)
    if sim_s["tp1"] != "stop" or sim_s["runner"] != "stop":
        raise RuntimeError("stop self-check failed: %s" % sim_s)
    same = pd.DataFrame({"ts": idx, "open": [102.0, 85.0], "high": [103.0, 86.0], "low": [85.0, 84.0], "close": [85.0, 85.0]})
    sim_same = simulate(same, idx[0], "short", fill, 110.0, 100.0, 3.0, 2.0)
    if sim_same["tp1"] == "tp1":
        raise RuntimeError("fill-segment TP1 was counted: %s" % sim_same)


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="1_0_1 runner on the tracked second-break cell.")
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    _self_check()
    _append_dsr()
    OUT.mkdir(parents=True, exist_ok=True)
    rid = begin_run(
        run_class="pandas",
        variant_slug="orb_second_break_runner_1_0_1",
        instrument="NQ,MNQ",
        hub_path=str(OUT.relative_to(REPO)),
        dsr_trial_id=DSR,
        meta={"book": "1_0_1", "cell": CELL, "runner_k": ["2", "3", "4", "5", "eod"]},
    )
    try:
        trades = pd.read_csv(HUB / "trades.csv")
        frames = []
        summaries = []
        profiles = {}
        for market in ("mnq", "nq"):
            print("loading", market, flush=True)
            minutes = load_front(market)
            all_rows, primary, summary = _run_market(market, minutes, trades)
            agree = float(((primary["tp1"] == "tp1") == (primary["orig_tp1"] == 1)).mean()) if len(primary) else 0.0
            print("%s TP1 agreement with the one-lot study %.1f%%" % (market, 100 * agree), flush=True)
            if agree < 0.95:
                raise RuntimeError("%s runner path disagrees with the one-lot TP1 outcomes (%.1f%%)" % (market, 100 * agree))
            frames.append(all_rows)
            summaries.append(summary)
            camp = primary.copy()
            camp["book"] = "orb_b2_stop_0_5r_1_0_1"
            camp["symbol"] = market.upper()
            camp["entry_ts"] = pd.to_datetime(camp["ts"], utc=True).dt.tz_convert(NY)
            camp["entry_price"] = camp["fill"]
            camp["net_usd"] = camp["net"]
            camp["dow"] = camp["entry_ts"].dt.day_name()
            camp["hour_ny"] = camp["entry_ts"].dt.hour
            camp["month_name"] = camp["entry_ts"].dt.month_name()
            camp["week_of_month"] = ((camp["entry_ts"].dt.day - 1) // 7 + 1).astype(int)
            print("  features", market, flush=True)
            annotated = annotate_campaigns(camp, _feature_frames(minutes))
            table, baseline, _notables = profile_book(annotated, min_n=40)
            if not table.empty:
                table.insert(0, "baseline_wr", baseline["wr"])
            profiles[market.upper()] = table
            table.to_csv(OUT / ("hp_%s.csv" % market), index=False)
            primary.to_csv(OUT / ("campaigns_%s_k3.csv" % market), index=False)
            del minutes
        summary = pd.concat(summaries, ignore_index=True)
        summary.to_csv(OUT / "summary.csv", index=False)
        text = _write(summary, profiles)
        (OUT / "SUMMARY.md").write_text(text)
        (OUT / "EMAIL.txt").write_text(text)
        print(text)
        primary_rows = summary.loc[summary["runner"].astype(str) == "3"]
        complete_run(
            rid,
            net_usd=float(primary_rows.loc[primary_rows["market"] == "MNQ", "net"].sum()) if not primary_rows.empty else 0.0,
            stress_dd_usd=float(primary_rows.loc[primary_rows["market"] == "MNQ", "stress"].sum()) if not primary_rows.empty else 0.0,
            ns=float(primary_rows.loc[primary_rows["market"] == "MNQ", "ns"].iloc[0]) if not primary_rows.empty else 0.0,
            trades=int(primary_rows.loc[primary_rows["market"] == "MNQ", "trades"].sum()) if not primary_rows.empty else 0,
            notes="Ledger metrics are the MNQ k=3 1_0_1 book. NQ and the other runner lengths are in summary.csv.",
            meta={"markets": ["MNQ", "NQ"]},
        )
        _mark_dsr_complete()
        if args.email:
            from .notify_email import send_email
            send_email(subject="potions: second-break 1_0_1 runner", body=text)
    except Exception as exc:
        fail_run(rid, notes=str(exc))
        raise


if __name__ == "__main__":
    main()
