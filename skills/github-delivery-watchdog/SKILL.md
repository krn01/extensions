---
name: github-delivery-watchdog
description: Report queued issues that stop moving, then merge only pull requests with independent review, tests, and passing CI.
triggers:
- /github-delivery-watchdog
---

# GitHub delivery watchdog

This is a deterministic scheduled host command. It creates no agent or
conversation and needs no agent profile. Configure a repository-scoped
fine-grained PAT with Contents and Issues read/write plus Pull requests, Actions,
Commit statuses, and Metadata read. Contents write permits merge; Issues write
retains the review label when the branch is updated. Never put the token value in
the automation definition.

Package `scripts/worker.py` as `worker.py` and the shared
`scripts/github_client.py` as `github_client.py`.
The catalog bundle declares these exact files. Its `config.json` supplies
`repos`, `branch_prefix`, and the saved secret name. The shared GitHub client
resolves only that named secret. Automation owns scheduling and cancellation.

Set `branch_prefix` (default `openhands/issue`), `stall_hours` (default `4`),
`dependency_wait_hours` (default `72`, fractions allowed),
`review_trigger_label` (default `openhands-review`), and `summary_repository`
(default `krn01/openhands-factory`). The issue labels default to the factory's
issue statuses and can be renamed with the same-named keys: `trigger_label`
(`status/ready`), `in_progress_label` (`status/in-progress`), `blocked_label`
(`status/blocked`), `needs_decision_label` (`status/needs-decision`),
`operator_label` (`needs-operator`) and `stalled_label` (`stalled`). The
credential must read every configured repository and write issues in the
summary repository.

The watchdog's own flag is `stalled`; no other station writes it, so it never
needs to prove who added it. An issue's prerequisites are its Forgejo issue
dependencies (what it is "blocked by", in any repository), read once per open
issue and scan from every page of `GET .../issues/{n}/dependencies`; issue text
is never read for them. A closed issue or pull request, merged or not, is
complete; an entry the account cannot read counts as open.

The watchdog makes four kinds of issue report. Each new report adds `stalled`;
it never changes the status, never edits a report, and never adds or removes a
dependency.

- **Stall.** An open issue in `status/ready` or `status/in-progress` with no
  open delivery-branch PR, no open or unreadable prerequisite and no merged
  delivery (below), where neither the newest addition of either status nor the
  latest branch commit is within `stall_hours`. Reported once per status/commit
  episode. It stays silent while a developer is busy in the same repository: a
  commit pushed to, or a comment by the author on, any other open
  delivery-branch PR within `stall_hours`; an issue already flagged keeps its
  flag meanwhile. A failed activity lookup fails the scan for that issue.
- **Overdue prerequisite.** An issue in `status/blocked` or
  `status/in-progress` whose open prerequisite has waited longer than
  `dependency_wait_hours`. The wait starts at the newest `add_dependency` entry
  on the issue's timeline naming that prerequisite (repository and number
  both), or at the issue's creation when there is none, and the report says
  which. One comment per issue, prerequisite and wait start names the
  prerequisite, the age, who added the dependency, and who can resolve it: the
  assignees, else the operator for `needs-operator` or `status/needs-decision`,
  else the developer station for `status/ready` or `status/in-progress`, else no
  owner. It says that removing a wrong dependency releases the issue and that a
  comment alone does not: a blocked issue gets no triage run, so this report is
  how a person finds a wrong dependency.
- **Unreadable prerequisites.** An open issue with dependencies the account
  cannot read, reported on the scan that finds them: how many, each one the
  issue's timeline names (its net `add_dependency` entries, less the visible
  dependencies and the visible issues it blocks), and that the operator gives
  the station accounts read access or removes them. Keyed by the named set (or
  the count when the timeline names none), so a changed set is reported again.
- **Merged delivery, issue still open.** An open issue with no open delivery PR
  whose delivery PR (`GET /pulls/{base}/{delivery branch}`) merged after the
  issue's newest `status/ready` event and more than `stall_hours` ago, which
  happens when a prerequisite was added after work started: Forgejo does not
  close an issue with an open dependency. Reported once per pull request,
  naming it and the open prerequisites; the operator closes the issue. No
  station closes it.

One decision per issue and scan removes `stalled` only when none of these
conditions remains, for example once the delivery PR opens, or once a person
removes a wrong dependency or the prerequisite closes. A report already posted
is not repeated, and a `stalled` flag someone removed is not put back until a
new report is made.

