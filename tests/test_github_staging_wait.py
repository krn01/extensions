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


def test_staging_only_prose_records_wait_without_marker(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = (
        "No material defect in the change. The both-healthy and no-usable-provider "
        "staging cases remain unproven.\n\n🔄 CHANGES REQUESTED"
    )

    wait = module.staging_wait.latest_wait([review], "all-hands-bot", HEAD)

    assert wait["purpose"] == "release-e2e"
    assert wait["head_sha"] == HEAD


@pytest.mark.parametrize("body, purpose", [
    ("I find no material defect in the gateway change. The both-healthy run and no-usable-provider staging attempt remain unproved.\n\n🔄 CHANGES REQUESTED", "release-e2e"),
    ("No material code defect. The both-healthy and no-usable-provider staging cases do not prove either criterion.\n\n🔄 CHANGES REQUESTED", "release-e2e"),
    ("No material code defect. The release smoke staging check is missing; it is the sole blocker.\n\n🔄 CHANGES REQUESTED", "release-smoke"),
    ("No material code defect. The missing release smoke staging check is the sole blocker.\n\n🔄 CHANGES REQUESTED", "release-smoke"),
    ("No material code defect. The staging check is missing and is the sole blocker.\n\n🔄 CHANGES REQUESTED", "release-e2e"),
])
def test_saved_and_single_prerequisite_prose_records_wait(tmp_path, monkeypatch, body, purpose):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = body

    wait = module.staging_wait.latest_wait([review], "all-hands-bot", HEAD)

    assert wait["purpose"] == purpose
    assert wait["head_sha"] == HEAD
    check = {
        "id": 901,
        "name": f"openhands/staging/{purpose}",
        "head_sha": HEAD,
        "status": "completed",
        "conclusion": "success",
        "started_at": "2026-12-16T20:01:00Z",
    }
    assert module.staging_wait.release_for(wait, [], [check], lambda _login: None) == "evidence:901"


@pytest.mark.parametrize("login, body", [
    ("krn01-2", "_This review was posted by an AI agent (OpenHands)._\n<!-- openhands-review-run: 6504c019-c900-5873-ab68-11a27e90c5e9 -->\n\nNo material gateway-code defect is demonstrated. This draft remains parked because #185 still lacks two real-path results: a completed both-healthy investigation using the preferred provider, and a no-usable-provider setup failure with no bypass or completed dashboard result while the isolated configuration is active. The OpsPilot developer owns those staging readbacks; the existing attempts do not prove them.\n\nThe focused command `$HOME/.cache/opspilot-tests-venv/bin/python -m pytest -q -p no:cacheprovider detection/test_server_sizes.py detection/test_opencode_runtime.py` ended `22 passed in 1.59s`. My latest exact-head `./run_tests.sh` run ended `4 failed, 4505 passed, 6 skipped, 1 deselected, 6 subtests passed in 453.97s` in unchanged journal-query tests. `software-factory/tests` remains failing; no GitHub Actions check runs are present.\n\n🔄 CHANGES REQUESTED\n\nLLM profile: `unknown` · Model: `gpt-6-sol`"),
    ("kiran1", "_This review was posted by an AI agent (OpenHands)._\n<!-- openhands-review-run: 51ebce9f-62f7-5d28-9551-727f464ebf7c -->\n\nI find no material gateway-code defect in this diff, but this draft is not merge-ready. The both-healthy staging run used the preferred provider through the gateway without a completed RCA (`investigation_satisfied=false`), and the no-usable-provider attempt did not reach setup while its isolated config was active. The OpsPilot developer still needs those two real-path readbacks; these are acceptance-evidence gaps, not code findings.\n\nOn this exact head, `$HOME/.cache/opspilot-tests-venv/bin/python -m pytest -q -p no:cacheprovider detection/test_server_sizes.py detection/test_opencode_runtime.py` ended `22 passed in 1.59s`. My exact-head `./run_tests.sh` run ended `4 failed, 4505 passed, 6 skipped, 1 deselected, 6 subtests passed in 497.55s`; `software-factory/tests` remains failing and GitHub Actions has no check runs.\n\n🔄 CHANGES REQUESTED\n\nLLM profile: `unknown` · Model: `gpt-6-sol`"),
])
def test_full_saved_opsilot_review_bodies_record_wait(tmp_path, monkeypatch, login, body):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module, login=login)
    review["body"] = body

    wait = module.staging_wait.latest_wait([review], login, HEAD)

    assert wait["purpose"] == "release-e2e"
    assert wait["head_sha"] == HEAD


