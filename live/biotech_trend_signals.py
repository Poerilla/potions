"""Biotech actionable signals from the trend-cycle study indicators.

Issues one of: BUY (trending) · SELL (trending down) · ACCUMULATE (bottoming)
for Top-1, Top-3, Top-20 (EW basket + each member), and any extra ticker.

Reuses enrich/fetch/universe from live.biotech_trend_cycle_study (SMA150,
Yearly ORB, EMA 8/21/55, ATR SuperTrend 14/3.0).

  python -m live.biotech_trend_signals --email
  python -m live.biotech_trend_signals --ticker MRNA --ticker XBI --email
  python -m live.biotech_trend_signals --refresh --email
"""

from __future__ import annotations

import argparse
import json
import traceback
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .biotech_trend_cycle_study import (
    TOP20,
    build_ew_basket,
    enrich,
    fetch_yahoo,
    signal_summary,
)
from .notify_email import send_email
from .run_ledger import log_run

REPO = Path(__file__).resolve().parents[1]
STUDY = REPO / "live" / "state" / "biotech_trend_cycle_study"
OUT = REPO / "live" / "state" / "biotech_trend_signals"

# Recent-turn lookback (trading days) for ACCUMULATE / early reclaim
TURN_LOOKBACK = 10
# Deep-below SMA threshold for bottoming context
DEEP_BELOW_SMA = -0.05


