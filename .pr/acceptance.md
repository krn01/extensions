# Acceptance criteria and validation commands

This document maps each acceptance criterion of `krn01/extensions#1` to the
test or command that demonstrates it, and records the exact commands to run.
It is part of the PR artifacts and is removed from `main` after merge, like
the rest of `.pr/`.

## Baseline

- Repair branch base: `76c7aa6fdc45bbc6e8e4f93a38370886f44d690b`
  (`OpenHands/extensions` main).
- Branch: `openhands/issue-1`.
- Installed bundle being replaced: `@openhands/extensions` 0.45.0,
  `github-issue-to-pr` bundle `1.2.4` -> repaired `1.2.5`.

## Acceptance criteria and evidence

### 1. Multiple ready issues yield independent working directories

- Test: `tests/test_github_issue_to_pr_isolation.py::test_simultaneous_issues_get_independent_workspaces`
  - three ready issues (the incident's #13/#15/#17) across two repositories
    in one scan produce three distinct `<run>/conversations/<uuid>` directories;
    none is the run workspace.
- Command: `uv run pytest -q tests/test_github_issue_to_pr_isolation.py`

### 2. No bundle-file contamination

- Test: `tests/test_github_issue_to_pr_isolation.py::test_bundle_is_never_a_conversation_workspace`
  - no conversation working directory is the bundle directory and no prompt
    names it.
- The instruction test also asserts the clone target is `repo`, never `.`:
  `test_instruction_keeps_git_out_of_the_working_directory`.

### 3. Stable resume across runs and restarts

- Test: `tests/test_github_issue_to_pr_isolation.py::test_later_scan_with_a_different_run_root_resumes`
  - a scan from a different run root attaches to the conversations the first
    scan created and starts no new ones; the KV records still name them.
- Test: `tests/test_agent_conversation_dispatch.py::test_isolated_resume_returns_to_the_conversations_own_directory`
  - the isolated directory is a function of the stable conversation id, so a
    resumed issue returns to the directory its checkout lives in.
- Test: `tests/test_agent_conversation_dispatch.py::test_new_launch_does_not_relocate_a_stored_old_conversation`
  - enabling isolation never moves a conversation the old bundle created.

### 4. The pre-fix failure is reproduced and removed

- Test: `tests/test_github_issue_to_pr_isolation.py::test_pre_fix_entrypoint_reproduces_the_shared_directory`
  - with isolation off (the old dispatcher default), the same scan hands
    every conversation one shared directory - the collision that caused the
    incident. This test pins the regression boundary: the repair only holds
    because the entrypoint opts in.

### 5. Default behavior outside the opt-in is unchanged

- Test: `tests/test_agent_conversation_dispatch.py::test_default_dispatcher_still_shares_the_run_workspace`
  - callers that do not pass `isolated_workspaces=True` keep the old behavior.

### 6. Existing-conversation migration

- The launch code does not relocate stored old conversations; the operator
  migration/rollback checklist is in `.pr/notes.md` (documentation only, not
  executed). Retention protection for the incident evidence is step 1 there.

## Commands to run (recorded results)

From the repair checkout:

```bash
uv sync --group test
uv run pytest -q                                          # full suite
uv run pytest -q tests/test_github_issue_to_pr_isolation.py
uv run pytest -q tests/test_agent_conversation_dispatch.py
uv run pytest -q tests/test_github_developer_delivery.py
npm run build:automations                                 # regenerate bundle index
git diff --exit-code automations/bundle-index.js          # must be clean after build
uv run python scripts/sync_extensions.py --check          # only known coverage warnings
```

Recorded result of the full suite at the time of this PR: see
`.pr/analysis.md` (Tests section). The isolation suite adds 7 tests (5
isolation + 2 negative receipt regressions); the validator suite adds 6
rejection tests; the dispatch suite adds 4; the developer delivery suite
updates prompt assertions.

## Staging validation (operator-run, not in CI)

`scripts/validate_isolation.py` runs the repaired bundle against a staging Agent
Canvas with a throwaway repository and checks the acceptance properties
end to end. It is read-only against pre-existing Agent Server state and must
not be pointed at a deployment holding the incident evidence. Usage is in
the script's docstring; the canary steps it automates are also written out
for a human in `.pr/notes.md` step 5.

The validator rejects the false-success patterns a reviewer reproduced:

- a scan that exits non-zero, or prints `Failed to submit ...` (the
  `_try_submit` failure line the worker emits while still exiting 0), is a
  failure, never a pass;
- the first scan must produce `--issues` `created` receipts; fewer is a
  failure;
- the second scan must produce a resume receipt (`resumed`, `deduplicated`,
  or `in_progress`) for every conversation the first scan started; a
  missing or `created` receipt is a failure;
- after the resumed conversations finish, each must still have its working
  directory, and any `repo/` checkout's branch and HEAD must be unchanged
  across the cross-run resume;
- the delivered instruction is read back from the conversation's events, so
  the `repo/` check exercises what was actually sent, not the bundle source.

`tests/test_validate_isolation.py` pins these rejection cases against the
validator's real parsing function with synthetic scan output, including the
exact `Failed to submit` pattern the reviewer reproduced.

The staging run itself has not been executed in this workspace: the only
Agent Server reachable here is the live Agent Canvas instance, which is not
a disposable staging deployment and holds the incident evidence. The
operator is preparing a disposable staging server; the script is provided
so that run can happen before production approval. No staging success is
claimed until that run completes and its output is attached.

## Bundle packaging (operator-run, not in CI)

`.pr/package_bundle.py` builds the deployment artifact exactly as the
automation service unpacks it - the manifest's four files at the manifest's
names - and writes `github-issue-to-pr-<version>.tar.gz` plus a `.sha256`
sidecar:

```bash
python3 .pr/package_bundle.py --out-dir /tmp/bundle-artifacts
```

The sidecar checksum and the manifest bundle version (`1.2.5`) are the
evidence of which artifact is installed; the rollback checklist in
`.pr/notes.md` step 6 reinstalls the previous version (`1.2.4`) from the
same source.

## What is deliberately not validated here

- Full-lifecycle serial delivery (one active issue per repository across
  development/review/repair/merge) is deferred and out of scope for this PR;
  see `.pr/design.md` "Not in scope".
- The legacy `main.py` upload flow is unchanged and unaffected.