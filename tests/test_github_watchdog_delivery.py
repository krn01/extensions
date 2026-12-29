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
                "head": {
                    "sha": sha,
                    "ref": "openhands/issue-1",
                    "repo": {"full_name": "owner/repo"},
                },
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


@pytest.mark.parametrize("native_requests", [False, True])
def test_watchdog_updates_accepted_branch_for_fresh_review(tmp_path, monkeypatch, native_requests):
    cls = worker("github-delivery-watchdog", tmp_path, monkeypatch).DeliveryWatchdog
    run = object.__new__(cls)
    run.config = {
        "trigger_label": "status/ready",
        "review_trigger_label": "openhands-review",
    }
    run.repository = "owner/repo"
    if native_requests:
        run.config["review_request_logins"] = ["reviewer-a", "reviewer-b"]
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
                "head": {
                    "sha": sha,
                    "ref": "openhands/issue-1",
                    "repo": {"full_name": "owner/repo"},
                },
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
    expected_handoff = (
        ("POST", "/pulls/1/requested_reviewers", {"reviewers": ["reviewer-a", "reviewer-b"]})
        if native_requests else ("POST", "/issues/1/labels", {"labels": [5]})
    )
    assert calls[-3:] == [
        ("GET", "/pulls/1", None),
        ("POST", "/pulls/1/update?style=merge", None),
        expected_handoff,
    ]


def test_watchdog_leaves_a_behind_pr_that_is_not_ready_as_it_is(tmp_path, monkeypatch):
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
                "mergeable": True,
                "head": {
                    "sha": sha,
                    "ref": "managed-12",
                    "repo": {"full_name": "owner/repo"},
                },
                "base": {"ref": "master", "sha": "c" * 40},
            }
        if "/compare/" in path:
            return forgejo_compare("master", sha, "behind")(path)
        return {}

    run.gh = gh
    run.add_labels = lambda number, names: calls.append(("LABEL", number, names))
    run.statuses = lambda _sha: {"software-factory/tests": "success"}
    run.ci_passed = lambda _sha: True

    assert run.merge(1, sha) is None
    assert not any(c[0] in ("POST", "LABEL") for c in calls)


def test_watchdog_hands_a_conflicting_pr_to_the_developer_once_without_updating(
    tmp_path, monkeypatch
):
    cls = worker("github-delivery-watchdog", tmp_path, monkeypatch).DeliveryWatchdog
    run = object.__new__(cls)
    run.config = {"conflict_recheck_seconds": 0}
    run.repository = "owner/repo"
    sha, base_sha = "a" * 40, "c" * 40
    calls, comments = [], []

    def gh(method, path, body=None):
        calls.append((method, path, body))
        if path == "":
            return {"default_branch": "main"}
        if path == "/branches/main":
            return {"commit": {"id": base_sha}}
        if path == "/pulls/1":
            return {
                "state": "open",
                "draft": False,
                "mergeable": False,
                "head": {
                    "sha": sha,
                    "ref": "openhands/issue-1",
                    "repo": {"full_name": "owner/repo"},
                },
                "base": {"ref": "main", "sha": base_sha},
            }
        if path.startswith("/compare/"):
            return forgejo_compare("main", sha, "diverged")(path)
        return {}

    run.gh = gh
    run.gh_pages = lambda path: comments
    run.comment = lambda number, body: comments.append({"body": body})
    run.statuses = lambda _sha: pytest.fail("a conflict is handed off before the gates")

    assert run.merge(1, sha)["blocked"] is True
    assert run.merge(1, sha) == {"blocked": True, "deduplicated": True}
    assert len(comments) == 1
    assert f"factory-branch-update-blocked:{sha}:{base_sha}:MergeConflict" in comments[0]["body"]
    assert not any(c[0] == "POST" for c in calls)


