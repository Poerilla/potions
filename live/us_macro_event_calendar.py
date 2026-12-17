"""Build a dated US macro-event calendar from official public archives.

The release-date files are suitable for causal day tags because CPI, Employment
Situation, and scheduled FOMC dates are published calendars. Fed-chair speech
and testimony rows are retained as retrospective diagnostics: the archive does
not preserve when each appearance was announced, so those rows must not become
live filters without a separate point-in-time schedule source.
"""

from __future__ import annotations

import argparse
import html
import re
from datetime import date
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set

import pandas as pd
import requests


FED_FOMC_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
FED_HISTORICAL_URL = "https://www.federalreserve.gov/monetarypolicy/fomchistorical{year}.htm"
FED_SPEECH_URL = "https://www.federalreserve.gov/newsevents/speech/{year}-speeches.htm"
FED_TESTIMONY_URL = "https://www.federalreserve.gov/newsevents/testimony/{year}-testimony.htm"
FED_LEGACY_SPEECH_URL = "https://www.federalreserve.gov/newsevents/{year}speech.htm"
FED_LEGACY_TESTIMONY_URL = "https://www.federalreserve.gov/newsevents/{year}testimony.htm"
BLS_CPI_URL = "https://www.bls.gov/bls/news-release/cpi.htm"
BLS_EMPLOYMENT_URL = "https://www.bls.gov/bls/news-release/empsit.htm"

MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "sept": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def fetch_text(url: str, timeout: int = 45) -> str:
    response = requests.get(
        url,
        headers={"User-Agent": "potions-causal-calendar/1.0 (research; official archives)"},
        timeout=timeout,
    )
    response.raise_for_status()
    return response.text


def _row(
    event_date: date,
    event_type: str,
    source: str,
    description: str,
    causal_status: str,
) -> Dict[str, object]:
    return {
        "date": event_date.isoformat(),
        "event_type": event_type,
        "source": source,
        "description": description,
        "causal_status": causal_status,
        "actionable_pre_session": causal_status == "scheduled_calendar",
    }


def parse_bls_archive_dates(
    html_text: str,
    *,
    slug: str,
    event_type: str,
    source: str,
    start_year: int,
    end_year: int,
) -> List[Dict[str, object]]:
    """Parse release dates encoded in official BLS archive filenames."""
    rows: List[Dict[str, object]] = []
    seen: Set[date] = set()
    pattern = r"archives/%s_(\d{8})" % re.escape(slug)
    for mmddyyyy in re.findall(pattern, html_text, flags=re.I):
        try:
            event_date = date(int(mmddyyyy[4:]), int(mmddyyyy[:2]), int(mmddyyyy[2:4]))
        except ValueError:
            continue
        if event_date.year < start_year or event_date.year > end_year or event_date in seen:
            continue
        seen.add(event_date)
        rows.append(
            _row(
                event_date,
                event_type,
                source,
                "%s official archive release" % event_type,
                "scheduled_calendar",
            )
        )
    return sorted(rows, key=lambda item: str(item["date"]))


