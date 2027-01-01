"""Issue status, triage's part (issue-status change, tasks 2.1-2.3), on a real Forgejo.

The shipped triage worker and its publisher run against a throwaway Forgejo
organisation repository that carries the five ``status/`` labels as exclusive
organisation labels (the ``org_repo`` fixture). Every label, comment, timeline
entry and edit is real Forgejo. Only the conversation boundary is a recorder:
it keeps, per issue, the delivery keys the worker sent and whether the last
conversation has ended, the two facts the worker reads from the dispatcher. No
model runs; where a scenario needs a published decision, the publisher is
called with a decision as the agent would hand it over, or (the ``guarded``
fixture) a stand-in for the model runs the publisher command the scan's prompt
gives it, as the agent does in the station's guarded mode.

``owner`` plays the operator (a person). ``dev`` is the triage station's
account. ``lead`` is configured as a factory account (another station).
"""

import http.server
import importlib
import json
import os
import shlex
import subprocess
import threading
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from github_automation_helpers import worker
from test_forgejo_e2e import (  # noqa: F401 - fixtures pytest finds by name
    DEV_TOKEN,
    OWNER_TOKEN,
    _as,
    _client,
    _commit,
    _label_names,
    _repository,
    forgejo,
    org_repo,
    server,
)

POLICY_FILE = ".github/workflows/issue-readiness-check.yml"


class _Conversations:
    """The conversation boundary only, per issue: the delivery keys sent and
    whether the last one's conversation has ended, as the dispatcher's KV
    record says. A key equal to the last one sent is deduplicated."""

    def __init__(self, agent=None):
        self.sent = {}
        self.ended = set()
        self.prompts = {}
        # What the conversation does with a new delivery: nothing, or (the
        # ``guarded`` fixture) the stand-in for the model.
        self.agent = agent

    @staticmethod
    def _number(subject):
        return int(subject.rsplit(":", 1)[1])

    def deliver(self, subject, delivery, prompt):
        keys = self.sent.setdefault(self._number(subject), [])
        if keys and keys[-1] == delivery:
            return {"disposition": "deduplicated", "conversation_id": "recorded"}
        keys.append(delivery)
        self.prompts.setdefault(self._number(subject), []).append(prompt)
        if self.agent is not None:
            self.agent(self._number(subject), prompt)
        return {"disposition": "created", "conversation_id": "recorded"}

    def delivery_sent(self, subject, delivery):
        return self.sent.get(self._number(subject), [None])[-1] == delivery

    def delivery_finished(self, subject, delivery):
        return self.delivery_sent(subject, delivery) and (
            (self._number(subject), delivery) in self.ended
        )

    def end(self, number):
        """The last conversation for this issue ended (publishing nothing)."""
        self.ended.add((number, self.sent[number][-1]))

    def count(self, number):
        return len(self.sent.get(number, []))


@pytest.fixture
def station(org_repo, tmp_path, monkeypatch, server):
    """The shipped triage bundle on the organisation repository, with a
    writer-only readiness policy it may grant ``status/ready`` under."""
    module = worker("github-issue-triage", tmp_path, monkeypatch)
    publication = importlib.import_module("triage_publication")
    triage = _repository(org_repo, cls=module.IssueTriage)
    _as(server, "owner", f"/repos/{org_repo.full}/collaborators/lead", "PUT",
        {"permission": "write"})
    for name in ("priority:low", "priority:medium", "priority:high"):
        triage.gh("POST", "/labels", {"name": name, "color": "#c5def5"})
    _commit(triage, POLICY_FILE, "name: readiness\n")
    sha = triage.gh("GET", f"/contents/{POLICY_FILE}")["sha"]
    triage.config = {
        **triage.config,
        "factory_accounts": ["lead"],
        "triage_readiness_policies": {
            org_repo.full: {"mode": "authorized-writers", "files": {POLICY_FILE: sha}}
        },
    }
    triage.dispatcher = _Conversations()

    def scan():
        triage.__dict__.pop("_label_ids", None)
        triage.run()

    def lead(path, body=None, method="POST"):
        return _as(server, "lead", f"/repos/{org_repo.full}{path}", method, body)

    def publish(number, decision):
        """Publish a decision through the trusted publisher, for the issue's
        current inputs, as an agent's turn would."""
        issue = triage.gh("GET", f"/issues/{number}")
        login = triage.api("GET", "/user")["login"]
        digest = publication.fingerprint(
            issue,
            triage.gh_pages(f"/issues/{number}/comments"),
            login,
            publication.readiness_transitions(triage, number, login),
            triage.config.get("triage_readiness_policies"),
            publication.prerequisite_states(triage, number),
            publication.completed_prerequisite_context(triage, number),
        )
        return publication.publish(triage, number, digest, decision)

    return SimpleNamespace(
        module=module, publication=publication, triage=triage,
        owner=_repository(org_repo, OWNER_TOKEN), repo=org_repo,
        conversations=triage.dispatcher, scan=scan, lead=lead, publish=publish,
    )


class _Proxy(http.server.BaseHTTPRequestHandler):
    """Passes every request to the throwaway Forgejo, except that it answers
    502, without passing them on, the next ``fail_comments`` comment POSTs and
    the first request each ``fail_when`` check (method, path, body) matches."""

    target = None
    fail_comments = 0
    fail_when = []

    def _failing(self, data):
        cls = type(self)
        path = self.path.split("?")[0]
        if self.command == "POST" and path.endswith("/comments") and cls.fail_comments:
            cls.fail_comments -= 1
            return True
        body = json.loads(data) if data else None
        for check in list(cls.fail_when):
            if check(self.command, path, body):
                cls.fail_when.remove(check)
                return True
        return False

    def _handle(self):
        cls = type(self)
        length = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(length) if length else None
        if self._failing(data):
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"message":"injected comment failure"}')
            return
        request = Request(cls.target + self.path, data=data, method=self.command, headers={
            k: v for k, v in self.headers.items() if k.lower() not in {"host", "content-length"}
        })
        try:
            with urlopen(request, timeout=30) as response:
                payload, status = response.read(), response.status
        except HTTPError as error:
            payload, status = error.read(), error.code
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _handle

    def log_message(self, *args):
        pass


