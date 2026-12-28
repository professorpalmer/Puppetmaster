"""Unit tests for puppetmaster.hashline (OMP-inspired content-hash edits)."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import os
import tempfile
import unittest
from pathlib import Path

from puppetmaster.hashline import (
    SnapshotStore,
    StaleTagError,
    apply_patch,
)


class ParseAndApplyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = Path(self.tmp.name)
        self.greet = self.cwd / "greet.py"
        self.greet.write_text(
            'def greet(name):\n    msg = "Hello, " + name\n    print(msg)\ngreet("world")\n',
            encoding="utf-8",
        )
        self.store = SnapshotStore()
        self.tag = self.store.record("greet.py", self.greet.read_text(encoding="utf-8"))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_swap_del_ins(self) -> None:
        patch = f"""[greet.py#{self.tag}]
INS.POST 1:
+    if not name: name = "stranger"
SWAP 2.=2:
+    greeting = "Hi"
+    msg = f"{{greeting}}, {{name}}"
DEL 3
"""
        # After INS.POST and SWAP/DEL using ORIGINAL numbers:
        # line 3 still means original print(msg)
        result = apply_patch(self.cwd, patch, self.store)
        self.assertEqual(result.sections[0].op, "update")
        text = self.greet.read_text(encoding="utf-8")
        self.assertIn('if not name: name = "stranger"', text)
        self.assertIn('greeting = "Hi"', text)
        self.assertNotIn("print(msg)", text)
        self.assertIn('greet("world")', text)

    def test_ins_head_tail(self) -> None:
        patch = f"""[greet.py#{self.tag}]
INS.HEAD:
+# header
INS.TAIL:
+# tail
"""
        apply_patch(self.cwd, patch, self.store)
        text = self.greet.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# header\n"))
        self.assertTrue(text.rstrip("\n").endswith("# tail"))

    def test_rem(self) -> None:
        patch = f"[greet.py#{self.tag}]\nREM\n"
        apply_patch(self.cwd, patch, self.store)
        self.assertFalse(self.greet.exists())

    def test_mv(self) -> None:
        patch = f"[greet.py#{self.tag}]\nMV greet_v2.py\n"
        result = apply_patch(self.cwd, patch, self.store)
        self.assertEqual(result.sections[0].op, "move")
        self.assertFalse(self.greet.exists())
        self.assertTrue((self.cwd / "greet_v2.py").exists())

    def test_stale_tag_rejected(self) -> None:
        patch = f"[greet.py#{self.tag}]\nDEL 4\n"
        self.greet.write_text("changed\n", encoding="utf-8")
        with self.assertRaises(StaleTagError):
            apply_patch(self.cwd, patch, self.store)
        self.assertEqual(self.greet.read_text(encoding="utf-8"), "changed\n")

    def test_preflight_atomicity(self) -> None:
        other = self.cwd / "other.py"
        other.write_text("alpha\nbeta\n", encoding="utf-8")
        other_tag = self.store.record("other.py", other.read_text(encoding="utf-8"))
        # Second section has a stale/wrong tag — first must not be written.
        patch = f"""[greet.py#{self.tag}]
DEL 4
[other.py#FFFF]
DEL 1
"""
        before = self.greet.read_text(encoding="utf-8")
        with self.assertRaises(StaleTagError):
            apply_patch(self.cwd, patch, self.store)
        self.assertEqual(self.greet.read_text(encoding="utf-8"), before)
        self.assertEqual(other.read_text(encoding="utf-8"), "alpha\nbeta\n")
        # Valid other tag unused — ensure we didn't confuse stores.
        self.assertEqual(self.store.resolve("other.py", other_tag), "alpha\nbeta\n")


if __name__ == "__main__":
    unittest.main()
