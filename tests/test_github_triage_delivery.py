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
    run.dispatcher.delivery_finished.return_value = False
    run.dispatcher.delivery_sent.return_value = False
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
        self.created_labels = []

    def _repo_labels(self):
        """Repository labels as Forgejo lists them: ids, and duplicate names allowed."""
        names = list(STATUSES) + [n for n in self.created_labels]
        for issue in self.issues.values():
            for label in issue["labels"]:
                if label["name"] not in names:
                    names.append(label["name"])
        return [{"id": i + 1, "name": n} for i, n in enumerate(names)]

    def _issue(self, number):
        return copy.deepcopy(self.issues[number])

    def api(self, *args):
        return {"login": "triage-bot"}

    def gh_pages(self, path):
        if path.endswith("/comments"):
            return copy.deepcopy(self.comments[int(path.split("/")[2])])
        if path == "/labels":
            return self._repo_labels()
        return []

    def gh(self, method, path, body=None):
        self.writes.append((method, path, body))
        if method == "GET":
            if path == "":
                return {"id": 9876}
            return self._issue(int(path.split("/")[2]))
        if method == "POST" and path == "/labels":
            # Forgejo does not answer 422 for an existing name: it creates a
            # second label with the same name.
            self.created_labels.append(body["name"])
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
            by_id = {l["id"]: l["name"] for l in self._repo_labels()}
            for label_id in body["labels"]:
                assert isinstance(label_id, int), "labels are written by id"
                issue["labels"][:] = with_status(issue["labels"], by_id[label_id])
            return copy.deepcopy(issue["labels"])
        elif method == "DELETE" and "/labels/" in path:
            by_id = {str(l["id"]): l["name"] for l in self._repo_labels()}
            key = unquote(path.split("/labels/")[1])
            name = by_id[key]
            issue["labels"] = [l for l in issue["labels"] if l["name"] != name]
        return {}


STATUSES = (
    "status/triage",
    "status/needs-decision",
    "status/ready",
    "status/blocked",
    "status/in-progress",
)


def issue():
    # Triage's scan has already given a new issue its first status.
    return {
        "number": 7,
        "title": "Improve behavior",
        "body": "Human request",
        "state": "open",
        "labels": [{"name": "status/triage"}],
    }


def with_status(labels, name):
    """Labels after adding ``name``: a status replaces the issue's other one
    (Forgejo's exclusive scope)."""
    if name in STATUSES:
        labels = [label for label in labels if label["name"] not in STATUSES]
    if name not in {label["name"] for label in labels}:
        labels = labels + [{"name": name}]
    return labels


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
    # The direct-publication order matches the publisher's: readiness off to
    # status/triage, then the comment, then status/needs-decision.
    order = [
        prompt.index("if the issue has status/ready when you re-read it, first add status/triage"),
        prompt.index("then post or update the decision comment"),
        prompt.index("then add status/needs-decision, and only after the comment exists"),
    ]
    assert order == sorted(order)
    assert "status/needs-decision first" not in prompt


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
    assert {l["name"] for l in failing["labels"]} == {
        "status/triage", module.TRIAGE_ERROR_LABEL,
    }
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
    # A published block without a decision status is undecided (issue #46).
    repo.issues[7]["labels"] = with_status(repo.issues[7]["labels"], "status/ready")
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


def test_marking_never_creates_a_duplicate_label(run_repo):
    """Forgejo creates a second same-named label instead of answering 422."""
    module, publication, worker, repo = run_repo
    for _ in range(2):
        worker.dispatcher.deliver.side_effect = RuntimeError("offline")
        with pytest.raises(RuntimeError):
            worker.run()
        # Clear the marking by hand so the next failure marks the issue again.
        repo.issues[7]["labels"] = [{"name": "status/triage"}]
        repo.issues[2]["labels"] = [{"name": "status/triage"}]
    assert repo.created_labels.count(module.TRIAGE_ERROR_LABEL) == 1
    worker.dispatcher.deliver.side_effect = RuntimeError("offline")
    with pytest.raises(RuntimeError):
        worker.run()
    assert {l["name"] for l in repo.issues[7]["labels"]} == {
        "status/triage", module.TRIAGE_ERROR_LABEL,
    }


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
    assert {l["name"] for l in repo.issues[7]["labels"]} == {
        "status/triage", module.TRIAGE_ERROR_LABEL,
    }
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
    # A published block without a decision status is undecided (issue #46).
    repo.issues[7]["labels"] = with_status(repo.issues[7]["labels"], "status/ready")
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
    i["labels"] = [{"name": "status/ready"}]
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