@pytest.fixture
def guarded(station, tmp_path):
    """The station in guarded mode with a stand-in for the model.

    For an issue with a decision in ``decisions``, a new conversation runs the
    trusted publisher CLI exactly as the scan's prompt tells the agent to,
    reaching Forgejo through a proxy that can fail comment writes. Its exit
    codes are kept in ``runs``."""
    s = station
    proxy_class = type("Proxy", (_Proxy,), {"target": s.triage.forgejo_url, "fail_when": []})
    proxy = http.server.ThreadingHTTPServer(("127.0.0.1", 0), proxy_class)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    publisher = Path(s.module.__file__).parent / "triage_publication.py"
    config = tmp_path / "publisher.json"
    config.write_text(json.dumps({
        "repos": [s.repo.full],
        "forgejo_url": f"http://127.0.0.1:{proxy.server_address[1]}",
        "triage_readiness_policies": s.triage.config["triage_readiness_policies"],
    }))
    s.triage.config = {
        **s.triage.config,
        "triage_publisher_path": str(publisher),
        "triage_publisher_config_path": str(config),
        "triage_publisher_workspace": "shared-host",
    }
    decisions, runs = {}, []

    def agent(number, prompt):
        if number not in decisions:
            return
        decision = decisions[number]
        if callable(decision):
            decision = decision(prompt)
        command = shlex.split(
            prompt.split("Publication instructions: ", 1)[1].split("\n\n", 1)[0]
        )
        assert command[:2] == ["python3", str(publisher)]
        recommendation = tmp_path / f"recommendation-{number}.json"
        recommendation.write_text(json.dumps(decision))
        done = subprocess.run(
            [sys.executable, *command[1:], "--recommendation", str(recommendation)],
            capture_output=True, text=True, timeout=120,
        )
        runs.append((number, done.returncode, done.stderr))

    s.conversations.agent = agent
    try:
        yield SimpleNamespace(**vars(s), proxy=proxy_class, decisions=decisions, runs=runs)
    finally:
        proxy.shutdown()
        proxy.server_close()


def _issue(run, title, body="Human request"):
    return run.gh("POST", "/issues", {"title": title, "body": body})["number"]


def _depend(run, number, prerequisite, repository=None):
    """``run``'s account adds a Forgejo dependency: ``number`` is blocked by
    ``prerequisite`` (in ``repository``, default the same one)."""
    owner, name = (repository or run.repository).split("/")
    run.gh("POST", f"/issues/{number}/dependencies",
           {"owner": owner, "repo": name, "index": prerequisite})


def _comments(run, number):
    return [c["body"] for c in run.gh_pages(f"/issues/{number}/comments")]


def _ready():
    return {
        "decision": "ready", "priority": "low", "scope": "Preserve the API",
        "non_goals": "No new backend", "criteria": ["Saved settings still load"],
        "questions": [], "dependencies": [], "operator_blocker": None,
    }


def _decision_needed():
    return {
        "decision": "decision_needed", "priority": "low", "scope": "Retention",
        "non_goals": "No new backend", "criteria": [],
        "questions": ["Which retention limit?"], "dependencies": [],
        "operator_blocker": {"action": "Choose the retention limit", "owner": "@owner"},
    }


def _status_events(run, number):
    return sorted(
        (e["event"], e["label"]["name"], (e.get("actor") or {}).get("login"))
        for e in run.issue_events(number)
        if e.get("event") in {"labeled", "unlabeled"}
        and e["label"]["name"].startswith("status/")
    )


def test_new_issue_enters_triage_and_a_ready_decision_makes_it_ready(station):
    s = station
    number = _issue(s.owner, "Filed by a person")

    s.scan()
    assert _label_names(s.triage, number) == {"status/triage"}
    assert s.conversations.count(number) == 1

    s.publish(number, _ready())
    assert _label_names(s.triage, number) == {"status/ready", "priority:low"}
    body = s.triage.gh("GET", f"/issues/{number}")["body"]
    assert "Preserve the API" in body and "triage-complete:" in body
    # Each status was added in a call of its own, the second replacing the first.
    assert _status_events(s.triage, number) == [
        ("labeled", "status/ready", "dev"),
        ("labeled", "status/triage", "dev"),
        ("unlabeled", "status/triage", "dev"),
    ]

    # A decided, unchanged issue is not triaged again and keeps its labels.
    s.scan()
    s.scan()
    assert s.conversations.count(number) == 1
    assert _label_names(s.triage, number) == {"status/ready", "priority:low"}


def test_an_open_prerequisite_blocks_without_a_conversation_until_it_closes(station):
    s = station
    prerequisite = _issue(s.owner, "Prerequisite")
    waiting = _issue(s.owner, "Waits")
    s.owner.add_labels(waiting, ["status/triage"])
    _depend(s.owner, waiting, prerequisite)

    s.scan()
    assert _label_names(s.triage, waiting) == {"status/blocked"}
    assert s.conversations.count(waiting) == 0
    assert _label_names(s.triage, prerequisite) == {"status/triage"}
    s.scan()  # still blocked: no second write, no conversation
    assert s.conversations.count(waiting) == 0
    assert ("labeled", "status/blocked", "dev") in _status_events(s.triage, waiting)
    assert len([e for e in _status_events(s.triage, waiting) if e[1] == "status/blocked"]) == 1

    s.owner.gh("PATCH", f"/issues/{prerequisite}", {"state": "closed"})
    s.scan()
    assert s.conversations.count(waiting) == 1  # triaged like a status/triage issue
    s.publish(waiting, _ready())
    assert "status/ready" in _label_names(s.triage, waiting)


