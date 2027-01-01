"""End to end: the shipped Forgejo client and a station against a real Forgejo.

Each run starts a throwaway Forgejo container (the image and settings of the
factory's own Forgejo, ``compose.yaml`` in the forgejo project) on a free
127.0.0.1 port with volumes of its own, creates two users with the admin CLI,
and removes the container and its volumes afterwards, pass, fail or kill
(Testcontainers' Ryuk watcher does it when this process dies). Nothing
here is simulated, and nothing touches another Forgejo.

The pinned image must already be present (``docker pull`` it once); without
docker or the image the module is skipped rather than downloading anything.
"""

import base64
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

import pytest

from container_helpers import InitContainer, host_user
from github_automation_helpers import worker

# The factory's own Forgejo (krn01/forgejo compose.yaml), so behaviour such as
# exclusive labels is tested on the version that runs it.
IMAGE = (
    "codeberg.org/forgejo/forgejo:17.0.5-rootless"
    "@sha256:721c0b67b67233cb5055ecd9203867aeb96a55d6a40b9011636649ee709ca9c9"
)
# Issue status (openhands-factory openspec/changes/issue-status): organisation
# labels, the statuses exclusive, the flags not.
STATUS_LABELS = (
    "status/triage",
    "status/needs-decision",
    "status/ready",
    "status/blocked",
    "status/in-progress",
)
FLAG_LABELS = ("needs-operator", "stalled")
OWNER_TOKEN = "FORGEJO_E2E_OWNER_TOKEN"
DEV_TOKEN = "FORGEJO_E2E_DEV_TOKEN"


def _docker(*args, check=True):
    return subprocess.run(
        ["docker", *args], text=True, capture_output=True, check=check, timeout=180
    )


def _image_present():
    if not shutil.which("docker"):
        return False
    return _docker("image", "inspect", IMAGE, check=False).returncode == 0


pytestmark = pytest.mark.skipif(
    not _image_present(), reason=f"needs docker and the pinned image {IMAGE}"
)


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _wait_healthy(url, container, deadline=120):
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        try:
            with urlopen(f"{url}/api/healthz", timeout=3) as response:
                if response.status == 200:
                    return
        except (URLError, ConnectionError, OSError):
            pass
        time.sleep(1)
    logs = _docker("logs", "--tail", "40", container, check=False)
    raise RuntimeError(f"throwaway Forgejo never became healthy:\n{logs.stdout}{logs.stderr}")


def _create_user(container, username):
    # The password only exists so the account is valid; nothing signs in with it.
    _docker(
        "exec", container, "forgejo", "admin", "user", "create",
        "--username", username, "--password", secrets.token_urlsafe(24),
        "--email", f"{username}@example.test", "--must-change-password=false",
    )
    token = _docker(
        "exec", container, "forgejo", "admin", "user", "generate-access-token",
        "--username", username, "--token-name", "e2e", "--scopes", "all", "--raw",
    ).stdout.strip()
    if not token:
        raise RuntimeError(f"no token was generated for {username}")
    return token


# Forgejo's settings for drafts (app.ini [repository.pull-request]), as an
# environment variable: "." and "-" in a section name are written _0X2E_ and _0X2D_.
WIP_PREFIXES_ENV = "FORGEJO__repository_0X2E_pull_0X2D_request__WORK_IN_PROGRESS_PREFIXES"
# Prefixes the factory's Forgejo does not use, so that a title and Forgejo's
# `draft` disagree: "Draft: x" is a draft, "WIP: x" is not.
CUSTOM_WIP_PREFIXES = "Draft:,[WIP]"


@pytest.fixture(scope="module")
def forgejo():
    """A throwaway Forgejo with an ``owner`` and a ``dev`` user, removed afterwards.

    Testcontainers starts it, so its Ryuk watcher removes the container and its
    volumes even when this process is killed.
    """
    yield from _forgejo()


@pytest.fixture(scope="module")
def forgejo_custom_drafts():
    """The same throwaway Forgejo, with ``CUSTOM_WIP_PREFIXES`` as its draft prefixes."""
    yield from _forgejo({WIP_PREFIXES_ENV: CUSTOM_WIP_PREFIXES})


def _forgejo(settings=None):
    name = f"forgejo-e2e-{uuid.uuid4().hex[:10]}"
    run_id = uuid.uuid4().hex[:10]
    expires = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    container = (
        InitContainer(IMAGE)
        .with_name(name)
        .with_exposed_ports(3000)
        # The image declares /var/lib/gitea a volume, so Docker makes an anonymous
        # one that goes with the container; no named volume is left behind.
        .with_kwargs(
            mem_limit="1g",
            nano_cpus=int(1.5e9),
            security_opt=["no-new-privileges:true"],
            labels={
                "factory.repository": "krn01/extensions",
                "factory.commit": _commit_id(),
                "factory.run": run_id,
                "factory.expires": expires,
            },
        )
        .with_env("FORGEJO__database__DB_TYPE", "sqlite3")
        .with_env("FORGEJO__security__INSTALL_LOCK", "true")
        .with_env("FORGEJO__server__ROOT_URL", f"{url}/")
        .with_env("FORGEJO__server__DISABLE_SSH", "true")
        .with_env("FORGEJO__service__DISABLE_REGISTRATION", "true")
        .with_env("FORGEJO__service__REQUIRE_SIGNIN_VIEW", "true")
        .with_env("FORGEJO__repository__DEFAULT_PRIVATE", "private")
        .with_env("FORGEJO__repository__FORCE_PRIVATE", "true")
        .with_env("FORGEJO__actions__ENABLED", "true")
        .with_env("FORGEJO__actions__DEFAULT_ACTIONS_URL", "self")
    )
    for key, value in (settings or {}).items():
        container = container.with_env(key, value)
    container.ports[3000] = ("127.0.0.1", port)  # loopback only
    with container:
        _wait_healthy(url, name)
        yield SimpleNamespace(
            url=url,
            container=name,
            run_id=run_id,
            expires=expires,
            tokens={
                who: _create_user(name, who) for who in ("owner", "dev", "lead")
            },
        )


@pytest.fixture
def server(forgejo, monkeypatch):
    """The throwaway server, with both tokens in named secrets as stations read them."""
    return _serve(forgejo, monkeypatch)


@pytest.fixture
def custom_drafts_server(forgejo_custom_drafts, monkeypatch):
    return _serve(forgejo_custom_drafts, monkeypatch)


def _serve(forgejo, monkeypatch):
    monkeypatch.setenv("FORGEJO_URL", forgejo.url)
    monkeypatch.setenv(OWNER_TOKEN, forgejo.tokens["owner"])
    monkeypatch.setenv(DEV_TOKEN, forgejo.tokens["dev"])
    return forgejo


def _client():
    # Imported late: the station bundles a test loads replace the module.
    import github_client

    return github_client


def _as(server, who, path, method="GET", body=None):
    client = _client()
    return client.forgejo_request(
        server.tokens[who], method, path, body=body, base_url=server.url
    )[0]


@pytest.fixture
def repo(server, tmp_path, monkeypatch):
    """A fresh private repository of ``owner`` that ``dev`` may write to."""
    return _new_repo(server, tmp_path, monkeypatch)


@pytest.fixture
def custom_drafts_repo(custom_drafts_server, tmp_path, monkeypatch):
    """A fresh repository on the Forgejo whose draft prefixes are ``CUSTOM_WIP_PREFIXES``."""
    return _new_repo(custom_drafts_server, tmp_path, monkeypatch)


def _new_repo(server, tmp_path, monkeypatch):
    _mark_test_folder(tmp_path, server)
    name = f"factory-{uuid.uuid4().hex[:8]}"
    _as(server, "owner", "/user/repos", "POST", {
        "name": name, "auto_init": True, "default_branch": "main", "private": True,
    })
    _as(server, "owner", f"/repos/owner/{name}/collaborators/dev", "PUT",
        {"permission": "write"})
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "repository": f"owner/{name}",
        "forgejo_url": server.url,
        "base_branch": "main",
        "branch_prefix": "openhands/issue",
        "trigger_label": "openhands-review",
        "github_token_secret": DEV_TOKEN,
    }))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("WORKSPACE_BASE", str(workspace))
    return SimpleNamespace(full=f"owner/{name}", config=config)


@pytest.fixture
def org_repo(server, tmp_path, monkeypatch):
    """A fresh organisation repository that ``dev`` may write to, with the
    issue-status labels as organisation labels, as on krn01."""
    org = f"org-{uuid.uuid4().hex[:8]}"
    _mark_test_folder(tmp_path, server)
    _as(server, "owner", "/orgs", "POST", {"username": org})
    _as(server, "owner", f"/orgs/{org}/repos", "POST", {
        "name": "app", "auto_init": True, "default_branch": "main", "private": True,
    })
    team = _as(server, "owner", f"/orgs/{org}/teams", "POST", {
        "name": "writers", "permission": "write", "includes_all_repositories": True,
        "units": ["repo.code", "repo.issues", "repo.pulls"],
    })
    _as(server, "owner", f"/teams/{team['id']}/members/dev", "PUT")
    for name in STATUS_LABELS:
        _as(server, "owner", f"/orgs/{org}/labels", "POST",
            {"name": name, "color": "#0e8a16", "exclusive": True})
    for name in FLAG_LABELS:
        _as(server, "owner", f"/orgs/{org}/labels", "POST",
            {"name": name, "color": "#d93f0b"})
    config = tmp_path / "org-config.json"
    config.write_text(json.dumps({
        "repository": f"{org}/app",
        "forgejo_url": server.url,
        "base_branch": "main",
        "branch_prefix": "openhands/issue",
        "github_token_secret": DEV_TOKEN,
    }))
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    monkeypatch.setenv("WORKSPACE_BASE", str(workspace))
    return SimpleNamespace(full=f"{org}/app", org=org, config=config)


def _mark_test_folder(folder, server):
    """Record the throwaway test environment's ownership and expiry in its root."""
    (folder / ".factory-test-labels.json").write_text(json.dumps({
        "factory.repository": "krn01/extensions",
        "factory.commit": _commit_id(),
        "factory.run": server.run_id,
        "factory.expires": server.expires,
    }))


def _repository(repo, token=DEV_TOKEN, cls=None):
    cls = cls or _client().GitHubRepository
    return cls(repo.config, github_token_secret=token, repository=repo.full)


def _commit(run, path, text, branch="main", new_branch=None):
    body = {
        "content": base64.b64encode(text.encode()).decode(),
        "message": f"Add {path}",
        "branch": branch,
    }
    if new_branch:
        body["new_branch"] = new_branch
    return run.gh("POST", f"/contents/{path}", body)["commit"]["sha"]


def _open_pull(run, head, title):
    try:
        return run.gh("POST", "/pulls", {"head": head, "base": "main", "title": title, "body": ""})
    except HTTPError as error:
        # A busy throwaway Forgejo sometimes answers 500 (seen once in a full
        # run of the suite) even though the pull request may have been made:
        # read it back before concluding it was not.
        if error.code < 500:
            raise
        time.sleep(2)
        for pull in run.gh("GET", "/pulls?state=open"):
            if pull["head"]["ref"] == head:
                return pull
        return run.gh("POST", "/pulls", {"head": head, "base": "main", "title": title, "body": ""})


def _until(read, deadline=60):
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        value = read()
        if value:
            return value
        time.sleep(1)
    raise AssertionError("condition not reached on the throwaway Forgejo")


def _load_script(skill, monkeypatch, name):
    import importlib.util

    path = Path(__file__).parents[1] / "skills" / skill / "scripts" / "main.py"
    monkeypatch.syspath_prepend(str(path.parent))
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_issue_comment_labels_timeline_and_dependencies(repo):
    dev = _repository(repo)
    for label in ("status/ready", "priority:high"):
        dev.gh("POST", "/labels", {"name": label, "color": "#0e8a16"})
    issue = dev.gh("POST", "/issues", {"title": "Teach triage Forgejo", "body": "Body"})
    number = issue["number"]

    comment = dev.comment(number, "Triage looked at this.")
    assert comment["body"].startswith("Triage looked at this.")
    assert [c["id"] for c in dev.gh_pages(f"/issues/{number}/comments")] == [comment["id"]]

    # Labels go by id: adding one twice keeps one, and names resolve to ids.
    dev.add_labels(number, ["status/ready", "priority:high"])
    dev.add_labels(number, ["status/ready"])
    names = sorted(label["name"] for label in dev.gh("GET", f"/issues/{number}")["labels"])
    assert names == ["priority:high", "status/ready"]
    dev.remove_label(number, "status/ready")
    names = [label["name"] for label in dev.gh("GET", f"/issues/{number}")["labels"]]
    assert names == ["priority:high"]
    with pytest.raises(ValueError, match="missing-label"):
        dev.label_id("missing-label")

    events = [
        (event["event"], event["label"]["name"], event["actor"]["login"])
        for event in dev.issue_events(number)
        if event["event"] in ("labeled", "unlabeled")
    ]
    # Labels added in one request share a timestamp, so their order is not fixed.
    assert sorted(events[:2]) == [
        ("labeled", "priority:high", "dev"),
        ("labeled", "status/ready", "dev"),
    ]
    assert events[2:] == [("unlabeled", "status/ready", "dev")]

    # Open issues exclude pull requests, which Forgejo lists among issues.
    _commit(dev, "notes.md", "notes\n", new_branch="openhands/issue-99")
    pull = _open_pull(dev, "openhands/issue-99", "A pull request")
    assert [i["number"] for i in dev.open_issues()] == [number]

    # A prerequisite is a Forgejo dependency, complete once its issue or pull
    # request is closed; a closed pull request counts even unmerged
    # (extensions PR 9). Open, neither. A body line is no prerequisite.
    dependent = dev.gh("POST", "/issues", {
        "title": "Waits", "body": f"Depends on: #{number}",
    })["number"]
    assert dev.dependencies_complete({"number": dependent})
    assert dev.add_prerequisites(dependent, [number, pull["number"]]) == [
        f"{repo.full}#{number}", f"{repo.full}#{pull['number']}",
    ]
    assert not dev.dependencies_complete({"number": dependent})
    dev.gh("PATCH", f"/issues/{number}", {"state": "closed"})
    assert not dev.dependencies_complete({"number": dependent})
    dev.gh("PATCH", f"/pulls/{pull['number']}", {"state": "closed"})
    fresh = _repository(repo)
    assert fresh.dependencies_complete({"number": dependent})
    assert "closed" in [e["event"] for e in fresh.issue_events(number)]

    # The cross-repository issue search finds it (the indexer is asynchronous).
    found = _until(lambda: fresh.search_issues(q="Teach triage", state="closed"))
    assert [i["number"] for i in found] == [number]


def test_review_status_protection_and_merge_through_the_client(repo):
    owner = _repository(repo, OWNER_TOKEN)
    dev = _repository(repo)
    head = _commit(dev, "feature.txt", "feature\n", new_branch="openhands/issue-1")
    pull = _open_pull(dev, "openhands/issue-1", "Feature")
    number = pull["number"]
    assert pull["head"]["sha"] == head

    # The owner protects main: two required status contexts (a glob) and one
    # approval. A write collaborator cannot list protections, but reads them
    # from the branch.
    owner.gh("POST", "/branch_protections", {
        "rule_name": "main",
        "enable_status_check": True,
        "status_check_contexts": ["software-factory/*"],
        "required_approvals": 1,
    })
    with pytest.raises(HTTPError) as denied:
        dev.gh("GET", "/branch_protections")
    assert denied.value.code == 403
    assert dev.required_check_contexts(number) == [
        {"name": "software-factory/*", "kind": "StatusContext", "pattern": "software-factory/*"}
    ]

    # The review request appears in the timeline in GitHub's event shape.
    dev.gh("POST", f"/pulls/{number}/requested_reviewers", {"reviewers": ["owner"]})
    [requested] = [e for e in dev.issue_events(number) if e["event"] == "review_requested"]
    assert requested["requested_reviewer"]["login"] == "owner"

    with pytest.raises(HTTPError) as refused:
        dev.merge_pull(number, head)
    assert refused.value.code == 405

    # Commit statuses are the checks: the latest of each context counts.
    for context, state in [
        ("software-factory/tests", "pending"),
        ("software-factory/tests", "success"),
        ("software-factory/review", "success"),
    ]:
        dev.gh("POST", f"/statuses/{head}", {
            "context": context, "state": state, "description": context,
            # Forgejo Actions writes this relative; the run's html_url is absolute.
            "target_url": f"/{repo.full}/actions/runs/7/jobs/0",
        })
    assert dev.statuses(head) == {
        "software-factory/review": "success",
        "software-factory/tests": "success",
    }
    runs = {run["name"]: run for run in dev.check_runs(head)}
    assert runs["software-factory/tests"]["conclusion"] == "success"
    assert runs["software-factory/tests"]["head_sha"] == head
    assert runs["software-factory/tests"]["check_suite"]["id"] == f"/{repo.full}/actions/runs/7"
    assert _client().normalize_workflow_run(
        {"id": 7, "status": "success", "html_url": f"{dev.forgejo_url}/{repo.full}/actions/runs/7"}
    )["check_suite_id"] == runs["software-factory/tests"]["check_suite"]["id"]
    assert sorted(c["name"] for c in dev.required_check_contexts(number)) == [
        "software-factory/review", "software-factory/tests",
    ]

    # Statuses alone are not enough: the protection wants an approval.
    with pytest.raises(HTTPError) as unapproved:
        dev.merge_pull(number, head)
    assert unapproved.value.code == 405

    # GitHub's APPROVE is translated to Forgejo's APPROVED, and read back in
    # GitHub's state names.
    review = owner.submit_review(number, {"event": "APPROVE", "body": "Looks right.", "commit_id": head})
    assert review["state"] == "APPROVED"
    [read] = dev.reviews(number)
    assert (read["state"], read["user"]["login"], read["commit_id"]) == ("APPROVED", "owner", head)
    comment = owner.submit_review(number, {"event": "COMMENT", "body": "One more note.", "commit_id": head})
    assert comment["state"] == "COMMENTED"
    with pytest.raises(_client().ForgejoUnsupported):
        dev.resolve_review_thread("thread")

    # A head that moved is refused, the current one merges.
    with pytest.raises(HTTPError) as stale:
        dev.merge_pull(number, "0" * 40)
    assert stale.value.code == 409
    merged = dev.merge_pull(number, head)
    assert merged["merged"] is True
    assert dev.branch_head("main") == merged["sha"]
    assert dev.branch_head("no-such-branch") is None
    assert "merged" in [e["event"] for e in dev.issue_events(number)]


def test_watchdog_station_merges_only_an_accepted_current_pull_request(repo, tmp_path, monkeypatch):
    """The shipped delivery watchdog, run as a station is, against branch protection."""
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    owner = _repository(repo, OWNER_TOKEN)
    watchdog = _repository(repo, cls=module.DeliveryWatchdog)
    watchdog.gh("POST", "/labels", {"name": "openhands-review", "color": "#1d76db"})
    first = _commit(watchdog, "one.txt", "one\n", new_branch="openhands/issue-1")
    second = _commit(watchdog, "two.txt", "two\n", new_branch="openhands/issue-2")
    pull_one = _open_pull(watchdog, "openhands/issue-1", "One")["number"]
    pull_two = _open_pull(watchdog, "openhands/issue-2", "Two")["number"]
    owner.gh("POST", "/branch_protections", {
        "rule_name": "main",
        "enable_status_check": True,
        "status_check_contexts": ["software-factory/tests", "software-factory/review"],
        "required_approvals": 1,
    })
    _until(lambda: watchdog.gh("GET", f"/pulls/{pull_one}")["mergeable"] is True)

    def accept(sha, contexts=("software-factory/tests", "software-factory/review")):
        for context in contexts:
            watchdog.gh("POST", f"/statuses/{sha}", {"context": context, "state": "success"})

    # The watchdog's own gate: no review status yet, so it does not try.
    accept(first, ["software-factory/tests"])
    assert watchdog.merge(pull_one, first) is None

    # Its gate passes, Forgejo's branch protection still wants an approval.
    accept(first, ["software-factory/review"])
    with pytest.raises(HTTPError) as refused:
        watchdog.merge(pull_one, first)
    assert refused.value.code == 405
    assert watchdog.gh("GET", f"/pulls/{pull_one}")["merged"] is False

    owner.submit_review(pull_one, {"event": "APPROVE", "body": "Accepted.", "commit_id": first})
    result = watchdog.merge(pull_one, first)
    assert result["merged"] is True
    assert watchdog.branch_head("main") == result["sha"]

    # The second pull request is now behind main: the watchdog labels it for a
    # fresh review and brings main in, instead of merging a stale head.
    accept(second)
    owner.submit_review(pull_two, {"event": "APPROVE", "body": "Accepted.", "commit_id": second})
    _until(lambda: watchdog.gh("GET", f"/pulls/{pull_two}")["mergeable"] is True)
    assert watchdog.compare("main", second) == {"status": "diverged", "ahead_by": 1, "behind_by": 1}
    assert watchdog.merge(pull_two, second) == {"updated": True}
    updated = watchdog.gh("GET", f"/pulls/{pull_two}")
    assert updated["head"]["sha"] != second
    assert "openhands-review" in [label["name"] for label in updated["labels"]]
    assert watchdog.compare("main", updated["head"]["sha"])["behind_by"] == 0
    # The old head is gone, so an update for it is left alone.
    assert watchdog.update_pull_branch(pull_two, second) == {"updated": False, "reason": "head moved"}


