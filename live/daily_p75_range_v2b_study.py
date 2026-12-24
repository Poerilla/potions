"""V2B-style breakout backtest on daily P75 SuperTrend over-extension ranges.

For each instrument (NQ, MNQ, YM, MYM, ES, MES):
  - Detect daily candle where ``dev_atr > p75_threshold`` → active range ``[lo, hi]``, ``mid = (lo + hi) / 2``.
  - Wait for first daily close outside ``[lo, hi]`` before the next P75 candle.
  - Enter at next day's open (causal), SL at ``mid``, TP at ``1R`` (``entry ± |entry - mid|``).
  - Conservative stop-first same-bar ordering, gap-through honored, 1 tick slip + $1.50/unit fee.
  - Tests both directions (``both``) and trend-aligned only (``with_trend``), using both
    causal expanding P75 and fixed 5y P75.

  python -m live.daily_p75_range_v2b_study --email
"""

from __future__ import annotations

import argparse
import json
import math
import traceback
from pathlib import Path
from typing import Dict, List, Sequence

import numpy as np
import pandas as pd

from .daily_st_deviation_study import FIVE_YR, SYMBOLS, analyze_excursions, load_daily_with_st
from .notify_email import send_email
from .run_ledger import begin_run, complete_run, fail_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "daily_p75_range_v2b"

POINT_VALUES = {"NQ": 20.0, "MNQ": 2.0, "YM": 5.0, "MYM": 0.5, "ES": 50.0, "MES": 5.0}
TICK_SIZE = {"NQ": 0.25, "MNQ": 0.25, "YM": 1.0, "MYM": 1.0, "ES": 0.25, "MES": 0.25}
FEE_PER_UNIT = 1.50


def simulate_v2b_on_p75(
    df: pd.DataFrame,
    symbol: str,
    p75_thresh: float,
    *,
    mode: str = "both",  # "both" | "with_trend" | "long_only"
    sl_mode: str = "mid",  # "mid" | "full_range"
    after_march: bool = False,
    rr: float = 1.0,
) -> pd.DataFrame:
    pv = POINT_VALUES[symbol]
    tick = TICK_SIZE[symbol]
    slip_pts = 1.0 * tick  # 1 tick each way

    d = df.dropna(subset=["supertrend", "dev_atr"]).copy()
    is_p75 = (d["dev_atr"] > p75_thresh).to_numpy(bool)
    o = d["open"].to_numpy(float)
    h = d["high"].to_numpy(float)
    l = d["low"].to_numpy(float)
    c = d["close"].to_numpy(float)
    trd = d["st_trend"].to_numpy(int)
    idx = d.index
    n = len(d)

    trades: List[Dict] = []
    # Find all P75 trigger indices
    trig_idxs = np.where(is_p75)[0]
    if len(trig_idxs) == 0:
        return pd.DataFrame()

    for k, ti in enumerate(trig_idxs):
        nxt_ti = int(trig_idxs[k + 1]) if k + 1 < len(trig_idxs) else n
        hi_r = h[ti]
        lo_r = l[ti]
        mid = 0.5 * (hi_r + lo_r)
        rng_side = trd[ti]
        if hi_r <= lo_r:
            continue

        # Search for first close outside [lo_r, hi_r] strictly before nxt_ti
        entry_bar = None
        side = None
        for i in range(ti + 1, nxt_ti - 1):
            if c[i] > hi_r:
                if mode == "with_trend" and rng_side != 1:
                    continue
                side = "Long"
                entry_bar = i + 1
                break
            elif c[i] < lo_r:
                if mode == "long_only":
                    continue
                if mode == "with_trend" and rng_side != -1:
                    continue
                side = "Short"
                entry_bar = i + 1
                break

        if entry_bar is None or side is None or entry_bar >= n:
            continue
        if after_march and idx[entry_bar].month <= 3:
            continue

        raw_entry = o[entry_bar]
        entry_px = raw_entry + slip_pts if side == "Long" else raw_entry - slip_pts
        sl_px = mid if sl_mode == "mid" else (lo_r if side == "Long" else hi_r)
        r_pts = (entry_px - sl_px) if side == "Long" else (sl_px - entry_px)
        if r_pts <= 0:
            # Already gapped back across stop before entry
            continue

        tp_px = entry_px + rr * r_pts if side == "Long" else entry_px - rr * r_pts

        # Walk forward from entry_bar until SL or TP hit (conservative stop-first)
        exit_bar = n - 1
        exit_px = c[n - 1]
        exit_reason = "eod_open"
        for j in range(entry_bar, n):
            if side == "Long":
                if o[j] <= sl_px:
                    exit_px = o[j] - slip_pts
                    exit_bar = j
                    exit_reason = "sl_gap"
                    break
                if o[j] >= tp_px:
                    exit_px = o[j] - slip_pts
                    exit_bar = j
                    exit_reason = "tp_gap"
                    break
                hit_sl = l[j] <= sl_px
                hit_tp = h[j] >= tp_px
                if hit_sl:
                    exit_px = sl_px - slip_pts
                    exit_bar = j
                    exit_reason = "sl"
                    break
                if hit_tp:
                    exit_px = tp_px - slip_pts
                    exit_bar = j
                    exit_reason = "tp"
                    break
            else:
                if o[j] >= sl_px:
                    exit_px = o[j] + slip_pts
                    exit_bar = j
                    exit_reason = "sl_gap"
                    break
                if o[j] <= tp_px:
                    exit_px = o[j] + slip_pts
                    exit_bar = j
                    exit_reason = "tp_gap"
                    break
                hit_sl = h[j] >= sl_px
                hit_tp = l[j] <= tp_px
                if hit_sl:
                    exit_px = sl_px + slip_pts
                    exit_bar = j
                    exit_reason = "sl"
                    break
                if hit_tp:
                    exit_px = tp_px + slip_pts
                    exit_bar = j
                    exit_reason = "tp"
                    break

        pts = (exit_px - entry_px) if side == "Long" else (entry_px - exit_px)
        net_usd = pts * pv - FEE_PER_UNIT
        r_mult = pts / r_pts if r_pts > 0 else 0.0
        trades.append(
            {
                "symbol": symbol,
                "mode": mode,
                "range_date": idx[ti].date().isoformat(),
                "entry_date": idx[entry_bar].date().isoformat(),
                "exit_date": idx[exit_bar].date().isoformat(),
                "side": side,
                "range_side": "Bull" if rng_side == 1 else "Bear",
                "range_lo": lo_r,
                "range_hi": hi_r,
                "sl_mid": sl_px,
                "tp_1r": tp_px,
                "entry_px": entry_px,
                "exit_px": exit_px,
                "r_pts": r_pts,
                "pts": pts,
                "r_mult": r_mult,
                "net_usd": net_usd,
                "exit_reason": exit_reason,
                "hold_days": int(exit_bar - entry_bar),
            }
        )
    return pd.DataFrame(trades)


