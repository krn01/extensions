"""Exact-head staging waits used by the GitHub reviewer dispatch."""

from unittest.mock import Mock

import pytest

from github_automation_helpers import worker


HEAD = "a" * 40
OTHER_HEAD = "b" * 40
WAITED_AT = "2026-12-16T20:00:00Z"


def _review(module, *, head=HEAD, login="all-hands-bot", submitted_at=WAITED_AT):
    return {
        "id": 17,
        "body": f"Required staging is unavailable.\n\n{module.staging_wait.marker(head, 'release-e2e')}\n🔄 CHANGES REQUESTED",
        "commit_id": head,
        "submitted_at": submitted_at,
        "user": {"login": login},
    }


def test_wait_requires_configured_reviewer_and_exact_head(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    wait = module.staging_wait

    assert wait.latest_wait([_review(module)], "all-hands-bot", HEAD)["purpose"] == "release-e2e"
    assert wait.latest_wait([_review(module)], "other-bot", HEAD) is None
    assert wait.latest_wait([_review(module)], "all-hands-bot", OTHER_HEAD) is None
    clear_review = {
        "id": 18,
        "body": "Checks now have evidence.\n\n✅ APPROVED",
        "commit_id": HEAD,
        "submitted_at": "2026-12-16T20:02:00Z",
        "user": {"login": "all-hands-bot"},
    }
    assert wait.latest_wait([_review(module), clear_review], "all-hands-bot", HEAD) is None


def test_only_new_successful_evidence_for_same_head_releases_wait(
    tmp_path, monkeypatch
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    wait_tools = module.staging_wait
    record = wait_tools.latest_wait([_review(module)], "all-hands-bot", HEAD)
    no_commands = []
    permission = lambda _login: None

    assert wait_tools.release_for(
        record,
        no_commands,
        [
            {
                "id": 4,
                "name": "openhands/staging/release-e2e",
                "head_sha": HEAD,
                "status": "completed",
                "conclusion": "failure",
                "started_at": "2026-12-16T20:01:00Z",
            }
        ],
        permission,
    ) is None
    evidence = {
        "id": 5,
        "name": "openhands/staging/release-e2e",
        "head_sha": HEAD,
        "status": "completed",
        "conclusion": "success",
        "started_at": "2026-12-16T20:01:00Z",
    }
    assert wait_tools.release_for(record, no_commands, [evidence], permission) == "evidence:5"
    evidence["head_sha"] = OTHER_HEAD
    assert wait_tools.release_for(record, no_commands, [evidence], permission) is None


def test_only_authorized_new_commands_clear_or_override(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    wait_tools = module.staging_wait
    record = wait_tools.latest_wait([_review(module)], "all-hands-bot", HEAD)
    comments = [
        {
            "id": 20,
            "body": "/openhands clear-staging release-e2e",
            "created_at": "2026-12-16T20:01:00Z",
            "user": {"login": "developer"},
        }
    ]

    allowed = {"maintainer"}
    release = lambda permission: wait_tools.release_for(
        record, comments, [], lambda _login: permission, allowed
    )
    assert release("admin") is None
    comments[0]["user"]["login"] = "Maintainer"
    assert release("read") is None
    assert release("write") == "clear:20"
    comments[0]["user"]["type"] = "Bot"
    assert release("admin") is None
    comments[0]["user"]["type"] = "User"
    comments[0]["body"] = "/openhands review-staging release-e2e"
    assert release("admin") == "override:20"


def _evidence(module, *, head=HEAD, purpose="release-e2e", login="author",
              created_at="2026-12-16T20:01:00Z", comment_id=30, body=None):
    tag = module.staging_wait.evidence_marker(head, purpose)
    return {"id": comment_id, "body": body or f"Ran it, output attached.\n{tag}",
            "created_at": created_at, "user": {"login": login}}


def _evidence_release(module, comments, permission=None, author="author"):
    wait = module.staging_wait.latest_wait([_review(module)], "all-hands-bot", HEAD)
    return module.staging_wait.release_for(
        wait, comments, [], lambda _login: permission, (), author, "all-hands-bot"
    )


def test_the_authors_evidence_comment_releases_one_review(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    assert _evidence_release(module, [_evidence(module)]) == "evidence-comment:30"
    assert _evidence_release(module, [_evidence(module, login="Author")]) == "evidence-comment:30"
    # a write-permission account that is not the author may post it too
    other = _evidence(module, login="reviewer-2")
    assert _evidence_release(module, [other], "write") == "evidence-comment:30"
    assert _evidence_release(module, [other], "read") is None
    assert _evidence_release(module, [other], None) is None


def test_evidence_comment_must_match_head_purpose_and_be_newer(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    assert _evidence_release(module, [_evidence(module, head=OTHER_HEAD)]) is None
    assert _evidence_release(module, [_evidence(module, purpose="other")]) is None
    assert _evidence_release(
        module, [_evidence(module, created_at="2026-12-16T19:59:00Z")]
    ) is None
    assert _evidence_release(
        module, [_evidence(module, created_at=WAITED_AT)]
    ) is None
    assert _evidence_release(module, [_evidence(module, body="no marker here")]) is None


def test_reviewer_and_blocker_notices_never_release_their_own_wait(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    wait = module.staging_wait.latest_wait([_review(module)], "all-hands-bot", HEAD)
    notice = module.staging_wait.blocker_comment(wait)
    assert module.staging_wait.evidence_marker(HEAD, "release-e2e") in notice
    assert _evidence_release(
        module, [_evidence(module, login="all-hands-bot")], "admin"
    ) is None
    for login in ("all-hands-bot", "reviewer-2", "author"):
        assert _evidence_release(
            module, [_evidence(module, login=login, body=notice)], "admin"
        ) is None


def test_an_evidence_comment_releases_one_review_only(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    comment = _evidence(module)
    first = module.staging_wait.latest_wait([_review(module)], "all-hands-bot", HEAD)
    assert module.staging_wait.release_for(
        first, [comment], [], lambda _l: None, (), "author", "all-hands-bot"
    ) == "evidence-comment:30"
    # that review waits again: its wait is newer than the comment
    again = {**_review(module), "id": 19, "submitted_at": "2026-12-16T20:30:00Z"}
    second = module.staging_wait.latest_wait([again], "all-hands-bot", HEAD)
    assert module.staging_wait.release_for(
        second, [comment], [], lambda _l: None, (), "author", "all-hands-bot"
    ) is None
    newer = _evidence(module, created_at="2026-12-16T20:40:00Z", comment_id=31)
    assert module.staging_wait.release_for(
        second, [comment, newer], [], lambda _l: None, (), "author", "all-hands-bot"
    ) == "evidence-comment:31"


def test_commands_still_release_beside_evidence_comments(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    wait = module.staging_wait.latest_wait([_review(module)], "all-hands-bot", HEAD)
    command = {"id": 40, "body": "/openhands review-staging release-e2e",
               "created_at": "2026-12-16T20:02:00Z", "user": {"login": "maintainer"}}
    assert module.staging_wait.release_for(
        wait, [_evidence(module), command], [], lambda _l: "admin",
        {"maintainer"}, "author", "all-hands-bot",
    ) == "override:40"


def test_an_evidence_comment_starts_one_review_that_reads_it(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    run, _posted, _calls = _waiting_run(module, labels=(), comments=[_evidence(module)])
    run.dispatcher.deliver.return_value = {"disposition": "resumed", "conversation_id": "c"}

    run.run()

    run.dispatcher.deliver.assert_called_once()
    kwargs = run.dispatcher.deliver.call_args.kwargs
    assert kwargs["delivery"] == f"staging:{HEAD}:evidence-comment:30"
    prompt = kwargs["prompt"]("c")
    assert "`comment_id: 30`" in prompt and '"get_comment"' in prompt
    assert "github.com" not in prompt
    assert "do not take it on trust" in prompt


def test_the_blocker_notice_tells_the_developer_how_to_post_evidence(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    run, posted, _calls = _waiting_run(module)
    run.run()
    assert module.staging_wait.evidence_marker(HEAD, "release-e2e") in posted[0]["body"]


def test_only_an_explicit_operator_may_release_their_own_pull_request(
    tmp_path, monkeypatch
):
    logins = worker("github-pr-reviewer", tmp_path, monkeypatch).staging_wait.release_logins

    assert logins(["Alice", "bob"], [], "alice", "bot") == {"bob"}
    assert logins([], [], "alice", "bot") == set()
    assert logins([], ["Alice"], "alice", "bot") == {"alice"}
    assert logins(["bot"], ["Bot"], "alice", "bot") == set()


def _waiting_run(module, *, verdict="🔄 CHANGES REQUESTED", labels=("openhands-review",),
                 author="author", draft=False, comments=(), config=None):
    """A reviewer over one pull request whose only review recorded a wait."""
    run = object.__new__(module.PullRequestReviewer)
    run.config = {"trigger_label": "openhands-review", **(config or {})}
    run.repository = "owner/repo"
    run.token = "token"
    run.token_name = "TOKEN"
    run.github_login = "all-hands-bot"
    run.dispatcher = Mock()
    run._trusted_head = lambda _pr: True
    run._linked_issue_allows_handoff = lambda _pr: True
    run.check_runs = run.workflow_runs = lambda _sha: []
    run.statuses = lambda _sha: {}
    run.required_check_contexts = lambda _number, pr=None: []
    # Forgejo labels are written by id; the repository's labels, as looked up once.
    run._label_ids = {"repository": {"openhands-review": [11], "needs-operator": [12]}}
    pr = {"number": 3, "head": {"sha": HEAD}, "user": {"login": author},
          "labels": [{"name": name} for name in labels],
          "requested_reviewers": [], "draft": draft}
    review = _review(module)
    review["body"] = review["body"].replace("🔄 CHANGES REQUESTED", verdict)
    posted = list(comments)
    calls = []

    def gh(method, path, body=None, *args, **kwargs):
        calls.append((method, path))
        if method == "POST" and path == "/issues/3/comments":
            posted.append({"id": 100 + len(posted), "body": body["body"],
                           "created_at": "2026-12-16T20:05:00Z",
                           "user": {"login": "all-hands-bot"}})
        if method == "DELETE":
            pr["labels"] = [item for item in pr["labels"] if item["name"] != "openhands-review"]
        if method == "POST" and path == "/issues/3/labels":
            names = {12: "needs-operator", 11: "openhands-review"}
            pr["labels"] += [{"name": names[i]} for i in body["labels"]]
        if path.endswith("/permission"):
            return {"permission": "admin"}
        return {"id": 55} if path == "" else pr

    run.gh = gh
    run.gh_pages = lambda path: (
        [pr] if path.startswith("/pulls?state=open")
        else [review] if path == "/pulls/3/reviews"
        else posted if path == "/issues/3/comments"
        else []
    )
    return run, posted, calls


def test_a_waiting_head_still_gets_its_handoff_and_label_cleanup(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    handoffs = []
    monkeypatch.setattr(module, "request_maintainer_review",
                        lambda _run, pr, roster: handoffs.append(roster) or "human1")
    run, posted, calls = _waiting_run(
        module, verdict="🛑 MAINTAINER DECISION REQUIRED", config={"maintainers": "human1"}
    )

    run.run()

    run.dispatcher.deliver.assert_not_called()
    assert handoffs == [["human1"]]
    assert ("DELETE", "/issues/3/labels/11") in calls
    # A parked head is put in the operator's queue.
    assert ("POST", "/issues/3/labels") in calls
    assert len(posted) == 1
    assert "`needs-operator`" in posted[0]["body"]


def test_a_waiting_head_gets_one_notice_however_often_it_is_asked_again(
    tmp_path, monkeypatch
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    run, posted, _calls = _waiting_run(module)

    for _ in range(3):
        run.run()

    run.dispatcher.deliver.assert_not_called()
    assert len(posted) == 1
    assert "/openhands clear-staging release-e2e" in posted[0]["body"]
    assert "never post them" in posted[0]["body"]


def test_another_reviewers_wait_notice_is_not_a_clarification(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    run, _posted, _calls = _waiting_run(module)
    wait = module.staging_wait.latest_wait([_review(module)], "all-hands-bot", HEAD)
    notice = {"body": module.staging_wait.blocker_comment(wait),
              "created_at": "2026-12-16T20:05:00Z", "user": {"login": "reviewer-2"}}
    answer = {**notice, "body": "Here is the missing evidence."}

    run.gh_pages = lambda _path: [notice]
    assert run._clarified_since(3, WAITED_AT) is False
    run.gh_pages = lambda _path: [notice, answer]
    assert run._clarified_since(3, WAITED_AT) is True


def test_operator_sharing_the_author_account_releases_a_draft_once(
    tmp_path, monkeypatch
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    command = {"id": 20, "body": "/openhands clear-staging release-e2e",
               "created_at": "2026-12-16T20:10:00Z", "user": {"login": "owner"}}
    started = []
    for config in ({}, {"maintainers": "owner"}, {"wait_release_logins": "owner"}):
        run, _posted, _calls = _waiting_run(
            module, author="owner", draft=True, labels=(), comments=[command], config=config
        )

        def start(*args, config=config):
            started.append((config, args[5]))
            return {"disposition": "created"}

        run._start_review = start
        run.run()

    assert started == [({"wait_release_logins": "owner"}, f"staging:{HEAD}:clear:20")]


@pytest.mark.parametrize("draft", [False, True])
@pytest.mark.parametrize("labels", [(), ("openhands-review",)])
@pytest.mark.parametrize("how", ["clear:20", "evidence:9"])
def test_a_released_prompt_asks_for_one_review_and_never_says_stop(
    tmp_path, monkeypatch, how, labels, draft
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    command = {"id": 20, "body": "/openhands clear-staging release-e2e",
               "created_at": "2026-12-16T20:10:00Z", "user": {"login": "owner"}}
    check = {"id": 9, "name": "openhands/staging/release-e2e", "head_sha": HEAD,
             "status": "completed", "conclusion": "success",
             "started_at": "2026-12-16T20:10:00Z"}
    by_command = how.startswith("clear")
    run, _posted, _calls = _waiting_run(
        module, author="owner", draft=draft, labels=labels,
        comments=[command] if by_command else [],
        config={"wait_release_logins": "owner"},
    )
    monkeypatch.setattr(
        module.workflow, "_latest_trigger_label_event",
        lambda *_args: {"id": 7, "created_at": "2026-12-16T19:00:00Z"},
    )
    if not by_command:
        run.check_runs = lambda _sha: [check]
    run.dispatcher.deliver.return_value = {
        "disposition": "resumed", "conversation_id": "conversation"
    }

    run.run()

    run.dispatcher.deliver.assert_called_once()
    prompt = run.dispatcher.deliver.call_args.kwargs["prompt"]("conversation")
    assert f"(`{how}`)" in prompt
    assert "even when the pull request is a draft" in prompt
    # The fresh review works under the new rules: no staging wait is recorded,
    # deployed behaviour is proven by the PR's own throwaway end-to-end test.
    assert module.PROOF_RULES in prompt
    assert "never include an `openhands-staging-wait` marker" in prompt
    assert "Include exactly one marker" not in prompt
    assert "request changes and name the test that is needed" in prompt
    assert "non-draft" not in prompt
    assert "do NOT publish a second review" not in prompt
    assert "after the wait ended" in prompt


def test_reviewer_scan_suppresses_unchanged_staging_wait(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    run = object.__new__(module.PullRequestReviewer)
    run.config = {"trigger_label": "openhands-review"}
    run.repository = "owner/repo"
    run.token = "token"
    run.github_login = "all-hands-bot"
    run.dispatcher = Mock()
    run._finish_completed_review = Mock(return_value=True)
    run._label_ids = {"repository": {"openhands-review": [11], "needs-operator": [12]}}
    pr = {
        "number": 3,
        "head": {"sha": HEAD},
        "labels": [{"name": "openhands-review"}],
        "requested_reviewers": [],
        "draft": False,
    }
    review = _review(module)
    run.gh = Mock(
        side_effect=lambda method, path, *args, **kwargs: (
            {"id": 55} if path == "" else pr
        )
    )
    run.gh_pages = lambda path: (
        [pr]
        if path.startswith("/pulls?state=open")
        else [review]
        if path == "/pulls/3/reviews"
        else []
    )
    run.check_runs = lambda _sha: []

    run.run()

    run.dispatcher.deliver.assert_not_called()
    run._finish_completed_review.assert_called_once()
    assert any(call.args[0] == "DELETE" for call in run.gh.call_args_list)


def test_a_pending_staging_check_run_gets_no_needs_operator_label(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    check = {"id": 9, "name": "openhands/staging/release-e2e", "head_sha": HEAD,
             "status": "in_progress"}
    run, posted, calls = _waiting_run(module)
    run.check_runs = lambda _sha: [check]

    run.run()

    assert ("POST", "/issues/3/labels") not in calls
    assert len(posted) == 1
