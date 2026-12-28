"""Focused tests for the shared analysis-swarm launch helpers + CLI twin."""

from __future__ import annotations

import unittest

from puppetmaster.swarm_launch import (
    DEFAULT_SWARM_ROLES,
    build_analysis_swarm_specs,
)


class BuildAnalysisSwarmSpecsTests(unittest.TestCase):
    def test_default_roles_and_cursor_auto_route(self) -> None:
        specs = build_analysis_swarm_specs(
            "peel the MCP surface",
            [],
            adapter="cursor",
            cwd=r"C:\repo",
        )
        self.assertEqual([s.role for s in specs], list(DEFAULT_SWARM_ROLES))
        for spec in specs:
            self.assertEqual(spec.adapter, "cursor")
            self.assertTrue(spec.payload.get("auto_route"))
            self.assertTrue(spec.payload.get("read_only"))
            self.assertEqual(spec.payload.get("sandbox"), "read-only")
            self.assertTrue(spec.payload.get("disable_memory"))
            self.assertEqual(spec.payload.get("cwd"), r"C:\repo")
            self.assertIn("Role:", spec.instruction)
            self.assertIn("peel the MCP surface", spec.instruction)

    def test_model_pin_disables_auto_route_unless_forced(self) -> None:
        pinned = build_analysis_swarm_specs(
            "goal",
            ["explore"],
            adapter="cursor",
            cwd="/tmp/x",
            model="grok-4.5",
        )
        self.assertNotIn("auto_route", pinned[0].payload)

        forced = build_analysis_swarm_specs(
            "goal",
            ["explore"],
            adapter="cursor",
            cwd="/tmp/x",
            model="grok-4.5",
            auto_route=True,
        )
        self.assertTrue(forced[0].payload.get("auto_route"))


if __name__ == "__main__":
    unittest.main()
