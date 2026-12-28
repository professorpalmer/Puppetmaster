from __future__ import annotations

import contextlib
import io
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from puppetmaster.cli import main as cli_main
from puppetmaster.model_registry import ModelSpec, load_registry, save_registry


def _set_effort(spec: ModelSpec, level: str) -> dict:
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "models.json"
        save_registry([spec], path)
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli_main(
                ["models", "set", "--registry-path", str(path), spec.id, f"effort={level}"]
            )
        assert code == 0
        return {s.id: s for s in load_registry(path)}[spec.id].payload_defaults


class ModelsSetEffortKeepsExtraArgsTests(unittest.TestCase):

    def test_codex_effort_keeps_other_extra_args(self) -> None:
        spec = ModelSpec(
            id="codex/gpt",
            adapter="codex",
            adapter_model_name="gpt-5.5",
            payload_defaults={
                "extra_args": ["-c", "model_reasoning_effort=low", "-c", "n=2"]
            },
        )
        self.assertEqual(
            _set_effort(spec, "high"),
            {"extra_args": ["-c", "n=2", "-c", "model_reasoning_effort=high"]},
        )



if __name__ == "__main__":
    unittest.main()
