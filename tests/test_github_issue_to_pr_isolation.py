"""End-to-end checkout-isolation contract for the developer delivery.

The local run of the github-issue-to-pr bundle starts one conversation per
ready issue. Every conversation used to receive the run's one mutable
working directory and the instruction to clone into '.', so simultaneous
issues clobbered each other's checkout (issues #13/#15/#17 on the deployed
0.45.0 bundle: three conversations, one run path, a removed shared `.git`).

These tests run the shipped bundle source through the real dispatcher with
only the GitHub, Agent Server, and KV boundaries stubbed, over two run roots
and several repositories, and assert:

- every conversation is created in a working directory of its own;
- the instruction sends its Git work to a `repo/` subdirectory, never the
  working directory itself;
- a later scan with a different run root resumes the same conversation -
  it is not relocated, not duplicated;
- the automation bundle itself is never named as a workspace.
"""

import importlib
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from github_automation_helpers import worker

ISSUES = {
    "alpha/repo-a": [
        {"number": 13, "title": "Thirteen", "updated_at": "u13",
         "labels": [{"name": "status/ready"}]},
        {"number": 15, "title": "Fifteen", "updated_at": "u15",
         "labels": [{"name": "status/ready"}]},
    ],
    "beta/repo-b": [
        {"number": 17, "title": "Seventeen", "updated_at": "u17",
         "labels": [{"name": "status/ready"}]},
    ],
}
REPO_IDS = {"alpha/repo-a": 101, "beta/repo-b": 202}


class FakeGitHub:
    """Answers the Forgejo endpoints the developer scan reads and the status
    label it writes, nothing else."""

    def __init__(self, repository):
        self.repository = repository
        self.status_writes = []

    def paginate(self, token, path, params=None, **_kwargs):
        # forgejo_paginate consumes plain lists; one short page ends paging.
        if path.endswith("/issues") and (params or {}).get("state") == "open":
            return list(ISSUES[self.repository])
        if path.endswith("/pulls") and (params or {}).get("state") == "open":
            return []
        if path == f"/repos/{self.repository}/labels":
            return [{"id": 14, "name": "status/in-progress"}]
        return []

    def request(self, token, method, path, params=None, body=None, accept=None, **_kwargs):
        if path == f"/repos/{self.repository}":
            return {"id": REPO_IDS[self.repository],
                    "default_branch": "main"}, {}
        if path == f"/repos/{self.repository}/branches/main":
            return {"commit": {"id": "base-sha"}}, {}
        if "/status?" in path:
            return {"statuses": [], "total_count": 0}, {}
        if method == "GET" and "/dependencies?" in path:
            return [], {}  # no Forgejo dependencies: nothing blocks
        if method == "POST" and path.startswith(f"/repos/{self.repository}/issues/") \
                and path.endswith("/labels"):
            self.status_writes.append((path, body))
            return [], {}
        raise AssertionError(f"unexpected Forgejo call: {method} {path}")


def _bundle_modules(tmp_path, monkeypatch):
    """Load the shipped bundle's modules and return them.

    The helper loads the bundle the way the automation service unpacks it;
    the worker module is returned directly (it is not registered in
    sys.modules), the shared ones are imported from the same bundle dir.
    """
    module = worker("github-issue-to-pr", tmp_path, monkeypatch)
    agent_conversation = importlib.import_module("agent_conversation")
    github_client = importlib.import_module("github_client")
    return module, agent_conversation, github_client


