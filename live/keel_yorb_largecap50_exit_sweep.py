"""Yearly-ORB push long-only exit sweep on the top-50 S&P 500 large-cap names.

Mirror of ``keel_yorb_midcap50_exit_sweep`` for large caps so we can compare
whether the KEEL/CORZ exit grid is better suited to large-cap, mid-cap, or
hype/intra (KEEL-class) names.

Entry fixed: first post-Mar yearly-ORB **push_up** (causal prior-bar → next open).
Exits swept: lose-OR / ST+SMA150 / ATR extension / RSI OB / % gain targets.
Protective floor on take-profit exits: ST flip short OR close ≤ entry − 2·ATR.

Benchmarks re-run in-hub: KEEL + CORZ. Research only — not a plugin promote.
"""

from __future__ import annotations

import argparse
import datetime as dt
import time
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import requests

from .keel_exit_criteria_study import (
    EXIT_SPECS,
    add_atr,
    backtest_exit,
    chart_exit_family,
    chart_ticker_exits,
    reason_breakdown,
    score_row,
)
from .keel_hype_cycle_long_study import CAPITAL, enrich, summarize_bt
from .notify_email import send_email
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "keel_yorb_largecap50_exit_sweep"
CHARTS = OUT / "charts"
MIDCAP_HUB = REPO / "live" / "state" / "keel_yorb_midcap50_exit_sweep"
HYPE_HUB = REPO / "live" / "state" / "keel_exit_criteria_study"

BENCHMARKS = ["KEEL", "CORZ"]
DEFAULT_ENTRIES = ("yorb_push",)
WIKI_SP500 = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
UA = {"User-Agent": "Mozilla/5.0 (compatible; potions-research/1.0)"}


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def load_sp500_symbols() -> pd.DataFrame:
    r = requests.get(WIKI_SP500, headers=UA, timeout=60)
    r.raise_for_status()
    tables = pd.read_html(r.text)
    raw = tables[0].copy()
    # Wikipedia columns have shifted over time; tolerate Symbol/Ticker etc.
    sym_col = next(c for c in raw.columns if str(c).lower() in ("symbol", "ticker"))
    name_col = next(
        (c for c in raw.columns if str(c).lower() in ("security", "company", "name")),
        None,
    )
    sector_col = next((c for c in raw.columns if "sector" in str(c).lower()), None)
    out = pd.DataFrame(
        {
            "symbol": (
                raw[sym_col]
                .astype(str)
                .str.strip()
                .str.replace(".", "-", regex=False)
                .str.upper()
            ),
            "name": raw[name_col].astype(str) if name_col else "",
            "sector": raw[sector_col].astype(str) if sector_col else "",
        }
    )
    return out.drop_duplicates("symbol")


def _chart_payload(ticker: str, *, start: str, end: Optional[str] = None) -> dict:
    s = int(dt.datetime.fromisoformat(start).replace(tzinfo=dt.timezone.utc).timestamp())
    e = int(
        (
            dt.datetime.fromisoformat(end).replace(tzinfo=dt.timezone.utc)
            if end
            else dt.datetime.now(dt.timezone.utc)
        ).timestamp()
    ) + 86400
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/%s"
        "?period1=%d&period2=%d&interval=1d&events=history&includeAdjustedClose=true"
        % (ticker, s, e)
    )
    r = requests.get(url, headers=UA, timeout=45)
    r.raise_for_status()
    result = (r.json().get("chart") or {}).get("result") or []
    if not result:
        raise RuntimeError("no chart data for %s" % ticker)
    return result[0]


