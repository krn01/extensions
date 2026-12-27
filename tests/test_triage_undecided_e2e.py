"""End to end: an issue left with a triage block and no decision status (issue #46).

Everything real, in a throwaway setup this test builds and removes: a Forgejo
container with a private fixture repository, an OpenHands agent server and
automation service in their own containers (the factory's "box"), a real model,
and this commit's `github-issue-triage` station run as a real automation. The
only thing the test plays is the human who opens the issue.

The scenario, on one fixture issue that already carries a triage block and the
current `triage-source` marker but neither decision status (the repository's
organisation gets the five `status/` labels first, as on krn01):

1. First scan: the worker sends the issue back to triage once, under the
   delivery key `<digest>:undecided`; a real conversation starts on the agent
   server and the box's KV records that key.
2. When that conversation has ended, the next scan either leaves the issue
   alone (the agent published `status/ready` or `status/needs-decision`) or
   hands it over: `status/needs-decision` plus exactly one hand-over comment.
   Which one depends on the model; the test checks the outcome is the matching
   one.
3. An unchanged re-scan writes nothing and starts no conversation.

It takes tens of minutes and needs a model, so it runs only with
`RUN_TRIAGE_E2E=1` (the box tooling is read from the factory checkout,
`OPENHANDS_FACTORY_CHECKOUT`). Without that, or without Docker, the images, the
checkout or a model endpoint, it reports `NOT RUN: <reason>` and never a pass.
Everything it starts carries a label naming the run and is removed afterwards,
pass or fail.
"""

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FACTORY = Path(
    os.environ.get("OPENHANDS_FACTORY_CHECKOUT")
    or Path.home() / ".openhands/forgejo-production/openhands-factory"
)
SECRET = "FORGEJO_DEVELOPER_TOKEN"
LLM_CANDIDATES = ("ryzen9-qwen", "ai90-qwen")
CONVERSATION_DEADLINE_S = 40 * 60
RUN_DEADLINE_S = 15 * 60
NEVER_FIRES = {"type": "cron", "schedule": "0 4 29 2 *", "timezone": "UTC"}
STATUS_LABELS = (
    "status/triage",
    "status/needs-decision",
    "status/ready",
    "status/blocked",
    "status/in-progress",
)


def _not_run(reason):
    pytest.skip(f"NOT RUN: {reason}")


def _until(description, deadline_s, read, interval=15):
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        value = read()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"timed out after {deadline_s}s waiting for {description}")


def _load_factory():
    if os.environ.get("RUN_TRIAGE_E2E") != "1":
        _not_run("set RUN_TRIAGE_E2E=1 to run the real-model triage end-to-end test")
    for path in (FACTORY / "tests/e2e/lib/box.py", FACTORY / "tests/lib/forgejo_server.py"):
        if not path.is_file():
            _not_run(f"the factory checkout lacks {path} (set OPENHANDS_FACTORY_CHECKOUT)")
    sys.path[:0] = [str(FACTORY / "tests/e2e/lib"), str(FACTORY / "tests/lib")]
    import box as boxlib
    import repo as repolib

    ok, reason = boxlib.docker_available()
    if not ok:
        _not_run(reason)
    if not boxlib.image_exists(boxlib.AGENT_SERVER_IMAGE):
        _not_run(f"the agent server image {boxlib.AGENT_SERVER_IMAGE} is not present")
    return boxlib, repolib


def _triage_scripts():
    sys.path.insert(0, str(REPO / "skills/github-issue-triage/scripts"))
    sys.path.insert(0, str(REPO / "skills/github/scripts"))
    try:
        import triage_publication
    finally:
        del sys.path[:2]
    return triage_publication


def _runs_done(box, automation, count):
    runs = box.runs(automation)
    finished = [r for r in runs if str(r.get("status")).upper() in {"COMPLETED", "FAILED", "ERROR"}]
    return runs if len(finished) >= count and len(finished) == len(runs) else None


def test_undecided_issue_is_resent_once_then_escalated_with_a_real_conversation():
    boxlib, repolib = _load_factory()
    triage = _triage_scripts()
    run_id = uuid.uuid4().hex[:8]
    commit = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    mcp_path = FACTORY / "profiles/mcp/gitea-mcp-developer.json"
    profiles = {n: FACTORY / f"profiles/agents/developer-{n}.json" for n in LLM_CANDIDATES}
    for path in (mcp_path, *profiles.values()):
        if not path.is_file():
            _not_run(f"missing {path}")
    mcp = json.loads(mcp_path.read_text())

    server = repolib.ForgejoServer()
    try:
        try:
            server.start()
        except repolib.ServerNotRun as exc:
            _not_run(str(exc))
        repo = repolib.FixtureRepo(server, name=f"issue46-e2e-{run_id}")
        box = boxlib.Box(name=f"issue46-{run_id}")
        try:
            with box:
                box.start_agent_server(read_only_files=(Path(mcp["command"]),))
                args = list(mcp["args"])
                args[args.index("-H") + 1] = server.url
                box.register_mcp_server(mcp_path.stem, dict(mcp, args=args))
                box.start_automation_service()
                box.load_llm_profiles(FACTORY / "profiles/llms", candidates=LLM_CANDIDATES)
                profile_id = box.save_agent_profile(
                    f"developer-{box.llm_profile}",
                    json.loads(profiles[box.llm_profile].read_text()),
                )
                box.store_secret(SECRET, repo.developer_token)
                _scenario(box, repo, triage, commit, profile_id, run_id)
        except boxlib.NotRun as exc:
            _not_run(str(exc))
    finally:
        server.close()


