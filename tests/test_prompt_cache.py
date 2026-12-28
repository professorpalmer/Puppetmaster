"""Prompt-caching markers for agentic workers (Anthropic + OpenAI-wire)."""
from __future__ import annotations

import os
import sys

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401  # process-wide host-env isolation

import unittest
from unittest import mock

from puppetmaster import providers

def _count_cache_markers(obj) -> int:
    """Count cache_control dicts anywhere in a request body."""
    if isinstance(obj, dict):
        n = 1 if "cache_control" in obj else 0
        return n + sum(_count_cache_markers(v) for v in obj.values())
    if isinstance(obj, list):
        return sum(_count_cache_markers(v) for v in obj)
    return 0

def _tool(name: str) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": "d",
            "parameters": {"type": "object", "properties": {}},
        },
    }

class ApplyAnthropicCacheControlTests(unittest.TestCase):

    def test_whitespace_only_last_text_block_is_not_marked(self) -> None:
        body = {
            "model": "claude",
            "system": "sys",
            "messages": [
                {"role": "user", "content": "stable"},
                {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "ok"},
                        {"type": "text", "text": "   \n"},
                    ],
                },
            ],
            "max_tokens": 64,
        }
        out = providers._apply_anthropic_cache_control(body)
        last = out["messages"][-1]["content"][-1]
        self.assertNotIn("cache_control", last)
        # Second-to-last still gets a history marker (all-1h).
        prev = out["messages"][-2]["content"][0]
        self.assertEqual(prev["cache_control"], {"type": "ephemeral", "ttl": "1h"})


class AnthropicChatCacheIntegrationTests(unittest.TestCase):
    def test_sync_path_applies_markers_and_parses_cache_write(self) -> None:
        canned = {
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": 100,
                "output_tokens": 5,
                "cache_read_input_tokens": 40,
                "cache_creation_input_tokens": 60,
            },
        }
        captured = {}

        def _capture(url, *, headers, body, timeout):
            captured["body"] = body
            return canned

        with mock.patch.object(providers, "_post_json", side_effect=_capture):
            turn = providers.provider_chat(
                provider="anthropic",
                model="claude",
                api_key="k",
                messages=[
                    {"role": "system", "content": "be terse"},
                    {"role": "user", "content": "first"},
                    {"role": "assistant", "content": "second"},
                    {"role": "user", "content": "third"},
                ],
                tools=[_tool("edit_file"), _tool("read_file")],
            )
        body = captured["body"]
        self.assertIsInstance(body["system"], list)
        self.assertEqual(
            body["system"][0]["cache_control"],
            {"type": "ephemeral", "ttl": "1h"},
        )
        self.assertNotIn("cache_control", body["tools"][0])
        self.assertEqual(
            body["tools"][-1]["cache_control"],
            {"type": "ephemeral", "ttl": "1h"},
        )
        # History markers follow all-1h (ttl:1h) alongside system/tools.
        msgs = body["messages"]
        self.assertEqual(
            msgs[-2]["content"][0]["cache_control"],
            {"type": "ephemeral", "ttl": "1h"},
        )
        self.assertEqual(
            msgs[-1]["content"][0]["cache_control"],
            {"type": "ephemeral", "ttl": "1h"},
        )
        self.assertLessEqual(_count_cache_markers(body), 4)
        self.assertEqual(turn.usage["cached_tokens"], 40)
        self.assertEqual(turn.usage["cache_write_tokens"], 60)

    def test_stream_path_parses_cache_write_tokens(self) -> None:
        lines = [
            (
                b'data: {"type":"message_start","message":{"usage":{'
                b'"input_tokens":100,"cache_read_input_tokens":40,'
                b'"cache_creation_input_tokens":60}}}\n'
            ),
            b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n',
            b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n',
            b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n',
            b'data: {"type":"message_stop"}\n',
        ]

        class FakeResp:
            def __iter__(self):
                return iter(lines)

            def close(self):
                pass

        captured = {}

        def _capture(url, *, headers, body, timeout):
            captured["body"] = body
            return FakeResp()

        with mock.patch.object(providers, "_open_stream", side_effect=_capture):
            turn = providers.provider_chat_streaming(
                provider="anthropic",
                model="claude",
                api_key="k",
                messages=[
                    {"role": "system", "content": "be terse"},
                    {"role": "user", "content": "go"},
                ],
                tools=[_tool("edit_file")],
            )
        self.assertEqual(turn.text, "hi")
        self.assertEqual(turn.usage["cached_tokens"], 40)
        self.assertEqual(turn.usage["cache_write_tokens"], 60)
        self.assertIsInstance(captured["body"]["system"], list)
        self.assertEqual(
            captured["body"]["system"][0]["cache_control"],
            {"type": "ephemeral", "ttl": "1h"},
        )


