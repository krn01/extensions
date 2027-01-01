"""Shared Forgejo transport and repository operations for the factory stations.

The stations used to talk to GitHub. They now talk only to the factory's own
Forgejo server (Gitea-compatible REST API under ``/api/v1``). The module and
class keep their historical names so every station bundle imports the same
file; renaming them is a separate, mechanical change.

Where Forgejo's data differs in shape from what the stations read, this module
translates it in one place, named for what it does:

- commit statuses stand in for GitHub check runs (``check_runs``);
- the issue timeline stands in for the issue events feed (``issue_events``);
- review states are mapped to the names the stations compare against
  (``reviews``, ``normalize_review``);
- required checks come from the base branch's protection (``required_check_contexts``);
- merge, update-branch, compare, labels and issue search use Forgejo's calls.

Forgejo has no API to resolve a review thread or edit a submitted review's
body; those raise ``ForgejoUnsupported`` instead of pretending to succeed.
"""

import argparse
import fnmatch
import json
import os
import re
import subprocess
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


# The factory's Forgejo server. A deployment names its own in config.json
# (`forgejo_url`) or the FORGEJO_URL environment variable.
DEFAULT_FORGEJO_URL = "http://127.0.0.1:31877"
FORGEJO_URL_ENV = "FORGEJO_URL"
DEFAULT_TOKEN_SECRET = "FORGEJO_TOKEN"
# Forgejo's default and maximum page size (MAX_RESPONSE_ITEMS) is 50.
PAGE_LIMIT = 50

_REQUEST_RECEIPT = ContextVar("github_request_receipt", default=None)
_QUOTA_HEADERS = {
    "x-ratelimit-resource": "quota_resource",
    "x-ratelimit-remaining": "quota_remaining",
    "x-ratelimit-reset": "quota_reset",
    "retry-after": "retry_after",
}


class ForgejoUnsupported(RuntimeError):
    """An operation the stations used on GitHub that Forgejo's API does not offer."""


class _RejectRedirects(HTTPRedirectHandler):
    """Never follow a redirect: it could carry the token to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise HTTPError(
            req.full_url, code,
            f"Refusing to follow a redirect to {urlsplit(newurl).netloc}",
            headers, fp,
        )


_OPENER = build_opener(_RejectRedirects)


def urlopen(request, timeout):
    return _OPENER.open(request, timeout=timeout)


def forgejo_url(value: str | None = None) -> str:
    """The Forgejo server origin to use, validated: scheme, host and port only."""
    raw = (value or os.environ.get(FORGEJO_URL_ENV) or DEFAULT_FORGEJO_URL).strip()
    parts = urlsplit(raw)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.path.strip("/")
        or parts.query
        or parts.fragment
    ):
        raise ValueError("The Forgejo URL must be a plain http(s)://host[:port] origin")
    return f"{parts.scheme}://{parts.netloc}"


def git_command(token_name: str) -> str:
    """``git``, prefixed with the environment that sends the named secret as a
    Forgejo token header.

    Git reads ``GIT_CONFIG_COUNT``/``GIT_CONFIG_KEY_n``/``GIT_CONFIG_VALUE_n``
    as configuration, so the header reaches git through its environment, not
    its argument list (which any process on the host can read), and is never
    stored in a remote URL or ``.git/config``. The command names the secret,
    which is what makes the agent runtime put its value in that command's
    environment. The developer's own ``_git`` sends its header the same way.
    """
    return (
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader "
        f'GIT_CONFIG_VALUE_0="Authorization: token ${token_name}" git'
    )


def forgejo_tool_instructions(
    repository: str, token_name: str, base_url: str | None = None, *, read_only: bool = False
) -> str:
    """How an agent reaches the factory's Forgejo: gitea-mcp tools, then Git over HTTP.

    One sentence set shared by every station prompt, so the tool names and
    the credential rule cannot drift apart between stations. ``read_only``
    names only the read tools and GET requests, for a station whose script
    publishes every change itself.
    """
    owner, name = repository.split("/", 1)
    server = forgejo_url(base_url)
    if read_only:
        tools = (
            "(`issue_read`, `pull_request_read`, `commit_read`, `get_file_contents`; "
            "read only: never a write tool or method)"
        )
        rest = f"call Forgejo's REST API at `{server}/api/v1`, GET only, with"
        git = f"clone or fetch `{server}/{repository}.git` (never push) and run every "
        network = "`git clone` and `git fetch`"
    else:
        tools = (
            "(`issue_read`, `pull_request_read`, `commit_read`, `get_file_contents`, "
            "`issue_write`, `pull_request_write`, `pull_request_review_write`)"
        )
        rest = f"call Forgejo's REST API at `{server}/api/v1` with"
        git = f"clone or fetch `{server}/{repository}.git` and run every "
        network = "`git clone`, `git fetch` and `git push`"
    return (
        f"{repository} is hosted on the factory's Forgejo at {server}; GitHub is not "
        "used. Use the gitea-mcp "
        f'tools for Forgejo requests, with `owner: "{owner}"` and `repo: "{name}"` '
        f"{tools}. If those tools are not available, {rest} "
        f'`-H "Authorization: token ${token_name}"` instead. For Git over HTTP, '
        f"{git}{network} as `{git_command(token_name)} ...`; never put the token "
        "in a remote URL, `.git/config` or a `git -c` option."
    )


def _operation_category(method: str, path: str, body: dict | None) -> str:
    segments = [segment for segment in urlsplit(path).path.split("/") if segment]
    if len(segments) >= 4 and segments[0] == "repos":
        category = "/".join(segments[:1] + segments[3:4])
    else:
        category = segments[0] if segments else "root"
    return f"rest:{method.upper()}:{category}"


def _quota_fields(headers) -> dict:
    """The receipt's quota keys for the rate-limit headers a response carries."""
    lowered = {str(key).lower(): value for key, value in headers.items()}
    return {
        key: lowered[header]
        for header, key in _QUOTA_HEADERS.items()
        if lowered.get(header) is not None
    }


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def complete_run(status="COMPLETED", error=None):
    """Report this detached entrypoint's terminal state to Automations."""
    url = os.environ.get("AUTOMATION_CALLBACK_URL")
    if not url:
        return
    body = {"status": status, "run_id": os.environ.get("AUTOMATION_RUN_ID", "")}
    if error:
        body["error"] = error
    # A run on OpenHands Cloud or Enterprise is not given a callback key; it
    # authenticates with its API key.
    api_key = os.environ.get("AUTOMATION_CALLBACK_API_KEY") or os.environ.get(
        "OPENHANDS_API_KEY", ""
    )
    request = Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
    )
    with urlopen(request, timeout=30):
        pass


