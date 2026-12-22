from __future__ import annotations

import json
import unittest

from puppetmaster import providers
from puppetmaster.api_discovery import fetch_anthropic_models


class AnthropicBaseUrlTests(unittest.TestCase):
    """``ANTHROPIC_BASE_URL`` has no ``/v1`` in the Anthropic SDK and Claude Code."""

    CASES = {
        "https://api.anthropic.com": "https://api.anthropic.com/v1",
        "https://api.anthropic.com/": "https://api.anthropic.com/v1",
        "https://api.anthropic.com/v1": "https://api.anthropic.com/v1",
        "https://proxy.test/anthropic/v1/": "https://proxy.test/anthropic/v1",
        "  ": "https://api.anthropic.com/v1",
        "https://proxy.test/anthropic/V1": "https://proxy.test/anthropic/V1",
    }

    def test_worker_base_url_always_has_v1(self) -> None:
        desc = providers.get_provider("anthropic")
        assert desc is not None
        for value, want in self.CASES.items():
            with self.subTest(value=value):
                self.assertEqual(providers.resolve_base_url(desc, {"ANTHROPIC_BASE_URL": value}), want)

    def test_model_list_asks_the_v1_endpoint(self) -> None:
        for value, want in self.CASES.items():
            asked = []

            def get(url, headers):
                asked.append(url)
                return 200, json.dumps({"data": []})

            with self.subTest(value=value):
                fetch_anthropic_models(env={"ANTHROPIC_API_KEY": "x", "ANTHROPIC_BASE_URL": value}, getter=get)
                self.assertEqual(asked, [f"{want}/models?limit=1000"])

    def test_model_list_reads_every_page(self) -> None:
        pages = {
            "?limit=1000": {"data": [{"id": "claude-a"}], "has_more": True, "last_id": "claude-a"},
            "?limit=1000&after_id=claude-a": {"data": [{"id": "claude-b"}], "has_more": False,
                                               "last_id": "claude-b"},
        }

        def get(url, headers):
            return 200, json.dumps(pages[url.split("/models", 1)[1]])

        models = fetch_anthropic_models(env={"ANTHROPIC_API_KEY": "x"}, getter=get)
        self.assertEqual([m["id"] for m in models], ["claude-a", "claude-b"])


if __name__ == "__main__":
    unittest.main()
