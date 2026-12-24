import re
from datetime import UTC, datetime

import pytest

from pytest_timebomb import _dates
from pytest_timebomb._dates import add_months, next_leap_day

NOW = datetime(2026, 12, 24, 9, 30)


@pytest.mark.parametrize(
    ("start", "months", "expected"),
    [
        (datetime(2026, 12, 24, 9), 1, datetime(2027, 1, 24, 9)),
        (datetime(2027, 1, 31), 1, datetime(2027, 2, 28)),
        (datetime(2028, 1, 31), 1, datetime(2028, 2, 29)),
        (datetime(2028, 2, 29), 12, datetime(2029, 2, 28)),
        (datetime(2026, 11, 30), 1, datetime(2026, 12, 30)),
    ],
)
def test_add_months(start: datetime, months: int, expected: datetime) -> None:
    assert add_months(start, months) == expected


@pytest.mark.parametrize(
    ("start", "expected"),
    [
        (datetime(2026, 12, 24, 9), datetime(2028, 2, 29, 9)),
        (datetime(2028, 2, 28, 9), datetime(2028, 2, 29, 9)),
        (datetime(2028, 2, 29, 9), datetime(2032, 2, 29, 9)),
        (datetime(2096, 3, 1), datetime(2104, 2, 29)),
    ],
)
def test_next_leap_day(start: datetime, expected: datetime) -> None:
    assert next_leap_day(start) == expected


def resolve(*specs: str, now: datetime = NOW) -> list[tuple[str, datetime]]:
    return [(moment.label, moment.when) for moment in _dates.resolve(specs, now)[0]]


def test_default_dates_are_in_order() -> None:
    assert resolve("defaults", now=datetime(2028, 2, 27, 9)) == [
        ("tomorrow", datetime(2028, 2, 28, 9)),
        ("next 29 February", datetime(2028, 2, 29, 9)),
        ("1 month ahead", datetime(2028, 3, 27, 9)),
        ("1 year ahead", datetime(2029, 2, 27, 9)),
    ]


@pytest.mark.parametrize(
    ("spec", "label", "when"),
    [
        ("tomorrow", "tomorrow", datetime(2026, 12, 25, 9, 30)),
        ("1d", "1 day ahead", datetime(2026, 12, 25, 9, 30)),
        ("10d", "10 days ahead", datetime(2027, 1, 3, 9, 30)),
        ("2w", "2 weeks ahead", datetime(2027, 1, 7, 9, 30)),
        ("6m", "6 months ahead", datetime(2027, 6, 24, 9, 30)),
        ("5y", "5 years ahead", datetime(2031, 12, 24, 9, 30)),
        ("leap-day", "next 29 February", datetime(2028, 2, 29, 9, 30)),
        ("year-end", "last minute of the year", datetime(2026, 12, 31, 23, 59)),
        ("2030-01-31", "2030-01-31", datetime(2030, 1, 31, 9, 30)),
        ("2030-01-31T18:00", "2030-01-31T18:00", datetime(2030, 1, 31, 18)),
        (" 2030-01-31 18:00 ", "2030-01-31 18:00", datetime(2030, 1, 31, 18)),
    ],
)
def test_ways_to_write_a_date(spec: str, label: str, when: datetime) -> None:
    assert resolve(spec) == [(label, when)]


def test_year_end_during_the_last_minute_means_next_year() -> None:
    now = datetime(2026, 12, 31, 23, 59, 30)
    assert resolve("year-end", now=now) == [
        ("last minute of the year", datetime(2027, 12, 31, 23, 59))
    ]


def test_same_date_twice_is_tried_once() -> None:
    assert len(resolve("tomorrow", "1d", "2026-12-25")) == 1


def test_dates_that_have_gone_by_are_kept_apart() -> None:
    moments, past = _dates.resolve(["2020-01-01", "2026-12-24", "tomorrow"], NOW)
    assert [moment.label for moment in moments] == ["tomorrow"]
    assert past == ["2020-01-01", "2026-12-24"]


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("yesterday", "don't understand the date 'yesterday'"),
        ("", "don't understand the date ''"),
        ("0d", "don't understand the date '0d'"),
        ("-1d", "don't understand the date '-1d'"),
        ("2030-02-30", "'2030-02-30' isn't a real date"),
        ("2030-01-31T25:00", "'2030-01-31T25:00' isn't a real date"),
        ("99999y", "more than 100 years ahead"),
        ("99999w", "more than 100 years ahead"),
        ("9999-01-01", "more than 100 years ahead"),
        ("dst:", "dst: needs a time zone after it"),
        ("dst:Mars/Base", "unknown time zone 'Mars/Base'"),
        ("dst:../../etc/passwd", "can't load the time zone"),
        ("dst:Asia/Tokyo", "the clocks don't change in Asia/Tokyo"),
    ],
)
def test_bad_dates_are_explained(spec: str, message: str) -> None:
    with pytest.raises(_dates.DateError, match=re.escape(message)):
        _dates.resolve([spec], NOW)


@pytest.mark.parametrize(
    ("zone", "changes"),
    [
        ("Europe/London", [datetime(2027, 3, 28, 1), datetime(2027, 10, 31, 1)]),
        ("America/New_York", [datetime(2027, 3, 14, 7), datetime(2027, 11, 7, 6)]),
        # Clocks here move by 30 minutes, at 2am local time.
        ("Australia/Lord_Howe", [datetime(2027, 4, 3, 15), datetime(2027, 10, 2, 15, 30)]),
    ],
)
def test_clock_changes_are_found_to_the_minute(zone: str, changes: list[datetime]) -> None:
    start = datetime(2026, 12, 24, 9, 30, 12, tzinfo=UTC).astimezone().replace(tzinfo=None)
    assert _dates.next_clock_changes(start, zone) == [c.replace(tzinfo=UTC) for c in changes]


def test_clock_changes_are_tried_on_both_sides() -> None:
    moments, _ = _dates.resolve(["dst:Europe/London"], NOW)
    assert [(m.when.astimezone(UTC).replace(tzinfo=None), m.label) for m in moments] == [
        (datetime(2027, 3, 28, 0, 30), "30 minutes before a clock change in Europe/London"),
        (datetime(2027, 3, 28, 1, 30), "30 minutes after a clock change in Europe/London"),
        (datetime(2027, 10, 31, 0, 30), "30 minutes before a clock change in Europe/London"),
        (datetime(2027, 10, 31, 1, 30), "30 minutes after a clock change in Europe/London"),
    ]


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        ("friday", datetime(2026, 12, 25, 9, 30)),
        ("monday", datetime(2026, 12, 28, 9, 30)),
        ("thursday", datetime(2026, 12, 31, 9, 30)),
    ],
)
def test_weekdays_always_select_the_next_occurrence(day: str, expected: datetime) -> None:
    assert resolve(day) == [(f"next {day}", expected)]
