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

The separate ``RUN_TRIAGE_ISSUE113_E2E=1`` opt-in runs the issue #113
dependency-chain scenario below: it uses the same real Forgejo, automation and
model path to check both the completed-decision and still-unresolved-decision
outcomes without spending another model run on issue #46.
"""

import json
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import pytest

from test_forgejo_e2e import OWNER_TOKEN, _commit, _repository, forgejo, org_repo, server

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


def _not_run(reason, opt_in="RUN_TRIAGE_E2E"):
    message = f"NOT RUN: {reason}"
    if os.environ.get(opt_in) == "1":
        pytest.exit(message, returncode=75)
    pytest.skip(message)


def _until(description, deadline_s, read, interval=15):
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        value = read()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"timed out after {deadline_s}s waiting for {description}")


def _load_factory(opt_in="RUN_TRIAGE_E2E"):
    if os.environ.get(opt_in) != "1":
        _not_run(
            f"set {opt_in}=1 to run the real-model triage end-to-end test", opt_in
        )
    for path in (FACTORY / "tests/e2e/lib/box.py", FACTORY / "tests/lib/forgejo_server.py"):
        if not path.is_file():
            _not_run(
                f"the factory checkout lacks {path} (set OPENHANDS_FACTORY_CHECKOUT)",
                opt_in,
            )
    sys.path[:0] = [str(FACTORY / "tests/e2e/lib"), str(FACTORY / "tests/lib")]
    import box as boxlib
    import repo as repolib

    ok, reason = boxlib.docker_available()
    if not ok:
        _not_run(reason, opt_in)
    if not boxlib.image_exists(boxlib.AGENT_SERVER_IMAGE):
        _not_run(
            f"the agent server image {boxlib.AGENT_SERVER_IMAGE} is not present", opt_in
        )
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


def test_closed_prerequisite_decisions_are_used_by_real_triage_conversations(
    org_repo, server
):
    """Issue #113 through the shipped automation and a real model.

    The first dependent issue has two closed prerequisites with human decisions;
    triage must publish ready without ever publishing needs-decision. The second
    has a completed prerequisite but a separate unanswered retention question;
    that issue must still become needs-decision. Forgejo, Agent Server,
    automation service and model are real and disposable.
    """
    boxlib, _ = _load_factory("RUN_TRIAGE_ISSUE113_E2E")
    run_id = uuid.uuid4().hex[:8]
    commit = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    mcp_path = FACTORY / "profiles/mcp/gitea-mcp-developer.json"
    profiles = {
        name: FACTORY / f"profiles/agents/developer-{name}.json"
        for name in LLM_CANDIDATES
    }
    for path in (mcp_path, *profiles.values()):
        if not path.is_file():
            _not_run(f"missing {path}", "RUN_TRIAGE_ISSUE113_E2E")
    mcp = json.loads(mcp_path.read_text())

    owner = _repository(org_repo, OWNER_TOKEN)
    policy_path = ".github/workflows/issue-readiness-check.yml"
    _commit(owner, policy_path, "name: readiness\n")
    policy_sha = owner.gh("GET", f"/contents/{policy_path}")["sha"]
    repo_id = owner.gh("GET", "")["id"]
    login = owner.api("GET", "/user")["login"]
    assert login == "owner"

    expires = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
    labels = {
        "factory.repository": "krn01/extensions",
        "factory.commit": commit,
        "factory.run": run_id,
        "factory.expires": expires,
    }
    cache_root = Path(os.environ.get("FACTORY_TEST_SCRATCH")
                      or Path.home() / ".cache" / "factory-tests")
    persistence = cache_root / f"extensions-issue-113-{commit[:12]}-{run_id}"
    try:
        box = boxlib.Box(
            name=f"extensions-issue-113-{commit[:12]}-{run_id}",
            persistence_root=persistence,
        )
    except boxlib.NotRun as exc:
        _not_run(str(exc), "RUN_TRIAGE_ISSUE113_E2E")

    # Box's containers use host networking. Add run metadata to the containers
    # at creation and record the same metadata in its disposable persistence
    # folder; the Forgejo fixture already labels its own container and folder.
    container_class = box._container_class

    class LabeledContainer:
        def __init__(self, *args, **kwargs):
            self.container = container_class(*args, **kwargs)

        def __getattr__(self, name):
            value = getattr(self.container, name)
            if not callable(value):
                return value

            def call(*args, **kwargs):
                if name == "with_kwargs":
                    kwargs["labels"] = {**kwargs.get("labels", {}), **labels}
                result = value(*args, **kwargs)
                return self if result is self.container else result

            return call

    box._container_class = LabeledContainer
    persistence.mkdir(parents=True, exist_ok=True)
    (persistence / ".factory-test-labels.json").write_text(json.dumps(labels))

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
            box.store_secret("FORGEJO_DEVELOPER_TOKEN", server.tokens["dev"])

            policy = {
                org_repo.full: {
                    "mode": "authorized-writers",
                    "files": {policy_path: policy_sha},
                }
            }
            bundle = boxlib.build_station_bundle(
                REPO, commit, "github-issue-triage",
                {
                    "repos": [org_repo.full],
                    "forgejo_url": server.url,
                    "github_token_secret": "FORGEJO_DEVELOPER_TOKEN",
                    "triage_readiness_policies": policy,
                },
            )
            entrypoint = bundle.pop("__entrypoint__").decode()
            automation_name = f"issue-113-triage-{run_id}"
            automation = box.create_automation(
                automation_name,
                box.upload_bundle(bundle, automation_name),
                entrypoint=entrypoint,
                trigger=NEVER_FIRES,
                agent_profile_id=profile_id,
            )

            def scan(expected_runs):
                box.dispatch(automation)
                _until(
                    f"scan {expected_runs} to finish", RUN_DEADLINE_S,
                    lambda: _runs_done(box, automation, expected_runs), interval=5,
                )

            def conversation_for(number):
                subject = f"{repo_id}:issue:{number}"
                cid = str(uuid5(NAMESPACE_URL, f"{automation['id']}:{subject}"))
                return cid, box.conversation(cid)

            def finished_conversation(number):
                cid, conversation = conversation_for(number)
                if not conversation:
                    return None
                if conversation.get("execution_status") in {"finished", "error", "stuck"}:
                    return cid, conversation
                return None

            def issue_state(number):
                current = owner.gh("GET", f"/issues/{number}")
                labels_now = {item["name"] for item in current["labels"]}
                events = owner.issue_events(number)
                return labels_now, events

            def triage_diagnostics(number):
                cid, conversation = conversation_for(number)
                issue = owner.gh("GET", f"/issues/{number}")
                comments = owner.gh_pages(f"/issues/{number}/comments")
                triage_errors = [
                    comment["body"][:1000]
                    for comment in comments
                    if (comment.get("body") or "").startswith(
                        "Triage could not process this issue: "
                    )
                ]
                run_fields = (
                    "id", "status", "error", "error_message", "exception",
                    "started_at", "completed_at",
                )
                conversation_fields = (
                    "execution_status", "state", "error", "error_message",
                    "exception", "reason", "updated_at",
                )
                return json.dumps({
                    "commit": commit,
                    "run_id": run_id,
                    "issue": number,
                    "labels": sorted(item["name"] for item in issue["labels"]),
                    "status_events": [
                        {"event": event.get("event"),
                         "label": (event.get("label") or {}).get("name"),
                         "created_at": event.get("created_at")}
                        for event in owner.issue_events(number)
                        if (event.get("label") or {}).get("name", "").startswith("status/")
                    ],
                    "triage_errors": triage_errors,
                    "conversation_id": cid,
                    "conversation": {
                        key: conversation.get(key)
                        for key in conversation_fields
                        if conversation and key in conversation
                    },
                    "action_count": box.conversation_action_count(cid),
                    "automation_runs": [
                        {key: run.get(key) for key in run_fields if key in run}
                        for run in box.runs(automation)
                    ],
                }, sort_keys=True, default=str)

            first = owner.gh("POST", "/issues", {
                "title": f"Apply completed storage decisions ({run_id})",
                "body": (
                    "Implement account notification settings with independent email and "
                    "in-app toggles. Save each account's choices and let the existing web "
                    "client read and update them through its settings endpoint; include input "
                    "validation and tests. The compatibility approach and persistence format "
                    "are open choices recorded in the two prerequisite comments. Read those "
                    "decisions after the prerequisites close and derive the implementation "
                    "scope and acceptance criteria from this request and their outcomes. Do "
                    "not infer either choice."
                ),
            })["number"]
            compatibility = owner.gh("POST", "/issues", {
                "title": f"Compatibility layer decision ({run_id})", "body": "Compatibility"
            })["number"]
            storage = owner.gh("POST", "/issues", {
                "title": f"Storage decision ({run_id})", "body": "Storage"
            })["number"]
            owner.gh("POST", f"/issues/{first}/dependencies", {
                "owner": org_repo.org, "repo": org_repo.full.split("/", 1)[1], "index": compatibility,
            })
            owner.gh("POST", f"/issues/{first}/dependencies", {
                "owner": org_repo.org, "repo": org_repo.full.split("/", 1)[1], "index": storage,
            })
            scan(1)
            assert "status/blocked" in issue_state(first)[0]
            owner.gh("POST", f"/issues/{compatibility}/comments", {
                "body": "Decision: preserve the existing API in the compatibility layer.",
            })
            owner.gh("POST", f"/issues/{storage}/comments", {
                "body": "Decision: use SQLite for storage; this closes the storage choice.",
            })
            for number in (compatibility, storage):
                owner.gh("PATCH", f"/issues/{number}", {"state": "closed"})
            scan(2)
            try:
                _until(
                    "the dependent issue's real triage conversation to finish",
                    CONVERSATION_DEADLINE_S,
                    lambda: finished_conversation(first),
                    interval=20,
                )
            except AssertionError as exc:
                raise AssertionError(
                    f"{exc}; triage diagnostics: {triage_diagnostics(first)}"
                ) from exc
            first_labels, first_events = issue_state(first)
            assert "status/ready" in first_labels, (
                "closed prerequisite decisions did not resolve triage: "
                f"{first_labels}; triage diagnostics: {triage_diagnostics(first)}"
            )
            published_body = owner.gh("GET", f"/issues/{first}")["body"]
            assert "API" in published_body and "SQLite" in published_body, (
                "ready publication did not carry both answers from the closed "
                f"prerequisite comments: {published_body}"
            )
            assert not any(
                e.get("event") == "labeled"
                and (e.get("label") or {}).get("name") == "status/needs-decision"
                for e in first_events
            ), f"triage asked for another decision after both prerequisites closed: {first_events}"

            prerequisite = owner.gh("POST", "/issues", {
                "title": f"Completed API migration ({run_id})", "body": "API migration complete"
            })["number"]
            unresolved = owner.gh("POST", "/issues", {
                "title": f"Choose retention limit ({run_id})",
                "body": (
                    "Set the retention policy for customer records. We have conflicting "
                    "requirements: jurisdiction A requires deletion after 30 days, while "
                    "jurisdiction B requires 365-day retention. We do not know which "
                    "jurisdiction applies, and neither duration is a default. Do not choose "
                    "a duration. The product owner must identify the applicable jurisdiction "
                    "before this policy can be implemented."
                ),
            })["number"]
            owner.gh("POST", f"/issues/{unresolved}/dependencies", {
                "owner": org_repo.org, "repo": org_repo.full.split("/", 1)[1], "index": prerequisite,
            })
            scan(3)
            assert "status/blocked" in issue_state(unresolved)[0]
            owner.gh("POST", f"/issues/{prerequisite}/comments", {
                "body": "The API migration is complete; no retention choice was made.",
            })
            owner.gh("PATCH", f"/issues/{prerequisite}", {"state": "closed"})
            scan(4)
            try:
                _until(
                    "the unresolved-decision triage conversation to finish",
                    CONVERSATION_DEADLINE_S,
                    lambda: finished_conversation(unresolved),
                    interval=20,
                )
            except AssertionError as exc:
                raise AssertionError(
                    f"{exc}; triage diagnostics: {triage_diagnostics(unresolved)}"
                ) from exc
            unresolved_labels, _ = issue_state(unresolved)
            assert "status/needs-decision" in unresolved_labels, (
                "a distinct unanswered retention choice was hidden by the completed "
                f"prerequisite: {unresolved_labels}; "
                f"triage diagnostics: {triage_diagnostics(unresolved)}"
            )
            print(
                f"[e2e] run {run_id}, commit {commit}: resolved prerequisites -> ready; "
                "separate unresolved decision -> needs-decision"
            )
    except boxlib.NotRun as exc:
        _not_run(str(exc), "RUN_TRIAGE_ISSUE113_E2E")
    finally:
        box.cleanup()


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
