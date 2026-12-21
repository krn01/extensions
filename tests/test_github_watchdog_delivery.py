"""Contract tests for independent watchdog delivery."""

import json
import subprocess
import sys
from urllib.error import HTTPError

import pytest
from github_automation_helpers import ROOT, worker
from openhands.sdk.skills import install_skill


def test_installed_watchdog_skill_imports_worker(tmp_path):
    name = "github-delivery-watchdog"
    install_skill(source=str(ROOT / "skills" / name), installed_dir=tmp_path)
    result = subprocess.run(
        [sys.executable, "-c", "import worker"],
        cwd=tmp_path / name / "scripts",
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "changes",
    [
        {
            "head": {
                "sha": "b" * 40,
                "ref": "openhands/issue-1",
                "repo": {"full_name": "owner/repo"},
            }
        },
        {"draft": True},
        {"mergeable": None},
        {"state": "closed"},
        {"base": {"sha": "c" * 40, "ref": "release"}},
    ],
)
def test_watchdog_rejects_ineligible_pr_before_merge(tmp_path, monkeypatch, changes):
    cls = worker("github-delivery-watchdog", tmp_path, monkeypatch).DeliveryWatchdog
    run = object.__new__(cls)
    run.config = {"base_branch": "main"}
    run.repository = "owner/repo"
    pr = {
        "state": "open",
        "draft": False,
        "mergeable": True,
        "head": {
            "sha": "a" * 40,
            "ref": "openhands/issue-1",
            "repo": {"full_name": "owner/repo"},
        },
        "base": {"ref": "main", "sha": "c" * 40},
        **changes,
    }
    calls = []

    def gh(method, path, body=None):
        calls.append((method, path, body) if body is not None else (method, path))
        return {"status": "ahead"} if path.startswith("/compare/") else pr

    run.gh = gh
    assert run.merge(1, "a" * 40) is None
    assert calls[0] == ("GET", "/pulls/1")
    assert not any(call[0] == "PUT" for call in calls)


@pytest.mark.parametrize("base_branch", ["main", "release"])
@pytest.mark.parametrize(
    "review,ci,comparison,merged",
    [
        ("success", True, "ahead", True),
        ("failure", True, "ahead", False),
        ("success", False, "ahead", False),
    ],
)
def test_watchdog_requires_exact_acceptance_ci_and_current_base(
    tmp_path, monkeypatch, review, ci, comparison, merged, base_branch
):
    cls = worker("github-delivery-watchdog", tmp_path, monkeypatch).DeliveryWatchdog
    run = object.__new__(cls)
    run.config = {}
    run.repository = "owner/repo"
    sha = "a" * 40
    calls = []

    def gh(method, path, body=None):
        calls.append((method, path, body))
        if path == "":
            return {"default_branch": base_branch}
        if path == "/pulls/1":
            return {
                "state": "open",
                "draft": False,
                "mergeable": True,
                "head": {
                    "sha": sha,
                    "ref": "openhands/issue-1",
                    "repo": {"full_name": "owner/repo"},
                },
                "base": {"ref": base_branch, "sha": "c" * 40},
            }
        if "/compare/" in path:
            return {"status": comparison}
        return {"merged": True}

    run.gh = gh
    run.statuses = lambda sha: {
        "software-factory/tests": "success",
        "software-factory/review": review,
    }
    run.ci_passed = lambda sha: ci
    assert bool(run.merge(1, sha)) is merged
    if merged:
        assert calls[-1] == (
            "PUT",
            "/pulls/1/merge",
            {"sha": sha, "merge_method": "squash"},
        )
    else:
        assert not any(c[0] == "PUT" for c in calls)


