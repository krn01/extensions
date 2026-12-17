"""Exercise shipped triage parsing, rendering, guards and delivery contracts."""

import copy
import importlib
import json
import re
import sys
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.parse import unquote

import pytest
import github_client
from github_automation_helpers import worker

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/github-issue-triage/scripts"


@pytest.fixture
def triage(tmp_path, monkeypatch):
    # Until the parent updates the bundle manifest, load the same source helper.
    monkeypatch.syspath_prepend(str(SCRIPTS))
    monkeypatch.delitem(sys.modules, "triage_publication", raising=False)
    module = worker("github-issue-triage", tmp_path, monkeypatch)
    publication = importlib.import_module("triage_publication")
    run = object.__new__(module.IssueTriage)
    run.repository = "owner/repo"
    run.config = {}
    run.token_name = "GITHUB_PERSONAL_ACCESS_TOKEN"
    run.dispatcher = Mock()  # Conversation service transport boundary.
    run.dispatcher.deliver.return_value = {
        "disposition": "created",
        "conversation_id": "test",
    }
    run.api = lambda *args: {"login": "triage-bot"}
    run.gh = lambda *args: {"id": 9876}
    run.gh_pages = lambda *args: []
    run.dependencies_complete = lambda issue: True
    return module, publication, run


def issue():
    return {
        "number": 7,
        "title": "Improve behavior",
        "body": "Human request",
        "state": "open",
        "labels": [],
    }


def ready(deps=()):
    return {
        "decision": "ready",
        "priority": "low",
        "scope": "Preserve API",
        "non_goals": "No new backend",
        "criteria": ["Saved settings still load"],
        "questions": [],
        "dependencies": list(deps),
        "operator_blocker": None,
    }


def decision(deps=()):
    return {
        **ready(deps),
        "decision": "decision_needed",
        "criteria": [],
        "questions": ["Which retention limit?"],
    }


def test_delivery_and_prompt(triage):
    _, _, run = triage
    run.open_issues = lambda: [{**issue(), "number": 2}, {**issue(), "number": 1}]
    run.run()
    calls = run.dispatcher.deliver.call_args_list
    assert [c.kwargs["subject"] for c in calls] == ["9876:issue:1", "9876:issue:2"]
    prompt = calls[0].kwargs["prompt"]
    for text in (
        "do not implement code",
        "custom-codereview-guide.md",
        "affected version",
        "software-agent-sdk",
        "current decisions override stale",
        "ask only unanswered questions",
        "Issue readiness is separate",
        "Legacy direct mode",
        "Direct publication",
    ):
        assert text in prompt


def test_event_scope_and_failure_isolation(triage, monkeypatch):
    _, _, run = triage
    run.open_issues = lambda: [{**issue(), "number": 1}, {**issue(), "number": 2}]
    run.dispatcher.deliver.side_effect = [
        RuntimeError("offline"),
        {"disposition": "created", "conversation_id": "2"},
    ]
    run.run()
    assert run.dispatcher.deliver.call_count == 2
    run.dispatcher.deliver.reset_mock(side_effect=True)
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD",
        '{"event":{"payload":{"repository":{"full_name":"owner/repo"},"issue":{"number":2}}}}',
    )
    run.run()
    assert run.dispatcher.deliver.call_args.kwargs["subject"] == "9876:issue:2"


def test_self_owned_output_no_loop_human_marker_not_ignored(triage):
    _, p, run = triage
    i = issue()
    digest = p.fingerprint(i, [], "triage-bot")
    i["body"], _ = p.render(i["body"], ready(), digest)
    run.open_issues = lambda: [i]
    run.run()
    run.dispatcher.deliver.assert_not_called()
    human = {
        "id": 8,
        "user": {"login": "human"},
        "body": f"No, revise scope. <!-- triage-source:{digest} -->",
    }
    run.gh_pages = lambda path: [human]
    run.run()
    assert "No, revise scope" in run.dispatcher.deliver.call_args.kwargs["prompt"]


@pytest.mark.parametrize(
    "body",
    [
        "<!-- openhands-ai-triage:start -->",
        "<!-- openhands-ai-triage:end -->",
        "<!-- openhands-ai-triage:end --><!-- openhands-ai-triage:start -->",
        "<!-- openhands-ai-triage:start --><!-- openhands-ai-triage:start --><!-- openhands-ai-triage:end -->",
    ],
)
def test_ambiguous_markers_fail_closed(triage, body):
    _, p, _ = triage
    with pytest.raises(ValueError):
        p.render(body, ready(), "a" * 64)


def test_render_preserves_outside_bytes_and_is_idempotent(triage):
    _, p, _ = triage
    before, after = "Human  \n\n", "\n\nHuman conclusion  \n"
    original = before + p.START + "stale" + p.END + after
    body, comment = p.render(original, ready(), "a" * 64)
    assert body.startswith(before) and body.endswith(after) and comment is None
    assert p.render(body, ready(), "a" * 64)[0] == body
    removed, comment = p.render(body, decision(), "a" * 64)
    assert removed == before + after
    assert "Acceptance Criteria" not in comment
    assert "on behalf of" in comment


