"""Exercise shipped triage parsing, rendering, guards and delivery contracts."""

import copy
import importlib
import json
import sys
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.parse import unquote

import pytest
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


class RunRepo:
    """One repository as a worker sees it: issues plus the comments written to it.

    ``gh`` answers the worker's reads and applies its writes so a scan can be
    replayed against the mutated state on a later call, the way successive runs
    of the shipped worker would be.
    """

    repository = "owner/repo"

    def __init__(self, issues):
        self.config = {}
        self.issues = {i["number"]: copy.deepcopy(i) for i in issues}
        self.comments = {n: [] for n in self.issues}
        self.writes = []

    def _issue(self, number):
        return copy.deepcopy(self.issues[number])

    def api(self, *args):
        return {"login": "triage-bot"}

    def gh_pages(self, path):
        if path.endswith("/comments"):
            return copy.deepcopy(self.comments[int(path.split("/")[2])])
        return []

    def gh(self, method, path, body=None):
        self.writes.append((method, path, body))
        if method == "GET":
            if path == "":
                return {"id": 9876}
            return self._issue(int(path.split("/")[2]))
        if method == "POST" and path == "/labels":
            # Creating a repository label; the worker tolerates the 422 that
            # GitHub returns when it already exists.
            return {}
        if method == "DELETE" and path.startswith("/issues/comments/"):
            # The comment id is repository-wide, so drop it from whichever issue
            # owns it.
            comment_id = int(path.rsplit("/", 1)[1])
            for number in self.comments:
                self.comments[number] = [
                    c for c in self.comments[number] if c["id"] != comment_id
                ]
            return {}
        number = int(path.split("/")[2])
        issue = self.issues[number]
        if method == "POST" and path.endswith("/comments"):
            self.comments[number].append(
                {"id": len(self.comments[number]) + 1, "user": {"login": "triage-bot"}, **body}
            )
        elif method == "POST" and path.endswith("/labels"):
            for name in body["labels"]:
                if name not in {l["name"] for l in issue["labels"]}:
                    issue["labels"].append({"name": name})
        elif method == "DELETE" and "/labels/" in path:
            name = unquote(path.split("/labels/")[1])
            issue["labels"] = [l for l in issue["labels"] if l["name"] != name]
        return {}


def issue():
    return {
        "number": 7,
        "title": "Improve behavior",
        "body": "Human request",
        "state": "open",
        "labels": [],
    }


def ready():
    return {
        "decision": "ready",
        "priority": "low",
        "scope": "Preserve API",
        "non_goals": "No new backend",
        "criteria": ["Saved settings still load"],
        "questions": [],
    }


def decision():
    return {
        **ready(),
        "decision": "decision_needed",
        "criteria": [],
        "questions": ["Which retention limit?"],
    }


@pytest.fixture
def run_repo(tmp_path, monkeypatch, triage):
    """A worker whose ``run()`` is replayed against one in-memory repository.

    Returns ``(module, publication, worker, repo)``: ``worker`` is a fresh
    ``IssueTriage`` bound to ``repo``'s transport, with the conversation
    transport mocked as in ``triage``. ``repo`` is a :class:`RunRepo` that
    answers reads and applies writes so successive scans observe the effect of
    the previous ones.
    """
    module, publication, base = triage
    repo = RunRepo([issue(), {**issue(), "number": 2}])
    worker = object.__new__(module.IssueTriage)
    worker.repository = repo.repository
    worker.config = {}
    worker.token_name = "GITHUB_PERSONAL_ACCESS_TOKEN"
    worker.dispatcher = base.dispatcher
    worker.api = repo.api
    worker.gh = repo.gh
    worker.gh_pages = repo.gh_pages
    worker.dependencies_complete = lambda issue: True
    worker.open_issues = lambda: [repo.issues[n] for n in sorted(repo.issues)]
    return module, publication, worker, repo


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
        {"disposition": "created", "conversation_id": "2"},
        RuntimeError("offline"),
    ]
    # A failed scan now exits non-zero (raised at the end, after every issue was
    # attempted), so wrap the scan while still asserting both issues were tried.
    with pytest.raises(RuntimeError):
        run.run()
    assert run.dispatcher.deliver.call_count == 2
    run.dispatcher.deliver.reset_mock(side_effect=True)
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD",
        '{"event":{"payload":{"repository":{"full_name":"owner/repo"},"issue":{"number":2}}}}',
    )
    run.run()
    assert run.dispatcher.deliver.call_args.kwargs["subject"] == "9876:issue:2"


