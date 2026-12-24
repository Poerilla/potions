"""Bitcoin Fear & Greed buy/sell threshold sweep.

History: ``live/state/sector_trend_signals/crypto/fear_greed_btc_history.json``
Live gauge: alternative.me (via curl), same as ``crypto_sentiment``.

Rule family (simple, daemon-ready):
  - While flat: BUY next session when prior-day F&G <= buy_th
  - While long: SELL next session when prior-day F&G >= sell_th
  - One position, all-in / all-out (no pyramiding)
  - Execution at next day's close (F&G is EOD; causal lag = 1 day)

Profitability gate (all required to greenlight a daemon):
  1. Full-sample TWR CAGR > BTC buy&hold, OR Calmar > B&H Calmar with CAGR >= 0.8 * B&H
  2. OOS (2023-01-01 → end) net multiple > 1.0 and beat B&H OOS Calmar *or* CAGR
  3. At least 4 round-trips full-sample

  python -m live.btc_fear_greed_timing_study --email
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import math
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
CRYPTO = REPO / "live" / "state" / "sector_trend_signals" / "crypto"
HIST = CRYPTO / "fear_greed_btc_history.json"
OUT = REPO / "live" / "state" / "btc_fear_greed_timing"
CHARTS = OUT / "charts"
OOS_START = pd.Timestamp("2023-01-01")


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def load_history(path: Path = HIST) -> pd.DataFrame:
    raw = json.loads(path.read_text(encoding="utf-8"))
    df = pd.DataFrame(raw)
    df["date"] = pd.to_datetime(df["Date"])
    df["close"] = pd.to_numeric(df["Price (USD)"], errors="coerce")
    df["fng"] = pd.to_numeric(df["Fear & Greed Index"], errors="coerce")
    df = df.dropna(subset=["date", "close", "fng"]).sort_values("date").reset_index(drop=True)
    df["fng"] = df["fng"].astype(int)
    return df[["date", "close", "fng"]]


def simulate_rule(df: pd.DataFrame, buy_th: int, sell_th: int, *, start=None, end=None) -> Dict:
    """Causal: decision uses fng[t], fill at close[t+1]."""
    d = df.copy()
    if start is not None:
        d = d[d["date"] >= pd.Timestamp(start)]
    if end is not None:
        d = d[d["date"] <= pd.Timestamp(end)]
    d = d.reset_index(drop=True)
    if len(d) < 10:
        return {"ok": False}

    cash = 1.0
    btc = 0.0
    equity = []
    trades = []
    pos_entry = None

    for i in range(len(d) - 1):
        # mark-to-market at today's close
        px = float(d.loc[i, "close"])
        fng = int(d.loc[i, "fng"])
        # signal from today's F&G → execute tomorrow
        exec_px = float(d.loc[i + 1, "close"])
        exec_dt = d.loc[i + 1, "date"]

        if btc <= 0 and fng <= buy_th:
            # buy all cash tomorrow
            if exec_px > 0 and cash > 0:
                btc = cash / exec_px
                cash = 0.0
                pos_entry = {"entry_date": exec_dt, "entry_px": exec_px, "entry_fng": fng}
        elif btc > 0 and fng >= sell_th:
            proceeds = btc * exec_px
            entry_px = float((pos_entry or {}).get("entry_px", exec_px))
            tr = {
                **(pos_entry or {}),
                "exit_date": exec_dt,
                "exit_px": exec_px,
                "exit_fng": fng,
                "ret": (exec_px / entry_px - 1.0) if entry_px > 0 else 0.0,
                "hold_days": int((pd.Timestamp(exec_dt) - pd.Timestamp(pos_entry["entry_date"])).days) if pos_entry else 0,
                "status": "closed",
            }
            trades.append(tr)
            cash = proceeds
            btc = 0.0
            pos_entry = None

        eq = cash + btc * px
        equity.append({"date": d.loc[i, "date"], "equity": eq, "in_market": float(btc > 0), "fng": fng, "close": px})

    # final mark
    px = float(d.loc[len(d) - 1, "close"])
    eq = cash + btc * px
    equity.append({"date": d.loc[len(d) - 1, "date"], "equity": eq, "in_market": float(btc > 0), "fng": int(d.loc[len(d) - 1, "fng"]), "close": px})
    if btc > 0 and pos_entry:
        trades.append({**pos_entry, "exit_date": None, "exit_px": px, "exit_fng": int(d.loc[len(d) - 1, "fng"]),
                       "ret": px / float(pos_entry["entry_px"]) - 1.0, "hold_days": int((d.loc[len(d) - 1, "date"] - pos_entry["entry_date"]).days), "status": "open"})
    for t in trades:
        t.setdefault("status", "closed" if t.get("exit_date") is not None else "open")

    eqdf = pd.DataFrame(equity)
    nav = eqdf["equity"].astype(float)
    years = max((eqdf["date"].iloc[-1] - eqdf["date"].iloc[0]).days / 365.25, 1e-9)
    final = float(nav.iloc[-1])
    cagr = final ** (1 / years) - 1.0 if final > 0 else -1.0
    peak = nav.cummax()
    mdd = float((nav / peak - 1.0).min())
    rets = nav.pct_change().dropna()
    vol = float(rets.std()) if len(rets) > 5 else np.nan
    sharpe = float(rets.mean() / vol * math.sqrt(365)) if vol and vol > 0 else np.nan
    calmar = (cagr / abs(mdd)) if mdd < 0 else np.nan
    closed = [t for t in trades if t.get("status") == "closed"]
    return {
        "ok": True,
        "buy_th": buy_th,
        "sell_th": sell_th,
        "final_mult": final,
        "cagr": cagr,
        "mdd": mdd,
        "sharpe": sharpe,
        "calmar": calmar,
        "n_closed": len(closed),
        "n_trades": len(trades),
        "time_in_market": float(eqdf["in_market"].mean()),
        "avg_trade_ret": float(np.mean([t["ret"] for t in closed])) if closed else np.nan,
        "equity": eqdf,
        "trades": trades,
    }


def buyhold(df: pd.DataFrame, start=None, end=None) -> Dict:
    d = df.copy()
    if start is not None:
        d = d[d["date"] >= pd.Timestamp(start)]
    if end is not None:
        d = d[d["date"] <= pd.Timestamp(end)]
    d = d.reset_index(drop=True)
    px0, px1 = float(d.iloc[0]["close"]), float(d.iloc[-1]["close"])
    nav = d["close"] / px0
    years = max((d["date"].iloc[-1] - d["date"].iloc[0]).days / 365.25, 1e-9)
    cagr = float(nav.iloc[-1]) ** (1 / years) - 1.0
    mdd = float((nav / nav.cummax() - 1.0).min())
    rets = nav.pct_change().dropna()
    vol = float(rets.std()) if len(rets) > 5 else np.nan
    sharpe = float(rets.mean() / vol * math.sqrt(365)) if vol and vol > 0 else np.nan
    return {"final_mult": float(nav.iloc[-1]), "cagr": cagr, "mdd": mdd, "sharpe": sharpe,
            "calmar": (cagr / abs(mdd)) if mdd < 0 else np.nan, "equity": pd.DataFrame({"date": d["date"], "equity": nav})}


def passes_gate(full: Dict, oos: Dict, bh_full: Dict, bh_oos: Dict) -> Tuple[bool, str]:
    if not full.get("ok") or not oos.get("ok"):
        return False, "sim_failed"
    if full["n_closed"] < 4:
        return False, "too_few_trades"
    # full-sample edge
    cagr_ok = full["cagr"] > bh_full["cagr"]
    calmar_ok = (full["calmar"] > bh_full["calmar"]) and (full["cagr"] >= 0.8 * bh_full["cagr"])
    if not (cagr_ok or calmar_ok):
        return False, "full_sample_not_better"
    if oos["final_mult"] <= 1.0:
        return False, "oos_lost_money"
    oos_edge = (oos["cagr"] > bh_oos["cagr"]) or (oos["calmar"] > bh_oos["calmar"])
    if not oos_edge:
        return False, "oos_not_better_than_bh"
    return True, "PASS"


HORIZONS = (1, 3, 5, 7, 14, 21, 30, 60, 90)


def _fwd_stats(rets: np.ndarray) -> Dict[str, float]:
    r = np.asarray(rets, dtype=float)
    r = r[np.isfinite(r)]
    if len(r) == 0:
        return {"n": 0, "mean": np.nan, "median": np.nan, "max": np.nan, "min": np.nan, "hit_rate": np.nan}
    return {
        "n": int(len(r)),
        "mean": float(np.mean(r)),
        "median": float(np.median(r)),
        "max": float(np.max(r)),
        "min": float(np.min(r)),
        "hit_rate": float(np.mean(r > 0)),
    }


def event_study_after_fng(df: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Forward BTC returns after exact F&G prints 1..8 and first-touch ≤k episodes.

    Causal: signal day t uses close[t] as entry reference → return to close[t+h].
    (Same lag spirit as the rule study; no look-ahead into t for the F&G print.)
    """
    d = df.reset_index(drop=True)
    close = d["close"].astype(float).values
    fng = d["fng"].astype(int).values
    n = len(d)
    # unconditional baselines per horizon
    unc_rows = []
    for h in HORIZONS:
        rets = close[h:] / close[:-h] - 1.0 if n > h else np.array([])
        st = _fwd_stats(rets)
        unc_rows.append({"kind": "unconditional", "fng_level": -1, "horizon_d": h, **st})
    unc = pd.DataFrame(unc_rows)

    exact_rows = []
    for level in range(1, 9):
        idxs = np.where(fng == level)[0]
        for h in HORIZONS:
            rets = []
            for i in idxs:
                j = i + h
                if j < n and close[i] > 0:
                    rets.append(close[j] / close[i] - 1.0)
            st = _fwd_stats(np.array(rets, dtype=float))
            baseline = float(unc.loc[unc.horizon_d == h, "mean"].iloc[0]) if len(unc) else np.nan
            exact_rows.append(
                {
                    "kind": "exact_fng",
                    "fng_level": level,
                    "horizon_d": h,
                    **st,
                    "mean_minus_unc": (st["mean"] - baseline) if np.isfinite(st["mean"]) else np.nan,
                }
            )
    exact = pd.DataFrame(exact_rows)

    # First day in a run where fng <= k (edge into extreme fear)
    first_touch_rows = []
    for k in range(1, 9):
        le = fng <= k
        first = np.zeros(n, dtype=bool)
        for i in range(n):
            if le[i] and (i == 0 or not le[i - 1]):
                first[i] = True
        idxs = np.where(first)[0]
        for h in HORIZONS:
            rets = []
            for i in idxs:
                j = i + h
                if j < n and close[i] > 0:
                    rets.append(close[j] / close[i] - 1.0)
            st = _fwd_stats(np.array(rets, dtype=float))
            baseline = float(unc.loc[unc.horizon_d == h, "mean"].iloc[0]) if len(unc) else np.nan
            first_touch_rows.append(
                {
                    "kind": "first_touch_le",
                    "fng_level": k,
                    "horizon_d": h,
                    **st,
                    "mean_minus_unc": (st["mean"] - baseline) if np.isfinite(st["mean"]) else np.nan,
                }
            )
    first_touch = pd.DataFrame(first_touch_rows)
    return exact, first_touch, unc


