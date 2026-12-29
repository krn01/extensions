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
        "trigger_label": "status/ready",
        "branch_prefix": "openhands/issue",
        "review_label": "openhands-review",
    }
    # The repository's label ids, as `label_id` reads them.
    run._label_ids = {"repository": {
        "status/ready": [12],
        "needs-operator": [13],
        "status/in-progress": [14],
        "status/needs-decision": [15],
    }}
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
            "labels": [{"name": "status/ready"}],
        },
        {
            "number": 1,
            "title": "High",
            "updated_at": "u1",
            "labels": [{"name": "status/ready"}, {"name": "priority:high"}],
        },
    ]
    run.open_issues = lambda: issues
    run.gh_pages = lambda path: []
    run.gh = Mock(
        side_effect=[
            {"id": 55, "default_branch": "main"},
            {"commit": {"id": "base"}},
            _http_error(404),      # no branch for issue 1
            {},                    # issue 1 moves to status/in-progress
            _http_error(404),      # no branch for issue 2
            {},                    # issue 2 moves to status/in-progress
        ]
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
    # Each issue moves to `status/in-progress` (id 14) after its conversation
    # starts, one label per call.
    assert [c.args for c in run.gh.call_args_list if c.args[0] == "POST"] == [
        ("POST", "/issues/1/labels", {"labels": [14]}),
        ("POST", "/issues/2/labels", {"labels": [14]}),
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
    # The station's prompt tells an asking developer to leave the status alone.
    assert "Leave the issue's status label alone." in prompt
    assert "ready-for-dev" not in prompt


def test_developer_submits_failed_review_as_same_subject(tmp_path, monkeypatch):
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4",
             "labels": [{"name": "status/in-progress"}]}
    pr = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": "head"},
        "base": {"ref": "main"},
        "labels": [],
    }
    run.open_issues = lambda: [issue]
    run.gh_pages = lambda path: [pr] if path.startswith("/pulls?") else []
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
    # A revision round carries the same testing rules, and a requested real
    # run is answered by doing it, never by "no code change" alone.
    assert _module.workflow.TESTING_RULES in prompt
    assert "A finding that asks for a real run" in prompt
    assert "commit the test or script" in prompt
    assert 'never answer with just "no code change"' in prompt
    assert "verify the PR still targets this exact branch and head" in prompt
    assert callable(submit.call_args.kwargs["checkout_guard"])
    assert callable(submit.call_args.kwargs["checkout_blocker"])
    assert "<!-- openhands-staging-evidence:v1:<head sha>:<purpose> -->" in prompt


def test_developer_recovery_guard_rejects_a_moved_pr_head(tmp_path, monkeypatch):
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4"}
    revision = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": "expected"},
        "base": {"ref": "main"},
    }
    run.gh_pages = lambda _path: []
    run.gh = Mock(
        return_value={
            "head": {
                "ref": "openhands/issue-4",
                "sha": "newer",
                "repo": {"full_name": "owner/repo"},
            }
        }
    )
    run.dispatcher.deliver = Mock(
        return_value={"disposition": "blocked", "conversation_id": "old"}
    )

    run._submit(
        55,
        issue,
        "openhands/issue-4",
        "main",
        "base",
        revision=revision,
    )
    guard = run.dispatcher.deliver.call_args.kwargs["checkout_guard"]

    reason = guard()

    assert "moved from expected head expected to newer" in reason
    run.gh.assert_called_once_with("GET", "/pulls/8")


def test_developer_recovery_guard_accepts_a_forgejo_branch_tip(tmp_path, monkeypatch):
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4"}
    revision = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": "abc"},
        "base": {"ref": "main"},
    }
    run.gh_pages = lambda _path: []
    run.repository = "owner/repo"
    pull = {
        "head": {
            "ref": "openhands/issue-4",
            "sha": "abc",
            "repo": {"full_name": "owner/repo"},
        }
    }
    # Forgejo's branch API reports the tip as commit.id; there is no commit.sha.
    run.gh = Mock(side_effect=[pull, {"commit": {"id": "abc"}}])
    run.dispatcher.deliver = Mock(
        return_value={"disposition": "blocked", "conversation_id": "old"}
    )

    run._submit(55, issue, "openhands/issue-4", "main", "base", revision=revision)
    guard = run.dispatcher.deliver.call_args.kwargs["checkout_guard"]

    assert guard() is None


