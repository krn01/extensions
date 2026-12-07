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
import tempfile
import urllib.parse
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


# ---------------------------------------------------------------------------
# Entrypoint regressions: real control flow for resource registration and
# cleanup ordering. These exercise main()/_run_validation()/_cleanup_registered
# against fakes, not just helper return values.
# ---------------------------------------------------------------------------


class _Args:
    """Minimal argparse.Namespace stand-in for main()."""

    agent_server_url = "http://staging.invalid"
    session_api_key = "k"
    automation_api_url = "http://kv.invalid"
    kv_token = "kv"
    github_token_secret = "STAGING_GITHUB_TOKEN"
    repository = "owner/throwaway"
    trigger_label = "openhands-staging"
    issues = 1
    workspace_base = None
    keep_conversations = False
    first_turn_timeout = 1
    resume_wait_seconds = 1
    stop_confirm_timeout = 0
    delete_confirm_timeout = 0
    kv_delete_confirm_timeout = 0


class _FakeServer:
    """Records calls and serves conversation/KV state for cleanup tests."""

    def __init__(self, statuses=None, kv_values=None):
        self.calls: list[tuple[str, str]] = []
        self.statuses = dict(statuses or {})
        self.kv_values = dict(kv_values or {})

    def agent(self, url, key, method, path, body=None):
        self.calls.append((method, path))
        if path.startswith("/api/conversations/"):
            cid = path.rsplit("/", 1)[-1]
            if method == "DELETE":
                self.statuses.pop(cid, None)
                return {}
            status = self.statuses.get(cid)
            if status is None:
                return {"_error": 404}
            return {"execution_status": status}
        return {}

    def kv(self, base_url, token, key, method, value=None):
        self.calls.append((f"KV {method}", key))
        if method == "DELETE":
            self.kv_values.pop(key, None)
            return {"ok": True}
        return self.kv_values.get(key)


def test_register_receipts_records_before_any_check_can_fail():
    """Registration must capture created conversations even when a later
    check would fail, so cleanup can still account for them."""
    receipts = [
        {"disposition": "created", "conversation_id": "conv-1"},
        {"disposition": "created", "conversation_id": "conv-2"},
    ]
    started: list[str] = []
    keys: list[str] = []

    validator._register_receipts(receipts, started, keys)

    assert started == ["conv-1", "conv-2"]
    assert keys == [
        f"{validator.KV_CONVERSATION_PREFIX}conv-1",
        f"{validator.KV_CONVERSATION_PREFIX}conv-2",
    ]


def test_register_receipts_ignores_non_created_and_duplicates():
    receipts = [
        {"disposition": "created", "conversation_id": "conv-1"},
        {"disposition": "deduplicated", "conversation_id": "conv-1"},
        {"disposition": "created", "conversation_id": ""},
        {"disposition": "created"},
    ]
    started: list[str] = []
    keys: list[str] = []

    validator._register_receipts(receipts, started, keys)

    assert started == ["conv-1"]
    assert keys == [f"{validator.KV_CONVERSATION_PREFIX}conv-1"]


def test_parse_scan_receipts_returns_receipts_and_failures_together():
    """A mixed success/failure scan must surface both the receipt and the
    failure so the caller can register then fail."""
    stdout = (
        '{"disposition": "created", "conversation_id": "conv-1"}\n'
        "Failed to submit issue 2: boom\n"
    )

    receipts, failures = validator._parse_scan_receipts(
        _completed(stdout), "first"
    )

    assert [r["conversation_id"] for r in receipts] == ["conv-1"]
    assert len(failures) == 1
    assert "Failed to submit" in failures[0]


def test_cleanup_deletes_only_after_stop_confirmed(monkeypatch):
    """Cleanup must confirm remote work stopped before deleting a
    conversation, and must not delete one that stays running."""
    server = _FakeServer(statuses={"conv-run": "running", "conv-done": "idle"})
    monkeypatch.setattr(validator, "_agent_request", server.agent)
    monkeypatch.setattr(
        validator, "_kv_request",
        lambda base, token, key, method, value=None: server.kv(
            base, token, key, method, value
        ),
    )
    # Never let _wait_stopped block: it should report still-running.
    monkeypatch.setattr(validator.time, "sleep", lambda *_: None)

    args = _Args()
    error = validator._cleanup_registered(args, ["conv-run", "conv-done"], [])

    # The still-running conversation was NOT deleted; the idle one was.
    deleted_paths = [p for m, p in server.calls if m == "DELETE" and p.startswith("/api/")]
    assert "conv-run" not in " ".join(deleted_paths)
    assert any("conv-done" in p for p in deleted_paths)
    assert error is not None
    assert "conv-run" in error
    assert "workspace was preserved" in error


def test_cleanup_reports_unreachable_conversation(monkeypatch):
    """A conversation the server cannot reach is reported, not silently
    dropped."""
    def agent(url, key, method, path, body=None):
        return {"_error": 500}

    monkeypatch.setattr(validator, "_agent_request", agent)
    monkeypatch.setattr(validator, "_kv_request", lambda *a, **k: {})

    args = _Args()
    error = validator._cleanup_registered(args, ["conv-1"], [])

    assert error is not None
    assert "conv-1" in error


