"""USDJPY standalone overnight carry sleeve (Asia-range breakout still winning at 11:59 NY).

Rules (per weekday London session D, Asia range = [D-1 19:00, D 03:00) NY, >= 180 1m bars):

- Signal at the 11:59 NY bar close of D: close > Asia high -> Long; close < Asia low -> Short.
  (Proxy for "the v2b Asia-range breakout trade is still open and in profit at 11:59".)
- Enter ``qty`` lots at the 11:59 close (0.6 pip adverse), stop = opposite side of the Asia range
  (the breakout trade's wide stop), exit at the next session's 11:59 close (0.6 pip adverse).
  Gaps through the stop fill at the bar open. 7 JPY per lot.
- Optional add of ``add_qty`` lots at 50% of the way from the 11:59 close back to the stop.
- Regime = prior day's daily MA50 > MA150 (the S_3_3_3 "unfiltered" book's only filter).

Benchmarks on the same days: always-long / always-short 11:59 -> next 11:59 without a stop.
Fidelity: signal days vs engine carry episodes (long007 S_3_3_3) on 2015+.
Hub -> ``live/state/asia_overnight_carry_sleeve_20261106/``.
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import timedelta
from pathlib import Path
from typing import Dict, List

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
NY = "America/New_York"
HUB = REPO / "live" / "state" / "asia_overnight_carry_sleeve_20261106"
ENGINE_EP = REPO / "live" / "state" / "asia_carry_add_day2_20261106" / "episodes_S_3_3_3__overlay_add_0_at_-.csv"
PIP = 0.01
LOT = 100_000.0
FEE = 7.0
COST = 0.6 * PIP
JPY_USD = 110.0
MIN_ASIA_BARS = 180
QTY = 9.0
MARKUP = 0.01
RATE_DIFF = {2003: 0.011, 2004: 0.0135, 2005: 0.032, 2006: 0.049, 2007: 0.05, 2008: 0.019, 2009: 0.001,
             2010: 0.001, 2011: 0.0, 2012: 0.0005, 2013: 0.0, 2014: 0.0, 2015: 0.001, 2016: 0.0045,
             2017: 0.011, 2018: 0.019, 2019: 0.0225, 2020: 0.005, 2021: 0.0018, 2022: 0.018, 2023: 0.051,
             2024: 0.0505, 2025: 0.038, 2026: 0.031}


def load_bars():
    df = pd.read_csv(REPO / "fx" / "usdjpy_1m.csv", usecols=["ts_event", "open", "high", "low", "close"])
    ny = pd.to_datetime(df["ts_event"], utc=True).dt.tz_convert(NY)
    return ny, df["open"].to_numpy(float), df["high"].to_numpy(float), df["low"].to_numpy(float), df["close"].to_numpy(float)


def regime_days() -> set:
    d = pd.read_csv(REPO / "fx" / "usdjpy_daily.csv", parse_dates=["date"]).sort_values("date")
    c = pd.to_numeric(d["close"], errors="coerce")
    elig = (c.rolling(50).mean() > c.rolling(150).mean()).shift(1).fillna(False)
    return {x.strftime("%Y-%m-%d") for x in d.loc[elig.astype(bool), "date"]}


def sessions(ny: pd.Series, h, l, c) -> pd.DataFrame:
    t = ny.to_numpy()
    date = ny.dt.strftime("%Y-%m-%d").to_numpy()
    mins = (ny.dt.hour * 60 + ny.dt.minute).to_numpy()
    wd = ny.dt.weekday.to_numpy()
    close_mask = (mins == 11 * 60 + 59) & (wd < 5)
    close_idx = pd.Series(np.flatnonzero(close_mask), index=date[close_mask])
    close_idx = close_idx[~close_idx.index.duplicated()]
    # Asia window bars keyed by session date: >= 19:00 belongs to the next calendar day.
    asia_mask = (mins >= 19 * 60) | (mins < 3 * 60)
    sess = pd.to_datetime(date[asia_mask]) + pd.to_timedelta((mins[asia_mask] >= 19 * 60).astype(int), unit="D")
    a = pd.DataFrame({"s": sess.strftime("%Y-%m-%d"), "h": h[asia_mask], "l": l[asia_mask]})
    g = a.groupby("s").agg(hi=("h", "max"), lo=("l", "min"), n=("h", "size"))
    g = g[g["n"] >= MIN_ASIA_BARS]
    out = pd.DataFrame({"i1159": close_idx})
    out = out.join(g, how="inner")
    out["next"] = list(out.index[1:]) + [None]
    out["i_next"] = list(out["i1159"].iloc[1:]) + [None]
    out = out.dropna(subset=["next"])
    out["i_next"] = out["i_next"].astype(int)
    out["c1159"] = c[out["i1159"].to_numpy()]
    return out


def financing(ny, sign, qty, i0, i1, px) -> float:
    t0, t1 = ny.iloc[i0], ny.iloc[i1]
    tot, day = 0.0, t0.normalize()
    while day <= t1:
        roll = day + timedelta(hours=17)
        if t0 < roll <= t1 and roll.weekday() < 5:
            r = RATE_DIFF.get(roll.year, 0.02)
            rate = (r - MARKUP) if sign > 0 else -(r + MARKUP)
            tot += qty * LOT * rate / 365.0 * (3 if roll.weekday() == 2 else 1) * px
        day += timedelta(days=1)
    return tot


def trade(o, h, l, c, i0, i1, sign, stop, qty, add_qty) -> Dict:
    entry = c[i0] + sign * COST
    lo_, hi_ = l[i0 + 1:i1 + 1], h[i0 + 1:i1 + 1]
    if stop is not None:
        hit = (lo_ <= stop) if sign > 0 else (hi_ >= stop)
        k = int(np.argmax(hit)) if hit.any() else None
    else:
        k = None
    if k is not None:
        ix = i0 + 1 + k
        px = (min(o[ix], stop) if sign > 0 else max(o[ix], stop)) - sign * COST
        why = "stop"
    else:
        ix, px, why = i1, c[i1] - sign * COST, "eod_d2"
    legs = [(sign, qty, entry, i0, ix, px)]
    if add_qty and stop is not None:
        L = 0.5 * (c[i0] + stop)
        seg = slice(i0 + 1, ix + 1)
        hitL = (l[seg] <= L) if sign > 0 else (h[seg] >= L)
        if hitL.any():
            j = i0 + 1 + int(np.argmax(hitL))
            fpx = (min(o[j], L) if sign > 0 else max(o[j], L)) + sign * COST
            legs.append((sign, add_qty, fpx, j, ix, px))
    pnl = sum(s * q * LOT * (x - e) - FEE * q for s, q, e, _, _, x in legs)
    return {"legs": legs, "pnl": pnl, "why": why, "added": len(legs) > 1}


def curve_stats(n, legs, l, h, c) -> Dict:
    real = np.zeros(n)
    oc = np.zeros(n)
    os_ = np.zeros(n)
    for s, q, e, a, b, x in legs:
        real[b] += s * q * LOT * (x - e) - FEE * q
        if b > a:
            k = s * q * LOT
            oc[a:b] += k * (c[a:b] - e)
            os_[a:b] += k * ((l[a:b] if s > 0 else h[a:b]) - e)
    cum = np.cumsum(real)
    peak = np.maximum.accumulate(cum + oc)
    net = cum[-1] / JPY_USD
    stress = float((cum + os_ - peak).min()) / JPY_USD
    return {"net_usd": net, "stress_dd_usd": stress, "n_s": net / abs(stress) if stress < 0 else float("nan")}


def summarize(name, rows, n, l, h, c, ny) -> Dict:
    if not rows:
        return {"variant": name, "n": 0}
    legs = [lg for r in rows for lg in r["legs"]]
    st = curve_stats(n, legs, l, h, c)
    p = pd.Series([r["pnl"] / JPY_USD for r in rows])
    fin = sum(r["fin"] for r in rows) / JPY_USD
    return {"variant": name, "n": len(rows), **st, "wr": float((p > 0).mean()), "avg_usd": float(p.mean()),
            "t": float(p.mean() / (p.std(ddof=1) / math.sqrt(len(p)))) if len(p) > 1 else float("nan"),
            "stopped": float(np.mean([r["why"] == "stop" for r in rows])),
            "add_fill": float(np.mean([r["added"] for r in rows])),
            "fin_usd": fin, "net_after_fin_usd": st["net_usd"] + fin,
            "n_s_after_fin": (st["net_usd"] + fin) / abs(st["stress_dd_usd"]) if st["stress_dd_usd"] < 0 else float("nan")}


def run(hub: Path, email: bool) -> Path:
    hub.mkdir(parents=True, exist_ok=True)
    ny, o, h, l, c = load_bars()
    n = len(c)
    S = sessions(ny, h, l, c)
    reg = regime_days()
    S["regime"] = S.index.isin(reg)
    S["sig"] = np.where(S["c1159"] > S["hi"], 1, np.where(S["c1159"] < S["lo"], -1, 0))
    S["era"] = np.where(S.index < "2015-01-01", "2003-2014 (OOS)", "2015-2026 (IS)")
    S["fri"] = pd.to_datetime(S.index).weekday == 4
    live = S["regime"] & (S["sig"] != 0)
    S["first"] = live & ~live.shift(1, fill_value=False)

    detail = []
    for s, r in S.iterrows():
        rec = {"session": s, "era": r["era"], "regime": bool(r["regime"]), "sig": int(r["sig"]), "fri": bool(r["fri"]),
               "first": bool(r["first"])}
        i0, i1 = int(r["i1159"]), int(r["i_next"])
        if r["sig"] != 0:
            stop = r["lo"] if r["sig"] > 0 else r["hi"]
            for tag, aq in (("sleeve", 0.0), ("sleeve_add", QTY / 2)):
                t = trade(o, h, l, c, i0, i1, int(r["sig"]), stop, QTY, aq)
                t["fin"] = sum(financing(ny, sg, q, a, b, c[i0]) for sg, q, _, a, b, _ in t["legs"])
                rec[tag] = t
        for tag, sg in (("always_long", 1), ("always_short", -1)):
            t = trade(o, h, l, c, i0, i1, sg, None, QTY, 0)
            t["fin"] = financing(ny, sg, QTY, i0, i1, c[i0])
            rec[tag] = t
        detail.append(rec)

    def pick(era=None, regime=None, sig_only=True, fri=True, tag="sleeve", side=None, first=None):
        out = []
        for d in detail:
            if era and d["era"] != era:
                continue
            if first is not None and d["first"] != first:
                continue
            if regime is not None and d["regime"] != regime:
                continue
            if not fri and d["fri"]:
                continue
            if sig_only and d["sig"] == 0:
                continue
            if side and d["sig"] != side:
                continue
            if tag in d:
                out.append(d[tag])
        return out

    rows = []
    for era in ("2003-2014 (OOS)", "2015-2026 (IS)", None):
        lab = "%s | regime | FIRST signal day (prev session no signal)" % (era or "2003-2026")
        rows.append(summarize(lab + " | sleeve 9 lots", pick(era, True, first=True), n, l, h, c, ny))
        rows.append(summarize(lab + " | sleeve 9 + add 4.5 @ 50%", pick(era, True, tag="sleeve_add", first=True), n, l, h, c, ny))
        rows.append(summarize(lab + " | longs only", pick(era, True, side=1, first=True), n, l, h, c, ny))
        rows.append(summarize(lab + " | shorts only", pick(era, True, side=-1, first=True), n, l, h, c, ny))
        rows.append(summarize(lab + " | no Friday", pick(era, True, fri=False, first=True), n, l, h, c, ny))
        rows.append(summarize(lab + " | null: always long same days", pick(era, True, tag="always_long", first=True), n, l, h, c, ny))
        rows.append(summarize("%s | regime | streak day 2+ | sleeve 9 lots" % (era or "2003-2026"), pick(era, True, first=False), n, l, h, c, ny))
    for era in ("2003-2014 (OOS)", "2015-2026 (IS)", None):
        for regime, rl in ((True, "regime MA50>MA150"), (False, "regime off"), (None, "all days")):
            lab = "%s | %s" % (era or "2003-2026", rl)
            rows.append(summarize(lab + " | sleeve 9 lots", pick(era, regime), n, l, h, c, ny))
            rows.append(summarize(lab + " | sleeve 9 + add 4.5 @ 50%", pick(era, regime, tag="sleeve_add"), n, l, h, c, ny))
            rows.append(summarize(lab + " | sleeve longs only", pick(era, regime, side=1), n, l, h, c, ny))
            rows.append(summarize(lab + " | sleeve shorts only", pick(era, regime, side=-1), n, l, h, c, ny))
            rows.append(summarize(lab + " | sleeve no Friday", pick(era, regime, fri=False), n, l, h, c, ny))
            rows.append(summarize(lab + " | null: always long, same signal days", pick(era, regime, tag="always_long"), n, l, h, c, ny))
            rows.append(summarize(lab + " | null: always short, same signal days", pick(era, regime, tag="always_short"), n, l, h, c, ny))
            rows.append(summarize(lab + " | null: always long, every day", pick(era, regime, sig_only=False, tag="always_long"), n, l, h, c, ny))
    df = pd.DataFrame(rows)
    df.to_csv(hub / "summary.csv", index=False)

    yr: Dict[str, List] = {}
    for d in detail:
        if d["first"]:
            y = yr.setdefault(d["session"][:4], [0.0, 0])
            y[0] += d["sleeve"]["pnl"] / JPY_USD
            y[1] += 1

    det = []
    for d in detail:
        row = {k: v for k, v in d.items() if not isinstance(v, dict)}
        if "sleeve" in d:
            row.update({"sleeve_usd": d["sleeve"]["pnl"] / JPY_USD, "sleeve_why": d["sleeve"]["why"],
                        "sleeve_add_usd": d["sleeve_add"]["pnl"] / JPY_USD})
        row["always_long_usd"] = d["always_long"]["pnl"] / JPY_USD
        det.append(row)
    det = pd.DataFrame(det)
    det.to_csv(hub / "detail.csv", index=False)

    fid = ""
    if ENGINE_EP.exists():
        ep = pd.read_csv(ENGINE_EP)
        e_days = dict(zip(ep["session"], np.where(ep["dir"] == "Long", 1, -1)))
        p = det[(det["session"] >= "2015-01-01") & det["regime"]]
        p_days = dict(zip(p.loc[p["sig"] != 0, "session"], p.loc[p["sig"] != 0, "sig"]))
        both = set(e_days) & set(p_days)
        same = sum(e_days[k] == p_days[k] for k in both)
        fid = ("Proxy fidelity (2015+, regime days): engine carry days %d, proxy signal days %d, overlap %d "
               "(%.0f%% of engine days), same direction on %d/%d." % (
                   len(e_days), len(p_days), len(both), 100 * len(both) / max(1, len(e_days)), same, len(both)))

    md = ["# USDJPY overnight carry sleeve: Asia-range breakout still winning at 11:59 NY", "", __doc__.split("\n\n", 1)[1].strip(), "",
          fid, "",
          "| Slice | N | Net USD | Stress DD | N/S | WR | Avg USD | t | Stopped | Est. fin. | N/S after fin. |",
          "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for _, r in df.iterrows():
        if not r.get("n"):
            continue
        md.append("| %s | %d | %.0f | %.0f | %.2f | %.0f%% | %+.0f | %.1f | %.0f%% | %+.0f | %.2f |" % (
            r["variant"], r["n"], r["net_usd"], r["stress_dd_usd"], r["n_s"], 100 * r["wr"], r["avg_usd"], r["t"],
            100 * r["stopped"], r["fin_usd"], r["n_s_after_fin"]))
    md += ["", "Yearly sleeve net USD (regime FIRST signal days, 9 lots): " + ", ".join(
        "%s %+.0f (n=%d)" % (y, v[0], v[1]) for y, v in sorted(yr.items())), ""]
    report = hub / "REPORT.md"
    report.write_text("\n".join(md) + "\n")
    print("\n".join(md))
    (hub / "summary.json").write_text(json.dumps(rows, indent=1, default=str))
    if email:
        from .notify_email import send_email

        send_email(subject="potions USDJPY overnight carry sleeve (rules, N/S, OOS 2003-2014)", body=report.read_text())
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