def test_a_ready_issue_whose_prerequisite_opens_is_blocked(station):
    s = station
    number = _issue(s.owner, "Decided")
    s.scan()
    s.publish(number, _ready())
    prerequisite = _issue(s.owner, "New prerequisite")
    # A person adds a dependency to a ready issue (forgejo-dependencies spec,
    # "A person adds a dependency to a ready issue").
    _depend(s.owner, number, prerequisite)
    s.scan()
    assert _label_names(s.triage, number) == {"status/blocked", "priority:low"}
    assert s.conversations.count(number) == 1


def test_an_issue_in_progress_is_left_alone(station):
    s = station
    number = _issue(s.owner, "Being built")
    s.owner.add_labels(number, ["status/in-progress"])

    s.scan()
    s.owner.gh("PATCH", f"/issues/{number}", {"body": "Human request, edited mid-work"})
    s.lead(f"/issues/{number}/comments", {"body": "Developer progress note"})
    s.scan()
    assert s.conversations.count(number) == 0
    assert _label_names(s.triage, number) == {"status/in-progress"}


def test_needs_decision_waits_for_a_person_not_a_factory_account(station):
    s = station
    number = _issue(s.owner, "Needs a limit")
    s.scan()
    s.publish(number, _decision_needed())
    assert _label_names(s.triage, number) == {"status/needs-decision", "priority:low"}
    [decision] = _comments(s.triage, number)
    assert "Which retention limit?" in decision and "Choose the retention limit" in decision

    # Another station's comment is not an answer.
    s.lead(f"/issues/{number}/comments", {"body": "Watchdog: still waiting"})
    s.scan()
    assert s.conversations.count(number) == 1

    # The operator's answer is: triage takes it up again and decides anew.
    s.owner.gh("POST", f"/issues/{number}/comments", {"body": "Keep 30 days."})
    s.scan()
    assert s.conversations.count(number) == 2
    s.publish(number, _ready())
    assert _label_names(s.triage, number) == {"status/ready", "priority:low"}


def test_a_developer_give_up_stays_parked_until_a_person_edits_the_issue(station):
    s = station
    number = _issue(s.owner, "Given up")
    # The developer (a factory account) hands the issue back, with no triage
    # marker anywhere on it.
    s.lead(f"/issues/{number}/comments", {"body": "The station has given up: tests"})
    s.lead(f"/issues/{number}/labels", {"labels": [s.triage.label_id("status/needs-decision")]})

    s.scan()
    s.lead(f"/issues/{number}/comments", {"body": "Follow-up from a station"})
    s.scan()
    assert s.conversations.count(number) == 0
    assert _label_names(s.triage, number) == {"status/needs-decision"}

    # Forgejo keeps no timeline entry for a body edit; it is read from the
    # issue's update time, so let the clock move past the last entry first.
    time.sleep(s.module.EDIT_SLACK_SECONDS + 2)
    s.owner.gh("PATCH", f"/issues/{number}", {"body": "Human request, clarified"})
    s.scan()
    assert s.conversations.count(number) == 1


def test_the_operator_sets_status_triage_to_ask_for_re_triage(station):
    s = station
    number = _issue(s.owner, "Re-triage me")
    s.scan()
    s.publish(number, _decision_needed())
    s.scan()
    assert s.conversations.count(number) == 1

    s.owner.add_labels(number, ["status/triage"])
    s.scan()
    assert s.conversations.count(number) == 2


def test_two_undecided_runs_hand_the_issue_over_once(station):
    s = station
    number = _issue(s.owner, "Undecidable")

    s.scan()
    s.scan()  # while the conversation runs, nothing more is sent
    assert s.conversations.count(number) == 1
    assert not s.conversations.sent[number][0].endswith(":undecided")
    s.conversations.end(number)
    s.scan()  # sent once more under the undecided key
    assert s.conversations.sent[number][1].endswith(":undecided")
    assert _label_names(s.triage, number) == {"status/triage"}
    s.conversations.end(number)
    s.scan()
    assert _label_names(s.triage, number) == {"status/needs-decision"}
    [handover] = _comments(s.triage, number)
    assert "Triage twice ended without a decision" in handover
    assert "AI agent (OpenHands)" in handover
    assert "triage-escalated" not in handover

    for _ in range(2):
        s.scan()
    assert s.conversations.count(number) == 2
    assert len(_comments(s.triage, number)) == 1

    # A person answers; triage tries twice more and hands it over once more.
    s.owner.gh("POST", f"/issues/{number}/comments", {"body": "Here is more detail."})
    s.scan()
    assert s.conversations.count(number) == 3
    assert not s.conversations.sent[number][2].endswith(":undecided")  # a fresh try
    s.conversations.end(number)
    s.scan()
    s.conversations.end(number)
    for _ in range(3):
        s.scan()
    assert s.conversations.count(number) == 4
    assert _label_names(s.triage, number) == {"status/needs-decision"}
    assert sum("Triage twice ended" in body for body in _comments(s.triage, number)) == 2


def test_the_publisher_leaves_an_issue_the_developer_took(station):
    s = station
    number = _issue(s.owner, "Taken")
    s.scan()
    s.lead(f"/issues/{number}/labels", {"labels": [s.triage.label_id("status/in-progress")]})
    with pytest.raises(ValueError, match="in progress"):
        s.publish(number, _decision_needed())
    assert _label_names(s.triage, number) == {"status/in-progress"}
    assert _comments(s.triage, number) == []


