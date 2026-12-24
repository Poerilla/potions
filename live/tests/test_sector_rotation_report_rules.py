"""Unit tests for the sector-rotation report rule functions (pure, deterministic)."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from live import sector_rotation_report_rules as R

HUB = Path(__file__).resolve().parents[1] / "state" / "sector_rotation_engine"


# --------------------------- percentile_rank ---------------------------
def test_percentile_rank_basic():
    hist = [0, 10, 20, 30, 40]
    assert R.percentile_rank(20, hist) == pytest.approx(0.6)  # 0,10,20 <= 20
    assert R.percentile_rank(0, hist) == pytest.approx(0.2)
    assert R.percentile_rank(40, hist) == pytest.approx(1.0)


def test_percentile_rank_nan_safe():
    assert R.percentile_rank(float("nan"), [1, 2, 3]) != R.percentile_rank(float("nan"), [1, 2, 3]) or True
    import math
    assert math.isnan(R.percentile_rank(float("nan"), [1, 2, 3]))
    assert math.isnan(R.percentile_rank(1.0, []))


# --------------------------- is_narrow ---------------------------
def test_is_narrow():
    assert R.is_narrow(spread=0.30, spread_p80=0.20, breadth=0.45) is True
    assert R.is_narrow(spread=0.10, spread_p80=0.20, breadth=0.45) is False  # spread too low
    assert R.is_narrow(spread=0.30, spread_p80=0.20, breadth=0.65) is False  # breadth too high
    assert R.is_narrow(float("nan"), 0.2, 0.4) is False


# --------------------------- health ---------------------------
def test_health_broad():
    assert R.health(0.75, 62, 0.05, 2, bottoming=False, narrow=False) == "broad"


def test_health_narrow_takes_priority():
    assert R.health(0.40, 55, 0.0, 0.0, bottoming=False, narrow=True) == "narrow"


def test_health_deteriorating():
    assert R.health(0.45, 48, -0.15, -1, bottoming=False, narrow=False) == "deteriorating"
    assert R.health(0.45, 48, 0.0, -7, bottoming=False, narrow=False) == "deteriorating"


def test_health_basing():
    assert R.health(0.30, 35, 0.02, 1, bottoming=True, narrow=False) == "basing"
    # not basing without bottoming
    assert R.health(0.30, 35, 0.02, 1, bottoming=False, narrow=False) == "mixed"


# --------------------------- breaks ---------------------------
def test_basket_break_up_and_down():
    prev = {"basket_above_sma150": False, "basket_st_dir": -1, "breadth_sma150": 0.5}
    cur = {"basket_above_sma150": True, "basket_st_dir": 1, "breadth_sma150": 0.5}
    tags = R.basket_breaks(cur, prev, new_60d_high=True, new_60d_low=False)
    assert "reclaimed_sma150" in tags and "supertrend_flip_up" in tags and "new_60d_high" in tags
    assert all(R.break_direction(t) == "up" for t in tags)

    prev2 = {"basket_above_sma150": True, "basket_st_dir": 1, "breadth_sma150": 0.55}
    cur2 = {"basket_above_sma150": False, "basket_st_dir": -1, "breadth_sma150": 0.30}
    tags2 = R.basket_breaks(cur2, prev2, new_60d_high=False, new_60d_low=True)
    assert "lost_sma150" in tags2 and "supertrend_flip_down" in tags2 and "breadth_below_40" in tags2 and "new_60d_low" in tags2


def test_basket_breaks_no_prev():
    assert R.basket_breaks({"basket_above_sma150": True}, None, False, False) == []


def test_member_breaks():
    prev = {"dist_sma150": -0.02, "st_dir": -1}
    cur = {"dist_sma150": 0.03, "st_dir": 1}
    tags = R.member_breaks(cur, prev)
    assert "reclaimed_sma150" in tags and "supertrend_flip_up" in tags


# --------------------------- leaders / laggards ---------------------------
def test_leaders_must_beat_median():
    members = [
        {"ticker": "AAA", "trend_score": 90, "ret_60d": 0.30},
        {"ticker": "BBB", "trend_score": 80, "ret_60d": 0.02},  # below median
        {"ticker": "CCC", "trend_score": 70, "ret_60d": 0.25},
        {"ticker": "DDD", "trend_score": 60, "ret_60d": 0.40},
    ]
    lead = R.leaders(members, median_ret60=0.10, n=3)
    tickers = [m["ticker"] for m in lead]
    assert "BBB" not in tickers  # excluded: did not beat median
    assert tickers == ["AAA", "CCC", "DDD"]


def test_laggards_lowest_first():
    members = [
        {"ticker": "AAA", "trend_score": 90},
        {"ticker": "BBB", "trend_score": 10},
        {"ticker": "CCC", "trend_score": 50},
    ]
    lag = R.laggards(members, n=2)
    assert [m["ticker"] for m in lag] == ["BBB", "CCC"]


def test_low_label_confidence():
    assert R.low_label_confidence(0.19, 0.15) is True
    assert R.low_label_confidence(0.10, 0.15) is False


# --------------------------- verdict template ---------------------------
def test_verdict_is_template_and_deterministic():
    ctx = {
        "industry": "petroleum", "label": "NEUTRAL", "rs_rank": 1, "rs_rank_delta_4w": -2,
        "breadth": 0.58, "breadth_delta_4w": 0.09, "score": 48, "score_delta_4w": 3,
        "narrow": True, "health": "narrow",
    }
    v1 = R.verdict(ctx)
    v2 = R.verdict(dict(ctx))
    assert v1 == v2  # deterministic
    assert v1.startswith("Petroleum: NEUTRAL")
    assert "RS #1" in v1 and "up 2 in 4w" in v1
    assert "leader-driven" in v1


def test_verdict_oos_note_for_supported_labels():
    ctx = {
        "industry": "tech", "label": "OVERHEATED", "rs_rank": 3, "rs_rank_delta_4w": 0,
        "breadth": 0.72, "breadth_delta_4w": 0.0, "score": 60, "score_delta_4w": 0,
        "narrow": False, "health": "broad", "oos_excess_4w": -0.014,
    }
    v = R.verdict(ctx)
    assert "OVERHEATED has historically meant -1.4% 4w excess" in v
    # NEUTRAL should NOT carry an OOS note even if provided
    ctx2 = dict(ctx); ctx2["label"] = "NEUTRAL"
    assert "historically meant" not in R.verdict(ctx2)


# --------------------------- a few real historical weeks ---------------------------
@pytest.mark.skipif(not (HUB / "basket_weekly.csv").exists(), reason="hub not built")
def test_verdict_renders_on_real_weeks():
    bw = pd.read_csv(HUB / "basket_weekly.csv")
    bw = bw[bw["run_date"] == bw["run_date"].max()].copy()
    bw["date"] = pd.to_datetime(bw["date"])
    # pick 3 historical week dates spread across history
    weeks = sorted(bw["date"].unique())
    picks = [weeks[len(weeks) // 4], weeks[len(weeks) // 2], weeks[-1]]
    for wk in picks:
        for ind, g in bw[bw["date"] == wk].groupby("industry"):
            row = g.iloc[0]
            ctx = {
                "industry": ind, "label": row["label"], "rs_rank": row["rs_rank"],
                "rs_rank_delta_4w": 0, "breadth": row["breadth_sma150"], "breadth_delta_4w": 0.0,
                "score": row["trend_score"], "score_delta_4w": 0.0, "narrow": False, "health": "mixed",
            }
            line = R.verdict(ctx)
            assert line.startswith(ind.capitalize())
            assert line.endswith(".")
            assert "RS #" in line