def test_watchdog_merges_on_a_repository_with_actions_off(
    repo, server, tmp_path, monkeypatch, capsys
):
    """Actions off on the repository (PLAN D8): the factory statuses alone decide.

    Forgejo answers ``/actions/runs`` with 404 when the repository's Actions
    are off. The watchdog read that as an error and merged nothing on the
    factory's Forgejo (krn01/opspilot PRs 213 and 214, 24 December 2026);
    staging missed it because its repositories had Actions on.
    """
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    owner = _repository(repo, OWNER_TOKEN)
    _as(server, "owner", f"/repos/{repo.full}/collaborators/lead", "PUT",
        {"permission": "write"})
    owner.gh("PATCH", "", {"has_actions": False})
    assert owner.gh("GET", "")["has_actions"] is False
    watchdog = _repository(repo, cls=module.DeliveryWatchdog)
    head = _commit(watchdog, "five.txt", "five\n", new_branch="openhands/issue-5")
    pull = _open_pull(watchdog, "openhands/issue-5", "Five")["number"]

    # The real condition: Forgejo's 404, and the client reading it as no runs.
    with pytest.raises(HTTPError) as off:
        watchdog.gh("GET", f"/actions/runs?head_sha={head}")
    assert off.value.code == 404
    assert watchdog.workflow_runs(head) == []
    assert watchdog.ci_passed(head) is True
    # A workflow the config requires cannot have run: that still blocks.
    watchdog.config["required_workflow_ids"] = ["ci.yml"]
    assert watchdog.ci_passed(head) is False
    del watchdog.config["required_workflow_ids"]

    owner.gh("POST", "/branch_protections", {
        "rule_name": "main",
        "enable_status_check": True,
        "status_check_contexts": ["software-factory/tests", "software-factory/review"],
        "required_approvals": 2,
    })
    for context in ("software-factory/tests", "software-factory/review"):
        watchdog.gh("POST", f"/statuses/{head}", {"context": context, "state": "success"})
    for who in ("owner", "lead"):
        _as(server, who, f"/repos/{repo.full}/pulls/{pull}/reviews", "POST",
            {"event": "APPROVED", "body": "Accepted.", "commit_id": head})
    _until(lambda: watchdog.gh("GET", f"/pulls/{pull}")["mergeable"] is True)

    # The reviewer's fallback gate reads the same runs: statuses alone decide.
    reviewer_module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    reviewer = _repository(repo, cls=reviewer_module.PullRequestReviewer)
    assert reviewer._classify_all_runs(head) == ("green", [])

    # The station run, as production runs it, merges the pull request.
    config = json.loads(repo.config.read_text())
    repo.config.write_text(json.dumps({**config, "summary_repository": repo.full}))
    monkeypatch.chdir(repo.config.parent)
    monkeypatch.setattr(sys, "argv", ["worker.py"])
    capsys.readouterr()
    module.run_repositories(module.DeliveryWatchdog)
    [line] = [
        json.loads(text) for text in capsys.readouterr().out.splitlines()
        if text.startswith('{"pr"')
    ]
    assert line["pr"] == pull and line["merge"]["merged"] is True
    assert watchdog.gh("GET", f"/pulls/{pull}")["merged"] is True
    assert watchdog.branch_head("main") == line["merge"]["sha"]

    # A 404 for the repository itself is not "Actions off": it still raises.
    missing = SimpleNamespace(full=f"owner/missing-{uuid.uuid4().hex[:8]}", config=repo.config)
    with pytest.raises(HTTPError) as gone:
        _repository(missing, OWNER_TOKEN).workflow_runs(head)
    assert gone.value.code == 404


def test_reviewer_park_puts_the_pull_request_in_the_operators_queue(
    repo, server, tmp_path, monkeypatch, capsys
):
    """A head parked on a staging wait recorded before waits were retired gets
    ``needs-operator``, so it never sits silently (extensions issue 50, PLAN D36)."""
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    owner = _repository(repo, OWNER_TOKEN)
    for name in ("openhands-review", "needs-operator"):
        owner.gh("POST", "/labels", {"name": name, "color": "#1d76db"})
    head = _commit(owner, "six.txt", "six\n", new_branch="openhands/issue-6")
    pull = _open_pull(owner, "openhands/issue-6", "Six")["number"]
    owner.add_labels(pull, ["openhands-review"])
    reviewer = _repository(repo, cls=module.PullRequestReviewer)
    # The wait as an earlier review recorded it, by the reviewer's own account.
    reviewer.gh("POST", f"/pulls/{pull}/reviews", {
        "event": "COMMENT", "commit_id": head,
        "body": "Waiting on staging.\n\n" + module.staging_wait.marker(head, "release-e2e"),
    })

    monkeypatch.chdir(repo.config.parent)
    monkeypatch.setattr(sys, "argv", ["worker.py"])
    for _ in range(2):
        reviewer.run()
    parked = [
        json.loads(text) for text in capsys.readouterr().out.splitlines()
        if '"disposition": "review-staging-wait"' in text
    ]
    assert [line["pr"] for line in parked] == [pull, pull]

    labels = {label["name"] for label in owner.gh("GET", f"/issues/{pull}/labels")}
    assert labels == {"needs-operator"}
    notices = [
        comment for comment in owner.gh_pages(f"/issues/{pull}/comments")
        if module.staging_wait.BLOCKER_MARKER in comment["body"]
    ]
    assert len(notices) == 1
    assert "`needs-operator` label, added when the repository has it, puts this pull request" in notices[0]["body"]
    assert "/openhands review-staging release-e2e" in notices[0]["body"]

    # Released, the blocker is gone: the label the park added comes off.
    pr = owner.gh("GET", f"/pulls/{pull}")
    wait = module.staging_wait.latest_wait(reviewer.reviews(pull), reviewer.github_login, head)
    reviewer._clear_operator_label(pr, wait)
    assert not {label["name"] for label in owner.gh("GET", f"/issues/{pull}/labels")}

    # A new commit ends the wait too: no wait holds the new head, and the
    # park notice for the old head explains the label, so it comes off.
    owner.add_labels(pull, ["needs-operator"])
    _commit(owner, "six-b.txt", "six again\n", branch="openhands/issue-6")
    moved = owner.gh("GET", f"/pulls/{pull}")
    assert moved["head"]["sha"] != head
    assert module.staging_wait.latest_wait(
        reviewer.reviews(pull), reviewer.github_login, moved["head"]["sha"]) is None
    reviewer._clear_operator_label(moved, None)
    assert not {label["name"] for label in owner.gh("GET", f"/issues/{pull}/labels")}

    # A needs-operator nobody's park notice explains is someone else's: it stays.
    other = _commit(owner, "seven.txt", "seven\n", new_branch="openhands/issue-7")
    other_pull = _open_pull(owner, "openhands/issue-7", "Seven")["number"]
    owner.add_labels(other_pull, ["needs-operator"])
    reviewer._clear_operator_label(
        owner.gh("GET", f"/pulls/{other_pull}"),
        {"head_sha": other, "purpose": "release-e2e"},
    )
    assert {label["name"] for label in owner.gh("GET", f"/issues/{other_pull}/labels")} == {"needs-operator"}


def test_reviewer_park_gives_no_label_while_the_staging_check_is_pending(
    repo, server, tmp_path, monkeypatch, capsys
):
    """A parked head whose ``openhands/staging/<purpose>`` status is still pending
    ends without a person, so it gets no ``needs-operator`` until the check ends
    (extensions issue 28)."""
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    owner = _repository(repo, OWNER_TOKEN)
    for name in ("openhands-review", "needs-operator"):
        owner.gh("POST", "/labels", {"name": name, "color": "#1d76db"})
    head = _commit(owner, "eight.txt", "eight\n", new_branch="openhands/issue-8")
    pull = _open_pull(owner, "openhands/issue-8", "Eight")["number"]
    owner.add_labels(pull, ["openhands-review"])
    reviewer = _repository(repo, cls=module.PullRequestReviewer)
    reviewer.gh("POST", f"/pulls/{pull}/reviews", {
        "event": "COMMENT", "commit_id": head,
        "body": "Waiting on staging.\n\n" + module.staging_wait.marker(head, "release-e2e"),
    })
    owner.gh("POST", f"/statuses/{head}", {
        "context": "openhands/staging/release-e2e", "state": "pending",
    })

    monkeypatch.chdir(repo.config.parent)
    monkeypatch.setattr(sys, "argv", ["worker.py"])
    reviewer.run()
    parked = [
        json.loads(text) for text in capsys.readouterr().out.splitlines()
        if '"disposition": "review-staging-wait"' in text
    ]
    assert [(line["pr"], line["operator_label"]) for line in parked] == [
        (pull, "pending-check")
    ]
    assert not {label["name"] for label in owner.gh("GET", f"/issues/{pull}/labels")}

    # The check ends in failure: nothing a person did, so the wait stays and now
    # the head is in the operator's queue.
    owner.gh("POST", f"/statuses/{head}", {
        "context": "openhands/staging/release-e2e", "state": "failure",
    })
    reviewer.run()
    labels = {label["name"] for label in owner.gh("GET", f"/issues/{pull}/labels")}
    assert labels == {"needs-operator"}


def test_an_evidence_comment_ends_a_staging_wait_for_one_review(
    repo, server, tmp_path, monkeypatch, capsys
):
    """Extensions issue 31 on a real Forgejo: only the reviewer's dispatcher to
    the Agent Server is replaced; reviews, comments, permissions and the wait
    scan are the shipped code against the throwaway server."""
    from unittest.mock import Mock

    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    owner = _repository(repo, OWNER_TOKEN)
    owner.gh("POST", "/labels", {"name": "openhands-review", "color": "#1d76db"})
    # ``lead`` may read and comment, but is neither the author nor a writer.
    _as(server, "owner", f"/repos/{repo.full}/collaborators/lead", "PUT",
        {"permission": "read"})
    purpose = "real-worker-e2e"
    head = _commit(owner, "evidence.txt", "evidence\n", new_branch="openhands/issue-31")
    pull = _open_pull(owner, "openhands/issue-31", "Evidence")["number"]
    owner.add_labels(pull, ["openhands-review"])
    reviewer = _repository(repo, cls=module.PullRequestReviewer)
    reviewer.dispatcher = Mock()
    reviewer.dispatcher.deliver.return_value = {
        "disposition": "resumed", "conversation_id": "conv"}
    tag = module.staging_wait.evidence_marker
    comment = lambda text, who="owner": _as(
        server, who, f"/repos/{repo.full}/issues/{pull}/comments", "POST", {"body": text})

    def scan():
        monkeypatch.chdir(repo.config.parent)
        monkeypatch.setattr(sys, "argv", ["worker.py"])
        reviewer.run()
        return [
            json.loads(line) for line in capsys.readouterr().out.splitlines()
            if '"disposition"' in line
        ]

    def wait_review():
        reviewer.gh("POST", f"/pulls/{pull}/reviews", {
            "event": "COMMENT", "commit_id": head,
            "body": "Needs the real run.\n\n" + module.staging_wait.marker(head, purpose),
        })

    # A comment from before the wait, edited afterwards to carry the marker.
    old = comment("an old note")
    time.sleep(2)
    wait_review()
    time.sleep(2)
    _as(server, "owner", f"/repos/{repo.full}/issues/comments/{old['id']}", "PATCH",
        {"body": f"an old note\n{tag(head, purpose)}"})
    notice_marker = module.staging_wait.BLOCKER_MARKER

    assert [line["disposition"] for line in scan()] == ["review-staging-wait"]
    notice = next(
        item for item in owner.gh_pages(f"/issues/{pull}/comments")
        if notice_marker in item["body"]
    )
    assert tag(head, purpose) in notice["body"]

    # None of these starts a review.
    comment(tag("c" * 40, purpose))                      # wrong head
    comment(tag(head, "another-purpose"))                # wrong purpose
    comment(f"evidence\n{tag(head, purpose)}", "lead")   # neither author nor writer
    reviewer.gh("POST", f"/issues/{pull}/comments",
                {"body": f"evidence\n{tag(head, purpose)}"})  # the reviewer account
    time.sleep(1)
    assert [line["disposition"] for line in scan()] == ["review-staging-wait"]
    reviewer.dispatcher.deliver.assert_not_called()

    # The author's evidence starts exactly one review, keyed by that comment.
    good = comment(f"Ran it: output attached.\n{tag(head, purpose)}")
    scan()
    reviewer.dispatcher.deliver.assert_called_once()
    kwargs = reviewer.dispatcher.deliver.call_args.kwargs
    assert kwargs["delivery"] == f"staging:{head}:evidence-comment:{good['id']}"
    assert f"`comment_id: {good['id']}`" in kwargs["prompt"]("conv")

    # That review waits again: no newer comment, no review; a newer one, one more.
    time.sleep(2)
    wait_review()
    time.sleep(2)
    reviewer.dispatcher.deliver.reset_mock()
    assert [line["disposition"] for line in scan()] == ["review-staging-wait"]
    reviewer.dispatcher.deliver.assert_not_called()
    newer = comment(f"More output.\n{tag(head, purpose)}")
    scan()
    reviewer.dispatcher.deliver.assert_called_once()
    assert reviewer.dispatcher.deliver.call_args.kwargs["delivery"] == (
        f"staging:{head}:evidence-comment:{newer['id']}")

    # An authorized person's command still releases the next wait.
    time.sleep(2)
    wait_review()
    time.sleep(2)
    # A station token without admin cannot read another account's permission
    # on Forgejo, so the operator's ``trusted_logins`` stand for write access.
    reviewer.config = {
        **reviewer.config, "maintainers": ["lead"], "trusted_logins": ["lead"]}
    reviewer.__dict__.pop("_collaborator_permissions", None)  # cached per run
    reviewer.dispatcher.deliver.reset_mock()
    comment(f"/openhands review-staging {purpose}", "lead")
    scan()
    reviewer.dispatcher.deliver.assert_called_once()
    assert reviewer.dispatcher.deliver.call_args.kwargs["delivery"].startswith(
        f"staging:{head}:override:")


def test_reviewer_gate_never_waits_for_acceptance_or_the_review_statuses(
    repo, tmp_path, monkeypatch
):
    """The shipped reviewer's check gate, against the protection the factory uses.

    Branch protection requires `software-factory/tests` and
    `software-factory/review`. Acceptance sets the first and, from the reviews,
    the second, and runs beside the reviewers: a missing, pending or failed
    acceptance result never blocks or delays a review (operator, 24 December
    2026; openhands-factory issue 100), and waiting on the review statuses
    meant no review was ever posted (staging factory, 24 December 2026). A
    real CI check on the head still gates.
    """
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    owner = _repository(repo, OWNER_TOKEN)
    reviewer = _repository(repo, cls=module.PullRequestReviewer)
    head = _commit(reviewer, "gate.txt", "gate\n", new_branch="openhands/issue-3")
    pull = _open_pull(reviewer, "openhands/issue-3", "Gate")
    owner.gh("POST", "/branch_protections", {
        "rule_name": "main",
        "enable_status_check": True,
        "status_check_contexts": ["software-factory/tests", "software-factory/review"],
        "required_approvals": 1,
    })

    def status(context, state):
        owner.gh("POST", f"/statuses/{head}", {"context": context, "state": state})

    def gate():
        return reviewer._classify_check_runs(reviewer.gh("GET", f"/pulls/{pull['number']}"))

    # No tests status at all, then pending, then failed: always reviewable.
    assert gate() == ("green", [])
    status("software-factory/tests", "pending")
    status("software-factory/review", "pending")
    status("software-factory/review/factory-reviewer-a", "pending")
    assert gate() == ("green", [])
    status("software-factory/tests", "failure")
    status("software-factory/review", "failure")
    assert gate() == ("green", [])

    # Without protection the gate reads every status on the head: the same
    # rule for the factory's statuses, and a failing CI check still blocks.
    [rule] = owner.gh("GET", "/branch_protections")
    owner.gh("DELETE", f"/branch_protections/{rule['rule_name']}")
    assert reviewer.required_check_contexts(pull["number"]) == []
    assert gate() == ("green", [])
    status("ci/lint", "failure")
    assert gate() == ("blocked", ["ci/lint"])


def test_request_only_reviewers_follow_their_own_forgejo_requests(
    repo, server, tmp_path, monkeypatch
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    owner = _repository(repo, OWNER_TOKEN)
    _as(server, "owner", f"/repos/{repo.full}/collaborators/lead", "PUT",
        {"permission": "write"})
    monkeypatch.setenv("FORGEJO_E2E_LEAD_TOKEN", server.tokens["lead"])
    head = _commit(owner, "request.txt", "request\n", new_branch="openhands/issue-276")
    number = _open_pull(owner, "openhands/issue-276", "Native review requests")["number"]
    owner.gh("POST", "/labels", {"name": "openhands-review", "color": "1d76db"})
    owner.add_labels(number, ["openhands-review"])
    owner.gh("POST", f"/statuses/{head}", {"context": "ci/lint", "state": "pending"})
    reviewers = []
    for login, token in (("dev", DEV_TOKEN), ("lead", "FORGEJO_E2E_LEAD_TOKEN")):
        reviewer = _repository(repo, token, cls=module.PullRequestReviewer)
        reviewer.config.update(review_requests_only=True, trigger_reviewer=login)
        reviewers.append(reviewer)

    def gate_comment_authors():
        return {comment["user"]["login"]
                for comment in owner.gh_pages(f"/issues/{number}/comments")
                if "Review waiting on checks" in comment["body"]}

    for reviewer in reviewers:
        reviewer.run()
    assert gate_comment_authors() == set()
    for login, expected in (("dev", {"dev"}), ("lead", {"dev", "lead"})):
        owner.gh("POST", f"/pulls/{number}/requested_reviewers", {"reviewers": [login]})
        for reviewer in reviewers:
            reviewer.run()
        assert gate_comment_authors() == expected


def test_station_run_records_request_receipts(repo, tmp_path, monkeypatch):
    """run_repositories, as a station's entry point calls it, records every request."""
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    receipts = tmp_path / "receipts"
    monkeypatch.setenv("GITHUB_API_RECEIPT_DIR", str(receipts))
    monkeypatch.setenv("AUTOMATION_RUN_ID", "e2e-run")
    config = json.loads(repo.config.read_text())
    repo.config.write_text(json.dumps({**config, "summary_repository": repo.full}))
    monkeypatch.chdir(repo.config.parent)
    monkeypatch.setattr(sys, "argv", ["worker.py"])

    module.run_repositories(module.DeliveryWatchdog)

    [receipt] = receipts.glob("*.jsonl")
    records = [json.loads(line) for line in receipt.read_text().splitlines()]
    assert receipt.name == "github-delivery-watchdog-e2e-run.jsonl"
    operations = [r["operation"] for r in records]
    assert operations[0] == "rest:GET:user"
    assert "rest:GET:repos/pulls" in operations
    # Every request succeeds but one expected read: the summary repository here
    # belongs to a user, not an organisation, so the watchdog's look for
    # `status/needs-decision` among the owner's organisation labels (after the
    # repository's own) answers 404, and it opens the summary without a status.
    assert [
        (r["operation"], r["response_class"]) for r in records
        if r["response_class"] != "2xx"
    ] == [("rest:GET:orgs", "4xx")]
    assert {r["github_login"] for r in records[1:]} == {"dev"}


def test_watchdog_run_reports_its_completion_to_the_automation_callback(
    repo, tmp_path, monkeypatch
):
    """The watchdog starts no conversation, so run_repositories posts its COMPLETED or FAILED."""
    import http.server
    import threading

    received = []

    class Callback(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.headers["Authorization"], json.loads(body)))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Callback)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
        monkeypatch.setenv("GITHUB_API_RECEIPT_DIR", str(tmp_path / "receipts"))
        monkeypatch.setenv("AUTOMATION_RUN_ID", "e2e-callback")
        monkeypatch.setenv("AUTOMATION_CALLBACK_API_KEY", "callback-key")
        monkeypatch.setenv(
            "AUTOMATION_CALLBACK_URL", f"http://127.0.0.1:{server.server_port}/complete"
        )
        monkeypatch.chdir(repo.config.parent)
        monkeypatch.setattr(sys, "argv", ["worker.py"])
        config = json.loads(repo.config.read_text())
        repo.config.write_text(json.dumps({**config, "summary_repository": repo.full}))

        module.run_repositories(module.DeliveryWatchdog)

        assert received == [
            ("Bearer callback-key", {"status": "COMPLETED", "run_id": "e2e-callback"})
        ]

        received.clear()
        missing = f"owner/missing-{uuid.uuid4().hex[:8]}"
        repo.config.write_text(json.dumps({**config, "repos": [missing]}))
        with pytest.raises(RuntimeError, match=missing):
            module.run_repositories(module.DeliveryWatchdog)
        [(_, body)] = received
        assert body["status"] == "FAILED" and missing in body["error"]
    finally:
        server.shutdown()


