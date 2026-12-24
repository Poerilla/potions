"""USDJPY Asia range: (1) do winning days predict next-day range extension? (2) protected ranges.

Session D: Asia range = [D-1 19:00, D 03:00) NY (>= 180 1m bars), London = [03:00, 11:59].
First break = first London bar trading through the Asia high (Long) or low (Short); a bar that
breaks both is ambiguous and gets no direction. R = Asia high - low (entry -> wide stop).

Study 1 - winning days (conditioning day D, outcome on the next session D+1):
  def1 "runner closes positive", def2 "runner closes >= 1R".
  Engine tapes (2015+, long007): runner = units not exiting at TP1/TP2, last trade of the session.
  Bar proxy (2003+): first break not stopped (opposite level not traded through) by 11:59 and the
  11:59 close beyond the broken level (def1) / by >= 1R (def2).
  Outcomes on D+1: London break, first break in D's direction, first break reaches +1R / +2R
  before the opposite level (and same-direction versions), D+1 is itself def1, Asia range width
  vs its trailing 20-session median. Two-proportion z-test vs the complement (non-winning days).

Study 2 - protected ranges: the first London break holds and the opposite level is never traded
  through from the break to the horizon (London close 11:59, NY close 17:00, next session 11:59,
  week close Fri 17:00, 5 sessions). Rates and counts by year, weekday, week of month, month.

Hub -> ``live/state/asia_range_winday_protected_20261106/``.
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
HUB = REPO / "live" / "state" / "asia_range_winday_protected_20261106"
STATES = REPO / "live" / "state" / "asia_tp_sizing_fix_20261106" / "long007" / "states"
BOOKS = {
    "engine S_3_1_3_flt (live book)": STATES / "usdjpy_v2b_asia_range_london_S_3_1_3_flt",
    "engine S_3_3_3 (regime days, unfiltered)": STATES / "usdjpy_v2b_asia_range_london_S_3_3_3",
}
MIN_ASIA_BARS = 180
HORIZONS = ["london_1159", "ny_1700", "next_1159", "week_close", "five_sessions"]
DOW = ["Mon", "Tue", "Wed", "Thu", "Fri"]


def norm_sf(z: float) -> float:
    return 0.5 * math.erfc(z / math.sqrt(2))


def two_prop(k1, n1, k0, n0) -> float:
    if min(n1, n0) == 0:
        return float("nan")
    p = (k1 + k0) / (n1 + n0)
    se = math.sqrt(p * (1 - p) * (1 / n1 + 1 / n0)) if 0 < p < 1 else 0
    return 2 * norm_sf(abs(k1 / n1 - k0 / n0) / se) if se else float("nan")


def chi2_sf(x: float, k: int) -> float:
    if k <= 0:
        return float("nan")
    z = ((x / k) ** (1 / 3) - (1 - 2 / (9 * k))) / math.sqrt(2 / (9 * k))
    return norm_sf(z)


def chi2_groups(df: pd.DataFrame, group: str, flag: str) -> float:
    g = df.groupby(group)[flag].agg(["sum", "count"])
    p = g["sum"].sum() / g["count"].sum()
    if p in (0, 1):
        return float("nan")
    e1 = g["count"] * p
    e0 = g["count"] * (1 - p)
    x = (((g["sum"] - e1) ** 2) / e1 + (((g["count"] - g["sum"]) - e0) ** 2) / e0).sum()
    return chi2_sf(float(x), len(g) - 1)


def build_sessions() -> pd.DataFrame:
    df = pd.read_csv(REPO / "fx" / "usdjpy_1m.csv", usecols=["ts_event", "high", "low", "close"])
    ny = pd.to_datetime(df["ts_event"], utc=True).dt.tz_convert(NY)
    h, l, c = (df[k].to_numpy(float) for k in ("high", "low", "close"))
    tns = ny.dt.tz_convert("UTC").values.astype("datetime64[ns]").astype(np.int64)
    date = ny.dt.strftime("%Y-%m-%d").to_numpy()
    mins = (ny.dt.hour * 60 + ny.dt.minute).to_numpy()
    wd = ny.dt.weekday.to_numpy()
    m1159 = (mins == 719) & (wd < 5)
    close_idx = pd.Series(np.flatnonzero(m1159), index=date[m1159])
    close_idx = close_idx[~close_idx.index.duplicated()]
    am = (mins >= 19 * 60) | (mins < 3 * 60)
    sk = (pd.to_datetime(date[am]) + pd.to_timedelta((mins[am] >= 19 * 60).astype(int), unit="D")).strftime("%Y-%m-%d")
    g = pd.DataFrame({"s": sk, "h": h[am], "l": l[am]}).groupby("s").agg(hi=("h", "max"), lo=("l", "min"), n=("h", "size"))
    g = g[(g["n"] >= MIN_ASIA_BARS) & (g["hi"] > g["lo"])]
    S = pd.DataFrame({"i1159": close_idx}).join(g, how="inner")
    days = list(S.index)

    def idx_before(ts: pd.Timestamp) -> int:
        return int(np.searchsorted(tns, ts.tz_convert("UTC").value)) - 1

    rows = []
    for k, d in enumerate(days):
        r = S.loc[d]
        D = pd.Timestamp(d).tz_localize(NY)
        i03 = idx_before(D + timedelta(hours=3)) + 1
        i1 = int(r["i1159"])
        hi, lo = float(r["hi"]), float(r["lo"])
        R = hi - lo
        hh, ll = h[i03:i1 + 1], l[i03:i1 + 1]
        up = np.flatnonzero(hh > hi)
        dn = np.flatnonzero(ll < lo)
        bu = up[0] if len(up) else None
        bd = dn[0] if len(dn) else None
        sign, b = 0, None
        if bu is not None and (bd is None or bu < bd):
            sign, b = 1, i03 + int(bu)
        elif bd is not None and (bu is None or bd < bu):
            sign, b = -1, i03 + int(bd)
        rec = {"session": d, "hi": hi, "lo": lo, "R": R, "sign": sign, "broke_any": bool(len(up) or len(dn)),
               "ambiguous": bu is not None and bu == bd}
        ends = {
            "london_1159": i1,
            "ny_1700": idx_before(D + timedelta(hours=17)),
            "next_1159": int(S["i1159"].iloc[k + 1]) if k + 1 < len(days) else None,
            "week_close": idx_before(D + timedelta(days=4 - D.weekday(), hours=17)),
            "five_sessions": int(S["i1159"].iloc[k + 5]) if k + 5 < len(days) else None,
        }
        if sign:
            level, opp = (hi, lo) if sign > 0 else (lo, hi)
            seg_l = l[b:i1 + 1] if sign > 0 else -h[b:i1 + 1]
            viol = np.flatnonzero(seg_l < (lo if sign > 0 else -hi))
            stop_rel = int(viol[0]) if len(viol) else None
            fav = (h[b:i1 + 1] - hi) if sign > 0 else (lo - l[b:i1 + 1])
            fav = fav[: stop_rel] if stop_rel is not None else fav
            mfe = float(fav.max()) / R if len(fav) else 0.0
            close_r = sign * (c[i1] - level) / R
            stopped = stop_rel is not None
            rec.update({"mfe_r": mfe, "stopped_london": stopped, "close_r": close_r,
                        "def1": (not stopped) and close_r > 0, "def2": (not stopped) and close_r >= 1.0,
                        "ext1": mfe >= 1.0, "ext2": mfe >= 2.0})
            for hz, e in ends.items():
                if e is None or e < b:
                    rec["prot_" + hz] = None
                    continue
                rec["prot_" + hz] = bool(l[b:e + 1].min() >= lo) if sign > 0 else bool(h[b:e + 1].max() <= hi)
        else:
            rec.update({"mfe_r": 0.0, "stopped_london": None, "close_r": None, "def1": False, "def2": False,
                        "ext1": False, "ext2": False})
            for hz in ends:
                rec["prot_" + hz] = False
        rows.append(rec)
    out = pd.DataFrame(rows).set_index("session")
    dt = pd.to_datetime(out.index)
    out["year"] = dt.year
    out["dow"] = [DOW[x] for x in dt.weekday]
    out["wom"] = (dt.day - 1) // 7 + 1
    out["month"] = dt.month
    out["era"] = np.where(out.index < "2015-01-01", "2003-2014", "2015-2026")
    out["R_rel"] = out["R"] / out["R"].rolling(20, min_periods=10).median().shift(1)
    nxt = out.shift(-1)
    for col in ("sign", "broke_any", "ext1", "ext2", "def1", "def2", "R_rel", "mfe_r"):
        out["n_" + col] = nxt[col]
    return out


def engine_flags(sdir: Path) -> pd.DataFrame:
    fills = pd.read_csv(sdir / "fills.csv")
    units = pd.read_csv(sdir / "unit_trades.csv")
    it = pd.read_csv(sdir / "order_intents.csv")
    wide = it[it["reason"] == "v2b_wide_stop"].groupby("trade_id")["stop_price"].first()
    ent = fills[fills["reason"] == "entry"].set_index("trade_id")
    rows = []
    for tid, u in units.groupby("trade_id"):
        if tid not in ent.index or tid not in wide.index:
            continue
        e = ent.loc[tid]
        e = e.iloc[0] if isinstance(e, pd.DataFrame) else e
        sign = 1 if e["side"] == "buy" else -1
        run = u[~u["exit_reason"].isin(["tp1", "tp2"])]
        if run.empty:
            continue
        R = abs(float(e["price"]) - float(wide[tid]))
        move = sign * (run["exit_price"].astype(float).mean() - float(e["price"]))
        rows.append({"session": pd.Timestamp(e["ts"]).tz_convert(NY).strftime("%Y-%m-%d"), "ts": e["ts"], "esign": sign,
                     "def1": float(run["net_usd"].sum()) > 0, "def2": R > 0 and move >= R})
    df = pd.DataFrame(rows).sort_values("ts").groupby("session").tail(1).set_index("session")
    return df


OUTCOMES = [
    ("next breaks (any side)", lambda d: d["n_broke_any"] == True),
    ("next first break SAME direction", lambda d: d["n_sign"] == d["dir"]),
    ("next first break reaches +1R", lambda d: d["n_ext1"] == True),
    ("next reaches +1R in SAME direction", lambda d: (d["n_ext1"] == True) & (d["n_sign"] == d["dir"])),
    ("next first break reaches +2R", lambda d: d["n_ext2"] == True),
    ("next day is itself def1 (holds + closes beyond)", lambda d: d["n_def1"] == True),
    ("next day is itself def2 (>= 1R close)", lambda d: d["n_def2"] == True),
]


def cond_table(U: pd.DataFrame, flag: str) -> List[Dict]:
    U = U[U["n_sign"].notna()]
    A, B = U[U[flag]], U[~U[flag]]
    out = []
    for name, f in OUTCOMES:
        ka, kb = int(f(A).sum()), int(f(B).sum())
        out.append({"outcome": name, "n_win": len(A), "p_win": ka / max(1, len(A)), "n_other": len(B),
                    "p_other": kb / max(1, len(B)), "lift": (ka / max(1, len(A))) - (kb / max(1, len(B))),
                    "p_value": two_prop(ka, len(A), kb, len(B))})
    out.append({"outcome": "next Asia range / trailing median (mean)", "n_win": len(A), "p_win": float(A["n_R_rel"].mean()),
                "n_other": len(B), "p_other": float(B["n_R_rel"].mean()), "lift": float(A["n_R_rel"].mean() - B["n_R_rel"].mean()),
                "p_value": float("nan")})
    return out


def md_cond(title: str, rows: List[Dict]) -> List[str]:
    md = ["#### " + title, "", "| Next-day outcome | After win | After other | Lift | p |", "|---|---:|---:|---:|---:|"]
    for r in rows:
        ratio = "range" in r["outcome"]
        fmt = (lambda v: "%.2f" % v) if ratio else (lambda v: "%.0f%%" % (100 * v))
        md.append("| %s | %s (n=%d) | %s (n=%d) | %s | %s |" % (
            r["outcome"], fmt(r["p_win"]), r["n_win"], fmt(r["p_other"]), r["n_other"],
            ("%+.2f" % r["lift"]) if ratio else ("%+.1f pp" % (100 * r["lift"])),
            "-" if math.isnan(r["p_value"]) else "%.3f" % r["p_value"]))
    return md + [""]


def run(hub: Path, email: bool) -> Path:
    hub.mkdir(parents=True, exist_ok=True)
    S = build_sessions()
    S.to_csv(hub / "sessions.csv")
    md = ["# USDJPY Asia range: winning days → next day, and protected ranges", "", __doc__.split("\n\n", 1)[1].split("Hub ->")[0].strip(), ""]
    summary: Dict = {"study1": {}, "study2": {}}

    md += ["## Study 1 — do winning days predict next-day extension?", ""]
    for label, sdir in BOOKS.items():
        E = engine_flags(sdir)
        U = S.join(E[["esign", "def1", "def2"]].rename(columns={"def1": "e1", "def2": "e2"}), how="inner")
        U["dir"] = U["esign"]
        md += ["### %s — %d traded sessions (2015+)" % (label, len(U)), ""]
        for flag, nm in (("e1", "def1 runner closes positive"), ("e2", "def2 runner closes >= 1R")):
            U["_f"] = U[flag].astype(bool)
            rows = cond_table(U, "_f")
            summary["study1"]["%s | %s" % (label, nm)] = rows
            md += md_cond("%s (%.0f%% of days)" % (nm, 100 * U["_f"].mean()), rows)
    P = S[S["sign"] != 0].copy()
    P["dir"] = P["sign"]
    for era in ("2003-2014", "2015-2026", None):
        Q = P if era is None else P[P["era"] == era]
        md += ["### Bar proxy, every session with a London break — %s (%d sessions)" % (era or "2003-2026", len(Q)), ""]
        for flag, nm in (("def1", "def1 proxy: held + 11:59 close beyond the broken level"),
                         ("def2", "def2 proxy: held + 11:59 close >= 1R beyond")):
            Q = Q.assign(_f=Q[flag].astype(bool))
            rows = cond_table(Q, "_f")
            summary["study1"]["proxy %s | %s" % (era or "all", nm)] = rows
            md += md_cond("%s (%.0f%% of days)" % (nm, 100 * Q["_f"].mean()), rows)

    md += ["## Study 2 — protected ranges (first London break holds; opposite level never traded through)", ""]
    n_all = len(S)
    md += ["Sessions with an Asia range: %d (2003–2026). London break: %.0f%%, ambiguous same-bar double break: %d." % (
        n_all, 100 * (S["sign"] != 0).mean(), int(S["ambiguous"].sum())), "",
           "| Horizon | Protected % of all sessions | % of broken sessions | Long | Short | Per year (avg) |",
           "|---|---:|---:|---:|---:|---:|"]
    yrs = S["year"].nunique()
    for hz in HORIZONS:
        col = S["prot_" + hz]
        valid = col.notna()
        p = col[valid].astype(bool)
        br = S.loc[valid & (S["sign"] != 0), "prot_" + hz].astype(bool)
        lg = int((p & (S.loc[valid, "sign"] > 0)).sum())
        sh = int((p & (S.loc[valid, "sign"] < 0)).sum())
        summary["study2"][hz] = {"rate_all": p.mean(), "rate_broken": br.mean(), "long": lg, "short": sh}
        md.append("| %s | %.1f%% | %.1f%% | %d | %d | %.1f |" % (hz, 100 * p.mean(), 100 * br.mean(), lg, sh, p.sum() / yrs))
    md.append("")
    keyh = ["ny_1700", "next_1159", "week_close"]
    for grp, label, order in (("dow", "Weekday", DOW), ("wom", "Week of month", [1, 2, 3, 4, 5]),
                              ("month", "Month", list(range(1, 13)))):
        md += ["### By %s (protected rate, %% of all sessions; L/S = long/short counts)" % label.lower(), "",
               "| %s | Sessions | %s |" % (label, " | ".join("%s %% (L/S)" % h for h in keyh)),
               "|---|---:|" + "---:|" * len(keyh)]
        for gv in order:
            G = S[S[grp] == gv]
            cells = []
            for hz in keyh:
                v = G["prot_" + hz].dropna().astype(bool)
                sg = G.loc[v.index, "sign"]
                cells.append("%.1f%% (%d/%d)" % (100 * v.mean(), int((v & (sg > 0)).sum()), int((v & (sg < 0)).sum())))
            md.append("| %s | %d | %s |" % (gv, len(G), " | ".join(cells)))
        pv = []
        for hz in keyh:
            T = S[S["prot_" + hz].notna()].assign(_p=lambda x: x["prot_" + hz].astype(bool))
            pv.append("%s p=%.3f" % (hz, chi2_groups(T, grp, "_p")))
        md += ["", "Chi-square (rate equal across groups): " + ", ".join(pv), ""]
        summary["study2"]["chi2_" + grp] = pv
    md += ["### By year (protected count long/short; rate % of sessions)", "",
           "| Year | Sessions | %s |" % " | ".join(keyh), "|---|---:|" + "---:|" * len(keyh)]
    for y in sorted(S["year"].unique()):
        G = S[S["year"] == y]
        cells = []
        for hz in keyh:
            v = G["prot_" + hz].dropna().astype(bool)
            sg = G.loc[v.index, "sign"]
            cells.append("%d / %d (%.0f%%)" % (int((v & (sg > 0)).sum()), int((v & (sg < 0)).sum()), 100 * v.mean()))
        md.append("| %d | %d | %s |" % (y, len(G), " | ".join(cells)))
    md.append("")

    report = hub / "REPORT.md"
    report.write_text("\n".join(md) + "\n")
    (hub / "summary.json").write_text(json.dumps(summary, indent=1, default=str))
    print("\n".join(md))
    if email:
        from .notify_email import send_email

        send_email(subject="potions USDJPY Asia range: winning days -> next day + protected ranges", body=report.read_text())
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