def load_yahoo_daily(ticker: str, start: str = "2000-01-01", *, cache_dir: Optional[Path] = None) -> pd.DataFrame:
    cache_root = cache_dir or (OUT / "cache")
    cache = cache_root / ("%s_daily.csv" % ticker.replace(".", "_"))
    cache.parent.mkdir(parents=True, exist_ok=True)
    if cache.exists():
        age_h = (dt.datetime.now().timestamp() - cache.stat().st_mtime) / 3600.0
        if age_h < 18:
            return pd.read_csv(cache, parse_dates=["date"])
    data = _chart_payload(ticker, start=start)
    ts = data.get("timestamp") or []
    if not ts:
        raise RuntimeError("empty timestamps for %s" % ticker)
    q = (data.get("indicators") or {}).get("quote", [{}])[0]
    adj = ((data.get("indicators") or {}).get("adjclose") or [{}])[0].get("adjclose") or q.get("close")
    df = pd.DataFrame(
        {
            "date": pd.to_datetime(ts, unit="s", utc=True).tz_convert(None).normalize(),
            "open": q.get("open"),
            "high": q.get("high"),
            "low": q.get("low"),
            "close": q.get("close"),
            "adj_close": adj,
            "volume": q.get("volume"),
        }
    ).dropna(subset=["close"])
    factor = pd.to_numeric(df["adj_close"], errors="coerce") / pd.to_numeric(df["close"], errors="coerce")
    factor = factor.replace([np.inf, -np.inf], np.nan).fillna(1.0)
    for c in ("open", "high", "low", "close"):
        df[c] = pd.to_numeric(df[c], errors="coerce") * factor
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
    df["ticker"] = ticker
    meta = data.get("meta") or {}
    df.attrs["first_trade_ts"] = meta.get("firstTradeDate")
    df.attrs["long_name"] = meta.get("longName") or meta.get("shortName") or ticker
    df = df.dropna(subset=["open", "high", "low", "close"]).sort_values("date").reset_index(drop=True)
    df.to_csv(cache, index=False)
    return df


def dollar_volume_stats(ticker: str) -> Dict:
    """Recent liquidity + history length from a short chart pull."""
    try:
        data = _chart_payload(ticker, start="2024-01-01")
    except Exception as exc:
        return {"symbol": ticker, "ok": False, "error": str(exc)}
    ts = data.get("timestamp") or []
    q = (data.get("indicators") or {}).get("quote", [{}])[0]
    if not ts:
        return {"symbol": ticker, "ok": False, "error": "empty"}
    close = pd.to_numeric(pd.Series(q.get("close")), errors="coerce")
    vol = pd.to_numeric(pd.Series(q.get("volume")), errors="coerce").fillna(0.0)
    dvol = (close * vol).dropna()
    meta = data.get("meta") or {}
    first_ts = meta.get("firstTradeDate")
    first_dt = (
        dt.datetime.utcfromtimestamp(int(first_ts)).date().isoformat() if first_ts else None
    )
    years = None
    if first_ts:
        years = (dt.datetime.now(dt.timezone.utc).timestamp() - float(first_ts)) / (365.25 * 86400)
    px = float(meta.get("regularMarketPrice") or close.dropna().iloc[-1])
    return {
        "symbol": ticker,
        "ok": True,
        "avg_dollar_vol": float(dvol.tail(60).mean()) if len(dvol) else np.nan,
        "last_px": px,
        "first_trade": first_dt,
        "hist_years": years,
        "long_name": meta.get("longName") or meta.get("shortName") or ticker,
    }


def select_top50(sp500: pd.DataFrame, *, n: int = 50, min_hist_years: float = 8.0) -> pd.DataFrame:
    rows = []
    for i, sym in enumerate(sp500["symbol"].tolist()):
        st = dollar_volume_stats(sym)
        rows.append(st)
        if (i + 1) % 25 == 0:
            _progress("universe scan %d/%d" % (i + 1, len(sp500)))
        time.sleep(0.08)  # be polite to chart API
    uni = pd.DataFrame(rows)
    uni = uni.merge(sp500, on="symbol", how="left")
    uni.to_csv(OUT / "universe_scan_sp500.csv", index=False)
    ok = uni[uni["ok"] == True].copy()  # noqa: E712
    longish = ok[ok["hist_years"].fillna(0) >= min_hist_years].copy()
    if len(longish) < n:
        _progress("only %d names with >=%.0fy history; relaxing floor" % (len(longish), min_hist_years))
        longish = ok.copy()
    top = longish.sort_values("avg_dollar_vol", ascending=False).head(n).reset_index(drop=True)
    top["rank"] = np.arange(1, len(top) + 1)
    top.to_csv(OUT / "universe_top50.csv", index=False)
    return top