def test_watchdog_updates_accepted_branch_for_fresh_review(tmp_path, monkeypatch):
    cls = worker("github-delivery-watchdog", tmp_path, monkeypatch).DeliveryWatchdog
    run = object.__new__(cls)
    run.config = {}
    run.repository = "owner/repo"
    sha = "a" * 40
    calls = []

    def gh(method, path, body=None):
        calls.append((method, path, body))
        if path == "":
            return {"default_branch": "main"}
        if path == "/pulls/1":
            return {
                "state": "open",
                "draft": False,
                "mergeable": True,
                "head": {
                    "sha": sha,
                    "ref": "openhands/issue-1",
                    "repo": {"full_name": "owner/repo"},
                },
                "base": {"ref": "main", "sha": "c" * 40},
            }
        if "/compare/" in path:
            return {"status": "diverged", "behind_by": 1}
        return {"message": "Updating pull request branch."}

    run.gh = gh
    run.statuses = lambda sha: {
        "software-factory/tests": "success",
        "software-factory/review": "success",
    }
    run.ci_passed = lambda sha: True

    assert run.merge(1, sha) == {"message": "Updating pull request branch."}
    assert calls[-2:] == [
        ("POST", "/issues/1/labels", {"labels": ["openhands-review"]}),
        ("PUT", "/pulls/1/update-branch", {"expected_head_sha": sha}),
    ]


def test_watchdog_refreshes_before_review_and_acceptance_gates(tmp_path, monkeypatch):
    cls = worker("github-delivery-watchdog", tmp_path, monkeypatch).DeliveryWatchdog
    run = object.__new__(cls)
    run.config = {"branch_prefix": "managed"}
    run.repository = "owner/repo"
    sha = "a" * 40
    calls = []

    def gh(method, path, body=None):
        calls.append((method, path, body))
        if path == "":
            return {"default_branch": "master"}
        if path == "/pulls/1":
            return {
                "state": "open",
                "draft": False,
                "mergeable": False,
                "head": {
                    "sha": sha,
                    "ref": "managed-12",
                    "repo": {"full_name": "owner/repo"},
                },
                "base": {"ref": "master", "sha": "c" * 40},
                "labels": [{"name": "openhands-review"}],
            }
        if "/compare/" in path:
            return {"status": "behind", "behind_by": 2}
        return {"message": "Updating pull request branch."}

    run.gh = gh
    run.statuses = lambda _sha: pytest.fail("stale head must not reach status gates")
    run.ci_passed = lambda _sha: pytest.fail("stale head must not reach Actions gate")

    assert run.merge(1, sha) == {"message": "Updating pull request branch."}
    assert calls[-1] == (
        "PUT",
        "/pulls/1/update-branch",
        {"expected_head_sha": sha},
    )
    assert not any(path == "/pulls/1/merge" for _, path, _ in calls)


def test_watchdog_does_not_report_failure_after_head_moves(tmp_path, monkeypatch):
    cls = worker("github-delivery-watchdog", tmp_path, monkeypatch).DeliveryWatchdog
    run = object.__new__(cls)
    run.config = {}
    run.repository = "owner/repo"
    sha = "a" * 40
    latest_sha = "b" * 40
    base_sha = "c" * 40
    calls = []
    pull_reads = 0

    def gh(method, path, body=None):
        nonlocal pull_reads
        calls.append((method, path, body))
        if path == "":
            return {"default_branch": "main"}
        if path == "/git/ref/heads/main":
            return {"object": {"sha": base_sha}}
        if path == "/pulls/1":
            pull_reads += 1
            head = sha if pull_reads == 1 else latest_sha
            return {
                "state": "open",
                "head": {
                    "sha": head,
                    "ref": "openhands/issue-1",
                    "repo": {"full_name": "owner/repo"},
                },
                "base": {"ref": "main", "sha": base_sha},
                "labels": [{"name": "openhands-review"}],
            }
        if path.startswith("/compare/"):
            return {"status": "behind", "base_commit": {"sha": base_sha}}
        if path == "/pulls/1/update-branch":
            raise HTTPError("https://api.github.com", 422, "Conflict", {}, None)
        raise AssertionError((method, path))

    run.gh = gh

    assert run.merge(1, sha) == {"stale": True, "reevaluate": True}
    assert not any(path == "/issues/1/comments" for _, path, _ in calls)


