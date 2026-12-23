---
name: github
description: Work with the factory's Forgejo repositories, pull requests, issues, and Actions runs through the gitea-mcp tools and Git over HTTP. GitHub is not used.
triggers:
- github
- forgejo
---

## Connection

The factory's code is hosted on its own Forgejo server (Gitea-compatible), at
the URL your task names (the factory's default is `http://127.0.0.1:31877`).
GitHub is not used: never call its CLI or its API.

Use the **gitea-mcp** tools for every Forgejo request. Each repository tool takes
`owner` and `repo` separately (for `krn01/extensions`, `owner: "krn01"` and
`repo: "extensions"`), and most take a `method`:

| Job | Tool and arguments |
|---|---|
| Who am I | `get_me` |
| Read an issue, its comments, labels, dependencies | `issue_read`, `method` `get`, `get_comments`, `get_labels`, `get_blocked_by`; `issue_number` |
| Comment, edit, label an issue or pull request | `issue_write`, `method` `add_comment`, `update`, `add_labels` (`labels: ["name"]`), `remove_label` (`label_id: "name"`); `issue_number` |
| Read a pull request | `pull_request_read`, `method` `get`, `get_diff`, `get_files`, `get_commits`, `get_reviews`, `get_review_comments`, `get_comments`, `get_status`; `pull_number` |
| Open, update, merge a pull request; request reviewers | `pull_request_write`, `method` `create` (`base`, `head`, `title`, `body`), `update`, `merge`, `update_branch`, `add_reviewers` (`reviewers: ["login"]`) |
| Publish a review | `pull_request_review_write`, `method: "create"`, `pull_number`, `commit_id`, `state` (`APPROVED` or `COMMENT`), `body`, `comments: [{path, new_line_num, body}]` |
| Read a file at a ref | `get_file_contents` (`path`, `ref`) |
| Commit statuses (checks) | `commit_read`, `method: "get_status"`, `ref`; or `pull_request_read` `method: "get_status"` |
| Actions runs | `actions_run_read`, `method` `list_runs` (`branch` or `head_sha`), `get_run` (`run_id`) |
| Search | `search_issues` (`query`, `owner`, `type`), `list_issues`, `list_pull_requests` |

The token is in the environment variable your task names (the stations' default
is `FORGEJO_TOKEN`); never print it. If the gitea-mcp tools are not available, call
Forgejo's REST API at `<forgejo-url>/api/v1` with `-H "Authorization: token $FORGEJO_TOKEN"`.

<IMPORTANT>
ALWAYS use the gitea-mcp tools for Forgejo operations instead of a web browser.
ALWAYS open a pull request with `pull_request_write` `method: "create"`.
To watch checks until they finish, call `pull_request_read` (or `commit_read`)
with `method: "get_status"` and `wait_seconds` (at most 45), and repeat while the
state is `pending`. List the head's Actions runs with `actions_run_read`
`method: "list_runs"` and `head_sha`.
</IMPORTANT>

Windows PowerShell equivalents for the multi-line shell snippets below are in `references/windows.md`.

## Git over HTTP

Clone, fetch and push with the token sent as a request header, on every Git
network command, through Git's environment rather than a `git -c` option
(which shows the token in the process list). Never put the token in a remote
URL or in `.git/config`:

```bash
GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader GIT_CONFIG_VALUE_0="Authorization: token $FORGEJO_TOKEN" git clone <forgejo-url>/<owner>/<repo>.git
GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader GIT_CONFIG_VALUE_0="Authorization: token $FORGEJO_TOKEN" git push -u origin <branch>
```

Set `GIT_TERMINAL_PROMPT=0` so a missing permission fails at once instead of
waiting for a password. If a push is refused, check the token's access with
`get_me` and `repo_read` `method: "get"` (its `permissions.push`); do not embed
the token in the remote.

Here are some instructions for pushing, but ONLY do this if the user asks you to:
* NEVER push directly to the `main` or `master` branch
* Git config (username and email) is pre-set. Do not modify.
* You may already be on a branch starting with `openhands-workspace`. Create a new branch with a better name before pushing.
* Use `pull_request_write` `method: "create"` to create a pull request, if you haven't already
* Once you've created your own branch or a pull request, continue to update it. Do NOT create a new one unless you are explicitly asked to. Update the PR title and description as necessary, but don't change the branch name.
* Use the main branch as the base branch, unless the user requests otherwise
* After opening or updating a pull request, send the user a short message with a link to the pull request.
* Do all of the above in as few steps as possible. E.g. you could push changes with one step by running the following bash commands:
```bash
git remote -v && git branch # to find the current org, repo and branch
git checkout -b create-widget && git add . && git commit -m "Create widget" && GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader GIT_CONFIG_VALUE_0="Authorization: token $FORGEJO_TOKEN" git push -u origin create-widget
```

## Writing Pull Request Descriptions

Use the `show-me` skill when writing or updating a PR description. If it is not
available: pick the smallest visual that makes the change clear instead of requiring
the user to reconstruct it from prose or the raw diff.

- Follow the repository's PR template and contribution rules.
- Give the PR a plain language title. Focus on what the user needs to see.
- Lead with what changed and why. Show the important before/after with a focused
  diff, call tree, component/file tree, pseudocode, or Mermaid diagram, as fits
  the change. Keep the visual next to the short explanation it supports.
- Ground examples in the actual base and head revisions. Name the relevant files
  or symbols and link to source when helpful.
- Keep simple changes brief; do not force a diagram onto a typo or dependency
  bump. For a dense UI or design comparison, link a focused HTML artifact
  when it helps and the host supports it.
- Visual explanations supplement required tests and screenshots; they do not replace
  evidence that the changed behavior works.

## Merging Pull Requests

IMPORTANT:
Only merge if the user asks you to, without ambiguity.

Merge with `pull_request_write` `method: "merge"`, the `merge_style` the
repository uses (for example `squash`), and `head_commit_id` set to the exact
head SHA you checked: Forgejo refuses the merge if the head has moved since.
Never set `force_merge`; a merge that branch protection refuses (missing
approvals or required checks) is a refusal to report, not to work around.
Forgejo has no merge queue and no stacked-PR merge API.

## Requesting a Review

Trigger a review exactly once, through one path:

- `pull_request_write` `method: "add_reviewers"` with `reviewers: ["<reviewer-login>"]`, or
- the REST endpoint (`POST /repos/{owner}/{repo}/pulls/{number}/requested_reviewers`).

Forgejo refuses to request a pull request's own author as its reviewer.

Do not combine paths. Adding the `review-this` label on top of a reviewer
request is the same double-trigger: a reviewer-request event and a label event
can each start an independent agent, producing a formal review and a second
review-shaped comment for the same request. Do not post an
`@reviewer please review` comment either - a mention responder can start yet
another agent.

Check pending requests and submitted reviews before retrying; lack of an
immediate response is not a reason to trigger another path. If the chosen path
fails, inspect the error and the repository's documented trigger before using
an alternative, and never use one in addition to the first.

## Handling Review Comments

- Critically evaluate each review comment before acting on it. Not all feedback is worth implementing:
  - Does it fix a real bug or improve clarity significantly?
  - Does it align with the project's engineering principles (simplicity, maintainability)?
  - Is the suggested change proportional to the benefit, or does it add unnecessary complexity?
- It's acceptable to respectfully decline suggestions that add verbosity without clear benefit, over-engineer for hypothetical edge cases, or contradict the project's pragmatic approach.
- A reviewer comment counts as answered once the pull request's author replies to it after it was posted. Forgejo has no resolved flag the factory relies on: answer every reviewer comment instead of resolving it.
- Forgejo's API cannot reply inside a review thread (gitea-mcp's `reply_comment` and `resolve_thread` are refused by Forgejo), so reply with `issue_write` `method: "add_comment"` on the pull request. Link the review comment's `html_url` (from `pull_request_read` `method: "get_review_comments"`) and either reference the commit SHA that addressed it or explain why the feedback is declined.
- Reply only once the fix is pushed or the decision is clear.
- After making changes to a PR, verify the title and description still match the content. Update them with `pull_request_write` `method: "update"` if the scope, features, or intent changed.

## Failed Actions runs

Find the head's runs with `actions_run_read` `method: "list_runs"` and
`head_sha` (or `branch`), and read one with `method: "get_run"`. A commit
status's `target_url` links to the run's page. Forgejo's API cannot re-run a run
or return job logs, so do not retry through another path: fix the cause and push,
or report the run's link so a maintainer can re-run it from Forgejo's web page.
