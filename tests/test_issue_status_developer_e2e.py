"""End to end: the developer station claims `status/ready` issues on a real Forgejo.

Openspec change `issue-status`, tasks 3.1 and 3.2. Every label, comment,
timeline event, branch, pull request and commit status here is real, on the
throwaway Forgejo that ``tests/test_forgejo_e2e.py`` starts (its ``org_repo``
holds the five `status/` labels as exclusive organisation labels). The
station and the dispatcher's ``deliver()`` are the shipped code. Only the two
boundaries a conversation needs are stood in for, as the dispatcher's own
isolation tests do (``tests/test_github_issue_to_pr_isolation.py``): the Agent
Server (a conversation is a record with a status; nothing runs) and the
automation service's key-value store (a dict). No test here touches a real
Agent Server.
"""

import json
import time
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.error import HTTPError
from uuid import NAMESPACE_URL, uuid5

from github_automation_helpers import worker
from test_forgejo_e2e import (  # noqa: F401 - pytest fixtures and the module's skip
    DEV_TOKEN,
    OWNER_TOKEN,
    _as,
    _commit,
    _label_names,
    _open_pull,
    _repository,
    _until,
    forgejo,
    org_repo,
    pytestmark,
    server,
)

LEAD_TOKEN = "FORGEJO_E2E_LEAD_TOKEN"
AUTOMATION_ID = "automation-developer-e2e"
PROFILE_ID = "11111111-1111-4111-8111-111111111111"
READY, IN_PROGRESS, NEEDS_DECISION = (
    "status/ready", "status/in-progress", "status/needs-decision",
)


class _Conversation:
    """What `RemoteConversation.attach` hands back: the recorded status."""

    def __init__(self, module, conversation_id, status, sent):
        self.id = conversation_id
        self.state = SimpleNamespace(
            execution_status=module.ConversationExecutionStatus(status)
        )
        self.sent = sent

    def update_secrets(self, _secrets):
        pass

    def send_message(self, message):
        self.sent.append((self.id, message))

    def run(self, blocking=False):
        pass

    def close(self):
        pass


class AgentServer:
    """The Agent Server boundary: conversations by id, with a status."""

    def __init__(self, module, monkeypatch):
        self.module = module
        self.status = {}
        self.created = []
        self.sent = []  # turns sent to existing conversations
        monkeypatch.setattr(module.RemoteConversation, "attach", self.attach)
        monkeypatch.setattr(module.RemoteConversation, "create", self.create)
        monkeypatch.setattr(
            module.AgentConversationDispatcher, "_agent_server_get",
            lambda _dispatcher, path: self.get(path),
        )

    def attach(self, _workspace, conversation_id, visualizer=None):
        cid = str(conversation_id)
        if cid not in self.status:
            raise self.module.httpx.HTTPStatusError(
                "missing", request=MagicMock(), response=MagicMock(status_code=404)
            )
        return _Conversation(self.module, cid, self.status[cid], self.sent)

    def create(self, _workspace, request, visualizer=None):
        cid = str(request.conversation_id)
        self.status[cid] = "running"
        self.created.append(cid)
        return MagicMock()

    def get(self, path):
        cid = path.rsplit("/", 1)[-1]
        if path.startswith("/api/conversations/") and cid in self.status:
            return {"execution_status": self.status[cid]}
        raise HTTPError(path, 404, "missing", {}, None)


