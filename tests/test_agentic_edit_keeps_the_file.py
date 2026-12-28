"""An agentic edit changes the named text and no other byte of the file."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from puppetmaster.adapters.agentic import AgenticAdapter
from puppetmaster.model_registry import ModelSpec
from puppetmaster.router import route_task, signals_from_worker_spec
from puppetmaster.workers import WorkerSpec


class EditTests(unittest.TestCase):
    def edit(self, before: bytes, old: str, new: str, **more) -> "tuple[str, bytes]":
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a.txt"
            path.write_bytes(before)
            answer = AgenticAdapter()._tool_edit_file(
                {"path": "a.txt", "old_string": old, "new_string": new, **more}, Path(folder).resolve())
            return answer, path.read_bytes()

    def test_line_ends_stay(self) -> None:
        for before, old, new, after in (
            (b"a\r\nb\r\nc\r\n", "b", "X", b"a\r\nX\r\nc\r\n"),
            (b"a\r\nb\r\nc\r\n", "a\nb\n", "1\n2\n", b"1\r\n2\r\nc\r\n"),
            (b"a\nb\r\nc\n", "a", "1\n2", b"1\n2\nb\r\nc\n"),
            ("\ufeffa\u2028\n".encode(), "a", "\\1", "\ufeff\\1\u2028\n".encode()),
        ):
            with self.subTest(before=before, old=old):
                answer, now = self.edit(before, old, new)
                self.assertEqual((answer[:6], now), ("edited", after))

    def test_a_file_in_another_encoding_is_refused(self) -> None:
        answer, now = self.edit(b"caf\xe9 x\n", "x", "y")
        self.assertIn("not UTF-8", answer)
        self.assertEqual(now, b"caf\xe9 x\n")

    def test_the_count_rules_stay(self) -> None:
        self.assertIn("not unique", self.edit(b"x x\n", "x", "y", replace_all="false")[0])
        self.assertEqual(self.edit(b"x x\n", "x", "y", replace_all=True)[1], b"y y\n")
        self.assertIn("not found", self.edit(b"x\n", "z", "y")[0])


class RouterGateTests(unittest.TestCase):
    def test_the_plan_gate_comes_before_the_tools_preference(self) -> None:
        def model(name, billing, tags):
            return ModelSpec(id=name, adapter="codex", adapter_model_name=name, capability_score=90,
                             billing=billing, tags=tags)
        spec = WorkerSpec("implement", "Fix it", payload={"allow_api_billing": False, "allowed_adapters": [" codex "]})
        chosen = route_task(signals_from_worker_spec(spec), [model("paid", "api", ["tools"]), model("plan", "plan", [])])
        self.assertEqual(chosen.model.id, "plan")


if __name__ == "__main__":
    unittest.main()