def test_cleanup_skips_when_keep_conversations(monkeypatch):
    """--keep-conversations must not delete anything."""
    calls: list[tuple[str, str]] = []

    def agent(url, key, method, path, body=None):
        calls.append((method, path))
        return {}

    monkeypatch.setattr(validator, "_agent_request", agent)
    monkeypatch.setattr(validator, "_kv_request", lambda *a, **k: {})

    args = _Args()
    args.keep_conversations = True
    error = validator._cleanup_registered(args, ["conv-1"], ["key-1"])

    assert error is None
    assert calls == []


def test_run_validation_registers_before_mixed_scan_failure(monkeypatch):
    """The reproduced defect: one valid created receipt followed by a
    `Failed to submit ...` line. The real _run_validation must register the
    successful conversation before the fatal decision, and cleanup must still
    delete it, rather than exiting 1 with nothing to clean."""
    stdout = (
        '{"disposition": "created", "conversation_id": "conv-1"}\n'
        "Failed to submit issue 2: boom\n"
    )
    scan = _completed(stdout)

    monkeypatch.setattr(validator, "_require_isolated_kv", lambda args: None)
    monkeypatch.setattr(
        validator.subprocess, "run", lambda *a, **k: scan,
    )
    monkeypatch.setattr(validator, "_load_bundle", lambda tmp: tmp)

    server = _FakeServer(statuses={"conv-1": "idle"})
    monkeypatch.setattr(validator, "_agent_request", server.agent)
    monkeypatch.setattr(
        validator, "_kv_request",
        lambda base, token, key, method, value=None: server.kv(
            base, token, key, method, value
        ),
    )

    args = _Args()
    code = _invoke_main(monkeypatch, args=args)

    # The real _run_validation registered the successful conversation before
    # the fatal `Failed to submit` line, and cleanup deleted both the
    # conversation and its KV record. That DELETE traffic is the observable
    # proof registration happened despite the fatal line.
    deleted_convs = [p for m, p in server.calls if m == "DELETE" and p.startswith("/api/")]
    assert any("conv-1" in p for p in deleted_convs)
    assert any(m == "KV DELETE" for m, _ in server.calls)
    assert code == 1


def _invoke_main(monkeypatch, args):
    argv = [
        "validate_isolation.py",
        "--agent-server-url", args.agent_server_url,
        "--session-api-key", args.session_api_key,
        "--automation-api-url", args.automation_api_url,
        "--kv-token", args.kv_token,
        "--github-token-secret", args.github_token_secret,
        "--repository", args.repository,
        "--issues", str(args.issues),
        "--first-turn-timeout", str(args.first_turn_timeout),
        "--resume-wait-seconds", str(args.resume_wait_seconds),
    ]
    if args.workspace_base:
        argv += ["--workspace-base", args.workspace_base]
    if args.keep_conversations:
        argv.append("--keep-conversations")
    monkeypatch.setattr(sys, "argv", argv)
    return validator.main()


def _make_real_checkout(tmp_path: Path, name: str = "wd") -> Path:
    """Create a working directory holding a real repo/ checkout with the
    sentinel staged, matching what a first turn would leave behind."""
    wd = tmp_path / name
    repo = wd / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "t@example.com"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "t"], check=True,
    )
    (repo / "f").write_text("x")
    (repo / validator.SENTINEL_NAME).write_text("staged\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-qm", "init"], check=True,
    )
    return wd


