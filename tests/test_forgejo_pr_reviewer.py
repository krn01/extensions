import json
from github_automation_helpers import worker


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


def test_forgejo_uses_native_statuses_without_github_check_apis(tmp_path, monkeypatch):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    run = object.__new__(module.PullRequestReviewer)
    run.provider = "forgejo"
    run.repository = "pilot-owner/factory-fixture"
    run.gh = lambda method, path: {"statuses": [{"context": "Fixture CI", "state": "success"}]}

    assert run.statuses("abc") == {"Fixture CI": "success"}
    assert run.check_runs("abc") == []
    assert run.workflow_runs("abc") == []
    assert run.required_check_contexts(1) == []
