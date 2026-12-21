# GitHub delivery watchdog

Report queued issues that stop moving, then merge only pull requests with independent review, tests, and passing CI.

Run this independently from issue triage, implementation, and review. Configure
a fine-grained PAT by its saved secret name. The watchdog reports open issues
that have a developer trigger label but no recent label or delivery-branch
activity, then maintains a daily operator summary across the configured
repositories. The developer trigger and review retrigger labels are configured
separately. It also uses Actions and commit statuses and sends a conditional
merge request for the exact accepted head. It does not create an agent or change
application code.

See [SKILL.md](SKILL.md) for permissions, acceptance gates, and configuration.