def _progress(msg: str) -> None:
    print(msg, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "PROGRESS.log").open("a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _recent_true(s: pd.Series, n: int = TURN_LOOKBACK) -> bool:
    if s is None or len(s) == 0:
        return False
    return bool(s.tail(n).fillna(False).astype(bool).any())


def classify_action(df: pd.DataFrame) -> Dict:
    """Map last-bar study indicators → BUY / SELL / ACCUMULATE (else HOLD).

    Pillars (same as biotech_trend_cycle_study):
      SMA150 regime, ATR SuperTrend, EMA 8/21/55 stack, Yearly ORB regime.
    """
    if df is None or df.empty:
        return {"action": "HOLD", "reason": "no data", "bull_votes": 0, "bear_votes": 0}

    last = df.iloc[-1]
    above = bool(last["above_sma150"]) if pd.notna(last.get("above_sma150")) else False
    st_long = int(last["st_dir"]) > 0 if pd.notna(last.get("st_dir")) else False
    st_short = int(last["st_dir"]) < 0 if pd.notna(last.get("st_dir")) else False
    ema_bull = bool(last["ema_stack_bull"]) if pd.notna(last.get("ema_stack_bull")) else False
    ema_bear = bool(last["ema_stack_bear"]) if pd.notna(last.get("ema_stack_bear")) else False
    yorb = str(last.get("yorb_regime") or "range")
    dist = float(last["close"] / last["sma150"] - 1.0) if pd.notna(last.get("sma150")) and last["sma150"] else None

    bull_votes = (
        int(above)
        + int(st_long)
        + int(ema_bull)
        + int(yorb == "push_up")
    )
    bear_votes = (
        int(not above)
        + int(st_short)
        + int(ema_bear)
        + int(yorb == "push_down")
    )

    recent_ema_up = _recent_true(df["ema8_x_21_up"])
    recent_sma_up = _recent_true(df["sma150_cross_up"])
    # ST flipped to long within lookback
    st = df["st_dir"].fillna(0).astype(int)
    recent_st_flip_up = bool(((st > 0) & (st.shift(1) <= 0)).tail(TURN_LOOKBACK).any())

    deep_below = dist is not None and dist <= DEEP_BELOW_SMA
    near_or_below = (not above) or deep_below

    # Priority: clear trend first, then bottoming, else HOLD
    if bull_votes >= 3 and above and st_long:
        action = "BUY"
        reason = "trending: ≥3 bull pillars + above SMA150 + ST long"
    elif bear_votes >= 3 and (not above) and st_short:
        action = "SELL"
        reason = "trending down: ≥3 bear pillars + below SMA150 + ST short"
    elif near_or_below and (
        st_long
        or ema_bull
        or recent_ema_up
        or recent_sma_up
        or recent_st_flip_up
        or (deep_below and yorb in ("forming", "range") and not ema_bear)
    ):
        action = "ACCUMULATE"
        bits = []
        if deep_below:
            bits.append("deep below SMA150")
        elif not above:
            bits.append("below SMA150")
        if st_long or recent_st_flip_up:
            bits.append("ST long/flip")
        if ema_bull or recent_ema_up:
            bits.append("EMA turn")
        if recent_sma_up:
            bits.append("SMA150 reclaim")
        reason = "bottoming: " + ", ".join(bits) if bits else "bottoming: early turn context"
    elif bull_votes >= 2 and above and st_long:
        action = "BUY"
        reason = "trending (soft): above SMA150 + ST long + ≥2 bull pillars"
    elif bear_votes >= 2 and (not above) and st_short:
        action = "SELL"
        reason = "trending down (soft): below SMA150 + ST short + ≥2 bear pillars"
    else:
        action = "HOLD"
        reason = "mixed / no clear trend or bottom (bull=%d bear=%d)" % (bull_votes, bear_votes)

    return {
        "action": action,
        "reason": reason,
        "bull_votes": int(bull_votes),
        "bear_votes": int(bear_votes),
        "above_sma150": above,
        "st_dir": int(last["st_dir"]) if pd.notna(last.get("st_dir")) else None,
        "ema_stack_bull": ema_bull,
        "ema_stack_bear": ema_bear,
        "yorb_regime": yorb,
        "dist_sma150_pct": dist,
        "last_date": str(pd.Timestamp(last["date"]).date()),
        "last_close": float(last["close"]),
        "recent_ema8_x_21_up": recent_ema_up,
        "recent_sma150_cross_up": recent_sma_up,
        "recent_st_flip_up": recent_st_flip_up,
    }


def _load_or_fetch(ticker: str, refresh: bool) -> pd.DataFrame:
    prices = STUDY / ("prices_%s.csv" % ticker)
    if prices.exists() and not refresh:
        df = pd.read_csv(prices, parse_dates=["date"])
        # Re-enrich if columns missing (older dump)
        need = {"sma150", "ema_stack_bull", "st_dir", "yorb_regime", "ema8_x_21_up"}
        if need.issubset(df.columns):
            return df
        return enrich(df[["date", "open", "high", "low", "close", "volume"]].assign(adj_close=df.get("adj_close", df["close"])))
    raw = fetch_yahoo(ticker)
    return enrich(raw)


def _meta_map() -> Dict[str, Tuple[str, float, int]]:
    """ticker → (name, mcap_b, rank)."""
    return {tk: (name, mcap, i) for i, (tk, name, mcap) in enumerate(TOP20, 1)}


def run(
    email: bool = True,
    refresh: bool = False,
    extra_tickers: Optional[Sequence[str]] = None,
) -> dict:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "PROGRESS.log").write_text("", encoding="utf-8")
    meta = _meta_map()
    extra = [t.strip().upper() for t in (extra_tickers or []) if t and t.strip()]

    frames: Dict[str, pd.DataFrame] = {}
    rows: List[Dict] = []

    # Top-20 book
    for i, (tk, name, mcap) in enumerate(TOP20, 1):
        _progress("load %d/20 %s" % (i, tk))
        try:
            df = _load_or_fetch(tk, refresh=refresh)
            frames[tk] = df
            if refresh:
                STUDY.mkdir(parents=True, exist_ok=True)
                df.to_csv(STUDY / ("prices_%s.csv" % tk), index=False)
            act = classify_action(df)
            sig = signal_summary(df)
            rows.append(
                {
                    "scope": "top20_member",
                    "rank": i,
                    "ticker": tk,
                    "name": name,
                    "mcap_b": mcap,
                    **act,
                    "sma150_current_run_days": sig.get("sma150_current_run_days"),
                    "st_current_run_days": sig.get("st_current_run_days"),
                    "ema_current_stack_run": sig.get("ema_current_stack_run"),
                }
            )
        except Exception as exc:  # noqa: BLE001
            _progress("FAIL %s: %s" % (tk, exc))
            rows.append(
                {
                    "scope": "top20_member",
                    "rank": i,
                    "ticker": tk,
                    "name": name,
                    "mcap_b": mcap,
                    "action": "HOLD",
                    "reason": "load failed: %s" % exc,
                    "bull_votes": 0,
                    "bear_votes": 0,
                }
            )

    if len(frames) < 5:
        raise RuntimeError("too few tickers loaded: %d" % len(frames))

    # EW Top-20 basket
    _progress("EW20 basket")
    basket = build_ew_basket(frames)
    basket.to_csv(OUT / "ew20_basket.csv", index=False)
    act_ew = classify_action(basket)
    sig_ew = signal_summary(basket)
    rows.append(
        {
            "scope": "top20_basket",
            "rank": 0,
            "ticker": "EW20",
            "name": "Equal-weight Top20",
            "mcap_b": np.nan,
            **act_ew,
            "sma150_current_run_days": sig_ew.get("sma150_current_run_days"),
            "st_current_run_days": sig_ew.get("st_current_run_days"),
            "ema_current_stack_run": sig_ew.get("ema_current_stack_run"),
        }
    )

    # Explicit Top-1 / Top-3 scope rows (same underlying action, tagged)
    for tk, name, mcap in TOP20[:1]:
        if tk not in frames:
            continue
        base = next(r for r in rows if r["ticker"] == tk and r["scope"] == "top20_member")
        rows.append({**base, "scope": "top1"})
    for tk, name, mcap in TOP20[:3]:
        if tk not in frames:
            continue
        base = next(r for r in rows if r["ticker"] == tk and r["scope"] == "top20_member")
        rows.append({**base, "scope": "top3"})

    # Extra / any available biotech (or ETF proxy)
    for tk in extra:
        if tk in frames or any(r["ticker"] == tk and r["scope"] == "extra" for r in rows):
            # still emit an extra-scoped row if already in book
            if tk in frames:
                act = classify_action(frames[tk])
                name = meta.get(tk, (tk, np.nan, None))[0]
                rows.append(
                    {
                        "scope": "extra",
                        "rank": meta.get(tk, (None, None, None))[2],
                        "ticker": tk,
                        "name": name if isinstance(name, str) else tk,
                        "mcap_b": meta.get(tk, (None, np.nan, None))[1],
                        **act,
                    }
                )
            continue
        _progress("extra %s" % tk)
        try:
            df = _load_or_fetch(tk, refresh=True)
            frames[tk] = df
            act = classify_action(df)
            name = meta.get(tk, (tk, np.nan, None))[0]
            rows.append(
                {
                    "scope": "extra",
                    "rank": meta.get(tk, (None, None, None))[2],
                    "ticker": tk,
                    "name": name if isinstance(name, str) else tk,
                    "mcap_b": meta.get(tk, (None, np.nan, None))[1],
                    **act,
                }
            )
        except Exception as exc:  # noqa: BLE001
            _progress("FAIL extra %s: %s" % (tk, exc))
            rows.append(
                {
                    "scope": "extra",
                    "rank": None,
                    "ticker": tk,
                    "name": tk,
                    "mcap_b": np.nan,
                    "action": "HOLD",
                    "reason": "load failed: %s" % exc,
                    "bull_votes": 0,
                    "bear_votes": 0,
                }
            )

    signals = pd.DataFrame(rows)
    signals.to_csv(OUT / "signals.csv", index=False)

    report = write_report(signals)
    findings = {
        "n_members": int((signals["scope"] == "top20_member").sum()),
        "top1": _action_map(signals, "top1"),
        "top3": _action_map(signals, "top3"),
        "ew20": _action_map(signals, "top20_basket"),
        "counts": signals[signals["scope"] == "top20_member"]["action"].value_counts().to_dict(),
        "extra": _action_map(signals, "extra"),
    }
    (OUT / "RUN_COMPLETE.json").write_text(
        json.dumps({"ok": True, "findings": findings}, indent=2, default=str),
        encoding="utf-8",
    )

    body = _email_body(signals, findings, report)
    (OUT / "EMAIL.txt").write_text(body, encoding="utf-8")

    log_run(
        run_class="pandas",
        variant_slug="biotech_trend_signals",
        instrument="BIOTECH",
        hub_path=str(OUT.relative_to(REPO)),
        meta={
            "n": findings["n_members"],
            "buy": findings["counts"].get("BUY", 0),
            "sell": findings["counts"].get("SELL", 0),
            "accumulate": findings["counts"].get("ACCUMULATE", 0),
            "top1": findings["top1"],
        },
        notes="biotech BUY/SELL/ACCUMULATE from SMA150/YORB/EMA/ST",
    )

    if email:
        send_email(
            subject="potions: biotech signals — BUY / SELL / ACCUMULATE (top1/3/20)",
            body=body,
        )
        _progress("email sent")

    return findings


