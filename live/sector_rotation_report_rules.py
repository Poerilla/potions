"""Pure, deterministic rule functions for the sector-rotation report layer.

No I/O, no signal recomputation — these only transform already-computed metrics
into verdicts / break tags / health labels / leader-laggard selections.  They are
unit-tested in live/tests/test_sector_rotation_report_rules.py.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence

import math

# Thresholds used only for *presentation* classification (continuous metrics ->
# words).  Kept here so the report reads deterministically; they mirror the
# engine config where relevant but never re-derive a signal.
NARROW_SPREAD_PCTILE = 0.80
NARROW_BREADTH_MAX = 0.50
BREAK_DOWN_BREADTH = 0.40
BROAD_BREADTH = 0.60
BROAD_SCORE = 50.0
DETERIORATING_BREADTH_DROP = 0.10
DETERIORATING_SCORE_DROP = 5.0
BASING_BREADTH_MAX = 0.40

HEALTH_PHRASE = {
    "broad": "broad participation",
    "narrow": "leader-driven",
    "deteriorating": "losing breadth",
    "basing": "basing / early turn",
    "mixed": "mixed",
}


def _finite(x) -> bool:
    try:
        return math.isfinite(float(x))
    except (TypeError, ValueError):
        return False


def percentile_rank(value: float, history: Sequence[float]) -> float:
    """Fraction of history <= value, in [0, 1].  Used to colour by a basket's
    own trend-score history rather than by label."""
    vals = [h for h in history if _finite(h)]
    if not vals or not _finite(value):
        return float("nan")
    le = sum(1 for h in vals if h <= value)
    return le / len(vals)


def is_narrow(spread: float, spread_p80: float, breadth: float) -> bool:
    """Narrow = top3 spread above the basket's own 80th pctile AND breadth < 50%."""
    if not (_finite(spread) and _finite(spread_p80) and _finite(breadth)):
        return False
    return spread > spread_p80 and breadth < NARROW_BREADTH_MAX


def health(
    breadth: float,
    score: float,
    breadth_delta_4w: Optional[float],
    score_delta_4w: Optional[float],
    bottoming: bool,
    narrow: bool,
) -> str:
    """One of broad / narrow / deteriorating / basing / mixed (first match wins)."""
    if narrow:
        return "narrow"
    deteriorating = (
        (_finite(breadth_delta_4w) and breadth_delta_4w <= -DETERIORATING_BREADTH_DROP)
        or (_finite(score_delta_4w) and score_delta_4w <= -DETERIORATING_SCORE_DROP)
    )
    if deteriorating and not (_finite(breadth) and breadth >= BROAD_BREADTH):
        return "deteriorating"
    if _finite(breadth) and _finite(score) and breadth >= BROAD_BREADTH and score >= BROAD_SCORE:
        return "broad"
    if (
        _finite(breadth) and breadth < BASING_BREADTH_MAX
        and (not _finite(breadth_delta_4w) or breadth_delta_4w >= 0)
        and bottoming
    ):
        return "basing"
    return "mixed"


def basket_breaks(cur: Dict, prev: Optional[Dict], new_60d_high: bool, new_60d_low: bool) -> List[str]:
    """Break tags for a basket this week (break_up / break_down families)."""
    tags: List[str] = []
    if prev is None:
        return tags
    # up
    if (not bool(prev.get("basket_above_sma150"))) and bool(cur.get("basket_above_sma150")):
        tags.append("reclaimed_sma150")
    if _finite(prev.get("basket_st_dir")) and _finite(cur.get("basket_st_dir")) and prev["basket_st_dir"] <= 0 < cur["basket_st_dir"]:
        tags.append("supertrend_flip_up")
    if new_60d_high:
        tags.append("new_60d_high")
    # down
    if bool(prev.get("basket_above_sma150")) and (not bool(cur.get("basket_above_sma150"))):
        tags.append("lost_sma150")
    if _finite(prev.get("basket_st_dir")) and _finite(cur.get("basket_st_dir")) and prev["basket_st_dir"] >= 0 > cur["basket_st_dir"]:
        tags.append("supertrend_flip_down")
    if new_60d_low:
        tags.append("new_60d_low")
    if _finite(cur.get("breadth_sma150")) and cur["breadth_sma150"] < BREAK_DOWN_BREADTH:
        if not (_finite(prev.get("breadth_sma150")) and prev["breadth_sma150"] < BREAK_DOWN_BREADTH):
            tags.append("breadth_below_40")
    return tags


