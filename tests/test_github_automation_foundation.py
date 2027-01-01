"""Contracts for the shared Forgejo automation foundation."""

import json
from urllib.error import HTTPError

import github_client
import pytest


def test_repository_runs_are_isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["worker.py"])
    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "repos": ["owner/failed", "owner/next"],
                "github_token_secret": "GITHUB_TOKEN",
            }
        )
    )
    visited = []

    class Automation:
        def __init__(self, *, repository, github_token_secret, conversation):
            assert github_token_secret == "GITHUB_TOKEN"
            self.repository = repository

        def run(self):
            visited.append(self.repository)
            if self.repository == "owner/failed":
                raise TimeoutError

    with pytest.raises(RuntimeError, match="owner/failed"):
        github_client.run_repositories(Automation)

    assert visited == ["owner/failed", "owner/next"]


def test_a_failed_http_request_prints_its_status_operation_and_quota_headers(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["worker.py"])
    (tmp_path / "config.json").write_text(
        json.dumps({"repos": ["owner/missing", "owner/loading"]})
    )

    class Automation:
        def __init__(self, *, repository, github_token_secret, conversation):
            if repository == "owner/loading":
                raise HTTPError("http://secret.invalid/x?q=1", 403, "no", {"Retry-After": "7"}, None)
            self.repository = repository

        def run(self):
            exc = HTTPError(
                "http://secret.invalid/x?q=1", 404, "nope",
                {"X-RateLimit-Remaining": "0", "x-ratelimit-reset": "99"}, None,
            )
            exc.forgejo_operation = "rest:GET:issues"
            raise exc

    with pytest.raises(RuntimeError):
        github_client.run_repositories(Automation)

    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    lines = [line for line in lines if "event" not in line]
    assert lines == [
        {
            "repository": "owner/missing", "error": "HTTPError", "status": 404,
            "operation": "rest:GET:issues", "quota_remaining": "0", "quota_reset": "99",
        },
        {"repository": "owner/loading", "error": "HTTPError", "status": 403, "retry_after": "7"},
    ]