def _setup(org_repo, tmp_path, monkeypatch):
    """The developer bundle, its Agent Server and key-value boundaries, and an
    owner client that plays triage and the operator."""
    monkeypatch.chdir(tmp_path)  # no stray config.json sets a cap
    module = worker("github-issue-to-pr", tmp_path, monkeypatch)
    ac = module.agent_conversation
    for name in (
        "MAX_IN_FLIGHT", "AUTOMATION_KV_TOKEN", "AUTOMATION_API_URL",
        "REVIEW_COORDINATION_AUTOMATION_ID", "REVIEW_COORDINATION_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENT_SERVER_URL", "http://agent-server.invalid")
    monkeypatch.setenv("SESSION_API_KEY", "session")
    monkeypatch.setenv("AUTOMATION_AGENT_PROFILE_ID", PROFILE_ID)
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": AUTOMATION_ID})
    )
    store = {}

    def kv(key, method, value=None):
        if method == "GET":
            return store.get(key)
        if method == "DELETE":
            store.pop(key, None)
            return {}
        store[key] = value
        return {"key": key}

    monkeypatch.setattr(ac, "_kv_request", kv)
    monkeypatch.setattr(ac, "_register_tools", lambda: None)
    workspace = MagicMock()
    workspace.__enter__.return_value = workspace
    workspace.working_dir = str(tmp_path / "workspace")
    workspace.get_secrets.return_value = {}
    monkeypatch.setattr(ac, "RemoteWorkspace", lambda **kwargs: workspace)
    agent = AgentServer(ac, monkeypatch)
    owner = _repository(org_repo, token=OWNER_TOKEN)
    return SimpleNamespace(
        module=module, ac=ac, kv=store, agent=agent, workspace=workspace,
        owner=owner, org_repo=org_repo,
    )


def _station(env, token=DEV_TOKEN):
    """A freshly started developer station: a new process's objects over the
    same Forgejo, Agent Server and key-value store."""
    dispatcher = env.ac.AgentConversationDispatcher(
        isolated_workspaces=True, usage_limit_hold=True
    )
    return env.module.IssueToPR(
        env.org_repo.config, github_token_secret=token,
        repository=env.org_repo.full, dispatcher=dispatcher,
    )


def _scan(station):
    with station.dispatcher:
        station.run()


def _ready_issue(env, title="Feature"):
    """An issue triage moved to `status/ready`, and that event's id."""
    number = env.owner.gh("POST", "/issues", {"title": title, "body": "b"})["number"]
    env.owner.add_labels(number, [READY])
    return number, _ready_event_id(env, number)


def _ready_event_id(env, number):
    return [
        e["id"] for e in env.owner.issue_events(number)
        if e.get("event") == "labeled" and e["label"]["name"] == READY
    ][-1]


def _statuses(env, number):
    return {n for n in _label_names(env.owner, number) if n.startswith("status/")}


def _record(env, station, number):
    """The dispatcher's delivery record for the issue's subject, or None."""
    repo_id = env.owner.gh("GET", "")["id"]
    subject = f"{repo_id}:issue:{number}"
    cid = uuid5(NAMESPACE_URL, f"{AUTOMATION_ID}:{subject}")
    return env.kv.get(f"agent-conversation-{cid}"), subject, cid


def test_a_ready_issue_starts_once_and_keeps_its_ready_key_in_progress(
    org_repo, tmp_path, monkeypatch
):
    env = _setup(org_repo, tmp_path, monkeypatch)
    number, ready_event = _ready_issue(env)
    station = _station(env)

    _scan(station)

    # One conversation, keyed to the ready event, then the status write.
    assert len(env.agent.created) == 1
    record, _, _ = _record(env, station, number)
    assert record["delivery"] == f"{number}:label:{ready_event}"
    assert _statuses(env, number) == {IN_PROGRESS}
    # The ready event stays in the timeline after the move, so the in-progress
    # issue still finds it and keys every later scan to it.
    issue = env.owner.gh("GET", f"/issues/{number}")
    assert station._trigger_label_event_id(issue) == str(ready_event)

    # Later scans while it runs: the same key, no second conversation, no
    # further status write.
    events_before = len(env.owner.issue_events(number))
    for _ in range(2):
        _scan(_station(env))
    assert len(env.agent.created) == 1
    assert _record(env, station, number)[0]["delivery"] == f"{number}:label:{ready_event}"
    assert _statuses(env, number) == {IN_PROGRESS}
    assert len(env.owner.issue_events(number)) == events_before