def _record_attempt(context, method, path, body, status_class, headers):
    record = {
        "schema_version": 1,
        "timestamp": _now_iso(),
        "station": context["station"],
        "run_id": context["run_id"],
        # Field name kept for the receipt readers; it is the Forgejo login.
        "github_login": context.get("github_login", "unknown"),
        "operation": _operation_category(method, path, body),
        "response_class": status_class,
    }
    record.update(_quota_fields(headers))
    target = context["receipt"]
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, separators=(",", ":")) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def is_cloud_run() -> bool:
    """Whether this run is on OpenHands Cloud or Enterprise.

    The automation service hands a run the Agent Server URL only on a local
    Agent Canvas; elsewhere the run talks to the OpenHands API instead.
    """
    return bool(os.environ.get("OPENHANDS_CLOUD_API_URL")) and not os.environ.get(
        "AGENT_SERVER_URL"
    )


def _load_cloud_secret(name: str) -> str | None:
    """Read one named secret of this run's sandbox from the OpenHands API."""
    api = os.environ["OPENHANDS_CLOUD_API_URL"].rstrip("/")
    request = Request(
        f"{api}/api/v1/sandboxes/{os.environ['SANDBOX_ID']}/settings/secrets/{name}",
        headers={"X-Session-API-Key": os.environ["SESSION_API_KEY"]},
    )
    try:
        with urlopen(request, timeout=90) as response:
            return response.read().decode().strip()
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def _load_secret(name: str) -> str:
    """Read one named secret from the environment, or from the configured Agent
    Server on a local run and the OpenHands API on a cloud one."""
    value = os.environ.get(name)
    if value:
        return value

    if is_cloud_run():
        value = _load_cloud_secret(name)
    else:
        from openhands.sdk.workspace import RemoteWorkspace

        workspace = RemoteWorkspace(
            host=os.environ["AGENT_SERVER_URL"],
            api_key=os.environ["SESSION_API_KEY"],
            working_dir=os.environ.get("WORKSPACE_BASE", "/workspace"),
        )
        try:
            secret = workspace.get_secrets([name]).get(name)
            value = secret.get_value() if secret else None
        finally:
            workspace.reset_client()
    if not value:
        raise ValueError(f"The Forgejo credential {name} is unavailable")
    return value


def forgejo_request(
    token: str,
    method: str,
    path: str,
    params: dict | None = None,
    body: dict | None = None,
    accept: str = "application/json",
    *,
    base_url: str | None = None,
    raw: bool = False,
) -> tuple:
    """Call one Forgejo API path (``/repos/...``, ``/user``; no ``/api/v1``).

    Returns ``(data, headers)``: parsed JSON (``{}`` for an empty body), or the
    raw bytes when ``raw`` is set. Every attempt is recorded in the station
    run's request receipt when one is active. Redirects are refused.
    """
    context = _REQUEST_RECEIPT.get()
    url = f"{forgejo_url(base_url)}/api/v1{path}"
    if params:
        url = f"{url}{'&' if '?' in url else '?'}{urlencode(params)}"
    headers = {
        "Authorization": f"token {token}",
        "Accept": accept,
        "Content-Type": "application/json",
    }
    data = json.dumps(body).encode() if body is not None else None
    req = Request(url, data=data, headers=headers, method=method)
    response_status = None
    response_headers = {}
    try:
        with urlopen(req, timeout=90) as r:
            response_status = r.status
            response_headers = dict(r.headers)
            payload = r.read()
            if raw:
                result = payload, response_headers
            else:
                result = (json.loads(payload) if payload.strip() else {}), response_headers
    except HTTPError as exc:
        # Read by run_repositories for its failure line.
        exc.forgejo_operation = _operation_category(method, path, body)
        if context:
            _record_attempt(
                context, method, path, body,
                f"{exc.code // 100}xx", exc.headers or {},
            )
        raise
    except Exception:
        if context:
            response_class = (
                f"{response_status // 100}xx"
                if response_status is not None else "no_response"
            )
            _record_attempt(
                context, method, path, body, response_class, response_headers
            )
        raise
    if context:
        if urlsplit(path).path == "/user" and isinstance(result[0], dict):
            context["github_login"] = result[0].get("login", "unknown")
        _record_attempt(
            context, method, path, body,
            f"{response_status // 100}xx", response_headers,
        )
    return result


def github_request(*_args, **_kwargs):
    """Gone: this client speaks Forgejo only.

    Kept as a name so a GitHub-only upstream skill that was not converted
    (github-agents-md-maintainer) still imports, and fails loudly when it
    calls GitHub, instead of sending a GitHub request to Forgejo.
    """
    raise ForgejoUnsupported(
        "github_request is gone: this client speaks Forgejo only; use forgejo_request"
    )


def github_paginate(*_args, **_kwargs):
    """Gone: this client speaks Forgejo only (see ``github_request``)."""
    raise ForgejoUnsupported(
        "github_paginate is gone: this client speaks Forgejo only; use forgejo_paginate"
    )


def _total_count(headers) -> int | None:
    value = {str(key).lower(): value for key, value in (headers or {}).items()}.get(
        "x-total-count"
    )
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _item_key(item):
    if isinstance(item, dict) and item.get("id") is not None:
        return ("id", item["id"])
    return ("json", json.dumps(item, sort_keys=True, default=str))


_TIMELINE_PATH = re.compile(r"^/repos/([^/]+/[^/]+)/issues/(\d+)/timeline/?$")


def _hidden_review_comments(token, repo, number, base_url) -> int:
    """How many inline review comments a pull request's timeline drops.

    Forgejo counts them when it pages the timeline and then leaves them out,
    so a page of nothing but inline comments comes back empty (``null``)
    with more entries after it. A plain issue has none.
    """
    try:
        forgejo_request(token, "GET", f"/repos/{repo}/pulls/{number}", base_url=base_url)
    except HTTPError as exc:
        if exc.code == 404:
            return 0
        raise
    reviews = forgejo_paginate(
        token, f"/repos/{repo}/pulls/{number}/reviews", base_url=base_url
    )
    return sum(int(review.get("comments_count") or 0) for review in reviews)


