"""Exercise shipped triage parsing, rendering, guards and delivery contracts."""

import copy
import importlib
import json
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.parse import unquote

import pytest
import github_client
from github_automation_helpers import ROOT, worker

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
    run.gh = lambda method, path, *args: [] if "/dependencies?" in path else {"id": 9876}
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
        self.timelines = {n: [] for n in self.issues}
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
        if path.endswith("/timeline"):
            return copy.deepcopy(self.timelines[int(path.split("/")[2])])
        if path == "/labels":
            return self._repo_labels()
        return []

    def gh(self, method, path, body=None):
        self.writes.append((method, path, body))
        if method == "GET":
            if path == "":
                return {"id": 9876}
            if "/dependencies?" in path:
                return []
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


@pytest.mark.parametrize("starting_status", ["status/triage", "status/ready", "status/blocked"])
def test_triage_does_not_dispatch_after_developer_claims_stale_snapshot(triage, starting_status):
    _, _, run = triage
    snapshot = {**issue(), "labels": [{"name": starting_status}]}
    claimed = {**snapshot, "labels": [{"name": "status/in-progress"}]}
    read = run.gh
    run.gh = lambda method, path, *args: claimed if path == "/issues/7" else read(method, path, *args)

    run._submit(9876, snapshot, [snapshot])

    run.dispatcher.deliver.assert_not_called()


def test_triage_does_not_dispatch_when_a_stale_blocked_snapshot_is_now_ready(triage):
    _, _, run = triage
    snapshot = {**issue(), "labels": [{"name": "status/blocked"}]}
    published = {**snapshot, "labels": [{"name": "status/ready"}]}
    read = run.gh
    run.gh = lambda method, path, *args: published if path == "/issues/7" else read(method, path, *args)

    run._submit(9876, snapshot, [snapshot])

    run.dispatcher.deliver.assert_not_called()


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
    dependency, human = prompt.split("Dependency-only case", 1)[1].split("Human decision case", 1)
    assert "add status/blocked as its only status label in one call" in dependency
    assert "Forgejo replaces status/ready automatically" in dependency
    assert "Never remove it separately or add status/triage or status/needs-decision" in dependency
    # A comment is not a record: the read-back precedes any claim in the comment.
    assert "BEFORE any decision comment" in prompt
    assert "read them back, and only then post the decision comment" in dependency
    assert "confirm every open prerequisite is listed. Only then may a comment say" in prompt
    assert "do not claim they were recorded" in prompt
    assert "after the decision comment and before the status" not in prompt
    assert human.index("add status/triage first") < human.index("post or update the decision comment")
    assert human.index("post or update the decision comment") < human.index("Add status/needs-decision")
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
        {"dependencies": ["lib#28"]},
        {"dependencies": ["#0"]},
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
        # Other issues and pull requests, by ``owner/repo#N``, as Forgejo
        # answers them; and issue #7's Forgejo dependencies ("blocked by").
        self.others = {}
        self.issue_dependencies = []
        self.timeline = []
        self.next_comment_id = 100
        self.permissions = {}

    def __getattr__(self, name):
        return getattr(sys.modules["github_client"].GitHubRepository, name).__get__(self)

    def api(self, method, path, *args, **kwargs):
        match = re.fullmatch(r"/repos/([^/]+/[^/]+)/issues/(\d+)", path)
        if match:
            ref = f"{match[1]}#{match[2]}"
            if ref not in self.others:
                raise HTTPError(path, 404, "Not Found", {}, None)
            return copy.deepcopy(self.others[ref])
        return {"login": "triage-bot"}

    def other(self, ref, state="open", pull=False):
        """Make ``owner/repo#N`` exist, as Forgejo's issue object."""
        repository, number = ref.split("#")
        self.others[ref] = {
            "number": int(number),
            "state": state,
            "title": f"Prerequisite {ref}",
            "html_url": f"http://forgejo/{repository}/issues/{number}",
            "repository": {"full_name": repository},
            "pull_request": {"merged": False} if pull else None,
            "comments": [],
        }
        for entry in self.issue_dependencies:
            if dependency_key(entry) == ref:
                entry.update(copy.deepcopy(self.others[ref]))
        return self.others[ref]

    def prerequisite_comments(self, repository, number):
        return copy.deepcopy(self.others[f"{repository}#{number}"]["comments"])

    def gh_pages(self, path):
        if path == "/labels":
            return [{"id": i, "name": n} for n, i in LABEL_IDS.items()]
        if path.endswith("/timeline"):
            return copy.deepcopy(self.timeline)
        return copy.deepcopy(self.comments) if path.endswith("/comments") else []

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
            if path.startswith("/issues/7/dependencies?"):
                return copy.deepcopy(self.issue_dependencies) if path.endswith("page=1") else []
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
        if path == "/issues/7/dependencies" and method == "POST":
            ref = f"{body['owner']}/{body['repo']}#{body['index']}"
            if any(dependency_key(e) == ref for e in self.issue_dependencies):
                # Forgejo answers a duplicate with 500.
                raise HTTPError(path, 500, "Internal Server Error", {}, None)
            self.issue_dependencies.append(copy.deepcopy(self.others[ref]))
            self.timeline.append({
                "id": 1000 + len(self.timeline), "type": "add_dependency",
                "user": {"login": "triage-bot"},
                "dependent_issue": copy.deepcopy(self.others[ref]),
            })
            return {}
        if path == "/issues/7/dependencies" and method == "DELETE":
            raise AssertionError("triage never removes a dependency")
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
    event["user"]["login"] = "custom-developer"
    event["created_at"] = "2026-12-29T12:00:00Z"
    claim = {
        **event,
        "id": 2,
        "body": "1",
        "created_at": "2026-12-29T12:00:01Z",
        "label": {"name": "status/in-progress"},
        "user": {"login": "custom-developer"},
    }
    event["created_at"] = "2026-12-29T12:00:00Z"
    run.gh_pages = lambda path: [event, claim] if path.endswith("/timeline") else []
    assert not p.readiness_transitions(run, 7, "triage-bot")
    event["user"]["login"] = "factory-admin"
    assert p.readiness_transitions(run, 7, "triage-bot")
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