def test_a_deferred_start_leaves_ready_and_the_next_scan_starts_it(
    org_repo, tmp_path, monkeypatch
):
    env = _setup(org_repo, tmp_path, monkeypatch)
    number, _ = _ready_issue(env)
    # No free slot: the cap is one and another conversation is running.
    monkeypatch.setenv("MAX_IN_FLIGHT", "1")
    env.agent.status["busy"] = "running"
    env.kv[f"agent-conversation-index-{AUTOMATION_ID}"] = {"conversations": ["busy"]}
    station = _station(env)

    _scan(station)

    assert env.agent.created == []
    assert _record(env, station, number)[0] is None
    assert _statuses(env, number) == {READY}

    env.agent.status["busy"] = "finished"
    _scan(_station(env))
    assert len(env.agent.created) == 1
    assert _statuses(env, number) == {IN_PROGRESS}


def test_a_usage_limit_leaves_ready_and_the_next_scan_starts_it(
    org_repo, tmp_path, monkeypatch
):
    env = _setup(org_repo, tmp_path, monkeypatch)
    number, _ = _ready_issue(env)
    # The profile's model allowance is used up for another hour.
    limit_key = f"agent-usage-limit-{PROFILE_ID}"
    env.kv[limit_key] = {"until": time.time() + 3600}
    station = _station(env)

    _scan(station)

    assert env.agent.created == []
    assert _record(env, station, number)[0] is None
    assert _statuses(env, number) == {READY}

    del env.kv[limit_key]
    _scan(_station(env))
    assert len(env.agent.created) == 1
    assert _statuses(env, number) == {IN_PROGRESS}


def test_a_blocked_checkout_recovery_leaves_ready_and_starts_nothing(
    org_repo, tmp_path, monkeypatch
):
    """The operator sets `status/ready` again on a given-up issue whose pull
    request a review failed; the saved checkout is gone and recovery cannot be
    coordinated, so `deliver()` reports `blocked`."""
    env = _setup(org_repo, tmp_path, monkeypatch)
    dev = _repository(org_repo)
    number = env.owner.gh("POST", "/issues", {"title": "Revise", "body": "b"})["number"]
    branch = f"openhands/issue-{number}"
    head = _commit(dev, "feature.txt", "feature\n", new_branch=branch)
    pull = _open_pull(dev, branch, f"[#{number}] Revise")
    _until(lambda: dev.gh("GET", f"/pulls/{pull['number']}")["mergeable"] is True)
    dev.gh("POST", f"/statuses/{head}", {
        "context": "software-factory/review", "state": "failure",
    })
    env.owner.add_labels(number, [READY])
    station = _station(env)
    # The earlier, given-up conversation for this issue: its record names an
    # older delivery, and its working directory is gone.
    _, subject, cid = _record(env, station, number)
    old = str(uuid.uuid4())
    env.agent.status[old] = "finished"
    env.kv[f"agent-conversation-{cid}"] = {
        "subject": subject, "conversation_id": old,
        "delivery": f"{number}:label:0", "head": "", "given_up": True,
    }
    env.workspace.execute_command.return_value = SimpleNamespace(exit_code=1)

    _scan(station)

    assert env.agent.created == []
    assert _statuses(env, number) == {READY}
    comments = env.owner.gh("GET", f"/issues/{number}/comments")
    assert any(
        "Saved developer checkout recovery is blocked" in c["body"] for c in comments
    )
    assert env.kv[f"agent-conversation-{cid}"]["conversation_id"] == old