def _run(
    modules, monkeypatch, repository, run_root, isolated, state, created, *,
    attach=None,
):
    """One scan of one repository; record every conversation the run starts.

    `attach` replaces the Agent Server's answer for an existing conversation:
    by default none exists, so every delivery creates a new conversation.
    """
    worker_module, agent_conversation, github_client = modules
    monkeypatch.setenv("AGENT_SERVER_URL", "http://agent")
    monkeypatch.setenv("SESSION_API_KEY", "session")
    monkeypatch.setenv(
        "AUTOMATION_AGENT_PROFILE_ID", "11111111-1111-4111-8111-111111111111"
    )
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": "automation-1"})
    )
    monkeypatch.setenv("WORKSPACE_BASE", str(run_root))
    # The run's GitHub credential is already resolved in the environment, so
    # no secret fetch reaches out to the Agent Server.
    monkeypatch.setenv("FACTORY_GITHUB_DEVELOPER_TOKEN", "developer-token")
    # The automation service unpacks the bundle inside the run's workspace;
    # the scan writes its evidence directory beneath it.
    Path(run_root).mkdir(parents=True, exist_ok=True)

    def kv(key, method, value=None):
        if method == "GET":
            return state.get(key)
        state[key] = value
        return {"key": key, "value": value}

    monkeypatch.setattr(agent_conversation, "_kv_request", kv)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)

    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(run_root)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )

    if attach is None:
        missing = agent_conversation.httpx.HTTPStatusError(
            "missing",
            request=MagicMock(),
            response=MagicMock(status_code=404),
        )
        attach = MagicMock(side_effect=missing)
    monkeypatch.setattr(agent_conversation.RemoteConversation, "attach", attach)

    def create(ws, request, visualizer=None):
        conversation = MagicMock()
        conversation.id = request.conversation_id
        created.append(
            {
                "conversation_id": str(request.conversation_id),
                "working_dir": request.workspace.working_dir,
                "prompt": request.initial_message.content[0].text,
            }
        )
        return conversation

    monkeypatch.setattr(agent_conversation.RemoteConversation, "create", create)

    fake = FakeGitHub(repository)
    monkeypatch.setattr(github_client, "forgejo_request", fake.request)
    monkeypatch.setattr(github_client, "forgejo_paginate", fake.paginate)

    automation = worker_module.IssueToPR(
        github_token_secret="FACTORY_GITHUB_DEVELOPER_TOKEN",
        repository=repository,
        dispatcher=agent_conversation.AgentConversationDispatcher(
            isolated_workspaces=isolated
        ),
    )
    # The shipped entrypoint scans inside the dispatcher's context, which is
    # what connects its workspace and secret lookup for the run.
    with automation.dispatcher:
        automation.run()


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    """The unpacked bundle, loaded once; scans below reuse its modules."""
    # The bundle's github_client reads config.json from the process directory.
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"repos": [], "github_token_secret":
                                  "FACTORY_GITHUB_DEVELOPER_TOKEN"}))
    monkeypatch.chdir(tmp_path)
    return tmp_path, _bundle_modules(tmp_path, monkeypatch)


def test_simultaneous_issues_get_independent_workspaces(bundle, monkeypatch):
    """Three ready issues, two repositories, one scan: three directories.

    This is the collision the deployed 0.45.0 bundle produced - the same
    working directory for every conversation in the scan.
    """
    tmp_path, modules = bundle
    run_root = tmp_path / "runs" / "run-1"
    state, created = {}, []
    _run(modules, monkeypatch, "alpha/repo-a", run_root, True, state, created)
    _run(modules, monkeypatch, "beta/repo-b", run_root, True, state, created)

    assert len(created) == 3
    dirs = [entry["working_dir"] for entry in created]
    assert len(set(dirs)) == 3, "every conversation needs its own directory"
    base = str(run_root)
    for directory in dirs:
        assert directory != base, "no conversation may use the run workspace"
        assert directory.startswith(f"{base}/conversations/")


@pytest.mark.parametrize("revision", [None, {"number": 7, "head": {"sha": "revised"}}])
def test_developer_handoff_requests_configured_reviewers(bundle, revision):
    _, (module, _, _) = bundle
    run = object.__new__(module.IssueToPR)
    run.config = {"review_request_logins": ["reviewer-a", "reviewer-b"]}
    run.repository = "alpha/repo-a"
    run.token_name = "FORGEJO_DEVELOPER_TOKEN"
    run._workspace_instructions = lambda *args: "Use the repository checkout."
    prompt = run._prompt(
        ISSUES["alpha/repo-a"][0], "openhands/issue-13", "main", "base",
        revision=revision,
    )
    assert 'method: "add_reviewers"' in prompt
    assert 'reviewers: ["reviewer-a", "reviewer-b"]' in prompt
    assert "Do not use a review label." in prompt
    assert 'labels: ["openhands-review"]' not in prompt