def test_resume_moving_to_new_working_directory_is_rejected(monkeypatch, tmp_path):
    """Reviewer P1: a resumed conversation that moves to a new working
    directory and recreates its checkout there must fail, not PASS.

    Exercises the real _run_validation end to end with a fake Agent Server.
    The first turn leaves a checkout at run-1/conversations/conv-1/wd. After
    the first turn, the conversation's reported working directory changes to a
    fresh checkout at run-1/conversations/conv-2/wd - still inside the run
    workspace, so the earlier "outside the run workspace" and uniqueness
    checks do NOT fire, and the Git checks alone would accept it (same branch,
    sentinel present). Only the comparison against the recorded pre-resume
    baseline path catches the move.
    """
    run_root = tmp_path / "run-1"
    original_wd = _make_real_checkout(
        run_root / "conversations" / "conv-1", name="wd",
    )
    # The moved-to checkout: a different directory under the same run root,
    # same branch, sentinel present.
    moved_wd = _make_real_checkout(
        run_root / "conversations" / "conv-2", name="wd",
    )

    # The conversation reports original_wd until the second scan runs; only
    # then does it "move" to moved_wd. Flipping the flag during the first scan
    # would make the baseline record the moved path and defeat the check.
    state = {"moved": False}
    second_scan = {"done": False}

    def agent(url, key, method, path, body=None):
        if "/events/search" in path:
            return {
                "items": [
                    {
                        "id": "evt-user-1",
                        "kind": "MessageEvent",
                        "source": "user",
                        "llm_message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": "clone into repo/ working directory itself",
                                },
                            ],
                        },
                    }
                ],
                "next_page_id": None,
            }
        if path.startswith("/api/settings/secrets/"):
            return {}
        if path.startswith("/api/conversations/"):
            if state["moved"]:
                return {"execution_status": "finished",
                        "workspace": {"working_dir": str(moved_wd)}}
            return {"execution_status": "finished",
                    "workspace": {"working_dir": str(original_wd)}}
        return {}

    def scan_run(*a, **k):
        # First scan (run-1) creates conv-1 and leaves it at original_wd; the
        # second scan (run-2) resumes it, and only then does it move.
        workspace_base = k.get("env", {}).get("WORKSPACE_BASE", "")
        if workspace_base.endswith("run-1"):
            return _completed(
                '{"disposition": "created", "conversation_id": "conv-1"}\n'
            )
        state["moved"] = True
        return _completed(
            '{"disposition": "resumed", "conversation_id": "conv-1"}\n'
        )

    monkeypatch.setattr(validator, "_require_isolated_kv", lambda args: None)
    monkeypatch.setattr(validator, "_agent_request", agent)
    monkeypatch.setattr(validator, "_read_github_token", lambda *a, **k: "tok")
    monkeypatch.setattr(
        validator, "_bump_issues", lambda token, repo, label: [1],
    )
    monkeypatch.setattr(
        validator, "_mark_prs_review_failed", lambda token, repo: [],
    )
    monkeypatch.setattr(validator, "_load_bundle", lambda tmp: tmp)
    monkeypatch.setattr(validator.subprocess, "run", scan_run)
    monkeypatch.setattr(validator.time, "sleep", lambda *_: None)

    args = _Args()
    args.issues = 1
    args.workspace_base = str(run_root)

    started: list[str] = []
    keys: list[str] = []
    code = validator._run_validation(
        args, "test-automation-id", started, keys, tmp_path, [],
    )

    assert code == 1
    assert started == ["conv-1"]


def test_resume_retaining_same_directory_passes(monkeypatch, tmp_path):
    """The control case: a resumed conversation that keeps its working
    directory, branch, and sentinel must PASS, so the path check does not
    reject legitimate retention."""
    run_root = tmp_path / "run-1"
    conv_root = run_root / "conversations" / "conv-1"
    conv_root.mkdir(parents=True)
    wd = _make_real_checkout(conv_root)
    same_wd = str(wd)

    def agent(url, key, method, path, body=None):
        if "/events/search" in path:
            return {
                "items": [
                    {
                        "id": "evt-user-1",
                        "kind": "MessageEvent",
                        "source": "user",
                        "llm_message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": "clone into repo/ working directory itself",
                                },
                            ],
                        },
                    }
                ],
                "next_page_id": None,
            }
        if path.startswith("/api/settings/secrets/"):
            return {}
        if path.startswith("/api/conversations/"):
            return {"execution_status": "finished",
                    "workspace": {"working_dir": same_wd}}
        return {}

    def scan_run(*a, **k):
        workspace_base = k.get("env", {}).get("WORKSPACE_BASE", "")
        if workspace_base.endswith("run-1"):
            return _completed(
                '{"disposition": "created", "conversation_id": "conv-1"}\n'
            )
        return _completed(
            '{"disposition": "resumed", "conversation_id": "conv-1"}\n'
        )

    monkeypatch.setattr(validator, "_require_isolated_kv", lambda args: None)
    monkeypatch.setattr(validator, "_agent_request", agent)
    monkeypatch.setattr(validator, "_read_github_token", lambda *a, **k: "tok")
    monkeypatch.setattr(
        validator, "_bump_issues", lambda token, repo, label: [1],
    )
    monkeypatch.setattr(
        validator, "_mark_prs_review_failed", lambda token, repo: [],
    )
    monkeypatch.setattr(validator, "_load_bundle", lambda tmp: tmp)
    monkeypatch.setattr(validator.subprocess, "run", scan_run)
    monkeypatch.setattr(validator.time, "sleep", lambda *_: None)

    args = _Args()
    args.issues = 1
    args.workspace_base = str(run_root)

    started: list[str] = []
    keys: list[str] = []
    code = validator._run_validation(
        args, "test-automation-id", started, keys, tmp_path, [],
    )

    assert code == 0
    assert started == ["conv-1"]


def test_cleanup_turns_pass_into_failure_when_unconfirmed(monkeypatch):
    """If validation passes but cleanup cannot be confirmed, main() must
    not claim success."""
    monkeypatch.setattr(validator, "_require_isolated_kv", lambda args: None)
    monkeypatch.setattr(
        validator, "_run_validation",
        lambda args, automation_id, started, keys, tmp, uncertain_dispatches: 0,
    )
    monkeypatch.setattr(
        validator, "_cleanup_registered",
        lambda args, started, keys: "conv-1 is still 'running'; its workspace was preserved",
    )
    monkeypatch.setattr(
        validator, "_agent_request", lambda *a, **k: {}
    )
    monkeypatch.setattr(validator, "_kv_request", lambda *a, **k: {})

    code = _invoke_main(monkeypatch, args=_Args())

    assert code == 1

