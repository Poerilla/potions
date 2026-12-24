"""US30 Monday OR with a causal prior-week fib continuation gate.

Full-session 15-minute bars maintain prior-week and week-to-date extremes.  The
base Monday opening range and all entry decisions remain RTH-only.  An entry is
allowed only after the current week has touched the side-specific retracement
of the last completed week's range.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Mapping

from ..models import Bar, StrategyActions
from .features import feature_snapshot
from .monday_or_breakout import MondayOrBreakoutStrategy, _parse_ny, _week_monday_key


def _is_rth(dt: datetime) -> bool:
    minute = dt.hour * 60 + dt.minute
    return dt.weekday() < 5 and 570 <= minute < 960


def _bar_end_iso(ts: str) -> str:
    return (_parse_ny(ts) + timedelta(minutes=15)).isoformat()


class MondayOrFibContinuationStrategy(MondayOrBreakoutStrategy):
    strategy_type = "monday_or_fib_continuation"
    version = "v1"

    _FULL_SESSION_KEYS = (
        "fib_week_key",
        "fib_week_high",
        "fib_week_low",
        "fib_prior_high",
        "fib_prior_low",
    )

    def __init__(self, store, instance):
        super().__init__(store, instance)
        defaults = {
            "fib_fraction": 0.70,
            "fib_gate_mode": "touch",
            "full_session_features": True,
        }
        for key, value in defaults.items():
            self.config.setdefault(key, value)

    def _fresh_week(self, week_key: str) -> Dict[str, Any]:
        preserved = {key: self.state.get(key) for key in self._FULL_SESSION_KEYS if key in self.state}
        state = super()._fresh_week(week_key)
        state.update(preserved)
        return state

    def on_bar_close(self, bar: Bar, context) -> StrategyActions:
        if bar.timeframe != "15m" or not bar.complete:
            return StrategyActions.empty()
        dt = _parse_ny(bar.ts)
        state = self._state()
        if bool(self.config.get("full_session_features", True)):
            self._update_full_session(state, bar, dt)
            if not _is_rth(dt):
                self._commit_state(state)
                return StrategyActions.empty()
        return super().on_bar_close(bar, context)

    def _update_full_session(self, state: Dict[str, Any], bar: Bar, dt: datetime) -> None:
        # Match the audited integrated replay: weekend-labelled bars do not
        # contribute to either completed-week or WTD extrema.
        if dt.weekday() >= 5:
            return
        week_key = _week_monday_key(dt)
        if state.get("fib_week_key") != week_key:
            if state.get("fib_week_high") is not None and state.get("fib_week_low") is not None:
                state["fib_prior_high"] = float(state["fib_week_high"])
                state["fib_prior_low"] = float(state["fib_week_low"])
            state["fib_week_key"] = week_key
            state["fib_week_high"] = float(bar.high)
            state["fib_week_low"] = float(bar.low)
        else:
            state["fib_week_high"] = max(float(state.get("fib_week_high", bar.high)), float(bar.high))
            state["fib_week_low"] = min(float(state.get("fib_week_low", bar.low)), float(bar.low))

    def _weekly_gate_passes(self, state: Mapping[str, Any], side: str) -> bool:
        if str(self.config.get("fib_gate_mode") or "touch") != "touch":
            return False
        values = [
            state.get("fib_prior_high"),
            state.get("fib_prior_low"),
            state.get("fib_week_high"),
            state.get("fib_week_low"),
        ]
        if any(value is None for value in values):
            return False
        prior_high, prior_low, week_high, week_low = map(float, values)
        width = prior_high - prior_low
        if width <= 0:
            return False
        fraction = float(self.config.get("fib_fraction") or 0.70)
        if side == "long":
            return week_high >= prior_low + fraction * width
        if side == "short":
            return week_low <= prior_high - fraction * width
        return False

    def _htf_blocks(self, state: Dict[str, Any], side: str) -> bool:
        return bool(super()._htf_blocks(state, side) or not self._weekly_gate_passes(state, side))

    def _decision_features(self, bar, state, direction, **kwargs):
        out = list(super()._decision_features(bar, state, direction, **kwargs))
        side = str(kwargs.get("side") or "")
        prior_high = state.get("fib_prior_high")
        prior_low = state.get("fib_prior_low")
        fraction = float(self.config.get("fib_fraction") or 0.70)
        level = None
        if prior_high is not None and prior_low is not None:
            width = float(prior_high) - float(prior_low)
            level = float(prior_low) + fraction * width if side == "long" else float(prior_high) - fraction * width
        out.append(
            feature_snapshot(
                self.instance,
                "weekly_fib_continuation_gate",
                bar.ts,
                event_ts=str(state.get("fib_week_key") or bar.ts),
                available_at_ts=bar.ts,
                source="completed_full_session_15m_state",
                value_ref="touch:%s" % ("pass" if self._weekly_gate_passes(state, side) else "block"),
                metadata={
                    "side": side,
                    "fraction": fraction,
                    "level": level,
                    "prior_high": prior_high,
                    "prior_low": prior_low,
                    "wtd_high": state.get("fib_week_high"),
                    "wtd_low": state.get("fib_week_low"),
                    "physical_available_at": _bar_end_iso(bar.ts),
                    "fail_closed": True,
                },
            )
        )
        return out

    def seed_history(self, bars: Iterable[Bar], *, sit_out_current_week: bool = True) -> Dict[str, Any]:
        """Warm features and Monday OR without creating historical orders.

        A midweek deployment must not retroactively consume missed signals or
        open a synthetic position.  It therefore seeds completed features and
        marks the current week done; normal trading begins after the next
        Monday rollover.
        """

        state = self._state()
        seen = 0
        for bar in sorted(list(bars), key=lambda item: str(item.ts)):
            if bar.timeframe != "15m" or not bar.complete:
                continue
            dt = _parse_ny(bar.ts)
            self._update_full_session(state, bar, dt)
            if not _is_rth(dt):
                seen += 1
                continue
            week_key = _week_monday_key(dt)
            if state.get("week_monday") != week_key:
                self.state = state
                state = self._fresh_week(week_key)
            self._update_htf(state, bar, dt)
            if dt.weekday() == 0:
                high = float(state["mon_high"]) if state.get("mon_high") is not None else float(bar.high)
                low = float(state["mon_low"]) if state.get("mon_low") is not None else float(bar.low)
                state["mon_high"] = max(high, float(bar.high))
                state["mon_low"] = min(low, float(bar.low))
                state["R"] = float(state["mon_high"]) - float(state["mon_low"])
                state["mon_last_ts"] = bar.ts
                state["mon_available_at_ts"] = _bar_end_iso(bar.ts)
            seen += 1
        if sit_out_current_week and seen:
            state["done_week"] = True
            state["pending_shift_side"] = ""
            state["current_leg_open"] = False
            state["active_trade_id"] = ""
            state["trades"] = {}
        self._commit_state(state)
        return {"bars": seen, "state": state}
