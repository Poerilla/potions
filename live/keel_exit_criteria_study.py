"""Exit-criteria study for KEEL-class names: BTBT, KEEL, MARA, HIVE, CORZ.

Fixes the *entry* to the prior yearly-ORB push (and SMA150 stack as secondary),
then swaps only the **exit** among:

- structural baselines (lose OR high / ST+SMA150)
- ATR projection over-extension (entry + k·ATR, or SMA150 + k·ATR)
- RSI overbought take-profit (70 / 80) — long-side analogue of an oversold gate
- fixed % gain targets (25 / 50 / 100 / 200)

Protective floor on take-profit exits: SuperTrend flip short OR −2·ATR from entry
(so we do not hold a failed push to zero). Causal next-open fills. $10k sleeve.
"""

from __future__ import annotations

import argparse
import json
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .keel_hype_cycle_long_study import (
    CAPITAL,
    enrich,
    load_yahoo_daily,
    summarize_bt,
)
from .notify_email import send_email
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "keel_exit_criteria_study"
CHARTS = OUT / "charts"

TICKERS = ["BTBT", "KEEL", "MARA", "HIVE", "CORZ"]
ENTRIES = ("yorb_push", "stack")

# exit_id -> params
EXIT_SPECS = [
    {"exit_id": "base_lose_or", "family": "baseline", "desc": "Close back below yearly OR high"},
    {"exit_id": "base_st_sma", "family": "baseline", "desc": "ST flip short OR lose SMA150"},
    {"exit_id": "atr_entry_2", "family": "atr_extension", "desc": "Prior close ≥ entry + 2·ATR", "k": 2.0},
    {"exit_id": "atr_entry_3", "family": "atr_extension", "desc": "Prior close ≥ entry + 3·ATR", "k": 3.0},
    {"exit_id": "atr_entry_5", "family": "atr_extension", "desc": "Prior close ≥ entry + 5·ATR", "k": 5.0},
    {"exit_id": "atr_sma_3", "family": "atr_extension", "desc": "Prior close ≥ SMA150 + 3·ATR", "k": 3.0},
    {"exit_id": "atr_sma_5", "family": "atr_extension", "desc": "Prior close ≥ SMA150 + 5·ATR", "k": 5.0},
    {"exit_id": "rsi_ob_70", "family": "rsi_overbought", "desc": "RSI14 ≥ 70 take-profit", "level": 70.0},
    {"exit_id": "rsi_ob_80", "family": "rsi_overbought", "desc": "RSI14 ≥ 80 take-profit", "level": 80.0},
    {"exit_id": "pct_25", "family": "pct_gain", "desc": "+25% from entry", "pct": 0.25},
    {"exit_id": "pct_50", "family": "pct_gain", "desc": "+50% from entry", "pct": 0.50},
    {"exit_id": "pct_100", "family": "pct_gain", "desc": "+100% from entry", "pct": 1.00},
    {"exit_id": "pct_200", "family": "pct_gain", "desc": "+200% from entry", "pct": 2.00},
]


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def add_atr(df: pd.DataFrame, length: int = 14) -> pd.DataFrame:
    out = df.copy()
    high = out["high"].astype(float)
    low = out["low"].astype(float)
    close = out["close"].astype(float)
    prev = close.shift(1)
    tr = pd.concat([(high - low), (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)
    out["atr14"] = tr.ewm(alpha=1.0 / length, adjust=False, min_periods=length).mean()
    return out


def score_row(row: Dict) -> float:
    mdd = float(row.get("mdd") or 0.0)
    net = float(row.get("net") or 0.0)
    trades = int(row.get("trades") or 0)
    if trades < 1:
        return -1e9
    denom = max(abs(mdd) * CAPITAL, 500.0)
    sc = net / denom
    if trades < 3:
        sc *= 0.55
    if mdd < -0.70:
        sc *= 0.75
    return float(sc)


def entry_signal(feat: pd.DataFrame, d: pd.DataFrame, i: int, entry_mode: str, rsi_recent_os: pd.Series) -> bool:
    fr = feat.iloc[i]
    if entry_mode == "yorb_push":
        prev_reg = str(fr["yorb_regime_p"]) if pd.notna(fr["yorb_regime_p"]) else ""
        prev2_reg = str(feat.iloc[i - 2]["yorb_regime"]) if i >= 2 else ""
        month = int(d.iloc[i - 1]["month"]) if i >= 1 else 0
        return prev_reg == "push_up" and prev2_reg != "push_up" and month >= 4
    if entry_mode == "stack":
        prev_above = bool(fr["above_sma150_p"]) if pd.notna(fr["above_sma150_p"]) else False
        prev2_above = bool(feat.iloc[i - 2]["above_sma150"]) if i >= 2 and pd.notna(feat.iloc[i - 2]["above_sma150"]) else False
        return (
            pd.notna(fr["sma150_p"])
            and pd.notna(fr["rsi14_p"])
            and pd.notna(fr["st_dir_p"])
            and float(rsi_recent_os.iloc[i]) <= 40
            and float(fr["st_dir_p"]) > 0
            and str(fr["yorb_regime_p"]) != "push_down"
            and prev_above
            and (not prev2_above)
        )
    return False


def check_exit(
    *,
    exit_id: str,
    fr: pd.Series,
    feat: pd.DataFrame,
    i: int,
    entry_px: float,
    entry_atr: float,
    px_close: float,
) -> Tuple[bool, str]:
    """Prior-bar causal exit → fill next open (caller uses today's open)."""
    # protective floor for non-baseline exits
    protect = exit_id not in ("base_lose_or", "base_st_sma")
    if protect:
        if pd.notna(fr["st_dir_p"]) and float(fr["st_dir_p"]) < 0:
            return True, "protect_st_flip"
        if entry_atr > 0 and float(feat.iloc[i - 1]["close"]) <= entry_px - 2.0 * entry_atr:
            return True, "protect_atr_stop"

    if exit_id == "base_lose_or":
        or_high = float(fr["or_high_p"]) if pd.notna(fr["or_high_p"]) else 0.0
        if fr["yorb_regime_p"] in ("push_down", "range") and feat.iloc[i - 1]["close"] < or_high:
            return True, "lose_or_high"
        return False, ""

    if exit_id == "base_st_sma":
        if pd.notna(fr["st_dir_p"]) and float(fr["st_dir_p"]) < 0:
            return True, "st_flip_short"
        if fr["above_sma150_p"] is False:
            return True, "lose_sma150"
        return False, ""

    prev_close = float(feat.iloc[i - 1]["close"])
    if exit_id.startswith("atr_entry_"):
        k = float(exit_id.split("_")[-1])
        if entry_atr > 0 and prev_close >= entry_px + k * entry_atr:
            return True, "atr_entry_ext"
        return False, ""

    if exit_id.startswith("atr_sma_"):
        k = float(exit_id.split("_")[-1])
        sma = float(fr["sma150_p"]) if pd.notna(fr["sma150_p"]) else np.nan
        atr = float(fr["atr14_p"]) if pd.notna(fr["atr14_p"]) else entry_atr
        if np.isfinite(sma) and atr > 0 and prev_close >= sma + k * atr:
            return True, "atr_sma_ext"
        return False, ""

    if exit_id.startswith("rsi_ob_"):
        level = float(exit_id.split("_")[-1])
        if pd.notna(fr["rsi14_p"]) and float(fr["rsi14_p"]) >= level:
            return True, "rsi_overbought"
        return False, ""

    if exit_id.startswith("pct_"):
        pct = float(exit_id.split("_")[-1]) / 100.0
        if prev_close >= entry_px * (1.0 + pct):
            return True, "pct_target"
        return False, ""

    return False, ""


def backtest_exit(
    df: pd.DataFrame,
    *,
    entry_mode: str,
    exit_id: str,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    d = add_atr(df).copy().reset_index(drop=True)
    feat = d.copy()
    for col in (
        "sma150",
        "rsi14",
        "st_dir",
        "supertrend",
        "yorb_regime",
        "or_high",
        "or_low",
        "above_sma150",
        "atr14",
    ):
        if col in feat.columns:
            feat[col + "_p"] = feat[col].shift(1)

    cash = CAPITAL
    shares = 0.0
    entry_px = None
    entry_i = None
    entry_atr = None
    equity_rows = []
    trades = []
    rsi_recent_os = feat["rsi14_p"].rolling(10, min_periods=1).min()

    for i in range(1, len(d)):
        row = d.iloc[i]
        fr = feat.iloc[i]
        px_open = float(row["open"])
        px_close = float(row["close"])
        equity_rows.append({"date": row["date"], "equity": cash + shares * px_close, "in_pos": shares > 0})

        if shares > 0 and entry_px is not None:
            exit_sig, reason = check_exit(
                exit_id=exit_id,
                fr=fr,
                feat=feat,
                i=i,
                entry_px=entry_px,
                entry_atr=float(entry_atr or 0.0),
                px_close=px_close,
            )
            if exit_sig:
                trades.append(
                    {
                        "entry_date": str(pd.Timestamp(d.iloc[entry_i]["date"]).date()),
                        "exit_date": str(pd.Timestamp(row["date"]).date()),
                        "entry_px": entry_px,
                        "exit_px": px_open,
                        "ret": px_open / entry_px - 1.0,
                        "reason": reason,
                        "entry_mode": entry_mode,
                        "exit_id": exit_id,
                        "hold_days": int((pd.Timestamp(row["date"]) - pd.Timestamp(d.iloc[entry_i]["date"])).days),
                    }
                )
                cash = shares * px_open
                shares = 0.0
                entry_px = entry_i = entry_atr = None
                continue

        if shares > 0:
            continue

        if entry_signal(feat, d, i, entry_mode, rsi_recent_os):
            shares = cash / px_open
            entry_px = px_open
            entry_i = i
            entry_atr = float(fr["atr14_p"]) if pd.notna(fr["atr14_p"]) else float(row["atr14"] or 0.0)
            cash = 0.0

    # force flat last bar
    if shares > 0 and entry_px is not None:
        last = d.iloc[-1]
        trades.append(
            {
                "entry_date": str(pd.Timestamp(d.iloc[entry_i]["date"]).date()),
                "exit_date": str(pd.Timestamp(last["date"]).date()),
                "entry_px": entry_px,
                "exit_px": float(last["close"]),
                "ret": float(last["close"]) / entry_px - 1.0,
                "reason": "eod_flat",
                "entry_mode": entry_mode,
                "exit_id": exit_id,
                "hold_days": int((pd.Timestamp(last["date"]) - pd.Timestamp(d.iloc[entry_i]["date"])).days),
            }
        )
        cash = shares * float(last["close"])
        shares = 0.0
        if equity_rows:
            equity_rows[-1]["equity"] = cash
            equity_rows[-1]["in_pos"] = False

    eq = pd.DataFrame(equity_rows)
    tr = pd.DataFrame(trades)
    return eq, tr


def chart_exit_family(board: pd.DataFrame, entry_mode: str, path: Path) -> Path:
    sub = board[board["entry_mode"] == entry_mode].copy()
    if sub.empty:
        return path
    # mean score by exit across tickers
    g = (
        sub.groupby("exit_id", as_index=False)
        .agg(mean_score=("score", "mean"), mean_final=("final", "mean"), mean_mdd=("mdd", "mean"), trades=("trades", "sum"))
        .sort_values("mean_score")
    )
    fig, ax = plt.subplots(figsize=(10, 6))
    colors = []
    for eid in g["exit_id"]:
        fam = next((s["family"] for s in EXIT_SPECS if s["exit_id"] == eid), "")
        colors.append(
            {
                "baseline": "#888888",
                "atr_extension": "#2a6f97",
                "rsi_overbought": "#6a994e",
                "pct_gain": "#c45c26",
            }.get(fam, "#333")
        )
    ax.barh(g["exit_id"], g["mean_score"], color=colors)
    ax.axvline(0, color="#333", lw=0.8)
    ax.set_xlabel("Mean score (Net / |MDD|·$10k) across 5 names")
    ax.set_title("Exit criteria rank — entry=%s" % entry_mode)
    ax.grid(True, axis="x", alpha=0.25)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


def chart_ticker_exits(board: pd.DataFrame, ticker: str, entry_mode: str, path: Path) -> Path:
    sub = board[(board["label"] == ticker) & (board["entry_mode"] == entry_mode)].sort_values("final")
    if sub.empty:
        return path
    fig, ax = plt.subplots(figsize=(10, 5.5))
    ax.barh(sub["exit_id"], sub["final"], color="#2a6f97")
    ax.axvline(CAPITAL, color="#333", ls="--", lw=0.9)
    ax.set_xlabel("Final equity on $10k")
    ax.set_title("%s — exit sweep (entry=%s)" % (ticker, entry_mode))
    ax.grid(True, axis="x", alpha=0.25)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return path


def reason_breakdown(tr: pd.DataFrame) -> str:
    if tr is None or tr.empty:
        return "—"
    vc = tr["reason"].value_counts()
    return ", ".join("%s=%d" % (k, v) for k, v in vc.items())


def run(*, do_email: bool = True) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    board_rows: List[Dict] = []
    charts: List[Path] = []
    stores: Dict[str, pd.DataFrame] = {}

    for t in TICKERS:
        _progress("load %s" % t)
        # reuse cache under prior hub if present via same OUT cache path of load_yahoo — that uses keel hub.
        # Point load to shared cache by temporarily using keel study cache: monkey via symlink or copy.
        raw = load_yahoo_daily(t)  # caches under keel hub — OK, shared Yahoo daily
        # Prefer local cache under this hub too
        local_cache = OUT / "cache" / ("%s_daily.csv" % t)
        local_cache.parent.mkdir(parents=True, exist_ok=True)
        if not local_cache.exists():
            raw.to_csv(local_cache, index=False)
        en = enrich(raw)
        en = add_atr(en)
        stores[t] = en
        en.to_csv(OUT / ("%s_enriched.csv" % t), index=False)

    for t in TICKERS:
        en = stores[t]
        for entry_mode in ENTRIES:
            for spec in EXIT_SPECS:
                eid = spec["exit_id"]
                # skip nonsense combo: base_lose_or only meaningful with yorb entries
                if eid == "base_lose_or" and entry_mode != "yorb_push":
                    continue
                _progress("BT %s %s / %s" % (t, entry_mode, eid))
                eq, tr = backtest_exit(en, entry_mode=entry_mode, exit_id=eid)
                eq.to_csv(OUT / ("equity_%s_%s_%s.csv" % (t, entry_mode, eid)), index=False)
                tr.to_csv(OUT / ("trades_%s_%s_%s.csv" % (t, entry_mode, eid)), index=False)
                summ = summarize_bt(eq, tr, t, "%s|%s" % (entry_mode, eid))
                summ["entry_mode"] = entry_mode
                summ["exit_id"] = eid
                summ["family"] = spec["family"]
                summ["desc"] = spec["desc"]
                summ["score"] = score_row(summ)
                summ["reason_mix"] = reason_breakdown(tr)
                summ["avg_hold_days"] = float(tr["hold_days"].mean()) if not tr.empty else None
                board_rows.append(summ)

    board = pd.DataFrame(board_rows)
    board.to_csv(OUT / "board.csv", index=False)

    # Aggregate ranks
    agg_rows = []
    for entry_mode in ENTRIES:
        sub = board[board["entry_mode"] == entry_mode]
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
                }
            )
    agg = pd.DataFrame(agg_rows).sort_values(["entry_mode", "mean_score"], ascending=[True, False])
    agg.to_csv(OUT / "exit_rank_aggregate.csv", index=False)

    # Best exit per ticker (yorb entry focus)
    picks = []
    for t in TICKERS:
        for entry_mode in ENTRIES:
            sub = board[(board["label"] == t) & (board["entry_mode"] == entry_mode)]
            if sub.empty:
                continue
            best = sub.sort_values("score", ascending=False).iloc[0]
            picks.append(best.to_dict())
    picks_df = pd.DataFrame(picks)
    picks_df.to_csv(OUT / "best_exit_per_ticker.csv", index=False)

    charts.append(chart_exit_family(board, "yorb_push", CHARTS / "exit_rank_yorb_push.png"))
    charts.append(chart_exit_family(board, "stack", CHARTS / "exit_rank_stack.png"))
    for t in TICKERS:
        charts.append(chart_ticker_exits(board, t, "yorb_push", CHARTS / ("exits_%s_yorb.png" % t)))

    # Winner narrative
    yorb_agg = agg[agg["entry_mode"] == "yorb_push"].sort_values("mean_score", ascending=False)
    stack_agg = agg[agg["entry_mode"] == "stack"].sort_values("mean_score", ascending=False)
    top_y = yorb_agg.iloc[0].to_dict() if not yorb_agg.empty else {}
    top_s = stack_agg.iloc[0].to_dict() if not stack_agg.empty else {}

    # Family winners
    fam_lines = []
    for fam in ("baseline", "atr_extension", "rsi_overbought", "pct_gain"):
        fsub = yorb_agg[yorb_agg["family"] == fam]
        if fsub.empty:
            continue
        r = fsub.iloc[0]
        fam_lines.append(
            "- **%s** best=`%s` mean_score=%.2f mean_final=$%.0f mean_mdd=%.1f%% trades=%d"
            % (fam, r["exit_id"], r["mean_score"], r["mean_final"], 100 * r["mean_mdd"], r["total_trades"])
        )

    body_lines = [
        "# Exit criteria study — BTBT / KEEL / MARA / HIVE / CORZ",
        "",
        "Hub: `%s`" % OUT,
        "",
        "Entries held fixed; only exits vary. Take-profit exits use protective floor: "
        "**ST flip short** OR **close ≤ entry − 2·ATR**.",
        "",
        "## Overall winner (yorb_push entries)",
        "",
        "- Best exit: **`%s`** (%s)" % (top_y.get("exit_id"), top_y.get("family")),
        "- Mean score %.2f | mean final $%.0f | mean MDD %.1f%% | total trades %d | names green %d/5"
        % (
            top_y.get("mean_score", 0),
            top_y.get("mean_final", 0),
            100 * float(top_y.get("mean_mdd") or 0),
            int(top_y.get("total_trades") or 0),
            int(top_y.get("tickers_positive") or 0),
        ),
        "",
        "## Family leaders (yorb_push)",
        "",
        *fam_lines,
        "",
        "## Stack-entry winner",
        "",
        "- Best exit: **`%s`** mean_score=%.2f mean_final=$%.0f"
        % (top_s.get("exit_id"), top_s.get("mean_score", 0), top_s.get("mean_final", 0)),
        "",
        "## Aggregate rank (yorb_push)",
        "",
        yorb_agg.to_string(index=False),
        "",
        "## Best exit per ticker",
        "",
        picks_df[["label", "entry_mode", "exit_id", "family", "final", "net", "cagr", "mdd", "trades", "win_rate", "score", "reason_mix"]].to_string(
            index=False
        )
        if not picks_df.empty
        else "_none_",
        "",
        "## Read-through",
        "",
        "- ATR extension targets clip euphoria; tighter k (2–3) vs 5 trades hit-rate vs left-tail.",
        "- RSI overbought is a *momentum exhaustion* exit (not oversold — oversold is an entry gate here).",
        "- Fixed % gains are blunt; large % targets on hype names often become ATR/RSI or protective stops in practice.",
        "- Prefer the family that wins on **mean score across all five**, not one lottery ticker.",
        "",
        "## Stance",
        "",
        "Research only — exit overlay candidate for the KEEL-class satellite sleeve; not a plugin promote.",
        "",
    ]
    body = "\n".join(body_lines) + "\n"
    (OUT / "SUMMARY.md").write_text(body)
    (OUT / "EMAIL.txt").write_text(body)

    log_run(
        run_class="ha",
        variant_slug="keel_exit_criteria_study",
        instrument="KEEL5",
        hub_path=str(OUT),
        notes="Exit sweep ATR/RSI/% vs baseline on BTBT KEEL MARA HIVE CORZ",
        meta={"top_yorb_exit": top_y.get("exit_id"), "top_stack_exit": top_s.get("exit_id")},
    )

    if do_email:
        atts = [
            OUT / "EMAIL.txt",
            OUT / "board.csv",
            OUT / "exit_rank_aggregate.csv",
            OUT / "best_exit_per_ticker.csv",
        ] + charts
        send_email(
            subject="potions: exit criteria study BTBT/KEEL/MARA/HIVE/CORZ (ATR / RSI / % gain)",
            body=body,
            attachments=atts,
        )
        _progress("email sent")
    return OUT / "SUMMARY.md"


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    a = ap.parse_args(list(argv) if argv is not None else None)
    try:
        run(do_email=a.email or not a.no_email)
    except Exception:
        traceback.print_exc()
        if a.email or not a.no_email:
            send_email(subject="potions: exit criteria study FAILED", body=traceback.format_exc()[-5000:])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
