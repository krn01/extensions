"""Follow delivery progress and merge only independently accepted, current PRs on Forgejo."""

import hashlib
import json
import re
import time
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import quote

from github_client import (
    GitHubRepository,
    forgejo_paginate,
    run_repositories,
    timeline_events,
)


class MergeConflict(Exception):
    """The PR conflicts with the default branch; named in the hand-off marker."""


class DeliveryWatchdog(GitHubRepository):
    name = "github-delivery-watchdog"
    # Issue status (one exclusive status/ label per open issue) and the two
    # flags; each name can be overridden by the same-named config key.
    trigger_label = "status/ready"
    in_progress_label = "status/in-progress"
    blocked_label = "status/blocked"
    needs_decision_label = "status/needs-decision"
    operator_label = "needs-operator"
    stalled_label = "stalled"
    status_prefix = "status/"
    summary_title = "Waiting on the operator"
    stall_marker = "<!-- delivery-watchdog-stall:"
    review_marker = "<!-- delivery-watchdog-review:"
    tests_context = "software-factory/tests"
    review_context = "software-factory/review"
    dependency_marker = "<!-- delivery-watchdog-dependency:"

    def label(self, key):
        """The configured name of one label, by its attribute name."""
        return self.config.get(key, getattr(self, key))

    def base_head(self):
        # Forgejo's branch endpoint; the GitHub-style /git/ref/heads/ one is a 404.
        return self.gh("GET", f"/branches/{quote(self.base_branch, safe='/')}")[
            "commit"
        ]["id"]

    def report_update_failure(self, number, head_sha, base_sha, error):
        latest = self.gh("GET", f"/pulls/{number}")
        latest_head = (latest.get("head") or {}).get("sha")
        latest_base = self.base_head()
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
        """Every Forgejo Actions run on the exact head passed; errors fail closed."""
        runs = {}
        for run in self.workflow_runs(sha):
            if run["head_sha"] != sha:
                return False
            runs[run["id"]] = run
        latest = {}
        for run in sorted(
            runs.values(), key=lambda r: r["run_number"] or 0, reverse=True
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
        comparison = self.compare(self.base_branch, sha)
        behind = comparison["status"] in ("behind", "diverged") and comparison.get(
            "behind_by", 0
        )

        wip = re.match(r"\s*(wip|\[wip\])\b", pr.get("title") or "", re.I)
        if pr.get("mergeable") is False and not pr.get("draft") and not wip:
            # Right after the base moves or the branch is updated, Forgejo
            # answers False for about a second while it rechecks. A conflict
            # is only reported when the answer stands on a second read.
            time.sleep(self.config.get("conflict_recheck_seconds", 3))
            pr = self.gh("GET", f"/pulls/{number}")
            if pr["head"]["sha"] != sha:
                return None
        if pr.get("mergeable") is False and not pr.get("draft") and not wip:
            # Hand a conflict to the developer now, ready or not, without
            # touching the head. The comment is keyed by head and base, so an
            # unchanged scan adds none.
            return self.report_update_failure(
                number,
                sha,
                self.base_head(),
                MergeConflict("the PR does not merge cleanly into the base"),
            )
        if pr.get("draft"):
            return None
        statuses = self.statuses(sha)
        required = ("software-factory/tests", "software-factory/review")
        if not all(statuses.get(c) == "success" for c in required):
            return None
        if not all(
            value == "success" for value in statuses.values()
        ) or not self.ci_passed(sha):
            return None
        if behind:
            # Only a PR that is ready to merge is brought up to date: every
            # update is a new commit that needs both reviews and the tests
            # again, so updating a PR that is not about to merge is wasted work.
            # Update first, label after: a reviewer finishing on the old head
            # removes the trigger label, and a label added before the update
            # can be removed before the new head exists, so nobody reviews it.
            # No label when the update is skipped or raises; the next scan
            # evaluates whatever head is current.
            try:
                result = self.update_pull_branch(number, sha)
            except Exception as exc:  # noqa: BLE001 - report blocked refresh, never merge
                return self.report_update_failure(number, sha, self.base_head(), exc)
            if result.get("updated"):
                self.add_labels(
                    number,
                    [self.config.get("review_trigger_label", "openhands-review")],
                )
            return result
        if pr["mergeable"] is not True:
            return None
        if comparison["status"] not in ("ahead", "identical"):
            return None
        return self.merge_pull(number, sha, "squash")

    @staticmethod
    def timestamp(value):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    def delivery_branch(self, number):
        prefix = self.config.get("branch_prefix", "openhands/issue")
        return f"{prefix}-{number}"

    def latest_status_label_time(self, number):
        """When the issue last entered the developer's statuses (ready or in progress)."""
        names = {self.label("trigger_label"), self.label("in_progress_label")}
        events = self.issue_events(number)
        additions = [
            event["created_at"]
            for event in events
            if event.get("event") == "labeled"
            and (event.get("label") or {}).get("name") in names
        ]
        return max((self.timestamp(value) for value in additions), default=None)

    def branch_commit_time(self, branch):
        try:
            data = self.gh("GET", f"/branches/{quote(branch, safe='/')}")
        except HTTPError as exc:
            if exc.code == 404:
                return None
            raise
        return self.timestamp(data["commit"]["timestamp"])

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

    def stall_report_comment(self, number, episode):
        marker = f"{self.stall_marker}{episode}"
        return next(
            (
                comment
                for comment in self.watchdog_comments(number)
                # A report from before the stalled flag carries ownership
                # fields after the episode; it still reports this episode.
                if re.search(re.escape(marker) + r"(?:;[^>]*)? -->", comment.get("body", ""))
            ),
            None,
        )

    def flag_stalled(self, number, labels):
        """Add the stalled flag before a new report is posted.

        The flag goes first so a report that fails to post leaves no report,
        and the next scan posts it and adds the flag again (a no-op).
        """
        stalled = self.label("stalled_label")
        if stalled not in labels:
            self.add_labels(number, [stalled])
            labels.add(stalled)

    def report_stall(self, issue, labels, label_time, branch_time, now, label_event_found=True):
        number = issue["number"]
        episode = max(label_time, branch_time or label_time).isoformat()
        if self.stall_report_comment(number, episode):
            return
        idle_since = max(label_time, branch_time or label_time)
        hours = (now - idle_since).total_seconds() / 3600
        branch_exists = branch_time is not None
        no_event = (
            ""
            if label_event_found
            else " No status-label event was found, so the issue's creation time was used."
        )
        self.flag_stalled(number, labels)
        self.gh(
            "POST",
            f"/issues/{number}/comments",
            {"body": (
                f"No delivery activity for {hours:.1f} hours. The delivery branch "
                f"{'exists' if branch_exists else 'does not exist'}.{no_event} Please check the developer station.\n\n"
                f"{self.stall_marker}{episode} -->\n\n_This report was posted by the GitHub delivery watchdog._"
            )},
        )

    def developer_active(self, pulls, now, threshold):
        """Whether a developer pushed to, or the author commented on, a delivery PR lately.

        The watchdog cannot see developer conversations, so a developer working
        through a queue shows only as activity on its open delivery PRs.
        """
        prefix = re.escape(self.config.get("branch_prefix", "openhands/issue"))
        window = threshold * 3600
        for pr in pulls:
            if not re.fullmatch(prefix + r"-\d+", pr["head"]["ref"]):
                continue
            if (((pr.get("head") or {}).get("repo") or {}).get("full_name") or "").lower() != self.repository.lower():
                continue
            pushed = self.branch_commit_time(pr["head"]["ref"])
            if pushed and (now - pushed).total_seconds() <= window:
                return True
            author = (pr.get("user") or {}).get("login")
            for comment in self.issue_comments(pr["number"]):
                if (comment.get("user") or {}).get("login") != author:
                    continue
                if (now - self.timestamp(comment["created_at"])).total_seconds() <= window:
                    return True
        return False

    def check_issues(self):
        """Report stalled and overdue-blocked issues; one stalled-flag decision per issue.

        A ``status/ready`` or ``status/in-progress`` issue with no open delivery
        PR, no open prerequisite and no label or branch activity for
        ``stall_hours`` is a stall; a ``status/blocked`` issue whose
        prerequisite has been open for ``dependency_wait_hours`` is overdue.
        Each new report adds ``stalled``; ``stalled`` comes off only when
        neither condition holds. Only the watchdog writes ``stalled``, so
        removing it needs no proof of who added it.
        """
        now = datetime.now(timezone.utc)
        threshold = float(self.config.get("stall_hours", 4))
        wait = float(self.config.get("dependency_wait_hours", 72))
        working = {self.label("trigger_label"), self.label("in_progress_label")}
        pulls = self.gh_pages("/pulls?state=open")
        busy = None
        # A fork's pull request on the same branch name is not the delivery PR.
        open_pr_branches = {
            pr["head"]["ref"]
            for pr in pulls
            if (((pr.get("head") or {}).get("repo") or {}).get("full_name") or "").lower()
            == self.repository.lower()
        }
        failed = []
        for issue in self.open_issues():
            labels = {label["name"] for label in issue.get("labels", [])}
            number = issue["number"]
            branch = self.delivery_branch(number)
            try:
                flagged = False
                if self.label("blocked_label") in labels:
                    for overdue in self.overdue_prerequisites(issue, now, wait):
                        flagged = True
                        self.report_dependency(issue, labels, *overdue, now)
                if (
                    labels & working
                    and branch not in open_pr_branches
                    and self.dependencies_complete(issue)
                ):
                    label_time = self.latest_status_label_time(number)
                    label_event_found = label_time is not None
                    if not label_event_found:
                        label_time = self.timestamp(issue["created_at"])
                    branch_time = self.branch_commit_time(branch)
                    last_activity = max(label_time, branch_time or label_time)
                    if (now - last_activity).total_seconds() > threshold * 3600:
                        # Idle either way: a flag already raised stays. A
                        # developer busy on another delivery PR is working
                        # through its queue, so nothing new is reported.
                        flagged = True
                        if busy is None:
                            busy = self.developer_active(pulls, now, threshold)
                        if not busy:
                            self.report_stall(
                                issue, labels, label_time, branch_time, now,
                                label_event_found,
                            )
                if not flagged and self.label("stalled_label") in labels:
                    self.remove_label(number, self.label("stalled_label"))
            except Exception as exc:  # noqa: BLE001 - visible per-issue failure
                failed.append(number)
                print(json.dumps({"issue": number, "issue_check_error": type(exc).__name__}), flush=True)
        if failed:
            raise RuntimeError(f"issue check failed for issues {failed}")

    def factory_pulls(self):
        """Open, non-draft, same-repository PRs on the delivery branches."""
        prefix = re.escape(self.config.get("branch_prefix", "openhands/issue"))
        return [
            pr
            for pr in self.gh_pages("/pulls?state=open")
            if pr["base"]["ref"] == self.base_branch
            and re.fullmatch(prefix + r"-\d+", pr["head"]["ref"])
            and not pr.get("draft")
            and (((pr.get("head") or {}).get("repo") or {}).get("full_name") or "").lower()
            == self.repository.lower()
        ]

    @staticmethod
    def pushed_heads(events):
        """Each head SHA pushed to the PR with the time of its latest push."""
        heads = {}
        for event in events:
            if event.get("forgejo_type") != "pull_push":
                continue
            try:
                ids = json.loads(event.get("body") or "{}").get("commit_ids") or []
            except ValueError:
                continue
            for sha in ids:
                heads[sha] = max(heads.get(sha, event["created_at"]), event["created_at"])
        return heads

    def head_since(self, pr, pushes):
        sha = pr["head"]["sha"]
        if sha in pushes:
            return self.timestamp(pushes[sha])
        commit = self.gh("GET", f"/git/commits/{sha}")
        committed = self.timestamp(commit["commit"]["committer"]["date"])
        return max(self.timestamp(pr["created_at"]), committed)

    def unmet_results(self, sha, heads):
        """The required results not yet met on ``sha``: (context, state, description, station)."""
        details = {}
        for item in self._combined_statuses(sha):
            context = item.get("context")
            if context and context not in details:
                details[context] = {
                    "state": item.get("status") or item.get("state"),
                    "description": item.get("description") or "",
                }
        reviewer_prefix = self.review_context + "/"
        on_head = {c for c in details if c.startswith(reviewer_prefix)}
        earlier = set()
        for head in heads:
            if head != sha:
                earlier |= {
                    c for c in self.statuses(head) if c.startswith(reviewer_prefix)
                }
        required = [self.tests_context, self.review_context]
        required += sorted(on_head | earlier)
        if any(details.get(c, {}).get("state") == "failure" for c in required):
            return []
        every_reviewer_succeeded = bool(on_head) and all(
            details[c]["state"] == "success" for c in on_head
        )
        unmet = []
        for context in required:
            detail = details.get(context, {})
            if detail.get("state") == "success":
                continue
            if context == self.tests_context:
                station = "the acceptance station"
            elif context == self.review_context:
                station = (
                    "the acceptance station"
                    if every_reviewer_succeeded
                    else "the reviewer stations"
                )
            else:
                station = f"reviewer {context[len(reviewer_prefix):]}"
            unmet.append(
                (context, detail.get("state") or "missing", detail.get("description", ""), station)
            )
        return unmet

    def review_report_comment(self, number):
        return next(
            (
                comment
                for comment in self.watchdog_comments(number)
                if self.review_marker in comment.get("body", "")
            ),
            None,
        )

    def check_review_stalls(self):
        now = datetime.now(timezone.utc)
        threshold = float(
            self.config.get("review_stall_hours", self.config.get("stall_hours", 4))
        )
        failed = []
        for pr in self.factory_pulls():
            number = pr["number"]
            try:
                sha = pr["head"]["sha"]
                events = self.issue_events(number)
                pushes = self.pushed_heads(events)
                existing = self.review_report_comment(number)
                unmet = self.unmet_results(sha, pushes)
                waited = (now - self.head_since(pr, pushes)).total_seconds() / 3600
                if unmet and waited > threshold:
                    lines = "\n".join(
                        f"- `{c}`: {state}"
                        + (f" ({description})" if description else "")
                        + f"; can be acted on by {station}"
                        for c, state, description, station in unmet
                    )
                    digest = hashlib.sha256(
                        json.dumps(unmet).encode()
                    ).hexdigest()[:16]
                    text = (
                        f"Head `{sha}` has waited {waited:.1f} hours for required results:"
                        f"\n\n{lines}"
                    )
                    state = f"open;unmet={digest}"
                elif existing and f"head={sha};state=open" in existing["body"]:
                    text = f"The condition reported for head `{sha}` has cleared."
                    state = "cleared"
                elif existing and ";state=open" in existing["body"]:
                    old = re.search(r"head=([0-9a-f]+);state=open", existing["body"])
                    text = (
                        f"The head `{old.group(1)}` reported here is no longer current."
                    )
                    state = "stale"
                    sha = old.group(1)
                else:
                    continue
                body = (
                    f"{text}\n\n{self.review_marker}head={sha};state={state} -->\n\n"
                    "_This report was posted by the delivery watchdog._"
                )
                if existing is None:
                    self.gh("POST", f"/issues/{number}/comments", {"body": body})
                elif self.review_state(existing["body"]) != self.review_state(body):
                    self.gh("PATCH", f"/issues/comments/{existing['id']}", {"body": body})
            except Exception as exc:  # noqa: BLE001 - visible per-PR failure
                failed.append(number)
                print(json.dumps({"pr": number, "review_stall_error": type(exc).__name__}), flush=True)
        if failed:
            raise RuntimeError(f"review stall check failed for pull requests {failed}")

    def review_state(self, body):
        match = re.search(re.escape(self.review_marker) + r"(.*?) -->", body)
        return match.group(1) if match else None

    def dependency_numbers(self, issue):
        """Same-repository numbers named on the body's Depends on lines, in order."""
        numbers = []
        for line in re.findall(
            "^Depends on:\\s*(.+)$",
            issue.get("body") or "",
            re.MULTILINE | re.IGNORECASE,
        ):
            for number in re.findall("#(\\d+)", line):
                if number not in numbers:
                    numbers.append(number)
        return numbers

    def prerequisite(self, number):
        try:
            return self.gh("GET", f"/issues/{number}")
        except HTTPError as exc:
            if exc.code == 404:
                return None
            raise

    def dependency_start(self, blocked, number):
        """(when the wait began, whether a reference recorded it).

        Forgejo keeps no body edit history; it does write an ``issue_ref``
        entry on the prerequisite when the blocked issue's body names it.
        """
        times = [
            self.timestamp(item["created_at"])
            for item in self.gh_pages(f"/issues/{number}/timeline")
            if item.get("type") == "issue_ref"
            and ((item.get("ref_issue") or {}).get("number")) == blocked["number"]
            and (
                ((item["ref_issue"].get("repository") or {}).get("full_name") or "")
                .lower()
                in ("", self.repository.lower())
            )
        ]
        if times:
            return max(times), True
        return self.timestamp(blocked["created_at"]), False

    def dependency_report_comment(self, number, dependency, since):
        marker = f"{self.dependency_marker}{number};dep={dependency};since={since}"
        return next(
            (
                comment
                for comment in self.watchdog_comments(number)
                # A report from before the stalled flag carries ownership
                # fields after the wait start; it still reports this wait.
                if re.search(re.escape(marker) + r"(?:;[^>]*)? -->", comment.get("body", ""))
            ),
            None,
        )

    def dependency_owner(self, prerequisite):
        if prerequisite is None:
            return "no owner is recorded"
        assignees = [
            user["login"]
            for user in (prerequisite.get("assignees") or [])
            if user.get("login")
        ]
        if not assignees and (prerequisite.get("assignee") or {}).get("login"):
            assignees = [prerequisite["assignee"]["login"]]
        if assignees:
            return ", ".join(f"@{login}" for login in assignees)
        names = {label["name"] for label in prerequisite.get("labels") or []}
        if names & {self.label("operator_label"), self.label("needs_decision_label")}:
            return "the operator"
        if names & {self.label("trigger_label"), self.label("in_progress_label")}:
            return "the developer station"
        return "no owner is recorded"

    def overdue_prerequisites(self, issue, now, threshold):
        """(number, prerequisite, since, dated) for each prerequisite open too long."""
        overdue = []
        for dependency in self.dependency_numbers(issue):
            if self.completed_dependency(dependency):
                continue
            prerequisite = self.prerequisite(dependency)
            if prerequisite is None:
                since, dated = self.timestamp(issue["created_at"]), False
            else:
                since, dated = self.dependency_start(issue, dependency)
            if (now - since).total_seconds() > threshold * 3600:
                overdue.append((dependency, prerequisite, since, dated))
        return overdue

    def report_dependency(self, issue, labels, dependency, prerequisite, since, dated, now):
        number = issue["number"]
        stamp = since.isoformat()
        if self.dependency_report_comment(number, dependency, stamp):
            return
        hours = (now - since).total_seconds() / 3600
        source = (
            "since the issue's body first named it"
            if dated
            else "measured from the issue's creation time because no reference was recorded"
        )
        if prerequisite is None:
            what = f"#{dependency}, which was not found"
        else:
            what = f"#{dependency} ({prerequisite['title']}) {prerequisite['html_url']}"
        self.flag_stalled(number, labels)
        self.gh(
            "POST",
            f"/issues/{number}/comments",
            {"body": (
                f"This issue has depended on {what} for {hours:.1f} hours, {source}. "
                f"Who can resolve it: {self.dependency_owner(prerequisite)}.\n\n"
                f"{self.dependency_marker}{number};dep={dependency};since={stamp} -->\n\n"
                "_This report was posted by the GitHub delivery watchdog._"
            )},
        )

    def api_pages(self, path, params=None):
        return forgejo_paginate(
            self.token, path, params=params, base_url=self._base_url
        )

    def summary_label_id(self, owner, name, label):
        """The id of ``label`` in the summary repository or its organisation.

        None when neither has it: a repository without the issue statuses
        cannot be given one, by triage either.
        """
        ids = [
            item["id"]
            for item in self.api_pages(f"/repos/{owner}/{name}/labels")
            if item["name"] == label
        ]
        if not ids:
            try:
                ids = [
                    item["id"]
                    for item in self.api_pages(f"/orgs/{quote(owner, safe='')}/labels")
                    if item["name"] == label
                ]
            except HTTPError as exc:
                if exc.code != 404:
                    raise
        if len(ids) > 1:
            raise ValueError(f"Label {label!r} is ambiguous on {owner}/{name}")
        if not ids:
            print(json.dumps({"summary_status_label_missing": label}), flush=True)
            return None
        return ids[0]

    def update_operator_list(self):
        summary_repository = self.config.get("summary_repository", "krn01/openhands-factory")
        now = datetime.now(timezone.utc)
        today = now.date().isoformat()
        owner, name = summary_repository.split("/", 1)
        existing = self.api_pages(f"/repos/{owner}/{name}/issues", {"state": "all"})
        summaries = [
            item
            for item in existing
            if not item.get("pull_request") and item["title"] == self.summary_title
        ]
        open_summaries = [item for item in summaries if item["state"] == "open"]
        if len(open_summaries) > 1:
            raise ValueError("multiple open operator summary issues found")
        summary = open_summaries[0] if open_summaries else max(
            summaries, key=lambda item: item.get("updated_at", ""), default=None
        )
        # The summary is an open issue in a repository triage may serve: it
        # waits on the operator, so it carries status/needs-decision and is
        # never triaged. One with any status already keeps it.
        decision = self.label("needs_decision_label")
        if summary and not any(
            label["name"].startswith(self.status_prefix)
            for label in summary.get("labels") or []
        ):
            decision_id = self.summary_label_id(owner, name, decision)
            if decision_id is not None:
                self.api(
                    "POST",
                    f"/repos/{owner}/{name}/issues/{summary['number']}/labels",
                    body={"labels": [decision_id]},
                )
        if (
            summary
            and summary["state"] == "open"
            and f"<!-- delivery-watchdog-summary:{today} -->" in summary.get("body", "")
        ):
            return
        flags = [
            self.label("operator_label"),
            self.label("stalled_label"),
            decision,
        ]
        waiting = []
        repositories = self.config.get("repos") or [self.repository]
        for repository in repositories:
            found = {}
            for flag in flags:
                for item in self.api_pages(
                    f"/repos/{repository}/issues", {"state": "open", "labels": flag}
                ):
                    found.setdefault(item["number"], item)
            for number, item in found.items():
                if (
                    summary
                    and repository.casefold() == summary_repository.casefold()
                    and number == summary["number"]
                ):
                    continue
                # Forgejo ignores a labels filter naming a label the repository
                # lacks and returns every open item, so check the names here.
                names = [
                    flag for flag in flags
                    if flag in {label["name"] for label in item.get("labels") or []}
                ]
                if not names:
                    continue
                event_data = timeline_events(
                    self.api_pages(f"/repos/{repository}/issues/{number}/timeline")
                )
                since = []
                for flag in names:
                    times = [
                        self.timestamp(event["created_at"])
                        for event in event_data
                        if event.get("event") == "labeled"
                        and (event.get("label") or {}).get("name") == flag
                    ]
                    # Without a label event the item's creation time is its age.
                    since.append(max(times) if times else self.timestamp(item["created_at"]))
                # The item has waited since the oldest flag it still carries.
                waiting.append((min(since), item, names))
        waiting.sort(key=lambda entry: entry[0])
        lines = []
        for added, item, names in waiting:
            age_days = (now - added).total_seconds() / 86400
            line = (
                f"- [{item['title']}]({item['html_url']}) - "
                f"{', '.join(names)} - {age_days:.1f} days"
            )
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
            decision_id = self.summary_label_id(owner, name, decision)
            self.api(
                "POST",
                f"/repos/{owner}/{name}/issues",
                body={
                    "title": self.summary_title,
                    "body": body,
                    "labels": [] if decision_id is None else [decision_id],
                },
            )

    def run(self):
        errors = []
        try:
            self.check_issues()
        except Exception as exc:  # noqa: BLE001 - an issue read must not block accepted merges
            errors.append(exc)
            print(json.dumps({"issue_scan_error": type(exc).__name__}), flush=True)
        try:
            self.check_review_stalls()
        except Exception as exc:  # noqa: BLE001 - a review read must not block accepted merges
            errors.append(exc)
            print(json.dumps({"review_scan_error": type(exc).__name__}), flush=True)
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
            errors.append(exc)
            print(json.dumps({"operator_list_error": type(exc).__name__}), flush=True)
        if errors:
            # The merge pass has run; a failed read or write still fails the run.
            raise RuntimeError(f"watchdog scan failed: {len(errors)} error(s)") from errors[0]


if __name__ == "__main__":
    run_repositories(DeliveryWatchdog)
