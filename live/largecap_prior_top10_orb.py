"""Do last year's large-cap winners break out and hold the next yearly range?

For each follow year, take the 10 best total returns from the prior calendar year
inside the large-cap index only:

- United States: S&P 500 members on the last session of the ranking year.
  Point-in-time. S&P 400 and S&P 600 are not included.
- Canada: current S&P/TSX 60. Today's list, so names that left the index are
  missing. The TSX Composite is not used, because it includes mid-caps.

In the follow year a name passes when all three are true:
1. A close after the January–March range is above that range's high.
2. That breakout close is above the 150-day average.
3. No later close in the year falls below the January–March low.

2026 is year-to-date. A pass can still fail before year-end.
"""

from __future__ import annotations

import json
import traceback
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
OUT = REPO / "live" / "state" / "largecap_prior_top10_orb"
CHARTS = OUT / "charts"
PRICE_CACHE = REPO / "live" / "state" / "top100_yearly_us_ca" / "cache"
OWN_CACHE = OUT / "cache"
HIST = REPO / "scratch" / "top3_momentum_backtest" / "engine" / "hist.csv"

# Current S&P/TSX 60 (Wikipedia constituents, December 2026).
TSX60 = [
    ("AEM", "Agnico Eagle"), ("ATD", "Couche-Tard"), ("BMO", "Bank of Montreal"),
    ("BNS", "Bank of Nova Scotia"), ("ABX", "Barrick"), ("BCE", "BCE"),
    ("BAM", "Brookfield Asset Mgmt"), ("BN", "Brookfield Corp"),
    ("BIP.UN", "Brookfield Infrastructure"), ("CAE", "CAE"), ("CCO", "Cameco"),
    ("CM", "CIBC"), ("CNR", "Canadian National"), ("CNQ", "Canadian Natural"),
    ("CP", "CPKC"), ("CTC.A", "Canadian Tire"), ("CCL.B", "CCL Industries"),
    ("CLS", "Celestica"), ("CVE", "Cenovus"), ("GIB.A", "CGI"),
    ("CSU", "Constellation Software"), ("DOL", "Dollarama"), ("EMA", "Emera"),
    ("ENB", "Enbridge"), ("FFH", "Fairfax"), ("FM", "First Quantum"),
    ("FSV", "FirstService"), ("FTS", "Fortis"), ("FNV", "Franco-Nevada"),
    ("WN", "George Weston"), ("GIL", "Gildan"), ("H", "Hydro One"),
    ("IMO", "Imperial Oil"), ("IFC", "Intact"), ("K", "Kinross"),
    ("L", "Loblaw"), ("MG", "Magna"), ("MFC", "Manulife"), ("MRU", "Metro"),
    ("NA", "National Bank"), ("NTR", "Nutrien"), ("OTEX", "Open Text"),
    ("PPL", "Pembina"), ("POW", "Power Corp"), ("QSR", "Restaurant Brands"),
    ("RCI.B", "Rogers"), ("RY", "Royal Bank"), ("SAP", "Saputo"),
    ("SHOP", "Shopify"), ("SLF", "Sun Life"), ("SU", "Suncor"),
    ("TRP", "TC Energy"), ("TECK.B", "Teck"), ("T", "Telus"),
    ("TRI", "Thomson Reuters"), ("TD", "TD Bank"), ("TOU", "Tourmaline"),
    ("WCN", "Waste Connections"), ("WPM", "Wheaton"), ("WSP", "WSP Global"),
]


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def load_config() -> dict:
    return yaml.safe_load((OUT / "config.yaml").read_text())


def _yahoo(symbol: str, country: str) -> str:
    base = symbol.replace(".", "-")
    return base + ".TO" if country == "CA" else base


def _cache_path(yahoo: str) -> Path:
    name = "%s_2015_daily.csv" % yahoo.replace(".", "_").replace("-", "_")
    own = OWN_CACHE / name
    if own.exists() and own.stat().st_size > 200:
        return own
    shared = PRICE_CACHE / name
    if shared.exists() and shared.stat().st_size > 200:
        return shared
    return own