def test_an_empty_repository_list_visits_none_and_completes(tmp_path, monkeypatch):
    """A station deployed before its stack owns any repository runs cleanly and does nothing."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["worker.py"])
    (tmp_path / "config.json").write_text(
        json.dumps({"repos": [], "github_token_secret": "GITHUB_TOKEN"})
    )
    visited = []

    class Automation:
        def __init__(self, *, repository, github_token_secret, conversation):
            visited.append(repository)

        def run(self):
            raise AssertionError("no repository to run")

    assert github_client.run_repositories(Automation) is None
    assert visited == []


def test_a_null_repository_list_uses_the_one_repository(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["worker.py"])
    (tmp_path / "config.json").write_text(
        json.dumps({"repos": None, "repository": "owner/one", "github_token_secret": "GITHUB_TOKEN"})
    )
    visited = []

    class Automation:
        def __init__(self, *, repository, github_token_secret, conversation):
            visited.append(repository)

        def run(self):
            pass

    github_client.run_repositories(Automation)
    assert visited == ["owner/one"]


def test_a_repository_list_that_is_not_a_list_is_refused(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["worker.py"])
    (tmp_path / "config.json").write_text(json.dumps({"repos": "owner/one"}))

    class Automation:
        def __init__(self, **kwargs):
            raise AssertionError("no run")

    with pytest.raises(ValueError, match="must be a list"):
        github_client.run_repositories(Automation)


def test_after_repositories_requests_keep_the_station_receipt_context(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["worker.py"])
    monkeypatch.setenv("AUTOMATION_RUN_ID", "scheduled-run-42")
    monkeypatch.setenv("GITHUB_API_RECEIPT_DIR", str(tmp_path / "receipts"))
    (tmp_path / "config.json").write_text(
        json.dumps({"repository": "acme/private", "github_token_secret": "TOKEN"})
    )

    class Response:
        status = 200
        headers = {"X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "19"}

        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return self.body

    class Automation:
        name = "github-pr-reviewer"

        def __init__(self, **_kwargs):
            self.token = "test-token"

        def run(self):
            github_client.forgejo_request(self.token, "GET", "/repos/acme/private/pulls")

    def urlopen(request, timeout):
        if request.full_url.endswith("/user"):
            return Response(b'{"login":"fixture-user"}')
        return Response(b"[]")

    monkeypatch.setattr(github_client, "urlopen", urlopen)
    github_client.run_repositories(
        Automation,
        after_repositories=lambda: github_client.forgejo_request(
            "test-token", "GET", "/repos/acme/private/issues"
        ),
    )

    receipt = tmp_path / "receipts/github-pr-reviewer-scheduled-run-42.jsonl"
    records = [json.loads(line) for line in receipt.read_text().splitlines()]
    assert [record["operation"] for record in records] == [
        "rest:GET:user",
        "rest:GET:repos/pulls",
        "rest:GET:repos/issues",
    ]
    assert {record["github_login"] for record in records} == {"fixture-user"}
    assert {record["run_id"] for record in records} == {"scheduled-run-42"}


def test_pagination_rejects_a_non_list_response(monkeypatch):
    monkeypatch.setattr(
        github_client, "forgejo_request",
        lambda *args, **kwargs: ({"message": "not a list"}, {}),
    )

    with pytest.raises(TypeError, match="paginated Forgejo list"):
        github_client.forgejo_paginate("token", "/repos/owner/repo/issues")


def test_pagination_does_not_trust_a_total_that_is_the_page_length(monkeypatch):
    """The issue timeline sets X-Total-Count to the page it returned, and
    answers null past its end."""
    items = [{"id": n} for n in range(120)]
    calls = []

    def request(token, method, path, params=None, **kwargs):
        if path.endswith("/pulls/1"):
            raise _not_found(path)  # a plain issue
        calls.append(params["page"])
        start = (params["page"] - 1) * params["limit"]
        page = items[start:start + params["limit"]]
        return (page or None), {"X-Total-Count": str(len(page))}

    monkeypatch.setattr(github_client, "forgejo_request", request)

    assert github_client.forgejo_paginate("t", "/repos/o/r/issues/1/timeline") == items
    assert calls == [1, 2, 3, 4]


def test_pagination_reads_past_a_short_timeline_page(monkeypatch):
    """The timeline drops inline review comments after paging, so a page can be
    short with more to come; only an empty (null) page ends it."""
    entries = [{"id": n, "type": "code" if n < 3 else "label"} for n in range(63)]

    def request(token, method, path, params=None, **kwargs):
        if path.endswith("/pulls/1"):
            raise _not_found(path)
        start = (params["page"] - 1) * params["limit"]
        page = [e for e in entries[start:start + params["limit"]] if e["type"] != "code"]
        return (page or None), {"X-Total-Count": str(len(page))}

    monkeypatch.setattr(github_client, "forgejo_request", request)

    found = github_client.forgejo_paginate("t", "/repos/o/r/issues/1/timeline")
    assert [e["id"] for e in found] == list(range(3, 63))


def _not_found(path):
    from urllib.error import HTTPError

    return HTTPError(path, 404, "Not Found", {}, None)


def test_pagination_reads_through_null_pages_of_inline_review_comments(monkeypatch):
    """A pull request's timeline answers null for a page that held only inline
    review comments, with more entries after it."""
    entries = (
        [{"id": 0, "type": "review"}]
        + [{"id": n, "type": "code"} for n in range(1, 111)]
        + [{"id": n, "type": "label"} for n in range(111, 118)]
    )
    calls = []

    def request(token, method, path, params=None, **kwargs):
        if path == "/repos/o/r/pulls/1":
            return {"number": 1}, {}
        if path == "/repos/o/r/pulls/1/reviews":
            return [{"id": 9, "comments_count": 110}], {"X-Total-Count": "1"}
        calls.append(params["page"])
        start = (params["page"] - 1) * params["limit"]
        page = [e for e in entries[start:start + params["limit"]] if e["type"] != "code"]
        return (page or None), {"X-Total-Count": str(len(page))}

    monkeypatch.setattr(github_client, "forgejo_request", request)

    found = github_client.forgejo_paginate("t", "/repos/o/r/issues/1/timeline")
    assert [e["id"] for e in found] == [0, *range(111, 118)]
    assert calls == [1, 2, 3, 4]


def test_pagination_reads_until_a_believed_total_despite_hidden_items(monkeypatch):
    """The reviews list hides another user's pending review after paging but
    counts it in X-Total-Count."""
    reviews = [{"id": n, "hidden": n == 10} for n in range(56)]
    calls = []

    def request(token, method, path, params=None, **kwargs):
        calls.append(params["page"])
        start = (params["page"] - 1) * params["limit"]
        page = [r for r in reviews[start:start + params["limit"]] if not r["hidden"]]
        return page, {"X-Total-Count": "56"}

    monkeypatch.setattr(github_client, "forgejo_request", request)

    found = github_client.forgejo_paginate("t", "/repos/o/r/pulls/1/reviews")
    assert len(found) == 55
    assert calls == [1, 2, 3]


def test_pagination_ends_when_a_page_repeats_what_was_seen(monkeypatch):
    """A list that ignores paging and has exactly one page's worth of items."""
    calls = []

    def request(token, method, path, params=None, **kwargs):
        calls.append(params["page"])
        return [{"id": n} for n in range(50)], {"X-Total-Count": "50"}

    monkeypatch.setattr(github_client, "forgejo_request", request)

    assert len(github_client.forgejo_paginate("t", "/repos/o/r/issues/1/comments")) == 50
    assert calls == [1, 2]