def test_watchdog_does_not_report_failure_after_head_moves(tmp_path, monkeypatch):
    cls = worker("github-delivery-watchdog", tmp_path, monkeypatch).DeliveryWatchdog
    run = object.__new__(cls)
    run.config = {}
    run.repository = "owner/repo"
    run.prerequisites = lambda number: []  # the pull request has no dependency
    run.watchdog_comments = lambda number: []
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
        if path == "/branches/main":
            return {"commit": {"id": base_sha}}
        if path == "/pulls/1":
            pull_reads += 1
            # merge and the update's own head check see the original head; the
            # failure report then finds the head moved.
            head = sha if pull_reads <= 2 else latest_sha
            return {
                "state": "open",
                "draft": False,
                "mergeable": True,
                "head": {
                    "sha": head,
                    "ref": "openhands/issue-1",
                    "repo": {"full_name": "owner/repo"},
                },
                "base": {"ref": "main", "sha": base_sha},
                "labels": [{"name": "openhands-review"}],
            }
        if path.startswith("/compare/"):
            return forgejo_compare("main", sha, "behind")(path)
        if path == "/pulls/1/update?style=merge":
            raise HTTPError("http://forgejo", 422, "Conflict", {}, None)
        raise AssertionError((method, path))

    run.gh = gh
    run.statuses = lambda _sha: {
        "software-factory/tests": "success",
        "software-factory/review": "success",
    }
    run.ci_passed = lambda _sha: True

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
    run.prerequisites = lambda number: []  # the pull request has no dependency
    run.watchdog_comments = lambda number: []
    sha = "a" * 40
    base_sha = "c" * 40
    calls = []
    existing_comments = []

    def gh(method, path, body=None):
        calls.append((method, path, body))
        if path == "":
            return {"default_branch": "main"}
        if path == "/branches/main":
            return {"commit": {"id": base_sha}}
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
                "base": {"ref": "main", "sha": base_sha},
                "labels": [{"name": "openhands-review"}],
            }
        if path.startswith("/compare/"):
            return forgejo_compare("main", sha, "behind")(path)
        if path == "/pulls/1/update?style=merge":
            raise HTTPError("http://forgejo", 422, "Conflict", {}, None)
        if path == "/issues/1/comments":
            if method == "GET":
                return existing_comments
            existing_comments.append({"body": body["body"]})
            return body
        raise AssertionError((method, path))

    run.gh = gh
    run.statuses = lambda _sha: {
        "software-factory/tests": "success",
        "software-factory/review": "success",
    }
    run.ci_passed = lambda _sha: True
    run.gh_pages = lambda path: gh("GET", path)
    run.comment = lambda number, body: gh(
        "POST", f"/issues/{number}/comments", {"body": body}
    )

    first = run.merge(1, sha)
    second = run.merge(1, sha)

    assert first["blocked"] is True
    assert second == {"blocked": True, "deduplicated": True}
    assert (
        sum(
            method == "POST" and path == "/issues/1/comments"
            for method, path, _ in calls
        )
        == 1
    )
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
        HTTPError("http://127.0.0.1:31877/api/v1", 409, "Conflict", {}, None),
        TimeoutError("Forgejo unavailable"),
        json.JSONDecodeError("Invalid response", "", 0),
        KeyError("head"),
    ],
)
def test_watchdog_continues_after_a_pr_api_failure(tmp_path, monkeypatch, error):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {}
    run.check_issues = lambda: None
    run.check_review_stalls = lambda: None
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
    run.repository = "owner/repo"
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
                "head": {
                    "sha": sha,
                    "ref": "openhands/issue-1",
                    "repo": {"full_name": "owner/repo"},
                },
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


