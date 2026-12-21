"""Contract tests for independent watchdog delivery."""

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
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

    def gh(method, path, body=None):
        calls.append((method, path, body))
        if path == "":
            return {"default_branch": base_branch}
        if path == "/pulls/1":
            return {
                "state": "open",
                "draft": False,
                "mergeable": True,
                "head": {"sha": sha, "ref": "openhands/issue-1"},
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
    run.config = {
        "trigger_label": "ready-for-dev",
        "review_trigger_label": "openhands-review",
    }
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
                "head": {"sha": sha, "ref": "openhands/issue-1"},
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
    run.config = {}
    run.check_stalled_issues = lambda: None
    run.update_operator_list = lambda: None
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
                "head": {"sha": sha, "ref": "openhands/issue-1"},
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


def test_stall_report_is_deduplicated_by_episode_and_records_label_ownership(
    tmp_path, monkeypatch
):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {}
    now = datetime.now(timezone.utc)
    issue = {"number": 7, "labels": [{"name": "ready-for-dev"}]}
    comments = []
    labels = []
    run.stall_report_comment = lambda number, episode: comments[0] if comments else None

    def gh(method, path, body=None):
        if path.endswith("comments"):
            comments.append(body)
            return {"id": 70, "body": body["body"]}
        else:
            labels.append((method, path, body))
            issue["labels"].append({"name": "needs-operator"})
            return {}

    def add_label(number, comment):
        labels.append(("POST", f"/issues/{number}/labels", {"labels": ["needs-operator"]}))
        issue["labels"].append({"name": "needs-operator"})

    run.add_operator_label = add_label

    run.gh = gh

    run.report_stall(issue, now - timedelta(hours=6), None, now)
    run.report_stall(issue, now - timedelta(hours=6), None, now)

    assert len(comments) == 1
    assert "6.0 hours" in comments[0]["body"]
    assert "branch does not exist" in comments[0]["body"]
    assert "added=true" in comments[0]["body"]
    assert labels == [("POST", "/issues/7/labels", {"labels": ["needs-operator"]})]


def test_existing_operator_label_is_not_claimed_by_stall_report(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {}
    now = datetime.now(timezone.utc)
    issue = {"number": 8, "labels": [{"name": "needs-operator"}]}
    calls = []
    run.stall_report_comment = lambda number, episode: None
    run.gh = lambda *args: calls.append(args)

    run.report_stall(issue, now - timedelta(hours=6), now - timedelta(hours=5), now)

    assert "added=false" in calls[0][2]["body"]
    assert len(calls) == 1


def test_completed_stall_report_does_not_restore_removed_operator_label(
    tmp_path, monkeypatch
):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {}
    now = datetime.now(timezone.utc)
    issue = {"number": 8, "labels": [{"name": "ready-for-dev"}]}
    report = {
        "body": "Report\n<!-- delivery-watchdog-stall:episode;added=true;event=51 -->"
    }
    run.stall_report_comment = lambda number, episode: report
    calls = []
    run.add_operator_label = lambda number, comment: calls.append((number, comment))

    run.report_stall(issue, now - timedelta(hours=6), None, now)

    assert calls == []


def test_open_pr_clears_watchdog_label_even_if_trigger_was_removed(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {}
    run.gh_pages = lambda endpoint: [{"head": {"ref": "openhands/issue-9"}}]
    run.open_issues = lambda: [{"number": 9, "labels": [{"name": "needs-operator"}]}]
    run.has_watchdog_operator_label = lambda number: True
    calls = []
    run.gh = lambda *args: calls.append(args)

    run.check_stalled_issues()

    assert calls == [("DELETE", "/issues/9/labels/needs-operator")]


def test_foreign_comment_cannot_suppress_or_claim_a_watchdog_report(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.watchdog_login = "watchdog"
    run.issue_comments = lambda number: [
        {
            "user": {"login": "issue-author"},
            "body": "<!-- delivery-watchdog-stall:episode;added=true -->",
        }
    ]

    assert run.watchdog_comments(3) == []


def test_operator_label_ownership_matches_the_current_label_event(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.watchdog_login = "watchdog"
    events = [
        {
            "id": 51,
            "event": "labeled",
            "created_at": "2026-01-01T00:00:00Z",
            "label": {"name": "needs-operator"},
            "actor": {"login": "watchdog"},
        }
    ]
    run.gh_pages = lambda endpoint: events
    run.issue_comments = lambda number: [
        {
            "id": 70,
            "user": {"login": "watchdog"},
            "body": "<!-- delivery-watchdog-stall:x;added=true;event=51 -->",
        }
    ]

    assert run.has_watchdog_operator_label(3)
    events[:] = [
        {
            "id": 52,
            "event": "unlabeled",
            "created_at": "2026-01-02T00:00:00Z",
            "label": {"name": "needs-operator"},
            "actor": {"login": "watchdog"},
        },
        {
            "id": 53,
            "event": "labeled",
            "created_at": "2026-01-03T00:00:00Z",
            "label": {"name": "needs-operator"},
            "actor": {"login": "operator"},
        },
    ]

    assert not run.has_watchdog_operator_label(3)


def test_adding_operator_label_records_its_exact_event_id(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    comment = {"id": 70, "body": "Report\n<!-- delivery-watchdog-stall:x;added=true -->"}
    calls = []
    run.gh = lambda *args: calls.append(args)
    run.current_operator_label_event_id = lambda number: 1234

    run.add_operator_label(3, comment)

    assert calls == [
        ("POST", "/issues/3/labels", {"labels": ["needs-operator"]}),
        (
            "PATCH",
            "/issues/comments/70",
            {"body": "Report\n<!-- delivery-watchdog-stall:x;added=true;event=1234 -->"},
        ),
    ]


def test_operator_list_sorts_and_marks_old_items_without_comments(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {"repos": ["owner/one", "owner/two"], "summary_repository": "owner/summary"}
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=3)
    recent = now - timedelta(days=1)
    writes = []

    def api(method, path, params=None, body=None):
        if path.endswith("/issues") and method == "GET":
            if path == "/repos/owner/one/issues":
                return [{"number": 1, "title": "Old", "html_url": "https://github.com/owner/one/issues/1"}]
            if path == "/repos/owner/two/issues":
                return [{"number": 2, "title": "Recent", "html_url": "https://github.com/owner/two/issues/2"}]
            if path == "/repos/owner/summary/issues":
                return [{"number": 9, "title": "Waiting on the operator", "body": "old summary", "state": "open"}]
            return []
        if path.endswith("/events"):
            added = old if "/one/" in path else recent
            return [{"event": "labeled", "created_at": added.isoformat(), "label": {"name": "needs-operator"}}]
        writes.append((method, path, body))
        return {}

    run.api = api
    run.update_operator_list()

    updated = next(write for write in writes if write[0] == "PATCH")[2]["body"]
    assert updated.index("Old") < updated.index("Recent")
    assert "**- [Old]" in updated
    assert "<!-- delivery-watchdog-summary:" in updated