def test_pagination_stops_at_the_total_count_when_a_list_ignores_paging(monkeypatch):
    """Forgejo's issue comments list returns everything whatever the page."""
    calls = []

    def request(token, method, path, params=None, **kwargs):
        calls.append(params["page"])
        return [{"id": n} for n in range(60)], {"X-Total-Count": "60"}

    monkeypatch.setattr(github_client, "forgejo_request", request)

    assert len(github_client.forgejo_paginate("token", "/repos/o/r/issues/1/comments")) == 60
    assert calls == [1]


def test_requests_go_to_the_configured_forgejo_api(monkeypatch):
    seen = {}

    class Response:
        status = 200
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b"{}"

    def urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["auth"] = request.get_header("Authorization")
        return Response()

    monkeypatch.setattr(github_client, "urlopen", urlopen)
    monkeypatch.delenv("FORGEJO_URL", raising=False)
    github_client.forgejo_request("t", "GET", "/user")
    assert seen == {"url": "http://127.0.0.1:31877/api/v1/user", "auth": "token t"}
    monkeypatch.setenv("FORGEJO_URL", "http://forgejo.test:3000/")
    github_client.forgejo_request("t", "GET", "/repos/o/r/pulls", params={"state": "open"})
    assert seen["url"] == "http://forgejo.test:3000/api/v1/repos/o/r/pulls?state=open"


@pytest.mark.parametrize(
    "value",
    ["ftp://host", "http://user:pass@host", "http://host/sub", "http://host?x=1", "host"],
)
def test_forgejo_url_must_be_a_plain_origin(value):
    with pytest.raises(ValueError, match="plain"):
        github_client.forgejo_url(value)


@pytest.mark.parametrize(
    "dependency,expected",
    [
        ({"state": "closed", "pull_request": None}, True),
        ({"state": "closed", "pull_request": {"merged": True}}, True),
        ({"state": "closed", "pull_request": {"merged": False}}, True),  # extensions PR 9
        ({"state": "open", "pull_request": None}, False),
    ],
)
def test_dependencies_must_be_completed(dependency, expected):
    # Forgejo records no close reason: a closed issue or pull request, merged
    # or not, no longer blocks. The prerequisite is a Forgejo dependency.
    repository = object.__new__(github_client.GitHubRepository)
    repository.repository = "o/r"
    entry = {**dependency, "number": 12, "repository": {"full_name": "o/r"}}
    pages = []
    repository.gh = lambda method, path, body=None: pages.append(path) or [entry]

    assert repository.dependencies_complete({"number": 3, "body": ""}) is expected
    assert pages == ["/issues/3/dependencies?limit=50&page=1"]


def test_dependency_permission_errors_fail_closed():
    repository = object.__new__(github_client.GitHubRepository)
    repository.repository = "o/r"

    def denied(*args):
        raise HTTPError("http://127.0.0.1:31877/api/v1", 403, "Forbidden", {}, None)

    repository.gh = denied
    with pytest.raises(HTTPError):
        repository.dependencies_complete({"number": 3})


