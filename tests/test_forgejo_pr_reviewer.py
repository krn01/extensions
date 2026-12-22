import json
from unittest.mock import Mock

from github_automation_helpers import worker
import pytest


def test_forgejo_transport_uses_fixture_endpoint_and_token(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    run = object.__new__(module.PullRequestReviewer)
    run.provider = "forgejo"
    run.repository = "pilot-owner/factory-fixture"
    run.token = "fixture-token"
    captured = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b'{"id": 1, "login": "reviewer-a"}'

    def open_url(request, timeout):
        captured["url"] = request.full_url
        captured["method"] = request.method
        captured["auth"] = request.get_header("Authorization")
        captured["body"] = request.data
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setattr(module.urllib.request, "urlopen", open_url)
    result = run.gh("POST", "/pulls/1/reviews", {"commit_id": "abc", "event": "APPROVED"})

    assert result["login"] == "reviewer-a"
    assert captured == {
        "url": "http://127.0.0.1:31877/api/v1/repos/pilot-owner/factory-fixture/pulls/1/reviews",
        "method": "POST",
        "auth": "token fixture-token",
        "body": json.dumps({"commit_id": "abc", "event": "APPROVED"}).encode(),
        "timeout": 90,
    }


def test_forgejo_route_rejects_nonfixture_and_wrong_endpoint(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    run = object.__new__(module.PullRequestReviewer)
    run.provider = "forgejo"
    run.repository = "other/repo"
    run.config = {
        "provider": "forgejo",
        "forgejo_api_url": module.PullRequestReviewer.FORGEJO_API,
        "forgejo_token_secret": "FORGEJO_REVIEWER_TOKEN",
    }
    monkeypatch.setattr(module.GitHubRepository, "__init__", lambda self, *a, **kw: None)

    import pytest

    with pytest.raises(ValueError, match="restricted to the private pilot fixture"):
        module.PullRequestReviewer.__init__(run)

    run.repository = module.PullRequestReviewer.FORGEJO_FIXTURE
    run.config["forgejo_api_url"] = "http://example.invalid/api/v1"
    with pytest.raises(ValueError, match="approved loopback staging endpoint"):
        module.PullRequestReviewer.__init__(run)


@pytest.mark.parametrize(
    ("native_state", "expected"),
    [
        ("pending", ("waiting", ["Fixture CI / exact-head (pull_request)"])),
        ("failure", ("blocked", ["Fixture CI / exact-head (pull_request)"])),
        ("error", ("blocked", ["Fixture CI / exact-head (pull_request)"])),
        ("success", ("green", [])),
        (None, ("waiting", ["Fixture CI / exact-head (pull_request)"])),
    ],
)
def test_forgejo_status_gate_classifies_exact_head(
    tmp_path, monkeypatch, native_state, expected
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    run = object.__new__(module.PullRequestReviewer)
    run.provider = "forgejo"
    run.repository = "pilot-owner/factory-fixture"
    run.gh = lambda method, path: {
        "statuses": ([{"context": run.FORGEJO_REQUIRED_STATUS, "state": native_state}]
                     if native_state else [])
    }

    assert run._classify_check_runs({"number": 1, "head": {"sha": "abc"}}) == expected


@pytest.mark.parametrize(
    ("native_state", "should_dispatch"),
    [("pending", False), ("failure", False), ("success", True)],
)
def test_forgejo_scheduled_scan_gates_on_native_ci(
    tmp_path, monkeypatch, native_state, should_dispatch
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    run = object.__new__(module.PullRequestReviewer)
    run.provider = "forgejo"
    run.repository = module.PullRequestReviewer.FORGEJO_FIXTURE
    run.config = {"forgejo_expected_login": "reviewer-a"}
    run.github_login = "reviewer-a"
    pr = {
        "number": 1,
        "head": {"sha": "head-a"},
        "labels": [],
        "requested_reviewers": [],
        "draft": False,
        "created_at": "2026-12-22T00:00:00Z",
    }

    def request(method, path, body=None):
        if path == "":
            return {"id": 99}
        if path == "/pulls/1":
            return pr
        if path == "/commits/head-a/status":
            return {
                "statuses": ([{"context": run.FORGEJO_REQUIRED_STATUS, "state": native_state}]
                             if native_state else [])
            }
        raise AssertionError((method, path))

    run.gh = request
    run.api = lambda method, path: {"login": "reviewer-a"}
    run.gh_pages = lambda _path: []
    run._scan_candidates = lambda _prs, _label: [pr]
    run._staging_wait_state = lambda _pr: (None, None)
    run._outstanding_review_request = lambda _pr: False
    run._has_current_head_review = lambda *_args: False
    run._reviewed_current_head_without_clarification = lambda *_args: None
    run.dispatcher = Mock()
    run.dispatcher.deliver.return_value = {"disposition": "created", "conversation_id": "c"}

    run.run()

    assert run.dispatcher.deliver.called is should_dispatch


def test_forgejo_route_rejects_wrong_identity_before_reading_a_pr(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    run = object.__new__(module.PullRequestReviewer)
    run.provider = "forgejo"
    run.repository = "pilot-owner/factory-fixture"
    run.config = {"forgejo_expected_login": "reviewer-a"}
    calls = []
    run.api = lambda method, path: calls.append((method, path)) or {"login": "reviewer-b"}

    with pytest.raises(RuntimeError, match="does not match the configured reviewer identity"):
        run.run()

    assert calls == [("GET", "/user")]


def test_forgejo_label_trigger_never_uses_github_label_events(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    run = object.__new__(module.PullRequestReviewer)
    run.provider = "forgejo"
    monkeypatch.setattr(
        module.workflow,
        "_latest_trigger_label_event",
        lambda *_args: pytest.fail("Forgejo credential reached the GitHub API helper"),
    )

    assert run.latest_label_event(1) is None
