"""End to end: the watchdog's `stalled` flag and operator summary on a real Forgejo.

Issue status (openspec/changes/issue-status, tasks 4.1 and 4.2) on the
throwaway Forgejo of ``test_forgejo_e2e``: an organisation repository whose
five ``status/`` labels are exclusive organisation labels and whose flags are
``needs-operator`` and ``stalled``. Time is moved by setting the watchdog's
``stall_hours`` and ``dependency_wait_hours`` to tiny values, as the earlier
watchdog tests do; no clock is faked.
"""

import time

import pytest
from github_automation_helpers import worker
from test_forgejo_e2e import (  # noqa: F401 - fixtures are used by name
    OWNER_TOKEN,
    _commit,
    _image_present,
    _label_names,
    _open_pull,
    _repository,
    forgejo,
    org_repo,
    server,
)

pytestmark = pytest.mark.skipif(
    not _image_present(), reason="needs docker and the pinned Forgejo image"
)

STALL = "delivery-watchdog-stall:"
DEPENDENCY = "delivery-watchdog-dependency:"


def _stations(org_repo, tmp_path, monkeypatch, **config):
    module = worker("github-delivery-watchdog", tmp_path, monkeypatch)
    owner = _repository(org_repo, OWNER_TOKEN)
    watchdog = _repository(org_repo, cls=module.DeliveryWatchdog)
    watchdog.config = {
        **watchdog.config, "summary_repository": org_repo.full,
        "repos": [org_repo.full], **config,
    }
    return owner, watchdog


def _issue(owner, title, labels=(), body=""):
    number = owner.gh("POST", "/issues", {"title": title, "body": body})["number"]
    for label in labels:  # one label per call, as the stations write them
        owner.add_labels(number, [label])
    return number


def _reports(owner, number, marker):
    return [
        c["body"] for c in owner.gh_pages(f"/issues/{number}/comments")
        if marker in c["body"]
    ]


def _scan(watchdog):
    watchdog.check_issues()


def _depend(run, number, prerequisite, remove=False):
    """``run``'s account adds (or removes) a Forgejo dependency of ``number``
    on ``prerequisite``, in the same repository."""
    owner, name = run.repository.split("/")
    run.gh("DELETE" if remove else "POST", f"/issues/{number}/dependencies",
           {"owner": owner, "repo": name, "index": prerequisite})


def test_a_stall_is_flagged_and_the_flag_goes_when_the_stall_clears(
    org_repo, tmp_path, monkeypatch
):
    owner, watchdog = _stations(org_repo, tmp_path, monkeypatch, stall_hours=0)
    ready = _issue(owner, "Ready", ["status/ready"])
    working = _issue(owner, "In progress", ["status/in-progress"])
    triage = _issue(owner, "Untriaged", ["status/triage"])
    decision = _issue(owner, "Waiting for a decision", ["status/needs-decision"])

    # First scan: one report each and the stalled flag; the status stays.
    _scan(watchdog)
    assert _label_names(owner, ready) == {"status/ready", "stalled"}
    assert _label_names(owner, working) == {"status/in-progress", "stalled"}
    report = _reports(owner, ready, STALL)
    assert len(report) == 1
    assert "No delivery activity" in report[0]
    assert "added=" not in report[0] and "event=" not in report[0]
    # Other statuses are never stalls.
    assert _label_names(owner, triage) == {"status/triage"}
    assert _label_names(owner, decision) == {"status/needs-decision"}
    assert _reports(owner, triage, STALL) == _reports(owner, decision, STALL) == []

    # A later scan of the same episode posts nothing and writes no label.
    _scan(watchdog)
    assert len(_reports(owner, ready, STALL)) == 1
    assert _label_names(owner, ready) == {"status/ready", "stalled"}

    # A branch commit resets the clock; with a long limit nothing new is reported,
    # and the flag stays until the delivery PR exists.
    watchdog.config["stall_hours"] = 1
    branch = f"openhands/issue-{ready}"
    _commit(watchdog, "work.txt", "work\n", new_branch=branch)
    _scan(watchdog)
    assert len(_reports(owner, ready, STALL)) == 1

    # The delivery PR ends the stall; with nothing else reported the flag goes.
    _open_pull(watchdog, branch, "Delivery")
    _scan(watchdog)
    assert _label_names(owner, ready) == {"status/ready"}
    assert len(_reports(owner, ready, STALL)) == 1
    # Under the one-hour limit the in-progress issue is no longer idle past
    # it either, so its flag goes too.
    assert _label_names(owner, working) == {"status/in-progress"}