def test_station_failure_line_shows_status_operation_and_quota_keys(
    repo, tmp_path, monkeypatch, capsys
):
    """A real 404 prints its status and the receipt's operation, and nothing sensitive."""
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    receipts = tmp_path / "receipts"
    monkeypatch.setenv("GITHUB_API_RECEIPT_DIR", str(receipts))
    monkeypatch.setenv("AUTOMATION_RUN_ID", "e2e-failure-line")
    monkeypatch.chdir(repo.config.parent)
    missing = f"owner/missing-{uuid.uuid4().hex[:8]}"
    config = json.loads(repo.config.read_text())
    config["repos"] = [missing, repo.full]
    repo.config.write_text(json.dumps(config))
    monkeypatch.setattr(sys, "argv", ["worker.py"])

    with pytest.raises(RuntimeError, match=missing):
        module.run_repositories(module.DeliveryWatchdog)

    captured = capsys.readouterr()
    output = captured.out + captured.err
    printed = [json.loads(l) for l in captured.out.splitlines() if l.startswith("{")]
    [line] = [p for p in printed if p.get("repository") == missing and "error" in p]
    [receipt] = receipts.glob("*.jsonl")
    records = [json.loads(l) for l in receipt.read_text().splitlines()]
    # The missing repository runs first: its attempts are the records up to the first 2xx
    # that follows a 4xx (the next repository's). Its last record is the attempt that raised;
    # the watchdog's stall scan may have caught an earlier 404 of its own.
    first_4xx = next(i for i, r in enumerate(records) if r["response_class"] == "4xx")
    next_run = next(
        (i for i, r in enumerate(records) if i > first_4xx and r["response_class"] == "2xx"),
        len(records),
    )
    missing_run = records[:next_run]
    assert missing_run[-1]["response_class"] == "4xx"
    failed = missing_run[-1]
    quota_keys = {"quota_resource", "quota_remaining", "quota_reset", "retry_after"}
    assert line["repository"] == missing
    assert line["error"] == "HTTPError"
    assert line["status"] == 404
    assert line["operation"] == failed["operation"]
    assert {k: v for k, v in line.items() if k in quota_keys} == {
        k: v for k, v in failed.items() if k in quota_keys
    }
    # The next repository still ran.
    assert any(r["response_class"] == "2xx" and r["operation"] == "rest:GET:repos/pulls"
              for r in records)
    for secret in (DEV_TOKEN, OWNER_TOKEN):
        assert os.environ[secret] not in output
    assert "http://" not in output and "api/v1" not in output


def test_lists_longer_than_one_page(repo):
    """More than 50 timeline entries, comments and commit statuses all come back."""
    dev = _repository(repo)
    for n in range(30):
        dev.gh("POST", "/labels", {"name": f"area-{n:02d}", "color": "#0e8a16"})
    number = dev.gh("POST", "/issues", {"title": "Busy issue"})["number"]
    for n in range(55):
        dev.gh("POST", f"/issues/{number}/comments", {"body": f"comment {n}"})
    names = [f"area-{n:02d}" for n in range(30)]
    dev.add_labels(number, names)
    for name in names[:25]:
        dev.remove_label(number, name)
    # The review request comes last, past the first two pages of the timeline.
    head = _commit(dev, "busy.txt", "busy\n", new_branch="openhands/issue-7")
    pull = _open_pull(dev, "openhands/issue-7", "Busy pull request")["number"]
    for n in range(55):
        dev.gh("POST", f"/issues/{pull}/comments", {"body": f"pr comment {n}"})
    for n in range(30):
        dev.add_labels(pull, [names[n]])
    dev.gh("POST", f"/pulls/{pull}/requested_reviewers", {"reviewers": ["owner"]})

    comments = dev.gh_pages(f"/issues/{number}/comments")
    assert [c["body"] for c in comments] == [f"comment {n}" for n in range(55)]
    events = dev.issue_events(number)
    assert len([e for e in events if e["event"] == "labeled"]) == 30
    assert len([e for e in events if e["event"] == "unlabeled"]) == 25
    pull_events = dev.issue_events(pull)
    # The push, 55 comments, 30 labels and then the request: past page one.
    assert len(pull_events) == 87
    [requested] = [e for e in pull_events if e["event"] == "review_requested"]
    assert requested["requested_reviewer"]["login"] == "owner"

    for n in range(55):
        dev.gh("POST", f"/statuses/{head}", {"context": f"ci/{n:02d}", "state": "success"})
    assert len(dev.statuses(head)) == 55
    assert len(dev.check_runs(head)) == 55


def test_lists_that_drop_items_after_paging(repo, server):
    """The timeline drops inline review comments after paging, and the reviews
    list hides another user's pending review while counting it: short pages
    that are not the last ones."""
    _as(server, "owner", f"/repos/{repo.full}/collaborators/lead", "PUT", {"permission": "write"})
    dev = _repository(repo)
    owner = _repository(repo, OWNER_TOKEN)
    lead = SimpleNamespace(
        gh=lambda method, path, body=None: _as(server, "lead", f"/repos/{repo.full}{path}", method, body)
    )
    for n in range(30):
        dev.gh("POST", "/labels", {"name": f"step-{n:02d}", "color": "#0e8a16"})
    head = _commit(dev, "lines.txt", "".join(f"line {n}\n" for n in range(10)),
                   new_branch="openhands/issue-8")
    pull = _open_pull(dev, "openhands/issue-8", "Many reviews")["number"]

    # Inline comments first, early in the timeline.
    owner.submit_review(pull, {
        "event": "COMMENT", "body": "Inline notes.", "commit_id": head,
        "comments": [
            {"path": "lines.txt", "body": f"note {n}", "line": n + 1, "side": "RIGHT"}
            for n in range(3)
        ],
    })
    # Another user's pending review, which dev cannot see but Forgejo counts.
    pending = lead.gh("POST", f"/pulls/{pull}/reviews", {"body": "draft", "commit_id": head})
    assert pending["state"] == "PENDING"
    # Then more than a page of events: 30 labels added and 30 removed.
    names = [f"step-{n:02d}" for n in range(30)]
    for name in names:
        dev.add_labels(pull, [name])
    for name in names:
        dev.remove_label(pull, name)
    dev.gh("POST", f"/pulls/{pull}/requested_reviewers", {"reviewers": ["owner"]})

    events = dev.issue_events(pull)
    labeled = [e["label"]["name"] for e in events if e["event"] == "labeled"]
    unlabeled = [e["label"]["name"] for e in events if e["event"] == "unlabeled"]
    assert sorted(labeled) == names and sorted(unlabeled) == names
    assert events[-1]["event"] == "review_requested"
    assert events[-1]["requested_reviewer"]["login"] == "owner"

    for n in range(54):
        owner.submit_review(pull, {"event": "COMMENT", "body": f"review {n}", "commit_id": head})
    reviews = dev.reviews(pull)
    assert len(reviews) == 55
    assert {r["user"]["login"] for r in reviews} == {"owner"}
    assert "PENDING" not in {r["state"] for r in reviews}


def test_timeline_reads_past_pages_of_only_inline_comments(repo):
    """One review with 110 inline comments makes Forgejo answer a whole
    timeline page as null; the label events after it are still read."""
    dev = _repository(repo)
    owner = _repository(repo, OWNER_TOKEN)
    names = [f"after-{n}" for n in range(6)]
    for name in names:
        dev.gh("POST", "/labels", {"name": name, "color": "#0e8a16"})
    head = _commit(dev, "long.txt", "".join(f"line {n}\n" for n in range(120)),
                   new_branch="openhands/issue-9")
    pull = _open_pull(dev, "openhands/issue-9", "Long review")["number"]
    owner.submit_review(pull, {
        "event": "COMMENT", "body": "Line by line.", "commit_id": head,
        "comments": [
            {"path": "long.txt", "body": f"line note {n}", "line": n + 1, "side": "RIGHT"}
            for n in range(110)
        ],
    })
    for name in names:
        dev.add_labels(pull, [name])

    # The raw timeline: a whole page of nothing but inline comments is null.
    pages = [
        dev.gh("GET", f"/issues/{pull}/timeline?limit=50&page={page}") for page in (1, 2, 3)
    ]
    assert pages[1] is None or pages[1] == {}
    assert pages[2]

    labeled = [e["label"]["name"] for e in dev.issue_events(pull) if e["event"] == "labeled"]
    assert labeled == names
    # A plain issue's timeline still ends at its first empty page.
    number = dev.gh("POST", "/issues", {"title": "Plain"})["number"]
    dev.add_labels(number, names[:1])
    assert [e["event"] for e in dev.issue_events(number)] == ["labeled"]


def test_permission_reads_with_a_write_only_token(repo, server, monkeypatch):
    """Station accounts have write, not admin: Forgejo refuses them other users'
    permissions, and only the configured trusted_logins stand in."""
    _as(server, "owner", f"/repos/{repo.full}/collaborators/lead", "PUT", {"permission": "write"})
    dev = _repository(repo)
    with pytest.raises(HTTPError) as refused:
        dev.gh("GET", "/collaborators/lead/permission")
    assert refused.value.code == 403

    assert dev.collaborator_permission("dev") == "write"
    assert dev.collaborator_permission("owner") == "admin"
    assert dev.collaborator_permission("lead") is None
    assert not dev.has_write("lead")
    assert dev.collaborator_permission("nobody-by-that-name") is None

    config = json.loads(repo.config.read_text())
    repo.config.write_text(json.dumps({**config, "trusted_logins": ["lead"]}))
    trusting = _repository(repo)
    assert trusting.has_write("lead")
    # A trusted name does not lift a login the server does answer for.
    _as(server, "owner", f"/repos/{repo.full}/collaborators/dev", "PUT", {"permission": "read"})
    assert trusting.collaborator_permission("dev") == "read"

    # The reviewer's legacy path and the repo monitor read the same way.
    reviewer = _load_script("github-pr-reviewer", monkeypatch, "reviewer_main_e2e")
    pr = {"head": {"repo": {"full_name": repo.full}}, "user": {"login": "lead"}}
    assert reviewer._head_is_trusted(server.tokens["dev"], repo.full, pr) is False
    reviewer.TRUSTED_LOGINS = ("lead",)
    assert reviewer._head_is_trusted(server.tokens["dev"], repo.full, pr) is True


def test_organisation_repository_owner_and_labels(server, tmp_path, monkeypatch):
    """Forgejo answers "owner" for an organisation owner, and removes an
    organisation label only by name."""
    org = f"acme-{uuid.uuid4().hex[:6]}"
    _as(server, "owner", "/orgs", "POST", {"username": org})
    _as(server, "owner", f"/orgs/{org}/repos", "POST", {"name": "app", "auto_init": True, "default_branch": "main"})
    team = _as(server, "owner", f"/orgs/{org}/teams", "POST", {
        "name": "writers", "permission": "write", "includes_all_repositories": True,
        "units": ["repo.code", "repo.issues", "repo.pulls"],
    })
    _as(server, "owner", f"/teams/{team['id']}/members/dev", "PUT")
    _as(server, "owner", f"/orgs/{org}/labels", "POST", {"name": "org-wide", "color": "#111111"})
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    config = tmp_path / "org-config.json"
    config.write_text(json.dumps({"repository": f"{org}/app", "forgejo_url": server.url}))
    owner = _client().GitHubRepository(config, github_token_secret=OWNER_TOKEN)
    dev = _client().GitHubRepository(config, github_token_secret=DEV_TOKEN)

    assert owner.gh("GET", "/collaborators/owner/permission")["permission"] == "owner"
    assert owner.collaborator_permission("owner") == "admin"
    assert dev.collaborator_permission("dev") == "write"

    number = dev.gh("POST", "/issues", {"title": "Org labels"})["number"]
    dev.add_labels(number, ["org-wide"])
    dev.remove_label(number, "org-wide")
    assert dev.gh("GET", f"/issues/{number}")["labels"] == []


def test_a_second_status_label_replaces_the_first(org_repo):
    """Forgejo keeps one label of an exclusive scope when stations add them one
    call at a time, and leaves flags alone."""
    dev = _repository(org_repo)
    number = dev.gh("POST", "/issues", {"title": "Status"})["number"]
    dev.add_labels(number, ["status/ready"])
    dev.add_labels(number, ["needs-operator"])
    dev.add_labels(number, ["stalled"])
    dev.add_labels(number, ["status/in-progress"])
    assert _label_names(dev, number) == {"needs-operator", "stalled", "status/in-progress"}
    dev.add_labels(number, ["status/needs-decision"])
    assert _label_names(dev, number) == {"needs-operator", "stalled", "status/needs-decision"}
    unlabeled = [
        event["label"]["name"]
        for event in dev.issue_events(number)
        if event.get("event") == "unlabeled"
    ]
    assert unlabeled == ["status/ready", "status/in-progress"]


def test_developer_never_calls_a_work_in_progress_pull_request_a_conflict(
    repo, tmp_path, monkeypatch
):
    """Forgejo reports a "WIP:" pull request (``draft``) unmergeable without any conflict."""
    module = worker("github-issue-to-pr", tmp_path, monkeypatch)
    developer = object.__new__(module.IssueToPR)
    developer.__dict__.update(_repository(repo).__dict__)
    _commit(developer, "wip.txt", "wip\n", new_branch="openhands/issue-3")
    _commit(developer, "base.txt", "base\n")
    pull = _open_pull(developer, "openhands/issue-3", "WIP: Unfinished")
    base_sha = developer.branch_head("main")

    current = _until(
        lambda: (lambda pr: pr if pr["mergeable"] is not None else None)(
            developer.gh("GET", f"/pulls/{pull['number']}")
        )
    )
    assert current["mergeable"] is False and current["draft"] is True
    assert developer.compare("main", "openhands/issue-3")["status"] == "diverged"
    assert developer._confirmed_conflict(pull, "main", base_sha) is False

    # Ready for review, it has no conflict and becomes mergeable.
    developer.gh("PATCH", f"/pulls/{pull['number']}", {"title": "Unfinished"})
    _until(lambda: developer.gh("GET", f"/pulls/{pull['number']}")["mergeable"] is True)
    assert developer._confirmed_conflict(pull, "main", base_sha) is False


def test_developer_work_lookup_ignores_a_fork_on_the_same_branch_name(
    repo, server, tmp_path, monkeypatch
):
    """Forgejo's head.label is the bare branch name even for a fork's pull
    request, so a fork's `openhands/issue-N` is not this issue's work."""
    module = worker("github-issue-to-pr", tmp_path, monkeypatch)
    developer = object.__new__(module.IssueToPR)
    developer.__dict__.update(_repository(repo).__dict__)
    _as(server, "owner", f"/repos/{repo.full}/collaborators/lead", "PUT", {"permission": "read"})
    name = repo.full.split("/", 1)[1]
    fork = _as(server, "lead", f"/repos/{repo.full}/forks", "POST", {})
    assert fork["full_name"] == f"lead/{name}"
    _as(server, "lead", f"/repos/lead/{name}/contents/fork.txt", "POST", {
        "content": base64.b64encode(b"fork\n").decode(), "message": "Fork work",
        "branch": "main", "new_branch": "openhands/issue-5",
    })
    pull = _as(server, "lead", f"/repos/{repo.full}/pulls", "POST", {
        "head": "lead:openhands/issue-5", "base": "main", "title": "From a fork",
    })
    assert pull["head"]["label"] == "openhands/issue-5"
    assert pull["head"]["repo"]["full_name"] == f"lead/{name}"
    issue = developer.gh("POST", "/issues", {"title": "Five", "body": "b"})

    assert developer._work_present(issue, "openhands/issue-5", {}) is False
    # This repository's own branch of that name is the work, and so is its own
    # pull request after the branch is deleted.
    _commit(developer, "own.txt", "own\n", new_branch="openhands/issue-5")
    assert developer._work_present(issue, "openhands/issue-5", {}) is True
    own = _open_pull(developer, "openhands/issue-5", "Own work")
    developer.gh("PATCH", f"/pulls/{own['number']}", {"state": "closed"})
    developer.gh("DELETE", "/branches/openhands%2Fissue-5")
    assert developer._work_present(issue, "openhands/issue-5", {}) is True


def test_reviewer_gate_does_not_wait_for_acceptance_behind_a_glob(
    repo, tmp_path, monkeypatch
):
    """Protection `software-factory/*`: what the glob requires beyond the review
    statuses is acceptance's result, which never gates a review."""
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    owner = _repository(repo, OWNER_TOKEN)
    reviewer = _repository(repo, cls=module.PullRequestReviewer)
    head = _commit(reviewer, "glob.txt", "glob\n", new_branch="openhands/issue-6")
    pull = _open_pull(reviewer, "openhands/issue-6", "Glob")
    owner.gh("POST", "/branch_protections", {
        "rule_name": "main", "enable_status_check": True,
        "status_check_contexts": ["software-factory/*"], "required_approvals": 1,
    })

    def status(context, state):
        owner.gh("POST", f"/statuses/{head}", {"context": context, "state": state})

    def gate():
        return reviewer._classify_check_runs(reviewer.gh("GET", f"/pulls/{pull['number']}"))

    # Nothing reported yet: the glob is unmatched and still never waited on.
    assert gate() == ("green", [])
    status("software-factory/review", "pending")
    assert gate() == ("green", [])
    status("software-factory/tests", "failure")
    assert gate() == ("green", [])

    # A review status context covering the tests is refused at startup.
    config = json.loads(repo.config.read_text())
    repo.config.write_text(json.dumps({**config, "review_status_context": "software-factory"}))
    with pytest.raises(ValueError, match="software-factory/tests"):
        _repository(repo, cls=module.PullRequestReviewer)


def test_clone_with_the_token_header(repo, server, tmp_path, monkeypatch):
    """The developer's shipped git path (``_git``, the token as an HTTP header)
    clones, commits and pushes; the token never lands in the clone."""
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path / "developer"))
    developer = _load_script("github-issue-to-pr", monkeypatch, "developer_main_e2e")
    token = server.tokens["dev"]
    target, base_sha = developer._prepare_repository(
        token, repo.full, 1, "e2e", "main", "openhands/issue-1"
    )
    (target / "change.txt").write_text("from the developer\n")
    assert developer._commit_agent_work(target, 1, "Change", base_sha) == 1
    developer._push_branch(target, "openhands/issue-1", token)
    pushed = developer._git(["rev-parse", "HEAD"], cwd=target).stdout.strip()
    assert _repository(repo).branch_head("openhands/issue-1") == pushed
    # Without the header the private repository refuses the same remote.
    assert developer._git(["ls-remote", "origin"], cwd=target, check=False).returncode != 0
    assert (target / "README.md").exists()
    assert server.tokens["dev"] not in (target / ".git" / "config").read_text()
    assert Path(target / ".git").is_dir()


def _shell(command, env, cwd=None):
    """Run one agent instruction the way the agent's terminal runs it: in bash."""
    return subprocess.run(
        ["bash", "-c", command], env=env, cwd=cwd, capture_output=True, text=True, timeout=120
    )


def test_agent_git_instructions_clone_push_and_fetch_a_pull_request(repo, server, tmp_path):
    """The exact Git commands the station prompts give agents work as written.

    The developer clones and pushes with the token sent as a header, and the
    reviewer fetches a pull request's ref the same way; neither writes the token
    into the clone's config.
    """
    run = _repository(repo)
    token = server.tokens["dev"]
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "GIT_TERMINAL_PROMPT": "0",
        DEV_TOKEN: token,
    }
    clone = _shell(f"{run.git_command} clone {run.clone_url} work", env, cwd=tmp_path)
    assert clone.returncode == 0, clone.stderr.replace(token, "[REDACTED]")
    work = tmp_path / "work"
    (work / "agent.txt").write_text("written by the agent\n")
    for command in (
        "git -c user.name=dev -c user.email=dev@example.test checkout -q -b agent-branch",
        "git add agent.txt",
        "git -c user.name=dev -c user.email=dev@example.test commit -q -m 'Agent change'",
        f"{run.git_command} push origin HEAD:refs/heads/agent-branch",
    ):
        result = _shell(command, env, cwd=work)
        assert result.returncode == 0, result.stderr.replace(token, "[REDACTED]")
    head = _shell("git rev-parse HEAD", env, cwd=work).stdout.strip()
    assert run.gh("GET", "/branches/agent-branch")["commit"]["id"] == head

    number = _open_pull(run, "agent-branch", "Agent change")["number"]
    review = tmp_path / "review"
    for command in (
        f"git init -q {review}",
        f"git -C {review} remote add origin {run.clone_url}",
        f"{run.git_command} -C {review} fetch -q origin refs/pull/{number}/head",
        f"git -C {review} checkout -q --detach FETCH_HEAD",
    ):
        result = _shell(command, env)
        assert result.returncode == 0, result.stderr.replace(token, "[REDACTED]")
    assert _shell(f"git -C {review} rev-parse HEAD", env).stdout.strip() == head

    without_header = _shell(f"git -C {review} fetch -q origin refs/pull/{number}/head", env)
    assert without_header.returncode != 0
    for checkout in (work, review):
        assert token not in (checkout / ".git" / "config").read_text()