# --- Prerequisites are Forgejo dependencies (forgejo-dependencies change,
# --- tasks 1.1, 2.1-2.3): read from Forgejo, written by triage, never text ----


def dependency_key(entry):
    return github_client.dependency_ref(entry)


def entry(ref, state="open", pull=False):
    repository, number = ref.split("#")
    return {
        "number": int(number), "state": state,
        "repository": {"full_name": repository},
        "pull_request": {"merged": False} if pull else None,
    }


# What Forgejo lists for a dependency the reader cannot see.
HIDDEN = {"number": 0, "title": "", "state": "", "repository": None}


def dependency_repo(entries):
    """A bare repository whose dependencies list answers ``entries``."""
    repo = object.__new__(github_client.GitHubRepository)
    repo.repository = "owner/repo"
    repo.gh = lambda method, path, body=None: (
        copy.deepcopy(entries) if "/dependencies?" in path and path.endswith("page=1") else []
    )
    return repo


@pytest.mark.parametrize(
    "entries,expected",
    [
        ([], True),
        ([entry("owner/repo#28", pull=True)], False),  # an open pull request
        ([entry("owner/repo#28", "closed", pull=True)], True),  # closed, merged or not
        # Forgejo records no close reason: every closed issue is complete.
        ([entry("owner/repo#28", "closed")], True),
        ([entry("other/lib#3")], False),  # another repository
        ([entry("owner/repo#28", "closed"), entry("other/lib#3")], False),
        ([HIDDEN], False),  # unreadable counts as open
        ([entry("owner/repo#28", "closed"), HIDDEN], False),
    ],
)
def test_dependencies_complete_reads_forgejo_dependencies(entries, expected):
    assert dependency_repo(entries).dependencies_complete({"number": 7}) is expected


def test_a_depends_on_line_blocks_nothing():
    body = "Depends on: #28\nDepends on: other/lib#3"
    assert dependency_repo([]).dependencies_complete({"number": 7, "body": body}) is True


def test_references_resolve_to_a_repository_and_number():
    repo = dependency_repo([])
    assert repo.resolve_reference(28) == ("owner/repo", 28)
    assert repo.resolve_reference("#28") == ("owner/repo", 28)
    assert repo.resolve_reference("other/lib#3") == ("other/lib", 3)
    for bad in ("owner/repo28", "lib#3", "#0", "x", "other/lib#", "0"):
        with pytest.raises(ValueError):
            repo.resolve_reference(bad)