LABEL_IDS = {
    "status/ready": 1,
    "priority:low": 2,
    "priority:normal": 3,
    "priority:medium": 4,
    "priority:high": 5,
    "human-label": 6,
    "status/triage": 7,
    "status/needs-decision": 8,
    "status/blocked": 9,
    "status/in-progress": 10,
}


class GitHubTransport:
    """In-memory Forgejo HTTP boundary; all triage algorithms above are real.

    Only `gh`, `gh_pages` and `api` are faked. Everything else (labels by id,
    the timeline as issue events) is the shipped client's own code, reached
    through `__getattr__`.
    """

    repository = "owner/repo"

    def __init__(self):
        self.config = {}
        self.issue = issue()
        self.comments = []
        self.timeline = []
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

    def __getattr__(self, name):
        return getattr(sys.modules["github_client"].GitHubRepository, name).__get__(self)

    def api(self, *args):
        return {"login": "triage-bot"}

    def gh_pages(self, path):
        if path == "/labels":
            return [{"id": i, "name": n} for n, i in LABEL_IDS.items()]
        if path.endswith("/timeline"):
            return copy.deepcopy(self.timeline)
        return copy.deepcopy(self.comments) if path.endswith("/comments") else []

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
        names = {i: n for n, i in LABEL_IDS.items()}
        if path == "/issues/7" and method == "PATCH":
            self.issue.update(body)
        elif path == "/issues/7/labels":
            for i in body["labels"]:
                before = {label["name"] for label in self.issue["labels"]}
                self.issue["labels"] = with_status(self.issue["labels"], names[i])
                self.timeline.extend(
                    {
                        "type": "label",
                        "body": "",
                        "label": {"name": name},
                        "user": {"login": "triage-bot"},
                    }
                    for name in sorted(
                        before - {label["name"] for label in self.issue["labels"]}
                    )
                )
                self.timeline.append(
                    {
                        "type": "label",
                        "body": "1",
                        "label": {"name": names[i]},
                        "user": {"login": "triage-bot"},
                    }
                )
            return copy.deepcopy(self.issue["labels"])
        elif "/labels/" in path and method == "DELETE":
            label_name = names[int(path.split("/labels/")[1])]
            self.issue["labels"] = [
                l
                for l in self.issue["labels"]
                if l["name"] != label_name
            ]
            self.timeline.append(
                {
                    "type": "label",
                    "body": "",
                    "label": {"name": label_name},
                    "user": {"login": "triage-bot"},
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
        "status/ready",
        "priority:low",
    }
    assert p.publish(transport, 7, digest, ready())["writes"] == 0


def test_operator_blocker_notification_is_idempotent_and_waits_in_needs_decision(triage):
    _, p, _ = triage
    t = GitHubTransport()
    t.issue["html_url"] = "https://github.com/owner/repo/issues/7"
    recommendation = {
        **decision(),
        "operator_blocker": {"action": "Choose retention limit", "owner": "@maintainer"},
    }
    digest = p.fingerprint(t.issue, [], "triage-bot")
    assert p.publish(t, 7, digest, recommendation)["writes"] > 0
    assert {label["name"] for label in t.issue["labels"]} == {
        "status/needs-decision", "priority:low",
    }
    assert "Choose retention limit" in t.comments[0]["body"]
    assert "@maintainer" in t.comments[0]["body"]
    assert t.issue["html_url"] in t.comments[0]["body"]
    writes = len(t.writes)
    assert p.publish(t, 7, digest, recommendation)["writes"] == 0
    assert len(t.writes) == writes
    # One status label per call: the decision's status went on alone.
    assert [w[2] for w in t.writes if w[1] == "/issues/7/labels"] == [
        {"labels": [LABEL_IDS["status/needs-decision"]]},
        {"labels": [LABEL_IDS["priority:low"]]},
    ]


def test_publication_leaves_the_needs_operator_flag_alone(triage):
    """`needs-operator` is the developer's question to a person, not triage's."""
    _, p, _ = triage
    t = GitHubTransport()
    t.issue["labels"].append({"name": "needs-operator"})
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
    assert "needs-operator" in {label["name"] for label in t.issue["labels"]}
    digest = p.fingerprint(t.issue, t.comments, "triage-bot")
    p.publish(t, 7, digest, ready())
    assert "needs-operator" in {label["name"] for label in t.issue["labels"]}
    assert not [w for w in t.writes if "needs-operator" in json.dumps(w)]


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


def test_station_prerequisite_does_not_escalate(triage):
    _, p, _ = triage
    t = GitHubTransport()
    digest = p.fingerprint(t.issue, [], "triage-bot")
    p.publish(t, 7, digest, decision())
    assert "status/needs-decision" in {label["name"] for label in t.issue["labels"]}
    assert "Operator action required" not in t.comments[0]["body"]


def test_decision_needed_on_a_ready_issue_goes_through_triage_first(triage):
    _, p, _ = triage
    t = GitHubTransport()
    t.issue["labels"] = [{"name": "status/ready"}]
    digest = p.fingerprint(t.issue, [], "triage-bot")
    p.publish(t, 7, digest, decision())
    assert {label["name"] for label in t.issue["labels"]} == {
        "status/needs-decision", "priority:low",
    }
    # Readiness goes first (to status/triage, which triage still owns), then
    # the questions, then the status that waits for a person; no removals.
    assert [w[:2] for w in t.writes[:3]] == [
        ("POST", "/issues/7/labels"),
        ("POST", "/issues/7/comments"),
        ("POST", "/issues/7/labels"),
    ]
    assert t.writes[0][2] == {"labels": [LABEL_IDS["status/triage"]]}
    assert t.writes[2][2] == {"labels": [LABEL_IDS["status/needs-decision"]]}
    assert not [w for w in t.writes if w[0] == "DELETE" and "/labels/" in w[1]]
    # Triage's own status/triage write is not an input: the digest holds.
    assert p.fingerprint(
        t.issue, [], "triage-bot", p.readiness_transitions(t, 7, "triage-bot")
    ) == digest


def test_a_failed_decision_comment_leaves_no_status_and_a_retry_posts_one(triage):
    """The issue never waits in status/needs-decision without its questions."""
    _, p, _ = triage
    t = GitHubTransport()
    digest = p.fingerprint(t.issue, [], "triage-bot")
    original = t.gh

    def fail_comment(method, path, body=None):
        if method == "POST" and path.endswith("/comments"):
            raise RuntimeError("transport interrupted")
        return original(method, path, body)

    t.gh = fail_comment
    with pytest.raises(RuntimeError):
        p.publish(t, 7, digest, decision())
    assert {label["name"] for label in t.issue["labels"]} == {"status/triage"}
    assert not t.writes and not t.comments
    t.gh = original
    p.publish(t, 7, digest, decision())
    assert {label["name"] for label in t.issue["labels"]} == {
        "status/needs-decision", "priority:low",
    }
    assert len(t.comments) == 1 and "Which retention limit?" in t.comments[0]["body"]


def test_publisher_refuses_an_issue_in_progress(triage):
    _, p, _ = triage
    t = GitHubTransport()
    t.issue["labels"] = [{"name": "status/in-progress"}]
    digest = p.fingerprint(t.issue, [], "triage-bot")
    with pytest.raises(ValueError, match="in progress"):
        p.publish(t, 7, digest, decision())
    assert not t.writes


@pytest.mark.parametrize("mode", ["unknown", "policy_changed", "unauthorized"])
def test_readiness_fail_closed_without_media_rules(triage, mode):
    _, p, _ = triage
    t = GitHubTransport()
    t.issue["labels"] = [{"name": "status/ready"}, {"name": "human-label"}]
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
        "status/ready",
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
    # A Forgejo timeline entry: a removed label has an empty body.
    event = {
        "id": 1,
        "type": "label",
        "body": "",
        "label": {"name": "status/ready"},
        "user": {"login": "human"},
    }
    run.gh_pages = lambda path: [event] if path.endswith("/timeline") else []
    assert p.readiness_transitions(run, 7, "triage-bot")
    event["user"]["login"] = "triage-bot"
    assert not p.readiness_transitions(run, 7, "triage-bot")
    # The operator asking for re-triage is an input too; other statuses are not.
    event["user"]["login"] = "human"
    event["label"]["name"] = "status/triage"
    assert p.readiness_transitions(run, 7, "triage-bot")
    event["label"]["name"] = "status/needs-decision"
    assert not p.readiness_transitions(run, 7, "triage-bot")
    # The old readiness label's history keeps every digest it was part of.
    event["label"]["name"] = "ready-for-dev"
    assert p.readiness_transitions(run, 7, "triage-bot")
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


def test_guarded_mode_tells_the_agent_only_the_read_tools(triage):
    """The trusted publisher writes; the agent is not handed write tools."""
    _, _, run = triage
    t = GitHubTransport()
    run.gh_pages = t.gh_pages
    run.config = {
        "triage_publisher_path": "/trusted/publisher.py",
        "triage_publisher_config_path": "/trusted/config.json",
    }
    run._submit(9876, t.issue, [t.issue])
    guarded = run.dispatcher.deliver.call_args.kwargs["prompt"]
    run.dispatcher.deliver.reset_mock()
    run.config = {}
    run._submit(9876, t.issue, [t.issue])
    legacy = run.dispatcher.deliver.call_args.kwargs["prompt"]

    for tool in ("`issue_write`", "`pull_request_write`", "`pull_request_review_write`"):
        assert tool not in guarded
        assert tool in legacy
    assert "never a write tool" in guarded and "GET only" in guarded
    assert "git push" not in guarded


def test_concurrent_labels_abort_before_write(triage):
    _, p, _ = triage
    t = GitHubTransport()
    digest = p.fingerprint(t.issue, [], "triage-bot")
    original = t.gh

    def changed(method, path, body=None):
        if method == "GET" and path == "/issues/7" and t.reads == 1:
            t.issue["labels"].append({"name": "human-label"})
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
    return {"state": state, "pull_request": {"merged": merged,
                                             "merged_at": "2026-01-01" if merged else None}}


def dep_issue(state="open"):
    # Forgejo's shape: an issue carries "pull_request": null and no close reason.
    return {"state": state, "pull_request": None}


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
        # Forgejo records no close reason, so GitHub's closed-as-not-planned
        # cannot be told apart: every closed issue is complete.
        (dep_issue("closed"), True),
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
    t.issue["labels"] = [{"name": "status/ready"}]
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
    # A published block without a decision status is undecided (issue #46).
    repo.issues[7]["labels"] = with_status(repo.issues[7]["labels"], "status/ready")
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "2"}
    ]
    worker.run()
    assert module.TRIAGE_ERROR_LABEL not in {l["name"] for l in repo.issues[7]["labels"]}
    assert not repo.comments[7]


