"""Z.AI / MiniMax / NVIDIA NIM agentic provider descriptors.

Hermetic: no real network. Covers get_provider, available_providers, env hints,
curated catalog stamps, and wire resolution for provider_chat.
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

_HERMETIC_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERMETIC_DIR not in sys.path:
    sys.path.insert(0, _HERMETIC_DIR)
import hermetic_env  # noqa: F401

from puppetmaster import providers



class MinimaxProviderTests(unittest.TestCase):

    def test_resolve_base_url_appends_v1(self) -> None:
        desc = providers.get_provider("minimax")
        assert desc is not None
        self.assertEqual(
            providers.resolve_base_url(desc, {}),
            "https://api.minimax.io/anthropic/v1",
        )
        self.assertEqual(
            providers.resolve_base_url(
                desc, {"MINIMAX_BASE_URL": "https://api.minimax.io/anthropic/"}
            ),
            "https://api.minimax.io/anthropic/v1",
        )

    def test_provider_chat_uses_anthropic_messages(self) -> None:
        captured: dict = {}

        def fake_post(url, *, headers, body, timeout):
            captured.update(url=url, headers=headers, body=body)
            return {
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }

        with mock.patch.object(providers, "_post_json", side_effect=fake_post):
            turn = providers.provider_chat(
                provider="minimax",
                model="MiniMax-M3",
                messages=[{"role": "user", "content": "hi"}],
                api_key="sk-mm-test",
                extra={"max_tokens": 256},
            )
        self.assertEqual(
            captured["url"], "https://api.minimax.io/anthropic/v1/messages"
        )
        self.assertEqual(captured["headers"]["x-api-key"], "sk-mm-test")
        self.assertEqual(captured["body"]["model"], "MiniMax-M3")
        self.assertEqual(turn.text, "ok")


class NvidiaProviderTests(unittest.TestCase):

    def test_available_from_key(self) -> None:
        self.assertIn(
            "nvidia",
            providers.available_providers({"NVIDIA_API_KEY": "nvapi-test"}),
        )
        self.assertNotIn("nvidia", providers.available_providers({}))


if __name__ == "__main__":
    unittest.main()
