# GitHub delivery watchdog

Report queued issues that stop moving, then merge only pull requests with independent review, tests, and passing CI.

Run this independently from issue triage, implementation, and review. Configure
a fine-grained PAT by its saved secret name. The watchdog reports open issues
in `status/ready` or `status/in-progress` that have no recent status or
delivery-branch activity and flags them `stalled`, then maintains a daily
operator summary across the configured repositories of issues with
`needs-operator`, `stalled` or `status/needs-decision`. It removes `stalled`
once nothing it reported remains. The issue label names and the review
retrigger label are configurable. It also reports open factory PRs whose current head has waited past
`review_stall_hours` for a required review or acceptance result, in one comment
per PR and without labels. It also reports `status/blocked` issues parked behind an open `Depends on:`
prerequisite for longer than `dependency_wait_hours` (default 72), once per
prerequisite and wait start, naming the prerequisite, the age and who can
resolve it, and flags them `stalled` too. It also uses Actions and commit statuses and sends a conditional
merge request for the exact accepted head. It does not create an agent or change
application code.

See [SKILL.md](SKILL.md) for permissions, acceptance gates, and configuration.