def parse_current_fomc_dates(
    html_text: str, start_year: int, end_year: int
) -> List[Dict[str, object]]:
    """Parse decision days from the current Fed meeting-calendar page."""
    rows: List[Dict[str, object]] = []
    year_positions = [
        (int(match.group(1)), match.start())
        for match in re.finditer(r">(\d{4}) FOMC Meetings<", html_text)
    ]
    year_positions.sort(key=lambda item: item[1])
    for idx, (year, position) in enumerate(year_positions):
        if year < start_year or year > end_year:
            continue
        end = year_positions[idx + 1][1] if idx + 1 < len(year_positions) else len(html_text)
        section = html_text[position:end]
        pattern = re.compile(
            r'fomc-meeting__month[^>]*>\s*<strong>(.*?)</strong>.*?'
            r'fomc-meeting__date[^>]*>(.*?)</div>',
            re.S | re.I,
        )
        for month_raw, day_raw in pattern.findall(section):
            month_text = re.sub(r"<.*?>", "", html.unescape(month_raw)).strip().lower()
            day_text = re.sub(r"<.*?>", "", html.unescape(day_raw)).strip()
            if "notation vote" in day_text.lower():
                continue
            month_parts = [part.strip() for part in re.split(r"/| and ", month_text) if part.strip()]
            month_name = month_parts[-1] if month_parts else ""
            day_numbers = [int(value) for value in re.findall(r"\d+", day_text)]
            if month_name not in MONTHS or not day_numbers:
                continue
            event_year = year
            if len(month_parts) > 1 and month_name == "january" and "december" in month_parts[0]:
                event_year += 1
            try:
                event_date = date(event_year, MONTHS[month_name], day_numbers[-1])
            except ValueError:
                continue
            rows.append(
                _row(
                    event_date,
                    "FOMC",
                    FED_FOMC_URL,
                    "%s %s FOMC decision day" % (month_text.title(), day_text),
                    "scheduled_calendar",
                )
            )
    return rows


def parse_historical_fomc_dates(
    html_text: str, year: int, source: str
) -> List[Dict[str, object]]:
    """Parse regular meeting headings, excluding events not known in advance."""
    rows: List[Dict[str, object]] = []
    seen: Set[date] = set()
    headings = re.findall(r"<h[1-6][^>]*>(.*?)</h[1-6]>", html_text, flags=re.S | re.I)
    for raw_heading in headings:
        heading = re.sub(r"<.*?>", " ", html.unescape(raw_heading))
        heading = re.sub(r"\s+", " ", heading).strip()
        if not re.search(r"\bMeeting\s*-\s*%d\b" % year, heading, flags=re.I):
            continue
        lowered = heading.lower()
        if any(
            marker in lowered
            for marker in ("unscheduled", "cancelled", "notation vote")
        ):
            continue
        date_text = re.split(r"\bMeeting\b", heading, maxsplit=1, flags=re.I)[0]
        month_names = re.findall(
            r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\b",
            date_text,
            flags=re.I,
        )
        day_numbers = [int(value) for value in re.findall(r"\d+", date_text)]
        if not month_names or not day_numbers:
            continue
        month = MONTHS[month_names[-1].lower()]
        try:
            event_date = date(year, month, day_numbers[-1])
        except ValueError:
            continue
        if event_date in seen:
            continue
        seen.add(event_date)
        rows.append(
            _row(
                event_date,
                "FOMC",
                source,
                "%s decision day" % heading,
                "scheduled_calendar",
            )
        )
    return sorted(rows, key=lambda item: str(item["date"]))


def _chair_for_day(event_date: date) -> str:
    if event_date < date(2014, 2, 3):
        return "bernanke"
    if event_date < date(2018, 2, 5):
        return "yellen"
    return "powell"


def parse_chair_appearances(
    html_text: str,
    *,
    source: str,
    appearance_type: str,
    start_year: int,
    end_year: int,
) -> List[Dict[str, object]]:
    """Parse chair speech/testimony links; announcement timing remains unknown."""
    rows: List[Dict[str, object]] = []
    seen: Set[date] = set()
    pattern = r"(?:speech|testimony)/(bernanke|yellen|powell)(\d{8})[a-z]?\.(?:htm|pdf)"
    for speaker, yyyymmdd in re.findall(pattern, html_text, flags=re.I):
        try:
            event_date = date(int(yyyymmdd[:4]), int(yyyymmdd[4:6]), int(yyyymmdd[6:8]))
        except ValueError:
            continue
        if (
            event_date.year < start_year
            or event_date.year > end_year
            or event_date in seen
            or speaker.lower() != _chair_for_day(event_date)
        ):
            continue
        seen.add(event_date)
        rows.append(
            _row(
                event_date,
                "FED_CHAIR_%s" % appearance_type.upper(),
                source,
                "%s %s appearance" % (speaker.title(), appearance_type.lower()),
                "retrospective_announcement_unverified",
            )
        )
    return sorted(rows, key=lambda item: str(item["date"]))


