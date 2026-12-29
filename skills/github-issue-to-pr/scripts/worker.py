"""Select ready Forgejo work and delegate each subject to a sandboxed agent."""

import json
import math
import re
import time
from datetime import datetime
from urllib.error import HTTPError
from urllib.parse import quote

import agent_conversation
import main as workflow
from agent_conversation import AgentConversationDispatcher, budget_prompt_note
from github_client import GitHubRepository, is_cloud_run, run_repositories

# Where the implementing agent keeps its checkout: a subdirectory of the
# conversation's working directory, never the working directory itself.
CHECKOUT_DIR = "repo"
# How long an unmergeable answer must persist, for the same head and base
# commits, before it counts as a conflict: longer than a queued merge check.
CONFLICT_CONFIRM_SECONDS = 300

# The commit status the factory's acceptance station posts for a head.
TESTS_CONTEXT = "software-factory/tests"

BLOCKED_REFRESH_RE = re.compile(
    r"<!-- factory-branch-update-blocked:([0-9a-fA-F]{40}):"
    r"([0-9a-fA-F]{40}):(http-[0-9]{3}|[A-Za-z][A-Za-z0-9_]*) -->"
)

# A developer that chose to wait for a shared resource records it as an issue
# comment whose first line starts with this prefix (case-insensitive); the
# station reads it back from Forgejo, so a restart loses nothing.
WAIT_PREFIX = "developer wait:"
# The start of the station's give-up notice: not a question to a person.
GIVE_UP_PREFIX = "the station has given up on this issue's developer"
# How long after a recorded wait the issue is delivered once more, unless the
# station's `wait_resume_minutes` setting says otherwise.
WAIT_RESUME_SECONDS = 30 * 60
# After this long of consecutive waits the station stops resuming and asks.
WAIT_BOUND_SECONDS = 24 * 60 * 60
# Accounts whose comments are never a person's answer: the developer's own,
# those named in `factory_accounts`, and those starting with this prefix
# (`factory_account_prefix`) - the factory's other stations.
FACTORY_ACCOUNT_PREFIX = "factory-"

# The issue's status (openspec change `issue-status`): one exclusive `status/`
# label per open issue. The developer starts work on `status/ready` issues
# (station config `trigger_label`), moves an issue to `status/in-progress`
# (`in_progress_label`) once its conversation exists, and hands a given-up
# issue back as `status/needs-decision` (`needs_decision_label`). Each write
# adds one status label; Forgejo removes the previous one of the scope.
READY_LABEL = "status/ready"
IN_PROGRESS_LABEL = "status/in-progress"
NEEDS_DECISION_LABEL = "status/needs-decision"
# `deliver()` dispositions after which a conversation exists for the delivery:
# a start (created, recreated, resumed, retried) or one already there
# (in_progress, deduplicated). `deferred`, `limited` and `blocked` start
# nothing, and `give_up` hands the issue back.
# Trigger labels from before the issue-status change, read only as history:
# an issue that has no `status/ready` event keys its work to the newest of
# these (station config `legacy_trigger_labels`), so an issue moved straight
# to `status/in-progress` keeps the delivery key it had. Nothing writes or
# lists them.
LEGACY_TRIGGER_LABELS = ("ready-for-dev",)
STARTED_DISPOSITIONS = frozenset(
    {"created", "recreated", "resumed", "retried", "in_progress", "deduplicated"}
)


def _timestamp(value):
    """Seconds since the epoch for a Forgejo timestamp."""
    return datetime.fromisoformat((value or "").replace("Z", "+00:00")).timestamp()


def _login(item):
    return ((item.get("user") or item.get("actor") or {}).get("login") or "").lower()


REPLY_PROTOCOL = re.compile(
    r"^\s*(fixed|declined|out of scope|won't fix|not a bug|addressed)\b", re.I
)


def _review_verdict(review):
    """The verdict a review carries, or None when it carries none (the empty
    COMMENTED review GitHub records for a reply in a thread)."""
    state = review.get("state")
    body = review.get("body") or ""
    if state == "CHANGES_REQUESTED" or "CHANGES REQUESTED" in body:
        return "CHANGES_REQUESTED"
    if state == "APPROVED" or re.search(r"(?<!NOT )(?<!NOT_)\bAPPROVED\b", body):
        return "APPROVED"
    return None


def unanswered_thread_ids(comments):
    """Ids of root inline review comments with no reply from another login and no
    reply that starts with the reply protocol (Fixed / Declined / ...)."""
    comments = comments or []
    answered = set()
    comments = [c for c in comments if c.get("id") is not None]
    by_id = {c["id"]: c for c in comments}
    for c in comments:
        root = by_id.get(c.get("in_reply_to_id"))
        if root is None:
            continue
        if (c.get("user") or {}).get("login") != (root.get("user") or {}).get(
            "login"
        ) or REPLY_PROTOCOL.match(c.get("body") or ""):
            answered.add(root["id"])
    return sorted(
        str(c["id"])
        for c in comments
        if not c.get("in_reply_to_id") and c["id"] not in answered
    )