def _scenario(box, repo, triage, commit, profile_id, run_id):
    boxlib = sys.modules["box"]
    login = repo.server.call(
        "owner", "GET", "/users/factory-developer"
    )["login"]
    org = repo.full_name.split("/", 1)[0]
    present = {label["name"] for label in repo.api("GET", f"/orgs/{org}/labels")}
    for name in STATUS_LABELS:
        if name not in present:
            repo.api("POST", f"/orgs/{org}/labels",
                     {"name": name, "color": "#0e8a16", "exclusive": True})
    issue = repo.open_issue(
        f"Make the settings page better ({run_id})",
        "The settings page is confusing. Fix it.",
    )
    number = issue["number"]
    issue = repo.api("GET", f"/repos/{repo.full_name}/issues/{number}")
    digest = triage.fingerprint(issue, [], login)
    body, _ = triage.render(
        issue["body"],
        {
            "decision": "ready", "priority": "low", "scope": "s", "non_goals": "n",
            "criteria": ["c"], "questions": [], "dependencies": [],
            "operator_blocker": None,
        },
        digest,
    )
    repo.api("PATCH", f"/repos/{repo.full_name}/issues/{number}", {"body": body})

    bundle = boxlib.build_station_bundle(
        REPO, commit, "github-issue-triage",
        {"repos": [repo.full_name], "forgejo_url": repo.server.url, "github_token_secret": SECRET},
    )
    entrypoint = bundle.pop("__entrypoint__").decode()
    automation = box.create_automation(
        f"issue46-triage-{run_id}",
        box.upload_bundle(bundle, f"issue46-triage-{run_id}"),
        entrypoint=entrypoint, trigger=NEVER_FIRES, agent_profile_id=profile_id,
    )

    def state():
        current = repo.api("GET", f"/repos/{repo.full_name}/issues/{number}")
        comments = repo.api("GET", f"/repos/{repo.full_name}/issues/{number}/comments")
        return (
            sorted(label["name"] for label in current["labels"]),
            [c["body"] for c in comments],
        )

    def scan(expected_runs):
        box.dispatch(automation)
        _until(f"scan {expected_runs} to finish", RUN_DEADLINE_S,
               lambda: _runs_done(box, automation, expected_runs), interval=5)

    # 1. First scan: one real conversation, under the undecided key.
    scan(1)
    records = box.kv_delivery_records(automation)
    undecided = [r for r in records.values() if r.get("delivery") == f"{digest}:undecided"]
    assert len(undecided) == 1, f"expected one {digest}:undecided delivery, got {records}"
    conversation_id = str(undecided[0].get("conversation_id") or "")
    assert conversation_id and box.conversation(conversation_id), "no real conversation started"

    # 2. Once it has ended, the next scan decides: leave it, or escalate.
    _until("the re-sent triage conversation to end", CONVERSATION_DEADLINE_S,
           lambda: (box.conversation(conversation_id) or {}).get("execution_status")
           in {"finished", "error", "stuck"}, interval=30)
    before_labels, before_comments = state()
    scan(2)
    labels, comments = state()
    decided = {"status/ready", "status/needs-decision"} & set(before_labels)
    if decided:
        assert comments == before_comments, "a decided issue must not be handed over"
        outcome = f"decided by the agent ({sorted(decided)}), not handed over"
    else:
        assert "status/needs-decision" in labels, f"undecided issue not handed over: {labels}"
        handovers = [
            c for c in comments
            if "Triage twice ended without a decision" in c
            and f"<!-- triage-complete:{digest} -->" in c
        ]
        assert len(handovers) == 1, f"expected one hand-over comment, got {comments}"
        assert not [c for c in comments if "triage-escalated" in c]
        outcome = "undecided after the re-send, handed over as status/needs-decision"
    print(f"[e2e] run {run_id}: {outcome}")

    # 3. Unchanged re-scan: nothing written, nothing started.
    settled = (state(), box.kv_delivery_records(automation))
    scan(3)
    assert (state(), box.kv_delivery_records(automation)) == settled, "re-scan wrote something"
