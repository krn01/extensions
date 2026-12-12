"""Contract tests for independent developer delivery."""

import urllib.error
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


def _http_error(code: int, body: bytes = b"{}") -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://api.github.com", code, "err", {}, None)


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
    assert "AgentConversationDispatcher(isolated_workspaces=True)" in source
    assert 'CHECKOUT_DIR = "repo"' in source


def _ready_run(tmp_path, monkeypatch, work_evidence):
    """A ready issue with a dispatcher stubbed to return a disposition.

    `work_evidence` selects what the branch/pull-request lookups return, so the
    work the developer conversation was asked for is present, absent, or
    unreadable."""
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4",
             "labels": [{"name": "ready-for-dev"}]}
    run.open_issues = lambda: [issue]
    run.gh_pages = lambda path: []
    run._prompt = lambda *a, **k: "work"
    run.comment = Mock()
    gh = Mock(
        side_effect=[
            {"id": 55, "default_branch": "main"},   # the repository
            {"object": {"sha": "base"}},            # the base ref
        ]
        + work_evidence
    )
    run.gh = gh
    run.dispatcher.deliver = Mock(
        return_value={"disposition": "created", "conversation_id": "conversation"}
    )
    run.run()
    return run, gh


def test_developer_names_work_presence_for_a_fresh_issue(tmp_path, monkeypatch):
    # A fruitless finish is only detectable if the station tells the dispatcher
    # whether the work the conversation was asked for exists.
    run, gh = _ready_run(
        tmp_path, monkeypatch, [[], {"name": "openhands/issue-4"}]
    )
    assert run.dispatcher.deliver.call_args.kwargs["work_present"] is True
    # The branch lookup is the evidence; a pull request of any state counts too.
    assert any("/branches/openhands/issue-4" in str(c) for c in gh.call_args_list)


def test_developer_reports_absent_work_when_no_branch_and_no_pr(tmp_path, monkeypatch):
    # No pull request from the branch and no branch: the work the conversation
    # was asked for is absent, so a finished conversation is a fruitless finish.
    run, _ = _ready_run(
        tmp_path,
        monkeypatch,
        [[], _http_error(404)],
    )
    assert run.dispatcher.deliver.call_args.kwargs["work_present"] is False


def test_developer_reports_present_work_when_a_pr_exists(tmp_path, monkeypatch):
    # A pull request from the branch, in any state, is the work.
    run, _ = _ready_run(
        tmp_path, monkeypatch, [[{"number": 8, "head": {"ref": "openhands/issue-4"}}]]
    )
    assert run.dispatcher.deliver.call_args.kwargs["work_present"] is True


def test_developer_treats_an_unreadable_work_lookup_as_no_evidence(tmp_path, monkeypatch):
    run, _ = _ready_run(
        tmp_path, monkeypatch, [RuntimeError("unavailable"), {"name": "branch"}]
    )
    # A hiccup is not absence: the dispatcher sees no evidence and does not
    # recreate a finished conversation on it.
    assert run.dispatcher.deliver.call_args.kwargs["work_present"] is None


def test_developer_spokes_a_give_up(tmp_path, monkeypatch):
    # A terminal disposition is not left silent: the issue is told why the
    # station gave up, and the trigger label is removed, so the issue is not
    # left looking in progress.
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4",
             "labels": [{"name": "ready-for-dev"}]}
    run.open_issues = lambda: [issue]
    run.gh_pages = lambda path: []
    run._prompt = lambda *a, **k: "work"
    run.comment = Mock()
    run.gh = Mock(
        side_effect=[
            {"id": 55, "default_branch": "main"},
            {"object": {"sha": "base"}},
            [],                    # no pull request from the branch
            _http_error(404),      # no branch
            {},                    # the label removed
        ]
    )
    run.dispatcher.deliver = Mock(
        return_value={
            "disposition": "give_up",
            "conversation_id": "conversation",
            "reason": "LLMBadRequestError: Failed to tokenize prompt",
        }
    )

    run.run()

    # The ending is named on the issue...
    assert run.comment.call_count == 1
    number, text = run.comment.call_args.args
    assert number == 4
    assert "LLMBadRequestError: Failed to tokenize prompt" in text
    # ...and the in-progress label is gone.
    delete_calls = [
        str(c.args[1]) for c in run.gh.call_args_list if c.args[0] == "DELETE"
    ]
    assert delete_calls == ["/issues/4/labels/ready-for-dev"]


def test_developer_give_up_still_removes_the_label_if_the_comment_fails(
    tmp_path, monkeypatch
):
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4",
             "labels": [{"name": "ready-for-dev"}]}
    run.open_issues = lambda: [issue]
    run.gh_pages = lambda path: []
    run._prompt = lambda *a, **k: "work"
    run.comment = Mock(side_effect=RuntimeError("unavailable"))
    run.gh = Mock(
        side_effect=[
            {"id": 55, "default_branch": "main"},
            {"object": {"sha": "base"}},
            [],
            _http_error(404),
            {},
        ]
    )
    run.dispatcher.deliver = Mock(
        return_value={
            "disposition": "give_up",
            "conversation_id": "conversation",
            "reason": "an unrecoverable conversation error",
        }
    )

    run.run()

    delete_calls = [
        str(c.args[1]) for c in run.gh.call_args_list if c.args[0] == "DELETE"
    ]
    assert delete_calls == ["/issues/4/labels/ready-for-dev"]