def test_fingerprint_moves_when_a_prerequisite_closes(triage):
    _, p, _ = triage
    base = issue()
    waiting = p.fingerprint(base, [], "triage-bot", prerequisites=[("owner/repo", 28, "open")])
    done = p.fingerprint(base, [], "triage-bot", prerequisites=[("owner/repo", 28, "closed")])
    assert waiting != done
    # An issue with no dependencies keeps the historical digest.
    assert p.fingerprint(base, [], "triage-bot") == p.fingerprint(
        base, [], "triage-bot", prerequisites=[]
    )
    # A Depends on line is author text like any other: it is no prerequisite.
    lined = {**base, "body": base["body"] + "\nDepends on: #28"}
    assert p.fingerprint(lined, [], "triage-bot") != p.fingerprint(
        base, [], "triage-bot", prerequisites=[("owner/repo", 28, "open")]
    )


def test_prerequisite_states_are_sorted_and_count_hidden_entries(triage):
    _, p, _ = triage
    repo = dependency_repo([
        entry("Other/Lib#3", "closed"), HIDDEN, entry("owner/repo#28"),
    ])
    assert p.prerequisite_states(repo, 7) == [
        ("", 0, ""), ("other/lib", 3, "closed"), ("owner/repo", 28, "open"),
    ]


def test_render_writes_no_dependency_text(triage):
    _, p, _ = triage
    body, comment = p.render("Request\n", ready(deps=[28]), "a" * 64)
    assert "Depends on" not in body and "### Dependencies" not in body
    assert comment is None
    # A decision_needed decision leaves no managed section and links each
    # prerequisite in its comment.
    body, comment = p.render(
        body, decision(deps=["other/lib#3"]), "b" * 64,
        [("other/lib#3", "http://forgejo/other/lib/issues/3")],
    )
    assert p.START not in body and body.startswith("Request\n")
    assert "[other/lib#3](http://forgejo/other/lib/issues/3)" in comment
    assert "Depends on" not in comment


@pytest.mark.parametrize(
    "deps", [[28], ["28"], ["#28"], ["owner/repo#28"], [28, "owner/repo#28"]]
)
def test_recommendation_dependencies_take_numbers_and_references(triage, deps):
    _, p, _ = triage
    assert p.parse_recommendation(ready(deps=deps))["dependencies"][0] in (28, "28", "#28", "owner/repo#28")


def _scan_digest(p, t):
    return p.fingerprint(
        t.issue, t.comments, "triage-bot",
        policy=t.config.get("triage_readiness_policies"),
        prerequisites=p.prerequisite_states(t, 7),
        completed_prerequisites=p.completed_prerequisite_context(t, 7),
    )


def _marker_present(t, marker):
    return marker in t.issue["body"] or any(
        marker in (c.get("body") or "") for c in t.comments
    )


def test_parked_issue_retried_once_when_its_prerequisite_closes(triage):
    """Park on an open pull request, stay parked while it is open, re-triage
    once it closes, then stay quiet on unchanged inputs.

    Drives the real publish, the real dependency gate and the real digest.
    """
    _, p, _ = triage
    t = GitHubTransport()
    t.other("owner/repo#28", pull=True)
    complete = lambda: github_client.GitHubRepository.dependencies_complete(t, t.issue)

    # Scan 1: no dependency yet; triage parks the issue on #28.
    assert complete()
    park_digest = _scan_digest(p, t)
    result = p.publish(t, 7, park_digest, decision(deps=[28]))
    assert result["prerequisites_added"] == ["owner/repo#28"]
    assert [dependency_key(e) for e in t.issue_dependencies] == ["owner/repo#28"]
    assert "Depends on" not in t.issue["body"]
    assert "[owner/repo#28](http://forgejo/owner/repo/issues/28)" in t.comments[0]["body"]
    # The receipt is keyed to the digest the run started from.
    assert f"<!-- triage-complete:{park_digest} -->" in t.comments[0]["body"]

    # Scan 2: the prerequisite is open, so the gate parks the issue.
    assert not complete()

    # #28 closes: the gate passes and the digest moved, so it is sent again.
    t.other("owner/repo#28", "closed", pull=True)
    assert complete()
    re_digest = _scan_digest(p, t)
    assert re_digest != park_digest
    assert not _marker_present(t, f"<!-- triage-source:{re_digest} -->")
    p.publish(t, 7, re_digest, ready())
    # The closed dependency stays, as history; nothing removed it.
    assert [dependency_key(e) for e in t.issue_dependencies] == ["owner/repo#28"]
    assert f"<!-- triage-complete:{re_digest} -->" in t.issue["body"]

    # Scan 4: unchanged inputs keep that digest, so nothing is sent.
    assert _scan_digest(p, t) == re_digest
    assert _marker_present(t, f"<!-- triage-source:{re_digest} -->")


