# Staging validation prerequisites and procedure (documentation only)

This is the complete operator procedure for running
`scripts/validate_isolation.py` against the disposable staging Agent Server.
Nothing here has been executed by the repair; the operator runs it. The
staging server is separate state from the deployment holding the incident
evidence, and the validator must never be pointed at that deployment.

The validator now fails closed on every false-success pattern a reviewer
reproduced:

- a scan that exits non-zero, prints `Failed to submit ...`, or yields no
  receipt is a failure, never a pass;
- a conversation whose `execution_status` is `error` or `paused` is a
  failure; only `finished` is accepted, and the validator waits for the
  first turn to complete before recording any baseline;
- a working directory with no `repo/` checkout, an invalid branch/HEAD, or
  a missing sentinel file is a failure;
- a second-scan receipt of `deduplicated` or `in_progress` is NOT resume
  proof; only `resumed`/`retried` (a genuine new turn) is accepted, and the
  validator drives a changed delivery so a real resume must occur.

The validator drives the changed delivery two ways, because the worker only
resumes an issue through one of two paths:

- **label-eligible issues** (no open PR yet): the delivery key is the
  issue's `updated_at`, so the validator comments on each labelled issue to
  change it.
- **PR-linked issues** (a first turn that opened a PR): the worker leaves
  such issues out of the label-eligible `ready` set and only resumes them
  when the PR head carries a `software-factory/review` status of
  `failure`/`error`. The validator posts a failing `software-factory/review`
  status on each open PR head so those issues are eligible too. Without this,
  a successful first turn would silently drop the second-scan receipt and the
  validator would fail for the wrong reason.

## 0. Isolation and identity guarantees

- The validator gives every run a unique run identity: a fresh UUID
  `automation_id`, so the uuid5-derived conversation ids and KV keys can
  never collide with another validation run or with production records.
- It requires an **isolated** KV endpoint (`--automation-api-url` plus
  `--kv-token`) and refuses to run when that endpoint's host looks like
  production (`app.all-hands.dev`, `api.all-hands.dev`,
  `app.openhands.dev`).
- It deletes every KV key it created and every conversation it started on
  every exit path - success, a failed check, or a timed-out turn (unless
  `--keep-conversations`), so an unsuccessful run never leaves a conversation
  executing beside a removed working directory, nor a KV record behind.
- It never prints a credential value.

Do not supply production credentials or the production KV store. The staging
Agent Server at `127.0.0.1:18081` has separate state; the operator owns its
configuration and supplies a staging session key and a staging KV token.

## 1. Prerequisites

1. A **throwaway** GitHub repository used only for this validation, with a
   committed sentinel file so the checkout can be proven real and preserved:
   - create `isolation-sentinel.txt` with any content and commit it to the
     default branch;
   - the validator checks the sentinel is present in each conversation's
     `repo/` checkout before and after the resume.
2. At least `--issues` (default 3) **open** issues in that repository, each
   carrying the trigger label (default `openhands-staging`), and none with
   an open `openhands/issue-<n>` branch/PR.
3. A staging GitHub token stored under the secret name passed to
   `--github-token-secret`, scoped to the throwaway repository only.
4. A staging Agent Server session API key (`--session-api-key`).
5. An isolated KV endpoint and token (`--automation-api-url`,
   `--kv-token`) that is NOT the production store. On a local Agent Canvas
   this is the automation service's KV for the staging automation; confirm
   its host is not a production host.
6. The repaired bundle source available in this checkout (the validator
   unpacks it from `automations/catalog/github-issue-to-pr/manifest.json`).

## 2. Procedure

1. Confirm the staging server is reachable and holds no incident evidence:

       curl -s -o /dev/null -w "%{http_code}\n" \
         http://127.0.0.1:18081/api/conversations

   A `401` (auth required) or `200` is fine; the point is that this is the
   staging instance, not the evidence deployment.

2. Run the validator, supplying staging credentials only:

       python3 scripts/validate_isolation.py \
         --agent-server-url http://127.0.0.1:18081 \
         --session-api-key "$STAGING_SESSION_API_KEY" \
         --automation-api-url "$STAGING_AUTOMATION_API_URL" \
         --kv-token "$STAGING_KV_TOKEN" \
         --github-token-secret STAGING_GITHUB_TOKEN \
         --repository owner/throwaway \
         --trigger-label openhands-staging

   Exit code 0 prints
   `PASS: isolation, subdirectory checkout, and stable resume verified`.
   Any other exit code is a failure with a `FAIL:` line on stderr.

3. Attach the full stdout/stderr and the exit code to the PR as the staging
   evidence. Do not paraphrase or summarize it; the gate requires the actual
   command result.

## 3. What a passing run demonstrates

- every ready issue got a `created` receipt and its own
  `<run>/conversations/<uuid>` working directory (no shared run path);
- the delivered instruction keeps Git in `repo/`, read back from the
  conversation's events;
- every first turn reached `finished` before any baseline was recorded;
- each checkout had a valid branch/HEAD and the sentinel, recorded as the
  pre-resume baseline;
- the second scan, driven by a changed delivery, produced a genuine
  `resumed`/`retried` receipt for every conversation and the resumed turn
  reached `finished`;
- after the resume, each working directory and checkout survived on the same
  branch with the sentinel still present. The HEAD may advance, because the
  resumed repair turn is told to address review findings and push revisions,
  so a new commit is legitimate; an identical HEAD is not required.

## 4. Rollback of a staging run

The validator cleans up after itself on every exit path by default
(conversations and KV keys it created are deleted, whether the run passed,
failed a check, or timed out). If a run is interrupted and
`--keep-conversations` was set, or cleanup itself failed, delete the staging
conversations and KV keys by hand using the ids in the run's receipts. Never
touch the evidence deployment's conversations, workspaces, or KV records.

## 5. Out of scope for this validation

- Serial scheduling / full-lifecycle ownership and any temporary allowlist
  are NOT part of this repair and are not validated here.
- The production deployment and its paused issue conversations #13/#15/#17
  are untouched; see `.pr/notes.md` for their migration/rollback checklist.