# GitHub delivery watchdog

Report queued issues that stop moving, then merge only pull requests with independent review, tests, and passing CI.

Set `review_request_logins` in the worker bundle configuration to request those
Forgejo reviewers after the watchdog updates a PR branch. Without the
setting, the watchdog uses the existing review trigger label.

Run this independently from issue triage, implementation, and review. Configure
a fine-grained PAT by its saved secret name. The watchdog reports open issues
in `status/ready` or `status/in-progress` that have no recent status or
delivery-branch activity and flags them `stalled`, then maintains a daily
operator summary across the configured repositories of issues with
`needs-operator`, `stalled` or `status/needs-decision`. It removes `stalled`
once nothing it reported remains. The issue label names and the review
retrigger label are configurable. It also reports open factory PRs whose current head has waited past
`review_stall_hours` for a required review or acceptance result, in one comment
per PR and without labels. An issue's prerequisites are its Forgejo issue
dependencies. The watchdog also flags `stalled`, with one report each:
`status/blocked` and `status/in-progress` issues whose open prerequisite was
added longer than `dependency_wait_hours` ago (default 72), naming the
prerequisite, the age, who added the dependency and who can resolve it, and
saying that removing a wrong dependency releases the issue; issues with
dependencies its account cannot read; and issues left open after their delivery
pull request merged because a prerequisite was still open. It does not merge a
pull request that has an open dependency of its own, and says so once on it. It also uses Actions and commit statuses and sends a conditional
merge request for the exact accepted head. It does not create an agent or change
application code.

See [SKILL.md](SKILL.md) for permissions, acceptance gates, and configuration.
