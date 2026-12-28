"""Issue #138: gated community observations, separate from capability_score."""
from __future__ import annotations

import argparse
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401


def _spec(**kwargs):
    from puppetmaster.model_registry import ModelSpec

    defaults = dict(
        adapter="codex",
        billing="api",
        input_per_mtok_usd=1.0,
        output_per_mtok_usd=2.0,
        capability_score=80,
    )
    defaults.update(kwargs)
    if "adapter_model_name" not in defaults:
        defaults["adapter_model_name"] = defaults["id"].split("/", 1)[-1]
    return ModelSpec(**defaults)


def _obs(**kwargs):
    from puppetmaster.community_observations import CommunityObservation

    defaults = dict(
        registry_id="codex/gpt-5.6-sol-high",
        adapter="codex",
        role="implement",
        effort="high",
        provider="openai",
        track="worker",
        bank="strongorc-ranking-v1-2026-09-01",
        harness="0.6.0",
        pass_rate=0.70,
        ci_low=0.55,
        ci_high=0.82,
        sample_count=36,
        published="2026-09-08",
    )
    defaults.update(kwargs)
    return CommunityObservation(**defaults)


def _signal(**kwargs):
    from puppetmaster.router import TaskSignals

    defaults = dict(
        instruction="implement a feature",
        role="implement",
        explicit_min_capability=50,
        prefer_plan_billed=False,
    )
    defaults.update(kwargs)
    return TaskSignals(**defaults)


def _sol_high(**kwargs):
    defaults = dict(
        id="codex/gpt-5.6-sol-high",
        adapter_model_name="gpt-5.6-sol",
        capability_score=85,
        input_per_mtok_usd=5.0,
        output_per_mtok_usd=15.0,
        payload_defaults={"reasoning_effort": "high"},
    )
    defaults.update(kwargs)
    return _spec(**defaults)


def _luna_low(**kwargs):
    defaults = dict(
        id="codex/gpt-5.6-luna-low",
        adapter_model_name="gpt-5.6-luna",
        capability_score=80,
        input_per_mtok_usd=0.5,
        output_per_mtok_usd=1.0,
        payload_defaults={"reasoning_effort": "low"},
    )
    defaults.update(kwargs)
    return _spec(**defaults)


class ImportObservationTests(unittest.TestCase):

    def test_import_never_mutates_capability_or_cards(self) -> None:
        from puppetmaster.community_observations import import_observations
        from puppetmaster.model_registry import load_registry, save_registry

        spec = _sol_high(role_scorecards={"implement": {"capability": 90}})
        with TemporaryDirectory() as tmp:
            registry_path = Path(tmp) / "models.json"
            bundle = Path(tmp) / "bundle.json"
            store = Path(tmp) / "obs.json"
            save_registry([spec], registry_path)
            before = registry_path.read_text(encoding="utf-8")
            bundle.write_text(
                json.dumps(
                    {
                        "entries": [
                            {
                                "registry_id": spec.id,
                                "adapter": spec.adapter,
                                "role": "implement",
                                "effort": "high",
                                "provider": "openai",
                                "track": "worker",
                                "bank": "b",
                                "harness": "0.6.0",
                                "pass_rate": 0.9,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            import_observations(bundle, store, dry_run=False)
            self.assertEqual(registry_path.read_text(encoding="utf-8"), before)
            loaded = load_registry(registry_path)
            self.assertEqual(loaded[0].capability_score, spec.capability_score)
            self.assertEqual(loaded[0].role_scorecards, spec.role_scorecards)

    def test_cli_dry_run_writes_nothing(self) -> None:
        from puppetmaster.cli.commands_models import _run_models_import_observations
        from puppetmaster.community_observations import default_example_bundle_path

        with TemporaryDirectory() as tmp:
            store = Path(tmp) / "obs.json"
            args = argparse.Namespace(
                path=str(default_example_bundle_path()),
                store_path=str(store),
                dry_run=True,
            )
            rc = _run_models_import_observations(args)
            self.assertEqual(rc, 0)
            self.assertFalse(store.exists())

    def test_cli_incomplete_bundle_fails(self) -> None:
        from puppetmaster.cli.commands_models import _run_models_import_observations

        with TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bad.json"
            bundle.write_text(
                json.dumps({"entries": [{"registry_id": "x", "pass_rate": 0.1}]}),
                encoding="utf-8",
            )
            args = argparse.Namespace(
                path=str(bundle),
                store_path=str(Path(tmp) / "obs.json"),
                dry_run=True,
            )
            self.assertEqual(_run_models_import_observations(args), 1)


class CommunityGateRoutingTests(unittest.TestCase):

    def test_clear_delta_picks_sol_high(self) -> None:
        from puppetmaster.router import route_task

        sol = _sol_high()
        luna = _luna_low()
        observations = [
            _obs(
                registry_id=sol.id,
                adapter="codex",
                effort="high",
                pass_rate=0.70,
                ci_low=0.55,
                ci_high=0.82,
            ),
            _obs(
                registry_id=luna.id,
                adapter="codex",
                effort="high",
                pass_rate=0.40,
                ci_low=0.20,
                ci_high=0.48,
            ),
        ]
        decision = route_task(
            _signal(reasoning_effort="high"),
            [sol, luna],
            policy="cheap",
            community_observations=observations,
            role_preferences={},
        )
        self.assertEqual(decision.model.id, sol.id)
        self.assertEqual(decision.score_source, "community_observation")
        self.assertEqual(decision.effective_capability_score, sol.capability_score)
        payload = decision.to_artifact_payload()
        self.assertEqual(payload["score_source"], "community_observation")

    def test_soft_preference_orders_when_no_community_winner(self) -> None:
        from puppetmaster.role_preferences import RolePreference
        from puppetmaster.router import route_task

        sol = _sol_high()
        luna = _luna_low()
        decision = route_task(
            _signal(),
            [sol, luna],
            policy="cheap",
            community_observations=[],
            role_preferences={
                "implement": RolePreference(preferred=(sol.id,), mode="soft")
            },
        )
        self.assertEqual(decision.model.id, sol.id)
        self.assertEqual(decision.score_source, "preference")

    def test_strict_preference_fail_closed(self) -> None:
        from puppetmaster.role_preferences import RolePreference
        from puppetmaster.router import NoEligibleModelError, route_task

        luna = _luna_low()
        with self.assertRaises(NoEligibleModelError):
            route_task(
                _signal(),
                [luna],
                policy="cheap",
                community_observations=[],
                role_preferences={
                    "implement": RolePreference(
                        preferred=("codex/missing-model",),
                        mode="strict",
                    )
                },
            )


if __name__ == "__main__":
    unittest.main()