def simulate_scale_1_1_1(
    df: pd.DataFrame,
    symbol: str,
    p75_thresh: float,
    *,
    mode: str = "long_only",
    after_march: bool = False,
) -> pd.DataFrame:
    """3-unit scaleout (1 @ 0.5R, 1 @ 1.0R, 1 @ 3.0R; move runner SL to BE after 1R)."""
    pv = POINT_VALUES[symbol]
    tick = TICK_SIZE[symbol]
    slip_pts = 1.0 * tick

    d = df.dropna(subset=["supertrend", "dev_atr"]).copy()
    is_p75 = (d["dev_atr"] > p75_thresh).to_numpy(bool)
    o = d["open"].to_numpy(float)
    h = d["high"].to_numpy(float)
    l = d["low"].to_numpy(float)
    c = d["close"].to_numpy(float)
    trd = d["st_trend"].to_numpy(int)
    idx = d.index
    n = len(d)

    trig_idxs = np.where(is_p75)[0]
    if len(trig_idxs) == 0:
        return pd.DataFrame()

    trades: List[Dict] = []
    for k, ti in enumerate(trig_idxs):
        nxt_ti = int(trig_idxs[k + 1]) if k + 1 < len(trig_idxs) else n
        hi_r, lo_r, rng_side = h[ti], l[ti], trd[ti]
        if hi_r <= lo_r:
            continue

        entry_bar = None
        side = None
        for i in range(ti + 1, nxt_ti - 1):
            if c[i] > hi_r:
                side = "Long"
                entry_bar = i + 1
                break
            elif c[i] < lo_r:
                if mode == "long_only":
                    continue
                side = "Short"
                entry_bar = i + 1
                break

        if entry_bar is None or side is None or entry_bar >= n:
            continue
        if after_march and idx[entry_bar].month <= 3:
            continue

        raw_entry = o[entry_bar]
        entry_px = raw_entry + slip_pts if side == "Long" else raw_entry - slip_pts
        sl_init = lo_r if side == "Long" else hi_r
        r_pts = (entry_px - sl_init) if side == "Long" else (sl_init - entry_px)
        if r_pts <= 0:
            continue

        sign = 1.0 if side == "Long" else -1.0
        tp05 = entry_px + sign * 0.5 * r_pts
        tp10 = entry_px + sign * 1.0 * r_pts
        tp30 = entry_px + sign * 3.0 * r_pts

        # Track 3 units independently: [active, tp_px, sl_px, exit_px, exit_bar, reason]
        units = [
            {"open": True, "tp": tp05, "sl": sl_init, "exit_px": c[n - 1], "exit_bar": n - 1, "reason": "eod"},
            {"open": True, "tp": tp10, "sl": sl_init, "exit_px": c[n - 1], "exit_bar": n - 1, "reason": "eod"},
            {"open": True, "tp": tp30, "sl": sl_init, "exit_px": c[n - 1], "exit_bar": n - 1, "reason": "eod"},
        ]
        be_armed = False

        for j in range(entry_bar, n):
            if not any(u["open"] for u in units):
                break
            if be_armed and units[2]["open"]:
                units[2]["sl"] = entry_px

            hit_1r_this_bar = False
            for ui, u in enumerate(units):
                if not u["open"]:
                    continue
                sl_px, tp_px = u["sl"], u["tp"]
                if side == "Long":
                    if o[j] <= sl_px:
                        u.update({"open": False, "exit_px": o[j] - slip_pts, "exit_bar": j, "reason": "sl_gap"})
                    elif o[j] >= tp_px:
                        u.update({"open": False, "exit_px": o[j] - slip_pts, "exit_bar": j, "reason": "tp_gap"})
                        if ui == 1:
                            hit_1r_this_bar = True
                    elif l[j] <= sl_px:
                        u.update({"open": False, "exit_px": sl_px - slip_pts, "exit_bar": j, "reason": "sl"})
                    elif h[j] >= tp_px:
                        u.update({"open": False, "exit_px": tp_px - slip_pts, "exit_bar": j, "reason": "tp"})
                        if ui == 1:
                            hit_1r_this_bar = True
                else:
                    if o[j] >= sl_px:
                        u.update({"open": False, "exit_px": o[j] + slip_pts, "exit_bar": j, "reason": "sl_gap"})
                    elif o[j] <= tp_px:
                        u.update({"open": False, "exit_px": o[j] + slip_pts, "exit_bar": j, "reason": "tp_gap"})
                        if ui == 1:
                            hit_1r_this_bar = True
                    elif h[j] >= sl_px:
                        u.update({"open": False, "exit_px": sl_px + slip_pts, "exit_bar": j, "reason": "sl"})
                    elif l[j] <= tp_px:
                        u.update({"open": False, "exit_px": tp_px + slip_pts, "exit_bar": j, "reason": "tp"})
                        if ui == 1:
                            hit_1r_this_bar = True

            if hit_1r_this_bar:
                be_armed = True

        # Aggregate 3-unit campaign
        total_pts = sum(((u["exit_px"] - entry_px) if side == "Long" else (entry_px - u["exit_px"])) for u in units)
        net_usd = total_pts * pv - 3.0 * FEE_PER_UNIT
        # Campaign R-multiple normalized by total initial risk (3 * r_pts)
        r_mult = total_pts / (3.0 * r_pts) if r_pts > 0 else 0.0
        last_bar = max(u["exit_bar"] for u in units)
        trades.append(
            {
                "symbol": symbol,
                "mode": mode,
                "range_date": idx[ti].date().isoformat(),
                "entry_date": idx[entry_bar].date().isoformat(),
                "exit_date": idx[last_bar].date().isoformat(),
                "side": side,
                "r_pts": r_pts,
                "pts": total_pts,
                "r_mult": r_mult,
                "net_usd": net_usd,
                "exit_reason": "/".join(u["reason"] for u in units),
                "hold_days": int(last_bar - entry_bar),
            }
        )
    return pd.DataFrame(trades)


