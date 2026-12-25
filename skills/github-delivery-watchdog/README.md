# GitHub delivery watchdog

Report queued issues that stop moving, then merge only pull requests with independent review, tests, and passing CI.

Run this independently from issue triage, implementation, and review. Configure
a fine-grained PAT by its saved secret name. The watchdog reports open issues
that have a developer trigger label but no recent label or delivery-branch
activity, then maintains a daily operator summary across the configured
repositories. The developer trigger and review retrigger labels are configured
separately. It also reports open factory PRs whose current head has waited past
`review_stall_hours` for a required review or acceptance result, in one comment
per PR and without labels. It also reports open issues parked behind an open `Depends on:`
prerequisite for longer than `dependency_wait_hours` (default 72), once per
prerequisite and wait start, naming the prerequisite, the age and who can
resolve it. It also uses Actions and commit statuses and sends a conditional
merge request for the exact accepted head. It does not create an agent or change
application code.

See [SKILL.md](SKILL.md) for permissions, acceptance gates, and configuration.
