from __future__ import annotations

import tempfile
import unittest

from puppetmaster.models import MemoryRecord
from puppetmaster.sqlite_store import SQLiteSwarmStore


def _memory(statement: str, memory_id: str) -> MemoryRecord:
    return MemoryRecord(
        scope="repo",
        statement=statement,
        evidence=[],
        source_artifacts=[],
        confidence=0.9,
        id=memory_id,
    )


class RetrieveMemoryPunctuationTests(unittest.TestCase):
    """Bug 38803feb-2: goal words with punctuation must match stored words."""

    def _ids(self, store_cls, query: str) -> list:
        with tempfile.TemporaryDirectory() as tmp:
            store = store_cls(tmp)
            store.init()
            store.promote_memory(_memory("zebra layer is stale", "m1"))
            store.promote_memory(_memory("worker crashes on bug", "m2"))
            return [m["id"] for m in store.retrieve_memory(query)]

    def test_sqlite_store_matches_word_with_punctuation(self) -> None:
        self.assertEqual(self._ids(SQLiteSwarmStore, "fix zebra, please"), ["m1"])
        self.assertEqual(self._ids(SQLiteSwarmStore, "Fix the bug."), ["m2"])


if __name__ == "__main__":
    unittest.main()
