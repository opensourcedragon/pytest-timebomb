"""Show the results: in the terminal, as JSON, and as notes on GitHub."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any

import pytest

from pytest_timebomb._search import Outcome, TimeBomb

JSON_FORMAT = 1
"""Goes up if a change to the JSON file could break something that reads it."""


@dataclass
class TestInfo:
    """What the normal run told us about a test."""

    __test__ = False  # Not a test, whatever its name says.

    file: str
    """Relative to pytest's root folder."""
    line: int | None
    accepted: str | None
    """The reason given to the timebomb_ok marker. Empty if it was left out."""


@dataclass
class Report:
    """Everything there is to say at the end."""

    now: datetime
    rootpath: Path
    tests: dict[str, TestInfo] = field(default_factory=dict)
    outcome: Outcome = field(default_factory=Outcome)
    past_dates: list[str] = field(default_factory=list)
    dates_not_needed: bool = False
    """Whether every test had failed before the last date was reached."""
    reruns: int = 0
    seconds: float = 0

    @property
    def time_bombs(self) -> list[TimeBomb]:
        """The ones that nobody has accepted."""
        return [bomb for bomb in self.outcome.time_bombs if not self.tests[bomb.test].accepted]

    @property
    def accepted(self) -> list[TimeBomb]:
        return [bomb for bomb in self.outcome.time_bombs if self.tests[bomb.test].accepted]

    def write_terminal(self, terminal: pytest.TerminalReporter) -> None:
        terminal.section("time bombs")
        outcome = self.outcome
        for bomb in self.time_bombs:
            terminal.write_line(f"{bomb.test} {_headline(bomb)}", red=True)
            place = f" ({where})" if (where := place_of_error(bomb.error)) else ""
            terminal.write_line(
                f"    clock at {show_minute(bomb.fails_at)}: {main_error(bomb.error)}{place}"
            )
            if terminal.verbosity > 0:
                for line in bomb.error.splitlines():
                    terminal.write_line(f"    | {line}".rstrip())
            if self.tests[bomb.test].accepted == "":
                terminal.write_line(
                    "    Its timebomb_ok marker is ignored because it has no reason. Write "
                    '@pytest.mark.timebomb_ok(reason="...")'
                )
        for bomb in self.accepted:
            reason = self.tests[bomb.test].accepted
            terminal.write_line(f"{bomb.test} {_headline(bomb)}. Accepted: {reason}", yellow=True)

        for test, why in outcome.unconfirmed.items():
            terminal.write_line(
                f"{test} failed on a later date, but isn't reported: {why}", yellow=True
            )
        for test, dates in outcome.not_checked.items():
            days = _join_dates(dates)
            terminal.write_line(
                f"{test} couldn't be checked: pytest didn't find it on {days}", yellow=True
            )
        for spec in self.past_dates:
            terminal.write_line(f"{spec} has gone by, so it wasn't tried", yellow=True)

        if outcome.problem:
            terminal.write_line(
                f"The check for time bombs didn't finish: {outcome.problem}", red=True
            )
        elif not self.tests:
            terminal.write_line("No passing tests to check.")
        else:
            count = len(self.time_bombs)
            found = f"{count} found" if count else "None found"
            if self.accepted:
                found += f", apart from {len(self.accepted)} accepted"
            if missing := len(outcome.not_checked):
                tests = "1 test" if missing == 1 else f"{missing} tests"
                found += f", but {tests} couldn't be checked on every date"
            dates_tried = _join_dates([moment.when for moment in outcome.tried])
            if self.dates_not_needed:
                dates_tried += " (every test had failed by then, so later dates weren't needed)"
            terminal.write_line(
                f"{found}. Dates tried: {dates_tried}. "
                f"{self.reruns} reruns took {self.seconds:.1f}s",
                green=not count and not missing,
                yellow=not count and bool(missing),
                red=bool(count),
            )
        if self.time_bombs and terminal.verbosity <= 0:
            terminal.write_line("Add -v to see each error in full.")

    def write_annotations(self, terminal: pytest.TerminalReporter) -> None:
        """Ask GitHub Actions to show each time bomb next to its test."""
        workspace = Path(os.environ.get("GITHUB_WORKSPACE") or self.rootpath)
        terminal.ensure_newline()
        for bomb in self.time_bombs:
            info = self.tests[bomb.test]
            path = self.rootpath / info.file
            if path.is_relative_to(workspace):
                path = path.relative_to(workspace)
            place = f"file={_escape_property(path.as_posix())}"
            if info.line is not None:
                place += f",line={info.line}"
            message = f"{bomb.test} {_headline(bomb)}\n{main_error(bomb.error)}"
            terminal.write_line(f"::error {place},title=Time bomb::{_escape(message)}")
        if self.outcome.problem:
            message = f"The check for time bombs didn't finish: {self.outcome.problem}"
            terminal.write_line(f"::error title=pytest-timebomb::{_escape(message)}")

    def write_job_summary(self) -> None:
        """Append the results to the GitHub Actions step summary."""
        path = os.environ.get("GITHUB_STEP_SUMMARY")
        if not path:
            return
        with Path(path).open("a", encoding="utf-8") as summary:
            if self.outcome.problem:
                summary.write(f"\nThe check didn't finish. {_cell(self.outcome.problem)}\n")
            elif not self.outcome.time_bombs:
                dates = _join_dates([moment.when for moment in self.outcome.tried])
                summary.write(f"\nNo time bombs found. Dates tried: {dates or 'none'}.\n")
            if bombs := self.time_bombs:
                summary.write(
                    "\n### Time bombs\n\n| Test | First fails on | Error |\n| --- | --- | --- |\n"
                )
                for bomb in bombs:
                    error = _cell(main_error(bomb.error))
                    summary.write(f"| {_cell(bomb.test)} | {bomb.fails_at.date()} | {error} |\n")
            if accepted := self.accepted:
                summary.write(
                    "\n### Accepted time bombs\n\n"
                    "| Test | First fails on | Reason |\n| --- | --- | --- |\n"
                )
                for bomb in accepted:
                    reason = _cell(self.tests[bomb.test].accepted or "")
                    summary.write(f"| {_cell(bomb.test)} | {bomb.fails_at.date()} | {reason} |\n")

    def write_json(self, path: Path) -> None:
        outcome = self.outcome
        data: dict[str, Any] = {
            "format": JSON_FORMAT,
            "checked_at": _iso(self.now),
            "finished": outcome.problem is None,
            "problem": outcome.problem,
            "tests_checked": len(self.tests),
            "reruns": self.reruns,
            "seconds": round(self.seconds, 1),
            "dates_tried": [
                {"name": moment.label, "at": _iso(moment.when)} for moment in outcome.tried
            ],
            "dates_gone_by": self.past_dates,
            "time_bombs": [self._describe(bomb) for bomb in self.time_bombs],
            "accepted": [
                {**self._describe(bomb), "reason": self.tests[bomb.test].accepted}
                for bomb in self.accepted
            ],
            "unconfirmed": [
                {"test": test, "why": why} for test, why in outcome.unconfirmed.items()
            ],
            "not_checked": [
                {"test": test, "on": [when.date().isoformat() for when in dates]}
                for test, dates in outcome.not_checked.items()
            ],
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def _describe(self, bomb: TimeBomb) -> dict[str, Any]:
        info = self.tests[bomb.test]
        return {
            "test": bomb.test,
            "file": info.file,
            "line": info.line,
            "first_fails_on": bomb.fails_at.date().isoformat(),
            "seen_failing_at": _iso(bomb.fails_at),
            "found_by": bomb.found_by.label,
            "error": main_error(bomb.error),
        }


def _headline(bomb: TimeBomb) -> str:
    return f"passes now, first fails on {bomb.fails_at.date().isoformat()}"


def main_error(text: str) -> str:
    """Pick the most useful line from pytest's description of a failure."""
    lines = [line for line in text.splitlines() if line.strip()]
    for line in lines:
        if line.startswith("E "):
            return line[1:].strip()
    return lines[-1].strip() if lines else "no error text"


def place_of_error(text: str) -> str:
    """Return the file and line of the failure, if pytest's description has them."""
    places = re.findall(r"^(?!E )(\S.*?:\d+): \S", text, re.MULTILINE)
    return str(places[-1]) if places else ""


def show_minute(when: datetime) -> str:
    """Include the offset from UTC only if this time happens twice, as when clocks go back."""
    text = f"{when:%Y-%m-%d %H:%M}"
    first, second = (when.replace(fold=fold).astimezone().utcoffset() for fold in (0, 1))
    return text if first == second else f"{text} UTC{when.astimezone():%z}"


def _iso(when: datetime) -> str:
    """Include the offset from UTC, so that the time is clear on another computer."""
    return when.astimezone().isoformat(timespec="seconds")


def _join_dates(dates: Sequence[datetime]) -> str:
    return ", ".join(dict.fromkeys(when.date().isoformat() for when in dates))


def _cell(text: str) -> str:
    """Keep each value in one Markdown table cell."""
    return "<br>".join(escape(text, quote=False).replace("|", "&#124;").splitlines())


def _escape(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(text: str) -> str:
    return _escape(text).replace(":", "%3A").replace(",", "%2C")