def test_latest_saved_opsilot_review_without_staging_literal_records_wait(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module, login="krn01-2")
    review["body"] = (
        "_This review was posted by an AI agent (OpenHands)._\n"
        "<!-- openhands-review-run: 6504c019-c900-5873-ab68-11a27e90c5e9 -->\n\n"
        "No material gateway-code defect is demonstrated on this head, but #185 remains "
        "unverified. The OpsPilot developer still needs real-path readbacks of a completed "
        "both-healthy investigation using the preferred provider and a no-usable-provider "
        "setup failure with no bypass or completed dashboard result while that isolated "
        "configuration is active. The existing attempts prove neither outcome; this is an "
        "acceptance-evidence gap, not a code finding.\n\n"
        "`$HOME/.cache/opspilot-tests-venv/bin/python -m pytest -q -p no:cacheprovider "
        "detection/test_server_sizes.py detection/test_opencode_runtime.py` ended `22 "
        "passed in 1.57s`. My exact-head `./run_tests.sh` run ended `4 failed, 4505 "
        "passed, 6 skipped, 1 deselected, 6 subtests passed in 461.81s (0:07:41)`; all "
        "four failures are in unchanged journal-query tests. `software-factory/tests` "
        "remains failing and there are no GitHub Actions check runs.\n\n"
        "🔄 CHANGES REQUESTED"
    )

    wait = module.staging_wait.latest_wait([review], "krn01-2", HEAD)

    assert wait["purpose"] == "release-e2e"
    assert wait["head_sha"] == HEAD