def test_stall_report_is_deduplicated_by_episode_and_flags_stalled(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {}
    now = datetime.now(timezone.utc)
    issue = {"number": 7}
    labels = {"status/ready"}
    comments = []
    writes = []
    run.stall_report_comment = lambda number, episode: comments[0] if comments else None
    run.gh = lambda method, path, body=None: comments.append(body) or {"id": 70}
    run.add_labels = lambda number, names: writes.append((number, names))

    run.report_stall(issue, labels, now - timedelta(hours=6), None, now)
    run.report_stall(issue, labels, now - timedelta(hours=6), None, now)

    assert len(comments) == 1
    assert "6.0 hours" in comments[0]["body"]
    assert "branch does not exist" in comments[0]["body"]
    assert "added=" not in comments[0]["body"] and "event=" not in comments[0]["body"]
    assert writes == [(7, ["stalled"])]
    assert labels == {"status/ready", "stalled"}


def test_a_flagged_issue_gets_its_new_report_without_a_second_label_write(
    tmp_path, monkeypatch
):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {}
    now = datetime.now(timezone.utc)
    calls = []
    run.stall_report_comment = lambda number, episode: None
    run.gh = lambda *args: calls.append(args)
    run.add_labels = lambda number, names: calls.append(("ADD", number, names))

    run.report_stall(
        {"number": 8}, {"status/in-progress", "stalled"},
        now - timedelta(hours=6), now - timedelta(hours=5), now,
    )

    assert [call[0] for call in calls] == ["POST"]


def test_an_existing_report_for_the_episode_adds_nothing(tmp_path, monkeypatch):
    """A report already posted, in the new form or the old one with ownership
    fields, is not repeated and does not put back a flag someone removed."""
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {}
    run.watchdog_login = "watchdog"
    now = datetime.now(timezone.utc)
    label_time = now - timedelta(hours=6)
    episode = label_time.isoformat()
    calls = []
    run.gh = lambda *args: calls.append(args)
    run.add_labels = lambda number, names: calls.append(("ADD", number, names))
    for body in (
        f"Report\n<!-- delivery-watchdog-stall:{episode} -->",
        f"Report\n<!-- delivery-watchdog-stall:{episode};added=true;event=51 -->",
    ):
        run.issue_comments = lambda number, body=body: [
            {"user": {"login": "watchdog"}, "body": body}
        ]
        run.report_stall({"number": 8}, {"status/ready"}, label_time, None, now)
    assert calls == []


def scanning_watchdog(module, issue, pulls=()):
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {}
    run.repository = "owner/app"
    run.gh_pages = lambda endpoint: list(pulls)
    run.open_issues = lambda: [issue]
    run.prerequisites = lambda issue: []
    run.merged_delivery = lambda issue, branch, timeline: None
    removed = []
    run.remove_label = lambda number, name: removed.append((number, name))
    return run, removed


def test_open_pr_clears_stalled(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run, removed = scanning_watchdog(
        module,
        {"number": 9, "labels": [{"name": "stalled"}, {"name": "status/in-progress"}]},
        [{"head": {"ref": "openhands/issue-9", "repo": {"full_name": "owner/app"}}}],
    )

    run.check_issues()

    assert removed == [(9, "stalled")]


def test_fork_pull_request_on_the_branch_name_does_not_end_the_stall(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    issue = {
        "number": 9,
        "created_at": "2020-01-01T00:00:00Z",
        "labels": [{"name": "stalled"}, {"name": "status/ready"}],
    }
    run, removed = scanning_watchdog(
        module, issue,
        [{"head": {"ref": "openhands/issue-9", "repo": {"full_name": "fork/app"}}}],
    )
    run.latest_status_label_time = lambda number: None
    run.branch_commit_time = lambda branch: None
    run.developer_active = lambda pulls, now, threshold: False
    reports = []
    run.report_stall = lambda *args: reports.append(args)

    run.check_issues()

    assert removed == []
    assert len(reports) == 1


@pytest.mark.parametrize(
    "labels",
    [["status/triage"], ["status/needs-decision"], ["status/blocked"], []],
)
def test_stall_checks_only_ready_and_in_progress_issues(tmp_path, monkeypatch, labels):
    """Other statuses are never stalls; a flag left on one is cleared."""
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    issue = {
        "number": 4, "created_at": "2020-01-01T00:00:00Z", "body": "",
        "labels": [{"name": name} for name in labels + ["stalled"]],
    }
    run, removed = scanning_watchdog(module, issue)
    reports = []
    run.report_stall = lambda *args: reports.append(args)

    run.check_issues()

    assert reports == []
    assert removed == [(4, "stalled")]


def test_missing_status_label_event_falls_back_to_creation_time_and_says_so(
    tmp_path, monkeypatch
):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {}
    now = datetime.now(timezone.utc)
    comments = []
    run.stall_report_comment = lambda number, episode: None
    run.add_labels = lambda number, names: None
    run.gh = lambda method, path, body=None: comments.append(body) or {"id": 1}

    run.report_stall(
        {"number": 6}, {"status/ready"}, now - timedelta(hours=6), None, now,
        label_event_found=False,
    )

    assert "No status-label event was found" in comments[0]["body"]


def test_latest_status_label_time_reads_ready_and_in_progress(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {}

    def labeled(name, when):
        return {"event": "labeled", "label": {"name": name}, "created_at": when}

    run.issue_events = lambda number: [
        labeled("status/ready", "2026-12-01T00:00:00Z"),
        labeled("status/in-progress", "2026-12-02T00:00:00Z"),
        labeled("needs-operator", "2026-12-03T00:00:00Z"),
    ]
    assert run.latest_status_label_time(1) == datetime(2026, 12, 2, tzinfo=timezone.utc)


def test_scan_failures_fail_the_run_after_the_merge_pass(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    merged = []

    def boom():
        raise RuntimeError("read failed")

    run.check_issues = boom
    run.check_review_stalls = lambda: None
    run.gh_pages = lambda endpoint: [{"number": 1, "head": {"sha": "a"}}]
    run.merge = lambda number, sha: merged.append(number)
    run.update_operator_list = lambda: None

    with pytest.raises(RuntimeError, match="watchdog scan failed"):
        run.run()

    assert merged == [1]


def test_dependency_read_failure_posts_nothing_and_fails_after_the_merge_pass(
    tmp_path, monkeypatch
):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.repository = "owner/repo"
    run.config = {"dependency_wait_hours": 0}
    writes, merged = [], []

    def gh(method, path, body=None):
        if method != "GET":
            writes.append((method, path))
        if path.startswith("/issues/9/dependencies?"):
            return [{
                "number": 5, "state": "open", "title": "P", "html_url": "u",
                "repository": {"full_name": "owner/repo"},
            }]
        raise HTTPError("u", 500, "boom", {}, None)

    run.gh = gh
    run.add_labels = lambda number, names: writes.append(("ADD", number))
    run.open_issues = lambda: [
        {
            "number": 9, "body": "",
            "labels": [{"name": "status/blocked"}],
            "created_at": "2020-01-01T00:00:00Z",
        }
    ]

    def gh_pages(endpoint):
        if endpoint.startswith("/pulls"):
            return [{"number": 1, "head": {"sha": "a", "ref": "x", "repo": None}}]
        raise RuntimeError("timeline read failed")

    run.gh_pages = gh_pages
    run.check_review_stalls = lambda: None
    run.merge = lambda number, sha: merged.append(number)
    run.update_operator_list = lambda: None

    with pytest.raises(RuntimeError, match="watchdog scan failed"):
        run.run()

    assert merged == [1]
    assert writes == []


def test_dependency_owner_prefers_assignees_then_statuses(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {}
    owner = run.dependency_owner

    def labelled(*names):
        return {"labels": [{"name": name} for name in names]}

    assert owner({"assignees": [{"login": "ann"}], "labels": []}) == "@ann"
    assert owner(labelled("needs-operator")) == "the operator"
    assert owner(labelled("status/needs-decision")) == "the operator"
    assert owner(labelled("status/in-progress", "needs-operator")) == "the operator"
    assert owner(labelled("status/ready")) == "the developer station"
    assert owner(labelled("status/in-progress")) == "the developer station"
    assert owner(labelled("status/triage")) == "no owner is recorded"
    assert owner(labelled()) == "no owner is recorded"
    assert owner(None) == "no owner is recorded"


def test_remove_label_deletes_by_id_for_forgejo(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run._label_ids = {"repository": {"stalled": [12]}}
    calls = []
    run.gh = lambda method, path, body=None: calls.append((method, path))

    run.remove_label(4, "stalled")

    assert calls == [("DELETE", "/issues/4/labels/12")]


def test_foreign_comment_cannot_suppress_a_watchdog_report(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.watchdog_login = "watchdog"
    run.issue_comments = lambda number: [
        {
            "user": {"login": "issue-author"},
            "body": "<!-- delivery-watchdog-stall:episode -->",
        }
    ]

    assert run.watchdog_comments(3) == []
    assert run.stall_report_comment(3, "episode") is None


def operator_list_watchdog(module, repos, items, summary_labels=()):
    """A watchdog whose summary repository is ``owner/summary``; ``items`` maps
    a repository to its open issues, each with ``added`` (its flag's age)."""
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {"repos": repos, "summary_repository": "owner/summary"}
    writes, filters = [], []
    summary = {
        "number": 9, "title": "Waiting on the operator", "body": "old summary",
        "state": "open", "pull_request": None, "html_url": "https://forge/owner/summary/issues/9",
        "created_at": "2020-01-01T00:00:00Z",
        "labels": [{"name": name} for name in summary_labels],
    }

    def api_pages(path, params=None):
        if path == "/repos/owner/summary/labels":
            return [{"id": 77, "name": "status/needs-decision"}]
        if path == "/repos/owner/summary/issues" and params == {"state": "all"}:
            return [summary]
        repository = path.removeprefix("/repos/").removesuffix("/issues")
        if repository in items or repository == "owner/summary":
            filters.append(params["labels"])
            listed = list(items.get(repository, []))
            if repository == "owner/summary":
                listed.append(summary)
            return listed
        assert path.endswith("/timeline")
        number = int(path.split("/")[-2])
        item = next(i for rows in items.values() for i in rows if i["number"] == number)
        return [{"id": 1, "type": "label", "body": "1", "created_at": item["added"].isoformat(),
                 "label": {"name": label["name"]}} for label in item["labels"]]

    def api(method, path, params=None, body=None):
        writes.append((method, path, body))
        return {}

    run.api_pages = api_pages
    run.api = api
    return run, writes, filters


def test_operator_list_lists_every_flag_sorted_by_age(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    now = datetime.now(timezone.utc)

    def item(number, title, label, days):
        return {"number": number, "title": title, "html_url": f"https://forge/{number}",
                "labels": [{"name": label}] if label else [],
                "added": now - timedelta(days=days)}

    run, writes, filters = operator_list_watchdog(
        module, ["owner/one", "owner/two"],
        {
            "owner/one": [item(1, "Old", "needs-operator", 3)],
            "owner/two": [item(2, "Recent", "stalled", 1),
                          item(3, "Decide", "status/needs-decision", 0.5),
                          item(4, "Unlabelled", None, 9)],
        },
        summary_labels=("status/needs-decision",),
    )
    run.update_operator_list()

    assert set(filters) == {"needs-operator", "stalled", "status/needs-decision"}
    updated = next(write for write in writes if write[0] == "PATCH")[2]["body"]
    assert updated.index("Old") < updated.index("Recent") < updated.index("Decide")
    assert "**- [Old](https://forge/1) - needs-operator - 3.0 days**" in updated
    assert "- [Recent](https://forge/2) - stalled - " in updated
    assert "- [Decide](https://forge/3) - status/needs-decision - " in updated
    assert "Unlabelled" not in updated
    assert "<!-- delivery-watchdog-summary:" in updated
    assert [write[0] for write in writes] == ["PATCH"]


def test_operator_summary_gains_a_status_and_never_lists_itself(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run, writes, _ = operator_list_watchdog(module, ["owner/summary"], {})

    run.update_operator_list()

    assert writes[0] == (
        "POST", "/repos/owner/summary/issues/9/labels", {"labels": [77]}
    )
    updated = writes[1][2]["body"]
    assert writes[1][0] == "PATCH"
    assert updated.startswith("Nothing is waiting on the operator.")


def test_operator_summary_with_a_status_keeps_it(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run, writes, _ = operator_list_watchdog(
        module, ["owner/one"], {"owner/one": []}, summary_labels=("status/triage",)
    )

    run.update_operator_list()

    assert [write[0] for write in writes] == ["PATCH"]


def test_operator_list_ages_an_item_without_label_event_from_its_creation(
    tmp_path, monkeypatch
):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {"repos": ["owner/one"], "summary_repository": "owner/summary"}
    created = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    writes = []

    def api_pages(path, params=None):
        if path == "/repos/owner/one/issues":
            return [{"number": 1, "title": "Migrated", "html_url": "u", "created_at": created,
                     "labels": [{"name": "needs-operator"}]}]
        if path == "/repos/owner/summary/labels":
            return [{"id": 77, "name": "status/needs-decision"}]
        return []

    run.api_pages = api_pages
    run.api = lambda method, path, params=None, body=None: writes.append((method, path, body))

    run.update_operator_list()

    assert "**- [Migrated](u) - needs-operator - 3.0 days**" in writes[0][2]["body"]
    # A summary the watchdog creates carries status/needs-decision from the start.
    assert writes[0][0] == "POST" and writes[0][2]["labels"] == [77]


def test_branch_commit_time_reads_forgejos_branch_shape(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    # Forgejo's commit carries `timestamp`; its committer has no date.
    branch = {
        "commit": {
            "id": "a" * 40,
            "timestamp": "2026-12-24T11:00:00+01:00",
            "committer": {"name": "dev", "email": "d@example.com", "username": "dev"},
        }
    }
    paths = []
    run.gh = lambda method, path, body=None: paths.append(path) or branch

    assert run.branch_commit_time("openhands/issue-6") == datetime(
        2026, 12, 24, 10, 0, tzinfo=timezone.utc
    )
    assert paths == ["/branches/openhands/issue-6"]


def busy_watchdog(module, comments, pushed, failing=False):
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {"stall_hours": 4}
    run.repository = "owner/app"
    now = datetime.now(timezone.utc)
    run.gh_pages = lambda endpoint: [
        {
            "number": 50, "user": {"login": "dev"},
            "head": {"ref": "openhands/issue-50", "repo": {"full_name": "owner/app"}},
        }
    ]
    issue = {
        "number": 9, "created_at": "2020-01-01T00:00:00Z",
        "labels": [{"name": "status/ready"}, {"name": "stalled"}],
    }
    run.open_issues = lambda: [issue]
    run.prerequisites = lambda issue: []
    run.merged_delivery = lambda issue, branch, timeline: None
    run.latest_status_label_time = lambda number: now - timedelta(hours=9)
    run.branch_commit_time = lambda branch: pushed(now) if branch == "openhands/issue-50" else None
    run.issue_comments = lambda number: comments(now)
    reports = []
    run.report_stall = lambda *args: reports.append(args)
    # The issue already carries stalled: a busy developer neither reports nor clears it.
    run.remove_label = lambda number, name: reports.append(("removed", name))
    return run, reports


def test_a_recent_push_to_another_delivery_pr_means_the_developer_is_busy(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run, reports = busy_watchdog(module, lambda now: [], lambda now: now - timedelta(hours=1))
    run.check_issues()
    assert reports == []


def test_a_recent_author_comment_means_busy_but_a_foreign_one_does_not(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    old = lambda now: now - timedelta(hours=8)

    def comment(login):
        return lambda now: [{
            "user": {"login": login},
            "created_at": (now - timedelta(hours=1)).isoformat(),
        }]

    run, reports = busy_watchdog(module, comment("dev"), old)
    run.check_issues()
    assert reports == []
    run, reports = busy_watchdog(module, comment("someone-else"), old)
    run.check_issues()
    assert len(reports) == 1


def test_old_activity_still_reports_the_stall(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run, reports = busy_watchdog(module, lambda now: [], lambda now: now - timedelta(hours=8))
    run.check_issues()
    assert len(reports) == 1


def test_a_failed_activity_lookup_fails_the_scan_without_reporting(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run, reports = busy_watchdog(module, lambda now: [], lambda now: now - timedelta(hours=8))

    def boom(number):
        raise RuntimeError("read failed")

    run.issue_comments = boom
    with pytest.raises(RuntimeError, match="issue check failed"):
        run.check_issues()
    assert reports == []


def test_operator_summary_without_status_labels_is_created_unlabelled(
    tmp_path, monkeypatch, capsys
):
    """A summary repository without the issue statuses cannot be triaged into one."""
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {"repos": ["owner/one"], "summary_repository": "owner/summary"}
    writes = []

    def api_pages(path, params=None):
        if path == "/orgs/owner/labels":
            raise HTTPError(path, 404, "not an organisation", {}, None)
        return []

    run.api_pages = api_pages
    run.api = lambda method, path, params=None, body=None: writes.append((method, path, body))

    run.update_operator_list()

    assert [(w[0], w[1], w[2]["labels"]) for w in writes] == [
        ("POST", "/repos/owner/summary/issues", [])
    ]
    assert '"summary_status_label_missing": "status/needs-decision"' in capsys.readouterr().out


def _dependency_event(kind, ref, when, who="ann", event_id=1):
    repository, number = ref.split("#")
    return {
        "id": event_id, "event": kind, "created_at": when, "actor": {"login": who},
        "dependent_issue": {"number": int(number), "repository": {"full_name": repository}},
    }


def test_a_wait_is_dated_from_the_entry_naming_the_same_repository_and_number(
    tmp_path, monkeypatch
):
    """forgejo-dependencies design decision 6: a same-numbered issue in another
    repository does not date the wait."""
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {}
    events = [
        _dependency_event("add_dependency", "owner/app#5", "2026-12-01T00:00:00Z", "ann"),
        _dependency_event("add_dependency", "other/lib#5", "2026-12-20T00:00:00Z", "bob"),
        _dependency_event("add_dependency", "owner/app#5", "2026-12-10T00:00:00Z", "cat"),
    ]
    assert run.dependency_added(events, "owner/app#5") == (
        datetime(2026, 12, 10, tzinfo=timezone.utc), "cat"
    )
    assert run.dependency_added(events, "other/lib#5")[1] == "bob"
    assert run.dependency_added(events, "owner/app#6") is None


def test_hidden_prerequisites_are_the_net_named_ones_less_the_visible(tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    run = object.__new__(module.DeliveryWatchdog)
    run.config = {}
    when = "2026-12-01T00:00:00Z"
    events = [
        _dependency_event("add_dependency", "sec/vault#1", when),
        _dependency_event("add_dependency", "sec/vault#2", when),
        _dependency_event("add_dependency", "sec/vault#3", when),
        _dependency_event("remove_dependency", "sec/vault#3", when),
        _dependency_event("add_dependency", "owner/app#4", when),  # visible
        _dependency_event("add_dependency", "owner/app#9", when),  # one it blocks
    ]
    visible = [{"number": 4, "state": "open", "repository": {"full_name": "owner/app"}}]
    run.gh_pages = lambda path: (
        [{"number": 9, "repository": {"full_name": "owner/app"}}]
        if path == "/issues/3/blocks" else []
    )
    named = run.hidden_prerequisites({"number": 3}, visible + [{"number": 0}] * 2, events)
    assert named == ["sec/vault#1", "sec/vault#2"]
