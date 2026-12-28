"""Regression tests for the latent faults that the Hard Proof conflict audit confirmed."""
from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from puppetmaster import codex_home
from puppetmaster.adapters import codex_rollout



class RolloutExactIdTests(unittest.TestCase):
    def _sessions(self, tmp: str, *ids: str) -> Path:
        day = Path(tmp) / "sessions" / "2026" / "10" / "04"
        day.mkdir(parents=True)
        for session_id in ids:
            (day / f"rollout-2026-10-04T09-00-00-{session_id}.jsonl").write_text("{}\n", encoding="utf-8")
        return Path(tmp) / "sessions"

    def test_the_end_of_a_different_id_is_not_a_match(self) -> None:
        with TemporaryDirectory() as tmp:
            root = self._sessions(tmp, "1-5", "0199aaaa-bbbb-7ccc-8ddd-eeeeeeeeeeee")
            self.assertIsNone(codex_home.rollout_file(root, "5"))
            self.assertIsNone(codex_home.rollout_file(root, "eeeeeeeeeeee"))
            self.assertIsNone(codex_rollout.rollout_path(Path(tmp), "5"))


if __name__ == "__main__":
    unittest.main()