def test_a_failed_status_write_is_made_by_the_next_scan_without_a_second_start(
    org_repo, server, tmp_path, monkeypatch, capsys
):
    """The first scan runs as an account Forgejo lets read but not write
    labels: the conversation starts and the status write is refused."""
    env = _setup(org_repo, tmp_path, monkeypatch)
    team = _as(server, "owner", f"/orgs/{org_repo.org}/teams", "POST", {
        "name": "readers", "permission": "read", "includes_all_repositories": True,
        "units": ["repo.code", "repo.issues", "repo.pulls"],
    })
    _as(server, "owner", f"/teams/{team['id']}/members/lead", "PUT")
    monkeypatch.setenv(LEAD_TOKEN, server.tokens["lead"])
    number, ready_event = _ready_issue(env)

    _scan(_station(env, token=LEAD_TOKEN))

    assert len(env.agent.created) == 1
    out = capsys.readouterr().out
    assert f"Failed to submit {org_repo.full} issue #{number}" in out
    assert "403" in out
    assert _statuses(env, number) == {READY}

    _scan(_station(env))

    # `deliver()` knew the key: no second conversation; the status is written.
    assert len(env.agent.created) == 1
    assert _record(env, None, number)[0]["delivery"] == f"{number}:label:{ready_event}"
    assert _statuses(env, number) == {IN_PROGRESS}


def test_a_restart_between_the_start_and_the_status_write(
    org_repo, tmp_path, monkeypatch
):
    """The station started the conversation for the ready event and stopped
    before writing the status: the same `deliver()` call it makes, and no more."""
    env = _setup(org_repo, tmp_path, monkeypatch)
    number, ready_event = _ready_issue(env)
    stopped = _station(env)
    _, subject, _ = _record(env, stopped, number)
    with stopped.dispatcher:
        result = stopped.dispatcher.deliver(
            subject=subject, delivery=f"{number}:label:{ready_event}", prompt="work",
        )
    assert result["disposition"] == "created"
    assert _statuses(env, number) == {READY}

    _scan(_station(env))

    assert len(env.agent.created) == 1
    assert _statuses(env, number) == {IN_PROGRESS}


def test_the_developer_starts_nothing_for_other_statuses(
    org_repo, tmp_path, monkeypatch
):
    env = _setup(org_repo, tmp_path, monkeypatch)
    numbers = {}
    for status in ("status/triage", "status/needs-decision", "status/blocked", None):
        number = env.owner.gh("POST", "/issues", {"title": f"{status}", "body": "b"})["number"]
        if status:
            env.owner.add_labels(number, [status])
        numbers[number] = status

    _scan(_station(env))

    assert env.agent.created == []
    for number, status in numbers.items():
        assert _statuses(env, number) == ({status} if status else set())


def test_an_in_progress_issue_asks_and_resumes_without_a_status_change(
    org_repo, server, tmp_path, monkeypatch
):
    env = _setup(org_repo, tmp_path, monkeypatch)
    dev = _repository(org_repo)
    number, ready_event = _ready_issue(env)
    _scan(_station(env))
    assert _statuses(env, number) == {IN_PROGRESS}
    [first] = env.agent.created
    # The developer pushes its branch, asks, and its turn ends.
    _commit(dev, "partial.txt", "partial\n", new_branch=f"openhands/issue-{number}")
    dev.comment(number, "I need an API key.")
    dev.add_labels(number, ["needs-operator"])
    env.agent.status[first] = "idle"

    _scan(_station(env))
    record = _record(env, None, number)[0]
    assert record["delivery"] == f"{number}:label:{ready_event}"  # held

    # A person answers: one resumed turn on the same conversation, keyed to
    # the same ready event; the status stays and only the developer (by its
    # prompt) removes `needs-operator`.
    _as(server, "owner", f"/repos/{org_repo.full}/issues/{number}/comments", "POST",
        {"body": "The key is in the vault."})
    _scan(_station(env))
    record = _record(env, None, number)[0]
    assert record["delivery"].startswith(f"{number}:label:{ready_event}:answer:")
    assert env.agent.created == [first]
    assert _label_names(env.owner, number) == {IN_PROGRESS, "needs-operator"}