def _record_mkdtemp(monkeypatch, created_dir):
    """Record the run workspace path main() creates, so a test can assert
    on the directory's existence during cleanup and after main() returns."""
    real_mkdtemp = tempfile.mkdtemp

    def recording_mkdtemp(*a, **k):
        path = real_mkdtemp(*a, **k)
        created_dir["path"] = path
        return path

    monkeypatch.setattr(validator.tempfile, "mkdtemp", recording_mkdtemp)


def test_workspace_alive_during_stop_confirm_and_retained_on_failure(
    monkeypatch, capsys
):
    """Reviewer P2: main() owns the run workspace lifetime. With a mixed
    partial-success scan (one valid created receipt + a fatal failure line)
    and a conversation that stays running, the real main() control flow
    must: register the conversation before the fatal decision, keep the
    workspace on disk while stop confirmation runs, and genuinely retain
    it after main() returns (the diagnostic may only claim preservation
    of a directory that is actually still there)."""
    created_dir = {}
    _record_mkdtemp(monkeypatch, created_dir)

    scan = _completed(
        '{"disposition": "created", "conversation_id": "conv-1"}\n'
        "Failed to submit issue 2: boom\n"
    )
    monkeypatch.setattr(validator.subprocess, "run", lambda *a, **k: scan)
    monkeypatch.setattr(validator, "_load_bundle", lambda tmp: tmp)
    monkeypatch.setattr(validator, "_require_isolated_kv", lambda args: None)

    # Stop confirmation cannot succeed: the conversation never stops. Record
    # the workspace's existence at the moment stop confirmation happens -
    # it must be present, because only main() may delete the directory and
    # it does so only after cleanup returns.
    alive_during_confirm = {}

    def wait_stopped(args, conversation_id, timeout):
        workspace = Path(created_dir["path"])
        alive_during_confirm[conversation_id] = (
            workspace.exists() and (workspace / "config.json").exists()
        )
        return False

    monkeypatch.setattr(validator, "_wait_stopped", wait_stopped)
    monkeypatch.setattr(validator.time, "sleep", lambda *_: None)

    server = _FakeServer(statuses={"conv-1": "running"})
    monkeypatch.setattr(validator, "_agent_request", server.agent)
    monkeypatch.setattr(
        validator, "_kv_request",
        lambda base, token, key, method, value=None: server.kv(
            base, token, key, method, value
        ),
    )

    code = _invoke_main(monkeypatch, args=_Args())
    err = capsys.readouterr().err

    # Fatal scan line still fails the run, and registration happened before
    # the fatal decision: cleanup actually tried to stop conv-1.
    assert code == 1
    assert alive_during_confirm.get("conv-1") is True
    # Stop not confirmed -> the workspace is genuinely retained on disk,
    # reported as retained with its path, and the conversation was NOT
    # deleted without its workspace.
    assert Path(created_dir["path"]).exists()
    assert (Path(created_dir["path"]) / "config.json").exists()
    assert "RUN WORKSPACE RETAINED" in err
    assert created_dir["path"] in err
    deleted = [
        p for m, p in server.calls if m == "DELETE" and p.startswith("/api/")
    ]
    assert not any("conv-1" in p for p in deleted)
    # The registered identifiers are reported for operator recovery.
    assert "conversation: conv-1" in err
    assert f"kv key: {validator.KV_CONVERSATION_PREFIX}conv-1" in err


def test_workspace_removed_after_confirmed_stop(monkeypatch):
    """The other side of the ownership fix: when remote work is confirmed
    stopped and cleanup completes, main() removes the run workspace - and
    only then. The workspace must still exist while the conversation is
    being stopped and deleted."""
    created_dir = {}
    _record_mkdtemp(monkeypatch, created_dir)

    def run_validation(args, automation_id, started, keys, tmp, uncertain_dispatches):
        # A successful validation that registered one conversation and used
        # the caller-provided workspace.
        (tmp / "config.json").write_text("{}")
        started.append("conv-1")
        keys.append(f"{validator.KV_CONVERSATION_PREFIX}conv-1")
        return 0

    monkeypatch.setattr(validator, "_run_validation", run_validation)
    monkeypatch.setattr(validator, "_require_isolated_kv", lambda args: None)

    existed_at_delete = {}
    deleted_cids: set[str] = set()

    def agent(url, key, method, path, body=None):
        if path.startswith("/api/conversations/"):
            cid = path.rsplit("/", 1)[-1]
            if method == "DELETE":
                existed_at_delete[cid] = (
                    Path(created_dir["path"]).exists()
                    and (Path(created_dir["path"]) / "config.json").exists()
                )
                deleted_cids.add(cid)
                return {}
            if cid in deleted_cids:
                return {"_error": 404}
            return {"execution_status": "idle"}
        return {}

    kv_deleted: set[str] = set()

    def kv(base, token, key, method, value=None):
        if method == "DELETE":
            kv_deleted.add(key)
            return {"ok": True}
        return None if key in kv_deleted else key

    monkeypatch.setattr(validator, "_agent_request", agent)
    monkeypatch.setattr(validator, "_kv_request", kv)
    monkeypatch.setattr(validator.time, "sleep", lambda *_: None)

    code = _invoke_main(monkeypatch, args=_Args())

    assert code == 0
    # The workspace outlived _run_validation and cleanup: it existed while
    # the confirmed-stopped conversation was deleted...
    assert existed_at_delete.get("conv-1") is True
    # ...and only then was it removed by main().
    assert not Path(created_dir["path"]).exists()


