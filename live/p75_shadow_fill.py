"""PaperBroker-faithful hourly fill helpers for P75 shadow campaigns.

Used only when ``campaign_take_seqs`` skips a filled-campaign opportunity.
Matching follows Engine + PaperBroker hourly replay: fills strictly after
``live_after_ts``, spread-adjusted limit touch, stop-first OCO, session-gap
entry blocks, 1-tick stop/market slippage.
"""

from __future__ import annotations

from typing import Optional, Tuple

from .entry_gap import entry_limit_gap_blocked, session_gap as _session_gap
from .models import Bar
from .spread_model import SpreadModel


def ts_after(left: str, right: str) -> bool:
    if not right:
        return True
    try:
        import pandas as pd

        left_dt = pd.Timestamp(left)
        right_dt = pd.Timestamp(right)
        if left_dt.tzinfo is None:
            left_dt = left_dt.tz_localize("UTC")
        if right_dt.tzinfo is None:
            right_dt = right_dt.tz_localize("UTC")
        return left_dt > right_dt
    except Exception:
        return str(left) > str(right)


def make_spread(tick: float) -> SpreadModel:
    return SpreadModel(
        rth_half_spread_ticks=0.5,
        eth_half_spread_ticks=1.0,
        open_widen_half_spread_ticks=1.0,
        low_volume_threshold=0.0,
        low_volume_multiplier=1.0,
        tick_size=float(tick),
    )


def apply_spread(side: str, price: float, bar: Bar, spread: SpreadModel) -> float:
    return float(spread.adjust_fill_price(side, float(price), bar))


def entry_limit_fill(
    *,
    side: str,
    limit_px: float,
    stop_px: float,
    live_after_ts: str,
    bar: Bar,
    prev_ts: str,
    prev_close: Optional[float],
    spread: SpreadModel,
) -> Optional[float]:
    if not ts_after(bar.ts, live_after_ts):
        return None
    if entry_limit_gap_blocked(
        side=side,
        entry=float(limit_px),
        stop=float(stop_px),
        prev_close=prev_close,
        bar_open=float(bar.open),
        session_gap=_session_gap(prev_ts or "", bar.ts),
    ):
        return None
    if not spread.limit_touch_ok(side, bar, float(limit_px)):
        return None
    return apply_spread(side, float(limit_px), bar, spread)


def stop_fill(
    *,
    side: str,
    stop_px: float,
    live_after_ts: str,
    bar: Bar,
    spread: SpreadModel,
    slippage_ticks: float,
    tick: float,
) -> Optional[float]:
    if not ts_after(bar.ts, live_after_ts):
        return None
    if side == "buy":
        if float(bar.high) < float(stop_px):
            return None
        base = max(float(stop_px), float(bar.open))
    else:
        if float(bar.low) > float(stop_px):
            return None
        base = min(float(stop_px), float(bar.open))
    px = apply_spread(side, base, bar, spread)
    slip = float(slippage_ticks) * float(tick)
    if slip > 0:
        px = px + slip if side == "buy" else px - slip
    return px


def target_limit_fill(
    *,
    side: str,
    limit_px: float,
    stop_px: float,
    live_after_ts: str,
    bar: Bar,
    position_sign: int,
    spread: SpreadModel,
) -> Optional[float]:
    if not ts_after(bar.ts, live_after_ts):
        return None
    stop_touched = float(bar.low) <= float(stop_px) if position_sign > 0 else float(bar.high) >= float(stop_px)
    target_touched = float(bar.high) >= float(limit_px) if position_sign > 0 else float(bar.low) <= float(limit_px)
    if stop_touched:
        return None
    if not target_touched:
        return None
    if not spread.limit_touch_ok(side, bar, float(limit_px)):
        return None
    return apply_spread(side, float(limit_px), bar, spread)


def market_fill(
    *,
    side: str,
    live_after_ts: str,
    bar: Bar,
    spread: SpreadModel,
    slippage_ticks: float,
    tick: float,
) -> Optional[float]:
    if not ts_after(bar.ts, live_after_ts):
        return None
    px = apply_spread(side, float(bar.open), bar, spread)
    slip = float(slippage_ticks) * float(tick)
    if slip > 0:
        px = px + slip if side == "buy" else px - slip
    return px


def protective_exit(
    *,
    entry_side: str,
    sl_px: float,
    tp_px: float,
    live_after_ts: str,
    bar: Bar,
    spread: SpreadModel,
    slippage_ticks: float,
    tick: float,
) -> Optional[Tuple[float, str]]:
    exit_side = "sell" if entry_side == "buy" else "buy"
    pos_sign = 1 if entry_side == "buy" else -1
    stop_px = stop_fill(
        side=exit_side,
        stop_px=sl_px,
        live_after_ts=live_after_ts,
        bar=bar,
        spread=spread,
        slippage_ticks=slippage_ticks,
        tick=tick,
    )
    if stop_px is not None:
        return float(stop_px), "stop"
    tp_px_fill = target_limit_fill(
        side=exit_side,
        limit_px=tp_px,
        stop_px=sl_px,
        live_after_ts=live_after_ts,
        bar=bar,
        position_sign=pos_sign,
        spread=spread,
    )
    if tp_px_fill is not None:
        return float(tp_px_fill), "tp2"
    return None
