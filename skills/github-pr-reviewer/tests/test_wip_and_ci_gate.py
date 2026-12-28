"""WIP pull requests are never reviewed; a required CI check gates explicit requests."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import worker  # noqa: E402


def _reviewer(protected, classified=("green", [])):
    reviewer = object.__new__(worker.PullRequestReviewer)
    reviewer.config = {}
    reviewer.required_check_contexts = lambda number, pr=None: protected
    reviewer._classify_check_runs = lambda pr: classified
    reviewer._gate_comment = lambda *args, **kwargs: None
    return reviewer


def _pr(**extra):
    return {"number": 1, "head": {"sha": "abc"}, "title": "Fix", **extra}


def _ctx(name):
    return {"name": name, "pattern": name}


class TestIsWip(unittest.TestCase):
    def test_draft_flag(self):
        self.assertTrue(worker.PullRequestReviewer._is_wip(_pr(draft=True)))

    def test_title_prefix_without_draft_field(self):
        self.assertTrue(worker.PullRequestReviewer._is_wip(_pr(title="WIP: later")))

    def test_ready_pull_request(self):
        self.assertFalse(worker.PullRequestReviewer._is_wip(_pr(draft=False)))


class TestExplicitRequestGate(unittest.TestCase):
    def test_factory_only_protection_keeps_bypass(self):
        reviewer = _reviewer([_ctx("software-factory/review")], ("blocked", ["x"]))
        self.assertEqual(reviewer._gate_head(_pr(), requested=True), ("green", "abc"))

    def test_required_ci_check_gates_request(self):
        for state in ("waiting", "blocked"):
            reviewer = _reviewer([_ctx("ci/test")], (state, ["ci/test"]))
            self.assertEqual(reviewer._gate_head(_pr(), requested=True), (state, "abc"))

    def test_required_ci_check_green(self):
        reviewer = _reviewer([_ctx("ci/test")])
        self.assertEqual(reviewer._gate_head(_pr(), requested=True), ("green", "abc"))


if __name__ == "__main__":
    unittest.main()