def _gitea_mcp():
    found = shutil.which("gitea-mcp")
    pinned = Path.home() / ".cache" / "gitea-mcp-1.14.0" / "bin" / "gitea-mcp"
    return found or (str(pinned) if pinned.is_file() else None)


class _McpSession:
    """A stdio JSON-RPC session with one gitea-mcp process."""

    def __init__(self, binary, url, token):
        self.process = subprocess.Popen(
            [binary, "-t", "stdio", "-H", url],
            env={"PATH": "/usr/bin:/bin", "GITEA_ACCESS_TOKEN": token},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True,
        )
        self.next_id = 0
        self.request("initialize", {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "factory-e2e", "version": "0"},
        })
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _send(self, message):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def request(self, method, params=None):
        self.next_id += 1
        self._send({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}})
        while True:
            line = self.process.stdout.readline()
            if not line:
                raise AssertionError("gitea-mcp closed its output")
            message = json.loads(line)
            if message.get("id") == self.next_id:
                assert "error" not in message, message["error"]
                return message["result"]

    def call(self, tool, **arguments):
        result = self.request("tools/call", {"name": tool, "arguments": arguments})
        text = "".join(part.get("text", "") for part in result.get("content") or [])
        assert not result.get("isError"), text
        return json.loads(text) if text[:1] in "[{\"" else text

    def close(self):
        self.process.terminate()
        self.process.wait(timeout=10)


# Every (tool, method) the station prompts and the `github` skill tell an agent to use.
PROMPT_TOOL_METHODS = {
    "issue_read": {"get", "get_comments", "get_labels", "get_blocked_by"},
    "issue_write": {"add_comment", "update", "update_comment", "delete_comment",
                    "add_labels", "remove_label"},
    "label_write": {"create_repo_label"},
    "pull_request_read": {"get", "get_diff", "get_files", "get_commits", "get_reviews",
                          "get_review_comments", "get_comments", "get_status"},
    "pull_request_write": {"create", "update", "merge", "update_branch", "add_reviewers"},
    "pull_request_review_write": {"create"},
    "commit_read": {"get_status"},
    "actions_run_read": {"list_runs", "get_run"},
    "repo_read": {"get"},
}
PROMPT_TOOLS = {"get_me", "get_file_contents", "search_issues", "list_issues",
                "list_pull_requests"}


@pytest.mark.skipif(_gitea_mcp() is None, reason="needs the gitea-mcp binary")
def test_gitea_mcp_does_what_the_prompts_tell_agents(repo, server):
    """The tools, methods and arguments the prompts name exist, and do the job.

    The developer opens a pull request and labels it by name; the reviewer
    publishes an approval with an inline comment on the exact head.
    """
    dev = _McpSession(_gitea_mcp(), server.url, server.tokens["dev"])
    owner_session = _McpSession(_gitea_mcp(), server.url, server.tokens["owner"])
    try:
        tools = {tool["name"]: tool for tool in dev.request("tools/list")["tools"]}
        for name in PROMPT_TOOLS:
            assert name in tools
        for name, methods in PROMPT_TOOL_METHODS.items():
            enum = set(tools[name]["inputSchema"]["properties"]["method"]["enum"])
            assert methods <= enum, (name, methods - enum)
        comment_fields = tools["pull_request_review_write"]["inputSchema"]["properties"][
            "comments"]["items"]["properties"]
        assert {"path", "new_line_num", "body"} <= set(comment_fields)

        owner, name = repo.full.split("/")
        where = {"owner": owner, "repo": name}
        run = _repository(repo)
        _as(server, "owner", f"/repos/{repo.full}/labels", "POST",
            {"name": "openhands-review", "color": "#00aa00"})
        head = _commit(run, "feature.txt", "one\ntwo\n", new_branch="feature")

        pull = dev.call("pull_request_write", method="create", base="main",
                        head="feature", title="[#1] Feature", body="Closes #1", **where)
        assert pull["head"]["sha"] == head
        number = pull["number"]
        dev.call("issue_write", method="add_labels", issue_number=number,
                 labels=["openhands-review"], **where)
        assert [l["name"] for l in run.gh("GET", f"/issues/{number}/labels")] == ["openhands-review"]
        dev.call("issue_write", method="remove_label", issue_number=number,
                 label_id="openhands-review", **where)
        assert run.gh("GET", f"/issues/{number}/labels") == []

        review = owner_session.call(
            "pull_request_review_write", method="create", pull_number=number,
            commit_id=head, state="APPROVED", body="Clean.\n\n✅ APPROVED",
            comments=[{"path": "feature.txt", "new_line_num": 2, "body": "Line two is fine."}],
            **where,
        )
        assert review["state"] == "APPROVED"
        [inline] = dev.call("pull_request_read", method="get_review_comments",
                            pull_number=number, **where)
        assert inline["path"] == "feature.txt" and inline["position"] == 2
        reply = dev.call("issue_write", method="add_comment", issue_number=number,
                         body=f"Answered {inline['html_url']}", **where)
        assert reply["user"] == "dev"
    finally:
        dev.close()
        owner_session.close()


def _behind_pull(repo, module, tmp_path, number, labelled=False, ready=True):
    """A mergeable pull request whose base has moved on, and its watchdog.

    Accepted (both statuses green on its head) unless `ready` is false."""
    owner = _repository(repo, OWNER_TOKEN)
    watchdog = _repository(repo, cls=module.DeliveryWatchdog)
    if not any(label["name"] == "openhands-review" for label in watchdog.gh("GET", "/labels")):
        watchdog.gh("POST", "/labels", {"name": "openhands-review", "color": "#1d76db"})
    head = _commit(watchdog, f"f{number}.txt", "x\n", new_branch=f"openhands/issue-{number}")
    pull = _open_pull(watchdog, f"openhands/issue-{number}", f"P{number}")["number"]
    _commit(watchdog, f"base{number}.txt", "base\n")
    for context in ("software-factory/tests", "software-factory/review") if ready else ():
        watchdog.gh("POST", f"/statuses/{head}", {"context": context, "state": "success"})
    if labelled:
        watchdog.add_labels(pull, ["openhands-review"])
    # Forgejo re-checks mergeability after the base moves; wait until the
    # answer is stable, not a stale True from before the check was queued.
    def settled():
        first = watchdog.gh("GET", f"/pulls/{pull}")["mergeable"]
        time.sleep(2)
        return first is True and watchdog.gh("GET", f"/pulls/{pull}")["mergeable"] is True

    _until(settled)
    return owner, watchdog, pull, head


def _label_names(run, pull):
    return {label["name"] for label in run.gh("GET", f"/issues/{pull}/labels")}