def build_calendar(start_year: int, end_year: int) -> pd.DataFrame:
    if end_year < start_year:
        raise ValueError("end_year must be >= start_year")

    rows: List[Dict[str, object]] = []
    rows.extend(
        parse_bls_archive_dates(
            fetch_text(BLS_CPI_URL),
            slug="cpi",
            event_type="CPI",
            source=BLS_CPI_URL,
            start_year=start_year,
            end_year=end_year,
        )
    )
    rows.extend(
        parse_bls_archive_dates(
            fetch_text(BLS_EMPLOYMENT_URL),
            slug="empsit",
            event_type="NFP",
            source=BLS_EMPLOYMENT_URL,
            start_year=start_year,
            end_year=end_year,
        )
    )
    rows.extend(parse_current_fomc_dates(fetch_text(FED_FOMC_URL), start_year, end_year))

    for year in range(start_year, min(end_year, 2020) + 1):
        source = FED_HISTORICAL_URL.format(year=year)
        rows.extend(parse_historical_fomc_dates(fetch_text(source), year, source))

    for year in range(start_year, end_year + 1):
        source_groups = (
            (
                [
                    FED_SPEECH_URL.format(year=year),
                    FED_LEGACY_SPEECH_URL.format(year=year),
                ],
                "speech",
            ),
            (
                [
                    FED_TESTIMONY_URL.format(year=year),
                    FED_LEGACY_TESTIMONY_URL.format(year=year),
                ],
                "testimony",
            ),
        )
        for sources, appearance_type in source_groups:
            page = ""
            source = sources[0]
            for candidate in sources:
                try:
                    page = fetch_text(candidate)
                    source = candidate
                    break
                except requests.RequestException:
                    continue
            if not page:
                continue
            rows.extend(
                parse_chair_appearances(
                    page,
                    source=source,
                    appearance_type=appearance_type,
                    start_year=start_year,
                    end_year=end_year,
                )
            )

    if not rows:
        raise RuntimeError("official sources returned no event dates")
    events = pd.DataFrame(rows)
    events = events.drop_duplicates(["date", "event_type"]).sort_values(
        ["date", "event_type"]
    )
    return events.reset_index(drop=True)


def validate_calendar(events: pd.DataFrame, start_year: int, end_year: int) -> None:
    required = {"CPI", "NFP", "FOMC"}
    missing = required.difference(set(events["event_type"].astype(str)))
    if missing:
        raise ValueError("calendar is missing required event types: %s" % sorted(missing))
    dates = pd.to_datetime(events["date"], errors="raise")
    if int(dates.dt.year.min()) > start_year or int(dates.dt.year.max()) < end_year:
        raise ValueError(
            "calendar coverage %s..%s does not span requested %s..%s"
            % (dates.dt.year.min(), dates.dt.year.max(), start_year, end_year)
        )
    dated = events.assign(year=dates.dt.year)
    counts = dated.groupby(["year", "event_type"]).size()
    for year in range(start_year, end_year + 1):
        for event_type, minimum in (("CPI", 10), ("NFP", 10), ("FOMC", 7)):
            count = int(counts.get((year, event_type), 0))
            if count < minimum:
                raise ValueError(
                    "calendar coverage too thin for %s %d: %d rows (minimum %d)"
                    % (event_type, year, count, minimum)
                )
            if event_type == "FOMC":
                expected = 7 if year == 2020 else 8
                if count != expected:
                    raise ValueError(
                        "scheduled FOMC count requires review for %d: %d rows (expected %d)"
                        % (year, count, expected)
                    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-year", type=int, default=2010)
    parser.add_argument("--end-year", type=int, default=date.today().year)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    events = build_calendar(args.start_year, args.end_year)
    validate_calendar(events, args.start_year, args.end_year)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    events.to_csv(args.output, index=False)
    counts = events.groupby(["event_type", "causal_status"]).size().reset_index(name="count")
    print(counts.to_string(index=False))
    print("Wrote %s (%d rows)" % (args.output, len(events)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