def _conflict_run(
    tmp_path, monkeypatch, mergeable, review="success", scans=1, title="Feature", draft=False,
    kv=None, minutes_between=6, ci_statuses=None, required=None,
):
    module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4",
             "labels": [{"name": "status/in-progress"}]}
    pr = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": "head"},
        "base": {"ref": "main"},
        "labels": [],
        "title": title,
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
    run.gh_pages = lambda path: [pr] if path.startswith("/pulls?") else []
    run.statuses = lambda sha: {"software-factory/review": review, **(ci_statuses or {})}
    run.required_check_contexts = lambda number, pr: [{"name": name} for name in (required or ())]
    run.status_details = lambda sha, context: {}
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
                {**pr, "title": title, "draft": draft, "mergeable": answer},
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
    # Forgejo reports a "WIP:" title as `draft` (plan 276 step 6.2: the station
    # reads that field, no title pattern of its own).
    submit = _conflict_run(
        tmp_path, monkeypatch, mergeable=False, scans=2, title="WIP: Feature", draft=True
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


def test_developer_responds_to_required_ci_failure(tmp_path, monkeypatch):
    context = "tests / run-tests (push)"
    submit = _conflict_run(
        tmp_path, monkeypatch, mergeable=True,
        ci_statuses={context: "failure"}, required=[context],
    )
    assert submit.call_args.kwargs["delivery"] == "4:head:tests"
    prompt = submit.call_args.kwargs["prompt"]
    assert context in prompt
    assert "/actions/jobs/{job_id}/logs" in prompt
    assert "A single-push fix leaves the title alone" in prompt


def test_developer_ignores_an_optional_ci_failure(tmp_path, monkeypatch):
    submit = _conflict_run(
        tmp_path, monkeypatch, mergeable=True,
        ci_statuses={"optional-lint": "failure"}, required=["tests"],
    )
    submit.assert_not_called()


def test_developer_returns_to_a_wip_pr_after_required_ci_passes(tmp_path, monkeypatch):
    submit = _conflict_run(
        tmp_path, monkeypatch, mergeable=False, title="WIP: Feature", draft=True,
        ci_statuses={"tests": "success"}, required=["tests"],
    )
    assert submit.call_args.kwargs["delivery"] == "4:head:wip-ready"
    assert "every actionable review comment has an author reply" in submit.call_args.kwargs["prompt"]


def test_developer_leaves_wip_while_required_ci_is_pending(tmp_path, monkeypatch):
    submit = _conflict_run(
        tmp_path, monkeypatch, mergeable=False, title="WIP: Feature", draft=True,
        ci_statuses={"tests": "pending"}, required=["tests"],
    )
    submit.assert_not_called()


def test_developer_keeps_the_head_delivery_when_only_the_review_failed(
    tmp_path, monkeypatch
):
    submit = _conflict_run(tmp_path, monkeypatch, mergeable=True, review="failure")

    assert submit.call_args.kwargs["delivery"] == "4:head"
    assert "conflicts with" not in submit.call_args.kwargs["prompt"]


def test_developer_consumes_current_watchdog_refresh_blocker(tmp_path, monkeypatch):
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4",
             "labels": [{"name": "status/in-progress"}]}
    head = "a" * 40
    base = "c" * 40
    pr = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": head},
        "base": {"ref": "main"},
    }
    marker = (
        "<!-- factory-branch-update-blocked:"
        f"{head}:{base}:http-403 -->"
    )
    run.open_issues = lambda: [issue]
    run.gh_pages = lambda path: (
        [pr]
        if path == "/pulls?state=open"
        else [{"body": f"watchdog handoff {marker}", "user": {"login": "trusted-bot"}}]
        if path == "/issues/8/comments"
        else []
    )
    run.api = lambda method, path: {"login": "trusted-bot"}
    run.statuses = lambda _sha: {}
    run.gh = Mock(
        side_effect=[
            {"id": 55, "default_branch": "main"},
            {"commit": {"id": base}},
            {"mergeable": True},
        ]
    )
    submit = Mock(
        return_value={"disposition": "created", "conversation_id": "conversation"}
    )
    run.dispatcher.deliver = submit

    run.run()

    assert submit.call_args.kwargs["delivery"] == f"4:{head}:refresh:{base}:http-403"
    prompt = submit.call_args.kwargs["prompt"]
    assert "delivery watchdog routed a failed managed-branch refresh" in prompt
    assert "do not claim freshness or bypass gates" in prompt


def test_developer_keeps_both_tests_failed_and_refresh_blocked_handoffs(
    tmp_path, monkeypatch
):
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4",
             "labels": [{"name": "status/in-progress"}]}
    head = "a" * 40
    base = "c" * 40
    pr = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": head},
        "base": {"ref": "main"},
    }
    marker = f"<!-- factory-branch-update-blocked:{head}:{base}:http-403 -->"
    run.open_issues = lambda: [issue]
    run.gh_pages = lambda path: (
        [pr]
        if path == "/pulls?state=open"
        else [{"body": marker, "user": {"login": "trusted-bot"}}]
        if path == "/issues/8/comments"
        else []
    )
    run.api = lambda method, path: {"login": "trusted-bot"}
    run.statuses = lambda _sha: {"software-factory/tests": "failure"}
    run.status_details = lambda sha, context: {"description": "repo-tests=fail"}
    run.gh = Mock(
        side_effect=[
            {"id": 55, "default_branch": "main"},
            {"commit": {"id": base}},
            {"mergeable": True},
        ]
    )
    submit = Mock(
        return_value={"disposition": "created", "conversation_id": "conversation"}
    )
    run.dispatcher.deliver = submit

    run.run()

    assert submit.call_args.kwargs["delivery"] == (
        f"4:{head}:tests:refresh:{base}:http-403"
    )
    prompt = submit.call_args.kwargs["prompt"]
    assert "The factory's tests failed on PR #8" in prompt
    assert "delivery watchdog routed a failed managed-branch refresh" in prompt


