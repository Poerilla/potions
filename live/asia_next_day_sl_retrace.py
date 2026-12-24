"""USDJPY Asia-range London: next-day retrace toward the prior day's stop.

For each session's final trade (direction, wide stop, exit) on a research tape, measure from
the exit through the next session's London close (11:59 NY):

- retrace toward the prior stop as a fraction of (exit -> stop) distance; touch = fraction >= 1
- same-distance continuation in the profit direction (control), and which level is hit first
- by window: rest of day D (exit -> 17:00), Asia build (17:00 -> 03:00), next London (03:00 -> 11:59)
- the book's next-session trade: same direction? net?

Grouped by prior-day outcome (win / runner in profit / TP hit / loss at EOD / stopped out).
Diagnostic only. Hub -> ``live/state/asia_next_day_sl_retrace_20261106/``.
"""

from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from datetime import time, timedelta
from pathlib import Path
from typing import Dict, List

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
NY = "America/New_York"
FIX = REPO / "live" / "state" / "asia_tp_sizing_fix_20261106" / "long007" / "states"
DEFAULT_BOOKS = {
    "S_3_1_3_flt (live book, runner-only OCO longs)": FIX / "usdjpy_v2b_asia_range_london_S_3_1_3_flt",
    "S_3_3_3 unfiltered (all sessions)": FIX / "usdjpy_v2b_asia_range_london_S_3_3_3",
}
HUB = REPO / "live" / "state" / "asia_next_day_sl_retrace_20261106"
PIP = 0.01
THRESH = (0.25, 0.5, 0.75, 1.0)


def load_1m(start: str) -> pd.DataFrame:
    df = pd.read_csv(REPO / "fx" / "usdjpy_1m.csv", usecols=["ts_event", "high", "low", "close"])
    df = df[df["ts_event"] >= start]
    df["ts"] = pd.to_datetime(df["ts_event"], utc=True).dt.tz_convert(NY)
    return df.set_index("ts")[["high", "low", "close"]].sort_index()


def load_days(state_dir: Path) -> List[Dict]:
    fills = pd.read_csv(state_dir / "fills.csv")
    intents = pd.read_csv(state_dir / "order_intents.csv")
    units = pd.read_csv(state_dir / "unit_trades.csv")
    stops = intents[intents["reason"] == "v2b_wide_stop"].groupby("trade_id")["stop_price"].first()
    trades = []
    for tid, g in fills.groupby("trade_id"):
        g = g.sort_values("ts")
        entry = g[g["reason"] == "entry"]
        if entry.empty or tid not in stops.index:
            continue
        e = entry.iloc[0]
        u = units[units["trade_id"] == tid].sort_values("unit_id")
        exits = g[g["reason"] != "entry"]
        runner = u[~u["exit_reason"].isin(["tp1", "tp2"])]
        sign = 1.0 if e["side"] == "buy" else -1.0
        unit_pips = (sign * (u["exit_price"] - u["entry_price"]) / PIP).mean() if not u.empty else 0.0
        trades.append(
            {
                "trade_id": tid,
                "session": str(e["ts"])[:10],
                "direction": "Long" if e["side"] == "buy" else "Short",
                "entry": float(e["price"]),
                "stop": float(stops[tid]),
                "exit_ts": pd.Timestamp(exits["ts"].iloc[-1]).tz_convert(NY),
                "exit": float(exits["price"].iloc[-1]),
                "exit_reason": str(exits["reason"].iloc[-1]),
                "net": float(u["net_usd"].sum()),
                "pips": float(unit_pips),
                "runner_net": float(runner["net_usd"].sum()) if not runner.empty else 0.0,
                "tp_hit": bool((g["reason"] == "tp1").any()),
            }
        )
    by_day: Dict[str, List[Dict]] = defaultdict(list)
    for t in trades:
        by_day[t["session"]].append(t)
    days = []
    for s in sorted(by_day):
        ts = sorted(by_day[s], key=lambda t: t["exit_ts"])
        last = dict(ts[-1])
        last["day_net"] = sum(t["net"] for t in ts)
        last["day_pips"] = sum(t["pips"] for t in ts)
        days.append(last)
    return days


