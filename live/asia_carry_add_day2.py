"""USDJPY Asia-range London: carry a winning 11:59 close into day 2, add on a retrace, close day 2 at 11:59.

Base tape = long007 (live-effective: OCO longs runner-only 0/0/7). When a session's final trade
would ``eod_close`` at 11:59 NY in profit, the eod units are not closed. They ride with the
original wide stop (prior day's SL) until the next London session's 11:59 close. A limit add of
``add_qty`` lots rests at:

- ``retrace50``: 50% of the way from the day-1 11:59 mid back to the wide stop
- ``range_mid``: the Asia range midpoint (wide stop and own-side entry trigger)

Day-2 handling: ``replace`` drops day-2's regular trades; ``overlay`` trades them as well
(no carry out of a day 2). Fills: stops/closes 0.6 pip adverse to mid (gap -> bar open),
limit adds at level + 0.6 pip, 7 JPY per lot. Session gate tape is held fixed. Financing is
reported separately as a rough estimate (policy-rate differential ± 1% markup).

Hub -> ``live/state/asia_carry_add_day2_20261106/``.
"""

from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from datetime import timedelta
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
NY = "America/New_York"
FIX = REPO / "live" / "state" / "asia_tp_sizing_fix_20261106" / "long007" / "states"
BOOKS = {
    "S_3_1_3_flt": FIX / "usdjpy_v2b_asia_range_london_S_3_1_3_flt",
    "S_3_3_3": FIX / "usdjpy_v2b_asia_range_london_S_3_3_3",
}
HUB = REPO / "live" / "state" / "asia_carry_add_day2_20261106"
PIP = 0.01
LOT = 100_000.0
FEE = 7.0
COST = 0.6 * PIP
JPY_USD = 110.0
MARKUP = 0.01
RATE_DIFF = {2015: 0.001, 2016: 0.0045, 2017: 0.011, 2018: 0.019, 2019: 0.0225, 2020: 0.005, 2021: 0.0018,
             2022: 0.018, 2023: 0.051, 2024: 0.0505, 2025: 0.038, 2026: 0.031}


class Bars:
    def __init__(self, start: str):
        df = pd.read_csv(REPO / "fx" / "usdjpy_1m.csv", usecols=["ts_event", "open", "high", "low", "close"])
        df = df[df["ts_event"] >= start]
        ts = pd.to_datetime(df["ts_event"], utc=True)
        self.t = ts.values.astype("datetime64[ns]").astype(np.int64)
        self.o, self.h, self.l, self.c = (df[k].to_numpy(float) for k in ("open", "high", "low", "close"))
        ny = ts.dt.tz_convert(NY)
        self.ny = ny
        mask = (ny.dt.hour == 11) & (ny.dt.minute == 59) & (ny.dt.weekday < 5)
        self.close_idx = {d.strftime("%Y-%m-%d"): int(i) for d, i in zip(ny[mask], np.flatnonzero(mask.to_numpy()))}
        days = sorted(self.close_idx)
        self.next_session = dict(zip(days, days[1:]))

    def idx(self, ts: pd.Timestamp) -> int:
        return int(np.searchsorted(self.t, ts.tz_convert("UTC").value))


def load_trades(sdir: Path, bars: Bars) -> List[Dict]:
    fills = pd.read_csv(sdir / "fills.csv")
    it = pd.read_csv(sdir / "order_intents.csv")
    wide = it[it["reason"] == "v2b_wide_stop"].groupby("trade_id")["stop_price"].first()
    trig = {
        1: it[it["reason"] == "v2b_long_entry"].groupby("trade_id")["stop_price"].first(),
        -1: it[it["reason"] == "v2b_short_entry"].groupby("trade_id")["stop_price"].first(),
    }
    out = []
    for tid, g in fills.groupby("trade_id"):
        g = g.sort_values("ts")
        e = g[g["reason"] == "entry"]
        if e.empty or tid not in wide.index:
            continue
        e = e.iloc[0]
        sign = 1 if e["side"] == "buy" else -1
        ets = pd.Timestamp(e["ts"])
        stop = float(wide[tid])
        own = trig[sign].get(tid)
        exits = [
            {"i": bars.idx(pd.Timestamp(r.ts)), "qty": float(r.quantity), "px": float(r.price), "reason": r.reason}
            for r in g[g["reason"] != "entry"].itertuples()
        ]
        out.append({
            "tid": tid,
            "session": ets.tz_convert(NY).strftime("%Y-%m-%d"),
            "sign": sign,
            "entry": float(e["price"]),
            "i_entry": bars.idx(ets),
            "stop": stop,
            "range_mid": (stop + float(own)) / 2.0 if own is not None and not math.isnan(own) else None,
            "exits": exits,
        })
    return out


