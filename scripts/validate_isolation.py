#!/usr/bin/env python3
"""Validate developer checkout isolation against a staging Agent Server.

This is an operator tool, not part of the shipped bundle. It runs the
repaired `github-issue-to-pr` bundle against a disposable staging Agent
Server with a throwaway GitHub repository, then checks the acceptance
properties:

1. every ready issue's scan receipt is `created`, and no scan reports a
   delivery failure - a scan that prints `Failed to submit ...` or exits
   non-zero is a failure here, never a pass;
2. each receipt's conversation exists on the Agent Server and works in a
   working directory of its own under `<run>/conversations/<uuid>`, never
   the run workspace or the bundle directory;
3. the instruction actually delivered to each conversation keeps Git in a
   `repo/` subdirectory, never the working-directory root;
4. every first-turn conversation reaches a *successful* terminal state
   (`finished`); `error` or `paused` is a failure, and the validator waits
   for completion before recording any baseline;
5. each conversation's working directory holds a real `repo/` checkout
   with a valid branch and HEAD, and the sentinel file the operator staged
   into the throwaway repository is present in it - a missing, deleted, or
   empty checkout is a failure;
6. the second scan uses a *changed* delivery key, so the dispatcher must
   send a genuine new turn (`resumed` or `retried`); `deduplicated` or
   `in_progress` receipts are not proof of resume and are rejected. After
   the resumed turn finishes, the conversation must have retained the *same*
   working directory it started in (a fresh clone or a shared workspace under
   a new path is rejected) and the `repo/` checkout must survive on the same
   branch with the sentinel still present. The HEAD may advance, because the
   resumed repair turn is told to address review findings and push revisions,
   so a new commit is legitimate.
7. every conversation and KV key the run starts is registered before any
   check that can fail, so a partial scan failure, a timeout, or an exception
   still leaves every started resource on record for cleanup. Remote work is
   confirmed stopped before a workspace is deleted; if cleanup cannot be
   confirmed, the run fails with the recoverable identifiers instead of
   claiming success. The run workspace outlives `_run_validation`: `main()`
   owns its lifetime and removes it only after remote work is confirmed
   stopped. A workspace that cannot be confirmed stopped is genuinely
   retained on disk and reported as such; the validator never claims
   preservation of a directory that is already gone.

A receipt is only accepted when it is present, well-formed, and reports a
successful disposition. Failed, missing, or skipped receipts are errors.
The script never declares success from an empty scan.

Isolation and run identity
--------------------------
The validator requires the operator to supply an isolated KV endpoint
(`--automation-api-url` + `--kv-token`) and gives every validation run a
unique run identity (UUID automation_id, unique staging repository). It
refuses to run when the KV endpoint is the production one, and it deletes
every KV key it created and every conversation it started (unless
`--keep-conversations`). It must never be pointed at the deployment that
holds the incident evidence. See `.pr/staging.md` for the complete
prerequisites and procedure.

Usage (staging only - never against a deployment holding real evidence):

    python3 scripts/validate_isolation.py \
        --agent-server-url http://127.0.0.1:18081 \
        --session-api-key "$SESSION_API_KEY" \
        --automation-api-url "$AUTOMATION_API_URL" \
        --kv-token "$AUTOMATION_KV_TOKEN" \
        --github-token-secret STAGING_GITHUB_TOKEN \
        --repository owner/throwaway \
        --trigger-label openhands-staging

Exit code 0 means every property held; every other exit code is a failure
with a FAIL line. The script never prints a credential value.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BUNDLE_MANIFEST = REPO_ROOT / "automations/catalog/github-issue-to-pr/manifest.json"

# The KV key prefix the dispatcher uses for conversation delivery records.
KV_CONVERSATION_PREFIX = "agent-conversation-"

# Dispositions that mean the dispatcher sent a genuine new turn to an
# existing conversation. `deduplicated` and `in_progress` are NOT proof of
# resume: they mean no new turn ran, so they must fail the resume check.
RESUME_DISPOSITIONS = {"resumed", "retried"}

# Terminal states a first turn must reach. `error` is a failure; anything
# else that is not `finished` keeps the validator waiting until timeout.
SUCCESS_TERMINAL = "finished"

# Execution statuses that mean no agent work is running in a conversation.
# Cleanup may only delete a workspace after the conversation reaches one of
# these; a `running` conversation must keep its workspace until it stops.
STOPPED_STATUSES = {"idle", "paused", "finished", "error", "deleting"}

# Seconds to poll a conversation's execution status while confirming the
# remote work has stopped before the workspace may be deleted.
STOP_CONFIRM_TIMEOUT = 120

# Seconds to wait for a DELETE response to take effect (status stops
# reporting, or the conversation 404s) before declaring cleanup unconfirmed.
DELETE_CONFIRM_TIMEOUT = 60

# Seconds to wait for a KV DELETE to take effect before declaring cleanup
# unconfirmed.
KV_DELETE_CONFIRM_TIMEOUT = 30

# Sentinel file the validator creates in the throwaway repository so the
# checkout can be proven real and preserved across the resume.
SENTINEL_NAME = "isolation-sentinel.txt"


def fail(message: str) -> int:
    print(f"FAIL: {message}", file=sys.stderr)
    return 1


def _load_bundle(tmp: Path) -> Path:
    manifest = json.loads(BUNDLE_MANIFEST.read_text())
    bundle = tmp / "github-issue-to-pr"
    bundle.mkdir(parents=True)
    for filename, source in manifest["setup"]["bundle"]["files"].items():
        (bundle / filename).write_text((REPO_ROOT / source).read_text())
    return bundle


def _agent_request(url: str, key: str, method: str, path: str, body=None):
    request = urllib.request.Request(
        url.rstrip("/") + path,
        method=method,
        headers={"X-Session-API-Key": key, "Content-Type": "application/json"},
        data=json.dumps(body).encode() if body is not None else None,
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return {"_error": exc.code, "_body": exc.read().decode(errors="replace")}


def _kv_request(base_url: str, token: str, key: str, method: str, value=None):
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/v1/kv/{key}",
        method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        data=json.dumps(value).encode() if value is not None else None,
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = json.loads(response.read() or b"{}")
            return body.get("value") if method == "GET" else body
    except urllib.error.HTTPError as exc:
        if method == "GET" and exc.code == 404:
            return None
        return {"_error": exc.code, "_body": exc.read().decode(errors="replace")}


def _event_text(event: dict) -> list[str]:
    """Extract the text blocks of a single conversation event.

    The Agent Server stores an event's content in `llm_message.content`, a
    list of blocks where each `type == "text"` block carries a `text` field.
    A plain string `content` is also accepted, for robustness.
    """
    texts: list[str] = []
    message = event.get("llm_message")
    content = message.get("content") if isinstance(message, dict) else event.get("content")
    if isinstance(content, str):
        if content:
            texts.append(content)
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str) and text:
                    texts.append(text)
            elif isinstance(block, str) and block:
                texts.append(block)
    return texts


def _delivered_user_text(
    args,
    conversation_id: str,
    page_limit: int = 100,
    max_pages: int = 1000,
) -> tuple[str | None, str | None]:
    """Read the user-delivered text of a conversation back from the Agent Server.

    Returns `(text, None)` on success, or `(None, error)` when the Agent
    Server cannot provide the events. The caller must report that error
    instead of treating it as "the instruction is missing".

    Uses the supported search endpoint, `GET /api/conversations/{id}/events/search`:
    it takes no body, supports `source` filtering and `page_id` pagination, and
    returns `{"items": [...], "next_page_id": ...}`. The plain `GET /events`
    endpoint is the *batch* endpoint and requires a JSON body of event IDs
    (the Agent Server answers 422 without one), so it cannot enumerate a
    conversation's events and must not be used for this check.

    Only `source == "user"` events count. A `user`-sourced `MessageEvent` is
    the dispatcher's delivery channel for the first turn, so an agent merely
    repeating the instruction text (as an `agent`- or `environment`-sourced
    event) cannot satisfy the check even though the server-side `source=user`
    filter already excludes them - the per-item check is defense in depth.
    Text is accumulated across every page, so an instruction that does not fit
    on the first page is still found.
    """
    parts: list[str] = []
    page_id: str | None = None
    for _ in range(max_pages):
        params = {"limit": page_limit, "source": "user"}
        if page_id:
            params["page_id"] = page_id
        response = _agent_request(
            args.agent_server_url, args.session_api_key,
            "GET",
            f"/api/conversations/{conversation_id}/events/search?"
            f"{urllib.parse.urlencode(params)}",
        )
        if isinstance(response, dict) and response.get("_error"):
            return None, (
                f"Agent Server event search for conversation {conversation_id} "
                f"returned HTTP {response.get('_error')}"
            )
        if not isinstance(response, dict):
            return None, (
                f"Agent Server event search for conversation {conversation_id} "
                f"returned a non-object response"
            )
        items = response.get("items")
        if not isinstance(items, list):
            return None, (
                f"Agent Server event search for conversation {conversation_id} "
                f"did not return an 'items' list"
            )
        for item in items:
            if isinstance(item, dict) and item.get("source") == "user":
                parts.extend(_event_text(item))
        page_id = response.get("next_page_id")
        if not page_id:
            break
    else:
        return None, (
            f"Agent Server event search for conversation {conversation_id} "
            f"did not finish within {max_pages} pages"
        )
    return "\n".join(parts), None


def _parse_scan_receipts(
    result: subprocess.CompletedProcess, label: str,
) -> tuple[list[dict], list[str]]:
    """Parse a scan's receipts and failure lines WITHOUT rejecting anything.

    Returns (receipts, failures). This never raises or exits: every receipt
    it can parse is returned so the caller can register the conversations
    before deciding the scan is fatal. A mixed success/failure scan (one
    valid `created` receipt followed by a `Failed to submit ...` line) must
    still surface the successful conversation for cleanup, so registration
    cannot depend on the fatal-failure decision being made first.
    """
    receipts: list[dict] = []
    failures: list[str] = []
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("{"):
            try:
                receipts.append(json.loads(stripped))
            except json.JSONDecodeError:
                failures.append(
                    f"the {label} scan printed a malformed receipt: {line!r}"
                )
        elif stripped.startswith("Failed to submit"):
            failures.append(
                f"the {label} scan reported a delivery failure: {stripped}"
            )
    return receipts, failures


def _scan_receipts(result: subprocess.CompletedProcess, label: str) -> list[dict]:
    """Parse a scan's receipts, treating any failure output as fatal.

    The worker prints one JSON receipt per delivery and, when a delivery
    raises, a plain `Failed to submit ...` line while still exiting 0. A
    scan that prints failures, or exits non-zero, must never be accepted:
    that is exactly the false-success case this validator used to have.

    Callers that must register conversations before this can be fatal should
    use `_parse_scan_receipts` first; this wrapper then enforces the fatal
    decision.
    """
    if result.returncode != 0:
        sys.stdout.write(result.stdout)
        sys.stderr.write(result.stderr)
        raise SystemExit(fail(f"the {label} scan exited {result.returncode}"))
    receipts, failures = _parse_scan_receipts(result, label)
    if failures:
        raise SystemExit(fail("; ".join(failures)))
    return receipts


def _register_receipts(
    receipts: list[dict],
    started_conversations: list[str],
    created_kv_keys: list[str],
) -> None:
    """Record every created conversation and its KV key for cleanup.

    Runs before any check that can fail, so a later fatal scan line, a
    non-zero exit, or a timeout still leaves every started conversation and
    KV key registered for cleanup.
    """
    for receipt in receipts:
        if receipt.get("disposition") != "created":
            continue
        conversation_id = receipt.get("conversation_id")
        if not conversation_id or conversation_id in started_conversations:
            continue
        started_conversations.append(conversation_id)
        created_kv_keys.append(f"{KV_CONVERSATION_PREFIX}{conversation_id}")


def _scan_timeout_result(exc: subprocess.TimeoutExpired) -> subprocess.CompletedProcess:
    """Convert a scan `TimeoutExpired` into a CompletedProcess-like result.

    `subprocess.run()` kills the worker when it exceeds its deadline, but the
    worker may have already launched remote conversations before the timeout
    - killing the local subprocess is NOT evidence those conversations
    stopped. The exception carries whatever the worker printed before it was
    killed (`exc.output`/`exc.stderr`), and with `capture_output=True`
    `subprocess.run` leaves that output as **raw bytes** (the text decode is
    only applied to a normally-completed process), with `stderr` possibly
    `None`. Decode both defensively and report a non-zero exit, because a
    timed-out scan never completed: the caller must parse the partial receipts
    (so any created conversation can be registered for cleanup) and treat the
    scan as fatal.
    """

    def _to_text(value) -> str:
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode(errors="replace")
        return str(value)

    return subprocess.CompletedProcess(
        args=getattr(exc, "cmd", ["worker.py"]),
        returncode=124,
        stdout=_to_text(getattr(exc, "output", "")),
        stderr=_to_text(getattr(exc, "stderr", "")),
    )


def _git_info(working_dir: Path) -> dict | None:
    """Read the checkout's branch/HEAD if the conversation created one."""
    repo = working_dir / "repo"
    if not (repo / ".git").exists():
        return None
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True, text=True,
    )
    branch = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True, text=True,
    )
    if head.returncode != 0 or branch.returncode != 0:
        return {"head": None, "branch": None}
    return {
        "head": head.stdout.strip(),
        "branch": branch.stdout.strip(),
    }