def test_developer_ignores_forged_watchdog_refresh_comment(tmp_path, monkeypatch):
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4",
             "labels": [{"name": "status/in-progress"}]}
    head = "a" * 40
    base = "c" * 40
    pr = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": head},
        "base": {"ref": "main"},
    }
    marker = (
        "<!-- factory-branch-update-blocked:"
        f"{head}:{base}:http-403 -->"
    )
    run.open_issues = lambda: [issue]
    run.gh_pages = lambda path: (
        [pr]
        if path == "/pulls?state=open"
        else [{"body": marker, "user": {"login": "untrusted-contributor"}}]
        if path == "/issues/8/comments"
        else []
    )
    run.api = lambda method, path: {"login": "trusted-bot"}
    run.statuses = lambda _sha: {}
    run.gh = Mock(
        side_effect=[
            {"id": 55, "default_branch": "main"},
            {"commit": {"id": base}},
            {"mergeable": True},
        ]
    )
    run.dispatcher.deliver = Mock()

    run.run()

    run.dispatcher.deliver.assert_not_called()


def test_developer_continues_after_one_submission_fails(tmp_path, monkeypatch):
    _module, run = _developer(tmp_path, monkeypatch)
    issues = [
        {
            "number": 1,
            "title": "First",
            "updated_at": "u1",
            "labels": [{"name": "status/ready"}],
        },
        {
            "number": 2,
            "title": "Second",
            "updated_at": "u2",
            "labels": [{"name": "status/ready"}],
        },
    ]
    run.open_issues = lambda: issues
    run.gh_pages = lambda path: []
    run.gh = Mock(
        side_effect=[
            {"id": 55, "default_branch": "main"},
            {"commit": {"id": "base"}},
            _http_error(404),      # no branch for issue 1
            _http_error(404),      # no branch for issue 2
            {},                    # issue 2 moves to status/in-progress
        ]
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
    # The failed delivery leaves issue 1 `status/ready`; only issue 2 moves.
    assert [c.args for c in run.gh.call_args_list if c.args[0] == "POST"] == [
        ("POST", "/issues/2/labels", {"labels": [14]}),
    ]


def test_developer_skips_open_pr_awaiting_review(tmp_path, monkeypatch):
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "labels": [{"name": "status/in-progress"}]}
    pr = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": "head"},
        "labels": [{"name": "openhands-review"}],
    }
    run.open_issues = lambda: [issue]
    run.gh_pages = lambda path: [pr] if path.startswith("/pulls?") else []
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
    assert "AgentConversationDispatcher(\n        isolated_workspaces=True, budget_watch=True, usage_limit_hold=True\n    )" in source
    assert 'CHECKOUT_DIR = "repo"' in source


def _ready_run(tmp_path, monkeypatch, work_evidence):
    """A ready issue with a dispatcher stubbed to return a disposition.

    `work_evidence` selects what the pull-request lookup (its first item: the
    pull requests Forgejo lists, or an exception it raises) and the branch
    lookup (the rest, read first) return, so the work the developer
    conversation was asked for is present, absent, or unreadable."""
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4",
             "labels": [{"name": "status/ready"}]}
    run.open_issues = lambda: [issue]
    pulls, branch = work_evidence[0], work_evidence[1:]
    listed = []

    def gh_pages(path):
        if path == "/pulls?state=all":
            listed.append(path)
            if isinstance(pulls, Exception):
                raise pulls
            return pulls
        return []

    run.gh_pages = gh_pages
    run._prompt = lambda *a, **k: "work"
    run.comment = Mock()
    gh = Mock(
        side_effect=[
            {"id": 55, "default_branch": "main"},   # the repository
            {"commit": {"id": "base"}},            # the base ref
        ]
        + branch
        + [{}]                                     # status/in-progress added
    )
    run.gh = gh
    run.dispatcher.deliver = Mock(
        return_value={"disposition": "created", "conversation_id": "conversation"}
    )
    run.run()
    run.listed = listed
    return run, gh


