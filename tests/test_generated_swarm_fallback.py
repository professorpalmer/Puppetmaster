"""Generated auto-routed swarms must recover across a launch-lane adapter lock.

Issue #195: swarm_launch pins allowed_adapters to the launch adapter so the
initial route cannot silently hop (v1.20.6). Orchestrator fallback then
rebuilds signals from that same pin and rejects a funded agentic/openai
identity after billing_or_quota. The public path is a generated Codex swarm
task, not a hand-built payload that omits allowed_adapters.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster.model_registry import ModelSpec, registry_digest, save_registry
from puppetmaster.models import Artifact, ArtifactType, Task, TaskStatus
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.platform_billing import BillingStatus, _BILLING_CACHE
from puppetmaster.store import SwarmStore
from puppetmaster.swarm_launch import build_analysis_swarm_specs


def _persist_registry(root, models):
    path = Path(root) / "models.json"
    save_registry(models, path)
    return {
        "registry_path": str(path),
        "registry_digest": registry_digest(models),
    }


def _codex_openai_registry():
    return [
        ModelSpec(
            id="codex/gpt-5-5",
            adapter="codex",
            adapter_model_name="gpt-5.5",
            capability_score=90,
            billing="plan",
            tags=["codex"],
        ),
        ModelSpec(
            id="agentic/openai/gpt-5-6-sol",
            adapter="agentic",
            adapter_model_name="gpt-5.6-sol",
            capability_score=92,
            billing="api",
            tags=["agentic"],
            payload_defaults={"provider": "openai"},
        ),
    ]


def _billing(adapter, **_kwargs):
    if adapter == "agentic":
        return BillingStatus(
            adapter="agentic",
            billing="api",
            healthy=True,
            detail="openai ready",
            evidence=["openai"],
        )
    return BillingStatus(
        adapter=adapter,
        billing="unknown",
        healthy=False,
        detail="no",
        evidence=[],
    )


class GeneratedSwarmFallbackTests(TestCase):
    def setUp(self) -> None:
        _BILLING_CACHE.clear()

    def tearDown(self) -> None:
        _BILLING_CACHE.clear()

    def _failed_generated_task(self, tmp, *, adapter="codex", extra_payload=None):
        registry = _codex_openai_registry()
        if adapter == "cursor":
            registry = [
                ModelSpec(
                    id="cursor/grok-4-6",
                    adapter="cursor",
                    adapter_model_name="grok-4.6",
                    capability_score=90,
                    billing="plan",
                    tags=["cursor"],
                ),
                registry[1],
            ]
        specs = build_analysis_swarm_specs(
            "audit the repo",
            ["explore"],
            adapter=adapter,
            cwd=str(tmp),
            allowed_model_ids=[spec.id for spec in registry],
        )
        spec = specs[0]
        payload = dict(spec.payload)
        payload.update(_persist_registry(tmp, registry))
        if extra_payload:
            payload.update(extra_payload)
        store = SwarmStore(Path(tmp) / ".puppetmaster")
        job = store.create_job("generated swarm fallback")
        task = Task(
            job_id=job.id,
            role=spec.role,
            instruction=spec.instruction,
            adapter=spec.adapter,
            status=TaskStatus.FAILED,
            payload=payload,
        )
        store.save_task(task)
        store.save_artifact(
            Artifact(
                job_id=job.id,
                task_id=task.id,
                type=ArtifactType.VERIFICATION,
                created_by="w",
                payload={
                    "check": "x",
                    "result": "blocked",
                    "failure": "billing_or_quota",
                    "adapter": adapter,
                },
                confidence=0.5,
                evidence=["adapter:%s" % adapter],
            )
        )
        return store, job, task, spec

    def _reroute(self, store, job):
        orch = Orchestrator(store)
        with patch(
            "puppetmaster.platform_billing.detect_adapter_billing",
            side_effect=_billing,
        ), patch(
            "puppetmaster.platform_lock.is_adapter_enabled",
            return_value=True,
        ), patch(
            "puppetmaster.preflight.adapter_cli_present",
            return_value=True,
        ), patch(
            "puppetmaster.providers.available_providers",
            return_value={"openai"},
        ):
            return orch._reroute_recoverable_failures(job)

    def test_generated_codex_swarm_falls_back_to_funded_openai(self) -> None:
        with TemporaryDirectory() as tmp:
            store, job, task, spec = self._failed_generated_task(tmp)
            self.assertEqual(spec.payload.get("allowed_adapters"), ["codex"])
            self.assertEqual(spec.payload.get("adapter_lock"), "lane")
            self.assertTrue(spec.payload.get("auto_route"))
            rerouted = self._reroute(store, job)
            self.assertEqual(rerouted, 1)
            updated = store.get_task_by_id(task.id)
            self.assertEqual(updated.status, TaskStatus.QUEUED)
            self.assertEqual(updated.adapter, "agentic")
            self.assertEqual(
                updated.payload.get("router_model_id"),
                "agentic/openai/gpt-5-6-sol",
            )
            self.assertEqual(updated.payload.get("billing"), "api")
            self.assertEqual(updated.payload.get("allowed_adapters"), ["agentic"])
            self.assertEqual(updated.payload.get("adapter_lock"), "lane")
            fallbacks = [
                artifact
                for artifact in store.list_artifacts(job.id)
                if artifact.created_by == "router-fallback"
                and artifact.type == ArtifactType.ROUTING
            ]
            self.assertEqual(len(fallbacks), 1)
            body = fallbacks[0].payload
            self.assertEqual(body.get("model_id"), "agentic/openai/gpt-5-6-sol")
            self.assertEqual(body.get("adapter"), "agentic")
            self.assertEqual(body.get("billing"), "api")
            self.assertEqual(body.get("fallback_reason"), "billing_or_quota")
            self.assertEqual(body.get("fallback_from_adapter"), "codex")

    def test_hard_adapter_pin_still_blocks_fallback(self) -> None:
        with TemporaryDirectory() as tmp:
            store, job, task, spec = self._failed_generated_task(
                tmp,
                extra_payload={"adapter_lock": "hard"},
            )
            self.assertEqual(spec.payload.get("allowed_adapters"), ["codex"])
            rerouted = self._reroute(store, job)
            self.assertEqual(rerouted, 0)
            updated = store.get_task_by_id(task.id)
            self.assertEqual(updated.status, TaskStatus.FAILED)
            self.assertEqual(updated.adapter, "codex")
            self.assertFalse(
                any(
                    artifact.created_by == "router-fallback"
                    for artifact in store.list_artifacts(job.id)
                )
            )


def _agentic(name, provider, *, score=80, price=1.0):
    return ModelSpec(
        id=f"agentic/{name}", adapter="agentic", adapter_model_name=name, capability_score=score,
        billing="api", input_per_mtok_usd=price, output_per_mtok_usd=price, tags=["agentic"],
        payload_defaults={"provider": provider},
    )


class RefusedAgenticWorkerTests(TestCase):
    """A worker that may use only the models of the owner, on a computer with a Claude sign-in."""

    def setUp(self) -> None:
        _BILLING_CACHE.clear()
        self.addCleanup(_BILLING_CACHE.clear)

    def _reroute(self, registry, failure, *, attempts=0, change=None):
        """The model of the task after one fallback round, or None when it did not move."""
        claude = ModelSpec(id="claude-code/opus", adapter="claude-code", adapter_model_name="opus",
                           capability_score=100, billing="plan", tags=["claude-code"])
        with TemporaryDirectory() as tmp:
            bound = _persist_registry(tmp, [claude, *registry])
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("refused")
            first = registry[0]
            task = Task(job_id=job.id, role="implement", instruction="edit", adapter="agentic",
                        status=TaskStatus.FAILED, payload={
                            **bound, "auto_route": True, "model": first.adapter_model_name,
                            "router_model_id": first.id, "provider": first.payload_defaults["provider"],
                            "allowed_model_ids": [spec.id for spec in registry], "fallback_attempts": attempts})
            store.save_task(task)
            if attempts:
                store.save_artifact(Artifact(
                    job_id=job.id, task_id=task.id, type=ArtifactType.ROUTING, created_by="router-fallback",
                    payload={"fallback_attempt": attempts, "model_id": first.id, "adapter": "agentic",
                             "policy": "balanced"}, confidence=1.0, evidence=["x"]))
            store.save_artifact(Artifact(
                job_id=job.id, task_id=task.id, type=ArtifactType.VERIFICATION, created_by="w",
                payload={"check": "x", "result": "blocked", "failure": failure}, confidence=0.5, evidence=["x"]))
            if change:
                save_registry([claude, *change], Path(bound["registry_path"]))
            healthy = lambda adapter, **_k: BillingStatus(  # noqa: E731
                adapter=adapter, billing="plan", healthy=True, detail="", evidence=[])
            with patch("puppetmaster.platform_billing.detect_adapter_billing", side_effect=healthy), \
                    patch("puppetmaster.platform_lock.is_adapter_enabled", return_value=True), \
                    patch("puppetmaster.preflight.adapter_cli_present", return_value=True), \
                    patch("puppetmaster.providers.available_providers", return_value={"openai", "openrouter"}):
                Orchestrator(store)._reroute_recoverable_failures(job)
            moved = store.get_task_by_id(task.id)
            return moved.payload["router_model_id"] if moved.status == TaskStatus.QUEUED else None

    def test_a_funded_cli_that_is_not_allowed_does_not_end_the_search(self) -> None:
        self.assertEqual(self._reroute([_agentic("a", "openai"), _agentic("b", "openai")],
                                       "model_unavailable"), "agentic/b")

    def test_a_registry_that_changed_during_the_job_is_read_again(self) -> None:
        a, b = _agentic("a", "openai"), _agentic("b", "openai")
        self.assertEqual(self._reroute([a, b], "model_unavailable", change=[a, _agentic("b", "openai", price=9.0)]),
                         "agentic/b")

    def test_a_used_up_plan_moves_to_another_provider(self) -> None:
        self.assertEqual(self._reroute([_agentic("a", "openai"), _agentic("b", "openai", score=90),
                                        _agentic("c", "openrouter")], "billing_or_quota"), "agentic/c")

    def test_a_refusal_gets_more_tries_than_lost_work(self) -> None:
        models = [_agentic("a", "openai"), _agentic("b", "openai")]
        self.assertEqual(self._reroute(models, "model_unavailable", attempts=2), "agentic/b")
        self.assertIsNone(self._reroute(models, "rate_limit", attempts=2))


class StyleAndTieTests(TestCase):
    def test_the_output_style_does_not_change_the_route(self) -> None:
        from puppetmaster.workers import WorkerSpec

        spec = WorkerSpec(role="implement", instruction="Edit the page.", adapter="agentic",
                          payload={"prompt": "Edit the page."})
        with TemporaryDirectory() as folder:
            rules = Path(folder) / "style.md"
            rules.write_text("Audit security. " * 90, encoding="utf-8")
            # An empty text does not hide the file.
            by_file = {"PUPPETMASTER_OUTPUT_STYLE_TEXT": "", "PUPPETMASTER_OUTPUT_STYLE_FILE": str(rules)}
            self._same_route(spec, {"PUPPETMASTER_OUTPUT_STYLE": "ste"}, by_file)

    def _same_route(self, spec, *envs) -> None:
        from puppetmaster.router import classify_capability_needed, signals_from_worker_spec

        for env in envs:
            with self.subTest(env=env), TemporaryDirectory() as tmp, patch.dict(os.environ, env):
                styled = Orchestrator(SwarmStore(Path(tmp)))._with_output_style([spec])[0]
                self.assertNotEqual(styled.instruction, spec.instruction)
                self.assertEqual(classify_capability_needed(signals_from_worker_spec(styled)),
                                 classify_capability_needed(signals_from_worker_spec(spec)))

    def test_equal_models_below_the_need_give_the_cheaper_one(self) -> None:
        from puppetmaster.router import TaskSignals, route_task

        with patch("puppetmaster.providers.available_providers", return_value={"openai"}):
            decision = route_task(TaskSignals(instruction="x", role="implement", explicit_min_capability=95),
                                  [_agentic("dear", "openai", price=5.0), _agentic("cheap", "openai", price=0.1)])
        self.assertEqual(decision.model.id, "agentic/cheap")

    def test_a_429_that_names_the_usage_limit_is_a_used_up_plan(self) -> None:
        from puppetmaster.failure import classify_provider_failure

        body = '{"type":"error","error":{"type":"GoUsageLimitError","message":"Weekly usage limit reached"}}'
        self.assertEqual(classify_provider_failure("http_error", http_status=429, body=body), "billing_or_quota")
        self.assertEqual(classify_provider_failure("http_error", http_status=429, body="slow down"), "rate_limit")

    def test_the_payload_is_read_as_it_is_meant(self) -> None:
        from puppetmaster.router import signals_from_worker_spec
        from puppetmaster.workers import WorkerSpec

        spec = WorkerSpec(role="implement", instruction="x", adapter="agentic", payload={
            "allow_api_billing": "false", "injected_skills": [{"name": "n", "body": "b" * 9000}]})
        signals = signals_from_worker_spec(spec)
        self.assertFalse(signals.allow_api_billing)
        self.assertLess(signals.payload_size_chars, 100)

    def test_a_review_that_never_ran_is_no_reason_for_a_stronger_model(self) -> None:
        def gate(status):
            return Artifact(job_id="j", task_id=status, type=ArtifactType.GATE, created_by="g", confidence=1.0,
                            evidence=["x"], payload={"gate": "review", "kind": "review", "passed": False,
                                                     "review_status": status})

        gates = [gate("completed"), gate("unavailable")]
        self.assertEqual(Orchestrator._failed_review_task_ids(gates), {"completed"})