def test_a_stall_that_clears_while_a_prerequisite_is_overdue_keeps_the_flag(
    org_repo, tmp_path, monkeypatch
):
    owner, watchdog = _stations(
        org_repo, tmp_path, monkeypatch, stall_hours=0, dependency_wait_hours=0
    )
    prerequisite = _issue(owner, "Prerequisite", ["status/in-progress"])
    issue = _issue(owner, "Waits", ["status/ready"])

    _scan(watchdog)
    assert _label_names(owner, issue) == {"status/ready", "stalled"}
    assert len(_reports(owner, issue, STALL)) == 1

    # The issue gains an open prerequisite and moves to status/blocked: it is
    # no longer a stall, but the overdue prerequisite is reported and the flag stays.
    _depend(owner, issue, prerequisite)
    owner.add_labels(issue, ["status/blocked"])
    _scan(watchdog)
    assert _label_names(owner, issue) == {"status/blocked", "stalled"}
    dependency = _reports(owner, issue, DEPENDENCY)
    assert len(dependency) == 1
    assert f"{owner.repository}#{prerequisite} (Prerequisite)" in dependency[0]
    assert "Who can resolve it: the developer station." in dependency[0]

    # A delivery PR opens while the prerequisite is still open: the flag stays.
    branch = f"openhands/issue-{issue}"
    _commit(watchdog, "early.txt", "early\n", new_branch=branch)
    _open_pull(watchdog, branch, "Delivery")
    _scan(watchdog)
    assert _label_names(owner, issue) == {"status/blocked", "stalled"}
    assert len(_reports(owner, issue, DEPENDENCY)) == 1
    assert len(_reports(owner, issue, STALL)) == 1

    # The prerequisite closes: nothing the watchdog reported remains.
    owner.gh("PATCH", f"/issues/{prerequisite}", {"state": "closed"})
    _scan(watchdog)
    assert _label_names(owner, issue) == {"status/blocked"}


def test_an_overdue_prerequisite_of_a_blocked_issue_is_reported(
    org_repo, tmp_path, monkeypatch
):
    owner, watchdog = _stations(
        org_repo, tmp_path, monkeypatch, dependency_wait_hours=1
    )
    first = _issue(owner, "Needs a decision", ["status/needs-decision"])
    blocked = _issue(owner, "Blocked", ["status/blocked"])
    _depend(owner, blocked, first)
    # Only status/blocked and status/in-progress issues are checked for
    # overdue prerequisites.
    ready = _issue(owner, "Ready but depends", ["status/ready"])
    _depend(owner, ready, first)
    # A line of text is no prerequisite.
    lined = _issue(owner, "Only a line", ["status/blocked"], f"Depends on: #{first}")

    # A fresh wait is quiet.
    _scan(watchdog)
    assert _reports(owner, blocked, DEPENDENCY) == []
    assert _label_names(owner, blocked) == {"status/blocked"}

    # Past the limit: one report naming the prerequisite and who can resolve it.
    watchdog.config["dependency_wait_hours"] = 0
    _scan(watchdog)
    report = _reports(owner, blocked, DEPENDENCY)
    assert len(report) == 1
    assert f"{owner.repository}#{first} (Needs a decision)" in report[0]
    assert "since the dependency was added" in report[0]
    assert "Who can resolve it: the operator." in report[0]
    assert "The dependency was added by @owner" in report[0]
    assert "added=" not in report[0] and "event=" not in report[0]
    assert _label_names(owner, blocked) == {"status/blocked", "stalled"}
    assert _reports(owner, lined, DEPENDENCY) == []
    assert _reports(owner, ready, DEPENDENCY) == []
    assert _label_names(owner, ready) == {"status/ready"}

    # A repeat scan posts nothing and changes no labels.
    _scan(watchdog)
    assert len(_reports(owner, blocked, DEPENDENCY)) == 1
    assert _label_names(owner, blocked) == {"status/blocked", "stalled"}

    # A replacement prerequisite is timed from when its dependency was added,
    # then reported once.
    replacement = _issue(owner, "Replacement prerequisite", ["status/ready"])
    time.sleep(1.1)
    watchdog.config["dependency_wait_hours"] = 0.002  # 7.2 seconds
    _depend(owner, blocked, first, remove=True)
    _depend(owner, blocked, replacement)
    _scan(watchdog)
    # The old dependency is gone and the new wait is fresh: nothing remains.
    assert len(_reports(owner, blocked, DEPENDENCY)) == 1
    assert _label_names(owner, blocked) == {"status/blocked"}
    time.sleep(8)
    _scan(watchdog)
    report = _reports(owner, blocked, DEPENDENCY)
    assert len(report) == 2
    assert f"{owner.repository}#{replacement} (Replacement prerequisite)" in report[1]
    assert "Who can resolve it: the developer station." in report[1]
    assert _label_names(owner, blocked) == {"status/blocked", "stalled"}


