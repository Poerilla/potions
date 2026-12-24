"""Second break of the 15-minute opening range after a failed first break.

The question is whether that second break, in the same direction, reaches the
ORB-class TP1 (one opening-range width beyond the broken boundary) before
price trades the other side of the range.

Failure definitions, first come first serve across the two directions:

  a1  price trades outside, then touches the opposing boundary
  a2  price trades outside, then retraces past the midpoint
  b1  a 5-minute bar closes outside, then price touches the opposing boundary
  b2  a 5-minute bar closes outside, then price retraces past the midpoint

Entry, once that direction has failed and breaks again:

  market  next 1-minute open after the second-break signal
  stop    resting stop at the broken boundary, armed when the failure prints
  limit   retest of that boundary after the second break is confirmed

Stop, measured from the fill: one range, half a range, or the breakout
candle (its low on a long, its high on a short). One contract. Flat at the
cash close if neither the target, the stop, nor the opposing boundary has
printed. One tick of adverse slippage and $1.50 commission.

This is a causal 1-minute path study. It is not a promotion replay.

  python -m live.orb_second_break_study --email
  python -m live.orb_second_break_study --market nq --since 2024-06-02 --until 2024-06-14
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import date, time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import pandas as pd

from .run_ledger import begin_run, complete_run, fail_run
from .sma150_or_touch_replay import MARKETS, load_front

REPO = Path(__file__).resolve().parents[1]
HUB = REPO / "live" / "state" / "orb_second_break"
DSR = "TRL-2026-00208"
TICK = 0.25
FEE = 1.50
FAILS = ("a1", "a2", "b1", "b2")
ENTRIES = ("market", "stop", "limit")
RISKS = ("1r", "0.5r", "candle")
CLOSE_FAILS = {"b1", "b2"}
OPP_FAILS = {"a1", "b1"}


def _tick(price: float) -> float:
    return round(float(price) / TICK) * TICK


def _wilson(k: int, n: int) -> Tuple[float, float, float]:
    if n <= 0:
        return 0.0, 0.0, 0.0
    z = 1.96
    p = k / float(n)
    den = 1.0 + z * z / n
    centre = (p + z * z / (2.0 * n)) / den
    margin = z * math.sqrt(p * (1.0 - p) / n + z * z / (4.0 * n * n)) / den
    return p, max(0.0, centre - margin), min(1.0, centre + margin)


class _Side(object):
    def __init__(self, up: bool) -> None:
        self.up = up
        self.breaks = 0
        self.live = False
        self.failed = False
        self.second = False

    def outside(self, price: float, orh: float, orl: float) -> bool:
        return price > orh if self.up else price < orl

    def failed_here(self, price: float, kind: str, orh: float, orl: float, mid: float) -> bool:
        if kind in OPP_FAILS:
            return price <= orl if self.up else price >= orh
        return price < mid if self.up else price > mid

    def on_break_price(self, price: float, orh: float, orl: float) -> str:
        if self.second or self.live or not self.outside(price, orh, orl):
            return ""
        if self.breaks == 0:
            self.breaks = 1
            self.live = True
            return "first"
        if self.failed:
            self.breaks = 2
            self.live = True
            self.failed = False
            self.second = True
            return "second"
        return ""

    def on_fail_price(self, price: float, kind: str, orh: float, orl: float, mid: float) -> bool:
        if self.live and self.breaks == 1 and self.failed_here(price, kind, orh, orl, mid):
            self.live = False
            self.failed = True
            return True
        return False


class _Pos(object):
    def __init__(self, side_up: bool, entry: float, stop: Optional[float], tp: float, opp: float) -> None:
        self.up = side_up
        self.entry = entry
        self.stop = stop
        self.tp = tp
        self.opp = opp
        self.exit = None  # type: Optional[float]
        self.outcome = ""
        self.mae = 0.0

    def mark(self, price: float) -> None:
        adv = (self.entry - price) if self.up else (price - self.entry)
        if adv > self.mae:
            self.mae = adv

    def levels(self) -> List[Tuple[str, float]]:
        out = [("tp1", self.tp), ("opposite", self.opp)]
        if self.stop is not None:
            out.append(("stop", self.stop))
        return out


def _between(prev: float, price: float, level: float) -> bool:
    if price > prev:
        return prev < level <= price
    if price < prev:
        return prev > level >= price
    return False


def _first_level(prev: float, price: float, levels: Sequence[Tuple[str, float]]) -> Optional[Tuple[str, float]]:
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


def _slip(price: float, buy: bool) -> float:
    return price + TICK if buy else price - TICK


def _gap_or_level(prev: float, price: float, level: float, up: bool, is_gap: bool) -> Optional[float]:
    """Price at which a resting order at ``level`` fills on prev -> price."""
    crossed = (prev < level and price >= level) if up else (prev > level and price <= level)
    if not crossed:
        return None
    if is_gap and ((up and price > level) or ((not up) and price < level)):
        return float(price)
    return float(level)


class _EntryBook(object):
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.taken = False
        self.pending_side = ""
        self.candle_stop = None  # type: Optional[float]
        self.candle_bad = False
        self.armed = set()  # type: set
        self.limit_side = ""
        self.positions = []  # type: List[_Pos]
        self.rows = []  # type: List[dict]

    def arm_stop(self, side: _Side) -> None:
        if self.kind == "stop" and not self.taken:
            self.armed.add("up" if side.up else "down")

    def arm_second(self, side: _Side, candle_stop: Optional[float]) -> None:
        if self.taken:
            return
        label = "up" if side.up else "down"
        if self.kind == "market" and not self.pending_side:
            self.pending_side = label
            self.candle_stop = candle_stop
            self.candle_bad = False
        elif self.kind == "limit" and not self.limit_side:
            self.limit_side = label
            self.candle_stop = candle_stop
            self.candle_bad = False

    def note_through_candle(self, price: float) -> None:
        if self.candle_stop is None or self.taken:
            return
        up = self.pending_side == "up" or self.limit_side == "up"
        if not self.pending_side and not self.limit_side:
            return
        if up and price <= self.candle_stop:
            self.candle_bad = True
        if (not up) and price >= self.candle_stop:
            self.candle_bad = True


def _open_positions(book: _EntryBook, up: bool, entry: float, orh: float, orl: float, width: float, point: float, ts, day: date, fail: str, candle_stop: Optional[float], candle_bad: bool) -> None:
    book.taken = True
    buy = up
    fill = _slip(entry, buy)
    tp = _tick((orh + width) if up else (orl - width))
    opp = orl if up else orh
    for risk in RISKS:
        if risk == "candle":
            if candle_bad:
                continue
            stop = None if candle_stop is None else _tick(candle_stop)  # type: Optional[float]
            if stop is not None and ((up and stop >= fill) or ((not up) and stop <= fill)):
                continue
        elif risk == "1r":
            stop = _tick(fill - width if up else fill + width)
        else:
            stop = _tick(fill - 0.5 * width if up else fill + 0.5 * width)
        if stop is not None and up:
            stop = min(float(stop), fill - TICK)
        elif stop is not None:
            stop = max(float(stop), fill + TICK)
        if (up and fill >= tp) or ((not up) and fill <= tp):
            pos = _Pos(up, fill, stop, tp, opp)
            pos.exit = fill
            pos.outcome = "tp1"
            book.positions.append(pos)
        else:
            book.positions.append(_Pos(up, fill, stop, tp, opp))
        book.rows.append(
            {
                "day": day.isoformat(),
                "ts": str(ts),
                "fail": fail,
                "entry": book.kind,
                "risk": risk,
                "side": "long" if up else "short",
                "fill": fill,
                "pos": book.positions[-1],
            }
        )


def _settle(book: _EntryBook, point: float, day: date) -> None:
    still = []
    for pos in book.positions:
        if pos.outcome:
            continue
        still.append(pos)
    for row in book.rows:
        pos = row["pos"]
        if row.get("net") is not None or not pos.outcome:
            continue
        exit_px = _slip(float(pos.exit), buy=not pos.up)
        points = (exit_px - pos.entry) if pos.up else (pos.entry - exit_px)
        row["exit"] = exit_px
        row["outcome"] = pos.outcome
        row["net"] = points * point - FEE
        row["mae"] = pos.mae * point
        row["day"] = day.isoformat()
    book.positions = [pos for pos in book.positions if not pos.outcome]


def _drive_exits(books: Sequence[_EntryBook], prev: float, price: float) -> None:
    for book in books:
        for pos in book.positions:
            if pos.outcome:
                continue
            pos.mark(price)
            hit = _first_level(prev, price, pos.levels())
            if hit is None:
                continue
            pos.outcome, pos.exit = hit


def walk_session(day: date, bars: List[Tuple[pd.Timestamp, float, float, float, float]], fail: str, point: float) -> Tuple[List[dict], Optional[dict]]:
    """Walk one cash session. Returns trade rows and one structural outcome."""
    or_bars = [bar for bar in bars if time(9, 30) <= bar[0].time() < time(9, 45)]
    post = [bar for bar in bars if bar[0].time() >= time(9, 45)]
    if len(or_bars) < 10 or not post:
        return [], None
    orh = max(bar[2] for bar in or_bars)
    orl = min(bar[3] for bar in or_bars)
    width = orh - orl
    if width < TICK:
        return [], None
    mid = (orh + orl) / 2.0
    close_mode = fail in CLOSE_FAILS
    up, down = _Side(True), _Side(False)
    books = [_EntryBook(kind) for kind in ENTRIES]
    by_kind = {book.kind: book for book in books}
    structural = None  # type: Optional[dict]
    prev = None  # type: Optional[float]
    bin_start = None  # type: Optional[pd.Timestamp]
    bin_h = bin_l = bin_c = 0.0
    stop_fill_bar = None  # type: Optional[int]

    def boundary(side_up: bool) -> float:
        return orh if side_up else orl

    def arm_failure(side: _Side) -> None:
        by_kind["stop"].arm_stop(side)

    def signal_second(side: _Side, candle_stop: Optional[float]) -> None:
        nonlocal structural
        if structural is None:
            structural = {"day": day.isoformat(), "fail": fail, "side": "long" if side.up else "short", "outcome": "", "exit": None, "tp": _tick((orh + width) if side.up else (orl - width)), "opp": orl if side.up else orh, "prev": None}
        by_kind["market"].arm_second(side, candle_stop)
        by_kind["limit"].arm_second(side, candle_stop)

    def finish_five(ts: pd.Timestamp) -> None:
        nonlocal bin_start
        if bin_start is None or not close_mode:
            bin_start = None
            return
        for side in (up, down):
            kind = side.on_break_price(bin_c, orh, orl)
            if kind == "second":
                candle = bin_l if side.up else bin_h
                signal_second(side, candle)
                if structural is not None and structural.get("prev") is None:
                    structural["prev"] = bin_c
        bin_start = None

    for bar_i, bar in enumerate(post):
        ts, o, h, l, c = bar
        path = (o, l, h, c) if c >= o else (o, h, l, c)
        stop_book = by_kind["stop"]
        market = by_kind["market"]
        if market.pending_side and not market.taken:
            up_side = market.pending_side == "up"
            raw = float(o)
            if market.candle_stop is not None and ((up_side and o <= market.candle_stop) or ((not up_side) and o >= market.candle_stop)):
                market.candle_bad = True
            _open_positions(market, up_side, raw, orh, orl, width, point, ts, day, fail, market.candle_stop, market.candle_bad)
            market.pending_side = ""
        for pi, price in enumerate(path):
            price = float(price)
            is_gap = pi == 0 and prev is not None
            if prev is not None:
                _drive_exits(books, prev, price)
                if structural is not None and not structural["outcome"] and structural["prev"] is not None:
                    hit = _first_level(structural["prev"], price, [("tp1", structural["tp"]), ("opposite", structural["opp"])])
                    if hit is not None:
                        structural["outcome"] = hit[0]
                if structural is not None and structural["prev"] is None:
                    structural["prev"] = price
                elif structural is not None and structural["outcome"] == "":
                    structural["prev"] = price
                for book in books:
                    book.note_through_candle(price)
                if stop_book.armed and not stop_book.taken:
                    for label in ("up", "down"):
                        if label not in stop_book.armed:
                            continue
                        side_up = label == "up"
                        level = boundary(side_up)
                        raw = _gap_or_level(prev, price, level, side_up, is_gap)
                        if raw is None:
                            continue
                        _open_positions(stop_book, side_up, raw, orh, orl, width, point, ts, day, fail, None, False)
                        stop_book.armed.clear()
                        break
                limit = by_kind["limit"]
                if limit.limit_side and not limit.taken:
                    side_up = limit.limit_side == "up"
                    level = boundary(side_up)
                    # Retest comes back to the boundary from outside.
                    raw = _gap_or_level(prev, price, level, not side_up, is_gap)
                    if raw is not None:
                        _open_positions(limit, side_up, raw, orh, orl, width, point, ts, day, fail, limit.candle_stop, limit.candle_bad)
                        limit.limit_side = ""
            if not close_mode:
                for side in (up, down):
                    if side.on_fail_price(price, fail, orh, orl, mid):
                        arm_failure(side)
                    kind = side.on_break_price(price, orh, orl)
                    if kind == "second":
                        signal_second(side, None)
            else:
                for side in (up, down):
                    if side.on_fail_price(price, fail, orh, orl, mid):
                        arm_failure(side)
            if structural is not None and structural["prev"] is None:
                structural["prev"] = price
            prev = price
        slot = ts.floor("5min")
        if bin_start is None:
            bin_start, bin_h, bin_l, bin_c = slot, h, l, c
        elif slot != bin_start:
            finish_five(ts)
            bin_start, bin_h, bin_l, bin_c = slot, h, l, c
        else:
            bin_h, bin_l, bin_c = max(bin_h, h), min(bin_l, l), c
        for book in books:
            if book.candle_stop is None:
                owner = book.pending_side or book.limit_side
                if not owner:
                    for row in book.rows:
                        if row["risk"] == "candle" and row["pos"].stop is None and not row["pos"].outcome:
                            owner = "up" if row["side"] == "long" else "down"
                            break
                if owner:
                    book.candle_stop = l if owner == "up" else h
            for row in book.rows:
                pos = row["pos"]
                if row["risk"] != "candle" or pos.stop is not None or pos.outcome:
                    continue
                proposed = _tick(float(book.candle_stop)) if book.candle_stop is not None else None
                valid = proposed is not None and (proposed < pos.entry if pos.up else proposed > pos.entry)
                if valid:
                    pos.stop = proposed
                else:
                    pos.outcome = "skip"
                    pos.exit = pos.entry
        for book in books:
            _settle(book, point, day)
    if structural is not None and not structural["outcome"]:
        structural["outcome"] = "eod"
    rows = []
    last = float(post[-1][4])
    for book in books:
        for pos in book.positions:
            if not pos.outcome:
                pos.outcome = "eod"
                pos.exit = last
                pos.mark(last)
        _settle(book, point, day)
        for row in book.rows:
            if row.get("outcome") == "skip":
                continue
            if row.get("net") is None:
                continue
            rows.append({k: v for k, v in row.items() if k not in {"pos", "candle", "candle_pending"}})
    if structural is not None:
        structural = {k: v for k, v in structural.items() if k != "prev"}
    return rows, structural


def _metrics(frame: pd.DataFrame, point: float) -> dict:
    if frame.empty:
        return {"fills": 0, "tp1": 0, "stop": 0, "opposite": 0, "eod": 0, "p_tp1": 0.0, "net": 0.0, "stress": 0.0, "ns": 0.0}
    equity = peak = 0.0
    stress = 0.0
    ordered = frame.sort_values(["day", "ts"])
    for net, mae in zip(ordered["net"], ordered["mae"]):
        dipped = equity - float(mae)
        stress = min(stress, dipped - peak)
        equity += float(net)
        peak = max(peak, equity)
        stress = min(stress, equity - peak)
    counts = frame["outcome"].value_counts()
    tp1 = int(counts.get("tp1", 0))
    n = len(frame)
    return {
        "fills": n,
        "tp1": tp1,
        "stop": int(counts.get("stop", 0)),
        "opposite": int(counts.get("opposite", 0)),
        "eod": int(counts.get("eod", 0)),
        "p_tp1": tp1 / float(n) if n else 0.0,
        "net": float(frame["net"].sum()),
        "stress": stress,
        "ns": (float(frame["net"].sum()) / abs(stress)) if stress else 0.0,
    }


def run_market(market: str, minutes: pd.DataFrame, start: date, end: date) -> Tuple[pd.DataFrame, pd.DataFrame]:
    point = float(MARKETS[market]["point"])
    clock = minutes["ts"].dt.time
    rth = minutes.loc[(clock >= time(9, 30)) & (clock < time(16, 0))].copy()
    rth = rth.loc[(rth["ts"].dt.date >= start) & (rth["ts"].dt.date <= end)]
    trades = []  # type: List[dict]
    structs = []  # type: List[dict]
    days = list(rth.groupby(rth["ts"].dt.date, sort=True))
    n = len(days)
    print("%s sessions %d" % (market, n), flush=True)
    for i, (day, frame) in enumerate(days):
        bars = list(zip(frame["ts"], frame["open"].astype(float), frame["high"].astype(float), frame["low"].astype(float), frame["close"].astype(float)))
        for fail in FAILS:
            rows, structural = walk_session(day, bars, fail, point)
            for row in rows:
                row["market"] = market.upper()
                trades.append(row)
            if structural is not None:
                structural["market"] = market.upper()
                structs.append(structural)
        if (i + 1) % 500 == 0 or i + 1 == n:
            print("  %s %d/%d" % (market, i + 1, n), flush=True)
    return pd.DataFrame(trades), pd.DataFrame(structs)


def _summary_tables(trades: pd.DataFrame, structs: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame, str]:
    struct_rows = []
    for (market, fail), grp in structs.groupby(["market", "fail"]):
        k = int((grp["outcome"] == "tp1").sum())
        n = len(grp)
        p, lo, hi = _wilson(k, n)
        struct_rows.append(
            {
                "market": market,
                "fail": fail,
                "second_breaks": n,
                "tp1_before_opposite": k,
                "opposite_first": int((grp["outcome"] == "opposite").sum()),
                "eod": int((grp["outcome"] == "eod").sum()),
                "p_tp1": p,
                "wilson_lo": lo,
                "wilson_hi": hi,
            }
        )
    structural = pd.DataFrame(struct_rows)
    grid_rows = []
    if not trades.empty:
        for keys, grp in trades.groupby(["market", "fail", "entry", "risk"]):
            market, fail, entry, risk = keys
            stats = _metrics(grp, 0.0)
            grid_rows.append({"market": market, "fail": fail, "entry": entry, "risk": risk, **stats})
    grid = pd.DataFrame(grid_rows)
    lines = [
        "# Second opening-range break after a failure",
        "",
        "TP1 is one opening-range width beyond the broken boundary, the same target the 15-minute ORB books use. A success is that print happening before price trades the other side of the range. The first direction to complete a failure and then a second break is the one taken.",
        "",
        "a1/a2 start when price trades outside the 09:30–09:45 range. b1/b2 start when a 5-minute bar closes outside it. a1/b1 fail when price touches the other boundary. a2/b2 fail when price retraces past the midpoint. The path is 1-minute bars, one tick of adverse slippage, $1.50, one contract.",
        "",
        "## Does the second break reach TP1 before the other side?",
        "",
        "| Market | Failure | Second breaks | TP1 first | Opposite first | Neither | P(TP1) | Wilson 95% |",
        "|---|---|---:|---:|---:|---:|---:|---|",
    ]
    if not structural.empty:
        order = structural.sort_values(["market", "fail"])
        for row in order.itertuples(index=False):
            lines.append(
                "| %s | %s | %d | %d | %d | %d | %.1f%% | %.1f–%.1f%% |"
                % (
                    row.market,
                    row.fail,
                    row.second_breaks,
                    row.tp1_before_opposite,
                    row.opposite_first,
                    row.eod,
                    100.0 * row.p_tp1,
                    100.0 * row.wilson_lo,
                    100.0 * row.wilson_hi,
                )
            )
    lines.extend(["", "## Entry and stop", "", "| Market | Failure | Entry | Stop | Fills | TP1 | P(TP1) | Stopped | Opposite | Close | Net | Stress | N/S |", "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"])
    if not grid.empty:
        for row in grid.sort_values(["market", "fail", "entry", "risk"]).itertuples(index=False):
            lines.append(
                "| %s | %s | %s | %s | %d | %d | %.1f%% | %d | %d | %d | %.0f | %.0f | %.2f |"
                % (
                    row.market,
                    row.fail,
                    row.entry,
                    row.risk,
                    row.fills,
                    row.tp1,
                    100.0 * row.p_tp1,
                    row.stop,
                    row.opposite,
                    row.eod,
                    row.net,
                    row.stress,
                    row.ns,
                )
            )
    lines.extend(["", "Research record. The grid is the combination set, not a selected live rule. Hub: `live/state/orb_second_break`.", ""])
    return structural, grid, "\n".join(lines)


def _append_dsr() -> None:
    path = REPO / "data" / "validation" / "dsr_trial_ledger.csv"
    if any(ln.startswith(DSR + ",") for ln in path.read_text().splitlines()):
        return
    header = next(ln for ln in path.read_text().splitlines() if ln.startswith("trial_id,"))
    fields = header.split(",")
    row = {k: "" for k in fields}
    row.update(
        {
            "trial_id": DSR,
            "entry_date": date.today().isoformat(),
            "analyst": "cursor",
            "trial_class": "FILTER_EXPLORATION",
            "trial_subclass": "orb_second_break",
            "is_independent": "TRUE",
            "market": "NQ,MNQ",
            "replay_window_start": "2010-06-06",
            "replay_window_end": "2026-11-23",
            "replay_type": "FULL_HISTORY",
            "is_oos": "FALSE",
            "parameters_json": json.dumps({"fail": list(FAILS), "entry": list(ENTRIES), "risk": list(RISKS), "tp1": "1R_from_boundary"}),
            "fixed_parameters_ref": "live/orb_second_break_study.py",
            "num_params_varied": "3",
            "counts_toward_dsr": "TRUE",
            "counts_toward_permutation_test": "FALSE",
            "dsr_weight": "1.00",
            "status": "PENDING",
            "notes": "Failed 15m OR break, second break same direction, TP1 before opposing boundary. Grid of failure, entry, and stop.",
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


def _self_check() -> None:
    def bar(minute: int, o: float, h: float, l: float, c: float) -> Tuple[pd.Timestamp, float, float, float, float]:
        ts = pd.Timestamp("2024-06-03 09:%02d" % minute, tz="America/New_York")
        return ts, o, h, l, c

    # Opening range 100-110, then a bull break, a midpoint failure, a second break, then TP1.
    bars = []
    for minute in range(30, 45):
        bars.append(bar(minute, 105, 110, 100, 105))
    bars.append(bar(45, 105, 112, 104, 111))
    bars.append(bar(46, 111, 111, 104, 105))
    bars.append(bar(47, 105, 113, 105, 112))
    bars.append(bar(48, 112, 121, 112, 120))
    rows, structural = walk_session(date(2024, 6, 3), bars, "a2", 20.0)
    if structural is None or structural["outcome"] != "tp1" or structural["side"] != "long":
        raise SystemExit("self-check a2 structural failed: %s" % structural)
    got = {(row["entry"], row["risk"]): row["outcome"] for row in rows}
    if got.get(("stop", "1r")) != "tp1":
        raise SystemExit("self-check stop 1r failed: %s" % got)
    # a1 does not fail on a midpoint retrace, so there is no second-break trade.
    rows_a1, structural_a1 = walk_session(date(2024, 6, 3), bars, "a1", 20.0)
    if structural_a1 is not None or rows_a1:
        raise SystemExit("self-check a1 should stay idle when price never touches the other side")
    print("self-check ok", flush=True)


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Second opening-range break after a failure.")
    parser.add_argument("--market", choices=["nq", "mnq", "both"], default="both")
    parser.add_argument("--since", default="")
    parser.add_argument("--until", default="")
    parser.add_argument("--email", action="store_true")
    args = parser.parse_args(argv)
    _self_check()
    full = not args.since and not args.until
    if full:
        _append_dsr()
    HUB.mkdir(parents=True, exist_ok=True)
    rid = ""
    if full:
        rid = begin_run(
            run_class="pandas",
            variant_slug="orb_second_break",
            instrument="NQ,MNQ",
            hub_path=str(HUB.relative_to(REPO)),
            dsr_trial_id=DSR,
            meta={"fail": list(FAILS), "entry": list(ENTRIES), "risk": list(RISKS)},
        )
    markets = ["nq", "mnq"] if args.market == "both" else [args.market]
    try:
        trade_frames = []
        struct_frames = []
        for market in markets:
            print("loading", market, flush=True)
            minutes = load_front(market)
            start = pd.Timestamp(args.since).date() if args.since else MARKETS[market]["start"]
            end = pd.Timestamp(args.until).date() if args.until else minutes["ts"].max().date()
            trades, structs = run_market(market, minutes, start, end)
            trade_frames.append(trades)
            struct_frames.append(structs)
            del minutes
        trades = pd.concat(trade_frames, ignore_index=True) if trade_frames else pd.DataFrame()
        structs = pd.concat([frame for frame in struct_frames if frame is not None and not frame.empty], ignore_index=True) if struct_frames else pd.DataFrame()
        structural, grid, text = _summary_tables(trades, structs)
        structural.to_csv(HUB / "structural.csv", index=False)
        grid.to_csv(HUB / "summary.csv", index=False)
        if not trades.empty:
            trades.drop(columns=[col for col in trades.columns if col == "pos"], errors="ignore").to_csv(HUB / "trades.csv", index=False)
        if not structs.empty:
            structs.to_csv(HUB / "structural_events.csv", index=False)
        (HUB / "SUMMARY.md").write_text(text)
        (HUB / "EMAIL.txt").write_text(text)
        print(text)
        if full:
            complete_run(
                rid,
                trades=int(structural["second_breaks"].sum()) if not structural.empty else 0,
                notes="Combination grid. Per-cell nets are in summary.csv. No single net is the book.",
                meta={"cells": int(len(grid))},
            )
            _mark_dsr_complete()
        if args.email:
            from .notify_email import send_email
            send_email(subject="potions: second OR break after a failure", body=text)
    except Exception as exc:
        if full and rid:
            fail_run(rid, notes=str(exc))
        raise


if __name__ == "__main__":
    main()
