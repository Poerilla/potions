"""Top 50 US and top 50 Canadian stocks by calendar-year total return, 2017-2026.

Universe is current common-stock listings (NYSE, Nasdaq, NYSE American, TSX, TSXV).
A name is eligible for a year only when it already has 150 sessions before that
year, so IPO years are excluded and SMA150 exists at the prior close.

Each winner is profiled on two facts:
- bottoming: prior year-end close was below SMA150
- breakout: a later close took out that year's January-March high

Charts are one stock, one year. Research only.
"""

from __future__ import annotations

import json
import re
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import numpy as np
import pandas as pd
import requests
import yaml

from .notify_email import send_email
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "top100_yearly_us_ca"
CACHE = OUT / "cache"
CHARTS = OUT / "charts"

US_EXCH = {"Q": "NASDAQ", "N": "NYSE", "A": "NYSE American", "P": "NYSE Arca", "Z": "BATS", "V": "IEX"}
BEHAVIOUR_ORDER = ["BOTTOM_BREAKOUT", "TREND_BREAKOUT", "Q1_RALLY", "BOTTOM_RECLAIM", "NO_BREAKOUT"]
BEHAVIOUR_COLOR = {
    "BOTTOM_BREAKOUT": "#0e8a6a",
    "TREND_BREAKOUT": "#2980b9",
    "Q1_RALLY": "#d35400",
    "BOTTOM_RECLAIM": "#8e44ad",
    "NO_BREAKOUT": "#7f8c8d",
}


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def load_config() -> dict:
    return yaml.safe_load((OUT / "config.yaml").read_text())


def _get(url: str) -> bytes:
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=60)
    r.raise_for_status()
    return r.content


def build_universe() -> pd.DataFrame:
    raw = _get("https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqtraded.txt").decode("utf-8", "replace")
    lines = [ln.split("|") for ln in raw.splitlines() if ln and not ln.startswith("File Creation")]
    hdr, data = lines[0], lines[1:]
    us_rows = []
    name_ok = re.compile(r"Common Stock|Common Share|Ordinary Share|American Depositary|Depositary Share", re.I)
    name_bad = re.compile(r"Warrant|Right|Unit|Preferred|Debenture|Notes due|Bond|ETF|ETN|\bFund\b", re.I)
    for rec in data:
        if len(rec) < len(hdr):
            continue
        d = dict(zip(hdr, rec))
        if d.get("ETF") == "Y" or d.get("Test Issue") == "Y" or d.get("NextShares") == "Y":
            continue
        sym = d["Symbol"].strip()
        if any(c in sym for c in ("$", "/", "^", " ")) or sym.endswith((".U", ".W", ".R", ".WS")):
            continue
        if not name_ok.search(d["Security Name"]) or name_bad.search(d["Security Name"]):
            continue
        yahoo = sym.replace(".", "-")
        us_rows.append({
            "yahoo": yahoo, "symbol": sym, "name": d["Security Name"].strip(),
            "country": "US", "venue": US_EXCH.get(d["Listing Exchange"], d["Listing Exchange"]),
        })

    ca_rows = []
    drop_suf = {"U", "UN", "P", "WT", "W", "R", "DB", "RT", "IR", "PR"}
    name_bad_ca = re.compile(r"ETF|ETN|Debenture|Preferred|Warrant|Right\b|Notes|Bond|Split Corp|Income Fund|\bFund\b", re.I)
    for venue, url in (
        ("TSX", "https://www.tsx.com/json/company-directory/search/tsx/%5E"),
        ("TSXV", "https://www.tsx.com/json/company-directory/search/tsxv/%5E"),
    ):
        blob = json.loads(_get(url))
        for co in blob["results"]:
            if name_bad_ca.search(co.get("name") or ""):
                continue
            for ins in co.get("instruments") or []:
                sym = (ins.get("symbol") or "").strip().upper()
                suf = sym.split(".", 1)[1] if "." in sym else ""
                if suf in drop_suf or suf.startswith("PR") or suf.startswith("DB") or suf.startswith("WT"):
                    continue
                if not re.fullmatch(r"[A-Z][A-Z0-9]{0,5}(\.[A-Z])?", sym):
                    continue
                yahoo = sym.replace(".", "-") + (".V" if venue == "TSXV" else ".TO")
                ca_rows.append({
                    "yahoo": yahoo, "symbol": sym, "name": (ins.get("name") or co["name"]).strip(),
                    "country": "CA", "venue": venue,
                })
    uni = pd.DataFrame(us_rows + ca_rows).drop_duplicates("yahoo")
    uni.to_csv(OUT / "universe.csv", index=False)
    _progress("universe US %d  CA %d" % ((uni.country == "US").sum(), (uni.country == "CA").sum()))
    return uni