def forgejo_paginate(
    token: str, path: str, params: dict | None = None, *, base_url: str | None = None
) -> list:
    """Every item of a paginated Forgejo list.

    Forgejo pages with ``page``/``limit`` (at most 50), but its lists do not
    agree on what paging means, so no single signal is trusted:

    - Some lists drop items after paging: the issue timeline drops inline
      review comments, and the reviews list hides other users' pending
      reviews (while still counting them in ``X-Total-Count``). A short page
      is then not the last one.
    - ``X-Total-Count`` is the real total on most lists, but the timeline sets
      it to the length of the page it returned. A total larger than the page
      is believed: paging continues until that many items arrived (or a page
      is empty or adds nothing new), whatever the page length. A total that is
      not larger than the page says nothing.
    - The timeline is paged until a page is empty: past its end it answers
      ``null``. A pull request's timeline also answers ``null`` for a page
      whose entries were all inline review comments, so its empty pages are
      read through until the pages fetched cover the entries seen plus the
      pull request's inline review comments. Other lists without a
      believable total end on a short page.
    - Issue comments ignore paging and return every comment on every page. A
      page longer than ``limit`` is such an answer and is returned whole; a
      page that adds no item already seen ends the loop.
    Items are de-duplicated by ``id`` (or by value when they have none).
    """
    results = []
    seen = set()
    timeline = _TIMELINE_PATH.match(urlsplit(path).path)
    hidden = None
    base_params = dict(params or {})
    base_params.pop("per_page", None)
    base_params["limit"] = PAGE_LIMIT
    for page in range(1, 201):
        base_params["page"] = page
        data, headers = forgejo_request(
            token, "GET", path, params=base_params, base_url=base_url
        )
        if data is None or data == {}:
            data = []
        if not isinstance(data, list):
            raise TypeError("Expected a paginated Forgejo list")
        if not data and timeline:
            if hidden is None:
                hidden = _hidden_review_comments(
                    token, timeline.group(1), timeline.group(2), base_url
                )
            if page * PAGE_LIMIT < len(results) + hidden:
                continue
            return results
        added = 0
        for item in data:
            if item is None:
                # Forgejo emits a literal null for entries it cannot render.
                continue
            key = _item_key(item)
            if key in seen:
                continue
            seen.add(key)
            results.append(item)
            added += 1
        if not data or not added or len(data) > PAGE_LIMIT:
            return results
        total = _total_count(headers)
        if total is not None and total > len(data):
            if len(results) >= total:
                return results
        elif not timeline and len(data) < PAGE_LIMIT:
            return results
    raise RuntimeError("Forgejo pagination exceeded limit")


# ── Shape translation: Forgejo data in the form the stations read ─────────────

# Forgejo review state -> the state name the stations compare against.
_REVIEW_STATES = {
    "APPROVED": "APPROVED",
    "REQUEST_CHANGES": "CHANGES_REQUESTED",
    "COMMENT": "COMMENTED",
    "PENDING": "PENDING",
    "REQUEST_REVIEW": "REVIEW_REQUESTED",
}
# The event a station asks for -> the event Forgejo accepts. Forgejo turns an
# unknown event (GitHub's "APPROVE") into a pending draft review, silently.
_REVIEW_EVENTS = {
    "APPROVE": "APPROVED",
    "APPROVED": "APPROVED",
    "REQUEST_CHANGES": "REQUEST_CHANGES",
    "COMMENT": "COMMENT",
}


def normalize_review(review: dict) -> dict:
    """A Forgejo review with its state named as the stations expect.

    A dismissed review reports ``DISMISSED``, as it did on GitHub; Forgejo
    keeps the original state and sets ``dismissed``. The Forgejo state stays
    in ``forgejo_state``.
    """
    item = dict(review)
    state = (item.get("state") or "").upper()
    item.setdefault("forgejo_state", state)
    item["state"] = (
        "DISMISSED" if item.get("dismissed") else _REVIEW_STATES.get(state, state)
    )
    return item


def review_payload(payload: dict) -> dict:
    """A review submission in Forgejo's form (event names, inline positions).

    GitHub's inline comment ``line`` (with ``side``) becomes Forgejo's
    ``new_position`` (right side) or ``old_position`` (left side).
    """
    body = dict(payload)
    event = (body.get("event") or "COMMENT").upper()
    if event not in _REVIEW_EVENTS:
        raise ValueError(f"Unsupported review event {event!r}")
    body["event"] = _REVIEW_EVENTS[event]
    comments = []
    for comment in body.get("comments") or []:
        item = {"path": comment["path"], "body": comment.get("body", "")}
        line = comment.get("line")
        if (comment.get("side") or "RIGHT").upper() == "LEFT":
            item["old_position"] = int(comment.get("old_position", line) or 0)
            item["new_position"] = 0
        else:
            item["new_position"] = int(comment.get("new_position", line) or 0)
            item["old_position"] = int(comment.get("old_position", 0) or 0)
        comments.append(item)
    if comments:
        body["comments"] = comments
    else:
        body.pop("comments", None)
    return body


def timeline_events(items: list) -> list:
    """Forgejo issue timeline entries as the issue events the stations read.

    ``label`` entries become ``labeled``/``unlabeled`` (Forgejo marks an added
    label with body ``"1"``), ``review_request`` becomes
    ``review_requested``/``review_request_removed``, and ``close``/``reopen``/
    ``merge_pull`` become ``closed``/``reopened``/``merged``. Other entries keep
    their Forgejo type as the event name. ``actor`` is the user who acted.
    """
    events = []
    for order, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        kind = item.get("type") or ""
        event = {
            "id": item.get("id"),
            "created_at": item.get("created_at"),
            # Forgejo truncates these timestamps to seconds. The timeline
            # order is the only way to distinguish entries in the same second.
            "timeline_order": order,
            "actor": item.get("user"),
            "forgejo_type": kind,
        }
        if kind == "label":
            event["event"] = "labeled" if (item.get("body") or "") == "1" else "unlabeled"
            event["label"] = item.get("label") or {}
        elif kind == "review_request":
            event["event"] = (
                "review_request_removed"
                if item.get("removed_assignee") else "review_requested"
            )
            event["requested_reviewer"] = item.get("assignee")
            event["requested_team"] = item.get("assignee_team")
        elif kind in ("close", "reopen", "merge_pull"):
            event["event"] = {
                "close": "closed", "reopen": "reopened", "merge_pull": "merged",
            }[kind]
        else:
            event["event"] = kind
            event["body"] = item.get("body")
            if kind in ("add_dependency", "remove_dependency"):
                # The prerequisite, named even when the reader cannot see it.
                event["dependent_issue"] = item.get("dependent_issue")
        events.append(event)
    return events


def dependency_ref(entry: dict) -> str | None:
    """``owner/repo#N`` for an issue dependency entry, None when it is hidden.

    Forgejo lists a dependency the reader cannot see with number 0, an empty
    title and state, and no repository.
    """
    repository = ((entry or {}).get("repository") or {}).get("full_name")
    number = (entry or {}).get("number")
    if not repository or not number:
        return None
    return f"{repository}#{number}"


_RUN_URL = re.compile(r"^(?P<run>.*/actions/runs/\d+)(?:/|$)")


def actions_run_key(url: str | None) -> str | None:
    """The Actions run a URL points into, as a path (``/owner/repo/actions/runs/7``).

    Forgejo writes an Actions status's ``target_url`` relative
    (``/owner/repo/actions/runs/7/jobs/0``) while a run's ``html_url`` is
    absolute, so only the path identifies the run on both.
    """
    match = _RUN_URL.match(urlsplit(url or "").path)
    return match.group("run") if match else None
# Forgejo commit status -> (check-run status, conclusion).
_STATUS_AS_CHECK = {
    "pending": ("in_progress", None),
    "success": ("completed", "success"),
    "failure": ("completed", "failure"),
    "error": ("completed", "failure"),
    # Forgejo does not count a warning as success for a required check.
    "warning": ("completed", "warning"),
}