def test_watchdog_uses_live_head_as_conditional_update_guard(tmp_path, monkeypatch):
    cls = worker("github-delivery-watchdog", tmp_path, monkeypatch).DeliveryWatchdog
    run = object.__new__(cls)
    run.config = {}
    run.repository = "owner/repo"
    original = "a" * 40
    live = "b" * 40
    calls = []

    def gh(method, path, body=None):
        calls.append((method, path, body))
        if path == "":
            return {"default_branch": "main"}
        if path == "/pulls/1":
            return {
                "state": "open",
                "head": {
                    "sha": live,
                    "ref": "openhands/issue-1",
                    "repo": {"full_name": "owner/repo"},
                },
                "base": {"ref": "main"},
                "draft": False,
                "mergeable": True,
            }
        if path.startswith("/compare/"):
            return {"status": "behind"}
        return {}

    run.gh = gh

    assert run.merge(1, original) is None
    assert calls == [
        ("GET", "/pulls/1", None),
        ("GET", "", None),
    ]


def test_watchdog_reports_update_failure_once_for_unchanged_evidence(
    tmp_path, monkeypatch
):
    cls = worker("github-delivery-watchdog", tmp_path, monkeypatch).DeliveryWatchdog
    run = object.__new__(cls)
    run.config = {}
    run.repository = "owner/repo"
    sha = "a" * 40
    base_sha = "c" * 40
    calls = []
    existing_comments = []

    def gh(method, path, body=None):
        calls.append((method, path, body))
        if path == "":
            return {"default_branch": "main"}
        if path == "/git/ref/heads/main":
            return {"object": {"sha": base_sha}}
        if path == "/pulls/1":
            return {
                "state": "open",
                "head": {
                    "sha": sha,
                    "ref": "openhands/issue-1",
                    "repo": {"full_name": "owner/repo"},
                },
                "base": {"ref": "main", "sha": base_sha},
                "labels": [{"name": "openhands-review"}],
            }
        if path.startswith("/compare/"):
            return {"status": "behind"}
        if path == "/pulls/1/update-branch":
            raise HTTPError("https://api.github.com", 422, "Conflict", {}, None)
        if path == "/issues/1/comments":
            if method == "GET":
                return existing_comments
            existing_comments.append({"body": body["body"]})
            return body
        raise AssertionError((method, path))

    run.gh = gh
    run.gh_pages = lambda path: gh("GET", path)
    run.comment = lambda number, body: gh(
        "POST", f"/issues/{number}/comments", {"body": body}
    )

    first = run.merge(1, sha)
    second = run.merge(1, sha)

    assert first["blocked"] is True
    assert second == {"blocked": True, "deduplicated": True}
    assert sum(method == "POST" for method, _, _ in calls) == 1
    assert any("http-422" in comment["body"] for comment in existing_comments)
    assert not any(path == "/pulls/1/merge" for _, path, _ in calls)


def test_watchdog_does_not_refresh_managed_prefix_fork_pr(tmp_path, monkeypatch):
    cls = worker("github-delivery-watchdog", tmp_path, monkeypatch).DeliveryWatchdog
    run = object.__new__(cls)
    run.config = {"branch_prefix": "managed"}
    run.repository = "owner/repo"
    calls = []
    sha = "a" * 40

    def gh(method, path, body=None):
        calls.append((method, path, body))
        if path == "":
            return {"default_branch": "main"}
        return {
            "state": "open",
            "head": {
                "sha": sha,
                "ref": "managed-12",
                "repo": {"full_name": "contributor/repo"},
            },
            "base": {"ref": "main"},
        }

    run.gh = gh

    assert run.merge(1, sha) is None
    assert not any(method in {"POST", "PUT"} for method, _, _ in calls)


