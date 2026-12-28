"""Tests for the standalone direct-API agentic worker path.

Hermetic: no real network. Provider HTTP is stubbed at ``providers._post_json``
and the adapter's model turns are stubbed at ``agentic.provider_chat``, so the
whole stack (registry -> key-aware routing -> adapter tool loop -> artifacts)
is exercised without a key or a socket.
"""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from puppetmaster import providers
from puppetmaster.models import ArtifactType, Task


def _read_deltas(path: Path) -> list[dict]:
    """Read a complete NDJSON delta file the durable writer produced."""
    with open(path, "r", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


class AgenticReasoningEffortTests(unittest.TestCase):
    def _extra(
        self,
        provider: str,
        model: str = "test-model",
        **payload_overrides: object,
    ) -> dict:
        from puppetmaster.adapters.agentic import AgenticAdapter

        payload = {"provider": provider, "model": model, **payload_overrides}
        task = Task(
            job_id="reasoning-effort", role="implement", instruction="test",
            payload=payload,
        )
        return AgenticAdapter()._extra_params(task)

    def _openai_wire_body(self, provider: str, model: str, **payload: object) -> dict:
        captured: dict = {}

        def fake_post_json(url, *, headers, body, timeout):
            captured.update(url=url, body=body)
            if str(url).endswith("/responses"):
                return {
                    "status": "completed",
                    "output": [{
                        "type": "message",
                        "content": [{"type": "output_text", "text": "ok"}],
                    }],
                    "usage": {},
                }
            return {"choices": [{"message": {"content": "ok"}}], "usage": {}}

        extra = self._extra(provider, model=model, **payload)
        with mock.patch.object(providers, "_post_json", side_effect=fake_post_json):
            providers.provider_chat(
                provider=provider,
                model=model,
                messages=[{"role": "user", "content": "test"}],
                tools=[{"type": "function", "function": {"name": "submit_findings"}}],
                extra=extra,
                api_key="test-key",
            )
        return captured

    def test_direct_openai_gpt56_without_selected_effort_uses_swarm_default(self) -> None:
        for provider in ("openai", "openai-api"):
            for model in ("gpt-5.6", "gpt-5.6-luna", "gpt-5.6-sol", "gpt-5.6-terra"):
                with self.subTest(provider=provider, model=model):
                    captured = self._openai_wire_body(provider, model)
                    self.assertTrue(
                        str(captured["url"]).endswith("/responses"),
                        captured["url"],
                    )
                    self.assertEqual(
                        captured["body"]["reasoning"]["effort"], "medium"
                    )

    def test_direct_openai_gpt56_explicit_none_keeps_completions_fallback(self) -> None:
        captured = self._openai_wire_body(
            "openai-api", "gpt-5.6-luna", reasoning_effort="none",
        )
        self.assertEqual(captured["url"], "https://api.openai.com/v1/chat/completions")
        self.assertEqual(captured["body"]["reasoning_effort"], "none")

    def test_direct_openai_gpt56_empty_extra_still_uses_none_wire(self) -> None:
        captured: dict = {}

        def fake_post_json(url, *, headers, body, timeout):
            captured.update(url=url, body=body)
            return {"choices": [{"message": {"content": "ok"}}], "usage": {}}

        with mock.patch.object(providers, "_post_json", side_effect=fake_post_json):
            providers.provider_chat(
                provider="openai-api",
                model="gpt-5.6-luna",
                messages=[{"role": "user", "content": "test"}],
                tools=[{"type": "function", "function": {"name": "submit_findings"}}],
                extra={},
                api_key="test-key",
            )
        self.assertEqual(captured["url"], "https://api.openai.com/v1/chat/completions")
        self.assertEqual(captured["body"]["reasoning_effort"], "none")

    def test_direct_openai_gpt56_selected_effort_reaches_responses_with_tools(self) -> None:
        captured: dict = {}

        def fake_post_json(url, *, headers, body, timeout):
            captured.update(url=url, body=body)
            return {
                "status": "completed",
                "output": [{
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "submit_findings",
                    "arguments": '{"findings": []}',
                }],
                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
            }

        tools = [{"type": "function", "function": {"name": "submit_findings"}}]
        extra = self._extra(
            "openai-api", model="gpt-5.6-luna", reasoning_effort="max",
        )
        with mock.patch.object(providers, "_post_json", side_effect=fake_post_json):
            turn = providers.provider_chat(
                provider="openai-api",
                model="gpt-5.6-luna",
                messages=[{"role": "user", "content": "inspect"}],
                tools=tools,
                extra=extra,
                api_key="test-key",
            )

        self.assertEqual(captured["url"], "https://api.openai.com/v1/responses")
        self.assertEqual(captured["body"]["reasoning"], {"effort": "max", "summary": "auto"})
        self.assertEqual(captured["body"]["tools"][0]["name"], "submit_findings")
        self.assertEqual(turn.tool_calls[0]["name"], "submit_findings")

    def test_direct_openai_gpt56_selected_effort_streams_responses(self) -> None:
        tools = [{"type": "function", "function": {"name": "submit_findings"}}]
        extra = self._extra(
            "openai-api", model="gpt-5.6-luna", reasoning_effort="max",
        )
        expected = object()
        with mock.patch.object(
            providers, "_openai_responses_chat_stream", return_value=expected,
        ) as responses:
            turn = providers.provider_chat_streaming(
                provider="openai-api",
                model="gpt-5.6-luna",
                messages=[{"role": "user", "content": "inspect"}],
                tools=tools,
                extra=extra,
                api_key="test-key",
                on_delta=lambda _kind, _text: None,
            )

        self.assertIs(turn, expected)
        self.assertEqual(responses.call_args.kwargs["extra"]["reasoning_effort"], "max")
        self.assertEqual(responses.call_args.kwargs["tools"], tools)

    def test_direct_openai_older_gpt5_tool_requests_omit_reasoning(self) -> None:
        for provider in ("openai", "openai-api"):
            for model in ("gpt-5", "gpt-5.5"):
                with self.subTest(provider=provider, model=model):
                    self.assertEqual(
                        self._extra(provider, model=model)["reasoning_effort"],
                        "medium",
                    )
                    captured = self._openai_wire_body(
                        provider, model, reasoning_effort="high",
                    )
                    self.assertNotIn("reasoning_effort", captured["body"])

    def test_direct_openai_gpt56_prefixed_alias_uses_swarm_default(self) -> None:
        captured = self._openai_wire_body("openai-api", "openai/gpt-5.6")
        self.assertTrue(str(captured["url"]).endswith("/responses"), captured["url"])
        self.assertEqual(captured["body"]["reasoning"]["effort"], "medium")

    def test_other_openai_wire_provider_keeps_reasoning_effort(self) -> None:
        self.assertEqual(
            self._extra("openrouter", model="gpt-5.6-luna")["reasoning_effort"],
            "medium",
        )

    def test_openai_codex_responses_behavior_is_preserved(self) -> None:
        self.assertEqual(
            self._extra(
                "openai-codex", model="gpt-5.6-luna", reasoning_effort="high",
            )["reasoning_effort"],
            "high",
        )


class ProviderRegistryTests(unittest.TestCase):
    def test_available_providers_reflects_present_keys(self) -> None:
        env = {"ANTHROPIC_API_KEY": "sk-a", "GEMINI_API_KEY": "g"}
        available = providers.available_providers(env)
        self.assertIn("anthropic", available)
        self.assertIn("gemini", available)
        self.assertNotIn("openrouter", available)
        self.assertNotIn("groq", available)

    def test_api_key_precedence_first_set_wins(self) -> None:
        desc = providers.get_provider("gemini")
        self.assertEqual(providers.resolve_api_key(desc, {"GOOGLE_API_KEY": "goog"}), "goog")
        self.assertEqual(
            providers.resolve_api_key(desc, {"GEMINI_API_KEY": "gem", "GOOGLE_API_KEY": "goog"}),
            "gem",
        )

    def test_keyless_local_provider_needs_presence_env(self) -> None:
        ollama = providers.get_provider("ollama")
        self.assertFalse(providers.is_available(ollama, {}))
        self.assertTrue(providers.is_available(ollama, {"OLLAMA_HOST": "http://x:11434"}))

    def test_base_url_override(self) -> None:
        desc = providers.get_provider("openai")
        self.assertEqual(
            providers.resolve_base_url(desc, {"OPENAI_BASE_URL": "https://proxy/v1/"}),
            "https://proxy/v1",
        )

    def test_unknown_provider_is_none(self) -> None:
        self.assertIsNone(providers.get_provider("nope"))

    def test_disabled_providers_excluded_from_available_providers(self) -> None:
        env = {
            "ANTHROPIC_API_KEY": "sk-a",
            "GEMINI_API_KEY": "g",
            "PUPPETMASTER_DISABLED_PROVIDERS": "anthropic, gemini",
        }
        available = providers.available_providers(env)
        self.assertNotIn("anthropic", available)
        self.assertNotIn("gemini", available)

    def test_disabled_providers_unset_does_not_filter(self) -> None:
        env = {"ANTHROPIC_API_KEY": "sk-a"}
        available = providers.available_providers(env)
        self.assertIn("anthropic", available)

class AgenticCatalogReconciliationTests(unittest.TestCase):
    def test_reconcile_adds_opencode_go_specs_for_available_provider(self) -> None:
        from puppetmaster.model_registry import ModelSpec
        from puppetmaster.static_catalog import reconcile_agentic_catalog

        openrouter_only = [
            ModelSpec(
                id="agentic/deepseek-v4-flash",
                adapter="agentic",
                adapter_model_name="deepseek/deepseek-v4-flash",
                capability_score=72,
                billing="api",
                payload_defaults={"provider": "openrouter"},
            )
        ]
        with mock.patch(
            "puppetmaster.providers.available_providers",
            return_value={"opencode-go", "openrouter"},
        ):
            merged, report = reconcile_agentic_catalog(openrouter_only)

        self.assertEqual(report["action"], "merged")
        names = {spec.adapter_model_name for spec in merged if spec.adapter == "agentic"}
        self.assertIn("deepseek-v4-flash", names)
        self.assertIn("deepseek/deepseek-v4-flash", names)
        providers_by_name = {
            spec.adapter_model_name: (spec.payload_defaults or {}).get("provider")
            for spec in merged
            if spec.adapter == "agentic"
        }
        self.assertEqual(providers_by_name["deepseek-v4-flash"], "opencode-go")
        self.assertEqual(providers_by_name["deepseek/deepseek-v4-flash"], "openrouter")

    def test_reconcile_skips_when_no_provider_available(self) -> None:
        from puppetmaster.model_registry import ModelSpec
        from puppetmaster.static_catalog import reconcile_agentic_catalog

        registry = [
            ModelSpec(
                id="agentic/or",
                adapter="agentic",
                adapter_model_name="deepseek/deepseek-v4-flash",
                capability_score=72,
                billing="api",
                payload_defaults={"provider": "openrouter"},
            )
        ]
        with mock.patch("puppetmaster.providers.available_providers", return_value=set()):
            merged, report = reconcile_agentic_catalog(registry)

        self.assertEqual(merged, registry)
        self.assertEqual(report["action"], "skip")
        self.assertEqual(report["reason"], "no_provider_available")

    def test_reconcile_preserves_disabled_flags_and_other_adapters(self) -> None:
        from puppetmaster.model_registry import ModelSpec
        from puppetmaster.static_catalog import reconcile_agentic_catalog

        registry = [
            ModelSpec(
                id="cursor/composer",
                adapter="cursor",
                adapter_model_name="composer",
                capability_score=82,
                billing="plan",
            ),
            ModelSpec(
                id="agentic/claude-haiku-4-5",
                adapter="agentic",
                adapter_model_name="claude-haiku-4-5",
                capability_score=55,
                billing="api",
                enabled=False,
                payload_defaults={"provider": "anthropic"},
            ),
            ModelSpec(
                id="agentic/or-flash",
                adapter="agentic",
                adapter_model_name="deepseek/deepseek-v4-flash",
                capability_score=72,
                billing="api",
                payload_defaults={"provider": "openrouter"},
            ),
        ]
        with mock.patch(
            "puppetmaster.providers.available_providers",
            return_value={"anthropic", "openrouter", "opencode-go"},
        ):
            merged, report = reconcile_agentic_catalog(registry)

        self.assertEqual(report["action"], "merged")
        by_id = {spec.id: spec for spec in merged}
        self.assertEqual(by_id["cursor/composer"].adapter, "cursor")
        self.assertFalse(by_id["agentic/claude-haiku-4-5"].enabled)
        self.assertEqual(
            by_id["agentic/or-flash"].payload_defaults.get("provider"),
            "openrouter",
        )
        go_names = {
            spec.adapter_model_name
            for spec in merged
            if spec.adapter == "agentic"
            and (spec.payload_defaults or {}).get("provider") == "opencode-go"
        }
        self.assertIn("deepseek-v4-flash", go_names)

    def test_auto_route_merges_opencode_go_and_routes_deepseek(self) -> None:
        from puppetmaster.model_registry import ModelSpec, save_registry
        from puppetmaster.orchestrator import Orchestrator
        from puppetmaster.store import SwarmStore
        from puppetmaster.workers import WorkerSpec

        with tempfile.TemporaryDirectory() as tmp:
            registry_path = Path(tmp) / "models.json"
            save_registry(
                [
                    ModelSpec(
                        id="agentic/or-flash",
                        adapter="agentic",
                        adapter_model_name="deepseek/deepseek-v4-flash",
                        capability_score=72,
                        billing="api",
                        payload_defaults={"provider": "openrouter"},
                    )
                ],
                registry_path,
            )
            store = SwarmStore(Path(tmp) / ".puppetmaster")
            job = store.create_job("agentic auto-route")
            orchestrator = Orchestrator(store)
            spec = WorkerSpec(
                role="implement",
                instruction="fix a typo",
                adapter="agentic",
                payload={"auto_route": True, "allowed_adapters": ["agentic"]},
            )
            with mock.patch(
                "puppetmaster.model_registry.default_registry_path",
                return_value=registry_path,
            ), mock.patch(
                "puppetmaster.providers.available_providers",
                return_value={"opencode-go"},
            ), mock.patch(
                "puppetmaster.preflight.adapter_cli_present",
                return_value=True,
            ):
                routed, decisions = orchestrator._apply_auto_routing(job, [spec])

            events = [event["event"] for event in store.read_events(job.id)]
            self.assertIn("router.agentic_catalog_merged", events)
            self.assertEqual(routed[0].adapter, "agentic")
            self.assertEqual(routed[0].payload.get("provider"), "opencode-go")
            self.assertEqual(routed[0].payload.get("model"), "deepseek-v4-flash")
            self.assertEqual(decisions[0][1]["model_id"], "agentic/deepseek-v4-flash")

class ProviderErrorPolicyTests(unittest.TestCase):
    def test_errors_keep_raw_details_and_expose_canonical_failures(self) -> None:
        from puppetmaster.failure import (
            MALFORMED_RESPONSE,
            NOT_AUTHENTICATED,
            RATE_LIMIT,
            SERVER_ERROR,
        )

        cases = (
            ("http_status:429", 429, RATE_LIMIT, True),
            ("http_status:503", 503, SERVER_ERROR, True),
            ("http_status:401", 401, NOT_AUTHENTICATED, False),
            ("malformed_response", None, MALFORMED_RESPONSE, False),
        )
        for reason, status, expected_failure, expected_retryable in cases:
            with self.subTest(reason=reason):
                error = providers.ProviderError(
                    "provider failed",
                    reason=reason,
                    status=status,
                    body="raw response",
                )
                self.assertEqual(error.reason, reason)
                self.assertEqual(error.status, status)
                self.assertEqual(error.body, "raw response")
                self.assertEqual(error.failure, expected_failure)
                self.assertEqual(
                    providers.is_retryable_provider_error(error),
                    expected_retryable,
                )

    def test_canonical_categories_preserve_fallback_contract(self) -> None:
        from puppetmaster.failure import NOT_AUTHENTICATED, RATE_LIMIT, SERVER_ERROR
        from puppetmaster.workers import (
            RECOVERABLE_FAILURES,
            SAME_ADAPTER_MODEL_REROUTE,
        )

        self.assertIn(RATE_LIMIT, RECOVERABLE_FAILURES)
        self.assertIn(RATE_LIMIT, SAME_ADAPTER_MODEL_REROUTE)
        self.assertIn(NOT_AUTHENTICATED, RECOVERABLE_FAILURES)
        self.assertNotIn(NOT_AUTHENTICATED, SAME_ADAPTER_MODEL_REROUTE)
        self.assertNotIn(SERVER_ERROR, RECOVERABLE_FAILURES)
        self.assertNotIn(SERVER_ERROR, SAME_ADAPTER_MODEL_REROUTE)

    def test_openai_server_error_literal_preserved_for_observability(self) -> None:
        """Legacy ``openai_server_error`` stays on OpenAI artifacts; retry is canonical."""
        from puppetmaster.failure import (
            OPENAI_SERVER_ERROR,
            SERVER_ERROR,
            classify_openai_failure,
            classify_provider_failure,
            is_server_error_failure,
        )

        self.assertEqual(OPENAI_SERVER_ERROR, "openai_server_error")
        self.assertEqual(SERVER_ERROR, "server_error")
        self.assertNotEqual(OPENAI_SERVER_ERROR, SERVER_ERROR)

        # OpenAI adapter classification keeps the historical literal.
        self.assertEqual(classify_openai_failure("", 503), OPENAI_SERVER_ERROR)
        self.assertEqual(classify_openai_failure("", 500), "openai_server_error")

        # Direct-provider path stays on the canonical retry category.
        self.assertEqual(classify_provider_failure("http_status:503", 503), SERVER_ERROR)
        self.assertEqual(
            classify_provider_failure("openai_server_error", None), SERVER_ERROR
        )
        self.assertTrue(is_server_error_failure(OPENAI_SERVER_ERROR))
        self.assertTrue(is_server_error_failure(SERVER_ERROR))

        # Both literals remain retryable under provider policy.
        canonical = providers.ProviderError("503", reason="http_status:503", status=503)
        self.assertEqual(canonical.failure, SERVER_ERROR)
        self.assertTrue(providers.is_retryable_provider_error(canonical))
        legacy = providers.ProviderError("legacy", reason="openai_server_error")
        self.assertEqual(legacy.failure, SERVER_ERROR)
        self.assertTrue(providers.is_retryable_provider_error(legacy))
        # Even if failure were somehow the raw legacy string, retry policy matches.
        legacy.failure = OPENAI_SERVER_ERROR
        self.assertTrue(providers.is_retryable_provider_error(legacy))

class ProviderChatTests(unittest.TestCase):
    def test_openai_wire_normalizes_text_and_tools(self) -> None:
        canned = {
            "choices": [{
                "message": {
                    "content": "hi",
                    "tool_calls": [{
                        "id": "call_1",
                        "function": {"name": "read_file", "arguments": json.dumps({"path": "a.py"})},
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
        }
        with mock.patch.object(providers, "_post_json", return_value=canned):
            turn = providers.provider_chat(
                provider="openai", model="gpt-x", messages=[{"role": "user", "content": "go"}],
                api_key="k",
            )
        self.assertEqual(turn.text, "hi")
        self.assertEqual(len(turn.tool_calls), 1)
        self.assertEqual(turn.tool_calls[0]["name"], "read_file")
        self.assertEqual(turn.tool_calls[0]["arguments"], {"path": "a.py"})
        self.assertEqual(turn.usage["total_tokens"], 13)

    def test_anthropic_wire_normalizes_blocks(self) -> None:
        canned = {
            "content": [
                {"type": "text", "text": "analysis"},
                {"type": "tool_use", "id": "tu_1", "name": "edit_file", "input": {"path": "b.py"}},
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 20, "output_tokens": 8},
        }
        captured = {}

        def _capture(url, *, headers, body, timeout):
            captured["url"] = url
            captured["body"] = body
            return canned

        with mock.patch.object(providers, "_post_json", side_effect=_capture):
            turn = providers.provider_chat(
                provider="anthropic", model="claude", api_key="k",
                messages=[
                    {"role": "system", "content": "be terse"},
                    {"role": "user", "content": "go"},
                ],
                tools=[{"type": "function", "function": {"name": "edit_file", "description": "d", "parameters": {"type": "object"}}}],
            )
        self.assertTrue(captured["url"].endswith("/messages"))
        # Prompt-cache path wraps system as a text block with cache_control.
        system = captured["body"]["system"]
        if isinstance(system, list):
            self.assertEqual(system[0]["type"], "text")
            self.assertEqual(system[0]["text"], "be terse")
            self.assertEqual(
                system[0].get("cache_control"),
                {"type": "ephemeral", "ttl": "1h"},
            )
        else:
            self.assertEqual(system, "be terse")
        self.assertEqual(captured["body"]["tools"][0]["name"], "edit_file")
        self.assertEqual(turn.text, "analysis")
        self.assertEqual(turn.tool_calls[0]["name"], "edit_file")
        self.assertEqual(turn.usage["total_tokens"], 28)

    def test_http_error_becomes_provider_error(self) -> None:
        with mock.patch.object(
            providers, "_post_json",
            side_effect=providers.ProviderError("boom", reason="http_status:401", status=401),
        ):
            with self.assertRaises(providers.ProviderError) as ctx:
                providers.provider_chat(provider="openai", model="m", messages=[], api_key="k")
        self.assertEqual(ctx.exception.status, 401)

    def test_missing_key_for_keyed_provider_raises(self) -> None:
        with self.assertRaises(providers.ProviderError) as ctx:
            providers.provider_chat(
                provider="anthropic", model="m", messages=[], env={},
            )
        self.assertEqual(ctx.exception.reason, "not_authenticated")

class KeyAwareRoutingTests(unittest.TestCase):
    def _agentic_registry(self):
        from puppetmaster.static_catalog import curated_to_specs
        return curated_to_specs("agentic", "api", [])

    def test_router_drops_models_whose_provider_key_is_absent(self) -> None:
        from puppetmaster.router import TaskSignals, route_task

        signals = TaskSignals(
            role="agentic-implement",
            instruction="Fix a small typo in the docs",
            allowed_adapters={"agentic"},
        )
        with mock.patch("puppetmaster.providers.available_providers", return_value={"anthropic"}):
            decision = route_task(signals, self._agentic_registry(), policy="balanced")
        self.assertEqual(decision.model.adapter, "agentic")
        self.assertEqual(decision.model.payload_defaults["provider"], "anthropic")

    def test_router_errors_when_no_provider_key_available(self) -> None:
        from puppetmaster.router import NoEligibleModelError, TaskSignals, route_task

        signals = TaskSignals(
            role="agentic-implement",
            instruction="Fix a small typo",
            allowed_adapters={"agentic"},
        )
        with mock.patch("puppetmaster.providers.available_providers", return_value=set()):
            with self.assertRaises(NoEligibleModelError):
                route_task(signals, self._agentic_registry(), policy="balanced")

    def test_agentic_analyze_role_routes_under_platform_lock(self) -> None:
        # Regression pin: under an agentic-only platform lock, an analyze role
        # routes to an agentic model (cheap by design -- the native submit-tool
        # channel makes even a cheap model reliably structured).
        from puppetmaster.router import TaskSignals, route_task

        signals = TaskSignals(
            role="review",
            instruction="review this repository for risks and produce findings",
            allowed_adapters={"agentic"},
        )
        with mock.patch(
            "puppetmaster.providers.available_providers",
            return_value={"gemini", "anthropic", "openai"},
        ):
            decision = route_task(signals, self._agentic_registry(), policy="balanced")
        self.assertEqual(decision.model.adapter, "agentic")

    def test_min_capability_escalates_agentic_route(self) -> None:
        # The documented escape hatch: min_capability lifts the pick to a
        # higher-capability agentic model without a blanket floor bump.
        from puppetmaster.router import TaskSignals, route_task

        base = TaskSignals(role="review", instruction="review this repo",
                           allowed_adapters={"agentic"})
        pinned = TaskSignals(role="review", instruction="review this repo",
                             allowed_adapters={"agentic"}, explicit_min_capability=95)
        with mock.patch(
            "puppetmaster.providers.available_providers",
            return_value={"gemini", "anthropic", "openai"},
        ):
            low = route_task(base, self._agentic_registry(), policy="balanced")
            high = route_task(pinned, self._agentic_registry(), policy="balanced")
        self.assertGreaterEqual(high.model.capability_score, low.model.capability_score)

class ContextCompressionTests(unittest.TestCase):
    def test_compress_history_elides_old_tool_output_keeps_recent(self) -> None:
        from puppetmaster.adapters._context_budget import compress_history, estimate_message_tokens

        big = "x" * 5000
        messages = [{"role": "user", "content": "system prompt"}]
        for i in range(6):
            messages.append({
                "role": "assistant", "content": "",
                "tool_calls": [{"id": f"c{i}", "type": "function",
                                "function": {"name": "read_file", "arguments": "{}"}}],
            })
            messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": big})

        before = estimate_message_tokens(messages)
        out, changed = compress_history(messages, budget_tokens=before // 2, keep_recent=2)

        self.assertTrue(changed)
        self.assertLessEqual(estimate_message_tokens(out), before)
        # The most recent tool output is preserved verbatim; an old one is elided.
        self.assertEqual(out[-1]["content"], big)
        self.assertTrue(
            any(
                "compacted" in (m.get("content") or "") or "elided" in (m.get("content") or "")
                for m in out
            )
        )
        # Structure intact: still one tool message per assistant tool_call.
        self.assertEqual(sum(1 for m in out if m.get("role") == "tool"), 6)

    def test_compress_history_noop_under_budget(self) -> None:
        from puppetmaster.adapters._context_budget import compress_history

        messages = [{"role": "user", "content": "hi"}, {"role": "tool", "tool_call_id": "c0", "content": "small"}]
        out, changed = compress_history(messages, budget_tokens=10_000)
        self.assertFalse(changed)
        self.assertEqual(out[-1]["content"], "small")

class ProviderKeyPoolTests(unittest.TestCase):
    def test_provider_key_pool_unions_and_numbers(self) -> None:
        from puppetmaster.providers import provider_key_pool

        env = {"GEMINI_API_KEY": "a", "GEMINI_API_KEY_2": "c", "GOOGLE_API_KEY": "b"}
        pool = provider_key_pool("gemini", env=env)
        # base var + its numbered sibling first, then the next descriptor var.
        self.assertEqual(pool, ["a", "c", "b"])

    def test_provider_key_pool_dedupes_and_empty_for_keyless(self) -> None:
        from puppetmaster.providers import provider_key_pool

        env = {"OPENAI_API_KEY": "dup", "OPENAI_API_KEY_2": "dup"}
        self.assertEqual(provider_key_pool("openai", env=env), ["dup"])
        self.assertEqual(provider_key_pool("ollama", env={}), [])

class ProviderStreamingTests(unittest.TestCase):
    def test_openai_streaming_assembles_text_and_usage(self) -> None:
        from puppetmaster import providers

        lines = [
            b'data: {"choices":[{"delta":{"content":"Hel"}}]}\n',
            b'data: {"choices":[{"delta":{"content":"lo"}}]}\n',
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
            b'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}\n',
            b'data: [DONE]\n',
        ]

        class FakeResp:
            def __iter__(self):
                return iter(lines)

            def close(self):
                pass

        got = []
        with mock.patch.object(providers, "_open_stream", return_value=FakeResp()):
            turn = providers.provider_chat_streaming(
                provider="openai", model="m", messages=[], api_key="k",
                on_delta=lambda kind, text: got.append((kind, text)),
            )
        self.assertEqual(turn.text, "Hello")
        self.assertEqual(turn.finish_reason, "stop")
        self.assertEqual(turn.usage["total_tokens"], 5)
        self.assertEqual(got, [("text", "Hel"), ("text", "lo")])

    def test_openai_streaming_assembles_tool_call_arguments(self) -> None:
        from puppetmaster import providers

        lines = [
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"t1","function":{"name":"submit_findings","arguments":"{\\"artifacts\\""}}]}}]}\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":":[]}"}}]}}]}\n',
            b'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n',
            b'data: [DONE]\n',
        ]

        class FakeResp:
            def __iter__(self):
                return iter(lines)

            def close(self):
                pass

        with mock.patch.object(providers, "_open_stream", return_value=FakeResp()):
            turn = providers.provider_chat_streaming(
                provider="openai", model="m", messages=[], api_key="k",
            )
        self.assertEqual(len(turn.tool_calls), 1)
        self.assertEqual(turn.tool_calls[0]["name"], "submit_findings")
        self.assertEqual(turn.tool_calls[0]["arguments"], {"artifacts": []})