def status_as_check_run(status: dict, sha: str) -> dict:
    """One Forgejo commit status in the shape the stations read check runs in.

    The status context is the check name and its creator the reporting
    identity. A status written by Forgejo Actions links to its run, which
    becomes ``check_suite``, so a workflow run that reported statuses can be
    told apart from one that reported nothing.
    """
    state = (status.get("status") or status.get("state") or "").lower()
    run_status, conclusion = _STATUS_AS_CHECK.get(state, ("completed", state or None))
    creator = status.get("creator") or {}
    return {
        "id": status.get("id"),
        "name": status.get("context"),
        "head_sha": sha,
        "status": run_status,
        "conclusion": conclusion,
        "details_url": status.get("target_url"),
        "app": {"slug": creator.get("login"), "id": creator.get("id")},
        "check_suite": {"id": actions_run_key(status.get("target_url"))},
        "started_at": status.get("created_at"),
        "completed_at": status.get("updated_at") if run_status == "completed" else None,
        "output": {"title": status.get("description")},
    }


# Forgejo Actions run status -> (workflow-run status, conclusion).
_RUN_STATES = {
    "success": ("completed", "success"),
    "failure": ("completed", "failure"),
    "cancelled": ("completed", "cancelled"),
    "skipped": ("completed", "skipped"),
    "running": ("in_progress", None),
    "waiting": ("queued", None),
    "blocked": ("queued", None),
    "unknown": ("queued", None),
}


def normalize_workflow_run(run: dict) -> dict:
    """A Forgejo Actions run in the shape the stations read workflow runs in.

    A run that waits for a maintainer's approval (a fork's first run) reports
    the ``action_required`` conclusion the stations already treat as waiting.
    """
    state = (run.get("status") or "").lower()
    status, conclusion = _RUN_STATES.get(state, ("completed", state or None))
    if run.get("need_approval"):
        status, conclusion = "completed", "action_required"
    html_url = run.get("html_url") or ""
    return {
        "id": run.get("id"),
        "name": run.get("workflow_id") or run.get("title"),
        "workflow_id": run.get("workflow_id"),
        "head_sha": run.get("commit_sha"),
        "head_branch": run.get("prettyref"),
        "event": run.get("trigger_event") or run.get("event"),
        "run_number": run.get("index_in_repo"),
        "status": status,
        "conclusion": conclusion,
        "html_url": html_url,
        "check_suite_id": actions_run_key(html_url) or (html_url or None),
        "created_at": run.get("created"),
        "run_started_at": run.get("started"),
    }


# Repository permissions that let a login write. Forgejo names the repository
# owner's permission "owner"; it is read as "admin".
WRITE_PERMISSIONS = frozenset({"admin", "maintain", "write", "owner"})


def trusted_logins(value) -> frozenset:
    """The configured ``trusted_logins`` (a list, or a comma-separated string), lower-cased."""
    if isinstance(value, str):
        value = value.split(",")
    return frozenset(
        str(item).strip().lstrip("@").lower() for item in value or () if str(item).strip()
    )


def _permission(read, repo: str, login: str, trusted) -> str | None:
    if not login:
        return None
    key = login.lower()
    if key == repo.split("/", 1)[0].lower():
        return "admin"
    try:
        data = read(f"/collaborators/{quote(login, safe='')}/permission")
    except HTTPError as exc:
        if exc.code == 403:
            return "write" if key in trusted_logins(trusted) else None
        if exc.code == 404:
            return None
        raise
    permission = str((data or {}).get("permission") or "").strip().lower()
    if permission == "owner":
        return "admin"
    return permission or None


def forgejo_collaborator_permission(
    token: str, repo: str, login: str, trusted=(), *, base_url=None
) -> str | None:
    """A login's permission on ``repo`` in GitHub's role names, or None when unknown.

    Forgejo answers ``owner`` for the repository owner (read as ``admin``),
    and refuses (403) a token without admin on the repository when it asks
    about anyone but itself. Station accounts are not given admin, so a
    refused read falls back to the operator's ``trusted`` logins, which then
    count as ``write``. A refused read is never trust on its own: a login
    that is not listed stays unknown (None), as does one that does not exist.
    """
    return _permission(
        lambda path: forgejo_request(
            token, "GET", f"/repos/{repo}{path}", base_url=base_url
        )[0],
        repo, login, trusted,
    )


def forgejo_issue_events(token: str, repo: str, number, *, base_url=None) -> list:
    """The issue's timeline as issue events (see ``timeline_events``)."""
    return timeline_events(
        forgejo_paginate(
            token, f"/repos/{repo}/issues/{number}/timeline", base_url=base_url
        )
    )


def forgejo_reviews(token: str, repo: str, number, *, base_url=None) -> list:
    """The pull request's reviews (see ``normalize_review``)."""
    return [
        normalize_review(review)
        for review in forgejo_paginate(
            token, f"/repos/{repo}/pulls/{number}/reviews", base_url=base_url
        )
    ]


def forgejo_branch_exists(token: str, repo: str, branch: str, *, base_url=None) -> bool:
    try:
        forgejo_request(
            token, "GET", f"/repos/{repo}/branches/{quote(branch, safe='')}",
            base_url=base_url,
        )
    except HTTPError as exc:
        if exc.code == 404:
            return False
        raise
    return True


def forgejo_archive(token: str, repo: str, sha: str, *, base_url=None) -> bytes:
    """The tree of one commit as .tar.gz bytes (one top-level directory)."""
    data, _ = forgejo_request(
        token, "GET", f"/repos/{repo}/archive/{sha}.tar.gz",
        accept="application/octet-stream", base_url=base_url, raw=True,
    )
    return data


def edit_review_body(*_args, **_kwargs):
    raise ForgejoUnsupported("Forgejo has no API to edit a submitted review's body")


# The reviewer's staging-wait notice, which is not a person's input.
OPERATOR_BLOCKER_MARKER = "<!-- openhands-staging-blocker:v1:"


def _hold_store():
    """The run's key-value store, as ``store(key, method, value=None)``."""
    import agent_conversation

    return lambda key, method, value=None: agent_conversation._kv_request(
        key, method, value
    )


