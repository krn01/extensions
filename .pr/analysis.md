# Analysis and verification record

## Baseline

- Repository: `OpenHands/extensions`, cloned into `repo/` with the developer
  profile credential (`gh auth git-credential`), no embedded remote token.
- Baseline SHA: `76c7aa6fdc45bbc6e8e4f93a38370886f44d690b` (main).
- Upstream mechanism checked: PR #1017 `f62fe96dd282905a1493a4a7008abbfb9eaca700`
  added `AgentConversationDispatcher(isolated_workspaces=True)` and the
  `repo/` checkout convention for the reviewer. `git log` shows no later
  change to `skills/github/scripts/agent_conversation.py`,
  `skills/github-pr-reviewer/scripts/worker.py`, or
  `skills/github-issue-to-pr/scripts/*` after that commit, so the mechanism is
  current and was reused rather than reimplemented.

## Confirmed bug in installed 0.45.0

- `skills/github/scripts/agent_conversation.py` (installed copy) built one
  `RemoteWorkspace(working_dir=WORKSPACE_BASE)` and passed the same
  `LocalWorkspace(working_dir=...)` to every issue conversation.
- `skills/github-issue-to-pr/scripts/worker.py` (installed copy) instructed
  each local conversation to `gh repo clone <repo> .` and launched all
  eligible issues in one scan.
- Result: conversations #13/#15/#17 shared one run path, failed clones, and
  removed the shared `.git`.

## KV / CAS inspection (for the deferred serial work)

`agent_conversation.ReviewCoordination` shows the supported primitives: the
automation service KV endpoint supports conditional writes with
`if_version=<version>` and `nx=true` (create-only), and a lease pattern
(`owner`, `lease_until`). A future serial-delivery claim can reuse these; the
isolation repair deliberately does not add any of that.

## Workspace creation semantics (verified)