def _action_map(signals: pd.DataFrame, scope: str) -> Dict[str, str]:
    sub = signals[signals["scope"] == scope]
    return {str(r["ticker"]): str(r["action"]) for _, r in sub.iterrows()}


def write_report(signals: pd.DataFrame) -> str:
    lines = [
        "# Biotech trend signals",
        "",
        "Research only — not a live order. Actions from study pillars:",
        "SMA150 · Yearly ORB · EMA 8/21/55 · ATR SuperTrend (14, 3.0).",
        "",
        "| Action | Meaning |",
        "|---|---|",
        "| **BUY** | Trending up (bull pillars + above SMA150 + ST long) |",
        "| **SELL** | Trending down (bear pillars + below SMA150 + ST short) |",
        "| **ACCUMULATE** | Bottoming / early turn (below SMA150 with ST/EMA reclaim cues) |",
        "| HOLD | Mixed — no clear trend or bottom |",
        "",
        "## Top 1",
        "",
        _table(signals[signals["scope"] == "top1"]),
        "",
        "## Top 3",
        "",
        _table(signals[signals["scope"] == "top3"]),
        "",
        "## Top-20 equal-weight basket",
        "",
        _table(signals[signals["scope"] == "top20_basket"]),
        "",
        "## Top-20 members",
        "",
        _table(signals[signals["scope"] == "top20_member"].sort_values("rank")),
        "",
    ]
    extra = signals[signals["scope"] == "extra"]
    if len(extra):
        lines += ["## Extra / requested tickers", "", _table(extra), ""]
    # Bucket lists
    mem = signals[signals["scope"] == "top20_member"]
    for act in ("BUY", "ACCUMULATE", "SELL", "HOLD"):
        tickers = mem.loc[mem["action"] == act, "ticker"].tolist()
        lines.append("- **%s** (%d): %s" % (act, len(tickers), ", ".join(tickers) or "—"))
    lines += ["", "Hub: `%s`" % OUT.relative_to(REPO), ""]
    text = "\n".join(lines)
    (OUT / "SIGNALS.md").write_text(text, encoding="utf-8")
    (OUT / "SUMMARY.md").write_text(text, encoding="utf-8")
    return text