def chart_beat_benchmarks(board: pd.DataFrame, path: Path) -> Path:
    """Best yorb exit per ticker vs KEEL/CORZ best scores."""
    yorb = board[board["entry_mode"] == "yorb_push"].copy()
    if yorb.empty:
        return path
    best = (
        yorb.sort_values("score", ascending=False)
        .groupby("label", as_index=False)
        .first()
        .sort_values("score", ascending=False)
    )
    keel_sc = float(best.loc[best["label"] == "KEEL", "score"].iloc[0]) if (best["label"] == "KEEL").any() else np.nan
    corz_sc = float(best.loc[best["label"] == "CORZ", "score"].iloc[0]) if (best["label"] == "CORZ").any() else np.nan
    large = best[~best["label"].isin(BENCHMARKS)].head(25)
    fig, ax = plt.subplots(figsize=(11, 8))
    colors = [
        "#2a6f97" if s > max(keel_sc, corz_sc) else ("#6a994e" if s > corz_sc else "#888")
        for s in large["score"]
    ]
    ax.barh(large["label"][::-1], large["score"][::-1], color=colors[::-1])
    if np.isfinite(keel_sc):
        ax.axvline(keel_sc, color="#c45c26", ls="--", lw=1.2, label="KEEL best score %.2f" % keel_sc)
    if np.isfinite(corz_sc):
        ax.axvline(corz_sc, color="#9b2226", ls=":", lw=1.2, label="CORZ best score %.2f" % corz_sc)
    ax.set_xlabel("Best-exit score (Net / |MDD|·$10k)")
    ax.set_title("Large-cap YORB best exits vs KEEL / CORZ")
    ax.legend(loc="lower right", fontsize=8)
    ax.grid(True, axis="x", alpha=0.25)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


def _cohort_exit_row(path: Path, cohort: str) -> Optional[Dict]:
    """Pull top yorb_push aggregate exit from a prior hub."""
    p = path / "exit_rank_aggregate.csv"
    if not p.exists():
        return None
    df = pd.read_csv(p)
    sub = df[df["entry_mode"] == "yorb_push"].sort_values("mean_score", ascending=False)
    if sub.empty:
        return None
    r = sub.iloc[0]
    return {
        "cohort": cohort,
        "best_exit": r["exit_id"],
        "family": r.get("family"),
        "mean_score": float(r["mean_score"]),
        "mean_final": float(r["mean_final"]),
        "mean_mdd": float(r["mean_mdd"]),
        "mean_cagr": float(r["mean_cagr"]),
        "green": int(r["tickers_positive"]),
        "n": int(r["n_tickers"]) if "n_tickers" in r and pd.notna(r["n_tickers"]) else int(r["tickers_positive"]),
        "hub": str(path),
    }