Before merging an otherwise ready pull request, the watchdog reads the pull
request's own Forgejo dependencies. While any is open or unreadable it neither
updates the branch nor tries the merge (Forgejo refuses it), and keeps one
comment on the pull request naming them, edited in place when the set changes;
once none is left it edits that comment to say so and merges as usual.

Once daily it updates one `Waiting on the operator` issue in the summary
repository, listing the open issues and PRs across the configured repositories
that carry `needs-operator`, `stalled` or `status/needs-decision`, each with its
flags and how long it has waited. That summary issue carries
`status/needs-decision` from its creation (an existing one without any `status/`
label gains it), so triage never takes it up, and it never lists itself. A
summary repository without that label (and so without the issue statuses) gets
an unlabelled summary.

Set `review_stall_hours` (defaults to `stall_hours`; fractions are allowed) for
open factory PRs: open, non-draft, same-repository PRs from `<branch_prefix>-N`.
On the current head, `software-factory/tests`, `software-factory/review` and every
`software-factory/review/<reviewer>` context the PR carried on an earlier head
must be `success`. A context that is absent, `pending` or `error` for longer than
`review_stall_hours` after the head became current (the latest push entry in the
PR timeline, else the later of PR creation and the head commit time) is reported
in one watchdog comment per PR: the head SHA, each unmet context with its state
and description, the wait, and the station that can act (the reviewer, the
reviewer stations, or the acceptance station). The comment is edited in place
when the state changes, when the head moves on, and when the results arrive; an
unchanged state is not rewritten. A `failure` is a verdict for the developer and
is not reported. This pass adds and removes no labels and never blocks merging.

Set `wip_stale_hours` (default 6, positive hours) for open factory PRs with a
`WIP:` title. The watchdog measures from the latest of WIP entry, the current
head's arrival and the PR author's last comment. It posts one comment per
inactivity period and adds `needs-operator`. Another developer commit or
comment starts a new period. The watchdog leaves the title and operator label
in place.

Set `base_branch` (defaults to the repository's default branch), and
`required_workflow_ids` when particular Actions workflows must run. The
watchdog merges only a non-draft PR that Forgejo reports as mergeable. On a
CI-only protected branch, each required check must pass on the current head and
Forgejo enforces approvals. Repositories that use acceptance still need passing
`software-factory/tests` and `software-factory/review` on the exact head, plus
passing statuses and Actions. Missing,
pending, failed, or inaccessible evidence does not permit merge, and a changed head
requires fresh review and tests. Only a ready PR that is behind the default branch
is updated (only if the head is still the one it checked; a push in the gap is
merged into and re-reviewed): every update is a new commit that needs both reviews
and the tests again, so a PR that is not ready is left as it is, and a merge to
the default branch does not send every open PR back through review. After a
successful update the watchdog adds the review trigger label; the new head is
reviewed and tested on a later run. Several ready PRs may be updated in one scan.
On a CI-only branch, refreshing a behind PR with required approvals also needs
current-head approvals from the designated `review_request_logins`. Without
those configured logins, the watchdog leaves a behind PR for its developer to
refresh. A current branch stays untouched. The merge request carries the head
commit id it checked.

For repositories in `native_auto_merge_repos`, the watchdog requests Forgejo
auto-merge for that exact head once the same eligibility checks pass. Forgejo
executes the merge under the repository's branch protection. A recorded request
can be queued before Forgejo reports the pull request as merged.

Every scan also reads whether each open PR on the configured issue-number branch
prefix still merges cleanly into the default branch (Forgejo's `mergeable`),
without updating it. A conflicting PR (not a draft: Forgejo's own `draft` field,
which a `WIP:` or `[WIP]` title prefix sets) gets one
"Managed branch refresh is blocked" comment for the developer, keyed by head and
base commit so an unchanged scan adds none, and its head is left as it is.

Configure the watchdog and the `github-issue-to-pr` developer automation with
tokens for the same GitHub account. The developer worker verifies the author of
the watchdog's blocked-update handoff against its own authenticated `/user`
identity; using different accounts causes that handoff to be ignored. Both
automations default to `GITHUB_PERSONAL_ACCESS_TOKEN`.

On repositories using acceptance, both acceptance statuses are required.
Actions can be disabled if `required_workflow_ids` is empty. When workflow IDs
are configured, those workflows must also succeed on the current head. On a
CI-only branch, configure required checks in Forgejo branch protection.
Forgejo enforces the final merge gate.