def leg(sign: int, qty: float, entry: float, i_entry: int, i_exit: int, exit_px: float) -> Dict:
    return {"sign": sign, "qty": qty, "entry": entry, "i_entry": i_entry, "i_exit": i_exit,
            "pnl": sign * qty * LOT * (exit_px - entry) - FEE * qty}


def financing_jpy(bars: Bars, sign: int, qty: float, i0: int, i1: int, px: float) -> float:
    if i1 <= i0:
        return 0.0
    t0 = bars.ny.iloc[i0]
    t1 = bars.ny.iloc[i1]
    total = 0.0
    day = t0.normalize()
    while day <= t1:
        roll = day + timedelta(hours=17)
        if t0 < roll <= t1 and roll.weekday() < 5:
            days = 3 if roll.weekday() == 2 else 1
            r = RATE_DIFF.get(roll.year, 0.02)
            rate = (r - MARKUP) if sign > 0 else -(r + MARKUP)
            total += qty * LOT * rate / 365.0 * days * px
        day += timedelta(days=1)
    return total


def carry(bars: Bars, T: Dict, eod: Dict, end_i: int, add_qty: float, level: str) -> Dict:
    s, stop = T["sign"], T["stop"]
    i0 = eod["i"]
    mid = bars.c[i0]
    dist = s * (mid - stop)
    L = None
    if add_qty > 0 and dist > 0:
        L = mid - s * 0.5 * dist if level == "retrace50" else T["range_mid"]
        if L is not None and not (s * (L - stop) > 0 and s * (mid - L) > 0):
            L = None
    add_i = add_px = None
    exit_i, exit_px, why = end_i, bars.c[end_i] - s * COST, "eod_d2"
    for i in range(i0 + 1, end_i + 1):
        o, h, lo = bars.o[i], bars.h[i], bars.l[i]
        if L is not None and add_i is None and ((s > 0 and lo <= L) or (s < 0 and h >= L)):
            add_i = i
            add_px = (min(o, L) if s > 0 else max(o, L)) + s * COST
        if (s > 0 and lo <= stop) or (s < 0 and h >= stop):
            exit_i, why = i, "stop"
            exit_px = (min(o, stop) if s > 0 else max(o, stop)) - s * COST
            break
    legs = [leg(s, eod["qty"], T["entry"], T["i_entry"], exit_i, exit_px)]
    fin = financing_jpy(bars, s, eod["qty"], i0, exit_i, mid)
    if add_i is not None:
        legs.append(leg(s, add_qty, add_px, add_i, exit_i, exit_px))
        fin += financing_jpy(bars, s, add_qty, add_i, exit_i, mid)
    return {"legs": legs, "why": why, "added": add_i is not None, "fin": fin, "add_level": L,
            "dist_pips": dist / PIP}


def build(trades: List[Dict], bars: Bars, add_qty: Optional[float], level: str, mode: str,
          friday: bool) -> Dict:
    by_s: Dict[str, List[Dict]] = defaultdict(list)
    for t in trades:
        by_s[t["session"]].append(t)
    legs: List[Dict] = []
    episodes: List[Dict] = []
    skip, day2 = set(), set()
    fin_total = 0.0
    for s in sorted(by_s):
        ts = sorted(by_s[s], key=lambda t: max(x["i"] for x in t["exits"]))
        if s in skip:
            episodes[-1]["day2_dropped_jpy"] += sum(
                leg(t["sign"], x["qty"], t["entry"], t["i_entry"], x["i"], x["px"])["pnl"] for t in ts for x in t["exits"])
            continue
        last = ts[-1]
        eod = [x for x in last["exits"] if x["reason"] == "eod_close"]
        ns = bars.next_session.get(s)
        ok = (add_qty is not None and eod and ns and s not in day2
              and last["sign"] * (eod[0]["px"] - last["entry"]) > 0
              and (friday or pd.Timestamp(s).weekday() != 4))
        for t in ts:
            for x in t["exits"]:
                if ok and t is last and x is eod[0]:
                    continue
                legs.append(leg(t["sign"], x["qty"], t["entry"], t["i_entry"], x["i"], x["px"]))
        if not ok:
            continue
        c = carry(bars, last, eod[0], bars.close_idx[ns], add_qty, level)
        legs += c["legs"]
        fin_total += c["fin"]
        base = leg(last["sign"], eod[0]["qty"], last["entry"], last["i_entry"], eod[0]["i"], eod[0]["px"])["pnl"]
        episodes.append({"session": s, "next": ns, "dir": "Long" if last["sign"] > 0 else "Short",
                         "why": c["why"], "added": c["added"], "dist_pips": c["dist_pips"],
                         "carry_jpy": sum(l["pnl"] for l in c["legs"]), "base_jpy": base, "fin_jpy": c["fin"],
                         "day2_dropped_jpy": 0.0})
        (skip if mode == "replace" else day2).add(ns)
    return {"legs": legs, "episodes": episodes, "fin_jpy": fin_total}