def bucket(d: Dict) -> List[str]:
    out = ["all"]
    if d["day_net"] > 0:
        out.append("win (day net > 0)")
    if d["runner_net"] > 0:
        out.append("runner in profit")
    if d["tp_hit"]:
        out.append("TP1 hit")
    if d["day_net"] <= 0 and d["exit_reason"] == "eod_close":
        out.append("loss at EOD")
    return out


def measure(d: Dict, bars: pd.DataFrame, next_session: str) -> Dict:
    long = d["direction"] == "Long"
    dist = (d["exit"] - d["stop"]) if long else (d["stop"] - d["exit"])
    if dist <= 0:
        return {}
    ns = pd.Timestamp(next_session).tz_localize(NY)
    end = ns + timedelta(hours=11, minutes=59)
    w = bars.loc[d["exit_ts"] + timedelta(minutes=1): end]
    if w.empty:
        return {}
    eod_d = d["exit_ts"].normalize() + timedelta(hours=17)
    london = ns + timedelta(hours=3)
    windows = {"rest_of_D": w.loc[:eod_d], "asia_build": w.loc[eod_d:london], "next_london": w.loc[london:]}
    if long:
        adverse = d["exit"] - w["low"]
        favor = w["high"] - d["exit"]
    else:
        adverse = w["high"] - d["exit"]
        favor = d["exit"] - w["low"]
    retr = float(adverse.max() / dist)
    cont = float(favor.max() / dist)
    hit_sl = adverse >= dist
    hit_ct = favor >= dist
    first_sl = hit_sl.idxmax() if hit_sl.any() else None
    first_ct = hit_ct.idxmax() if hit_ct.any() else None
    if first_sl is not None and (first_ct is None or first_sl < first_ct):
        first = "stop"
    elif first_ct is not None and (first_sl is None or first_ct < first_sl):
        first = "continuation"
    else:
        first = "neither" if first_sl is None else "same_bar"
    touch_win = {}
    for name, ww in windows.items():
        if ww.empty:
            touch_win[name] = False
            continue
        a = (d["exit"] - ww["low"].min()) if long else (ww["high"].max() - d["exit"])
        touch_win[name] = bool(a >= dist)
    return {
        "dist_pips": dist / PIP,
        "retrace": retr,
        "cont": cont,
        "first": first,
        "touch_window": touch_win,
        "first_touch_hours": ((first_sl - d["exit_ts"]).total_seconds() / 3600.0) if first_sl is not None else None,
    }


def wilson(k: int, n: int) -> str:
    if n == 0:
        return "-"
    p, z = k / n, 1.96
    den = 1 + z * z / n
    c = (p + z * z / (2 * n)) / den
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return "%.0f%% (%.0f–%.0f)" % (100 * p, 100 * (c - h), 100 * (c + h))


def summarize(rows: List[Dict], label: str) -> Dict:
    n = len(rows)
    if n == 0:
        return {"bucket": label, "n": 0}
    out = {"bucket": label, "n": n, "median_dist_pips": float(pd.Series([r["dist_pips"] for r in rows]).median())}
    for t in THRESH:
        out["retrace>=%d%%" % int(t * 100)] = sum(r["retrace"] >= t for r in rows) / n
    out["touch_stop"] = wilson(sum(r["retrace"] >= 1 for r in rows), n)
    out["touch_same_dist_continuation"] = wilson(sum(r["cont"] >= 1 for r in rows), n)
    for k in ("stop", "continuation", "neither"):
        out["first_" + k] = sum(r["first"] == k for r in rows) / n
    for wname in ("rest_of_D", "asia_build", "next_london"):
        out["touch_in_" + wname] = sum(r["touch_window"][wname] for r in rows) / n
    hrs = [r["first_touch_hours"] for r in rows if r["first_touch_hours"] is not None]
    out["median_hours_to_touch"] = float(pd.Series(hrs).median()) if hrs else None
    nxt = [r for r in rows if r.get("next_dir")]
    if nxt:
        out["next_trade_n"] = len(nxt)
        out["next_same_dir"] = sum(r["next_dir"] == r["dir"] for r in nxt) / len(nxt)
        out["next_avg_pips"] = sum(r["next_pips"] for r in nxt) / len(nxt)
        out["next_win_rate"] = sum(r["next_net"] > 0 for r in nxt) / len(nxt)
    return out