def test_developer_claim_does_not_change_a_stale_ready_delivery(station):
    s = station
    number = _issue(s.owner, "Claimed between triage reads")
    s.owner.add_labels(number, ["status/ready"])
    s.scan()
    assert s.conversations.count(number) == 1

    # Model the scan's earlier read. The developer then claims the issue, and
    # Forgejo records removing ready and adding in-progress as separate
    # timeline events. Their timestamps may cross a second boundary.
    stale = s.triage.gh("GET", f"/issues/{number}")
    login = s.triage.api("GET", "/user")["login"]
    comments = s.triage.gh_pages(f"/issues/{number}/comments")
    policy = s.triage.config.get("triage_readiness_policies")

    def digest(issue):
        return s.publication.fingerprint(
            issue,
            comments,
            login,
            s.publication.readiness_transitions(s.triage, number, login),
            policy,
            s.publication.prerequisite_states(s.triage, number),
            s.publication.completed_prerequisite_context(s.triage, number),
        )

    before_claim = digest(stale)
    # Remove ready, wait out the second, then add in-progress: two adjacent
    # events by one actor whose timestamps are guaranteed to differ.
    s.lead(f"/issues/{number}/labels/status%2Fready", method="DELETE")
    time.sleep(1.2)
    s.lead(
        f"/issues/{number}/labels",
        {"labels": [s.triage.label_id("status/in-progress")]},
    )
    events = s.triage.issue_events(number)
    removed = [e for e in events if e.get("event") == "unlabeled"
               and (e.get("label") or {}).get("name") == "status/ready"][-1]
    added = [e for e in events if e.get("event") == "labeled"
             and (e.get("label") or {}).get("name") == "status/in-progress"][-1]
    assert removed["actor"]["login"] == added["actor"]["login"]
    assert removed["created_at"][:19] != added["created_at"][:19]
    assert digest(stale) == before_claim

    # Re-submit the stale ready snapshot to exercise the deployed worker's
    # last ownership check as well as the stable delivery fingerprint.
    s.triage._submit(s.repo.full, stale, [stale])
    assert s.conversations.count(number) == 1
    assert _label_names(s.triage, number) == {"status/in-progress"}


# The triage scenarios of tests/test_forgejo_e2e.py, moved to the organisation
# repository and the statuses: a personal repository has no status labels.


def test_triage_marks_an_unprocessable_issue_and_clears_it_after_repair(station):
    """Issue #3 end to end: label + one comment + non-zero exit, then cleared.

    A duplicate repository label would show up as a second ``triage-error``
    label, which Forgejo (unlike GitHub) creates instead of answering 422.
    """
    s = station
    module, triage, publication = s.module, s.triage, s.publication
    good = _issue(s.owner, "Good")
    # One opening marker and no closing one: the managed section is ambiguous.
    broken = _issue(s.owner, "Broken", f"Human\n{publication.START}")

    def labels(number):
        return sorted(_label_names(triage, number))

    def error_comments(number):
        return [
            body for body in _comments(triage, number)
            if body.startswith(module.ERROR_COMMENT_PREFIX)
        ]

    def repo_labels():
        return [label["name"] for label in triage.gh_pages("/labels")]

    # 1. The failing scan exits non-zero, after the good issue was dispatched.
    with pytest.raises(RuntimeError, match=f"Triage failed for 1 issue.*#{broken}"):
        s.scan()
    assert s.conversations.count(good) == 1 and s.conversations.count(broken) == 0
    assert labels(broken) == ["status/triage", module.TRIAGE_ERROR_LABEL]
    [comment] = error_comments(broken)
    assert "Ambiguous managed markers" in comment
    assert labels(good) == ["status/triage"] and error_comments(good) == []

    # 2. A rescan with the same error adds no comment and no label of any kind.
    with pytest.raises(RuntimeError):
        s.scan()
    assert error_comments(broken) == [comment]
    assert repo_labels().count(module.TRIAGE_ERROR_LABEL) == 1

    # 3. The body is repaired and dispatched; publication is not observable
    # yet, so the failure signal stays.
    s.owner.gh("PATCH", f"/issues/{broken}", {"body": "Human request, repaired"})
    s.scan()
    assert s.conversations.count(broken) == 1
    assert module.TRIAGE_ERROR_LABEL in labels(broken)
    assert error_comments(broken) == [comment]

    # 4. A turn publishes a ready decision; the next scan sees its completion
    # marker and removes the label and the worker's own comment.
    s.publish(broken, _ready())
    s.scan()  # exits zero: nothing raised
    assert labels(broken) == ["priority:low", "status/ready"]
    assert error_comments(broken) == []
    assert s.conversations.count(broken) == 1 and s.conversations.count(good) == 1
    assert repo_labels().count(module.TRIAGE_ERROR_LABEL) == 1

    # 5. Failing again after a clear marks it again without a second label.
    s.owner.gh("PATCH", f"/issues/{broken}", {"body": f"Human\n{publication.START}"})
    with pytest.raises(RuntimeError):
        s.scan()
    assert labels(broken) == ["priority:low", "status/ready", module.TRIAGE_ERROR_LABEL]
    assert len(error_comments(broken)) == 1
    assert repo_labels().count(module.TRIAGE_ERROR_LABEL) == 1


def test_triage_submits_an_issue_whose_timeline_page_holds_a_null(
    station, monkeypatch, capsys
):
    """Extensions issue 84: openhands-factory issue 107 has a null timeline
    entry, which made every triage scan fail it with "'NoneType' object has no
    attribute 'get'". A real Forgejo answers the timeline here; the null is
    injected into that page at the HTTP layer, since a plain issue's timeline
    never holds one on demand."""
    s = station
    number = _issue(s.owner, "Long-running tracking issue", "Human request\n\nTracking.")
    for n in range(12):
        s.triage.gh("POST", f"/issues/{number}/comments", {"body": f"update {n}"})
    s.owner.add_labels(number, ["status/ready"])

    client = _client()
    real = client.forgejo_request
    injected = []

    def with_null(token, method, path, *args, **kwargs):
        data, headers = real(token, method, path, *args, **kwargs)
        if path.endswith(f"/issues/{number}/timeline") and isinstance(data, list) and data:
            injected.append(path)
            data = [data[0], None, *data[1:]]
        return data, headers

    monkeypatch.setattr(client, "forgejo_request", with_null)
    login = s.triage.api("GET", "/user")["login"]
    transitions = s.module.readiness_transitions(s.triage, number, login)
    assert [t[1] for t in transitions] == ["labeled"]
    assert injected

    s.scan()  # a failed submit would raise RuntimeError here
    assert "Failed to submit" not in capsys.readouterr().out
    assert s.conversations.count(number) == 1
    assert _label_names(s.triage, number) == {"status/ready"}


