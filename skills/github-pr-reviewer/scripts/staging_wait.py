"""Read and validate exact-head staging waits recorded by reviewer verdicts."""

import re
from urllib.parse import quote, unquote

WAIT_MARKER = "<!-- openhands-staging-wait:v1:"
BLOCKER_MARKER = "<!-- openhands-staging-blocker:v1:"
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
_PROSE_WAIT_PURPOSE = "release-e2e"
_STAGING_GAP_RE = re.compile(
    r"\b(?:missing|unproven|unproved|not proven|not yet proven|not run|"
    r"do not prove|does not prove|prove neither outcome|do not establish|does not establish|"
    r"no evidence|evidence gaps?|unavailable|pending|not merge[ -]ready|"
    r"incomplete|still needs|lacks|no completed)\b",
    re.IGNORECASE,
)
_CODE_FINDING_RE = re.compile(
    r"\b(?:code\s+finding\s*:|findings?\s*:|code bug)\b",
    re.IGNORECASE,
)
_STAGING_CONTEXT_RE = re.compile(
    r"\b(?:staging|real[- ]path|both[- ]healthy|no[- ]usable[- ]provider)\b",
    re.IGNORECASE,
)
_PURPOSE_QUALIFIERS = {"a", "an", "the", "missing", "required", "successful", "new"}
_ANAPHORIC_GAP_RE = re.compile(
    r"\b(?:either criterion|either case|either result|neither outcome)\b",
    re.IGNORECASE,
)
_SAVED_ATTEMPTS_REFERENCE_RE = re.compile(
    r"\b(?:the )?(?:existing|prior|previous) attempts? "
    r"(?:do not|don't|did not|didn't) (?:prove|establish) them\b",
    re.IGNORECASE,
)
_SOLE_STAGING_BLOCKER_RE = re.compile(
    r"\b(?:is|are)(?!\s+not)\s+(?:the\s+)?(?:only|sole) blocker\b",
    re.IGNORECASE,
)
_ANAPHORIC_STAGING_BLOCKER_RE = re.compile(
    r"^\s*it\s+(?:(?:is|remains)\s+(?:the\s+)?(?:only|sole) blocker\b|"
    r"(?:blocks|prevents)\s+(?:the\s+)?(?:merge|approval|release)\b)",
    re.IGNORECASE,
)
_INDEPENDENT_BLOCKER_RE = re.compile(
    r"\b(?:block(?:s|ed|ing)?|blocker|prevent(?:s|ed|ing)?)\b",
    re.IGNORECASE,
)
_NON_STAGING_BLOCKER_RE = re.compile(
    r"\b(?:documentation|docs?|release notes?|permissions?|license|policy|changelog)\b",
    re.IGNORECASE,
)
_STAGING_PERMISSION_CAUSE_RE = re.compile(
    r"\bbecause\b[^.!?;]*\b(?:fixture\s+)?credential\b[^.!?;]*"
    r"\b(?:lack(?:s|ing)?|does not have|has no|without|denied)\b[^.!?;]*"
    r"\bpermissions?\b",
    re.IGNORECASE,
)
_GENERIC_READINESS_RE = re.compile(
    r"^(?:(?:this|the) (?:draft|pr|pull request)|it) "
    r"(?:is |remains |remains is )?not merge[ -]ready[.!]?$",
    re.IGNORECASE,
)


def _is_independent_non_staging_gap(clause):
    matches = list(_NON_STAGING_BLOCKER_RE.finditer(clause))
    if not matches:
        return False
    permission_is_cause = (
        len(matches) == 1
        and re.fullmatch(r"permissions?", matches[0].group(), re.IGNORECASE)
        and _STAGING_PERMISSION_CAUSE_RE.search(clause)
    )
    return not permission_is_cause


