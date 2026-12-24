"""End-to-end tests: each one runs pytest on a small project, as a user would."""

import json
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import time_machine

from pytest_timebomb import _clock
from pytest_timebomb.plugin import EXIT_CHECK_FAILED, EXIT_TIME_BOMBS

# Far enough away to pass now and tomorrow. It's soon because each date in between that has
# to be searched makes these tests slower; test_search.py covers longer searches.
EXPIRY = date.today() + timedelta(days=3)

SUITE = f"""
from datetime import date, datetime

IMPORTED_ON = date.today()
EXPIRY = date({EXPIRY.year}, {EXPIRY.month}, {EXPIRY.day})

def test_expires():
    assert date.today() < EXPIRY

def test_expires_using_import_time():
    assert IMPORTED_ON < EXPIRY

def test_harmless():
    assert datetime.now().year >= 2026
"""

FOUND = f"passes now, first fails on {EXPIRY}"
AFTER_EXPIRY = f"date.today() >= date({EXPIRY.year}, {EXPIRY.month}, {EXPIRY.day})"
XDIST = pytest.mark.parametrize("extra", [(), ("-n2",)], ids=["plain", "xdist"])


@pytest.fixture(autouse=True)
def not_on_github(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make these tests behave the same in our own CI as anywhere else."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


def run(pytester: pytest.Pytester, *args: str) -> pytest.RunResult:
    return pytester.runpytest_subprocess(*args)


def run_json(pytester: pytest.Pytester, *args: str) -> tuple[pytest.RunResult, dict[str, Any]]:
    """Try one date after EXPIRY, unless the test chooses its own, and return the JSON too."""
    if not any(arg.startswith("--timebomb-at") for arg in args):
        args = ("--timebomb-at=5d", *args)
    # Ours go first, because one test ends its arguments with "--" and a file name.
    result = run(pytester, "--timebomb", "--timebomb-json=out.json", *args)
    return result, json.loads(Path(pytester.path, "out.json").read_text(encoding="utf-8"))


def names(entries: list[dict[str, Any]]) -> list[str]:
    return sorted(entry["test"].split("::")[-1] for entry in entries)


def test_does_nothing_unless_asked(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(SUITE)
    result = run(pytester)
    assert result.ret == 0
    result.stdout.no_fnmatch_line("*time bombs*")


# --- What counts as a time bomb ---


@XDIST
def test_finds_time_bombs(pytester: pytest.Pytester, extra: tuple[str, ...]) -> None:
    pytester.makepyfile(test_suite=SUITE)
    result = run(pytester, "--timebomb", *extra)
    assert result.ret == EXIT_TIME_BOMBS
    result.assert_outcomes(passed=3)
    result.stdout.fnmatch_lines_random(
        [
            f"test_suite.py::test_expires {FOUND}",
            f"test_suite.py::test_expires_using_import_time {FOUND}",
            f"    clock at {EXPIRY} ??:??: *assert *",
            "2 found. Dates tried: *",
        ]
    )
    result.stdout.no_fnmatch_line("*test_harmless passes now*")


def test_clock_moves_before_conftest_is_imported(pytester: pytest.Pytester) -> None:
    pytester.makeconftest("from datetime import date\nSTARTED = date.today()")
    pytester.makepyfile(
        f"""
        from datetime import date
        from conftest import STARTED

        def test_conftest_date():
            assert STARTED < date({EXPIRY.year}, {EXPIRY.month}, {EXPIRY.day})
        """
    )
    result = run(pytester, "--timebomb")
    assert result.ret == EXIT_TIME_BOMBS
    result.stdout.fnmatch_lines([f"*::test_conftest_date {FOUND}"])


def test_harmless_suite(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("def test_fine(): pass")
    result = run(pytester, "--timebomb")
    assert result.ret == 0
    result.stdout.fnmatch_lines(["None found. Dates tried: *"])


def test_test_that_already_fails_is_not_a_time_bomb(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("def test_fine(): pass\ndef test_broken(): assert False")
    result = run(pytester, "--timebomb")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.no_fnmatch_line("*passes now*")


def test_flaky_test_is_not_a_time_bomb(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        from pathlib import Path

        def test_fails_every_second_time():
            count = Path(__file__).with_name("count.txt")
            runs = len(count.read_text()) if count.exists() else 0
            count.write_text("x" * (runs + 1))
            assert runs % 2 == 0
        """
    )
    result, data = run_json(pytester)
    assert result.ret == 0
    assert data["time_bombs"] == []
    assert names(data["unconfirmed"]) == ["test_fails_every_second_time"]
    result.stdout.fnmatch_lines(["*failed on a later date, but isn't reported: *"])


@XDIST
def test_file_that_breaks_later_does_not_hide_others(
    pytester: pytest.Pytester, extra: tuple[str, ...]
) -> None:
    pytester.makepyfile(
        test_a_breaks=f"""
        from datetime import date
        if {AFTER_EXPIRY}: raise RuntimeError("licence expired")
        def test_anything(): pass
        """,
        test_b_suite=SUITE,
    )
    result, data = run_json(pytester, *extra)
    assert result.ret == EXIT_TIME_BOMBS
    assert names(data["time_bombs"]) == [
        "test_anything",
        "test_expires",
        "test_expires_using_import_time",
    ]
    assert {bomb["first_fails_on"] for bomb in data["time_bombs"]} == {str(EXPIRY)}
    result.stdout.fnmatch_lines([f"*::test_anything {FOUND}", "*licence expired*"])


@pytest.mark.parametrize("folder", [".", "sub"])
def test_conftest_that_breaks_later(pytester: pytest.Pytester, folder: str) -> None:
    path = pytester.path / folder
    path.mkdir(exist_ok=True)
    path.joinpath("conftest.py").write_text(
        f"from datetime import date\nif {AFTER_EXPIRY}: raise RuntimeError('licence expired')\n"
    )
    path.joinpath("test_inside.py").write_text("def test_inside(): pass\n")
    pytester.makepyfile(test_top="def test_top(): pass")
    result, data = run_json(pytester)
    assert result.ret == EXIT_TIME_BOMBS
    affected = ["test_inside", "test_top"] if folder == "." else ["test_inside"]
    assert names(data["time_bombs"]) == affected
    assert "licence expired" in data["time_bombs"][0]["error"]
    assert data["not_checked"] == []


def test_fixture_that_fails_later(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        f"""
        import pytest
        from datetime import date

        @pytest.fixture
        def before():
            assert not {AFTER_EXPIRY}

        @pytest.fixture
        def after():
            yield
            assert not {AFTER_EXPIRY}

        def test_setup(before): pass
        def test_teardown(after): pass
        """
    )
    result, data = run_json(pytester)
    assert result.ret == EXIT_TIME_BOMBS
    assert names(data["time_bombs"]) == ["test_setup", "test_teardown"]


def test_skipped_and_expected_failures_are_left_alone(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        f"""
        import pytest
        from datetime import date

        @pytest.mark.skipif({AFTER_EXPIRY}, reason="too late")
        def test_skipped_later(): pass

        @pytest.mark.skip
        def test_skipped_now(): assert not {AFTER_EXPIRY}

        @pytest.mark.xfail
        def test_expected_to_fail(): assert False
        """
    )
    result, data = run_json(pytester)
    assert result.ret == 0
    assert (data["tests_checked"], data["time_bombs"], data["not_checked"]) == (1, [], [])


@XDIST
def test_parameters_worked_out_from_today(
    pytester: pytest.Pytester, extra: tuple[str, ...]
) -> None:
    """The IDs of these tests change with the date."""
    pytester.makepyfile(
        f"""
        import pytest
        from datetime import date, timedelta

        DAYS = [str(date.today() + timedelta(days=n)) for n in range(3)]

        @pytest.mark.parametrize("day", DAYS)
        def test_day(day):
            assert date.fromisoformat(day) <= date({EXPIRY.year}, {EXPIRY.month}, {EXPIRY.day})
        """
    )
    result, data = run_json(pytester, *extra)
    assert result.ret == EXIT_TIME_BOMBS
    assert data["not_checked"] == []
    assert {bomb["test"].split("::")[1]: bomb["first_fails_on"] for bomb in data["time_bombs"]} == {
        f"test_day[{date.today() + timedelta(days=n)}]": str(EXPIRY + timedelta(days=1 - n))
        for n in range(3)
    }


@XDIST
def test_changed_ids_in_a_shuffled_run(pytester: pytest.Pytester, extra: tuple[str, ...]) -> None:
    pytester.makeconftest(
        """
        import random

        # The date gives every pytest-xdist worker the same order.
        def pytest_collection_modifyitems(items):
            random.Random(items[0].nodeid).shuffle(items)
        """
    )
    pytester.makepyfile(
        f"""
        import pytest
        from datetime import date, timedelta

        DAYS = [date.today() + timedelta(days=number) for number in range(8)]

        @pytest.mark.parametrize("day", DAYS, ids=str)
        def test_days(day):
            assert day != DAYS[6] or not {AFTER_EXPIRY}
        """
    )
    _, data = run_json(pytester, *extra)
    assert names(data["time_bombs"]) == [f"test_days[{date.today() + timedelta(days=6)}]"]
    assert not data["unconfirmed"]


def test_says_which_tests_it_could_not_find_later(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        f"""
        import pytest
        from datetime import date

        @pytest.mark.parametrize("day", [] if {AFTER_EXPIRY} else ["a", "b"])
        def test_day(day): pass
        """
    )
    result, data = run_json(pytester)
    assert result.ret == 0
    assert names(data["not_checked"]) == ["test_day[a]", "test_day[b]"]
    result.stdout.fnmatch_lines(
        [
            "*::test_day?a? couldn't be checked: pytest didn't find it on *",
            "None found, but 2 tests couldn't be checked on every date. *",
        ]
    )


@XDIST
@pytest.mark.parametrize("by", ["setting", "option"])
def test_project_that_turns_warnings_into_errors(
    pytester: pytest.Pytester, extra: tuple[str, ...], by: str
) -> None:
    pytester.makepyfile(SUITE)
    # pytest-asyncio has a warning of its own, which has nothing to do with us.
    extra = ("-p", "no:asyncio", *extra)
    if by == "setting":
        pytester.makeini("[pytest]\nfilterwarnings = error\n")
    else:
        extra = ("-Werror", *extra)
    result, data = run_json(pytester, *extra)
    assert result.ret == EXIT_TIME_BOMBS
    assert len(data["time_bombs"]) == 2


def test_xdist_groups(pytester: pytest.Pytester) -> None:
    """Some versions of pytest-xdist add the group to the test ID."""
    pytester.makepyfile(
        f"""
        import pytest
        from datetime import date

        @pytest.mark.xdist_group("one")
        @pytest.mark.parametrize("n", [1, 2])
        def test_grouped(n): assert not {AFTER_EXPIRY}
        """
    )
    result, data = run_json(pytester, "-n2", "--dist=loadgroup")
    assert result.ret == EXIT_TIME_BOMBS
    assert len(data["time_bombs"]) == 2


def test_async_and_unittest(pytester: pytest.Pytester) -> None:
    pytest.importorskip("pytest_asyncio")
    pytester.makepyfile(
        f"""
        import asyncio, pytest, unittest
        from datetime import date

        @pytest.mark.asyncio
        async def test_async():
            await asyncio.sleep(0.01)
            assert not {AFTER_EXPIRY}

        class TestOld(unittest.TestCase):
            def test_method(self):
                self.assertFalse({AFTER_EXPIRY})
        """
    )
    _, data = run_json(pytester)
    assert names(data["time_bombs"]) == ["test_async", "test_method"]


@pytest.fixture
def real_today(monkeypatch: pytest.MonkeyPatch) -> date:
    """Run pytest with the real clock, even while --timebomb is checking these tests.

    New files always get the real date, so tests about them need the two to agree.
    """
    monkeypatch.delenv(_clock.ENV_VAR, raising=False)
    real = time_machine.escape_hatch
    return date.fromtimestamp(real.time.time()) if real.is_travelling() else date.today()


FILE_SUITE = """
import os, shutil, time
from datetime import date

def write(folder):
    folder.joinpath("a.txt").write_text("a")
    return folder / "a.txt"

def is_new(seconds):
    return abs(time.time() - seconds) < 3600

def test_path(tmp_path):
    assert is_new(write(tmp_path).stat().st_mtime)

def test_getmtime(tmp_path):
    assert is_new(os.path.getmtime(write(tmp_path)))

def test_nanoseconds_and_tuple(tmp_path):
    status = os.lstat(write(tmp_path))
    assert is_new(status.st_mtime_ns / 1e9) and is_new(status[8])

def test_open_file(tmp_path):
    with write(tmp_path).open() as file:
        assert is_new(os.fstat(file.fileno()).st_mtime)

def test_copy_keeps_date(tmp_path):
    shutil.copy2(write(tmp_path), tmp_path / "b.txt")
    assert is_new((tmp_path / "b.txt").stat().st_mtime)

def test_chosen_date(tmp_path):
    os.utime(write(tmp_path), (1000, 1000))
    assert (tmp_path / "a.txt").stat().st_mtime == 1000

def test_date_from_clock(tmp_path):
    now = time.time()
    os.utime(write(tmp_path), (now, now))
    assert is_new((tmp_path / "a.txt").stat().st_mtime)

def test_real_time_bomb(tmp_path):
    assert write(tmp_path).stat().st_size == 1
    assert date.today() < date.fromisoformat("EXPIRY")
"""


@XDIST
def test_new_files_are_not_time_bombs(
    pytester: pytest.Pytester, real_today: date, extra: tuple[str, ...]
) -> None:
    pytester.makepyfile(FILE_SUITE.replace("EXPIRY", str(real_today + timedelta(days=3))))
    _, data = run_json(pytester, *extra)
    assert names(data["time_bombs"]) == ["test_real_time_bomb"]
    assert names(data["unconfirmed"]) == [
        "test_copy_keeps_date",
        "test_getmtime",
        "test_nanoseconds_and_tuple",
        "test_open_file",
        "test_path",
    ]
    assert {entry["why"] for entry in data["unconfirmed"]} == {
        "it didn't fail when the dates on new files were moved too"
    }


def test_known_false_alarms(pytester: pytest.Pytester, real_today: date) -> None:
    """The README lists these as limitations. If one stops being reported, update it."""
    pytester.makepyfile(
        """
        import os, subprocess, sys, time

        def test_scandir(tmp_path):
            tmp_path.joinpath("a.txt").write_text("a")
            (entry,) = os.scandir(tmp_path)
            assert abs(time.time() - entry.stat().st_mtime) < 3600

        def test_other_program():
            code = "import time; print(time.time())"
            other = float(subprocess.check_output([sys.executable, "-c", code]))
            assert abs(time.time() - other) < 3600
        """
    )
    _, data = run_json(pytester)
    assert names(data["time_bombs"]) == ["test_other_program", "test_scandir"]


# --- Choosing dates ---


def test_option_replaces_the_default_dates(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(SUITE)
    result = run(pytester, "--timebomb-at=1d", "--timebomb-at=2d")
    assert result.ret == 0
    days = ", ".join(str(date.today() + timedelta(days=n)) for n in (1, 2))
    result.stdout.fnmatch_lines([f"None found. Dates tried: {days}. 2 reruns took *"])


@pytest.mark.parametrize("table", ["[pytest]", "[tool.pytest.ini_options]", "[tool.pytest]"])
def test_settings(pytester: pytest.Pytester, table: str) -> None:
    if table == "[tool.pytest]" and pytest.version_tuple < (9,):
        pytest.skip("this table is new in pytest 9")
    pytester.makepyfile(SUITE)
    if table == "[pytest]":
        settings = "timebomb_dates =\n    1d\n    2d\ntimebomb_json = reports/bombs.json\n"
        pytester.path.joinpath("pytest.ini").write_text(f"{table}\n{settings}")
    else:
        settings = 'timebomb_dates = ["1d", "2d"]\ntimebomb_json = "reports/bombs.json"\n'
        pytester.path.joinpath("pyproject.toml").write_text(f"{table}\n{settings}")
    assert run(pytester, "--timebomb", "--strict-config").ret == 0
    data = json.loads(pytester.path.joinpath("reports/bombs.json").read_text(encoding="utf-8"))
    assert [entry["name"] for entry in data["dates_tried"]] == ["1 day ahead", "2 days ahead"]


@XDIST
def test_last_minute_of_the_year_does_not_run_out(
    pytester: pytest.Pytester, extra: tuple[str, ...]
) -> None:
    pytester.makepyfile(
        """
        from datetime import datetime, timedelta
        from pytest_timebomb import _clock

        def test_slow():
            # Pretend that this takes two minutes, which goes past midnight.
            if _clock._clock is not None:
                _clock._clock.shift(timedelta(minutes=2))

        def test_same_year_in_two_minutes():
            now = datetime.now()
            assert (now + timedelta(minutes=2)).year == now.year
        """
    )
    # One worker, so that the slow test comes before the one that matters.
    result, data = run_json(pytester, "--timebomb-at=year-end", *(["-n1"] if extra else []))
    assert result.ret == EXIT_TIME_BOMBS
    assert names(data["time_bombs"]) == ["test_same_year_in_two_minutes"]
    assert data["time_bombs"][0]["seen_failing_at"][5:16] == "12-31T23:59"


def test_clock_changes_in_a_time_zone(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        from datetime import datetime, timedelta, timezone
        from zoneinfo import ZoneInfo

        def test_an_hour_from_now():
            now = datetime.now(ZoneInfo("Europe/London"))
            later = (now.astimezone(timezone.utc) + timedelta(hours=1)).astimezone(now.tzinfo)
            assert later.replace(tzinfo=None) - now.replace(tzinfo=None) == timedelta(hours=1)
        """
    )
    result, data = run_json(pytester, "--timebomb-at=dst:Europe/London")
    assert result.ret == EXIT_TIME_BOMBS
    (bomb,) = data["time_bombs"]
    assert bomb["found_by"] == "30 minutes before a clock change in Europe/London"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--timebomb-at=soon"], "pytest-timebomb: don't understand the date 'soon'. Use one of:"),
        (["--timebomb-at=dst:Nowhere"], "pytest-timebomb: unknown time zone 'Nowhere'"),
        (["-otimebomb_timeout=soon", "--timebomb"], "timebomb_timeout must be a number"),
        (["-otimebomb_timeout=0", "--timebomb"], "timebomb_timeout must be a number"),
        (["-otimebomb_json=True", "--timebomb"], "timebomb_json must be a file name"),
    ],
)
def test_bad_settings_stop_the_run(
    pytester: pytest.Pytester, args: list[str], message: str
) -> None:
    pytester.makepyfile("def test_fine(): pass")
    result = run(pytester, *args)
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert message in result.stderr.str()
    assert "Traceback" not in result.stderr.str()


def test_fixed_date_that_has_gone_by(pytester: pytest.Pytester) -> None:
    """The setting must not turn into a time bomb itself."""
    pytester.makepyfile("def test_fine(): pass")
    result = run(pytester, "--timebomb-at=2020-01-01", "--timebomb-at=tomorrow")
    assert result.ret == 0
    result.stdout.fnmatch_lines(["2020-01-01 has gone by, so it wasn't tried"])

    result = run(pytester, "--timebomb-at=2020-01-01")
    assert result.ret == EXIT_CHECK_FAILED
    result.stdout.fnmatch_lines(["*didn't finish: all of the chosen dates have gone by"])


# --- Accepting a known case ---


@XDIST
def test_accepted_time_bomb(pytester: pytest.Pytester, extra: tuple[str, ...]) -> None:
    pytester.makepyfile(
        f"""
        import pytest
        from datetime import date

        @pytest.mark.timebomb_ok(reason="certificate is renewed each year")
        def test_known(): assert not {AFTER_EXPIRY}
        """
    )
    result, data = run_json(pytester, "--strict-markers", *extra)
    assert result.ret == 0
    assert data["time_bombs"] == []
    assert data["accepted"][0]["reason"] == "certificate is renewed each year"
    assert data["accepted"][0]["first_fails_on"] == str(EXPIRY)
    result.stdout.fnmatch_lines(
        [
            f"*::test_known {FOUND}. Accepted: certificate is renewed each year",
            "None found, apart from 1 accepted. *",
        ]
    )


@pytest.mark.parametrize("marker", ["timebomb_ok", "timebomb_ok()", "timebomb_ok(reason=' ')"])
def test_marker_needs_a_reason(pytester: pytest.Pytester, marker: str) -> None:
    pytester.makepyfile(
        f"""
        import pytest
        from datetime import date

        @pytest.mark.{marker}
        def test_known(): assert not {AFTER_EXPIRY}
        """
    )
    result = run(pytester, "--timebomb")
    assert result.ret == EXIT_TIME_BOMBS
    result.stdout.fnmatch_lines(
        [
            f"*::test_known {FOUND}",
            '*timebomb_ok marker is ignored*Write @pytest.mark.timebomb_ok(reason="...")',
        ]
    )


def test_marker_is_known_without_the_option(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        "import pytest\n@pytest.mark.timebomb_ok(reason='x')\ndef test_fine(): pass"
    )
    assert run(pytester, "--strict-markers").ret == 0


# --- Output ---


def test_json(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_suite=SUITE)
    _, data = run_json(pytester)
    assert list(data) == [
        "format",
        "checked_at",
        "finished",
        "problem",
        "tests_checked",
        "reruns",
        "seconds",
        "dates_tried",
        "dates_gone_by",
        "time_bombs",
        "accepted",
        "unconfirmed",
        "not_checked",
    ]
    assert (data["format"], data["finished"], data["problem"]) == (1, True, None)
    assert data["tests_checked"] == 3
    bomb = next(b for b in data["time_bombs"] if b["test"] == "test_suite.py::test_expires")
    line = SUITE.strip().splitlines().index("def test_expires():") + 1
    assert (bomb["file"], bomb["line"]) == ("test_suite.py", line)
    assert bomb["first_fails_on"] == str(EXPIRY)
    assert datetime.fromisoformat(bomb["seen_failing_at"]).date() == EXPIRY
    assert datetime.fromisoformat(bomb["seen_failing_at"]).utcoffset() is not None
    assert "assert " in bomb["error"]


def test_json_that_cannot_be_written(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("def test_fine(): pass")
    pytester.path.joinpath("folder").mkdir()
    result = run(pytester, "--timebomb-json=folder")
    assert result.ret == EXIT_CHECK_FAILED
    result.stdout.fnmatch_lines(["*didn't finish: can't write the JSON file: *"])


def test_github_annotations(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    project = pytester.mkdir("project")
    project.joinpath("pytest.ini").write_text("[pytest]\n")
    project.joinpath("test_suite.py").write_text(
        f"""\
import pytest
from datetime import date

@pytest.mark.parametrize("text", ["100%, a:b"])
def test_known(text): assert not {AFTER_EXPIRY}

@pytest.mark.timebomb_ok(reason="fine")
def test_accepted(): assert not {AFTER_EXPIRY}
"""
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(pytester.path))
    result = run(pytester, "--timebomb", "project")
    (note,) = [line for line in result.outlines if line.startswith("::")]
    # The decorator is on line 4, which is where Python says the function starts.
    start = "::error file=project/test_suite.py,line=4,title=Time bomb::"
    assert note.startswith(f"{start}test_suite.py::test_known[100%25, a:b] {FOUND}%0A")


def test_github_summary(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    summary = pytester.path / "summary.md"
    summary.write_text("Earlier results\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    pytester.makepyfile(
        test_suite=f"""
import pytest
from datetime import date

def test_failure():
    if {AFTER_EXPIRY}:
        raise ValueError("a | b")

@pytest.mark.timebomb_ok(reason="known | issue\\nbeing fixed")
def test_accepted(): assert not {AFTER_EXPIRY}
"""
    )
    result = run(pytester, "--timebomb-at=3d")
    assert result.ret == EXIT_TIME_BOMBS
    text = summary.read_text(encoding="utf-8")
    assert text.startswith("Earlier results\n")
    assert f"| test_suite.py::test_failure | {EXPIRY} | ValueError: a &#124; b |" in text
    assert (
        f"| test_suite.py::test_accepted | {EXPIRY} | known &#124; issue<br>being fixed |" in text
    )


def test_github_summary_without_failures(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    summary = pytester.path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    pytester.makepyfile("def test_ok(): pass")
    result = run(pytester, "--timebomb-at=tomorrow", "--timebomb-at=3d")
    assert result.ret == 0
    tomorrow = date.today() + timedelta(days=1)
    assert summary.read_text(encoding="utf-8").strip() == (
        f"No time bombs found. Dates tried: {tomorrow}, {EXPIRY}."
    )


def test_says_where_it_failed(pytester: pytest.Pytester) -> None:
    file = pytester.makepyfile(test_suite=SUITE)
    lines = file.read_text(encoding="utf-8").splitlines()
    line = 1 + lines.index("    assert date.today() < EXPIRY")
    result = run(pytester, "--timebomb-at=5d")
    result.stdout.fnmatch_lines(
        [f"    clock at {EXPIRY} *(test_suite.py:{line})", "Add -v to see each error in full."]
    )
    result.stdout.no_fnmatch_line("    | *")

    result = run(pytester, "--timebomb-at=5d", "-v")
    result.stdout.fnmatch_lines(["    | >       assert date.today() < EXPIRY"])
    result.stdout.no_fnmatch_line("Add -v*")


@pytest.mark.parametrize("style", ["long", "short", "line", "native", "no"])
def test_traceback_styles(pytester: pytest.Pytester, style: str) -> None:
    pytester.makepyfile(test_suite=SUITE)
    result = run(pytester, "--timebomb-at=5d", f"--tb={style}")
    assert result.ret == EXIT_TIME_BOMBS
    result.stdout.fnmatch_lines([f"    clock at {EXPIRY} *: *"])


def test_says_why_later_dates_were_not_tried(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(f"from datetime import date\ndef test_it(): assert not {AFTER_EXPIRY}")
    result = run(pytester, "--timebomb-at=5d", "--timebomb-at=1y")
    result.stdout.fnmatch_lines(["1 found. *every test had failed by then*"])


def test_progress_starts_on_its_own_line(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("def test_fine(): pass")
    result = run(pytester, "--timebomb-at=tomorrow", "-n1")
    assert re.search(r"^timebomb: 1 test at", result.stdout.str(), re.MULTILINE)


def test_quiet_run_has_no_progress(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("def test_fine(): pass")
    result = run(pytester, "--timebomb")
    result.stdout.fnmatch_lines(["timebomb: 1 test at * (tomorrow)"])
    run(pytester, "--timebomb", "-q").stdout.no_fnmatch_line("timebomb: *")


def test_works_without_a_terminal_reporter(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(SUITE)
    result, data = run_json(pytester, "-p", "no:terminal")
    assert result.ret == EXIT_TIME_BOMBS
    assert len(data["time_bombs"]) == 2


# --- When a rerun goes wrong ---


def test_test_that_crashes_later(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        f"""
        import os
        from datetime import date

        def test_kills_python():
            if {AFTER_EXPIRY}:
                os._exit(3)
        """
    )
    result = run(pytester, "--timebomb")
    assert result.ret == EXIT_CHECK_FAILED
    result.stdout.fnmatch_lines(["*didn't finish: *(the last test to start was *::test_kills_*"])


def test_test_that_hangs_later(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        f"""
        import time
        from datetime import date

        def test_waits():
            while {AFTER_EXPIRY}:
                time.sleep(0.1)
        """
    )
    result = run(pytester, "--timebomb-at=5d", "-otimebomb_timeout=8")
    assert result.ret == EXIT_CHECK_FAILED
    result.stdout.fnmatch_lines(
        ["*stopped because it took longer than 8 seconds (the last test to start was *_waits)*"]
    )


def test_normal_run_stopped_early(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        "import pytest\ndef test_fine(): pass\ndef test_stop(): raise KeyboardInterrupt"
    )
    result, data = run_json(pytester)
    assert result.ret == pytest.ExitCode.INTERRUPTED
    assert data["problem"] == "the normal run was stopped early"


@pytest.mark.skipif(sys.platform == "win32", reason="sends a POSIX signal, like Ctrl-C")
def test_interrupted_during_a_rerun(pytester: pytest.Pytester) -> None:
    # Shells make programs in the background ignore Ctrl-C, and these tests may be run that way.
    pytester.makeconftest("import signal\nsignal.signal(signal.SIGINT, signal.default_int_handler)")
    pytester.makepyfile(
        f"""
        import os, signal, time
        from datetime import date

        def test_presses_ctrl_c():
            if {AFTER_EXPIRY}:
                os.kill(os.getppid(), signal.SIGINT)
                time.sleep(5)
        """
    )
    result, data = run_json(pytester)
    assert result.ret == pytest.ExitCode.INTERRUPTED
    assert data["problem"] == "it was interrupted"


def test_no_tests(pytester: pytest.Pytester) -> None:
    result = run(pytester, "--timebomb")
    assert result.ret == pytest.ExitCode.NO_TESTS_COLLECTED
    result.stdout.fnmatch_lines(["No passing tests to check."])


# --- Being a good guest in someone else's test run ---


def test_reruns_leave_the_first_results_alone(pytester: pytest.Pytester) -> None:
    """Reports, the cache, coverage and temporary folders must come from the normal run."""
    pytest.importorskip("pytest_cov")
    pytester.makepyfile(
        checked=f"""
        from datetime import date

        def check():
            if {AFTER_EXPIRY}:
                raise RuntimeError
        """,
        test_code="""
        import checked

        def test_check(tmp_path):
            (tmp_path / "file.txt").write_text("kept")
            checked.check()

        def test_broken(): assert False
        """,
    )
    args = ["--junitxml=junit.xml", "--basetemp=tmp", "--cov=checked", "--cov-report=json:cov.json"]
    result, data = run_json(pytester, *args)
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    assert names(data["time_bombs"]) == ["test_check"]

    junit = pytester.path.joinpath("junit.xml").read_text(encoding="utf-8")
    assert re.search(r'failures="1".* tests="2"', junit)
    coverage = json.loads(pytester.path.joinpath("cov.json").read_text(encoding="utf-8"))
    assert coverage["files"]["checked.py"]["missing_lines"] == [5]
    assert not list(pytester.path.glob(".coverage.*"))
    assert [p.read_text() for p in pytester.path.glob("tmp/test_check0/file.txt")] == ["kept"]
    run(pytester, "--last-failed").assert_outcomes(failed=1)


@pytest.mark.parametrize("option", ["--last-failed", "--stepwise", "--exitfirst", "--pdb"])
def test_options_that_change_which_tests_run(pytester: pytest.Pytester, option: str) -> None:
    pytester.makepyfile(SUITE)
    result, data = run_json(pytester, option)
    assert result.ret == EXIT_TIME_BOMBS
    assert len(data["time_bombs"]) == 2


@pytest.mark.parametrize(
    "args",
    [
        ["-k", "expires"],
        ["test_suite.py::test_expires", "test_suite.py::test_expires_using_import_time"],
        ["-p", "no:cacheprovider", "-k", "expires", "--", "test_suite.py"],
    ],
)
def test_reruns_use_the_same_arguments(pytester: pytest.Pytester, args: list[str]) -> None:
    pytester.makepyfile(test_suite=SUITE, test_other="def test_other(): pass")
    _, data = run_json(pytester, *args)
    assert data["tests_checked"] == 2
    assert names(data["time_bombs"]) == ["test_expires", "test_expires_using_import_time"]


def test_only_the_files_needed_are_imported(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        test_suite=SUITE,
        test_other="""
        from pathlib import Path

        with Path(__file__).with_name("imports.txt").open("a") as file:
            file.write("x")

        def test_other(): pass
        """,
    )
    _, data = run_json(pytester)
    dates = len(data["dates_tried"])
    assert data["reruns"] > dates
    assert len(pytester.path.joinpath("imports.txt").read_text()) == 1 + dates


def test_reruns_start_no_more_workers_than_tests(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        import os
        from pathlib import Path

        def test_workers():
            with Path(__file__).with_name("workers.txt").open("a") as file:
                file.write(os.environ["PYTEST_XDIST_WORKER_COUNT"])
        """
    )
    assert run(pytester, "--timebomb-at=1d", "-n3").ret == 0
    assert pytester.path.joinpath("workers.txt").read_text() == "31"


def test_run_from_another_folder(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytester.makeini("[pytest]")
    pytester.mkdir("tests").joinpath("test_suite.py").write_text(SUITE)
    pytester.mkdir("elsewhere")
    monkeypatch.chdir(pytester.path / "elsewhere")
    result = run(pytester, "--timebomb", "../tests")
    assert result.ret == EXIT_TIME_BOMBS
    result.stdout.fnmatch_lines([f"*tests/test_suite.py::test_expires {FOUND}"])


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="Windows can't change its zone this way")
def test_times_that_happen_twice(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", "Europe/London")
    pytester.makepyfile("def test_fine(): pass")
    output = run(pytester, "--timebomb-at=dst:Europe/London").stdout.str()
    assert re.search(r"-10-\d\d 01:30 UTC\+0100 \(30 minutes before", output)
    assert re.search(r"-10-\d\d 01:30 UTC\+0000 \(30 minutes after", output)
    assert re.search(r"-03-\d\d 00:30 \(30 minutes before", output)