@pytest.mark.parametrize(
    "changes",
    [
        {"decision": "other"},
        {"criteria": []},
        {"questions": ["already answered"]},
        {"scope": ""},
        {"non_goals": "<!-- spoof -->"},
        {"criteria": [3]},
        {"extra": True},
        {"dependencies": [0]},
        {"dependencies": [-1]},
        {"dependencies": ["28"]},
        {"dependencies": "28"},
        {"dependencies": [True]},
    ],
)
def test_parser_rejects_invalid_recommendations(triage, changes):
    _, p, _ = triage
    with pytest.raises(ValueError):
        p.parse_recommendation({**ready(), **changes})


def test_parser_dedupes_and_keeps_order_of_dependencies(triage):
    _, p, _ = triage
    r = p.parse_recommendation({**ready(), "dependencies": [28, 31, 28]})
    assert r["dependencies"] == [28, 31]


class GitHubTransport:
    """In-memory HTTP boundary; all triage algorithms above are real."""

    repository = "owner/repo"

    def __init__(self):
        self.config = {}
        self.issue = issue()
        self.comments = []
        self.writes = []
        self.permission = "write"
        self.sha = "a" * 40
        self.reads = 0
        self.change_on_read = None
        self.dependencies = {}
        self._completed_dependencies = {}
        self.timeline = []
        self.next_comment_id = 100
        self.permissions = {}

    def api(self, *args):
        return {"login": "triage-bot"}

    def gh_pages(self, path):
        if path.endswith("/comments"):
            return copy.deepcopy(self.comments)
        if path.endswith("/timeline"):
            return copy.deepcopy(self.timeline)
        return []

    def completed_dependency(self, number):
        """Real PR-aware contract, fed by this transport's dependency stubs."""
        return github_client.GitHubRepository.completed_dependency(self, number)

    def gh(self, method, path, body=None):
        if method == "GET":
            if path == "":
                return {"id": 9876}
            if path.startswith("/contents/"):
                return {"sha": self.sha}
            if path.endswith("/permission"):
                if path.startswith("/collaborators/"):
                    username = unquote(path.split("/collaborators/")[1].split("/")[0])
                    default = self.permission if username == "triage-bot" else "read"
                    return {"permission": self.permissions.get(username, default)}
                return {"permission": self.permission}
            if path in self.dependencies:
                return copy.deepcopy(self.dependencies[path])
            if re.fullmatch(r"/issues/\d+", path) and (
                path.rsplit("/", 1)[1] != str(self.issue.get("number"))
            ):
                # A non-primary issue number with no stub is a missing dependency.
                raise HTTPError(path, 404, "Not Found", {}, None)
            self.reads += 1
            if self.reads == self.change_on_read:
                self.issue["body"] += " Human changed scope"
            return copy.deepcopy(self.issue)
        self.writes.append((method, path, body))
        if path == "/issues/7" and method == "PATCH":
            self.issue.update(body)
        elif path == "/issues/7/labels":
            self.issue["labels"] += [{"name": name} for name in body["labels"]]
            self.timeline.extend(
                {
                    "event": "labeled",
                    "label": {"name": name},
                    "actor": {"login": "triage-bot"},
                }
                for name in body["labels"]
            )
        elif "/labels/" in path and method == "DELETE":
            label_name = unquote(path.split("/labels/")[1])
            self.issue["labels"] = [
                l
                for l in self.issue["labels"]
                if l["name"] != label_name
            ]
            self.timeline.append(
                {
                    "event": "unlabeled",
                    "label": {"name": label_name},
                    "actor": {"login": "triage-bot"},
                }
            )
        elif path == "/issues/7/comments":
            self.comments.append(
                {
                    "id": self.next_comment_id,
                    "user": {"login": "triage-bot"},
                    **body,
                }
            )
            self.next_comment_id += 1
        elif path.startswith("/issues/comments/"):
            number = int(path.rsplit("/", 1)[1])
            if method == "DELETE":
                self.comments = [c for c in self.comments if c["id"] != number]
            else:
                next(c for c in self.comments if c["id"] == number).update(body)
        return {}


def test_publish_ready_policy_and_noop(triage):
    _, p, _ = triage
    transport = GitHubTransport()
    transport.config = {
        "triage_readiness_policies": {
            "owner/repo": {
                "mode": "authorized-writers",
                "files": {".github/workflows/issue-readiness-check.yml": transport.sha},
            }
        }
    }
    digest = p.fingerprint(
        transport.issue,
        [],
        "triage-bot",
        policy=transport.config.get("triage_readiness_policies"),
    )
    assert p.publish(transport, 7, digest, ready())["readiness_policy_allowed"]
    assert {l["name"] for l in transport.issue["labels"]} == {
        "ready-for-dev",
        "priority:low",
    }
    assert p.publish(transport, 7, digest, ready())["writes"] == 0