def metrics(bars: Bars, legs: List[Dict]) -> Dict:
    n = len(bars.t)
    real = np.zeros(n)
    oc = np.zeros(n)
    os_ = np.zeros(n)
    for g in legs:
        real[g["i_exit"]] += g["pnl"]
        a, b = g["i_entry"], g["i_exit"]
        if b > a:
            k = g["sign"] * g["qty"] * LOT
            oc[a:b] += k * (bars.c[a:b] - g["entry"])
            os_[a:b] += k * ((bars.l[a:b] if g["sign"] > 0 else bars.h[a:b]) - g["entry"])
    cum = np.cumsum(real)
    close_eq = cum + oc
    peak = np.maximum.accumulate(close_eq)
    net = cum[-1] / JPY_USD
    stress = float((cum + os_ - peak).min()) / JPY_USD
    yearly = pd.Series(real, index=bars.ny.dt.year.to_numpy()).groupby(level=0).sum() / JPY_USD
    yearly = yearly[yearly.index >= 2015]
    return {"net_usd": net, "close_dd_usd": float((close_eq - peak).min()) / JPY_USD, "stress_dd_usd": stress,
            "n_s": net / abs(stress) if stress else float("nan"), "yearly": yearly.round(0).to_dict()}


def run(hub: Path, email: bool) -> Path:
    hub.mkdir(parents=True, exist_ok=True)
    bars = Bars("2015-01-01")
    md = ["# USDJPY Asia-range: carry winning 11:59 close into day 2, add on retrace", "",
          "Day 1 = session whose final trade would eod_close at 11:59 in profit. Its eod units ride with the "
          "prior wide stop to day 2's 11:59 close; an add rests at the level below. "
          "`replace` = day 2's regular trade is skipped; `overlay` = it is traded too. "
          "Net/stress exclude financing; `fin` = rough overnight financing estimate.", ""]
    rows = []
    for book, sdir in BOOKS.items():
        trades = load_trades(sdir, bars)
        ref = json.loads((sdir / "metrics.json").read_text())
        variants = [("baseline (runner-only, close 11:59)", None, "retrace50", "replace", True)]
        for mode in ("replace", "overlay"):
            for level in ("retrace50", "range_mid"):
                for q in (0.0, 3.5, 7.0):
                    if q == 0 and level == "range_mid":
                        continue
                    variants.append(("%s add %g @ %s" % (mode, q, level if q else "-"), q, level, mode, True))
        for level in ("retrace50", "range_mid"):
            for q in (3.5, 7.0):
                variants.append(("replace add %g @ %s, no Friday carry" % (q, level), q, level, "replace", False))
        base_net = None
        for name, q, level, mode, fri in variants:
            b = build(trades, bars, q, level, mode, fri)
            m = metrics(bars, b["legs"])
            ep = pd.DataFrame(b["episodes"])
            row = {"book": book, "variant": name, **{k: v for k, v in m.items() if k != "yearly"},
                   "fin_usd": b["fin_jpy"] / JPY_USD}
            row["net_after_fin_usd"] = row["net_usd"] + row["fin_usd"]
            if base_net is None:
                base_net = m["net_usd"]
                row["ref_metrics_net"] = ref["net_usd"]
                row["ref_metrics_stress"] = ref["stress_dd_usd"]
            if not ep.empty:
                delta = (ep["carry_jpy"] - ep["base_jpy"] - ep["day2_dropped_jpy"]) / JPY_USD
                row.update({
                    "carries": len(ep), "add_fill": ep["added"].mean(), "stopped": (ep["why"] == "stop").mean(),
                    "carry_win": (ep["carry_jpy"] > 0).mean(), "delta_mean_usd": delta.mean(),
                    "delta_t": delta.mean() / (delta.std(ddof=1) / math.sqrt(len(delta))) if len(delta) > 1 else float("nan"),
                    "delta_pos": (delta > 0).mean(),
                    "carry_inc_usd": float((ep["carry_jpy"] - ep["base_jpy"]).sum() / JPY_USD),
                    "day2_given_up_usd": float(ep["day2_dropped_jpy"].sum() / JPY_USD),
                })
                ep.assign(delta_usd=delta).to_csv(hub / ("episodes_%s__%s.csv" % (book, name.replace(" ", "_").replace(",", "").replace("@", "at"))), index=False)
            row["yearly"] = m["yearly"]
            rows.append(row)
            print("%-12s %-48s net %9.0f stress %8.0f N/S %5.2f carries %s" % (
                book, name, m["net_usd"], m["stress_dd_usd"], m["n_s"], row.get("carries", "-")), flush=True)
    df = pd.DataFrame(rows)
    df.drop(columns=["yearly"]).to_csv(hub / "summary.csv", index=False)
    (hub / "summary.json").write_text(json.dumps(rows, indent=1, default=str))
    for book in BOOKS:
        d = df[df["book"] == book]
        b0 = d.iloc[0]
        md += ["## %s" % book, "",
               "Baseline reconstruction: net $%.0f / stress $%.0f (engine metrics.json: $%.0f / $%.0f)." % (
                   b0["net_usd"], b0["stress_dd_usd"], b0["ref_metrics_net"], b0["ref_metrics_stress"]), "",
               "| Variant | Net USD | Δ vs base | = carry gain | − day-2 trades given up | Stress DD | N/S | Carries | Add filled | Carry stopped | Carry win | Mean Δ/episode (t) | Est. financing | Net after fin. |",
               "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|"]
        for _, r in d.iterrows():
            car = not pd.isna(r.get("carries"))
            md.append("| %s | %.0f | %+.0f | %s | %s | %.0f | %.2f | %s | %s | %s | %s | %s | %+.0f | %.0f |" % (
                r["variant"], r["net_usd"], r["net_usd"] - b0["net_usd"],
                "%+.0f" % r["carry_inc_usd"] if car else "-", "%.0f" % r["day2_given_up_usd"] if car else "-",
                r["stress_dd_usd"], r["n_s"],
                "%d" % r["carries"] if car else "-",
                "%.0f%%" % (100 * r["add_fill"]) if car else "-",
                "%.0f%%" % (100 * r["stopped"]) if car else "-",
                "%.0f%%" % (100 * r["carry_win"]) if car else "-",
                "%+.0f (%.1f)" % (r["delta_mean_usd"], r["delta_t"]) if car else "-",
                r["fin_usd"], r["net_after_fin_usd"]))
        md.append("")
        yr = pd.DataFrame({r["variant"]: r["yearly"] for _, r in d.iterrows()}).T
        keep = [d.iloc[0]["variant"]] + [v for v in d["variant"] if v.startswith("replace add") and "Friday" not in v]
        y = yr.loc[keep].astype(int)
        md += ["Yearly net USD (%s):" % book, "",
               "| Variant | " + " | ".join(str(c) for c in y.columns) + " |",
               "|---|" + "---:|" * len(y.columns)]
        md += ["| %s | %s |" % (v, " | ".join("%d" % x for x in y.loc[v])) for v in y.index]
        md.append("")
    report = hub / "REPORT.md"
    report.write_text("\n".join(md) + "\n")
    print("\n".join(md))
    if email:
        from .notify_email import send_email

        send_email(subject="potions Asia carry-to-day-2 + retrace add vs runner-only", body=report.read_text())
    return report


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output-root", type=Path, default=HUB)
    p.add_argument("--email", action="store_true")
    args = p.parse_args(argv)
    run(args.output_root, args.email)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