def write_cross_cap_comparison(
    *,
    large_agg: pd.DataFrame,
    large_picks: pd.DataFrame,
    keel_sc: float,
    corz_sc: float,
    beat_both: int,
    n_large: int,
) -> Path:
    """Large vs mid vs hype/intra exit suitability board."""
    rows = []
    yorb = large_agg[large_agg["entry_mode"] == "yorb_push"].sort_values("mean_score", ascending=False)
    if not yorb.empty:
        r = yorb.iloc[0]
        rows.append(
            {
                "cohort": "largecap50",
                "best_exit": r["exit_id"],
                "family": r["family"],
                "mean_score": float(r["mean_score"]),
                "mean_final": float(r["mean_final"]),
                "mean_mdd": float(r["mean_mdd"]),
                "mean_cagr": float(r["mean_cagr"]),
                "green": int(r["tickers_positive"]),
                "n": int(r["n_tickers"]),
                "beat_keel_and_corz": beat_both,
                "hub": str(OUT),
            }
        )
    mid = _cohort_exit_row(MIDCAP_HUB, "midcap50")
    if mid:
        mid_beat = MIDCAP_HUB / "beat_keel_and_corz.csv"
        mid["beat_keel_and_corz"] = int(len(pd.read_csv(mid_beat))) if mid_beat.exists() else None
        rows.append(mid)
    hype = _cohort_exit_row(HYPE_HUB, "hype_intra_keel_class")
    if hype:
        hype["beat_keel_and_corz"] = None
        rows.append(hype)

    cmp_df = pd.DataFrame(rows)
    cmp_df.to_csv(OUT / "cross_cap_comparison.csv", index=False)

    lines = [
        "# Cross-cap YORB exit suitability — large vs mid vs hype/intra",
        "",
        "Same entry (yearly-ORB push_up) and same exit grid. Score = Net / |MDD| on $10k.",
        "",
        "## Cohort leaders (best aggregate exit)",
        "",
        cmp_df.to_string(index=False) if not cmp_df.empty else "_none_",
        "",
        "## Read",
        "",
        "- **Large-cap50**: top %d S&P 500 by $ volume; beat KEEL+CORZ count **%d / %d**"
        % (n_large, beat_both, n_large),
        "- KEEL best-exit score (this hub): **%.2f** | CORZ: **%.2f**" % (keel_sc, corz_sc),
        "",
        "Higher mean_score + higher green fraction → exit grid fits that cohort better.",
        "Hype/intra (KEEL-class) is the short-history bankruptcy/miner sleeve from",
        "`keel_exit_criteria_study`; mid from `keel_yorb_midcap50_exit_sweep`.",
        "",
    ]
    if not large_picks.empty:
        lines.extend(
            [
                "## Large-cap top 10 best exits",
                "",
                large_picks[
                    [
                        c
                        for c in (
                            "label",
                            "exit_id",
                            "family",
                            "final",
                            "cagr",
                            "mdd",
                            "trades",
                            "score",
                            "hist_years",
                        )
                        if c in large_picks.columns
                    ]
                ]
                .head(10)
                .to_string(index=False),
                "",
            ]
        )
    body = "\n".join(lines) + "\n"
    path = OUT / "CROSS_CAP_COMPARISON.md"
    path.write_text(body)
    return path