def test_operator_blocker_notification_is_idempotent_and_clears_owned_label(triage):
    _, p, _ = triage
    t = GitHubTransport()
    t.issue["html_url"] = "https://github.com/owner/repo/issues/7"
    recommendation = {
        **decision(),
        "operator_blocker": {"action": "Choose retention limit", "owner": "@maintainer"},
    }
    digest = p.fingerprint(t.issue, [], "triage-bot")
    assert p.publish(t, 7, digest, recommendation)["writes"] > 0
    assert "needs-operator" in {label["name"] for label in t.issue["labels"]}
    assert "Choose retention limit" in t.comments[0]["body"]
    assert "@maintainer" in t.comments[0]["body"]
    assert t.issue["html_url"] in t.comments[0]["body"]
    writes = len(t.writes)
    assert p.publish(t, 7, digest, recommendation)["writes"] == 0
    assert len(t.writes) == writes

    resolved_digest = p.fingerprint(t.issue, t.comments, "triage-bot")
    p.publish(t, 7, resolved_digest, ready())
    assert "needs-operator" not in {label["name"] for label in t.issue["labels"]}


def test_resolution_preserves_independent_operator_label(triage):
    _, p, _ = triage
    t = GitHubTransport()
    t.issue["labels"] = [{"name": "needs-operator"}]
    digest = p.fingerprint(t.issue, [], "triage-bot")
    p.publish(
        t,
        7,
        digest,
        {
            **decision(),
            "operator_blocker": {"action": "Grant access", "owner": "@operator"},
        },
    )
    digest = p.fingerprint(t.issue, t.comments, "triage-bot")
    p.publish(t, 7, digest, ready())
    assert "needs-operator" in {label["name"] for label in t.issue["labels"]}


def test_changed_operator_action_posts_one_updated_notification(triage):
    _, p, _ = triage
    t = GitHubTransport()
    t.issue["html_url"] = "https://github.com/owner/repo/issues/7"
    first = {
        **decision(),
        "operator_blocker": {
            "action": "Choose retention limit",
            "owner": "@maintainer",
        },
    }
    digest = p.fingerprint(t.issue, [], "triage-bot")
    p.publish(t, 7, digest, first)
    second_digest = p.fingerprint(t.issue, t.comments, "triage-bot")
    second = {
        **decision(),
        "operator_blocker": {
            "action": "Approve data retention",
            "owner": "@maintainer",
        },
    }
    p.publish(t, 7, second_digest, second)
    assert len(t.comments) == 1
    assert "Approve data retention" in t.comments[0]["body"]
    assert "Choose retention limit" not in t.comments[0]["body"]
    updated_digest = p.fingerprint(t.issue, t.comments, "triage-bot")
    writes = len(t.writes)
    assert p.publish(t, 7, updated_digest, second)["writes"] == 0
    assert len(t.writes) == writes


def test_first_operator_action_posts_new_notification_after_decision_comment(triage):
    _, p, _ = triage
    t = GitHubTransport()
    t.issue["html_url"] = "https://github.com/owner/repo/issues/7"
    digest = p.fingerprint(t.issue, [], "triage-bot")
    p.publish(t, 7, digest, decision())
    recommendation = {
        **decision(),
        "operator_blocker": {"action": "Grant access", "owner": "@operator"},
    }
    p.publish(t, 7, digest, recommendation)
    assert sum(path == "/issues/7/comments" for _, path, _ in t.writes) == 2
    assert len(t.comments) == 1
    assert "Grant access" in t.comments[0]["body"]


def test_question_change_with_same_operator_action_does_not_renotify(triage):
    _, p, _ = triage
    t = GitHubTransport()
    t.issue["html_url"] = "https://github.com/owner/repo/issues/7"
    first = {
        **decision(),
        "operator_blocker": {"action": "Grant access", "owner": "@operator"},
    }
    digest = p.fingerprint(t.issue, [], "triage-bot")
    p.publish(t, 7, digest, first)
    second = {**first, "questions": ["Which environment needs access?"]}
    p.publish(t, 7, digest, second)
    assert sum(path == "/issues/7/comments" for _, path, _ in t.writes) == 1
    assert len(t.comments) == 1
    assert "Which environment needs access?" in t.comments[0]["body"]


def test_independent_operator_comment_preserves_triage_added_label(triage):
    _, p, _ = triage
    t = GitHubTransport()
    recommendation = {
        **decision(),
        "operator_blocker": {"action": "Grant deployment access", "owner": "@operator"},
    }
    t.permissions["human"] = "write"
    digest = p.fingerprint(t.issue, [], "triage-bot")
    p.publish(t, 7, digest, recommendation)
    t.comments.append(
        {
            "id": 500,
            "user": {"login": "human"},
            "body": "### Independent operator action required\n"
            "- Action: Grant production approval\n"
            "- Who must act: @release-manager\n"
            "<!-- needs-operator:independent -->",
        }
    )
    digest = p.fingerprint(t.issue, t.comments, "triage-bot")
    p.publish(t, 7, digest, ready())
    assert "needs-operator" in {label["name"] for label in t.issue["labels"]}
    t.comments = [comment for comment in t.comments if comment["id"] != 500]
    digest = p.fingerprint(t.issue, t.comments, "triage-bot")
    p.publish(t, 7, digest, ready())
    assert "needs-operator" not in {label["name"] for label in t.issue["labels"]}