def test_triage_error_marking_and_nonzero_exit(run_repo):
    module, publication, worker, repo = run_repo
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "2"},
        RuntimeError("offline"),
    ]
    with pytest.raises(RuntimeError):
        worker.run()
    # Both issues were attempted: the good one (#2) was still dispatched and the
    # failing one (#7) was the last submission attempted.
    assert worker.dispatcher.deliver.call_count == 2
    subjects = [c.kwargs["subject"] for c in worker.dispatcher.deliver.call_args_list]
    assert subjects == ["9876:issue:2", "9876:issue:7"]
    failing = repo.issues[7]
    assert {l["name"] for l in failing["labels"]} == {module.TRIAGE_ERROR_LABEL}
    assert [c["body"] for c in repo.comments[7]] == [
        f"{module.ERROR_COMMENT_PREFIX}offline\n\n{module.TRIAGE_DISCLOSURE}"
    ]
    assert not repo.comments[2]


def test_second_scan_same_error_adds_no_comment(run_repo):
    module, publication, worker, repo = run_repo
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "2"},
        RuntimeError("offline"),
    ]
    with pytest.raises(RuntimeError):
        worker.run()
    assert len(repo.comments[7]) == 1
    # A later scan that hits the same error posts no duplicate comment or label.
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "2"},
        RuntimeError("offline"),
    ]
    with pytest.raises(RuntimeError):
        worker.run()
    assert len(repo.comments[7]) == 1
    # A different error message produces one new comment for that message.
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "2"},
        RuntimeError("offline2"),
    ]
    with pytest.raises(RuntimeError):
        worker.run()
    assert [
        c["body"]
        for c in repo.comments[7]
        if c["body"].startswith(module.ERROR_COMMENT_PREFIX)
    ] == [
        f"{module.ERROR_COMMENT_PREFIX}offline\n\n{module.TRIAGE_DISCLOSURE}",
        f"{module.ERROR_COMMENT_PREFIX}offline2\n\n{module.TRIAGE_DISCLOSURE}",
    ]


def test_success_removes_triage_error_marking(run_repo):
    module, publication, worker, repo = run_repo
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "2"},
        RuntimeError("offline"),
    ]
    with pytest.raises(RuntimeError):
        worker.run()
    failing = repo.issues[7]
    assert module.TRIAGE_ERROR_LABEL in {l["name"] for l in failing["labels"]}
    assert len(repo.comments[7]) == 1
    # The previously failing issue is dispatched again. deliver() does not wait
    # for the triage write, so the marking must survive this scan: the failure
    # signal stays until publication is observable.
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "7"},
        {"disposition": "created", "conversation_id": "2"},
    ]
    worker.run()
    assert module.TRIAGE_ERROR_LABEL in {l["name"] for l in failing["labels"]}
    assert len(repo.comments[7]) == 1
    # A later scan observes the completion marker the dispatched turn published
    # and clears the marking then. The published body is what the trusted
    # publisher writes for this revision: render() keeps the author text outside
    # the managed section, so the digest _submit recomputes is unchanged. The
    # digest is computed over the comments _submit counts, as it computes it.
    comments = repo.gh_pages("/issues/7/comments")
    digest = module.fingerprint(failing, comments, "triage-bot")
    published, _ = publication.render(failing["body"], ready(), digest)
    repo.issues[7]["body"] = published
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "2"}
    ]
    worker.run()
    assert module.TRIAGE_ERROR_LABEL not in {l["name"] for l in failing["labels"]}
    assert not repo.comments[7]
    assert not repo.comments[2]


def test_marking_failure_does_not_mask_original_error(run_repo):
    module, publication, worker, repo = run_repo
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "2"},
        RuntimeError("offline"),
    ]

    def flaky(method, path, body=None):
        if method == "POST" and path == "/labels":
            raise HTTPError(path, 500, "rejected", {}, None)
        return repo.gh(method, path, body)

    worker.gh = flaky
    with pytest.raises(RuntimeError):
        worker.run()
    # The remaining issue was still attempted and the run still exited non-zero;
    # the marking failure did not mask the original error.
    assert worker.dispatcher.deliver.call_count == 2
    assert not any(l["name"] == module.TRIAGE_ERROR_LABEL for l in repo.issues[7]["labels"])
    assert not repo.comments[7]