def _cache_path(yahoo: str, start: str) -> Path:
    return CACHE / ("%s_%s_daily.csv" % (yahoo.replace(".", "_").replace("-", "_"), start[:4]))


def fetch_one(yahoo: str, start: str, cache_hours: float) -> str:
    path = _cache_path(yahoo, start)
    if path.exists():
        age_h = (time.time() - path.stat().st_mtime) / 3600.0
        if age_h < cache_hours and path.stat().st_size > 0:
            return "cached"
    s = int(pd.Timestamp(start).tz_localize("UTC").timestamp())
    e = int(time.time()) + 86400
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/%s"
        "?period1=%d&period2=%d&interval=1d&events=history&includeAdjustedClose=true"
        % (yahoo, s, e)
    )
    last_err = "empty"
    for attempt in range(4):
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
            if r.status_code == 429:
                time.sleep(2.0 + attempt)
                continue
            r.raise_for_status()
            result = (r.json().get("chart") or {}).get("result") or []
            if not result or not result[0].get("timestamp"):
                path.write_text("date,open,high,low,close,volume,ticker\n", encoding="utf-8")
                return "nodata"
            data = result[0]
            q = (data.get("indicators") or {}).get("quote", [{}])[0]
            adj = ((data.get("indicators") or {}).get("adjclose") or [{}])[0].get("adjclose") or q.get("close")
            df = pd.DataFrame({
                "date": pd.to_datetime(data["timestamp"], unit="s", utc=True).tz_convert(None).normalize(),
                "open": q.get("open"), "high": q.get("high"), "low": q.get("low"),
                "close": q.get("close"), "adj_close": adj, "volume": q.get("volume"),
            }).dropna(subset=["close"])
            factor = pd.to_numeric(df["adj_close"], errors="coerce") / pd.to_numeric(df["close"], errors="coerce")
            factor = factor.replace([np.inf, -np.inf], np.nan).fillna(1.0)
            raw_close = pd.to_numeric(df["close"], errors="coerce")
            for c in ("open", "high", "low", "close"):
                df[c] = pd.to_numeric(df[c], errors="coerce") * factor
            df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
            df["raw_close"] = raw_close
            df["ticker"] = yahoo
            df = df.dropna(subset=["high", "low", "close"]).sort_values("date")
            df = df[["date", "open", "high", "low", "close", "volume", "raw_close", "ticker"]]
            if df.empty:
                path.write_text("date,open,high,low,close,volume,raw_close,ticker\n", encoding="utf-8")
                return "nodata"
            df.to_csv(path, index=False)
            return "ok"
        except Exception as exc:  # noqa: BLE001
            last_err = type(exc).__name__
            time.sleep(0.6 + attempt)
    return "fail:" + last_err


def download_all(uni: pd.DataFrame, cfg: dict) -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    tickers = uni["yahoo"].tolist()
    counts = {"ok": 0, "cached": 0, "nodata": 0, "fail": 0}
    done = 0
    with ThreadPoolExecutor(max_workers=int(cfg["workers"])) as pool:
        futs = {pool.submit(fetch_one, t, cfg["history_start"], float(cfg["cache_hours"])): t for t in tickers}
        for fut in as_completed(futs):
            done += 1
            status = fut.result()
            key = "fail" if status.startswith("fail") else status
            counts[key] = counts.get(key, 0) + 1
            if done % 400 == 0 or done == len(tickers):
                _progress("download %d/%d %s" % (done, len(tickers), counts))