def test_developer_names_work_presence_for_a_fresh_issue(tmp_path, monkeypatch):
    # A fruitless finish is only detectable if the station tells the dispatcher
    # whether the work the conversation was asked for exists.
    run, gh = _ready_run(
        tmp_path, monkeypatch, [[], {"name": "openhands/issue-4"}]
    )
    assert run.dispatcher.deliver.call_args.kwargs["work_present"] is True
    # The branch is the evidence, read first; the pull requests (which Forgejo
    # cannot filter by head) are listed only when the branch is gone.
    assert gh.call_args_list[2].args == ("GET", "/branches/openhands/issue-4")
    assert run.listed == []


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
    # A pull request from the branch, in any state, is the work, though the
    # branch was deleted.
    pull = {"number": 8, "head": {
        "ref": "refs/pull/8/head", "label": "openhands/issue-4",
        "repo": {"full_name": "Owner/Repo"},
    }}
    run, _ = _ready_run(tmp_path, monkeypatch, [[pull], _http_error(404)])
    assert run.dispatcher.deliver.call_args.kwargs["work_present"] is True


def test_developer_does_not_count_a_fork_pr_on_the_same_branch_name(tmp_path, monkeypatch):
    # Forgejo's head.label is the bare branch name for a fork's pull request.
    fork = {"number": 9, "head": {
        "ref": "openhands/issue-4", "label": "openhands/issue-4",
        "repo": {"full_name": "someone/repo"},
    }}
    run, _ = _ready_run(tmp_path, monkeypatch, [[fork], _http_error(404)])
    assert run.dispatcher.deliver.call_args.kwargs["work_present"] is False


def test_developer_treats_an_unreadable_work_lookup_as_no_evidence(tmp_path, monkeypatch):
    run, _ = _ready_run(
        tmp_path, monkeypatch, [RuntimeError("unavailable"), _http_error(404)]
    )
    # A hiccup is not absence: the dispatcher sees no evidence and does not
    # recreate a finished conversation on it.
    assert run.dispatcher.deliver.call_args.kwargs["work_present"] is None


def _give_up_delivery(reason="LLMBadRequestError: Failed to tokenize prompt"):
    """A `deliver()` stub that gives up on the delivery, driving the real
    confirmation contract: the worker's `confirm_give_up` callback speaks the
    notice inside `deliver()`, before the terminal disposition is returned."""

    def deliver(**kwargs):
        confirm = kwargs.get("confirm_give_up")
        if confirm is not None:
            confirm(reason)
        return {
            "disposition": "give_up",
            "conversation_id": "conversation",
            "reason": reason,
        }

    return Mock(side_effect=deliver)


def _give_up_run(tmp_path, monkeypatch, comment, labels=("status/in-progress",)):
    """An in-progress issue whose delivery gives up, with `comment` as the
    notice writer and the real confirmation contract wired into `deliver()`.
    No pull request comes from the branch; the status is written by id
    (`status/needs-decision` is 15)."""
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4",
             "labels": [{"name": name} for name in labels]}
    run.open_issues = lambda: [issue]
    run.gh_pages = lambda path: []
    run._prompt = lambda *a, **k: "work"
    run.comment = comment
    run.gh = Mock(
        side_effect=[
            {"id": 55, "default_branch": "main"},
            {"commit": {"id": "base"}},
            _http_error(404),      # no branch
            {},                    # status/needs-decision added
        ]
    )
    run.dispatcher.deliver = _give_up_delivery()
    return run


def _label_writes(run):
    return [c.args for c in run.gh.call_args_list if c.args[0] in ("POST", "DELETE")]


def test_developer_spokes_a_give_up(tmp_path, monkeypatch):
    # A terminal disposition is not left silent: the issue is told why the
    # station gave up, and it moves to `status/needs-decision`, so it is
    # handed back rather than left looking in progress.
    run = _give_up_run(tmp_path, monkeypatch, Mock())

    run.run()

    # The ending is named on the issue, with how to restart it...
    assert run.comment.call_count == 1
    number, text = run.comment.call_args.args
    assert number == 4
    assert "LLMBadRequestError: Failed to tokenize prompt" in text
    assert "Set `status/ready` to try again." in text
    # ...and the issue moves to `status/needs-decision`, one label in one call.
    # No label is removed (Forgejo drops the old status) and no
    # `needs-operator` is added: the status itself is the hand-back.
    assert _label_writes(run) == [("POST", "/issues/4/labels", {"labels": [15]})]


def test_developer_give_up_keeps_the_delivery_selectable_when_the_notice_fails(
    tmp_path, monkeypatch
):
    # A permanent failure must speak: when the give-up notice could not be
    # posted, the status must NOT change. The delivery stays reselectable, so
    # a later scan retries the notice instead of the failure going
    # permanently silent - the silent abandonment this station fixes.
    run = _give_up_run(tmp_path, monkeypatch, Mock(side_effect=RuntimeError("unavailable")))

    run.run()

    # The failed post is reported, not swallowed into a silent give-up...
    assert run.comment.call_count == 1
    # ...and the issue keeps its status: no label was written.
    assert _label_writes(run) == []