def test_no_failure_exits_zero_and_makes_no_error_writes(run_repo):
    module, publication, worker, repo = run_repo
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "7"},
        {"disposition": "created", "conversation_id": "2"},
    ]
    worker.run()  # does not raise: nothing failed
    assert worker.dispatcher.deliver.call_count == 2
    for number in (7, 2):
        assert not repo.comments[number]
        assert module.TRIAGE_ERROR_LABEL not in {
            l["name"] for l in repo.issues[number]["labels"]
        }
    assert not [w for w in repo.writes if "labels" in w[1] or "comments" in w[1]]


def test_event_scoped_failure_marks_and_exits_nonzero(run_repo, monkeypatch):
    module, publication, worker, repo = run_repo
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD",
        '{"event":{"payload":{"repository":{"full_name":"owner/repo"},"issue":{"number":7}}}}',
    )
    worker.dispatcher.deliver.side_effect = RuntimeError("offline")
    with pytest.raises(RuntimeError):
        worker.run()
    # Only the selected issue is attempted, marked, and the run exits non-zero.
    assert worker.dispatcher.deliver.call_args.kwargs["subject"] == "9876:issue:7"
    assert {l["name"] for l in repo.issues[7]["labels"]} == {module.TRIAGE_ERROR_LABEL}
    assert len(repo.comments[7]) == 1
    assert not repo.comments[2]


def test_error_comment_not_counted_in_fingerprint(run_repo):
    module, publication, _, repo = run_repo
    import importlib

    p = importlib.import_module("triage_publication")
    failing = repo.issues[7]
    error_comment = {
        "id": 1,
        "user": {"login": "triage-bot"},
        "body": f"{module.ERROR_COMMENT_PREFIX}offline\n\n{module.TRIAGE_DISCLOSURE}",
    }
    base_digest = p.fingerprint(failing, [], "triage-bot")
    # Adding the worker's own triage-error comment changes no digest: it is not
    # human discussion, so marking or clearing it never causes an extra dispatch.
    assert p.fingerprint(failing, [error_comment], "triage-bot") == base_digest
    human_quote = {
        "id": 2,
        "user": {"login": "human"},
        "body": f"{module.ERROR_COMMENT_PREFIX}offline\n\n{module.TRIAGE_DISCLOSURE}",
    }
    # A human comment quoting the same text is discussion and does change it.
    assert p.fingerprint(failing, [human_quote], "triage-bot") != base_digest


def test_clear_removes_only_worker_error_comments(run_repo):
    module, publication, worker, repo = run_repo
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "2"},
        RuntimeError("offline"),
    ]
    with pytest.raises(RuntimeError):
        worker.run()
    bot_error_id = repo.comments[7][0]["id"]
    # A human comment quoting the error text is not ours and must survive.
    human = {
        "id": 50,
        "user": {"login": "human"},
        "body": f"{module.ERROR_COMMENT_PREFIX}offline\n\n{module.TRIAGE_DISCLOSURE}",
    }
    repo.comments[7].append(human)
    # A fresh dispatch leaves the marking in place (deliver() does not wait for
    # the write); once the published marker is observable the clear removes only
    # the worker's own error comment, never the human's.
    failing = repo.issues[7]
    comments = repo.gh_pages("/issues/7/comments")
    digest = module.fingerprint(failing, comments, "triage-bot")
    published, _ = publication.render(failing["body"], ready(), digest)
    repo.issues[7]["body"] = published
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "2"}
    ]
    worker.run()
    assert [c["id"] for c in repo.comments[7]] == [human["id"]]
    assert bot_error_id not in {c["id"] for c in repo.comments[7]}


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
    ],
)
def test_parser_rejects_invalid_recommendations(triage, changes):
    _, p, _ = triage
    with pytest.raises(ValueError):
        p.parse_recommendation({**ready(), **changes})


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

    def api(self, *args):
        return {"login": "triage-bot"}

    def gh_pages(self, path):
        return copy.deepcopy(self.comments) if path.endswith("/comments") else []

    def gh(self, method, path, body=None):
        if method == "GET":
            if path.startswith("/contents/"):
                return {"sha": self.sha}
            if path.endswith("/permission"):
                return {"permission": self.permission}
            self.reads += 1
            if self.reads == self.change_on_read:
                self.issue["body"] += " Human changed scope"
            return copy.deepcopy(self.issue)
        self.writes.append((method, path, body))
        if path == "/issues/7" and method == "PATCH":
            self.issue.update(body)
        elif path == "/issues/7/labels":
            self.issue["labels"] += [{"name": name} for name in body["labels"]]
        elif "/labels/" in path and method == "DELETE":
            self.issue["labels"] = [
                l
                for l in self.issue["labels"]
                if l["name"] != unquote(path.split("/labels/")[1])
            ]
        elif path == "/issues/7/comments":
            self.comments.append({"id": 100, "user": {"login": "triage-bot"}, **body})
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