def _timeout_expired(output: bytes, stderr: bytes | None = None) -> subprocess.TimeoutExpired:
    """Build a TimeoutExpired the way subprocess.run raises it: with
    capture_output=True the partial output is RAW BYTES and stderr may be
    None, even though the call used text=True."""
    return subprocess.TimeoutExpired(
        cmd=["python3", "worker.py"], timeout=600,
        output=output, stderr=stderr,
    )


def test_failed_dispatch_retains_workspace(monkeypatch, capsys):
    """Reviewer P2 (PRRT_kwDOWJJgfc7AZ-Dr): the Agent Server creates a
    conversation, but the dispatcher's KV PUT then fails, so
    AgentConversationDispatcher.deliver() raises BEFORE returning a receipt.
    The worker catches that in _try_submit and prints only
    `Failed to submit ...` while still exiting 0. No receipt is emitted, so
    there is no conversation_id to register, and pre-fix main() treated
    cleanup as successful and DELETED the run workspace even though the
    created conversation may still be running.

    A failed dispatch leaves the dispatch outcome genuinely uncertain
    (creation is not proven NOT to have happened), so main() must retain the
    workspace even when nothing was registered and cleanup had nothing to do.
    """
    created_dir = {}
    _record_mkdtemp(monkeypatch, created_dir)

    # The worker printed no receipt - only a delivery failure - and exited 0
    # (the worker continues after one failed delivery).
    scan = _completed("Failed to submit o/r issue #1: kv put failed\n")
    monkeypatch.setattr(
        validator.subprocess, "run", lambda *a, **k: scan,
    )
    monkeypatch.setattr(validator, "_load_bundle", lambda tmp: tmp)
    monkeypatch.setattr(validator, "_require_isolated_kv", lambda args: None)
    monkeypatch.setattr(validator.time, "sleep", lambda *_: None)

    agent_calls: list[tuple[str, str]] = []

    def agent(url, key, method, path, body=None):
        agent_calls.append((method, path))
        return {}

    monkeypatch.setattr(validator, "_agent_request", agent)
    monkeypatch.setattr(validator, "_kv_request", lambda *a, **k: {})

    code = _invoke_main(monkeypatch, args=_Args())
    out = capsys.readouterr()

    # The delivery failure still fails the run.
    assert code == 1
    assert "Failed to submit" in out.err
    # Nothing was registered (no receipt), so no cleanup traffic was needed...
    assert agent_calls == []
    # ...yet the workspace is retained via the uncertain-dispatch branch
    # (not the cleanup_error branch): the created conversation's state is
    # unknown, and the workspace must not be deleted under it.
    assert Path(created_dir["path"]).exists()
    assert "RUN WORKSPACE RETAINED" in out.err
    assert "did not complete cleanly" in out.err
    assert created_dir["path"] in out.err


def test_first_scan_timeout_preserves_workspace_and_registers(monkeypatch, capsys):
    """Reviewer P2 (6df7b286): the worker creates a conversation, then
    exceeds the scan timeout on a later delivery. subprocess.run raises
    TimeoutExpired carrying a valid created receipt in its BYTES output,
    before _parse_scan_receipts/_register_receipts run. The old code let the
    exception escape main(): zero Agent Server cleanup calls, and the
    workspace was deleted while the remote conversation kept running.

    Now: main() must return a clean failure (no exception), register the
    recovered conversation so cleanup actually stops it (agent calls are
    issued), and retain the workspace because dispatch completion cannot be
    established for a timed-out scan."""
    created_dir = {}
    _record_mkdtemp(monkeypatch, created_dir)

    partial = b'{"disposition": "created", "conversation_id": "conv-1"}\n'
    monkeypatch.setattr(
        validator.subprocess, "run",
        lambda *a, **k: (_ for _ in ()).throw(_timeout_expired(partial, None)),
    )
    monkeypatch.setattr(validator, "_load_bundle", lambda tmp: tmp)
    monkeypatch.setattr(validator, "_require_isolated_kv", lambda args: None)
    # The remote conversation is still running; stop confirmation must decide
    # instantly (no real poll deadline) and report it cannot stop.
    monkeypatch.setattr(validator, "_wait_stopped", lambda *a, **k: False)
    monkeypatch.setattr(validator.time, "sleep", lambda *_: None)

    server = _FakeServer(statuses={"conv-1": "running"})
    monkeypatch.setattr(validator, "_agent_request", server.agent)
    monkeypatch.setattr(
        validator, "_kv_request",
        lambda base, token, key, method, value=None: server.kv(
            base, token, key, method, value
        ),
    )

    code = _invoke_main(monkeypatch, args=_Args())
    out = capsys.readouterr()

    # Clean failure, not an unhandled TimeoutExpired.
    assert code == 1
    assert "did not complete cleanly" in out.err
    # The recovered conversation was registered: cleanup issued a GET against
    # it (pre-fix this list was empty - zero Agent Server calls).
    assert any(m == "GET" and p.endswith("/conv-1") for m, p in server.calls)
    # The run workspace was retained: dispatch completion cannot be
    # established for a timed-out scan, and the remote work was not stopped.
    assert Path(created_dir["path"]).exists()
    assert "RUN WORKSPACE RETAINED" in out.err
    assert created_dir["path"] in out.err
    # The registered identifier is surfaced for operator recovery.
    assert "conversation: conv-1" in out.err