def test_watchdog_labels_only_after_a_successful_branch_update(repo, tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    _, watchdog, pull, head = _behind_pull(repo, module, tmp_path, 21)
    assert watchdog.merge(pull, head) == {"updated": True}
    new = watchdog.gh("GET", f"/pulls/{pull}")["head"]["sha"]
    assert watchdog.compare("main", new)["behind_by"] == 0
    assert _label_names(watchdog, pull) == {"openhands-review"}

    # The head moves before the update: no update, so no label.
    _, watchdog, other, other_head = _behind_pull(repo, module, tmp_path, 22)
    _commit(watchdog, "moved.txt", "m\n", branch="openhands/issue-22")
    assert watchdog.merge(other, other_head) is None  # gate re-reads the head
    assert watchdog.update_pull_branch(other, other_head) == {"updated": False, "reason": "head moved"}
    assert _label_names(watchdog, other) == set()

    # The update request itself raises: no label either.
    _, watchdog, third, third_head = _behind_pull(repo, module, tmp_path, 23)
    real = watchdog.gh

    def failing(method, path, *args, **kwargs):
        if path.endswith("/update?style=merge"):
            raise HTTPError("u", 500, "boom", {}, None)
        return real(method, path, *args, **kwargs)

    monkeypatch.setattr(watchdog, "gh", failing)
    assert watchdog.merge(third, third_head)["blocked"] is True
    monkeypatch.setattr(watchdog, "gh", real)
    assert _label_names(watchdog, third) == set()


def test_reviewer_finishing_on_an_old_head_leaves_the_label_on_the_updated_head(
    repo, server, tmp_path, monkeypatch, capsys
):
    """Extensions issue 66: the race seen on opspilot PR 213."""
    reviewer_module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    reviewer = _repository(repo, cls=reviewer_module.PullRequestReviewer)
    watchdog_module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    _, watchdog, pull, head = _behind_pull(repo, watchdog_module, tmp_path, 24, labelled=True)
    reviewer.gh("POST", f"/pulls/{pull}/reviews", {
        "event": "COMMENT", "commit_id": head, "body": "Reviewed A.",
    })

    # The scan has read head A; before it reaches its label removal, the
    # watchdog updates the branch and relabels the pull request.
    original = reviewer._reviewed_current_head_without_clarification
    raced = []

    def scan_then_update(number, sha, *rest):
        found = original(number, sha, *rest)
        if not raced:
            raced.append(watchdog.merge(number, sha))
        return found

    monkeypatch.setattr(reviewer, "_reviewed_current_head_without_clarification", scan_then_update)
    monkeypatch.chdir(repo.config.parent)
    monkeypatch.setattr(sys, "argv", ["worker.py"])
    reviewer.run()
    assert raced == [{"updated": True}]
    new = reviewer.gh("GET", f"/pulls/{pull}")["head"]["sha"]
    assert new != head
    assert _label_names(reviewer, pull) == {"openhands-review"}

    # The next scan selects head B for review instead of reporting A as
    # already reviewed.
    monkeypatch.setattr(reviewer, "_reviewed_current_head_without_clarification", original)
    started = []

    def start(repository_id, pr, trigger, sha, *args, **kwargs):
        started.append((pr["number"], sha))
        return {"disposition": "created"}

    monkeypatch.setattr(reviewer, "_start_review", start)
    capsys.readouterr()
    reviewer.run()
    assert started == [(pull, new)]
    assert "review-already-published" not in capsys.readouterr().out


def test_reviewer_still_removes_the_label_when_the_head_is_unchanged(
    repo, server, tmp_path, monkeypatch
):
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    owner = _repository(repo, OWNER_TOKEN)
    owner.gh("POST", "/labels", {"name": "openhands-review", "color": "#1d76db"})
    head = _commit(owner, "n.txt", "n\n", new_branch="openhands/issue-25")
    pull = _open_pull(owner, "openhands/issue-25", "N")["number"]
    owner.add_labels(pull, ["openhands-review"])
    reviewer = _repository(repo, cls=module.PullRequestReviewer)
    assert reviewer._remove_label_for_head(pull, "openhands-review", head) is True
    assert _label_names(owner, pull) == set()
    owner.add_labels(pull, ["openhands-review"])
    assert reviewer._remove_label_for_head(pull, "openhands-review", "0" * 40) is False
    assert _label_names(owner, pull) == {"openhands-review"}


def _tests_failure_station(repo, tmp_path, monkeypatch):
    """The developer station on a real repository, with a recording dispatcher.

    Only the dispatcher is replaced: it dedupes on the delivery key the way the
    real one does. The client, the pull requests, the commit statuses and the
    reviews are all real Forgejo.
    """
    module = worker("github-issue-to-pr", tmp_path, monkeypatch)
    developer = object.__new__(module.IssueToPR)
    developer.__dict__.update(_repository(repo).__dict__)
    developer.config = {**developer.config, "trigger_label": "status/ready"}
    developer.dependencies_complete = lambda issue: True
    seen, calls = set(), []

    def deliver(**kwargs):
        calls.append(kwargs)
        fresh = kwargs["delivery"] not in seen
        seen.add(kwargs["delivery"])
        return {
            "disposition": "created" if fresh else "deduplicated",
            "conversation_id": "recorded",
        }

    developer.dispatcher = SimpleNamespace(deliver=deliver)
    return module, developer, calls


def _status(developer, sha, context, state, description="", url=""):
    developer.gh("POST", f"/statuses/{sha}", {
        "context": context, "state": state, "description": description,
        "target_url": url,
    })


def _issue_with_pull(developer):
    """An issue the developer is working on (``status/in-progress``) with its PR open."""
    if "status/in-progress" not in {label["name"] for label in developer.gh("GET", "/labels")}:
        developer.gh("POST", "/labels", {"name": "status/in-progress", "color": "#1d76db"})
    issue = developer.gh("POST", "/issues", {"title": "Feature", "body": "b"})
    developer.add_labels(issue["number"], ["status/in-progress"])
    branch = f"openhands/issue-{issue['number']}"
    sha = _commit(developer, "feature.txt", "feature\n", new_branch=branch)
    pull = _open_pull(developer, branch, "Feature")
    return issue, branch, sha, pull


def test_developer_wakes_on_failed_tests_through_a_real_forgejo(
    repo, server, tmp_path, monkeypatch
):
    """Issue #26: real pull requests, statuses and reviews, no mocked GitHub."""
    module, developer, calls = _tests_failure_station(repo, tmp_path, monkeypatch)
    store = {}
    monkeypatch.setattr(
        module.agent_conversation, "_kv_request",
        lambda key, method, value=None: (
            store.get(key) if method == "GET"
            else store.pop(key, None) or {} if method == "DELETE"
            else store.__setitem__(key, value) or {"key": key}
        ),
    )
    issue, branch, sha, pull = _issue_with_pull(developer)
    number = issue["number"]
    _until(lambda: developer.gh("GET", f"/pulls/{pull['number']}")["mergeable"] is True)

    def scan():
        before = len(calls)
        developer.run()
        return calls[before:]

    # 1. Tests failed, no review: one delivery that names the status; a second
    # scan of the same head delivers again but the dispatcher dedupes it.
    _status(developer, sha, "software-factory/tests", "failure",
            "repo-tests=fail(rc=1)", "http://example.test/run/1")
    [first] = scan()
    assert first["delivery"] == f"{number}:{sha}:tests"
    assert "software-factory/tests" in first["prompt"]
    assert "repo-tests=fail(rc=1)" in first["prompt"]
    assert "http://example.test/run/1" in first["prompt"]
    [again] = scan()
    assert again["delivery"] == first["delivery"]
    assert len({c["delivery"] for c in calls}) == 1

    # 2. A new commit that fails again is a new delivery.
    new_sha = _commit(developer, "more.txt", "more\n", branch=branch)
    # Forgejo answers "not mergeable" while it rechecks a pushed head.
    _until(lambda: developer.gh("GET", f"/pulls/{pull['number']}")["mergeable"] is True
           and developer.gh("GET", f"/pulls/{pull['number']}")["head"]["sha"] == new_sha)
    _status(developer, new_sha, "software-factory/tests", "failure", "again")
    assert {c["delivery"] for c in scan()} == {f"{number}:{new_sha}:tests"}

    # 3. error and pending (and a later success) wake nothing.
    for state in ("error", "pending", "success"):
        _status(developer, new_sha, "software-factory/tests", state)
        assert scan() == []

    # 4. Tests and review both failed on one head: one key. A later
    # changes-requested review on that head changes it.
    _status(developer, new_sha, "software-factory/tests", "failure", "third")
    _status(developer, new_sha, "software-factory/review", "failure")
    assert {c["delivery"] for c in scan()} == {f"{number}:{new_sha}:tests"}
    _as(server, "owner", f"/repos/{repo.full}/pulls/{pull['number']}/reviews", "POST",
        {"event": "REQUEST_CHANGES", "body": "CHANGES REQUESTED", "commit_id": new_sha})
    [review_id] = [
        str(r["id"]) for r in developer.reviews(pull["number"])
        if r.get("commit_id") == new_sha and r.get("state") == "CHANGES_REQUESTED"
    ]
    assert {c["delivery"] for c in scan()} == {
        f"{number}:{new_sha}:cr:{review_id}:tests"
    }

    # 5. A review-only failure keeps its old key (no :tests); a conflict with
    # passing tests still delivers, keyed on the moved base.
    _status(developer, new_sha, "software-factory/tests", "success")
    assert {c["delivery"] for c in scan()} == {f"{number}:{new_sha}:cr:{review_id}"}
    # Until here the default confirmation window keeps a transient "not
    # mergeable" answer from counting as a conflict; now confirm at once.
    monkeypatch.setattr(module, "CONFLICT_CONFIRM_SECONDS", 0)
    _commit(developer, "feature.txt", "base moved\n")
    _until(lambda: developer.gh("GET", f"/pulls/{pull['number']}")["mergeable"] is False)
    scan()  # records the unmergeable answer
    [conflict] = scan()
    assert conflict["delivery"].startswith(f"{number}:{new_sha}:cr:{review_id}:conflict:")
    assert "conflicts with" in conflict["prompt"]


def test_developer_revision_path_follows_forgejo_draft_not_the_title(
    custom_drafts_repo, tmp_path, monkeypatch
):
    """Plan 276 step 6.2: Forgejo answers ``mergeable: false`` for a draft, so
    the developer's revision path wakes on no draft; what is a draft is Forgejo's
    ``draft`` field, never a title pattern. On a Forgejo whose draft prefixes
    are ``Draft:`` and ``[WIP]``, a "Draft:" title is a draft and a "WIP:" one
    is not: a real conflict on the "WIP:" one is handed to the developer."""
    repo = custom_drafts_repo
    module, developer, calls = _tests_failure_station(repo, tmp_path, monkeypatch)
    store = {}
    monkeypatch.setattr(
        module.agent_conversation, "_kv_request",
        lambda key, method, value=None: (
            store.get(key) if method == "GET"
            else store.pop(key, None) or {} if method == "DELETE"
            else store.__setitem__(key, value) or {"key": key}
        ),
    )
    monkeypatch.setattr(module, "CONFLICT_CONFIRM_SECONDS", 0)
    if "status/in-progress" not in {label["name"] for label in developer.gh("GET", "/labels")}:
        developer.gh("POST", "/labels", {"name": "status/in-progress", "color": "#1d76db"})

    def scan():
        before = len(calls)
        developer.run()
        return calls[before:]

    work = {}
    for title in ("Draft: Feature", "WIP: Feature"):
        issue = developer.gh("POST", "/issues", {"title": title[-7:], "body": "b"})
        developer.add_labels(issue["number"], ["status/in-progress"])
        branch = f"openhands/issue-{issue['number']}"
        head = _commit(developer, f"clash-{issue['number']}.txt", "mine\n", new_branch=branch)
        work[title] = (issue["number"], head, _open_pull(developer, branch, title)["number"])
    for number, _, _ in work.values():
        _commit(developer, f"clash-{number}.txt", "theirs\n")
    for _, _, pull in work.values():
        _until(lambda: developer.gh("GET", f"/pulls/{pull}")["mergeable"] is False)
    draft_issue, _, draft_pull = work["Draft: Feature"]
    plain_issue, plain_head, plain_pull = work["WIP: Feature"]
    assert developer.gh("GET", f"/pulls/{draft_pull}")["draft"] is True
    assert developer.gh("GET", f"/pulls/{plain_pull}")["draft"] is False

    assert scan() == []  # records the "WIP:" pull request's unmergeable answer
    [conflict] = scan()
    assert conflict["delivery"].startswith(f"{plain_issue}:{plain_head}:conflict:")
    assert "conflicts with" in conflict["prompt"]
    assert not [c for c in calls if c["delivery"].startswith(f"{draft_issue}:")]


REVIEW_STALL_HOURS = 0.0015  # 5.4 seconds
REVIEW_STALL_WAIT = 7


def _review_station(repo, tmp_path, monkeypatch):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    watchdog = _repository(repo, cls=module.DeliveryWatchdog)
    watchdog.config = {
        **watchdog.config, "review_stall_hours": REVIEW_STALL_HOURS,
        "summary_repository": repo.full,
    }
    return watchdog


def _factory_pull(run, number):
    branch = f"openhands/issue-{number}"
    sha = _commit(run, f"f{number}.txt", "x\n", new_branch=branch)
    return branch, sha, _open_pull(run, branch, f"PR {number}")["number"]


def _watchdog_comments(run, pull):
    return [
        c for c in run.gh_pages(f"/issues/{pull}/comments")
        if "delivery-watchdog-review:" in c["body"]
    ]


def _succeed(run, sha, *contexts):
    for context in contexts:
        _status(run, sha, context, "success")


def test_watchdog_reports_each_stale_wip_episode_once(repo, tmp_path, monkeypatch):
    watchdog = _review_station(repo, tmp_path, monkeypatch)
    owner = _repository(repo, token=OWNER_TOKEN)
    watchdog.gh("POST", "/labels", {"name": "needs-operator", "color": "#a50000"})

    def open_pr(branch, title):
        filename = branch.split("/")[-1] + ".txt"
        _commit(watchdog, filename, "first\n", new_branch=branch)
        return _open_pull(watchdog, branch, title)["number"]

    stale = open_pr("openhands/issue-1", "WIP: revision")
    renamed = open_pr("openhands/issue-2", "Renamed later")
    active = open_pr("openhands/issue-3", "WIP: active")
    ordinary = open_pr("openhands/issue-4", "Ordinary factory PR")
    unrelated = open_pr("manual/issue-5", "WIP: unrelated")
    closed = open_pr("openhands/issue-6", "WIP: closed")
    pushed = open_pr("openhands/issue-7", "WIP: fresh commit")
    watchdog.gh("PATCH", f"/pulls/{closed}", {"state": "closed"})
    # Forgejo records timeline and comment timestamps to the second.
    initial = datetime.now(timezone.utc).replace(microsecond=0)
    _until(lambda: datetime.now(timezone.utc).replace(microsecond=0) > initial)
    watchdog.gh("PATCH", f"/pulls/{renamed}", {"title": "WIP: renamed"})
    watchdog.comment(active, "Working on the revision.")
    _commit(watchdog, "revision.txt", "new work\n", branch="openhands/issue-7")
    owner.comment(stale, "Checking in.")

    class WatchdogClock(datetime):
        current = initial + timedelta(hours=6)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    monkeypatch.setitem(watchdog.check_wip_stalls.__globals__, "datetime", WatchdogClock)

    def reports(number):
        return [c for c in watchdog.issue_comments(number) if watchdog.wip_marker in c["body"]]

    watchdog.check_wip_stalls()
    first_timeline = watchdog.gh_pages(f"/issues/{stale}/timeline")
    watchdog.check_wip_stalls()
    assert watchdog.gh_pages(f"/issues/{stale}/timeline") == first_timeline
    assert len(reports(stale)) == 1
    assert "6.0 hours" in reports(stale)[0]["body"]
    assert not any(reports(pr) for pr in (renamed, active, ordinary, unrelated, closed, pushed))
    current = watchdog.gh("GET", f"/pulls/{stale}")
    assert current["title"] == "WIP: revision"
    assert "needs-operator" in {label["name"] for label in current["labels"]}

    reply = watchdog.comment(stale, "Revision work resumed.")
    watchdog.check_wip_stalls()
    assert len(reports(stale)) == 1
    WatchdogClock.current = watchdog.timestamp(reply["created_at"]) + timedelta(hours=6)
    watchdog.check_wip_stalls()
    watchdog.check_wip_stalls()
    assert len(reports(stale)) == 2


def test_watchdog_reports_a_stalled_review_on_a_new_head_once(
    repo, server, tmp_path, monkeypatch
):
    """Extensions issue 16: reviewer missing on a new head, then it arrives."""
    watchdog = _review_station(repo, tmp_path, monkeypatch)
    watchdog.gh("POST", "/labels", {"name": "openhands-review", "color": "#1d76db"})
    branch, head_a, pull = _factory_pull(watchdog, 1)
    reviewer = "software-factory/review/codex"
    _succeed(watchdog, head_a, "software-factory/tests", reviewer, "software-factory/review")
    head_b = _commit(watchdog, "b.txt", "b\n", branch=branch)
    _succeed(watchdog, head_b, "software-factory/tests")
    _until(lambda: watchdog.gh("GET", f"/pulls/{pull}")["head"]["sha"] == head_b)

    watchdog.check_review_stalls()
    assert _watchdog_comments(watchdog, pull) == []

    time.sleep(REVIEW_STALL_WAIT)
    watchdog.check_review_stalls()
    (comment,) = _watchdog_comments(watchdog, pull)
    assert head_b in comment["body"]
    assert f"`{reviewer}`: missing; can be acted on by reviewer codex" in comment["body"]
    assert "`software-factory/review`: missing; can be acted on by the reviewer stations" in comment["body"]
    assert "software-factory/tests`" not in comment["body"]

    watchdog.check_review_stalls()
    (again,) = _watchdog_comments(watchdog, pull)
    assert again["body"] == comment["body"] and again["updated_at"] == comment["updated_at"]

    # The result arrives: the same comment says so and the merge pass merges.
    _succeed(watchdog, head_b, reviewer, "software-factory/review")
    watchdog.check_review_stalls()
    (cleared,) = _watchdog_comments(watchdog, pull)
    assert cleared["id"] == comment["id"] and "has cleared" in cleared["body"]
    assert len(watchdog.gh_pages(f"/issues/{pull}/comments")) == 1
    _until(lambda: watchdog.gh("GET", f"/pulls/{pull}")["mergeable"] is True)
    assert watchdog.merge(pull, head_b)["merged"] is True


def test_watchdog_reports_missing_acceptance_and_errored_tests(
    repo, server, tmp_path, monkeypatch
):
    watchdog = _review_station(repo, tmp_path, monkeypatch)
    _, review_only, first = _factory_pull(watchdog, 1)
    _succeed(watchdog, review_only, "software-factory/review/codex", "software-factory/review")
    _, no_aggregate, second = _factory_pull(watchdog, 2)
    _succeed(watchdog, no_aggregate, "software-factory/tests", "software-factory/review/codex")
    _, errored, third = _factory_pull(watchdog, 3)
    _status(watchdog, errored, "software-factory/tests", "error", "delivery deduplicated")
    time.sleep(REVIEW_STALL_WAIT)
    watchdog.check_review_stalls()
    (one,) = _watchdog_comments(watchdog, first)
    assert "`software-factory/tests`: missing; can be acted on by the acceptance station" in one["body"]
    (two,) = _watchdog_comments(watchdog, second)
    assert "`software-factory/review`: missing; can be acted on by the acceptance station" in two["body"]
    (three,) = _watchdog_comments(watchdog, third)
    assert "`software-factory/tests`: error (delivery deduplicated)" in three["body"]
    assert "`software-factory/review`: missing" in three["body"]


def test_watchdog_reassesses_a_new_head_and_skips_work_it_should_not_report(
    repo, server, tmp_path, monkeypatch
):
    watchdog = _review_station(repo, tmp_path, monkeypatch)
    branch, head_b, pull = _factory_pull(watchdog, 1)
    # Never reported: a draft, a non-factory branch, a failed verdict.
    _commit(watchdog, "d.txt", "d\n", new_branch="openhands/issue-2")
    draft = watchdog.gh("POST", "/pulls", {
        "head": "openhands/issue-2", "base": "main", "title": "WIP: draft", "body": "",
    })["number"]
    _commit(watchdog, "o.txt", "o\n", new_branch="feature/other")
    other = _open_pull(watchdog, "feature/other", "Other")["number"]
    _, failed_sha, failed = _factory_pull(watchdog, 4)
    _status(watchdog, failed_sha, "software-factory/review", "failure", "Changes requested")
    _succeed(watchdog, failed_sha, "software-factory/tests")
    time.sleep(REVIEW_STALL_WAIT)
    # A fresh PR within the threshold.
    _, _, fresh = _factory_pull(watchdog, 5)
    watchdog.check_review_stalls()
    (report,) = _watchdog_comments(watchdog, pull)
    assert head_b in report["body"]
    for quiet in (draft, other, failed, fresh):
        assert _watchdog_comments(watchdog, quiet) == []

    head_c = _commit(watchdog, "c.txt", "c\n", branch=branch)
    _until(lambda: watchdog.gh("GET", f"/pulls/{pull}")["head"]["sha"] == head_c)
    watchdog.check_review_stalls()
    (stale,) = _watchdog_comments(watchdog, pull)
    assert stale["id"] == report["id"]
    assert f"`{head_b}` reported here is no longer current" in stale["body"]
    assert head_c not in stale["body"]
    time.sleep(REVIEW_STALL_WAIT)
    watchdog.check_review_stalls()
    (current,) = _watchdog_comments(watchdog, pull)
    assert current["id"] == report["id"] and head_c in current["body"]
    assert len(watchdog.gh_pages(f"/issues/{pull}/comments")) == 1
    for number in (pull, draft, other, failed, fresh):
        assert watchdog.gh("GET", f"/issues/{number}")["labels"] == []


def test_watchdog_run_survives_a_failed_pull_request_read(
    repo, server, tmp_path, monkeypatch
):
    watchdog = _review_station(repo, tmp_path, monkeypatch)
    _, _, pull = _factory_pull(watchdog, 1)
    time.sleep(REVIEW_STALL_WAIT)
    real = watchdog.issue_events

    def failing(number):
        raise HTTPError("timeline", 500, "boom", {}, None)

    monkeypatch.setattr(watchdog, "issue_events", failing)
    merged = []
    monkeypatch.setattr(watchdog, "merge", lambda n, s: merged.append(n))
    with pytest.raises(RuntimeError):
        watchdog.run()
    assert merged == [pull]
    monkeypatch.setattr(watchdog, "issue_events", real)
    assert _watchdog_comments(watchdog, pull) == []


# ── Developer station against a real Agent Server (issue #68) ────────────────
#
# A throwaway Agent Server container runs an ACP agent whose model "answers"
# with a usage-limit error (or another error), and the shipped developer
# station scans a throwaway Forgejo against it, with the dispatcher as shipped.
# Only the automation service's key-value store is a stand-in: a small HTTP
# server with the same three verbs. The containers are labelled with the
# repository, commit and run id, start through Testcontainers (with --init, the
# agent as the user running the tests) and are removed on success, on failure,
# and by Ryuk when the run is killed.

AGENT_IMAGE = "ghcr.io/openhands/agent-server:1.66.0-python"
AGENT_KEY = "e2e-session-key"
ACP_STUB = Path(__file__).parent / "fixtures" / "acp_stub"


# Issue #76: a developer that opened no pull request ended by waiting or asking.


def _blocked_issue(repo, server, tmp_path, monkeypatch):
    """A ``status/ready`` issue on a real repository, delivered once (so now
    ``status/in-progress``), with the developer's branch pushed and no pull request."""
    module, developer, calls = _tests_failure_station(repo, tmp_path, monkeypatch)
    existing = {label["name"] for label in developer.gh("GET", "/labels")}
    for name in ("status/ready", "status/in-progress", "status/needs-decision"):
        if name not in existing:
            developer.gh("POST", "/labels", {"name": name, "color": "#0e8a16", "exclusive": True})
    if "needs-operator" not in existing:
        developer.gh("POST", "/labels", {"name": "needs-operator", "color": "#d93f0b"})
    issue = developer.gh("POST", "/issues", {"title": "Needs a key", "body": "b"})
    number = issue["number"]
    developer.add_labels(number, ["status/ready"])
    clock = [time.time()]
    developer._now = lambda: clock[0]

    def scan():
        before = len(calls)
        developer.run()
        return calls[before:]

    [first] = scan()
    assert first["delivery"].startswith(f"{number}:label:")
    assert "check out the existing remote branch" not in first["prompt"]
    branch = f"openhands/issue-{number}"
    _commit(developer, "partial.txt", "partial\n", new_branch=branch)
    state = SimpleNamespace(
        module=module, developer=developer, calls=calls, number=number,
        branch=branch, clock=clock, scan=scan, first=first,
    )

    def comments():
        return developer.gh("GET", f"/issues/{number}/comments")

    def labels():
        return {i["name"] for i in developer.gh("GET", f"/issues/{number}")["labels"]}

    def branch_pulls():
        return [
            p for p in developer.gh("GET", "/pulls?state=all")
            if p["head"]["ref"] == branch
        ]

    state.comments, state.labels, state.branch_pulls = comments, labels, branch_pulls
    return state


def test_developer_that_asked_is_left_alone_until_a_person_answers(
    repo, server, tmp_path, monkeypatch
):
    run = _blocked_issue(repo, server, tmp_path, monkeypatch)
    developer = run.developer
    # The developer asks: label on the issue, one comment, no pull request.
    developer.add_labels(run.number, ["needs-operator"])
    developer.gh("POST", f"/issues/{run.number}/comments", {"body": "I need an API key."})
    comments = len(run.comments())

    for _ in range(2):
        assert run.scan() == []
    assert len(run.comments()) == comments
    assert run.labels() == {"status/in-progress", "needs-operator"}
    assert run.branch_pulls() == []

    # A comment from a factory account is not an answer; the owner's is.
    developer.gh("POST", f"/issues/{run.number}/comments", {"body": "Still waiting."})
    assert run.scan() == []
    _as(server, "owner", f"/repos/{repo.full}/issues/{run.number}/comments", "POST",
        {"body": "Here is the key, in the vault."})
    [resumed] = run.scan()
    assert ":answer:" in resumed["delivery"]
    assert "check out the existing remote branch" in resumed["prompt"]
    assert "a person answered" in resumed["prompt"]
    [again] = run.scan()
    assert again["delivery"] == resumed["delivery"]
    assert run.labels() == {"status/in-progress", "needs-operator"}
    assert run.branch_pulls() == []


def test_developer_that_asked_is_resumed_once_when_needs_operator_is_removed(
    repo, server, tmp_path, monkeypatch
):
    run = _blocked_issue(repo, server, tmp_path, monkeypatch)
    developer = run.developer
    developer.add_labels(run.number, ["needs-operator"])
    developer.gh("POST", f"/issues/{run.number}/comments", {"body": "I need access."})
    assert run.scan() == []

    developer.remove_label(run.number, "needs-operator")
    [resumed] = run.scan()
    assert ":cleared:" in resumed["delivery"]
    assert "check out the existing remote branch" in resumed["prompt"]
    assert run.scan()[0]["delivery"] == resumed["delivery"]
    assert run.labels() == {"status/in-progress"}
    assert run.branch_pulls() == []


def test_developer_that_waited_is_delivered_again_after_thirty_minutes(
    repo, server, tmp_path, monkeypatch
):
    run = _blocked_issue(repo, server, tmp_path, monkeypatch)
    developer = run.developer
    developer.gh("POST", f"/issues/{run.number}/comments",
                 {"body": "Developer wait: no free model slot"})
    comments, start = len(run.comments()), run.clock[0]

    for minutes in (0, 29):
        run.clock[0] = start + minutes * 60
        assert run.scan() == []
    assert len(run.comments()) == comments and run.branch_pulls() == []

    run.clock[0] = start + 31 * 60
    [resumed] = run.scan()
    assert ":wait:" in resumed["delivery"]
    assert "check out the existing remote branch" in resumed["prompt"]
    assert "ready-to-merge conditions" in resumed["prompt"]
    assert run.scan()[0]["delivery"] == resumed["delivery"]
    assert len(run.comments()) == comments
    assert run.labels() == {"status/in-progress"}

    # The resource is back and the developer opens the pull request: no more
    # fresh-issue deliveries.
    _open_pull(developer, run.branch, "Needs a key")
    assert run.scan() == []


def test_the_wait_period_is_the_station_setting_wait_resume_minutes(
    repo, server, tmp_path, monkeypatch
):
    """Plan 276 step 7.7(b): production keeps 30 minutes (the default above); a
    station set to 2 minutes delivers the issue again 2 minutes after its wait."""
    run = _blocked_issue(repo, server, tmp_path, monkeypatch)
    developer = run.developer
    developer.config = {**developer.config, "wait_resume_minutes": 2}
    comment = developer.gh("POST", f"/issues/{run.number}/comments",
                           {"body": "Developer wait: no free model slot"})
    start = run.module._timestamp(comment["created_at"])
    for seconds in (0, 110):
        run.clock[0] = start + seconds
        assert run.scan() == []
    run.clock[0] = start + 130
    [resumed] = run.scan()
    assert ":wait:" in resumed["delivery"]
    assert run.labels() == {"status/in-progress"}

    # A setting that is not a finite positive number of minutes resumes nothing.
    for bad in (0, -1, "2", True, float("nan"), float("inf")):
        developer.config = {**developer.config, "wait_resume_minutes": bad}
        with pytest.raises(ValueError, match="wait_resume_minutes"):
            developer._wait_resume_seconds()


def test_waiting_for_a_day_turns_into_one_ask_naming_the_reason(
    repo, server, tmp_path, monkeypatch
):
    run = _blocked_issue(repo, server, tmp_path, monkeypatch)
    developer = run.developer
    start = run.clock[0]
    developer.gh("POST", f"/issues/{run.number}/comments", {"body": "Developer wait: Docker is down"})
    run.clock[0] = start + 31 * 60
    assert len(run.scan()) == 1
    developer.gh("POST", f"/issues/{run.number}/comments",
                 {"body": "Developer wait: no free model slot"})
    comments = len(run.comments())

    run.clock[0] = start + 24 * 3600 + 60
    assert run.scan() == []
    assert "needs-operator" in run.labels() and "status/in-progress" in run.labels()
    posted = run.comments()
    assert len(posted) == comments + 1
    assert "no free model slot" in posted[-1]["body"]
    assert run.scan() == []
    assert len(run.comments()) == comments + 1
    assert run.branch_pulls() == []


def test_removing_needs_operator_after_the_day_bound_resumes_once(
    repo, server, tmp_path, monkeypatch
):
    """Review of PR #80: after the 24h ask, removing the label resumes the work
    instead of asking again."""
    run = _blocked_issue(repo, server, tmp_path, monkeypatch)
    developer = run.developer
    start = run.clock[0]
    developer.gh("POST", f"/issues/{run.number}/comments", {"body": "Developer wait: Docker is down"})
    run.clock[0] = start + 24 * 3600 + 60
    assert run.scan() == []
    assert "needs-operator" in run.labels()
    comments = len(run.comments())

    time.sleep(1.1)  # timeline times are whole seconds
    developer.remove_label(run.number, "needs-operator")
    [resumed] = run.scan()
    assert ":cleared:" in resumed["delivery"]
    assert "check out the existing remote branch" in resumed["prompt"]
    assert run.scan()[0]["delivery"] == resumed["delivery"]
    assert len(run.comments()) == comments
    assert run.labels() == {"status/in-progress"}
    assert run.branch_pulls() == []


def _given_up_and_retriggered(run):
    """An earlier ask left `needs-operator` on the issue; the station then gave up
    (notice, `status/needs-decision`), and the operator set `status/ready` again."""
    developer = run.developer
    developer._ensure_operator_label({"number": run.number, "labels": []})
    developer._post_give_up_notice({"number": run.number}, "an unrecoverable error")
    developer.add_labels(run.number, ["status/needs-decision"])
    developer.add_labels(run.number, ["status/ready"])
    [again] = run.scan()
    assert again["delivery"] != run.first["delivery"]
    assert run.labels() == {"needs-operator", "status/in-progress"}
    return again


def test_a_left_over_needs_operator_does_not_loop_the_day_bound(
    repo, server, tmp_path, monkeypatch
):
    """Review of PR #80: re-adding a present label writes no timeline event."""
    run = _blocked_issue(repo, server, tmp_path, monkeypatch)
    _given_up_and_retriggered(run)
    start = run.clock[0]
    run.developer.gh("POST", f"/issues/{run.number}/comments",
                     {"body": "Developer wait: Docker is down"})
    run.clock[0] = start + 31 * 60
    assert len(run.scan()) == 1  # a wait is still redelivered, not held
    run.clock[0] = start + 24 * 3600 + 60
    comments = len(run.comments())
    for _ in range(3):
        assert run.scan() == []
    assert len(run.comments()) == comments + 1
    assert run.branch_pulls() == []


def test_an_ask_after_a_left_over_needs_operator_is_answered_once(
    repo, server, tmp_path, monkeypatch
):
    run = _blocked_issue(repo, server, tmp_path, monkeypatch)
    _given_up_and_retriggered(run)
    developer = run.developer
    developer.gh("POST", f"/issues/{run.number}/comments", {"body": "I need an API key."})
    developer.add_labels(run.number, ["needs-operator"])  # already there: no event
    for _ in range(2):
        assert run.scan() == []
    _as(server, "owner", f"/repos/{repo.full}/issues/{run.number}/comments", "POST",
        {"body": "Here is the key."})
    [resumed] = run.scan()
    assert ":answer:" in resumed["delivery"]
    assert run.scan()[0]["delivery"] == resumed["delivery"]
    assert run.branch_pulls() == []


def _agent_image_present():
    return _docker("image", "inspect", AGENT_IMAGE, check=False).returncode == 0


class _KeyValueStore:
    """The automation service's `/v1/kv/<key>` verbs, over HTTP, in memory."""

    def __init__(self):
        import http.server
        import threading

        self.data = {}
        data = self.data

        class Handler(http.server.BaseHTTPRequestHandler):
            def _send(self, code, body=None):
                payload = json.dumps(body if body is not None else {}).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def _key(self):
                return self.path.split("/v1/kv/", 1)[1].split("?", 1)[0]

            def do_GET(self):
                key = self._key()
                if key in data:
                    self._send(200, {"value": data[key]})
                else:
                    self._send(404, {"detail": "not found"})

            def do_PUT(self):
                length = int(self.headers.get("Content-Length") or 0)
                data[self._key()] = json.loads(self.rfile.read(length) or b"null")
                self._send(200, {"ok": True})

            def do_DELETE(self):
                data.pop(self._key(), None)
                self._send(200, {"ok": True})

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _commit_id():
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"], text=True, capture_output=True,
        cwd=Path(__file__).parent,
    )
    return result.stdout.strip() or "unknown"