def test_triage_error_label_not_a_publish_guard_input(triage):
    """Review #7 thread: the worker's error label must not abort an in-flight publish.

    The worker applies ``triage-error`` between the revision a recommendation
    was computed for and the publisher's write. If that label were part of the
    guard's label comparison, ``publish()`` would raise "Inputs changed before
    write" even though no human input changed. The guard ignores the label, so
    the publication completes.
    """
    _, p, _ = triage
    t = GitHubTransport()
    digest = p.fingerprint(t.issue, [], "triage-bot")
    # The worker marks the issue while the recommendation is in flight.
    t.issue["labels"].append({"name": "triage-error"})
    result = p.publish(t, 7, digest, ready())
    # The publication completes instead of aborting with "Inputs changed".
    assert result["writes"] > 0
    assert "priority:low" in {l["name"] for l in t.issue["labels"]}
    # The worker's own label survives untouched: it is not a triage input.
    assert "triage-error" in {l["name"] for l in t.issue["labels"]}


def test_triage_error_label_not_a_delivery_key_input(run_repo, tmp_path):
    """Review #7 thread: marking an issue must not change its delivery identity.

    The configured delivery key folds in the issue's labels. If ``triage-error``
    were part of it, applying or removing the worker's own label would look like
    a new revision of the same human inputs and trigger an extra dispatch. The
    delivery key ignores the label, so the same key is produced with and without
    it.
    """
    module, publication, worker, repo = run_repo
    publisher = tmp_path / "publisher.py"
    publisher.write_text("# trusted publisher")
    config = tmp_path / "publisher.json"
    config.write_text(json.dumps({"repos": [repo.repository]}))
    worker.config = {
        "triage_publisher_path": str(publisher),
        "triage_publisher_config_path": str(config),
        "triage_publisher_workspace": "shared-host",
    }
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "7"},
        {"disposition": "created", "conversation_id": "2"},
    ]
    worker.run()
    # Issue 7 is the second submission; its delivery key is the one under test.
    key_with_marking = worker.dispatcher.deliver.call_args_list[1].kwargs["delivery"]
    # Mark the failing issue, then rescan: the delivery key for the same human
    # inputs must be unchanged, so no extra dispatch is attributed to the marking.
    repo.issues[7]["labels"].append({"name": module.TRIAGE_ERROR_LABEL})
    worker.dispatcher.deliver.reset_mock()
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "7"},
        {"disposition": "created", "conversation_id": "2"},
    ]
    worker.run()
    key_after_marking = worker.dispatcher.deliver.call_args_list[1].kwargs["delivery"]
    assert key_with_marking == key_after_marking


def test_fresh_dispatch_keeps_failure_signal_until_publication(run_repo):
    """Review #7 thread: a dispatch must not clear the marking before publication.

    ``deliver()`` starts the conversation without waiting for the triage write,
    so after a fresh dispatch the completion marker is not yet observable. The
    stale ``triage-error`` marking must survive that scan; it is cleared only
    once a later scan observes the published marker.
    """
    module, publication, worker, repo = run_repo
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "2"},
        RuntimeError("offline"),
    ]
    with pytest.raises(RuntimeError):
        worker.run()
    assert module.TRIAGE_ERROR_LABEL in {l["name"] for l in repo.issues[7]["labels"]}
    # The issue is now dispatched successfully, but nothing was published yet.
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "7"},
        {"disposition": "created", "conversation_id": "2"},
    ]
    worker.run()
    assert module.TRIAGE_ERROR_LABEL in {l["name"] for l in repo.issues[7]["labels"]}
    assert len(repo.comments[7]) == 1
    # A later scan observes the published marker and clears the marking.
    failing = repo.issues[7]
    comments = repo.gh_pages("/issues/7/comments")
    digest = module.fingerprint(failing, comments, "triage-bot")
    published, _ = publication.render(failing["body"], ready(), digest)
    repo.issues[7]["body"] = published
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "2"}
    ]
    worker.run()
    assert module.TRIAGE_ERROR_LABEL not in {l["name"] for l in repo.issues[7]["labels"]}
    assert not repo.comments[7]
