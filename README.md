# pytest-timebomb

A pytest plugin that finds tests which pass today but will fail on a future date.

Tests often contain a date that was comfortably far away when somebody wrote it: a voucher, a login token, a
certificate, a "next year". When that date arrives, the test fails in CI, although nobody has changed the code.
pytest-timebomb runs your tests with the clock moved forward, so you find out now, and tells you the day each one
would have broken.

This is a new project. It isn't on PyPI yet, and its options and output may still change before version 1.0.

## Quick start

You need Python 3.11 or newer and pytest 8 or newer, on Linux, macOS or Windows. Install it where your tests run:

```console
pip install git+https://github.com/opensourcedragon/pytest-timebomb
```

Then, in your project:

```console
pytest --timebomb
```

This runs your tests as normal. It then reruns the ones that passed, with the clock moved to tomorrow, one month from
now, one year from now and the next 29 February. Without `--timebomb`, your tests run just as they did before.

## Example

Save this as `test_voucher.py`:

```python
from datetime import date

VOUCHER = {"code": "WELCOME10", "last_day": date(2027, 12, 31)}


def is_valid(voucher):
    return date.today() <= voucher["last_day"]


def test_voucher_is_accepted():
    assert is_valid(VOUCHER)


def test_old_voucher_is_refused():
    assert not is_valid({"code": "SPRING", "last_day": date(2024, 5, 31)})
```

Both tests pass on 24 December 2026. On that day, `pytest --timebomb` prints this near the end:

```text
================================== time bombs ==================================
test_voucher.py::test_voucher_is_accepted passes now, first fails on 2028-01-01
    clock at 2028-01-01 09:30: AssertionError: assert False (test_voucher.py:11)
1 found. Dates tried: 2026-12-25, 2027-01-24, 2027-12-24, 2028-02-29. 16 reruns took 2.1s
Add -v to see each error in full.
```

The test failed with the clock on 29 February 2028, so the plugin searched the days before that for the first one on
which it fails. The other test uses a date too, but it can't go wrong, so it isn't reported. Each rerun starts at the
current time of day, so you will see another time than 09:30.

When the same error at the same location affects several tests at the same time, the terminal shows the
first three test names and how many more share that error. The total and JSON report still count every test.

To fix a time bomb, work the date out from today:

```python
from datetime import date, timedelta

VOUCHER = {"code": "WELCOME10", "last_day": date.today() + timedelta(days=30)}
```

