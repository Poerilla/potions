from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from live.prior_opposed_causal_deep_check import (
    NY,
    _build_rth_daily_csv,
    attach_calendar_features,
    attach_completed_outcome_features,
    attach_daily_features,
    benjamini_hochberg,
    build_daily_features,
    causality_violations,
)
from live.us_macro_event_calendar import (
    parse_bls_archive_dates,
    parse_chair_appearances,
    parse_current_fomc_dates,
    parse_historical_fomc_dates,
    validate_calendar,
)


def _ts(value: str) -> pd.Timestamp:
    return pd.Timestamp(value, tz=NY)


def test_daily_feature_asof_excludes_current_session_close() -> None:
    daily = pd.DataFrame(
        [
            {
                "session_date": "2024-01-02",
                "open": 100.0,
                "high": 105.0,
                "low": 99.0,
                "close": 104.0,
                "volume": 1000.0,
                "bars": 390,
                "last_bar_ts": _ts("2024-01-02 15:59"),
                "available_at": _ts("2024-01-02 16:00"),
            },
            {
                "session_date": "2024-01-03",
                "open": 104.0,
                "high": 110.0,
                "low": 103.0,
                "close": 109.0,
                "volume": 1200.0,
                "bars": 390,
                "last_bar_ts": _ts("2024-01-03 15:59"),
                "available_at": _ts("2024-01-03 16:00"),
            },
        ]
    )
    campaigns = pd.DataFrame(
        [
            {
                "campaign_id": "c1",
                "trade_id": "c1",
                "side": "long",
                "entry_ts": _ts("2024-01-03 10:00"),
                "entry_price": 106.0,
                "exit_ts": _ts("2024-01-03 12:00"),
                "net_usd": 10.0,
                "units": 1,
                "exit_path": "tp",
                "session_date": "2024-01-03",
                "year": 2024,
            }
        ]
    )
    annotated = attach_daily_features(campaigns, build_daily_features(daily))

    assert annotated.iloc[0]["feature_session_date"] == "2024-01-02"
    assert annotated.iloc[0]["daily_available_at"] == _ts("2024-01-02 16:00")
    assert causality_violations(annotated).empty


def test_streaming_rth_builder_preserves_full_day_front_contract_rule(
    tmp_path: Path,
) -> None:
    path = tmp_path / "bars.csv"
    pd.DataFrame(
        [
            ["2024-01-02T14:30:00Z", 100, 101, 99, 100, 100, "NQH4"],
            ["2024-01-02T20:59:00Z", 100, 102, 98, 101, 100, "NQH4"],
            ["2024-01-02T14:30:00Z", 200, 202, 199, 201, 75, "NQM4"],
            ["2024-01-02T20:59:00Z", 201, 203, 200, 202, 75, "NQM4"],
            ["2024-01-02T22:00:00Z", 202, 204, 201, 203, 100, "NQM4"],
            ["2024-01-02T14:30:00Z", 1, 2, 0, 1, 1000, "MNQH4"],
            ["2024-01-02T14:30:00Z", 1, 2, 0, 1, 1000, "NQH4-NQM4"],
        ],
        columns=["ts_event", "open", "high", "low", "close", "volume", "symbol"],
    ).to_csv(path, index=False)

    daily = _build_rth_daily_csv(path, "nq", chunksize=2)

    assert len(daily) == 1
    assert daily.iloc[0]["open"] == 200.0
    assert daily.iloc[0]["high"] == 203.0
    assert daily.iloc[0]["low"] == 199.0
    assert daily.iloc[0]["close"] == 202.0
    assert daily.iloc[0]["bars"] == 2
    assert daily.iloc[0]["available_at"] == _ts("2024-01-02 16:00")


def test_calendar_features_only_deploy_scheduled_rows(tmp_path: Path) -> None:
    calendar = tmp_path / "events.csv"
    pd.DataFrame(
        [
            ["2024-01-05", "NFP", "scheduled_calendar"],
            ["2024-01-05", "FOMC", "retrospective_announcement_unverified"],
        ],
        columns=["date", "event_type", "causal_status"],
    ).to_csv(calendar, index=False)
    campaigns = pd.DataFrame(
        [{"entry_ts": _ts("2024-01-05 10:00"), "session_date": "2024-01-05"}]
    )

    annotated = attach_calendar_features(campaigns, calendar)

    assert bool(annotated.iloc[0]["is_nfp"])
    assert not bool(annotated.iloc[0]["is_fomc"])
    assert bool(annotated.iloc[0]["is_scheduled_macro"])