def test_a_flag_stays_while_the_developer_is_busy_elsewhere(
    org_repo, tmp_path, monkeypatch
):
    """A queued issue is not reported while a developer works another delivery
    PR (extensions issue 92), and a flag it already carries is kept."""
    owner, watchdog = _stations(org_repo, tmp_path, monkeypatch, stall_hours=0)
    queued = _issue(owner, "Queued", ["status/ready"])
    _scan(watchdog)
    assert _label_names(owner, queued) == {"status/ready", "stalled"}

    wait = 7
    watchdog.config["stall_hours"] = 0.0015  # 5.4 seconds
    # A new episode: the issue re-enters status/ready (Forgejo times label
    # events to the second, so a second apart).
    time.sleep(1.1)
    owner.add_labels(queued, ["status/in-progress"])
    owner.add_labels(queued, ["status/ready"])
    time.sleep(wait)
    # The developer pushes to another delivery PR just now: the issue waits its turn.
    _commit(watchdog, "busy.txt", "x\n", new_branch="openhands/issue-9000")
    _open_pull(watchdog, "openhands/issue-9000", "Other delivery")
    for _ in range(2):
        _scan(watchdog)
        assert len(_reports(owner, queued, STALL)) == 1
        assert _label_names(owner, queued) == {"status/ready", "stalled"}

    # Once that activity is older than the limit, the new episode is reported.
    time.sleep(wait)
    for _ in range(2):
        _scan(watchdog)
        assert len(_reports(owner, queued, STALL)) == 2
        assert _label_names(owner, queued) == {"status/ready", "stalled"}


def test_the_operator_summary_lists_every_flag_and_carries_a_status(
    org_repo, tmp_path, monkeypatch
):
    owner, watchdog = _stations(org_repo, tmp_path, monkeypatch, stall_hours=0)
    stalled = _issue(owner, "Stalled", ["status/ready"])
    _scan(watchdog)
    assert "stalled" in _label_names(owner, stalled)
    asked = _issue(owner, "Asked", ["status/in-progress", "needs-operator"])
    decision = _issue(owner, "Decision", ["status/needs-decision"])
    untouched = _issue(owner, "Untouched", ["status/triage"])

    def summaries():
        return [
            i for i in owner.gh_pages("/issues?state=all&type=issues")
            if i["title"] == "Waiting on the operator"
        ]

    def listed(body, number):
        return f"/issues/{number})" in body

    # Created with status/needs-decision, so triage never takes it up.
    watchdog.update_operator_list()
    [summary] = summaries()
    assert _label_names(owner, summary["number"]) == {"status/needs-decision"}
    body = summary["body"]
    assert listed(body, stalled) and "- stalled -" in body
    assert listed(body, asked) and "- needs-operator -" in body
    assert listed(body, decision) and "- status/needs-decision -" in body
    assert not listed(body, untouched)
    assert not listed(body, summary["number"])

    # An existing summary without a status gains it, and the next day's list
    # (the day marker removed) still never names the summary itself.
    owner.remove_label(summary["number"], "status/needs-decision")
    owner.gh("PATCH", f"/issues/{summary['number']}", {"body": "yesterday"})
    assert _label_names(owner, summary["number"]) == set()
    watchdog.update_operator_list()
    [summary] = summaries()
    assert _label_names(owner, summary["number"]) == {"status/needs-decision"}
    assert listed(summary["body"], decision)
    assert not listed(summary["body"], summary["number"])

    # A summary that already carries a status keeps it.
    owner.add_labels(summary["number"], ["status/triage"])
    owner.gh("PATCH", f"/issues/{summary['number']}", {"body": "yesterday"})
    watchdog.update_operator_list()
    assert _label_names(owner, summary["number"]) == {"status/triage"}
    assert len(summaries()) == 1
    assert owner.gh_pages(f"/issues/{summary['number']}/comments") == []
