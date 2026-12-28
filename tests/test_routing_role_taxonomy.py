"""Adversarial contract tests for the external routing-role taxonomy.

These tests intentionally exercise behavior at the public router seam.  They
do not read implementation-private caches and do not duplicate the production
loader's schema validation.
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

from puppetmaster import router


EXPECTED_BUILTIN_ROLES = {
    "verify-runtime": (25, False),
    "shell": (20, False),
    "demo": (25, False),
    "explore": (50, True),
    "review": (55, True),
    "plan": (60, True),
    "implement": (75, True),
    "refactor": (75, True),
    "patch": (75, True),
    "fix": (70, True),
    "build": (75, True),
    "test-coverage-reviewer": (60, True),
    "architect": (85, True),
    "audit": (85, True),
    "security-review": (90, True),
    "decision-explainer": (70, True),
    "conflict-auditor": (75, True),
    "pipeline-mapper": (65, True),
}

EXPECTED_ALIASES = {
    "runtime-check": "verify-runtime",
    "codex-review": "review",
    "hermes-implement": "implement",
    "routing_quality": "audit",
    "recovery-governance": "audit",
    "evaluation_design": "architect",
}

EXPECTED_LEGACY_OUTPUT_BUDGETS = {
    "verify-runtime": 300,
    "shell": 200,
    "demo": 500,
    "explore": 1500,
    "review": 1500,
    "plan": 2000,
    "implement": 3000,
    "refactor": 3000,
    "patch": 3000,
    "fix": 1500,
    "build": 1500,
    "test-coverage-reviewer": 1500,
    "architect": 5000,
    "audit": 5000,
    "security-review": 5000,
    "decision-explainer": 1500,
    "conflict-auditor": 1500,
    "pipeline-mapper": 1500,
}


def _required_api(name: str):
    value = getattr(router, name, None)
    assert value is not None, f"router must expose {name} for deterministic taxonomy use"
    return value



class RoutingRoleTaxonomyTests(unittest.TestCase):
    def _assert_message_names_path(self, message: str, path: Path) -> None:
        """Error text should name the resolved path and/or filename, not 8.3."""
        lowered = message.lower()
        resolved = str(path.resolve()).lower()
        filename = path.name.lower()
        self.assertTrue(
            resolved in lowered or filename in lowered,
            f"{path.name} / resolved path missing from: {message}",
        )

    def test_loader_fails_explicitly_for_missing_or_malformed_authority(self) -> None:
        cases = (
            ("missing.json", None, "missing"),
            ("invalid-json.json", "{not-json", "not valid json"),
            (
                "invalid-schema.json",
                json.dumps({"schema_version": 1, "taxonomy_version": "test", "roles": {}}),
                "unknown_role",
            ),
        )
        for filename, contents, message_fragment in cases:
            with self.subTest(filename):
                load = _required_api("load_role_taxonomy")
                error_type = _required_api("RoleTaxonomyError")
                with TemporaryDirectory() as tmp:
                    authority_path = Path(tmp) / filename
                    if contents is not None:
                        authority_path.write_text(contents, encoding="utf-8")
                    with self.assertRaises(error_type) as caught:
                        load(authority_path)
                    message = str(caught.exception).lower()
                    self._assert_message_names_path(message, authority_path)
                    self.assertIn(message_fragment, message)


if __name__ == "__main__":
    unittest.main()