def _given_up(run, gh):
    """The next scan of a delivery whose record is terminal (`given_up`)."""
    run.dispatcher.deliver = Mock(
        return_value={
            "disposition": "deduplicated",
            "conversation_id": "conversation",
            "given_up": True,
        }
    )
    run.gh = Mock(side_effect=gh)


def test_developer_retries_the_status_write_on_a_later_scan(tmp_path, monkeypatch):
    # The delivery record is terminal once the notice is spoken, so a later
    # scan of the same delivery stays silent. If the status could not be
    # written on the scan that gave up, nothing else would ever retry it and
    # the issue would stay looking in progress. The dispatcher reports the
    # terminal dedup as `given_up`; the worker retries the write then -
    # without a second notice and without restarting work.
    run = _give_up_run(tmp_path, monkeypatch, Mock())
    # First scan: the notice posts, the status write fails.
    run.gh = Mock(
        side_effect=[
            {"id": 55, "default_branch": "main"},
            {"commit": {"id": "base"}},
            _http_error(404),      # no branch
            _http_error(500),      # status/needs-decision add fails
        ]
    )
    run.run()
    assert run.comment.call_count == 1

    _given_up(run, [
        {"id": 55, "default_branch": "main"},
        {"commit": {"id": "base"}},
        _http_error(404),      # no branch
        {},                    # the retried status write succeeds
    ])
    run.run()

    # The notice is not posted again: the failure was already spoken once.
    assert run.comment.call_count == 1
    # The status write is retried exactly once, and nothing is marked in
    # progress for a given-up delivery.
    assert _label_writes(run) == [("POST", "/issues/4/labels", {"labels": [15]})]


def test_developer_keeps_retrying_when_the_later_status_write_fails(
    tmp_path, monkeypatch, capsys
):
    # A retry that fails too is reported, not swallowed into silence: the
    # next scan sees the same terminal `given_up` delivery and tries again.
    run = _give_up_run(tmp_path, monkeypatch, Mock())
    _given_up(run, [
        {"id": 55, "default_branch": "main"},
        {"commit": {"id": "base"}},
        _http_error(404),      # no branch
        _http_error(500),      # the retried write fails again
    ])

    run.run()

    # The failure is reported and the scan does not crash on it.
    assert run.comment.call_count == 0
    assert "Could not finish the give-up" in capsys.readouterr().out
    assert _label_writes(run) == [("POST", "/issues/4/labels", {"labels": [15]})]


def test_developer_gives_up_only_after_the_notice_is_confirmed(tmp_path, monkeypatch):
    # The notice is posted before the terminal disposition is accepted, so
    # the delivery cannot be made permanently silent while the notice is
    # still unposted.
    order = []
    run = _give_up_run(tmp_path, monkeypatch, Mock())
    run.comment = lambda number, text: order.append("notice")

    def deliver_then_confirm(**kwargs):
        confirm = kwargs.get("confirm_give_up")
        if confirm is not None:
            confirm("an unrecoverable conversation error")
        order.append("deliver-returned")
        return {
            "disposition": "give_up",
            "conversation_id": "conversation",
            "reason": "an unrecoverable conversation error",
        }

    run.dispatcher.deliver = Mock(side_effect=deliver_then_confirm)
    run.run()

    assert order == ["notice", "deliver-returned"]


def test_developer_give_up_leaves_the_flags_alone(tmp_path, monkeypatch):
    # A developer that asked a person (`needs-operator`) and is then given up
    # on keeps the flag: only the status changes.
    run = _give_up_run(
        tmp_path, monkeypatch, Mock(), labels=("status/in-progress", "needs-operator")
    )

    run.run()

    assert _label_writes(run) == [("POST", "/issues/4/labels", {"labels": [15]})]


def test_developer_starts_nothing_for_other_statuses(tmp_path, monkeypatch):
    # Triage's statuses, the operator's, a blocked issue and an issue with no
    # status yet start no conversation, fresh or revision, and get no label.
    _module, run = _developer(tmp_path, monkeypatch)
    issues = [
        {"number": n, "title": "Other", "updated_at": f"u{n}",
         "labels": [{"name": name}] if name else []}
        for n, name in (
            (1, "status/triage"), (2, "status/needs-decision"),
            (3, "status/blocked"), (4, None),
            (5, "status/needs-decision"),
        )
    ]
    pr = {
        "number": 8,
        "head": {"ref": "openhands/issue-5", "sha": "head"},
        "base": {"ref": "main"},
        "labels": [],
    }
    run.open_issues = lambda: issues
    run.gh_pages = lambda path: [pr] if path.startswith("/pulls?") else []
    run.statuses = lambda sha: {"software-factory/review": "failure"}
    run.gh = Mock(
        side_effect=[{"id": 55, "default_branch": "main"}, {"commit": {"id": "base"}}]
    )
    run.dispatcher.deliver = Mock()

    run.run()

    run.dispatcher.deliver.assert_not_called()
    assert _label_writes(run) == []