def test_parked_issue_clears_stale_triage_error_marking(run_repo):
    """Review #7 thread: a repaired issue that triage parks must not stay marked.

    The scan drops issues with open ``Depends on:`` blockers before ``_submit``,
    so the completion-marker path never sees a parked issue. The triage-written
    dependency lines are observable proof that a turn published after the
    failure, so the stale marking is cleared even though the issue stays parked.
    """
    module, publication, worker, repo = run_repo
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "2"},
        RuntimeError("offline"),
    ]
    with pytest.raises(RuntimeError):
        worker.run()
    assert module.TRIAGE_ERROR_LABEL in {l["name"] for l in repo.issues[7]["labels"]}
    # The repaired issue is dispatched and the publisher parks it on open #99.
    failing = repo.issues[7]
    digest = module.fingerprint(failing, repo.gh_pages("/issues/7/comments"), "triage-bot")
    failing["body"], _ = publication.render(
        failing["body"], decision([99]), digest, ["99"]
    )
    worker.dependencies_complete = lambda issue: issue["number"] != 7
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "2"}
    ]
    worker.run()
    assert module.TRIAGE_ERROR_LABEL not in {l["name"] for l in failing["labels"]}
    assert not repo.comments[7]


def test_parked_issue_without_triage_written_dependencies_keeps_marking(run_repo):
    """A parked issue with no triage-written dependency lines is not proof of publication."""
    module, publication, worker, repo = run_repo
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "2"},
        RuntimeError("offline"),
    ]
    with pytest.raises(RuntimeError):
        worker.run()
    worker.dependencies_complete = lambda issue: issue["number"] != 7
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "2"}
    ]
    worker.run()
    assert module.TRIAGE_ERROR_LABEL in {l["name"] for l in repo.issues[7]["labels"]}
    assert len(repo.comments[7]) == 1