def break_direction(tag: str) -> str:
    up = {"reclaimed_sma150", "supertrend_flip_up", "new_60d_high"}
    return "up" if tag in up else "down"


def member_breaks(cur: Dict, prev: Optional[Dict]) -> List[str]:
    """Member-level break tags (approximate: uses dist_sma150 sign + ST flip)."""
    tags: List[str] = []
    if prev is None:
        return tags
    cur_above = _finite(cur.get("dist_sma150")) and cur["dist_sma150"] > 0
    prev_above = _finite(prev.get("dist_sma150")) and prev["dist_sma150"] > 0
    if cur_above and not prev_above:
        tags.append("reclaimed_sma150")
    if prev_above and not cur_above:
        tags.append("lost_sma150")
    if _finite(prev.get("st_dir")) and _finite(cur.get("st_dir")):
        if prev["st_dir"] <= 0 < cur["st_dir"]:
            tags.append("supertrend_flip_up")
        elif prev["st_dir"] >= 0 > cur["st_dir"]:
            tags.append("supertrend_flip_down")
    return tags


def leaders(members: List[Dict], median_ret60: float, n: int = 3) -> List[Dict]:
    """Top-n by trend score that ALSO beat the basket's median 60d return."""
    elig = [m for m in members if _finite(m.get("trend_score"))]
    elig.sort(key=lambda m: (-float(m["trend_score"]), str(m.get("ticker"))))
    out = []
    for m in elig:
        r60 = m.get("ret_60d")
        beats = _finite(r60) and _finite(median_ret60) and float(r60) > float(median_ret60)
        if beats:
            out.append(m)
        if len(out) >= n:
            break
    return out


def laggards(members: List[Dict], n: int = 5) -> List[Dict]:
    """Lowest-scoring members (bottoming candidates)."""
    elig = [m for m in members if _finite(m.get("trend_score"))]
    elig.sort(key=lambda m: (float(m["trend_score"]), str(m.get("ticker"))))
    return elig[:n]


def low_label_confidence(flip_rate: float, max_flip_rate: float) -> bool:
    return _finite(flip_rate) and _finite(max_flip_rate) and flip_rate >= max_flip_rate


def _arrow(delta: float, invert: bool = False) -> str:
    if not _finite(delta) or delta == 0:
        return "="
    pos = delta > 0
    if invert:
        pos = not pos
    return "up" if pos else "down"


def verdict(ctx: Dict) -> str:
    """Template-filled one-line verdict. No free-form text.

    ctx keys: industry, label, rs_rank, rs_rank_delta_4w, breadth, breadth_delta_4w,
              score, score_delta_4w, narrow, health, oos_excess_4w (optional).
    """
    ind = str(ctx.get("industry", "?")).capitalize()
    label = str(ctx.get("label", "?"))
    rank = ctx.get("rs_rank")
    rank_d = ctx.get("rs_rank_delta_4w")  # negative = improved (rank number fell)
    breadth = ctx.get("breadth")
    breadth_d = ctx.get("breadth_delta_4w")
    score = ctx.get("score")
    score_d = ctx.get("score_delta_4w")
    hlth = str(ctx.get("health", "mixed"))

    def pct(x):
        return "%d%%" % round(100 * float(x)) if _finite(x) else "n/a"

    def signed_pts(x):
        return ("%+d" % round(x)) if _finite(x) else "n/a"

    # rank improvement: lower is better, so a negative delta is a rank gain
    rank_move = "flat"
    if _finite(rank_d):
        rank_move = "up %d" % int(abs(rank_d)) if rank_d < 0 else ("down %d" % int(rank_d) if rank_d > 0 else "flat")
    spread_word = "wide" if ctx.get("narrow") else "normal"
    parts = [
        "%s: %s" % (ind, label),
        "RS #%s (%s in 4w)" % (int(rank) if _finite(rank) else "?", rank_move),
        "breadth %s (%s pts in 4w)" % (pct(breadth), signed_pts(100 * breadth_d) if _finite(breadth_d) else "n/a"),
        "score %s (%s in 4w)" % ("%d" % round(score) if _finite(score) else "?", signed_pts(score_d)),
        "top3 spread %s" % spread_word,
        "so %s" % HEALTH_PHRASE.get(hlth, hlth),
    ]
    line = ", ".join(parts) + "."
    oos = ctx.get("oos_excess_4w")
    if label in ("OVERHEATED", "EARLY_TURN") and _finite(oos):
        line += " [%s has historically meant %+.1f%% 4w excess vs universe.]" % (label, 100 * oos)
    return line