def test_instruction_keeps_git_out_of_the_working_directory(bundle, monkeypatch):
    """Every prompt names the repo/ subdirectory and forbids the root."""
    tmp_path, modules = bundle
    state, created = {}, []
    _run(
        modules,
        monkeypatch,
        "alpha/repo-a",
        tmp_path / "runs" / "run-1",
        True,
        state,
        created,
    )

    assert created, "the scan must start conversations"
    for entry in created:
        prompt = entry["prompt"]
        assert "Do all Git work in a `repo/` subdirectory" in prompt
        assert "never in the working directory itself" in prompt
        assert "clone http://127.0.0.1:9/alpha/repo-a.git repo`" in prompt
        # The pre-fix instruction cloned into the shared directory itself.
        assert "alpha/repo-a.git .`" not in prompt


def test_pre_fix_entrypoint_reproduces_the_shared_directory(bundle, monkeypatch):
    """The same scan with isolation off hands every conversation one directory.

    This is the failure the repair removes: with the old dispatcher default,
    all conversations of one scan share the run's mutable working directory,
    which is what let three issues clobber each other's checkout.
    """
    tmp_path, modules = bundle
    run_root = tmp_path / "runs" / "run-1"
    state, created = {}, []
    _run(modules, monkeypatch, "alpha/repo-a", run_root, False, state, created)

    assert len(created) == 2
    dirs = {entry["working_dir"] for entry in created}
    assert dirs == {str(run_root)}, (
        "the pre-fix dispatcher must reproduce the shared-directory collision"
    )


def test_later_scan_with_a_different_run_root_resumes(bundle, monkeypatch):
    """A new run root does not relocate or duplicate an existing issue.

    The conversation id is keyed by automation and issue, not by the run, so
    a scan from a different run root attaches to the conversation the first
    scan created and sends no new creation request.
    """
    tmp_path, modules = bundle
    state, first = {}, []
    _run(
        modules,
        monkeypatch,
        "alpha/repo-a",
        tmp_path / "runs" / "run-1",
        True,
        state,
        first,
    )
    assert len(first) == 2

    # The Agent Server now has the conversations: attach succeeds.
    resumed = []

    class IdleConversation:
        def __init__(self, conversation_id):
            from openhands.sdk.conversation.state import (
                ConversationExecutionStatus,
            )

            self.id = conversation_id
            self.state = MagicMock()
            self.state.execution_status = ConversationExecutionStatus.IDLE

    def attach(workspace, conversation_id, visualizer=None):
        resumed.append(str(conversation_id))
        return IdleConversation(conversation_id)

    second = []
    _run(
        modules,
        monkeypatch,
        "alpha/repo-a",
        tmp_path / "runs" / "run-2",
        True,
        state,
        second,
        attach=attach,
    )

    assert second == [], "a resumed issue must not start a second conversation"
    assert sorted(resumed) == sorted(entry["conversation_id"] for entry in first)
    # The KV record still points at the original conversations, and the run
    # root of the second scan was never part of any conversation's identity.
    for entry in first:
        assert state[f"agent-conversation-{entry['conversation_id']}"]


def test_bundle_is_never_a_conversation_workspace(bundle, monkeypatch):
    """No prompt or workspace points a conversation at the automation bundle."""
    tmp_path, modules = bundle
    state, created = {}, []
    _run(
        modules,
        monkeypatch,
        "alpha/repo-a",
        tmp_path / "runs" / "run-1",
        True,
        state,
        created,
    )

    bundle_dir = str(tmp_path / "github-issue-to-pr")
    for entry in created:
        assert not entry["working_dir"].startswith(bundle_dir)
        assert bundle_dir not in entry["prompt"]


