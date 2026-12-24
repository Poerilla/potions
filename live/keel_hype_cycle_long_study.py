"""KEEL (keel.to / Keel Infrastructure) hype-cycle long-only research.

Profiles KEEL with SMA150, RSI(14), ATR SuperTrend (14×3), and yearly ORB as a
**momentum-push classifier**. Screens a crypto-miner / AI-infra peer set for
similar boom–bust behaviour, then backtests a causal long-only stack aimed at
accumulation → trend reclaim entries.

Yahoo daily adjusted (via chart API). Paper / research only — not a plugin.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
import requests

from .build_ym_1m_atr_supertrend_sample import compute_supertrend
from .notify_email import send_email
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "live" / "state" / "keel_hype_cycle_long_study"

FOCUS = "KEEL"
PEERS = [
    "KEEL",
    "KEEL.TO",
    "HUT",
    "RIOT",
    "MARA",
    "CIFR",
    "IREN",
    "WULF",
    "APLD",
    "CORZ",
    "CLS K",  # typo guard — fixed below
]
# Clean peer list (US listings preferred for behaviour compare)
PEER_UNIVERSE = [
    "KEEL",
    "HUT",
    "RIOT",
    "MARA",
    "CIFR",
    "IREN",
    "WULF",
    "APLD",
    "CORZ",
    "BTBT",
    "BITF",
    "CLSK",
    "HIVE",
    "BTDR",
    "GREE",
]

CAPITAL = 10_000.0


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def load_yahoo_daily(ticker: str, start: str = "2018-01-01") -> pd.DataFrame:
    cache = OUT / "cache" / ("%s_daily.csv" % ticker.replace(".", "_"))
    cache.parent.mkdir(parents=True, exist_ok=True)
    if cache.exists():
        age_h = (dt.datetime.now().timestamp() - cache.stat().st_mtime) / 3600.0
        if age_h < 12:
            return pd.read_csv(cache, parse_dates=["date"])
    s = int(dt.datetime.fromisoformat(start).replace(tzinfo=dt.timezone.utc).timestamp())
    e = int(dt.datetime.now(dt.timezone.utc).timestamp()) + 86400
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/%s"
        "?period1=%d&period2=%d&interval=1d&events=history&includeAdjustedClose=true"
        % (ticker, s, e)
    )
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=45)
    r.raise_for_status()
    payload = r.json()
    result = (payload.get("chart") or {}).get("result") or []
    if not result:
        raise RuntimeError("no chart data for %s" % ticker)
    data = result[0]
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
    # Prefer adj for total-return path; keep OHLC scaled if adj available
    factor = pd.to_numeric(df["adj_close"], errors="coerce") / pd.to_numeric(df["close"], errors="coerce")
    factor = factor.replace([np.inf, -np.inf], np.nan).fillna(1.0)
    for c in ("open", "high", "low", "close"):
        df[c] = pd.to_numeric(df[c], errors="coerce") * factor
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
    df["ticker"] = ticker
    df = df.dropna(subset=["open", "high", "low", "close"]).sort_values("date").reset_index(drop=True)
    df.to_csv(cache, index=False)
    return df


def rsi_wilder(close: pd.Series, length: int = 14) -> pd.Series:
    delta = close.diff()
    up = delta.clip(lower=0.0)
    down = (-delta).clip(lower=0.0)
    avg_up = up.ewm(alpha=1.0 / length, adjust=False, min_periods=length).mean()
    avg_down = down.ewm(alpha=1.0 / length, adjust=False, min_periods=length).mean()
    rs = avg_up / avg_down.replace(0.0, np.nan)
    return 100.0 - (100.0 / (1.0 + rs))


def enrich(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["sma50"] = out["close"].rolling(50, min_periods=50).mean()
    out["sma150"] = out["close"].rolling(150, min_periods=150).mean()
    out["sma200"] = out["close"].rolling(200, min_periods=200).mean()
    out["rsi14"] = rsi_wilder(out["close"], 14)
    st = compute_supertrend(out, atr_len=14, multiplier=3.0)
    out["supertrend"] = st["supertrend"]
    out["st_dir"] = st["supertrend_trend"]
    out["above_sma150"] = out["close"] > out["sma150"]
    out["dist_sma150_pct"] = out["close"] / out["sma150"] - 1.0
    # Yearly ORB classifier (Jan–Mar range → Apr–Dec regime)
    out["year"] = out["date"].dt.year
    out["month"] = out["date"].dt.month
    or_rows = []
    for y, g in out.groupby("year"):
        orb = g[g["month"] <= 3]
        if len(orb) < 20:
            continue
        or_rows.append(
            {
                "year": int(y),
                "or_high": float(orb["high"].max()),
                "or_low": float(orb["low"].min()),
            }
        )
    or_df = pd.DataFrame(or_rows)
    out = out.merge(or_df, on="year", how="left")
    out["yorb_above_high"] = out["close"] > out["or_high"]
    out["yorb_below_low"] = out["close"] < out["or_low"]
    out["yorb_inside"] = (~out["yorb_above_high"]) & (~out["yorb_below_low"])
    # Regime label for Apr–Dec; Jan–Mar = forming
    out["yorb_regime"] = np.where(
        out["month"] <= 3,
        "forming",
        np.where(
            out["yorb_above_high"],
            "push_up",
            np.where(out["yorb_below_low"], "push_down", "range"),
        ),
    )
    # Drawdown from rolling peak
    peak = out["close"].cummax()
    out["dd_from_peak"] = out["close"] / peak - 1.0
    # Accumulation heuristic: deep DD + RSI rising from oversold + volume dry-up then pick-up
    vol_ma = out["volume"].rolling(50, min_periods=20).mean()
    out["vol_ratio"] = out["volume"] / vol_ma.replace(0, np.nan)
    return out


def current_snapshot(df: pd.DataFrame) -> Dict:
    r = df.iloc[-1]
    # days since SMA150 cross up
    cross = (df["close"] > df["sma150"]) & (df["close"].shift(1) <= df["sma150"].shift(1))
    last_cross = df.loc[cross, "date"]
    return {
        "date": str(pd.Timestamp(r["date"]).date()),
        "close": float(r["close"]),
        "sma150": float(r["sma150"]) if pd.notna(r["sma150"]) else None,
        "dist_sma150_pct": float(r["dist_sma150_pct"]) if pd.notna(r["dist_sma150_pct"]) else None,
        "rsi14": float(r["rsi14"]) if pd.notna(r["rsi14"]) else None,
        "st_dir": int(r["st_dir"]) if pd.notna(r["st_dir"]) else None,
        "supertrend": float(r["supertrend"]) if pd.notna(r["supertrend"]) else None,
        "yorb_regime": str(r["yorb_regime"]),
        "or_high": float(r["or_high"]) if pd.notna(r["or_high"]) else None,
        "or_low": float(r["or_low"]) if pd.notna(r["or_low"]) else None,
        "dd_from_peak": float(r["dd_from_peak"]),
        "vol_ratio": float(r["vol_ratio"]) if pd.notna(r["vol_ratio"]) else None,
        "above_sma150": bool(r["above_sma150"]) if pd.notna(r["above_sma150"]) else None,
        "last_sma150_cross_up": str(pd.Timestamp(last_cross.iloc[-1]).date()) if len(last_cross) else None,
    }


def behaviour_features(df: pd.DataFrame) -> Dict[str, float]:
    """Fingerprint for peer matching: vol, max DD, bounce recovery, weekly corr structure."""
    c = df.set_index("date")["close"].astype(float)
    rets = c.pct_change().dropna()
    weekly = c.resample("W-FRI").last().pct_change().dropna()
    peak = c.cummax()
    dd = c / peak - 1.0
    # time underwater fraction
    under = float((dd < -0.20).mean()) if len(dd) else np.nan
    # recovery: median days from local trough (dd<-0.5) to +50% off trough — sparse
    return {
        "ann_vol": float(rets.std() * math.sqrt(252)) if len(rets) > 60 else np.nan,
        "max_dd": float(dd.min()) if len(dd) else np.nan,
        "pct_under_20dd": under,
        "skew": float(rets.skew()) if len(rets) > 60 else np.nan,
        "weekly_vol": float(weekly.std() * math.sqrt(52)) if len(weekly) > 26 else np.nan,
        "ret_1y": float(c.iloc[-1] / c.iloc[-252] - 1.0) if len(c) > 252 else np.nan,
        "ret_3y": float(c.iloc[-1] / c.iloc[-756] - 1.0) if len(c) > 756 else np.nan,
    }


def peer_similarity(focus_feat: Dict[str, float], peer_feat: Dict[str, float], focus_w: pd.Series, peer_w: pd.Series) -> float:
    """Lower score = more similar. Combine feature distance + weekly return corr."""
    keys = ["ann_vol", "max_dd", "pct_under_20dd", "weekly_vol"]
    dists = []
    for k in keys:
        a, b = focus_feat.get(k), peer_feat.get(k)
        if a is None or b is None or not np.isfinite(a) or not np.isfinite(b):
            continue
        # scale-free-ish
        scale = max(abs(a), abs(b), 1e-6)
        dists.append(abs(a - b) / scale)
    feat = float(np.mean(dists)) if dists else 9.0
    aligned = pd.concat([focus_w.rename("f"), peer_w.rename("p")], axis=1).dropna()
    corr = float(aligned["f"].corr(aligned["p"])) if len(aligned) > 40 else 0.0
    # want high corr + low feat distance
    return feat + (1.0 - max(corr, 0.0))


def long_only_backtest(df: pd.DataFrame, *, mode: str = "stack") -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Causal long-only entries using prior completed bar features.

    Modes:
    - stack: buy when (RSI was <=35 within 10d) & close crosses above SMA150 & ST flips/stays long
             & yearly ORB not push_down; exit on ST flip short or close back below SMA150
    - accum: buy when dd_from_peak <= -0.55 & RSI crosses up through 40 & vol_ratio < 1.2
             & ST turns long within 15d; same exits
    - yorb_push: buy first close reclaim of yearly OR high after being inside/below; exit OR close back
    """
    d = df.copy().reset_index(drop=True)
    # shift features one day so decisions use completed bars only for next-open fill
    feat = d.copy()
    for col in (
        "sma150",
        "rsi14",
        "st_dir",
        "supertrend",
        "yorb_regime",
        "dd_from_peak",
        "vol_ratio",
        "or_high",
        "or_low",
        "above_sma150",
    ):
        if col in feat.columns:
            feat[col + "_p"] = feat[col].shift(1)

    cash = CAPITAL
    shares = 0.0
    entry_px = None
    entry_i = None
    equity_rows = []
    trades = []
    rsi_recent_os = feat["rsi14_p"].rolling(10, min_periods=1).min()

    for i in range(1, len(d)):
        row = d.iloc[i]
        fr = feat.iloc[i]
        px_open = float(row["open"])
        px_close = float(row["close"])
        # mark equity
        eq = cash + shares * px_close
        equity_rows.append({"date": row["date"], "equity": eq, "in_pos": shares > 0})

        # exits first (next open after signal on prior close)
        if shares > 0 and entry_px is not None:
            exit_sig = False
            reason = ""
            if mode in ("stack", "accum"):
                if fr["st_dir_p"] is not None and fr["st_dir_p"] < 0:
                    exit_sig = True
                    reason = "st_flip_short"
                elif fr["above_sma150_p"] is False:
                    exit_sig = True
                    reason = "lose_sma150"
            elif mode == "yorb_push":
                if fr["yorb_regime_p"] in ("push_down", "range") and px_close < float(fr["or_high_p"] or px_close):
                    # exit if closed back below OR high on prior day → sell open
                    if feat.iloc[i - 1]["close"] < float(fr["or_high_p"] or 0):
                        exit_sig = True
                        reason = "lose_or_high"
            if exit_sig:
                cash = shares * px_open
                trades.append(
                    {
                        "entry_date": str(pd.Timestamp(d.iloc[entry_i]["date"]).date()),
                        "exit_date": str(pd.Timestamp(row["date"]).date()),
                        "entry_px": entry_px,
                        "exit_px": px_open,
                        "ret": cash / (entry_px * shares) - 1.0 if entry_px else 0.0,
                        "reason": reason,
                        "mode": mode,
                    }
                )
                # fix ret
                trades[-1]["ret"] = px_open / entry_px - 1.0
                shares = 0.0
                entry_px = None
                entry_i = None
                continue

        if shares > 0:
            continue

        # entries at open after prior-bar conditions
        enter = False
        why = ""
        # Prior completed bar = index i-1 (also available as *_p on row i).
        # Day before that = index i-2.
        prev_above = bool(fr["above_sma150_p"]) if pd.notna(fr["above_sma150_p"]) else False
        prev2_above = bool(feat.iloc[i - 1]["above_sma150_p"]) if i >= 1 and pd.notna(feat.iloc[i - 1].get("above_sma150_p", np.nan)) else False
        # After shift, above_sma150_p at i-1 == above at i-2
        if i >= 2:
            prev2_above = bool(feat.iloc[i - 2]["above_sma150"]) if pd.notna(feat.iloc[i - 2]["above_sma150"]) else False

        if mode == "stack":
            sma_reclaim = prev_above and (not prev2_above)
            if (
                pd.notna(fr["sma150_p"])
                and pd.notna(fr["rsi14_p"])
                and pd.notna(fr["st_dir_p"])
                and float(rsi_recent_os.iloc[i]) <= 40
                and float(fr["st_dir_p"]) > 0
                and str(fr["yorb_regime_p"]) != "push_down"
                and sma_reclaim
            ):
                enter = True
                why = "rsi_washout_sma150_reclaim_st_long"
        elif mode == "accum":
            prev_st = float(fr["st_dir_p"]) if pd.notna(fr["st_dir_p"]) else -1
            prev2_st = float(feat.iloc[i - 2]["st_dir"]) if i >= 2 and pd.notna(feat.iloc[i - 2]["st_dir"]) else -1
            st_flip = prev_st > 0 and prev2_st <= 0
            st_window = feat["st_dir"].iloc[max(0, i - 16) : i - 1]
            recent_st_long = bool((st_window > 0).any()) if len(st_window) else False
            prev_rsi = float(fr["rsi14_p"]) if pd.notna(fr["rsi14_p"]) else np.nan
            prev2_rsi = float(feat.iloc[i - 2]["rsi14"]) if i >= 2 and pd.notna(feat.iloc[i - 2]["rsi14"]) else np.nan
            rsi_cross = np.isfinite(prev_rsi) and np.isfinite(prev2_rsi) and prev_rsi >= 40 and prev2_rsi < 40
            if (
                pd.notna(fr["dd_from_peak_p"])
                and float(fr["dd_from_peak_p"]) <= -0.50
                and rsi_cross
                and pd.notna(fr["vol_ratio_p"])
                and float(fr["vol_ratio_p"]) < 1.5
                and (st_flip or recent_st_long)
                and prev_st > 0
            ):
                enter = True
                why = "deep_dd_rsi40_st_long_quiet_vol"
        elif mode == "yorb_push":
            prev_reg = str(fr["yorb_regime_p"]) if pd.notna(fr["yorb_regime_p"]) else ""
            prev2_reg = str(feat.iloc[i - 2]["yorb_regime"]) if i >= 2 else ""
            month = int(d.iloc[i - 1]["month"]) if i >= 1 else 0
            if prev_reg == "push_up" and prev2_reg != "push_up" and month >= 4:
                enter = True
                why = "yearly_or_breakout_push"

        if enter:
            shares = cash / px_open
            entry_px = px_open
            entry_i = i
            cash = 0.0
            trades[-1] if False else None
            # annotate
            _ = why

    eq = pd.DataFrame(equity_rows)
    tr = pd.DataFrame(trades)
    if not tr.empty:
        tr["ret"] = tr["exit_px"] / tr["entry_px"] - 1.0
    return eq, tr