- `LocalWorkspace` does not create the directory at construction; the server
  creates it at conversation start (`ws_path.mkdir(parents=True,
  exist_ok=True)` in the SDK's local conversation impl). The upstream
  reviewer fix (#1017) relies on the same server-side creation for
  `<WORKSPACE_BASE>/conversations/<uuid>`, so the developer path inherits a
  proven mechanism.
- `RemoteConversation.create` serializes the workspace into the create
  request; attach never changes it. Hence old conversations are never
  relocated by the new launch code (covered by a dedicated test).

## Tests

Added/updated (repository style, no new dependencies):

- `tests/test_github_issue_to_pr_isolation.py` (new, bundle-level contract):
  - `test_simultaneous_issues_get_independent_workspaces`: three ready issues
    (13/15/17, the incident's) across two repositories in one scan get three
    distinct `<run>/conversations/<uuid>` directories, none is the run root.
  - `test_instruction_keeps_git_out_of_the_working_directory`: every prompt
    sends Git work to a `repo/` subdirectory and never `gh repo clone <repo> .`.
  - `test_pre_fix_entrypoint_reproduces_the_shared_directory`: with isolation
    off (the old default) the same scan hands every conversation one shared
    directory - the collision this repair removes.
  - `test_later_scan_with_a_different_run_root_resumes`: a scan from a
    different run root attaches to the first scan's conversations and starts
    no new ones; the KV records still name them.
  - `test_bundle_is_never_a_conversation_workspace`: no working directory or
    prompt names the automation bundle.
  - `test_changed_delivery_key_sends_a_genuine_new_turn`: a second scan
    whose issue revision changed reaches `send_message` and reports
    `resumed` - a genuine new turn, not a deduplicated no-op. This is the
    bundle-side guarantee the staging validator's resume check relies on.
  - `test_resume_of_a_running_conversation_reports_in_progress`: a second
    scan while the first conversation runs reports `in_progress`. This is
    NOT a genuine resume (no new turn ran); the staging validator rejects
    it as resume proof, and the bundle contract pinned here is that the
    conversation is neither duplicated nor given a second concurrent turn.
  - `test_failed_delivery_prints_failure_and_no_receipt`: a delivery
    exception prints `Failed to submit ...` and no receipt while the scan
    still exits 0 - the exact output pattern the staging validator must
    reject (reviewer-reproduced false-success case).
- `tests/test_validate_isolation.py` (validator negative regressions):
  - `_scan_receipts` rejects a non-zero exit, a `Failed to submit` line
    (even with exit 0), mixed receipts plus a failure, a malformed receipt,
    and parses an empty scan to no receipts so the caller's
    required-receipt checks fail.
  - `deduplicated` and `in_progress` are not resume dispositions; only
    `resumed`/`retried` are accepted as proof of a genuine new turn.
  - only `finished` is a successful terminal state; `_wait_terminal`
    returns an error for `error`/`paused` and times out on a still-running
    conversation instead of passing.
  - a missing/empty `repo/` checkout and a missing sentinel are detected,
    including a checkout deleted during resume while its parent directory
    survives (reviewer P2 regression).
  - a production-looking KV endpoint host is rejected; an isolated one is
    accepted.
  - `_bump_issues` comments only on labelled open issues (skipping pull
    requests and unlabelled issues) and yields no bumps on an API error.
  - `_mark_prs_review_failed` posts a failing `software-factory/review`
    status on each open PR head (so PR-linked issues are resume-eligible)
    and yields no marks on an API error.
- `tests/test_agent_conversation_dispatch.py`
  - `test_isolated_dispatcher_gives_each_conversation_its_own_directory`:
    three ready issues (13/15/17, the incident's) in one scan get three
    distinct `<WORKSPACE_BASE>/conversations/<uuid>` working directories, and
    none is the run workspace.
  - `test_default_dispatcher_still_shares_the_run_workspace`: the opt-in
    leaves the default behavior intact for other callers.
  - `test_isolated_resume_returns_to_the_conversations_own_directory`: a
    later delivery of the same issue resumes the same conversation id and the
    same isolated directory (stable resume across scans/restart).
  - `test_new_launch_does_not_relocate_a_stored_old_conversation`: enabling
    isolation attaches to, never moves, a stored old conversation.
- `tests/test_github_developer_delivery.py`
  - updated fan-out prompt assertions to the `repo/` subdirectory instruction
    (and the absence of `gh repo clone owner/repo .`);
  - `test_developer_entrypoint_isolates_conversation_workspaces`: the worker
    entrypoint passes `isolated_workspaces=True` and `CHECKOUT_DIR = "repo"`.

Reviewer-driven relocation and eligibility fixes:

- The validator moved from `.pr/validate_isolation.py` to
  `scripts/validate_isolation.py` (reviewer P1). `.pr/` is removed from
  `main` by the next release PR (`cleanup-pr-artifacts` in
  `.github/workflows/release.yml`); an unconditional loader of a `.pr/` file
  from `tests/` would then raise `FileNotFoundError` during pytest
  collection and block the suite. The test now loads the permanent
  `scripts/` copy, so the regression tests survive release cleanup.
- The validator now marks PR-linked issues resume-eligible (reviewer P2):
  when a first turn opens a PR, the worker leaves that issue out of the
  label-eligible `ready` set and resumes it only when its PR head carries a
  `software-factory/review` status of `failure`/`error`. The validator posts
  that status on each open PR head before the second scan, so a successful
  first turn no longer silently drops the second-scan receipt.
- The validator now cleans up on every exit path (reviewer P2): the
  conversation/KV deletion moved into a `finally` block around the whole
  validation, and conversation ids and KV keys are recorded before the checks
  that can fail. A timed-out or failed run no longer leaves a conversation
  executing beside a removed working directory, nor a KV record behind.
- `skills/github-issue-to-pr/README.md` gained a "Where each issue runs"
  section (reviewer P1): AGENTS.md requires a README update when a skill's
  behavior or scope changes, and the isolated working directory plus the
  `repo/` checkout and stable resume are such a change.
- The post-resume check no longer requires an identical HEAD (reviewer P2).
  The eligibility fix makes the resumed agent do repair work, so a new commit
  is legitimate. The validator now requires the working directory and `repo/`
  checkout to survive on the same branch with the sentinel present, and allows
  the HEAD to advance; a branch switch or a lost checkout/sentinel still fails.

Commands and results (from the repair checkout):

- `uv sync --group test` - OK.
- `uv run pytest -q` (full suite) - **1710 passed, 33 skipped, 6 subtests
  passed** (skips are pre-existing: live-smoke tests without API keys and
  catalog parameter skips).
- `uv run pytest -q tests/test_github_issue_to_pr_isolation.py` - 8 passed
  (bundle-level isolation contract, including the genuine-resume test and
  the negative receipt regression).
- `uv run pytest -q tests/test_validate_isolation.py` - 23 passed
  (staging validator rejection cases and resume/terminal-state checks).
- `npm run build:automations` - regenerates `automations/bundle-index.js`
  with only the expected worker/manifest content change; after the rebuild
  `git status` shows no generated-file drift.
- `uv run python scripts/sync_extensions.py --check` - only the two
  pre-existing non-blocking coverage warnings (`github-comment-cleanup`,
  `issue-duplicate-checker` not in a marketplace).

Upstream re-verification (2026-12-06): `origin/main` fetched at
`76c7aa6fdc45bbc6e8e4f93a38370886f44d690b`; PR #1017 commit
`f62fe96dd282905a1493a4a7008abbfb9eaca700` is an ancestor of it, and the
latest upstream commit touching `skills/github/scripts/agent_conversation.py`
is still `f62fe96` - the isolation mechanism has not changed since.

## Constraints honored

- No deployment, no installed-package edits, no automation setting changes,
  no conversation resumption, no upstream publication.
- Evidence under the deployed `WORKSPACE_BASE` untouched.
- No mavlink-router feature code touched; no merge gates weakened.
- Full-lifecycle serial delivery parked per operator instruction; recorded as
  deferred work in `design.md`.