def _disposition_run(tmp_path, monkeypatch, disposition, labels=("status/ready",)):
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4",
             "labels": [{"name": name} for name in labels]}
    run.open_issues = lambda: [issue]
    run.gh_pages = lambda path: []
    run._prompt = lambda *a, **k: "work"
    run.gh = Mock(
        side_effect=lambda method, path, body=None: (
            {"id": 55, "default_branch": "main"} if path == ""
            else {"commit": {"id": "base"}} if path.startswith("/branches/main")
            else {}
        )
    )
    run.dispatcher.deliver = Mock(
        return_value={"disposition": disposition, "conversation_id": "c"}
    )
    run.run()
    return run


def test_developer_marks_in_progress_only_once_a_conversation_exists(
    tmp_path, monkeypatch
):
    for disposition in (
        "created", "recreated", "resumed", "retried", "in_progress", "deduplicated"
    ):
        (tmp_path / disposition).mkdir()
        run = _disposition_run(tmp_path / disposition, monkeypatch, disposition)
        assert _label_writes(run) == [
            ("POST", "/issues/4/labels", {"labels": [14]})
        ], disposition
    for disposition in ("deferred", "limited", "blocked"):
        (tmp_path / disposition).mkdir()
        run = _disposition_run(tmp_path / disposition, monkeypatch, disposition)
        assert _label_writes(run) == [], disposition


def test_developer_follows_up_an_in_progress_issue_without_a_status_write(
    tmp_path, monkeypatch
):
    # An in-progress issue keeps its key and its status: no second write.
    run = _disposition_run(
        tmp_path, monkeypatch, "resumed", labels=("status/in-progress",)
    )
    run.dispatcher.deliver.assert_called_once()
    assert _label_writes(run) == []


# ── Fresh-issue delivery key is the immutable `status/ready` event id ───────
#
# A fresh issue used to be keyed on `issue.updated_at`, which the station's own
# give-up notice advances. The next scan then computed a *new* delivery key, the
# terminal `given_up` record was lost, and the still-dead conversation was
# recreated (issue #5). Keying on the trigger-label event id keeps terminal
# state stable across scans and reserves the reset for an explicit retrigger.


def _labeled_event(event_id, label="status/ready", created_at="2026-01-01T00:00:00Z"):
    """A Forgejo timeline entry for an added label (body "1")."""
    return {
        "type": "label",
        "body": "1",
        "id": event_id,
        "created_at": created_at,
        "label": {"name": label},
    }


def _fresh_issue_run(tmp_path, monkeypatch, label_events):
    """A ready issue with the trigger-label events served by `label_events`.

    `label_events` is the list the issue's `/timeline` endpoint returns; the
    delivery key the worker computes is asserted by the caller. The repository
    and base-ref lookups answer on every `run()`, so a test may scan more than
    once."""
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4",
             "labels": [{"name": "status/ready"}]}
    run.open_issues = lambda: [issue]
    run.gh_pages = lambda path: label_events if path.endswith("/timeline") else []
    run._prompt = lambda *a, **k: "work"
    run.comment = Mock()
    run.gh = Mock(
        side_effect=lambda method, path, body=None: (
            {"id": 55, "default_branch": "main"}
            if path == ""
            else {"commit": {"id": "base"}}
        )
    )
    run.dispatcher.deliver = Mock(
        return_value={"disposition": "created", "conversation_id": "conversation"}
    )
    return run


def test_fresh_issue_delivery_key_is_the_trigger_label_event_id(
    tmp_path, monkeypatch
):
    # The key is the immutable trigger-label event id, not the mutable
    # `updated_at`, so a scan that merely re-reads the issue computes the same
    # delivery and the terminal record is not lost (issue #5).
    run = _fresh_issue_run(tmp_path, monkeypatch, [_labeled_event(77)])

    run.run()

    assert run.dispatcher.deliver.call_args.kwargs["delivery"] == "4:label:77"


def test_fresh_issue_delivery_key_ignores_an_issue_edit_that_moves_updated_at(
    tmp_path, monkeypatch
):
    # The give-up notice (a posted comment) advances `updated_at`. The key is
    # the label event id, which that edit does not change, so the next scan of
    # the same trigger still matches the terminal delivery and the dead
    # conversation is not recreated (issue #5).
    events = [_labeled_event(77)]
    run = _fresh_issue_run(tmp_path, monkeypatch, events)
    first = run.dispatcher.deliver
    run.run()
    first_delivery = first.call_args.kwargs["delivery"]

    # The issue is "edited": `updated_at` moves, as a posted notice does.
    run.open_issues = lambda: [
        {"number": 4, "title": "Feature", "updated_at": "u5",
         "labels": [{"name": "status/ready"}]}
    ]
    run.dispatcher.deliver = Mock(
        return_value={"disposition": "deduplicated", "conversation_id": "conversation"}
    )
    run.run()

    assert run.dispatcher.deliver.call_args.kwargs["delivery"] == first_delivery