class AgenticToolTests(unittest.TestCase):
    def setUp(self) -> None:
        from puppetmaster.adapters.agentic import AgenticAdapter
        self.adapter = AgenticAdapter()
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = Path(self.tmp.name)
        (self.cwd / "a.py").write_text("line1\nline2\nSECRET_MATCH\n", encoding="utf-8")
        (self.cwd / "sub").mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_read_file_and_confinement(self) -> None:
        out = self.adapter._execute_tool("read_file", {"path": "a.py"}, self.cwd, False, _task())
        self.assertIn("line1", out)
        escaped = self.adapter._execute_tool("read_file", {"path": "../../etc/hosts"}, self.cwd, False, _task())
        self.assertIn("escapes the workspace", escaped)

    def test_read_file_allows_payload_extra_read_roots(self) -> None:
        extra = Path(self.tmp.name + "_extra")
        extra.mkdir()
        target = extra / "note.md"
        target.write_text("VISITOR_KIT\n", encoding="utf-8")
        task = _task({"extra_read_roots": [str(extra)]})
        out = self.adapter._execute_tool(
            "read_file", {"path": str(target)}, self.cwd, False, task,
        )
        self.assertIn("VISITOR_KIT", out)
        listing = self.adapter._execute_tool(
            "list_dir", {"path": str(extra)}, self.cwd, False, task,
        )
        self.assertIn("note.md", listing)
        wrote = self.adapter._execute_tool(
            "write_file",
            {"path": str(extra / "hack.txt"), "content": "nope"},
            self.cwd,
            True,
            task,
        )
        self.assertIn("escapes the workspace", wrote)
        self.assertFalse((extra / "hack.txt").exists())

    def test_read_file_allows_env_extra_read_roots(self) -> None:
        extra = Path(self.tmp.name + "_env_extra")
        extra.mkdir()
        (extra / "env.md").write_text("ENV_ROOT\n", encoding="utf-8")
        with mock.patch.dict(
            os.environ,
            {"PUPPETMASTER_EXTRA_READ_ROOTS": str(extra)},
            clear=False,
        ):
            out = self.adapter._execute_tool(
                "read_file",
                {"path": str(extra / "env.md")},
                self.cwd,
                False,
                _task(),
            )
        self.assertIn("ENV_ROOT", out)

    def test_read_offload_self_blob_and_refusal(self) -> None:
        """Agentic read_offload serves only self-created confined offload blobs."""
        from puppetmaster.tool_offload import mark_offload_blob

        state = tempfile.TemporaryDirectory()
        try:
            state_dir = Path(state.name)
            offload_dir = state_dir / "tool_offload"
            offload_dir.mkdir(parents=True)
            blob = offload_dir / "agent-blob.txt"
            blob.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
            mark_offload_blob(blob)
            planted = offload_dir / "planted.txt"
            planted.write_text("secret-planted\n", encoding="utf-8")
            with mock.patch(
                "puppetmaster.adapters.agentic._resolve_sidecar_state_dir",
                return_value=state_dir,
            ):
                ok = self.adapter._execute_tool(
                    "read_offload",
                    {"path": str(blob.resolve()), "start_line": 1, "limit": 2},
                    self.cwd,
                    False,
                    _task(),
                )
                self.assertEqual(ok, "alpha\nbeta")
                refused_planted = self.adapter._execute_tool(
                    "read_offload",
                    {"path": "planted.txt"},
                    self.cwd,
                    False,
                    _task(),
                )
                self.assertTrue(refused_planted.startswith("error:"), refused_planted)
                self.assertIn("self-created", refused_planted.lower())
                self.assertNotIn("secret-planted", refused_planted)
                foreign = self.adapter._execute_tool(
                    "read_offload",
                    {"path": str((self.cwd / "a.py").resolve())},
                    self.cwd,
                    False,
                    _task(),
                )
                self.assertTrue(foreign.startswith("error:"), foreign)
                traversed = self.adapter._execute_tool(
                    "read_offload",
                    {"path": "../a.py"},
                    self.cwd,
                    False,
                    _task(),
                )
                self.assertTrue(traversed.startswith("error:"), traversed)
            schema = self.adapter._tool_schema(implement=False, task=_task(), graph_on=False)
            names = [t["function"]["name"] for t in schema]
            self.assertIn("read_offload", names)
        finally:
            state.cleanup()

    def test_read_file_hashline_tagged(self) -> None:
        out = self.adapter._execute_tool("read_file", {"path": "a.py"}, self.cwd, False, _task())
        self.assertRegex(out, r"^\[a\.py#[0-9A-F]{4}\]")
        self.assertIn("1:line1", out)
        self.assertIn("2:line2", out)

    def test_apply_hashline_tool(self) -> None:
        read_out = self.adapter._execute_tool("read_file", {"path": "a.py"}, self.cwd, True, _task())
        import re
        m = re.match(r"\[a\.py#([0-9A-F]{4})\]", read_out)
        self.assertIsNotNone(m)
        tag = m.group(1)
        patch = f"[a.py#{tag}]\nSWAP 1.=1:\n+LINE_ONE\n"
        out = self.adapter._execute_tool(
            "apply_hashline", {"patch": patch}, self.cwd, True, _task(),
        )
        self.assertTrue(out.startswith("ok:"), out)
        self.assertTrue((self.cwd / "a.py").read_text(encoding="utf-8").startswith("LINE_ONE"))

    def test_apply_hashline_stale_rejected(self) -> None:
        self.adapter._execute_tool("read_file", {"path": "a.py"}, self.cwd, True, _task())
        out = self.adapter._execute_tool(
            "apply_hashline",
            {"patch": "[a.py#FFFF]\nDEL 1\n"},
            self.cwd, True, _task(),
        )
        self.assertIn("error:", out)
        self.assertIn("line1", (self.cwd / "a.py").read_text(encoding="utf-8"))

    def test_search_code(self) -> None:
        out = self.adapter._execute_tool("search_code", {"query": "SECRET_MATCH"}, self.cwd, False, _task())
        self.assertIn("a.py:3", out)

    def test_edit_file_uniqueness_guard(self) -> None:
        (self.cwd / "dup.py").write_text("x\nx\n", encoding="utf-8")
        out = self.adapter._execute_tool(
            "edit_file", {"path": "dup.py", "old_string": "x", "new_string": "y"},
            self.cwd, True, _task(),
        )
        self.assertIn("not unique", out)

    def test_write_and_edit_apply(self) -> None:
        self.adapter._execute_tool(
            "write_file", {"path": "sub/new.py", "content": "hello"}, self.cwd, True, _task()
        )
        self.assertEqual((self.cwd / "sub" / "new.py").read_text(), "hello")
        self.adapter._execute_tool(
            "edit_file", {"path": "sub/new.py", "old_string": "hello", "new_string": "world"},
            self.cwd, True, _task(),
        )
        self.assertEqual((self.cwd / "sub" / "new.py").read_text(), "world")

    def test_write_tool_unavailable_in_analyze_mode(self) -> None:
        out = self.adapter._execute_tool(
            "write_file", {"path": "x", "content": "y"}, self.cwd, False, _task()
        )
        self.assertIn("not available", out)

    def test_edit_file_replace_all(self) -> None:
        (self.cwd / "dup.py").write_text("x\nx\n", encoding="utf-8")
        out = self.adapter._execute_tool(
            "edit_file",
            {"path": "dup.py", "old_string": "x", "new_string": "y", "replace_all": True},
            self.cwd, True, _task(),
        )
        self.assertIn("2 replacements", out)
        self.assertEqual((self.cwd / "dup.py").read_text(), "y\ny\n")

    def test_edit_file_expected_tag_match(self) -> None:
        from puppetmaster.hashline import content_tag

        text = (self.cwd / "a.py").read_text(encoding="utf-8")
        tag = content_tag(text)
        out = self.adapter._execute_tool(
            "edit_file",
            {
                "path": "a.py",
                "old_string": "line1",
                "new_string": "LINE1",
                "expected_tag": tag.lower(),
            },
            self.cwd,
            True,
            _task(),
        )
        self.assertTrue(out.startswith("edited "), out)
        self.assertTrue(
            (self.cwd / "a.py").read_text(encoding="utf-8").startswith("LINE1")
        )

    def test_edit_file_expected_tag_stale_refuses(self) -> None:
        original = (self.cwd / "a.py").read_text(encoding="utf-8")
        out = self.adapter._execute_tool(
            "edit_file",
            {
                "path": "a.py",
                "old_string": "line1",
                "new_string": "LINE1",
                "expected_tag": "FFFF",
            },
            self.cwd,
            True,
            _task(),
        )
        self.assertIn("error:", out)
        self.assertIn("StaleTagError", out)
        self.assertIn("stale expected_tag", out)
        self.assertEqual((self.cwd / "a.py").read_text(encoding="utf-8"), original)

    def test_edit_file_absent_expected_tag_backward_compat(self) -> None:
        out = self.adapter._execute_tool(
            "edit_file",
            {"path": "a.py", "old_string": "line1", "new_string": "LINE1"},
            self.cwd,
            True,
            _task(),
        )
        self.assertTrue(out.startswith("edited "), out)
        self.assertTrue(
            (self.cwd / "a.py").read_text(encoding="utf-8").startswith("LINE1")
        )

    def test_edit_file_expected_tag_normalization_consistency(self) -> None:
        from puppetmaster.hashline import content_tag

        (self.cwd / "crlf.py").write_bytes(b"alpha\r\nbeta\r\n")
        tag = content_tag("alpha\nbeta\n")
        out = self.adapter._execute_tool(
            "edit_file",
            {
                "path": "crlf.py",
                "old_string": "alpha",
                "new_string": "ALPHA",
                "expected_tag": tag,
            },
            self.cwd,
            True,
            _task(),
        )
        self.assertTrue(out.startswith("edited "), out)
        self.assertIn("ALPHA", (self.cwd / "crlf.py").read_text(encoding="utf-8"))

    def test_edit_file_schema_exposes_expected_tag(self) -> None:
        schema = self.adapter._tool_schema(
            implement=True, task=_task(), graph_on=False
        )
        by_name = {t["function"]["name"]: t["function"] for t in schema}
        self.assertIn("edit_file", by_name)
        edit = by_name["edit_file"]
        props = edit["parameters"]["properties"]
        self.assertIn("expected_tag", props)
        self.assertNotIn("expected_tag", edit["parameters"]["required"])
        self.assertIn("expected_tag", edit["description"])
        self.assertIn("expected_tag", by_name["read_file"]["description"])
        self.assertNotIn("expected_tag", by_name["write_file"]["parameters"]["properties"])

    def test_delete_file(self) -> None:
        (self.cwd / "gone.py").write_text("bye", encoding="utf-8")
        out = self.adapter._execute_tool(
            "delete_file", {"path": "gone.py"}, self.cwd, True, _task()
        )
        self.assertIn("deleted", out)
        self.assertFalse((self.cwd / "gone.py").exists())

    def test_delete_file_unavailable_in_analyze_mode(self) -> None:
        (self.cwd / "keep.py").write_text("stay", encoding="utf-8")
        out = self.adapter._execute_tool(
            "delete_file", {"path": "keep.py"}, self.cwd, False, _task()
        )
        self.assertIn("not available", out)
        self.assertTrue((self.cwd / "keep.py").exists())

    def test_run_terminal_refuses_destructive_command(self) -> None:
        out = self.adapter._execute_tool(
            "run_terminal", {"command": "rm -rf /"}, self.cwd, True,
            _task(payload={"allow_terminal": True}),
        )
        self.assertIn("destructive", out)

    def test_run_terminal_allows_benign_command(self) -> None:
        out = self.adapter._execute_tool(
            "run_terminal", {"command": "echo hello"}, self.cwd, True,
            _task(payload={"allow_terminal": True}),
        )
        self.assertIn("hello", out)

    def test_analyze_schema_includes_readonly_git_terminal(self) -> None:
        schema = self.adapter._tool_schema(
            implement=False, task=_task(), graph_on=False
        )
        names = [t["function"]["name"] for t in schema]
        self.assertIn("run_terminal", names)
        desc = next(
            t["function"]["description"]
            for t in schema
            if t["function"]["name"] == "run_terminal"
        )
        self.assertIn("read-only git", desc.lower())

    def test_analyze_run_terminal_allows_git_show(self) -> None:
        import subprocess

        subprocess.run(
            ["git", "init"], cwd=self.cwd, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "config", "user.email", "t@example.com"],
            cwd=self.cwd, check=True, capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "t"],
            cwd=self.cwd, check=True, capture_output=True,
        )
        (self.cwd / "a.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "a.py"], cwd=self.cwd, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", "init"],
            cwd=self.cwd, check=True, capture_output=True,
        )
        out = self.adapter._execute_tool(
            "run_terminal",
            {"command": "git show HEAD:a.py"},
            self.cwd,
            False,
            _task(),
        )
        self.assertIn("exit=0", out)
        self.assertIn("x = 1", out)

    def test_analyze_run_terminal_refuses_non_git(self) -> None:
        out = self.adapter._execute_tool(
            "run_terminal",
            {"command": "echo hello"},
            self.cwd,
            False,
            _task(),
        )
        self.assertIn("read-only git", out.lower())

    def test_analyze_run_terminal_refuses_mutating_git(self) -> None:
        out = self.adapter._execute_tool(
            "run_terminal",
            {"command": "git checkout -b evil"},
            self.cwd,
            False,
            _task(),
        )
        self.assertIn("read-only git", out.lower())

    def test_binary_write_refused(self) -> None:
        out = self.adapter._execute_tool(
            "write_file", {"path": "b.bin", "content": "a\x00b"}, self.cwd, True, _task()
        )
        self.assertIn("NUL", out)
        self.assertFalse((self.cwd / "b.bin").exists())