def _load_prices(yahoo: str, start: str) -> pd.DataFrame:
    path = _cache_path(yahoo, start)
    if not path.exists() or path.stat().st_size < 40:
        return pd.DataFrame()
    df = pd.read_csv(path, parse_dates=["date"])
    if df.empty or "close" not in df.columns:
        return pd.DataFrame()
    df = df.dropna(subset=["close"]).sort_values("date").drop_duplicates("date")
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    df["high"] = pd.to_numeric(df["high"], errors="coerce")
    df["low"] = pd.to_numeric(df["low"], errors="coerce")
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
    if "raw_close" in df.columns:
        df["raw_close"] = pd.to_numeric(df["raw_close"], errors="coerce")
    else:
        df["raw_close"] = df["close"]
    return df.dropna(subset=["close", "high", "low"])


def score_symbol(row: pd.Series, cfg: dict) -> list:
    df = _load_prices(row["yahoo"], cfg["history_start"])
    if len(df) < cfg["min_bars_before_year"] + cfg["min_bars_in_year"]:
        return []
    df = df.set_index("date")
    close = df["close"]
    sma = close.rolling(cfg["sma_days"], min_periods=cfg["sma_days"]).mean()
    out = []
    for year in cfg["years"]:
        start = pd.Timestamp("%d-01-01" % year)
        end = pd.Timestamp("%d-12-31" % year)
        prior = close[close.index < start]
        if len(prior) < cfg["min_bars_before_year"]:
            continue
        year_df = df[(df.index >= start) & (df.index <= end)]
        if len(year_df) < cfg["min_bars_in_year"]:
            continue
        pclose = float(prior.iloc[-1])
        psma = float(sma.loc[prior.index[-1]])
        if not np.isfinite(pclose) or not np.isfinite(psma) or pclose < cfg["min_prior_close"]:
            continue
        tail = df.loc[prior.index[-cfg["dollar_vol_window"]:]]
        dv = float((tail["raw_close"] * tail["volume"]).median())
        if not np.isfinite(dv) or dv < cfg["min_median_dollar_vol"]:
            continue
        day_ret = year_df["close"].pct_change()
        if float(day_ret.max()) > cfg["max_one_day_return"]:
            continue
        y_close = float(year_df["close"].iloc[-1])
        yret = y_close / pclose - 1.0
        orb = year_df[year_df.index.month <= 3]
        or_high = or_low = np.nan
        breakout = breakdown = ""
        ret_q1 = np.nan
        if len(orb) >= 20:
            or_high = float(orb["high"].max())
            or_low = float(orb["low"].min())
            after = year_df[year_df.index > orb.index[-1]]
            up = after[after["close"] > or_high]
            dn = after[after["close"] < or_low]
            if len(up):
                breakout = str(up.index[0].date())
            if len(dn):
                breakdown = str(dn.index[0].date())
            ret_q1 = float(orb["close"].iloc[-1]) / pclose - 1.0
        started_below = bool(pclose < psma)
        reclaim = ""
        if started_below:
            back = year_df[year_df["close"] > sma.reindex(year_df.index)]
            if len(back):
                reclaim = str(back.index[0].date())
        high_date = year_df["high"].idxmax()
        if breakout and started_below:
            behaviour = "BOTTOM_BREAKOUT"
        elif breakout:
            behaviour = "TREND_BREAKOUT"
        elif high_date.month <= 3:
            behaviour = "Q1_RALLY"
        elif started_below and reclaim:
            behaviour = "BOTTOM_RECLAIM"
        else:
            behaviour = "NO_BREAKOUT"
        above = ""
        if breakout:
            bdt = pd.Timestamp(breakout)
            above = bool(float(year_df.loc[bdt, "close"]) > float(sma.loc[bdt])) if bdt in sma.index and np.isfinite(sma.loc[bdt]) else ""
        out.append({
            "year": year, "country": row["country"], "venue": row["venue"],
            "yahoo": row["yahoo"], "symbol": row["symbol"], "name": row["name"],
            "year_return": yret, "prior_close": pclose, "year_end_close": y_close,
            "entry_dist": pclose / psma - 1.0, "started_below_sma": started_below,
            "reclaim_date": reclaim, "orb_high": or_high, "orb_low": or_low,
            "breakout_date": breakout, "breakdown_date": breakdown,
            "breakout_above_sma": above, "return_to_mar31": ret_q1,
            "return_after_mar31": (y_close / float(orb["close"].iloc[-1]) - 1.0) if len(orb) >= 20 else np.nan,
            "year_high_date": str(high_date.date()), "behaviour": behaviour,
            "median_dollar_vol": dv, "bars_in_year": int(len(year_df)),
        })
    return out