def test_unauthorized_marker_does_not_preserve_triage_label(triage):
    _, p, _ = triage
    t = GitHubTransport()
    recommendation = {
        **decision(),
        "operator_blocker": {"action": "Grant deployment access", "owner": "@operator"},
    }
    digest = p.fingerprint(t.issue, [], "triage-bot")
    p.publish(t, 7, digest, recommendation)
    t.comments.append(
        {
            "id": 501,
            "user": {"login": "drive-by"},
            "body": "<!-- needs-operator:independent -->",
        }
    )
    digest = p.fingerprint(t.issue, t.comments, "triage-bot")
    p.publish(t, 7, digest, ready())
    assert "needs-operator" not in {label["name"] for label in t.issue["labels"]}


def test_authorized_marker_requires_action_and_owner(triage):
    _, p, _ = triage
    t = GitHubTransport()
    t.issue["labels"] = [{"name": "needs-operator"}]
    t.timeline.append(
        {
            "event": "labeled",
            "label": {"name": "needs-operator"},
            "actor": {"login": "triage-bot"},
        }
    )
    t.permissions["operator"] = "maintain"
    t.comments.append(
        {
            "id": 502,
            "user": {"login": "operator"},
            "body": "<!-- needs-operator:independent -->",
        }
    )
    digest = p.fingerprint(t.issue, t.comments, "triage-bot")
    with pytest.raises(ValueError, match="Malformed independent operator blocker"):
        p.publish(t, 7, digest, ready())
    assert "needs-operator" in {label["name"] for label in t.issue["labels"]}


def test_station_prerequisite_does_not_escalate(triage):
    _, p, _ = triage
    t = GitHubTransport()
    digest = p.fingerprint(t.issue, [], "triage-bot")
    p.publish(t, 7, digest, decision())
    assert "needs-operator" not in {label["name"] for label in t.issue["labels"]}
    assert "Operator action required" not in t.comments[0]["body"]


@pytest.mark.parametrize("mode", ["unknown", "policy_changed", "unauthorized"])
def test_readiness_fail_closed_without_media_rules(triage, mode):
    _, p, _ = triage
    t = GitHubTransport()
    t.issue["labels"] = [{"name": "ready-for-dev"}, {"name": "human-label"}]
    if mode != "unknown":
        t.config = {
            "triage_readiness_policies": {
                t.repository: {
                    "mode": "authorized-writers",
                    "files": {"policy.yml": "a" * 40},
                }
            }
        }
    if mode == "policy_changed":
        t.sha = "b" * 40
    if mode == "unauthorized":
        t.permission = "read"
    digest = p.fingerprint(
        t.issue, [], "triage-bot", policy=t.config.get("triage_readiness_policies")
    )
    assert not p.publish(t, 7, digest, ready())["readiness_policy_allowed"]
    assert {l["name"] for l in t.issue["labels"]} == {
        "human-label",
        "priority:low",
        "ready-for-dev",
    }


@pytest.mark.parametrize("when", [1, 2])
def test_reject_changed_inputs_before_any_write(triage, when):
    _, p, _ = triage
    t = GitHubTransport()
    digest = p.fingerprint(
        t.issue, [], "triage-bot", policy=t.config.get("triage_readiness_policies")
    )
    t.change_on_read = when
    with pytest.raises(ValueError, match="changed"):
        p.publish(t, 7, digest, ready())
    assert not t.writes


def test_decision_updates_only_owned_comments_and_noop(triage):
    _, p, _ = triage
    t = GitHubTransport()
    human = {
        "id": 1,
        "user": {"login": "human"},
        "body": "My decision <!-- triage-source:" + "b" * 64 + " -->",
    }
    t.comments = [
        human,
        {
            "id": 2,
            "user": {"login": "triage-bot"},
            "body": "Old <!-- triage-source:" + "a" * 64 + " -->",
        },
    ]
    digest = p.fingerprint(t.issue, t.comments, "triage-bot")
    p.publish(t, 7, digest, decision())
    assert t.comments[0] == human
    assert len(t.comments) == 2 and "Decision needed" in t.comments[1]["body"]
    assert p.publish(t, 7, digest, decision())["writes"] == 0


def test_human_label_transitions_but_not_self_churn(triage):
    _, p, run = triage
    event = {
        "id": 1,
        "event": "unlabeled",
        "label": {"name": "ready-for-dev"},
        "actor": {"login": "human"},
    }
    run.gh_pages = lambda path: [event]
    assert p.readiness_transitions(run, 7, "triage-bot")
    event["actor"]["login"] = "triage-bot"
    assert not p.readiness_transitions(run, 7, "triage-bot")
    assert p.fingerprint(
        issue(), [], "triage-bot", policy={"version": 1}
    ) != p.fingerprint(issue(), [], "triage-bot", policy={"version": 2})


def test_opt_in_configuration_fails_before_dispatch(triage, tmp_path):
    _, _, run = triage
    run.config = {"triage_publisher_path": "/missing"}
    with pytest.raises(ValueError):
        run.run()
    run.dispatcher.deliver.assert_not_called()
    publisher = tmp_path / "triage_publication.py"
    publisher.write_text("# trusted helper")
    config = tmp_path / "config.json"
    config.write_text('{"repos": ["owner/repo"]}')
    run.config = {
        "triage_publisher_path": str(publisher),
        "triage_publisher_config_path": str(config),
    }
    with pytest.raises(ValueError, match="remote unsupported"):
        run.run()
    run.config["triage_publisher_workspace"] = "shared-host"
    run.open_issues = lambda: [issue()]
    run.run()
    prompt = run.dispatcher.deliver.call_args.kwargs["prompt"]
    assert str(publisher) in prompt
    assert "Direct publication (legacy" not in prompt