def status(context, state, id=1, target_url=""):
    return {"id": id, "context": context, "status": state, "target_url": target_url,
            "creator": {"login": "ci", "id": 9}}


def test_check_runs_reads_every_page_of_the_combined_status():
    """Commit statuses stand in for check runs; the combined status pages manually."""
    repository = object.__new__(github_client.GitHubRepository)
    # Forgejo's total_count is the page length; only a short page ends it.
    first = [status("a", "success"), status("b", "pending")] + [
        status(f"x{n:02d}", "success") for n in range(48)
    ]
    pages = {
        1: {"total_count": 50, "statuses": first},
        2: {"total_count": 1, "statuses": [status("c", "failure")]},
    }
    requests = []

    def gh(method, path, body=None):
        assert method == "GET" and path.startswith("/commits/abc/status?")
        page = int(path.rsplit("page=", 1)[1])
        requests.append(page)
        return pages[page]

    repository.gh = gh

    runs = repository.check_runs("abc")
    picked = [r for r in runs if not r["name"].startswith("x")]
    assert len(runs) == 51
    assert [(r["name"], r["status"], r["conclusion"]) for r in picked] == [
        ("a", "completed", "success"),
        ("b", "in_progress", None),
        ("c", "completed", "failure"),
    ]
    assert {r["head_sha"] for r in runs} == {"abc"}
    assert requests == [1, 2]


def test_check_runs_stops_on_an_empty_first_page():
    repository = object.__new__(github_client.GitHubRepository)
    repository.gh = lambda *args, **kwargs: {"total_count": 0, "statuses": []}

    assert repository.check_runs("abc") == []


def test_an_actions_status_names_its_run_as_the_check_suite():
    """Forgejo writes an Actions status's target_url relative, a run's html_url
    absolute; both name the same run."""
    run = github_client.status_as_check_run(
        status("CI / test (pull_request)", "error", 4, "/o/r/actions/runs/12/jobs/0"),
        "abc",
    )
    workflow = github_client.normalize_workflow_run(
        {"id": 12, "status": "failure", "html_url": "http://forgejo/o/r/actions/runs/12"}
    )
    assert run["check_suite"] == {"id": "/o/r/actions/runs/12"}
    assert workflow["check_suite_id"] == run["check_suite"]["id"]
    assert run["conclusion"] == "failure"


def test_workflow_runs_reads_every_page_of_the_object_response():
    """The runs endpoint answers with an object too, so paging is manual."""
    repository = object.__new__(github_client.GitHubRepository)
    pages = {
        1: {"total_count": 3, "workflow_runs": [
            {"id": 1, "workflow_id": "a.yml", "status": "success"},
            {"id": 2, "workflow_id": "b.yml", "status": "running"},
        ]},
        2: {"total_count": 3, "workflow_runs": [
            {"id": 3, "workflow_id": "c.yml", "status": "waiting", "need_approval": True},
        ]},
    }
    requests = []

    def gh(method, path, body=None):
        assert method == "GET"
        assert "head_sha=abc" in path
        page = int(path.rsplit("page=", 1)[1])
        requests.append(page)
        return pages[page]

    repository.gh = gh

    runs = repository.workflow_runs("abc")
    assert [(r["name"], r["status"], r["conclusion"]) for r in runs] == [
        ("a.yml", "completed", "success"),
        ("b.yml", "in_progress", None),
        ("c.yml", "completed", "action_required"),
    ]
    assert requests == [1, 2]


def required_repository(protection, statuses):
    repository = object.__new__(github_client.GitHubRepository)
    calls = []

    def gh(method, path, body=None):
        calls.append(path)
        if path == "/pulls/7":
            return {"base": {"ref": "main"}, "head": {"sha": "abc"}}
        if path == "/branches/main":
            return protection
        if path.startswith("/commits/abc/status"):
            return {"total_count": len(statuses), "statuses": statuses}
        raise AssertionError(path)

    repository.gh = gh
    return repository, calls