def _sim_row(df, b, s, bh_full, bh_oos) -> Tuple[Dict, Optional[Dict], Optional[Dict]]:
    full = simulate_rule(df, b, s)
    oos = simulate_rule(df, b, s, start=OOS_START)
    is_ = simulate_rule(df, b, s, end=OOS_START - pd.Timedelta(days=1))
    ok, reason = passes_gate(full, oos, bh_full, bh_oos)
    row = {
        "buy_th": b,
        "sell_th": s,
        "gate": reason,
        "pass": ok,
        "cagr": full["cagr"],
        "mdd": full["mdd"],
        "calmar": full["calmar"],
        "sharpe": full["sharpe"],
        "final_mult": full["final_mult"],
        "n_closed": full["n_closed"],
        "time_in_market": full["time_in_market"],
        "avg_trade_ret": full["avg_trade_ret"],
        "oos_cagr": oos["cagr"],
        "oos_mdd": oos["mdd"],
        "oos_calmar": oos["calmar"],
        "oos_final_mult": oos["final_mult"],
        "is_cagr": is_["cagr"],
        "bh_cagr": bh_full["cagr"],
        "bh_calmar": bh_full["calmar"],
        "bh_oos_cagr": bh_oos["cagr"],
    }
    return row, full, oos


def run() -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    CHARTS.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")

    if not HIST.exists():
        raise FileNotFoundError(HIST)
    df = load_history(HIST)
    _progress(f"loaded {len(df)} days {df.date.iloc[0].date()}→{df.date.iloc[-1].date()}")
    _progress(f"F&G range {int(df.fng.min())}–{int(df.fng.max())}; counts 1..8: "
              + ", ".join(f"{k}={int((df.fng==k).sum())}" for k in range(1, 9)))

    bh_full = buyhold(df)
    bh_oos = buyhold(df, start=OOS_START)

    # Dense grid: buy ≤1..25, sell ≥40..100 (includes buy<6→5 with sell 50 and 100)
    buy_grid = list(range(1, 26))  # 1..25
    sell_grid = sorted(set(list(range(40, 101, 5)) + [50, 55, 75, 85, 95, 100]))
    rows = []
    best_pass = None
    best_any = None
    spotlight = []  # user-named pairs

    n_pairs = 0
    for b in buy_grid:
        for s in sell_grid:
            if s <= b:
                continue  # need sell above buy; allow tight gaps (e.g. buy5/sell50)
            n_pairs += 1
            row, full, oos = _sim_row(df, b, s, bh_full, bh_oos)
            rows.append(row)
            score = (full["calmar"] if np.isfinite(full["calmar"]) else -9) + 0.5 * (
                full["cagr"] if np.isfinite(full["cagr"]) else -9
            )
            if best_any is None or score > best_any[0]:
                best_any = (score, row, full, oos)
            if row["pass"] and (best_pass is None or score > best_pass[0]):
                best_pass = (score, row, full, oos)
            if (b, s) in {(5, 50), (5, 100), (6, 50), (6, 100), (5, 60), (10, 60)}:
                spotlight.append(row)

    _progress(f"swept {n_pairs} buy/sell pairs")

    summary = (
        pd.DataFrame(rows)
        .sort_values(["pass", "calmar", "cagr"], ascending=[False, False, False])
        .reset_index(drop=True)
    )
    summary.to_csv(OUT / "threshold_grid.csv", index=False)
    pd.DataFrame(spotlight).to_csv(OUT / "spotlight_pairs.csv", index=False)

    # Event study: avg/max rise after F&G = 1..8
    exact, first_touch, unc = event_study_after_fng(df)
    exact.to_csv(OUT / "event_exact_fng.csv", index=False)
    first_touch.to_csv(OUT / "event_first_touch_le.csv", index=False)
    unc.to_csv(OUT / "event_unconditional.csv", index=False)
    event_all = pd.concat([exact, first_touch, unc], ignore_index=True)
    event_all.to_csv(OUT / "event_study_all.csv", index=False)

    # Best horizons for edge vs unconditional (exact print, n>=5)
    edge = exact[(exact["n"] >= 5) & np.isfinite(exact["mean_minus_unc"])].copy()
    edge = edge.sort_values("mean_minus_unc", ascending=False)
    edge.to_csv(OUT / "event_edge_ranked.csv", index=False)

    chosen = best_pass if best_pass is not None else best_any
    score, crow, full, oos = chosen
    daemon_ok = bool(best_pass is not None)
    n_pass = int(summary["pass"].sum())

    # persist best equity/trades
    full["equity"].to_csv(OUT / "best_equity.csv", index=False)
    pd.DataFrame(full["trades"]).to_csv(OUT / "best_trades.csv", index=False)
    rule = {
        "buy_th": int(crow["buy_th"]),
        "sell_th": int(crow["sell_th"]),
        "daemon_ok": daemon_ok,
        "gate": crow["gate"],
        "n_pairs_swept": n_pairs,
        "n_pass": n_pass,
        "metrics": {k: crow[k] for k in crow},
    }
    (OUT / "BEST_RULE.json").write_text(json.dumps(rule, indent=2, default=str), encoding="utf-8")

    # charts
    fig, ax = plt.subplots(figsize=(11.5, 5.5))
    eq = full["equity"]
    ax.plot(eq["date"], eq["equity"], label=f"F&G buy≤{crow['buy_th']} sell≥{crow['sell_th']}", lw=1.3)
    bh = bh_full["equity"]
    ax.plot(bh["date"], bh["equity"], label="BTC B&H", lw=1.0, alpha=0.8)
    ax.set_yscale("log")
    ax.set_title("BTC Fear&Greed timing vs buy&hold")
    ax.legend()
    ax.grid(True, alpha=0.25)
    fig.tight_layout()
    fig.savefig(CHARTS / "equity.png", dpi=140)
    plt.close(fig)

    piv = summary.pivot_table(index="buy_th", columns="sell_th", values="calmar")
    fig, ax = plt.subplots(figsize=(12, 7))
    im = ax.imshow(piv.values, aspect="auto", origin="lower", cmap="RdYlGn")
    ax.set_xticks(range(len(piv.columns)))
    ax.set_xticklabels([int(c) for c in piv.columns], rotation=90, fontsize=7)
    ax.set_yticks(range(len(piv.index)))
    ax.set_yticklabels([int(i) for i in piv.index], fontsize=7)
    ax.set_xlabel("sell_th")
    ax.set_ylabel("buy_th")
    ax.set_title(f"Calmar heatmap ({n_pairs} pairs)")
    fig.colorbar(im, ax=ax, fraction=0.046)
    fig.tight_layout()
    fig.savefig(CHARTS / "calmar_heatmap.png", dpi=140)
    plt.close(fig)

    # Event chart: mean 30d forward by exact F&G 1..8 vs unconditional
    sub = exact[exact.horizon_d == 30].sort_values("fng_level")
    unc30 = float(unc.loc[unc.horizon_d == 30, "mean"].iloc[0])
    fig, ax = plt.subplots(figsize=(8, 4.5))
    ax.bar(sub["fng_level"].astype(int), 100 * sub["mean"], color="#4C78A8", label="mean 30d after exact F&G")
    ax.axhline(100 * unc30, color="black", ls="--", lw=1, label=f"unconditional 30d ({100*unc30:.1f}%)")
    ax.set_xlabel("Exact F&G print")
    ax.set_ylabel("Mean forward return (%)")
    ax.set_title("30d BTC return after F&G = 1..8")
    ax.legend(fontsize=8)
    ax.grid(True, axis="y", alpha=0.25)
    fig.tight_layout()
    fig.savefig(CHARTS / "event_30d_exact.png", dpi=140)
    plt.close(fig)

    # heat: exact level × horizon mean_minus_unc
    piv_e = exact.pivot_table(index="fng_level", columns="horizon_d", values="mean_minus_unc")
    fig, ax = plt.subplots(figsize=(10, 4.5))
    im = ax.imshow(piv_e.values, aspect="auto", origin="lower", cmap="RdYlGn", vmin=-0.15, vmax=0.15)
    ax.set_xticks(range(len(piv_e.columns)))
    ax.set_xticklabels(list(piv_e.columns))
    ax.set_yticks(range(len(piv_e.index)))
    ax.set_yticklabels(list(piv_e.index))
    ax.set_xlabel("horizon (days)")
    ax.set_ylabel("exact F&G")
    ax.set_title("Mean forward ret − unconditional")
    fig.colorbar(im, ax=ax, fraction=0.046)
    fig.tight_layout()
    fig.savefig(CHARTS / "event_edge_heatmap.png", dpi=140)
    plt.close(fig)

    if daemon_ok:
        stance = (
            f"PASS — daemon authorized. Best rule buy F&G≤{crow['buy_th']} / sell F&G≥{crow['sell_th']}: "
            f"CAGR {100*crow['cagr']:.1f}% vs B&H {100*bh_full['cagr']:.1f}%, "
            f"MDD {100*crow['mdd']:.1f}% vs {100*bh_full['mdd']:.1f}%, "
            f"final ×{crow['final_mult']:.2f}, OOS CAGR {100*crow['oos_cagr']:.1f}%."
        )
    else:
        stance = (
            f"REJECT daemon — {n_pass}/{n_pairs} pairs passed gate. "
            f"Best exploratory buy≤{crow['buy_th']} sell≥{crow['sell_th']}: "
            f"CAGR {100*crow['cagr']:.1f}% (B&H {100*bh_full['cagr']:.1f}%), gate={crow['gate']}."
        )

    # Spotlight lines for email
    spot_lines = []
    for r in sorted(spotlight, key=lambda x: (x["buy_th"], x["sell_th"])):
        spot_lines.append(
            f"  buy≤{r['buy_th']} sell≥{r['sell_th']}: CAGR {100*r['cagr']:.1f}% MDD {100*r['mdd']:.1f}% "
            f"Calmar {r['calmar']:.2f} OOS {100*r['oos_cagr']:.1f}% n={int(r['n_closed'])} gate={r['gate']}"
        )

    # Top event edges (30d and 60d)
    ev_lines = []
    for h in (14, 30, 60, 90):
        chunk = exact[(exact.horizon_d == h) & (exact.n >= 3)].sort_values("mean", ascending=False)
        if chunk.empty:
            continue
        ev_lines.append(f"### Exact F&G print → {h}d forward")
        ev_lines.append("")
        ev_lines.append("| F&G | n | mean | median | max | hit% | vs unc |")
        ev_lines.append("|---:|---:|---:|---:|---:|---:|---:|")
        for _, r in chunk.iterrows():
            ev_lines.append(
                f"| {int(r.fng_level)} | {int(r.n)} | {100*r['mean']:.1f}% | {100*r['median']:.1f}% | "
                f"{100*r['max']:.1f}% | {100*r['hit_rate']:.0f}% | {100*r['mean_minus_unc']:+.1f}pp |"
            )
        ev_lines.append("")

    ft_lines = []
    for h in (30, 60):
        chunk = first_touch[(first_touch.horizon_d == h) & (first_touch.n >= 3)].sort_values("mean", ascending=False)
        ft_lines.append(f"### First touch F&G≤k → {h}d")
        ft_lines.append("")
        ft_lines.append("| ≤k | n | mean | median | max | hit% | vs unc |")
        ft_lines.append("|---:|---:|---:|---:|---:|---:|---:|")
        for _, r in chunk.iterrows():
            ft_lines.append(
                f"| {int(r.fng_level)} | {int(r.n)} | {100*r['mean']:.1f}% | {100*r['median']:.1f}% | "
                f"{100*r['max']:.1f}% | {100*r['hit_rate']:.0f}% | {100*r['mean_minus_unc']:+.1f}pp |"
            )
        ft_lines.append("")

    lines = [
        "# BTC Fear & Greed timing study (dense + event)",
        "",
        f"History: `{HIST.relative_to(REPO)}` ({len(df)} sessions).",
        "Causal lag: F&G[t] → trade at close[t+1].",
        f"Grid: buy_th 1..25 × sell_th {{{', '.join(str(x) for x in sell_grid)}}} = **{n_pairs}** pairs.",
        "",
        "## Gate",
        "",
        "- Full-sample CAGR > B&H **or** Calmar > B&H with CAGR ≥ 0.8×B&H",
        "- OOS from 2023-01-01: final multiple > 1 and beat B&H OOS CAGR or Calmar",
        "- ≥ 4 closed round-trips",
        "",
        "## Stance",
        "",
        f"- {stance}",
        "",
        "## Spotlight (incl. buy≤5 / sell≥50 and sell≥100)",
        "",
        "| buy | sell | CAGR | MDD | Calmar | OOS CAGR | n | gate |",
        "|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in sorted(spotlight, key=lambda x: (x["buy_th"], x["sell_th"])):
        lines.append(
            f"| {int(r['buy_th'])} | {int(r['sell_th'])} | {100*r['cagr']:.1f}% | {100*r['mdd']:.1f}% | "
            f"{r['calmar']:.2f} | {100*r['oos_cagr']:.1f}% | {int(r['n_closed'])} | {r['gate']} |"
        )
    lines += [
        "",
        "## Best rule metrics",
        "",
        "| | Rule | BTC B&H |",
        "|---|---:|---:|",
        f"| CAGR | {100*crow['cagr']:.1f}% | {100*bh_full['cagr']:.1f}% |",
        f"| MDD | {100*crow['mdd']:.1f}% | {100*bh_full['mdd']:.1f}% |",
        f"| Calmar | {crow['calmar']:.2f} | {bh_full['calmar']:.2f} |",
        f"| Final × | {crow['final_mult']:.2f} | {bh_full['final_mult']:.2f} |",
        f"| OOS CAGR | {100*crow['oos_cagr']:.1f}% | {100*bh_oos['cagr']:.1f}% |",
        f"| Closed trades | {int(crow['n_closed'])} | — |",
        f"| Time in market | {100*crow['time_in_market']:.0f}% | 100% |",
        "",
        "## Top 15 by Calmar",
        "",
        "| buy | sell | pass | CAGR | MDD | Calmar | OOS CAGR | n | gate |",
        "|---:|---:|---|---:|---:|---:|---:|---:|---|",
    ]
    for _, r in summary.head(15).iterrows():
        lines.append(
            f"| {int(r.buy_th)} | {int(r.sell_th)} | {bool(r['pass'])} | {100*r.cagr:.1f}% | {100*r.mdd:.1f}% | "
            f"{r.calmar:.2f} | {100*r.oos_cagr:.1f}% | {int(r.n_closed)} | {r.gate} |"
        )
    lines += ["", "## Event study — avg / max rise after F&G 1..8", ""]
    lines += ev_lines
    lines += ["## First-touch into ≤k", ""]
    lines += ft_lines
    top_edge = edge.head(8)
    if len(top_edge):
        lines += [
            "## Largest mean edges vs unconditional (exact print, n≥5)",
            "",
            "| F&G | h | n | mean | vs unc | max |",
            "|---:|---:|---:|---:|---:|---:|",
        ]
        for _, r in top_edge.iterrows():
            lines.append(
                f"| {int(r.fng_level)} | {int(r.horizon_d)} | {int(r.n)} | {100*r['mean']:.1f}% | "
                f"{100*r['mean_minus_unc']:+.1f}pp | {100*r['max']:.1f}% |"
            )
    (OUT / "SUMMARY.md").write_text("\n".join(lines), encoding="utf-8")

    spot_txt = "\n".join(spot_lines) if spot_lines else "(none)"
    edge_txt = ""
    if len(edge):
        r0 = edge.iloc[0]
        edge_txt = (
            f"Best exact-print edge: F&G={int(r0.fng_level)} @ {int(r0.horizon_d)}d "
            f"mean {100*r0['mean']:.1f}% ({100*r0['mean_minus_unc']:+.1f}pp vs unc), "
            f"max {100*r0['max']:.1f}%, n={int(r0.n)}"
        )
    body = f"""BTC Fear & Greed dense sweep + event study
Hub: live/state/btc_fear_greed_timing/
History: {HIST}
Pairs swept: {n_pairs} | passed gate: {n_pass}

{stance}

Spotlight:
{spot_txt}

Best exploratory: buy≤{crow['buy_th']} sell≥{crow['sell_th']}
CAGR {100*crow['cagr']:.1f}% (B&H {100*bh_full['cagr']:.1f}%)
MDD {100*crow['mdd']:.1f}% (B&H {100*bh_full['mdd']:.1f}%)
Final ×{crow['final_mult']:.2f} | OOS CAGR {100*crow['oos_cagr']:.1f}% | closed {int(crow['n_closed'])}
daemon_ok={daemon_ok}

{edge_txt}
"""
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    html = f"""<!doctype html><html><body>
    <h2>BTC Fear &amp; Greed — dense + event</h2>
    <p>{html_lib.escape(stance)}</p>
    <p>Swept <b>{n_pairs}</b> pairs; gate passes: <b>{n_pass}</b>. Best: buy≤{int(crow['buy_th'])} / sell≥{int(crow['sell_th'])}</p>
    <pre>{html_lib.escape(spot_txt)}</pre>
    <p>{html_lib.escape(edge_txt)}</p>
    <ul>
      <li>CAGR {100*crow['cagr']:.1f}% vs B&H {100*bh_full['cagr']:.1f}%</li>
      <li>MDD {100*crow['mdd']:.1f}% vs {100*bh_full['mdd']:.1f}%</li>
      <li>daemon_ok=<b>{daemon_ok}</b></li>
    </ul>
    </body></html>"""
    (OUT / "EMAIL.html").write_text(html, encoding="utf-8")
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps(
            {
                "ok": True,
                "daemon_ok": daemon_ok,
                "n_pairs": n_pairs,
                "n_pass": n_pass,
                "best": crow,
                "spotlight": spotlight,
                "stance": stance,
                "best_event_edge": edge.iloc[0].to_dict() if len(edge) else None,
            },
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    return {
        "summary": summary,
        "body": body,
        "html": html,
        "daemon_ok": daemon_ok,
        "best": crow,
        "stance": stance,
        "bh_full": bh_full,
        "full_sim": full,
        "n_pairs": n_pairs,
        "n_pass": n_pass,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args()
    email = (args.email or not args.no_email) and not args.no_email
    run_id = begin_run(run_class="backtest", variant_slug="btc_fear_greed_timing", instrument="BTCUSD",
                       hub_path=str(OUT), engine="fng_threshold_sweep")
    try:
        payload = run()
        b = payload["best"]
        complete_run(run_id, net_usd=None, sharpe=float(b["sharpe"]) if np.isfinite(b["sharpe"]) else None,
                     calmar=float(b["calmar"]) if np.isfinite(b["calmar"]) else None, meta={"daemon_ok": payload["daemon_ok"], "stance": payload["stance"]})
        if email:
            atts = [
                CHARTS / "equity.png",
                CHARTS / "calmar_heatmap.png",
                CHARTS / "event_30d_exact.png",
                CHARTS / "event_edge_heatmap.png",
            ]
            rid = send_email(
                subject=f"potions: BTC F&G dense+event — {'PASS' if payload['daemon_ok'] else 'REJECT'}",
                body=payload["body"],
                html=payload["html"],
                to=args.to,
                attachments=[p for p in atts if p.exists()],
            )
            _progress(f"email sent: {rid}")
        _progress("done")
    except Exception:
        err = traceback.format_exc()
        _progress(err)
        try:
            fail_run(run_id, notes=err[-4000:])
        except Exception:
            pass
        try:
            send_email(subject="potions: BTC F&G timing FAILED", body=err[-4000:], to=args.to)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