def _operator_comments(run, number):
    return [
        c for c in run.gh_pages(f"/issues/{number}/comments")
        if "Operator action required" in (c.get("body") or "")
    ]


def _blocked_on(action):
    return {**_decision_needed(), "operator_blocker": action}


def test_triage_operator_blocker_notifies_once_and_waits_in_needs_decision(station):
    """Issue 22: notification, idempotency, change, clearing - with the
    issue's status, not a flag, saying it waits for the operator."""
    s = station
    number = _issue(s.owner, "Retention", "Pick a limit")
    blocker = {"action": "Choose retention limit", "owner": "@maintainer"}

    # A low-priority operator decision moves it to needs-decision and posts one
    # notification.
    assert s.publish(number, _blocked_on(blocker))["writes"] > 0
    assert _label_names(s.triage, number) == {"status/needs-decision", "priority:low"}
    [first] = _operator_comments(s.triage, number)
    assert "Choose retention limit" in first["body"] and "@maintainer" in first["body"]
    assert s.triage.gh("GET", f"/issues/{number}")["html_url"] in first["body"]

    # An unchanged rerun writes nothing and leaves the same comment.
    assert s.publish(number, _blocked_on(blocker))["writes"] == 0
    assert [c["id"] for c in _operator_comments(s.triage, number)] == [first["id"]]

    # A changed action is surfaced once: a new comment replaces the old one.
    changed = {"action": "Approve data retention", "owner": "@maintainer"}
    s.publish(number, _blocked_on(changed))
    [second] = _operator_comments(s.triage, number)
    assert second["id"] != first["id"] and "Approve data retention" in second["body"]
    assert s.publish(number, _blocked_on(changed))["writes"] == 0

    # Resolution: the action goes from the comment, the status stays.
    s.publish(number, _blocked_on(None))
    assert _operator_comments(s.triage, number) == []
    assert _label_names(s.triage, number) == {"status/needs-decision", "priority:low"}


def test_triage_leaves_the_needs_operator_flag_and_station_prerequisites_alone(station):
    s = station
    # A station-resolvable prerequisite has no blocker: no notification.
    plain = _issue(s.owner, "Prerequisite", "Wait")
    s.publish(plain, _blocked_on(None))
    assert _operator_comments(s.triage, plain) == []
    assert "needs-operator" not in _label_names(s.triage, plain)

    # A flag someone else set survives every decision triage publishes.
    number = _issue(s.owner, "Access", "Needs a grant")
    s.owner.add_labels(number, ["needs-operator"])
    s.publish(number, _blocked_on({"action": "Grant access", "owner": "@operator"}))
    assert _label_names(s.triage, number) == {
        "needs-operator", "status/needs-decision", "priority:low",
    }
    s.publish(number, _ready())
    assert _label_names(s.triage, number) == {"needs-operator", "status/ready", "priority:low"}


def test_triage_retries_after_a_failed_notification_with_exactly_one_comment(
    station, monkeypatch
):
    s = station
    run = s.triage
    number = _issue(s.owner, "Retry", "Body")
    blocker = _blocked_on({"action": "Choose retention limit", "owner": "@maintainer"})

    # The first notification POST fails before Forgejo applies it.
    real_gh = run.gh
    failures = []

    def failing_gh(method, path, body=None):
        if method == "POST" and path.endswith("/comments") and not failures:
            failures.append(path)
            raise HTTPError(path, 502, "injected delivery failure", {}, None)
        return real_gh(method, path, body)

    monkeypatch.setattr(run, "gh", failing_gh)
    with pytest.raises(HTTPError):
        s.publish(number, blocker)
    assert failures and _operator_comments(run, number) == []

    # The retry delivers exactly one notification, and a further run adds none.
    monkeypatch.setattr(run, "gh", real_gh)
    s.publish(number, blocker)
    assert len(_operator_comments(run, number)) == 1
    assert s.publish(number, blocker)["writes"] == 0
    assert len(_operator_comments(run, number)) == 1


def test_triage_publisher_exits_nonzero_on_a_403_and_the_next_scan_retries(
    station, tmp_path
):
    """Issue #49: the real publisher CLI, whose writes get a 403 rate-limit answer.

    A small proxy in front of the throwaway Forgejo passes reads through and
    answers every write 403, the way an exhausted allowance does."""
    import http.server
    import threading
    from urllib.request import Request

    s = station
    triage = s.triage
    target = triage.forgejo_url

    class Proxy(http.server.BaseHTTPRequestHandler):
        def _handle(self):
            if self.command != "GET":
                self.send_response(403)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"message":"API rate limit exceeded"}')
                return
            request = Request(target + self.path, headers={
                k: v for k, v in self.headers.items() if k.lower() != "host"
            })
            try:
                with urlopen(request, timeout=30) as response:
                    payload, status = response.read(), response.status
            except HTTPError as error:
                payload, status = error.read(), error.code
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _handle

        def log_message(self, *args):
            pass

    number = _issue(s.owner, "Rate limited")
    s.scan()
    assert _label_names(triage, number) == {"status/triage"}
    proxy = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    try:
        issue = triage.gh("GET", f"/issues/{number}")
        login = triage.api("GET", "/user")["login"]
        digest = s.module.fingerprint(
            issue, [], login,
            s.module.readiness_transitions(triage, number, login),
            triage.config.get("triage_readiness_policies"),
            s.module.prerequisite_states(triage, number),
            s.module.completed_prerequisite_context(triage, number),
        )
        config = tmp_path / "publisher.json"
        config.write_text(json.dumps({
            "repos": [s.repo.full],
            "forgejo_url": f"http://127.0.0.1:{proxy.server_address[1]}",
            "triage_readiness_policies": triage.config["triage_readiness_policies"],
        }))
        recommendation = tmp_path / "recommendation.json"
        recommendation.write_text(json.dumps(_ready()))
        scripts = Path(__file__).resolve().parents[1] / "skills"
        done = subprocess.run(
            [sys.executable, str(scripts / "github-issue-triage/scripts/triage_publication.py"),
             "--config", str(config), "--repository", s.repo.full, "--number", str(number),
             "--expected", digest, "--recommendation", str(recommendation),
             "--github-token-secret", DEV_TOKEN],
            env={
                **os.environ,
                "PYTHONPATH": os.pathsep.join(
                    [str(scripts / "github/scripts"), str(scripts / "github-issue-triage/scripts")]
                ),
            },
            capture_output=True, text=True, timeout=120,
        )
    finally:
        proxy.shutdown()
        proxy.server_close()
    assert done.returncode == 1, done.stdout + done.stderr
    assert "403" in done.stderr and os.environ[DEV_TOKEN] not in done.stderr
    # Nothing was published: no block, no completion receipt, no new label.
    after = triage.gh("GET", f"/issues/{number}")
    assert after["body"] == "Human request"
    assert _label_names(triage, number) == {"status/triage"}

    # The conversation ended without publishing, so the next scan retries it.
    s.conversations.end(number)
    s.scan()
    assert s.conversations.count(number) == 2
    assert s.conversations.sent[number][1].endswith(":undecided")


