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
`trigger_label` (default `ready-for-dev`), `review_trigger_label` (default
`openhands-review`), and `summary_repository` (default `krn01/openhands-factory`). The credential must
read every configured repository and write issues in the summary repository.
The watchdog reports open issues with the developer trigger label when no open
delivery-branch PR or unfinished dependency exists and neither the latest label
addition nor branch commit is recent. It reports once per label/commit episode,
adds `needs-operator` without removing the developer trigger, and clears only a
watchdog-added operator label when the delivery PR appears. It stays silent
while a developer is busy in the same repository: a commit pushed to, or a
comment by the author on, any other open delivery-branch PR within `stall_hours`.
A failed activity lookup fails the scan for that issue. A second pass reports an open issue that has stayed behind an open
`Depends on: #N` prerequisite longer than `dependency_wait_hours`, whether or not
it carries the trigger label. The wait starts at the newest `issue_ref` entry the
issue's body left on the prerequisite's timeline, or at the issue's creation
when none exists or the prerequisite is not found. One comment per issue,
prerequisite and wait start names the prerequisite, the age and its source, and
the assignees (else the operator for `needs-operator`, else the developer
station for the trigger label, else no owner). It adds `needs-operator` when
absent, and removes it only when it added it and the prerequisite closes or the
line is removed; it never edits a report or changes `Depends on:` lines. Once daily it updates
one `Waiting on the operator` issue in the summary repository, listing labeled
issues and PRs across the configured repositories.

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

Set `base_branch` (defaults to the repository's default branch), and
`required_workflow_ids` when particular Actions workflows must run. The
watchdog merges only a PR that is ready: `software-factory/tests` and
`software-factory/review` success statuses on the exact head, all other statuses
and Actions passing, a non-draft PR, and Forgejo reporting it mergeable. Missing,
pending, failed, or inaccessible evidence does not permit merge, and a changed head
requires fresh review and tests. Only a ready PR that is behind the default branch
is updated (only if the head is still the one it checked; a push in the gap is
merged into and re-reviewed): every update is a new commit that needs both reviews
and the tests again, so a PR that is not ready is left as it is, and a merge to
the default branch does not send every open PR back through review. After a
successful update the watchdog adds the review trigger label; the new head is
reviewed and tested on a later run. Several ready PRs may be updated in one scan.
A current branch stays untouched. The merge request carries the head commit id it
checked.

Every scan also reads whether each open PR on the configured issue-number branch
prefix still merges cleanly into the default branch (Forgejo's `mergeable`),
without updating it. A conflicting PR (not a draft or WIP) gets one
"Managed branch refresh is blocked" comment for the developer, keyed by head and
base commit so an unchanged scan adds none, and its head is left as it is.

Configure the watchdog and the `github-issue-to-pr` developer automation with
tokens for the same GitHub account. The developer worker verifies the author of
the watchdog's blocked-update handoff against its own authenticated `/user`
identity; using different accounts causes that handoff to be ignored. Both
automations default to `GITHUB_PERSONAL_ACCESS_TOKEN`.

Actions are optional when `required_workflow_ids` is empty; the two acceptance
statuses remain mandatory. A repository with Actions turned off (Forgejo answers
`/actions/runs` with 404 and the repository reads `has_actions: false`) has no
runs; `required_workflow_ids`, if set, then blocks the merge. Configure workflow IDs when GitHub Actions must also
supply evidence. Branch protection remains GitHub's final merge gate.