def _fetch(yahoo: str, start: str) -> None:
    path = OWN_CACHE / ("%s_2015_daily.csv" % yahoo.replace(".", "_").replace("-", "_"))
    if _cache_path(yahoo).stat().st_size > 200 if _cache_path(yahoo).exists() else False:
        return
    s = int(pd.Timestamp(start).tz_localize("UTC").timestamp())
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/%s"
        "?period1=%d&period2=%d&interval=1d&events=history&includeAdjustedClose=true"
        % (yahoo, s, int(pd.Timestamp.utcnow().timestamp()) + 86400)
    )
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
        r.raise_for_status()
        result = (r.json().get("chart") or {}).get("result") or []
        if not result or not result[0].get("timestamp"):
            return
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
        for c in ("open", "high", "low", "close"):
            df[c] = pd.to_numeric(df[c], errors="coerce") * factor
        df["ticker"] = yahoo
        df = df.dropna(subset=["high", "low", "close"]).sort_values("date")
        path.parent.mkdir(parents=True, exist_ok=True)
        df.to_csv(path, index=False)
    except Exception as exc:  # noqa: BLE001
        _progress("fetch fail %s %s" % (yahoo, type(exc).__name__))


def load_prices(yahoo: str) -> pd.DataFrame:
    path = _cache_path(yahoo)
    if not path.exists() or path.stat().st_size < 200:
        return pd.DataFrame()
    df = pd.read_csv(path, parse_dates=["date"])
    if df.empty or "close" not in df.columns:
        return pd.DataFrame()
    df = df.dropna(subset=["close", "high", "low"]).sort_values("date").drop_duplicates("date")
    for c in ("close", "high", "low"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.dropna(subset=["close", "high", "low"]).set_index("date")


def sp500_members(hist: pd.DataFrame, year: int) -> list:
    asof = pd.Timestamp("%d-12-31" % year)
    sub = hist[hist["date"] <= asof]
    if sub.empty:
        return []
    raw = str(sub.iloc[-1]["tickers"]).split(",")
    return sorted({t.strip().upper() for t in raw if t.strip()})


def ensure_prices(symbols, country: str, start: str) -> None:
    missing = []
    for sym in symbols:
        y = _yahoo(sym, country)
        path = _cache_path(y)
        if not path.exists() or path.stat().st_size < 200:
            missing.append(y)
    _progress("fetch %s missing %d" % (country, len(missing)))
    for y in missing:
        _fetch(y, start)


def prior_return(df: pd.DataFrame, year: int, sma_days: int, min_bars: int):
    """Calendar-year total return for `year`, using the prior year-end close."""
    start = pd.Timestamp("%d-01-01" % year)
    end = pd.Timestamp("%d-12-31" % year)
    follow_start = pd.Timestamp("%d-01-01" % (year + 1))
    before = df[df.index < follow_start]
    if len(before) < min_bars:
        return None
    prior = df[df.index < start]
    year_df = df[(df.index >= start) & (df.index <= end)]
    if prior.empty or len(year_df) < 100:
        return None
    p0 = float(prior["close"].iloc[-1])
    p1 = float(year_df["close"].iloc[-1])
    if not (np.isfinite(p0) and np.isfinite(p1) and p0 > 0):
        return None
    return p1 / p0 - 1.0


def evaluate(df: pd.DataFrame, year: int, cfg: dict) -> dict:
    start = pd.Timestamp("%d-01-01" % year)
    end = pd.Timestamp("%d-12-31" % year)
    sma = df["close"].rolling(cfg["sma_days"], min_periods=cfg["sma_days"]).mean()
    year_df = df[(df.index >= start) & (df.index <= end)]
    if len(year_df) < 40:
        return {"pass": False, "reason": "thin_year"}
    orb = year_df[year_df.index.month <= 3]
    y0 = float(df[df.index < start]["close"].iloc[-1]) if len(df[df.index < start]) else np.nan
    y1 = float(year_df["close"].iloc[-1])
    base = {
        "follow_return": (y1 / y0 - 1.0) if (np.isfinite(y0) and y0 > 0) else np.nan,
        "orb_high": np.nan, "orb_low": np.nan, "breakout_date": "",
        "breakout_above_sma": False, "broke_below_orb_low": False,
        "broke_back_under_high": False, "pass": False, "run_gain": np.nan,
    }
    if len(orb) < cfg["min_orb_bars"]:
        base["reason"] = "no_orb"
        return base
    or_high = float(orb["high"].max())
    or_low = float(orb["low"].min())
    base["orb_high"] = or_high
    base["orb_low"] = or_low
    after = year_df[year_df.index > orb.index[-1]]
    up = after[after["close"] > or_high]
    if up.empty:
        base["reason"] = "no_breakout"
        return base
    bdt = up.index[0]
    bclose = float(year_df.loc[bdt, "close"])
    bsma = float(sma.loc[bdt]) if bdt in sma.index and np.isfinite(sma.loc[bdt]) else np.nan
    above = bool(np.isfinite(bsma) and bclose > bsma)
    post = year_df[year_df.index >= bdt]
    broke_low = bool((post["close"] < or_low).any())
    broke_high = bool((post["close"] < or_high).iloc[1:].any()) if len(post) > 1 else False
    run_gain = float(post["close"].max()) / bclose - 1.0
    passed = above and not broke_low
    base.update({
        "breakout_date": str(bdt.date()),
        "breakout_above_sma": above,
        "broke_below_orb_low": broke_low,
        "broke_back_under_high": broke_high,
        "run_gain": run_gain,
        "pass": passed,
        "reason": "pass" if passed else ("below_sma" if not above else "lost_orb_low"),
    })
    return base


def _chart(rec: pd.Series, cfg: dict) -> None:
    df = load_prices(rec["yahoo"])
    if df.empty:
        return
    year = int(rec["follow_year"])
    sma = df["close"].rolling(cfg["sma_days"], min_periods=cfg["sma_days"]).mean()
    start = pd.Timestamp("%d-01-01" % year)
    end = pd.Timestamp("%d-12-31" % year)
    view = df[(df.index >= start) & (df.index <= end)]
    sma_v = sma.reindex(view.index)
    fig, ax = plt.subplots(figsize=(10.6, 5.6))
    ax.plot(view.index, view["close"], color="#1a1a1a", lw=1.15, label="Close", zorder=3)
    ax.plot(sma_v.index, sma_v, color="#e67e22", lw=1.5, label="SMA150", zorder=4)
    ax.axvspan(start, min(pd.Timestamp("%d-03-31" % year), view.index[-1]), color="#f6e7c1", alpha=0.55, zorder=0)
    if np.isfinite(rec["orb_high"]):
        a = pd.Timestamp("%d-04-01" % year)
        b = view.index[-1]
        if a <= b:
            ax.fill_between([a, b], rec["orb_low"], rec["orb_high"], color="#2980b9", alpha=0.13, zorder=1)
            ax.hlines([rec["orb_high"], rec["orb_low"]], a, b, color="#2980b9", lw=1.0, ls="--", zorder=2)
    if rec["breakout_date"]:
        bd = pd.Timestamp(rec["breakout_date"])
        if bd in view.index:
            ax.axvline(bd, color="#0e8a6a", lw=0.9, ls=":", zorder=2)
    verdict = "HELD" if rec["pass"] else str(rec["reason"]).replace("_", " ").upper()
    ax.set_title("%s  follow %d  prior #%d  %+.0f%%   %s" % (
        rec["symbol"], year, int(rec["rank"]), 100 * rec["prior_return"], verdict), loc="left", fontsize=11)
    ax.set_ylabel("Adjusted price")
    ax.legend(loc="upper left", frameon=False, fontsize=8)
    ax.grid(True, axis="y", alpha=0.25)
    ax.xaxis.set_major_locator(mdates.MonthLocator(interval=1))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%b"))
    note = "prior-year large-cap winner. Pass = ORB break while above SMA150, and no later close under the ORB low."
    ax.annotate(note, xy=(0.99, 0.02), xycoords="axes fraction", ha="right", va="bottom", fontsize=7.5, color="#444")
    fig.tight_layout()
    dest = CHARTS / str(year)
    dest.mkdir(parents=True, exist_ok=True)
    safe = rec["yahoo"].replace(".", "_").replace("-", "_")
    fig.savefig(dest / ("%02d_%s_%s.png" % (int(rec["rank"]), rec["country"], safe)), dpi=90)
    plt.close(fig)


def _summary_chart(summary: pd.DataFrame) -> None:
    fig, ax = plt.subplots(figsize=(11, 5.2))
    years = sorted(summary["follow_year"].unique())
    x = np.arange(len(years))
    w = 0.38
    for i, (country, color) in enumerate((("US", "#2980b9"), ("CA", "#0e8a6a"))):
        g = summary[summary["country"] == country].set_index("follow_year").reindex(years)
        ax.bar(x + (i - 0.5) * w, g["n_pass"].fillna(0), width=w, color=color, label=country)
    ax.set_xticks(x)
    ax.set_xticklabels(years)
    ax.set_ylim(0, 10)
    ax.set_ylabel("Names out of 10")
    ax.set_title("Prior-year top 10 large caps that broke out above SMA150 and held the range")
    ax.legend(frameon=False)
    ax.grid(True, axis="y", alpha=0.25)
    fig.tight_layout()
    fig.savefig(CHARTS / "pass_counts.png", dpi=120)
    plt.close(fig)


def run() -> dict:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    cfg = load_config()
    hist = pd.read_csv(HIST, parse_dates=["date"]).sort_values("date")
    _progress("[1/4] prices")
    # Union of every year-end S&P 500 list we will rank, plus the TSX 60.
    us_syms = set()
    for year in cfg["follow_years"]:
        us_syms.update(sp500_members(hist, year - 1))
    ensure_prices(sorted(us_syms), "US", cfg["history_start"])
    ensure_prices([s for s, _ in TSX60], "CA", cfg["history_start"])

    _progress("[2/4] rank and score")
    rows = []
    names = {s: n for s, n in TSX60}
    for year in cfg["follow_years"]:
        rank_year = year - 1
        books = {
            "US": [(s, s) for s in sp500_members(hist, rank_year)],
            "CA": [(s, n) for s, n in TSX60],
        }
        for country, members in books.items():
            ranked = []
            for sym, name in members:
                yahoo = _yahoo(sym, country)
                df = load_prices(yahoo)
                if df.empty:
                    continue
                ret = prior_return(df, rank_year, cfg["sma_days"], cfg["min_bars_before_follow"])
                if ret is None:
                    continue
                ranked.append((ret, sym, name or sym, yahoo, df))
            ranked.sort(key=lambda t: (-t[0], t[1]))
            _progress("%d %s rankable %d" % (rank_year, country, len(ranked)))
            for i, (ret, sym, name, yahoo, df) in enumerate(ranked[: cfg["top_n"]], 1):
                ev = evaluate(df, year, cfg)
                rows.append({
                    "follow_year": year, "rank_year": rank_year, "country": country,
                    "rank": i, "symbol": sym, "name": name, "yahoo": yahoo,
                    "prior_return": ret, **ev,
                })
    winners = pd.DataFrame(rows)
    winners.to_csv(OUT / "followthrough.csv", index=False)

    summary_rows = []
    for (year, country), g in winners.groupby(["follow_year", "country"]):
        summary_rows.append({
            "follow_year": int(year), "country": country, "n": len(g),
            "n_breakout": int(g["breakout_date"].astype(str).str.len().gt(0).sum()),
            "n_breakout_above_sma": int(g["breakout_above_sma"].sum()),
            "n_pass": int(g["pass"].sum()),
            "n_lost_low": int(g["broke_below_orb_low"].sum()),
            "n_lost_high": int(g["broke_back_under_high"].sum()),
            "median_follow_return": float(g["follow_return"].median()),
        })
    summary = pd.DataFrame(summary_rows).sort_values(["follow_year", "country"])
    summary.to_csv(OUT / "summary_by_year.csv", index=False)

    _progress("[3/4] charts %d" % len(winners))
    CHARTS.mkdir(parents=True, exist_ok=True)
    for _, rec in winners.iterrows():
        _chart(rec, cfg)
    _summary_chart(summary)
    _gallery(winners)

    _progress("[4/4] report")
    findings = _report(winners, summary)
    try:
        log_run(run_class="research", variant_slug="largecap_prior_top10_orb",
                instrument="SP500+TSX60", hub_path=str(OUT),
                notes=findings["headline"][:300], meta={"n_pass_us": findings["us_pass"], "n_pass_ca": findings["ca_pass"]})
    except Exception as exc:  # noqa: BLE001
        _progress("ledger skipped: %s" % exc)
    _send(findings)
    return findings


def _gallery(winners: pd.DataFrame) -> None:
    links = []
    for year in sorted(winners["follow_year"].unique()):
        sub = winners[winners["follow_year"] == year]
        parts = [
            "<!doctype html><meta charset='utf-8'><title>%d</title>" % year,
            "<style>body{font-family:sans-serif;margin:24px} img{width:460px;margin:6px;border:1px solid #ddd}</style>",
            "<h1>%d follow-through — prior year top 10 large caps</h1><p><a href='index.html'>all years</a></p>" % year,
        ]
        for country in ("US", "CA"):
            parts.append("<h2>%s</h2>" % country)
            for _, r in sub[sub["country"] == country].sort_values("rank").iterrows():
                safe = r["yahoo"].replace(".", "_").replace("-", "_")
                fn = "%02d_%s_%s.png" % (int(r["rank"]), country, safe)
                mark = "HELD" if r["pass"] else r["reason"]
                parts.append("<img src='%d/%s' title='%s %s'>" % (year, fn, r["symbol"], mark))
        (CHARTS / ("%d.html" % year)).write_text("\n".join(parts), encoding="utf-8")
        links.append("<li><a href='%d.html'>%d</a> — %d held</li>" % (year, year, int(sub["pass"].sum())))
    (CHARTS / "index.html").write_text(
        "<!doctype html><meta charset='utf-8'><title>Large-cap follow-through</title>"
        "<body style='font-family:sans-serif;margin:24px'><h1>Prior-year top 10, next-year ORB</h1><ul>%s</ul>"
        % "\n".join(links), encoding="utf-8")


def _report(winners: pd.DataFrame, summary: pd.DataFrame) -> dict:
    def _slot(country):
        g = winners[winners["country"] == country]
        return int(len(g)), int(g["pass"].sum()), int(g["breakout_above_sma"].sum()), int(g["breakout_date"].astype(str).str.len().gt(0).sum())

    us_n, us_pass, us_above, us_br = _slot("US")
    ca_n, ca_pass, ca_above, ca_br = _slot("CA")
    headline = (
        "Across %d US slots (S&P 500 top 10 from the prior year, each follow year 2018–2026), "
        "%d broke the next year's opening range, %d did so while above the 150-day average, and %d kept that breakout "
        "without a later close under the range low. Canada, on today's TSX 60: %d of %d broke out, %d were above the average "
        "at the break, and %d held the range."
        % (us_n, us_br, us_above, us_pass, ca_br, ca_n, ca_above, ca_pass)
    )
    lines = [
        "# Large-cap prior-year top 10 — next year ORB and SMA150", "",
        "Separate from the all-market top-50 screen. Research only. These names already won the prior year. This does not say they will win next year.",
        "",
        "United States: the S&P 500 as of the last session of the ranking year. Point-in-time. Mid-cap (S&P 400) and small-cap (S&P 600) are excluded.",
        "Canada: the current S&P/TSX 60, the large-cap index. Names that have since left the index are missing. The TSX Composite is not used.",
        "",
        "A name passes the follow year when a close after January–March is above that range's high, that close is above the SMA150, and no later close in the year is below the January–March low. 2026 runs through the latest bar, so a hold can still fail.",
        "",
        headline, "",
        "| follow year | country | broke the ORB | break was above SMA150 | held above the ORB low | also fell back under the ORB high | median follow-year return |",
        "|---|---|---|---|---|---|---|",
    ]
    for _, r in summary.iterrows():
        lines.append("| %d | %s | %d/10 | %d/10 | %d/10 | %d/10 | %+.0f%% |" % (
            r["follow_year"], r["country"], r["n_breakout"], r["n_breakout_above_sma"],
            r["n_pass"], r["n_lost_high"], 100 * r["median_follow_return"]))
    lines += ["", "## This year's test — 2025 leaders in 2026", "",
              "| country | rank | symbol | name | 2025 return | 2026 so far | breakout | above SMA150 | lost the ORB low | verdict |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    cur = winners[winners["follow_year"] == max(winners["follow_year"])].sort_values(["country", "rank"])
    for _, r in cur.iterrows():
        lines.append("| %s | %d | %s | %s | %+.0f%% | %+.0f%% | %s | %s | %s | %s |" % (
            r["country"], r["rank"], r["symbol"], r["name"], 100 * r["prior_return"],
            100 * r["follow_return"] if pd.notna(r["follow_return"]) else float("nan"),
            r["breakout_date"] or "—", "yes" if r["breakout_above_sma"] else "no",
            "yes" if r["broke_below_orb_low"] else "no",
            "held" if r["pass"] else r["reason"]))
    lines += ["", "Charts: `charts/index.html`. One chart per name per follow year.", ""]
    text = "\n".join(lines)
    (OUT / "report.md").write_text(text, encoding="utf-8")
    (OUT / "SUMMARY.md").write_text("# Large-cap prior top 10 follow-through\n\n%s\n" % headline, encoding="utf-8")
    findings = {
        "headline": headline, "us_pass": us_pass, "ca_pass": ca_pass,
        "us_n": us_n, "ca_n": ca_n, "us_break": us_br, "ca_break": ca_br,
        "us_above": us_above, "ca_above": ca_above,
    }
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "findings": findings}, indent=2), encoding="utf-8")
    return findings


def _send(findings: dict) -> None:
    text = "\n".join([
        "Large-cap prior-year top 10, next-year yearly ORB and SMA150.",
        "",
        findings["headline"],
        "",
        "A pass is a close above the January–March high, that close above the SMA150, and no later close under the range low.",
        "Hub: %s" % OUT,
        "report.md | followthrough.csv | charts/index.html",
        "Research only.",
    ])
    (OUT / "EMAIL.txt").write_text(text, encoding="utf-8")
    att = str(CHARTS / "pass_counts.png")
    try:
        send_email(subject="Large-cap top 10 — how many held the next yearly ORB",
                   body=text, attachments=[att] if Path(att).exists() else [])
        _progress("email sent")
    except Exception as exc:  # noqa: BLE001
        _progress("email FAILED: %s" % exc)


def main() -> None:
    try:
        print(json.dumps(run(), indent=2))
    except Exception:
        tb = traceback.format_exc()
        _progress("CRASH:\n" + tb)
        try:
            send_email(subject="Large-cap top 10 ORB study CRASHED", body=tb[-3000:])
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