# A station never leaves an issue in status/needs-decision without the
# questions or the hand-over notice: that status waits for a person, so the
# operator would never see what was asked.


def test_a_decision_comment_that_failed_is_published_by_the_next_scan(guarded):
    g = guarded
    number = _issue(g.owner, "Needs a limit")
    g.decisions[number] = _decision_needed()

    g.proxy.fail_comments = 1
    g.scan()  # the agent's turn: its decision comment write fails
    [(_, code, stderr)] = g.runs
    assert code == 1 and "502" in stderr
    assert _label_names(g.triage, number) == {"status/triage"}
    assert _comments(g.triage, number) == []

    g.conversations.end(number)
    g.scan()  # sent again; this turn publishes
    assert g.conversations.count(number) == 2 and g.runs[-1][1] == 0
    assert _label_names(g.triage, number) == {"status/needs-decision", "priority:low"}
    [comment] = _comments(g.triage, number)
    assert "Which retention limit?" in comment and "triage-complete:" in comment

    for _ in range(2):
        g.scan()
    assert g.conversations.count(number) == 2
    assert len(_comments(g.triage, number)) == 1


def test_a_hand_over_whose_notice_or_status_failed_is_finished_by_the_next_scan(
    station, monkeypatch
):
    s = station
    real_gh = s.triage.gh

    def failing(match):
        failures = []

        def gh(method, path, body=None):
            if not failures and match(method, path, body):
                failures.append(path)
                raise HTTPError(path, 502, "injected failure", {}, None)
            return real_gh(method, path, body)

        return gh, failures

    def undecided_twice(number):
        s.scan()
        s.conversations.end(number)
        s.scan()
        s.conversations.end(number)

    def handovers(number):
        return [b for b in _comments(s.triage, number) if "Triage twice ended" in b]

    # The notice fails: the status stays as it was, so nothing is parked.
    notice = _issue(s.owner, "Undecidable, notice fails")
    undecided_twice(notice)
    gh, failures = failing(lambda m, path, body: m == "POST" and path.endswith("/comments")
                           and "Triage twice ended" in (body or {}).get("body", ""))
    monkeypatch.setattr(s.triage, "gh", gh)
    with pytest.raises(RuntimeError, match=f"#{notice}"):
        s.scan()
    assert failures
    assert "status/needs-decision" not in _label_names(s.triage, notice)
    assert handovers(notice) == []
    monkeypatch.setattr(s.triage, "gh", real_gh)
    s.scan()
    assert _label_names(s.triage, notice) == {"status/needs-decision"}
    assert len(handovers(notice)) == 1
    assert s.module.TRIAGE_ERROR_LABEL not in _label_names(s.triage, notice)

    # The status fails after the notice: the next scan adds only the status.
    status = _issue(s.owner, "Undecidable, status fails")
    undecided_twice(status)
    gh, failures = failing(lambda m, path, body: m == "POST"
                           and path == f"/issues/{status}/labels"
                           and body == {"labels": [s.triage.label_id("status/needs-decision")]})
    monkeypatch.setattr(s.triage, "gh", gh)
    with pytest.raises(RuntimeError, match=f"#{status}"):
        s.scan()
    assert failures and len(handovers(status)) == 1
    monkeypatch.setattr(s.triage, "gh", real_gh)
    s.scan()
    s.scan()
    assert "status/needs-decision" in _label_names(s.triage, status)
    assert len(handovers(status)) == 1
    assert s.conversations.count(status) == 2


def test_needs_decision_set_by_the_operator_waits_for_a_person(station):
    s = station
    number = _issue(s.owner, "Parked by the operator")
    s.scan()
    s.owner.add_labels(number, ["status/needs-decision"])
    for _ in range(2):
        s.scan()
    assert s.conversations.count(number) == 1
    assert _label_names(s.triage, number) == {"status/needs-decision"}
    assert _comments(s.triage, number) == []

    s.owner.gh("POST", f"/issues/{number}/comments", {"body": "Go with the first option."})
    s.scan()
    assert s.conversations.count(number) == 2


# A ready issue that triage now finds needs a decision: readiness goes first
# (to status/triage, still triage's), then the comment, then
# status/needs-decision. Whichever write fails, the developer never sees the
# issue as ready meanwhile, and the next ordinary scan finishes it with
# exactly one comment.


def _label_write(g, number, name):
    label = g.triage.label_id(name)
    return lambda method, path, body: (
        method == "POST" and path.endswith(f"/issues/{number}/labels")
        and body == {"labels": [label]}
    )


def _operator_ready(g, title):
    number = _issue(g.owner, title)
    g.owner.add_labels(number, ["status/ready"])
    g.decisions[number] = _decision_needed()
    return number


def _finished_with_one_comment(g, number, conversations):
    assert _label_names(g.triage, number) == {"status/needs-decision", "priority:low"}
    [comment] = _comments(g.triage, number)
    assert "Which retention limit?" in comment and "triage-complete:" in comment
    for _ in range(2):
        g.scan()
    assert g.conversations.count(number) == conversations
    assert len(_comments(g.triage, number)) == 1