@pytest.fixture
def agent(tmp_path, repo):
    """A throwaway Agent Server whose only profile runs the ACP stub."""
    if not _agent_image_present():
        pytest.skip(f"needs the Agent Server image {AGENT_IMAGE}")
    run_id = uuid.uuid4().hex[:10]
    name = f"agent-e2e-{run_id}"
    stub = tmp_path / "stub"
    stub.mkdir()
    for source in ACP_STUB.iterdir():
        (stub / source.name).write_text(source.read_text())
    (stub / "mode").write_text("ok")
    # The server runs as the user running the tests, not the image's user 10001,
    # so everything it writes into these folders is ours and pytest removes it
    # (plan 276 F2). Its home and working directory are a folder of the test's
    # own: the image's /home/openhands and / are not writable by that user.
    data = tmp_path / "agent-data"
    (data / "home").mkdir(parents=True)
    # Conversations' working directories live under the station's WORKSPACE_BASE,
    # so the container sees that same path.
    workspace = repo.config.parent / "workspace"
    port = _free_port()
    kv = _KeyValueStore()
    container = (
        InitContainer(AGENT_IMAGE)
        .with_name(name)
        .with_volume_mapping(str(workspace), str(workspace), "rw")
        .with_exposed_ports(8000)
        .with_volume_mapping(str(stub), "/stub", "rw")
        .with_volume_mapping(str(data), "/data", "rw")
        .with_env("OH_SESSION_API_KEYS_0", AGENT_KEY)
        .with_env("HOME", "/data/home")
        .with_kwargs(
            user=host_user(),
            working_dir="/data",
            labels={
                "factory.repository": "krn01/extensions",
                "factory.commit": _commit_id(),
                "factory.run": run_id,
            },
        )
    )
    container.ports[8000] = ("127.0.0.1", port)  # loopback only
    try:
        container.start()
        url = f"http://127.0.0.1:{port}"
        headers = {"X-Session-API-Key": AGENT_KEY, "Content-Type": "application/json"}
        _until(lambda: _agent_get(url, "/api/agent-profiles"), deadline=90)
        client = _client()
        saved = _agent_request(url, "POST", "/api/agent-profiles/stub", {
            "name": "stub", "agent_kind": "acp", "acp_server": "custom",
            "acp_command": "python3 /stub/acp_stub.py", "secret_refs": [],
        })
        assert "saved" in saved["message"]
        profiles = _agent_get(url, "/api/agent-profiles")["profiles"]
        profile = next(p["id"] for p in profiles if p["name"] == "stub")
        yield SimpleNamespace(
            url=url, name=name, stub=stub, kv=kv, profile=profile, client=client
        )
    finally:
        container.stop()
        kv.close()


def _agent_request(url, method, path, body=None):
    from urllib.request import Request

    request = Request(
        url + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"X-Session-API-Key": AGENT_KEY, "Content-Type": "application/json"},
        method=method,
    )
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def _agent_get(url, path):
    try:
        return _agent_request(url, "GET", path)
    except (URLError, ConnectionError, OSError, HTTPError):
        return None


def _prompts(agent):
    log = agent.stub / "prompts.log"
    return len(log.read_text().split()) if log.exists() else 0


def _conversation_count(agent):
    result = _agent_get(agent.url, "/api/conversations/search?limit=100")
    return len(result["items"])


@pytest.fixture
def developer_station(agent, repo, server, tmp_path, monkeypatch):
    """A scan of the shipped developer station: `scan()` runs its entrypoint once.

    The issue-to-PR bundle is loaded as the factory ships it. The automation
    service's environment points at the throwaway Agent Server and key-value
    store; `_register_tools` is the one thing not run, because it only teaches
    the client the Agent Server's tool models and the test environment does not
    install openhands-tools (the ACP stub uses none)."""
    module = worker("github-issue-to-pr", tmp_path, monkeypatch)
    module.agent_conversation._register_tools = lambda: None
    station_dir = tmp_path / "station"
    station_dir.mkdir()
    (station_dir / "config.json").write_text(json.dumps({
        "repos": [repo.full],
        "forgejo_url": server.url,
        "base_branch": "main",
        "branch_prefix": "openhands/issue",
        "github_token_secret": DEV_TOKEN,
    }))
    monkeypatch.chdir(station_dir)
    monkeypatch.setattr(sys, "argv", ["worker.py"])
    monkeypatch.setenv("AGENT_SERVER_URL", agent.url)
    monkeypatch.setenv("SESSION_API_KEY", AGENT_KEY)
    monkeypatch.setenv("AUTOMATION_AGENT_PROFILE_ID", agent.profile)
    monkeypatch.setenv("AUTOMATION_API_URL", agent.kv.url)
    monkeypatch.setenv("AUTOMATION_KV_TOKEN", "e2e")
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD", json.dumps({"automation_id": "e2e-developer"})
    )
    developer = _repository(repo, cls=module.IssueToPR)
    for name in ("status/ready", "status/in-progress", "status/needs-decision"):
        developer.gh("POST", "/labels", {"name": name, "color": "#0e8a16", "exclusive": True})
    developer.gh("POST", "/labels", {"name": "needs-operator", "color": "#d93f0b"})
    issue = developer.gh("POST", "/issues", {"title": "Do the thing", "body": "b"})
    developer.add_labels(issue["number"], ["status/ready"])

    def labels():
        return {
            item["name"]
            for item in developer.gh("GET", f"/issues/{issue['number']}")["labels"]
        }

    def comments():
        return [c["body"] for c in developer.gh("GET", f"/issues/{issue['number']}/comments")]

    return SimpleNamespace(
        scan=module.main, labels=labels, comments=comments, kv=agent.kv.data,
        developer=developer, issue=issue, repo=repo,
    )


def _limit_message(minutes_ahead=(1, 2)):
    """The provider's usage-limit error, with a reset one to two minutes ahead."""
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    reset = (now + timedelta(seconds=75)).replace(second=0, microsecond=0) + timedelta(minutes=1)
    clock = reset.strftime("%-I:%M%p").lower()
    return (
        "[-32603] Internal error: You've hit your 5-hour limit · resets "
        f'{clock} (UTC): {{"errorKind": "rate_limit"}}', reset.timestamp(),
    )


def test_usage_limit_holds_the_profile_then_resumes_after_the_reset(
    agent, developer_station
):
    station = developer_station
    message, reset = _limit_message()
    (agent.stub / "mode").write_text(message)

    # Scan until the first conversation has failed and the station has seen it.
    station.scan()
    limit_key = f"agent-usage-limit-{agent.profile}"
    end = time.monotonic() + 240
    while limit_key not in station.kv and time.monotonic() < end:
        time.sleep(10)
        station.scan()
    assert limit_key in station.kv, "the station never saw the usage limit"
    assert abs(station.kv[limit_key]["until"] - reset) < 1

    # One more scan, and one more: the hold keeps everything as it was.
    prompts, conversations = _prompts(agent), _conversation_count(agent)
    assert conversations == 1
    station.scan()
    station.scan()
    assert station.labels() == {"status/in-progress"}
    assert not any("given up" in text for text in station.comments())
    assert _conversation_count(agent) == conversations
    assert _prompts(agent) == prompts

    # The endpoint recovers; the first scan after the reset resumes the issue.
    (agent.stub / "mode").write_text("ok")
    time.sleep(max(0, reset - time.time()) + 2)
    station.scan()
    _until(lambda: _prompts(agent) > prompts, deadline=60)
    assert _conversation_count(agent) == 1
    assert station.labels() == {"status/in-progress"}
    assert not any("given up" in text for text in station.comments())


def test_other_error_gives_up_to_needs_decision_once(agent, developer_station):
    station = developer_station
    (agent.stub / "mode").write_text("[-32603] Internal error: model not found")

    # The conversation fails, is recreated once, fails again, and is given up on:
    # the issue goes back to the operator as status/needs-decision, no flag added.
    end = time.monotonic() + 420
    while "status/needs-decision" not in station.labels() and time.monotonic() < end:
        station.scan()
        time.sleep(10)
    assert station.labels() == {"status/needs-decision"}
    gave_up = [text for text in station.comments() if "given up" in text]
    assert len(gave_up) == 1 and "model not found" in gave_up[0]
    assert "Set `status/ready` to try again" in gave_up[0]
    # Another scan stays silent.
    station.scan()
    assert len([t for t in station.comments() if "given up" in t]) == 1
    assert station.labels() == {"status/needs-decision"}


def test_status_ready_again_restarts_a_given_up_issue_with_an_open_pull_request(
    agent, developer_station, repo
):
    """Issue #82: the operator setting ``status/ready`` again is a retrigger on
    an open pull request too; without it, a given-up revision stays silent, and
    a new head still starts a delivery."""
    station = developer_station
    developer, number = station.developer, station.issue["number"]
    branch = f"openhands/issue-{number}"
    sha = _commit(developer, "feature.txt", "feature\n", new_branch=branch)
    pull = _open_pull(developer, branch, "Feature")
    _until(lambda: developer.gh("GET", f"/pulls/{pull['number']}")["mergeable"] is True)
    # A revision is delivered while the head's tests fail.
    _status(developer, sha, "software-factory/tests", "failure", "repo-tests=fail(rc=1)")

    # The delivery on the open pull request fails, is recreated once, and is
    # given up: the issue goes back to the operator as status/needs-decision.
    (agent.stub / "mode").write_text("[-32603] Internal error: model not found")
    end = time.monotonic() + 420
    while "status/needs-decision" not in station.labels() and time.monotonic() < end:
        station.scan()
        time.sleep(10)
    assert station.labels() == {"status/needs-decision"}
    assert len([t for t in station.comments() if "given up" in t]) == 1

    # Without a new status/ready the failing pull request is scanned again and
    # stays given up: no new delivery, no second notice, the status stays.
    prompts, conversations = _prompts(agent), _conversation_count(agent)
    station.scan()
    station.scan()
    assert _prompts(agent) == prompts
    assert _conversation_count(agent) == conversations
    assert len([t for t in station.comments() if "given up" in t]) == 1
    assert station.labels() == {"status/needs-decision"}

    # The retry: the operator sets status/ready, a new ready event. The next
    # scan starts a new delivery on the pull request and moves it in progress.
    (agent.stub / "mode").write_text("ok")
    _repository(repo, OWNER_TOKEN).add_labels(number, ["status/ready"])
    station.scan()
    _until(lambda: _prompts(agent) > prompts, deadline=90)
    assert station.labels() == {"status/in-progress"}
    assert len([t for t in station.comments() if "given up" in t]) == 1

    # The same ready event again is the same delivery: nothing new.
    prompts = _prompts(agent)
    station.scan()
    time.sleep(5)
    assert _prompts(agent) == prompts
    assert station.labels() == {"status/in-progress"}

    # A new head is still a new delivery.
    new_sha = _commit(developer, "more.txt", "more\n", branch=branch)
    assert new_sha != sha
    _until(lambda: developer.gh("GET", f"/pulls/{pull['number']}")["head"]["sha"] == new_sha)
    _status(developer, new_sha, "software-factory/tests", "failure", "again")
    station.scan()
    _until(lambda: _prompts(agent) > prompts, deadline=90)

# --- Extensions issue 73: a developer reply on an unchanged head -------------


def _tick():
    # Forgejo timestamps are whole seconds; the scan compares them strictly.
    time.sleep(1.1)


def _loop_station(repo, server, tmp_path, monkeypatch, structured=False):
    """Reviewer station on a real PR: ``owner`` is the author, ``dev`` the reviewer,
    ``lead`` a third account. Only the conversation dispatcher is a recorder."""
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    owner = _repository(repo, OWNER_TOKEN)
    _as(server, "owner", f"/repos/{repo.full}/collaborators/lead", "PUT",
        {"permission": "write"})
    owner.gh("POST", "/labels", {"name": "openhands-review", "color": "#1d76db"})
    head = _commit(owner, "loop.txt", "loop\n", new_branch="openhands/issue-73")
    pull = _open_pull(owner, "openhands/issue-73", "Loop")["number"]
    reviewer = _repository(repo, cls=module.PullRequestReviewer)
    started = []
    if structured:
        def advance(pr, generation="initial", start=False, **kwargs):
            if start:
                started.append(generation)
            return {"disposition": "created", "conversation_id": "recorded"}

        reviewer.__dict__["structured_reviews"] = SimpleNamespace(advance=advance)
    else:
        def deliver(**kwargs):
            started.append(kwargs["delivery"])
            return {"disposition": "created", "conversation_id": "recorded"}

        reviewer.dispatcher = SimpleNamespace(deliver=deliver)
    monkeypatch.chdir(repo.config.parent)
    monkeypatch.setattr(sys, "argv", ["worker.py"])
    return module, owner, reviewer, pull, head, started


def _review(reviewer, pull, head, body):
    reviewer.gh("POST", f"/pulls/{pull}/reviews", {
        "event": "COMMENT", "commit_id": head, "body": body,
    })
    _tick()


def _relabel(who, repo, server, pull):
    path = f"/repos/{repo.full}/issues/{pull}/labels"
    labels = _as(server, who, path)
    for item in labels:
        _as(server, who, f"{path}/{item['id']}", "DELETE")
    _tick()
    _as(server, who, path, "POST", {"labels": ["openhands-review"]})


def _comment(who, repo, server, pull, body):
    _as(server, who, f"/repos/{repo.full}/issues/{pull}/comments", "POST", {"body": body})


@pytest.mark.parametrize("structured", [False, True])
def test_developer_reply_on_an_unchanged_head_does_not_start_another_review(
    repo, server, tmp_path, monkeypatch, capsys, structured
):
    module, owner, reviewer, pull, head, started = _loop_station(
        repo, server, tmp_path, monkeypatch, structured
    )
    marker = module.REVIEW_QUESTION_MARKER
    _relabel("owner", repo, server, pull)
    _tick()
    # A no-defect review that asks nothing.
    _review(reviewer, pull, head, "No defect found.\n\n✅ APPROVED")
    capsys.readouterr()
    seen = set()

    def scan():
        # The recorded dispatcher and the structured store both dedupe on
        # what a scan starts; a repeat of one already seen is "deduplicated".
        before = len(started)
        reviewer.__dict__.pop("_intake", None)  # a scan's own start budget
        reviewer.run()
        fresh = [item for item in started[before:] if item not in seen]
        seen.update(started[before:])
        return fresh

    if structured:
        assert len(scan()) == 1

    # 1. The author replies and re-applies the label: nothing new to review.
    _comment("owner", repo, server, pull, "Replying to review 1. The head is unchanged.")
    _relabel("owner", repo, server, pull)
    capsys.readouterr()
    assert scan() == []
    if not structured:
        assert "review-already-published" in capsys.readouterr().out

    # 2. A person who is neither the author nor the reviewer starts a review.
    _tick()
    _comment("lead", repo, server, pull, "Please look again.")
    _relabel("owner", repo, server, pull)
    assert len(scan()) == 1

    # 3. The trigger label added by that third account starts a review too,
    #    where the author adding it after a quiet review does not.
    _tick()
    _review(reviewer, pull, head, "Still no defect.\n\n✅ APPROVED")
    _relabel("owner", repo, server, pull)
    assert scan() == []
    _tick()
    _relabel("lead", repo, server, pull)
    assert len(scan()) == 1

    # 4. A review that asks a question: the author's answer starts a review.
    _tick()
    _review(reviewer, pull, head, f"Which environment?\n{marker}\n\n⏸ INCONCLUSIVE")
    _comment("owner", repo, server, pull, "The staging one.")
    _relabel("owner", repo, server, pull)
    capsys.readouterr()
    assert len(scan()) == 1

    # 5. The shape of backend PR 18: a COMMENT review ending in CHANGES
    #    REQUESTED that found no code defect and waits on an operator. The
    #    author's reply is not new input; an operator's comment is.
    blocked = (
        "I found no code defects. Blocked on a missing OPENAI_API_KEY "
        f"(needs-operator).\n{module.REVIEW_NO_DEFECT_MARKER}\n\n🔄 CHANGES REQUESTED"
    )
    _tick()
    _review(reviewer, pull, head, blocked)
    _comment("owner", repo, server, pull, "Replying to review N. The head is still unchanged.")
    _relabel("owner", repo, server, pull)
    assert scan() == []
    _tick()
    _comment("lead", repo, server, pull, "Key added.")
    _relabel("owner", repo, server, pull)
    assert len(scan()) == 1

    # 6. The same blocked review with a code defect (no marker) keeps its
    #    behaviour: the author's reply starts another review.
    _tick()
    _review(reviewer, pull, head, "Finding: x is wrong.\n\n🔄 CHANGES REQUESTED")
    _comment("owner", repo, server, pull, "Fixed in my view; please recheck.")
    _relabel("owner", repo, server, pull)
    assert len(scan()) == 1

    # 7. An INCONCLUSIVE review (structured publication: missing evidence, NOT
    #    RUN) with no no-defect marker is blocking: the author's reply re-opens.
    _tick()
    _review(reviewer, pull, head, "e2e NOT RUN.\n\n⏸ INCONCLUSIVE")
    _comment("owner", repo, server, pull, "Here is the run output.")
    _relabel("owner", repo, server, pull)
    assert len(scan()) == 1


def test_developer_does_not_wake_for_a_review_that_reported_nothing(
    repo, server, tmp_path, monkeypatch
):
    module, developer, calls = _tests_failure_station(repo, tmp_path, monkeypatch)
    store = {}
    monkeypatch.setattr(
        module.agent_conversation, "_kv_request",
        lambda key, method, value=None: (
            store.get(key) if method == "GET"
            else store.pop(key, None) or {} if method == "DELETE"
            else store.__setitem__(key, value) or {"key": key}
        ),
    )
    issue, branch, sha, pull = _issue_with_pull(developer)
    _until(lambda: developer.gh("GET", f"/pulls/{pull['number']}")["mergeable"] is True)
    _status(developer, sha, "software-factory/review", "failure")
    developer.gh("POST", f"/pulls/{pull['number']}/reviews", {
        "event": "COMMENT", "commit_id": sha, "body": "No defect.\n\n✅ APPROVED",
    })
    developer.run()
    assert calls == []

    # A blocked review with no code defect (backend PR 18's shape) wakes nobody.
    developer.gh("POST", f"/pulls/{pull['number']}/reviews", {
        "event": "COMMENT", "commit_id": sha,
        "body": f"No code defects; waiting on an operator.\n{module.REVIEW_NO_DEFECT_MARKER}\n\n🔄 CHANGES REQUESTED",
    })
    developer.run()
    assert calls == []

    # A review that asks something, on the same head, wakes the developer, and
    # the prompt tells it not to acknowledge reviews that asked nothing.
    developer.gh("POST", f"/pulls/{pull['number']}/reviews", {
        "event": "COMMENT", "commit_id": sha,
        "body": f"Which environment?\n{module.REVIEW_QUESTION_MARKER}",
    })
    developer.run()
    [call] = calls
    assert "needs no answer" in call["prompt"]
    assert "do not reapply the label" in call["prompt"]

    # An INCONCLUSIVE review that asks nothing and carries no no-defect marker
    # is blocking: the developer still wakes to answer it.
    developer.gh("POST", f"/pulls/{pull['number']}/reviews", {
        "event": "COMMENT", "commit_id": sha,
        "body": "e2e NOT RUN.\n\n⏸ INCONCLUSIVE",
    })
    developer.run()
    assert len(calls) == 2


def test_developer_recovery_guard_reads_a_real_forgejo_branch_and_pull(
    repo, tmp_path, monkeypatch
):
    """Issue #24: the guard that gates a replacement runs against real Forgejo.

    A throwaway Forgejo answers the pull request and branch reads, so the
    ``commit.id`` shape of its branch API is exercised, not assumed. The
    dispatcher is replaced by a recorder: the guard and blocker handed to it
    are the shipped ones. (The Agent Server half of the recovery needs a
    deployed station and is covered by the dispatcher unit tests.)
    """
    module = worker("github-issue-to-pr", tmp_path, monkeypatch)
    developer = object.__new__(module.IssueToPR)
    developer.__dict__.update(_repository(repo).__dict__)
    calls = []

    def record(**kwargs):
        calls.append(kwargs)
        return {"disposition": "blocked", "conversation_id": "old"}

    developer.dispatcher = SimpleNamespace(deliver=record)
    issue = developer.gh("POST", "/issues", {"title": "Feature", "body": ""})
    branch = f"openhands/issue-{issue['number']}"
    sha = _commit(developer, "feature.txt", "feature\n", new_branch=branch)
    pull = _open_pull(developer, branch, "Feature")

    def guard_and_blocker():
        revision = {"number": pull["number"], "head": {"ref": branch, "sha": sha}}
        developer._submit(55, issue, branch, "main", "base", revision=revision)
        kwargs = calls[-1]
        return kwargs["checkout_guard"], kwargs["checkout_blocker"]

    # 1. The PR head and the branch tip agree: recovery is allowed.
    guard, blocker = guard_and_blocker()
    assert guard() is None

    # 2. A blocker is one comment on the issue, naming the reason.
    blocker("because")
    [comment] = developer.gh_pages(f"/issues/{issue['number']}/comments")
    assert "Saved developer checkout recovery is blocked. because" in comment["body"]
    assert "No replacement was started" in comment["body"]

    # 3. The branch moves on: the guard names the moved head and allows nothing.
    moved = _commit(developer, "more.txt", "more\n", branch=branch)
    _until(lambda: developer.gh("GET", f"/pulls/{pull['number']}")["head"]["sha"] == moved)
    reason = guard()
    assert f"moved from expected head {sha} to {moved}" in reason

    # 4. The branch of another pull request is deleted: Forgejo then reports the
    # head as refs/pull/N/head, and the guard blocks rather than allowing a
    # replacement.
    other = developer.gh("POST", "/issues", {"title": "Gone", "body": ""})
    gone = f"openhands/issue-{other['number']}"
    gone_sha = _commit(developer, "gone.txt", "gone\n", new_branch=gone)
    gone_pull = _open_pull(developer, gone, "Gone")
    revision = {"number": gone_pull["number"], "head": {"ref": gone, "sha": gone_sha}}
    developer._submit(55, other, gone, "main", "base", revision=revision)
    gone_guard = calls[-1]["checkout_guard"]
    assert gone_guard() is None
    developer.gh("DELETE", f"/branches/{gone.replace('/', '%2F')}")
    reason = gone_guard()
    assert reason and f"not {gone}" in reason, reason


