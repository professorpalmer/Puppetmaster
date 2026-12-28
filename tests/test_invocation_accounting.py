"""Real worker dispatch/acceptance seams for the additive consumption ledger."""
from __future__ import annotations

import json
import os
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic_env  # noqa: F401

from puppetmaster.adapters import CliInvocation, CliWorkerAdapter, StreamedProcess
from puppetmaster.adapters.agentic import AgenticAdapter
from puppetmaster.invocation import execution_scope
from puppetmaster.models import Artifact, ArtifactType, Task, TaskStatus
from puppetmaster.providers import AssistantTurn, ProviderError
from puppetmaster.sqlite_store import SQLiteSwarmStore
from puppetmaster.store import SwarmStore
from puppetmaster.worker_runtime import WorkerRuntime


def verification(task, **usage):
    return Artifact(job_id=task.job_id, task_id=task.id,
                    type=ArtifactType.VERIFICATION, created_by="test",
                    confidence=1.0, evidence=["test:adapter"],
                    payload={"adapter": task.adapter, "check": "invocation",
                             "result": "passed", **usage})


class Adapter:
    def __init__(self, call):
        self.call = call

    def run(self, task, goal, worker_id):
        return self.call(task)


class CliAdapter(CliWorkerAdapter):
    name = "codex"

    def __init__(self, call):
        self.call = call

    def run(self, task, goal, worker_id):
        return self._run_cli_lifecycle(task, goal, worker_id)

    def _resolve_cli_executable(self, task):
        return "test", "test"

    def _prepare_cli_invocation(self, *args):
        return CliInvocation(command=["test"], sidecar_name="test")

    def _apply_pre_run_guards(self, *args):
        return None, {}

    def _invoke_cli(self, task, prepared, cwd, timeout_seconds):
        return self.call(task)

    def _finalize_cli_run(self, task, *args):
        # Deliberately overlap a raw usage source with legacy selected output.
        return [verification(task, tokens_in=0, tokens_out=0, tokens_estimated=False)]


class ProviderAdapter(AgenticAdapter):
    def run(self, task, goal, worker_id):
        turn = self._provider_call(provider="openai", model="test-model",
                                   messages=[], tools=None, extra={}, timeout=1,
                                   max_retries=1)
        return [verification(task, tokens_in=turn.usage.get("prompt_tokens", 0))]


