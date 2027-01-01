"""End to end: triage never claims dependencies it did not write (issue #123).

A scripted agent follows the direct-publication prompt's tool sequence against
the throwaway Forgejo that ``tests/test_forgejo_e2e.py`` starts: move a
``status/ready`` issue to ``status/blocked`` in one call, read ``get_blocked_by``,
write each missing open prerequisite, read the list back, and only then post the
comment. No model runs here; the prompt text is checked by
``tests/test_github_triage_delivery.py`` and this proves the sequence it asks for
is sound on a real Forgejo: a retry adds only the missing link, and a failed write
leaves no claim.
"""

import pytest
from test_forgejo_dependencies_e2e import (  # noqa: F401 - fixtures pytest finds by name
    _depend,
    _issue,
    _refs,
    _repository,
    forgejo,
    org_repo,
    pytestmark,
    server,
    OWNER_TOKEN,
    _label_names,
)

CLAIM = "Recorded the dependencies"


def _read(run, number):
    return {(e["repository"]["full_name"], e["number"]) for e in run.prerequisites(number)}


def _agent(run, number, prerequisites, fail_on=None):
    """One triage pass; returns True when the comment claiming the records was posted."""
    wanted = {(run.repository, p) for p in prerequisites}
    if "status/ready" in _label_names(run, number):
        run.add_labels(number, ["status/blocked"])  # one call; Forgejo drops ready
    for full, index in sorted(wanted - _read(run, number)):
        if index == fail_on:
            continue  # the write failed
        _depend(run, number, index, full)
    if not wanted <= _read(run, number):  # the read-back
        return False
    run.comment(number, f"{CLAIM}: {sorted(p for _, p in wanted)}")
    return True


def _claims(run, number):
    return [c for c in run.gh_pages(f"/issues/{number}/comments") if CLAIM in c["body"]]


def test_two_prerequisites_are_persisted_before_the_claim(org_repo, server):
    owner = _repository(org_repo, OWNER_TOKEN)
    dev = _repository(org_repo)
    first, second = _issue(owner, "Prerequisite one"), _issue(owner, "Prerequisite two")
    target = _issue(owner, "Waits", ["status/ready"])

    assert _agent(dev, target, [first, second]) is True

    assert _read(dev, target) == {(org_repo.full, first), (org_repo.full, second)}
    labels = _label_names(owner, target)
    assert "status/blocked" in labels and "status/ready" not in labels
    events = [e["event"] for e in dev.issue_events(target)]
    assert events.index("add_dependency") < events.index("comment")
    assert len(_claims(dev, target)) == 1


def test_retry_adds_only_the_missing_link(org_repo, server):
    owner = _repository(org_repo, OWNER_TOKEN)
    dev = _repository(org_repo)
    first, second = _issue(owner, "Prerequisite one"), _issue(owner, "Prerequisite two")
    target = _issue(owner, "Waits", ["status/ready"])
    _depend(dev, target, first)
    before = _refs(dev.prerequisites(target))

    assert _agent(dev, target, [first, second]) is True

    assert _read(dev, target) == {(org_repo.full, first), (org_repo.full, second)}
    assert len(_refs(dev.prerequisites(target))) == 2
    assert [r for r in _refs(dev.prerequisites(target)) if r in before]  # first kept
    added = [e for e in dev.issue_events(target) if e["event"] == "add_dependency"]
    assert len(added) == 2  # the pre-existing write plus exactly one more


def test_a_failed_write_leaves_no_claim(org_repo, server):
    owner = _repository(org_repo, OWNER_TOKEN)
    dev = _repository(org_repo)
    first, second = _issue(owner, "Prerequisite one"), _issue(owner, "Prerequisite two")
    target = _issue(owner, "Waits", ["status/ready"])

    assert _agent(dev, target, [first, second], fail_on=second) is False

    assert _read(dev, target) == {(org_repo.full, first)}
    assert _claims(dev, target) == []
    # The retry completes it and only then claims.
    assert _agent(dev, target, [first, second]) is True
    assert len(_claims(dev, target)) == 1