def test_checker_self_updates_do_not_change_human_fingerprint(triage):
    _, p, _ = triage
    c = {
        "id": 9,
        "user": {"login": "github-actions[bot]"},
        "body": "<!-- issue-readiness-check --> Old rule",
        "updated_at": "one",
    }
    digest = p.fingerprint(issue(), [c], "triage-bot")
    c["updated_at"] = "two"
    c["body"] += " more output"
    assert p.fingerprint(issue(), [c], "triage-bot") == digest
    c["user"]["login"] = "human"
    assert p.fingerprint(issue(), [c], "triage-bot") != digest


def test_closed_issue_and_mid_publication_change_abort(triage):
    _, p, _ = triage
    t = GitHubTransport()
    digest = p.fingerprint(t.issue, [], "triage-bot")
    t.issue["state"] = "closed"
    with pytest.raises(ValueError, match="eligible"):
        p.publish(t, 7, digest, ready())
    assert not t.writes
    t.issue["state"] = "open"
    t.reads = 0
    t.change_on_read = 3
    with pytest.raises(ValueError, match="changed"):
        p.publish(t, 7, digest, ready())
    assert len(t.writes) == 1
    assert "Human changed scope" in t.issue["body"]


def test_partial_write_has_no_receipt_and_retry_finishes(triage):
    _, p, run = triage
    t = GitHubTransport()
    digest = p.fingerprint(t.issue, [], "triage-bot")
    original = t.gh

    def fail_labels(method, path, body=None):
        if method == "POST" and path.endswith("/labels"):
            raise RuntimeError("transport interrupted")
        return original(method, path, body)

    t.gh = fail_labels
    with pytest.raises(RuntimeError):
        p.publish(t, 7, digest, ready())
    assert "triage-source:" in t.issue["body"]
    assert "triage-complete:" not in t.issue["body"]
    run.config = {
        "triage_publisher_path": "/trusted/publisher.py",
        "triage_publisher_config_path": "/trusted/config.json",
    }
    run.gh_pages = t.gh_pages
    run._submit(9876, t.issue, [t.issue])
    run.dispatcher.deliver.assert_called_once()
    t.gh = original
    p.publish(t, 7, digest, ready())
    assert "triage-complete:" in t.issue["body"]
    assert p.publish(t, 7, digest, ready())["writes"] == 0


def test_concurrent_labels_abort_before_write(triage):
    _, p, _ = triage
    t = GitHubTransport()
    digest = p.fingerprint(t.issue, [], "triage-bot")
    original = t.gh

    def changed(method, path, body=None):
        if method == "GET" and path == "/issues/7" and t.reads == 1:
            t.issue["labels"].append({"name": "ready-for-dev"})
        return original(method, path, body)

    t.gh = changed
    with pytest.raises(ValueError, match="changed"):
        p.publish(t, 7, digest, ready())
    assert not t.writes


def test_publisher_policy_is_scanner_fingerprint_source(triage, tmp_path):
    _, p, run = triage
    publisher = tmp_path / "publisher.py"
    publisher.write_text("# trusted helper")
    config = tmp_path / "publisher.json"
    transport = GitHubTransport()
    policy = {"owner/repo": {"mode": "authorized-writers", "files": {"policy.yml": transport.sha}}}
    transport.config = {"repos": [run.repository], "triage_readiness_policies": policy}
    config.write_text(json.dumps(transport.config))
    run.config = {
        "triage_publisher_path": str(publisher),
        "triage_publisher_config_path": str(config),
        "triage_publisher_workspace": "shared-host",
    }
    run.open_issues = lambda: [issue()]
    run.run()
    digest = p.fingerprint(transport.issue, [], "triage-bot", policy=policy)
    assert digest in run.dispatcher.deliver.call_args.kwargs["prompt"]
    assert p.publish(transport, 7, digest, ready())["readiness_policy_allowed"]
    config.write_text(json.dumps({"repos": [run.repository]}))
    run.run()
    assert p.fingerprint(issue(), [], "triage-bot") in run.dispatcher.deliver.call_args.kwargs["prompt"]


# --- Issue #4: record dependencies as `Depends on: #N` so parked issues
# --- re-triage by themselves when the blocker closes -----------------------


def pr(state="open", merged=False):
    return {"state": state, "pull_request": {"merged_at": "2026-01-01" if merged else None}}


def dep_issue(state="open", reason=None):
    return {"state": state, "state_reason": reason}


def dependency_repo(dependency):
    """A bare repository whose only GitHub call answers one dependency."""
    repo = object.__new__(github_client.GitHubRepository)
    repo._completed_dependencies = {}
    repo.gh = lambda *args: dependency
    return repo