MODES = ["legacy", "cli"]


def undecided_scan(
    triage, labels=("status/triage",), comments=(), finished=False, body_edit="",
    mode="legacy", tmp_path=None,
):
    """One scan of an issue that carries the triage block and its current marker.

    `legacy` is direct mode and its `triage-source:` marker; `cli` configures the
    trusted publisher, whose completion marker is `triage-complete:`.
    """
    _, p, run = triage
    t = GitHubTransport()
    t.issue["body"] += body_edit
    t.issue["labels"] = [{"name": name} for name in labels]
    t.comments = list(comments)
    digest = p.fingerprint(t.issue, t.comments, "triage-bot")
    t.issue["body"], _ = p.render(t.issue["body"], ready(), digest)
    if mode == "cli":
        publisher = tmp_path / "publisher.py"
        config = tmp_path / "publisher.json"
        publisher.write_text("# trusted helper")
        config.write_text(json.dumps({"repos": [t.repository]}))
        run.config = {
            "triage_publisher_path": str(publisher),
            "triage_publisher_config_path": str(config),
            "triage_publisher_workspace": "shared-host",
        }
        t.issue["body"] = t.issue["body"].replace(
            p.END, f"<!-- triage-complete:{digest} -->\n{p.END}"
        )
    run.gh = t.gh
    run.gh_pages = t.gh_pages
    run.open_issues = lambda: [copy.deepcopy(t.issue)]
    run.dispatcher.delivery_finished.return_value = finished
    run.run()
    return t, run, digest