def score_all(uni: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    rows = []
    n = len(uni)
    for i, (_, row) in enumerate(uni.iterrows(), 1):
        rows.extend(score_symbol(row, cfg))
        if i % 500 == 0 or i == n:
            _progress("scored %d/%d  rows %d" % (i, n, len(rows)))
    scored = pd.DataFrame(rows)
    scored.to_csv(OUT / "eligible_years.csv", index=False)
    return scored


def select_winners(scored: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    parts = []
    for (year, country), g in scored.groupby(["year", "country"]):
        top = g.sort_values(["year_return", "yahoo"], ascending=[False, True]).head(cfg["per_country"]).copy()
        top["rank"] = np.arange(1, len(top) + 1)
        parts.append(top)
    winners = pd.concat(parts, ignore_index=True)
    winners.to_csv(OUT / "yearly_winners.csv", index=False)
    return winners


def _behaviour_summary(winners: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for (year, country), g in winners.groupby(["year", "country"]):
        n = len(g)
        row = {"year": year, "country": country, "n": n,
               "median_return": float(g["year_return"].median()),
               "pct_started_below": float(g["started_below_sma"].mean()),
               "pct_broke_out": float(g["breakout_date"].astype(str).str.len().gt(0).mean()),
               "pct_breakout_above_sma": float((g["breakout_above_sma"] == True).mean())}  # noqa: E712
        for b in BEHAVIOUR_ORDER:
            row["pct_" + b] = float((g["behaviour"] == b).mean())
        rows.append(row)
    out = pd.DataFrame(rows).sort_values(["year", "country"])
    out.to_csv(OUT / "behaviour_by_year.csv", index=False)
    return out


def _chart_one(rec: pd.Series, cfg: dict) -> None:
    df = _load_prices(rec["yahoo"], cfg["history_start"])
    if df.empty:
        return
    df = df.set_index("date")
    sma = df["close"].rolling(cfg["sma_days"], min_periods=cfg["sma_days"]).mean()
    start = pd.Timestamp("%d-01-01" % int(rec["year"]))
    end = pd.Timestamp("%d-12-31" % int(rec["year"]))
    view = df[(df.index >= start) & (df.index <= end)]
    if view.empty:
        return
    sma_v = sma.reindex(view.index)
    fig, ax = plt.subplots(figsize=(10.6, 5.6))
    ax.plot(view.index, view["close"], color="#1a1a1a", lw=1.15, label="Close", zorder=3)
    ax.plot(sma_v.index, sma_v, color="#e67e22", lw=1.5, label="SMA150", zorder=4)
    ax.axvspan(start, min(pd.Timestamp("%d-03-31" % int(rec["year"])), view.index[-1]),
               color="#f6e7c1", alpha=0.55, zorder=0)
    if np.isfinite(rec["orb_high"]) and np.isfinite(rec["orb_low"]):
        a = pd.Timestamp("%d-04-01" % int(rec["year"]))
        b = view.index[-1]
        if a <= b:
            ax.fill_between([a, b], rec["orb_low"], rec["orb_high"], color="#2980b9", alpha=0.13, zorder=1)
            ax.hlines([rec["orb_high"], rec["orb_low"]], a, b, color="#2980b9", lw=1.0, ls="--", zorder=2)
    if rec["breakout_date"]:
        bd = pd.Timestamp(rec["breakout_date"])
        if bd in view.index:
            ax.axvline(bd, color="#0e8a6a", lw=0.9, ls=":", zorder=2)
            ax.scatter([bd], [view.loc[bd, "close"]], color="#0e8a6a", s=22, zorder=5, label="ORB break")
    if rec["reclaim_date"]:
        rd = pd.Timestamp(rec["reclaim_date"])
        if rd in view.index:
            ax.scatter([rd], [view.loc[rd, "close"]], color="#8e44ad", s=22, zorder=5, label="SMA reclaim")
    tag = rec["behaviour"].replace("_", " ")
    ax.set_title("%s  %s  %s #%d   %+.0f%%   %s" % (
        rec["symbol"], int(rec["year"]), rec["country"], int(rec["rank"]), 100 * rec["year_return"], tag),
        loc="left", fontsize=11)
    ax.set_ylabel("Adjusted price")
    ax.legend(loc="upper left", frameon=False, fontsize=8)
    ax.grid(True, axis="y", alpha=0.25)
    ax.xaxis.set_major_locator(mdates.MonthLocator(interval=1))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%b"))
    entered = "entered year %.0f%% %s SMA150" % (
        100 * rec["entry_dist"], "below" if rec["started_below_sma"] else "above")
    ax.annotate(entered + "    gold = Jan–Mar range forming    dashed = completed yearly ORB",
                xy=(0.99, 0.02), xycoords="axes fraction", ha="right", va="bottom", fontsize=7.5, color="#444")
    fig.tight_layout()
    dest = CHARTS / str(int(rec["year"]))
    dest.mkdir(parents=True, exist_ok=True)
    safe = rec["yahoo"].replace(".", "_").replace("-", "_")
    fig.savefig(dest / ("%02d_%s_%s.png" % (int(rec["rank"]), rec["country"], safe)), dpi=90)
    plt.close(fig)


def make_charts(winners: pd.DataFrame, cfg: dict) -> None:
    CHARTS.mkdir(parents=True, exist_ok=True)
    n = len(winners)
    for i, (_, rec) in enumerate(winners.iterrows(), 1):
        _chart_one(rec, cfg)
        if i % 100 == 0 or i == n:
            _progress("charts %d/%d" % (i, n))
    _write_gallery(winners)


def _write_gallery(winners: pd.DataFrame) -> None:
    years = sorted(winners["year"].unique())
    links = []
    for year in years:
        sub = winners[winners["year"] == year].sort_values(["country", "rank"])
        parts = ["<!doctype html><meta charset='utf-8'><title>%d winners</title>" % year,
                 "<style>body{font-family:sans-serif;margin:24px} img{width:460px;margin:6px;border:1px solid #ddd}</style>",
                 "<h1>%d — top 50 US and top 50 Canada</h1>" % year, "<p><a href='index.html'>all years</a></p>"]
        for country in ("US", "CA"):
            parts.append("<h2>%s</h2>" % country)
            g = sub[sub["country"] == country]
            for _, r in g.iterrows():
                safe = r["yahoo"].replace(".", "_").replace("-", "_")
                fn = "%02d_%s_%s.png" % (int(r["rank"]), r["country"], safe)
                parts.append("<img src='%d/%s' title='%s %.0f%%'>" % (year, fn, r["symbol"], 100 * r["year_return"]))
        page = CHARTS / ("%d.html" % year)
        page.write_text("\n".join(parts), encoding="utf-8")
        links.append("<li><a href='%d.html'>%d</a> — %d charts</li>" % (year, year, len(sub)))
    (CHARTS / "index.html").write_text(
        "<!doctype html><meta charset='utf-8'><title>Yearly winners</title>"
        "<body style='font-family:sans-serif;margin:24px'><h1>Top 50 US and top 50 Canada, by year</h1><ul>%s</ul>"
        % "\n".join(links), encoding="utf-8")


def _summary_chart(summary: pd.DataFrame) -> None:
    fig, axes = plt.subplots(1, 2, figsize=(13, 5.4), sharey=True)
    for ax, country in zip(axes, ("US", "CA")):
        g = summary[summary["country"] == country].sort_values("year")
        bottom = np.zeros(len(g))
        x = np.arange(len(g))
        for b in BEHAVIOUR_ORDER:
            vals = g["pct_" + b].to_numpy() * 100
            ax.bar(x, vals, bottom=bottom, color=BEHAVIOUR_COLOR[b], label=b.replace("_", " "), width=0.8)
            bottom = bottom + vals
        ax.set_xticks(x)
        ax.set_xticklabels(g["year"].astype(int), rotation=0)
        ax.set_title(country)
        ax.set_ylabel("% of the top 50" if country == "US" else "")
        ax.set_ylim(0, 100)
    axes[1].legend(loc="upper left", bbox_to_anchor=(1.01, 1), frameon=False, fontsize=8)
    fig.suptitle("How the year's top returners behaved — SMA150 and the yearly opening range")
    fig.tight_layout()
    fig.savefig(CHARTS / "behaviour_mix.png", dpi=120)
    plt.close(fig)


def write_report(winners: pd.DataFrame, summary: pd.DataFrame, uni: pd.DataFrame, cfg: dict) -> dict:
    _summary_chart(summary)
    us_n = int((uni.country == "US").sum())
    ca_n = int((uni.country == "CA").sum())
    both = winners.groupby("behaviour").size()
    n = len(winners)
    below = float(winners["started_below_sma"].mean())
    broke = float(winners["breakout_date"].astype(str).str.len().gt(0).mean())
    bottom_break = float((winners["behaviour"] == "BOTTOM_BREAKOUT").mean())
    trend_break = float((winners["behaviour"] == "TREND_BREAKOUT").mean())
    q1 = float((winners["behaviour"] == "Q1_RALLY").mean())
    headline = (
        "Across %d winner-years (50 US and 50 Canada, %d-%d), %.0f%% entered the year below SMA150 and %.0f%% "
        "later closed above that year's January–March high. %.0f%% did both (bottom then breakout). "
        "%.0f%% were already above the average and then broke the range. %.0f%% made their high inside "
        "January–March, so the yearly range was the result of the rally rather than a level they broke."
        % (n, min(cfg["years"]), max(cfg["years"]), 100 * below, 100 * broke,
           100 * bottom_break, 100 * trend_break, 100 * q1)
    )
    lines = [
        "# Top 50 US and top 50 Canada, by year", "",
        "Research only. This is a profile of stocks that already won the year, not a screen that predicts next year's winners.",
        "",
        "Universe: %d US common stocks (NYSE, Nasdaq, NYSE American) and %d Canadian listings (TSX and TSX Venture), as listed today. "
        "Delisted companies are absent, so a stock that topped a past year and later disappeared is missing." % (us_n, ca_n),
        "",
        "A stock is eligible for a year only if it has %d sessions before January 1 (no IPO year, and SMA150 exists at the prior close), "
        "the prior close is at least $%.0f, median daily dollar volume over the prior %d sessions is at least $%s, "
        "and no single adjusted day in the year exceeds %.0f%%. Return is the dividend-and-split adjusted close versus the prior year-end close. "
        "2026 runs through the latest bar."
        % (cfg["min_bars_before_year"], cfg["min_prior_close"], cfg["dollar_vol_window"],
           format(cfg["min_median_dollar_vol"], ",.0f"), 100 * cfg["max_one_day_return"]),
        "",
        "Bottoming means the prior year-end close was below SMA150. A breakout is the first close after the January–March range is complete that is above that range's high.",
        "",
        "## What the winners did", "",
        headline, "",
        "| year | country | median return | entered below SMA150 | broke the ORB | bottom then breakout | trend then breakout | high was inside Q1 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for _, r in summary.iterrows():
        lines.append("| %d | %s | %+.0f%% | %.0f%% | %.0f%% | %.0f%% | %.0f%% | %.0f%% |" % (
            r["year"], r["country"], 100 * r["median_return"], 100 * r["pct_started_below"],
            100 * r["pct_broke_out"], 100 * r["pct_BOTTOM_BREAKOUT"], 100 * r["pct_TREND_BREAKOUT"],
            100 * r["pct_Q1_RALLY"]))
    lines += ["", "## Top 5 each year", "",
              "| year | country | rank | symbol | venue | return | behaviour | entry vs SMA150 | breakout |",
              "|---|---|---|---|---|---|---|---|---|"]
    top5 = winners[winners["rank"] <= 5].sort_values(["year", "country", "rank"])
    for _, r in top5.iterrows():
        lines.append("| %d | %s | %d | %s | %s | %+.0f%% | %s | %+.0f%% | %s |" % (
            r["year"], r["country"], r["rank"], r["symbol"], r["venue"], 100 * r["year_return"],
            r["behaviour"], 100 * r["entry_dist"], r["breakout_date"] or "—"))
    lines += ["", "Full list: `yearly_winners.csv`. One chart per stock per year: `charts/index.html`.",
              "Counts by behaviour (all winner-years): " + ", ".join("%s %d" % (k, int(both.get(k, 0))) for k in BEHAVIOUR_ORDER) + ".",
              ""]
    text = "\n".join(lines)
    (OUT / "report.md").write_text(text, encoding="utf-8")
    (OUT / "SUMMARY.md").write_text("# Yearly top 50 US / 50 Canada\n\n%s\n\nCharts: `charts/index.html`.\n" % headline, encoding="utf-8")
    findings = {
        "headline": headline,
        "n": n, "us_universe": us_n, "ca_universe": ca_n,
        "pct_below": below, "pct_breakout": broke,
        "pct_bottom_break": bottom_break, "pct_trend_break": trend_break, "pct_q1": q1,
    }
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "findings": findings}, indent=2), encoding="utf-8")
    return findings


def _send(findings: dict) -> None:
    body = [
        "Top 50 US and top 50 Canada by year, profiled with SMA150 and the yearly opening range.",
        "",
        findings["headline"],
        "",
        "Universe today: %d US, %d Canada. Winner-years: %d. Delisted names are not in the list."
        % (findings["us_universe"], findings["ca_universe"], findings["n"]),
        "Hub: %s" % OUT,
        "Report: report.md | yearly_winners.csv | charts/index.html",
        "Research only. Past winners are not a forecast.",
    ]
    text = "\n".join(body)
    (OUT / "EMAIL.txt").write_text(text, encoding="utf-8")
    att = str(CHARTS / "behaviour_mix.png")
    try:
        send_email(subject="Top 50 US and 50 Canada by year — ORB and SMA150 profile",
                   body=text, attachments=[att] if Path(att).exists() else [])
        _progress("email sent")
    except Exception as exc:  # noqa: BLE001
        _progress("email FAILED: %s" % exc)


def run() -> dict:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    cfg = load_config()
    _progress("[1/6] universe")
    uni = build_universe()
    _progress("[2/6] download")
    download_all(uni, cfg)
    _progress("[3/6] score")
    scored = score_all(uni, cfg)
    _progress("eligible symbol-years %d" % len(scored))
    _progress("[4/6] select")
    winners = select_winners(scored, cfg)
    summary = _behaviour_summary(winners)
    _progress("[5/6] charts (%d)" % len(winners))
    make_charts(winners, cfg)
    _progress("[6/6] report")
    findings = write_report(winners, summary, uni, cfg)
    try:
        log_run(run_class="research", variant_slug="top100_yearly_us_ca",
                instrument="US50+CA50", hub_path=str(OUT),
                notes=findings["headline"][:300],
                meta={"n": findings["n"], "years": cfg["years"]})
    except Exception as exc:  # noqa: BLE001
        _progress("ledger skipped: %s" % exc)
    _send(findings)
    return findings


def main() -> None:
    try:
        print(json.dumps(run(), indent=2))
    except Exception:
        tb = traceback.format_exc()
        _progress("CRASH:\n" + tb)
        try:
            send_email(subject="Top 50 US/CA yearly screen CRASHED", body=tb[-3000:])
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