def test_a_give_up_hands_the_issue_back_and_a_new_ready_restarts_it(
    org_repo, tmp_path, monkeypatch
):
    env = _setup(org_repo, tmp_path, monkeypatch)
    number, ready_event = _ready_issue(env)
    _scan(_station(env))
    env.owner.add_labels(number, ["needs-operator"])
    # The conversation finishes with no branch and no pull request, twice:
    # recreated once, then given up on.
    for _ in range(2):
        for cid in env.agent.status:
            env.agent.status[cid] = "finished"
        _scan(_station(env))
    assert len(env.agent.created) == 2

    # The notice names the failure, the issue is `status/needs-decision`, and
    # the flag is still there.
    comments = env.owner.gh("GET", f"/issues/{number}/comments")
    [notice] = [c for c in comments if c["body"].startswith("The station has given up")]
    assert "finished without a branch or pull request" in notice["body"]
    assert f"Set `{READY}` to try again." in notice["body"]
    assert _label_names(env.owner, number) == {NEEDS_DECISION, "needs-operator"}

    # Parked: later scans start nothing.
    _scan(_station(env))
    assert len(env.agent.created) == 2

    # The operator sets `status/ready`: a new ready event, a new start.
    env.owner.add_labels(number, [READY])
    restart = _ready_event_id(env, number)
    assert restart != ready_event
    _scan(_station(env))
    assert len(env.agent.created) == 3
    assert _record(env, None, number)[0]["delivery"] == f"{number}:label:{restart}"
    assert _label_names(env.owner, number) == {IN_PROGRESS, "needs-operator"}


def test_a_migrated_in_progress_issue_keeps_its_ready_for_dev_key(
    org_repo, tmp_path, monkeypatch
):
    """The migration moves an issue whose developer is working straight to
    `status/in-progress`: it has no `status/ready` event, so its key stays
    its old `ready-for-dev` event, and the deploy starts no extra turn."""
    env = _setup(org_repo, tmp_path, monkeypatch)
    env.owner.gh("POST", "/labels", {"name": "ready-for-dev", "color": "#0e8a16"})
    number = env.owner.gh("POST", "/issues", {"title": "Old", "body": "b"})["number"]
    env.owner.add_labels(number, ["ready-for-dev"])
    [legacy] = [
        e["id"] for e in env.owner.issue_events(number)
        if e.get("event") == "labeled" and e["label"]["name"] == "ready-for-dev"
    ]
    # The old station started it under the key it built from that event.
    old = _station(env)
    _, subject, _ = _record(env, old, number)
    with old.dispatcher:
        assert old.dispatcher.deliver(
            subject=subject, delivery=f"{number}:label:{legacy}", prompt="work",
        )["disposition"] == "created"
    # The migration: the old label goes, the status comes.
    env.owner.remove_label(number, "ready-for-dev")
    env.owner.add_labels(number, [IN_PROGRESS])
    # An issue that only ever had `ready-for-dev` and no status is not work.
    other = env.owner.gh("POST", "/issues", {"title": "Old, unmoved", "body": "b"})["number"]
    env.owner.add_labels(other, ["ready-for-dev"])

    _scan(_station(env))
    assert _record(env, None, number)[0]["delivery"] == f"{number}:label:{legacy}"

    # A comment, edited, and an edited body change nothing either.
    comment = env.owner.comment(number, "A note.")
    env.owner.gh("PATCH", f"/issues/comments/{comment['id']}", {"body": "A longer note."})
    env.owner.gh("PATCH", f"/issues/{number}", {"body": "b, edited"})
    _scan(_station(env))

    assert _record(env, None, number)[0]["delivery"] == f"{number}:label:{legacy}"
    assert len(env.agent.created) == 1 and env.agent.sent == []
    assert _label_names(env.owner, number) == {IN_PROGRESS}
    assert _label_names(env.owner, other) == {"ready-for-dev"}