def test_a_ready_issue_whose_revocation_failed_is_retried(guarded):
    g = guarded
    number = _operator_ready(g, "Ready, revocation fails")
    g.proxy.fail_when.append(_label_write(g, number, "status/triage"))
    g.scan()
    assert g.runs[-1][1] == 1 and not g.proxy.fail_when
    assert _label_names(g.triage, number) == {"status/ready"}  # nothing changed
    assert _comments(g.triage, number) == []

    g.conversations.end(number)
    g.scan()
    assert g.runs[-1][1] == 0
    _finished_with_one_comment(g, number, 2)


def test_a_ready_issue_whose_decision_comment_failed_is_retried_from_triage(guarded):
    g = guarded
    number = _operator_ready(g, "Ready, comment fails")
    issue = g.triage.gh("GET", f"/issues/{number}")
    login = g.triage.api("GET", "/user")["login"]

    def digest():
        current = g.triage.gh("GET", f"/issues/{number}")
        return g.publication.fingerprint(
            current, g.triage.gh_pages(f"/issues/{number}/comments"), login,
            g.publication.readiness_transitions(g.triage, number, login),
            g.triage.config.get("triage_readiness_policies"),
            g.publication.prerequisite_states(g.triage, number),
            g.publication.completed_prerequisite_context(g.triage, number),
        )

    before = digest()
    assert issue["labels"][0]["name"] == "status/ready"
    g.proxy.fail_comments = 1
    g.scan()
    assert g.runs[-1][1] == 1
    # Readiness is off and triage holds the issue; its own write is no input.
    assert _label_names(g.triage, number) == {"status/triage"}
    assert _comments(g.triage, number) == []
    assert digest() == before

    g.conversations.end(number)
    g.scan()
    assert g.runs[-1][1] == 0
    _finished_with_one_comment(g, number, 2)


def test_a_ready_issue_whose_needs_decision_write_failed_gets_no_second_comment(guarded):
    g = guarded
    number = _operator_ready(g, "Ready, needs-decision fails")
    g.proxy.fail_when.append(_label_write(g, number, "status/needs-decision"))
    g.scan()
    assert g.runs[-1][1] == 1 and not g.proxy.fail_when
    assert _label_names(g.triage, number) == {"status/triage"}
    assert len(_comments(g.triage, number)) == 1

    g.conversations.end(number)
    g.scan()
    assert g.runs[-1][1] == 0
    _finished_with_one_comment(g, number, 2)


def test_a_guarded_publication_writes_a_cross_repository_dependency(guarded, server):
    """Task 2.2 (forgejo-dependencies): the real publisher CLI, run as the
    scan's prompt tells the agent, parks an issue on an open issue in another
    repository. The dependency is written as a Forgejo dependency, the body
    and comment carry no ``Depends on:`` line, the next scan blocks the issue,
    and once the prerequisite closes triage looks at it again exactly once."""
    g = guarded
    org = g.repo.org
    _as(server, "owner", f"/orgs/{org}/repos", "POST", {
        "name": "lib", "auto_init": True, "default_branch": "main", "private": True,
    })
    lib = _repository(SimpleNamespace(full=f"{org}/lib", config=g.repo.config), OWNER_TOKEN)
    prerequisite = _issue(lib, "Library change")
    number = _issue(g.owner, "Needs the library change")
    g.decisions[number] = {
        **_decision_needed(),
        "questions": [f"Re-triage once {org}/lib#{prerequisite} closes."],
        "dependencies": [f"{org}/lib#{prerequisite}"],
        "operator_blocker": None,
    }

    g.scan()
    assert g.runs == [(number, 0, "")]
    entries = g.triage.prerequisites(number)
    assert [(e["repository"]["full_name"], e["number"], e["state"]) for e in entries] == [
        (f"{org}/lib", prerequisite, "open")
    ]
    added = [e for e in g.triage.issue_events(number) if e["event"] == "add_dependency"]
    assert [e["actor"]["login"] for e in added] == ["dev"]
    body = g.triage.gh("GET", f"/issues/{number}")["body"]
    comments = _comments(g.triage, number)
    assert "Depends on" not in body and not any("Depends on" in c for c in comments)
    assert any(f"{org}/lib#{prerequisite}" in c for c in comments)

    # Blocked, with no conversation, on this scan and the next.
    g.scan()
    assert "status/blocked" in _label_names(g.triage, number)
    g.scan()
    assert g.conversations.count(number) == 1

    # The prerequisite closes: one more conversation, then none.
    lib.gh("PATCH", f"/issues/{prerequisite}", {"state": "closed"})
    g.decisions[number] = _ready()
    g.scan()
    assert g.conversations.count(number) == 2
    assert "status/ready" in _label_names(g.triage, number)
    g.scan()
    g.scan()
    assert g.conversations.count(number) == 2
    # The closed dependency is still listed: triage removed nothing.
    assert [e["state"] for e in g.triage.prerequisites(number)] == ["closed"]


def test_closed_prerequisite_decisions_resolve_questions_on_the_dependent_issue(guarded):
    g = guarded
    first = _issue(g.owner, "First prerequisite", "Deliver the compatibility layer")
    second = _issue(g.owner, "Second prerequisite", "Choose a storage format")
    number = _issue(g.owner, "Uses both prerequisites")
    _depend(g.owner, number, first)
    _depend(g.owner, number, second)

    g.scan()
    assert _label_names(g.triage, number) == {"status/blocked"}
    assert g.conversations.count(number) == 0

    g.owner.gh("POST", f"/issues/{first}/comments", {
        "body": "The compatibility layer will preserve the existing API."
    })
    g.owner.gh("POST", f"/issues/{second}/comments", {
        "body": "Decision: use SQLite; this resolves the storage choice."
    })
    for prerequisite in (first, second):
        g.owner.gh("PATCH", f"/issues/{prerequisite}", {"state": "closed"})

    def decide_from_completed_prerequisites(prompt):
        # This is the fixture's tripwire: it fails during delivery if triage
        # did not read both completed decisions before recommending readiness.
        assert "The compatibility layer will preserve the existing API." in prompt
        assert "Decision: use SQLite; this resolves the storage choice." in prompt
        assert '"state": "closed"' in prompt
        return _ready()

    g.decisions[number] = decide_from_completed_prerequisites
    g.scan()
    assert g.runs[-1][1] == 0
    assert _label_names(g.triage, number) == {"status/ready", "priority:low"}
    assert g.conversations.count(number) == 1


