# Forgejo API Reference

Quick reference for the endpoints and authentication used by the repository
monitor automation. The repository is hosted on the factory's Forgejo server
(Gitea-compatible API under `/api/v1`); GitHub is not used. The server is the
script's `FORGEJO_URL` (the `FORGEJO_URL` environment variable, or the
factory's `http://127.0.0.1:31877`).

---

## Authentication

All requests send the Forgejo access token as a token header:

```
Authorization: token {GITHUB_PERSONAL_ACCESS_TOKEN}
```

The secret keeps its historical name; it holds the Forgejo token. Requests that
would follow a redirect are refused, so the token never reaches another host.

---

## Token Scopes

Create the token under Forgejo's **Settings -> Applications**.

| Scope | Grants |
|-------|--------|
| `read:user` | `GET /user`, to verify the token |
| `write:issue` | Reading and posting issue and pull request comments |
| `read:repository` | Reading the repository, its pull requests and reviews |
| `write:repository` | Instead of `read:repository` when `WORK_MODE = "implement"`: the agent pushes commits and updates pull requests |

Forgejo does not report a token's scopes in a response header; the script
relies on the `permissions` field of the repository response instead.

---

## Endpoints Used

### Verify token identity

```
GET /api/v1/user
```

Returns the authenticated user. A `401` with
`"message": "access token does not exist ..."` means the token is invalid.

---

### Verify repo access and permissions

```
GET /api/v1/repos/{owner}/{repo}
```

Key fields in the response:

| Field | Type | Description |
|-------|------|-------------|
| `private` | bool | Whether the repo is private |
| `permissions.push` | bool | Token has write access (required for private repos) |
| `permissions.pull` | bool | Token has read access |
| `full_name` | string | `owner/repo` |

Error codes:
- `404` — Repo not found or token has no read access (`"The target couldn't be found."`).
- `403` — Token exists but its scopes do not cover this resource.

---

### Check a commenter's permission (authorization gate)

```
GET /api/v1/repos/{owner}/{repo}/collaborators/{username}/permission
```

The monitor calls this once per commenter per run (the result is cached) and
acts only when `permission` is `admin` or `write` (`maintain` is still accepted
defensively). The token owner and logins listed in `ALLOWED_GITHUB_LOGINS` skip
the call.

| Field | Type | Description |
|-------|------|-------------|
| `permission` | string | `owner`, `admin`, `write`, `read`, or `none` |
| `role_name` | string | The same role, as Forgejo names it |
| `user.login` | string | The collaborator the answer describes |

Notes:
- Forgejo answers `owner` for the repository's owner, which the gate does not
  accept; list the owner in `ALLOWED_GITHUB_LOGINS` when the owner is not the
  token's account.
- A user who is not a collaborator on a private repo returns `404`; treat that
  as "not permitted".
- `403` means the token cannot read collaboration data. The monitor fails
  closed: the comment is skipped.

---

### Poll issue and PR comments

```
GET /api/v1/repos/{owner}/{repo}/issues/comments
  ?since={ISO 8601 UTC}
  &limit=50
  &page={n}
```

Returns comments on issues **and** pull requests created or updated at or after
`since`. Forgejo takes no sort parameters here, so the script sorts the result
by `created_at` and `id`.

Key fields per comment:

| Field | Description |
|-------|-------------|
| `id` | Integer comment ID (used for deduplication) |
| `body` | Comment text |
| `user.login` | Author username |
| `created_at` | ISO 8601 UTC creation timestamp |
| `html_url` | Direct link to the comment |
| `issue_url` | Web URL of the parent issue (set on an issue's comment; number is the last path segment) |
| `pull_request_url` | Web URL of the parent pull request (set instead on a pull request's comment) |

---

### Poll PR inline review comments

Forgejo has no repository-wide feed of review comments. The script reads the
pull requests updated since the last poll, their reviews, and the comments of
each review that has any:

```
GET /api/v1/repos/{owner}/{repo}/pulls?state=all&sort=recentupdate
GET /api/v1/repos/{owner}/{repo}/pulls/{number}/reviews
GET /api/v1/repos/{owner}/{repo}/pulls/{number}/reviews/{review_id}/comments
```

Key fields per review comment:

| Field | Description |
|-------|-------------|
| `id` | Integer comment ID |
| `body` | Comment text |
| `user.login` | Author username |
| `pull_request_url` | URL of the parent PR (number is the last path segment) |
| `path` | File path the comment was left on |
| `position` | Line in the new file (`original_position` / `old_position` for the old one) |
| `created_at` | ISO 8601 UTC creation timestamp |

---

### Fetch issue/PR metadata

```
GET /api/v1/repos/{owner}/{repo}/issues/{issue_number}
```

Works for both issues and pull requests. To distinguish:
- `pull_request` is an object → it's a PR.
- `pull_request` is `null` → it's a regular issue (Forgejo includes the key
  either way).

Key fields:

| Field | Description |
|-------|-------------|
| `number` | Issue/PR number |
| `title` | Title string |
| `body` | Description text (can be empty) |
| `state` | `"open"` or `"closed"` |
| `html_url` | Browser URL |
| `labels[].name` | Label names |

---

### Fetch recent comments for context

```
GET /api/v1/repos/{owner}/{repo}/issues/{issue_number}/comments
```

Returns all issue/PR comments, oldest first. The script fetches all pages and
takes the last `CONTEXT_COMMENT_LIMIT` (default 10) entries.

---

### Post a comment

```
POST /api/v1/repos/{owner}/{repo}/issues/{issue_number}/comments

Body: { "body": "comment text (Markdown supported)" }
```

Works for both issues and PRs. Returns the created comment object including
its `id` and `html_url`.

Error codes:
- `403` — Token lacks write permission, or the issue is locked.
- `404` — Repo or issue not found.

---

## Paging

Forgejo pages with `page` and `limit`; its default and maximum page size is 50.
The shared client follows pages until one comes back short.

## Rate Limits

The factory's Forgejo applies no hourly request limit, so polling once a minute
needs no budget.

---

## Common Error Codes

| Code | Meaning | Typical fix |
|------|---------|-------------|
| 401 | Token invalid or expired | Rotate token; update the secret |
| 403 | Forbidden (scope missing, or the account lacks access) | Add the required scope; check the account's repository access |
| 404 | Resource not found or no read access | Check repo name; ensure the token's account has access |
| 422 | Unprocessable entity (e.g., body too long) | Truncate comment body |

---

## Bot Detection

Bot accounts on the factory's Forgejo are ordinary users. The script skips a
comment whose `user.type` is `"Bot"` or whose login ends in `[bot]`, to avoid
feedback loops with other automation, and tells the agent to ignore comments by
its own account.