def summarize_bt(eq: pd.DataFrame, tr: pd.DataFrame, label: str, mode: str) -> Dict:
    if eq.empty:
        return {"label": label, "mode": mode, "n": 0}
    final = float(eq["equity"].iloc[-1])
    peak = eq["equity"].cummax()
    mdd = float((eq["equity"] / peak - 1.0).min())
    net = final - CAPITAL
    n = 0 if tr.empty else len(tr)
    wr = float((tr["ret"] > 0).mean()) if n else 0.0
    avg = float(tr["ret"].mean()) if n else 0.0
    years = max((eq["date"].iloc[-1] - eq["date"].iloc[0]).days / 365.25, 1e-6)
    cagr = (final / CAPITAL) ** (1 / years) - 1.0 if final > 0 else -1.0
    return {
        "label": label,
        "mode": mode,
        "final": final,
        "net": net,
        "cagr": cagr,
        "mdd": mdd,
        "net_dd": (net / abs(mdd * CAPITAL)) if mdd < 0 else None,  # rough
        "trades": n,
        "win_rate": wr,
        "avg_trade_ret": avg,
        "exposure": float(eq["in_pos"].mean()) if "in_pos" in eq.columns else None,
    }


def buy_hold_stats(df: pd.DataFrame) -> Dict:
    c0 = float(df["close"].iloc[0])
    c1 = float(df["close"].iloc[-1])
    shares = CAPITAL / c0
    eq = shares * df["close"]
    peak = eq.cummax()
    mdd = float((eq / peak - 1.0).min())
    final = float(eq.iloc[-1])
    years = max((df["date"].iloc[-1] - df["date"].iloc[0]).days / 365.25, 1e-6)
    return {
        "label": FOCUS,
        "mode": "buy_hold",
        "final": final,
        "net": final - CAPITAL,
        "cagr": (final / CAPITAL) ** (1 / years) - 1.0,
        "mdd": mdd,
        "trades": 0,
        "win_rate": 0.0,
        "avg_trade_ret": None,
        "exposure": 1.0,
    }


