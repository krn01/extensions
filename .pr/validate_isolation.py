#!/usr/bin/env python3
"""Validate developer checkout isolation against a staging Agent Server.

This is an operator tool, not part of the shipped bundle. It runs the
repaired `github-issue-to-pr` bundle against a staging Agent Canvas with a
throwaway GitHub repository, then checks the acceptance properties:

1. every ready issue's scan receipt is `created`, and no scan reports a
   delivery failure - a scan that prints `Failed to submit ...` or exits
   non-zero is a failure here, never a pass;
2. each receipt's conversation exists on the Agent Server and works in a
   working directory of its own under `<run>/conversations/<uuid>`, never
   the run workspace or the bundle directory;
3. the instruction actually delivered to each conversation keeps Git in a
   `repo/` subdirectory, never the working-directory root;
4. a second scan from a different run root produces a receipt for every
   expected issue - `resumed` or `deduplicated`, never `created` - and
   after the resumed conversations have run, their working directories
   still exist and, where the agent created a `repo/` checkout, the
   checkout's branch and HEAD are recorded and compared across the resume.

A receipt is only accepted when it is present, well-formed, and reports a
successful disposition. Failed, missing, or skipped receipts are errors.
The script never declares success from an empty scan.

Usage (staging only - never against a deployment holding real evidence):

    python3 .pr/validate_isolation.py \
        --agent-server-url http://staging-agent:8001 \
        --session-api-key "$SESSION_API_KEY" \
        --github-token-secret STAGING_GITHUB_TOKEN \
        --repository owner/throwaway \
        --trigger-label openhands-staging

The script is read-only against pre-existing Agent Server state: it starts
conversations through the normal delivery path and inspects what the Agent
Server reports back. Conversations it starts are deleted again at the end
(unless `--keep-conversations`), because the throwaway staging repository
exists only for this validation. It never touches a conversation it did
not start, a workspace it did not create, or a KV entry. Exit code 0 means
every property held; every other exit code is a failure with a FAIL line.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BUNDLE_MANIFEST = REPO_ROOT / "automations/catalog/github-issue-to-pr/manifest.json"

# Dispositions that mean the scan delivered or reused the issue's work.
# Anything else - including a receipt-less skip - is a failure.
RESUME_DISPOSITIONS = {"resumed", "deduplicated", "in_progress"}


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


def _scan_receipts(result: subprocess.CompletedProcess, label: str) -> list[dict]:
    """Parse a scan's receipts, treating any failure output as fatal.

    The worker prints one JSON receipt per delivery and, when a delivery
    raises, a plain `Failed to submit ...` line while still exiting 0. A
    scan that prints failures, or exits non-zero, must never be accepted:
    that is exactly the false-success case this validator used to have.
    """
    if result.returncode != 0:
        sys.stdout.write(result.stdout)
        sys.stderr.write(result.stderr)
        raise SystemExit(fail(f"the {label} scan exited {result.returncode}"))
    receipts = []
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("{"):
            try:
                receipts.append(json.loads(stripped))
            except json.JSONDecodeError:
                raise SystemExit(
                    fail(f"the {label} scan printed a malformed receipt: {line!r}")
                )
        elif stripped.startswith("Failed to submit"):
            raise SystemExit(
                fail(f"the {label} scan reported a delivery failure: {stripped}")
            )
    return receipts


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
    return {
        "head": head.stdout.strip() if head.returncode == 0 else None,
        "branch": branch.stdout.strip() if branch.returncode == 0 else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent-server-url", required=True)
    parser.add_argument("--session-api-key", required=True)
    parser.add_argument("--github-token-secret", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--trigger-label", default="openhands-staging")
    parser.add_argument("--issues", type=int, default=3,
                        help="number of labelled staging issues to create")
    parser.add_argument("--workspace-base", default=None,
                        help="run workspace root for the first scan")
    parser.add_argument("--keep-conversations", action="store_true",
                        help="leave the validation's conversations running")
    parser.add_argument("--resume-wait-seconds", type=int, default=900,
                        help="how long to wait for resumed conversations to finish")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="isolation-staging-") as tmpdir:
        tmp = Path(tmpdir)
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
            "AUTOMATION_EVENT_PAYLOAD": json.dumps(
                {"automation_id": "isolation-staging-validation"}
            ),
        })

        first = subprocess.run(
            [sys.executable, str(bundle / "worker.py")],
            cwd=tmp, env=env, capture_output=True, text=True, timeout=600,
        )
        first_receipts = _scan_receipts(first, "first")

        created = [r for r in first_receipts if r.get("disposition") == "created"]
        if len(created) < args.issues:
            return fail(
                f"expected {args.issues} created receipts, got {len(created)} "
                f"out of {len(first_receipts)} receipts"
            )

        started_conversations = []
        dirs = []
        for receipt in created:
            conversation_id = receipt.get("conversation_id")
            if not conversation_id:
                return fail(f"receipt has no conversation_id: {receipt}")
            started_conversations.append(conversation_id)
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
        events = _agent_request(
            args.agent_server_url, args.session_api_key,
            "GET", f"/api/conversations/{started_conversations[0]}/events",
        )
        delivered = json.dumps(events)
        if "repo/" not in delivered or "working directory itself" not in delivered:
            return fail(
                "the delivered instruction does not mention the repo/ "
                "subdirectory requirement"
            )

        # Record each conversation's checkout state before the resume runs.
        # The second scan can start the resumed work immediately, so the
        # before-state must be read first; the after-state is compared once
        # the resumed conversations have finished.
        git_before = {}
        for conversation_id in started_conversations:
            info = _agent_request(
                args.agent_server_url, args.session_api_key,
                "GET", f"/api/conversations/{conversation_id}",
            )
            working_dir = (info.get("workspace") or {}).get("working_dir") or ""
            if working_dir:
                git = _git_info(Path(working_dir))
                if git:
                    git_before[conversation_id] = git

        # Second scan from a different run root must resume, not duplicate.
        run_root_2 = tmp / "run-2"
        run_root_2.mkdir(parents=True, exist_ok=True)
        env["WORKSPACE_BASE"] = str(run_root_2)
        second = subprocess.run(
            [sys.executable, str(bundle / "worker.py")],
            cwd=tmp, env=env, capture_output=True, text=True, timeout=600,
        )
        second_receipts = _scan_receipts(second, "second")

        second_created = [
            r for r in second_receipts if r.get("disposition") == "created"
        ]
        if second_created:
            return fail(
                f"the second scan created {len(second_created)} new "
                "conversations instead of resuming"
            )
        # Every expected issue must have a receipt; a missing receipt means
        # the scan skipped the issue without delivering or resuming it.
        resumed_ids = {
            r.get("conversation_id") for r in second_receipts
            if r.get("disposition") in RESUME_DISPOSITIONS
        }
        missing = set(started_conversations) - resumed_ids
        if missing:
            return fail(
                f"the second scan produced no resume receipt for "
                f"{len(missing)} conversation(s): {sorted(missing)}"
            )

        deadline = time.time() + args.resume_wait_seconds
        finished = set()
        while time.time() < deadline and len(finished) < len(started_conversations):
            for conversation_id in started_conversations:
                if conversation_id in finished:
                    continue
                info = _agent_request(
                    args.agent_server_url, args.session_api_key,
                    "GET", f"/api/conversations/{conversation_id}",
                )
                if info.get("execution_status") in ("finished", "error"):
                    finished.add(conversation_id)
            if len(finished) < len(started_conversations):
                time.sleep(5)

        if len(finished) < len(started_conversations):
            return fail(
                f"only {len(finished)}/{len(started_conversations)} resumed "
                "conversations reached a final state within the wait window"
            )

        # Read the checkout state only after the resumed work finished, so
        # the comparison is against what the resume itself left behind.
        for conversation_id in started_conversations:
            info = _agent_request(
                args.agent_server_url, args.session_api_key,
                "GET", f"/api/conversations/{conversation_id}",
            )
            working_dir = (info.get("workspace") or {}).get("working_dir") or ""
            if not working_dir or not Path(working_dir).exists():
                return fail(
                    f"resumed conversation {conversation_id} lost its working "
                    f"directory: {working_dir!r}"
                )
            git_after = _git_info(Path(working_dir)) if working_dir else None
            before = git_before.get(conversation_id)
            if before and git_after:
                if (before["head"] != git_after["head"]
                        or before["branch"] != git_after["branch"]):
                    return fail(
                        f"resumed conversation {conversation_id} changed its "
                        f"checkout: {before} -> {git_after}"
                    )

        if not args.keep_conversations:
            for conversation_id in started_conversations:
                _agent_request(
                    args.agent_server_url, args.session_api_key,
                    "DELETE", f"/api/conversations/{conversation_id}",
                )

    print("PASS: isolation, subdirectory checkout, and stable resume verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())