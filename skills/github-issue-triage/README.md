# GitHub issue triage

Prioritize issues and define observable acceptance criteria using
[SKILL.md](SKILL.md). The scanner honors Forgejo issue dependencies and sends changed issues
to conversations using the selected profile.

## Issue status

Every open issue carries exactly one status, an organisation label of one
exclusive scope: `status/triage`, `status/needs-decision`, `status/ready`,
`status/blocked` or `status/in-progress`. Adding one replaces the other, so
triage adds exactly one status label per call and never removes one. A
station's config may rename them (`triage_label`, `needs_decision_label`,
`ready_label`, `blocked_label`, `in_progress_label`); the names above are the
defaults. The labels belong to the organisation and are never created here.

Each scan, before it sends anything:

- skips `status/in-progress` issues: the developer owns them until the merge,
  and nothing written on them is triage's input;
- sets `status/blocked`, without a conversation, on an issue with an open
  prerequisite (see below), and triages it once they all close;
- adds `status/triage` to an issue with no status;
- leaves a `status/needs-decision` issue alone until an account that is not a
  factory account comments on it, edits a comment, or edits the issue after its
  newest `status/needs-decision` labeled event. Factory accounts are triage's
  own, those in `factory_accounts`, and those starting with
  `factory_account_prefix` (default `factory-`). The timeline says when the
  label was set, so an issue the developer gave up on waits as well. Forgejo
  records no timeline entry for a body edit, so a body edit is an issue updated
  later than everything on its timeline: an edit that something else follows
  before the next scan is not seen, so answer with a comment.

A published decision sets `status/ready` (ready, when the readiness policy lets
triage grant it) or `status/needs-decision` (decision_needed). For
decision_needed the order is: an issue in `status/ready` first moves to
`status/triage`, which revokes readiness while triage still owns the issue;
then the decision comment is written; then `status/needs-decision`, before the
body changes. So the developer never starts an issue whose decision is half
written, and an issue never waits for a person without the questions. A
publication that failed part way leaves the issue in `status/triage` or where
it was, so the next scan sends it again, and the retry finds its own comment
instead of posting a second one. Triage's own `status/triage` write is not an
input of the fingerprint, so it starts no new triage. An issue in `status/ready` or
`status/needs-decision` that carries the completion marker of its current
inputs is decided and is not sent again. The operator may set `status/triage`
to ask for re-triage, or `status/ready` directly: another account's
`status/triage` or `status/ready` label events are inputs of the fingerprint,
so either starts a fresh triage. (Events of the old `ready-for-dev` label stay
in the fingerprint as history, so that moving to the statuses does not change
every digest.) The `needs-operator` and `stalled` flags are the developer's and
the watchdog's; triage never writes them.

## Prerequisites

When a closed prerequisite contains a decision needed by this issue, triage
reads the prerequisite and its discussion before asking the operator again.
Use the recorded decision in the readiness criteria.

What an issue waits for is its Forgejo issue dependencies (the issue is
"blocked by" each one), in this or another repository. Text naming a
prerequisite does not create a dependency. The scanner reads every open issue's
dependencies (`GET .../issues/{n}/dependencies`, every page) and:

- sets `status/blocked` and starts no conversation while any dependency is an
  open issue or pull request, or one its account cannot read (a pull request
  is complete once merged or closed);
- folds every dependency's repository, number and state into the issue's
  input digest, so triage looks at the issue again exactly once when the last
  one closes, and again whenever a person adds or removes a dependency (unless
  the issue is `status/in-progress`). A closed dependency stays listed. Its
  title, body and comments are supplied as untrusted context so triage can use
  its completed decision to resolve questions on the dependent issue. Changes
  to that context also change the digest.

When triage decides an issue must wait for an open issue or pull request, the
recommendation's `dependencies` names it as `N` (this repository) or
`owner/repo#N` (another repository the account can read), and the decision
comment links each one and says why. It is recorded as a Forgejo dependency:

- in guarded mode the publisher reads the issue's dependencies, adds only the
  missing open ones, and refuses the issue itself or one it cannot read before
  writing anything;
- in direct mode (no `triage_publisher_path`, as production runs) the agent
  reads them with gitea-mcp `issue_read` `get_blocked_by` and adds each missing
  one with `issue_write` `add_dependency` (`dependency_type: blocked_by`).

Triage never removes a dependency and writes no prerequisite as text; the
managed section has no dependency part. A wrong dependency keeps the issue
blocked, with no triage run, until a person removes it; the delivery watchdog
reports it once it is overdue. Issues without dependencies keep the same input
fingerprint as before this behavior, so enabling it does not re-triage the
backlog.

## Undecided issues

An open issue that carries a triage block and the current completion marker
(`triage-source` in legacy mode, `triage-complete` with the CLI publisher) but
neither `status/ready` nor `status/needs-decision` is not treated as decided. The
scanner sends it back to triage once per body hash, under the delivery key
`<digest>:undecided`, which later scans reproduce so the dispatcher does not
send it twice. If that conversation has ended and the issue is still without a
decision status, the scanner posts one comment saying triage twice ended
without a decision and then sets `status/needs-decision` (a scan that failed
between the two finds its comment and only sets the status). The same applies to an issue with
no block at all, except that an issue another account made `status/ready` is
sent once more but never escalated: the readiness is theirs. The comment
carries the `triage-source` marker, so it does not change the issue's input
fingerprint, and the completion marker of that digest, so the issue counts as
decided for those inputs. An edited issue or a person's comment is a new hash
and gets a fresh triage. Whether the re-send has ended is read from the
dispatcher with `delivery_finished`, which only reads and never starts or
resumes a conversation.

## Publication modes

Legacy agent publication is the default. The optional `triage_publication.py`
helper validates JSON recommendations and checks human inputs before every write.
It preserves text outside managed markers and edits/deletes only triage-marked
comments from the authenticated account. It skips identical writes and stops on
ambiguous markers. GitHub Actions readiness comments provide context, but neither
change the human-input fingerprint nor override policy.

For an operator-only decision, the recommendation includes an
`operator_blocker` with the exact `action` and responsible `owner`. It is a
decision_needed decision, so the issue moves to `status/needs-decision`, and
guarded publication posts the action, owner, and issue link in the existing
triage-owned decision comment. A changed action creates a fresh comment
notification; unchanged input is idempotent. Station-resolvable prerequisites
leave `operator_blocker` null. The publisher refuses an issue that is
`status/in-progress` when it starts: the developer took it meanwhile.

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
Unknown, changed, or unsupported policies block new `status/ready` grants,
preserve the existing status, and still allow criteria publication. No repository checker runs.

Precreate the `priority:low/medium/high` labels; the `status/` labels are the
organisation's. Use the same account for scanner and publisher. Its fine-grained PAT needs selected-repo
Issues read/write, Contents read, and permission lookup access. Never put token
values in prompts or automation definitions.

## Races and retries

- Checks and writes are not atomic: people or other automations can change inputs
  between GET and PATCH. There is no shared lock or all-or-nothing update across
  issue bodies, comments, and labels. Changed inputs stop publication; the next
  scan recomputes the recommendation.
- The input fingerprint includes other accounts' `status/ready` and
  `status/triage` changes from the issue timeline, but excludes the
  publisher's and GitHub Actions' label changes.
- A completion receipt is saved only after publication finishes. Partial writes
  change the guarded-mode delivery key, allowing retries. If an unchanged failure
  is marked finished by the dispatcher, manually retry the same command.
- Configured policy changes affect the fingerprint. Upstream policy changes alone
  do not automatically retriage unchanged issues with managed markers.

If the only blocker is an open dependency, triage parks an already-ready issue by adding the blocked status in one Forgejo label call. The exclusive label replaces the ready status automatically.
