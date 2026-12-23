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
        side_effect=[{"id": 55, "default_branch": "main"}, {"commit": {"id": "base"}}]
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
    assert (
        'GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader '
        'GIT_CONFIG_VALUE_0="Authorization: token $FACTORY_GITHUB_DEVELOPER_TOKEN" git '
        "clone http://127.0.0.1:9/owner/repo.git repo"
    ) in prompt
    assert "owner/repo.git ." not in prompt
    assert "FACTORY_GITHUB_DEVELOPER_TOKEN" in prompt
    assert "gh repo clone" not in prompt and "github.com" not in prompt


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
            {"commit": {"id": "base"}},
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


def _conflict_run(
    tmp_path, monkeypatch, mergeable, review="success", scans=1, title="Feature",
    kv=None, minutes_between=6,
):
    module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4", "labels": []}
    pr = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": "head"},
        "base": {"ref": "main"},
        "labels": [],
    }
    store = {} if kv is None else kv

    def kv_request(key, method, value=None):
        if store is False:
            raise RuntimeError("Automation KV is required")
        if method == "GET":
            return store.get(key)
        if method == "DELETE":
            store.pop(key, None)
            return {}
        store[key] = value
        return {"key": key}

    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(module.agent_conversation, "_kv_request", kv_request)
    monkeypatch.setattr(module.time, "time", lambda: clock["now"])
    run.open_issues = lambda: [issue]
    run.gh_pages = lambda path: [pr]
    run.statuses = lambda sha: {"software-factory/review": review}
    run.dispatcher.deliver = Mock(
        return_value={"disposition": "created", "conversation_id": "conversation"}
    )
    calls = []
    answers = mergeable if isinstance(mergeable, list) else [mergeable] * scans
    for answer in answers:
        run.gh = Mock(
            side_effect=[
                {"id": 55, "default_branch": "main"},
                {"commit": {"id": "0123456789abcdef"}},
                {**pr, "title": title, "mergeable": answer},
            ]
        )
        run.run()
        calls.append(run.dispatcher.deliver.call_count)
        clock["now"] += minutes_between * 60
    run.dispatcher.deliver.scan_counts = calls
    run.dispatcher.deliver.kv = store
    return run.dispatcher.deliver


def test_developer_resolves_a_conflicting_pr_even_when_review_passed(
    tmp_path, monkeypatch
):
    submit = _conflict_run(tmp_path, monkeypatch, mergeable=False, scans=2)

    # The first unmergeable answer may be Forgejo re-checking; the second, for
    # the same head and base and more than five minutes later, is the conflict.
    assert submit.scan_counts == [0, 1]
    assert submit.call_args.kwargs["subject"] == "55:issue:4"
    assert submit.call_args.kwargs["delivery"] == "4:head:conflict:0123456789ab"
    prompt = submit.call_args.kwargs["prompt"]
    assert "PR #8 conflicts with `main`" in prompt
    assert (
        'GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader '
        'GIT_CONFIG_VALUE_0="Authorization: token $FACTORY_GITHUB_DEVELOPER_TOKEN" git '
        "push --force-with-lease origin openhands/issue-4"
    ) in prompt
    assert "comment on the PR" in prompt


def test_developer_does_not_confirm_two_sightings_minutes_apart(tmp_path, monkeypatch):
    """A queued merge check can take minutes; two quick sightings are not enough."""
    submit = _conflict_run(
        tmp_path, monkeypatch, mergeable=False, scans=2, minutes_between=2
    )

    submit.assert_not_called()


def test_a_mergeable_answer_forgets_the_first_sighting(tmp_path, monkeypatch):
    submit = _conflict_run(
        tmp_path, monkeypatch, mergeable=[False, True, False], minutes_between=6
    )

    # The sighting before the mergeable answer no longer counts.
    submit.assert_not_called()
    assert len(submit.kv) == 1


def test_developer_waits_on_a_first_unmergeable_answer(tmp_path, monkeypatch):
    submit = _conflict_run(tmp_path, monkeypatch, mergeable=False)

    submit.assert_not_called()


def test_developer_never_calls_a_work_in_progress_pr_a_conflict(tmp_path, monkeypatch):
    submit = _conflict_run(
        tmp_path, monkeypatch, mergeable=False, scans=2, title="WIP: Feature"
    )

    submit.assert_not_called()


def test_developer_waits_when_the_conflict_cannot_be_confirmed(tmp_path, monkeypatch):
    submit = _conflict_run(tmp_path, monkeypatch, mergeable=False, scans=2, kv=False)

    submit.assert_not_called()


def test_developer_leaves_a_clean_passing_pr_alone(tmp_path, monkeypatch):
    submit = _conflict_run(tmp_path, monkeypatch, mergeable=True)

    submit.assert_not_called()


def test_developer_waits_while_forgejo_computes_mergeability(tmp_path, monkeypatch):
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
        side_effect=[{"id": 55, "default_branch": "main"}, {"commit": {"id": "base"}}]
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
            {"commit": {"id": "base"}},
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