def test_republishing_does_not_write_a_listed_dependency_again(triage):
    _, p, _ = triage
    t = GitHubTransport()
    t.other("owner/repo#28")
    t.other("other/lib#3")
    p.publish(t, 7, _scan_digest(p, t), decision(deps=[28]))
    written = [w for w in t.writes if w[1] == "/issues/7/dependencies"]
    assert len(written) == 1
    # Decided again, waiting for #28 (already listed) and other/lib#3.
    result = p.publish(t, 7, _scan_digest(p, t), decision(deps=["#28", "other/lib#3"]))
    assert result["prerequisites_added"] == ["other/lib#3"]
    written = [w for w in t.writes if w[1] == "/issues/7/dependencies"]
    assert [w[2] for w in written] == [
        {"owner": "owner", "repo": "repo", "index": 28},
        {"owner": "other", "repo": "lib", "index": 3},
    ]
    assert sorted(dependency_key(e) for e in t.issue_dependencies) == [
        "other/lib#3", "owner/repo#28",
    ]


def test_a_closed_prerequisite_is_linked_but_not_written(triage):
    _, p, _ = triage
    t = GitHubTransport()
    t.other("owner/repo#28", "closed")
    result = p.publish(t, 7, _scan_digest(p, t), decision(deps=[28]))
    assert result["prerequisites_added"] == []
    assert t.issue_dependencies == []
    assert "owner/repo#28" in t.comments[0]["body"]


@pytest.mark.parametrize("deps", [[7], ["owner/repo#7"], ["other/hidden#5"], [99]])
def test_the_publisher_refuses_itself_and_unreadable_prerequisites(triage, deps):
    _, p, _ = triage
    t = GitHubTransport()
    t.other("owner/repo#28")
    t.other("owner/repo#7")  # the issue itself is readable, as on Forgejo
    with pytest.raises(ValueError):
        p.publish(t, 7, _scan_digest(p, t), decision(deps=[28, *deps]))
    # Refused before any write.
    assert t.writes == []


def test_the_publisher_never_removes_a_dependency(triage):
    _, p, _ = triage
    t = GitHubTransport()
    t.other("owner/repo#28")
    t.issue_dependencies.append(copy.deepcopy(t.others["owner/repo#28"]))
    # A person added #28; triage decides the issue waits for nothing. The
    # transport raises on any dependency DELETE.
    p.publish(t, 7, _scan_digest(p, t), ready())
    assert [dependency_key(e) for e in t.issue_dependencies] == ["owner/repo#28"]


def test_a_dependency_added_while_triage_ran_stops_the_publication(triage):
    _, p, _ = triage
    t = GitHubTransport()
    t.other("owner/repo#28")
    digest = _scan_digest(p, t)
    t.issue_dependencies.append(copy.deepcopy(t.others["owner/repo#28"]))
    with pytest.raises(ValueError, match="Human inputs changed"):
        p.publish(t, 7, digest, ready())
    assert t.writes == []


def test_direct_mode_delivers_a_parked_issue_exactly_once(triage):
    """Direct mode, the production mode: park on a prerequisite, stay parked
    while it is open, re-triage once when it closes, then stay quiet.

    A stand-in for the agent writes what the prompt tells it to: the decision
    comment ending in the prompt's marker, and the prerequisite as a Forgejo
    dependency.
    """
    _, p, run = triage
    t = GitHubTransport()
    t.other("owner/repo#28", pull=True)
    run.repository = t.repository
    run.config = {}
    run.api = t.api
    run.gh = t.gh
    run.gh_pages = t.gh_pages
    run.prerequisite_comments = t.prerequisite_comments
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
        before = len(keys)
        run.run()
        return keys[before:]

    def agent_publishes(rec):
        prompt = run.dispatcher.deliver.call_args.kwargs["prompt"]
        digest = re.search(r"Expected input digest: ([a-f0-9]{64})", prompt).group(1)
        # Direct mode keys the marker to the input digest.
        assert f"<!-- triage-source:{digest} -->" in prompt
        body, comment = p.render(t.issue["body"], rec, digest)
        t.issue["body"] = body
        t.comments = [c for c in t.comments if not p.owned_comment(c, "triage-bot")]
        if comment:
            t.gh("POST", "/issues/7/comments", {"body": comment})
        for ref in rec["dependencies"]:
            github_client.GitHubRepository.add_prerequisites(t, 7, [ref])
        # As the prompt says (decisions 160, 161): parking on an open prerequisite with no
        # operator blocker adds no status; the scan sets status/blocked.
        if rec["decision"] == "ready":
            t.issue["labels"] = with_status(t.issue["labels"], "status/ready")
        elif rec["operator_blocker"] or not rec["dependencies"]:
            t.issue["labels"] = with_status(t.issue["labels"], "status/needs-decision")

    assert len(scan()) == 1
    agent_publishes(decision(deps=[28]))
    assert [dependency_key(e) for e in t.issue_dependencies] == ["owner/repo#28"]
    # The prerequisite is open: blocked, nothing sent, twice.
    assert scan() == []
    assert {l["name"] for l in t.issue["labels"]} >= {"status/blocked"}
    assert scan() == []
    t.other("owner/repo#28", "closed", pull=True)
    # Closed: sent exactly once more.
    assert len(scan()) == 1
    agent_publishes(ready())
    assert scan() == []
    assert len(keys) == 2


