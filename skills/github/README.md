# Github

Work with the factory's Forgejo repositories, pull requests, issues, and Actions runs through the gitea-mcp tools and Git over HTTP. GitHub is not used.

## Factory request receipts

The shared GitHub transport writes one JSONL receipt row for every outgoing
attempt made by the issue triage, issue-to-PR, PR reviewer, and delivery
watchdog station workers, and other workers that call `run_repositories`.
Each station run uses
`evidence/github-api-requests/<station>-<run-id>.jsonl` in its private run
workspace. Set `GITHUB_API_RECEIPT_DIR` to change that location. The worker
resolves the authenticated login with one ordinary `GET /user` request at the
start of the run; that request is included in the receipt.

Each row has `schema_version`, `station`, `run_id`, `github_login`, `operation`,
and `response_class`. `response_class` is an HTTP status family (`2xx` through
`5xx`) or `no_response`. Available response headers are recorded as
`quota_resource`, `quota_remaining`, `quota_reset`, and `retry_after`. Repeated
rows represent repeated attempts, including retries. The file is append-only
and each row is flushed and synced before the transport returns or raises.

REST operation categories include the HTTP method and route family; GraphQL
categories include the operation kind and name when present. Receipts omit
credentials, request and response bodies, and query strings. GitHub calls made
by agent shell commands, direct HTTP clients, or code outside this shared
transport are not measured. The receipt is the per-run transport record; it
does not claim account-wide usage or aggregate across stations.

## Triggers

This skill is activated by the following keywords:

- `github`
- `forgejo`

## Details

Agents reach the factory's Forgejo server through the gitea-mcp tools, which
take `owner` and `repo` separately, and fall back to Forgejo's REST API with
`Authorization: token <token>` only when those tools are unavailable. Git clones,
fetches and pushes send the token as an `http.extraHeader` on each command; it
is never written into a remote URL or `.git/config`. `SKILL.md` maps each job
(issues, pull requests, reviews, statuses, Actions runs) to its tool and
arguments.

## PR descriptions

The skill uses `show-me` to explain the important before/after with the smallest
useful visual: a focused diff, tree, pseudocode, or diagram. If that skill is not
installed, the same guidance applies without requiring another installation.
Simple changes stay brief. Repository templates and human-only sections still
take precedence, and visuals do not replace testing or required screenshots.
HTML artifacts are optional and follow the repository's sharing rules.

When asked to merge a pull request, the skill uses `pull_request_write`
`method: "merge"` with `head_commit_id` set to the checked head, so Forgejo
refuses the merge if the head moved. Forgejo has no merge queue.

## Requesting reviews

Trigger a review once, through a single path: `pull_request_write`
`method: "add_reviewers"`, or the REST endpoint. Do not combine paths - adding
the `review-this` label or posting an `@reviewer` comment on top of a reviewer
request can start independent agents and produce duplicate reviews. Inspect
pending requests and submitted reviews before retrying. See `SKILL.md` for
details.

## Review comments

Forgejo cannot reply inside a review thread or resolve one through its API. A
reviewer comment counts as answered once the pull request's author replies to it
after it was posted: the author replies with a pull request comment that links
the review comment and names the fixing commit or the reason it is declined.
