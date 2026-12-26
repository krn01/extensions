"""Read and validate exact-head staging waits recorded by reviewer verdicts.

Reviews no longer record new waits: a claim about deployed behaviour is proven
by the pull request's own throwaway end-to-end test, and staging is used only
after merge. A wait recorded earlier still parks its head until the head moves
or a person releases it, and a parked head carries ``OPERATOR_LABEL`` so it
shows in the operator's queue.
"""

import re
from urllib.parse import quote, unquote

WAIT_MARKER = "<!-- openhands-staging-wait:v1:"
BLOCKER_MARKER = "<!-- openhands-staging-blocker:v1:"
EVIDENCE_MARKER = "<!-- openhands-staging-evidence:v1:"
STAGING_CHECK_PREFIX = "openhands/staging/"
# The operator's queue across repositories (the decide-or-ask rule).
OPERATOR_LABEL = "needs-operator"
_WAIT_RE = re.compile(
    r"<!-- openhands-staging-wait:v1:([0-9a-f]{40}):([^:\s]+) -->",
    re.IGNORECASE,
)
_EVIDENCE_RE = re.compile(
    r"<!-- openhands-staging-evidence:v1:([0-9a-f]{40}):([^:\s]+) -->",
    re.IGNORECASE,
)
_COMMAND_RE = re.compile(
    r"^/openhands (clear-staging|review-staging) ([a-z0-9][a-z0-9._-]{0,79})$",
    re.IGNORECASE,
)
# Forgejo names the repository owner's permission "owner".
_AUTHORIZED_PERMISSIONS = {"write", "maintain", "admin", "owner"}


def normalize_purpose(purpose):
    return " ".join(str(purpose or "").strip().lower().split())


def marker(head_sha, purpose):
    """Return the canonical marker a reviewer must include for a staging wait."""
    normalized = normalize_purpose(purpose)
    slug = re.sub(r"\s+", "-", normalized)
    slug = re.sub(r"[^a-z0-9._-]", "", slug)[:80]
    return f"{WAIT_MARKER}{head_sha}:{quote(slug, safe='._-')} -->"


def evidence_marker(head_sha, purpose):
    """Return the marker a developer's evidence comment carries for a wait."""
    return marker(head_sha, purpose).replace(WAIT_MARKER, EVIDENCE_MARKER, 1)


def latest_wait(reviews, reviewer_login, head_sha):
    """Return the latest wait published by the configured reviewer on this head."""
    matching = [
        review
        for review in reviews or []
        if (review.get("user") or {}).get("login", "").lower()
        == reviewer_login.lower()
        and review.get("commit_id") == head_sha
        and (review.get("state") or "").upper() != "DISMISSED"
    ]
    latest = max(
        matching,
        key=lambda item: (
            item.get("submitted_at") or "",
            int(item.get("id") or 0),
        ),
        default=None,
    )
    if not latest:
        return None
    for found in _WAIT_RE.finditer(latest.get("body") or ""):
        if found.group(1).lower() == head_sha.lower():
            return {
                "review_id": latest.get("id"),
                "submitted_at": latest.get("submitted_at") or "",
                "html_url": latest.get("html_url") or "",
                "head_sha": head_sha,
                "purpose": normalize_purpose(unquote(found.group(2))),
            }
    return None


def release_logins(maintainers, operators, pr_author, reviewer_login):
    """Accounts whose command may end a wait on this pull request.

    A maintainer may not release their own pull request. An operator login is
    the explicit exception, for a deployment where the operator and the
    developer automation share one GitHub account: without it, nobody there
    could record a decision. The reviewer account never releases its own wait.
    """
    author, reviewer = (str(item or "").lower() for item in (pr_author, reviewer_login))
    allowed = {login.lower() for login in maintainers} - {author}
    return (allowed | {login.lower() for login in operators}) - {reviewer}