def test_gap_for_documentation_does_not_park_after_staging_passed(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = (
        "No material code defect. Both staging checks passed. The PR is not merge-ready "
        "because required documentation is missing.\n\n🔄 CHANGES REQUESTED"
    )

    assert module.staging_wait.latest_wait([review], "all-hands-bot", HEAD) is None


def test_staging_documentation_gap_does_not_park(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = (
        "No material code defect. Required staging documentation is missing."
        "\n\n🔄 CHANGES REQUESTED"
    )

    assert module.staging_wait.latest_wait([review], "all-hands-bot", HEAD) is None


def test_staging_gap_due_to_fixture_permission_records_wait(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = (
        "No material code defect. The staging check is missing because the fixture "
        "credential lacks permission.\n\n🔄 CHANGES REQUESTED"
    )

    wait = module.staging_wait.latest_wait([review], "all-hands-bot", HEAD)

    assert wait["purpose"] == "release-e2e"


def test_separate_merge_permission_gap_keeps_verdict_actionable(
    tmp_path, monkeypatch
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = (
        "No material code defect. The staging check is missing because the fixture "
        "credential lacks permission, with merge permissions also missing."
        "\n\n🔄 CHANGES REQUESTED"
    )

    assert module.staging_wait.latest_wait([review], "all-hands-bot", HEAD) is None


def test_gap_after_passed_staging_clause_does_not_park(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = (
        "No material code defect. Both staging checks passed, but documentation is missing "
        "and blocks merge.\n\n🔄 CHANGES REQUESTED"
    )

    assert module.staging_wait.latest_wait([review], "all-hands-bot", HEAD) is None


def test_an_additional_documentation_blocker_keeps_staging_gap_actionable(
    tmp_path, monkeypatch
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = (
        "No material code defect. The staging run is missing. Required documentation is "
        "also missing and blocks merge.\n\n🔄 CHANGES REQUESTED"
    )

    assert module.staging_wait.latest_wait([review], "all-hands-bot", HEAD) is None


@pytest.mark.parametrize("body", [
    "No material code defect. The staging run is missing. The PR is not merge-ready because documentation is incomplete.",
    "No material code defect. The staging run is missing. These required docs are missing.",
    "No material code defect. The staging run is missing. Those required docs are missing and block merge.",
    "No material code defect. The staging run is missing. The required release notes must ship. The PR lacks them.",
])
def test_readiness_and_deictic_wording_do_not_hide_other_blockers(
    tmp_path, monkeypatch, body
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = f"{body}\n\n🔄 CHANGES REQUESTED"

    assert module.staging_wait.latest_wait([review], "all-hands-bot", HEAD) is None


def test_negated_sole_blocker_does_not_park_mixed_verdict(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = (
        "The staging run is missing, but it is not the sole blocker: the permission "
        "check fails.\n\n🔄 CHANGES REQUESTED"
    )

    assert module.staging_wait.latest_wait([review], "all-hands-bot", HEAD) is None


def test_non_staging_sole_blocker_does_not_park(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = (
        "The staging run is missing, but documentation is the sole blocker."
        "\n\n🔄 CHANGES REQUESTED"
    )

    assert module.staging_wait.latest_wait([review], "all-hands-bot", HEAD) is None


def test_clean_code_assessment_does_not_override_non_staging_sole_blocker(
    tmp_path, monkeypatch
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = (
        "No material code defect. The staging run is missing, but documentation is the "
        "sole blocker.\n\n🔄 CHANGES REQUESTED"
    )

    assert module.staging_wait.latest_wait([review], "all-hands-bot", HEAD) is None


@pytest.mark.parametrize("body", [
    "The staging run is missing, but staging documentation is the sole blocker.",
    "No material code defect. The staging check is missing. "
    "Documentation is also blocking merge.",
])
def test_independent_documentation_blocker_keeps_verdict_actionable(
    tmp_path, monkeypatch, body
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = f"{body}\n\n🔄 CHANGES REQUESTED"

    assert module.staging_wait.latest_wait([review], "all-hands-bot", HEAD) is None


def test_staging_sole_blocker_continuation_records_wait(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = (
        "The release smoke staging check is missing; it is the sole blocker."
        "\n\n🔄 CHANGES REQUESTED"
    )

    wait = module.staging_wait.latest_wait([review], "all-hands-bot", HEAD)

    assert wait["purpose"] == "release-smoke"


def test_staging_sole_blocker_continuation_across_sentences_records_wait(
    tmp_path, monkeypatch
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = (
        "The staging check is missing. It is the sole blocker.\n\n"
        "🔄 CHANGES REQUESTED"
    )

    wait = module.staging_wait.latest_wait([review], "all-hands-bot", HEAD)

    assert wait["purpose"] == "release-e2e"


@pytest.mark.parametrize("continuation", [
    "It is the only blocker.",
    "It blocks merge.",
])
def test_anaphoric_staging_blocker_continuation_records_wait(
    tmp_path, monkeypatch, continuation
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = (
        "No material code defect. The staging check is missing. "
        f"{continuation}\n\n🔄 CHANGES REQUESTED"
    )

    wait = module.staging_wait.latest_wait([review], "all-hands-bot", HEAD)

    assert wait["purpose"] == "release-e2e"


def test_unrelated_single_staging_prerequisite_records_wait(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = (
        "No material code defect. The deployment staging check is missing and is the "
        "sole blocker.\n\n🔄 CHANGES REQUESTED"
    )

    wait = module.staging_wait.latest_wait([review], "all-hands-bot", HEAD)

    assert wait["purpose"] == "deployment"


def test_passed_named_check_does_not_supply_unmet_staging_purpose(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = (
        "No material code defect. The release smoke staging check passed, but the "
        "both-healthy and no-usable-provider staging cases remain unproven.\n\n"
        "🔄 CHANGES REQUESTED"
    )

    wait = module.staging_wait.latest_wait([review], "all-hands-bot", HEAD)
    passed_check = {
        "id": 901,
        "name": "openhands/staging/release-smoke",
        "head_sha": HEAD,
        "status": "completed",
        "conclusion": "success",
        "started_at": "2026-12-16T20:01:00Z",
    }

    assert wait["purpose"] == "release-e2e"
    assert module.staging_wait.release_for(
        wait, [], [passed_check], lambda _login: None
    ) is None


def test_semicolon_separates_passed_and_missing_check_purposes(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = (
        "No material code defect. The release smoke staging check passed; the deployment "
        "staging check is missing and is the sole blocker.\n\n🔄 CHANGES REQUESTED"
    )

    wait = module.staging_wait.latest_wait([review], "all-hands-bot", HEAD)

    assert wait["purpose"] == "deployment"


@pytest.mark.parametrize("body", [
    "A material code defect remains. The both-healthy and no-usable-provider staging cases are missing.\n\n🔄 CHANGES REQUESTED",
    "No material defect. The both-healthy and no-usable-provider staging cases are proven.\n\n🔄 CHANGES REQUESTED",
    "No material defect in the staging harness. Both-healthy and no-usable-provider staging cases are missing. Code finding: reviewer skips a failing permission check.\n\n🔄 CHANGES REQUESTED",
])
def test_prose_wait_rejects_code_findings_or_mixed_or_incomplete_verdicts(
    tmp_path, monkeypatch, body
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    review = _review(module)
    review["body"] = body

    assert module.staging_wait.latest_wait([review], "all-hands-bot", HEAD) is None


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
    run.required_check_contexts = lambda _number: []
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
            pr["labels"] = []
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
    assert ("DELETE", "/issues/3/labels/openhands-review") in calls
    assert len(posted) == 1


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
