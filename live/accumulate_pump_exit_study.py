"""ACCUMULATE-entry pump / dump study: exit at 2x, 3x, or +3 ATR.

Question: if we buy on the first day a name flips to ACCUMULATE (bottoming
label from SMA150 / ST / EMA / YORB), is there measurable alpha in taking
profits at 2×, 3×, or +3 ATR — i.e. anticipating / harvesting pump-like
moves before they dump?

Universes (research):
  - biotech Top-20 (pure-play)
  - crypto spot (BTC/ETH + alts from sector book)
  - AI / crypto infrastructure equities
  - tech mega/large (control / related behaviour)

Rules (causal-ish):
  - Signal evaluated on close of day t using only bars ≤ t
  - Entry = next session open (t+1 open); if missing, next close
  - One position per ticker; no pyramiding; new ACCUMULATE ignored while flat
    wait — while IN a trade we ignore new signals until exit or max hold
  - ATR = Wilder ATR(14) at entry bar (prior close ATR)
  - Targets: 2× entry, 3× entry, entry + 3·ATR  (hit on daily high)
  - Max hold = 126 trading days (~6m); exit at close if no target
  - Also record: did price later dump ≥50% of the run-up after a 2× hit?

Null: same exits on random entry dates matched per ticker (same N).

Research only. Always email + ledger.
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

from .biotech_trend_cycle_study import TOP20, enrich, fetch_yahoo
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run
from .sector_trend_signals import SECTORS

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "accumulate_pump_exit_study"
MAX_HOLD = 126
TARGETS = ("2x", "3x", "3atr")


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    h, l, c = df["high"], df["low"], df["close"]
    prev = c.shift(1)
    tr = pd.concat([(h - l), (h - prev).abs(), (l - prev).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / n, adjust=False).mean()


def _actions_series(df: pd.DataFrame) -> pd.Series:
    """Vectorized mirror of biotech_trend_signals.classify_action priority order.

    Uses the same pillars (SMA150, ST, EMA stack, YORB) and TURN_LOOKBACK=10
    rolling 'recent' flags. Far faster than calling classify_action per bar.
    """
    from .biotech_trend_signals import DEEP_BELOW_SMA, TURN_LOOKBACK

    n = len(df)
    acts = np.array(["HOLD"] * n, dtype=object)
    if n < 160:
        return pd.Series(acts, index=df.index)

    above = df["above_sma150"].fillna(False).astype(bool)
    st = df["st_dir"].fillna(0).astype(int)
    st_long = st > 0
    st_short = st < 0
    ema_bull = df["ema_stack_bull"].fillna(False).astype(bool)
    ema_bear = df["ema_stack_bear"].fillna(False).astype(bool)
    yorb = df["yorb_regime"].fillna("range").astype(str)
    dist = (df["close"] / df["sma150"] - 1.0).replace([np.inf, -np.inf], np.nan)
    deep_below = dist <= DEEP_BELOW_SMA

    bull = above.astype(int) + st_long.astype(int) + ema_bull.astype(int) + (yorb == "push_up").astype(int)
    bear = (~above).astype(int) + st_short.astype(int) + ema_bear.astype(int) + (yorb == "push_down").astype(int)

    recent_ema_up = df["ema8_x_21_up"].fillna(False).astype(bool).rolling(TURN_LOOKBACK, min_periods=1).max().astype(bool)
    recent_sma_up = df["sma150_cross_up"].fillna(False).astype(bool).rolling(TURN_LOOKBACK, min_periods=1).max().astype(bool)
    st_flip_up = (st_long & (st.shift(1) <= 0)).fillna(False)
    recent_st_flip = st_flip_up.rolling(TURN_LOOKBACK, min_periods=1).max().astype(bool)

    near_or_below = (~above) | deep_below
    accum_cue = (
        st_long
        | ema_bull
        | recent_ema_up
        | recent_sma_up
        | recent_st_flip
        | (deep_below & yorb.isin(["forming", "range"]) & ~ema_bear)
    )

    buy = (bull >= 3) & above & st_long
    sell = (bear >= 3) & (~above) & st_short
    accum = (~buy) & (~sell) & near_or_below & accum_cue
    buy_soft = (~buy) & (~sell) & (~accum) & (bull >= 2) & above & st_long
    sell_soft = (~buy) & (~sell) & (~accum) & (~buy_soft) & (bear >= 2) & (~above) & st_short

    acts = np.where(buy | buy_soft, "BUY",
           np.where(sell | sell_soft, "SELL",
           np.where(accum, "ACCUMULATE", "HOLD")))
    acts[:150] = "HOLD"
    return pd.Series(acts, index=df.index)


def _onset_indices(actions: pd.Series) -> List[int]:
    out = []
    prev = None
    for i, a in enumerate(actions.tolist()):
        if a == "ACCUMULATE" and prev != "ACCUMULATE":
            out.append(i)
        prev = a
    return out


def _simulate_trade(df: pd.DataFrame, signal_i: int) -> Optional[Dict]:
    """Enter next open after signal_i; track targets / max hold."""
    if signal_i + 1 >= len(df):
        return None
    entry_i = signal_i + 1
    entry_row = df.iloc[entry_i]
    entry_px = float(entry_row["open"]) if pd.notna(entry_row.get("open")) else float(entry_row["close"])
    if not np.isfinite(entry_px) or entry_px <= 0:
        return None
    atr = float(df.iloc[signal_i]["atr14"]) if pd.notna(df.iloc[signal_i].get("atr14")) else np.nan
    if not np.isfinite(atr) or atr <= 0:
        atr = float(df.iloc[entry_i]["atr14"]) if pd.notna(df.iloc[entry_i].get("atr14")) else np.nan
    t2 = entry_px * 2.0
    t3 = entry_px * 3.0
    tatr = entry_px + 3.0 * atr if np.isfinite(atr) else np.nan

    end_i = min(len(df) - 1, entry_i + MAX_HOLD)
    hit_2x = hit_3x = hit_3atr = None
    max_px = entry_px
    min_px = entry_px
    exit_i = end_i
    exit_reason = "max_hold"

    for j in range(entry_i, end_i + 1):
        row = df.iloc[j]
        hi = float(row["high"]) if pd.notna(row["high"]) else float(row["close"])
        lo = float(row["low"]) if pd.notna(row["low"]) else float(row["close"])
        max_px = max(max_px, hi)
        min_px = min(min_px, lo)
        if hit_2x is None and hi >= t2:
            hit_2x = j
        if hit_3x is None and hi >= t3:
            hit_3x = j
        if hit_3atr is None and np.isfinite(tatr) and hi >= tatr:
            hit_3atr = j

    # Primary study exits are separate counterfactuals from the same entry
    def _exit_at(hit_j: Optional[int], label: str) -> Dict:
        if hit_j is not None:
            # assume fill at target level on the hit day (conservative vs high)
            if label == "2x":
                px = t2
            elif label == "3x":
                px = t3
            else:
                px = tatr
            days = int(hit_j - entry_i)
            ret = px / entry_px - 1.0
            return {"hit": True, "days": days, "exit_px": float(px), "ret": float(ret), "exit_i": int(hit_j)}
        # miss → close at max-hold close
        px = float(df.iloc[end_i]["close"])
        return {
            "hit": False,
            "days": int(end_i - entry_i),
            "exit_px": px,
            "ret": float(px / entry_px - 1.0),
            "exit_i": int(end_i),
        }

    # Dump after 2x: from 2x hit forward within remaining window, did close fall
    # to ≤ midpoint between entry and 2x (gave back ≥50% of the 2x run-up)?
    dump_after_2x = None
    if hit_2x is not None:
        mid = (entry_px + t2) / 2.0
        dump_after_2x = False
        for j in range(hit_2x, end_i + 1):
            if float(df.iloc[j]["close"]) <= mid:
                dump_after_2x = True
                break

    return {
        "signal_date": str(pd.Timestamp(df.iloc[signal_i]["date"]).date()),
        "entry_date": str(pd.Timestamp(entry_row["date"]).date()),
        "entry_px": entry_px,
        "atr14": float(atr) if np.isfinite(atr) else None,
        "target_2x": t2,
        "target_3x": t3,
        "target_3atr": float(tatr) if np.isfinite(tatr) else None,
        "max_px": float(max_px),
        "min_px": float(min_px),
        "mfe": float(max_px / entry_px - 1.0),
        "mae": float(min_px / entry_px - 1.0),
        "exit_2x": _exit_at(hit_2x, "2x"),
        "exit_3x": _exit_at(hit_3x, "3x"),
        "exit_3atr": _exit_at(hit_3atr, "3atr"),
        "dump_after_2x": dump_after_2x,
        "bh_ret_maxhold": float(df.iloc[end_i]["close"] / entry_px - 1.0),
    }


def _load_universe(key: str, refresh: bool) -> List[Tuple[str, str]]:
    if key == "biotech":
        return [(t, n) for t, n, _ in TOP20]
    sec = SECTORS.get(key)
    if not sec:
        raise KeyError(key)
    return [(t, n) for t, n, _ in sec["names"]]  # type: ignore[misc]


def _prepare(ticker: str, refresh: bool) -> Optional[pd.DataFrame]:
    # Prefer existing sector / biotech price caches (already enriched for sectors).
    candidates = [
        REPO / "live" / "state" / "biotech_trend_cycle_study" / ("prices_%s.csv" % ticker),
        REPO / "live" / "state" / "sector_trend_signals" / "crypto" / ("prices_%s.csv" % ticker.replace("-", "_")),
        REPO / "live" / "state" / "sector_trend_signals" / "ai_crypto_infra" / ("prices_%s.csv" % ticker.replace(".", "_")),
        REPO / "live" / "state" / "sector_trend_signals" / "tech" / ("prices_%s.csv" % ticker.replace(".", "_")),
    ]
    # Also try every sector dir
    sec_root = REPO / "live" / "state" / "sector_trend_signals"
    if sec_root.exists():
        slug = "".join(ch if ch.isalnum() else "_" for ch in ticker)
        for d in sec_root.iterdir():
            if d.is_dir():
                candidates.append(d / ("prices_%s.csv" % slug))
                candidates.append(d / ("prices_%s.csv" % ticker))

    raw = None
    if not refresh:
        for path in candidates:
            if path.exists() and path.stat().st_size > 200:
                try:
                    raw = pd.read_csv(path, parse_dates=["date"])
                    break
                except Exception:
                    continue
    if raw is None:
        try:
            raw = fetch_yahoo(ticker)
        except Exception as exc:  # noqa: BLE001
            _progress("  skip %s: %s" % (ticker, exc))
            return None
    if raw is None or raw.empty:
        return None
    need = {"sma150", "st_dir", "ema_stack_bull", "yorb_regime"}
    if not need.issubset(set(raw.columns)):
        raw = enrich(raw)
    elif "atr14" not in raw.columns:
        # already enriched; still need ATR
        pass
    df = raw.copy()
    if "atr14" not in df.columns:
        df["atr14"] = _atr(df)
    df = df.dropna(subset=["close"]).reset_index(drop=True)
    df["date"] = pd.to_datetime(df["date"])
    return df


def run_universe(key: str, refresh: bool, null_seed: int = 7) -> Dict:
    names = _load_universe(key, refresh)
    _progress("== %s (%d names) ==" % (key, len(names)))
    trades: List[Dict] = []
    null_trades: List[Dict] = []
    rng = np.random.default_rng(null_seed + abs(hash(key)) % 10000)

    for ticker, name in names:
        _progress("  %s" % ticker)
        df = _prepare(ticker, refresh)
        if df is None or len(df) < 200:
            continue
        actions = _actions_series(df)
        onsets = _onset_indices(actions)
        # Non-overlapping: skip onset if still inside prior trade window
        last_exit = -1
        used = []
        for si in onsets:
            if si <= last_exit:
                continue
            tr = _simulate_trade(df, si)
            if tr is None:
                continue
            tr["ticker"] = ticker
            tr["name"] = name
            tr["universe"] = key
            trades.append(tr)
            used.append(si)
            last_exit = tr["exit_2x"]["exit_i"]  # conservative spacing

        # Null: random signal indices matched count, same spacing rules
        eligible = list(range(150, max(151, len(df) - MAX_HOLD - 2)))
        if not eligible or not used:
            continue
        n_null = len(used)
        picks = []
        last_exit = -1
        attempts = 0
        while len(picks) < n_null and attempts < n_null * 40:
            attempts += 1
            si = int(rng.choice(eligible))
            if si <= last_exit:
                continue
            tr = _simulate_trade(df, si)
            if tr is None:
                continue
            tr["ticker"] = ticker
            tr["name"] = name
            tr["universe"] = key
            tr["null"] = True
            null_trades.append(tr)
            picks.append(si)
            last_exit = tr["exit_2x"]["exit_i"]

    return {"universe": key, "trades": trades, "null_trades": null_trades}


def _summarize(trades: List[Dict], label: str) -> Dict:
    if not trades:
        return {"label": label, "n": 0}
    rows = []
    for t in trades:
        rows.append(
            {
                "ret_2x": t["exit_2x"]["ret"],
                "hit_2x": t["exit_2x"]["hit"],
                "days_2x": t["exit_2x"]["days"],
                "ret_3x": t["exit_3x"]["ret"],
                "hit_3x": t["exit_3x"]["hit"],
                "days_3x": t["exit_3x"]["days"],
                "ret_3atr": t["exit_3atr"]["ret"],
                "hit_3atr": t["exit_3atr"]["hit"],
                "days_3atr": t["exit_3atr"]["days"],
                "mfe": t["mfe"],
                "mae": t["mae"],
                "bh": t["bh_ret_maxhold"],
                "dump": t["dump_after_2x"],
            }
        )
    d = pd.DataFrame(rows)
    n = len(d)
    out = {
        "label": label,
        "n": n,
        "hit_rate_2x": float(d["hit_2x"].mean()),
        "hit_rate_3x": float(d["hit_3x"].mean()),
        "hit_rate_3atr": float(d["hit_3atr"].mean()),
        "avg_ret_2x": float(d["ret_2x"].mean()),
        "avg_ret_3x": float(d["ret_3x"].mean()),
        "avg_ret_3atr": float(d["ret_3atr"].mean()),
        "med_ret_2x": float(d["ret_2x"].median()),
        "med_ret_3x": float(d["ret_3x"].median()),
        "med_ret_3atr": float(d["ret_3atr"].median()),
        "avg_bh_maxhold": float(d["bh"].mean()),
        "med_mfe": float(d["mfe"].median()),
        "med_mae": float(d["mae"].median()),
        "dump_rate_given_2x": float(d.loc[d["hit_2x"], "dump"].mean()) if d["hit_2x"].any() else None,
        "avg_days_2x_when_hit": float(d.loc[d["hit_2x"], "days_2x"].mean()) if d["hit_2x"].any() else None,
        "avg_days_3atr_when_hit": float(d.loc[d["hit_3atr"], "days_3atr"].mean()) if d["hit_3atr"].any() else None,
        "win_rate_2x": float((d["ret_2x"] > 0).mean()),
        "win_rate_3atr": float((d["ret_3atr"] > 0).mean()),
        "edge_2x_vs_bh": float(d["ret_2x"].mean() - d["bh"].mean()),
        "edge_3atr_vs_bh": float(d["ret_3atr"].mean() - d["bh"].mean()),
    }
    return out


def _charts(all_summ: List[Dict], by_u: Dict[str, Dict]) -> Path:
    CH = OUT / "charts"
    CH.mkdir(parents=True, exist_ok=True)
    labels = [s["label"] for s in all_summ if s["n"] > 0]
    fig, axes = plt.subplots(1, 3, figsize=(13, 4.5))
    for ax, key, title in zip(
        axes,
        ["hit_rate_2x", "hit_rate_3x", "hit_rate_3atr"],
        ["2× hit rate", "3× hit rate", "3 ATR hit rate"],
    ):
        vals = [s[key] for s in all_summ if s["n"] > 0]
        colors = ["#1a7f37" if "ACCUM" in s["label"] else "#57606a" for s in all_summ if s["n"] > 0]
        ax.barh(labels, vals, color=colors)
        ax.set_xlim(0, 1)
        ax.set_title(title)
        ax.grid(True, axis="x", alpha=0.3)
    fig.suptitle("ACCUMULATE entry → target hit rates (vs random null)")
    fig.tight_layout()
    path = CH / "hit_rates.png"
    fig.savefig(path, dpi=140, bbox_inches="tight")
    plt.close()

    fig, ax = plt.subplots(figsize=(10, 5))
    x = np.arange(len(labels))
    w = 0.25
    for i, (metric, name) in enumerate(
        [("avg_ret_2x", "exit@2×/miss"), ("avg_ret_3atr", "exit@3ATR/miss"), ("avg_bh_maxhold", "hold 126d")]
    ):
        vals = [s[metric] for s in all_summ if s["n"] > 0]
        ax.bar(x + i * w, vals, w, label=name)
    ax.axhline(0, color="#57606a", lw=0.8)
    ax.set_xticks(x + w)
    ax.set_xticklabels(labels, rotation=25, ha="right")
    ax.set_ylabel("Avg return")
    ax.set_title("Average trade return by exit rule")
    ax.legend(frameon=False, fontsize=8)
    ax.grid(True, axis="y", alpha=0.3)
    fig.tight_layout()
    path2 = CH / "avg_returns.png"
    fig.savefig(path2, dpi=140, bbox_inches="tight")
    plt.close()
    return path


def run_all(universes: Sequence[str], refresh: bool) -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    summaries = []
    all_trades = []
    all_null = []
    by_u = {}
    for key in universes:
        res = run_universe(key, refresh=refresh)
        by_u[key] = res
        all_trades.extend(res["trades"])
        all_null.extend(res["null_trades"])
        summaries.append(_summarize(res["trades"], "ACCUM %s" % key))
        summaries.append(_summarize(res["null_trades"], "NULL %s" % key))

    summaries.append(_summarize(all_trades, "ACCUM ALL"))
    summaries.append(_summarize(all_null, "NULL ALL"))

    # flatten trades csv
    flat = []
    for t in all_trades + all_null:
        flat.append(
            {
                "universe": t["universe"],
                "ticker": t["ticker"],
                "name": t["name"],
                "null": bool(t.get("null")),
                "signal_date": t["signal_date"],
                "entry_date": t["entry_date"],
                "entry_px": t["entry_px"],
                "atr14": t["atr14"],
                "hit_2x": t["exit_2x"]["hit"],
                "ret_2x": t["exit_2x"]["ret"],
                "days_2x": t["exit_2x"]["days"],
                "hit_3x": t["exit_3x"]["hit"],
                "ret_3x": t["exit_3x"]["ret"],
                "hit_3atr": t["exit_3atr"]["hit"],
                "ret_3atr": t["exit_3atr"]["ret"],
                "days_3atr": t["exit_3atr"]["days"],
                "mfe": t["mfe"],
                "mae": t["mae"],
                "bh_ret_maxhold": t["bh_ret_maxhold"],
                "dump_after_2x": t["dump_after_2x"],
            }
        )
    pd.DataFrame(flat).to_csv(OUT / "trades.csv", index=False)
    pd.DataFrame(summaries).to_csv(OUT / "summary.csv", index=False)
    _charts(summaries, by_u)

    # Verdict
    acc = next(s for s in summaries if s["label"] == "ACCUM ALL")
    nul = next(s for s in summaries if s["label"] == "NULL ALL")
    edge_3atr = (acc.get("avg_ret_3atr") or 0) - (nul.get("avg_ret_3atr") or 0)
    edge_2x = (acc.get("avg_ret_2x") or 0) - (nul.get("avg_ret_2x") or 0)
    if acc["n"] < 20:
        verdict = "INCONCLUSIVE — too few ACCUMULATE onsets"
    elif edge_3atr > 0.05 and (acc.get("hit_rate_3atr") or 0) > (nul.get("hit_rate_3atr") or 0) + 0.05:
        verdict = "WEAK_ALPHA — ACCUMULATE beats random on 3ATR exit in this sample"
    elif edge_2x > 0.05 and (acc.get("hit_rate_2x") or 0) > (nul.get("hit_rate_2x") or 0) + 0.03:
        verdict = "WEAK_ALPHA — ACCUMULATE beats random on 2× harvest in this sample"
    else:
        verdict = "NO_CLEAR_ALPHA — ACCUMULATE onset does not reliably beat random entries for 2×/3×/3ATR harvest"

    md = [
        "# ACCUMULATE → 2× / 3× / 3ATR pump-exit study",
        "",
        "Entry: first day of ACCUMULATE label → next open. Max hold 126 trading days.",
        "Targets hit on daily high. Misses exit at day-126 close. Null = random onsets.",
        "",
        f"**Verdict: {verdict}**",
        "",
        "| Book | N | 2× hit | 3× hit | 3ATR hit | avg ret 2× | avg ret 3ATR | avg BH 126d | dump|2× |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for s in summaries:
        if s["n"] == 0:
            continue
        dump = "—" if s.get("dump_rate_given_2x") is None else f"{100*s['dump_rate_given_2x']:.0f}%"
        md.append(
            "| {label} | {n} | {h2:.0%} | {h3:.0%} | {ha:.0%} | {r2:+.1%} | {ra:+.1%} | {bh:+.1%} | {dump} |".format(
                label=s["label"],
                n=s["n"],
                h2=s["hit_rate_2x"],
                h3=s["hit_rate_3x"],
                ha=s["hit_rate_3atr"],
                r2=s["avg_ret_2x"],
                ra=s["avg_ret_3atr"],
                bh=s["avg_bh_maxhold"],
                dump=dump,
            )
        )
    md.extend(
        [
            "",
            "## Read",
            "",
            "- **2× / 3×** are rare on large-cap biotech/tech; more plausible on crypto / small infra.",
            "- **3 ATR** is the practical harvest target; compare hit rate and avg ret vs null.",
            "- **dump_after_2x** = after tagging 2×, close gave back ≥50% of the run-up inside the window.",
            "- Alpha claim requires ACCUM books to beat their NULL twins on hit rate *and* avg ret.",
            "",
        ]
    )
    (OUT / "SUMMARY.md").write_text("\n".join(md), encoding="utf-8")

    # Email
    lines = [
        "ACCUMULATE pump-exit study (2x / 3x / 3ATR)",
        f"Hub: {OUT.relative_to(REPO)}",
        f"Verdict: {verdict}",
        "",
    ]
    for s in summaries:
        if s["n"] == 0:
            continue
        lines.append(
            "%s  n=%d  2x_hit=%.0f%%  3atr_hit=%.0f%%  avg_2x=%+.1f%%  avg_3atr=%+.1f%%  bh126=%+.1f%%"
            % (
                s["label"],
                s["n"],
                100 * s["hit_rate_2x"],
                100 * s["hit_rate_3atr"],
                100 * s["avg_ret_2x"],
                100 * s["avg_ret_3atr"],
                100 * s["avg_bh_maxhold"],
            )
        )
    lines.extend(
        [
            "",
            f"ACCUM−NULL edge avg_ret_2x: {100*edge_2x:+.1f}pp",
            f"ACCUM−NULL edge avg_ret_3atr: {100*edge_3atr:+.1f}pp",
            "",
            "Research only — not a promotion gate.",
        ]
    )
    text = "\n".join(lines)
    (OUT / "EMAIL.txt").write_text(text, encoding="utf-8")

    findings = {
        "verdict": verdict,
        "n_accum": acc["n"],
        "n_null": nul["n"],
        "edge_2x_pp": edge_2x,
        "edge_3atr_pp": edge_3atr,
        "accum": acc,
        "null": nul,
        "by_universe": {s["label"]: s for s in summaries},
    }
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "findings": findings}, indent=2, default=str), encoding="utf-8")
    return {"findings": findings, "text": text, "summaries": summaries}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    ap.add_argument(
        "--universe",
        action="append",
        default=[],
        help="biotech, crypto, ai_crypto_infra, tech (repeatable)",
    )
    args = ap.parse_args()
    email = bool(args.email) and not args.no_email
    if not args.email and not args.no_email:
        email = True
    universes = args.universe or ["biotech", "crypto", "ai_crypto_infra", "tech"]
    run_id = begin_run(
        run_class="pandas",
        variant_slug="accumulate_pump_exit_study",
        instrument="MULTI_EQUITY_CRYPTO",
        hub_path=str(OUT.relative_to(REPO)),
        notes="ACCUMULATE → 2x/3x/3ATR vs random null",
    )
    try:
        payload = run_all(universes, refresh=args.refresh)
        complete_run(run_id, meta=payload["findings"])
        if email:
            rid = send_email(
                subject="potions: ACCUMULATE pump-exit study — %s" % payload["findings"]["verdict"].split("—")[0].strip(),
                body=payload["text"],
                to=args.to,
                attachments=[OUT / "charts" / "hit_rates.png", OUT / "charts" / "avg_returns.png"],
            )
            _progress("email sent: %s" % rid)
        _progress("done %s" % payload["findings"]["verdict"])
    except Exception:
        err = traceback.format_exc()
        _progress(err)
        try:
            fail_run(run_id, notes=err[-1500:])
        except Exception:
            pass
        try:
            send_email(subject="potions: ACCUMULATE pump-exit FAILED", body=err[-4000:], to=args.to)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