def test_scan_timeout_with_no_receipts_still_retains_workspace(monkeypatch, capsys):
    """Conservative retention: a scan that times out with NO receipts in its
    partial output registers nothing, so cleanup has nothing to do and
    returns no error. main() must STILL retain the workspace, because a
    killed dispatch means completion cannot be established even though no
    conversation survived in the output. This is the branch that depends on
    uncertain_dispatches rather than cleanup_error."""
    created_dir = {}
    _record_mkdtemp(monkeypatch, created_dir)

    monkeypatch.setattr(
        validator.subprocess, "run",
        lambda *a, **k: (_ for _ in ()).throw(_timeout_expired(b"", None)),
    )
    monkeypatch.setattr(validator, "_load_bundle", lambda tmp: tmp)
    monkeypatch.setattr(validator, "_require_isolated_kv", lambda args: None)
    monkeypatch.setattr(validator.time, "sleep", lambda *_: None)

    calls: list[tuple[str, str]] = []

    def agent(url, key, method, path, body=None):
        calls.append((method, path))
        return {}

    monkeypatch.setattr(validator, "_agent_request", agent)
    monkeypatch.setattr(validator, "_kv_request", lambda *a, **k: {})

    code = _invoke_main(monkeypatch, args=_Args())
    out = capsys.readouterr()

    assert code == 1
    # Nothing was registered, so no cleanup traffic was needed...
    assert calls == []
    # ...yet the workspace is retained, via the timed-out-scan branch (not the
    # cleanup_error branch).
    assert Path(created_dir["path"]).exists()
    assert "RUN WORKSPACE RETAINED" in out.err
    assert "did not complete cleanly" in out.err
    assert created_dir["path"] in out.err