class GitHubRepository:
    """One repository on the factory's Forgejo, as a station sees it."""

    name = "Forgejo automation"

    def __init__(
        self,
        config_path=Path("config.json"),
        *,
        github_token_secret,
        repository=None,
        conversation=None,
        dispatcher=None,
    ):
        self.config = json.loads(Path(config_path).read_text())
        self.repository = repository or self.config["repository"]
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repository):
            raise ValueError("repository must be owner/repo")
        if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", github_token_secret):
            raise ValueError(
                "Expected the environment variable containing the Forgejo token"
            )
        self.forgejo_url = forgejo_url(self.config.get("forgejo_url"))
        self.token_name = github_token_secret
        self.token = _load_secret(github_token_secret)
        self.conversation = conversation
        self.conversation_id = str(conversation.id) if conversation else None
        self.dispatcher = dispatcher
        # A cloud run is not given a workspace base; its sandbox has /workspace.
        self.workspace = Path(os.environ.get("WORKSPACE_BASE", "/workspace"))
        self.project = self.workspace
        self.evidence = self.workspace / "evidence"
        self.evidence.mkdir(exist_ok=True)

    @property
    def _base_url(self):
        # An instance built without __init__ (a helper, a test) uses the
        # environment or the default server.
        return self.__dict__.get("forgejo_url")

    @cached_property
    def base_branch(self):
        return self.config.get("base_branch") or self.gh("GET", "")["default_branch"]

    @property
    def clone_url(self):
        """The repository's plain HTTP clone URL, with no credential in it."""
        return f"{forgejo_url(self._base_url)}/{self.repository}.git"

    @property
    def git_command(self):
        """``git`` with the environment that sends this run's token as a header
        (see ``git_command``)."""
        return git_command(self.token_name)

    @property
    def github_instructions(self):
        # A cloud conversation runs in a sandbox of its own, so this run's
        # workspace path means nothing to it.
        where = "your working directory" if is_cloud_run() else self.project
        return (
            forgejo_tool_instructions(self.repository, self.token_name, self._base_url)
            + " Never print the credential value. "
            f"Only {self.repository} is in scope. Work in {where}. "
            "Do not modify the automation bundle or its configuration."
        )

    def gh(self, method, path, body=None):
        """Call a path of this repository (``""`` is the repository itself)."""
        return forgejo_request(
            self.token, method, f"/repos/{self.repository}" + path, body=body,
            base_url=self._base_url,
        )[0]

    def api(self, method, path, params=None, body=None):
        """Call a Forgejo endpoint that is not scoped to one repository."""
        return forgejo_request(
            self.token, method, path, params=params, body=body,
            base_url=self._base_url,
        )[0]

    def prerequisite_comments(self, repository, number):
        """Read every comment on a completed dependency, including cross-repo ones."""
        return forgejo_paginate(
            self.token,
            f"/repos/{repository}/issues/{int(number)}/comments",
            base_url=self._base_url,
        )

    def shell(self, args, cwd=None, timeout=300):
        result = subprocess.run(
            args,
            cwd=cwd or self.project,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
        if result.returncode:
            raise RuntimeError(
                f"{args[0]} failed: {result.stdout[-4000:].replace(self.token, '[REDACTED]')}"
            )
        return result.stdout.strip()

    def comment(self, number, text):
        return self.gh(
            "POST",
            f"/issues/{number}/comments",
            {
                "body": text
                + f"\n\nFactory role: `{self.name}`; conversation: `{self.conversation_id}`."
                + "\n\n_This comment was posted by an AI agent (OpenHands)._"
            },
        )

    def open_issues(self):
        # Forgejo lists pull requests among issues unless asked not to, and
        # gives an issue `"pull_request": null` rather than omitting the key.
        return [
            i for i in self.gh_pages("/issues?state=open&type=issues")
            if not i.get("pull_request")
        ]

    def statuses(self, sha):
        """The latest commit status state of each context on one commit."""
        result = {}
        for item in self._combined_statuses(sha):
            state = item.get("status") or item.get("state")
            if item.get("context") and state:
                result.setdefault(item["context"], state)
        return result

    def status_details(self, sha, context):
        """The latest commit status of one context on ``sha``, or ``{}``."""
        for item in self._combined_statuses(sha):
            if item.get("context") == context:
                return {
                    "state": item.get("status") or item.get("state"),
                    "description": item.get("description"),
                    "target_url": item.get("target_url"),
                }
        return {}

    def _combined_statuses(self, sha):
        # The combined status holds the latest status of each context; the
        # plain status list holds every status, oldest first.
        # Its body's ``total_count`` is the length of the page, not the total,
        # so only a short page ends the list.
        statuses = []
        for page in range(1, 101):
            data = self.gh(
                "GET", f"/commits/{sha}/status?limit={PAGE_LIMIT}&page={page}"
            )
            batch = (data or {}).get("statuses") or []
            statuses.extend(batch)
            if len(batch) < PAGE_LIMIT:
                return statuses
        raise RuntimeError("Forgejo commit-status pagination exceeded limit")

    def check_runs(self, sha):
        """Every check reported for one commit, from its Forgejo commit statuses.

        Forgejo has no check runs: CI, Forgejo Actions included, reports
        commit statuses. Each context's latest status is returned as one
        check-run record (see ``status_as_check_run``).
        """
        return [status_as_check_run(item, sha) for item in self._combined_statuses(sha)]

    def required_check_contexts(self, number, pr=None):
        """The status contexts the pull request's base branch protection requires.

        Read from ``GET /branches/{base}``, which any collaborator may read
        (listing branch protections needs repository admin). A context may be
        a glob pattern: each is expanded to the head's matching contexts, and
        a pattern nothing on the head matches is returned as itself, so the
        caller sees it as expected but missing. A caller that already read the
        pull request passes it as ``pr`` to save the read.
        """
        if pr is None or not (pr.get("base") or {}).get("ref"):
            pr = self.gh("GET", f"/pulls/{number}")
        branch = self.gh("GET", f"/branches/{quote(pr['base']['ref'], safe='')}")
        if not branch.get("enable_status_check"):
            return []
        patterns = [p for p in branch.get("status_check_contexts") or [] if p]
        present = list(self.statuses(pr["head"]["sha"])) if patterns else []
        required = {}
        for pattern in patterns:
            matches = [name for name in present if fnmatch.fnmatchcase(name, pattern)]
            for name in matches or [pattern]:
                if name not in required:
                    required[name] = pattern
        # Each context keeps the protection pattern it came from, so a caller
        # that sets some contexts aside can tell a glob that may still match
        # a context not yet reported.
        return [
            {"name": name, "kind": "StatusContext", "pattern": pattern}
            for name, pattern in required.items()
        ]

    def workflow_runs(self, sha):
        """Every Forgejo Actions run for one commit SHA (see ``normalize_workflow_run``).

        A workflow whose jobs never started reports no commit status, so the
        gate reads the runs themselves too. The endpoint answers with an
        object, so it paginates by its total count.

        A repository with Actions turned off has no runs, and Forgejo answers
        the endpoint with 404 (the factory's own repositories keep Actions off
        and run their checks in the acceptance station instead). That 404 is
        no runs only on the first page and only when the repository itself
        reads back with ``has_actions`` false; a missing repository, or a 404
        while Actions are on, still raises.
        """
        runs = []
        for page in range(1, 101):
            try:
                data = self.gh(
                    "GET", f"/actions/runs?head_sha={sha}&limit={PAGE_LIMIT}&page={page}"
                )
            except HTTPError as exc:
                if (
                    exc.code != 404
                    or page != 1
                    or self.gh("GET", "").get("has_actions") is not False
                ):
                    raise
                return []
            batch = data.get("workflow_runs") or []
            runs.extend(normalize_workflow_run(run) for run in batch)
            if len(runs) >= int(data.get("total_count") or 0) or not batch:
                return runs
        raise RuntimeError("Forgejo workflow-run pagination exceeded limit")

    def issue_events(self, number):
        """The issue or pull request's timeline as issue events."""
        return timeline_events(self.gh_pages(f"/issues/{number}/timeline"))

    def reviews(self, number):
        """The pull request's reviews, states named as the stations expect."""
        return [normalize_review(r) for r in self.gh_pages(f"/pulls/{number}/reviews")]

    def review_comments(self, number):
        """The pull request's inline review comments, threaded as GitHub does.

        Forgejo has no ``/pulls/N/comments``; it lists inline comments per
        review and links no reply to its root. A thread is the comments on one
        path and line, the earliest is its root, and every later comment gets
        that root's id as ``in_reply_to_id``. A failed read raises."""
        comments = []
        for review in self.gh_pages(f"/pulls/{number}/reviews"):
            if not review.get("comments_count"):
                continue
            comments.extend(
                self.gh_pages(f"/pulls/{number}/reviews/{review['id']}/comments")
            )
        roots = {}
        threaded = []
        for c in sorted(comments, key=lambda c: int(c.get("id") or 0)):
            where = (c.get("path"), c.get("position") or c.get("original_position"))
            item = dict(c)
            root = roots.setdefault(where, c.get("id"))
            item["in_reply_to_id"] = None if root == c.get("id") else root
            threaded.append(item)
        return threaded

    def submit_review(self, number, payload):
        """Submit a review; GitHub event names are accepted and translated."""
        return normalize_review(
            self.gh("POST", f"/pulls/{number}/reviews", review_payload(payload))
        )

    def edit_review_body(self, number, review_id, body):
        raise ForgejoUnsupported("Forgejo has no API to edit a submitted review's body")

    def resolve_review_thread(self, *_args, **_kwargs):
        raise ForgejoUnsupported(
            "Forgejo has no API to resolve a review thread; a reviewer comment "
            "counts as answered when the author replied after it (see the "
            "Forgejo migration plan)"
        )

    def collaborator_permission(self, login):
        """A login's permission on this repository (see ``forgejo_collaborator_permission``).

        Cached per run. The fallback for a refused read is the config's
        ``trusted_logins``.
        """
        cache = self.__dict__.setdefault("_collaborator_permissions", {})
        key = (login or "").lower()
        if key not in cache:
            cache[key] = _permission(
                lambda path: self.gh("GET", path),
                self.repository, login,
                (getattr(self, "config", None) or {}).get("trusted_logins") or (),
            )
        return cache[key]

    def has_write(self, login):
        return self.collaborator_permission(login) in WRITE_PERMISSIONS

    def label_ids(self, include_organisation=False):
        """Label name -> ids for this repository (and its organisation's, if asked)."""
        cache = self.__dict__.setdefault("_label_ids", {})
        if "repository" not in cache:
            found = {}
            for label in self.gh_pages("/labels"):
                found.setdefault(label["name"], []).append(label["id"])
            cache["repository"] = found
        if include_organisation and "organisation" not in cache:
            found = {}
            owner = self.repository.split("/", 1)[0]
            try:
                labels = forgejo_paginate(
                    self.token, f"/orgs/{quote(owner, safe='')}/labels",
                    base_url=self._base_url,
                )
            except HTTPError as exc:
                if exc.code != 404:
                    raise
                labels = []
            for label in labels:
                found.setdefault(label["name"], []).append(label["id"])
            cache["organisation"] = found
        merged = {name: list(ids) for name, ids in cache["repository"].items()}
        for name, ids in cache.get("organisation", {}).items():
            merged.setdefault(name, []).extend(ids)
        return merged

    def label_id(self, name):
        """The one label id with this name; a missing or duplicated name is an error.

        Forgejo allows two labels with one name and adds both when asked by
        name, so labels are always written by id. Organisation labels are read
        only when the repository has no label of that name.
        """
        ids = self.label_ids().get(name) or []
        if not ids:
            ids = self.label_ids(include_organisation=True).get(name) or []
        if len(ids) != 1:
            raise ValueError(
                f"Label {name!r} "
                + ("does not exist" if not ids else "is ambiguous")
                + f" on {self.repository}"
            )
        return ids[0]

    def add_labels(self, number, names):
        return self.gh(
            "POST", f"/issues/{number}/labels",
            {"labels": [self.label_id(name) for name in names]},
        )

    def remove_label(self, number, name):
        """Remove one label; an organisation label is removed by name.

        Forgejo removes by id only the repository's own labels and answers 422
        for an organisation label's id, which its name removes.
        """
        try:
            return self.gh("DELETE", f"/issues/{number}/labels/{self.label_id(name)}")
        except HTTPError as exc:
            if exc.code != 422:
                raise
        return self.gh("DELETE", f"/issues/{number}/labels/{quote(name, safe='')}")

    def branch_head(self, branch):
        """The head commit SHA of a branch, or None when it does not exist."""
        try:
            return self.gh("GET", f"/branches/{quote(branch, safe='')}")["commit"]["id"]
        except HTTPError as exc:
            if exc.code == 404:
                return None
            raise

    def compare(self, base, head):
        """How ``head`` relates to ``base``, as GitHub's compare status and counts.

        Forgejo's compare reports only the commits ``head`` has that ``base``
        lacks, so the other direction is a second call.
        """
        ahead = int(self.gh("GET", f"/compare/{base}...{head}").get("total_commits") or 0)
        behind = int(self.gh("GET", f"/compare/{head}...{base}").get("total_commits") or 0)
        if ahead and behind:
            status = "diverged"
        elif ahead:
            status = "ahead"
        elif behind:
            status = "behind"
        else:
            status = "identical"
        return {"status": status, "ahead_by": ahead, "behind_by": behind}

    def merge_pull(self, number, sha, method="squash"):
        """Merge a pull request only while its head is still ``sha``.

        Forgejo refuses with 409 when the head moved and 405 when the branch
        protection is not satisfied; both raise ``HTTPError``.
        """
        self.gh("POST", f"/pulls/{number}/merge", {"Do": method, "head_commit_id": sha})
        merged = self.gh("GET", f"/pulls/{number}")
        return {"merged": bool(merged.get("merged")), "sha": merged.get("merge_commit_sha")}

    def update_pull_branch(self, number, sha, style="merge"):
        """Bring the base branch into a pull request whose head is still ``sha``.

        Forgejo's update takes no expected head, so the head is checked first
        and a head that moved is left alone.
        """
        # The head can still move between this read and the update; the
        # update then merges the base into that newer head, which is tested
        # and reviewed again like any new head, so nothing unreviewed merges.
        if self.gh("GET", f"/pulls/{number}")["head"]["sha"] != sha:
            return {"updated": False, "reason": "head moved"}
        self.gh("POST", f"/pulls/{number}/update?style={style}")
        return {"updated": True}

    def search_issues(self, **params):
        """Forgejo's cross-repository issue search (``/repos/issues/search``)."""
        return forgejo_paginate(
            self.token, "/repos/issues/search", params=params, base_url=self._base_url
        )

    def prerequisites(self, issue):
        """The issue's Forgejo dependencies: what it is blocked by, every page.

        ``issue`` is an issue of this repository (its dict or its number).
        Each entry is Forgejo's issue object for the prerequisite, in any
        repository. An entry the token cannot see has number 0, no state and
        no repository (see ``dependency_ref``). Issue text is never read.
        """
        number = issue["number"] if isinstance(issue, dict) else int(issue)
        # Paged by hand: every entry the token cannot see has the same empty
        # shape (id 0), so the shared pager's de-duplication would count two
        # of them as one. Forgejo returns 30 by default; ``limit`` and
        # ``page`` work, and a page shorter than the limit is the last.
        entries = []
        for page in range(1, 201):
            data = self.gh(
                "GET", f"/issues/{number}/dependencies?limit={PAGE_LIMIT}&page={page}"
            ) or []
            if not isinstance(data, list):
                raise TypeError("Expected Forgejo's dependency list")
            entries.extend(entry for entry in data if isinstance(entry, dict))
            if len(data) < PAGE_LIMIT:
                return entries
        raise RuntimeError("Forgejo dependency pagination exceeded limit")

    def dependencies_complete(self, issue):
        """Whether no prerequisite still blocks the issue.

        A prerequisite is complete when it is closed, issue or pull request,
        merged or not (Forgejo records no close reason). An entry this token
        cannot read counts as open, as a station that cannot see what an
        issue waits for must not start it.
        """
        return all(
            dependency_ref(entry) is not None and entry.get("state") == "closed"
            for entry in self.prerequisites(issue)
        )

    def resolve_reference(self, reference):
        """``(owner/repo, number)`` for ``N``, ``#N`` or ``owner/repo#N``."""
        text = str(reference).strip()
        match = re.fullmatch(r"(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#|#)?(\d+)", text)
        if not match:
            raise ValueError(f"Not an issue reference: {reference!r}")
        number = int(match.group(2))
        if number <= 0:
            raise ValueError(f"Not an issue reference: {reference!r}")
        return (match.group(1) or self.repository), number

    def add_prerequisites(self, issue, references):
        """Add the open prerequisites ``references`` names that the issue lacks.

        Every reference is resolved and read before anything is written: the
        issue itself, a prerequisite this token cannot read and a malformed
        reference raise ``ValueError`` and nothing is added. A closed
        prerequisite blocks nothing and is not written. The current list is
        read first, because Forgejo answers 500 to a duplicate. Nothing is
        ever removed. Returns the references written, as ``owner/repo#N``.
        """
        number = issue["number"] if isinstance(issue, dict) else int(issue)
        wanted = []
        for reference in references:
            repository, index = self.resolve_reference(reference)
            if (repository.casefold(), index) == (self.repository.casefold(), number):
                raise ValueError(f"An issue cannot wait for itself: {reference!r}")
            try:
                target = self.api("GET", f"/repos/{repository}/issues/{index}")
            except HTTPError as exc:
                if exc.code == 404:
                    raise ValueError(
                        f"Prerequisite {repository}#{index} cannot be read"
                    ) from exc
                raise
            full = ((target.get("repository") or {}).get("full_name")) or repository
            wanted.append((full, index, target.get("state")))
        present = {
            ref.casefold()
            for ref in (dependency_ref(e) for e in self.prerequisites(number))
            if ref
        }
        written = []
        for repository, index, state in wanted:
            ref = f"{repository}#{index}"
            if state != "open" or ref.casefold() in present:
                continue
            owner, name = repository.split("/", 1)
            self.gh(
                "POST",
                f"/issues/{number}/dependencies",
                {"owner": owner, "repo": name, "index": index},
            )
            present.add(ref.casefold())
            written.append(ref)
        return written

    def factory_logins(self):
        """Lower-cased logins that count as factory accounts, never as a person.

        This station's own login, the configured ``trigger_reviewer`` and the
        configured ``factory_accounts`` (a list, or a comma-separated string).
        """
        config = getattr(self, "config", None) or {}
        logins = set(trusted_logins(config.get("factory_accounts") or ()))
        logins |= trusted_logins([config.get("trigger_reviewer") or ""])
        logins.add((self.api("GET", "/user").get("login") or "").lower())
        logins.discard("")
        return logins

    def operator_hold(self, pr, issue_number, role, issue=None):
        """Whether a pull request waits on a person (``needs-operator``).

        Returns None when neither the pull request nor its issue carries the
        label, so the normal rules apply. Otherwise a dict: ``parked`` is True
        while no person has acted since the label was last added, or while the
        newest person input was already given its one run by ``role``
        (``consume`` records that). A person's input is a comment on the pull
        request or its issue by an account that is not a factory account; the
        reviewer's staging-wait notice never counts.
        """
        config = getattr(self, "config", None) or {}
        label = config.get("operator_label", "needs-operator")
        def labelled(item):
            return label in {entry["name"] for entry in item.get("labels", [])}

        def read_issue():
            try:
                return self.gh("GET", f"/issues/{issue_number}")
            except HTTPError as exc:
                if exc.code != 404:
                    raise
                return {}  # the branch names no issue

        if issue_number and issue is None and not labelled(pr):
            issue = read_issue()
        if not (labelled(pr) or (issue and labelled(issue))):
            return None
        items = {pr["number"]: pr}
        if issue_number:
            items[issue_number] = issue or read_issue()
        trigger = (config.get("trigger_label") or "").lower()
        events = {number: self.issue_events(number) for number in items}
        additions = []
        for number in items:
            for event in events[number]:
                if (
                    event.get("event") == "labeled"
                    and (event.get("label") or {}).get("name") == label
                ):
                    additions.append((
                        event.get("created_at") or "",
                        number,
                        int(event.get("timeline_order", -1)),
                    ))
        latest_addition = max((boundary[0] for boundary in additions), default="")
        # Keep the latest addition on each timeline when timestamps tie. If
        # separate timelines tie at second precision, no input on either can
        # prove it followed every addition, so the comparison stays parked.
        added = {}
        for timestamp, number, order in additions:
            if timestamp == latest_addition:
                added[number] = max(added.get(number, -1), order)
        boundary = [(latest_addition, number, order) for number, order in added.items()]
        factory = self.factory_logins()
        newest = None
        # A person re-applying the station's trigger label is the retry the
        # station's own notices ask for, so it counts as input like a comment.
        for number in items:
            for event in events[number]:
                login = ((event.get("actor") or {}).get("login") or "").lower()
                if (
                    event.get("event") == "labeled"
                    and trigger
                    and ((event.get("label") or {}).get("name") or "").lower() == trigger
                    and login
                    and login not in factory
                    and self._operator_input_after(
                        event, number, boundary, event.get("timeline_order")
                    )
                    and event.get("id") is not None
                ):
                    stamp = (
                        event["created_at"], number,
                        int(event.get("timeline_order", event["id"])),
                        int(event["id"]), "label",
                    )
                    if newest is None or stamp > newest:
                        newest = stamp
        comment_orders = {
            number: {
                int(event["id"]): int(event.get("timeline_order", -1))
                for event in events[number]
                if event.get("event") == "comment" and event.get("id") is not None
            }
            for number in items
        }
        for number in items:
            for comment in self.gh_pages(f"/issues/{number}/comments"):
                login = ((comment.get("user") or {}).get("login") or "").lower()
                if (
                    login in factory
                    or OPERATOR_BLOCKER_MARKER in (comment.get("body") or "")
                    or not self._operator_input_after(
                        comment, number, boundary,
                        comment_orders[number].get(int(comment["id"])),
                    )
                ):
                    continue
                stamp = (
                    comment.get("created_at") or "", number,
                    comment_orders[number].get(int(comment["id"]), int(comment["id"])),
                    int(comment["id"]), "comment",
                )
                if newest is None or stamp > newest:
                    newest = stamp
        if newest is None:
            return {"parked": True, "input": None, "consume": lambda: None}
        # Ids of comments and of timeline events are separate sequences, so the
        # marker names the kind of input.
        person_input = f"{newest[3]}:{newest[1]}:{newest[2]}"
        # A KV key is one URL path segment. A Forgejo repository name has
        # one slash and neither component can contain a colon.
        repo_key = self.repository.replace("/", ":")
        key = f"operator-hold:{role}:{repo_key}:{pr['number']}"
        store = _hold_store()
        seen = (store(key, "GET") or {}).get("input")
        return {
            "parked": seen == person_input,
            "input": person_input,
            "consume": lambda: store(key, "PUT", {"input": person_input}),
        }

    @staticmethod
    def _operator_input_after(item, number, boundaries, timeline_order=None):
        """Compare an input with the hold label, including equal-second events.

        Forgejo timestamps have one-second precision. Within one issue/PR, its
        timeline order is authoritative; across separate timelines an equal
        timestamp remains eligible so an immediate reply is not lost.
        """
        if not boundaries:
            return True
        timestamp = item.get("created_at") or ""
        latest_addition = boundaries[0][0]
        if timestamp != latest_addition:
            return timestamp > latest_addition
        if len(boundaries) != 1 or number != boundaries[0][1]:
            return False
        if timeline_order is None:
            return False
        return timeline_order > boundaries[0][2]

    def report_operator_hold(self, pr, hold, role):
        print(
            json.dumps({
                "repository": self.repository,
                "pr": pr["number"],
                "head_sha": pr["head"]["sha"],
                "disposition": f"{role}-operator-hold",
                "input": hold["input"],
            }),
            flush=True,
        )

    def gh_pages(self, endpoint):
        split = urlsplit(endpoint)
        return forgejo_paginate(
            self.token,
            f"/repos/{self.repository}" + split.path,
            params=dict(parse_qsl(split.query)),
            base_url=self._base_url,
        )


def run_repositories(
    automation_type, conversation=None, dispatcher=None, after_repositories=None
):
    parser = argparse.ArgumentParser(description=automation_type.__doc__)
    parser.add_argument("--github-token-secret")
    args = parser.parse_args()
    config = json.loads(Path("config.json").read_text())
    token_name = args.github_token_secret or config.get(
        "github_token_secret", DEFAULT_TOKEN_SECRET
    )
    # An empty list is a station with no repositories yet (a Forgejo stack before its first
    # switch): the run visits none and completes. Only a config without "repos" uses "repository".
    repositories = config.get("repos")
    if repositories is None:  # absent or null: the one "repository"
        repositories = [config["repository"]]
    elif not isinstance(repositories, list):
        raise ValueError(f"config.json repos must be a list, not {type(repositories).__name__}")
    failures = []
    run_id = os.environ.get("AUTOMATION_RUN_ID") or (
        str(conversation.id) if conversation else str(uuid.uuid4())
    )
    station = getattr(automation_type, "name", automation_type.__name__)
    receipt_dir = Path(
        os.environ.get("GITHUB_API_RECEIPT_DIR", "evidence/github-api-requests")
    )
    safe_station = re.sub(r"[^A-Za-z0-9_.-]", "_", station)
    safe_run_id = re.sub(r"[^A-Za-z0-9_.-]", "_", run_id)
    context = {
        "station": station,
        "run_id": safe_run_id,
        "receipt": receipt_dir / f"{safe_station}-{safe_run_id}.jsonl",
        "github_login": "unknown",
    }
    # A station with no conversation and no dispatcher never leaves the SDK's
    # RemoteWorkspace, so nothing else tells Automations that the run is over.
    report = conversation is None and dispatcher is None
    print(json.dumps({"event": "run_start", "station": station, "run_id": run_id,
                      "timestamp": _now_iso()}), flush=True)

    def finish(outcome, error=None):
        print(json.dumps({"event": "run_end", "station": station, "run_id": run_id,
                          "timestamp": _now_iso(), "outcome": outcome}), flush=True)
        if report:
            complete_run(outcome, error)

    try:
        post_scan_error = None
        token_context = _REQUEST_RECEIPT.set(context)
        try:
            for repository in repositories:
                options = dict(
                    github_token_secret=token_name,
                    repository=repository,
                    conversation=conversation,
                )
                if dispatcher is not None:
                    options["dispatcher"] = dispatcher
                try:
                    automation = automation_type(**options)
                    if (
                        context["github_login"] == "unknown"
                        and getattr(automation, "token", None)
                    ):
                        forgejo_request(
                            automation.token, "GET", "/user",
                            base_url=getattr(automation, "forgejo_url", None)
                            or config.get("forgejo_url"),
                        )
                    automation.run()
                except Exception as exc:  # noqa: BLE001 - one repository must not block others
                    failures.append(repository)
                    line = {"repository": repository, "error": type(exc).__name__}
                    if isinstance(exc, HTTPError):
                        line["status"] = exc.code
                        operation = getattr(exc, "forgejo_operation", None)
                        if operation:
                            line["operation"] = operation
                        line.update(_quota_fields(exc.headers or {}))
                    print(json.dumps(line), flush=True)
            if after_repositories is not None:
                try:
                    after_repositories()
                except Exception as exc:  # noqa: BLE001 - surface after preserving run failures
                    post_scan_error = exc
        finally:
            _REQUEST_RECEIPT.reset(token_context)
        if failures:
            raise RuntimeError("Automation failed for: " + ", ".join(failures))
        if post_scan_error is not None:
            raise post_scan_error
    except BaseException as exc:
        try:
            finish("FAILED", str(exc))
        except Exception:  # noqa: BLE001 - the run's own error is the one to surface
            pass
        raise
    finish("COMPLETED")
    return str(conversation.id) if conversation else None