def run(
    *,
    do_email: bool = True,
    n_top: int = 50,
    min_hist_years: float = 8.0,
    entries: Sequence[str] = DEFAULT_ENTRIES,
    tickers: Optional[Sequence[str]] = None,
) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    _progress("start largecap50 yorb exit sweep")

    if tickers:
        study = [t.upper() for t in tickers]
        uni_meta = pd.DataFrame({"symbol": study, "rank": range(1, len(study) + 1)})
        uni_meta.to_csv(OUT / "universe_top50.csv", index=False)
    else:
        sp500 = load_sp500_symbols()
        sp500.to_csv(OUT / "sp500_constituents.csv", index=False)
        _progress("loaded %d S&P 500 symbols; scanning dollar volume" % len(sp500))
        top = select_top50(sp500, n=n_top, min_hist_years=min_hist_years)
        study = top["symbol"].tolist()
        uni_meta = top

    for b in BENCHMARKS:
        if b not in study:
            study.append(b)

    board_rows: List[Dict] = []
    charts: List[Path] = []
    stores: Dict[str, pd.DataFrame] = {}
    hist_rows = []

    for t in study:
        _progress("load %s" % t)
        try:
            raw = load_yahoo_daily(t, start="2000-01-01")
        except Exception as exc:
            _progress("SKIP %s load failed: %s" % (t, exc))
            continue
        en = add_atr(enrich(raw))
        stores[t] = en
        en.to_csv(OUT / ("%s_enriched.csv" % t), index=False)
        hist_rows.append(
            {
                "symbol": t,
                "start": str(pd.Timestamp(en["date"].iloc[0]).date()),
                "end": str(pd.Timestamp(en["date"].iloc[-1]).date()),
                "n_bars": int(len(en)),
                "years": float((en["date"].iloc[-1] - en["date"].iloc[0]).days) / 365.25,
                "is_benchmark": t in BENCHMARKS,
            }
        )
        time.sleep(0.05)

    pd.DataFrame(hist_rows).to_csv(OUT / "history_coverage.csv", index=False)

    for t, en in stores.items():
        for entry_mode in entries:
            for spec in EXIT_SPECS:
                eid = spec["exit_id"]
                if eid == "base_lose_or" and entry_mode != "yorb_push":
                    continue
                _progress("BT %s %s / %s" % (t, entry_mode, eid))
                eq, tr = backtest_exit(en, entry_mode=entry_mode, exit_id=eid)
                tr.to_csv(OUT / ("trades_%s_%s_%s.csv" % (t, entry_mode, eid)), index=False)
                if t in BENCHMARKS:
                    eq.to_csv(OUT / ("equity_%s_%s_%s.csv" % (t, entry_mode, eid)), index=False)
                summ = summarize_bt(eq, tr, t, "%s|%s" % (entry_mode, eid))
                summ["entry_mode"] = entry_mode
                summ["exit_id"] = eid
                summ["family"] = spec["family"]
                summ["desc"] = spec["desc"]
                summ["score"] = score_row(summ)
                summ["reason_mix"] = reason_breakdown(tr)
                summ["avg_hold_days"] = float(tr["hold_days"].mean()) if not tr.empty else None
                summ["is_benchmark"] = t in BENCHMARKS
                if not eq.empty:
                    summ["hist_start"] = str(pd.Timestamp(eq["date"].iloc[0]).date())
                    summ["hist_end"] = str(pd.Timestamp(eq["date"].iloc[-1]).date())
                board_rows.append(summ)

    board = pd.DataFrame(board_rows)
    board.to_csv(OUT / "board.csv", index=False)

    agg_rows = []
    large_board = board[~board["label"].isin(BENCHMARKS)]
    for entry_mode in entries:
        sub = large_board[large_board["entry_mode"] == entry_mode]
        for eid, g in sub.groupby("exit_id"):
            agg_rows.append(
                {
                    "entry_mode": entry_mode,
                    "exit_id": eid,
                    "family": g["family"].iloc[0],
                    "mean_score": float(g["score"].mean()),
                    "median_final": float(g["final"].median()),
                    "mean_final": float(g["final"].mean()),
                    "mean_mdd": float(g["mdd"].mean()),
                    "mean_cagr": float(g["cagr"].mean()),
                    "total_trades": int(g["trades"].sum()),
                    "tickers_positive": int((g["net"] > 0).sum()),
                    "n_tickers": int(g["label"].nunique()),
                }
            )
    agg = pd.DataFrame(agg_rows).sort_values(["entry_mode", "mean_score"], ascending=[True, False])
    agg.to_csv(OUT / "exit_rank_aggregate.csv", index=False)

    picks = []
    for t in stores:
        for entry_mode in entries:
            sub = board[(board["label"] == t) & (board["entry_mode"] == entry_mode)]
            if sub.empty:
                continue
            best = sub.sort_values("score", ascending=False).iloc[0]
            picks.append(best.to_dict())
            eid = best["exit_id"]
            eq, _tr = backtest_exit(stores[t], entry_mode=entry_mode, exit_id=eid)
            eq.to_csv(OUT / ("equity_%s_%s_%s.csv" % (t, entry_mode, eid)), index=False)
    picks_df = pd.DataFrame(picks)
    picks_df.to_csv(OUT / "best_exit_per_ticker.csv", index=False)

    def _best_score(label: str) -> float:
        sub = picks_df[(picks_df["label"] == label) & (picks_df["entry_mode"] == "yorb_push")]
        return float(sub["score"].iloc[0]) if not sub.empty else float("-inf")

    keel_sc = _best_score("KEEL")
    corz_sc = _best_score("CORZ")
    large_picks = picks_df[(~picks_df["label"].isin(BENCHMARKS)) & (picks_df["entry_mode"] == "yorb_push")].copy()
    large_picks = large_picks.sort_values("score", ascending=False)
    hist = pd.DataFrame(hist_rows)
    large_hist = hist[~hist["symbol"].isin(BENCHMARKS)] if not hist.empty else hist
    if not large_picks.empty and not hist.empty:
        large_picks = large_picks.merge(
            hist.rename(columns={"symbol": "label"})[["label", "start", "years"]],
            on="label",
            how="left",
        )
        large_picks["hist_start"] = large_picks["start"]
        large_picks["hist_years"] = large_picks["years"]
    beat_both = large_picks[(large_picks["score"] > keel_sc) & (large_picks["score"] > corz_sc)].copy()
    beat_corz = large_picks[large_picks["score"] > corz_sc]
    beat_keel = large_picks[large_picks["score"] > keel_sc]
    large_picks.to_csv(OUT / "largecap_best_ranked.csv", index=False)
    beat_both.to_csv(OUT / "beat_keel_and_corz.csv", index=False)

    charts.append(chart_exit_family(large_board, "yorb_push", CHARTS / "exit_rank_yorb_push_largecap.png"))
    charts.append(chart_beat_benchmarks(board, CHARTS / "largecap_vs_keel_corz.png"))
    for t in list(beat_both["label"].head(8)) + BENCHMARKS:
        if t in stores:
            charts.append(chart_ticker_exits(board, t, "yorb_push", CHARTS / ("exits_%s_yorb.png" % t)))

    yorb_agg = agg[agg["entry_mode"] == "yorb_push"].sort_values("mean_score", ascending=False)
    top_y = yorb_agg.iloc[0].to_dict() if not yorb_agg.empty else {}

    fam_lines = []
    for fam in ("baseline", "atr_extension", "rsi_overbought", "pct_gain"):
        fsub = yorb_agg[yorb_agg["family"] == fam]
        if fsub.empty:
            continue
        r = fsub.iloc[0]
        fam_lines.append(
            "- **%s** best=`%s` mean_score=%.2f mean_final=$%.0f mean_mdd=%.1f%% trades=%d green=%d/%d"
            % (
                fam,
                r["exit_id"],
                r["mean_score"],
                r["mean_final"],
                100 * r["mean_mdd"],
                r["total_trades"],
                r["tickers_positive"],
                r["n_tickers"],
            )
        )

    show_cols = [
        c
        for c in (
            "label",
            "exit_id",
            "family",
            "final",
            "net",
            "cagr",
            "mdd",
            "trades",
            "win_rate",
            "score",
            "hist_years",
            "reason_mix",
        )
        if c in large_picks.columns
    ]

    bench_lines = []
    for b in BENCHMARKS:
        sub = picks_df[(picks_df["label"] == b) & (picks_df["entry_mode"] == "yorb_push")]
        if sub.empty:
            bench_lines.append("- **%s**: no result" % b)
            continue
        r = sub.iloc[0]
        bench_lines.append(
            "- **%s** best=`%s` final=$%.0f net=$%.0f cagr=%.1f%% mdd=%.1f%% trades=%d score=%.2f"
            % (
                b,
                r["exit_id"],
                r["final"],
                r["net"],
                100 * r["cagr"],
                100 * r["mdd"],
                r["trades"],
                r["score"],
            )
        )

    cross_path = write_cross_cap_comparison(
        large_agg=agg,
        large_picks=large_picks,
        keel_sc=keel_sc,
        corz_sc=corz_sc,
        beat_both=len(beat_both),
        n_large=len(large_picks),
    )
    cross_body = cross_path.read_text(encoding="utf-8") if cross_path.exists() else ""

    body_lines = [
        "# Large-cap YORB exit sweep — top %d S&P 500 + KEEL/CORZ benchmarks" % n_top,
        "",
        "Hub: `%s`" % OUT,
        "",
        "Long-only yearly-ORB **push_up** entries (Apr–Dec first reclaim). Exit grid identical to",
        "`keel_exit_criteria_study` / mid-cap sweep. Universe: S&P 500 ranked by 60d avg dollar volume,",
        "preferring ≥%.0f years of Yahoo history." % min_hist_years,
        "",
        "## Coverage",
        "",
        "- Large-caps loaded: **%d** | median history **%.1f** years | earliest start **%s**"
        % (
            int(len(large_hist)),
            float(large_hist["years"].median()) if len(large_hist) else 0.0,
            str(large_hist["start"].min()) if len(large_hist) else "—",
        ),
        "- Benchmarks: " + ", ".join(BENCHMARKS),
        "",
        "## Benchmarks (best yorb exit)",
        "",
        *bench_lines,
        "",
        "## Large-caps beating both KEEL and CORZ (best-exit score)",
        "",
        "- Count: **%d / %d**" % (len(beat_both), len(large_picks)),
        "- Beat CORZ only: %d | Beat KEEL only: %d" % (len(beat_corz), len(beat_keel)),
        "",
        (beat_both[show_cols].head(20).to_string(index=False) if not beat_both.empty and show_cols else "_none_"),
        "",
        "## Aggregate exit rank (large-caps only, yorb_push)",
        "",
        "- Best exit across large-caps: **`%s`** mean_score=%.2f mean_final=$%.0f green=%d/%d"
        % (
            top_y.get("exit_id"),
            top_y.get("mean_score", 0),
            top_y.get("mean_final", 0),
            int(top_y.get("tickers_positive") or 0),
            int(top_y.get("n_tickers") or 0),
        ),
        "",
        *fam_lines,
        "",
        yorb_agg.to_string(index=False) if not yorb_agg.empty else "_none_",
        "",
        "## Top 15 large-cap best exits (any vs benchmarks)",
        "",
        large_picks[
            [
                c
                for c in [
                    "label",
                    "exit_id",
                    "family",
                    "final",
                    "cagr",
                    "mdd",
                    "trades",
                    "score",
                    "hist_years",
                    "reason_mix",
                ]
                if c in large_picks.columns
            ]
        ]
        .head(15)
        .to_string(index=False)
        if not large_picks.empty
        else "_none_",
        "",
        "## Cross-cap suitability",
        "",
        "See `%s` for large vs mid vs hype/intra aggregate leaders." % cross_path,
        "",
        cross_body,
        "",
        "## Stance",
        "",
        "Research only. Comparing whether the KEEL-class exit grid clears benchmarks more often",
        "on liquid large caps than on mid-caps or hype/intra names. Per-name exit is fit on full",
        "sample (not walk-forward) — treat as hypothesis generation.",
        "",
    ]
    body = "\n".join(body_lines) + "\n"
    (OUT / "SUMMARY.md").write_text(body)
    (OUT / "EMAIL.txt").write_text(body)

    log_run(
        run_class="ha",
        variant_slug="keel_yorb_largecap50_exit_sweep",
        instrument="LCAP50",
        hub_path=str(OUT),
        notes="YORB long-only exit sweep top-50 S&P500 largecaps vs KEEL/CORZ + mid/hype compare",
        meta={
            "n_largecaps": int(len(large_hist)),
            "beat_both": int(len(beat_both)),
            "top_exit": top_y.get("exit_id"),
            "keel_score": keel_sc,
            "corz_score": corz_sc,
            "mean_score": top_y.get("mean_score"),
        },
        net_usd=float(top_y.get("mean_final") or 0) - float(CAPITAL),
        trades=int(top_y.get("total_trades") or 0),
    )

    if do_email:
        atts = [
            OUT / "EMAIL.txt",
            OUT / "board.csv",
            OUT / "exit_rank_aggregate.csv",
            OUT / "best_exit_per_ticker.csv",
            OUT / "largecap_best_ranked.csv",
            OUT / "beat_keel_and_corz.csv",
            OUT / "cross_cap_comparison.csv",
            OUT / "CROSS_CAP_COMPARISON.md",
            OUT / "universe_top50.csv",
            OUT / "history_coverage.csv",
        ] + charts
        send_email(
            subject="potions: large-cap YORB exit sweep (top %d vs KEEL/CORZ + mid/hype)" % n_top,
            body=body,
            attachments=[p for p in atts if p.exists()],
        )
        _progress("email sent")
    _progress("done")
    return OUT / "SUMMARY.md"


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--n-top", type=int, default=50)
    ap.add_argument("--min-hist-years", type=float, default=8.0)
    ap.add_argument("--include-stack", action="store_true", help="Also sweep SMA150 stack entries")
    ap.add_argument("--tickers", nargs="*", help="Optional explicit ticker list (skips universe scan)")
    a = ap.parse_args(list(argv) if argv is not None else None)
    entries = ("yorb_push", "stack") if a.include_stack else DEFAULT_ENTRIES
    try:
        run(
            do_email=a.email or not a.no_email,
            n_top=a.n_top,
            min_hist_years=a.min_hist_years,
            entries=entries,
            tickers=a.tickers,
        )
    except Exception:
        traceback.print_exc()
        if a.email or not a.no_email:
            send_email(subject="potions: large-cap YORB exit sweep FAILED", body=traceback.format_exc()[-5000:])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