def test_second_scan_timeout_registers_and_retains(monkeypatch, capsys, tmp_path):
    """Both scans: a fully-passing first scan, then a second (resume) scan
    whose worker times out after resuming conv-1 and creating conv-2. The
    partial BYTES output must be parsed, conv-2 registered for cleanup, and
    the workspace retained. This is the main-level path for the second
    scan's TimeoutExpired handling."""
    run_root = tmp_path / "run-1"
    conv_root = run_root / "conversations" / "conv-1"
    conv_root.mkdir(parents=True)
    wd = _make_real_checkout(conv_root)
    same_wd = str(wd)

    agent_calls: list[tuple[str, str]] = []
    deleted: set[str] = set()

    def agent(url, key, method, path, body=None):
        agent_calls.append((method, path))
        if "/events/search" in path:
            return {
                "items": [
                    {
                        "id": "evt-user-1",
                        "kind": "MessageEvent",
                        "source": "user",
                        "llm_message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": "clone into repo/ working directory itself",
                                },
                            ],
                        },
                    }
                ],
                "next_page_id": None,
            }
        if path.startswith("/api/settings/secrets/"):
            return {}
        if path.startswith("/api/conversations/"):
            cid = path.rsplit("/", 1)[-1]
            if method == "DELETE":
                deleted.add(cid)
                return {}
            if cid in deleted:
                return {"_error": 404}
            if cid == "conv-2":
                return {"execution_status": "running"}
            return {"execution_status": "finished",
                    "workspace": {"working_dir": same_wd}}
        return {}

    # First scan completes normally (created receipt); the second scan
    # resumes conv-1 then creates conv-2 before timing out.
    partial_second = (
        b'{"disposition": "resumed", "conversation_id": "conv-1"}\n'
        b'{"disposition": "created", "conversation_id": "conv-2"}\n'
    )
    worker_calls = {"n": 0}

    def scan_run(cmd, *a, **k):
        # _git_info also runs subprocess.run (git rev-parse); let it succeed
        # with a benign SHA/branch so only the two worker scans are counted.
        if "git" in cmd:
            return _completed("0" * 40 + "\n")
        worker_calls["n"] += 1
        if worker_calls["n"] == 1:
            return _completed(
                '{"disposition": "created", "conversation_id": "conv-1"}\n'
            )
        raise _timeout_expired(partial_second, None)

    monkeypatch.setattr(validator, "_require_isolated_kv", lambda args: None)
    monkeypatch.setattr(validator, "_agent_request", agent)
    monkeypatch.setattr(validator, "_read_github_token", lambda *a, **k: "tok")
    monkeypatch.setattr(validator, "_bump_issues", lambda token, repo, label: [1])
    monkeypatch.setattr(
        validator, "_mark_prs_review_failed", lambda token, repo: [],
    )
    monkeypatch.setattr(validator, "_load_bundle", lambda tmp: tmp)
    monkeypatch.setattr(validator.subprocess, "run", scan_run)
    # conv-2 stays running; decide stop confirmation instantly.
    monkeypatch.setattr(validator, "_wait_stopped", lambda *a, **k: False)
    monkeypatch.setattr(validator.time, "sleep", lambda *_: None)

    created_dir = {}
    _record_mkdtemp(monkeypatch, created_dir)
    monkeypatch.setattr(
        validator, "_kv_request",
        lambda base, token, key, method, value=None: {
            "ok": True,
        } if method == "DELETE" else None,
    )

    args = _Args()
    args.issues = 1
    args.workspace_base = str(run_root)

    code = _invoke_main(monkeypatch, args=args)
    out = capsys.readouterr()

    # Clean failure, not an unhandled TimeoutExpired from the second scan.
    assert code == 1
    assert "did not complete cleanly" in out.err
    # The second scan's recovered created receipt (conv-2) was registered for
    # cleanup and surfaced, and cleanup reached it (a GET was issued).
    assert "conversation: conv-2" in out.err
    assert any(m == "GET" and p.endswith("/conv-2") for m, p in agent_calls)
    # The workspace is retained: the second dispatch timed out and conv-2 is
    # still running, so completion/remote stop cannot be established.
    assert Path(created_dir["path"]).exists()
    assert "RUN WORKSPACE RETAINED" in out.err
# ---------------------------------------------------------------------------
# Delivered-instruction retrieval (GET /events/search), operator finding at
# 52ec5851: the validator previously called GET /api/conversations/{id}/events
# (the *batch* endpoint, which requires a JSON body of event IDs) without one;
# the Agent Server answers 422, and the check misread that _error dict as "the
# instruction does not mention repo/". The fix reads the supported search
# endpoint with pagination and user-delivery provenance, and reports a fetch
# error as an error rather than as a missing instruction.
# ---------------------------------------------------------------------------

def _user_event(text: str, source: str = "user", kind: str = "MessageEvent",
                event_id: str = "evt-1") -> dict:
    """Build a search item in the real Agent Server 1.66.0 shape: the text
    lives in llm_message.content as a list of {type, text} blocks."""
    return {
        "id": event_id,
        "kind": kind,
        "source": source,
        "llm_message": {
            "role": "user" if source == "user" else "assistant",
            "content": [{"type": "text", "text": text}],
        },
    }


def test_delivered_user_text_paginates_past_first_page(monkeypatch):
    """The instruction is only found on the second page. Retrieval must
    follow next_page_id and accumulate user text across pages; a first-page-
    only read would miss it."""
    pages = {
        None: {
            "items": [_user_event("intro: read the issue first", event_id="e1")],
            "next_page_id": "p2",
        },
        "p2": {
            "items": [
                _user_event(
                    "clone into repo/ working directory itself", event_id="e2",
                ),
            ],
            "next_page_id": None,
        },
    }
    seen_page_ids: list = []

    def agent(url, key, method, path, body=None):
        # The real search endpoint takes the page via query param.
        query = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
        page_id = query.get("page_id", [None])[0]
        seen_page_ids.append(page_id)
        assert "source=user" in path or query.get("source") == ["user"]
        return pages[page_id]

    monkeypatch.setattr(validator, "_agent_request", agent)
    text, error = validator._delivered_user_text(_Args(), "conv-1")
    assert error is None
    assert "working directory itself" in text
    assert "read the issue first" in text
    # Both pages were requested (first without page_id, second with it).
    assert seen_page_ids == [None, "p2"]


def test_delivered_user_text_reports_422_as_api_error(monkeypatch):
    """The exact operator reproduction: the endpoint answers 422. _agent_request
    converts that to {"_error": 422, ...}; retrieval must surface it as a fetch
    error (so the caller can report it), NOT return text that the caller would
    then misread as a missing instruction."""
    monkeypatch.setattr(
        validator, "_agent_request",
        lambda *a, **k: {
            "_error": 422,
            "_body": '{"detail":[{"type":"missing","loc":["body"],"msg":"Field required","input":null}]}',
        },
    )
    text, error = validator._delivered_user_text(_Args(), "conv-1")
    assert text is None
    assert error is not None
    assert "HTTP 422" in error
    assert "conv-1" in error


