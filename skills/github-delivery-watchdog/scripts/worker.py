"""Follow delivery progress and merge only independently accepted, current PRs."""

import json
import re
from urllib.error import HTTPError

from github_client import GitHubRepository, run_repositories


class DeliveryWatchdog(GitHubRepository):
    name = "github-delivery-watchdog"

    def report_update_failure(self, number, head_sha, base_sha, error):
        latest = self.gh("GET", f"/pulls/{number}")
        latest_head = (latest.get("head") or {}).get("sha")
        latest_base = self.gh(
            "GET", f"/git/ref/heads/{self.base_branch}"
        )["object"]["sha"]
        if latest_head != head_sha or latest_base != base_sha:
            return {"stale": True, "reevaluate": True}
        reason = (
            f"http-{error.code}"
            if isinstance(error, HTTPError)
            else type(error).__name__
        )
        marker = (
            "<!-- factory-branch-update-blocked:"
            f"{head_sha}:{base_sha}:{reason} -->"
        )
        comments = self.gh_pages(f"/issues/{number}/comments")
        if any(marker in (comment.get("body") or "") for comment in comments):
            return {"blocked": True, "deduplicated": True}
        self.comment(
            number,
            "⚠️ **Managed branch refresh is blocked.** The watchdog could not "
            "update this PR branch against the current default branch. The "
            "head is unchanged and review/acceptance must wait. The owning "
            "developer automation should resolve the conflict or restore the "
            "required GitHub update permission, then push or retry.\n\n"
            f"Head: `{head_sha}`; base: `{base_sha}`; update result: `{reason}`.\n\n"
            f"{marker}",
        )
        return {"blocked": True, "deduplicated": False}

    def ci_passed(self, sha):
        """Actions read works with fine-grained PATs; permission errors fail closed."""
        runs = {}
        for page in range(1, 11):
            result = self.gh(
                "GET", f"/actions/runs?head_sha={sha}&per_page=100&page={page}"
            )
            for run in result["workflow_runs"]:
                if run["head_sha"] != sha:
                    return False
                runs[run["id"]] = run
            if len(result["workflow_runs"]) < 100:
                if result["total_count"] != len(runs):
                    return False
                latest = {}
                for run in sorted(
                    runs.values(), key=lambda r: r["run_number"], reverse=True
                ):
                    # A newer execution supersedes the same workflow trigger,
                    # but a passing push must not hide a failing PR workflow.
                    latest.setdefault(
                        (run["workflow_id"], run["event"], run["head_branch"]), run
                    )
                return set(self.config.get("required_workflow_ids", [])) <= {
                    r["workflow_id"] for r in latest.values()
                } and all(
                    r["status"] == "completed" and r["conclusion"] == "success"
                    for r in latest.values()
                )
        return False

    def merge(self, number, sha):
        pr = self.gh("GET", f"/pulls/{number}")
        prefix = re.escape(self.config.get("branch_prefix", "openhands/issue"))
        head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
        if not (
            pr["state"] == "open"
            and (head_repo or "").casefold() == self.repository.casefold()
            and pr["base"]["ref"] == self.base_branch
            and re.fullmatch(prefix + r"-\d+", pr["head"]["ref"])
            and pr["head"]["sha"] == sha
        ):
            return None
        comparison = self.gh("GET", f"/compare/{self.base_branch}...{sha}")
        if comparison["status"] in ("behind", "diverged"):
            label = self.config.get("trigger_label", "openhands-review")
            if label not in {item["name"] for item in pr.get("labels", [])}:
                self.gh("POST", f"/issues/{number}/labels", {"labels": [label]})
            try:
                return self.gh(
                    "PUT", f"/pulls/{number}/update-branch", {"expected_head_sha": sha}
                )
            except Exception as exc:  # noqa: BLE001 - report blocked refresh, never merge
                base_sha = (comparison.get("base_commit") or {}).get("sha")
                if base_sha is None:
                    base_sha = self.gh("GET", f"/git/ref/heads/{self.base_branch}")[
                        "object"
                    ]["sha"]
                return self.report_update_failure(
                    number, sha, base_sha, exc
                )
        if not (
            pr["head"]["sha"] == sha
            and not pr["draft"]
            and pr["mergeable"] is True
        ):
            return None
        statuses = self.statuses(sha)
        required = ("software-factory/tests", "software-factory/review")
        if not all(statuses.get(c) == "success" for c in required):
            return None
        if not all(
            value == "success" for value in statuses.values()
        ) or not self.ci_passed(sha):
            return None
        if comparison["status"] not in ("ahead", "identical"):
            return None
        return self.gh(
            "PUT", f"/pulls/{number}/merge", {"sha": sha, "merge_method": "squash"}
        )

    def run(self):
        for pr in self.gh_pages("/pulls?state=open"):
            try:
                result = self.merge(pr["number"], pr["head"]["sha"])
            except Exception as exc:  # noqa: BLE001 - one PR must not block other repositories
                # A conflict, permission failure, or unavailable API cannot
                # authorize a merge or prevent checking unrelated pull requests.
                result = {
                    "error": type(exc).__name__,
                    "status": getattr(exc, "code", None),
                }
            print(json.dumps({"pr": pr["number"], "merge": result}), flush=True)


if __name__ == "__main__":
    run_repositories(DeliveryWatchdog)