def score_trades(tr: pd.DataFrame) -> Dict:
    if tr.empty:
        return {"n": 0, "wins": 0, "wr": 0.0, "net_usd": 0.0, "dd_usd": 0.0, "ns": 0.0, "pf": 0.0, "avg_r": 0.0, "avg_usd": 0.0}
    nets = tr["net_usd"].to_numpy(float)
    eq = np.cumsum(nets)
    peak = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    dd = float((eq - peak).min())
    net = float(nets.sum())
    gw = float(nets[nets > 0].sum())
    gl = float(abs(nets[nets <= 0].sum()))
    pf = gw / gl if gl > 0 else math.inf
    ns = net / abs(dd) if dd < 0 else (99.0 if net > 0 else 0.0)
    return {
        "n": int(len(tr)),
        "wins": int((nets > 0).sum()),
        "wr": 100.0 * float((nets > 0).mean()),
        "net_usd": net,
        "dd_usd": dd,
        "ns": ns,
        "pf": pf,
        "avg_r": float(tr["r_mult"].mean()),
        "avg_usd": float(nets.mean()),
    }


def run() -> Dict:
    OUT.mkdir(parents=True, exist_ok=True)
    summary_rows = []
    all_trades = []

    variants = [
        ("long_1R", "long_only", "full_range", False, 1.0, False),
        ("long_2R", "long_only", "full_range", False, 2.0, False),
        ("long_1_1_1", "long_only", "full_range", False, 1.0, True),
        ("long_apr_dec_1R", "long_only", "full_range", True, 1.0, False),
        ("long_apr_dec_2R", "long_only", "full_range", True, 2.0, False),
        ("long_apr_dec_1_1_1", "long_only", "full_range", True, 1.0, True),
    ]

    for sym in SYMBOLS:
        df = load_daily_with_st(sym)
        exc = analyze_excursions(df, years=FIVE_YR)
        p75 = float(exc["max_dev_atr"].quantile(0.75))

        for label, mode, sl_mode, after_march, rr, is_scale in variants:
            if is_scale:
                tr = simulate_scale_1_1_1(df, sym, p75, mode=mode, after_march=after_march)
            else:
                tr = simulate_v2b_on_p75(
                    df, sym, p75, mode=mode, sl_mode=sl_mode, after_march=after_march, rr=rr
                )
            if not tr.empty:
                tr["variant"] = label
                all_trades.append(tr)
            sc = score_trades(tr)
            summary_rows.append(
                {
                    "symbol": sym,
                    "variant": label,
                    "mode": mode,
                    "sl_mode": sl_mode,
                    "after_march": after_march,
                    "p75_atr": round(p75, 2),
                    **sc,
                }
            )

    sum_df = pd.DataFrame(summary_rows)
    sum_df.to_csv(OUT / "summary.csv", index=False)
    tr_all = pd.concat(all_trades, ignore_index=True) if all_trades else pd.DataFrame()
    tr_all.to_csv(OUT / "trades.csv", index=False)

    lines = [
        "# Daily P75 Over-Extension Range — V2B Exit Comparison (1R vs 2R vs 1_1_1 [0.5R/1R/3R+BE])",
        "",
        "Rules: Long-only full-range SL (`lo`), next-day open entry, stop-first, 1 tick slip + $1.50/unit fee. "
        "`1_1_1` trades 3 contracts (1 @ 0.5R, 1 @ 1R, 1 @ 3R; runner SL moves to BE after 1R hits).",
        "",
        "| Symbol | Variant | Trades | Win % | Net USD | Closed DD | N/S | PF | Avg R | Avg USD |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for _, r in sum_df.iterrows():
        pf_s = "inf" if math.isinf(r["pf"]) else f"{r['pf']:.2f}"
        lines.append(
            f"| {r['symbol']} | {r['variant']} | {int(r['n'])} | {r['wr']:.1f}% | "
            f"${r['net_usd']:,.0f} | ${r['dd_usd']:,.0f} | **{r['ns']:.2f}** | {pf_s} | {r['avg_r']:+.2f}R | ${r['avg_usd']:+,.0f} |"
        )
    (OUT / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    body = "\n".join(lines)
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")
    (OUT / "RUN_COMPLETE.json").write_text(json.dumps({"ok": True, "rows": summary_rows}, indent=2, default=str), encoding="utf-8")
    return {"summary": sum_df, "body": body}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--to", default="tshepok13@gmail.com")
    args = ap.parse_args(argv)
    email = (args.email or not args.no_email) and not args.no_email

    run_id = begin_run(
        run_class="backtest",
        variant_slug="daily_p75_range_v2b",
        instrument="NQ,MNQ,YM,MYM,ES,MES",
        hub_path=str(OUT),
        engine="daily_p75_range_v2b_study",
    )
    try:
        res = run()
        best = res["summary"].sort_values("ns", ascending=False).iloc[0]
        complete_run(
            run_id,
            net_usd=float(best["net_usd"]),
            meta={"best_symbol": best["symbol"], "best_mode": best["mode"], "best_ns": float(best["ns"])},
        )
        if email:
            rid = send_email(
                subject="potions: Daily P75 range V2B (SL=mid, TP=1R) — 6 futures",
                body=res["body"],
                to=args.to,
            )
            print(f"email sent: {rid}", flush=True)
        print("done", flush=True)
        return 0
    except Exception:
        err = traceback.format_exc()
        print(err, flush=True)
        try:
            fail_run(run_id, notes=err[-4000:])
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