def blocker_comment(wait):
    """The one notice for a wait: what it needs and how it ends."""
    purpose, head_sha = wait["purpose"], wait["head_sha"]
    review = f"[review]({wait['html_url']})" if wait.get("html_url") else "review"
    return (
        f"⏸ **Waiting for `{purpose}`.** This commit will not be reviewed again "
        f"until that changes. The {review} says what is missing and who must act.\n\n"
        "The wait ends when one of these happens:\n"
        f"- a check run named `{STAGING_CHECK_PREFIX}{purpose}` succeeds on `{head_sha}`\n"
        "- a new commit is pushed\n"
        "- the pull request's author or a write-access account posts a comment "
        f"carrying `{evidence_marker(head_sha, purpose)}` together with the evidence; "
        "the reviewer then reviews this head once and judges that evidence itself. "
        "One such comment releases one review: if the review waits again, post a "
        "newer one\n"
        "- an authorized person comments exactly "
        f"`/openhands clear-staging {purpose}` or "
        f"`/openhands review-staging {purpose}`\n\n"
        "Only a person may post those commands, after the missing decision or "
        "evidence exists. An automated agent, including the developer, must never "
        f"post them. Evidence cannot stand in for a credential, an access grant or "
        f"a decision that only the operator can give. The `{OPERATOR_LABEL}` label, "
        f"added when the repository has it, puts this pull request in the operator's "
        f"queue until the wait ends.\n\n{BLOCKER_MARKER}{head_sha}:{purpose} -->"
    )


def release_for(
    wait,
    comments,
    check_runs,
    permission_for,
    allowed_logins=(),
    pr_author=None,
    reviewer_login=None,
):
    """Return evidence/clear/override identity newer than the recorded wait.

    A comment carrying the evidence marker for this head and purpose, posted
    after the wait's review by the pull request's author or a write-permission
    account, releases one review. Its identity names the comment, and the wait
    that review records is newer than the comment, so only a newer comment can
    release it again.
    """
    if not wait:
        return None
    purpose = wait["purpose"]
    matching_checks = [
        run
        for run in check_runs or []
        if run.get("head_sha") == wait["head_sha"]
        and run.get("name") == f"{STAGING_CHECK_PREFIX}{purpose}"
        and run.get("status") == "completed"
        and run.get("conclusion") == "success"
        and (run.get("started_at") or "") > wait["submitted_at"]
    ]
    if matching_checks:
        selected = max(
            matching_checks,
            key=lambda item: (item.get("started_at") or "", int(item.get("id") or 0)),
        )
        return f"evidence:{selected.get('id')}"

    author = str(pr_author or "").lower()
    reviewer = str(reviewer_login or "").lower()
    authorized = []
    for comment in comments or []:
        if (comment.get("created_at") or "") <= wait["submitted_at"]:
            continue
        body = comment.get("body") or ""
        stamp = (comment.get("created_at") or "", int(comment.get("id") or 0))
        if BLOCKER_MARKER not in body and any(
            found.group(1).lower() == wait["head_sha"].lower()
            and normalize_purpose(unquote(found.group(2))) == purpose
            for found in _EVIDENCE_RE.finditer(body)
        ):
            login = (comment.get("user") or {}).get("login") or ""
            if login and login.lower() != reviewer and (
                login.lower() == author
                or permission_for(login) in _AUTHORIZED_PERMISSIONS
            ):
                authorized.append((*stamp, "evidence-comment"))
            continue
        match = _COMMAND_RE.fullmatch((comment.get("body") or "").strip())
        if not match or normalize_purpose(match.group(2)) != purpose:
            continue
        actor = comment.get("user") or {}
        login = actor.get("login")
        if not login or actor.get("type") == "Bot":
            continue
        if login.lower() not in allowed_logins:
            continue
        if permission_for(login) not in _AUTHORIZED_PERMISSIONS:
            continue
        kind = "clear" if match.group(1).lower() == "clear-staging" else "override"
        authorized.append((*stamp, kind))
    if authorized:
        _, comment_id, kind = max(authorized)
        return f"{kind}:{comment_id}"
    return None


def parked(wait, release):
    return bool(wait and not release)
