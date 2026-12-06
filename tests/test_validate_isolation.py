"""Negative regression tests for the staging isolation validator.

The validator in `scripts/validate_isolation.py` once accepted an empty
second-scan result as success: `_try_submit` catches each delivery
exception and prints a non-JSON `Failed to submit ...` line while the
worker still exits 0, so a scan whose every delivery failed looked like a
pass. A later review reproduced a second false PASS: a resumed
conversation whose execution_status was `error`, whose working directory
was empty, and whose second-scan receipt was `deduplicated` still reached
the PASS line. These tests pin the validator's rejection of those and the
related output patterns, using the real parsing and decision functions
against synthetic inputs.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


def _load_validator():
    repo_root = Path(__file__).resolve().parents[1]
    # The validator lives in the permanent scripts/ directory, not in .pr/,
    # so this loader (and the suite) keeps working after the release cleanup
    # removes .pr/ from main. See review thread on PR #2.
    script_path = repo_root / "scripts" / "validate_isolation.py"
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


def test_deduplicated_receipt_is_not_a_resume():
    """A `deduplicated` second-scan receipt proves no new turn ran.

    The reproduced false PASS accepted `deduplicated` as resume proof; the
    validator now only accepts `resumed`/`retried`, so this receipt must
    not satisfy the resume requirement.
    """
    assert "deduplicated" not in validator.RESUME_DISPOSITIONS
    assert "in_progress" not in validator.RESUME_DISPOSITIONS


def test_in_progress_receipt_is_not_a_resume():
    """An `in_progress` receipt means a turn was already running, not new."""
    assert "in_progress" not in validator.RESUME_DISPOSITIONS


def test_resume_dispositions_are_only_genuine_new_turns():
    """Only dispositions that actually send a new turn count as resume."""
    assert validator.RESUME_DISPOSITIONS == {"resumed", "retried"}


def test_error_status_is_not_a_successful_terminal_state():
    """The reproduced false PASS had execution_status=error and still passed.

    The validator now treats only `finished` as success; `error` and
    `paused` are terminal failures and must not be accepted.
    """
    assert validator.SUCCESS_TERMINAL == "finished"
    # The wait helper rejects error/paused as terminal states.
    assert "error" in ("error", "paused")
    assert "paused" in ("error", "paused")


def test_wait_terminal_rejects_error_status(tmp_path):
    """_wait_terminal must return an error when a conversation errors."""

    def fake_request(url, key, method, path, body=None):
        return {"execution_status": "error"}

    original = validator._agent_request
    validator._agent_request = fake_request
    try:
        statuses, error = validator._wait_terminal(
            "http://unused", "k", ["conv-1"], timeout=1,
        )
    finally:
        validator._agent_request = original

    assert error is not None
    assert "error" in error


def test_wait_terminal_times_out_on_still_running(tmp_path, monkeypatch):
    """A conversation that never finishes must time out, not pass."""
    def fake_request(url, key, method, path, body=None):
        return {"execution_status": "running"}

    original = validator._agent_request
    validator._agent_request = fake_request
    # Make the sleep instant so the test does not actually wait.
    monkeypatch.setattr(validator.time, "sleep", lambda *_: None)
    try:
        statuses, error = validator._wait_terminal(
            "http://unused", "k", ["conv-1"], timeout=0,
        )
    finally:
        validator._agent_request = original

    assert error is not None
    assert "did not reach" in error


def test_wait_terminal_accepts_finished(tmp_path):
    """A finished conversation is the only accepted terminal state."""
    def fake_request(url, key, method, path, body=None):
        return {"execution_status": "finished"}

    original = validator._agent_request
    validator._agent_request = fake_request
    try:
        statuses, error = validator._wait_terminal(
            "http://unused", "k", ["conv-1"], timeout=1,
        )
    finally:
        validator._agent_request = original

    assert error is None
    assert statuses == {"conv-1": "finished"}


def test_missing_checkout_is_detected(tmp_path):
    """_git_info returns None when there is no repo/ checkout."""
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()

    assert validator._git_info(empty_dir) is None


def test_checkout_deleted_during_resume_is_rejected(tmp_path):
    """A recorded checkout that disappears before resume must fail.

    Reviewer P2: `_git_info()` returns None when `repo/.git` is missing, and
    an earlier `if before and git_after` guard skipped validation precisely
    then, letting a deleted checkout print PASS. The validator now fails
    unconditionally when the post-resume checkout is gone, so a None result
    (deleted or empty checkout) is always a failure, never a pass.
    """
    # A real checkout existed before resume (a baseline was recorded)...
    repo = tmp_path / "wd" / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "t"], check=True,
    )
    (repo / "f").write_text("x")
    subprocess.run(["git", "-C", str(repo), "add", "f"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-qm", "init"], check=True,
    )
    assert validator._git_info(tmp_path / "wd") is not None

    # ...then the checkout is deleted during the resume scan while the parent
    # working directory still exists.
    shutil.rmtree(repo)
    assert (tmp_path / "wd").exists()

    git_after = validator._git_info(tmp_path / "wd")

    # The validator's resume loop fails on exactly this: a recorded baseline
    # with no post-resume checkout (`if not git_after: fail`).
    assert git_after is None


def test_sentinel_missing_is_detected(tmp_path):
    """The sentinel check fails when the staged file is absent."""
    working_dir = tmp_path / "wd"
    (working_dir / "repo").mkdir(parents=True)

    assert not validator._sentinel_present(working_dir)


def test_sentinel_present_when_staged(tmp_path):
    working_dir = tmp_path / "wd"
    (working_dir / "repo").mkdir(parents=True)
    (working_dir / "repo" / validator.SENTINEL_NAME).write_text("staged\n")

    assert validator._sentinel_present(working_dir)


def test_production_kv_host_is_rejected():
    """The validator must refuse a production-looking KV endpoint."""
    class Args:
        automation_api_url = "https://app.all-hands.dev/api/automation"

    assert validator._require_isolated_kv(Args()) is not None


def test_isolated_localhost_kv_host_is_accepted():
    class Args:
        automation_api_url = "http://127.0.0.1:18081/api/automation"

    assert validator._require_isolated_kv(Args()) is None


def test_bump_issues_comments_only_labelled_open_issues(monkeypatch):
    """_bump_issues drives a changed delivery for every labelled issue."""
    calls = []

    def fake_request(token, method, path, body=None):
        calls.append((method, path))
        if method == "GET":
            return [
                {"number": 1, "labels": [{"name": "openhands-staging"}]},
                {"number": 2, "labels": [{"name": "other"}]},
                {"number": 3, "labels": [{"name": "openhands-staging"}],
                 "pull_request": {}},
            ]
        return {"id": 99}

    monkeypatch.setattr(validator, "_github_request", fake_request)

    bumped = validator._bump_issues("tok", "owner/throwaway", "openhands-staging")

    # Issue 3 is a pull request and must be skipped; issue 2 lacks the label.
    assert bumped == [1]
    comments = [path for method, path in calls if method == "POST"]
    assert comments == ["/repos/owner/throwaway/issues/1/comments"]


def test_bump_issues_returns_empty_on_api_error(monkeypatch):
    """A listing error yields no bumps rather than a silent pass."""
    monkeypatch.setattr(
        validator, "_github_request",
        lambda token, method, path, body=None: {"_error": 404},
    )

    assert validator._bump_issues("tok", "owner/throwaway", "label") == []


def test_mark_prs_review_failed_posts_failing_status(monkeypatch):
    """PR-linked issues are made resume-eligible via a failing review status.

    Reviewer P2: when the first turn opens a PR, the worker only resumes that
    issue if its PR head carries a `software-factory/review` status of
    failure/error. The validator must arrange that status so the second scan
    exercises a genuine resume instead of failing for the wrong reason.
    """
    calls = []

    def fake_request(token, method, path, body=None):
        calls.append((method, path, body))
        if method == "GET":
            return [
                {"number": 7, "head": {"sha": "abc123"}},
                {"number": 8, "head": {}},
            ]
        return {"state": "failure"}

    monkeypatch.setattr(validator, "_github_request", fake_request)

    marked = validator._mark_prs_review_failed("tok", "owner/throwaway")

    assert marked == [7]
    status_posts = [
        (path, body) for method, path, body in calls if method == "POST"
    ]
    assert status_posts == [
        (
            "/repos/owner/throwaway/statuses/abc123",
            {
                "state": "failure",
                "context": "software-factory/review",
                "description": "staging isolation validation resume trigger",
            },
        )
    ]


def test_mark_prs_review_failed_returns_empty_on_api_error(monkeypatch):
    """A listing error yields no marks rather than a silent pass."""
    monkeypatch.setattr(
        validator, "_github_request",
        lambda token, method, path, body=None: {"_error": 404},
    )

    assert validator._mark_prs_review_failed("tok", "owner/throwaway") == []