"""The pytest plugin: options, settings, the marker and hooks."""

# Older pytest versions don't have every type named below, so don't look them up at run time.
from __future__ import annotations

# Move the clock first: in a pytest-xdist worker, this is the earliest chance to do it.
from pytest_timebomb import _clock

_clock.start_from_env()

import os  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
from collections.abc import Generator, Sequence  # noqa: E402
from datetime import datetime  # noqa: E402
from functools import partial  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

import pytest  # noqa: E402

from pytest_timebomb import _dates, _recorder, _report, _runner, _search  # noqa: E402

EXIT_TIME_BOMBS = 10
"""Every test passes now, but at least one fails on a later date."""

EXIT_CHECK_FAILED = 11
"""Every test passes now, but the later dates couldn't all be checked."""

# Copied while plugins load, before pytest adds the test folders to it.
_SYS_PATH = list(sys.path)


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("timebomb", "finding tests that will fail on a future date")
    group.addoption(
        "--timebomb",
        action="store_true",
        help="After the normal run, rerun the passing tests with the clock moved to future dates.",
    )
    group.addoption(
        "--timebomb-at",
        action="append",
        metavar="DATE",
        help=f"A date to try instead of the default ones. Can be repeated. Turns on --timebomb. "
        f"Use {_dates.HELP}.",
    )
    group.addoption(
        "--timebomb-json",
        metavar="PATH",
        help="Also write the results to this file as JSON. Turns on --timebomb.",
    )
    parser.addini(
        "timebomb_dates",
        "Dates for --timebomb to try, written as for --timebomb-at.",
        type="linelist",
        default=["defaults"],
    )
    parser.addini(
        "timebomb_json", "File for --timebomb to write its results to, relative to this file."
    )
    parser.addini(
        "timebomb_timeout",
        "The most seconds that one --timebomb rerun may take. By default, 300 or ten times as "
        "long as the normal run, whichever is longer.",
    )


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "timebomb_ok(reason): accept that this test will fail on a future date. --timebomb still "
        "lists it, but doesn't fail because of it.",
    )
    workerinput: dict[str, Any] | None = getattr(config, "workerinput", None)
    if workerinput is not None:
        if _recorder.WORKER_KEY in workerinput:
            _recorder.prepare(config, workerinput[_recorder.WORKER_KEY])
        return
    is_rerun = any(
        isinstance(plugin, _recorder.Recorder) for plugin in config.pluginmanager.get_plugins()
    )
    option = config.option
    wanted = option.timebomb or option.timebomb_at or option.timebomb_json
    if wanted and not is_rerun:
        config.pluginmanager.register(Finder(config), "timebomb-finder")


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    return True if _recorder.is_not_needed(config, collection_path) else None


def pytest_itemcollected(item: pytest.Item) -> None:
    _recorder.note_position(item)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    _recorder.select_items(config, items)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_protocol() -> None:
    _clock.stay_on_date()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item,
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    # pytest-xdist sends extra attributes back to the main process.
    report.timebomb_id = _recorder.original_id(item)  # type: ignore[attr-defined]
    report.timebomb_position = _recorder.position(item)  # type: ignore[attr-defined]
    if marker := item.get_closest_marker("timebomb_ok"):
        reason = marker.kwargs.get("reason", marker.args[0] if marker.args else "")
        report.timebomb_ok = str(reason or "").strip()  # type: ignore[attr-defined]
    return report


