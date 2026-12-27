from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path


def _load(name: str, script_name: str):
    script_path = (
        Path(__file__).resolve().parents[1] / ".github" / "scripts" / script_name
    )
    spec = importlib.util.spec_from_file_location(name, script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# Import check_pr_description first so refresh_linked_pr_checks can resolve its
# `from check_pr_description import ...` against the module we loaded above.
_load("check_pr_description", "check_pr_description.py")
_prod = _load("refresh_linked_pr_checks", "refresh_linked_pr_checks.py")


def _event(action="labeled", label="status/ready", number=12):
    return {
        "action": action,
        "issue": {"number": number},
        "label": {"name": label},
        "repository": {"full_name": "org/repo"},
    }


def _write_event(monkeypatch, payload, tmp_path):
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(payload))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))


class _FakeProc:
    def __init__(self, stdout: str = ""):
        self.returncode = 0
        self.stdout = stdout
        self.stderr = ""


def _recording_run(calls):
    def _call(args):
        calls.append(args)
        # Listing runs returns one run; rerun is a no-op success.
        if any("/actions/runs" in a for a in args):
            return _FakeProc("8675309 2026-08-25T00:00:00Z\n")
        return _FakeProc()

    return _call


def _fail_on_call(value):
    def _call(*args, **kwargs):
        raise AssertionError(value)

    return _call


def test_noop_for_unrelated_label(monkeypatch, tmp_path):
    _write_event(monkeypatch, _event(label="bug"), tmp_path)
    monkeypatch.setattr(_prod, "_linked_open_prs", _fail_on_call("unexpected"))
    assert _prod.main() == 0


def test_noop_for_retired_ready_for_dev_label(monkeypatch, tmp_path):
    _write_event(monkeypatch, _event(label="ready-for-dev"), tmp_path)
    monkeypatch.setattr(_prod, "_linked_open_prs", _fail_on_call("unexpected"))
    assert _prod.main() == 0


def test_noop_for_unrelated_action(monkeypatch, tmp_path):
    _write_event(monkeypatch, _event(action="edited"), tmp_path)
    monkeypatch.setattr(_prod, "_linked_open_prs", _fail_on_call("unexpected"))
    assert _prod.main() == 0


def test_reruns_linked_pr_check_on_any_status_change(monkeypatch, tmp_path):
    for action, label in (
        ("labeled", "status/ready"),
        ("labeled", "status/in-progress"),
        ("labeled", "status/needs-decision"),
        ("unlabeled", "status/ready"),
        ("unlabeled", "status/blocked"),
    ):
        _write_event(monkeypatch, _event(action=action, label=label), tmp_path)
        monkeypatch.setattr(
            _prod,
            "_linked_open_prs",
            lambda repo, num: [{"number": 7, "headRefOid": "abc123"}],
        )
        monkeypatch.setattr(_prod, "_run", lambda args: _FakeProc("Fixes #12"))
        seen = []
        monkeypatch.setattr(
            _prod,
            "_rerun_pr_description_check",
            lambda repo, sha, seen=seen: (seen.append((repo, sha)) or True),
        )
        assert _prod.main() == 0
        assert seen == [("org/repo", "abc123")], (action, label)


def test_skips_cross_referenced_pr_that_does_not_link_issue(monkeypatch, tmp_path):
    _write_event(monkeypatch, _event(), tmp_path)
    monkeypatch.setattr(
        _prod,
        "_linked_open_prs",
        lambda repo, num: [{"number": 7, "headRefOid": "abc123"}],
    )
    # Body mentions #99 (the cross-reference) but not the event's issue #12.
    monkeypatch.setattr(_prod, "_run", lambda args: _FakeProc("Fixes #99"))
    seen = []
    monkeypatch.setattr(
        _prod,
        "_rerun_pr_description_check",
        lambda repo, sha: (seen.append((repo, sha)) or True),
    )
    assert _prod.main() == 0
    assert seen == []


def test_rerun_pr_description_check_lists_runs_with_get(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(_prod, "_run", _recording_run(calls))
    assert _prod._rerun_pr_description_check("org/repo", "abc123") is True
    # Listing runs must be an explicit GET: `-f` args alone switch `gh api`
    # to POST, which 404s on the runs collection endpoint (seen in the wild).
    list_call = next(a for a in calls if "repos/org/repo/actions/runs" in a)
    assert "-X" in list_call
    assert list_call[list_call.index("-X") + 1] == "GET"
    # The selected run is then re-run via an explicit POST.
    rerun_call = next(a for a in calls if any("/rerun" in arg for arg in a))
    assert rerun_call[rerun_call.index("api") + 1 : rerun_call.index("api") + 3] == [
        "-X",
        "POST",
    ]


# The issue-readiness workflow's policy step, run as the workflow runs it: bash
# with the event's values in the environment. `gh` is a recording stand-in for
# the GitHub CLI that answers the collaborator-permission query.
_WORKFLOW = (
    Path(__file__).resolve().parents[1]
    / ".github"
    / "workflows"
    / "issue-readiness-check.yml"
)


def _policy_job():
    import yaml

    return yaml.safe_load(_WORKFLOW.read_text())["jobs"]["enforce-label-policy"]


def _run_policy(tmp_path, *, action, label, permission):
    import subprocess

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    calls = tmp_path / "gh-calls"
    calls.write_text("")
    gh = bin_dir / "gh"
    gh.write_text(
        '#!/bin/sh\necho "$*" >> "$GH_CALLS"\n'
        'case "$1" in api) echo "$GH_PERMISSION" ;; esac\n'
    )
    gh.chmod(0o755)
    output = tmp_path / "github-output"
    output.write_text("")
    script = next(s for s in _policy_job()["steps"] if s.get("id") == "policy")["run"]
    result = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "GH_CALLS": str(calls),
            "GH_PERMISSION": permission,
            "GITHUB_OUTPUT": str(output),
            "ACTION": action,
            "ACTOR": "someone",
            "LABEL": label,
            "REPOSITORY": "org/repo",
            "ISSUE_NUMBER": "12",
        },
        check=False,
    )
    return result, calls.read_text().splitlines(), output.read_text()


def test_policy_job_runs_for_every_status_label_only():
    condition = _policy_job()["if"]
    assert "startsWith(github.event.label.name, 'status/')" in condition
    assert "ready-for-dev" not in _WORKFLOW.read_text()


def test_policy_lets_a_writer_add_ready(tmp_path):
    result, calls, output = _run_policy(
        tmp_path, action="labeled", label="status/ready", permission="write"
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not any(call.startswith("issue edit") for call in calls)
    assert "refresh-linked-prs=true" in output


def test_policy_removes_ready_from_an_account_outside_it_and_fails(tmp_path):
    result, calls, output = _run_policy(
        tmp_path, action="labeled", label="status/ready", permission="read"
    )
    assert result.returncode == 1
    assert "status/ready label policy" in result.stdout
    assert calls[-1] == "issue edit 12 --repo org/repo --remove-label status/ready"
    assert "refresh-linked-prs=false" in output


def test_policy_refreshes_other_status_changes_without_an_actor_check(tmp_path):
    for action, label in (
        ("labeled", "status/in-progress"),
        ("labeled", "status/needs-decision"),
        ("unlabeled", "status/ready"),
    ):
        result, calls, output = _run_policy(
            tmp_path, action=action, label=label, permission="read"
        )
        assert result.returncode == 0, (action, label)
        assert calls == [], (action, label)
        assert "refresh-linked-prs=true" in output, (action, label)
