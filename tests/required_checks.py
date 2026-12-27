"""A required check that cannot run makes the suite exit 75 (NOT RUN), never pass.

A test calls :func:`not_run` when a prerequisite it must have is missing. The
test is reported as skipped with a ``REQUIRED NOT RUN:`` reason, the reasons are
listed at the end, and pytest exits 75, the factory's "not run, retry later"
code, instead of 0; ``run_tests.sh`` then stops with a NOT RUN line. Plain
``pytest.skip`` stays what it was: an optional check that may be absent.

The hooks are imported into ``tests/conftest.py``; with xdist the controller
counts the workers' reports, so the exit status is set once, on the controller.
"""

import pytest

MARK = "REQUIRED NOT RUN:"
EXIT_NOT_RUN = 75
_NOT_RUN = []


def not_run(reason):
    """Stop the calling test as a required check that could not run."""
    pytest.skip(f"{MARK} {reason}")


def pytest_runtest_logreport(report):
    if report.skipped and isinstance(report.longrepr, tuple) and MARK in str(report.longrepr[2]):
        _NOT_RUN.append(f"{report.nodeid}: {str(report.longrepr[2]).split(MARK, 1)[1].strip()}")


def pytest_terminal_summary(terminalreporter):
    for line in _NOT_RUN:
        terminalreporter.write_line(f"NOT RUN: {line}")


def pytest_sessionfinish(session):
    if hasattr(session.config, "workerinput"):
        return  # an xdist worker: the controller decides
    if _NOT_RUN and session.exitstatus == 0:
        session.exitstatus = EXIT_NOT_RUN
