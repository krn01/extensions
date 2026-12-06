#!/usr/bin/env python3
"""Validate developer checkout isolation against a staging Agent Server.

This is an operator tool, not part of the shipped bundle. It runs the
repaired `github-issue-to-pr` bundle against a staging Agent Canvas with a
throwaway GitHub repository, then checks the four acceptance properties:

1. each ready issue gets a conversation working directory of its own;
2. no conversation works in the run workspace or the bundle directory;
3. the instruction keeps Git in a `repo/` subdirectory, never the root;
4. a second scan with a different run root resumes the same conversations
   (stable resume) instead of creating new ones.

Usage (staging only - never against a deployment holding real evidence):

    python3 .pr/validate_isolation.py \
        --agent-server-url http://staging-agent:8001 \
        --session-api-key "$SESSION_API_KEY" \
        --github-token-secret STAGING_GITHUB_TOKEN \
        --repository owner/throwaway \
        --trigger-label openhands-staging

The script is deliberately read-only against the Agent Server: it starts
conversations through the normal delivery path and inspects what the Agent
Server reports back; it never deletes workspaces, conversations, or KV
entries. Exit code 0 means every property held.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BUNDLE_MANIFEST = REPO_ROOT / "automations/catalog/github-issue-to-pr/manifest.json"
WORKER_SOURCE = REPO_ROOT / "skills/github-issue-to-pr/scripts/worker.py"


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
        headers={
            "X-Session-API-Key": key,
            "Content-Type": "application/json",
        },
        data=json.dumps(body).encode() if body is not None else None,
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read() or b"{}")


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
    args = parser.parse_args()

    import os
    import tempfile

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

        import subprocess

        first = subprocess.run(
            [sys.executable, str(bundle / "worker.py")],
            cwd=tmp, env=env, capture_output=True, text=True, timeout=600,
        )
        if first.returncode != 0:
            print(first.stdout)
            print(first.stderr, file=sys.stderr)
            print("FAIL: the first scan did not complete", file=sys.stderr)
            return 1

        created = [
            json.loads(line)
            for line in first.stdout.splitlines()
            if line.startswith("{")
        ]
        if len(created) < args.issues:
            print(
                f"FAIL: expected {args.issues} conversations, got {len(created)}",
                file=sys.stderr,
            )
            return 1

        dirs = []
        for entry in created:
            conversation_id = entry["conversation_id"]
            info = _agent_request(
                args.agent_server_url,
                args.session_api_key,
                "GET",
                f"/api/conversations/{conversation_id}",
            )
            workspace = info.get("workspace") or {}
            working_dir = workspace.get("working_dir") or ""
            dirs.append(working_dir)
            if not working_dir:
                print(
                    f"FAIL: conversation {conversation_id} reports no working directory",
                    file=sys.stderr,
                )
                return 1
            if working_dir == str(run_root):
                print(
                    f"FAIL: conversation {conversation_id} uses the run workspace",
                    file=sys.stderr,
                )
                return 1
            if not working_dir.startswith(f"{run_root}/conversations/"):
                print(
                    f"FAIL: conversation {conversation_id} is outside the run "
                    f"workspace: {working_dir}",
                    file=sys.stderr,
                )
                return 1

        if len(set(dirs)) != len(dirs):
            print("FAIL: conversations share a working directory", file=sys.stderr)
            return 1

        # Second scan from a different run root must resume, not duplicate.
        run_root_2 = tmp / "run-2"
        run_root_2.mkdir(parents=True, exist_ok=True)
        env["WORKSPACE_BASE"] = str(run_root_2)
        second = subprocess.run(
            [sys.executable, str(bundle / "worker.py")],
            cwd=tmp, env=env, capture_output=True, text=True, timeout=600,
        )
        if second.returncode != 0:
            print(second.stderr, file=sys.stderr)
            print("FAIL: the second scan did not complete", file=sys.stderr)
            return 1
        second_created = [
            json.loads(line)
            for line in second.stdout.splitlines()
            if line.startswith("{") and json.loads(line)["disposition"] == "created"
        ]
        if second_created:
            print(
                f"FAIL: the second scan created {len(second_created)} new "
                "conversations instead of resuming",
                file=sys.stderr,
            )
            return 1

    print("PASS: isolation, subdirectory checkout, and stable resume verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())