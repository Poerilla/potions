"""KEEL $10k strategy charts + cross-industry hype-cycle basket screen.

Builds on ``keel_hype_cycle_long_study``:
  1) KEEL indicator + $10k equity charts; pick top mode by Net/|MDD|
  2) Email KEEL data + PNGs
  3) Named peers + ≥10 cross-industry behaviour matches (transport / biotech / SaaS / …)
  4) Email basket board + charts

Paper / research only.
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .keel_hype_cycle_long_study import (
    CAPITAL,
    FOCUS,
    OUT,
    behaviour_features,
    buy_hold_stats,
    current_snapshot,
    enrich,
    load_yahoo_daily,
    long_only_backtest,
    peer_similarity,
    summarize_bt,
)
from .notify_email import send_email
from .run_ledger import log_run

# Named crypto / AI-infra peers (always include when data loads)
NAMED_PEERS = ["HIVE", "MARA", "IREN", "HUT", "RIOT", "CLSK", "CIFR", "BTBT", "WULF", "APLD", "CORZ"]

# Cross-industry boom–bust / high-vol growth names (not miner-themed)
CROSS_INDUSTRY = [
    # transport / EV / aviation
    "JOBY",
    "RIVN",
    "LCID",
    "UP",
    "BLDE",
    # biotech / gene
    "NVAX",
    "MRNA",
    "CRSP",
    "BEAM",
    "EDIT",
    "SAVA",
    # SaaS / software growth
    "PATH",
    "AI",
    "U",
    "ASAN",
    "DOCU",
    "ZM",
    "SNOW",
    "NET",
    # fintech / speculative credit
    "UPST",
    "AFRM",
    "SOFI",
    "HOOD",
    # other hype-cycle cyclicals
    "PLUG",
    "SPCE",
    "RKLB",
    "ASTS",
    "OPEN",
    "CVNA",
    "DKNG",
    "ROKU",
    "TWLO",
]

MODES = ("stack", "accum", "yorb_push")
CHARTS = OUT / "charts"


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def buy_hold_equity(df: pd.DataFrame) -> pd.DataFrame:
    c0 = float(df["close"].iloc[0])
    shares = CAPITAL / c0
    return pd.DataFrame(
        {
            "date": df["date"].values,
            "equity": (shares * df["close"]).astype(float).values,
            "in_pos": True,
        }
    )


def score_mode(row: Dict) -> float:
    """Top-indicator score: Net / |MDD capital|  (higher better). Sparse → penalize."""
    mdd = float(row.get("mdd") or 0.0)
    net = float(row.get("net") or 0.0)
    trades = int(row.get("trades") or 0)
    if trades < 1:
        return -1e9
    denom = max(abs(mdd) * CAPITAL, 500.0)
    score = net / denom
    # soft prefer ≥3 trades so one lottery ticket does not dominate forever
    if trades < 3:
        score *= 0.55
    # prefer less catastrophic MDD
    if mdd < -0.70:
        score *= 0.75
    return float(score)


def pick_top_mode(board_rows: List[Dict], label: str = FOCUS) -> Tuple[str, Dict]:
    cands = [r for r in board_rows if r.get("label") == label and r.get("mode") in MODES]
    if not cands:
        return "yorb_push", {}
    ranked = sorted(cands, key=score_mode, reverse=True)
    best = ranked[0]
    return str(best["mode"]), best


def _style_dates(ax) -> None:
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    ax.xaxis.set_major_locator(mdates.YearLocator())
    plt.setp(ax.get_xticklabels(), rotation=30, ha="right")


def chart_keel_price(df: pd.DataFrame, trades: pd.DataFrame, mode: str, path: Path) -> Path:
    d = df.dropna(subset=["sma150"]).copy()
    fig, axes = plt.subplots(3, 1, figsize=(12, 9), sharex=True, gridspec_kw={"height_ratios": [3, 1.2, 1]})
    ax = axes[0]
    ax.plot(d["date"], d["close"], color="#1a1a1a", lw=1.0, label="Close")
    ax.plot(d["date"], d["sma150"], color="#c45c26", lw=1.1, label="SMA150")
    ax.plot(d["date"], d["supertrend"], color="#2a6f97", lw=0.9, alpha=0.85, label="ATR ST")
    if "or_high" in d.columns:
        ax.plot(d["date"], d["or_high"], color="#6a994e", lw=0.7, ls="--", alpha=0.7, label="YORB high")
        ax.plot(d["date"], d["or_low"], color="#bc4749", lw=0.7, ls="--", alpha=0.7, label="YORB low")
    if trades is not None and not trades.empty:
        for _, t in trades.iterrows():
            ax.axvline(pd.Timestamp(t["entry_date"]), color="#2a9d8f", alpha=0.35, lw=0.8)
            ax.axvline(pd.Timestamp(t["exit_date"]), color="#e76f51", alpha=0.35, lw=0.8)
        ax.scatter(
            pd.to_datetime(trades["entry_date"]),
            trades["entry_px"],
            marker="^",
            s=36,
            color="#2a9d8f",
            zorder=5,
            label="Entry",
        )
        ax.scatter(
            pd.to_datetime(trades["exit_date"]),
            trades["exit_px"],
            marker="v",
            s=36,
            color="#e76f51",
            zorder=5,
            label="Exit",
        )
    ax.set_yscale("log")
    ax.set_ylabel("Price (log)")
    ax.set_title("KEEL — price / SMA150 / SuperTrend / yearly OR  |  trades: %s" % mode)
    ax.legend(loc="upper left", fontsize=8, ncol=3)
    ax.grid(True, alpha=0.25)

    axr = axes[1]
    axr.plot(d["date"], d["rsi14"], color="#333", lw=0.9)
    axr.axhline(40, color="#2a9d8f", ls="--", lw=0.7)
    axr.axhline(35, color="#e76f51", ls="--", lw=0.7)
    axr.set_ylim(0, 100)
    axr.set_ylabel("RSI14")
    axr.grid(True, alpha=0.25)

    axd = axes[2]
    axd.fill_between(d["date"], d["dd_from_peak"] * 100.0, 0, color="#bc4749", alpha=0.45)
    axd.set_ylabel("DD from peak %")
    axd.grid(True, alpha=0.25)
    _style_dates(axd)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


def chart_equity_10k(
    eqs: Dict[str, pd.DataFrame],
    top_mode: str,
    path: Path,
    *,
    title: str = "KEEL $10k allocation — strategy equity",
) -> Path:
    fig, axes = plt.subplots(2, 1, figsize=(12, 7.5), sharex=True, gridspec_kw={"height_ratios": [2.4, 1]})
    ax = axes[0]
    colors = {
        "buy_hold": "#888888",
        "stack": "#2a6f97",
        "accum": "#6a994e",
        "yorb_push": "#c45c26",
    }
    for name, eq in eqs.items():
        if eq is None or eq.empty:
            continue
        lw = 2.0 if name == top_mode else 1.0
        alpha = 1.0 if name in (top_mode, "buy_hold") else 0.75
        ax.plot(eq["date"], eq["equity"], label=name, color=colors.get(name, "#333"), lw=lw, alpha=alpha)
    ax.axhline(CAPITAL, color="#bbb", ls=":", lw=0.8)
    ax.set_ylabel("Equity ($)")
    ax.set_title(title + "  |  top mode = %s" % top_mode)
    ax.legend(loc="upper left", fontsize=8)
    ax.grid(True, alpha=0.25)

    axd = axes[1]
    top_eq = eqs.get(top_mode)
    if top_eq is not None and not top_eq.empty:
        peak = top_eq["equity"].cummax()
        dd = top_eq["equity"] / peak - 1.0
        axd.fill_between(top_eq["date"], dd * 100.0, 0, color="#c45c26", alpha=0.5, label=top_mode)
    bh = eqs.get("buy_hold")
    if bh is not None and not bh.empty:
        peak = bh["equity"].cummax()
        dd = bh["equity"] / peak - 1.0
        axd.plot(bh["date"], dd * 100.0, color="#888", lw=0.9, label="buy_hold")
    axd.set_ylabel("Drawdown %")
    axd.legend(loc="lower left", fontsize=8)
    axd.grid(True, alpha=0.25)
    _style_dates(axd)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


def chart_board_bars(board: pd.DataFrame, path: Path, *, title: str) -> Path:
    # one bar per label using top mode's final equity
    rows = []
    for label, g in board.groupby("label"):
        modes = g[g["mode"].isin(MODES)]
        if modes.empty:
            continue
        scored = modes.copy()
        scored["score"] = scored.apply(lambda r: score_mode(r.to_dict()), axis=1)
        best = scored.sort_values("score", ascending=False).iloc[0]
        rows.append(best)
    if not rows:
        return path
    d = pd.DataFrame(rows).sort_values("final", ascending=True)
    fig, ax = plt.subplots(figsize=(10, max(4.5, 0.28 * len(d))))
    colors = ["#2a9d8f" if x >= CAPITAL else "#e76f51" for x in d["final"]]
    ax.barh(d["label"] + " / " + d["mode"], d["final"], color=colors)
    ax.axvline(CAPITAL, color="#333", ls="--", lw=0.9)
    ax.set_xlabel("Final equity on $10k")
    ax.set_title(title)
    ax.grid(True, axis="x", alpha=0.25)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


def load_enrich(ticker: str) -> Optional[pd.DataFrame]:
    try:
        raw = load_yahoo_daily(ticker)
        if len(raw) < 250:
            _progress("skip %s short history (%d)" % (ticker, len(raw)))
            return None
        return enrich(raw)
    except Exception as exc:
        _progress("FAIL %s: %s" % (ticker, exc))
        return None


def run_ticker_modes(en: pd.DataFrame, label: str) -> Tuple[List[Dict], Dict[str, pd.DataFrame], Dict[str, pd.DataFrame]]:
    rows: List[Dict] = []
    eqs: Dict[str, pd.DataFrame] = {}
    trs: Dict[str, pd.DataFrame] = {}
    bh = buy_hold_stats(en)
    bh["label"] = label
    rows.append(bh)
    eqs["buy_hold"] = buy_hold_equity(en)
    for mode in MODES:
        eq, tr = long_only_backtest(en, mode=mode)
        eqs[mode] = eq
        trs[mode] = tr
        rows.append(summarize_bt(eq, tr, label, mode))
    return rows, eqs, trs


def fmt_board_md(board: pd.DataFrame) -> str:
    lines = [
        "| Label | Mode | Final | Net | CAGR | MDD | Trades | WR | Score |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in board.iterrows():
        sc = score_mode(r.to_dict())
        lines.append(
            "| %s | %s | $%.0f | $%.0f | %.1f%% | %.1f%% | %d | %.0f%% | %.2f |"
            % (
                r["label"],
                r["mode"],
                r["final"],
                r["net"],
                100 * r["cagr"],
                100 * r["mdd"],
                int(r["trades"]),
                100 * r["win_rate"],
                sc if sc > -1e8 else float("nan"),
            )
        )
    return "\n".join(lines)


def email_keel_phase(snap: Dict, board: pd.DataFrame, top_mode: str, top_row: Dict, chart_paths: List[Path]) -> None:
    keel_board = board[board["label"] == FOCUS].copy()
    keel_board["score"] = keel_board.apply(lambda r: score_mode(r.to_dict()), axis=1)
    body = "\n".join(
        [
            "# KEEL $10k strategy charts + top-mode pick",
            "",
            "Hub: `%s`" % OUT,
            "Charts: `%s`" % CHARTS,
            "",
            "## Snapshot",
            "```json",
            json.dumps(snap, indent=2),
            "```",
            "",
            "## $10k allocation — top indicator",
            "",
            "Score = Net / (|MDD| × $10k), soft-penalize <3 trades and MDD < −70%.",
            "",
            "- **Selected mode: `%s`**" % top_mode,
            "- Final: **$%.0f** (net $%.0f) | CAGR **%.1f%%** | MDD **%.1f%%** | trades **%d** | WR **%.0f%%**"
            % (
                top_row.get("final", 0),
                top_row.get("net", 0),
                100 * float(top_row.get("cagr") or 0),
                100 * float(top_row.get("mdd") or 0),
                int(top_row.get("trades") or 0),
                100 * float(top_row.get("win_rate") or 0),
            ),
            "",
            "Buy&hold on same window still has huge left-tail MDD (~−96%); strategy stays a satellite sleeve.",
            "",
            "## Board (KEEL)",
            "",
            fmt_board_md(keel_board),
            "",
            "## Attachments",
            "",
            "- Price / SMA150 / ST / YORB + RSI + DD chart with trade markers",
            "- $10k equity curves (all modes vs buy&hold) + underwater for top mode",
            "- keel_enriched_daily.csv, trades CSVs, board.csv",
            "",
            "## Stance",
            "",
            "Research only — not a StrategyPlugin promote. Prefer confirmation (SMA150 reclaim + ST long) before sizing KEEL.",
            "",
        ]
    )
    (OUT / "EMAIL_KEEL_CHARTS.txt").write_text(body)
    atts = [
        OUT / "EMAIL_KEEL_CHARTS.txt",
        OUT / "board_keel.csv",
        OUT / "keel_snapshot.json",
        OUT / "keel_enriched_daily.csv",
        OUT / ("keel_trades_%s.csv" % top_mode),
        OUT / ("keel_equity_%s.csv" % top_mode),
    ] + chart_paths
    send_email(
        subject="potions: KEEL $10k charts + top-mode (%s) sleeve" % top_mode,
        body=body,
        attachments=atts,
    )
    _progress("keel charts email sent")


def email_basket_phase(
    peers: pd.DataFrame,
    board: pd.DataFrame,
    basket: List[str],
    cross_picked: List[str],
    chart_paths: List[Path],
) -> None:
    # top mode per label
    picks = []
    for label, g in board.groupby("label"):
        mode, row = pick_top_mode(g.to_dict("records"), label=label)
        if row:
            picks.append({**row, "score": score_mode(row)})
    picks_df = pd.DataFrame(picks).sort_values("score", ascending=False) if picks else pd.DataFrame()
    picks_df.to_csv(OUT / "top_mode_by_ticker.csv", index=False)

    body = "\n".join(
        [
            "# KEEL-class basket — named peers + cross-industry behaviour matches",
            "",
            "Hub: `%s`" % OUT,
            "",
            "## Basket",
            "",
            "- Focus + named: %s" % ", ".join(basket),
            "- Cross-industry adds (≥10 preferred): %s" % ", ".join(cross_picked),
            "",
            "Peers ranked by weekly corr + vol/DD fingerprint vs KEEL (lower similarity_score = closer).",
            "",
            peers.head(25).to_string(index=False) if not peers.empty else "_none_",
            "",
            "## Top mode per ticker ($10k, score = Net/|MDD|$)",
            "",
            picks_df.to_string(index=False) if not picks_df.empty else "_none_",
            "",
            "## Full board",
            "",
            fmt_board_md(board.sort_values(["label", "mode"])),
            "",
            "## Stance",
            "",
            "- Behavioural basket for paper tracking — industries differ on purpose.",
            "- Sparse ORB lottery trades can inflate CAGR; read WR + MDD together.",
            "- Research / reject for plugin promote until denser causal book exists.",
            "",
        ]
    )
    (OUT / "EMAIL_BASKET.txt").write_text(body)
    (OUT / "SUMMARY_BASKET.md").write_text(body)
    atts = [
        OUT / "EMAIL_BASKET.txt",
        OUT / "board_full.csv",
        OUT / "peer_basket_full.csv",
        OUT / "top_mode_by_ticker.csv",
        OUT / "basket_expanded.json",
    ] + chart_paths
    send_email(
        subject="potions: KEEL-class basket $10k screen (named + cross-industry)",
        body=body,
        attachments=atts,
    )
    _progress("basket email sent")


def phase_keel(*, do_email: bool) -> Tuple[pd.DataFrame, str, Dict]:
    CHARTS.mkdir(parents=True, exist_ok=True)
    _progress("=== PHASE KEEL charts / $10k ===")
    keel = load_enrich(FOCUS)
    if keel is None:
        raise RuntimeError("KEEL data missing")
    keel.to_csv(OUT / "keel_enriched_daily.csv", index=False)
    snap = current_snapshot(keel)
    (OUT / "keel_snapshot.json").write_text(json.dumps(snap, indent=2))

    rows, eqs, trs = run_ticker_modes(keel, FOCUS)
    for mode in MODES:
        eqs[mode].to_csv(OUT / ("keel_equity_%s.csv" % mode), index=False)
        trs[mode].to_csv(OUT / ("keel_trades_%s.csv" % mode), index=False)
    board = pd.DataFrame(rows)
    board.to_csv(OUT / "board_keel.csv", index=False)
    top_mode, top_row = pick_top_mode(rows, FOCUS)
    (OUT / "keel_top_mode.json").write_text(json.dumps({"top_mode": top_mode, "row": top_row}, indent=2, default=str))

    p1 = chart_keel_price(keel, trs[top_mode], top_mode, CHARTS / ("keel_price_%s.png" % top_mode))
    p2 = chart_equity_10k(eqs, top_mode, CHARTS / "keel_equity_10k.png")
    # also dump stack markers chart for accumulation thesis
    p3 = chart_keel_price(keel, trs["stack"], "stack", CHARTS / "keel_price_stack.png")
    charts = [p1, p2, p3]
    _progress("KEEL top_mode=%s final=%.0f" % (top_mode, top_row.get("final", 0)))
    if do_email:
        email_keel_phase(snap, board, top_mode, top_row, charts)
    return board, top_mode, snap


def phase_basket(*, do_email: bool) -> pd.DataFrame:
    CHARTS.mkdir(parents=True, exist_ok=True)
    _progress("=== PHASE basket + cross-industry ===")
    keel = load_enrich(FOCUS)
    if keel is None:
        raise RuntimeError("KEEL data missing")
    focus_feat = behaviour_features(keel)
    focus_w = keel.set_index("date")["close"].resample("W-FRI").last().pct_change()

    universe = []
    for t in [FOCUS] + NAMED_PEERS + CROSS_INDUSTRY:
        if t not in universe:
            universe.append(t)

    stores: Dict[str, pd.DataFrame] = {FOCUS: keel}
    peer_rows = []
    for t in universe:
        if t == FOCUS:
            continue
        _progress("load %s" % t)
        en = load_enrich(t)
        if en is None:
            continue
        stores[t] = en
        feat = behaviour_features(en)
        w = en.set_index("date")["close"].resample("W-FRI").last().pct_change()
        score = peer_similarity(focus_feat, feat, focus_w, w)
        aligned = pd.concat([focus_w.rename("f"), w.rename("p")], axis=1).dropna()
        corr = float(aligned["f"].corr(aligned["p"])) if len(aligned) > 40 else float("nan")
        peer_rows.append(
            {
                "ticker": t,
                "group": "named" if t in NAMED_PEERS else "cross_industry",
                "similarity_score": score,
                "weekly_corr_vs_keel": corr,
                **feat,
                "last": float(en["close"].iloc[-1]),
                "dd_from_peak": float(en["dd_from_peak"].iloc[-1]),
                "rsi14": float(en["rsi14"].iloc[-1]) if pd.notna(en["rsi14"].iloc[-1]) else None,
                "st_dir": int(en["st_dir"].iloc[-1]) if pd.notna(en["st_dir"].iloc[-1]) else None,
                "yorb_regime": str(en["yorb_regime"].iloc[-1]),
                "dist_sma150_pct": float(en["dist_sma150_pct"].iloc[-1])
                if pd.notna(en["dist_sma150_pct"].iloc[-1])
                else None,
            }
        )

    peers = pd.DataFrame(peer_rows).sort_values("similarity_score")
    peers.to_csv(OUT / "peer_basket_full.csv", index=False)

    named_ok = [t for t in NAMED_PEERS if t in stores]
    cross = peers[peers["group"] == "cross_industry"].sort_values("similarity_score")
    # take at least 10 cross-industry (more if available)
    cross_picked = cross.head(max(12, min(15, len(cross))))["ticker"].tolist()
    basket = [FOCUS] + named_ok + [t for t in cross_picked if t not in named_ok]
    (OUT / "basket_expanded.json").write_text(
        json.dumps({"focus": FOCUS, "named": named_ok, "cross_industry": cross_picked, "basket": basket}, indent=2)
    )

    board_rows: List[Dict] = []
    chart_paths: List[Path] = []
    # always chart KEEL + a few top cross / named
    chart_targets = []
    for t in [FOCUS] + named_ok[:4] + cross_picked[:6]:
        if t in stores and t not in chart_targets:
            chart_targets.append(t)

    for t in basket:
        en = stores[t]
        _progress("BT %s" % t)
        rows, eqs, trs = run_ticker_modes(en, t)
        board_rows.extend(rows)
        top_mode, top_row = pick_top_mode(rows, t)
        # persist per ticker
        for mode in MODES:
            trs[mode].to_csv(OUT / ("trades_%s_%s.csv" % (t, mode)), index=False)
            eqs[mode].to_csv(OUT / ("equity_%s_%s.csv" % (t, mode)), index=False)
        if t in chart_targets:
            p = chart_equity_10k(
                eqs,
                top_mode,
                CHARTS / ("equity_10k_%s.png" % t),
                title="%s $10k allocation — strategy equity" % t,
            )
            chart_paths.append(p)
            if t == FOCUS:
                chart_paths.append(
                    chart_keel_price(en, trs[top_mode], top_mode, CHARTS / ("price_%s_%s.png" % (t, top_mode)))
                )

    board = pd.DataFrame(board_rows)
    board.to_csv(OUT / "board_full.csv", index=False)
    board.to_csv(OUT / "board.csv", index=False)

    # summary bar chart of top mode finals
    bar = chart_board_bars(board, CHARTS / "basket_top_mode_finals.png", title="Top-mode $10k final equity by ticker")
    chart_paths.insert(0, bar)

    log_run(
        run_class="ha",
        variant_slug="keel_hype_charts_basket",
        instrument="KEEL+",
        hub_path=str(OUT),
        notes="KEEL charts + named/cross-industry $10k basket",
        meta={"basket": basket, "cross": cross_picked},
    )
    if do_email:
        email_basket_phase(peers, board, [FOCUS] + named_ok, cross_picked, chart_paths[:12])
    return board


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--keel-only", action="store_true", help="Only KEEL charts + email")
    ap.add_argument("--basket-only", action="store_true", help="Skip first KEEL-only email; run full basket")
    a = ap.parse_args(list(argv) if argv is not None else None)
    do_email = a.email or not a.no_email
    OUT.mkdir(parents=True, exist_ok=True)
    if not a.basket_only:
        (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    try:
        if not a.basket_only:
            phase_keel(do_email=do_email)
        if not a.keel_only:
            phase_basket(do_email=do_email)
        # combined summary pointer
        (OUT / "SUMMARY.md").write_text(
            "See EMAIL_KEEL_CHARTS.txt / EMAIL_BASKET.txt and charts/ under %s\n" % OUT,
            encoding="utf-8",
        )
    except Exception:
        traceback.print_exc()
        if do_email:
            send_email(subject="potions: KEEL charts/basket FAILED", body=traceback.format_exc()[-5000:])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
