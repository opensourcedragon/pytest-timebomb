"""Work out which future moments to try."""

import calendar
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

DEFAULT_SPECS = ("tomorrow", "1m", "1y", "leap-day")
"""What ``defaults`` stands for."""

WEEKDAYS = {name.lower(): index for index, name in enumerate(calendar.day_name)}

MAX_YEARS = 100

HELP = (
    "tomorrow, monday through sunday, 10d, 2w, 6m, 1y, leap-day, year-end, dst:Europe/London, 2030-01-31, "
    "2030-01-31T18:00 or defaults"
)


class DateError(ValueError):
    """A date was written in a way we don't understand."""


@dataclass(frozen=True)
class Moment:
    """A future local time to run the tests at, and what to call it."""

    label: str
    when: datetime


def add_months(start: datetime, months: int) -> datetime:
    """Move forward by whole months, using the month's last day if the day doesn't exist."""
    years, month_index = divmod(start.month - 1 + months, 12)
    year, month = start.year + years, month_index + 1
    day = min(start.day, calendar.monthrange(year, month)[1])
    return start.replace(year=year, month=month, day=day)


def next_leap_day(start: datetime) -> datetime:
    """Return the first 29 February after ``start``, at the same time of day."""
    year = start.year
    while True:
        if calendar.isleap(year):
            leap_day = start.replace(year=year, month=2, day=29)
            if leap_day > start:
                return leap_day
        year += 1


def next_year_end(start: datetime) -> datetime:
    """Return the start of the next last minute of a year."""
    end = datetime(start.year, 12, 31, 23, 59)
    return end if end > start else end.replace(year=start.year + 1)


def next_clock_changes(start: datetime, zone_name: str, count: int = 2) -> list[datetime]:
    """Return when the clocks next change in a time zone, as UTC times to the minute."""
    try:
        zone = ZoneInfo(zone_name)
    except (OSError, ValueError) as error:  # ZoneInfoNotFoundError is a KeyError
        raise DateError(f"can't load the time zone {zone_name!r}: {error}") from None
    except KeyError:
        raise DateError(
            f"unknown time zone {zone_name!r}. Use a name such as Europe/London. If the name is "
            "right, this computer may have no time zone data: try `pip install tzdata`"
        ) from None

    def offset(minute: int) -> timedelta | None:
        return (first + timedelta(minutes=minute)).astimezone(zone).utcoffset()

    first = start.astimezone(UTC).replace(second=0, microsecond=0)
    changes: list[datetime] = []
    day = 24 * 60
    for before in range(0, 2 * 366 * day, day):
        low, high = before, before + day
        if offset(low) == offset(high):
            continue
        while high - low > 1:
            middle = (low + high) // 2
            if offset(middle) == offset(low):
                low = middle
            else:
                high = middle
        changes.append(first + timedelta(minutes=high))
        if len(changes) == count:
            break
    if not changes:
        raise DateError(f"the clocks don't change in {zone_name} in the next two years")
    return changes


def _count_of(unit: str) -> Callable[[datetime, int], datetime]:
    return {
        "d": lambda now, n: now + timedelta(days=n),
        "w": lambda now, n: now + timedelta(weeks=n),
        "m": add_months,
        "y": lambda now, n: add_months(now, 12 * n),
    }[unit]


def parse(spec: str, now: datetime) -> list[Moment]:
    """Turn one date choice into moments. ``now`` is a naive local time.

    Only a fixed date can give a moment that isn't in the future.
    """
    spec = spec.strip()
    if spec == "defaults":
        return [moment for default in DEFAULT_SPECS for moment in parse(default, now)]
    if spec == "tomorrow":
        return [Moment("tomorrow", now + timedelta(days=1))]
    if spec in WEEKDAYS:
        days = (WEEKDAYS[spec] - now.weekday()) % 7 or 7
        return [Moment(f"next {spec}", now + timedelta(days=days))]
    if spec == "leap-day":
        return [Moment("next 29 February", next_leap_day(now))]
    if spec == "year-end":
        return [Moment("last minute of the year", next_year_end(now))]

    if spec.startswith("dst:"):
        zone_name = spec.removeprefix("dst:")
        if not zone_name:
            raise DateError("dst: needs a time zone after it, such as dst:Europe/London")
        half_hour = timedelta(minutes=30)
        return [
            Moment(f"30 minutes {side} a clock change in {zone_name}", when)
            for change in next_clock_changes(now, zone_name)
            for side, moment in (("before", change - half_hour), ("after", change + half_hour))
            # Unlike astimezone(), fromtimestamp() sets the fold when clocks go back.
            if (when := datetime.fromtimestamp(moment.timestamp())) > now
        ]

    if match := re.fullmatch(r"([1-9]\d{0,4})([dwmy])", spec):
        number, unit = int(match[1]), match[2]
        name = {"d": "day", "w": "week", "m": "month", "y": "year"}[unit]
        label = f"{number} {name}{'s' if number > 1 else ''} ahead"
        try:
            return [_check_range(spec, Moment(label, _count_of(unit)(now, number)), now)]
        except (OverflowError, ValueError):
            raise _too_far(spec) from None

    if re.fullmatch(r"\d{4}-\d\d-\d\d([T ]\d\d:\d\d)?", spec):
        try:
            when = datetime.fromisoformat(spec)
        except ValueError as error:
            raise DateError(f"{spec!r} isn't a real date: {error}") from None
        if len(spec) == len("2030-01-31"):
            when = datetime.combine(when.date(), now.time())
        return [_check_range(spec, Moment(spec, when), now)]

    raise DateError(f"don't understand the date {spec!r}. Use one of: {HELP}")


def _too_far(spec: str) -> DateError:
    return DateError(f"{spec!r} is more than {MAX_YEARS} years ahead")


def _check_range(spec: str, moment: Moment, now: datetime) -> Moment:
    if moment.when.year > now.year + MAX_YEARS:
        raise _too_far(spec)
    return moment


def resolve(specs: Sequence[str], now: datetime) -> tuple[list[Moment], list[str]]:
    """Return the moments to try, earliest first, and the fixed dates that have gone by."""
    moments: dict[tuple[datetime, int], Moment] = {}
    past: list[str] = []
    for spec in specs:
        for moment in parse(spec, now):
            if moment.when > now:
                # The fold tells apart the two times an hour happens when clocks go back.
                moments.setdefault((moment.when, moment.when.fold), moment)
            else:
                past.append(moment.label)
    return sorted(moments.values(), key=lambda moment: moment.when.timestamp()), past