def test_changed_delivery_key_sends_a_genuine_new_turn(bundle, monkeypatch):
    """A second scan with a changed issue revision resumes with a new turn.

    The staging validator's resume check depends on the dispatcher sending a
    genuine new turn when the delivery key changes (the issue's `updated_at`
    bumped), not merely reporting the existing conversation. This pins that
    the changed delivery reaches `send_message` + `run` and reports
    `resumed`, so the validator can distinguish a real resume from a
    `deduplicated`/`in_progress` no-op.
    """
    tmp_path, modules = bundle
    worker_module, agent_conversation, github_client = modules
    state, first = {}, []
    _run(modules, monkeypatch, "alpha/repo-a", tmp_path / "runs" / "run-1",
         True, state, first)
    assert len(first) == 2

    turns = []

    class FinishedConversation:
        def __init__(self, conversation_id):
            from openhands.sdk.conversation.state import (
                ConversationExecutionStatus,
            )

            self.id = conversation_id
            self.state = MagicMock()
            self.state.execution_status = ConversationExecutionStatus.FINISHED

        def send_message(self, message):
            turns.append(str(self.id))

        def run(self, blocking=False):
            pass

        def update_secrets(self, secrets):
            pass

        def close(self):
            pass

    def attach(workspace, conversation_id, visualizer=None):
        return FinishedConversation(conversation_id)

    # Bump the delivery key: the second scan sees a changed `updated_at`, so
    # same_delivery is False and the conversation must get a new turn.
    bumped = {
        issue["number"]: {**issue, "updated_at": issue["updated_at"] + "-v2"}
        for issue in ISSUES["alpha/repo-a"]
    }
    original_issues = ISSUES["alpha/repo-a"]
    ISSUES["alpha/repo-a"] = [bumped[n] for n in sorted(bumped)]
    try:
        second = []
        _run(modules, monkeypatch, "alpha/repo-a", tmp_path / "runs" / "run-2",
             True, state, second, attach=attach)
    finally:
        ISSUES["alpha/repo-a"] = original_issues

    assert second == [], "a changed delivery must not create a new conversation"
    # A genuine new turn was sent for every existing conversation, once each.
    assert sorted(turns) == sorted(e["conversation_id"] for e in first)


def test_resume_of_a_running_conversation_reports_in_progress(bundle, monkeypatch):
    """A second scan while the first conversation runs is not new work.

    The dispatch contract reports `in_progress` for a live conversation
    already running the same delivery. This is NOT a genuine resume: no new
    turn ran, so the staging validator must reject an `in_progress` receipt
    as resume proof (see `test_validate_isolation.py`). The bundle contract
    pinned here is that the conversation is neither duplicated nor given a
    second concurrent turn.
    """
    tmp_path, modules = bundle
    worker_module, agent_conversation, github_client = modules
    state, first = {}, []
    _run(modules, monkeypatch, "alpha/repo-a", tmp_path / "runs" / "run-1",
         True, state, first)
    assert len(first) == 2

    running = []

    class RunningConversation:
        def __init__(self, conversation_id):
            from openhands.sdk.conversation.state import (
                ConversationExecutionStatus,
            )

            self.id = conversation_id
            self.state = MagicMock()
            self.state.execution_status = ConversationExecutionStatus.RUNNING

    def attach(workspace, conversation_id, visualizer=None):
        running.append(str(conversation_id))
        return RunningConversation(conversation_id)

    # The KV record from the first scan carries the same delivery key, so
    # the second scan sees the same delivery and a running conversation.
    second = []
    _run(modules, monkeypatch, "alpha/repo-a", tmp_path / "runs" / "run-2",
         True, state, second, attach=attach)

    assert second == [], "a running conversation must not get a second one"
    assert sorted(running) == sorted(e["conversation_id"] for e in first)


def test_failed_delivery_prints_failure_and_no_receipt(bundle, monkeypatch, capsys):
    """A delivery exception prints `Failed to submit` and yields no receipt.

    This is the output pattern the staging validator must reject: the scan
    still exits 0, so a validator that only checks the exit code - or that
    accepts an empty receipt list - would report success over a total
    delivery failure.
    """
    tmp_path, modules = bundle
    worker_module, agent_conversation, github_client = modules
    monkeypatch.setenv("AGENT_SERVER_URL", "http://agent")
    monkeypatch.setenv("SESSION_API_KEY", "session")
    monkeypatch.setenv(
        "AUTOMATION_AGENT_PROFILE_ID", "11111111-1111-4111-8111-111111111111"
    )
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": "automation-1"})
    )
    monkeypatch.setenv("FACTORY_GITHUB_DEVELOPER_TOKEN", "developer-token")
    run_root = tmp_path / "runs" / "run-1"
    monkeypatch.setenv("WORKSPACE_BASE", str(run_root))
    run_root.mkdir(parents=True, exist_ok=True)

    def broken_create(ws, request, visualizer=None):
        raise RuntimeError("agent server unreachable")

    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "create", broken_create
    )

    state = {}

    def kv(key, method, value=None):
        if method == "GET":
            return state.get(key)
        state[key] = value
        return {"key": key, "value": value}

    monkeypatch.setattr(agent_conversation, "_kv_request", kv)
    monkeypatch.setattr(agent_conversation, "_register_tools", lambda: None)

    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(run_root)
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(
        agent_conversation, "RemoteWorkspace", lambda **kwargs: workspace
    )
    missing = agent_conversation.httpx.HTTPStatusError(
        "missing",
        request=MagicMock(),
        response=MagicMock(status_code=404),
    )
    monkeypatch.setattr(
        agent_conversation.RemoteConversation, "attach",
        MagicMock(side_effect=missing),
    )
    fake = FakeGitHub("alpha/repo-a")
    monkeypatch.setattr(github_client, "forgejo_request", fake.request)
    monkeypatch.setattr(github_client, "forgejo_paginate", fake.paginate)

    automation = worker_module.IssueToPR(
        github_token_secret="FACTORY_GITHUB_DEVELOPER_TOKEN",
        repository="alpha/repo-a",
        dispatcher=agent_conversation.AgentConversationDispatcher(
            isolated_workspaces=True
        ),
    )
    with automation.dispatcher:
        automation.run()

    out = capsys.readouterr().out
    receipts = [line for line in out.splitlines() if line.startswith("{")]
    failures = [line for line in out.splitlines() if line.startswith("Failed to submit")]
    assert receipts == [], "a failed delivery must print no receipt"
    assert len(failures) == 2, "both issues' failures must be visible"