@pytest.mark.parametrize("mode", MODES)
def test_undecided_triaged_issue_is_sent_back_once_under_its_own_key(triage, mode, tmp_path):
    t, run, digest = undecided_scan(triage, mode=mode, tmp_path=tmp_path)
    call = run.dispatcher.deliver.call_args
    assert call.kwargs["delivery"] == f"{digest}:undecided"
    assert t.writes == []
    run.dispatcher.delivery_finished.assert_called_once_with(
        "9876:issue:7", f"{digest}:undecided"
    )


@pytest.mark.parametrize("mode", MODES)
def test_undecided_after_one_resend_moves_to_needs_decision(triage, mode, tmp_path):
    t, run, digest = undecided_scan(triage, finished=True, mode=mode, tmp_path=tmp_path)
    run.dispatcher.deliver.assert_not_called()
    assert [(m, path) for m, path, _ in t.writes] == [
        ("POST", "/issues/7/comments"),
        ("POST", "/issues/7/labels"),
    ]
    assert t.writes[1][2] == {"labels": [LABEL_IDS["status/needs-decision"]]}
    assert {label["name"] for label in t.issue["labels"]} == {"status/needs-decision"}
    comment = t.writes[0][2]["body"]
    assert "Triage twice ended without a decision" in comment
    assert "AI agent (OpenHands)" in comment
    assert "triage-escalated" not in comment
    assert f"<!-- triage-complete:{digest} -->" in comment