class RuntimeAccountingContract:
    store_type = SwarmStore

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "state"
        self.store = self.store_type(self.root)
        self.store.init()
        self.job = self.store.create_job("invocation ledger runtime")
        self.task = Task(job_id=self.job.id, role="explore", instruction="inspect",
                         adapter="local", payload={"reuse_artifacts": False})
        self.store.save_task(self.task)
        self.runtime = WorkerRuntime(self.store, self.job.id, self.task.role, "worker",
                                     lease_seconds=30)

    def run_adapter(self, adapter):
        with mock.patch("puppetmaster.workers.get_adapter", return_value=adapter), \
                mock.patch("puppetmaster.adapters.git_snapshot", return_value={}):
            self.assertTrue(self.runtime.run_once())

    def records(self):
        reopened = self.store_type(self.root)
        return (reopened.list_attempts(self.job.id),
                reopened.list_usage_observations(self.job.id))

    def test_usage_persisted_before_acceptance_and_reopen(self):
        def invoke(task):
            attempts, observations = self.records()
            self.assertEqual(len(attempts), 1)
            self.assertEqual(observations, [])
            self.assertNotEqual(attempts[0].attempt_id, attempts[0].run_id)
            return [verification(task, tokens_in=7, tokens_out=3,
                                 real_cost_usd=0.125, cost_basis="api")]
        self.run_adapter(Adapter(invoke))
        attempts, observations = self.records()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(len(observations), 1)
        self.assertEqual((observations[0].tokens_in, observations[0].tokens_out), (7, 3))
        self.assertEqual(observations[0].cost_usd, 0.125)
        self.assertEqual(observations[0].cost_basis, "api")
        self.assertEqual(self.store.get_task_by_id(self.task.id).status, TaskStatus.COMPLETE)

    def test_failed_gate_keeps_usage(self):
        failed = SimpleNamespace(passed=False, artifacts=[], failed_reason="test")
        with mock.patch.object(self.runtime, "_evaluate_gates", return_value=failed):
            self.run_adapter(Adapter(lambda task: [verification(task, tokens_in=11)]))
        self.assertEqual(self.records()[1][0].tokens_in, 11)
        self.assertEqual(self.store.get_task_by_id(self.task.id).status, TaskStatus.FAILED)

    def test_lease_loss_before_artifact_save_keeps_usage(self):
        def invoke(task):
            self.runtime._lease_lost.set()
            return [verification(task, tokens_in=13)]
        self.run_adapter(Adapter(invoke))
        self.assertEqual(self.records()[1][0].tokens_in, 13)
        self.assertEqual(self.store.list_artifacts(self.job.id), [])

    def test_cli_finalizer_exception_keeps_raw_usage(self):
        event = {"usage": {"input_tokens": 12}}
        adapter = CliAdapter(lambda task: StreamedProcess(0, json.dumps(event), ""))
        with mock.patch.object(adapter, "_finalize_cli_run", side_effect=RuntimeError("finalize")):
            self.run_adapter(adapter)
        raw = next(o for o in self.records()[1] if o.observation_id == "stdout:0")
        self.assertEqual(raw.tokens_in, 12)
        outcome = next(o for o in self.records()[1] if o.observation_id == "process:exit")
        self.assertEqual((outcome.returncode, outcome.timed_out), (0, False))
        self.assertEqual(self.store.get_task_by_id(self.task.id).status, TaskStatus.FAILED)

    def test_provider_retry_keeps_unknown_and_raw_usage(self):
        returned = AssistantTurn(usage={"prompt_tokens": 0, "completion_tokens": 0},
                                 accounting_usage={"prompt_tokens": 19, "cost": 0})
        with mock.patch("puppetmaster.adapters.agentic.provider_chat", side_effect=[
                ProviderError("busy", reason="rate_limit", status=429), returned]), \
                mock.patch("puppetmaster.adapters.agentic.get_provider_circuit_breaker"), \
                mock.patch("puppetmaster.rate_limit_state.admit_or_raise"), \
                mock.patch("time.sleep"):
            self.run_adapter(ProviderAdapter())
        attempts, observations = self.records()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(len({a.run_id for a in attempts}), 1)
        self.assertEqual(len(observations), 2)
        measured = next(o for o in observations if o.tokens_in == 19)
        self.assertIsNone(measured.tokens_out)
        self.assertEqual(measured.cost_usd, 0)
        self.assertEqual(measured.cost_basis, "api")

    def test_plan_cli_cost_is_separate_from_api_equivalent(self):
        self.store.save_task(replace(self.task, payload={"billing": "plan"}))
        event = {"usage": {"input_tokens": 5}, "total_cost_usd": 0.4}
        self.run_adapter(CliAdapter(lambda task: StreamedProcess(0, json.dumps(event), "")))
        attempts, observations = self.records()
        self.assertEqual(len(attempts), 1)
        by_basis = {o.cost_basis: o for o in observations}
        self.assertEqual(by_basis["api_equivalent"].cost_usd, 0.4)
        self.assertEqual(by_basis["api_equivalent"].cost_state, "estimated")
        self.assertEqual(by_basis["plan_marginal"].cost_usd, 0)
        self.assertEqual(by_basis["plan_marginal"].cost_state, "measured")

    def test_session_cumulative_cost_is_not_this_attempts_cost(self):
        # A resumed Claude Code run reports the session's total_cost_usd to
        # date; its token usage is this invocation's own.
        self.store.save_task(replace(self.task, payload={"billing": "api"}))
        event = {"type": "result", "usage": {"input_tokens": 5, "output_tokens": 2}, "total_cost_usd": 0.4}
        self.run_adapter(CliAdapter(lambda task: StreamedProcess(
            0, json.dumps(event), "", session_cumulative_cost=True)))
        raw = next(o for o in self.records()[1] if o.observation_id == "stdout:0")
        self.assertEqual((raw.tokens_in, raw.tokens_out), (5, 2))
        self.assertIsNone(raw.cost_usd)
        self.assertEqual(raw.cost_state, "unknown")

    def test_provider_failover_uses_actual_billing(self):
        for provider, basis, cost in (("openai", "api", 0.25),
                                      ("opencode-go", "api_equivalent", 0.25),
                                      (" OpenCode-Go ", "api_equivalent", 0.25),
                                      ("openai-codex", "api", 0.25),
                                      (" OpenAI-Codex ", "api", 0.25),
                                      ("unknown-provider", "unknown", None)):
            for streaming in (False, True):
                self._check_provider_failover(provider, basis, cost, streaming)

    def _check_provider_failover(self, provider, basis, cost, streaming):
        canonical = provider.strip().lower()
        plan = basis == "api_equivalent"
        with self.subTest(provider=provider, streaming=streaming):
            task = replace(self.task, payload={
                "billing": "api" if plan else "plan", "stream_deltas": streaming,
                "provider_max_retries": 0,
                "failover_models": [{"provider": provider, "model": "backup"}],
            })
            returned = AssistantTurn(
                tool_calls=[{"id": "s1", "name": "submit_findings",
                             "arguments": {"artifacts": []}}],
                usage={"prompt_tokens": 2, "completion_tokens": 1},
                accounting_usage={"prompt_tokens": 2, "completion_tokens": 1,
                                  "cost": 0.25},
            )
            before = {a.attempt_id for a in self.records()[0]}
            with execution_scope(self.store, SimpleNamespace(id="failover-run"), task), \
                    mock.patch.object(AgenticAdapter, "_compose_delta_sink",
                                      return_value=(lambda *_: None) if streaming else None), \
                    mock.patch("puppetmaster.adapters.agentic." + (
                        "provider_chat_streaming" if streaming else "provider_chat"), side_effect=[
                        ProviderError("failed", reason="http_status:500", status=500), returned]) as call, \
                    mock.patch("puppetmaster.adapters.agentic.get_provider_circuit_breaker"), \
                    mock.patch("puppetmaster.rate_limit_state.admit_or_raise"):
                _, selected_provider, _ = AgenticAdapter()._run_loop_with_failover(
                    task=task, cwd=Path(self.tmp.name), prompt="inspect", tools=[],
                    implement=False, on_stop=None, worker_id="worker",
                    provider=" OpenCode-Go ", model="primary")
            self.assertEqual(selected_provider, provider)
            self.assertEqual(call.call_count, 2)
            attempts, observations = self.records()
            fresh = [a for a in attempts if a.attempt_id not in before]
            self.assertEqual(len(fresh), 2)
            backup = next(a for a in fresh if a.model == "backup")
            current = [o for o in observations if o.attempt_id == backup.attempt_id]
            priced = next(o for o in current if o.source == f"provider:{canonical}")
            self.assertEqual((priced.cost_basis, priced.cost_usd), (basis, cost))
            self.assertEqual(len(current), 2 if plan else 1)
            self.assertEqual(sum(o.cost_basis == "plan_marginal" for o in current),
                             int(plan))
            primary = next(a for a in fresh if a.model == "primary")
            failed = [o for o in observations if o.attempt_id == primary.attempt_id]
            self.assertEqual(len(failed), 2)
            unavailable = next(o for o in failed if o.cost_basis == "unknown")
            self.assertEqual(unavailable.source, "provider:opencode-go:usage_unavailable")
            self.assertEqual(unavailable.usage_state, "unknown")
            self.assertIsNone(unavailable.cost_usd)
            self.assertTrue(any(o.attempt_id == primary.attempt_id and
                                o.cost_basis == "plan_marginal" for o in observations))

    def test_write_failures_do_not_erase_accepted_result(self):
        for operation in ("record_attempt", "record_usage_observation"):
            if self.store.get_task_by_id(self.task.id).status == TaskStatus.COMPLETE:
                self.store.reset_subgraph(self.job.id, [self.task.id])
            with mock.patch.object(self.store, operation, side_effect=OSError("disk")), \
                    self.assertLogs("puppetmaster.invocation", level="WARNING"):
                self.run_adapter(Adapter(lambda task: [verification(task, tokens_in=4)]))
            self.assertEqual(self.store.get_task_by_id(self.task.id).status, TaskStatus.COMPLETE)
            self.assertTrue(self.store.list_artifacts(self.job.id))
        events = self.store.read_events_since(self.job.id, 0)
        self.assertTrue(any(e["event"] == "consumption.persistence_failed" for e in events))


class FileRuntimeAccountingTests(RuntimeAccountingContract, unittest.TestCase):
    pass


class SQLiteRuntimeAccountingTests(RuntimeAccountingContract, unittest.TestCase):
    store_type = SQLiteSwarmStore


if __name__ == "__main__":
    unittest.main()
