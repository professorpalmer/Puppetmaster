"""Hermetic tests for universal playbook recipes (not a Cursor plugin)."""
from __future__ import annotations

import unittest

from puppetmaster.playbooks import (
    match_playbook,
    stamp_payload,
)
from puppetmaster.swarm_launch import build_analysis_swarm_specs


class MatchPlaybookTests(unittest.TestCase):

    def test_unknown_pin_raises(self) -> None:
        with self.assertRaises(ValueError):
            match_playbook("x", explicit="nope")


class StampPayloadTests(unittest.TestCase):
    def test_feature_require_diff_merges_once(self) -> None:
        first = stamp_payload({}, "feature")
        kinds = [g["kind"] for g in first.get("gates") or []]
        self.assertEqual(kinds.count("require_diff"), 1)
        second = stamp_payload(first, "feature")
        kinds = [g["kind"] for g in second.get("gates") or []]
        self.assertEqual(kinds.count("require_diff"), 1)

    def test_hillclimb_ratchet_needs_both(self) -> None:
        bare = stamp_payload({}, "hillclimb")
        self.assertNotIn("gates", bare)
        half = stamp_payload({}, "hillclimb", {"ratchet_command": "pytest -q"})
        self.assertNotIn("gates", half)
        full = stamp_payload(
            {},
            "hillclimb",
            {"ratchet_command": "pytest -q", "metric": "pass_rate"},
        )
        gates = full.get("gates") or []
        self.assertEqual(gates[0]["kind"], "ratchet")
        self.assertEqual(gates[0]["command"], "pytest -q")
        self.assertEqual(gates[0]["metric"], "pass_rate")


class SwarmPlaybookLaunchTests(unittest.TestCase):

    def test_interrogate_prefers_quality_policy(self) -> None:
        specs = build_analysis_swarm_specs(
            "interrogate this diff",
            [],
            adapter="cursor",
            cwd="/tmp/x",
            playbook="interrogate",
        )
        self.assertEqual([s.role for s in specs], ["review", "audit"])
        for spec in specs:
            self.assertEqual(spec.payload.get("routing_policy"), "quality")
            self.assertEqual(spec.payload.get("playbook"), "interrogate")


class InvocationGatePlaybookTests(unittest.TestCase):
    def test_investigation_hard_scope(self) -> None:
        from puppetmaster.invocation_gate import should_delegate

        d = should_delegate(
            "are we sure how the lease renews across the repo",
            env={},
        )
        self.assertTrue(d.should_delegate)
        self.assertEqual(d.playbook, "investigation")
        self.assertEqual(d.suggested_verb, "puppetmaster_start_swarm")

    def test_edit_beats_bug_fix_without_hard_scope(self) -> None:
        from puppetmaster.invocation_gate import should_delegate

        d = should_delegate("repro first then fix the retry helper", env={})
        self.assertTrue(d.should_delegate)
        self.assertEqual(d.playbook, "bug-fix")
        self.assertEqual(d.suggested_verb, "puppetmaster_edit")


if __name__ == "__main__":
    unittest.main()
