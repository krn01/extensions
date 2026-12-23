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
        {"head": {"sha": "b" * 40, "ref": "openhands/issue-1"}},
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
    pr = {
        "state": "open",
        "draft": False,
        "mergeable": True,
        "head": {"sha": "a" * 40, "ref": "openhands/issue-1"},
        "base": {"ref": "main", "sha": "c" * 40},
        **changes,
    }
    calls = []
    run.gh = lambda *args: calls.append(args) or pr
    assert run.merge(1, "a" * 40) is None
    assert calls == [("GET", "/pulls/1")]


def forgejo_compare(base, sha, comparison):
    """Forgejo's compare answer: commits the second ref has that the first lacks."""
    ahead = 1 if comparison in ("ahead", "diverged") else 0
    behind = 1 if comparison in ("behind", "diverged") else 0

    def answer(path):
        if path == f"/compare/{base}...{sha}":
            return {"total_commits": ahead}
        if path == f"/compare/{sha}...{base}":
            return {"total_commits": behind}
        raise AssertionError(path)

    return answer


@pytest.mark.parametrize("base_branch", ["main", "release"])
@pytest.mark.parametrize(
    "review,ci,comparison,merged",
    [
        ("success", True, "ahead", True),
        ("failure", True, "ahead", False),
        ("success", False, "ahead", False),
        ("success", True, "behind", False),
    ],
)
def test_watchdog_requires_exact_acceptance_ci_and_current_base(
    tmp_path, monkeypatch, review, ci, comparison, merged, base_branch
):
    cls = worker("github-delivery-watchdog", tmp_path, monkeypatch).DeliveryWatchdog
    run = object.__new__(cls)
    run.config = {}
    sha = "a" * 40
    calls = []
    compare = forgejo_compare(base_branch, sha, comparison)
    state = {"merged": False}

    def gh(method, path, body=None):
        calls.append((method, path, body))
        if path == "":
            return {"default_branch": base_branch}
        if path == "/pulls/1":
            return {
                "state": "open",
                "draft": False,
                "mergeable": True,
                "merged": state["merged"],
                "merge_commit_sha": "m" * 40 if state["merged"] else None,
                "head": {"sha": sha, "ref": "openhands/issue-1"},
                "base": {"ref": base_branch, "sha": "c" * 40},
            }
        if "/compare/" in path:
            return compare(path)
        if path == "/labels":
            return []
        if path == "/pulls/1/merge":
            state["merged"] = True
            return {}
        return {}

    run.gh = gh
    run.gh_pages = lambda path: [{"id": 5, "name": "openhands-review"}] if path == "/labels" else []
    run.statuses = lambda sha: {
        "software-factory/tests": "success",
        "software-factory/review": review,
    }
    run.ci_passed = lambda sha: ci
    result = run.merge(1, sha)
    assert bool(result and result.get("merged")) is merged
    if merged:
        assert result == {"merged": True, "sha": "m" * 40}
        assert ("POST", "/pulls/1/merge", {"Do": "squash", "head_commit_id": sha}) in calls
    else:
        assert not any(c[1].endswith("/merge") for c in calls)


def test_watchdog_updates_accepted_branch_for_fresh_review(tmp_path, monkeypatch):
    cls = worker("github-delivery-watchdog", tmp_path, monkeypatch).DeliveryWatchdog
    run = object.__new__(cls)
    run.config = {}
    sha = "a" * 40
    calls = []
    compare = forgejo_compare("main", sha, "diverged")

    def gh(method, path, body=None):
        calls.append((method, path, body))
        if path == "":
            return {"default_branch": "main"}
        if path == "/pulls/1":
            return {
                "state": "open",
                "draft": False,
                "mergeable": True,
                "head": {"sha": sha, "ref": "openhands/issue-1"},
                "base": {"ref": "main", "sha": "c" * 40},
            }
        if "/compare/" in path:
            return compare(path)
        return {}

    run.gh = gh
    # Forgejo adds labels by id, looked up once per repository.
    run.gh_pages = lambda path: [{"id": 5, "name": "openhands-review"}] if path == "/labels" else []
    run.statuses = lambda sha: {
        "software-factory/tests": "success",
        "software-factory/review": "success",
    }
    run.ci_passed = lambda sha: True

    assert run.merge(1, sha) == {"updated": True}
    assert calls[-3:] == [
        ("POST", "/issues/1/labels", {"labels": [5]}),
        ("GET", "/pulls/1", None),
        ("POST", "/pulls/1/update?style=merge", None),
    ]