@pytest.mark.parametrize(
    "dependency,expected",
    [
        (pr("open"), False),
        (pr("closed", merged=True), True),
        (pr("closed"), True),  # closed-unmerged pull request
        (dep_issue("closed", "completed"), True),
        (dep_issue("closed", "not_planned"), False),
        (dep_issue("open"), False),
    ],
)
def test_completed_dependency_treats_prs_and_issues(dependency, expected):
    assert dependency_repo(dependency).completed_dependency(28) is expected


def test_completed_dependency_missing_number_stays_blocked():
    repo = dependency_repo(None)
    repo.gh = lambda *args: (_ for _ in ()).throw(
        HTTPError("https://api.github.com/issues/9", 404, "Not Found", {}, None)
    )
    assert repo.completed_dependency(9) is False


def test_dependencies_complete_flip_when_blocker_merges(triage):
    _, p, _ = triage
    repo = object.__new__(github_client.GitHubRepository)
    repo._completed_dependencies = {}
    repo.dependencies = {"/issues/28": pr("open")}
    repo.gh = lambda method, path: repo.dependencies[path]
    body = "Request\n\n" + p.START + "\nDepends on: #28\n" + p.END

    assert repo.dependencies_complete({"body": body}) is False
    # A later scan is a fresh instance (fresh completion cache); the PR has
    # merged in the meantime, so the gate now passes.
    repo.dependencies["/issues/28"] = pr("closed", merged=True)
    repo._completed_dependencies = {}
    assert repo.dependencies_complete({"body": body}) is True


def test_triage_written_dependencies_only_from_managed_section(triage):
    _, p, _ = triage
    body = (
        "Depends on: #99\n"  # author-written, outside the section
        "Request\n\n"
        + p.START
        + "\nDepends on: #28\nDepends on: #31\n"
        + p.END
        + "\nDepends on: #42\n"  # author-written, after the section
    )
    assert p.triage_written_dependencies(body) == ["28", "31"]
    assert p.triage_written_dependencies("no markers") == []


def test_fingerprint_moves_only_when_triage_deps_complete(triage):
    _, p, _ = triage
    base = issue()
    parked = base["body"] + "\n\n" + p.START + "\nDepends on: #28\n" + p.END
    open_states = [("28", False)]
    done_states = [("28", True)]
    parked_open = p.fingerprint({**base, "body": parked}, [], "triage-bot", dep_states=open_states)
    parked_done = p.fingerprint({**base, "body": parked}, [], "triage-bot", dep_states=done_states)
    # The live dependency state is what moves the digest, not the section text.
    assert parked_open != parked_done
    # An issue with no triage-written lines keeps the historical digest.
    assert p.fingerprint(base, [], "triage-bot") == p.fingerprint(
        base, [], "triage-bot", dep_states=[]
    )
    # Author-written lines alone do not add a dependency state to the digest.
    author_only = base["body"] + "\nDepends on: #28"
    assert p.fingerprint(
        {**base, "body": author_only}, [], "triage-bot"
    ) != p.fingerprint(base, [], "triage-bot")


def test_render_writes_dep_lines_and_drops_them_on_retriage(triage):
    _, p, _ = triage
    parked_body, _ = p.render(
        "Request\n", ready(deps=[28]), "a" * 64, deps=["28"]
    )
    assert "Depends on: #28" in parked_body
    assert p.triage_written_dependencies(parked_body) == ["28"]
    # Re-triage with no dependencies removes the triage line.
    retriaged, _ = p.render(parked_body, ready(), "b" * 64, deps=[])
    assert "Depends on: #28" not in retriaged
    assert p.triage_written_dependencies(retriaged) == []


def test_render_preserves_author_dep_lines(triage):
    _, p, _ = triage
    author = "Depends on: #99\nRequest\n"
    parked_body, _ = p.render(author, ready(deps=[28]), "a" * 64, deps=["28"])
    retriaged, _ = p.render(parked_body, ready(), "b" * 64, deps=[])
    # The author's line is byte-for-byte intact; the triage line is gone.
    assert retriaged.startswith("Depends on: #99\nRequest\n")
    assert "Depends on: #99" in retriaged and "Depends on: #28" not in retriaged