class Finder:
    """Notes what passes in the normal run, then looks for later dates where it fails."""

    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.started = time.monotonic()
        self.specs: list[str] = config.option.timebomb_at or config.getini("timebomb_dates")
        try:
            _dates.resolve(self.specs, datetime.now())
        except _dates.DateError as error:
            raise pytest.UsageError(f"pytest-timebomb: {error}") from None
        self.timeout = _read_timeout(config.getini("timebomb_timeout"))
        self.json_path = _json_path(config)

        self.collected: list[str] = []
        self.positions: dict[str, int] = {}
        self.tests: dict[str, _report.TestInfo] = {}
        self.not_passed: set[str] = set()
        self.report: _report.Report | None = None

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.collected = [item.nodeid for item in session.items]

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, ids: Sequence[str]) -> None:
        """pytest-xdist: every worker finds the same tests, and the main process finds none."""
        self.collected = list(ids)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self.positions[report.nodeid] = getattr(report, "timebomb_position", 0)
        if not report.passed:
            self.not_passed.add(report.nodeid)
        elif report.when == "call":
            file, line, _ = report.location
            self.tests[report.nodeid] = _report.TestInfo(
                file=file.replace("\\", "/"),
                line=None if line is None else line + 1,
                accepted=getattr(report, "timebomb_ok", None),
            )

    # Last, so that other plugins have saved the results of the normal run.
    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        now = datetime.now()
        tests = {id: info for id, info in self.tests.items() if id not in self.not_passed}
        report = self.report = _report.Report(now, self.config.rootpath, tests)
        outcome = report.outcome
        if session.exitstatus in (pytest.ExitCode.INTERRUPTED, pytest.ExitCode.INTERNAL_ERROR):
            outcome.problem = "the normal run was stopped early"
        elif tests:
            started = time.monotonic()
            moments, report.past_dates = _dates.resolve(self.specs, now)
            if not moments:
                outcome.problem = "all of the chosen dates have gone by"
            else:
                runner = self._make_runner(started - self.started)
                try:
                    report.outcome = outcome = self._find(runner, now, moments, list(tests))
                except KeyboardInterrupt:
                    outcome.problem = "it was interrupted"
                    session.exitstatus = pytest.ExitCode.INTERRUPTED
                report.reruns = runner.count
                report.dates_not_needed = len(outcome.tried) < len(moments)
            report.seconds = time.monotonic() - started

        if self.json_path:
            try:
                report.write_json(self.json_path)
            except OSError as error:
                outcome.problem = outcome.problem or f"can't write the JSON file: {error}"
        if session.exitstatus == pytest.ExitCode.OK:
            if outcome.problem:
                session.exitstatus = EXIT_CHECK_FAILED
            elif report.time_bombs:
                session.exitstatus = EXIT_TIME_BOMBS

    def _make_runner(self, normal_run_seconds: float) -> _runner.Runner:
        config = self.config
        return _runner.Runner(
            args=config.invocation_params.args,
            cwd=config.invocation_params.dir,
            sys_path=_SYS_PATH,
            timeout=self.timeout or max(300, 10 * normal_run_seconds),
            extra_args=["--no-cov"] if config.pluginmanager.hasplugin("_cov") else [],
            workers=getattr(config.option, "numprocesses", None) or 0,
            collected=sorted(self.collected, key=lambda test: self.positions.get(test, 0)),
        )

    def _find(
        self,
        runner: _runner.Runner,
        now: datetime,
        moments: Sequence[_dates.Moment],
        tests: Sequence[str],
    ) -> _search.Outcome:
        # Neither of these exists with `-p no:terminal`.
        quiet = getattr(self.config.option, "verbose", 0) < 0
        terminal: Any = self.config.pluginmanager.get_plugin("terminalreporter")

        def run(
            when: datetime, some: Sequence[str], why: str, move_files: bool = False
        ) -> _search.RunResult:
            if terminal is not None and not quiet:
                terminal.ensure_newline()
                if terminal._tw.width_of_current_line:  # After pytest-xdist's progress.
                    terminal.write_line("")
                count = f"{len(some)} test{'s' if len(some) > 1 else ''}"
                terminal.write_line(f"timebomb: {count} at {_report.show_minute(when)} ({why})")
            return runner.run(when, some, move_files=move_files)

        return _search.search(run, now, moments, tests, partial(run, move_files=True))

    def pytest_terminal_summary(self, terminalreporter: pytest.TerminalReporter) -> None:
        if self.report is None:
            return
        self.report.write_terminal(terminalreporter)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            self.report.write_annotations(terminalreporter)
        self.report.write_job_summary()


def _read_timeout(text: str) -> float | None:
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        seconds = 0
    if not 0 < seconds < float("inf"):
        raise pytest.UsageError(
            f"pytest-timebomb: timebomb_timeout must be a number of seconds above 0, not {text!r}"
        )
    return seconds


def _json_path(config: pytest.Config) -> Path | None:
    if config.option.timebomb_json:
        return config.invocation_params.dir / str(config.option.timebomb_json)
    if setting := config.getini("timebomb_json"):
        if setting in ("True", "False"):  # What pytest makes of true and false in TOML.
            raise pytest.UsageError("pytest-timebomb: timebomb_json must be a file name")
        folder = config.inipath.parent if config.inipath else config.rootpath
        return folder / str(setting)
    return None