def _sentinel_present(working_dir: Path) -> bool:
    return (working_dir / "repo" / SENTINEL_NAME).exists()


def _require_isolated_kv(args) -> str | None:
    """Return an error string when the KV endpoint looks like production."""
    host = urllib.parse.urlsplit(args.automation_api_url).hostname or ""
    production_hints = {"app.all-hands.dev", "api.all-hands.dev", "app.openhands.dev"}
    if host in production_hints:
        return (
            f"the KV endpoint host {host!r} looks like production; this "
            "validator must run against an isolated staging KV store"
        )
    return None


def _github_request(token: str, method: str, path: str, body=None):
    """One GitHub API call for the validation's own staging repository."""
    request = urllib.request.Request(
        f"https://api.github.com{path}",
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
        data=json.dumps(body).encode() if body is not None else None,
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return {"_error": exc.code, "_body": exc.read().decode(errors="replace")}


def _read_github_token(url: str, key: str, secret_name: str) -> str | None:
    """Read the staging GitHub token from the Agent Server secret store.

    The endpoint returns the raw secret text, so this reads it as text
    rather than JSON. The token is used only for GitHub API calls against
    the throwaway repository and is never printed.
    """
    request = urllib.request.Request(
        url.rstrip("/") + f"/api/settings/secrets/{secret_name}",
        headers={"X-Session-API-Key": key},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read().decode().strip()
    except urllib.error.HTTPError:
        return None


def _bump_issues(token: str, repository: str, label: str) -> list[int]:
    """Comment on each labelled open issue to change its delivery key.

    The dispatcher keys a delivery on the issue's `updated_at`, so a new
    comment makes the second scan see a changed delivery and send a genuine
    new turn instead of deduplicating. Returns the bumped issue numbers.
    """
    listing = _github_request(token, "GET", f"/repos/{repository}/issues?state=open")
    if isinstance(listing, dict):
        return []
    bumped = []
    for issue in listing:
        if "pull_request" in issue:
            continue
        if label not in {item["name"] for item in issue.get("labels", [])}:
            continue
        result = _github_request(
            token, "POST", f"/repos/{repository}/issues/{issue['number']}/comments",
            {"body": f"staging isolation validation resume trigger {time.time_ns()}"},
        )
        if "_error" not in result:
            bumped.append(issue["number"])
    return bumped


def _mark_prs_review_failed(token: str, repository: str) -> list[int]:
    """Give each open PR's head a failing review status.

    The worker only resumes a conversation for an issue that already has an
    open PR when that PR's head carries a `software-factory/review` status of
    `failure` or `error` (the repair-review path). A staging first turn that
    successfully opens a PR would otherwise leave the issue ineligible for the
    second scan, so no genuine resume receipt is produced and the validator
    would fail for the wrong reason. Posting a failing review status on each
    open PR head makes those issues eligible without touching the bundle.
    Returns the PR numbers made eligible.
    """
    prs = _github_request(token, "GET", f"/repos/{repository}/pulls?state=open")
    if isinstance(prs, dict):
        return []
    marked = []
    for pr in prs:
        head = (pr.get("head") or {}).get("sha")
        if not head:
            continue
        result = _github_request(
            token, "POST", f"/repos/{repository}/statuses/{head}",
            {
                "state": "failure",
                "context": "software-factory/review",
                "description": "staging isolation validation resume trigger",
            },
        )
        if "_error" not in result:
            marked.append(pr["number"])
    return marked


def _wait_terminal(
    url: str, key: str, conversation_ids: list[str], timeout: int,
    want: str = SUCCESS_TERMINAL,
) -> tuple[dict[str, str], str | None]:
    """Poll conversations until each reaches a terminal state.

    Returns (statuses, error). `statuses` maps id -> execution_status.
    `error` is set when a conversation reached `error`/`paused` (a
    terminal-but-not-successful state) or the timeout elapsed.
    """
    statuses: dict[str, str] = {}
    pending = set(conversation_ids)
    deadline = time.time() + timeout
    while time.time() < deadline and pending:
        for cid in list(pending):
            info = _agent_request(url, key, "GET", f"/api/conversations/{cid}")
            if "_error" in info:
                return statuses, f"conversation {cid} is unreachable (HTTP {info['_error']})"
            status = info.get("execution_status") or ""
            statuses[cid] = status
            if status in ("error", "paused"):
                return statuses, f"conversation {cid} ended in terminal state {status!r}"
            if status == "finished":
                pending.discard(cid)
        if pending:
            time.sleep(5)
    if pending:
        return statuses, (
            f"{len(pending)}/{len(conversation_ids)} conversation(s) did not "
            f"reach {want!r} within {timeout}s: {sorted(pending)}"
        )
    return statuses, None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent-server-url", required=True)
    parser.add_argument("--session-api-key", required=True)
    parser.add_argument("--automation-api-url", required=True,
                        help="isolated KV endpoint (never production)")
    parser.add_argument("--kv-token", required=True,
                        help="KV bearer token for the isolated endpoint")
    parser.add_argument("--github-token-secret", required=True)
    parser.add_argument("--repository", required=True,
                        help="throwaway owner/repo used only for this validation")
    parser.add_argument("--trigger-label", default="openhands-staging")
    parser.add_argument("--issues", type=int, default=3,
                        help="number of labelled staging issues to create")
    parser.add_argument("--workspace-base", default=None,
                        help="run workspace root for the first scan")
    parser.add_argument("--keep-conversations", action="store_true",
                        help="leave the validation's conversations running")
    parser.add_argument("--first-turn-timeout", type=int, default=900,
                        help="seconds to wait for first turns to finish")
    parser.add_argument("--resume-wait-seconds", type=int, default=900,
                        help="seconds to wait for resumed turns to finish")
    args = parser.parse_args()

    kv_error = _require_isolated_kv(args)
    if kv_error:
        return fail(kv_error)

    # A unique run identity: a fresh automation_id means the uuid5-derived
    # conversation ids and KV keys can never collide with another validation
    # run or with production records.
    automation_id = str(uuid.uuid4())
    # Registered resources survive partial scan failures, timeouts, and
    # exceptions: every successfully created conversation id and KV key is
    # appended the moment it is observed, before any check that can fail.
    started_conversations: list[str] = []
    created_kv_keys: list[str] = []

    # This run workspace is created by main() and deliberately NOT owned by
    # _run_validation: the validator must be able to delete the workspace of
    # a running conversation, so the directory must still exist when
    # _cleanup_registered confirms the remote work has stopped. main()
    # therefore keeps the temporary directory alive for the entire cleanup
    # and only removes it afterwards:
    #   - remote stop confirmed  -> the workspace is deleted here;
    #   - remote stop not confirmed -> the workspace is retained on disk so
    #     the operator can inspect/recover it (and is reported as retained);
    #   - --keep-conversations -> the workspace is retained as well.
    # If the remote work cannot be stopped, this finally block also retains
    # the directory, so the diagnostic can never claim preservation of a
    # directory that was already deleted. A scan that did not complete
    # cleanly (timed out, non-zero exit, or a delivery failure) is retained
    # too, even if no receipt survived in its output, because an incomplete
    # dispatch means completion (and therefore remote stop) cannot be
    # established - a failed dispatch can leave a created conversation
    # behind with no receipt at all.
    tmpdir = tempfile.mkdtemp(prefix="isolation-staging-")
    uncertain_dispatches: list[str] = []
    code = 0
    try:
        code = _run_validation(
            args, automation_id, started_conversations, created_kv_keys,
            Path(tmpdir), uncertain_dispatches,
        )
    finally:
        cleanup_error = _cleanup_registered(
            args, started_conversations, created_kv_keys,
        )
        if cleanup_error:
            # Cleanup could not be fully confirmed. Never claim success in
            # that case: turn a pass into a failure, and a failure into a
            # more complete one. The registered identifiers are printed
            # below so the operator can recover the resources by hand.
            if code == 0:
                code = fail(cleanup_error)
            else:
                print(
                    f"CLEANUP NOT CONFIRMED: {cleanup_error}", file=sys.stderr,
                )
        if args.keep_conversations or cleanup_error:
            print(
                f"RUN WORKSPACE RETAINED (remote work not confirmed stopped "
                f"or --keep-conversations): {tmpdir}", file=sys.stderr,
            )
        elif uncertain_dispatches:
            # A scan did not complete cleanly (timed out, non-zero exit, or a
            # delivery failure). Killing the worker is not evidence the remote
            # work stopped, and a failed dispatch can leave a created
            # conversation behind with no receipt, so the workspace stays on
            # disk for the operator to inspect. This retention is
            # conservative and does not depend on cleanup_error.
            print(
                f"RUN WORKSPACE RETAINED (scan {', '.join(uncertain_dispatches)} "
                f"did not complete cleanly; dispatch completion not "
                f"established): {tmpdir}",
                file=sys.stderr,
            )
        else:
            shutil.rmtree(tmpdir, ignore_errors=True)

    if started_conversations or created_kv_keys:
        print("REGISTERED RESOURCES:", file=sys.stderr)
        for conversation_id in started_conversations:
            print(f"  conversation: {conversation_id}", file=sys.stderr)
        for key in created_kv_keys:
            print(f"  kv key: {key}", file=sys.stderr)
    return code


def _cleanup_registered(
    args,
    started_conversations: list[str],
    created_kv_keys: list[str],
) -> str | None:
    """Delete every conversation and KV record this run created.

    Runs on every exit path, including a failed or timed-out validation, and
    only after `_run_validation` has unwound, so the temporary workspaces are
    gone before the conversations that used them are deleted. A conversation
    that cannot be confirmed stopped keeps its workspace: it is skipped, and
    the failure is reported with the recoverable identifiers instead of
    claiming success. Returns None on full cleanup, otherwise a description
    of what could not be cleaned.
    """
    if args.keep_conversations:
        return None

    problems: list[str] = []

    # Confirm remote work has stopped BEFORE deleting a conversation, so its
    # workspace is never removed under a running agent. A conversation that
    # stays `running` past the deadline keeps its workspace entirely.
    for conversation_id in started_conversations:
        info = _agent_request(
            args.agent_server_url, args.session_api_key,
            "GET", f"/api/conversations/{conversation_id}",
        )
        if "_error" in info and info["_error"] == 404:
            continue
        if "_error" in info:
            problems.append(
                f"conversation {conversation_id} is unreachable "
                f"(HTTP {info['_error']}) and was not deleted"
            )
            continue
        status = info.get("execution_status") or ""
        if status not in STOPPED_STATUSES:
            stopped = _wait_stopped(
                args, conversation_id,
                getattr(args, "stop_confirm_timeout", STOP_CONFIRM_TIMEOUT),
            )
            if not stopped:
                problems.append(
                    f"conversation {conversation_id} is still {status!r}; its "
                    "workspace was preserved"
                )
                continue
        deleted = _agent_request(
            args.agent_server_url, args.session_api_key,
            "DELETE", f"/api/conversations/{conversation_id}",
        )
        if "_error" in deleted and deleted["_error"] != 404:
            problems.append(
                f"deleting conversation {conversation_id} failed "
                f"(HTTP {deleted['_error']})"
            )
        elif not _confirm_deleted(
            args, conversation_id,
            getattr(args, "delete_confirm_timeout", DELETE_CONFIRM_TIMEOUT),
        ):
            problems.append(
                f"conversation {conversation_id} was not confirmed deleted"
            )

    for key in created_kv_keys:
        result = _kv_request(args.automation_api_url, args.kv_token, key, "DELETE")
        if isinstance(result, dict) and "_error" in result and result["_error"] != 404:
            problems.append(f"deleting KV key {key!r} failed (HTTP {result['_error']})")
        elif not _confirm_kv_deleted(args, key):
            problems.append(f"KV key {key!r} was not confirmed deleted")

    if problems:
        return "; ".join(problems)
    return None


def _wait_stopped(args, conversation_id: str, timeout: int) -> bool:
    """Poll until the conversation reports a stopped execution status."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        info = _agent_request(
            args.agent_server_url, args.session_api_key,
            "GET", f"/api/conversations/{conversation_id}",
        )
        if "_error" in info:
            if info["_error"] == 404:
                return True
            return False
        if (info.get("execution_status") or "") in STOPPED_STATUSES:
            return True
        time.sleep(2)
    return False


def _confirm_deleted(args, conversation_id: str, timeout: int) -> bool:
    """Poll until the conversation stops reporting or 404s after DELETE."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        info = _agent_request(
            args.agent_server_url, args.session_api_key,
            "GET", f"/api/conversations/{conversation_id}",
        )
        if "_error" in info and info["_error"] == 404:
            return True
        if "_error" not in info and (info.get("execution_status") or "") in (
            "deleting", "", None,
        ):
            return True
        time.sleep(2)
    return False


def _confirm_kv_deleted(args, key: str) -> bool:
    """Poll until the KV key no longer exists after DELETE."""
    deadline = time.time() + getattr(
        args, "kv_delete_confirm_timeout", KV_DELETE_CONFIRM_TIMEOUT
    )
    while time.time() < deadline:
        value = _kv_request(args.automation_api_url, args.kv_token, key, "GET")
        if value is None:
            return True
        time.sleep(1)
    return False


def _run_validation(
    args,
    automation_id: str,
    started_conversations: list[str],
    created_kv_keys: list[str],
    tmp: Path,
    uncertain_dispatches: list[str],
) -> int:
    """The validation steps; returns 0 on success or a fail() code.

    Resource registration happens as resources are observed, before any
    check that can fail, so a partial scan failure or a timeout still leaves
    every started conversation and KV key on record for cleanup. A scan whose
    worker exceeds its deadline raises `TimeoutExpired`; that exception is
    converted to a partial-result failure rather than propagated, so cleanup
    can still stop the remote work the worker launched before it was killed.

    Any scan that does not complete cleanly - a timeout, a non-zero exit, or
    a `Failed to submit` delivery failure - is recorded in
    `uncertain_dispatches`. A failed dispatch can create a conversation and
    then fail to record it (the KV PUT happens after the conversation starts
    executing), leaving a running conversation with no receipt, so the
    dispatch outcome is genuinely uncertain.

    The run workspace (`tmp`) is owned by the caller (main()): it must
    outlive this function so cleanup can confirm remote work has stopped
    while the workspace still exists on disk, and an unconfirmed stop
    retains a directory that is actually still there. main() also retains the
    workspace whenever `uncertain_dispatches` is non-empty, because an
    incomplete dispatch means completion (and therefore remote stop) cannot
    be established even if no receipt survived in the scan output.
    """
    bundle = _load_bundle(tmp)
    run_root = Path(args.workspace_base or (tmp / "run-1"))
    run_root.mkdir(parents=True, exist_ok=True)

    # Render the bundle config the automation service would ship.
    (tmp / "config.json").write_text(json.dumps({
        "repos": [args.repository],
        "trigger_label": args.trigger_label,
        "branch_prefix": "openhands/issue",
        "github_token_secret": args.github_token_secret,
    }))

    env = dict(os.environ)
    env.update({
        "AGENT_SERVER_URL": args.agent_server_url,
        "SESSION_API_KEY": args.session_api_key,
        "WORKSPACE_BASE": str(run_root),
        "AUTOMATION_API_URL": args.automation_api_url,
        "AUTOMATION_KV_TOKEN": args.kv_token,
        "AUTOMATION_EVENT_PAYLOAD": json.dumps(
            {"automation_id": automation_id}
        ),
    })

    try:
        first = subprocess.run(
            [sys.executable, str(bundle / "worker.py")],
            cwd=tmp, env=env, capture_output=True, text=True, timeout=600,
        )
    except subprocess.TimeoutExpired as exc:
        # The worker was killed, but it may have created remote conversations
        # before the timeout. Recover its partial output as a failed scan
        # (returncode 124) so the created receipts are still registered for
        # cleanup. The failure block below records this as an uncertain
        # dispatch so main() retains the workspace.
        first = _scan_timeout_result(exc)
    # Register every successfully created conversation and its KV key
    # BEFORE any check that can fail. A mixed success/failure scan (a
    # valid `created` receipt followed by a `Failed to submit ...` line)
    # or a non-zero exit still leaves the successful conversations
    # registered for cleanup.
    first_receipts, scan_failures = _parse_scan_receipts(first, "first")
    _register_receipts(
        first_receipts, started_conversations, created_kv_keys,
    )
    if first.returncode != 0 or scan_failures:
        sys.stdout.write(first.stdout)
        sys.stderr.write(first.stderr)
        # An abnormal scan leaves the dispatch outcome incomplete: the worker
        # may have created conversations without a usable receipt - e.g. a
        # created conversation whose KV PUT then failed, or a run that timed
        # out. We cannot enumerate what it launched, so record the scan as an
        # uncertain dispatch: main() retains the workspace, because killing
        # the worker is not evidence the remote work stopped.
        if "first" not in uncertain_dispatches:
            uncertain_dispatches.append("first")
        detail = (
            f"exited {first.returncode}" if first.returncode != 0
            else "; ".join(scan_failures)
        )
        return fail(
            f"the first scan did not complete cleanly ({detail}); any "
            f"conversation it created is kept for cleanup and the workspace is "
            f"retained because dispatch completion cannot be established"
        )

    created = [r for r in first_receipts if r.get("disposition") == "created"]
    if len(created) < args.issues:
        return fail(
            f"expected {args.issues} created receipts, got {len(created)} "
            f"out of {len(first_receipts)} receipts"
        )

    dirs = []
    for receipt in created:
        conversation_id = receipt.get("conversation_id")
        if not conversation_id:
            return fail(f"receipt has no conversation_id: {receipt}")
        info = _agent_request(
            args.agent_server_url, args.session_api_key,
            "GET", f"/api/conversations/{conversation_id}",
        )
        if "_error" in info:
            return fail(
                f"conversation {conversation_id} is not on the Agent Server "
                f"(HTTP {info['_error']})"
            )
        workspace = info.get("workspace") or {}
        working_dir = workspace.get("working_dir") or ""
        dirs.append(working_dir)
        if not working_dir:
            return fail(f"conversation {conversation_id} reports no working directory")
        if working_dir == str(run_root):
            return fail(f"conversation {conversation_id} uses the run workspace")
        if not working_dir.startswith(f"{run_root}/conversations/"):
            return fail(
                f"conversation {conversation_id} is outside the run "
                f"workspace: {working_dir}"
            )

    if len(set(dirs)) != len(dirs):
        return fail("conversations share a working directory")

    # The instruction must keep Git in the repo/ subdirectory. Read it
    # back from the delivered conversation events rather than trusting
    # the bundle source, so the check exercises what was actually sent.
    # Only user-delivered text counts (an agent repeating the text cannot
    # satisfy the check), and an Agent Server error is reported as an error,
    # never misreported as a missing instruction.
    delivered, fetch_error = _delivered_user_text(args, started_conversations[0])
    if fetch_error is not None:
        return fail(f"could not read the delivered instruction: {fetch_error}")
    if "repo/" not in delivered or "working directory itself" not in delivered:
        return fail(
            "the delivered instruction does not mention the repo/ "
            "subdirectory requirement"
        )

    # Wait for every first turn to finish successfully BEFORE recording
    # any baseline. A conversation that errors or stalls here is a
    # failure; recording a baseline off a still-running or errored turn
    # would let a false PASS through.
    _, turn_error = _wait_terminal(
        args.agent_server_url, args.session_api_key,
        started_conversations, args.first_turn_timeout,
    )
    if turn_error:
        return fail(f"first turn did not complete successfully: {turn_error}")

    # Record the checkout state after the first turn finished. Each
    # conversation must have a real repo/ checkout with a valid branch
    # and HEAD, and the staged sentinel must be present.
    git_before = {}
    working_dir_before = {}
    for conversation_id in started_conversations:
        info = _agent_request(
            args.agent_server_url, args.session_api_key,
            "GET", f"/api/conversations/{conversation_id}",
        )
        working_dir = (info.get("workspace") or {}).get("working_dir") or ""
        if not working_dir:
            return fail(
                f"conversation {conversation_id} reports no working directory"
            )
        if not Path(working_dir).exists():
            return fail(
                f"conversation {conversation_id} has no working directory "
                f"on disk: {working_dir!r}"
            )
        # Record the original working directory so the post-resume check
        # can require the conversation to have retained *this* path, not a
        # fresh clone or a shared workspace under a different directory.
        working_dir_before[conversation_id] = working_dir
        git = _git_info(Path(working_dir))
        if not git:
            return fail(
                f"conversation {conversation_id} has no repo/ checkout; the "
                "agent did not clone into the subdirectory"
            )
        if not git.get("head") or not git.get("branch"):
            return fail(
                f"conversation {conversation_id} checkout has no valid "
                f"branch/HEAD: {git}"
            )
        if not _sentinel_present(Path(working_dir)):
            return fail(
                f"conversation {conversation_id} checkout is missing the "
                f"sentinel {SENTINEL_NAME!r}; it is not the staged checkout"
            )
        git_before[conversation_id] = git

    # Second scan from a different run root. The delivery key is derived
    # from the issue's updated_at, so bumping each issue (a comment) makes
    # the dispatcher see a changed delivery and send a genuine new turn.
    # Without this, a repeat scan would deduplicate and prove nothing.
    gh_token = _read_github_token(
        args.agent_server_url, args.session_api_key,
        args.github_token_secret,
    )
    if not gh_token:
        return fail(
            f"could not read the GitHub token from secret "
            f"{args.github_token_secret!r} on the Agent Server"
        )
    bumped = _bump_issues(gh_token, args.repository, args.trigger_label)
    if not bumped:
        return fail(
            f"no labelled open issues were found in {args.repository} to "
            "bump for the resume scan; the validator cannot exercise a "
            "genuine resume"
        )

    # If a first turn opened a PR, that issue leaves the label-eligible
    # `ready` set and the worker only resumes it when its PR head carries
    # a failing `software-factory/review` status. Mark those heads so the
    # second scan exercises the repair-review resume path too, rather than
    # silently dropping the receipt and failing for the wrong reason.
    _mark_prs_review_failed(gh_token, args.repository)

    run_root_2 = tmp / "run-2"
    run_root_2.mkdir(parents=True, exist_ok=True)
    env["WORKSPACE_BASE"] = str(run_root_2)
    try:
        second = subprocess.run(
            [sys.executable, str(bundle / "worker.py")],
            cwd=tmp, env=env, capture_output=True, text=True, timeout=600,
        )
    except subprocess.TimeoutExpired as exc:
        # Same as the first scan: the worker was killed but the conversations
        # it resumed/created may still be running. Recover the partial output
        # as a failed scan so those receipts are registered; the failure block
        # below records this as an uncertain dispatch.
        second = _scan_timeout_result(exc)
    # Register before the fatal decision here too: if the second scan
    # unexpectedly creates a conversation and then prints a failure,
    # the created conversation must still be cleaned up.
    second_receipts, second_failures = _parse_scan_receipts(second, "second")
    _register_receipts(
        second_receipts, started_conversations, created_kv_keys,
    )
    if second.returncode != 0 or second_failures:
        sys.stdout.write(second.stdout)
        sys.stderr.write(second.stderr)
        # Same as the first scan: an abnormal second scan leaves the resume
        # dispatch incomplete (a resumed conversation may keep running, or a
        # created conversation's KV PUT may have failed), so record it as an
        # uncertain dispatch and let main() retain the workspace.
        if "second" not in uncertain_dispatches:
            uncertain_dispatches.append("second")
        detail = (
            f"exited {second.returncode}" if second.returncode != 0
            else "; ".join(second_failures)
        )
        return fail(
            f"the second scan did not complete cleanly ({detail}); any "
            f"conversation it resumed or created is kept for cleanup and the "
            f"workspace is retained because dispatch completion cannot be "
            f"established"
        )

    second_created = [
        r for r in second_receipts if r.get("disposition") == "created"
    ]
    if second_created:
        return fail(
            f"the second scan created {len(second_created)} new "
            "conversations instead of resuming"
        )

    # Every expected issue must have a genuine resume receipt. A missing
    # receipt, or a deduplicated/in_progress one, means no new turn ran,
    # so the cross-run resume was never exercised.
    resume_ids = {
        r.get("conversation_id") for r in second_receipts
        if r.get("disposition") in RESUME_DISPOSITIONS
    }
    missing = set(started_conversations) - resume_ids
    if missing:
        bad = [
            r for r in second_receipts
            if r.get("conversation_id") in missing
            and r.get("disposition") not in RESUME_DISPOSITIONS
        ]
        detail = ""
        if bad:
            detail = (
                " (deduplicated/in_progress receipts are not proof of a "
                f"new turn: {[(r.get('disposition')) for r in bad]})"
            )
        return fail(
            f"the second scan produced no genuine resume receipt for "
            f"{len(missing)} conversation(s): {sorted(missing)}{detail}"
        )

    _, resume_error = _wait_terminal(
        args.agent_server_url, args.session_api_key,
        started_conversations, args.resume_wait_seconds,
    )
    if resume_error:
        return fail(f"resumed turn did not complete successfully: {resume_error}")

    # After the resumed turn, the working directory and repo/ checkout must
    # be retained, the branch must be the same, and the sentinel must still
    # be present. The HEAD may advance: the resumed repair turn is told to
    # address review findings and push revisions, so a new commit is
    # legitimate. Requiring an identical HEAD would reject a correct repair.
    #
    # The path the conversation reports now must equal the path recorded in
    # the pre-resume baseline (working_dir_before). A resumed conversation
    # that moved to a new directory and recreated its checkout there would
    # otherwise report a fresh path that satisfies the Git checks while
    # proving nothing about retention, so the comparison is the actual
    # retention check. The Git/sentinel checks then run against that
    # retained baseline path.
    for conversation_id in started_conversations:
        original = working_dir_before.get(conversation_id)
        if not original:
            return fail(
                f"no baseline working directory was recorded for "
                f"conversation {conversation_id}"
            )
        info = _agent_request(
            args.agent_server_url, args.session_api_key,
            "GET", f"/api/conversations/{conversation_id}",
        )
        resumed_wd = (info.get("workspace") or {}).get("working_dir") or ""
        if resumed_wd != original:
            return fail(
                f"resumed conversation {conversation_id} moved to a new "
                f"working directory: {original!r} -> {resumed_wd!r}"
            )
        if not Path(original).exists():
            return fail(
                f"resumed conversation {conversation_id} lost its working "
                f"directory: {original!r}"
            )
        git_after = _git_info(Path(original))
        if not git_after:
            return fail(
                f"resumed conversation {conversation_id} lost its repo/ "
                "checkout"
            )
        before = git_before[conversation_id]
        if not git_after.get("head") or not git_after.get("branch"):
            return fail(
                f"resumed conversation {conversation_id} checkout has no "
                f"valid branch/HEAD: {git_after}"
            )
        if before["branch"] != git_after["branch"]:
            return fail(
                f"resumed conversation {conversation_id} switched branches: "
                f"{before['branch']} -> {git_after['branch']}"
            )
        if not _sentinel_present(Path(original)):
            return fail(
                f"resumed conversation {conversation_id} lost the sentinel "
                f"{SENTINEL_NAME!r} from its checkout"
            )

    # Cleanup (conversation + KV deletion) happens in main()'s finally block,
    # so it also runs when a check above fails or a turn times out.
    print("PASS: isolation, subdirectory checkout, and stable resume verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
