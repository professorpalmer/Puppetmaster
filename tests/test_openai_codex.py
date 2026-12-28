"""ChatGPT Codex OAuth as an agentic worker provider.

Hermetic: no real network. HTTP is stubbed at ``providers._open_stream``.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import unittest
from unittest import mock

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster import openai_codex as codex
from puppetmaster import providers


def _sse_response(events: list[dict]):
    lines = [
        f"data: {json.dumps(event)}\n".encode("utf-8") for event in events
    ]

    class FakeResp:
        def __iter__(self):
            return iter(lines)

        def close(self):
            pass

    return FakeResp()


def _fake_jwt(*, account_id: str = "acct_test") -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    payload = base64.urlsafe_b64encode(
        json.dumps({
            "https://api.openai.com/auth": {"chatgpt_account_id": account_id},
        }).encode("utf-8")
    ).decode().rstrip("=")
    return f"{header}.{payload}.sig"



class OpenAICodexChatTests(unittest.TestCase):
    def test_provider_chat_always_streams_responses(self) -> None:
        token = _fake_jwt(account_id="acct_123")
        captured: dict = {}
        events = [
            {
                "type": "response.output_text.delta",
                "delta": "hello",
            },
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "usage": {
                        "input_tokens": 2,
                        "output_tokens": 1,
                        "total_tokens": 3,
                    },
                    "output": [{
                        "type": "message",
                        "content": [{"type": "output_text", "text": "hello"}],
                    }],
                },
            },
        ]

        def fake_open_stream(url, *, headers, body, timeout):
            captured.update(url=url, headers=headers, body=body, timeout=timeout)
            return _sse_response(events)

        with mock.patch.object(providers, "_open_stream", side_effect=fake_open_stream):
            turn = providers.provider_chat(
                provider="openai-codex",
                model="cursor/gpt-5-6-luna",
                messages=[{"role": "user", "content": "hi"}],
                api_key=token,
            )
        self.assertEqual(captured["url"], f"{codex.BASE_URL}/responses")
        self.assertTrue(captured["body"]["stream"])
        self.assertEqual(captured["body"]["model"], "gpt-5.6-luna")
        self.assertEqual(captured["headers"]["originator"], "codex_cli_rs")
        self.assertEqual(captured["headers"]["ChatGPT-Account-ID"], "acct_123")
        self.assertTrue(
            captured["headers"]["Authorization"].startswith("Bearer ")
        )
        self.assertEqual(turn.text, "hello")

    def test_reasoning_effort_maps_to_nested_reasoning(self) -> None:
        """Agentic default reasoning_effort must not 400 Codex Responses."""
        events = [
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "usage": {
                        "input_tokens": 2,
                        "output_tokens": 1,
                        "total_tokens": 3,
                    },
                    "output": [{
                        "type": "message",
                        "content": [{"type": "output_text", "text": "ok"}],
                    }],
                },
            },
        ]
        captured: dict = {}

        def fake_open_stream(url, *, headers, body, timeout):
            captured.update(body=body)
            return _sse_response(events)

        with mock.patch.object(providers, "_open_stream", side_effect=fake_open_stream):
            providers.provider_chat(
                provider="openai-codex",
                model="gpt-5.6-luna",
                messages=[{"role": "user", "content": "hi"}],
                api_key="tok",
                extra={"reasoning_effort": "low"},
            )
        self.assertNotIn("reasoning_effort", captured["body"])
        self.assertEqual(
            captured["body"]["reasoning"],
            {"effort": "low", "summary": "auto"},
        )

    def test_reasoning_effort_none_omits_reasoning_block(self) -> None:
        events = [
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "usage": {
                        "input_tokens": 1,
                        "output_tokens": 1,
                        "total_tokens": 2,
                    },
                    "output": [{
                        "type": "message",
                        "content": [{"type": "output_text", "text": "ok"}],
                    }],
                },
            },
        ]
        captured: dict = {}

        def fake_open_stream(url, *, headers, body, timeout):
            captured.update(body=body)
            return _sse_response(events)

        with mock.patch.object(providers, "_open_stream", side_effect=fake_open_stream):
            providers.provider_chat(
                provider="openai-codex",
                model="gpt-5.6-luna",
                messages=[{"role": "user", "content": "hi"}],
                api_key="tok",
                extra={"reasoning_effort": "none"},
            )
        self.assertNotIn("reasoning_effort", captured["body"])
        self.assertNotIn("reasoning", captured["body"])


if __name__ == "__main__":
    unittest.main()
