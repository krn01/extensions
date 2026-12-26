# GitHub issue triage

Prioritize issues and define observable acceptance criteria using
[SKILL.md](SKILL.md). The scanner honors dependencies and sends changed issues
to conversations using the selected profile.

## Dependency parking

When triage decides an issue must wait for a same-repository issue or pull
request, it records each dependency as a `Depends on: #N` line in the
triage-managed section (kept for a `decision_needed` outcome as well as a
ready one), and gives the one-sentence reason in the decision comment. The
scanner then:

- skips the issue while any recorded dependency is an open issue or pull
  request (a pull request is complete once merged or closed), and
- re-triages the issue exactly once when the last one completes, dropping the
  triage-written `Depends on:` lines on that re-triage.

Author-written `Depends on:` lines outside the managed section are preserved
byte-for-byte and still honoured; they are never treated as triage-written.
Cross-repository dependencies are not supported: the parser reads `#N` as a
local number, so triage must not write an `owner/repo#N` form. Issues without
triage-written dependency lines keep the same input fingerprint as before this
behavior, so enabling it does not re-triage the backlog.

## Undecided issues

An open issue that carries a triage block and the current completion marker
(`triage-source` in legacy mode, `triage-complete` with the CLI publisher) but
neither `ready-for-dev` nor `needs-operator` is not treated as decided. The
scanner sends it back to triage once per body hash, under the delivery key
`<digest>:undecided`, which later scans reproduce so the dispatcher does not
send it twice. If that conversation has ended and the issue is still without a
decision label, the scanner adds `needs-operator` (creating the label if the
repository lacks it) and posts one comment saying triage twice ended without a
decision. The comment carries the `triage-source` marker, so it does not change
the issue's input fingerprint, and a `triage-escalated:<digest>` marker keeps the
escalation to once per body hash. An edited issue body is a new hash and gets a
fresh re-send. Whether the re-send has ended is read from the dispatcher with
`delivery_finished`, which only reads and never starts or resumes a
conversation.

## Publication modes

Legacy agent publication is the default. The optional `triage_publication.py`
helper validates JSON recommendations and checks human inputs before every write.
It preserves text outside managed markers and edits/deletes only triage-marked
comments from the authenticated account. It skips identical writes and stops on
ambiguous markers. GitHub Actions readiness comments provide context, but neither
change the human-input fingerprint nor override policy.

For an operator-only decision, the recommendation includes an
`operator_blocker` with the exact `action` and responsible `owner`. Guarded
publication adds `needs-operator` regardless of priority and posts the action,
owner, and issue link in the existing triage-owned decision comment. A changed
action creates a fresh comment notification; unchanged input is idempotent.
Station-resolvable prerequisites leave `operator_blocker` null. When the blocker
clears, publication removes `needs-operator` only if the latest label event
shows the triage account added it, preserving an independent operator label.
When an independent blocker is recorded after triage added the label, keep it in
an issue comment from a repository collaborator with `write`, `maintain`, or
`admin` permission. The comment must include a `### Independent operator action
required` section with nonempty `Action` and `Who must act` lines, followed by
the `<!-- needs-operator:independent -->` marker. The publisher checks the
author's current GitHub permission and rejects malformed marked comments.
Removing that marker when the independent action is resolved lets triage clear
its label on the next publication.

This opt-in is **not credential isolation**: the agent can still write directly.
Enforced isolation needs a separate trusted publisher, read-only agent credentials,
and runtime support for passing results to the publisher.

## Operator setup

Bundle `worker.py`, `triage_publication.py`, `github_client.py`, and
`agent_conversation.py`. Entrypoint: `python3 worker.py`.

1. Place the publisher, `github_client.py`, and protected config in the delegated
   workspace. Set `triage_publisher_path` and `triage_publisher_config_path` to
   absolute file paths. Set both or neither; neither keeps legacy mode.
2. Set `triage_publisher_workspace: "shared-host"` only after checking manually
   that the agent can access those paths. The flag asserts access; it does not
   prove sandbox visibility. The scanner checks files and the repository allowlist before dispatch, then
   loads readiness policies from that same protected publisher config for its
   input fingerprints. Do not duplicate policies in the scanner config. Remote/container paths are unsupported. If the
   agent cannot invoke the helper, stop; do not fall back to direct writes.
3. Cloud conversations are unsupported: bundling does not provision their files,
   and the dispatcher cannot retrieve structured results from them.

Publisher config uses existing `repos` and optional `triage_readiness_policies`:

```json
{
  "repos": ["owner/repo"],
  "triage_readiness_policies": {
    "owner/repo": {
      "mode": "authorized-writers",
      "files": {".github/workflows/issue-readiness-check.yml": "<audited GitHub blob SHA>"}
    }
  }
}
```

Audit current policy and pin every relevant file to its actual 40-character
GitHub blob SHA (the file-content identifier). Only writer-only policies are
supported: the helper checks current SHAs and live `write`/`maintain`/`admin`
permission. Never select this mode for a policy that checks issue content.
Unknown, changed, or unsupported policies block new readiness grants, preserve
existing labels, and still allow criteria publication. No repository checker runs.

Precreate `ready-for-dev` and `priority:low/medium/high` labels. Use the same
GitHub account for scanner and publisher. Its fine-grained PAT needs selected-repo
Issues read/write, Contents read, and permission lookup access. Never put token
values in prompts or automation definitions.

## Races and retries

- Checks and writes are not atomic: people or other automations can change inputs
  between GET and PATCH. There is no shared lock or all-or-nothing update across
  issue bodies, comments, and labels. Changed inputs stop publication; the next
  scan recomputes the recommendation.
- The input fingerprint includes human readiness-label changes from the issue
  timeline, but excludes the publisher's and GitHub Actions' label changes.
- A completion receipt is saved only after publication finishes. Partial writes
  change the guarded-mode delivery key, allowing retries. If an unchanged failure
  is marked finished by the dispatcher, manually retry the same command.
- Configured policy changes affect the fingerprint. Upstream policy changes alone
  do not automatically retriage unchanged issues with managed markers.