def revision_delivery_key(head_sha, reviews, comments=None, label_event_id=None):
    """Delivery key for revising a PR at ``head_sha``: the head, the ids of the
    reviews that are a reviewer's latest verdict on that head and request
    changes, and the ids of the unanswered inline threads, so a new request or a
    change in what is unanswered re-delivers while the head is unchanged. A later
    approval by the same reviewer replaces that reviewer's request; a review with
    no verdict does not. Reviews on other heads do not change the key.
    ``label_event_id``, the id of the newest `status/ready` event, makes setting
    `status/ready` again (the documented retry) a new delivery, as it is for an
    issue with no PR."""
    latest = {}
    for r in sorted(
        (r for r in reviews or [] if r.get("commit_id") == head_sha),
        key=lambda r: int(r.get("id") or 0),
    ):
        verdict = _review_verdict(r)
        if verdict is None:
            continue
        # A review with no author cannot be matched to a reviewer: it stands alone.
        who = (r.get("user") or {}).get("login") or f"id:{r.get('id')}"
        latest[who] = (verdict, str(r.get("id")))
    requesting = sorted(
        rid for verdict, rid in latest.values() if verdict == "CHANGES_REQUESTED"
    )
    key = f"{head_sha}:cr:{','.join(requesting)}" if requesting else head_sha
    threads = unanswered_thread_ids(comments)
    if threads:
        key = f"{key}:th:{','.join(threads)}"
    return f"{key}:label:{label_event_id}" if label_event_id is not None else key


# The reviewer puts this in a review that asks the pull request's author
# something (see skills/github-pr-reviewer). Only such a review wants an answer.
REVIEW_QUESTION_MARKER = "<!-- openhands-review-question -->"
# A blocked review with no code defect and no question: nothing for the author.
REVIEW_NO_DEFECT_MARKER = "<!-- openhands-review-no-code-defect -->"


def review_wants_no_reply(review):
    """Whether a review reported no defect and asked nothing.

    A review with no question marker that either does not block, or blocks and
    carries the no-code-defect marker (waiting on an operator, not on code), has
    nothing for the developer to act on: acknowledging it only invites the
    reviewer to look at the same commit again.
    """
    body = review.get("body") or ""
    blocks = (
        (review.get("state") or "").upper() in {"CHANGES_REQUESTED", "REQUEST_CHANGES"}
        or "CHANGES REQUESTED" in body
        or "⏸ INCONCLUSIVE" in body
    )
    return REVIEW_QUESTION_MARKER not in body and (
        not blocks or REVIEW_NO_DEFECT_MARKER in body
    )


def only_quiet_reviews(head_sha, reviews):
    """Whether the head has reviews and every one wants no reply."""
    on_head = [
        r for r in reviews or []
        if r.get("commit_id") == head_sha
        and (r.get("state") or "").upper() != "DISMISSED"
    ]
    return bool(on_head) and all(review_wants_no_reply(r) for r in on_head)


