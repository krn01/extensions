# Operator migration / rollback checklist (documentation only - not executed)

Scope: re-enabling the local `github-issue-to-pr` automation after the
checkout-isolation repair (`krn01/extensions` issue #1). Nothing here has
been executed; run these steps by hand, in order.

Before step 4, run the staging validation in `scripts/validate_isolation.py`
against a disposable Agent Server and a throwaway repository; it automates
the canary checks of step 5 and must not be pointed at a deployment holding
the incident evidence. Follow the full prerequisites and procedure in
`.pr/staging.md`. The validator now rejects every false-success pattern a
reviewer reproduced:

- a scan that prints `Failed to submit ...` or exits non-zero is a failure,
  never a pass;
- a conversation whose execution ends in `error` or `paused` is a failure;
  only `finished` is accepted, and the validator waits for the first turn to
  complete before recording any checkout baseline;
- a working directory with no real `repo/` checkout, an invalid branch/HEAD,
  or a missing sentinel file is a failure;
- a second-scan receipt of `deduplicated` or `in_progress` is NOT resume
  proof; only `resumed`/`retried` (a genuine new turn) is accepted. The
  validator drives that changed delivery by commenting on label-eligible
  issues, and by posting a failing `software-factory/review` status on any
  PR a first turn opened, so PR-linked issues are resume-eligible too.
- after the resume the working directory and `repo/` checkout must survive on
  the same branch with the sentinel still present. The HEAD may advance,
  because the resumed repair turn is told to address review findings and push
  revisions, so a new commit is legitimate; an identical HEAD is not required.

Its rejection cases are pinned by `tests/test_validate_isolation.py`. Do not
treat any earlier "PASS" from a pre-review validator version as evidence;
re-run the current script.

## 0. Prerequisites

- Baseline of the repair checkout: `76c7aa6fdc45bbc6e8e4f93a38370886f44d690b`
  (`OpenHands/extensions` main).
- Installed bundle being replaced: `@openhands/extensions` 0.45.0,
  `github-issue-to-pr` bundle version `1.2.4` -> repaired `1.2.5`.
- The automation is currently paused/disabled together with issue
  conversations #13/#15/#17. Keep it disabled until step 5.

## 1. Evidence retention (do not break this first)

- Do not delete, move, or clean `WORKSPACE_BASE` or anything under it. It
  still holds the colliding checkouts of conversations #13/#15/#17 and the
  shared `.git` that was removed; these are the incident evidence.
- Do not delete the paused issue conversations or their KV records
  (`agent-conversation-*` keys in the automation KV store).
- Take a backup copy of `WORKSPACE_BASE` (and, if you want KV safety, export
  the `agent-conversation-*` KV entries) before any re-enable step.
- Never print or copy token values while doing this; the conversation
  workspaces and KV records may reference secrets by name only.

## 2. Decide what happens to the old conversations

The repair does not relocate stored conversations; each keeps the working
directory it was created with. Choose one per conversation:

- **Let it finish in place** (safe default): leave #13/#15/#17 as they are.
  If one is resumed, it resumes in its old shared directory - which is exactly
  why it must not run while the repaired automation is also running.
- **Abandon it**: stop the conversation (agent server UI or API), then, only
  after confirming the stop, optionally remove its stale directory. Removing a
  directory under a *running* agent is not allowed - this is the failure mode
  the incident demonstrated.

## 3. Upgrade the automation bundle

1. Update the automation to a bundle built from the repaired source (bundle
   version `1.2.5`). On Agent Canvas this is the catalog card for
   `github-issue-to-pr`; the bundle version bump is the signal that what is
   installed is no longer current.
2. Keep the trigger label / repositories / branch prefix configuration as
   before; the repair changes no form fields.
3. The worker's new local instruction is "do all Git work in a `repo/`
   subdirectory". Existing conversations started with the old instruction
   cloned into `.`; they are covered in step 2, not migrated automatically.

## 4. Verify before enabling

- Run the repository test suite in the repair checkout:
  `uv sync --group test && uv run pytest -q` (must pass; see analysis.md for
  the recorded result).
- Confirm `automations/bundle-index.js` matches the manifests:
  `npm run build:automations` followed by `git diff --exit-code` on the
  generated files.
- Confirm `uv run python scripts/sync_extensions.py --check` reports only the
  known non-blocking coverage warnings.

## 5. Enable one repository first (canary)

1. Enable the automation for one repository only.
2. Apply the trigger label to one test issue.
3. Confirm a conversation starts with working directory
   `<WORKSPACE_BASE>/conversations/<uuid>` (not the run root) and that its
   clone is under `repo/` inside it.
4. Confirm a second labelled issue gets a *different* conversation
   directory; the two checkouts must not share any path.
5. Let the PR open, then confirm a review-fix revision resumes the same
   conversation and the same directory.

## 6. Rollback

To roll the repair back:

1. Disable the automation.
2. Reinstall bundle version `1.2.4` (the previous catalog/template version).
   The KV delivery records are forward/backward compatible; no KV migration
   was performed, so none needs undoing.
3. Conversations created under the repair live under
   `<WORKSPACE_BASE>/conversations/<uuid>`; if they are still needed, do not
   delete that directory - it holds their checkouts. Otherwise abandon them
   the same way as step 2.
4. Leave the evidence directories from step 1 untouched.

## 7. Known limitations recorded during review

- Isolation prevents the shared-run-path collision, but the old bundle's
  "clone into `.`" instruction would still collide if an *old* bundle
  conversation is resumed while another runs; hence step 2 must complete
  before step 5.
- The repair does not cap how many issue conversations run at once. That is
  the deferred serial-delivery work (see design.md), not a regression.
- Cloud/Enterprise runs are unchanged: each already runs in a sandbox of its
  own and the cloud instruction already used a `repo/` subdirectory.