def test_required_check_contexts_come_from_the_base_branch_protection():
    repository, calls = required_repository(
        {"enable_status_check": True,
         "status_check_contexts": ["ci/required", "CI / test*", "missing/context"]},
        [status("CI / test (pull_request)", "success"), status("optional", "failure"),
         status("ci/required", "pending")],
    )

    assert repository.required_check_contexts(7) == [
        {"name": "ci/required", "kind": "StatusContext", "pattern": "ci/required"},
        {"name": "CI / test (pull_request)", "kind": "StatusContext", "pattern": "CI / test*"},
        {"name": "missing/context", "kind": "StatusContext", "pattern": "missing/context"},
    ]
    assert calls[:2] == ["/pulls/7", "/branches/main"]


def test_no_required_checks_when_status_checks_are_off():
    repository, _ = required_repository(
        {"enable_status_check": False, "status_check_contexts": ["ci/required"]}, []
    )
    assert repository.required_check_contexts(7) == []


def test_review_threads_cannot_be_resolved_on_forgejo():
    repository = object.__new__(github_client.GitHubRepository)
    with pytest.raises(github_client.ForgejoUnsupported, match="resolve a review thread"):
        repository.resolve_review_thread("thread-id")
    with pytest.raises(github_client.ForgejoUnsupported, match="edit a submitted review"):
        repository.edit_review_body(1, 2, "body")


def test_review_states_and_events_are_translated():
    assert github_client.normalize_review({"state": "REQUEST_CHANGES"})["state"] == "CHANGES_REQUESTED"
    assert github_client.normalize_review({"state": "COMMENT"})["state"] == "COMMENTED"
    assert github_client.normalize_review({"state": "APPROVED", "dismissed": True})["state"] == "DISMISSED"
    payload = github_client.review_payload(
        {"event": "APPROVE", "body": "ok", "commit_id": "abc",
         "comments": [{"path": "a.py", "line": 3, "body": "x"}]}
    )
    assert payload["event"] == "APPROVED"
    assert payload["comments"] == [{"path": "a.py", "body": "x", "new_position": 3, "old_position": 0}]


def test_timeline_entries_become_issue_events():
    events = github_client.timeline_events([
        {"id": 1, "type": "label", "body": "1", "label": {"name": "x"}, "user": {"login": "a"}},
        {"id": 2, "type": "label", "body": "", "label": {"name": "x"}, "user": {"login": "a"}},
        {"id": 3, "type": "review_request", "assignee": {"login": "bot"}, "user": {"login": "a"}},
        {"id": 4, "type": "review_request", "removed_assignee": True, "assignee": {"login": "bot"}},
        {"id": 5, "type": "comment", "body": "hi"},
    ])
    assert [e["event"] for e in events] == [
        "labeled", "unlabeled", "review_requested", "review_request_removed", "comment",
    ]
    assert events[2]["requested_reviewer"] == {"login": "bot"}
    assert events[0]["actor"] == {"login": "a"}


def test_timeline_null_entries_are_dropped():
    events = github_client.timeline_events([
        {"id": 1, "type": "comment", "body": "hi"}, None,
        {"id": 2, "type": "label", "body": "1", "label": {"name": "ready-for-dev"}},
    ])
    assert [e["id"] for e in events] == [1, 2]


def test_paginated_timeline_skips_null_entries(monkeypatch):
    page = [{"id": 1, "type": "comment"}, None, {"id": 2, "type": "label", "body": "1",
            "label": {"name": "ready-for-dev"}, "user": {"login": "op"}}]

    def request(token, method, path, params=None, base_url=None):
        return (page if params["page"] == 1 else []), {}

    monkeypatch.setattr(github_client, "forgejo_request", request)
    monkeypatch.setattr(github_client, "_hidden_review_comments", lambda *a: 0)
    items = github_client.forgejo_paginate("t", "/repos/o/r/issues/107/timeline")
    assert [i["id"] for i in items] == [1, 2]

    repository = object.__new__(github_client.GitHubRepository)
    repository.gh_pages = lambda path: page
    transitions = [
        e["id"] for e in repository.issue_events(107)
        if e["event"] == "labeled" and e["label"]["name"] == "ready-for-dev"
    ]
    assert transitions == [2]