class IssueToPR(GitHubRepository):
    name = "github-issue-to-pr"
    # Class-level defaults so the budget attributes exist even when a test
    # harness builds this object without running __init__. They mean "no budget
    # watch": the station then behaves exactly as it did before issue #10.
    budget_watch = False
    max_iterations = None

    def _blocked_refresh_failure(self, pr, base_sha):
        candidates = []
        for comment in self.gh_pages(f"/issues/{pr['number']}/comments"):
            for match in BLOCKED_REFRESH_RE.finditer(comment.get("body") or ""):
                if match.group(1) == pr["head"]["sha"] and match.group(2) == base_sha:
                    candidates.append((comment, match.groups()))
        if not candidates:
            return None
        try:
            actor = self.api("GET", "/user").get("login")
        except Exception:  # noqa: BLE001 - unauthenticated handoffs fail closed
            return None
        if not isinstance(actor, str) or not actor:
            return None
        for comment, evidence in candidates:
            author = (comment.get("user") or {}).get("login")
            if isinstance(author, str) and author.casefold() == actor.casefold():
                return evidence
        return None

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
        clone = f"{self.git_command} clone {self.clone_url}"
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
                f"`{clone} repo` and work inside it, then {checkout}. Run every later "
                "`git fetch` and `git push` with the same `GIT_CONFIG_*` prefix. Keep the remote free of embedded credentials."
            )
        # Locally every issue gets a working directory of its own, so a
        # resumed issue returns to the checkout it left. Keep the clone in a
        # subdirectory: the agent runtime loads plugins, hooks and skills from
        # the working directory root.
        return (
            f"Do all Git work in a `{CHECKOUT_DIR}/` subdirectory of your working "
            "directory, never in the working directory itself. Clone the "
            f"repository with `{clone} {CHECKOUT_DIR}`, then {checkout}. Run every "
            "later `git fetch` and `git push` with the same `GIT_CONFIG_*` prefix. Keep the remote free of embedded credentials."
        )

    def _prompt(
        self,
        issue,
        branch,
        base_branch,
        base_sha,
        *,
        revision=None,
        conflict=False,
        tests_failed=None,
        resume=None,
        refresh_failure=None,
        wip_ready=False,
    ):
        review_label = self.config.get("review_label", "openhands-review")
        reviewers = self.config.get("review_request_logins")
        owner, name = self.repository.split("/", 1)
        where = f'`owner: "{owner}"`, `repo: "{name}"`'
        if reviewers:
            repeat_review = "ask for another review"
            native_request = (
                "request the configured reviewers through gitea-mcp "
                f'`pull_request_write`, `method: "add_reviewers"`, {where}, '
                f"`reviewers: {json.dumps(reviewers)}`, using the pull request's number. "
                "Verify both requests on the current head. Do not use a review label."
            )
            revise_review = (
                "After responding and pushing any revision, " + native_request
                + " If the head is unchanged, post the requested evidence before "
                "re-requesting a reviewer who needs to look again. "
            )
            open_review = "\n\nAfter opening the pull request, " + native_request
        else:
            repeat_review = "reapply the label"
            revise_review = (
                "After responding, remove and reapply the "
                f"`{review_label}` label (`issue_write` `method: \"remove_label\"` with "
                f"`label_id: \"{review_label}\"`, then `method: \"add_labels\"` with "
                f"`labels: [\"{review_label}\"]`) so the exact new head is reviewed. If no "
                "code change is needed, post that evidence on the PR before reapplying it. "
            )
            open_review = (
                f"\n\nAfter opening the pull request, add the `{review_label}` label "
                f"(`issue_write` `method: \"add_labels\"`, {where}, `issue_number` the "
                f"pull request's number, `labels: [\"{review_label}\"]`) so the independent "
                "reviewer checks its exact head."
            )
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
            workspace_instructions=self._workspace_instructions(branch, revision or resume),
            github_token_secret=self.token_name,
        )
        if revision:
            number = revision["number"]
            if wip_ready:
                return (
                    f"PR #{number} carries WIP: and its required Forgejo CI checks "
                    f"have passed on `{revision['head']['sha']}`. Re-read the current "
                    "head, required checks, and review comments. If the head still matches, "
                    "all rework has been pushed and every actionable review comment has "
                    "an author reply, remove only the WIP: title prefix you added for "
                    "this rework. Leave a manually set WIP: title in place. If rework "
                    "is unfinished or any prerequisite is missing, leave the prefix and "
                    "report the specific blocker. Do not push or open another PR in this turn."
                )
            prompt = (
                f"Revise existing PR #{number} at exact head "
                f"`{revision['head']['sha']}`. Read its current reviews, inline "
                "comments, discussion, and failing checks directly from Forgejo: "
                "gitea-mcp `pull_request_read` with `method` `get_reviews`, "
                "`get_review_comments`, `get_comments` and `get_status`, "
                f"{where}, `pull_number: {number}`. "
                "Address each current finding. A finding that asks for a real run, "
                "such as an end-to-end test or a reproduction, is answered by doing "
                "it: build the throwaway setup, run it, post the command and the "
                "outcome, and commit the test or script. A finding that asks for a "
                "staging run is answered the same way, with that throwaway test: no "
                "pull request is tested on staging. Where no code change is "
                "warranted, show the evidence for that; never answer with just "
                "\"no code change\". Answer every reviewer comment: a comment counts "
                "as answered once you, the PR author, reply after it. Forgejo cannot "
                "reply inside a review thread or resolve one, so reply with "
                f"`issue_write` `method: \"add_comment\"`, `issue_number: {number}`, "
                "linking the review comment's `html_url` and naming the commit that "
                "addressed it or the evidence that no change is warranted. Push "
                "revisions to the existing branch; do not open another pull request. "
                "If branch protection requires Forgejo CI and the rework needs multiple "
                "pushes, add WIP: to the PR title before the first push. A single-push "
                "fix leaves the title alone. Remove a WIP: prefix only after the last "
                "head has passing required CI and all actionable review comments have "
                "author replies. Leave it in place if work is unfinished or CI is pending. "
                "A review that reported no defect and asked nothing (no changes "
                f"requested, no `{REVIEW_QUESTION_MARKER}` marker) needs no answer: do "
                f"not post an acknowledgement for it and do not {repeat_review} "
                "for it, because that only starts another review of the same "
                "commit. Answer the reviews that do ask for something. "
                + revise_review
                + "Before editing or pushing, verify the PR still targets this exact "
                "branch and head; if either changed, do not write to the branch and "
                "report the mismatch on the PR. "
                "When the reviewer is waiting on evidence you can supply (its notice "
                "says so and shows the marker), post the evidence as a PR comment that "
                "includes the notice's marker "
                "`<!-- openhands-staging-evidence:v1:<head sha>:<purpose> -->`, "
                "using the exact head and purpose; that releases one review of the "
                "head, which judges the evidence itself. Never post an `/openhands` "
                "command.\n\n"
                + prompt
            )
            if tests_failed:
                detail = "; ".join(
                    part
                    for part in (
                        tests_failed.get("description"),
                        tests_failed.get("target_url"),
                    )
                    if part
                )
                context = tests_failed.get("context", TESTS_CONTEXT)
                if context == TESTS_CONTEXT:
                    instructions = (
                        "The status target may be just the PR page. Reproduce the "
                        "failure by running the repository's tests locally."
                    )
                else:
                    instructions = (
                        "Read the failing Actions job for this exact commit through "
                        "Forgejo's API. Match the commit SHA in GET "
                        f"/api/v1/repos/{self.repository}/actions/runs, list the jobs at "
                        "GET /actions/runs/{run_id}/jobs under that repository, and "
                        "read GET /actions/jobs/{job_id}/logs. Use API IDs, which "
                        "can differ from the run number in the browser. "
                        "Run focused checks for the fix and use the "
                        "next Forgejo CI run for the full suite."
                    )
                prompt = (
                    f"The factory's tests failed on PR #{revision['number']} head "
                    f"`{revision['head']['sha']}`: the `{context}` commit "
                    "status is `failure`"
                    + (f" ({detail})" if detail else "")
                    + f". {instructions} Fix the cause and push. If the repository "
                    "ships generated files, regenerate them. Then address any review "
                    "findings.\n\n" + prompt
                )
            if refresh_failure:
                prompt = (
                    "The delivery watchdog routed a failed managed-branch refresh "
                    f"for PR #{revision['number']} at head `{revision['head']['sha']}` "
                    f"against base `{refresh_failure[1]}` (result `{refresh_failure[2]}`). "
                    "Inspect current Forgejo state before acting. If the failure is a "
                    "real merge conflict, resolve it as the owning developer and push "
                    "safely. If the update API or permission is unavailable, do not "
                    "claim freshness or bypass gates; report the exact blocker on the "
                    "PR. If the head or base has moved, leave the old report alone. "
                    "Do not reapply the review label until the branch has been pushed "
                    "and verified against the current base.\n\n"
                    + prompt
                )
            if conflict:
                prompt = (
                    f"PR #{revision['number']} conflicts with `{base_branch}`, so it "
                    "cannot merge. Resolve that first: fetch the base branch, rebase "
                    f"`{branch}` onto it, resolve each conflict by reading both sides "
                    "and keeping the intent of this issue and of the changes already "
                    "on the base branch, re-run the repository's tests, and push with "
                    f"`{self.git_command} push --force-with-lease origin {branch}` (this branch "
                    "only; never force-push another branch). If you cannot resolve a "
                    "conflict with confidence, leave the branch as it is and comment "
                    "on the PR with the conflicting files and what you tried. Then "
                    "address any review findings.\n\n" + prompt
                )
        else:
            if resume:
                prompt = (
                    f"This issue was started before and `{branch}` already holds "
                    f"its work: {resume}. Resume on that branch, check what "
                    "is left, and apply the ready-to-merge conditions of step 8 "
                    "again: open a pull request only when everything the issue "
                    "asks for is done and `./run_tests.sh` passes on the pushed "
                    "commit; otherwise wait or ask as step 8 says.\n\n" + prompt
                )
            prompt += open_review
        if self.budget_watch and self.max_iterations is not None:
            # The conversation runs under this per-run limit and is watched
            # against it, so it is told the limit and that running out loses
            # everything not pushed (issue #10).
            prompt = budget_prompt_note(self.max_iterations) + prompt
        return prompt

    def _work_present(self, issue, branch, issue_prs):
        """Whether the work the issue's developer conversation was asked for exists.

        The conversation was asked to open a pull request from ``branch``. A
        pull request of any state (open, closed or merged) from that branch, or
        the branch itself, is evidence it did so, so a finished conversation is
        not mistaken for a fruitless one. Only a clean absence of both makes the
        work absent (``False``); a GitHub hiccup returns ``None`` (no evidence),
        which the dispatcher treats as present, so it never gives up on work it
        could not confirm."""
        if (issue_prs or {}).get(issue["number"]) is not None:
            return True
        # The branch is one read; only when it is gone are the pull requests
        # listed, to find one whose branch was deleted after it closed.
        try:
            self.gh("GET", f"/branches/{branch}")
            return True
        except HTTPError as exc:
            if exc.code != 404:
                return None
        except Exception:  # noqa: BLE001 - a hiccup is not absence
            return None
        try:
            # Forgejo's pull list has no head filter: read every pull request
            # and match the head branch. Once the branch is deleted Forgejo
            # reports the ref as refs/pull/N/head and keeps the name only in
            # the label. The label is the bare branch name for a fork's pull
            # request too, so the head must also be this repository; head.repo
            # stays set after the branch is deleted.
            pulls = [
                pull for pull in self.gh_pages("/pulls?state=all")
                if branch in ((pull.get("head") or {}).get("ref"),
                              (pull.get("head") or {}).get("label"))
                and ((pull.get("head") or {}).get("repo") or {}).get("full_name", "").lower()
                == self.repository.lower()
            ]
        except Exception:  # noqa: BLE001 - a hiccup is not absence
            return None
        return bool(pulls)

    def _status_labels(self):
        """The status labels this station reads and writes, from its config."""
        return (
            self.config.get("trigger_label", READY_LABEL),
            self.config.get("in_progress_label", IN_PROGRESS_LABEL),
            self.config.get("needs_decision_label", NEEDS_DECISION_LABEL),
        )

    @staticmethod
    def _label_names(issue):
        return {label["name"] for label in issue.get("labels", [])}

    def _set_status(self, issue, label):
        """Add one status label to the issue, unless it already carries it.

        One label per call: Forgejo removes the issue's other label of the
        exclusive `status/` scope. A failed write raises, so the scan reports
        it and the next scan, which sees the old status, writes it again."""
        if label in self._label_names(issue):
            return
        self.add_labels(issue["number"], [label])
        print(
            json.dumps({
                "repository": self.repository,
                "issue": issue["number"],
                "status": label,
            }),
            flush=True,
        )

    def _ready_with_open_pr(self, issue, pr):
        """What a `status/ready` issue with its delivery pull request open, and
        no revision due, needs: ``claim``, ``restart`` or None (nothing).

        The pull request must be on the issue's delivery branch and opened by
        this station's account, so the developer's work for the issue exists.

        - ``restart``: the station gave up after that pull request opened (its
          give-up notice is newer than the pull request) and the newest
          `status/ready` event came after the notice, so the operator asked
          for a restart. The scan delivers a revision keyed to that ready event
          and writes `status/in-progress` after `deliver()`, as for any start.
        - ``claim``: otherwise the newest ready event is the one whose
          conversation opened the pull request, and only its status write is
          missing (it failed, or the station stopped before it): the scan
          writes `status/in-progress` and starts nothing.

        Give-up notices and label events are both issue comments in Forgejo,
        so their ids order them. A failed read or write is reported, and the
        next scan decides again."""
        number = issue["number"]
        try:
            if self._status_labels()[0] not in self._label_names(issue):
                return None
            if _login(pr) != self._own_login():
                return None
            ready = self._trigger_label_event(issue)
            if ready is not None:
                opened = _timestamp(pr.get("created_at"))
                for comment in self.gh_pages(f"/issues/{number}/comments"):
                    if (
                        _login(comment) == self._own_login()
                        and (comment.get("body") or "").lstrip().lower().startswith(
                            GIVE_UP_PREFIX
                        )
                        and _timestamp(comment.get("created_at")) >= opened
                        and int(comment["id"]) < int(ready["id"])
                    ):
                        return "restart"
            self._set_status(issue, self._status_labels()[1])
            return "claim"
        except Exception as exc:  # noqa: BLE001 - one issue must not block the scan
            print(
                f"Could not mark {self.repository} issue #{number} "
                f"in progress: {exc}",
                flush=True,
            )
            return None

    def _give_up(self, issue, branch, ending):
        """Hand a given-up issue back: it moves to `status/needs-decision`.

        This runs only once the give-up notice is confirmed on the issue (the
        dispatcher's `confirm_give_up` hook), so the delivery is never made
        permanently silent while the notice is still unposted. If the status
        write fails the notice still spoke the failure, so a failed write only
        fails this scan: the issue is still in its old status, the delivery
        record is terminal, and a later scan of the same delivery retries the
        write without a second notice (see `_submit`). Flags such as
        `needs-operator` are left as they are."""
        self._set_status(issue, self._status_labels()[2])

    def _post_give_up_notice(self, issue, ending):
        """Post the give-up notice; raise if its write is not confirmed.

        A permanent failure must speak, so the notice is posted before the
        delivery is allowed to go permanently silent. A failed post propagates
        rather than being swallowed, so the dispatcher leaves the delivery
        reselectable and a later scan speaks the failure again; moving the
        issue out of its status before the notice is confirmed would instead
        remove the only way to re-select it and abandon it silently."""
        self.comment(
            issue["number"],
            "The station has given up on this issue's developer "
            f"conversation: {ending}.\n\n"
            f"Set `{self._status_labels()[0]}` to try again.",
        )

    def _ensure_operator_label(self, issue):
        """Make sure an issue whose developer waited 24 hours carries
        `needs-operator`, so the ask is seen.

        Returns ``present``, ``added`` or ``missing`` (the repository has no such
        label: the comment alone remains). Any other failure raises."""
        label = self.config.get("operator_label", "needs-operator")
        if label in {item["name"] for item in issue.get("labels", [])}:
            result = "present"
        else:
            try:
                self.add_labels(issue["number"], [label])
                result = "added"
            except ValueError:
                result = "missing"
        print(
            json.dumps({
                "repository": self.repository,
                "issue": issue["number"],
                "operator_label": result,
            }),
            flush=True,
        )
        return result

    def _trigger_label_event(self, issue, events=None):
        """The newest `labeled` event for `status/ready` (the trigger label),
        or None if a successful read contains no matching event.

        The event id is the immutable identity of one move to `status/ready`:
        editing the issue - including the station's own give-up notice, which
        advances `updated_at` - never changes it, and the event stays in the
        timeline after the issue moves on to `status/in-progress`, so an
        in-progress issue keeps the key of the ready event it was started for.
        Only setting `status/ready` again (the explicit restart) produces a new
        one. An unreadable event list raises so `_try_submit` defers this issue;
        falling back to a different key during a transient failure could make
        the same label application look like a new delivery."""
        trigger_label = self._status_labels()[0]
        # Forgejo's timeline, read as GitHub-style issue events.
        if events is None:
            events = self.issue_events(issue["number"])

        def labeled(names):
            names = {name.lower() for name in names}
            return [
                event
                for event in events
                if event.get("event") == "labeled"
                and (event.get("label") or {}).get("name", "").lower() in names
                and event.get("id") is not None
            ]

        matching = labeled([trigger_label])
        if not matching:
            # History only: an issue the issue-status migration moved straight
            # to `status/in-progress` has no `status/ready` event, and its
            # running work is keyed to its old `ready-for-dev` event; reading
            # that keeps its key, so the deploy starts no extra turn. Delete
            # this fallback (and `legacy_trigger_labels`) once no open issue
            # predates the issue-status change (plan
            # krn01/openhands-factory#276).
            matching = labeled(
                self.config.get("legacy_trigger_labels", LEGACY_TRIGGER_LABELS)
            )
        if not matching:
            return None
        newest = max(
            matching,
            key=lambda event: (
                event.get("created_at") or "",
                int(event.get("id") or 0),
            ),
        )
        return newest

    def _trigger_label_event_id(self, issue):
        """The id of the newest trigger-label event (see `_trigger_label_event`)."""
        event = self._trigger_label_event(issue)
        return None if event is None else str(event["id"])

    def _now(self):
        return time.time()

    def _own_login(self):
        if "_login_cache" not in self.__dict__:
            self._login_cache = (self.api("GET", "/user").get("login") or "").lower()
        return self._login_cache

    def _factory_account(self, login):
        accounts = {a.lower() for a in self.config.get("factory_accounts", [])}
        prefix = self.config.get("factory_account_prefix", FACTORY_ACCOUNT_PREFIX).lower()
        return login in accounts or login == self._own_login() or (
            bool(prefix) and login.startswith(prefix)
        )

    def _fresh_hold(self, issue):
        """What a fresh issue's delivery waits on: ``(action, suffix, why, reason)``.

        A developer that pushed a branch and opened no pull request ended by
        waiting (a comment starting ``Developer wait:``) or by asking
        (`needs-operator` on the issue and a comment). Both are read back from
        Forgejo here; nothing is kept in the station.

        ``action`` is ``deliver`` (``suffix`` extends the delivery key and
        ``why`` tells the resumed developer what changed), ``hold`` (no
        delivery, no comment) or ``ask`` (waiting went on past
        ``WAIT_BOUND_SECONDS``; ``reason`` is the last recorded one)."""
        number = issue["number"]
        events = self.issue_events(number)
        trigger = self._trigger_label_event(issue, events)
        comments = sorted(
            self.gh_pages(f"/issues/{number}/comments"), key=lambda c: int(c["id"])
        )
        if trigger:
            since = _timestamp(trigger.get("created_at"))
            comments = [c for c in comments if _timestamp(c.get("created_at")) >= since]
        operator = self.config.get("operator_label", "needs-operator")
        # The label alone is not the question: it may predate this ready event,
        # and re-adding a label that is already there writes no timeline event.
        # The question is the developer's comment after the trigger (a wait
        # record or the station's give-up notice is not one), which the
        # developer posts before it adds the label.
        mine = [
            int(c["id"]) for c in comments
            if _login(c) == self._own_login()
            and not (c.get("body") or "").lstrip().lower().startswith(
                (WAIT_PREFIX, GIVE_UP_PREFIX)
            )
        ]
        if mine and operator in {label["name"] for label in issue.get("labels", [])}:
            answers = [
                c for c in comments
                if int(c["id"]) > max(mine) and not self._factory_account(_login(c))
            ]
            if not answers:
                return "hold", None, None, None
            return (
                "deliver", f":answer:{answers[0]['id']}",
                "a person answered after your question", None,
            )
        people = [int(c["id"]) for c in comments if not self._factory_account(_login(c))]
        # Removing `needs-operator` ends a wait streak the way a person's
        # comment does: the work resumes (`:cleared:` below) instead of the
        # old waits counting towards another ask.
        released = max(
            (
                _timestamp(e.get("created_at")) for e in events
                if e.get("event") == "unlabeled"
                and (e.get("label") or {}).get("name") == operator
                and (not trigger or int(e.get("id") or 0) > int(trigger["id"]))
            ),
            default=0,
        )
        waits = [
            c for c in comments
            if _login(c) == self._own_login()
            and _timestamp(c.get("created_at")) > released
            and (c.get("body") or "").lstrip().lower().startswith(WAIT_PREFIX)
            and int(c["id"]) > max(people, default=0)
        ]
        if waits:
            now = self._now()
            first, last = waits[0], waits[-1]
            if now - _timestamp(first["created_at"]) >= WAIT_BOUND_SECONDS:
                reason = last["body"].strip().splitlines()[0][len(WAIT_PREFIX):].strip()
                return "ask", None, None, reason or "no reason recorded"
            if now - _timestamp(last["created_at"]) < self._wait_resume_seconds():
                return "hold", None, None, None
            return (
                "deliver", f":wait:{last['id']}",
                "you recorded a wait and it is time to try again", None,
            )
        floor = int(trigger["id"]) if trigger else 0
        cleared = [
            int(e["id"]) for e in events
            if e.get("event") == "unlabeled"
            and (e.get("label") or {}).get("name") == operator
            and int(e.get("id") or 0) > floor
        ]
        if cleared:
            return (
                "deliver", f":cleared:{max(cleared)}",
                f"`{operator}` was removed from the issue", None,
            )
        return "deliver", "", None, None

    def _ask_after_waiting(self, issue, reason):
        """Waiting went on too long: ask a person, once, naming the reason.

        The comment comes first, so an ask is never silent; the label that
        holds the issue follows. Both are the developer's own ask form, so the
        next scan holds the issue until a person answers."""
        self.comment(
            issue["number"],
            f"The developer has waited for 24 hours without being able to finish "
            f"this issue. The last recorded reason: {reason}.\n\n"
            "A person is needed to unblock it: resolve the reason above, then "
            "comment here or remove `needs-operator`, and the work resumes on "
            "the existing branch.",
        )
        self._ensure_operator_label(issue)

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
        issue_prs=None,
        tests_failed=None,
        refresh_failure=None,
        wip_ready=False,
    ):
        resume = None
        revision_sha = revision["head"]["sha"] if revision else None
        if revision_sha:
            # A revision is delivered once per head. If the developer's turn pushes
            # nothing, a later "changes requested" review on the same head would
            # otherwise never re-trigger it (PR #39, 2026-12-10). Keying on the
            # current changes-requested review ids makes each new request a new
            # delivery while the head stays the same.
            # The newest `status/ready` event id is part of the key too, so
            # setting `status/ready` again after a give-up retries the open PR;
            # an unreadable event list raises and defers the issue.
            key = revision_delivery_key(
                revision_sha,
                self.reviews(revision["number"]),
                # A failed read raises, so `_try_submit` skips this PR for the
                # scan: a key that silently drops threads must never be used.
                self.review_comments(revision["number"]),
                label_event_id=self._trigger_label_event_id(issue),
            )
        else:
            # A fresh issue is keyed on the immutable id of its newest
            # `status/ready` event, not on `updated_at`: the station's own
            # give-up notice is a posted comment, and any issue edit advances
            # `updated_at`, so a key built on it drifts and the terminal
            # `given_up` record is lost on the next scan - the still-dead
            # conversation is then recreated and the failure can be spoken
            # again. The event id changes only when `status/ready` is set again
            # (the explicit restart); the move to `status/in-progress` keeps it,
            # so terminal state survives scans and the reset stays reserved for
            # a genuine restart (issue #5). `updated_at` is only a degraded
            # fallback for a successful event read with no matching trigger
            # event. If the read fails, defer this issue so the delivery key
            # cannot switch when the API recovers.
            label_event_id = self._trigger_label_event_id(issue)
            key = (
                f"label:{label_event_id}"
                if label_event_id is not None
                else issue.get("updated_at") or str(issue["number"])
            )
        if not revision:
            # A developer that opened no pull request ended by waiting or by
            # asking; its branch exists, so only this gate re-delivers it.
            action, suffix, resume, reason = self._fresh_hold(issue)
            if action == "ask":
                self._ask_after_waiting(issue, reason)
            if action in ("ask", "hold"):
                # Holding or asking means the developer already worked on this
                # ready event (its own comments after it are the evidence), so
                # a `status/ready` issue whose status write failed is moved on.
                self._set_status(issue, self._status_labels()[1])
                print(
                    json.dumps({
                        "repository": self.repository,
                        "issue": issue["number"],
                        "disposition": "asked" if action == "ask" else "held",
                    }),
                    flush=True,
                )
                return
            key += suffix
        if tests_failed:
            # One delivery per head for a test failure; a review failure on the
            # same head shares it, and a new changes-requested review changes
            # the key above, so it still delivers again.
            key = f"{key}:tests"
        if wip_ready:
            key = f"{key}:wip-ready"
        if conflict:
            # A conflict is a new delivery each time the base branch moves, so
            # a conflict the developer could not resolve is not retried until
            # something changes.
            key = f"{key}:conflict:{base_sha[:12]}"
        if refresh_failure:
            key = f"{key}:refresh:{refresh_failure[1]}:{refresh_failure[2]}"
        # A revision's work exists by construction (the pull request is the
        # evidence), so only a fresh issue's work is in question: there the
        # station reads the branch and the pull requests itself, because the
        # dispatcher cannot see them.
        work_present = None if revision else self._work_present(issue, branch, issue_prs or {})

        def _confirm(ending):
            # Runs inside deliver(), before the give-up marker is persisted:
            # the notice is spoken first, and a failed post propagates so the
            # delivery stays reselectable instead of going permanently silent.
            self._post_give_up_notice(issue, ending)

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
                    actual_sha = (branch_record.get("commit") or {}).get("id")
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
                tests_failed=tests_failed,
                resume=resume,
                refresh_failure=refresh_failure,
                wip_ready=wip_ready,
            ),
            max_iterations=self.max_iterations,
            work_present=work_present,
            confirm_give_up=_confirm,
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
        if result["disposition"] == "give_up":
            self._give_up(issue, branch, result.get("reason", "an unrecoverable conversation error"))
        elif result.get("given_up"):
            # The delivery was given up on and its record is terminal, so this
            # scan stayed silent. The status write is the one piece of the
            # give-up that may still be outstanding: if it failed on the scan
            # that gave up, nothing else would ever retry it. Retry it here -
            # without a second notice and without restarting work.
            try:
                self._give_up(issue, branch, None)
            except Exception as exc:  # noqa: BLE001 - retried on the next scan
                print(
                    f"Could not finish the give-up on {self.repository} "
                    f"issue #{issue['number']}: {exc}",
                    flush=True,
                )
        elif result["disposition"] in STARTED_DISPOSITIONS:
            # A conversation exists for this ready event, so the issue is in
            # progress. Written after `deliver()`: if this write fails, or the
            # station stops before it, the issue is still `status/ready`, the
            # next scan's `deliver()` knows the key and starts nothing, and
            # this write is made then. `deferred`, `limited` and `blocked`
            # started nothing and leave `status/ready` for the next scan.
            self._set_status(issue, self._status_labels()[1])
        return result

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
        issue_prs=None,
        tests_failed=None,
        refresh_failure=None,
        wip_ready=False,
    ):
        try:
            return self._submit(
                repository_id,
                issue,
                branch,
                base_branch,
                base_sha,
                revision=revision,
                conflict=conflict,
                issue_prs=issue_prs,
                tests_failed=tests_failed,
                refresh_failure=refresh_failure,
                wip_ready=wip_ready,
            )
        except Exception as exc:  # noqa: BLE001 - one issue must not block the scan
            print(
                f"Failed to submit {self.repository} issue "
                f"#{issue.get('number', '?')}: {exc}",
                flush=True,
            )
            return False

    def _wait_resume_seconds(self):
        """The wait period: the `wait_resume_minutes` setting (fractions
        allowed), else ``WAIT_RESUME_SECONDS``. A value that is not a finite
        positive number is a configuration error, not a reason to resume at
        once (``nan`` would make every wait look over)."""
        minutes = self.config.get("wait_resume_minutes")
        if minutes is None:
            return WAIT_RESUME_SECONDS
        if (
            isinstance(minutes, bool)
            or not isinstance(minutes, (int, float))
            or not math.isfinite(minutes)
            or minutes <= 0
        ):
            raise ValueError(
                f"wait_resume_minutes must be a positive number of minutes, not {minutes!r}"
            )
        return minutes * 60

    def _confirmed_conflict(self, pr, default_base, default_base_sha):
        """Whether the pull request really conflicts with its base branch.

        Forgejo answers ``mergeable: false`` for a draft pull request (its
        ``draft`` field, set by a ``WIP:`` or ``[WIP]`` title prefix) and,
        transiently, while a queued merge check runs after a push to either
        side, so one false is not a conflict. A conflict is the
        same answer for the same head and base commits on two scans at least
        ``CONFLICT_CONFIRM_SECONDS`` apart: the first sighting is recorded, a
        later one confirms it, and a mergeable answer deletes the record. A
        draft pull request is never a conflict. Without the
        automation's key-value store nothing is confirmed, so the station
        waits rather than guesses.
        """
        current = self.gh("GET", f"/pulls/{pr['number']}")
        if current.get("draft"):
            return False
        key = "developer-unmergeable-" + re.sub(
            r"[^A-Za-z0-9_.-]", "_", f"{self.repository}-{pr['number']}"
        )
        mergeable = current.get("mergeable")
        try:
            if mergeable is True:
                self._forget_unmergeable(key)
                return False
            if mergeable is not False:
                return False
            base = (current.get("base") or {}).get("ref") or default_base
            base_sha = (
                default_base_sha if base == default_base
                else self.gh("GET", f"/branches/{quote(base, safe='')}")["commit"]["id"]
            )
            head_sha = (current.get("head") or {}).get("sha") or pr["head"]["sha"]
            now = time.time()
            seen = agent_conversation._kv_request(key, "GET") or {}
            if (seen.get("head"), seen.get("base")) == (head_sha, base_sha):
                return now - float(seen.get("seen_at") or now) >= CONFLICT_CONFIRM_SECONDS
            agent_conversation._kv_request(
                key, "PUT", {"head": head_sha, "base": base_sha, "seen_at": now}
            )
        except Exception as exc:  # noqa: BLE001 - unconfirmed is not a conflict
            print(
                json.dumps({
                    "repository": self.repository,
                    "pr": pr["number"],
                    "conflict_check": f"{type(exc).__name__}: {exc}",
                }),
                flush=True,
            )
        return False

    @staticmethod
    def _forget_unmergeable(key):
        try:
            agent_conversation._kv_request(key, "DELETE")
        except HTTPError as exc:
            if exc.code != 404:
                raise
        except ValueError:
            pass  # a deletion answered with an empty body

    def run(self):
        ready_label, in_progress_label, _ = self._status_labels()
        # The developer works only on these statuses: it starts `status/ready`
        # issues and does the follow-ups of `status/in-progress` ones. Any
        # other status (triage, needs-decision, blocked) or none starts nothing.
        working = {ready_label, in_progress_label}
        branch_prefix = self.config.get("branch_prefix", workflow.BRANCH_PREFIX)
        repository = self.gh("GET", "")
        repository_id = repository["id"]
        base_branch = self.config.get("base_branch") or repository["default_branch"]
        base_sha = self.gh("GET", f"/branches/{quote(base_branch, safe='')}")["commit"]["id"]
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
            if issue is None or not working & self._label_names(issue):
                continue
            if not self.dependencies_complete(issue):
                # A prerequisite was added after work started: the follow-ups
                # pause, with no conversation and no status change, and the
                # first scan after the last one closes resumes them. The
                # watchdog reports the wait once it is overdue.
                continue
            # A pull request waiting on a person gets no run until a person
            # acts; each person input releases one revision.
            hold = self.operator_hold(pr, issue_number, "developer", issue)
            if hold and hold["parked"]:
                self.report_operator_hold(pr, hold, "developer")
                continue
            sha = pr["head"]["sha"]
            statuses = self.statuses(sha)
            review_failed = statuses.get("software-factory/review") in {
                "failure",
                "error",
            }
            wip = (pr.get("title") or "").lstrip().upper().startswith("WIP:")
            failed_ci = any(
                state == "failure" and not name.startswith("software-factory/")
                for name, state in statuses.items()
            )
            required_ci = []
            if (failed_ci or wip) and (pr.get("base") or {}).get("ref"):
                try:
                    required_ci = [
                        check["name"]
                        for check in self.required_check_contexts(pr["number"], pr=pr)
                        if not check["name"].startswith("software-factory/")
                    ]
                except HTTPError as exc:
                    print(
                        f"Could not read required checks for {self.repository} "
                        f"PR #{pr['number']}: HTTP {exc.code}", flush=True
                    )
            failed_context = next(
                (name for name in required_ci if statuses.get(name) == "failure"), None
            )
            if failed_context is None and statuses.get(TESTS_CONTEXT) == "failure":
                failed_context = TESTS_CONTEXT
            # A check that could not run cannot be fixed by a code revision.
            tests_failed = (
                dict(self.status_details(sha, failed_context) or {}, context=failed_context)
                if failed_context else None
            )
            wip_ready = bool(wip and required_ci and all(
                statuses.get(name) == "success" for name in required_ci
            ))
            if review_failed and only_quiet_reviews(
                pr["head"]["sha"], self.reviews(pr["number"])
            ):
                # Every review of this head reported no defect and asked
                # nothing, so there is nothing to answer, and an answer would
                # start another review of the same commit.
                review_failed = False
            conflict = self._confirmed_conflict(pr, base_branch, base_sha)
            refresh_failure = self._blocked_refresh_failure(pr, base_sha)
            wip_ready = wip_ready and not (
                review_failed or conflict or tests_failed or refresh_failure
            )
            if not (
                review_failed or conflict or tests_failed or refresh_failure or wip_ready
            ) and self._ready_with_open_pr(issue, pr) != "restart":
                continue
            delivered = self._try_submit(
                repository_id,
                issue,
                pr["head"]["ref"],
                (pr.get("base") or {}).get("ref") or base_branch,
                base_sha,
                revision=pr,
                conflict=conflict,
                tests_failed=tests_failed,
                refresh_failure=refresh_failure,
                wip_ready=wip_ready,
            )
            if (
                hold
                and delivered
                and delivered.get("disposition") in STARTED_DISPOSITIONS
            ):
                hold["consume"]()

        ready = [
            issue
            for issue in issues.values()
            if issue["number"] not in issue_prs
            and working & self._label_names(issue)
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
                issue_prs=issue_prs,
            )


def main():
    # One conversation per issue, each in a working directory of its own, so
    # one issue's checkout can never occupy another issue's working directory
    # and a resumed issue returns to the directory it left. budget_watch reads
    # the step budget at startup, launches conversations under it, and the tick
    # watches the running ones against it (issue #10).
    with AgentConversationDispatcher(
        isolated_workspaces=True, budget_watch=True, usage_limit_hold=True
    ) as dispatcher:
        run_repositories(IssueToPR, dispatcher=dispatcher)
        dispatcher.watch_budgets()


if __name__ == "__main__":
    main()
