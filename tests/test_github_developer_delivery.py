"""Contract tests for independent developer delivery."""

from pathlib import Path
from unittest.mock import Mock

from github_automation_helpers import worker

WORKER = (
    Path(__file__).parent.parent
    / "skills"
    / "github-issue-to-pr"
    / "scripts"
    / "worker.py"
)


def _developer(tmp_path, monkeypatch):
    module = worker("github-issue-to-pr", tmp_path, monkeypatch)
    run = object.__new__(module.IssueToPR)
    run.config = {
        "trigger_label": "ready-for-dev",
        "branch_prefix": "openhands/issue",
        "review_label": "openhands-review",
    }
    run.repository = "owner/repo"
    run.token_name = "FACTORY_GITHUB_DEVELOPER_TOKEN"
    run.dispatcher = Mock()
    run.dependencies_complete = lambda issue: True
    run.statuses = lambda sha: {}
    return module, run


def test_developer_fans_out_ready_issues_by_priority(tmp_path, monkeypatch):
    _module, run = _developer(tmp_path, monkeypatch)
    issues = [
        {
            "number": 2,
            "title": "Normal",
            "updated_at": "u2",
            "labels": [{"name": "ready-for-dev"}],
        },
        {
            "number": 1,
            "title": "High",
            "updated_at": "u1",
            "labels": [{"name": "ready-for-dev"}, {"name": "priority:high"}],
        },
    ]
    run.open_issues = lambda: issues
    run.gh_pages = lambda path: []
    run.gh = Mock(
        side_effect=[{"id": 55, "default_branch": "main"}, {"object": {"sha": "base"}}]
    )
    submit = Mock(
        side_effect=lambda **kwargs: {
            "disposition": "created",
            "conversation_id": kwargs["subject"],
        }
    )
    run.dispatcher.deliver = submit

    run.run()

    assert [call.kwargs["subject"] for call in submit.call_args_list] == [
        "55:issue:1",
        "55:issue:2",
    ]
    prompt = submit.call_args_list[0].kwargs["prompt"]
    assert "Do all Git work in a `repo/` subdirectory of your working" in prompt
    assert "never in the working directory itself" in prompt
    assert "gh repo clone owner/repo repo" in prompt
    assert "gh repo clone owner/repo ." not in prompt
    assert "FACTORY_GITHUB_DEVELOPER_TOKEN" in prompt


def test_developer_submits_failed_review_as_same_subject(tmp_path, monkeypatch):
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4", "labels": []}
    pr = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": "head"},
        "base": {"ref": "main"},
        "labels": [],
    }
    run.open_issues = lambda: [issue]
    run.gh_pages = lambda path: [pr]
    run.statuses = lambda sha: {"software-factory/review": "failure"}
    run.gh = Mock(
        side_effect=[
            {"id": 55, "default_branch": "main"},
            {"object": {"sha": "base"}},
            {"mergeable": True},
        ]
    )
    submit = Mock(
        return_value={"disposition": "created", "conversation_id": "conversation"}
    )
    run.dispatcher.deliver = submit

    run.run()

    assert submit.call_args.kwargs["subject"] == "55:issue:4"
    assert submit.call_args.kwargs["delivery"] == "4:head"
    prompt = submit.call_args.kwargs["prompt"]
    assert "Revise existing PR #8 at exact head `head`" in prompt
    assert "check out the existing remote branch `openhands/issue-4`" in prompt
    assert "do not open another pull request" in prompt


def _conflict_run(tmp_path, monkeypatch, mergeable, review="success"):
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4", "labels": []}
    pr = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": "head"},
        "base": {"ref": "main"},
        "labels": [],
    }
    run.open_issues = lambda: [issue]
    run.gh_pages = lambda path: [pr]
    run.statuses = lambda sha: {"software-factory/review": review}
    run.gh = Mock(
        side_effect=[
            {"id": 55, "default_branch": "main"},
            {"object": {"sha": "0123456789abcdef"}},
            {"mergeable": mergeable},
        ]
    )
    run.dispatcher.deliver = Mock(
        return_value={"disposition": "created", "conversation_id": "conversation"}
    )
    run.run()
    return run.dispatcher.deliver


def test_developer_resolves_a_conflicting_pr_even_when_review_passed(
    tmp_path, monkeypatch
):
    submit = _conflict_run(tmp_path, monkeypatch, mergeable=False)

    assert submit.call_args.kwargs["subject"] == "55:issue:4"
    assert submit.call_args.kwargs["delivery"] == "4:head:conflict:0123456789ab"
    prompt = submit.call_args.kwargs["prompt"]
    assert "PR #8 conflicts with `main`" in prompt
    assert "git push --force-with-lease origin openhands/issue-4" in prompt
    assert "comment on the PR" in prompt


def test_developer_leaves_a_clean_passing_pr_alone(tmp_path, monkeypatch):
    submit = _conflict_run(tmp_path, monkeypatch, mergeable=True)

    submit.assert_not_called()


def test_developer_waits_while_github_computes_mergeability(tmp_path, monkeypatch):
    submit = _conflict_run(tmp_path, monkeypatch, mergeable=None)

    submit.assert_not_called()