@pytest.mark.parametrize("mode", MODES)
def test_escalation_stays_out_of_the_digest_and_is_not_repeated(triage, mode, tmp_path):
    _, p, _ = triage
    t, run, digest = undecided_scan(triage, finished=True, mode=mode, tmp_path=tmp_path)
    # The escalation comment is the triage account's own output, so the digest
    # the next scan computes is unchanged and the issue is not re-triaged.
    assert p.fingerprint(t.issue, t.comments, "triage-bot") == digest
    writes = len(t.writes)
    run.open_issues = lambda: [copy.deepcopy(t.issue)]
    run.run()
    assert len(t.writes) == writes
    run.dispatcher.deliver.assert_not_called()


def test_an_answered_issue_escalated_again_is_decided_for_its_inputs(triage):
    """A person answered a status/needs-decision issue and triage again could
    not decide: the second hand-over adds no status event (the label is already
    there), so the completion marker in its comment is what stops a third."""
    _, p, _ = triage
    human = {"id": 1, "user": {"login": "human"}, "body": "More detail."}
    digest = p.fingerprint(issue(), [human], "triage-bot")
    state = {"comments": [human], "last": f"{digest}:undecided", "finished": True}
    t, run = unmarked_scan(triage, state, labels=["status/needs-decision"])
    run.dispatcher.deliver.assert_not_called()
    assert [w[1] for w in t.writes] == ["/issues/7/comments", "/issues/7/labels"]
    t, run = unmarked_scan(triage, state, labels=["status/needs-decision"])
    run.dispatcher.deliver.assert_not_called()
    assert t.writes == []


@pytest.mark.parametrize("label", ["status/ready", "status/needs-decision"])
@pytest.mark.parametrize("mode", MODES)
def test_decision_status_means_done_for_the_body_hash(triage, label, mode, tmp_path):
    t, run, _ = undecided_scan(
        triage, labels=[label], finished=True, mode=mode, tmp_path=tmp_path
    )
    run.dispatcher.deliver.assert_not_called()
    assert t.writes == []


@pytest.mark.parametrize("mode", MODES)
def test_edited_body_is_a_new_hash_with_a_fresh_resend(triage, mode, tmp_path):
    t, run, digest = undecided_scan(triage, finished=True, mode=mode, tmp_path=tmp_path)
    first = t.comments[0]
    t2, run2, digest2 = undecided_scan(
        triage, comments=[first], body_edit=" More detail.", mode=mode, tmp_path=tmp_path
    )
    assert digest2 != digest
    assert run2.dispatcher.deliver.call_args.kwargs["delivery"] == f"{digest2}:undecided"


def _published_undecided(run_repo):
    """Issue 7 carries the current triage block and no decision label."""
    module, publication, worker, repo = run_repo
    issue7 = repo.issues[7]
    digest = module.fingerprint(issue7, repo.gh_pages("/issues/7/comments"), "triage-bot")
    issue7["body"], _ = publication.render(issue7["body"], ready(), digest)
    return module, worker, repo


def _labels(repo, number=7):
    return {label["name"] for label in repo.issues[number]["labels"]}


def test_escalated_issue_gets_its_stale_triage_error_cleared(run_repo):
    module, worker, repo = _published_undecided(run_repo)
    worker.dispatcher.delivery_finished.return_value = True
    worker.run()
    assert "status/needs-decision" in _labels(repo)
    escalation = list(repo.comments[7])
    assert len(escalation) == 1
    # A later transient failure marks the escalated issue ...
    worker._mark_triage_error(repo.issues[7], "transient")
    assert module.TRIAGE_ERROR_LABEL in _labels(repo)
    # ... and the next healthy scan clears it, keeping the escalation comment.
    worker.run()
    assert module.TRIAGE_ERROR_LABEL not in _labels(repo)
    assert "status/needs-decision" in _labels(repo)
    assert repo.comments[7] == escalation


def test_undecided_resend_keeps_the_triage_error_marking(run_repo):
    module, worker, repo = _published_undecided(run_repo)
    worker.dispatcher.delivery_finished.return_value = False
    worker._mark_triage_error(repo.issues[7], "transient")
    worker.run()
    # The re-send was dispatched but its publication is not observable yet, so
    # the failure signal stays (the rule #64 sets for a fresh dispatch).
    assert module.TRIAGE_ERROR_LABEL in _labels(repo)
    assert any(
        c.kwargs["delivery"].endswith(":undecided")
        for c in worker.dispatcher.deliver.call_args_list
    )