@pytest.mark.parametrize(
    "error",
    [
        HTTPError("https://api.github.com", 409, "Conflict", {}, None),
        TimeoutError("GitHub unavailable"),
        json.JSONDecodeError("Invalid response", "", 0),
        KeyError("head"),
    ],
)
def test_watchdog_continues_after_a_pr_api_failure(tmp_path, monkeypatch, error):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.gh_pages = lambda path: [
        {"number": 1, "head": {"sha": "a"}},
        {"number": 2, "head": {"sha": "b"}},
    ]
    visited = []

    def merge(number, sha):
        visited.append(number)
        if number == 1:
            raise error
        return {"merged": True}

    run.merge = merge
    run.run()
    assert visited == [1, 2]


@pytest.mark.parametrize("required,expected", [([], True), ([123], False)])
def test_actions_are_optional_but_configured_workflows_are_required(
    tmp_path, monkeypatch, required, expected
):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {"required_workflow_ids": required}
    run.gh = lambda *args: {"workflow_runs": [], "total_count": 0}
    assert run.ci_passed("a" * 40) is expected


@pytest.mark.parametrize(
    "changes,expected",
    [
        ({}, True),
        ({"conclusion": "failure"}, False),
        ({"status": "in_progress"}, False),
        ({"workflow_id": 2}, False),
        ({"event": "push"}, False),
        ({"head_branch": "other-branch"}, False),
        ({"head_sha": "other-commit"}, False),
    ],
)
def test_new_actions_execution_supersedes_only_its_own_trigger(
    tmp_path, monkeypatch, changes, expected
):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {"required_workflow_ids": [1]}
    old = {
        "id": 10,
        "run_number": 1,
        "workflow_id": 1,
        "head_sha": "sha",
        "event": "pull_request",
        "head_branch": "feature",
        "status": "completed",
        "conclusion": "failure",
    }
    new = {**old, "id": 11, "run_number": 2, "conclusion": "success", **changes}
    # Deliberately unsorted: correctness must not depend on API response order.
    run.gh = lambda *args: {"workflow_runs": [old, new], "total_count": 2}
    assert run.ci_passed("sha") is expected


def test_native_actions_rerun_keeps_its_run_identity(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {"required_workflow_ids": [1]}
    result = {
        "id": 10,
        "run_number": 1,
        "run_attempt": 2,
        "workflow_id": 1,
        "head_sha": "sha",
        "event": "pull_request",
        "head_branch": "feature",
        "status": "completed",
        "conclusion": "success",
    }
    run.gh = lambda *args: {"workflow_runs": [result], "total_count": 1}
    assert run.ci_passed("sha")


def test_watchdog_compares_against_the_base_branch_not_the_recorded_sha(
    tmp_path, monkeypatch
):
    # GitHub does not advance a PR's recorded base sha when the base branch
    # moves, so comparing against it never reports the PR as behind.
    cls = worker("github-delivery-watchdog", tmp_path, monkeypatch).DeliveryWatchdog
    run = object.__new__(cls)
    run.config = {}
    run.repository = "owner/repo"
    sha = "a" * 40
    paths = []

    def gh(method, path, body=None):
        paths.append(path)
        if path == "":
            return {"default_branch": "main"}
        if path == "/pulls/1":
            return {
                "state": "open",
                "draft": False,
                "mergeable": True,
                "head": {
                    "sha": sha,
                    "ref": "openhands/issue-1",
                    "repo": {"full_name": "owner/repo"},
                },
                "base": {"ref": "main", "sha": "c" * 40},
            }
        if "/compare/" in path:
            return {"status": "behind", "behind_by": 3}
        return {}

    run.gh = gh
    run.statuses = lambda sha: {
        "software-factory/tests": "success",
        "software-factory/review": "success",
    }
    run.ci_passed = lambda sha: True

    run.merge(1, sha)

    assert f"/compare/main...{sha}" in paths
    assert not any("c" * 40 in path for path in paths)
    assert "/pulls/1/update-branch" in paths