def run(books: Dict[str, Path], hub: Path, email: bool) -> Path:
    hub.mkdir(parents=True, exist_ok=True)
    bars = load_1m("2015-01-01")
    sessions = sorted({str(x) for x in pd.Series(bars.index.date).unique()})
    london_days = [s for s in sessions if pd.Timestamp(s).weekday() < 5]
    nxt = {a: b for a, b in zip(london_days, london_days[1:])}
    md = ["# USDJPY Asia-range: next day vs prior day's stop", "",
          "Window: prior exit → next session 11:59 NY. Distance = exit → prior wide stop. "
          "Control = same distance in the profit direction. CI = Wilson 95%.", ""]
    all_summ = {}
    for label, sdir in books.items():
        days = load_days(sdir)
        day_by_session = {d["session"]: d for d in days}
        groups: Dict[str, List[Dict]] = defaultdict(list)
        detail = []
        for d in days:
            ns = nxt.get(d["session"])
            if not ns:
                continue
            m = measure(d, bars, ns)
            if not m:
                continue
            m.update({"session": d["session"], "dir": d["direction"], "exit_reason": d["exit_reason"],
                      "day_net": d["day_net"], "runner_net": d["runner_net"], "tp_hit": d["tp_hit"]})
            if ns in day_by_session:
                m["next_dir"] = day_by_session[ns]["direction"]
                m["next_net"] = day_by_session[ns]["day_net"]
                m["next_pips"] = day_by_session[ns]["day_pips"]
            detail.append({k: (json.dumps(v) if isinstance(v, dict) else v) for k, v in m.items()})
            for b in bucket(d):
                groups[b].append(m)
        order = ["all", "win (day net > 0)", "runner in profit", "TP1 hit", "loss at EOD"]
        summ = [summarize(groups[b], b) for b in order]
        all_summ[label] = summ
        slug = sdir.name
        pd.DataFrame(detail).to_csv(hub / ("detail_%s.csv" % slug), index=False)
        pd.DataFrame(summ).to_csv(hub / ("summary_%s.csv" % slug), index=False)
        md += ["## %s" % label, "",
               "| Prior day | N | Median dist (pips) | ≥25% | ≥50% | ≥75% | Touch stop | Same-dist continuation | Stop first | Cont. first | Touch in rest-of-D / Asia / London | Next trade same dir | Next day WR / avg pips per unit |",
               "|---|---:|---:|---:|---:|---:|---|---|---:|---:|---|---:|---|"]
        for s in summ:
            if not s.get("n"):
                continue
            md.append("| %s | %d | %.0f | %.0f%% | %.0f%% | %.0f%% | %s | %s | %.0f%% | %.0f%% | %.0f%% / %.0f%% / %.0f%% | %s | %s |" % (
                s["bucket"], s["n"], s["median_dist_pips"], 100 * s["retrace>=25%"], 100 * s["retrace>=50%"],
                100 * s["retrace>=75%"], s["touch_stop"], s["touch_same_dist_continuation"],
                100 * s["first_stop"], 100 * s["first_continuation"],
                100 * s["touch_in_rest_of_D"], 100 * s["touch_in_asia_build"], 100 * s["touch_in_next_london"],
                ("%.0f%%" % (100 * s["next_same_dir"])) if "next_same_dir" in s else "-",
                ("%.0f%% / %+.1f" % (100 * s["next_win_rate"], s["next_avg_pips"])) if "next_win_rate" in s else "-"))
        md.append("")
    (hub / "summary.json").write_text(json.dumps(all_summ, indent=1, default=str))
    report = hub / "REPORT.md"
    report.write_text("\n".join(md) + "\n")
    print("\n".join(md))
    if email:
        from .notify_email import send_email

        send_email(subject="potions Asia next-day retrace toward prior stop", body=report.read_text())
    return report


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output-root", type=Path, default=HUB)
    p.add_argument("--email", action="store_true")
    args = p.parse_args(argv)
    run(DEFAULT_BOOKS, args.output_root, args.email)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