def test_decided_issue_gets_its_stale_triage_error_cleared(run_repo):
    module, worker, repo = _published_undecided(run_repo)
    repo.issues[7]["labels"] = with_status(repo.issues[7]["labels"], "status/ready")
    worker._mark_triage_error(repo.issues[7], "transient")
    worker.run()
    assert module.TRIAGE_ERROR_LABEL not in _labels(repo)
    assert "status/ready" in _labels(repo)


# An open issue with no triage block at all: the run that handled it finished
# without publishing (for example it was rate limited).


def unmarked_scan(triage, state, labels=("status/triage",), body_edit=""):
    """One scan of an issue with no block; `state` plays the dispatcher's record."""
    _, p, run = triage
    t = GitHubTransport()
    t.issue["body"] += body_edit
    t.issue["labels"] = [{"name": name} for name in labels]
    t.comments = state.setdefault("comments", [])
    run.gh = t.gh
    run.gh_pages = t.gh_pages
    run.open_issues = lambda: [copy.deepcopy(t.issue)]
    sent = state.setdefault("sent", set())
    run.dispatcher.delivery_sent.side_effect = lambda s, d: state.get("last") == d
    run.dispatcher.delivery_finished.side_effect = lambda s, d: (
        state.get("last") == d and state.get("finished", False)
    )

    def deliver(subject, delivery, prompt):
        state["last"] = delivery
        sent.add(delivery)
        return {"disposition": "created", "conversation_id": "c"}

    run.dispatcher.deliver.side_effect = deliver
    run.dispatcher.deliver.reset_mock()
    run.run()
    state["comments"] = t.comments
    return t, run


def test_unmarked_undecided_issue_is_resent_once_then_escalated_once(triage):
    state = {}
    t, run = unmarked_scan(triage, state)
    assert run.dispatcher.deliver.call_count == 1
    plain = state["last"]
    assert not plain.endswith(":undecided")
    # Still running: the next scan must not start anything.
    t, run = unmarked_scan(triage, state)
    assert run.dispatcher.deliver.call_count == 1  # deduplicated by the dispatcher
    assert state["last"] == plain
    # Finished without publishing: re-sent under the undecided key.
    state["finished"] = True
    t, run = unmarked_scan(triage, state)
    assert state["last"] == plain + ":undecided"
    assert t.writes == []
    # The re-send is still running, then finished with nothing published.
    state["finished"] = False
    t, run = unmarked_scan(triage, state)
    assert run.dispatcher.deliver.call_args.kwargs["delivery"] == plain + ":undecided"
    assert t.writes == []
    state["finished"] = True
    t, run = unmarked_scan(triage, state)
    run.dispatcher.deliver.assert_not_called()
    assert [(m, path) for m, path, _ in t.writes] == [
        ("POST", "/issues/7/comments"),
        ("POST", "/issues/7/labels"),
    ]
    assert "AI agent (OpenHands)" in t.writes[0][2]["body"]
    assert {label["name"] for label in t.issue["labels"]} == {"status/needs-decision"}
    # Later scans of the unchanged issue write nothing and send nothing.
    t, run = unmarked_scan(triage, state, labels=["status/needs-decision"])
    run.dispatcher.deliver.assert_not_called()
    assert t.writes == []


def test_unmarked_issue_someone_made_ready_is_resent_once_never_escalated(triage):
    state = {}
    unmarked_scan(triage, state, labels=["status/ready"])
    plain = state["last"]
    state["finished"] = True
    t, run = unmarked_scan(triage, state, labels=["status/ready"])
    assert state["last"] == plain + ":undecided"
    assert t.writes == []
    t, run = unmarked_scan(triage, state, labels=["status/ready"])
    run.dispatcher.deliver.assert_not_called()
    assert t.writes == []
    assert {label["name"] for label in t.issue["labels"]} == {"status/ready"}