def _table(df: pd.DataFrame) -> str:
    if df is None or df.empty:
        return "_(none)_"
    cols = ["rank", "ticker", "name", "action", "bull_votes", "bear_votes", "yorb_regime", "dist_sma150_pct", "reason"]
    use = [c for c in cols if c in df.columns]
    lines = [
        "| " + " | ".join(use) + " |",
        "|" + "|".join(["---"] * len(use)) + "|",
    ]
    for _, r in df.iterrows():
        cells = []
        for c in use:
            v = r.get(c)
            if c == "dist_sma150_pct" and v is not None and pd.notna(v):
                cells.append("%+.1f%%" % (100 * float(v)))
            elif c == "rank" and (v is None or (isinstance(v, float) and np.isnan(v))):
                cells.append("—")
            else:
                cells.append("—" if v is None or (isinstance(v, float) and np.isnan(v)) else str(v))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _email_body(signals: pd.DataFrame, findings: dict, report: str) -> str:
    mem = signals[signals["scope"] == "top20_member"]
    top1 = signals[signals["scope"] == "top1"]
    top3 = signals[signals["scope"] == "top3"]
    ew = signals[signals["scope"] == "top20_basket"]

    def _line(r) -> str:
        return "%s %s — %s (%s)" % (r["ticker"], r["name"], r["action"], r["reason"])

    parts = [
        "Biotech trend signals (BUY / SELL / ACCUMULATE).",
        "",
        "Pillars: SMA150, Yearly ORB, EMA 8/21/55, ATR SuperTrend.",
        "Hub: %s" % OUT,
        "",
        "Top 1:",
    ]
    for _, r in top1.iterrows():
        parts.append("  " + _line(r))
    parts.append("")
    parts.append("Top 3:")
    for _, r in top3.iterrows():
        parts.append("  " + _line(r))
    parts.append("")
    if len(ew):
        parts.append("EW Top-20: " + _line(ew.iloc[0]))
        parts.append("")
    parts.append(
        "Top-20 counts: BUY=%d ACCUMULATE=%d SELL=%d HOLD=%d"
        % (
            int((mem["action"] == "BUY").sum()),
            int((mem["action"] == "ACCUMULATE").sum()),
            int((mem["action"] == "SELL").sum()),
            int((mem["action"] == "HOLD").sum()),
        )
    )
    parts.append("")
    for act in ("BUY", "ACCUMULATE", "SELL"):
        tks = mem.loc[mem["action"] == act, "ticker"].tolist()
        parts.append("%s: %s" % (act, ", ".join(tks) or "—"))
    extra = signals[signals["scope"] == "extra"]
    if len(extra):
        parts.append("")
        parts.append("Extra:")
        for _, r in extra.iterrows():
            parts.append("  " + _line(r))
    parts += ["", report[:3500]]
    return "\n".join(parts)


def main() -> None:
    ap = argparse.ArgumentParser(description="Biotech BUY/SELL/ACCUMULATE signals")
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--refresh", action="store_true", help="Refetch Yahoo prices (ignore study cache)")
    ap.add_argument(
        "--ticker",
        action="append",
        default=[],
        help="Extra ticker (repeatable): any biotech/ETF available via Yahoo",
    )
    args = ap.parse_args()
    email = bool(args.email) and not args.no_email
    if not args.email and not args.no_email:
        email = True
    try:
        findings = run(email=email, refresh=args.refresh, extra_tickers=args.ticker)
        _progress("done %s" % json.dumps(findings, default=str))
    except Exception:
        err = traceback.format_exc()
        _progress(err)
        (OUT / "EMAIL.txt").write_text("Biotech trend signals FAILED\n\n%s\n" % err, encoding="utf-8")
        try:
            send_email(subject="potions: biotech trend signals FAILED", body=err[-4000:])
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