@pytest.mark.parametrize(
    "error",
    [
        HTTPError("http://127.0.0.1:31877/api/v1", 409, "Conflict", {}, None),
        TimeoutError("Forgejo unavailable"),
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


@pytest.mark.parametrize("required,expected", [([], True), (["ci.yml"], False)])
def test_actions_are_optional_but_configured_workflows_are_required(
    tmp_path, monkeypatch, required, expected
):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {"required_workflow_ids": required}
    run.gh = lambda *args: {"workflow_runs": [], "total_count": 0}
    assert run.ci_passed("a" * 40) is expected


def forgejo_run(**changes):
    """One Forgejo Actions run as GET /actions/runs reports it."""
    return {
        "id": 10,
        "index_in_repo": 1,
        "workflow_id": "ci.yml",
        "commit_sha": "sha",
        "trigger_event": "pull_request",
        "prettyref": "feature",
        "status": "failure",
        "html_url": "http://127.0.0.1:31877/o/r/actions/runs/1",
        **changes,
    }


@pytest.mark.parametrize(
    "changes,expected",
    [
        ({}, True),
        ({"status": "failure"}, False),
        ({"status": "running"}, False),
        ({"status": "waiting"}, False),
        ({"need_approval": True}, False),
        ({"workflow_id": "other.yml"}, False),
        ({"trigger_event": "push"}, False),
        ({"prettyref": "other-branch"}, False),
        ({"commit_sha": "other-commit"}, False),
    ],
)
def test_new_actions_execution_supersedes_only_its_own_trigger(
    tmp_path, monkeypatch, changes, expected
):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {"required_workflow_ids": ["ci.yml"]}
    old = forgejo_run()
    new = forgejo_run(**{"id": 11, "index_in_repo": 2, "status": "success", **changes})
    # Deliberately unsorted: correctness must not depend on API response order.
    run.gh = lambda *args: {"workflow_runs": [old, new], "total_count": 2}
    assert run.ci_passed("sha") is expected


def test_native_actions_rerun_keeps_its_run_identity(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {"required_workflow_ids": ["ci.yml"]}
    run.gh = lambda *args: {
        "workflow_runs": [forgejo_run(status="success")], "total_count": 1
    }
    assert run.ci_passed("sha")


def test_watchdog_compares_against_the_base_branch_not_the_recorded_sha(
    tmp_path, monkeypatch
):
    # A PR's recorded base sha is not where the base branch is now, so the
    # watchdog compares the head against the base branch itself.
    cls = worker("github-delivery-watchdog", tmp_path, monkeypatch).DeliveryWatchdog
    run = object.__new__(cls)
    run.config = {}
    sha = "a" * 40
    paths = []
    compare = forgejo_compare("main", sha, "behind")

    def gh(method, path, body=None):
        paths.append(path)
        if path == "":
            return {"default_branch": "main"}
        if path == "/pulls/1":
            return {
                "state": "open",
                "draft": False,
                "mergeable": True,
                "head": {"sha": sha, "ref": "openhands/issue-1"},
                "base": {"ref": "main", "sha": "c" * 40},
            }
        if "/compare/" in path:
            return compare(path)
        return {}

    run.gh = gh
    run.gh_pages = lambda path: [{"id": 5, "name": "openhands-review"}] if path == "/labels" else []
    run.statuses = lambda sha: {
        "software-factory/tests": "success",
        "software-factory/review": "success",
    }
    run.ci_passed = lambda sha: True

    run.merge(1, sha)

    assert f"/compare/main...{sha}" in paths
    assert f"/compare/{sha}...main" in paths
    assert not any("c" * 40 in path for path in paths)
    assert "/pulls/1/update?style=merge" in paths
