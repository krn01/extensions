"""Negative regression tests for the staging isolation validator.

The validator in `.pr/validate_isolation.py` once accepted an empty
second-scan result as success: `_try_submit` catches each delivery
exception and prints a non-JSON `Failed to submit ...` line while the
worker still exits 0, so a scan whose every delivery failed looked like a
pass. These tests pin the validator's rejection of exactly those output
patterns, using the real parsing function against synthetic scan output.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest


def _load_validator():
    repo_root = Path(__file__).resolve().parents[1]
    script_path = repo_root / ".pr" / "validate_isolation.py"
    spec = importlib.util.spec_from_file_location(
        "validate_isolation", script_path
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["validate_isolation"] = mod
    spec.loader.exec_module(mod)
    return mod


validator = _load_validator()


def _completed(stdout: str, returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["worker.py"], returncode=returncode, stdout=stdout, stderr=""
    )


def test_successful_scan_receipts_are_parsed():
    stdout = (
        '{"repository": "o/r", "issue": 1, "pr": null, '
        '"disposition": "created", "conversation_id": "aaa"}\n'
        '{"repository": "o/r", "issue": 2, "pr": null, '
        '"disposition": "created", "conversation_id": "bbb"}\n'
    )

    receipts = validator._scan_receipts(_completed(stdout), "first")

    assert len(receipts) == 2
    assert {r["conversation_id"] for r in receipts} == {"aaa", "bbb"}


def test_delivery_failure_line_is_fatal_even_when_exit_code_is_zero():
    """The reproduced false-success case: every delivery failed, exit 0."""
    stdout = (
        "Failed to submit o/r issue #1: agent server unreachable\n"
        "Failed to submit o/r issue #2: agent server unreachable\n"
    )

    with pytest.raises(SystemExit) as excinfo:
        validator._scan_receipts(_completed(stdout, 0), "first")

    assert excinfo.value.code != 0


def test_mixed_receipts_and_failure_is_fatal():
    stdout = (
        '{"repository": "o/r", "issue": 1, "pr": null, '
        '"disposition": "created", "conversation_id": "aaa"}\n'
        "Failed to submit o/r issue #2: boom\n"
    )

    with pytest.raises(SystemExit) as excinfo:
        validator._scan_receipts(_completed(stdout, 0), "first")

    assert excinfo.value.code != 0


def test_nonzero_exit_is_fatal_even_with_receipts():
    stdout = (
        '{"repository": "o/r", "issue": 1, "pr": null, '
        '"disposition": "created", "conversation_id": "aaa"}\n'
    )

    with pytest.raises(SystemExit) as excinfo:
        validator._scan_receipts(_completed(stdout, 1), "first")

    assert excinfo.value.code != 0


def test_malformed_receipt_is_fatal():
    stdout = '{"repository": "o/r", "issue": 1, "disposition": '

    with pytest.raises(SystemExit) as excinfo:
        validator._scan_receipts(_completed(stdout, 0), "first")

    assert excinfo.value.code != 0


def test_empty_scan_yields_no_receipts():
    """An empty scan parses to no receipts; the caller must fail on it.

    The validator's caller requires `--issues` created receipts from the
    first scan and a resume receipt for every started conversation from the
    second, so an empty result can never reach the PASS line.
    """
    receipts = validator._scan_receipts(_completed("", 0), "second")

    assert receipts == []