def test_direct_prompt_tells_the_agent_to_record_prerequisites_in_forgejo(triage):
    _, _, run = triage
    run.open_issues = lambda: [issue()]
    run.run()
    prompt = run.dispatcher.deliver.call_args.kwargs["prompt"]
    for text in (
        "`issue_read` `method: \"get_blocked_by\"`",
        "`method: \"add_dependency\"` with `dependency_type: \"blocked_by\"`",
        "`related_owner`, `related_repo`, `related_issue_number`",
        "Never add a dependency on this issue itself",
        "never add one it already lists",
        "never call `remove_dependency`",
        "owner/repo#N",
        "read that issue and its human comments using gitea-mcp",
        "Use the recorded decision in the readiness criteria",
        '"forgejo_dependencies": []',
    ):
        assert text in prompt, text
    assert "Depends on" not in prompt


def test_the_triage_skill_never_mentions_depends_on_lines():
    found = subprocess.run(
        ["git", "grep", "-n", "Depends on", "--", "skills/github-issue-triage"],
        cwd=ROOT, text=True, capture_output=True, check=False,
    )
    assert found.stdout == ""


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


def _parked_after_a_failure(run_repo, added_by):
    module, publication, worker, repo = run_repo
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "2"},
        RuntimeError("offline"),
    ]
    with pytest.raises(RuntimeError):
        worker.run()
    assert module.TRIAGE_ERROR_LABEL in {l["name"] for l in repo.issues[7]["labels"]}
    # The repaired issue is parked on open #99: a Forgejo dependency added
    # after the triage-error comment (one id sequence for both).
    repo.timelines[7] = [{
        "id": 1000, "type": "add_dependency", "user": {"login": added_by},
        "created_at": "2026-12-27T00:00:00Z",
        "dependent_issue": entry("owner/repo#99"),
    }]
    worker.dependencies_complete = lambda issue: issue["number"] != 7
    worker.dispatcher.deliver.side_effect = [
        {"disposition": "created", "conversation_id": "2"}
    ]
    worker.run()
    return module, repo


def test_parked_issue_clears_stale_triage_error_marking(run_repo):
    """A repaired issue that triage parks must not stay marked.

    The scan blocks an issue with an open prerequisite before ``_submit``, so
    the completion-marker path never sees it. A dependency triage's own
    account added after its error comment is observable proof that a turn
    published after the failure, so the stale marking is cleared even though
    the issue stays parked.
    """
    module, repo = _parked_after_a_failure(run_repo, "triage-bot")
    assert module.TRIAGE_ERROR_LABEL not in {l["name"] for l in repo.issues[7]["labels"]}
    assert not repo.comments[7]


def test_parked_issue_without_triage_written_dependencies_keeps_marking(run_repo):
    """A dependency a person added is not proof that triage published."""
    module, repo = _parked_after_a_failure(run_repo, "operator")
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
                 "ran and it is no longer triage's: stop and write nothing"):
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
                 "Dependency-only case (operator_blocker is null)",
                 "record them and let the scanner set status/blocked",
                 "Never remove it separately or add status/triage or status/needs-decision"):
        assert text in prompt, text


def test_prompt_parks_a_partly_unclear_issue_as_a_whole(triage):
    # Plan 276 F-D26 (task 6.1's runs on Qwen and Claude): an issue known at the start to be
    # partly unclear waits as a whole; triage never grants ready for only its clear part.
    _, _, run = triage
    run.open_issues = lambda: [issue()]
    run.run()
    prompt = run.dispatcher.deliver.call_args.kwargs["prompt"]
    assert ("If any part of the issue waits on an open decision or prerequisite, the issue is "
            "not ready as a whole: park all of it on that prerequisite, and never grant "
            "readiness for only the clear part.") in prompt
