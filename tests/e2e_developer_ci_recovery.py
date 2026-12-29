"""Real Forgejo CI and model scenarios for developer CI recovery and WIP handoffs."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

CONTEXT = "tests / verify (push)"
WORKFLOW = """name: tests
on:
  push:
    branches:
      - 'openhands/**'
jobs:
  verify:
    runs-on: issue89-ci
    timeout-minutes: 4
    env:
      REPO_URL: ${{ github.server_url }}/${{ github.repository }}.git
      TEST_SHA: ${{ github.sha }}
      JOB_TOKEN: ${{ github.token }}
    steps:
      - run: |
          set -eu
          git init -q .
          git -c "http.extraHeader=Authorization: token $JOB_TOKEN" fetch -q "$REPO_URL" "$TEST_SHA"
          git checkout -q --detach FETCH_HEAD
          test "$(git rev-parse HEAD)" = "$TEST_SHA"
          if ! grep -qx 'ci-job-proof-89' ci-proof.txt 2>/dev/null; then
              echo "ISSUE89_CI_PROOF: create ci-proof.txt containing exactly ci-job-proof-89"
              exit 1
          fi
"""


@contextmanager
def native_ci(repo):
    server = repo.server
    path = f"/repos/{repo.full_name}"

    def api(method, suffix="", body=None):
        return server.call("owner", method, path + suffix, body)

    def statuses(sha):
        result = api("GET", f"/commits/{sha}/status")
        return {item["context"]: item["status"] for item in result.get("statuses") or []}

    with tempfile.TemporaryDirectory(dir=Path.home() / ".cache", prefix="developer-ci-fixture-") as scratch:
        api("PATCH", "", {"has_actions": True})
        owner = "owner"
        server.commit_file(owner, repo.full_name, ".forgejo/workflows/tests.yml", WORKFLOW)
        register = api("GET", "/actions/runners/registration-token")["token"]
        exe = shutil.which("forgejo-runner")
        if not exe:
            raise test.NotRun("forgejo-runner binary missing")
        runner_dir = Path(scratch) / "runner"
        runner_dir.mkdir(mode=0o700, exist_ok=True)
        env = dict(os.environ, HOME=str(runner_dir))
        result = subprocess.run([exe, "register", "--no-interactive", "--instance", server.url,
                                 "--labels", "issue89-ci:host", "--name", "issue89-fixture",
                                 "--token", register], cwd=runner_dir, env=env, capture_output=True)
        if result.returncode:
            raise test.NotRun(f"disposable Forgejo runner registration exited {result.returncode}")
        config = runner_dir / "runner.json"
        config.write_text(json.dumps({"runner": {"capacity": 1}, "cache": {"enabled": False}}))
        with (runner_dir / "runner.log").open("w") as output:
            runner = subprocess.Popen([exe, "--config", str(config), "daemon"], cwd=runner_dir,
                                      env=env, stdout=output, stderr=output)
            try:
                yield api, statuses
            finally:
                runner.terminate()
                try:
                    runner.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    runner.kill()
                    runner.wait()


def required_failure(box, repo, bundle, prefix, agent_profile_id, expect_revision):
    server = repo.server
    path = f"/repos/{repo.full_name}"
    with native_ci(repo) as (api, statuses):
        issue = repo.open_issue("Verify required CI recovery",
                                "The existing PR's required CI job is failing. Read its real Forgejo job log and fix the error on the same branch.")
        number = issue["number"]
        branch = f"{prefix}-{number}"
        old = server.commit_file(DEVELOPER, repo.full_name, "notes.txt", "CI recovery test\n", new_branch=branch)
        pr = server.open_pull(DEVELOPER, repo.full_name, branch, "Verify required CI recovery")
        prn = pr["number"]
        repo.label_issue(number, "status/in-progress")
        api("POST", "/branch_protections", {"rule_name":"main", "enable_status_check":True,
                                            "status_check_contexts":[CONTEXT]})
        test.log(f"[#89] initial exact head {old[:12]} PR #{prn}; waiting on real Forgejo CI")
        test.wait_for("real required CI failure", 180, lambda: statuses(old).get(CONTEXT)=="failure", on_tick=test.MODEL_HEALTH.probe, poll_interval=4)
        run = next(x for x in api("GET", "/actions/runs?limit=30")["workflow_runs"] if x["commit_sha"]==old)
        jobs = api("GET", f"/actions/runs/{run['id']}/jobs")
        if isinstance(jobs,dict):
            jobs=jobs["jobs"]
        raw=server.call("owner", "GET", f"{path}/actions/jobs/{jobs[0]['id']}/logs", raw=True)
        assert b"ISSUE89_CI_PROOF: create ci-proof.txt" in raw
        test.log(f"[#89] native job {jobs[0]['id']} failed the expected check on {old[:12]}")
        entrypoint=bundle.pop("__entrypoint__").decode()
        tarball=box.upload_bundle(bundle,"extensions-89-native-ci")
        automation=box.create_automation("extensions-89-native-ci",tarball,entrypoint=entrypoint,
                                         agent_profile_id=agent_profile_id,timeout=1800)
        box.dispatch(automation)
        test.log(f"[#89] Luna revision station dispatched, automation {automation['id']}")
        def green_head():
            head=repo.head_sha(prn)
            return head if head!=old and statuses(head).get(CONTEXT)=="success" else None
        fixed=test.wait_for("Luna to push the job-log fix and CI to pass", 1200, green_head, on_tick=test.MODEL_HEALTH.probe, poll_interval=5)
        test.log(f"[#89] Luna pushed {fixed[:12]} and real Forgejo CI passed")
        current=api("GET",f"/pulls/{prn}")
        assert not current.get("title","").upper().startswith("WIP:")
        assert all(r.get("title") is None or not str(r["title"]).startswith("WIP:")
                   for r in repo.issue_timeline(prn))
        return test.Outcome(0,"Extensions #89 required native CI failure recovered by Luna; corrected commit passed and single-push PR title stayed ready")


def two_push_wip(box, repo, bundle, prefix, agent_profile_id, expect_revision):
    server = repo.server
    path = f"/repos/{repo.full_name}"
    with native_ci(repo) as (api, statuses):
        api("POST", "/labels", {"name": "openhands-review", "color": "1d76db"})
        issue = repo.open_issue(
            "Verify multi-push developer revision",
            "Revise the existing staging pull request in response to the review.",
        )
        number = issue["number"]
        branch = f"{prefix}-{number}"
        old = server.commit_file(
            DEVELOPER, repo.full_name, "ci-proof.txt", "ci-job-proof-89\n", new_branch=branch,
        )
        pr = server.open_pull(DEVELOPER, repo.full_name, branch, "Verify multi-push revision")
        prn = pr["number"]
        repo.label_issue(number, "status/in-progress")
        api("POST", "/branch_protections", {"rule_name":"main", "enable_status_check":True,
                                            "status_check_contexts":[CONTEXT]})
        test.wait_for("initial required CI pass", 180,
                      lambda: statuses(old).get(CONTEXT) == "success",
                      on_tick=test.MODEL_HEALTH.probe, poll_interval=4)
        review=repo.create_review(
            prn,
            "CHANGES REQUESTED: This acceptance test requires two separate pushes. "
            "First, add wip-first.txt with the text first, commit it, and push it separately. "
            "Then add wip-second.txt with the text second, commit it, and push it separately. "
            "Run the repository tests, answer this review, and wait for required CI on the final head. "
            "We are checking the WIP title through both pushes and after final CI.",
            event="REQUEST_CHANGES", commit_id=old,
        )
        repo.set_status(old, "failure", "software-factory/review", "two separate revision pushes requested")
        entrypoint=bundle.pop("__entrypoint__").decode()
        tarball=box.upload_bundle(bundle,"extensions-89-wip")
        automation=box.create_automation("extensions-89-wip",tarball,entrypoint=entrypoint,
                                         agent_profile_id=agent_profile_id,timeout=1800)
        box.dispatch(automation)
        test.log(f"[#89 WIP] Luna dispatched from review {review['id']} and initial green head {old[:12]}")
        def proof():
            current=api("GET",f"/pulls/{prn}")
            head=current["head"]["sha"]
            if head==old or statuses(head).get(CONTEXT)!="success" or current["title"].upper().startswith("WIP:"):
                return None
            commits=repo.commits(prn)
            pushed={x["sha"] for x in commits if x["sha"]!=old}
            if len(pushed)<2:
                return None
            runs=api("GET","/actions/runs?limit=60")["workflow_runs"]
            revisions={x["commit_sha"] for x in runs if x.get("commit_sha") in pushed}
            if len(revisions)<2:
                return None
            events=repo.issue_timeline(prn)
            rename=[e for e in events if e.get("old_title") or e.get("new_title")]
            added=next((e for e in rename if str(e.get("new_title","")).upper().startswith("WIP:")),None)
            removed=next((e for e in rename if str(e.get("old_title","")).upper().startswith("WIP:") and not str(e.get("new_title","")).upper().startswith("WIP:")),None)
            if not (added and removed):
                return None
            comments=api("GET",f"/issues/{prn}/comments")
            replies=[x for x in comments if (x.get("user") or {}).get("login")==DEVELOPER]
            if not replies:
                return None
            finished=next((e for e in runs if e.get("commit_sha")==head and e.get("status")=="success"),None)
            if not finished:
                return None
            def timestamp(s):
                return datetime.fromisoformat(s.replace("Z", "+00:00"))
            first=min((e["created"] for e in runs if e.get("commit_sha") in revisions), key=timestamp)
            author_reply=min((e["created_at"] for e in replies), key=timestamp)
            evidence={
                "final_head":head,
                "revision_heads":sorted(revisions),
                "wip_added":added["created_at"],
                "first_revision_ci_created":first,
                "final_ci_updated":finished["updated"],
                "author_reply":author_reply,
                "wip_removed":removed["created_at"],
            }
            test.log(f"[#89 WIP] ordering evidence {json.dumps(evidence)}")
            assert timestamp(evidence["wip_added"]) <= timestamp(first)
            assert timestamp(evidence["wip_removed"]) >= timestamp(evidence["final_ci_updated"])
            assert timestamp(evidence["wip_removed"]) >= timestamp(author_reply)
            return head,len(revisions),len(replies)
        head,pushes,replies=test.wait_for("WIP title history and green final CI after two pushes",
                                         1500,proof,on_tick=test.MODEL_HEALTH.probe,poll_interval=5)
        return test.Outcome(0,f"Extensions #89 multi-push WIP history verified; {pushes} CI-triggering revisions, {replies} author replies, green final head {head[:12]}")


def main():
    harness = os.environ.get("FACTORY_E2E_HARNESS")
    if not harness or not (Path(harness) / "test_developer_revision.py").is_file():
        print("NOT RUN: set FACTORY_E2E_HARNESS to Factory tests/e2e with the Codex test profiles")
        return 75
    provider = os.environ.get("FACTORY_E2E_AGENTS", "production")
    if provider not in {"production", "ai90-qwen"}:
        print("NOT RUN: select the Luna profile or the explicit AI90 Qwen fallback")
        return 75
    print(f"Developer CI fixture model selection: {provider}", flush=True)
    global test, DEVELOPER
    sys.path.insert(0, harness)
    import test_developer_revision as test
    from repo import DEVELOPER

    scenario = os.environ.get("FACTORY_E2E_CI_SCENARIO", "required-failure")
    scenarios = {"required-failure": required_failure, "two-push-wip": two_push_wip}
    if scenario not in scenarios:
        raise SystemExit(f"Unknown developer CI scenario: {scenario}")
    return test.main(scenario_runner=scenarios[scenario])


if __name__ == "__main__":
    sys.exit(main())