def test_developer_keeps_the_head_delivery_when_only_the_review_failed(
    tmp_path, monkeypatch
):
    submit = _conflict_run(tmp_path, monkeypatch, mergeable=True, review="failure")

    assert submit.call_args.kwargs["delivery"] == "4:head"
    assert "conflicts with" not in submit.call_args.kwargs["prompt"]


def test_developer_continues_after_one_submission_fails(tmp_path, monkeypatch):
    _module, run = _developer(tmp_path, monkeypatch)
    issues = [
        {
            "number": 1,
            "title": "First",
            "updated_at": "u1",
            "labels": [{"name": "ready-for-dev"}],
        },
        {
            "number": 2,
            "title": "Second",
            "updated_at": "u2",
            "labels": [{"name": "ready-for-dev"}],
        },
    ]
    run.open_issues = lambda: issues
    run.gh_pages = lambda path: []
    run.gh = Mock(
        side_effect=[{"id": 55, "default_branch": "main"}, {"object": {"sha": "base"}}]
    )
    submit = Mock(
        side_effect=[
            RuntimeError("unavailable"),
            {"disposition": "created", "conversation_id": "second"},
        ]
    )
    run.dispatcher.deliver = submit

    run.run()

    assert [call.kwargs["subject"] for call in submit.call_args_list] == [
        "55:issue:1",
        "55:issue:2",
    ]


def test_developer_skips_open_pr_awaiting_review(tmp_path, monkeypatch):
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "labels": [{"name": "ready-for-dev"}]}
    pr = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": "head"},
        "labels": [{"name": "openhands-review"}],
    }
    run.open_issues = lambda: [issue]
    run.gh_pages = lambda path: [pr]
    run.gh = Mock(
        side_effect=[
            {"id": 55, "default_branch": "main"},
            {"object": {"sha": "base"}},
            {"mergeable": True},
        ]
    )
    submit = Mock()
    run.dispatcher.deliver = submit

    run.run()

    submit.assert_not_called()


def test_developer_entrypoint_isolates_conversation_workspaces():
    # Three simultaneous issue conversations must not share the run's workspace
    # root: each gets a working directory of its own, and its checkout goes
    # into a subdirectory of it, so one issue's files can never occupy another
    # issue's working directory.
    source = WORKER.read_text()
    assert "AgentConversationDispatcher(\n        isolated_workspaces=True, budget_watch=True\n    )" in source
    assert 'CHECKOUT_DIR = "repo"' in source


def _tests_run(tmp_path, monkeypatch, statuses, reviews=(), name="run"):
    (tmp_path / name).mkdir()
    _module, run = _developer(tmp_path / name, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4", "labels": []}
    pr = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": "head"},
        "base": {"ref": "main"},
        "labels": [],
    }
    run.open_issues = lambda: [issue]
    run.statuses = lambda sha: statuses

    def pages(path):
        if path.endswith("/statuses"):
            return [
                {
                    "context": "software-factory/tests",
                    "state": statuses.get("software-factory/tests"),
                    "description": "repo-tests=fail(rc=1)",
                    "target_url": "https://example.test/run/1",
                }
            ]
        if path.endswith("/reviews"):
            return list(reviews)
        return [pr]

    run.gh_pages = pages
    run.gh = Mock(
        side_effect=[
            {"id": 55, "default_branch": "main"},
            {"object": {"sha": "base"}},
            {"mergeable": True},
        ]
    )
    submit = Mock(
        return_value={"disposition": "created", "conversation_id": "conversation"}
    )
    run.dispatcher.deliver = submit
    run.run()
    return submit


def test_developer_wakes_once_per_head_on_a_test_failure(tmp_path, monkeypatch):
    submit = _tests_run(
        tmp_path, monkeypatch, {"software-factory/tests": "failure"}
    )

    assert submit.call_count == 1
    assert submit.call_args.kwargs["delivery"] == "4:head:tests"
    prompt = submit.call_args.kwargs["prompt"]
    assert "software-factory/tests" in prompt
    assert "repo-tests=fail(rc=1)" in prompt
    assert "https://example.test/run/1" in prompt


def test_developer_ignores_tests_that_errored_or_are_pending(tmp_path, monkeypatch):
    for state in ("error", "pending", "success"):
        submit = _tests_run(
            tmp_path, monkeypatch, {"software-factory/tests": state}, name=state
        )
        assert submit.call_count == 0


def test_a_review_and_test_failure_on_one_head_is_one_delivery(
    tmp_path, monkeypatch
):
    statuses = {
        "software-factory/tests": "failure",
        "software-factory/review": "failure",
    }
    submit = _tests_run(tmp_path, monkeypatch, statuses)
    assert submit.call_count == 1
    assert submit.call_args.kwargs["delivery"] == "4:head:tests"

    reviews = [{"id": 9, "commit_id": "head", "state": "CHANGES_REQUESTED"}]
    submit = _tests_run(tmp_path, monkeypatch, statuses, reviews, name="cr")
    assert submit.call_args.kwargs["delivery"] == "4:head:cr:9:tests"
