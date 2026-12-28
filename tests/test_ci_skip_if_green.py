"""When a push may skip the suite. A wrong skip lets untested code through."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ci_skip_if_green as gate  # noqa: E402

TREES = {"pr-head": "tree-a", "push-head": "tree-a", "other": "tree-b"}


def _skip(event, runs, tree="tree-a"):
    return gate.should_skip_push_suite(event, tree, runs, TREES.get, "22")


class SkipIfGreenTests(unittest.TestCase):
    def test_a_push_skips_only_for_a_tested_equal_tree(self):
        green = {"headSha": "pr-head", "databaseId": 11, "conclusion": "success", "event": "pull_request"}
        self.assertTrue(_skip("push", [green]))
        self.assertFalse(_skip("pull_request", [green]))
        self.assertFalse(_skip("push", [dict(green, conclusion="failure")]))
        self.assertFalse(_skip("push", [dict(green, headSha="other")]))
        self.assertFalse(_skip("push", [dict(green, databaseId=22)]))
        self.assertFalse(_skip("push", [green], tree=""))

    def test_a_push_run_is_no_proof_because_it_can_end_with_no_tests(self):
        run = {"headSha": "push-head", "databaseId": 12, "conclusion": "success", "event": "push"}
        self.assertFalse(_skip("push", [run]))

    def test_a_branch_push_skips_only_when_an_open_pull_request_has_this_commit(self):
        pulls = [{"number": 7, "headRefOid": "abc"}]
        self.assertEqual(gate.open_pull_request_for("refs/heads/dev", "abc", pulls)["number"], 7)
        self.assertIsNone(gate.open_pull_request_for("refs/heads/dev", "def", pulls))
        self.assertIsNone(gate.open_pull_request_for("refs/tags/v1", "abc", pulls))
        self.assertIsNone(gate.open_pull_request_for("refs/heads/dev", "", pulls))


if __name__ == "__main__":
    unittest.main()
