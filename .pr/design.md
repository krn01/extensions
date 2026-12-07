# Design: developer checkout isolation for `github-issue-to-pr`

## Problem

On a local Agent Canvas, the installed `github-issue-to-pr` bundle
(`@openhands/extensions` 0.45.0) delivered every ready issue to a
conversation that all shared one working directory:

- `agent_conversation.py` built one `RemoteWorkspace` from `WORKSPACE_BASE`
  and passed an identical `LocalWorkspace(working_dir=WORKSPACE_BASE)` to
  every issue conversation.
- `worker.py` looped over every eligible issue in one scan, launched a
  background conversation for each, and instructed each to
  `gh repo clone <repo> .` - cloning into the shared run workspace.

Three issue conversations (#13/#15/#17) then used the same run path at once,
their clones collided, and one removed the shared `.git`. The developer
automation and the affected issue conversations were paused/disabled; their
files and history are preserved as evidence and must not be touched.

## Fix

Reuse the isolation mechanism the upstream merged in PR #1017
(`f62fe96dd282905a1493a4a7008abbfb9eaca700`), which is present at the
baseline `76c7aa6fdc45bbc6e8e4f93a38370886f44d690b` and has not been changed
since for these files:

- `AgentConversationDispatcher(isolated_workspaces=True)` gives each
  conversation an empty working directory of its own,
  `<WORKSPACE_BASE>/conversations/<conversation-id>`, instead of the run's
  workspace.
- The reviewer worker checks its PR out into a `repo/` subdirectory of the
  conversation's working directory, never the root, because the agent runtime
  loads plugins, hooks, and skills from the working-directory root.

This patch applies the same supported mechanism to the developer delivery
path only:

1. `skills/github-issue-to-pr/scripts/worker.py`:
   - entrypoint uses `AgentConversationDispatcher(isolated_workspaces=True)`;
   - `_workspace_instructions()` for a local run now says: do all Git work in
     a `repo/` subdirectory of the working directory, never the working
     directory itself; clone with `gh repo clone <repo> repo`. The cloud-run
     branch is unchanged (it already used a `repo/` subdirectory).
   - new module constant `CHECKOUT_DIR = "repo"`.
2. `automations/catalog/github-issue-to-pr/manifest.json`: bundle version
   bump `1.2.4` -> `1.2.5` (shipped files changed; this is the template
   provenance that tells an already-enabled deployment it is no longer
   current). `automations/bundle-index.js` regenerated with
   `npm run build:automations`.
3. `skills/github-issue-to-pr/SKILL.md`: documents the isolation behavior.
4. Tests: see `tests/test_agent_conversation_dispatch.py` and
   `tests/test_github_developer_delivery.py`.

The shared `skills/github/scripts/agent_conversation.py` is unchanged: the
isolation flag already exists there and stays opt-in, preserving the default
behavior for every other caller (issue triage, pr reviewer, etc.).

## Why the conversation-id-keyed directory is stable

`deliver()` derives the conversation id deterministically:
`uuid5(NAMESPACE_URL, f"{automation_id}:{subject}")`, where the developer
worker's subject is `"{repository_id}:issue:{number}"`. So the same issue
always resolves to the same conversation id, hence the same isolated
directory, across scans, process restarts, and overlapping scans. A resumed
issue (review-fix revision delivery) therefore returns to the directory its
checkout lives in, and the revision prompt's "check out the existing remote
branch" runs in a directory that contains that checkout.

## Migration semantics for existing conversations

The new launch code does not relocate stored old conversations:

- `deliver()` attaches to an existing conversation when it can; the isolated
  working directory is only chosen at conversation **creation**
  (`StartConversationRequest.workspace`).
- Conversations created by the old bundle keep running in the directory their
  original bundle put them in. There is no server-side move API for a
  conversation's workspace.

This is covered by
`test_new_launch_does_not_relocate_a_stored_old_conversation`. Operators must
follow the migration/rollback checklist in `notes.md` before re-enabling; it
is documentation only and is not executed here.

## Not in scope (deferred, per operator instruction)

- Full-lifecycle serial delivery (one active issue per repository across
  development, review, repair, and merge) is deferred. It needs: a durable
  ownership record (the KV/CAS primitives exist - `ReviewCoordination.claim`
  demonstrates versioned CAS with `if_version`/`nx=true` and a lease), a
  per-repository active-item policy, release on verified merge / explicit
  cancellation / documented operator park, and protection against
  double-claim across overlapping scans. No such code exists upstream and no
  upstream API change is required for it, but it is a separate design and
  must not be bundled with this isolation repair.
- Per-poll caps and simultaneous model-call limits are not full-lifecycle
  ownership and are not changed here.
- The legacy `main.py` upload flow already clones per issue into
  `{WORKSPACE_BASE}/issue-to-pr/{owner}__{repo}/issue-{number}-{event_id}`
  and is unaffected.