def _prose_wait(review):
    """Recognize a staging-only verdict when its marker was omitted."""
    body = (review.get("body") or "").lower()
    sentences = re.split(r"(?<=[.!?])\s+", body)
    paragraphs = re.split(r"\n\s*\n", body)
    sentence_clauses_by_paragraph = [
        [
            [
                clause
                for clause in re.split(r";|\b(?:but|however|whereas|while|and)\b", sentence)
            ]
            for sentence in re.split(r"(?<=[.!?])\s+", paragraph)
        ]
        for paragraph in paragraphs
    ]
    clauses_by_paragraph = [
        [clause for sentence_clauses in paragraph for clause in sentence_clauses]
        for paragraph in sentence_clauses_by_paragraph
    ]
    clauses = [clause for group in clauses_by_paragraph for clause in group]
    staging_gap_clauses = [
        clause
        for clause in clauses
        if _STAGING_GAP_RE.search(clause) and _STAGING_CONTEXT_RE.search(clause)
    ]
    unrelated_gap = False
    for paragraph_clauses in clauses_by_paragraph:
        paragraph_has_staging_gap = any(
            _STAGING_GAP_RE.search(clause) and _STAGING_CONTEXT_RE.search(clause)
            for clause in paragraph_clauses
        )
        paragraph_text = " ".join(paragraph_clauses)
        paragraph_has_saved_cases = (
            re.search(r"\bboth[- ]healthy\b", paragraph_text)
            and re.search(r"\bno[- ]usable[- ]provider\b", paragraph_text)
        )
        for clause in paragraph_clauses:
            if (
                _STAGING_GAP_RE.search(clause)
                and _is_independent_non_staging_gap(clause)
            ):
                unrelated_gap = True
                break
            if not _STAGING_GAP_RE.search(clause) or _STAGING_CONTEXT_RE.search(clause):
                continue
            acceptance_reference = (
                paragraph_has_staging_gap
                and re.search(r"\bacceptance[- ]evidence gaps?\b", clause)
            )
            saved_attempt_reference = (
                paragraph_has_saved_cases and _SAVED_ATTEMPTS_REFERENCE_RE.search(clause)
            )
            if (
                not _ANAPHORIC_GAP_RE.search(clause)
                and not _GENERIC_READINESS_RE.fullmatch(clause.strip())
                and not acceptance_reference
                and not saved_attempt_reference
            ):
                unrelated_gap = True
                break
        if unrelated_gap:
            break
    if not unrelated_gap:
        for paragraph in sentence_clauses_by_paragraph:
            for sentence_index, sentence_clauses in enumerate(paragraph):
                for position, clause in enumerate(sentence_clauses):
                    if not _INDEPENDENT_BLOCKER_RE.search(clause):
                        continue
                    if _is_independent_non_staging_gap(clause):
                        unrelated_gap = True
                        break
                    if _STAGING_CONTEXT_RE.search(clause):
                        continue
                    previous_clause = (
                        sentence_clauses[position - 1]
                        if position > 0
                        else paragraph[sentence_index - 1][-1]
                        if sentence_index > 0 and paragraph[sentence_index - 1]
                        else ""
                    )
                    continuation = (
                        (
                            _SOLE_STAGING_BLOCKER_RE.search(clause)
                            and clause.lstrip().startswith(("it ", "is ", "are "))
                        )
                        or _ANAPHORIC_STAGING_BLOCKER_RE.search(clause)
                    ) and (
                        _STAGING_GAP_RE.search(previous_clause)
                        and _STAGING_CONTEXT_RE.search(previous_clause)
                    )
                    if not continuation:
                        unrelated_gap = True
                        break
                if unrelated_gap:
                    break
            if unrelated_gap:
                break
    staging_gap = bool(staging_gap_clauses) and not unrelated_gap
    code_finding = _CODE_FINDING_RE.search(body) or any(
        re.search(r"\b(?:gateway[- ]code|code) defect\b", sentence)
        and not re.search(r"\bno\b", sentence.split("defect", 1)[0])
        for sentence in sentences
    )
    clean_sentences = [
        clause
        for clause in clauses
        if re.search(r"\bno material (?:[a-z0-9-]+[- ])?code defect\b", clause)
        or "no material defect" in clause
        or "no code finding" in clause
    ]
    no_code_finding = bool(clean_sentences) and all(
        not any(term in sentence for term in ("staging", "test", "harness"))
        for sentence in clean_sentences
    )
    has_sole_blocker_claim = any(
        _SOLE_STAGING_BLOCKER_RE.search(clause) for clause in clauses
    )
    sole_staging_blocker = False
    for paragraph in sentence_clauses_by_paragraph:
        for sentence_index, sentence_clauses in enumerate(paragraph):
            for position, clause in enumerate(sentence_clauses):
                if not _SOLE_STAGING_BLOCKER_RE.search(clause):
                    continue
                previous_clause = (
                    sentence_clauses[position - 1]
                    if position > 0
                    else paragraph[sentence_index - 1][-1]
                    if sentence_index > 0 and paragraph[sentence_index - 1]
                    else ""
                )
                continuation = clause.lstrip().startswith(("it ", "is ", "are "))
                if _STAGING_CONTEXT_RE.search(clause) or (
                    continuation
                    and _STAGING_GAP_RE.search(previous_clause)
                    and _STAGING_CONTEXT_RE.search(previous_clause)
                ):
                    sole_staging_blocker = True
                    break
            if sole_staging_blocker:
                break
        if sole_staging_blocker:
            break
    changes_requested = "🔄 changes requested" in body
    prose_wait_qualifies = sole_staging_blocker or (
        no_code_finding and not has_sole_blocker_claim
    )
    if staging_gap and prose_wait_qualifies and not code_finding and changes_requested:
        named_purposes = set()
        for clause in staging_gap_clauses:
            named_check = re.search(
                r"\b([a-z0-9]+(?:[ -][a-z0-9]+){0,3})\s+staging\s+check\b",
                clause,
            )
            if named_check:
                words = re.split(r"[ -]+", named_check.group(1))
                while words and words[0] in _PURPOSE_QUALIFIERS:
                    words.pop(0)
                if words:
                    named_purposes.add("-".join(words)[:80])
        if len(named_purposes) == 1:
            return named_purposes.pop()
        return _PROSE_WAIT_PURPOSE
    return None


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
                "html_url": latest.get("html_url") or "",
                "head_sha": head_sha,
                "purpose": normalize_purpose(unquote(found.group(2))),
            }
    purpose = _prose_wait(latest)
    if purpose:
        return {
            "review_id": latest.get("id"),
            "submitted_at": latest.get("submitted_at") or "",
            "html_url": latest.get("html_url") or "",
            "head_sha": head_sha,
            "purpose": purpose,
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
        "- an authorized person comments exactly "
        f"`/openhands clear-staging {purpose}` or "
        f"`/openhands review-staging {purpose}`\n\n"
        "Only a person may post those commands, after the missing decision or "
        "evidence exists. An automated agent, including the developer, must never "
        f"post them.\n\n{BLOCKER_MARKER}{head_sha}:{purpose} -->"
    )


def release_for(wait, comments, check_runs, permission_for, allowed_logins=()):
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
        if login.lower() not in allowed_logins:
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