def test_revision_delivery_key_changes_with_each_changes_requested_review(bundle):
    """DEV-1: a revision of an unchanged head is re-delivered when a reviewer requests
    changes again; approvals and reviews of other heads do not change the key."""
    _tmp, modules = bundle
    worker_module = modules[0]
    key = worker_module.revision_delivery_key
    head = "355703d"
    assert key(head, []) == head
    first = [{"id": 1, "commit_id": head, "state": "COMMENTED", "body": "...\n🔄 CHANGES REQUESTED\nLLM profile: x"}]
    assert key(head, first) == f"{head}:cr:1"
    first[0]["user"] = {"login": "a"}
    second = first + [{"id": 2, "user": {"login": "b"}, "commit_id": head, "state": "CHANGES_REQUESTED", "body": "no"}]
    assert key(head, second) == f"{head}:cr:1,2"
    assert key(head, second) != key(head, first)
    # an approval, a review of another head, and a quoted verdict by the author do not count
    noise = second + [{"id": 3, "user": {"login": "c"}, "commit_id": head, "state": "APPROVED", "body": "ok"},
                      {"id": 4, "commit_id": "other", "state": "CHANGES_REQUESTED", "body": ""}]
    assert key(head, noise) == f"{head}:cr:1,2"


def test_revision_delivery_key_changes_with_a_re_added_trigger_label(bundle):
    """Re-adding the trigger label (a new label event id) retriggers an open PR."""
    _tmp, modules = bundle
    key = modules[0].revision_delivery_key
    head = "355703d"
    assert key(head, [], label_event_id=None) == head
    assert key(head, [], label_event_id="5") == f"{head}:label:5"
    assert key(head, [], label_event_id="6") != key(head, [], label_event_id="5")
    assert key("other", [], label_event_id="5") != key(head, [], label_event_id="5")


def test_revision_delivery_key_counts_latest_verdict_per_reviewer(bundle):
    _tmp, modules = bundle
    key = modules[0].revision_delivery_key
    head = "fccfc448"

    def review(rid, login, state, body="", commit=head):
        return {"id": rid, "user": {"login": login}, "commit_id": commit,
                "state": state, "body": body}

    cr = review(1, "a", "COMMENTED", "\U0001f504 CHANGES REQUESTED")
    approve = review(2, "a", "APPROVED")
    assert key(head, [cr]) == f"{head}:cr:1"
    # a later approval by the same reviewer replaces the request
    assert key(head, [cr, approve]) == head
    # a verdictless reply review neither restores nor drops a verdict
    reply = review(3, "a", "COMMENTED")
    assert key(head, [cr, reply]) == f"{head}:cr:1"
    assert key(head, [cr, approve, reply]) == head
    # another reviewer's approval does not replace this reviewer's request
    assert key(head, [cr, review(4, "b", "APPROVED")]) == f"{head}:cr:1"
    # reviews of other heads never count
    assert key(head, [review(5, "a", "CHANGES_REQUESTED", commit="old")]) == head


