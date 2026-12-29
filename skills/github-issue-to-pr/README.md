# GitHub Issue to PR

Create an automation that implements GitHub issues when a configurable trigger
label is applied, and opens the pull request for you.

## Trigger

This skill is activated by:

- `/issue-to-pr:setup`

## Features

- Implements an issue on demand by watching for a GitHub label event
- Watches several repositories from a single automation, each with its own state
- Processes each label application exactly once, with persistent state
- Re-runs on demand by removing and re-applying the label, on a fresh branch
- Clones the default branch for the agent, and removes the clone when the task
  ends, so nothing accumulates between runs
- Lets the agent open the pull request, and opens it in Python when the agent did not
- Opens draft pull requests by default, titled `[#42] <issue title>`, with the
  agent's summary and `Closes #42` in the body
- Comments on the issue when work starts, when it finishes, and when it does not
- Posts the agent's answer instead of a pull request when it made no changes
- Caps how many conversations one poll starts, so a labelled backlog does not
  start dozens at once

## Where each issue runs

Each issue conversation gets an empty working directory of its own, below the
run's workspace, and checks the repository out into a `repo/` subdirectory of
that directory rather than its root. One issue's files therefore never occupy
another issue's working directory, and a resumed issue returns to the directory
it left instead of starting over. The agent runtime loads plugins, hooks and
skills from the working-directory root, which is why the checkout is kept out of
it.

## Issue status on Forgejo

The Forgejo developer station (`scripts/worker.py`) reads an issue's state from
one exclusive `status/` label. It starts work on `status/ready` issues, moves
each to `status/in-progress` once its conversation exists, does waits, asks,
answers and review revisions on `status/in-progress` issues without changing
the status, and moves an issue it gives up on to `status/needs-decision`.
`needs-operator` is a separate flag for a question the developer asked. The
label names are station settings (`trigger_label`, `in_progress_label`,
`needs_decision_label`).

## What the agent is told, and what it can reach

For a Forgejo deployment using native review requests, set
`review_request_logins` to the reviewer account names in the worker bundle
configuration. The developer asks those accounts to review the ready PR or
its revised head using gitea-mcp. Without that setting, the bundle uses the
existing review label.

The prompt names the repository, the issue number and title, and its URL. The
agent fetches the description, the discussion, and anything they link to itself -
a copy pasted at dispatch would already be stale, and it would stop where the
issue's own text stops.

Reading that needs credentials, so the conversation is handed exactly one secret,
`GITHUB_PERSONAL_ACCESS_TOKEN`, and none of the deployment's MCP servers.
`AGENT_SECRET_NAMES` is an allow-list, so the rest of the secret store stays out
of reach of a conversation whose instructions came from an issue. Set it to `[]`
for public repositories if you would rather it held nothing.

The agent commits, pushes its branch, and opens the pull request itself, so it
appears as soon as the agent stops instead of waiting for the next poll. The
script verifies that on GitHub rather than trusting the agent's word, and opens
the pull request itself when the agent did not - a failed push or a dead
conversation never loses the work. `origin` carries no credential, so each GitHub
command has to name `GITHUB_PERSONAL_ACCESS_TOKEN`, which the SDK injects only
into a command that mentions it and masks in the output.

## Two setup paths

The `/issue-to-pr:setup` conversation substitutes the constants at the top of
`scripts/main.py` and uploads the result. The catalog entry
(`automations/catalog/github-issue-to-pr/`) ships the same script unmodified as
a **bundle** and renders a `config.json` beside it from the setup form, which the
script loads over those constants. Both paths produce the same automation: a
tarball the automation service runs on a cron, not a prompt handed to an agent.

## Prerequisites

Set `GITHUB_PERSONAL_ACCESS_TOKEN` in OpenHands Settings -> Secrets. The token
must be able to read the repositories, read and write issues (for the progress
comments), **write contents** (to push the branch), **write pull requests**, and
carry the **`workflow` scope** - an issue asking for a CI change makes the agent
touch `.github/workflows/`, and GitHub rejects the entire push from a token
without it.

The automation runtime must have `git` available; the script clones, commits, and
pushes with it.

## Quick Start

Ask OpenHands:

> "Set up an issue-to-PR automation for my `myorg/backend` repo using the
> `openhands` label."

After setup, apply the configured label to an issue to queue an implementation.
To ask for another attempt later, remove and re-apply the label.

## See Also

- [SKILL.md](SKILL.md) - Full setup workflow reference
- [references/state-schema.md](references/state-schema.md) - State document and
  task lifecycle

## Pull requests waiting on a person (`needs-operator`)

While a pull request, or the issue it was opened for (`<branch_prefix>-<N>`),
carries `needs-operator`, this station starts no run on it and posts nothing;
each scan prints one `…-operator-hold` line for it. The hold lifts when the label
is removed, or when an account that is not a factory account comments on the
pull request or its issue, or re-applies this station's trigger label there,
after the label was last added (a review command is such a comment). Each person input releases one run of this station; a later
scan with no newer input skips the pull request again. Factory accounts are the
station's own login, `trigger_reviewer` and the `factory_accounts` config key (a
list or comma-separated string; list every station account there). The reviewer's
staging-wait notice never counts as person input.
