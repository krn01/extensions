"""Exact-head staging waits used by the GitHub reviewer dispatch."""

from unittest.mock import Mock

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

    assert wait_tools.release_for(record, comments, [], lambda _login: "admin", ["maintainer"]) is None
    comments[0]["user"]["login"] = "maintainer"
    assert wait_tools.release_for(record, comments, [], lambda _login: "write", ["maintainer"]) == "clear:20"
    assert wait_tools.release_for(record, comments, [], lambda _login: "admin", ["maintainer"], pr_author="maintainer") is None
    comments[0]["user"]["type"] = "Bot"
    assert wait_tools.release_for(record, comments, [], lambda _login: "admin", ["maintainer"]) is None
    comments[0]["user"]["type"] = "User"
    comments[0]["body"] = "/openhands review-staging release-e2e"
    assert wait_tools.release_for(record, comments, [], lambda _login: "admin", ["maintainer"]) == "override:20"


def test_reviewer_scan_suppresses_unchanged_staging_wait(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    run = object.__new__(module.PullRequestReviewer)
    run.config = {"trigger_label": "openhands-review"}
    run.repository = "owner/repo"
    run.token = "token"
    run.github_login = "all-hands-bot"
    run.dispatcher = Mock()
    run._finish_completed_review = Mock(return_value=True)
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
