"""Adversarial registry-governance tests for TASK-004.

These tests intentionally exercise public registry and discovery seams.  They
define the authority boundary before the production implementation exists:
malformed or ambiguous registries never partially load, and a local retirement
cannot be undone by catalog reconciliation.
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation


def _entry(
    model_id: str = "cursor/grok-4-5",
    *,
    adapter: str = "cursor",
    adapter_model_name: str = "grok-4.5",
) -> dict:
    return {
        "id": model_id,
        "adapter": adapter,
        "adapter_model_name": adapter_model_name,
        "capability_score": 90,
    }


def _write_registry(tmp_path: Path, payload) -> Path:
    path = tmp_path / "models.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _retired_spec(*, adapter_model_name: str = "grok-4.5"):
    from puppetmaster.model_registry import ModelSpec

    return ModelSpec(
        id="cursor/retired-grok",
        adapter="cursor",
        adapter_model_name=adapter_model_name,
        capability_score=99,
        enabled=False,
        retired=True,
        retirement_reason="Superseded after local qualification",
        retirement_authority="user:registry-owner",
    )


class RegistryRetirementTests(unittest.TestCase):

    def test_load_registry_rejects_malformed_authority_as_runtime_error(self) -> None:
        from puppetmaster.model_registry import load_registry

        cases = {
            "unsupported-object-envelope": ({"unexpected": []}, "models"),
            "non-mapping-entry": ({"models": ["not-an-object"]}, "entry 0"),
            "invalid-adapter": ({"models": [_entry(adapter="invented-adapter")]}, "adapter"),
            "missing-required-fields": ({"models": [{"id": "missing-required-fields"}]}, "entry 0"),
        }
        for case_id, (payload, expected) in cases.items():
            with self.subTest(case_id), TemporaryDirectory() as tmp:
                path = _write_registry(Path(tmp), payload)
                with self.assertRaisesRegex(RuntimeError, expected):
                    load_registry(path)

    def test_retired_model_is_ineligible_for_routing_and_direct_pin(self) -> None:
        from puppetmaster.model_registry import enabled_specs, resolve_model_pin

        retired = _retired_spec()
        routable = enabled_specs([retired])
        pin = resolve_model_pin("cursor/retired-grok", [retired], adapter="cursor")
        self.assertEqual(routable, [])
        self.assertIsNone(pin)

    def test_retirement_metadata_round_trips_without_losing_quarantine(self) -> None:
        from puppetmaster.model_registry import load_registry, save_registry

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "models.json"
            retired = _retired_spec()
            save_registry([retired], path)
            loaded = load_registry(path)
            self.assertEqual(len(loaded), 1)
            self.assertIs(loaded[0].retired, True)
            self.assertIs(loaded[0].enabled, False)
            self.assertEqual(loaded[0].retirement_reason, retired.retirement_reason)
            self.assertEqual(loaded[0].retirement_authority, retired.retirement_authority)

    def test_api_discovery_preserves_punctuation_equivalent_retirement(self) -> None:
        from puppetmaster.api_discovery import merge_api_catalog_into_registry
        from puppetmaster.model_registry import ModelSpec, normalize_model_token

        retired = ModelSpec(
            id="openai/punctuation-retired",
            adapter="openai",
            adapter_model_name="gpt.retired",
            enabled=False,
            retired=True,
            retirement_reason="Retired across catalog spellings",
            retirement_authority="user:registry-owner",
        )
        merged, _report = merge_api_catalog_into_registry(
            "openai",
            "api",
            [retired],
            [{"id": "gpt-retired"}],
        )
        matches = [
            spec
            for spec in merged
            if spec.adapter == "openai"
            and normalize_model_token(spec.adapter_model_name)
            == normalize_model_token("gpt-retired")
        ]
        self.assertEqual(len(matches), 1)
        self.assertIs(matches[0].retired, True)
        self.assertIs(matches[0].enabled, False)
        self.assertEqual(matches[0].retirement_authority, "user:registry-owner")


if __name__ == "__main__":
    unittest.main()
