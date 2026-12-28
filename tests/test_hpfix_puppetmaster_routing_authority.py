from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from puppetmaster.model_registry import ModelSpec, save_registry
from puppetmaster.routing_authority import (
    resolve_and_bind_explicit_pin,
    validate_pinned_dispatch,
)



class ValidatePinnedDispatchProRemapTests(unittest.TestCase):
    def _bind(self, spec: ModelSpec, tmp: str) -> dict:
        reg = Path(tmp) / "models.json"
        save_registry([spec], reg)
        return resolve_and_bind_explicit_pin(
            {"model": spec.id}, adapter="agentic", registry_path=reg
        )

    def test_pro_registry_wire_passes_dispatch(self) -> None:
        spec = ModelSpec(
            id="agentic/gpt-5.6-sol-pro",
            adapter="agentic",
            adapter_model_name="gpt-5.6-sol-pro",
            billing="api",
        )
        with tempfile.TemporaryDirectory() as tmp:
            bound = self._bind(spec, tmp)
            out = validate_pinned_dispatch(bound, adapter="agentic")
        self.assertEqual(bound["model"], "gpt-5.6-sol")
        self.assertEqual(out["model"], "gpt-5.6-sol")
        self.assertEqual(out["codex_pro_remapped_from"], "gpt-5.6-sol-pro")


if __name__ == "__main__":
    unittest.main()