def _permission_repository(answers, trusted=()):
    from urllib.error import HTTPError

    repository = object.__new__(github_client.GitHubRepository)
    repository.repository = "owner/repo"
    repository.config = {"trusted_logins": list(trusted)}
    reads = []

    def gh(method, path, body=None):
        login = path.split("/")[2]
        reads.append(login)
        answer = answers[login]
        if isinstance(answer, int):
            raise HTTPError(path, answer, "refused", {}, None)
        return {"permission": answer}

    repository.gh = gh
    return repository, reads


def test_forgejo_owner_permission_reads_as_admin():
    repository, _ = _permission_repository({"lead": "owner", "dev": "write", "guest": "read"})

    assert repository.collaborator_permission("lead") == "admin"
    assert repository.has_write("dev")
    assert not repository.has_write("guest")


def test_the_repository_owner_needs_no_permission_read():
    repository, reads = _permission_repository({})

    assert repository.collaborator_permission("Owner") == "admin"
    assert reads == []


def test_a_refused_permission_read_trusts_only_configured_logins():
    """A station token without admin is refused other users' permissions."""
    repository, reads = _permission_repository(
        {"kiran": 403, "stranger": 403, "ghost": 404}, trusted=["@Kiran"]
    )

    assert repository.collaborator_permission("kiran") == "write"
    assert repository.collaborator_permission("stranger") is None
    assert repository.collaborator_permission("ghost") is None
    assert repository.collaborator_permission("kiran") == "write"
    assert reads == ["kiran", "stranger", "ghost"]


def test_agent_git_commands_send_the_token_through_the_environment():
    """`git -c http.extraHeader=...` would put the token in git's arguments,
    which any process on the host can read."""
    command = github_client.git_command("FORGEJO_TOKEN")
    assert command == (
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader "
        'GIT_CONFIG_VALUE_0="Authorization: token $FORGEJO_TOKEN" git'
    )
    text = github_client.forgejo_tool_instructions("o/r", "FORGEJO_TOKEN", "http://f:1")
    assert command in text and " -c http" not in text


@pytest.fixture
def callback(tmp_path, monkeypatch):
    """A local HTTP endpoint standing in for the automation service's callback."""
    import http.server
    import threading

    received = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            received.append(
                (self.headers["Authorization"], json.loads(self.rfile.read(length)))
            )
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["worker.py"])
    monkeypatch.setenv("AUTOMATION_RUN_ID", "run-9")
    monkeypatch.setenv("AUTOMATION_CALLBACK_API_KEY", "callback-key")
    monkeypatch.setenv("AUTOMATION_CALLBACK_URL", f"http://127.0.0.1:{server.server_port}/done")
    (tmp_path / "config.json").write_text(json.dumps({"repos": ["owner/a"]}))
    yield received
    server.shutdown()


def _station(raises=None):
    class Automation:
        name = "demo-station"

        def __init__(self, *, repository, github_token_secret, conversation, dispatcher=None):
            pass

        def run(self):
            if raises:
                raise raises

    return Automation


def test_a_run_without_a_conversation_reports_completed_once(callback, capsys):
    github_client.run_repositories(_station())

    assert callback == [
        ("Bearer callback-key", {"status": "COMPLETED", "run_id": "run-9"})
    ]
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(l["event"], l.get("outcome")) for l in lines] == [
        ("run_start", None), ("run_end", "COMPLETED"),
    ]
    assert lines[0]["station"] == "demo-station" and lines[0]["run_id"] == "run-9"
    assert lines[0]["timestamp"].endswith("+00:00")


def test_a_run_that_raises_reports_failed_and_reraises(callback):
    with pytest.raises(RuntimeError, match="owner/a"):
        github_client.run_repositories(_station(raises=ValueError("boom")))

    [(auth, body)] = callback
    assert body["status"] == "FAILED" and "owner/a" in body["error"]


def test_a_run_with_a_dispatcher_sends_no_completion_of_its_own(callback):
    github_client.run_repositories(_station(), dispatcher=object())

    assert callback == []


def test_a_run_without_a_callback_url_sends_nothing(callback, monkeypatch):
    monkeypatch.delenv("AUTOMATION_CALLBACK_URL")

    github_client.run_repositories(_station())

    assert callback == []