def test_streak_features_ignore_open_campaigns_and_current_outcome() -> None:
    campaigns = pd.DataFrame(
        [
            {
                "campaign_id": "a",
                "entry_ts": _ts("2024-01-02 10:00"),
                "exit_ts": _ts("2024-01-02 12:30"),
                "net_usd": -100.0,
            },
            {
                "campaign_id": "b",
                "entry_ts": _ts("2024-01-02 11:00"),
                "exit_ts": _ts("2024-01-02 12:00"),
                "net_usd": 50.0,
            },
            {
                "campaign_id": "c",
                "entry_ts": _ts("2024-01-02 13:00"),
                "exit_ts": _ts("2024-01-02 14:00"),
                "net_usd": 25.0,
            },
        ]
    )
    annotated = attach_completed_outcome_features(campaigns)

    assert np.isnan(annotated.iloc[0]["prior_campaign_net"])
    assert np.isnan(annotated.iloc[1]["prior_campaign_net"])
    assert annotated.iloc[2]["prior_campaign_net"] == -100.0
    assert annotated.iloc[2]["prior_loss_streak"] == 1
    assert annotated.iloc[2]["prior_outcome_available_at"] == _ts("2024-01-02 12:30")


def test_benjamini_hochberg_is_monotone_in_rank() -> None:
    pvalues = np.asarray([0.04, 0.001, 0.02, 0.5])
    adjusted = benjamini_hochberg(pvalues)
    ranked = adjusted[np.argsort(pvalues)]

    assert np.all(np.diff(ranked) >= -1e-12)
    assert np.all(adjusted >= pvalues)
    assert np.all(adjusted <= 1.0)


def test_official_archive_parsers_preserve_causal_status() -> None:
    bls_html = '<a href="/news.release/archives/empsit_01052024.pdf">release</a>'
    nfp = parse_bls_archive_dates(
        bls_html,
        slug="empsit",
        event_type="NFP",
        source="https://www.bls.gov/bls/news-release/empsit.htm",
        start_year=2024,
        end_year=2024,
    )
    historical_html = """
    <h5>Jan/Feb 31-1 Meeting - 2010</h5>
    <h5>Oct/Nov 31-1 Meeting - 2010</h5>
    <h5>December 14 Meeting - 2010</h5>
    <a href="/newsevents/pressreleases/monetary20101214a.htm">Statement</a>
    <h5>November 3 (unscheduled) Meeting - 2010</h5>
    <h5>October 15 (notation vote) Meeting - 2010</h5>
    """
    fomc = parse_historical_fomc_dates(historical_html, 2010, "fed-history")
    speech_html = (
        '<a href="/newsevents/speech/yellen20140822a.htm">Yellen</a>'
        '<a href="/newsevents/speech/powell20140904a.htm">Powell</a>'
    )
    chair = parse_chair_appearances(
        speech_html,
        source="fed-speeches",
        appearance_type="speech",
        start_year=2014,
        end_year=2014,
    )

    assert nfp[0]["date"] == "2024-01-05"
    assert nfp[0]["actionable_pre_session"] is True
    assert [row["date"] for row in fomc] == [
        "2010-02-01",
        "2010-11-01",
        "2010-12-14",
    ]
    assert len(chair) == 1
    assert chair[0]["date"] == "2014-08-22"
    assert chair[0]["actionable_pre_session"] is False


def test_current_fomc_parser_handles_cross_month_and_skips_notation_vote() -> None:
    page = """
    <h4>2023 FOMC Meetings</h4>
    <div class="fomc-meeting__month"><strong>Jan/Feb</strong></div>
    <div class="fomc-meeting__date">31-1</div>
    <div class="fomc-meeting__month"><strong>August</strong></div>
    <div class="fomc-meeting__date">22 (notation vote)</div>
    """
    rows = parse_current_fomc_dates(page, 2023, 2023)

    assert [row["date"] for row in rows] == ["2023-02-01"]


def test_calendar_validation_rejects_extra_historical_fomc_row() -> None:
    rows = []
    for day in range(1, 11):
        rows.append({"date": "2020-01-%02d" % day, "event_type": "CPI"})
        rows.append({"date": "2020-02-%02d" % day, "event_type": "NFP"})
    for day in range(1, 8):
        rows.append({"date": "2020-03-%02d" % day, "event_type": "FOMC"})
    events = pd.DataFrame(rows)

    validate_calendar(events, 2020, 2020)
    events.loc[len(events)] = {"date": "2020-03-08", "event_type": "FOMC"}

    with pytest.raises(ValueError, match="scheduled FOMC count requires review"):
        validate_calendar(events, 2020, 2020)
