"""Follow delivery progress and merge only independently accepted, current PRs."""

import json
import re
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import quote

from github_client import GitHubRepository, run_repositories


class DeliveryWatchdog(GitHubRepository):
    name = "github-delivery-watchdog"
    trigger_label = "ready-for-dev"
    operator_label = "needs-operator"
    stall_marker = "<!-- delivery-watchdog-stall:"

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
        if not (
            pr["state"] == "open"
            and pr["head"]["sha"] == sha
            and pr["base"]["ref"] == self.base_branch
            and re.fullmatch(prefix + r"-\d+", pr["head"]["ref"])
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
        comparison = self.gh("GET", f"/compare/{self.base_branch}...{sha}")
        if comparison["status"] in ("behind", "diverged") and comparison.get(
            "behind_by", 0
        ):
            self.gh(
                "POST",
                f"/issues/{number}/labels",
                {
                    "labels": [
                        self.config.get("review_trigger_label", "openhands-review")
                    ]
                },
            )
            return self.gh(
                "PUT", f"/pulls/{number}/update-branch", {"expected_head_sha": sha}
            )
        if comparison["status"] not in ("ahead", "identical"):
            return None
        return self.gh(
            "PUT", f"/pulls/{number}/merge", {"sha": sha, "merge_method": "squash"}
        )

    @staticmethod
    def timestamp(value):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    def delivery_branch(self, number):
        prefix = self.config.get("branch_prefix", "openhands/issue")
        return f"{prefix}-{number}"

    def latest_trigger_label_time(self, number):
        trigger_label = self.config.get("trigger_label", self.trigger_label)
        events = self.gh_pages(f"/issues/{number}/events")
        additions = [
            event["created_at"]
            for event in events
            if event.get("event") == "labeled"
            and (event.get("label") or {}).get("name") == trigger_label
        ]
        return max((self.timestamp(value) for value in additions), default=None)

    def branch_commit_time(self, branch):
        try:
            data = self.gh("GET", f"/branches/{quote(branch, safe='/')}")
        except HTTPError as exc:
            if exc.code == 404:
                return None
            raise
        return self.timestamp(data["commit"]["commit"]["committer"]["date"])

    def issue_comments(self, number):
        return self.gh_pages(f"/issues/{number}/comments")

    def authenticated_login(self):
        if not hasattr(self, "watchdog_login"):
            self.watchdog_login = self.api("GET", "/user")["login"]
        return self.watchdog_login

    def watchdog_comments(self, number):
        return [
            comment
            for comment in self.issue_comments(number)
            if (comment.get("user") or {}).get("login") == self.authenticated_login()
        ]

    def has_stall_report(self, number, episode):
        return self.stall_report_comment(number, episode) is not None

    def stall_report_comment(self, number, episode):
        marker = re.compile(
            re.escape(f"{self.stall_marker}{episode};added=")
            + r"(?:true|false)(?:;event=\d+)? -->"
        )
        return next(
            (
                comment
                for comment in self.watchdog_comments(number)
                if marker.search(comment.get("body", ""))
            ),
            None,
        )

    def add_operator_label(self, number, comment):
        self.gh("POST", f"/issues/{number}/labels", {"labels": [self.operator_label]})
        event_id = self.current_operator_label_event_id(number)
        if event_id is None:
            raise ValueError("operator label event was not recorded")
        comment_body = re.sub(
            r";added=true(?:;event=\d+)? -->",
            f";added=true;event={event_id} -->",
            comment["body"],
        )
        self.gh(
            "PATCH",
            f"/issues/comments/{comment['id']}",
            {"body": comment_body},
        )

    def report_stall(self, issue, label_time, branch_time, now):
        number = issue["number"]
        episode = max(label_time, branch_time or label_time).isoformat()
        labels = {label["name"] for label in issue.get("labels", [])}
        report = self.stall_report_comment(number, episode)
        if report:
            if (
                self.operator_label not in labels
                and ";added=true" in report.get("body", "")
                and ";event=" not in report.get("body", "")
            ):
                self.add_operator_label(number, report)
            return
        idle_since = max(label_time, branch_time or label_time)
        hours = (now - idle_since).total_seconds() / 3600
        branch_exists = branch_time is not None
        operator_label_added = self.operator_label not in labels
        comment = self.gh(
            "POST",
            f"/issues/{number}/comments",
            {"body": (
                f"No delivery activity for {hours:.1f} hours. The delivery branch "
                f"{'exists' if branch_exists else 'does not exist'}. Please check the developer station.\n\n"
                f"{self.stall_marker}{episode};added={str(operator_label_added).lower()} -->\n\n_This report was posted by the GitHub delivery watchdog._"
            )},
        )
        if self.operator_label not in labels:
            self.add_operator_label(number, comment)

    def check_stalled_issues(self):
        now = datetime.now(timezone.utc)
        threshold = float(self.config.get("stall_hours", 4))
        open_pr_branches = {
            pr["head"]["ref"] for pr in self.gh_pages("/pulls?state=open")
        }
        for issue in self.open_issues():
            labels = {label["name"] for label in issue.get("labels", [])}
            number = issue["number"]
            branch = self.delivery_branch(number)
            try:
                if branch in open_pr_branches:
                    if self.operator_label in labels and self.has_watchdog_operator_label(
                        number
                    ):
                        self.gh(
                            "DELETE",
                            f"/issues/{number}/labels/{quote(self.operator_label)}",
                        )
                    continue
                if self.config.get("trigger_label", self.trigger_label) not in labels:
                    continue
                if not self.dependencies_complete(issue):
                    continue
                label_time = self.latest_trigger_label_time(number)
                if label_time is None:
                    raise ValueError("trigger-label addition time is unavailable")
                branch_time = self.branch_commit_time(branch)
                last_activity = max(label_time, branch_time or label_time)
                if (now - last_activity).total_seconds() > threshold * 3600:
                    self.report_stall(issue, label_time, branch_time, now)
            except Exception as exc:  # noqa: BLE001 - visible per-issue failure
                print(json.dumps({"issue": number, "stall_error": type(exc).__name__}), flush=True)

    def has_watchdog_operator_label(self, number):
        event_id = self.current_operator_label_event_id(number)
        if event_id is None:
            return False
        marker = re.compile(r"delivery-watchdog-stall:[^>]*;added=true;event=(\d+) -->")
        return any(
            match and int(match.group(1)) == event_id
            for comment in self.watchdog_comments(number)
            if (match := marker.search(comment.get("body", "")))
        )

    def current_operator_label_event_id(self, number):
        events = self.gh_pages(f"/issues/{number}/events")
        label_events = [
            event
            for event in events
            if event.get("event") in ("labeled", "unlabeled")
            and (event.get("label") or {}).get("name") == self.operator_label
        ]
        if not label_events:
            return None
        latest = max(
            label_events,
            key=lambda event: (self.timestamp(event["created_at"]), event["id"]),
        )
        if (
            latest["event"] == "labeled"
            and (latest.get("actor") or {}).get("login") == self.authenticated_login()
        ):
            return latest["id"]
        return None

    def api_pages(self, path, params=None):
        results = []
        query = dict(params or {})
        query.setdefault("per_page", 100)
        for page in range(1, 101):
            query["page"] = page
            batch = self.api("GET", path, params=query)
            if not isinstance(batch, list):
                raise TypeError("Expected a paginated GitHub list")
            results.extend(batch)
            if len(batch) < query["per_page"]:
                return results
        raise RuntimeError("GitHub pagination exceeded limit")

    def update_operator_list(self):
        summary_repository = self.config.get("summary_repository", "krn01/openhands-factory")
        now = datetime.now(timezone.utc)
        today = now.date().isoformat()
        owner, name = summary_repository.split("/", 1)
        existing = self.api_pages(f"/repos/{owner}/{name}/issues", {"state": "all"})
        summaries = [
            item
            for item in existing
            if "pull_request" not in item and item["title"] == "Waiting on the operator"
        ]
        open_summaries = [item for item in summaries if item["state"] == "open"]
        if len(open_summaries) > 1:
            raise ValueError("multiple open operator summary issues found")
        summary = open_summaries[0] if open_summaries else max(
            summaries, key=lambda item: item.get("updated_at", ""), default=None
        )
        if (
            summary
            and summary["state"] == "open"
            and f"<!-- delivery-watchdog-summary:{today} -->" in summary.get("body", "")
        ):
            return
        waiting = []
        repositories = self.config.get("repos") or [self.repository]
        for repository in repositories:
            items = self.api_pages(
                f"/repos/{repository}/issues", {"state": "open", "labels": self.operator_label}
            )
            for item in items:
                event_data = self.api_pages(
                    f"/repos/{repository}/issues/{item['number']}/events"
                )
                times = [
                    self.timestamp(event["created_at"])
                    for event in event_data
                    if event.get("event") == "labeled"
                    and (event.get("label") or {}).get("name") == self.operator_label
                ]
                if not times:
                    raise ValueError(
                        f"operator label age unavailable for {repository}#{item['number']}"
                    )
                waiting.append((max(times), item, repository))
        waiting.sort(key=lambda entry: entry[0])
        lines = []
        for added, item, repository in waiting:
            age_days = (now - added).total_seconds() / 86400
            line = f"- [{item['title']}]({item['html_url']}) - {age_days:.1f} days"
            lines.append(f"**{line}**" if age_days > 2 else line)
        body = "\n".join(lines) if lines else "Nothing is waiting on the operator."
        body += f"\n\n<!-- delivery-watchdog-summary:{today} -->"
        if summary:
            self.api(
                "PATCH",
                f"/repos/{owner}/{name}/issues/{summary['number']}",
                body={"body": body, "state": "open"},
            )
        else:
            self.api("POST", f"/repos/{owner}/{name}/issues", body={"title": "Waiting on the operator", "body": body})

    def run(self):
        try:
            self.check_stalled_issues()
        except Exception as exc:  # noqa: BLE001 - a stall read must not block accepted merges
            print(json.dumps({"stall_scan_error": type(exc).__name__}), flush=True)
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
        try:
            self.update_operator_list()
        except Exception as exc:  # noqa: BLE001 - never replace known list on partial reads
            print(json.dumps({"operator_list_error": type(exc).__name__}), flush=True)


if __name__ == "__main__":
    run_repositories(DeliveryWatchdog)
