"""Focused tests for agentic/OpenRouter browser-swarm parity.

Hermes stays the preferred adapter. Agentic uses the existing stdlib CDP
hooks, the same acting-agent / network-truth / React-input / strong-model
guardrails, and is selectable from CLI + MCP.
"""
import os
import sys
import unittest
from unittest import mock

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster.workers import (
    spec_edits_files,
    spec_has_side_effects,
    swarm_is_acting,
    swarm_mode,
)


class BrowserAdapterResolveTests(unittest.TestCase):

    def test_rejects_unknown_and_disabled(self) -> None:
        from puppetmaster.browser import (
            BrowserAdapterUnavailable,
            resolve_browser_adapter,
        )

        with mock.patch(
            "puppetmaster.platform_lock.is_adapter_enabled",
            return_value=False,
        ), mock.patch(
            "puppetmaster.platform_lock.enabled_adapters",
            return_value={"cursor"},
        ):
            with self.assertRaises(BrowserAdapterUnavailable) as unknown:
                resolve_browser_adapter("cursor")
            self.assertIn("not browser-capable", str(unknown.exception))
            with self.assertRaises(BrowserAdapterUnavailable) as disabled:
                resolve_browser_adapter("hermes")
            self.assertEqual(disabled.exception.requested, "hermes")
            self.assertIn("platform enable hermes", disabled.exception.fix or "")
            with self.assertRaises(BrowserAdapterUnavailable) as none:
                resolve_browser_adapter()
            self.assertIn("no browser-capable adapter", str(none.exception))


class AgenticBrowserSpecTests(unittest.TestCase):
    def test_agentic_spec_keeps_guardrails_and_stays_analysis(self) -> None:
        from puppetmaster.browser import (
            BROWSER_MIN_CAPABILITY,
            BROWSER_TOOLSETS,
            build_browser_spec,
        )

        with mock.patch(
            "puppetmaster.platform_lock.is_adapter_enabled",
            return_value=True,
        ), mock.patch(
            "puppetmaster.platform_lock.enabled_adapters",
            return_value={"hermes", "agentic"},
        ):
            spec = build_browser_spec(
                "QA login on https://app.example.com",
                cwd="/repo",
                adapter="agentic",
                provider="openrouter",
            )
        self.assertEqual(spec.adapter, "agentic")
        self.assertEqual(spec.payload["mode"], "analyze")
        self.assertTrue(spec.payload["allow_browser"])
        self.assertTrue(spec.payload["no_edit"])
        self.assertTrue(spec.payload["side_effecting"])
        self.assertEqual(spec.payload["provider"], "openrouter")
        self.assertEqual(spec.payload["toolsets"], BROWSER_TOOLSETS)
        self.assertIn("browser", spec.payload["toolsets"].split(","))
        self.assertTrue(spec.payload["auto_route"])
        self.assertEqual(spec.payload["allowed_adapters"], ["agentic"])
        self.assertGreaterEqual(spec.payload["min_capability"], BROWSER_MIN_CAPABILITY)
        prompt = spec.payload["prompt"]
        self.assertIn("React-controlled", prompt)
        self.assertIn("getOwnPropertyDescriptor", prompt)
        self.assertIn("200", prompt)
        self.assertIn("QA login on https://app.example.com", prompt)
        self.assertFalse(spec_edits_files(spec))
        self.assertEqual(swarm_mode([spec]), "analysis")
        self.assertTrue(spec_has_side_effects(spec))
        self.assertTrue(swarm_is_acting([spec]))


class BrowserCliMcpSurfaceTests(unittest.TestCase):

    def test_mcp_start_errors_when_requested_adapter_locked(self) -> None:
        from puppetmaster.browser import BrowserAdapterUnavailable
        from puppetmaster.mcp_server import start_browser_swarm

        with mock.patch(
            "puppetmaster.browser.resolve_browser_adapter",
            side_effect=BrowserAdapterUnavailable(
                "the 'hermes' adapter is disabled by the platform lock.",
                enabled={"agentic"},
                requested="hermes",
                fix="puppetmaster platform enable hermes",
            ),
        ):
            result = start_browser_swarm(
                {"tasks": ["QA login"], "adapter": "hermes"}
            )
        self.assertTrue(result.get("isError"))
        text = result["content"][0]["text"]
        self.assertIn("hermes", text)
        self.assertIn("platform enable hermes", text)


if __name__ == "__main__":
    unittest.main()