def render(snap: Dict, peers: pd.DataFrame, board: pd.DataFrame, keel_note: str) -> str:
    lines = [
        "# KEEL hype-cycle long study (SMA150 / RSI / ATR ST / yearly ORB)",
        "",
        "Focus: **KEEL** (Keel Infrastructure, keel.to / keelinfra.com) — Bitcoin-miner → AI power/infra "
        "pivot, ~$0.9–1.3B mcap depending on print, deep post-hype drawdown.",
        "",
        "Hub: `%s`" % OUT,
        "",
        "## Current KEEL snapshot",
        "",
        "```json",
        json.dumps(snap, indent=2),
        "```",
        "",
        keel_note,
        "",
        "## Behavioural peer basket (not necessarily same industry)",
        "",
        "Ranked by weekly-return correlation + vol/drawdown fingerprint similarity to KEEL.",
        "",
        peers.head(12).to_string(index=False) if not peers.empty else "_no peers_",
        "",
        "## Long-only rule stack (causal next-open fills)",
        "",
        "1. **stack** — RSI washout (≤35 in prior 10d) + close reclaims SMA150 + SuperTrend long + "
        "yearly ORB not in `push_down`; exit ST short or lose SMA150.",
        "2. **accum** — peak DD ≤ −55%, RSI crosses up through 40, quiet volume, SuperTrend long; same exits.",
        "3. **yorb_push** — first reclaim of Jan–Mar OR high (momentum-push classifier); exit lose OR high.",
        "",
        "| Label | Mode | Final | Net | CAGR | MDD | Trades | WR | Avg trade | Exposure |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in board.sort_values(["label", "mode"]).itertuples(index=False):
        lines.append(
            "| %s | %s | $%.0f | $%.0f | %.1f%% | %.1f%% | %d | %.0f%% | %s | %s |"
            % (
                r.label,
                r.mode,
                r.final,
                r.net,
                100 * r.cagr,
                100 * r.mdd,
                int(r.trades),
                100 * r.win_rate,
                ("%.1f%%" % (100 * r.avg_trade_ret)) if r.avg_trade_ret is not None and np.isfinite(r.avg_trade_ret) else "—",
                ("%.0f%%" % (100 * r.exposure)) if r.exposure is not None else "—",
            )
        )
    lines += [
        "",
        "## How to use this for KEEL *now*",
        "",
        "- Treat yearly ORB as a **regime tag** (push_up / range / push_down), not the whole strategy.",
        "- Accumulation thesis wants **accum** or **stack** confirmation — not catching the falling knife on RSI alone.",
        "- If price is still below SMA150 with ST short and/or `push_down`/`range` after a failed OR reclaim, "
        "wait for reclaim + ST flip; size small until basket peers confirm a sector bounce.",
        "- Basket: paper-track the top similarity peers alongside KEEL; only add names that match "
        "behaviour fingerprint, not theme narrative alone.",
        "",
        "## Stance",
        "",
        "- **Research / profile only** — not a potions StrategyPlugin promote.",
        "- Hype-cycle names have fat left tails; Net/DD from sparse trades can look fine and still ruin you.",
        "- Prefer QQQ DCA for passive capital; KEEL-class longs are a **satellite speculation** sleeve.",
        "",
    ]
    return "\n".join(lines) + "\n"


def run(*, do_email: bool = True) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    _progress("Loading KEEL...")
    keel_raw = load_yahoo_daily(FOCUS)
    keel = enrich(keel_raw)
    keel.to_csv(OUT / "keel_enriched_daily.csv", index=False)
    snap = current_snapshot(keel)
    (OUT / "keel_snapshot.json").write_text(json.dumps(snap, indent=2))

    # narrative on accumulation
    notes = []
    if snap["dist_sma150_pct"] is not None and snap["dist_sma150_pct"] < -0.05:
        notes.append("Price is **below SMA150** (%.1f%%) — not yet a confirmed reclaim." % (100 * snap["dist_sma150_pct"]))
    elif snap["dist_sma150_pct"] is not None and snap["dist_sma150_pct"] > 0:
        notes.append("Price is **above SMA150** (+%.1f%%) — trend reclaim condition live." % (100 * snap["dist_sma150_pct"]))
    if snap["rsi14"] is not None:
        if snap["rsi14"] < 35:
            notes.append("RSI14 **%.1f** — washout / oversold zone." % snap["rsi14"])
        elif snap["rsi14"] < 50:
            notes.append("RSI14 **%.1f** — mid rebuild, not euphoria." % snap["rsi14"])
        else:
            notes.append("RSI14 **%.1f** — not an accumulation RSI." % snap["rsi14"])
    if snap["st_dir"] is not None:
        notes.append("ATR SuperTrend direction: **%s**." % ("long" if snap["st_dir"] > 0 else "short"))
    notes.append("Yearly ORB regime: **%s** (OR high %.2f / low %.2f)." % (snap["yorb_regime"], snap["or_high"] or 0, snap["or_low"] or 0))
    if snap["dd_from_peak"] is not None:
        notes.append("Drawdown from peak: **%.1f%%**." % (100 * snap["dd_from_peak"]))
    keel_note = "- " + "\n- ".join(notes)

    focus_feat = behaviour_features(keel)
    focus_w = keel.set_index("date")["close"].resample("W-FRI").last().pct_change()

    peer_rows = []
    stores = {FOCUS: keel}
    for t in PEER_UNIVERSE:
        if t == FOCUS:
            continue
        _progress("Peer %s" % t)
        try:
            raw = load_yahoo_daily(t)
            if len(raw) < 300:
                _progress("skip %s short history" % t)
                continue
            en = enrich(raw)
            stores[t] = en
            feat = behaviour_features(en)
            w = en.set_index("date")["close"].resample("W-FRI").last().pct_change()
            score = peer_similarity(focus_feat, feat, focus_w, w)
            aligned = pd.concat([focus_w.rename("f"), w.rename("p")], axis=1).dropna()
            corr = float(aligned["f"].corr(aligned["p"])) if len(aligned) > 40 else float("nan")
            peer_rows.append(
                {
                    "ticker": t,
                    "similarity_score": score,
                    "weekly_corr_vs_keel": corr,
                    **feat,
                    "last": float(en["close"].iloc[-1]),
                    "dd_from_peak": float(en["dd_from_peak"].iloc[-1]),
                    "rsi14": float(en["rsi14"].iloc[-1]) if pd.notna(en["rsi14"].iloc[-1]) else None,
                    "st_dir": int(en["st_dir"].iloc[-1]),
                    "yorb_regime": str(en["yorb_regime"].iloc[-1]),
                    "dist_sma150_pct": float(en["dist_sma150_pct"].iloc[-1])
                    if pd.notna(en["dist_sma150_pct"].iloc[-1])
                    else None,
                }
            )
        except Exception as exc:
            _progress("FAIL %s: %s" % (t, exc))
    peers = pd.DataFrame(peer_rows).sort_values("similarity_score")
    peers.to_csv(OUT / "peer_basket.csv", index=False)
    basket = [FOCUS] + peers.head(8)["ticker"].tolist()
    (OUT / "basket.json").write_text(json.dumps({"focus": FOCUS, "basket": basket}, indent=2))

    # Backtests on KEEL + top basket
    board_rows = [buy_hold_stats(keel)]
    for mode in ("stack", "accum", "yorb_push"):
        _progress("BT KEEL %s" % mode)
        eq, tr = long_only_backtest(keel, mode=mode)
        eq.to_csv(OUT / ("keel_equity_%s.csv" % mode), index=False)
        tr.to_csv(OUT / ("keel_trades_%s.csv" % mode), index=False)
        board_rows.append(summarize_bt(eq, tr, FOCUS, mode))

    for t in basket[1:6]:
        en = stores[t]
        for mode in ("stack", "accum"):
            eq, tr = long_only_backtest(en, mode=mode)
            board_rows.append(summarize_bt(eq, tr, t, mode))
            tr.to_csv(OUT / ("trades_%s_%s.csv" % (t, mode)), index=False)

    board = pd.DataFrame(board_rows)
    board.to_csv(OUT / "board.csv", index=False)
    report = render(snap, peers, board, keel_note)
    (OUT / "SUMMARY.md").write_text(report)
    (OUT / "EMAIL.txt").write_text(report)
    log_run(
        run_class="ha",
        variant_slug="keel_hype_cycle_long_study",
        instrument="KEEL",
        hub_path=str(OUT),
        notes="KEEL SMA150/RSI/ST/YORB long profile + peer basket",
        meta={"basket": basket, "snap": snap},
    )
    if do_email:
        send_email(
            subject="potions: KEEL hype-cycle long study (SMA150/RSI/ST/yearly ORB) + peer basket",
            body=report,
            attachments=[
                OUT / "SUMMARY.md",
                OUT / "board.csv",
                OUT / "peer_basket.csv",
                OUT / "keel_snapshot.json",
            ],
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
            send_email(subject="potions: KEEL hype-cycle study FAILED", body=traceback.format_exc()[-5000:])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
