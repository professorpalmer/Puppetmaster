"""When a push may skip the suite. A wrong skip lets untested code through."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ci_skip_if_green as gate  # noqa: E402

TREES = {"dev-head": "tree-a", "this-push": "tree-a", "other": "tree-b"}


def _skip(run, in_main=True, tree="tree-a"):
    return gate.should_skip_push_suite(in_main, tree, [run], TREES.get, "22")


class SkipIfGreenTests(unittest.TestCase):
    def test_only_a_commit_in_main_with_a_tested_tree_skips(self):
        green = {"headSha": "dev-head", "databaseId": 11, "conclusion": "success"}
        self.assertTrue(_skip(green))
        self.assertFalse(_skip(green, in_main=False))
        self.assertFalse(_skip(green, tree=""))
        self.assertFalse(_skip(dict(green, conclusion="failure")))
        self.assertFalse(_skip(dict(green, headSha="other")))
        self.assertFalse(_skip(dict(green, headSha="this-push", databaseId=22)))


if __name__ == "__main__":
    unittest.main()