def test_parked_issue_retried_when_blocker_merges(triage):
    """Park on an open PR (decision_needed), skip while open, re-triage once
    merged, then stay quiet on an unchanged input.

    Drives the real publish, the real PR-aware dependency gate, and the real
    scanner digest, so both the skip and the re-deliver are exercised.
    """
    _, p, _ = triage
    t = GitHubTransport()
    t.issue["body"] = "Human request"
    t.dependencies = {"/issues/28": pr("open")}  # #28 is an open pull request

    def scan_digest(body):
        return p.fingerprint(
            {**t.issue, "body": body},
            t.comments,
            "triage-bot",
            policy=t.config.get("triage_readiness_policies"),
            dep_states=p.dependency_states(t, body),
        )

    def parked(body):
        # The scanner's dependency gate: the issue is skipped while a
        # dependency is open.
        return (
            github_client.GitHubRepository.dependencies_complete(t, {"body": body})
            is False
        )

    def marker_present(body, marker):
        # The scanner skips a delivered state when its marker/receipt is
        # present in the body or in one of its own comments.
        return marker in body or any(
            marker in (c.get("body") or "") for c in t.comments
        )

    # Scan 1: no dependency lines yet, so the gate lets it through; triage
    # parks it on #28 (an open PR) with a decision_needed recommendation.
    assert not parked(t.issue["body"])
    park_digest = scan_digest(t.issue["body"])
    p.publish(t, 7, park_digest, decision(deps=[28]))
    body = t.issue["body"]
    assert "Depends on: #28" in body  # written inside the managed section
    assert p.triage_written_dependencies(body) == ["28"]
    assert "Depends on: #28" in t.comments[0]["body"]  # echoed in the comment

    # Scan 2: while #28 is an open PR the gate skips the issue, so no delivery.
    t._completed_dependencies = {}
    assert parked(body)
    # Even reaching the marker check it would skip: the parked comment carries
    # the digest of this (unchanged) state.
    assert marker_present(body, f"<!-- triage-source:{scan_digest(body)} -->")

    # #28 merges.
    t.dependencies["/issues/28"] = pr("closed", merged=True)
    t._completed_dependencies = {}

    # Scan 3: the gate now passes, and the digest moved (dependency complete),
    # so the parked marker no longer matches and the issue is re-delivered.
    assert not parked(body)
    re_digest = scan_digest(body)
    assert re_digest != park_digest
    assert not marker_present(body, f"<!-- triage-source:{re_digest} -->")
    p.publish(t, 7, re_digest, ready(deps=[]))
    body = t.issue["body"]
    # Re-triage dropped the triage-written dependency line and the parked
    # decision comment.
    assert "Depends on: #28" not in body
    assert p.triage_written_dependencies(body) == []
    assert all("Depends on: #28" not in (c.get("body") or "") for c in t.comments)
    # The ready re-triage writes the receipt keyed to the settled digest.
    assert f"<!-- triage-complete:{scan_digest(body)} -->" in body

    # Scan 4: unchanged inputs, no dependency lines - the gate passes but the
    # receipt matches, so a further scan does not re-deliver it.
    t._completed_dependencies = {}
    assert not parked(body)
    assert marker_present(body, f"<!-- triage-source:{scan_digest(body)} -->")


def test_legacy_path_delivers_parked_issue_exactly_once(triage):
    """Legacy direct mode: park on a blocker, skip while open, re-triage once
    it closes, then stay quiet on an unchanged input.

    This is the exactly-once contract the review flagged for the non-publisher
    path. The agent writes the marker the scanner skips on; after a re-triage
    drops the `Depends on:` lines the next scan recomputes the historical
    digest, which must still match the published marker so the unchanged issue
    is not delivered a second time. The CLI path already keys its receipt to
    the settled digest; this pins the legacy path to the same behaviour.
    """
    _, p, run = triage
    t = GitHubTransport()
    t.issue["body"] = "Human request"
    t.dependencies = {"/issues/28": pr("open")}  # #28 is an open pull request

    run.repository = t.repository
    run.config = {}
    run.api = t.api
    run.gh = t.gh
    run.gh_pages = t.gh_pages
    run.completed_dependency = t.completed_dependency
    run._completed_dependencies = t._completed_dependencies
    run.dependencies_complete = lambda issue: (
        github_client.GitHubRepository.dependencies_complete(t, issue)
    )
    run.open_issues = lambda: [copy.deepcopy(t.issue)]
    keys = []
    run.dispatcher.deliver.side_effect = lambda **kwargs: (
        keys.append(kwargs["delivery"]),
        {"disposition": "created", "conversation_id": "test"},
    )[1]

    def scan():
        t._completed_dependencies = {}
        before = len(keys)
        run.run()
        return keys[before:]

    def settled_now():
        # The digest of the state the decision settles into: the issue without
        # this decision's triage-written dependencies.
        return p.fingerprint(t.issue, t.comments, "triage-bot")

    def legacy_publish(rec, deps, prompt_marker):
        # Stand in for the legacy agent: render with the marker the scanner's
        # prompt actually handed out, write the body, and post the decision
        # comment. The prompt marker is read from the delivered prompt, so the
        # unfixed code (input marker) and the fixed code (settled marker) are
        # both exercised through the same publication path. render() takes the
        # bare digest, not the wrapped marker.
        body, comment = p.render(
            t.issue["body"],
            rec,
            prompt_marker.removeprefix("<!-- triage-source:").removesuffix(" -->"),
            deps=deps,
        )
        t.issue["body"] = body
        t.comments = [c for c in t.comments if not p.owned_comment(c, "triage-bot")]
        if comment:
            t.comments.append(
                {"id": 100 + len(t.comments), "user": {"login": "triage-bot"}, "body": comment}
            )

    # Scan 1: no dependency lines yet, the gate lets it through and triage parks
    # the issue on #28 (an open PR) with a decision_needed recommendation.
    assert scan() == [p.fingerprint(t.issue, [], "triage-bot")]
    assert "Depends on: #28" not in t.issue["body"]
    prompt_marker = re.search(
        r"<!-- triage-source:[a-f0-9]{64} -->",
        run.dispatcher.deliver.call_args.kwargs["prompt"],
    ).group(0)
    # The prompt hands the agent a settled marker: the digest of the state the
    # decision settles into, not the dependency-inclusive input digest.
    assert prompt_marker == f"<!-- triage-source:{settled_now()} -->"
    legacy_publish(decision(deps=[28]), ["28"], prompt_marker)
    assert "Depends on: #28" in t.issue["body"]

    # Scan 2: while #28 is an open PR the dependency gate skips the issue, so no
    # delivery happens even though the input digest has moved.
    assert scan() == []

    # #28 merges, so the gate passes again and the input digest has moved.
    t.dependencies["/issues/28"] = pr("closed", merged=True)

    # Scan 3: the issue is re-delivered exactly once for the re-triage.
    assert len(scan()) == 1
    prompt_marker = re.search(
        r"<!-- triage-source:[a-f0-9]{64} -->",
        run.dispatcher.deliver.call_args.kwargs["prompt"],
    ).group(0)
    legacy_publish(ready(deps=[]), [], prompt_marker)
    assert "Depends on: #28" not in t.issue["body"]
    assert p.triage_written_dependencies(t.issue["body"]) == []

    # Scan 4: unchanged input. The published marker carries the settled digest,
    # which is what the next scan recomputes once the dependency lines are gone,
    # so the issue is not delivered again. Before the fix the agent wrote the
    # input (dependency-inclusive) marker, this scan's digest no longer matched
    # it, and the unchanged issue was delivered a second time.
    assert scan() == []
    assert len(keys) == 2, f"expected exactly two deliveries, got {len(keys)}"