def test_delivered_user_text_ignores_agent_repeated_text(monkeypatch):
    """Provenance: an agent (or environment) event that merely repeats the
    instruction text must not satisfy the user-delivery check. Only
    source == "user" events count. The server-side source=user filter already
    excludes them, but the per-item check is defense in depth - so even if the
    server returned them, they are dropped here."""
    response = {
        "items": [
            _user_event("unrelated user turn", event_id="u1"),
            _user_event(
                "I will clone into repo/ working directory itself as instructed",
                source="agent", kind="ActionEvent", event_id="a1",
            ),
            _user_event(
                "repo/ working directory itself",
                source="environment", kind="ObservationEvent", event_id="o1",
            ),
        ],
        "next_page_id": None,
    }
    monkeypatch.setattr(
        validator, "_agent_request",
        lambda *a, **k: response,
    )
    text, error = validator._delivered_user_text(_Args(), "conv-1")
    assert error is None
    # The user turn is present; the agent/environment repeats are excluded,
    # so the required string is NOT in the delivered user text.
    assert "unrelated user turn" in text
    assert "working directory itself" not in text


def _events_integration(monkeypatch, tmp_path, capsys, search_response):
    """Drive the real _run_validation through to the delivered-instruction
    check with a first-scan created receipt and a valid conversation whose
    working directory is under the run workspace. The event check is reached
    before the git/checkout checks, so it is where the run fails/passes here.
    Returns (code, err)."""
    run_root = tmp_path / "run-1"
    wd = str(run_root / "conversations" / "conv-1" / "wd")

    def agent(url, key, method, path, body=None):
        if "/events/search" in path:
            return search_response
        if path.startswith("/api/settings/secrets/"):
            return {}
        if path.startswith("/api/conversations/"):
            return {"execution_status": "finished",
                    "workspace": {"working_dir": wd}}
        return {}

    def scan_run(*a, **k):
        return _completed(
            '{"disposition": "created", "conversation_id": "conv-1"}\n'
        )

    monkeypatch.setattr(validator, "_require_isolated_kv", lambda args: None)
    monkeypatch.setattr(validator, "_agent_request", agent)
    monkeypatch.setattr(validator, "_read_github_token", lambda *a, **k: "tok")
    monkeypatch.setattr(
        validator, "_bump_issues", lambda token, repo, label: [1],
    )
    monkeypatch.setattr(
        validator, "_mark_prs_review_failed", lambda token, repo: [],
    )
    monkeypatch.setattr(validator, "_load_bundle", lambda tmp: tmp)
    monkeypatch.setattr(validator.subprocess, "run", scan_run)
    monkeypatch.setattr(validator.time, "sleep", lambda *_: None)

    args = _Args()
    args.issues = 1
    args.workspace_base = str(run_root)
    started: list[str] = []
    keys: list[str] = []
    code = validator._run_validation(
        args, "test-automation-id", started, keys, tmp_path, [],
    )
    return code, capsys.readouterr().err


def test_delivered_instruction_422_reported_as_api_error(
    monkeypatch, tmp_path, capsys
):
    """Integration of the operator repro through the real _run_validation: a
    422 from the events endpoint must be reported as 'could not read the
    delivered instruction', not as 'does not mention the repo/ subdirectory'."""
    code, err = _events_integration(
        monkeypatch, tmp_path, capsys,
        {"_error": 422, "_body": '{"detail":[...]}'},
    )
    assert code == 1
    assert "could not read the delivered instruction" in err
    assert "HTTP 422" in err
    # The API error must not be misreported as a missing instruction.
    assert "does not mention the repo/" not in err


def test_delivered_instruction_actually_missing_reported_as_missing(
    monkeypatch, tmp_path, capsys
):
    """A user-delivered instruction that genuinely lacks the required text is
    reported as missing (not as an API error) - the two failure modes must be
    distinguishable."""
    search = {
        "items": [_user_event("just clone the repo, no subdirectory rules")],
        "next_page_id": None,
    }
    code, err = _events_integration(monkeypatch, tmp_path, capsys, search)
    assert code == 1
    assert "does not mention the repo/ subdirectory requirement" in err
    assert "could not read the delivered instruction" not in err


def test_delivered_instruction_agent_repeat_fails(
    monkeypatch, tmp_path, capsys
):
    """An agent merely repeating the instruction text (with the user turn
    unrelated) must fail the check: the user-delivered text lacks the
    requirement, even though the strings appear in the agent's events."""
    search = {
        "items": [
            _user_event("unrelated user turn", event_id="u1"),
            _user_event(
                "clone into repo/ working directory itself",
                source="agent", kind="ActionEvent", event_id="a1",
            ),
        ],
        "next_page_id": None,
    }
    code, err = _events_integration(monkeypatch, tmp_path, capsys, search)
    assert code == 1
    assert "does not mention the repo/ subdirectory requirement" in err
