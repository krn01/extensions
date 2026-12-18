"""Select ready GitHub work and delegate each subject to a sandboxed agent."""

import json
import re
from urllib.parse import quote

import main as workflow
from agent_conversation import AgentConversationDispatcher, budget_prompt_note
from github_client import GitHubRepository, is_cloud_run, run_repositories

# Where the implementing agent keeps its checkout: a subdirectory of the
# conversation's working directory, never the working directory itself.
CHECKOUT_DIR = "repo"



def revision_delivery_key(head_sha, reviews):
    """Delivery key for revising a PR at ``head_sha``: the head plus the ids of the
    reviews on that head that currently request changes, so a new or repeated
    request re-delivers while the head is unchanged. Reviews on other heads and
    approvals do not change the key."""
    requesting = sorted(
        str(r.get("id"))
        for r in reviews or []
        if r.get("commit_id") == head_sha
        and (
            r.get("state") == "CHANGES_REQUESTED"
            or "CHANGES REQUESTED" in (r.get("body") or "")
        )
    )
    return f"{head_sha}:cr:{','.join(requesting)}" if requesting else head_sha


class IssueToPR(GitHubRepository):
    name = "github-issue-to-pr"
    # Class-level defaults so the budget attributes exist even when a test
    # harness builds this object without running __init__. They mean "no budget
    # watch": the station then behaves exactly as it did before issue #10.
    budget_watch = False
    max_iterations = None

    def __init__(self, *args, dispatcher=None, **kwargs):
        super().__init__(*args, dispatcher=dispatcher, **kwargs)
        # The per-run step budget this station launches conversations under and
        # watches them against (issue #10). Read once so every conversation a
        # tick starts and warns shares one limit. An invalid config raises
        # BudgetConfigError here, before any conversation is started or messaged.
        # A dispatcher without budget watching - a Cloud run, or a test harness -
        # leaves the budget off and the station behaves as it did before this
        # feature.
        self.dispatcher = dispatcher
        self.budget_watch = bool(getattr(dispatcher, "budget_watch", False))
        self.max_iterations = (
            dispatcher.max_iterations if self.budget_watch else None
        )

    def _workspace_instructions(self, branch, revision):
        token = self.token_name
        if revision:
            checkout = f"check out the existing remote branch `{branch}`"
        else:
            checkout = (
                f"create and check out `{branch}` from the repository's base branch"
            )
        if is_cloud_run():
            # OpenHands initializes a Git repository in a conversation's working
            # directory, so the repository cannot be cloned into it.
            return (
                "Clone the repository into a new directory with "
                f"`GH_TOKEN=${{{token}}} gh repo clone {self.repository} repo` and "
                f"work inside it, then {checkout}. "
                "Keep the remote free of embedded credentials."
            )
        # Locally every issue gets a working directory of its own, so a
        # resumed issue returns to the checkout it left. Keep the clone in a
        # subdirectory: the agent runtime loads plugins, hooks and skills from
        # the working directory root.
        return (
            f"Do all Git work in a `{CHECKOUT_DIR}/` subdirectory of your working "
            "directory, never in the working directory itself. Clone the "
            f"repository with `GH_TOKEN=${{{token}}} gh repo clone "
            f"{self.repository} {CHECKOUT_DIR}`, then {checkout}. "
            "Keep the remote free of embedded credentials."
        )

    def _prompt(
        self, issue, branch, base_branch, base_sha, *, revision=None, conflict=False
    ):
        review_label = self.config.get("review_label", "openhands-review")
        prompt = workflow._build_implementation_prompt(
            self.repository,
            issue,
            {
                "id": issue.get("updated_at", "?"),
                "created_at": issue.get("updated_at", "?"),
            },
            branch,
            base_branch,
            base_sha,
            workspace_instructions=self._workspace_instructions(branch, revision),
            github_token_secret=self.token_name,
        )
        if revision:
            prompt = (
                f"Revise existing PR #{revision['number']} at exact head "
                f"`{revision['head']['sha']}`. Read its current reviews, inline "
                "comments, discussion, and failing checks directly from GitHub. "
                "Address each current finding or explain with evidence why no code "
                "change is warranted. Push revisions to the existing branch; do not "
                "open another pull request. After responding, remove and reapply the "
                f"`{review_label}` label so the exact new head is reviewed. If no code "
                "change is needed, post that evidence on the PR before reapplying it. "
                "Before editing or pushing, verify the PR still targets this exact "
                "branch and head; if either changed, do not write to the branch and "
                "report the mismatch on the PR.\n\n"
                + prompt
            )
            if conflict:
                prompt = (
                    f"PR #{revision['number']} conflicts with `{base_branch}`, so it "
                    "cannot merge. Resolve that first: fetch the base branch, rebase "
                    f"`{branch}` onto it, resolve each conflict by reading both sides "
                    "and keeping the intent of this issue and of the changes already "
                    "on the base branch, re-run the repository's tests, and push with "
                    f"`git push --force-with-lease origin {branch}` (this branch "
                    "only; never force-push another branch). If you cannot resolve a "
                    "conflict with confidence, leave the branch as it is and comment "
                    "on the PR with the conflicting files and what you tried. Then "
                    "address any review findings.\n\n" + prompt
                )
        else:
            prompt += (
                f"\n\nAfter opening the pull request, add the `{review_label}` label so "
                "the independent reviewer checks its exact head."
            )
        if self.budget_watch and self.max_iterations is not None:
            # The conversation runs under this per-run limit and is watched
            # against it, so it is told the limit and that running out loses
            # everything not pushed (issue #10).
            prompt = budget_prompt_note(self.max_iterations) + prompt
        return prompt

    def _submit(
        self,
        repository_id,
        issue,
        branch,
        base_branch,
        base_sha,
        *,
        revision=None,
        conflict=False,
    ):
        revision_sha = revision["head"]["sha"] if revision else None
        key = revision_sha or issue.get("updated_at") or str(issue["number"])
        if revision_sha:
            # A revision is delivered once per head. If the developer's turn pushes
            # nothing, a later "changes requested" review on the same head would
            # otherwise never re-trigger it (PR #39, 2026-12-10). Keying on the
            # current changes-requested review ids makes each new request a new
            # delivery while the head stays the same.
            key = revision_delivery_key(
                revision_sha, self.gh_pages(f"/pulls/{revision['number']}/reviews")
            )
        if conflict:
            # A conflict is a new delivery each time the base branch moves, so
            # a conflict the developer could not resolve is not retried until
            # something changes.
            key = f"{key}:conflict:{base_sha[:12]}"

        checkout_guard = None
        checkout_blocker = None
        if revision is not None:
            expected_sha = revision["head"]["sha"]
            expected_branch = branch

            def checkout_guard():
                try:
                    current = self.gh("GET", f"/pulls/{revision['number']}")
                    current_head = current.get("head") or {}
                    if current_head.get("ref") != expected_branch:
                        return (
                            f"PR #{revision['number']} now uses branch "
                            f"{current_head.get('ref') or 'unknown'}, not "
                            f"{expected_branch}. The PR maintainer must restore or "
                            "confirm the intended branch before recovery."
                        )
                    if current_head.get("sha") != expected_sha:
                        return (
                            f"PR #{revision['number']} moved from expected head "
                            f"{expected_sha} to {current_head.get('sha') or 'unknown'}. "
                            "The PR maintainer must review the new head and trigger "
                            "a fresh developer delivery."
                        )
                    source = current_head.get("repo") or {}
                    if source.get("full_name") != self.repository:
                        return (
                            f"PR #{revision['number']} head source is "
                            f"{source.get('full_name') or 'unavailable'}, not "
                            f"{self.repository}. The repository maintainer must "
                            "restore access to the authorized checkout source."
                        )
                    ref = quote(expected_branch, safe="")
                    branch_record = self.gh("GET", f"/branches/{ref}")
                    actual_sha = (branch_record.get("commit") or {}).get("sha")
                    if actual_sha != expected_sha:
                        return (
                            f"Branch {expected_branch} now points to "
                            f"{actual_sha or 'unknown'}, not expected head "
                            f"{expected_sha}. The PR maintainer must review the "
                            "new head and trigger a fresh developer delivery."
                        )
                except Exception as exc:  # noqa: BLE001 - recovery must fail closed
                    return (
                        f"Could not verify PR #{revision['number']} and branch "
                        f"{expected_branch}: {type(exc).__name__}. The repository "
                        "maintainer must restore GitHub access before recovery."
                    )
                return None

            def checkout_blocker(reason):
                self.comment(
                    issue["number"],
                    "Saved developer checkout recovery is blocked. "
                    f"{reason}\n\nNo replacement was started. The existing "
                    "conversation remains available.",
                )

        result = self.dispatcher.deliver(
            subject=f"{repository_id}:issue:{issue['number']}",
            delivery=f"{issue['number']}:{key}",
            prompt=self._prompt(
                issue,
                branch,
                base_branch,
                revision_sha or base_sha,
                revision=revision,
                conflict=conflict,
            ),
            max_iterations=self.max_iterations,
            checkout_guard=checkout_guard,
            checkout_blocker=checkout_blocker,
        )
        print(
            json.dumps(
                {
                    "repository": self.repository,
                    "issue": issue["number"],
                    "pr": revision["number"] if revision else None,
                    "disposition": result["disposition"],
                    "conversation_id": result["conversation_id"],
                }
            ),
            flush=True,
        )

    def _try_submit(
        self,
        repository_id,
        issue,
        branch,
        base_branch,
        base_sha,
        *,
        revision=None,
        conflict=False,
    ):
        try:
            self._submit(
                repository_id,
                issue,
                branch,
                base_branch,
                base_sha,
                revision=revision,
                conflict=conflict,
            )
        except Exception as exc:  # noqa: BLE001 - one issue must not block the scan
            print(
                f"Failed to submit {self.repository} issue "
                f"#{issue.get('number', '?')}: {exc}",
                flush=True,
            )

    def run(self):
        trigger_label = self.config.get("trigger_label", workflow.TRIGGER_LABEL)
        branch_prefix = self.config.get("branch_prefix", workflow.BRANCH_PREFIX)
        repository = self.gh("GET", "")
        repository_id = repository["id"]
        base_branch = self.config.get("base_branch") or repository["default_branch"]
        base_sha = self.gh("GET", f"/git/ref/heads/{base_branch}")["object"]["sha"]
        issues = {issue["number"]: issue for issue in self.open_issues()}

        open_prs = self.gh_pages("/pulls?state=open")
        issue_prs = {}
        for pr in open_prs:
            match = re.fullmatch(
                re.escape(branch_prefix) + r"-(\d+)", pr["head"]["ref"]
            )
            if match:
                issue_prs[int(match[1])] = pr

        for issue_number, pr in sorted(issue_prs.items()):
            issue = issues.get(issue_number)
            if issue is None:
                continue
            review_failed = self.statuses(pr["head"]["sha"]).get(
                "software-factory/review"
            ) in {"failure", "error"}
            # The pull request list does not report mergeability. False means
            # GitHub found a conflict with the base branch; None means it has
            # not computed it yet, which the next scan picks up.
            conflict = (
                self.gh("GET", f"/pulls/{pr['number']}").get("mergeable") is False
            )
            if not (review_failed or conflict):
                continue
            self._try_submit(
                repository_id,
                issue,
                pr["head"]["ref"],
                (pr.get("base") or {}).get("ref") or base_branch,
                base_sha,
                revision=pr,
                conflict=conflict,
            )

        ready = [
            issue
            for issue in issues.values()
            if issue["number"] not in issue_prs
            and trigger_label in {label["name"] for label in issue.get("labels", [])}
            and self.dependencies_complete(issue)
        ]
        for issue in sorted(
            ready,
            key=lambda item: (
                "priority:high"
                not in {label["name"] for label in item.get("labels", [])},
                item["number"],
            ),
        ):
            self._try_submit(
                repository_id,
                issue,
                f"{branch_prefix}-{issue['number']}",
                base_branch,
                base_sha,
            )


if __name__ == "__main__":
    # One conversation per issue, each in a working directory of its own, so
    # one issue's checkout can never occupy another issue's working directory
    # and a resumed issue returns to the directory it left. budget_watch reads
    # the step budget at startup, launches conversations under it, and the tick
    # watches the running ones against it (issue #10).
    with AgentConversationDispatcher(
        isolated_workspaces=True, budget_watch=True
    ) as dispatcher:
        run_repositories(IssueToPR, dispatcher=dispatcher)
        dispatcher.watch_budgets()
