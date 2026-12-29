"""Run the native CI handoff against a disposable Forgejo and a real model."""

import os
from pathlib import Path
import subprocess
import sys

import pytest

from required_checks import MARK


def test_developer_recovers_required_ci_and_clears_wip_after_two_pushes():
    if not os.environ.get("FACTORY_E2E_HARNESS"):
        pytest.skip("Set FACTORY_E2E_HARNESS to run the Luna-backed CI handoff")
    root = Path(__file__).resolve().parents[1]
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    for scenario in ("required-failure", "two-push-wip"):
        command = [
            sys.executable, str(Path(__file__).with_name("e2e_developer_ci_recovery.py")),
            "--extensions", str(root), "--commit", head,
        ]
        result = subprocess.run(
            command, cwd=root, text=True, capture_output=True, timeout=3600,
            env=dict(os.environ, FACTORY_E2E_CI_SCENARIO=scenario),
        )
        lines = [line for line in result.stdout.splitlines()
                 if line.startswith(("PASS:", "FAIL:", "NOT RUN:"))]
        if result.returncode == 75:
            pytest.skip(f"{MARK} {scenario}: {lines[-1] if lines else 'fixture unavailable'}")
        assert result.returncode == 0 and any(line.startswith("PASS:") for line in lines), (
            f"{scenario} exited {result.returncode}: {' '.join(lines)}"
        )