def test_a_ready_issue_with_its_delivery_pull_request_open_moves_to_in_progress(
    org_repo, tmp_path, monkeypatch
):
    """The developer's conversation opened the pull request before the status
    write was made: the scan writes it and starts nothing. A pull request on
    the same kind of branch opened by another account is not the developer's."""
    env = _setup(org_repo, tmp_path, monkeypatch)
    dev = _repository(org_repo)
    mine, _ = _ready_issue(env, "Delivered")
    branch = f"openhands/issue-{mine}"
    _commit(dev, "mine.txt", "mine\n", new_branch=branch)
    pull = _open_pull(dev, branch, f"[#{mine}] Delivered")
    theirs, _ = _ready_issue(env, "Someone else's branch")
    other_branch = f"openhands/issue-{theirs}"
    _commit(env.owner, "theirs.txt", "theirs\n", new_branch=other_branch)
    other = _open_pull(env.owner, other_branch, "Not the developer's")
    for number in (pull["number"], other["number"]):
        _until(lambda n=number: dev.gh("GET", f"/pulls/{n}")["mergeable"] is not None)

    _scan(_station(env))

    assert _statuses(env, mine) == {IN_PROGRESS}
    assert _statuses(env, theirs) == {READY}
    assert env.agent.created == [] and env.agent.sent == []
    assert _record(env, None, mine)[0] is None


def test_a_restart_of_a_given_up_issue_with_its_pull_request_open(
    org_repo, tmp_path, monkeypatch
):
    """The operator sets `status/ready` on an issue the station gave up on
    after its delivery pull request opened, with the checks green and nothing
    to revise: the scan delivers one turn keyed to the new ready event on the
    existing pull request, then writes `status/in-progress`."""
    env = _setup(org_repo, tmp_path, monkeypatch)
    dev = _repository(org_repo)
    number, _ = _ready_issue(env, "Restart")
    _scan(_station(env))
    [conversation] = env.agent.created
    # The conversation pushes its branch and opens the pull request; the
    # checks pass.
    branch = f"openhands/issue-{number}"
    head = _commit(dev, "work.txt", "work\n", new_branch=branch)
    pull = _open_pull(dev, branch, f"[#{number}] Restart")
    _until(lambda: dev.gh("GET", f"/pulls/{pull['number']}")["mergeable"] is True)
    for context in ("software-factory/tests", "software-factory/review"):
        dev.gh("POST", f"/statuses/{head}", {"context": context, "state": "success"})
    # Then the station gives up on it, as `_submit` does once `deliver()`
    # returns `give_up`: the notice, the terminal record, the status.
    station = _station(env)
    issue = env.owner.gh("GET", f"/issues/{number}")
    station._post_give_up_notice(issue, "an unrecoverable conversation error")
    record, _, cid = _record(env, station, number)
    env.kv[f"agent-conversation-{cid}"] = {**record, "recreated": True, "given_up": True}
    station._give_up(issue, branch, "an unrecoverable conversation error")
    env.agent.status[conversation] = "finished"
    assert _statuses(env, number) == {NEEDS_DECISION}
    _scan(_station(env))
    assert env.agent.sent == []

    # The operator restarts it. The saved checkout is still there.
    env.owner.add_labels(number, [READY])
    restart = _ready_event_id(env, number)
    env.workspace.execute_command.return_value = SimpleNamespace(exit_code=0)
    _scan(_station(env))

    assert _record(env, None, number)[0]["delivery"] == f"{number}:{head}:label:{restart}"
    assert env.agent.created == [conversation]
    [(to, turn)] = env.agent.sent
    assert to == conversation and f"Revise existing PR #{pull['number']}" in turn
    assert _statuses(env, number) == {IN_PROGRESS}

    # The next scan delivers nothing new.
    _scan(_station(env))
    assert len(env.agent.sent) == 1 and env.agent.created == [conversation]
    assert _record(env, None, number)[0]["delivery"] == f"{number}:{head}:label:{restart}"
    assert _statuses(env, number) == {IN_PROGRESS}
