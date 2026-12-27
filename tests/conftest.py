"""Test-wide guard: no test reaches a real Forgejo unless it starts its own.

The stations default to the factory's Forgejo on 127.0.0.1:31877. A test that
forgets to replace the transport must fail fast instead of reaching it, so the
default server is pointed at the discard port for every test. The end-to-end
tests pass their throwaway server's address explicitly.
"""

import pytest

# A required check that cannot run makes the run exit 75, not pass (required_checks.py).
from required_checks import (  # noqa: F401 - pytest hooks
    pytest_runtest_logreport,
    pytest_sessionfinish,
    pytest_terminal_summary,
)

UNREACHABLE_FORGEJO = "http://127.0.0.1:9"


@pytest.fixture(autouse=True)
def _no_real_forgejo(monkeypatch):
    monkeypatch.setenv("FORGEJO_URL", UNREACHABLE_FORGEJO)