Or freeze the clock in the test, with [freezegun](https://github.com/spulec/freezegun) or with
[time-machine](https://github.com/adamchainz/time-machine), which is installed along with this plugin:

```python
import time_machine


@time_machine.travel("2027-12-01")
def test_voucher_is_accepted():
    assert is_valid(VOUCHER)
```

## What it does for you

- **It moves the clock before your test files are imported**, so dates worked out at import time are covered too.
- **It checks each result before reporting it.** The test has to fail twice on that date and pass three more times
  today, so that a flaky test isn't reported as a time bomb.
- **It works with pytest-xdist.** `pytest --timebomb -n auto` runs the reruns in parallel too.

It was tried on a sample suite with 31 planted time bombs and 30 harmless tests that use dates. It found all 31, each
with the right date, and reported none of the harmless ones. It was also run on five public projects. It reported
nothing there, and we found nothing it had missed. The [stress test results](https://github.com/opensourcedragon/pytest-timebomb/blob/main/docs/stress-test.md) have the details,
including what went wrong on the way.

## How long it takes

Expect the check to add about four times your normal test time, one run for each of the four dates. In the five public
projects it added between 1.3 and 4.6 times. Each time bomb adds some short runs of just the failing tests.

Python and pytest have to start again for each rerun. For a handful of quick tests, that takes longer than the tests
themselves: the example above has 16 reruns, and took about 2 seconds on a desktop PC.

## In GitHub Actions

Because of the extra time, you may prefer a weekly check to one on every push. Save this as
`.github/workflows/time-bombs.yml`, and change the install step to suit your project:

```yaml
name: Time bombs
on:
  schedule:
    - cron: "0 6 * * 1" # Mondays at 06:00 UTC
  workflow_dispatch:
permissions:
  contents: read
jobs:
  time-bombs:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: actions/setup-python@v7
        with:
          python-version: "3.13"
      - run: pip install -r requirements.txt
      - run: pip install git+https://github.com/opensourcedragon/pytest-timebomb
      - run: pytest --timebomb
```

The job fails if there is a time bomb, and each one is also shown as an error next to the test. GitHub shows no more than
ten of these for each step, but the log has them all.

## Choosing dates

Use `--timebomb-at` once for each date. It turns the check on, and replaces the default dates. For example, this tries
the default dates and the end of the year:

```console
pytest --timebomb-at defaults --timebomb-at year-end
```

| Date | Meaning |
| --- | --- |
| `tomorrow`, `10d`, `2w`, `6m`, `1y` | That far from now |
| `leap-day` | The next 29 February |
| `month-end` | The last minute of the month |
| `year-end` | The last minute of the year |
| `dst:Europe/London` | 30 minutes before and after each of the next two clock changes in that time zone |
| `2030-01-31`, `2030-01-31T18:00` | A fixed date, which is skipped once it has gone by |
| `defaults` | The four default dates |

If every date you chose has gone by, there is nothing to check, and the exit code is 11. Once every test has failed on
some date, the later dates aren't tried.

`dst:` moves the clock but doesn't change the computer's own time zone. To test in that zone too, set the `TZ`
environment variable on Linux or macOS.

## Accepting a known case

Some tests are meant to fail one day, such as a reminder to renew something. Mark them, and say why:

```python
import pytest


@pytest.mark.timebomb_ok(reason="We renew this certificate every May")
def test_certificate(): ...
```

The test is still checked and listed, but doesn't make the run fail. A marker without a reason is ignored.

## Settings

These go in `pyproject.toml`. All of them are optional.

```toml
[tool.pytest.ini_options]
timebomb_dates = ["defaults", "year-end"]
timebomb_json = "reports/timebomb.json"
timebomb_timeout = "600"
```

- `timebomb_dates`: the dates to try, written as for `--timebomb-at`.
- `timebomb_json`: a file to write the results to as JSON.
- `timebomb_timeout`: the most seconds that one rerun may take. The default is 300, or ten times as long as your
  normal run if that's longer.

The settings don't start the check. You still need `--timebomb`.

## JSON results

`--timebomb-json PATH` runs the check and writes the results to a file. With the `timebomb_json` setting, every
`pytest --timebomb` writes one. Each entry in its `time_bombs` list looks like this:

```json
{
  "test": "test_voucher.py::test_voucher_is_accepted",
  "file": "test_voucher.py",
  "line": 10,
  "first_fails_on": "2028-01-01",
  "seen_failing_at": "2028-01-01T09:30:00+00:00",
  "found_by": "next 29 February",
  "error": "AssertionError: assert False"
}
```

The other lists are `accepted`, `unconfirmed` (tests that failed on a later date but not every time), `not_checked`,
`dates_tried` and `dates_gone_by`. If `finished` is false, `problem` says why.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Your tests pass, and no time bombs were found, apart from any you have accepted |
| 10 | Your tests pass, but there is at least one time bomb |
| 11 | Your tests pass, but the check for time bombs didn't finish. Any it had already confirmed are still listed |

If your tests already fail, you get pytest's usual exit code. The tests that passed are still checked.

The code can be 0 when some tests couldn't be checked on every date. The last lines of the output say so, and the
[limitations](#limitations) say when it happens.

## Limitations

- The clock only moves inside Python. Databases, other servers and other programs still use the real time. A test that
  compares one of those with Python's clock can be reported by mistake.
- HTTPS certificates are checked with the real time too, because Python leaves that to OpenSSL. A test that connects with
  a certificate that is about to expire isn't found.
- Files that a test writes also get the real date. A test that fails only because of that isn't reported, unless it
  reads the date with `os.scandir()` or something else that doesn't go through `os.stat()`.
- Only failures on the dates it tries are found. A test that fails only on Sundays can be missed.
- The search for the first day assumes that a test keeps failing once it starts. If it fails on and off, the date shown
  is a day on which it fails, but maybe not the first.
- If a test crashes Python or hangs on a later date, the check stops there and says which test was running.
- Your tests run several more times, so anything they write outside pytest's temporary folders is written again. The same
  goes for reports from other plugins, such as an HTML report. pytest's own reports, log file and cache are left alone. If
  this is a problem, use a separate command for `pytest --timebomb`.
- Tests that pytest can't find on a later date, because their parameters depend on today's date, are listed as not
  checked. If the number of parameters stays the same, they are matched by position.
- It only checks Python tests that run under pytest.

## With Django

Tested with Django 6.1.4, pytest-django 4.14.0 and SQLite on Python 3.12 (Windows). The test project had one model with an expiry date and two pytest-django tests: one that only fails after 2027-06-01, and one that always passes.

- `pytest --timebomb`: 2 passed, exit 10; found the future failure at 2027-06-01.
- `pytest --timebomb -n 2`: same result with two xdist workers.
- `pytest --timebomb --reuse-db`: same result; the reused SQLite test database is fine.

Each rerun sets up its own test database. The database clock does not move, so a test that compares the database's `Now()` with Python's `date.today()` can be reported by mistake (see Limitations). Tests that compare Python dates behave as expected.

## Similar tools

- [time-machine](https://github.com/adamchainz/time-machine) and [freezegun](https://github.com/spulec/freezegun) let
  one test control its own clock. pytest-timebomb uses time-machine to look for the tests that need that.
- [Jetlag](https://github.com/OmShiv/jetlag) reruns any test command, in any language, in other time zones, locales
  and awkward dates. Try it if time zones are your problem, or your tests aren't in Python.

## Contributing

Small contributions are welcome, and [CONTRIBUTING.md](https://github.com/opensourcedragon/pytest-timebomb/blob/main/CONTRIBUTING.md) shows how to get started. If the plugin reports
a test that is fine, or misses one that isn't, please
[open an issue](https://github.com/opensourcedragon/pytest-timebomb/issues/new/choose).

## License

MIT