def test_unmarked_edited_body_gets_a_fresh_resend(triage):
    state = {}
    unmarked_scan(triage, state)
    state["finished"] = True
    unmarked_scan(triage, state)
    unmarked_scan(triage, state)  # escalated
    comments = state["comments"]
    edited = {"comments": comments}
    unmarked_scan(triage, edited, body_edit=" More detail.")
    assert not edited["last"].endswith(":undecided")
    edited["finished"] = True
    unmarked_scan(triage, edited, body_edit=" More detail.")
    assert edited["last"].endswith(":undecided")


def test_publisher_exits_nonzero_on_a_403_rate_limit(triage, tmp_path, monkeypatch, capsys):
    _, p, _ = triage
    t = GitHubTransport()
    t.token = "secret-token"
    digest = p.fingerprint(t.issue, [], "triage-bot")
    real = t.gh

    def gh(method, path, body=None):
        if method != "GET":
            raise HTTPError(path, 403, "rate limit exceeded", {}, None)
        return real(method, path, body)

    t.gh = gh
    config = tmp_path / "c.json"
    config.write_text(json.dumps({"repos": [t.repository]}))
    rec = tmp_path / "r.json"
    rec.write_text(json.dumps(ready()))
    monkeypatch.setattr(p, "GitHubRepository", lambda *a, **k: t)
    monkeypatch.setattr(
        sys,
        "argv",
        ["p", "--config", str(config), "--repository", t.repository, "--number", "7",
         "--expected", digest, "--recommendation", str(rec),
         "--github-token-secret", "X"],
    )
    with pytest.raises(SystemExit) as stopped:
        p.main()
    assert stopped.value.code == 1
    captured = capsys.readouterr()
    assert "403" in captured.err
    assert "secret-token" not in captured.err
    assert captured.out == ""


def test_direct_prompt_keeps_triage_off_other_stations_labels(triage):
    # Task 6.1's chained run (27 Dec): triage on Qwen re-added `stalled` from its input after
    # the watchdog had removed it.
    _, _, run = triage
    run.open_issues = lambda: [issue()]
    run.run()
    prompt = run.dispatcher.deliver.call_args.kwargs["prompt"]
    for text in ("Add or remove only the labels you are changing",
                 "never send the issue's whole label list",
                 "`stalled` belongs to the watchdog and `needs-operator` to the developer: never "
                 "add or remove either"):
        assert text in prompt, text


def test_direct_prompt_stops_on_an_issue_the_developer_took(triage):
    # Task 6.1's chained run 4c179bee (27 Dec): the operator made M status/ready, triage's
    # first scan sent it (ready with no triage marker is sent once more), the developer then
    # took it, and the triage agent on Qwen published from its input's stale labels: it added
    # status/triage over status/in-progress, then status/needs-decision.
    _, _, run = triage
    run.open_issues = lambda: [issue()]
    run.run()
    prompt = run.dispatcher.deliver.call_args.kwargs["prompt"]
    for text in ("Before your first write, re-read the issue: the labels in your input are a "
                 "snapshot from when this run was sent.",
                 "If it is now closed or in status/in-progress, the developer took it while you "
                 "ran and it is no longer triage's: stop and write nothing",
                 "if the issue has status/ready when you re-read it, first add status/triage"):
        assert text in prompt, text


def test_direct_prompt_parks_with_no_status_unless_a_person_must_answer(triage):
    # Decisions 160 and 161 (task 6.1's run 4c179bee): parking showed status/needs-decision
    # between two scans with no question for a person.
    _, _, run = triage
    run.open_issues = lambda: [issue()]
    run.run()
    prompt = run.dispatcher.deliver.call_args.kwargs["prompt"]
    for text in ("operator_blocker null unless a person must also answer something",
                 "with an operator blocker the issue shows status/needs-decision at once",
                 "When an open dependency is the only thing stopping the issue (operator_blocker "
                 "null), add no other status label: the scanner sets status/blocked",
                 "or status/blocked instead when an open dependency is the only thing stopping "
                 "the issue, never status/triage or status/needs-decision then"):
        assert text in prompt, text