class AgenticLoopTests(unittest.TestCase):
    def test_analyze_loop_feeds_tool_results_then_parses_artifacts(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        (cwd / "calc.py").write_text("def add(a,b): return a-b\n", encoding="utf-8")

        turns = [
            AssistantTurn(text="", tool_calls=[{"id": "c1", "name": "read_file", "arguments": {"path": "calc.py"}}], usage={"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}),
            AssistantTurn(
                text=json.dumps({"artifacts": [{"type": "finding", "summary": "add subtracts", "confidence": 0.9, "evidence": ["calc.py"]}]}),
                tool_calls=[], usage={"prompt_tokens": 7, "completion_tokens": 4, "total_tokens": 11},
            ),
        ]
        seen_messages = []

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            seen_messages.append(list(messages))
            return turns[len(seen_messages) - 1]

        task = Task(
            job_id="j", role="explore", instruction="check calc",
            payload={"cwd": str(cwd), "provider": "anthropic", "model": "claude-haiku-4-5", "disable_codegraph": True},
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        # Second call must include the tool result for read_file with the file body.
        second = seen_messages[1]
        tool_msgs = [m for m in second if m.get("role") == "tool"]
        self.assertTrue(any("def add" in m["content"] for m in tool_msgs))

        types = [a.type for a in arts]
        self.assertIn(ArtifactType.VERIFICATION, types)
        self.assertIn(ArtifactType.FINDING, types)
        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "passed")
        self.assertEqual(verif.payload["turns"], 2)

    def test_cancel_stops_loop_before_next_turn(self) -> None:
        from puppetmaster import cancellation
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        job_id = "job-cancel-test"
        self.addCleanup(cancellation.clear_cancel, job_id)
        calls = {"n": 0}

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            calls["n"] += 1
            # Cancel lands after the first turn; the loop must not call again.
            cancellation.request_cancel(job_id)
            return AssistantTurn(
                text="",
                tool_calls=[{"id": "c1", "name": "list_dir", "arguments": {"path": "."}}],
                usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            )

        task = Task(
            job_id=job_id, role="explore", instruction="x",
            payload={"cwd": tmp.name, "provider": "anthropic", "model": "m", "disable_codegraph": True},
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            with self.assertRaises(cancellation.JobCancelled) as stopped:
                self.adapter().run(task, task.instruction, "w1")

        self.assertEqual(calls["n"], 1)
        partial = stopped.exception.partial
        self.assertEqual((partial["stop_reason"], partial["turns"], partial["tokens_in"]), ("cancelled", 1, 1))
        self.assertTrue(partial["usage_known"], "no call was cut")

    def test_cancelled_delta_sink_aborts_stream(self) -> None:
        from puppetmaster import cancellation

        job_id = "job-stream-cancel"
        self.addCleanup(cancellation.clear_cancel, job_id)
        self.assertFalse(cancellation.is_cancelled(job_id))
        cancellation.request_cancel(job_id)
        self.assertTrue(cancellation.is_cancelled(job_id))
        cancellation.clear_cancel(job_id)
        self.assertFalse(cancellation.is_cancelled(job_id))

    def test_provider_error_yields_failed_verification(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import ProviderError

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        task = Task(
            job_id="j", role="explore", instruction="x",
            payload={
                "cwd": tmp.name,
                "provider": "anthropic",
                "model": "m",
                "disable_codegraph": True,
                "stream_deltas": False,
            },
        )
        with mock.patch.object(
            agentic, "provider_chat",
            side_effect=ProviderError("401", reason="http_status:401", status=401, body="bad key"),
        ):
            arts = self.adapter().run(task, task.instruction, "w1")
        # A 401 yields the failed verification PLUS a loud, dedicated auth-failure
        # RISK so a dead/revoked key is diagnosable at a glance (not laundered into
        # a generic "no structured findings" degrade).
        self.assertEqual(len(arts), 2)
        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "failed")
        risk = next(a for a in arts if a.type == ArtifactType.RISK)
        self.assertEqual(risk.payload["failure"], "auth_failed:401")
        self.assertEqual(risk.payload["provider"], "anthropic")
        self.assertIn("AUTH FAILURE", risk.payload["risk"])
        self.assertIn("ANTHROPIC_API_KEY", risk.payload["mitigation"])

    def test_preflight_not_authenticated_yields_auth_risk(self) -> None:
        # A missing/blank key raises ProviderError(reason="not_authenticated")
        # with status None (no HTTP call). The auth-failure RISK must still fire.
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import ProviderError

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        task = Task(
            job_id="j", role="explore", instruction="x",
            payload={
                "cwd": tmp.name,
                "provider": "openai",
                "model": "m",
                "disable_codegraph": True,
                # Keep the hermetic provider_chat stub on the non-streaming path
                # even when a host state dir would otherwise enable durable deltas.
                "stream_deltas": False,
            },
        )
        with mock.patch.object(
            agentic, "provider_chat",
            side_effect=ProviderError("no key", reason="not_authenticated"),
        ):
            arts = self.adapter().run(task, task.instruction, "w1")
        risk = next(a for a in arts if a.type == ArtifactType.RISK)
        self.assertEqual(risk.payload["failure"], "auth_failed:401")
        self.assertIn("OPENAI_API_KEY", risk.payload["mitigation"])

    def test_canonical_forbidden_without_status_yields_auth_risk(self) -> None:
        # classify_provider_failure maps http_status:403 -> "forbidden". When the
        # numeric status is absent, the auth RISK must still fire as 403.
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import ProviderError

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        task = Task(
            job_id="j", role="explore", instruction="x",
            payload={
                "cwd": tmp.name,
                "provider": "openai",
                "model": "m",
                "disable_codegraph": True,
                "stream_deltas": False,
            },
        )
        err = ProviderError(
            "HTTP 403", reason="http_status:403", status=None, body="forbidden"
        )
        self.assertEqual(err.failure, "forbidden")
        self.assertIsNone(err.status)
        with mock.patch.object(agentic, "provider_chat", side_effect=err):
            arts = self.adapter().run(task, task.instruction, "w1")
        risk = next(a for a in arts if a.type == ArtifactType.RISK)
        self.assertEqual(risk.payload["failure"], "auth_failed:403")
        self.assertIn("AUTH FAILURE", risk.payload["risk"])
        self.assertIn("OPENAI_API_KEY", risk.payload["mitigation"])

    def test_analyze_json_only_retry_recovers_a_prose_run(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)

        turns = [
            AssistantTurn(text="Here is a prose answer, not JSON.", tool_calls=[],
                          usage={"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}),
            AssistantTurn(
                text=json.dumps({"artifacts": [{"type": "finding", "claim": "x", "confidence": 0.8, "evidence": ["a.py"]}]}),
                tool_calls=[], usage={"prompt_tokens": 6, "completion_tokens": 3, "total_tokens": 9},
            ),
        ]
        seen = []

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            seen.append(list(messages))
            return turns[len(seen) - 1]

        task = Task(
            job_id="j", role="explore", instruction="analyze",
            payload={"cwd": str(cwd), "provider": "anthropic", "model": "m", "disable_codegraph": True},
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        # The second call must carry the JSON-only retry directive.
        self.assertTrue(any("single JSON object" in str(m) for m in seen[1]))
        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "passed")
        self.assertIn("retry:recovered", verif.evidence)
        self.assertIn(ArtifactType.FINDING, [a.type for a in arts])

    def _progress_run(self, names, **payload):
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        cwd = _git_repo(self)
        seen = []

        def fake_chat(*, messages, **kwargs):
            seen.append(list(messages))
            name = names[min(len(seen) - 1, len(names) - 1)]
            args = {"path": "progress.txt", "content": "implemented\n"}
            if name == "edit_file":
                args = {"path": "missing.txt", "old_string": "x", "new_string": "y"}
            return AssistantTurn(text="", tool_calls=[
                {"id": str(len(seen)), "name": name, "arguments": args}
            ], usage={"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6})

        task = Task(job_id="j", role="build", instruction="implement a thing",
                    payload={"cwd": str(cwd), "provider": "anthropic", "model": "m",
                             "mode": "implement", "disable_codegraph": True,
                             "max_turns": 20, "edit_progress_max_turns": 2,
                             **payload})
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")
        verification = next(a.payload for a in arts if a.type == ArtifactType.VERIFICATION)
        return verification, seen, arts, cwd

    def test_edit_progress_stops_exploration_with_one_recovery(self):
        from puppetmaster.adapters.agentic import _EDIT_PROGRESS_NUDGE
        v, seen, _, _ = self._progress_run(["list_dir"])
        self.assertEqual(len(seen), 3)
        self.assertEqual(sum(m.get("content") == _EDIT_PROGRESS_NUDGE
                             for m in seen[-1]), 1)
        self.assertEqual(v["stop_reason"], "edit_progress_exhausted")
        self.assertEqual(v["turns"], 3)
        self.assertEqual(v["total_tool_calls"], 3)
        self.assertEqual(v["mutating_tool_attempts"], 0)
        self.assertEqual(v["mutating_tool_successes"], 0)
        self.assertEqual(v["last_tool_names"], ["list_dir"] * 3)
        self.assertEqual((v["tokens_in"], v["tokens_out"], v["tokens_total"]), (12, 6, 18))
        self.assertTrue(v["progress_governor_fired"])

    def test_edit_progress_failed_mutation_does_not_disable_guard(self):
        v, seen, _, _ = self._progress_run(["edit_file"])
        self.assertEqual(len(seen), 3)
        self.assertEqual(v["mutating_tool_attempts"], 3)
        self.assertEqual(v["mutating_tool_successes"], 0)
        self.assertEqual(v["stop_reason"], "edit_progress_exhausted")

    def test_edit_progress_recovery_mutation_continues_and_keeps_patch(self):
        v, seen, arts, cwd = self._progress_run(
            ["list_dir", "list_dir", "write_file", "list_dir"], max_turns=6)
        self.assertEqual(len(seen), 6)
        self.assertEqual(v["stop_reason"], "max_turns")
        self.assertEqual(v["mutating_tool_successes"], 1)
        self.assertTrue(v["progress_governor_fired"])
        self.assertTrue(any(a.type == ArtifactType.PATCH for a in arts))
        self.assertEqual((cwd / "progress.txt").read_text(), "implemented\n")

    def test_edit_progress_early_mutation_disables_guard(self):
        v, seen, _, _ = self._progress_run(["write_file", "list_dir"], max_turns=15)
        self.assertEqual(len(seen), 15)
        self.assertFalse(v["progress_governor_fired"])
        self.assertEqual(len(v["last_tool_names"]), 12)

    def test_edit_progress_token_limit(self):
        v, seen, _, _ = self._progress_run(
            ["list_dir"], edit_progress_max_turns=15, edit_progress_max_tokens=6)
        self.assertEqual(len(seen), 2)
        self.assertEqual(v["stop_reason"], "edit_progress_exhausted")

    def test_edit_progress_analysis_is_exempt(self):
        v, seen, _, _ = self._progress_run(
            ["list_dir"], mode="analyze", max_turns=5)
        self.assertGreaterEqual(len(seen), 5)
        self.assertFalse(v["progress_governor_fired"])
        self.assertNotEqual(v["stop_reason"], "edit_progress_exhausted")

    def test_implement_noop_is_degraded_and_nudged(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        cwd = _git_repo(self)
        turns = [
            AssistantTurn(text="I would change foo.py.", tool_calls=[],
                          usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}),
            AssistantTurn(text="Still just describing, no edits.", tool_calls=[],
                          usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}),
        ]
        seen = []

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            seen.append(list(messages))
            return turns[min(len(seen) - 1, len(turns) - 1)]

        task = Task(
            job_id="j", role="build", instruction="implement a thing",
            payload={"cwd": str(cwd), "provider": "anthropic", "model": "m",
                     "mode": "implement", "disable_codegraph": True},
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "degraded")
        self.assertIn("nudge:applied", verif.evidence)
        self.assertTrue(any(a.type == ArtifactType.RISK for a in arts))
        # The nudge message must have been injected on the second turn.
        self.assertTrue(any("without changing any files" in str(m) for m in seen[1]))

    def test_implement_writes_file_passes_and_emits_patch(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        cwd = _git_repo(self)
        turns = [
            AssistantTurn(
                text="", tool_calls=[{"id": "c1", "name": "write_file",
                                      "arguments": {"path": "new.py", "content": "print('hi')\n"}}],
                usage={"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
            ),
            AssistantTurn(text="Added new.py with a hello print.", tool_calls=[],
                          usage={"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7}),
        ]
        seen = []

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            seen.append(1)
            return turns[len(seen) - 1]

        task = Task(
            job_id="j", role="build", instruction="add new.py",
            payload={"cwd": str(cwd), "provider": "anthropic", "model": "m",
                     "mode": "implement", "disable_codegraph": True},
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "passed")
        self.assertTrue(verif.payload["has_work"])
        self.assertTrue(any(a.type == ArtifactType.PATCH for a in arts))
        self.assertTrue((cwd / "new.py").exists())

    def test_analyze_submit_findings_tool_produces_artifacts(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)

        turns = [
            AssistantTurn(
                text="",
                tool_calls=[{"id": "s1", "name": "submit_findings", "arguments": {
                    "artifacts": [{"type": "finding", "claim": "x calls y",
                                   "evidence": ["a.py"], "confidence": 0.8}]}}],
                usage={"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            ),
        ]
        seen = []

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            seen.append(1)
            return turns[len(seen) - 1]

        task = Task(
            job_id="j", role="explore", instruction="analyze",
            payload={"cwd": str(cwd), "provider": "anthropic", "model": "m", "disable_codegraph": True},
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "passed")
        self.assertEqual(verif.payload["stop_reason"], "submitted")
        self.assertIn("submit:tool", verif.evidence)
        self.assertIn(ArtifactType.FINDING, [a.type for a in arts])

    def test_analyze_submit_findings_carries_acceptance_criteria_to_verification(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        turns = [
            AssistantTurn(
                text="",
                tool_calls=[{"id": "s1", "name": "submit_findings", "arguments": {
                    "artifacts": [{"type": "finding", "claim": "model id present",
                                   "evidence": ["routing.py"], "confidence": 0.8}],
                    "acceptance_criteria": [
                        {
                            "criterion": "ROUTING exposes model_id",
                            "status": "passed",
                            "evidence": "routing.py:12 model_id field",
                        },
                        {
                            "criterion": "adapter_model_name is present",
                            "status": "unknown",
                        },
                    ],
                }}],
                usage={"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            ),
        ]
        seen = []

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            seen.append(1)
            return turns[len(seen) - 1]

        task = Task(
            job_id="j", role="explore",
            instruction="check\n\nAcceptance criteria:\n- ROUTING exposes model_id\n- adapter_model_name is present\n",
            payload={
                "cwd": str(cwd),
                "provider": "anthropic",
                "model": "m",
                "disable_codegraph": True,
                "acceptance_criteria": [
                    "ROUTING exposes model_id",
                    "adapter_model_name is present",
                ],
            },
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        rows = verif.payload["acceptance_criteria"]
        self.assertEqual(rows[0]["criterion"], "ROUTING exposes model_id")
        self.assertEqual(rows[0]["status"], "passed")
        self.assertIn("routing.py:12", rows[0]["evidence"])
        self.assertEqual(rows[1]["criterion"], "adapter_model_name is present")
        self.assertEqual(rows[1]["status"], "unknown")
        self.assertEqual(rows[1]["evidence"], "not_reported")

    def test_analyze_foreign_criteria_do_not_false_green_verification(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        turns = [
            AssistantTurn(
                text="",
                tool_calls=[{"id": "s1", "name": "submit_findings", "arguments": {
                    "artifacts": [],
                    "acceptance_criteria": [
                        {
                            "criterion": "not on the task checklist",
                            "status": "passed",
                            "evidence": "fake.py:1",
                        }
                    ],
                }}],
                usage={"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5},
            ),
        ]
        seen = []

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            seen.append(1)
            return turns[len(seen) - 1]

        task = Task(
            job_id="j", role="explore",
            instruction="check\n\nAcceptance criteria:\n- real criterion\n",
            payload={
                "cwd": str(cwd),
                "provider": "anthropic",
                "model": "m",
                "disable_codegraph": True,
                "acceptance_criteria": ["real criterion"],
            },
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        rows = verif.payload["acceptance_criteria"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["criterion"], "real criterion")
        self.assertEqual(rows[0]["status"], "unknown")
        self.assertEqual(rows[0]["evidence"], "not_reported")
        self.assertEqual(verif.payload["result"], "passed")

    def test_analyze_empty_submission_is_clean_pass_not_degraded(self) -> None:
        # An explicit empty submission ("I found nothing") is an honest pass, not
        # a degrade -- this is the core false-degrade fix.
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        turns = [
            AssistantTurn(
                text="",
                tool_calls=[{"id": "s1", "name": "submit_findings", "arguments": {"artifacts": []}}],
                usage={"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5},
            ),
        ]
        seen = []

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            seen.append(1)
            return turns[len(seen) - 1]

        task = Task(
            job_id="j", role="explore", instruction="analyze",
            payload={"cwd": str(cwd), "provider": "anthropic", "model": "m", "disable_codegraph": True},
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "passed")
        self.assertIsNone(verif.payload["failure"])
        self.assertIn("submit:tool", verif.evidence)
        self.assertFalse(any(a.type == ArtifactType.RISK for a in arts))
        self.assertFalse(any(a.type == ArtifactType.FINDING for a in arts))

    def test_analyze_unstructured_prose_degrades_after_retry(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        turns = [
            AssistantTurn(text="Just prose.", tool_calls=[], finish_reason="stop",
                          usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}),
            AssistantTurn(text="Still prose after the retry.", tool_calls=[], finish_reason="stop",
                          usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}),
        ]
        seen = []

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            seen.append(1)
            return turns[min(len(seen) - 1, len(turns) - 1)]

        task = Task(
            job_id="j", role="explore", instruction="analyze",
            payload={"cwd": str(cwd), "provider": "anthropic", "model": "m", "disable_codegraph": True},
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "degraded")
        self.assertEqual(verif.payload["failure"], "empty_or_unstructured_agentic_result")
        self.assertIn("retry:exhausted", verif.evidence)
        self.assertTrue(any(a.type == ArtifactType.RISK for a in arts))
        # Short reasoning/prose crumbs must not be promoted into findings.
        self.assertFalse(any(a.type == ArtifactType.FINDING for a in arts))
        self.assertNotIn("promote:unstructured", verif.evidence)

    def test_analyze_promotes_labeled_unstructured_final_text(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn
        from puppetmaster.quality import assess_run_quality

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        labeled = (
            "FINDING: Shared state in puppetmaster/workers.py:88 races under "
            "concurrent dispatch without a lock.\n"
            "RISK: Lost updates can drop completed worker receipts.\n"
            "DECISION: Prefer an asyncio.Lock around the receipt write path."
        )

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            return AssistantTurn(
                text=labeled,
                tool_calls=[],
                finish_reason="stop",
                usage={"prompt_tokens": 8, "completion_tokens": 40, "total_tokens": 48},
            )

        task = Task(
            job_id="j", role="explore", instruction="audit concurrency",
            payload={
                "cwd": str(cwd), "provider": "anthropic", "model": "m",
                "disable_codegraph": True, "analyze_retry": False,
            },
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "degraded")
        self.assertEqual(verif.payload["failure"], "empty_or_unstructured_agentic_result")
        self.assertIn("promote:unstructured", verif.evidence)
        findings = [a for a in arts if a.type == ArtifactType.FINDING]
        risks = [
            a for a in arts
            if a.type == ArtifactType.RISK
            and "result:empty-or-unstructured" not in (a.evidence or [])
        ]
        decisions = [a for a in arts if a.type == ArtifactType.DECISION]
        self.assertEqual(len(findings), 1)
        self.assertIn("workers.py:88", findings[0].payload["claim"])
        self.assertEqual(len(risks), 1)
        self.assertEqual(len(decisions), 1)
        self.assertEqual(assess_run_quality(arts)["quality"], "ok")

    def test_analyze_promotes_file_cited_prose_as_finding(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        prose = (
            "The receipt writer in puppetmaster/store.py:210 drops reused "
            "fingerprints when mtime is unchanged, so follow-up swarms re-run "
            "identical explore work instead of reusing memory."
        )

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            return AssistantTurn(
                text=prose,
                tool_calls=[],
                finish_reason="stop",
                usage={"prompt_tokens": 6, "completion_tokens": 30, "total_tokens": 36},
            )

        task = Task(
            job_id="j", role="explore", instruction="find reuse bugs",
            payload={
                "cwd": str(cwd), "provider": "anthropic", "model": "m",
                "disable_codegraph": True, "analyze_retry": False,
            },
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "degraded")
        findings = [a for a in arts if a.type == ArtifactType.FINDING]
        self.assertEqual(len(findings), 1)
        self.assertTrue(
            any("store.py:210" in e for e in (findings[0].evidence or [])),
            findings[0].evidence,
        )

    def test_analyze_empty_and_reasoning_only_do_not_promote(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)

        cases = [
            "",
            "Let me think about how to approach this problem carefully.",
            "find reuse bugs",  # goal/instruction echo
        ]
        for final_text in cases:
            with self.subTest(final_text=final_text):
                def fake_chat(*, provider, model, messages, tools, extra, timeout,
                              _text=final_text):
                    return AssistantTurn(
                        text=_text,
                        tool_calls=[],
                        finish_reason="stop",
                        usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
                    )

                task = Task(
                    job_id="j", role="explore", instruction="find reuse bugs",
                    payload={
                        "cwd": str(cwd), "provider": "anthropic", "model": "m",
                        "disable_codegraph": True, "analyze_retry": False,
                    },
                )
                with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
                    arts = self.adapter().run(task, task.instruction, "w1")
                verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
                self.assertEqual(verif.payload["result"], "degraded")
                self.assertFalse(any(a.type == ArtifactType.FINDING for a in arts))
                self.assertFalse(any(a.type == ArtifactType.DECISION for a in arts))
                self.assertNotIn("promote:unstructured", verif.evidence)

    def test_analyze_schema_always_registers_submit_findings(self) -> None:
        from puppetmaster.adapters.agentic import model_is_tool_less

        task = Task(
            job_id="j", role="explore", instruction="analyze",
            payload={"provider": "openrouter", "model": "deepseek/deepseek-v4-pro"},
        )
        schema = self.adapter()._tool_schema(implement=False, task=task, graph_on=False)
        names = [t["function"]["name"] for t in schema]
        self.assertIn("submit_findings", names)
        self.assertEqual(names[-1], "submit_findings")
        self.assertFalse(model_is_tool_less("openrouter", "deepseek/deepseek-v4-pro", task=task))
        self.assertFalse(
            model_is_tool_less("openrouter", "meta/muse-spark-1.1", task=task)
        )

        tool_less = Task(
            job_id="j", role="explore", instruction="analyze",
            payload={"provider": "openai", "model": "o1-pro", "tool_less": True},
        )
        self.assertTrue(model_is_tool_less("openai", "o1-pro", task=tool_less))

    def test_analyze_max_turns_last_chance_forces_submit_for_non_muse(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        seen_extra = []

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            seen_extra.append(dict(extra))
            if len(seen_extra) <= 2:
                # Burn max_turns with tool calls that never submit.
                return AssistantTurn(
                    text="",
                    tool_calls=[{
                        "id": f"r{len(seen_extra)}",
                        "name": "list_dir",
                        "arguments": {"path": "."},
                    }],
                    usage={"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
                )
            return AssistantTurn(
                text="",
                tool_calls=[{
                    "id": "s1",
                    "name": "submit_findings",
                    "arguments": {
                        "artifacts": [{
                            "type": "finding",
                            "claim": "last chance",
                            "evidence": ["a.py"],
                            "confidence": 0.7,
                        }],
                    },
                }],
                usage={"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
            )

        task = Task(
            job_id="j", role="explore", instruction="analyze",
            payload={
                "cwd": str(cwd), "provider": "anthropic", "model": "claude-sonnet",
                "disable_codegraph": True, "max_turns": 2, "analyze_retry": False,
            },
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        self.assertGreaterEqual(len(seen_extra), 3)
        self.assertEqual(seen_extra[2].get("force_tool"), "submit_findings")
        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "passed")
        self.assertIn("submit:forced_max_turns", verif.evidence)
        self.assertTrue(any(a.type == ArtifactType.FINDING for a in arts))

    def test_analyze_retry_forces_submit_tool(self) -> None:
        # After the structure retry, the next turn must FORCE the submit tool via
        # tool_choice so a compliant model can't wander back into prose.
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        turns = [
            AssistantTurn(text="prose, no structure", tool_calls=[], finish_reason="stop",
                          usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}),
            AssistantTurn(
                text="",
                tool_calls=[{"id": "s1", "name": "submit_findings", "arguments": {
                    "artifacts": [{"type": "finding", "claim": "recovered", "evidence": ["a.py"], "confidence": 0.7}]}}],
                usage={"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
            ),
        ]
        seen_extra = []

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            seen_extra.append(extra)
            return turns[len(seen_extra) - 1]

        task = Task(
            job_id="j", role="explore", instruction="analyze",
            payload={"cwd": str(cwd), "provider": "anthropic", "model": "m", "disable_codegraph": True},
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        self.assertIsNone(seen_extra[0].get("force_tool"))
        self.assertEqual(seen_extra[1].get("force_tool"), "submit_findings")
        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "passed")
        self.assertIn("retry:recovered", verif.evidence)
        self.assertIn("submit:tool", verif.evidence)

    def test_provider_call_retries_transient_then_succeeds(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn, ProviderError

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        calls = {"n": 0}

        def flaky(*, provider, model, messages, tools, extra, timeout):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ProviderError("timed out", reason="timeout")
            return AssistantTurn(
                text="",
                tool_calls=[{"id": "s1", "name": "submit_findings", "arguments": {"artifacts": []}}],
                usage={"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
            )

        task = Task(
            job_id="j", role="explore", instruction="analyze",
            payload={
                "cwd": str(cwd), "provider": "anthropic", "model": "m",
                "disable_codegraph": True, "stream_deltas": False,
            },
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=flaky), \
                mock.patch("time.sleep", lambda *_: None):
            arts = self.adapter().run(task, task.instruction, "w1")

        self.assertEqual(calls["n"], 2)  # one transient failure, one success
        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "passed")

    def test_provider_call_retries_server_error_then_succeeds(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn, ProviderError

        calls = {"n": 0}

        def flaky(*, provider, model, messages, tools, extra, timeout):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ProviderError(
                    "unavailable",
                    reason="http_status:503",
                    status=503,
                )
            return AssistantTurn(text="recovered")

        with mock.patch.object(agentic, "provider_chat", side_effect=flaky), \
                mock.patch("time.sleep", lambda *_: None):
            turn = self.adapter()._provider_call(
                provider="anthropic",
                model="m",
                messages=[],
                tools=None,
                extra={},
                timeout=30,
                max_retries=1,
            )

        self.assertEqual(calls["n"], 2)
        self.assertEqual(turn.text, "recovered")

    def test_provider_call_does_not_retry_terminal_auth_error(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import ProviderError

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        calls = {"n": 0}

        def auth_fail(*, provider, model, messages, tools, extra, timeout):
            calls["n"] += 1
            raise ProviderError("401", reason="http_status:401", status=401, body="bad key")

        task = Task(
            job_id="j", role="explore", instruction="analyze",
            payload={
                "cwd": str(cwd), "provider": "anthropic", "model": "m",
                "disable_codegraph": True, "stream_deltas": False,
            },
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=auth_fail), \
                mock.patch("time.sleep", lambda *_: None):
            arts = self.adapter().run(task, task.instruction, "w1")

        self.assertEqual(calls["n"], 1)  # terminal: no retry
        self.assertEqual(arts[0].payload["result"], "failed")
        self.assertEqual(arts[0].payload["failure"], "not_authenticated")
        self.assertEqual(arts[0].payload["provider_reason"], "http_status:401")

    def test_provider_call_does_not_retry_malformed_response(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import ProviderError

        calls = {"n": 0}

        def malformed(*, provider, model, messages, tools, extra, timeout):
            calls["n"] += 1
            raise ProviderError(
                "malformed response",
                reason="malformed_response",
                body="<html>",
            )

        with mock.patch.object(agentic, "provider_chat", side_effect=malformed), \
                mock.patch("time.sleep", lambda *_: None):
            with self.assertRaises(ProviderError) as raised:
                self.adapter()._provider_call(
                    provider="anthropic",
                    model="m",
                    messages=[],
                    tools=None,
                    extra={},
                    timeout=30,
                    max_retries=2,
                )

        self.assertEqual(calls["n"], 1)
        self.assertEqual(raised.exception.body, "<html>")

    def test_implement_submit_report_records_report_and_patches(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        cwd = _git_repo(self)
        turns = [
            AssistantTurn(
                text="", tool_calls=[{"id": "c1", "name": "write_file",
                                      "arguments": {"path": "new.py", "content": "print('hi')\n"}}],
                usage={"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
            ),
            AssistantTurn(
                text="", tool_calls=[{"id": "r1", "name": "submit_report", "arguments": {
                    "summary": "Added new.py", "files_changed": ["new.py"],
                    "verification": "ran python new.py"}}],
                usage={"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7},
            ),
        ]
        seen = []

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            seen.append(1)
            return turns[len(seen) - 1]

        task = Task(
            job_id="j", role="build", instruction="add new.py",
            payload={"cwd": str(cwd), "provider": "anthropic", "model": "m",
                     "mode": "implement", "disable_codegraph": True},
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "passed")
        self.assertEqual(verif.payload["stop_reason"], "submitted")
        self.assertTrue(verif.payload["has_work"])
        self.assertTrue(any(a.type == ArtifactType.PATCH for a in arts))
        self.assertTrue(
            any(a.type == ArtifactType.FINDING and "Added new.py" in str(a.payload) for a in arts)
        )

    def test_credential_rotation_on_rate_limit(self) -> None:
        import os
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn, ProviderError

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        used_keys = []

        def flaky(*, provider, model, messages, tools, extra, timeout, api_key=None):
            used_keys.append(api_key)
            # First attempt (api_key=None) uses provider_chat's own resolution of
            # the throttled primary key; the rotation passes the explicit second.
            if api_key is None:
                raise ProviderError("429", reason="http_status:429", status=429)
            return AssistantTurn(
                text="",
                tool_calls=[{"id": "s1", "name": "submit_findings", "arguments": {"artifacts": []}}],
                usage={"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
            )

        task = Task(
            job_id="j", role="explore", instruction="analyze",
            payload={"cwd": str(cwd), "provider": "anthropic", "model": "m", "disable_codegraph": True},
        )
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "k1", "ANTHROPIC_API_KEY_2": "k2"}, clear=False), \
                mock.patch.object(agentic, "provider_chat", side_effect=flaky):
            arts = self.adapter().run(task, task.instruction, "w1")

        self.assertEqual(used_keys, [None, "k2"])  # rotated to the explicit second key
        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "passed")

    def test_model_failover_on_terminal_error(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn, ProviderError

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        calls = []

        def by_model(*, provider, model, messages, tools, extra, timeout, api_key=None):
            calls.append((provider, model))
            if model == "primary":
                raise ProviderError("500", reason="http_status:500", status=500)
            return AssistantTurn(
                text="",
                tool_calls=[{"id": "s1", "name": "submit_findings", "arguments": {"artifacts": []}}],
                usage={"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
            )

        task = Task(
            job_id="j", role="explore", instruction="analyze",
            payload={"cwd": str(cwd), "provider": "anthropic", "model": "primary",
                     "disable_codegraph": True, "provider_max_retries": 0,
                     "failover_models": [{"provider": "openai", "model": "backup"}]},
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=by_model), \
                mock.patch("time.sleep", lambda *_: None):
            arts = self.adapter().run(task, task.instruction, "w1")

        self.assertEqual(calls[-1], ("openai", "backup"))
        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "passed")
        self.assertIn("failover:used", verif.evidence)

    def test_streaming_sink_receives_deltas(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.adapters._delta_bus import register_delta_sink, unregister_delta_sink
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        got = []
        register_delta_sink("w1", lambda kind, text: got.append((kind, text)))
        self.addCleanup(lambda: unregister_delta_sink("w1"))

        def fake_stream(*, provider, model, messages, tools, extra, timeout, on_delta):
            on_delta("text", "hel")
            on_delta("text", "lo")
            return AssistantTurn(
                text="hello",
                tool_calls=[{"id": "s1", "name": "submit_findings", "arguments": {"artifacts": []}}],
                usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            )

        task = Task(
            job_id="j", role="explore", instruction="analyze",
            payload={"cwd": str(cwd), "provider": "anthropic", "model": "m", "disable_codegraph": True},
        )
        with mock.patch.object(agentic, "provider_chat_streaming", side_effect=fake_stream):
            arts = self.adapter().run(task, task.instruction, "w1")

        self.assertEqual(got, [("text", "hel"), ("text", "lo")])
        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "passed")

    def test_durable_delta_writer_roundtrip_and_no_statedir(self) -> None:
        import os
        from puppetmaster.adapters._delta_stream import (
            DurableDeltaWriter, delta_file_path,
        )

        task = _task({})
        # No state dir in scope -> no durable writer (hermetic default).
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PUPPETMASTER_STATE_DIR", None)
            self.assertIsNone(DurableDeltaWriter.for_task(task, "w1"))

        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        with mock.patch.dict(os.environ, {"PUPPETMASTER_STATE_DIR": state.name}):
            writer = DurableDeltaWriter.for_task(task, "w1")
            self.assertIsNotNone(writer)
            writer.emit("reasoning", "think ")
            writer.emit("text", "answer")
            writer.close()
            path = delta_file_path(Path(state.name), task.job_id, task.id)
            records = _read_deltas(path)
        self.assertEqual([r["kind"] for r in records], ["reasoning", "text"])
        self.assertEqual("".join(r["text"] for r in records), "think answer")
        self.assertTrue(all(r["worker_id"] == "w1" for r in records))

    def test_durable_delta_stream_persists_a_run(self) -> None:
        import os
        from puppetmaster.adapters import agentic
        from puppetmaster.adapters._delta_stream import delta_file_path
        from puppetmaster.providers import AssistantTurn

        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)

        def fake_stream(*, provider, model, messages, tools, extra, timeout, on_delta):
            on_delta("text", "hel")
            on_delta("text", "lo")
            return AssistantTurn(
                text="hello",
                tool_calls=[{"id": "s1", "name": "submit_findings", "arguments": {"artifacts": []}}],
                usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            )

        task = Task(
            job_id="jd", role="explore", instruction="analyze",
            payload={"cwd": work.name, "provider": "anthropic", "model": "m",
                     "disable_codegraph": True},
        )
        # No in-process sink registered: the durable writer alone must drive
        # streaming, proving a subprocess worker (state dir, no callback) streams.
        with mock.patch.dict(os.environ, {"PUPPETMASTER_STATE_DIR": state.name}), \
                mock.patch.object(agentic, "provider_chat_streaming", side_effect=fake_stream):
            self.adapter().run(task, task.instruction, "w1")

        path = delta_file_path(Path(state.name), task.job_id, task.id)
        self.assertTrue(path.exists())
        records = _read_deltas(path)
        self.assertEqual("".join(r["text"] for r in records), "hello")

    def test_run_deltas_follow_streams_persisted_records(self) -> None:
        import io
        import contextlib
        from types import SimpleNamespace
        from puppetmaster.adapters._delta_stream import _DELTA_FILE
        from puppetmaster.cli import run_deltas_follow

        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        task_dir = Path(state.name) / "jobs" / "j1" / "tasks" / "t1"
        task_dir.mkdir(parents=True)
        (task_dir / _DELTA_FILE).write_text(
            json.dumps({"ts": 1.0, "worker_id": "w1", "kind": "text", "text": "Hello "})
            + "\n"
            + json.dumps({"ts": 2.0, "worker_id": "w1", "kind": "text", "text": "world"})
            + "\n",
            encoding="utf-8",
        )
        store = SimpleNamespace(root=state.name)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = run_deltas_follow(store, "j1", follow=False)
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue(), "Hello world")

    def test_coerce_plan_steps_is_tolerant(self) -> None:
        from puppetmaster.adapters.agentic import _coerce_plan_steps

        steps = _coerce_plan_steps({"steps": [
            "bare string",
            {"step": "typed", "status": "in_progress"},
            {"step": "bad status", "status": "wat"},
            {"title": "alt key"},
            {"status": "done"},  # no step -> dropped
        ]})
        self.assertEqual(
            steps,
            [
                {"step": "bare string", "status": "pending"},
                {"step": "typed", "status": "in_progress"},
                {"step": "bad status", "status": "pending"},
                {"step": "alt key", "status": "pending"},
            ],
        )

    def test_plan_tool_absent_when_disabled(self) -> None:
        adapter = self.adapter()
        on = adapter._tool_schema(implement=True, task=_task({}))
        off = adapter._tool_schema(implement=True, task=_task({"plan_tool": False}))
        names_on = {t["function"]["name"] for t in on}
        names_off = {t["function"]["name"] for t in off}
        self.assertIn("update_plan", names_on)
        self.assertNotIn("update_plan", names_off)

    def test_plan_tool_emits_decision_artifact(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        cwd = _git_repo(self)
        turns = [
            AssistantTurn(text="", tool_calls=[{"id": "p1", "name": "update_plan",
                          "arguments": {"steps": [
                              {"step": "write new.py", "status": "in_progress"},
                              {"step": "verify", "status": "pending"}]}}],
                          usage={"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}),
            AssistantTurn(text="", tool_calls=[{"id": "c1", "name": "write_file",
                          "arguments": {"path": "new.py", "content": "print('hi')\n"}}],
                          usage={"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}),
            AssistantTurn(text="", tool_calls=[{"id": "p2", "name": "update_plan",
                          "arguments": {"steps": [
                              {"step": "write new.py", "status": "done"},
                              {"step": "verify", "status": "done"}]}}],
                          usage={"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}),
            AssistantTurn(text="", tool_calls=[{"id": "r1", "name": "submit_report",
                          "arguments": {"summary": "added new.py"}}],
                          usage={"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}),
        ]
        seen = []

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            seen.append(list(messages))
            return turns[min(len(seen) - 1, len(turns) - 1)]

        task = Task(
            job_id="j", role="build", instruction="add new.py",
            payload={"cwd": str(cwd), "provider": "anthropic", "model": "m",
                     "mode": "implement", "disable_codegraph": True},
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "passed")
        self.assertIn("plan:2", verif.evidence)
        decision = next(a for a in arts if a.type == ArtifactType.DECISION)
        # The runtime validates every artifact on save; a plan DECISION must
        # satisfy the DECISION contract (decision + why) or the worker fails.
        decision.validate()
        self.assertTrue(decision.payload["why"])
        self.assertEqual(decision.payload["plan"][0]["status"], "done")
        self.assertIn("[x] write new.py", decision.payload["plan_rendered"])
        # The plan tool must have been acked as a checklist mid-run.
        self.assertTrue(any("Plan updated" in str(m) for m in seen[1]))

    def test_detect_verify_command_recognizes_pytest_and_npm(self) -> None:
        from puppetmaster.adapters.agentic import _detect_verify_command

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.assertIsNone(_detect_verify_command(root))

        (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        self.assertEqual(_detect_verify_command(root), "python -m pytest -q")
        (root / "pytest.ini").unlink()

        (root / "tests").mkdir()
        (root / "tests" / "test_x.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
        self.assertEqual(_detect_verify_command(root), "python -m pytest -q")

        node = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(node, ignore_errors=True))
        (node / "package.json").write_text(
            json.dumps({"scripts": {"test": "jest"}}), encoding="utf-8")
        self.assertEqual(_detect_verify_command(node), "npm test --silent")

    def test_verify_evidence_tag_covers_modes(self) -> None:
        from puppetmaster.adapters.agentic import _verify_evidence_tag

        self.assertEqual(_verify_evidence_tag({"mode": "skipped", "command": None}), "skipped")
        self.assertEqual(
            _verify_evidence_tag({"mode": "gating", "command": "x", "passed": True}), "passed")
        self.assertEqual(
            _verify_evidence_tag({"mode": "gating", "command": "x", "passed": False}), "failed")
        self.assertEqual(
            _verify_evidence_tag({"mode": "advisory", "command": "x", "passed": False}),
            "advisory-failed")

    def test_resolve_verify_command_explicit_and_disabled(self) -> None:
        adapter = self.adapter()
        cwd = Path(".")
        explicit = _task({"verify_command": "make check"})
        self.assertEqual(adapter._resolve_verify_command(explicit, cwd), "make check")
        disabled = _task({"verify": False})
        self.assertIsNone(adapter._resolve_verify_command(disabled, cwd))
        locked = _task({"verify_command": "make check", "allow_terminal": False})
        self.assertIsNone(adapter._resolve_verify_command(locked, cwd))

    def test_implement_verify_bounces_failure_then_accepts_on_pass(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        cwd = _git_repo(self)
        # Real verification: passes only once the sentinel file exists. Baseline
        # off forces gating so a first (pre-fix) submit is genuinely bounced.
        turns = [
            AssistantTurn(text="", tool_calls=[{"id": "r0", "name": "submit_report",
                          "arguments": {"summary": "done?"}}],
                          usage={"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}),
            AssistantTurn(text="", tool_calls=[{"id": "c1", "name": "write_file",
                          "arguments": {"path": "FIXED", "content": "ok\n"}}],
                          usage={"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}),
            AssistantTurn(text="", tool_calls=[{"id": "r1", "name": "submit_report",
                          "arguments": {"summary": "created sentinel"}}],
                          usage={"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}),
        ]
        seen = []

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            seen.append(list(messages))
            return turns[min(len(seen) - 1, len(turns) - 1)]

        # Portable existence check (POSIX `test -f` is not a Windows shell builtin).
        verify = 'python -c "import sys; sys.exit(0 if __import__(\'pathlib\').Path(\'FIXED\').is_file() else 1)"'
        task = Task(
            job_id="j", role="build", instruction="create sentinel",
            payload={"cwd": str(cwd), "provider": "anthropic", "model": "m",
                     "mode": "implement", "disable_codegraph": True,
                     "verify_command": verify, "verify_baseline": False},
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "passed")
        self.assertTrue(verif.payload["verification_passed"])
        self.assertEqual(verif.payload["verification_attempts"], 2)
        self.assertIn("verify:passed", verif.evidence)
        self.assertTrue(any("does not pass verification" in str(m) for m in seen[-1]))
        self.assertTrue((cwd / "FIXED").exists())

    def test_implement_verify_failure_after_retries_degrades(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        cwd = _git_repo(self)
        turns = [
            AssistantTurn(text="", tool_calls=[{"id": "c1", "name": "write_file",
                          "arguments": {"path": "new.py", "content": "print('x')\n"}}],
                          usage={"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}),
            AssistantTurn(text="", tool_calls=[{"id": "r1", "name": "submit_report",
                          "arguments": {"summary": "try 1"}}],
                          usage={"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}),
            AssistantTurn(text="", tool_calls=[{"id": "r2", "name": "submit_report",
                          "arguments": {"summary": "try 2"}}],
                          usage={"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}),
        ]
        seen = []

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            seen.append(1)
            return turns[min(len(seen) - 1, len(turns) - 1)]

        task = Task(
            job_id="j", role="build", instruction="make change",
            payload={"cwd": str(cwd), "provider": "anthropic", "model": "m",
                     "mode": "implement", "disable_codegraph": True,
                     "verify_command": "false", "verify_baseline": False,
                     "verify_retries": 1},
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "degraded")
        self.assertEqual(verif.payload["failure"], "verification_failed")
        self.assertTrue(verif.payload["has_work"])
        self.assertIn("verify:failed", verif.evidence)
        self.assertTrue(any(
            a.type == ArtifactType.RISK and "result:verify-failed" in a.evidence for a in arts))

    def test_implement_verify_advisory_does_not_degrade_a_diff(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        cwd = _git_repo(self)
        # Baseline on + a command that is red on the clean tree => advisory: the
        # failure is not attributable to this change, so a real diff still passes.
        turns = [
            AssistantTurn(text="", tool_calls=[{"id": "c1", "name": "write_file",
                          "arguments": {"path": "new.py", "content": "print('x')\n"}}],
                          usage={"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}),
            AssistantTurn(text="", tool_calls=[{"id": "r1", "name": "submit_report",
                          "arguments": {"summary": "did work"}}],
                          usage={"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}),
        ]
        seen = []

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            seen.append(1)
            return turns[min(len(seen) - 1, len(turns) - 1)]

        task = Task(
            job_id="j", role="build", instruction="make change",
            payload={"cwd": str(cwd), "provider": "anthropic", "model": "m",
                     "mode": "implement", "disable_codegraph": True,
                     "verify_command": "false"},
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        verif = next(a for a in arts if a.type == ArtifactType.VERIFICATION)
        self.assertEqual(verif.payload["result"], "passed")
        self.assertEqual(verif.payload["verification_mode"], "advisory")
        self.assertIn("verify:advisory-failed", verif.evidence)

    def test_tool_choice_force_unsupported_for_muse(self) -> None:
        from puppetmaster.adapters.agentic import tool_choice_force_supported

        self.assertFalse(
            tool_choice_force_supported("openrouter", "meta/muse-spark-1.1")
        )
        self.assertFalse(
            tool_choice_force_supported("openrouter", "agentic/meta/muse-spark-1.1")
        )
        self.assertTrue(tool_choice_force_supported("openrouter", "deepseek/deepseek-v4-pro"))
        self.assertFalse(tool_choice_force_supported("opencode-go", "deepseek-flash"))
        self.assertFalse(tool_choice_force_supported("opencode-go", "deepseek-v4-flash"))
        self.assertFalse(tool_choice_force_supported("opencode-go", "kimi-k2"))
        self.assertTrue(tool_choice_force_supported("opencode-go", "gpt-5.6-luna"))

    def test_muse_analyze_never_sends_force_tool(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        seen_extra = []

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            seen_extra.append(dict(extra))
            # First turn: prose so analyze_retry would normally force submit.
            if len(seen_extra) == 1:
                return AssistantTurn(
                    text="prose without structure",
                    tool_calls=[],
                    finish_reason="stop",
                    usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
                )
            return AssistantTurn(
                text="",
                tool_calls=[{
                    "id": "s1",
                    "name": "submit_findings",
                    "arguments": {
                        "artifacts": [{
                            "type": "finding",
                            "claim": "ok",
                            "evidence": ["a.py"],
                            "confidence": 0.8,
                        }],
                    },
                }],
                usage={"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
            )

        task = Task(
            job_id="j",
            role="explore",
            instruction="analyze",
            payload={
                "cwd": str(cwd),
                "provider": "openrouter",
                "model": "meta/muse-spark-1.1",
                "disable_codegraph": True,
                "pinned_model": "agentic/meta/muse-spark-1.1",
                "auto_route": False,
            },
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            arts = self.adapter().run(task, task.instruction, "w1")

        self.assertTrue(seen_extra)
        self.assertTrue(all(e.get("force_tool") is None for e in seen_extra))
        routing = [a for a in arts if a.type == ArtifactType.ROUTING]
        self.assertEqual(len(routing), 1)
        self.assertEqual(routing[0].payload["policy"], "explicit_pin")
        self.assertEqual(routing[0].payload["model_id"], "agentic/meta/muse-spark-1.1")
        self.assertEqual(routing[0].payload["adapter_model_name"], "meta/muse-spark-1.1")

    def test_provider_call_strips_force_tool_on_tool_choice_400(self) -> None:
        from puppetmaster.adapters.agentic import AgenticAdapter
        from puppetmaster.providers import AssistantTurn, ProviderError

        calls = {"n": 0, "extras": []}

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            calls["n"] += 1
            calls["extras"].append(dict(extra))
            if calls["n"] == 1:
                raise ProviderError(
                    "HTTP 400",
                    reason="http_status:400",
                    status=400,
                    body=(
                        'only `"auto"` is supported for `tool_choice`. '
                        '`"none"`, `"required"`, and named function choices '
                        "are not currently supported"
                    ),
                )
            return AssistantTurn(
                text="ok",
                tool_calls=[],
                usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            )

        adapter = AgenticAdapter()
        with mock.patch(
            "puppetmaster.adapters.agentic.provider_chat", side_effect=fake_chat
        ):
            turn = adapter._provider_call(
                provider="openrouter",
                model="some-other-model",
                messages=[{"role": "user", "content": "hi"}],
                tools=[{"type": "function", "function": {"name": "submit_findings"}}],
                extra={"force_tool": "submit_findings", "max_tokens": 32},
                timeout=30,
                max_retries=0,
            )
        self.assertEqual(turn.text, "ok")
        self.assertEqual(calls["n"], 2)
        self.assertEqual(calls["extras"][0].get("force_tool"), "submit_findings")
        self.assertNotIn("force_tool", calls["extras"][1])

    def test_provider_call_strips_force_tool_on_opencode_go_thinking_400(self) -> None:
        """Live job_77181745385a / job_233f680e9e55: Go thinking + named tool_choice."""
        from puppetmaster.adapters.agentic import (
            AgenticAdapter,
            _provider_rejects_tool_choice_force,
        )
        from puppetmaster.providers import AssistantTurn, ProviderError

        go_body = (
            '{"error":{"param":null,"type":"invalid_request_error",'
            '"code":"invalid_request_error","message":"Error from provider '
            "(Console Go): Upstream request failed: [invalid_request_error] "
            'Thinking mode does not support this tool_choice"}}'
        )
        go_exc = ProviderError(
            "HTTP 400",
            reason="http_status:400",
            status=400,
            body=go_body,
        )
        self.assertTrue(_provider_rejects_tool_choice_force(go_exc))

        calls = {"n": 0, "extras": []}

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            calls["n"] += 1
            calls["extras"].append(dict(extra))
            if calls["n"] == 1:
                raise go_exc
            return AssistantTurn(
                text="ok",
                tool_calls=[],
                usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            )

        adapter = AgenticAdapter()
        with mock.patch(
            "puppetmaster.adapters.agentic.provider_chat", side_effect=fake_chat
        ):
            turn = adapter._provider_call(
                provider="opencode-go",
                model="deepseek-flash",
                messages=[{"role": "user", "content": "hi"}],
                tools=[{"type": "function", "function": {"name": "submit_findings"}}],
                extra={"force_tool": "submit_findings", "max_tokens": 32},
                timeout=30,
                max_retries=0,
            )
        self.assertEqual(turn.text, "ok")
        self.assertEqual(calls["n"], 2)
        self.assertEqual(calls["extras"][0].get("force_tool"), "submit_findings")
        self.assertNotIn("force_tool", calls["extras"][1])

    def test_reasoning_details_preserved_on_tool_turn_messages(self) -> None:
        from puppetmaster.adapters import agentic
        from puppetmaster.providers import AssistantTurn

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        (cwd / "a.py").write_text("x = 1\n", encoding="utf-8")
        captured_messages = []

        details = [{
            "type": "reasoning.encrypted",
            "data": "abc",
            "format": "meta-responses-v1",
            "id": "rs_1",
            "index": "0",
        }]

        def fake_chat(*, provider, model, messages, tools, extra, timeout):
            captured_messages.append([dict(m) for m in messages])
            if len(captured_messages) == 1:
                return AssistantTurn(
                    text="",
                    tool_calls=[{
                        "id": "c1",
                        "name": "read_file",
                        "arguments": {"path": "a.py"},
                    }],
                    reasoning="think",
                    reasoning_details=details,
                    usage={"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4},
                )
            return AssistantTurn(
                text="",
                tool_calls=[{
                    "id": "s1",
                    "name": "submit_findings",
                    "arguments": {"artifacts": []},
                }],
                usage={"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
            )

        task = Task(
            job_id="j",
            role="explore",
            instruction="analyze",
            payload={
                "cwd": str(cwd),
                "provider": "openrouter",
                "model": "meta/muse-spark-1.1",
                "disable_codegraph": True,
            },
        )
        with mock.patch.object(agentic, "provider_chat", side_effect=fake_chat):
            self.adapter().run(task, task.instruction, "w1")

        self.assertGreaterEqual(len(captured_messages), 2)
        assistant = next(
            m for m in captured_messages[1]
            if m.get("role") == "assistant" and m.get("tool_calls")
        )
        self.assertEqual(assistant.get("reasoning_details"), details)
        self.assertEqual(assistant.get("reasoning"), "think")

    def test_deepseek_reasoning_content_survives_provider_parse_and_tool_loop(self) -> None:
        from puppetmaster.adapters import agentic

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        (cwd / "a.py").write_text("x = 1\n", encoding="utf-8")
        captured_messages = []
        responses = iter([
            {"choices": [{"message": {
                "role": "assistant", "content": "", "reasoning_content": "  keep bytes  ",
                "tool_calls": [{"id": "c1", "type": "function", "function": {
                    "name": "read_file", "arguments": '{"path":"a.py"}',
                }}],
            }}]},
            {"choices": [{"message": {
                "role": "assistant", "content": "done", "tool_calls": [{
                    "id": "s1", "type": "function", "function": {
                        "name": "submit_findings", "arguments": '{"artifacts":[]}',
                    },
                }],
            }}]},
        ])

        def fake_post_json(url, *, headers, body, timeout):
            return next(responses)

        def parse_provider_turn(*, provider, model, messages, tools, extra, timeout):
            captured_messages.append([dict(m) for m in messages])
            return providers._openai_chat(
                base_url="https://api.deepseek.com/v1", api_key="test-key", model=model,
                messages=messages, tools=tools, extra=extra, headers={}, timeout=timeout,
            )

        task = Task(
            job_id="deepseek-reasoning-content", role="explore", instruction="analyze",
            payload={"cwd": str(cwd), "provider": "deepseek", "model": "deepseek-reasoner",
                     "disable_codegraph": True},
        )
        with mock.patch.object(providers, "_post_json", side_effect=fake_post_json), \
                mock.patch.object(agentic, "provider_chat", side_effect=parse_provider_turn):
            self.adapter().run(task, task.instruction, "w1")

        self.assertGreaterEqual(len(captured_messages), 2)
        assistant = next(m for m in captured_messages[1]
                         if m.get("role") == "assistant" and m.get("tool_calls"))
        self.assertEqual(assistant.get("reasoning_content"), "  keep bytes  ")
        self.assertEqual(assistant.get("reasoning"), "keep bytes")

    def test_gemini_tool_call_extra_content_replays_on_next_turn(self) -> None:
        # Issue #296: Gemini 3 returns 400 "Function call is missing a
        # thought_signature" when the replayed tool call drops extra_content.
        from puppetmaster.adapters import agentic

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = Path(tmp.name)
        (cwd / "a.py").write_text("x = 1\n", encoding="utf-8")
        extra_content = {"google": {"thought_signature": "sig-AAA"}}
        captured_bodies = []
        responses = iter([
            {"choices": [{"message": {
                "role": "assistant", "content": "",
                "tool_calls": [
                    {"id": "c1", "type": "function", "extra_content": extra_content,
                     "function": {"name": "read_file", "arguments": '{"path":"a.py"}'}},
                    {"id": "c2", "type": "function",
                     "function": {"name": "read_file", "arguments": '{"path":"a.py"}'}},
                ],
            }}]},
            {"choices": [{"message": {
                "role": "assistant", "content": "done", "tool_calls": [{
                    "id": "s1", "type": "function", "function": {
                        "name": "submit_findings", "arguments": '{"artifacts":[]}',
                    },
                }],
            }}]},
        ])

        def fake_post_json(url, *, headers, body, timeout):
            captured_bodies.append(json.loads(json.dumps(body)))
            return next(responses)

        def parse_provider_turn(*, provider, model, messages, tools, extra, timeout):
            return providers._openai_chat(
                base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                api_key="test-key", model=model, messages=messages, tools=tools,
                extra=extra, headers={}, timeout=timeout,
            )

        task = Task(
            job_id="gemini-thought-signature", role="explore", instruction="analyze",
            payload={"cwd": str(cwd), "provider": "gemini", "model": "gemini-3.1-pro",
                     "disable_codegraph": True},
        )
        with mock.patch.object(providers, "_post_json", side_effect=fake_post_json), \
                mock.patch.object(agentic, "provider_chat", side_effect=parse_provider_turn):
            self.adapter().run(task, task.instruction, "w1")

        self.assertGreaterEqual(len(captured_bodies), 2)
        assistant = next(m for m in captured_bodies[1]["messages"]
                         if m.get("role") == "assistant" and m.get("tool_calls"))
        first, second = assistant["tool_calls"]
        self.assertEqual(first["extra_content"], extra_content)
        self.assertEqual(first["id"], "c1")
        self.assertEqual(first["function"]["name"], "read_file")
        # A call without vendor fields replays with the standard keys only.
        self.assertEqual(set(second), {"id", "type", "function"})

    def test_openai_stream_merges_split_tool_call_extra_content(self) -> None:
        chunks = [
            {"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "c1", "type": "function",
                "extra_content": {"google": {"thought_signature": "sig-AAA"}},
                "function": {"name": "read_file", "arguments": '{"pa'},
            }]}}]},
            {"choices": [{"delta": {"tool_calls": [{
                "index": 0, "extra_content": {"google": {"other": 1}},
                "function": {"arguments": 'th":"a.py"}'},
            }]}}]},
            {"choices": [{"delta": {"tool_calls": [{
                "index": 1, "id": "c2", "type": "function",
                "function": {"name": "read_file", "arguments": "{}"},
            }]}}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        ]

        class Response:
            def __iter__(self):
                lines = [b"data: " + json.dumps(c).encode() + b"\n" for c in chunks]
                return iter(lines + [b"data: [DONE]\n"])

            def close(self):
                pass

        with mock.patch.object(providers, "_open_stream", return_value=Response()):
            turn = providers._openai_chat_stream(
                base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                api_key="test-key", model="gemini-3.8-flash",
                messages=[{"role": "user", "content": "hi"}], tools=None, extra={},
                headers={}, timeout=30, on_delta=None,
            )
        first, second = turn.tool_calls
        self.assertEqual(first["arguments"], {"path": "a.py"})
        self.assertEqual(
            first["replay"],
            {"extra_content": {"google": {"thought_signature": "sig-AAA", "other": 1}}},
        )
        self.assertNotIn("replay", second)

    def test_openai_stream_preserves_reasoning_content_identity_and_empty_value(self) -> None:
        class Response:
            def __iter__(self):
                return iter([
                    b'data: {"choices":[{"delta":{"reasoning_content":"  "}}]}\n',
                    b'data: {"choices":[{"delta":{"content":"ok"}}]}\n',
                    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
                    b'data: [DONE]\n',
                ])

            def close(self):
                pass

        with mock.patch.object(providers, "_open_stream", return_value=Response()):
            turn = providers._openai_chat_stream(
                base_url="https://api.deepseek.com/v1", api_key="test-key", model="deepseek-reasoner",
                messages=[{"role": "user", "content": "hi"}], tools=None, extra={}, headers={},
                timeout=30, on_delta=None,
            )
        self.assertEqual(turn.text, "ok")
        self.assertEqual(turn.reasoning_content, "  ")

    def adapter(self):
        from puppetmaster.adapters.agentic import AgenticAdapter
        return AgenticAdapter()

    def test_browser_tools_absent_by_default(self) -> None:
        schema = self.adapter()._tool_schema(
            implement=False, task=_task({"cwd": "."}), graph_on=False
        )
        names = {t["function"]["name"] for t in schema}
        self.assertNotIn("browser_navigate", names)

    def test_browser_tools_registered_when_allow_browser(self) -> None:
        schema = self.adapter()._tool_schema(
            implement=False,
            task=_task({"cwd": ".", "allow_browser": True}),
            graph_on=False,
        )
        names = {t["function"]["name"] for t in schema}
        for tool in (
            "browser_navigate",
            "browser_snapshot",
            "browser_click",
            "browser_type",
            "browser_scroll",
            "browser_back",
            "browser_get_text",
            "browser_screenshot",
            "browser_auth_handoff",
        ):
            self.assertIn(tool, names)
        # web_fetch stays opt-in via allow_web (browser swarm sets both).
        self.assertNotIn("web_fetch", names)

    def test_browser_tools_registered_via_toolsets(self) -> None:
        schema = self.adapter()._tool_schema(
            implement=False,
            task=_task({"cwd": ".", "toolsets": "file,web,vision,browser"}),
            graph_on=False,
        )
        names = {t["function"]["name"] for t in schema}
        self.assertIn("browser_navigate", names)

    def test_browser_guardrails_are_described_for_allow_browser(self) -> None:
        schema = self.adapter()._tool_schema(
            implement=False,
            task=_task({"cwd": ".", "allow_browser": True}),
            graph_on=False,
        )
        descriptions = " ".join(
            tool["function"]["description"]
            for tool in schema
            if tool["function"]["name"].startswith("browser_")
        )
        self.assertIn("React-controlled", descriptions)
        self.assertIn("HTTP 200", descriptions)

    def test_browser_tool_dispatch_uses_cdp(self) -> None:
        from unittest import mock

        import puppetmaster.browser_cdp as bcdp

        adapter = self.adapter()
        task = _task({"cwd": ".", "allow_browser": True})
        with mock.patch.object(
            bcdp, "dispatch", return_value="Navigated to https://example.com"
        ) as dispatch:
            out = adapter._execute_tool(
                "browser_navigate",
                {"url": "https://example.com"},
                Path("."),
                False,
                task,
            )
        self.assertIn("Navigated", out)
        dispatch.assert_called_once()
        self.assertEqual(dispatch.call_args.args[0], "browser_navigate")

def _git_repo(test) -> Path:
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    cwd = Path(tmp.name)
    env = {**__import__("os").environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    for args in (["init"], ["add", "-A"], ["commit", "-m", "init", "--allow-empty"]):
        subprocess.run(["git", *args], cwd=str(cwd), env=env, capture_output=True, check=False)
    (cwd / "seed.py").write_text("seed = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(cwd), env=env, capture_output=True, check=False)
    subprocess.run(["git", "commit", "-m", "seed"], cwd=str(cwd), env=env, capture_output=True, check=False)
    return cwd

def _task(payload: dict = None) -> Task:
    return Task(job_id="j", role="explore", instruction="i", payload=payload or {})

if __name__ == "__main__":
    unittest.main()