def test_revision_delivery_key_includes_unanswered_threads(bundle):
    _tmp, modules = bundle
    key = modules[0].revision_delivery_key
    head = "fccfc448"
    root = {"id": 10, "user": {"login": "r"}, "body": "fix", "in_reply_to_id": None}
    assert key(head, [], [root]) == f"{head}:th:10"
    own = {"id": 11, "user": {"login": "r"}, "body": "also", "in_reply_to_id": 10}
    assert key(head, [], [root, own]) == f"{head}:th:10"
    other = {"id": 12, "user": {"login": "dev"}, "body": "ok", "in_reply_to_id": 10}
    assert key(head, [], [root, other]) == head
    fixed = {"id": 13, "user": {"login": "r"}, "body": "Fixed in abc", "in_reply_to_id": 10}
    assert key(head, [], [root, fixed]) == head


def test_revision_delivery_key_not_approved_is_no_approval(bundle):
    _tmp, modules = bundle
    key = modules[0].revision_delivery_key
    head = "fccfc448"
    cr = {"id": 1, "user": {"login": "a"}, "commit_id": head, "state": "COMMENTED",
          "body": "CHANGES REQUESTED"}
    not_approved = {"id": 2, "user": {"login": "a"}, "commit_id": head,
                    "state": "COMMENTED", "body": "NOT APPROVED yet"}
    approved = {"id": 3, "user": {"login": "a"}, "commit_id": head,
                "state": "COMMENTED", "body": "APPROVED"}
    assert key(head, [cr, not_approved]) == f"{head}:cr:1"
    assert key(head, [cr, approved]) == head


def test_revision_delivery_key_reply_only_review_keeps_the_latest_verdict(bundle):
    _tmp, modules = bundle
    key = modules[0].revision_delivery_key
    head = "fccfc448"

    def review(rid, login, state, body=""):
        return {"id": rid, "user": {"login": login}, "commit_id": head,
                "state": state, "body": body}

    # reviewer a: changes requested, then a reply-only COMMENTED review
    assert key(head, [review(1, "a", "COMMENTED", "CHANGES REQUESTED"),
                      review(2, "a", "COMMENTED")]) == f"{head}:cr:1"
    # reviewer b: approved, then a reply-only review brings nothing back
    assert key(head, [review(3, "b", "COMMENTED", "CHANGES REQUESTED"),
                      review(4, "b", "APPROVED"),
                      review(5, "b", "COMMENTED")]) == head


class _FakeForgejoClient:
    """The shared client's `review_comments` over canned Forgejo payloads."""

    def __init__(self, module, pages):
        self.pages = pages
        self.gh_pages = self._gh_pages
        self.review_comments = module.GitHubRepository.review_comments.__get__(self)

    def _gh_pages(self, path):
        result = self.pages[path]
        if isinstance(result, Exception):
            raise result
        return result


def _forgejo_pages():
    def comment(cid, review, login, body, path="a.py", position=7):
        return {"id": cid, "pull_request_review_id": review, "path": path,
                "position": position, "original_position": 0,
                "user": {"login": login}, "body": body}

    return {
        "/pulls/9/reviews": [
            {"id": 100, "comments_count": 2},
            {"id": 101, "comments_count": 0},
            {"id": 102, "comments_count": 2},
        ],
        "/pulls/9/reviews/100/comments": [
            comment(10, 100, "rev", "fix this"),
            comment(11, 100, "rev", "other", path="b.py", position=3),
        ],
        "/pulls/9/reviews/102/comments": [
            comment(12, 102, "dev", "done"),
            comment(13, 102, "rev", "again", path="c.py", position=0),
        ],
    }


def test_forgejo_review_comments_thread_by_path_and_line(bundle):
    _tmp, modules = bundle
    module = modules[0]
    client = _FakeForgejoClient(module, _forgejo_pages())
    comments = client.review_comments(9)
    replies = {c["id"]: c["in_reply_to_id"] for c in comments}
    assert replies == {10: None, 11: None, 12: 10, 13: None}
    head = "h"
    # thread 10 was answered by another login; 11 and 13 are unanswered roots
    assert module.revision_delivery_key(head, [], comments) == f"{head}:th:11,13"


def test_forgejo_review_comments_read_failure_propagates(bundle):
    _tmp, modules = bundle
    pages = _forgejo_pages()
    pages["/pulls/9/reviews/102/comments"] = RuntimeError("503")
    client = _FakeForgejoClient(modules[0], pages)
    with pytest.raises(RuntimeError):
        client.review_comments(9)