class ApplyOpenAIExplicitCacheTests(unittest.TestCase):
    def _claude_body(self) -> dict:
        return {
            "model": "anthropic/claude-sonnet-4",
            "messages": [
                {"role": "system", "content": "be terse"},
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": "second"},
                {"role": "user", "content": "third"},
            ],
            "tools": [_tool("edit_file"), _tool("read_file")],
        }

    def test_claude_gets_all_1h_including_history(self) -> None:
        body = self._claude_body()
        out = providers._apply_openai_explicit_cache(
            body,
            model="anthropic/claude-sonnet-4",
            base_url="https://openrouter.ai/api/v1",
        )
        sys_msg = out["messages"][0]
        self.assertEqual(
            sys_msg["content"][0]["cache_control"],
            {"type": "ephemeral", "ttl": "1h"},
        )
        self.assertNotIn("cache_control", out["tools"][0])
        self.assertEqual(
            out["tools"][-1]["cache_control"],
            {"type": "ephemeral", "ttl": "1h"},
        )
        # History markers also get ttl:1h (all-1h policy).
        self.assertEqual(
            out["messages"][-2]["content"][0]["cache_control"],
            {"type": "ephemeral", "ttl": "1h"},
        )
        self.assertEqual(
            out["messages"][-1]["content"][0]["cache_control"],
            {"type": "ephemeral", "ttl": "1h"},
        )
        # Prefer per-block markers; do not set conflicting top-level cache_control.
        self.assertNotIn("cache_control", out)
        self.assertIn("session_id", out)
        self.assertEqual(len(out["session_id"]), 32)
        # Original body stays unmarked.
        self.assertEqual(body["messages"][0]["content"], "be terse")


class OpenAIChatCacheIntegrationTests(unittest.TestCase):
    def test_openrouter_claude_sync_path_applies_markers(self) -> None:
        canned = {
            "choices": [{
                "message": {"content": "ok", "tool_calls": []},
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 5,
                "total_tokens": 105,
                "prompt_tokens_details": {"cached_tokens": 40},
            },
        }
        captured = {}

        def _capture(url, *, headers, body, timeout):
            captured["body"] = body
            return canned

        with mock.patch.object(providers, "_post_json", side_effect=_capture):
            turn = providers.provider_chat(
                provider="openrouter",
                model="anthropic/claude-sonnet-4",
                api_key="k",
                messages=[
                    {"role": "system", "content": "be terse"},
                    {"role": "user", "content": "first"},
                    {"role": "assistant", "content": "second"},
                    {"role": "user", "content": "third"},
                ],
                tools=[_tool("edit_file"), _tool("read_file")],
            )
        body = captured["body"]
        self.assertEqual(
            body["messages"][0]["content"][0]["cache_control"],
            {"type": "ephemeral", "ttl": "1h"},
        )
        self.assertEqual(
            body["tools"][-1]["cache_control"],
            {"type": "ephemeral", "ttl": "1h"},
        )
        self.assertEqual(
            body["messages"][-1]["content"][0]["cache_control"],
            {"type": "ephemeral", "ttl": "1h"},
        )
        self.assertNotIn("cache_control", body)
        self.assertIn("session_id", body)
        self.assertEqual(turn.usage["cached_tokens"], 40)

    def test_stream_path_applies_markers_for_claude(self) -> None:
        lines = [
            (
                b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":null}]}\n'
            ),
            (
                b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
                b'"usage":{"prompt_tokens":10,"completion_tokens":1,'
                b'"total_tokens":11,"prompt_tokens_details":{"cached_tokens":4}}}\n'
            ),
            b"data: [DONE]\n",
        ]

        class FakeResp:
            def __iter__(self):
                return iter(lines)

            def close(self):
                pass

        captured = {}

        def _capture(url, *, headers, body, timeout):
            captured["body"] = body
            return FakeResp()

        with mock.patch.object(providers, "_open_stream", side_effect=_capture):
            turn = providers.provider_chat_streaming(
                provider="openrouter",
                model="anthropic/claude-sonnet-4",
                api_key="k",
                messages=[
                    {"role": "system", "content": "be terse"},
                    {"role": "user", "content": "go"},
                ],
                tools=[_tool("edit_file")],
            )
        self.assertEqual(turn.text, "hi")
        self.assertEqual(turn.usage["cached_tokens"], 4)
        self.assertEqual(
            captured["body"]["messages"][0]["content"][0]["cache_control"],
            {"type": "ephemeral", "ttl": "1h"},
        )
        self.assertIn("session_id", captured["body"])

if __name__ == "__main__":
    unittest.main()