def test_fresh_issue_delivery_key_changes_on_an_explicit_retrigger(
    tmp_path, monkeypatch
):
    # Removing and re-applying the trigger label is the explicit retrigger, and
    # it is the only thing that changes the key: the new label event id makes a
    # genuinely new delivery, so a fresh conversation gets one clean restart.
    run = _fresh_issue_run(tmp_path, monkeypatch, [_labeled_event(77)])
    run.run()
    before = run.dispatcher.deliver.call_args.kwargs["delivery"]

    run.gh_pages = lambda path: (
        [_labeled_event(78, created_at="2026-01-02T00:00:00Z")]
        if path.endswith("/timeline")
        else []
    )
    run.dispatcher.deliver = Mock(
        return_value={"disposition": "created", "conversation_id": "conversation"}
    )
    run.run()

    assert run.dispatcher.deliver.call_args.kwargs["delivery"] == "4:label:78"
    assert before != "4:label:78"


def test_fresh_issue_falls_back_to_updated_at_when_no_label_event_is_returned(
    tmp_path, monkeypatch
):
    # A successful event read with no matching trigger-label event keeps the
    # legacy fallback behavior.
    run = _fresh_issue_run(tmp_path, monkeypatch, [])

    run.run()

    assert run.dispatcher.deliver.call_args.kwargs["delivery"] == "4:u4"


def test_fresh_issue_defers_when_trigger_event_read_fails_then_uses_stable_key(
    tmp_path, monkeypatch
):
    run = _fresh_issue_run(tmp_path, monkeypatch, [_labeled_event(77)])
    original_gh_pages = run.gh_pages
    event_reads = 0

    def fail_first_event_read(path):
        nonlocal event_reads
        if path.endswith("/timeline"):
            event_reads += 1
            if event_reads == 1:
                raise RuntimeError("temporary GitHub API failure")
        return original_gh_pages(path)

    run.gh_pages = fail_first_event_read

    run.run()

    run.dispatcher.deliver.assert_not_called()

    run.run()

    assert run.dispatcher.deliver.call_args.kwargs["delivery"] == "4:label:77"


def _tests_run(tmp_path, monkeypatch, statuses, reviews=(), name="run"):
    (tmp_path / name).mkdir()
    _module, run = _developer(tmp_path / name, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4",
             "labels": [{"name": "status/in-progress"}]}
    pr = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": "head"},
        "base": {"ref": "main"},
        "labels": [],
    }
    run.open_issues = lambda: [issue]
    run.statuses = lambda sha: statuses

    run.status_details = lambda sha, context: {
        "state": statuses.get(context),
        "description": "repo-tests=fail(rc=1)",
        "target_url": "https://example.test/run/1",
    }
    run.reviews = lambda number: list(reviews)
    run.gh_pages = lambda path: [pr]
    run.gh = Mock(
        side_effect=[
            {"id": 55, "default_branch": "main"},
            {"commit": {"id": "base"}},
            {**pr, "mergeable": True},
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


def test_developer_skips_a_revision_whose_inline_comments_cannot_be_read(
    tmp_path, monkeypatch, capsys
):
    """No delivery under a key that silently drops threads; the next scan works."""
    _module, run = _developer(tmp_path, monkeypatch)
    issue = {"number": 4, "title": "Feature", "updated_at": "u4",
             "labels": [{"name": "status/in-progress"}]}
    pr = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": "head"},
        "base": {"ref": "main"},
        "labels": [],
    }
    unreadable = [True]

    def review_comments(number):
        if unreadable[0]:
            raise _http_error(503)
        return [{"id": 20, "user": {"login": "r"}, "body": "fix", "in_reply_to_id": None}]

    run.open_issues = lambda: [issue]
    run.gh_pages = lambda path: [pr] if path.startswith("/pulls?") else []
    run.review_comments = review_comments
    run.statuses = lambda sha: {"software-factory/review": "failure"}
    submit = Mock(return_value={"disposition": "created", "conversation_id": "c"})
    run.dispatcher.deliver = submit

    def scan():
        run.gh = Mock(
            side_effect=[
                {"id": 55, "default_branch": "main"},
                {"commit": {"id": "base"}},
                {"mergeable": True},
            ]
        )
        run.run()

    scan()
    assert submit.call_count == 0
    assert "Failed to submit" in capsys.readouterr().out

    unreadable[0] = False
    scan()
    assert submit.call_args.kwargs["delivery"] == "4:head:th:20"


def test_fresh_issue_key_falls_back_to_a_legacy_ready_for_dev_event(
    tmp_path, monkeypatch
):
    # An issue moved straight to `status/in-progress` keeps the key of its old
    # `ready-for-dev` event; a `status/ready` event, when there is one, wins.
    run = _fresh_issue_run(
        tmp_path, monkeypatch, [_labeled_event(70, label="ready-for-dev")]
    )
    run.open_issues = lambda: [{"number": 4, "title": "Feature", "updated_at": "u4",
                                "labels": [{"name": "status/in-progress"}]}]
    run.run()
    assert run.dispatcher.deliver.call_args.kwargs["delivery"] == "4:label:70"

    run.gh_pages = lambda path: (
        [_labeled_event(70, label="ready-for-dev"),
         _labeled_event(71, created_at="2025-12-31T00:00:00Z")]
        if path.endswith("/timeline") else []
    )
    run.run()
    assert run.dispatcher.deliver.call_args.kwargs["delivery"] == "4:label:71"


def test_a_ready_issue_with_its_delivery_pr_open_is_marked_in_progress(
    tmp_path, monkeypatch, capsys
):
    # No revision is due: nothing is delivered, only the status is written;
    # a failed write is reported and the scan goes on.
    _module, run = _developer(tmp_path, monkeypatch)
    pr = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": "head"},
        "base": {"ref": "main"},
        "user": {"login": "Developer"},
    }
    run.open_issues = lambda: [{"number": 4, "title": "Feature",
                                "labels": [{"name": "status/ready"}]}]
    run.gh_pages = lambda path: [pr] if path.startswith("/pulls?") else []
    run._login_cache = "developer"
    run.dispatcher.deliver = Mock()
    for answer in ({}, _http_error(500)):
        run.gh = Mock(side_effect=[
            {"id": 55, "default_branch": "main"},
            {"commit": {"id": "base"}},
            {"mergeable": True},
            answer,
        ])
        run.run()
        assert _label_writes(run) == [("POST", "/issues/4/labels", {"labels": [14]})]
    run.dispatcher.deliver.assert_not_called()
    assert "Could not mark owner/repo issue #4 in progress" in capsys.readouterr().out