def test_a_behind_pull_that_is_not_ready_is_not_updated_but_is_reviewed(
    repo, server, tmp_path, monkeypatch, capsys
):
    """Extensions issue 103: the watchdog leaves a behind PR alone; the reviewer reviews it as it is."""
    reviewer_module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    reviewer = _repository(repo, cls=reviewer_module.PullRequestReviewer)
    watchdog_module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    _, watchdog, pull, head = _behind_pull(
        repo, watchdog_module, tmp_path, 35, labelled=True, ready=False
    )
    assert watchdog.merge(pull, head) is None
    assert watchdog.gh("GET", f"/pulls/{pull}")["head"]["sha"] == head

    started = []

    def start(repository_id, pr, trigger, sha, *args, **kwargs):
        started.append((pr["number"], sha))
        return {"disposition": "created"}

    monkeypatch.setattr(reviewer, "_start_review", start)
    monkeypatch.chdir(repo.config.parent)
    monkeypatch.setattr(sys, "argv", ["worker.py"])
    reviewer.run()
    assert started == [(pull, head)]
    assert "branch-refresh-requested" not in capsys.readouterr().out


def test_a_merge_to_the_default_branch_does_not_update_open_pulls_that_are_not_ready(
    repo, tmp_path, monkeypatch
):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    pulls = []
    for number in (104, 105, 106):
        _, watchdog, pull, head = _behind_pull(repo, module, tmp_path, number, ready=False)
        pulls.append((pull, head))
    _commit(watchdog, "landed.txt", "landed\n")
    for pull, head in pulls:
        assert watchdog.merge(pull, head) is None
        assert watchdog.gh("GET", f"/pulls/{pull}")["head"]["sha"] == head


def test_watchdog_merges_with_required_ci_despite_retired_acceptance_status(
    repo, server, tmp_path, monkeypatch
):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    watchdog = _repository(repo, cls=module.DeliveryWatchdog)
    owner = _repository(repo, OWNER_TOKEN)
    second = "watchdog-ci-reviewer"
    server.tokens[second] = _create_user(server.container, second)
    for reviewer in ("lead", second):
        _as(server, "owner", f"/repos/{repo.full}/collaborators/{reviewer}", "PUT",
            {"permission": "write"})
    required = "tests / run-tests (push)"
    owner.gh("POST", "/branch_protections", {
        "rule_name": "main", "required_approvals": 2,
        "enable_status_check": True, "status_check_contexts": [required],
        "dismiss_stale_approvals": True,
    })
    branch = "openhands/issue-132"
    head = _commit(owner, "ci-cutover.txt", "reviewed\n", new_branch=branch)
    pull = _open_pull(owner, branch, "Merge with the protected CI check")["number"]
    path = f"/pulls/{pull}"
    _until(lambda: owner.gh("GET", path)["mergeable"] is True)
    assert watchdog.merge(pull, head) is None
    owner.gh("POST", f"/statuses/{head}", {"context": required, "state": "failure"})
    assert watchdog.merge(pull, head) is None
    owner.gh("POST", f"/statuses/{head}", {"context": required, "state": "success"})
    owner.gh("POST", f"/statuses/{head}", {"context": "software-factory/tests", "state": "failure"})
    for reviewer in ("lead", second):
        receipt = _as(server, reviewer, f"/repos/{repo.full}{path}/reviews", "POST", {
            "event": "APPROVED", "commit_id": head, "body": "Review of the test commit.",
        })
        assert receipt["commit_id"] == head and receipt["user"]["login"] == reviewer
        if reviewer == "lead":
            with pytest.raises(HTTPError) as exc:
                watchdog.merge(pull, head)
            assert exc.value.code == 405
            assert not owner.gh("GET", path)["merged"]
    assert watchdog.merge(pull, head)["merged"] is True



def test_watchdog_requests_native_auto_merge_for_an_opted_in_repository(
    repo, server, tmp_path, monkeypatch
):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    watchdog = _repository(repo, cls=module.DeliveryWatchdog)
    owner = _repository(repo, OWNER_TOKEN)
    reviewer = "watchdog-native-reviewer"
    server.tokens[reviewer] = _create_user(server.container, reviewer)
    _as(server, "owner", f"/repos/{repo.full}/collaborators/{reviewer}", "PUT",
        {"permission": "write"})
    watchdog.config["native_auto_merge_repos"] = [repo.full]
    required = ["software-factory/tests", "software-factory/review"]
    owner.gh("POST", "/branch_protections", {
        "rule_name": "main", "required_approvals": 1,
        "enable_status_check": True, "status_check_contexts": required,
        "dismiss_stale_approvals": True,
    })
    branch = "openhands/issue-130"
    head = _commit(owner, "native-merge.txt", "reviewed\n", new_branch=branch)
    pull = _open_pull(owner, branch, "Opted-in native auto-merge")["number"]
    path = f"/pulls/{pull}"
    _until(lambda: owner.gh("GET", path)["mergeable"] is True)

    def direct_merge(*args, **kwargs):
        pytest.fail("an opted-in repository must use Forgejo's native request")

    monkeypatch.setattr(watchdog, "merge_pull", direct_merge)
    assert watchdog.merge(pull, head) is None
    for context in required:
        owner.gh("POST", f"/statuses/{head}", {"context": context, "state": "success"})
    receipt = _as(server, reviewer, f"/repos/{repo.full}{path}/reviews", "POST",
                  {"event": "APPROVED", "commit_id": head, "body": "Reviewed exact head."})
    assert receipt["commit_id"] == head
    # Exercise a check changing after the scan reads green, before Forgejo receives the request.
    # A second request while the check remains pending must recognize Forgejo's existing queue.
    context = required[0]
    read_statuses = watchdog.statuses(head)
    owner.gh("POST", f"/statuses/{head}", {"context": context, "state": "pending"})
    with monkeypatch.context() as cached:
        cached.setattr(watchdog, "statuses", lambda sha: read_statuses)
        for _ in range(2):
            result = watchdog.merge(pull, head)
            assert result["auto_merge_requested"] and not result["merged"]
    owner.gh("POST", f"/statuses/{head}", {"context": context, "state": "success"})
    _until(lambda: owner.gh("GET", path)["merged"])
    merged = owner.gh("GET", path)
    assert merged["head"]["sha"] == head and merged["merge_commit_sha"]


def test_watchdog_does_not_treat_legacy_protection_glob_as_ci(
    repo, tmp_path, monkeypatch
):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    watchdog = _repository(repo, cls=module.DeliveryWatchdog)
    owner = _repository(repo, OWNER_TOKEN)
    owner.gh("POST", "/branch_protections", {
        "rule_name": "main", "enable_status_check": True,
        "status_check_contexts": ["software-factory/*"],
    })
    branch = "openhands/issue-132"
    head = _commit(owner, "legacy-glob.txt", "branch\n", new_branch=branch)
    pull = _open_pull(owner, branch, "Wait for aggregate acceptance")["number"]
    _until(lambda: owner.gh("GET", f"/pulls/{pull}")["mergeable"] is True)
    owner.gh("POST", f"/statuses/{head}", {
        "context": "software-factory/review/lead", "state": "success",
    })
    assert watchdog.merge(pull, head) is None
    assert not owner.gh("GET", f"/pulls/{pull}")["merged"]


def test_watchdog_waits_for_ci_reviewers_before_refreshing_a_behind_pull(
    repo, server, tmp_path, monkeypatch
):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    watchdog = _repository(repo, cls=module.DeliveryWatchdog)
    owner = _repository(repo, OWNER_TOKEN)
    reviewers = ["lead", "watchdog-refresh-reviewer"]
    server.tokens[reviewers[1]] = _create_user(server.container, reviewers[1])
    for reviewer in reviewers:
        _as(server, "owner", f"/repos/{repo.full}/collaborators/{reviewer}", "PUT",
            {"permission": "write"})
    watchdog.config["review_request_logins"] = reviewers
    required = "tests / run-tests (push)"
    branch = "openhands/issue-132"
    head = _commit(owner, "ci-refresh.txt", "branch\n", new_branch=branch)
    pull = _open_pull(owner, branch, "Wait for both reviews before refresh")["number"]
    path = f"/pulls/{pull}"
    _commit(owner, "ci-base.txt", "new base\n")
    owner.gh("POST", "/branch_protections", {
        "rule_name": "main", "required_approvals": 2,
        "enable_status_check": True, "status_check_contexts": [required],
    })
    _until(lambda: owner.gh("GET", path)["mergeable"] is True)
    assert watchdog.compare("main", head)["behind_by"] > 0
    owner.gh("POST", f"/statuses/{head}", {"context": required, "state": "success"})

    for reviewer in reviewers:
        assert watchdog.merge(pull, head) is None
        assert owner.gh("GET", path)["head"]["sha"] == head
        _as(server, reviewer, f"/repos/{repo.full}{path}/reviews", "POST", {
            "event": "APPROVED", "commit_id": head, "body": "Reviewed exact head.",
        })

    assert watchdog.merge(pull, head) == {"updated": True}
    new = owner.gh("GET", path)["head"]["sha"]
    assert new != head and watchdog.compare("main", new)["behind_by"] == 0
    assert {
        reviewer["login"] for reviewer in owner.gh("GET", path)["requested_reviewers"]
    } == set(reviewers)
    assert "openhands-review" not in _label_names(owner, pull)
    # The new head's mergeability is calculated asynchronously. This case
    # exercises the checks on that head after Forgejo finishes the refresh.
    _until(lambda: owner.gh("GET", path)["mergeable"] is True)
    assert watchdog.merge(pull, new) is None
    assert not owner.gh("GET", path)["merged"]



def test_watchdog_defers_a_false_mergeable_answer_when_base_is_already_in_head(
    repo, tmp_path, monkeypatch
):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    watchdog = _repository(repo, cls=module.DeliveryWatchdog)
    owner = _repository(repo, OWNER_TOKEN)
    branch = "openhands/issue-136"
    head = _commit(owner, "contains-base.txt", "current head\n", new_branch=branch)
    pull = _open_pull(owner, branch, "Already based on main")["number"]
    path = f"/pulls/{pull}"
    _until(lambda: owner.gh("GET", path)["mergeable"] is True)
    assert watchdog.compare("main", head)["status"] == "ahead"

    # Hold only the asynchronous mergeability field at its pending value.
    # The head, base comparison and comment/vote data still come from Forgejo.
    original = watchdog.gh
    def unsettled(method, route, *args, **kwargs):
        response = original(method, route, *args, **kwargs)
        if method == "GET" and route == path:
            return {**response, "mergeable": False}
        return response

    monkeypatch.setattr(watchdog, "gh", unsettled)
    watchdog.config["conflict_recheck_seconds"] = 0
    assert watchdog.merge(pull, head) is None
    assert not owner.gh("GET", f"/issues/{pull}/comments")
    assert owner.gh("GET", path)["head"]["sha"] == head


def test_a_conflicting_pull_is_handed_to_the_developer_once_and_left_as_it_is(
    repo, tmp_path, monkeypatch
):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    watchdog = _repository(repo, cls=module.DeliveryWatchdog)
    head = _commit(watchdog, "clash.txt", "mine\n", new_branch="openhands/issue-108")
    pull = _open_pull(watchdog, "openhands/issue-108", "P108")["number"]
    _commit(watchdog, "clash.txt", "theirs\n")
    _until(lambda: watchdog.gh("GET", f"/pulls/{pull}")["mergeable"] is False)

    def handoffs():
        return [
            c for c in watchdog.gh_pages(f"/issues/{pull}/comments")
            if "factory-branch-update-blocked:" in (c.get("body") or "")
        ]

    assert watchdog.merge(pull, head)["blocked"] is True
    assert len(handoffs()) == 1
    assert watchdog.merge(pull, head) == {"blocked": True, "deduplicated": True}
    assert len(handoffs()) == 1
    assert watchdog.gh("GET", f"/pulls/{pull}")["head"]["sha"] == head


def test_watchdog_reads_forgejo_draft_field_for_the_merge_and_conflicts(
    repo, tmp_path, monkeypatch
):
    """Plan 276 step 6.2: a draft is what Forgejo's own ``draft`` says, which its
    WORK_IN_PROGRESS_PREFIXES (``WIP:`` and ``[WIP]``) set; no title pattern of ours."""
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    watchdog = _repository(repo, cls=module.DeliveryWatchdog)

    def handoffs(pull):
        return [
            c for c in watchdog.gh_pages(f"/issues/{pull}/comments")
            if "factory-branch-update-blocked:" in (c.get("body") or "")
        ]

    # An accepted, current draft is never merged; the same PR out of draft is.
    ready = _commit(watchdog, "ready.txt", "ready\n", new_branch="openhands/issue-1")
    pull = _open_pull(watchdog, "openhands/issue-1", "WIP: Ready otherwise")["number"]
    for context in ("software-factory/tests", "software-factory/review"):
        watchdog.gh("POST", f"/statuses/{ready}", {"context": context, "state": "success"})
    assert watchdog.gh("GET", f"/pulls/{pull}")["draft"] is True
    assert watchdog.merge(pull, ready) is None
    assert watchdog.gh("GET", f"/pulls/{pull}")["merged"] is False
    assert handoffs(pull) == []
    watchdog.gh("PATCH", f"/pulls/{pull}", {"title": "Ready otherwise"})
    assert watchdog.gh("GET", f"/pulls/{pull}")["draft"] is False
    _until(lambda: watchdog.gh("GET", f"/pulls/{pull}")["mergeable"] is True)
    assert watchdog.merge(pull, ready)["merged"] is True

    # A real conflict: a "[WIP]" draft gets no handoff; a title that merely
    # starts with the word WIP is not a draft for Forgejo, so its conflict is
    # handed to the developer.
    pulls = {}
    for number, title in ((2, "[WIP] Clash"), (3, "WIP fix for the clash")):
        head = _commit(watchdog, "clash.txt", f"mine {number}\n",
                       new_branch=f"openhands/issue-{number}")
        pulls[number] = (_open_pull(watchdog, f"openhands/issue-{number}", title)["number"], head)
    _commit(watchdog, "clash.txt", "theirs\n")
    for number, (pull, _) in pulls.items():
        _until(lambda: watchdog.gh("GET", f"/pulls/{pull}")["mergeable"] is False)
    (draft, draft_head), (plain, plain_head) = pulls[2], pulls[3]
    assert watchdog.gh("GET", f"/pulls/{draft}")["draft"] is True
    assert watchdog.gh("GET", f"/pulls/{plain}")["draft"] is False
    assert watchdog.merge(draft, draft_head) is None
    assert handoffs(draft) == []
    assert watchdog.merge(plain, plain_head)["blocked"] is True
    assert len(handoffs(plain)) == 1
    for pull, head in pulls.values():
        assert watchdog.gh("GET", f"/pulls/{pull}")["head"]["sha"] == head


def _unlabelled(delivery):
    """The delivery key without the trigger-label event id the worker appends."""
    return delivery.split(":label:")[0]


class _RecordingDispatcher:
    """Stands in for the agent platform only: it records each delivery and
    answers ``deduplicated`` for one it has already taken, as the real
    dispatcher does. Everything the worker reads comes from the real Forgejo."""

    def __init__(self):
        self.taken = set()
        self.log = []

    def deliver(self, **kwargs):
        key = (kwargs["subject"], kwargs["delivery"])
        disposition = "deduplicated" if key in self.taken else "created"
        self.taken.add(key)
        self.log.append((disposition, kwargs["delivery"]))
        return {"disposition": disposition, "conversation_id": "e2e"}


def test_triage_handoff_after_two_prerequisites_without_model(org_repo, tmp_path, monkeypatch):
    """Use real Forgejo status and timelines with a controlled triage outcome."""
    module = worker("github-issue-triage", tmp_path, monkeypatch)
    triage = object.__new__(module.IssueTriage)
    triage.__dict__.update(_repository(org_repo).__dict__)
    triage.token_name = DEV_TOKEN
    triage.dispatcher = _RecordingDispatcher()
    triage.dispatcher.delivery_finished = lambda *_: False
    triage.dispatcher.delivery_sent = lambda *_: False
    owner = _repository(org_repo, OWNER_TOKEN)

    def create(title):
        return owner.gh("POST", "/issues", {"title": title, "body": "Human request"})["number"]

    issue = create("Prepare release notes")
    prerequisites = [create("Decide steps"), create("Decide retention")]
    path = f"/issues/{issue}"
    owner.add_labels(issue, ["status/blocked"])
    owner.add_prerequisites(issue, prerequisites)
    triage.open_issues = lambda: [triage.gh("GET", path)]
    triage.run()
    owner.gh("PATCH", f"/issues/{prerequisites[0]}", {"state": "closed"})
    triage.run()
    assert not triage.dispatcher.log

    owner.gh("PATCH", f"/issues/{prerequisites[1]}", {"state": "closed"})
    triage.run()
    [(disposition, digest)] = triage.dispatcher.log
    assert disposition == "created"
    stale = triage.gh("GET", path)

    # Supply the completed decision in the format the triage conversation writes.
    triage.gh("PATCH", path, {"body": "\n\n".join((
        "Human request",
        f"{module.TRIAGE_BODY_START}\n<!-- triage-source:{digest} -->\n{module.TRIAGE_BODY_END}",
    ))})
    triage.add_labels(issue, ["status/ready"])
    repo_id = triage.gh("GET", "")["id"]
    triage._submit(repo_id, stale, [stale])
    owner.add_labels(issue, ["status/in-progress"])
    triage.run()
    assert triage.dispatcher.log == [("created", digest)]


def test_developer_revision_key_counts_latest_reviews_and_unanswered_threads(
    repo, server, tmp_path, monkeypatch
):
    """Issue #30 on a real Forgejo: real reviewers (``owner`` and ``lead``), real
    inline comments, real commit statuses, and the real worker's scan."""
    module = worker("github-issue-to-pr", tmp_path, monkeypatch)
    developer = object.__new__(module.IssueToPR)
    developer.__dict__.update(_repository(repo).__dict__)
    developer.config = {**developer.config, "trigger_label": "status/ready"}
    dispatcher = _RecordingDispatcher()
    developer.dispatcher = dispatcher
    developer.dependencies_complete = lambda issue: True
    _as(server, "owner", f"/repos/{repo.full}/collaborators/lead", "PUT", {"permission": "write"})

    for name in ("status/ready", "status/in-progress"):
        developer.gh("POST", "/labels", {"name": name, "color": "#0e8a16", "exclusive": True})
    issue = developer.gh("POST", "/issues", {"title": "Revise me", "body": "b"})
    developer.add_labels(issue["number"], ["status/ready"])
    head = _commit(
        developer, "feature.txt", "one\ntwo\nthree\n", new_branch=f"openhands/issue-{issue['number']}"
    )
    pull = _open_pull(developer, f"openhands/issue-{issue['number']}", "Feature")
    number = pull["number"]

    def review(who, event, body="", comments=()):
        payload = {"commit_id": head, "event": event, "body": body}
        if comments:
            payload["comments"] = [
                {"path": "feature.txt", "body": text, "new_position": line}
                for line, text in comments
            ]
        return _as(server, who, f"/repos/{repo.full}/pulls/{number}/reviews", "POST", payload)

    def status(state):
        developer.gh("POST", f"/statuses/{head}", {
            "context": "software-factory/review", "state": state, "description": "e2e",
        })

    def scan():
        dispatcher.log.clear()
        developer.run()
        return list(dispatcher.log)

    def key():
        return module.revision_delivery_key(
            head, developer.reviews(number), developer.review_comments(number)
        )

    # 1. Reviewer A requests changes with one inline comment, then approves the
    # same head; B approves; the thread has no reply and the review is red.
    first = review("owner", "COMMENT", "CHANGES REQUESTED", [(2, "Rename this")])
    request_id = str(first["id"])
    assert f":cr:{request_id}" in key()
    review("owner", "COMMENT", "APPROVED")
    review("lead", "COMMENT", "APPROVED")
    thread = developer.review_comments(number)
    assert [c["in_reply_to_id"] for c in thread] == [None]
    status("failure")
    [(disposition, delivery)] = scan()
    assert disposition == "created"
    assert _label_names(developer, issue["number"]) == {"status/in-progress"}
    assert f":cr:" not in delivery and _unlabelled(delivery).endswith(f":th:{thread[0]['id']}"), delivery

    # 3. Nothing changed: the next scan sends nothing new.
    assert scan() == [(("deduplicated"), delivery)]

    # 4. The developer answers the thread (a reply on the same line) and the
    # review turns green: nothing new is sent.
    _as(server, "dev", f"/repos/{repo.full}/pulls/{number}/reviews", "POST", {
        "commit_id": head, "event": "COMMENT", "body": "",
        "comments": [{"path": "feature.txt", "body": "Fixed in abc", "new_position": 2}],
    })
    assert key() == head
    status("success")
    assert scan() == []

    # 5. The review is red again and A requests changes anew: a new delivery.
    status("failure")
    again = review("owner", "COMMENT", "CHANGES REQUESTED")
    [(disposition, delivery)] = scan()
    assert disposition == "created"
    assert _unlabelled(delivery).endswith(f":cr:{again['id']}"), delivery


