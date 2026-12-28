"""A wrong split would skip tests with a green result."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import hermetic_env  # noqa: F401
from ci_shard import select_unittest_shard, split_shard


class SplitTests(unittest.TestCase):
    def test_the_parts_of_all_shards_are_each_test_one_time(self):
        ids = ["t{:03}".format(n) for n in range(101)]
        for specs in ([None], ["1/4", "2/4", "3/4", "4/4"]):
            with self.subTest(specs=specs):
                parts = [part for spec in specs for part in split_shard(spec, 4)]
                found = [name for part in parts for name in select_unittest_shard(ids, part)]
                self.assertEqual(sorted(found), ids)
        self.assertEqual(split_shard("2/4", 2), ["2/8", "6/8"])


if __name__ == "__main__":
    unittest.main()
