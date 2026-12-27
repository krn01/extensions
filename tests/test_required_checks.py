"""A required check that cannot run turns a passing pytest run into exit 75 (NOT RUN).

Real pytest runs in a subprocess, on a throwaway test file, with the plugin the
suite's conftest uses; serially and across xdist workers, as run_tests.sh runs.
"""

import subprocess
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent

CASES = '''
import pytest
from required_checks import not_run

def test_passes():
    pass

def test_optional():
    pytest.skip("an optional check")
'''


def _pytest(tmp_path, body, *args):
    (tmp_path / "test_case.py").write_text(body)
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "required_checks", "-p", "no:cacheprovider",
         "--rootdir", str(tmp_path), *args, str(tmp_path / "test_case.py")],
        cwd=tmp_path, capture_output=True, text=True, timeout=300,
        env={"PYTHONPATH": str(TESTS), "PATH": "/usr/bin:/bin"},
    )


@pytest.mark.parametrize("workers", [[], ["-n", "2"]], ids=["serial", "xdist"])
def test_a_required_check_that_cannot_run_exits_75(tmp_path, workers):
    run = _pytest(tmp_path, CASES + '''
def test_required():
    not_run("the thing it needs is missing")
''', *workers)
    assert run.returncode == 75, run.stdout + run.stderr
    assert "NOT RUN: test_case.py::test_required: the thing it needs is missing" in run.stdout


@pytest.mark.parametrize("workers", [[], ["-n", "2"]], ids=["serial", "xdist"])
def test_optional_skips_alone_still_pass(tmp_path, workers):
    run = _pytest(tmp_path, CASES, *workers)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "NOT RUN" not in run.stdout