def test_closed_prerequisites_do_not_hide_a_separate_unresolved_decision(guarded):
    g = guarded
    prerequisite = _issue(g.owner, "Completed prerequisite")
    number = _issue(g.owner, "Still needs a retention choice")
    _depend(g.owner, number, prerequisite)
    g.scan()
    g.owner.gh("POST", f"/issues/{prerequisite}/comments", {
        "body": "The API migration is complete."
    })
    g.owner.gh("PATCH", f"/issues/{prerequisite}", {"state": "closed"})
    g.decisions[number] = _decision_needed()

    g.scan()
    assert g.runs[-1][1] == 0
    assert _label_names(g.triage, number) == {"status/needs-decision", "priority:low"}
    assert "Which retention limit?" in "\n".join(_comments(g.triage, number))


def _parked(prerequisite, operator_blocker=None):
    return {
        "decision": "decision_needed", "priority": "low", "scope": "Retention",
        "non_goals": "No new backend", "criteria": [],
        "questions": [f"Re-triage once #{prerequisite} closes"],
        "dependencies": [prerequisite], "operator_blocker": operator_blocker,
    }


def test_a_prerequisite_alone_publishes_no_status(station):
    # Decision 160 (task 6.1's run 4c179bee): parking showed status/needs-decision for a
    # minute between two scans, with no question for a person.
    s = station
    prerequisite = _issue(s.owner, "Prerequisite")
    number = _issue(s.owner, "Waits for it")

    s.scan()
    assert _label_names(s.triage, number) == {"status/triage"}
    s.publish(number, _parked(prerequisite))
    assert _label_names(s.triage, number) == {"status/triage", "priority:low"}
    assert [e["number"] for e in s.triage.prerequisites(number)] == [prerequisite]
    assert any(f"#{prerequisite}" in body for body in _comments(s.triage, number))

    s.scan()
    assert _label_names(s.triage, number) == {"status/blocked", "priority:low"}
    assert not [e for e in _status_events(s.triage, number) if e[1] == "status/needs-decision"]


def test_a_prerequisite_and_a_question_for_a_person_show_needs_decision(station):
    # Decision 161: a person's question is not hidden behind the prerequisite, and the
    # scan leaves status/needs-decision alone while the person has not answered.
    s = station
    prerequisite = _issue(s.owner, "Prerequisite")
    number = _issue(s.owner, "Waits for it and for a person")

    s.scan()
    s.publish(number, _parked(prerequisite, {"action": "Choose the retention limit",
                                             "owner": "@owner"}))
    assert _label_names(s.triage, number) == {"status/needs-decision", "priority:low"}
    s.scan()
    s.scan()
    assert _label_names(s.triage, number) == {"status/needs-decision", "priority:low"}
    assert s.conversations.count(number) == 1

    # The person answers: the prerequisite is still open, so the scan parks it.
    s.owner.gh("POST", f"/issues/{number}/comments", {"body": "Thirty days."})
    s.scan()
    assert _label_names(s.triage, number) == {"status/blocked", "priority:low"}
    assert s.conversations.count(number) == 1


def test_a_ready_issue_parked_goes_straight_to_blocked(station):
    # gpt-sol's review of decision 160: parking an issue in status/ready went through
    # status/triage. Readiness must still be revoked before anything else is written, so
    # the publisher sets the scan's own answer, status/blocked, and nothing in between.
    s = station
    number = _issue(s.owner, "Decided, then parked")
    s.scan()
    s.publish(number, _ready())
    assert "status/ready" in _label_names(s.triage, number)
    before = len(_status_events(s.triage, number))
    prerequisite = _issue(s.owner, "New prerequisite")

    s.publish(number, _parked(prerequisite))
    assert _label_names(s.triage, number) == {"status/blocked", "priority:low"}
    s.scan()
    assert _label_names(s.triage, number) == {"status/blocked", "priority:low"}
    after = [e for e in s.triage.issue_events(number)
             if e.get("event") in {"labeled", "unlabeled"}
             and e["label"]["name"].startswith("status/")][before:]
    assert sorted((e["event"], e["label"]["name"]) for e in after) == [
        ("labeled", "status/blocked"), ("unlabeled", "status/ready")], after


def test_an_already_recorded_prerequisite_publishes_no_status(station):
    # gpt-sol's review of decision 160: the publisher's "parked" test also covers a
    # prerequisite the issue already lists, which it does not write again.
    s = station
    prerequisite = _issue(s.owner, "Prerequisite")
    number = _issue(s.owner, "Already waits for it")
    s.scan()
    assert _label_names(s.triage, number) == {"status/triage"}
    _depend(s.owner, number, prerequisite)
    dependency_ref = _client().dependency_ref

    def dependency_events():
        # Forgejo embeds the current issue, including its mutable updated_at.
        return [
            (event["id"], dependency_ref(event["dependent_issue"]))
            for event in s.triage.issue_events(number)
            if event["event"] == "add_dependency"
        ]

    added = dependency_events()
    assert len(added) == 1
    assert added[0][1] == f"{s.triage.repository}#{prerequisite}"

    result = s.publish(number, _parked(prerequisite))
    assert result["prerequisites_added"] == []
    assert dependency_events() == added
    assert _label_names(s.triage, number) == {"status/triage", "priority:low"}
    assert not [e for e in _status_events(s.triage, number) if e[1] == "status/needs-decision"]