def _ready_with_pr_run(tmp_path, monkeypatch, give_up_at):
    """A `status/ready` issue (ready event 50 at 12:00) whose delivery pull
    request (opened 10:00 by the station) is open with nothing to revise, and
    a station give-up notice (comment 40) posted at `give_up_at`."""
    _module, run = _developer(tmp_path, monkeypatch)
    pr = {
        "number": 8,
        "head": {"ref": "openhands/issue-4", "sha": "head"},
        "base": {"ref": "main"},
        "user": {"login": "developer"},
        "created_at": "2026-01-01T10:00:00Z",
    }
    notice = {
        "id": 40, "user": {"login": "developer"}, "created_at": give_up_at,
        "body": "The station has given up on this issue's developer conversation: x.",
    }
    run.open_issues = lambda: [{"number": 4, "title": "Feature", "updated_at": "u4",
                                "labels": [{"name": "status/ready"}]}]
    run.gh_pages = lambda path: (
        [pr] if path.startswith("/pulls?")
        else [_labeled_event(50, created_at="2026-01-01T12:00:00Z")]
        if path.endswith("/timeline")
        else [notice] if path == "/issues/4/comments"
        else []
    )
    run._login_cache = "developer"
    run.reviews = lambda number: []
    run.review_comments = lambda number: []
    run.gh = Mock(side_effect=lambda method, path, body=None: (
        {"id": 55, "default_branch": "main"} if path == ""
        else {"commit": {"id": "base"}} if path.startswith("/branches/")
        else {"mergeable": True} if path == "/pulls/8"
        else {}
    ))
    run.dispatcher.deliver = Mock(
        return_value={"disposition": "resumed", "conversation_id": "c"}
    )
    run.run()
    return run


def test_a_give_up_after_the_pr_opened_makes_a_new_ready_a_restart(
    tmp_path, monkeypatch
):
    run = _ready_with_pr_run(tmp_path, monkeypatch, "2026-01-01T11:00:00Z")
    # One revision delivery keyed to the new ready event, then the status.
    assert run.dispatcher.deliver.call_args.kwargs["delivery"] == "4:head:label:50"
    assert "Revise existing PR #8" in run.dispatcher.deliver.call_args.kwargs["prompt"]
    assert _label_writes(run) == [("POST", "/issues/4/labels", {"labels": [14]})]


def test_a_give_up_before_the_pr_opened_is_an_older_cycle(tmp_path, monkeypatch):
    # The give-up ended an earlier attempt; the ready event after it started
    # the conversation that opened the pull request: only the status is due.
    run = _ready_with_pr_run(tmp_path, monkeypatch, "2026-01-01T09:00:00Z")
    run.dispatcher.deliver.assert_not_called()
    assert _label_writes(run) == [("POST", "/issues/4/labels", {"labels": [14]})]
