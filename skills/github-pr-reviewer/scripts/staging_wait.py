"""Read and validate exact-head staging waits recorded by reviewer verdicts."""

import re
from urllib.parse import quote, unquote

WAIT_MARKER = "<!-- openhands-staging-wait:v1:"
STAGING_CHECK_PREFIX = "openhands/staging/"
_WAIT_RE = re.compile(
    r"<!-- openhands-staging-wait:v1:([0-9a-f]{40}):([^:\s]+) -->",
    re.IGNORECASE,
)
_COMMAND_RE = re.compile(
    r"^/openhands (clear-staging|review-staging) ([a-z0-9][a-z0-9._-]{0,79})$",
    re.IGNORECASE,
)
_AUTHORIZED_PERMISSIONS = {"write", "maintain", "admin"}


def normalize_purpose(purpose):
    return " ".join(str(purpose or "").strip().lower().split())


def marker(head_sha, purpose):
    """Return the canonical marker a reviewer must include for a staging wait."""
    normalized = normalize_purpose(purpose)
    slug = re.sub(r"\s+", "-", normalized)
    slug = re.sub(r"[^a-z0-9._-]", "", slug)[:80]
    return f"{WAIT_MARKER}{head_sha}:{quote(slug, safe='._-')} -->"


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
                "head_sha": head_sha,
                "purpose": normalize_purpose(unquote(found.group(2))),
            }
    return None


def release_for(wait, comments, check_runs, permission_for, maintainers=(), *, pr_author=None, reviewer_login=None):
    """Return evidence/clear/override identity newer than the recorded wait."""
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

    authorized = []
    for comment in comments or []:
        if (comment.get("created_at") or "") <= wait["submitted_at"]:
            continue
        match = _COMMAND_RE.fullmatch((comment.get("body") or "").strip())
        if not match or normalize_purpose(match.group(2)) != purpose:
            continue
        actor = comment.get("user") or {}
        login = actor.get("login")
        if not login or actor.get("type") == "Bot":
            continue
        allowed = {str(item).strip().lower() for item in maintainers if str(item).strip()}
        excluded = {str(item or "").strip().lower() for item in (pr_author, reviewer_login)}
        if login.lower() not in allowed or login.lower() in excluded:
            continue
        if permission_for(login) not in _AUTHORIZED_PERMISSIONS:
            continue
        kind = "clear" if match.group(1).lower() == "clear-staging" else "override"
        authorized.append(
            (comment.get("created_at") or "", int(comment.get("id") or 0), kind)
        )
    if authorized:
        _, comment_id, kind = max(authorized)
        return f"{kind}:{comment_id}"
    return None


def parked(wait, release):
    return bool(wait and not release)