def test_developer_revision_key_for_threads_only_after_a_plain_key_delivery(
    repo, server, tmp_path, monkeypatch
):
    """The PR 132/128 shape on a real Forgejo: both reviewers approve, one
    inline thread is unanswered, and a delivery under the plain head key has
    already finished."""
    module = worker("github-issue-to-pr", tmp_path, monkeypatch)
    developer = object.__new__(module.IssueToPR)
    developer.__dict__.update(_repository(repo).__dict__)
    developer.config = {**developer.config, "trigger_label": "status/ready"}
    dispatcher = _RecordingDispatcher()
    developer.dispatcher = dispatcher
    developer.dependencies_complete = lambda issue: True
    _as(server, "owner", f"/repos/{repo.full}/collaborators/lead", "PUT", {"permission": "write"})

    for name in ("status/ready", "status/in-progress"):
        developer.gh("POST", "/labels", {"name": name, "color": "#0e8a16", "exclusive": True})
    issue = developer.gh("POST", "/issues", {"title": "Threads only", "body": "b"})
    developer.add_labels(issue["number"], ["status/ready"])
    head = _commit(
        developer, "feature.txt", "one\ntwo\nthree\n", new_branch=f"openhands/issue-{issue['number']}"
    )
    pull = _open_pull(developer, f"openhands/issue-{issue['number']}", "Feature")
    number = pull["number"]
    developer.gh("POST", f"/statuses/{head}", {
        "context": "software-factory/review", "state": "failure", "description": "e2e",
    })

    # The plain head key was delivered before any review existed.
    developer.run()
    [(disposition, delivery)] = dispatcher.log
    assert disposition == "created" and _unlabelled(delivery) == f"{issue['number']}:{head}", delivery

    for who in ("owner", "lead"):
        payload = {"commit_id": head, "event": "COMMENT", "body": "APPROVED"}
        if who == "owner":
            # A review that asks the author something is not a quiet review.
            payload["body"] = "APPROVED\n<!-- openhands-review-question -->"
            payload["comments"] = [{"path": "feature.txt", "body": "Nit", "new_position": 3}]
        _as(server, who, f"/repos/{repo.full}/pulls/{number}/reviews", "POST", payload)
    dispatcher.log.clear()
    developer.run()
    [(disposition, delivery)] = dispatcher.log
    assert disposition == "created"
    assert delivery.startswith(f"{issue['number']}:{head}:th:") and ":cr:" not in delivery, delivery


def _scan(reviewer, repo, monkeypatch, capsys):
    """One scheduled scan; the lines it printed, with the agent dispatcher stubbed."""
    from unittest.mock import Mock

    reviewer.dispatcher = Mock()
    reviewer.dispatcher.deliver.return_value = {
        "disposition": "created", "conversation_id": "conversation",
    }
    monkeypatch.chdir(repo.config.parent)
    monkeypatch.setattr(sys, "argv", ["worker.py"])
    capsys.readouterr()
    reviewer.run()
    lines = [json.loads(t) for t in capsys.readouterr().out.splitlines() if t.startswith("{")]
    return reviewer.dispatcher.deliver.call_count, lines


def test_reviewer_skips_wip_and_waits_for_required_ci_checks(
    repo, server, tmp_path, monkeypatch, capsys
):
    """Extensions issue 88, against a real Forgejo: no review conversation for a
    `WIP:` pull request, none until a required CI check is `success` on the head,
    and unchanged behaviour where protection requires only `software-factory/*`.
    The agent dispatcher is stubbed: no model runs here."""
    module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    owner = _repository(repo, OWNER_TOKEN)
    owner.gh("POST", "/labels", {"name": "openhands-review", "color": "#1d76db"})
    reviewer = _repository(repo, cls=module.PullRequestReviewer)
    head = _commit(owner, "wip.txt", "wip\n", new_branch="openhands/issue-88")
    pull = _open_pull(owner, "openhands/issue-88", "WIP: later")["number"]
    owner.add_labels(pull, ["openhands-review"])
    owner.gh("POST", "/branch_protections", {
        "rule_name": "main", "enable_status_check": True,
        "status_check_contexts": ["ci/test"], "required_approvals": 1,
    })

    def status(context, state):
        owner.gh("POST", f"/statuses/{head}", {"context": context, "state": state})

    # 1. WIP: no conversation even with a green check; released, it is reviewed.
    status("ci/test", "success")
    delivered, lines = _scan(reviewer, repo, monkeypatch, capsys)
    assert delivered == 0
    assert [l["disposition"] for l in lines if l.get("pr") == pull] == ["review-wip"]
    owner.gh("PATCH", f"/pulls/{pull}", {"title": "Reviewable"})

    # 2. Required check pending: no conversation; success: reviewed next scan.
    status("ci/test", "pending")
    delivered, lines = _scan(reviewer, repo, monkeypatch, capsys)
    assert delivered == 0
    assert any(l.get("disposition") == "review-waiting" for l in lines)
    # 3. Failed: no conversation, and an explicit request is gated the same way.
    status("ci/test", "failure")
    delivered, lines = _scan(reviewer, repo, monkeypatch, capsys)
    assert delivered == 0
    assert any(l.get("disposition") == "review-blocked" for l in lines)
    current = owner.gh("GET", f"/pulls/{pull}")
    assert reviewer._gate_head(current, requested=True)[0] == "blocked"
    status("ci/test", "pending")
    assert reviewer._gate_head(current, requested=True)[0] == "waiting"
    status("ci/test", "success")
    assert reviewer._gate_head(current, requested=True)[0] == "green"
    delivered, _lines = _scan(reviewer, repo, monkeypatch, capsys)
    assert delivered == 1

    # 4. Only software-factory/* required: a red head is still reviewable, and an
    # explicit request bypasses the gate as before.
    [rule] = owner.gh("GET", "/branch_protections")
    owner.gh("DELETE", f"/branch_protections/{rule['rule_name']}")
    owner.gh("POST", "/branch_protections", {
        "rule_name": "main", "enable_status_check": True,
        "status_check_contexts": ["software-factory/*"], "required_approvals": 1,
    })
    status("software-factory/tests", "failure")
    assert reviewer._gate_head(current, requested=True) == ("green", head)
    assert reviewer._classify_check_runs(current) == ("green", [])


def _hold_stations(repo, server, tmp_path, monkeypatch):
    """Both stations on one real repository, each with a recording dispatcher.

    ``lead`` is configured as a factory account; ``owner`` is a person. The
    station's own account is ``dev``. The key-value store the hold keeps its
    one-run-per-input marker in is a dict shared by both stations.
    """
    _as(server, "owner", f"/repos/{repo.full}/collaborators/lead", "PUT",
        {"permission": "write"})
    store = {}

    def kv(key, method, value=None):
        assert "/" not in key, "the real Automation KV route accepts one path segment"
        if method == "GET":
            return store.get(key)
        store[key] = value
        return {"key": key}

    calls = {"reviewer": [], "developer": []}

    def recorder(role):
        def deliver(**kwargs):
            calls[role].append(kwargs)
            return {"disposition": "created", "conversation_id": "recorded"}
        return SimpleNamespace(deliver=deliver)

    reviewer_module = worker("github-pr-reviewer", tmp_path, monkeypatch)
    sys.modules["agent_conversation"]._kv_request = kv
    reviewer = _repository(repo, cls=reviewer_module.PullRequestReviewer)
    reviewer.dispatcher = recorder("reviewer")
    developer_module = worker("github-issue-to-pr", tmp_path, monkeypatch)
    sys.modules["agent_conversation"]._kv_request = kv
    developer = _repository(repo, cls=developer_module.IssueToPR)
    developer.dispatcher = recorder("developer")
    developer.dependencies_complete = lambda issue: True
    for station in (reviewer, developer):
        station.config = {
            **station.config, "trigger_label": "openhands-review",
            "factory_accounts": ["lead"],
        }
    developer.config["trigger_label"] = "ready-for-dev"
    monkeypatch.chdir(repo.config.parent)
    monkeypatch.setattr(sys, "argv", ["worker.py"])
    return reviewer_module, reviewer, developer, calls


def test_needs_operator_pull_request_gets_no_runs_until_a_person_acts(
    repo, server, tmp_path, monkeypatch, capsys
):
    """Extensions issue 77: a parked pull request is left alone by both stations."""
    module, reviewer, developer, calls = _hold_stations(repo, server, tmp_path, monkeypatch)
    for name in ("openhands-review", "needs-operator", "ready-for-dev"):
        developer.gh("POST", "/labels", {"name": name, "color": "#1d76db"})
    issue, branch, sha, pull = _issue_with_pull(developer)
    number, pr_number = issue["number"], pull["number"]
    _until(lambda: developer.gh("GET", f"/pulls/{pr_number}")["mergeable"] is True)
    developer.add_labels(pr_number, ["openhands-review"])
    _status(developer, sha, "software-factory/review", "failure")

    def snapshot():
        return (
            sorted(c["id"] for c in developer.gh_pages(f"/issues/{pr_number}/comments")),
            sorted(c["id"] for c in developer.gh_pages(f"/issues/{number}/comments")),
            [r["id"] for r in developer.reviews(pr_number)],
            developer.statuses(sha),
            sorted(x["name"] for x in developer.gh("GET", f"/issues/{pr_number}")["labels"]),
            sorted(x["name"] for x in developer.gh("GET", f"/issues/{number}")["labels"]),
        )

    def scan(role):
        before = len(calls[role])
        capsys.readouterr()
        # Each real scan starts with a fresh per-run delivery budget.
        reviewer.__dict__.pop("_intake", None)
        (reviewer if role == "reviewer" else developer).run()
        out = capsys.readouterr().out
        return calls[role][before:], f'"disposition": "{role}-operator-hold"' in out

    def comment_as(who, target, text):
        _as(server, who, f"/repos/{repo.full}/issues/{target}/comments", "POST", {"body": text})

    # 1. The label on the pull request, added by a factory account.
    developer.add_labels(pr_number, ["needs-operator"])
    time.sleep(2)
    before = snapshot()
    for role in ("reviewer", "developer"):
        assert scan(role) == ([], True)
    assert snapshot() == before

    # 2. The label on the issue alone holds the pull request too.
    developer.remove_label(pr_number, "needs-operator")
    developer.add_labels(number, ["needs-operator"])
    time.sleep(2)
    before = snapshot()
    for role in ("reviewer", "developer"):
        assert scan(role) == ([], True)
    assert snapshot() == before

    # 3. A retry label and a person's reply can arrive in the same second as
    # needs-operator. Forgejo truncates timestamps to seconds, so force the
    # response timestamps equal while retaining the real timeline order.
    developer.remove_label(number, "ready-for-dev")
    developer.add_labels(number, ["ready-for-dev"])
    comment_as("owner", number, "Immediate answer in the same second.")
    real_events = developer.issue_events
    real_pages = developer.gh_pages
    timeline_comment_ids = {
        int(event["id"]) for event in real_events(number)
        if event.get("event") == "comment"
    }
    assert any(
        int(comment["id"]) in timeline_comment_ids
        for comment in real_pages(f"/issues/{number}/comments")
        if comment.get("body") == "Immediate answer in the same second."
    ), [(event.get("event"), event.get("id")) for event in real_events(number)]

    def same_second_events(target):
        events = real_events(target)
        hold = next(
            event for event in events
            if event.get("event") == "labeled"
            and (event.get("label") or {}).get("name") == "needs-operator"
        )
        for event in events:
            if event.get("event") == "labeled" and (
                (event.get("label") or {}).get("name")
                in {"needs-operator", "ready-for-dev"}
            ):
                event["created_at"] = hold["created_at"]
        return events

    def same_second_pages(endpoint):
        comments = real_pages(endpoint)
        if endpoint == f"/issues/{number}/comments":
            for comment in comments:
                comment["created_at"] = hold_time
        return comments

    hold_time = next(
        event["created_at"] for event in real_events(number)
        if event.get("event") == "labeled"
        and (event.get("label") or {}).get("name") == "needs-operator"
    )
    monkeypatch.setattr(developer, "issue_events", same_second_events)
    monkeypatch.setattr(developer, "gh_pages", same_second_pages)
    delivered, held = scan("developer")
    assert len(delivered) == 1 and not held
    assert scan("developer") == ([], True)
    monkeypatch.setattr(developer, "issue_events", real_events)
    monkeypatch.setattr(developer, "gh_pages", real_pages)

    # The immediate human reply releases one run of each station.
    comment_as("owner", pr_number, "Here is the answer.")
    for role in ("reviewer", "developer"):
        delivered, held = scan(role)
        assert len(delivered) == 1 and not held
        assert scan(role) == ([], True)

    # 4. A configured factory account and the staging-wait notice do not lift it.
    time.sleep(2)
    comment_as("lead", pr_number, "Status from a factory account.")
    # The other reviewer's staging-wait notice: an account that is neither this
    # station nor a configured factory account, so only the marker excludes it.
    comment_as("owner", number, module.staging_wait.BLOCKER_MARKER + f"{sha}:release -->")
    # The developer's give-up notice comes from the station's own account.
    comment_as("dev", number, "The station has given up on this issue's developer "
               "conversation: an error.\n\nReapply the trigger label to try again.")
    for role in ("reviewer", "developer"):
        assert scan(role) == ([], True)

    # 5. A person removes the label: the normal rules apply again.
    _repository(repo, OWNER_TOKEN).remove_label(number, "needs-operator")
    for role in ("reviewer", "developer"):
        delivered, held = scan(role)
        assert len(delivered) == 1 and not held

    # 6. A released review is finished while parked: the person's input
    # releases one review, its verdict then clears the trigger label.
    developer.add_labels(pr_number, ["needs-operator"])
    time.sleep(2)
    assert scan("reviewer") == ([], True)
    comment_as("owner", pr_number, "Another answer.")
    delivered, held = scan("reviewer")
    assert len(delivered) == 1 and not held
    assert scan("reviewer") == ([], True)
    assert "openhands-review" in _label_names(developer, pr_number)
    developer.gh("POST", f"/pulls/{pr_number}/reviews", {
        "event": "COMMENT", "commit_id": sha, "body": "Looks fine.\n\n✅ APPROVED",
    })
    assert scan("reviewer") == ([], True)
    assert _label_names(developer, pr_number) == {"needs-operator"}


def test_needs_operator_same_second_ties_require_timeline_proof(
    repo, server, tmp_path, monkeypatch, capsys
):
    """Cross-timeline ties and repeated hold additions cannot release work."""
    _, reviewer, developer, calls = _hold_stations(
        repo, server, tmp_path, monkeypatch
    )
    for name in ("openhands-review", "needs-operator", "ready-for-dev"):
        developer.gh("POST", "/labels", {"name": name, "color": "#1d76db"})
    issue, _, sha, pull = _issue_with_pull(developer)
    number, pr_number = issue["number"], pull["number"]
    developer.add_labels(pr_number, ["openhands-review"])
    developer.add_labels(number, ["ready-for-dev"])
    _status(developer, sha, "software-factory/review", "failure")

    def comment_as(who, target, text):
        _as(server, who, f"/repos/{repo.full}/issues/{target}/comments",
            "POST", {"body": text})

    # This human input is on the linked issue, while the hold is added to the
    # PR. Equal second-resolution timestamps cannot prove which action came first.
    comment_as("owner", number, "Before either same-second hold addition.")
    developer.add_labels(pr_number, ["needs-operator"])
    comment_as("owner", pr_number, "Between the two same-second hold additions.")
    developer.remove_label(pr_number, "needs-operator")
    developer.add_labels(pr_number, ["needs-operator"])

    originals = {}
    hold_time = next(
        event["created_at"] for event in developer.issue_events(pr_number)
        if event.get("event") == "labeled"
        and (event.get("label") or {}).get("name") == "needs-operator"
    )
    for station in (reviewer, developer):
        real_events = station.issue_events
        real_pages = station.gh_pages
        originals[station] = (real_events, real_pages)

        def same_second_events(target, real_events=real_events):
            events = real_events(target)
            for event in events:
                if event.get("event") == "labeled" and (
                    event.get("label") or {}
                ).get("name") == "needs-operator":
                    event["created_at"] = hold_time
                if event.get("event") == "comment" and event.get("body") in {
                    "Before either same-second hold addition.",
                    "Between the two same-second hold additions.",
                }:
                    event["created_at"] = hold_time
            return events

        def same_second_pages(endpoint, real_pages=real_pages):
            comments = real_pages(endpoint)
            for comment in comments:
                if comment.get("body") in {
                    "Before either same-second hold addition.",
                    "Between the two same-second hold additions.",
                }:
                    comment["created_at"] = hold_time
            return comments

        monkeypatch.setattr(station, "issue_events", same_second_events)
        monkeypatch.setattr(station, "gh_pages", same_second_pages)

    for role, station in (("reviewer", reviewer), ("developer", developer)):
        station.__dict__.pop("_intake", None)
        before = len(calls[role])
        capsys.readouterr()
        station.run()
        output = capsys.readouterr().out
        assert calls[role][before:] == []
        assert f'"disposition": "{role}-operator-hold"' in output

    for station, (real_events, real_pages) in originals.items():
        monkeypatch.setattr(station, "issue_events", real_events)
        monkeypatch.setattr(station, "gh_pages", real_pages)


def test_needs_operator_input_survives_deferred_station_delivery(
    repo, server, tmp_path, monkeypatch, capsys
):
    """A temporary capacity limit must not consume the person's one release."""
    _, reviewer, developer, calls = _hold_stations(
        repo, server, tmp_path, monkeypatch
    )
    for name in ("openhands-review", "needs-operator"):
        developer.gh("POST", "/labels", {"name": name, "color": "#1d76db"})
    issue, _, sha, pull = _issue_with_pull(developer)
    number, pr_number = issue["number"], pull["number"]
    developer.add_labels(pr_number, ["openhands-review", "needs-operator"])
    _status(developer, sha, "software-factory/review", "failure")
    time.sleep(2)
    _as(server, "owner", f"/repos/{repo.full}/issues/{pr_number}/comments",
        "POST", {"body": "The person has answered."})

    outcomes = {"reviewer": ["deferred", "created"],
                "developer": ["deferred", "created"]}
    for role, station in (("reviewer", reviewer), ("developer", developer)):
        def deliver(role=role, **kwargs):
            calls[role].append(kwargs)
            disposition = outcomes[role].pop(0)
            return {"disposition": disposition, "conversation_id": "recorded"}

        station.dispatcher.deliver = deliver
        station.run()
        first_output = capsys.readouterr().out
        assert len(calls[role]) == 1
        assert '"disposition": "deferred"' in first_output
        assert _label_names(developer, pr_number) == {
            "openhands-review", "needs-operator"
        }
        station.run()
        output = capsys.readouterr().out
        assert len(calls[role]) == 2
        assert '"disposition": "created"' in output
        assert _label_names(developer, pr_number) == {
            "openhands-review", "needs-operator"
        }
        station.run()
        assert len(calls[role]) == 2
        assert f'"disposition": "{role}-operator-hold"' in capsys.readouterr().out


def test_needs_operator_holds_finished_structured_review_publication(
    repo, server, tmp_path, monkeypatch, capsys
):
    """A parked PR cannot publish a saved structured review during scan setup."""
    _, reviewer, developer, _ = _hold_stations(
        repo, server, tmp_path, monkeypatch
    )
    for name in ("openhands-review", "needs-operator"):
        developer.gh("POST", "/labels", {"name": name, "color": "#1d76db"})
    issue, _, sha, pull = _issue_with_pull(developer)
    pr_number = pull["number"]
    developer.add_labels(pr_number, ["openhands-review", "needs-operator"])
    time.sleep(2)
    advances = []

    def advance(pr, *args, **kwargs):
        advances.append(pr["number"])
        return reviewer.gh("POST", f"/pulls/{pr['number']}/reviews", {
            "event": "APPROVE", "commit_id": sha,
            "body": "Saved review finished before this parked scan.",
        })

    reviewer.__dict__["structured_reviews"] = SimpleNamespace(advance=advance)
    before = reviewer.reviews(pr_number)
    reviewer.run()
    capsys.readouterr()
    assert advances == []
    assert reviewer.reviews(pr_number) == before
    assert _label_names(developer, pr_number) == {
        "openhands-review", "needs-operator"
    }