def test_legacy_prompt_reports_input_digest_not_settled_marker(triage):
    """The prompt's `Expected input digest` is the digest the agent re-fetches.

    The legacy path hands the agent the settled marker to publish, but the
    prompt also tells it to re-fetch the issue and stop if the inputs changed,
    comparing against `Expected input digest`. That value must be the actual
    (dependency-inclusive) input digest the agent recomputes, not the settled
    marker digest. When a blocker closes while its `Depends on:` line is still
    in the body the two digests differ; reporting the settled one made the
    agent's input check reject the valid re-triage (codex review on 2b2f53e).
    """
    _, p, run = triage
    t = GitHubTransport()
    t.issue["body"] = (
        f"Human request\n{p.START}\nDepends on: #28\n{p.END}"
    )
    t.dependencies = {"/issues/28": pr("closed", merged=True)}  # #28 is done

    run.repository = t.repository
    run.config = {}
    run.api = t.api
    run.gh = t.gh
    run.gh_pages = t.gh_pages
    run.completed_dependency = t.completed_dependency
    run._completed_dependencies = t._completed_dependencies
    run.dependencies_complete = lambda issue: (
        github_client.GitHubRepository.dependencies_complete(t, issue)
    )
    run.open_issues = lambda: [copy.deepcopy(t.issue)]
    run.run()

    prompt = run.dispatcher.deliver.call_args.kwargs["prompt"]
    # The digest the agent recomputes on re-fetch: dependency-inclusive, because
    # the body still carries `Depends on: #28` and #28 has closed.
    input_digest = p.fingerprint(
        t.issue,
        t.comments,
        "triage-bot",
        [],
        None,
        p.dependency_states(t, t.issue["body"]),
    )
    settled_digest = p.fingerprint(t.issue, t.comments, "triage-bot")
    assert input_digest != settled_digest, "test needs a state where they differ"

    reported = re.search(r"Expected input digest: ([a-f0-9]{64})", prompt).group(1)
    assert reported == input_digest, (
        "the prompt must report the input digest the agent re-fetches, not the "
        "settled marker digest"
    )
    # The published marker is still the settled one (the exactly-once contract).
    assert (
        re.search(r"<!-- triage-source:[a-f0-9]{64} -->", prompt).group(0)
        == f"<!-- triage-source:{settled_digest} -->"
    )


def test_parked_issue_preserves_author_dep_line_on_retriage(triage):
    _, p, _ = triage
    t = GitHubTransport()
    t.issue["body"] = "Depends on: #99\nHuman request"
    t.dependencies = {
        "/issues/28": pr("closed", merged=True),  # triage's blocker, done
        "/issues/99": dep_issue("open"),  # the author's, still open
    }

    def scan_digest(body):
        return p.fingerprint(
            {**t.issue, "body": body},
            t.comments,
            "triage-bot",
            policy=t.config.get("triage_readiness_policies"),
            dep_states=p.dependency_states(t, body),
        )

    # Triage parks on #28 while the author's #99 line sits outside the section.
    p.publish(t, 7, scan_digest(t.issue["body"]), ready(deps=[28]))
    body = t.issue["body"]
    assert "Depends on: #99" in body  # author line preserved
    assert "Depends on: #28" in body  # triage line added
    assert p.triage_written_dependencies(body) == ["28"]

    # Re-triage: the agent no longer waits on anything; the author line stays.
    t._completed_dependencies = {}
    p.publish(t, 7, scan_digest(body), ready(deps=[]))
    body = t.issue["body"]
    assert "Depends on: #99" in body
    assert "Depends on: #28" not in body
    assert p.triage_written_dependencies(body) == []
    # The author's line is still honoured by the gate (still open).
    t._completed_dependencies = {}
    assert github_client.GitHubRepository.dependencies_complete(
        t, {"body": body}
    ) is False
