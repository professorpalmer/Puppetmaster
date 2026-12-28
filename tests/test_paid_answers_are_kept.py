"""Faults around a paid model call that the last audit of 1.59.0 found."""
from __future__ import annotations

import io
import json
import socket
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from puppetmaster import bedrock, providers
from puppetmaster.adapters import agentic
from puppetmaster.models import Task
from puppetmaster.provider_waits import _is_spent_quota
from puppetmaster.providers import AssistantTurn, ProviderError


class PaidAnswerTests(unittest.TestCase):
    def loop(self, turns):
        adapter, seen, answers = agentic.AgenticAdapter(), [], iter(turns)

        def call(**more):
            seen.append([(m["role"], m.get("content")) for m in more["messages"]])
            return next(answers)

        adapter._provider_call = call
        tools = [{"type": "function", "function": {"name": "submit_findings"}}]
        with tempfile.TemporaryDirectory() as folder:
            return adapter._agent_loop(Task("j", "r", "i"), Path(folder), "openai", "m", "x", tools, implement=False), seen

    def test_a_report_that_the_output_cap_cuts_stays_whole(self):
        out, seen = self.loop([AssistantTurn(text="one, ", finish_reason="length"),
                               AssistantTurn(text="two, ", finish_reason="length"),
                               AssistantTurn(text="three", finish_reason="stop"),
                               AssistantTurn(text="\n", finish_reason="stop")])
        self.assertEqual((out[0], out[4]), ("one, two, three", "model_stopped"))
        self.assertIn(("assistant", "one, "), seen[1])
        self.assertIn(("assistant", "two, "), seen[2])

    def test_a_rejected_key_is_not_used_again(self):
        calls = []

        def chat(**more):
            calls.append(more.get("api_key", "a"))
            if len(calls) == 1:
                raise ProviderError("rate", reason="http_status:429", status=429, retry_after=1.0)
            raise ProviderError("bad key", reason="http_status:401", status=401, body="invalid api key")

        with patch.object(agentic, "provider_chat", side_effect=chat), \
                patch.object(agentic, "wait_for_provider", lambda *_a, **_k: None), \
                self.assertRaises(ProviderError) as refused:
            agentic.AgenticAdapter()._provider_call(
                provider="openai", model="m-rejected-keys", messages=[], tools=None, extra={}, timeout=5,
                max_retries=0, key_pool=["a", "b"], rate_limit_wait=60.0)
        self.assertEqual((calls, refused.exception.status), (["a", "b", "a"], 401))

    def test_bedrock_says_how_long_to_wait(self):
        error = urllib.error.HTTPError("https://x.example", 429, "slow", {"Retry-After": "7"}, io.BytesIO(b"{}"))
        for call in (lambda: bedrock._post_bedrock("https://x.example", headers={}, body={}, timeout=1),
                     lambda: bedrock._open_bedrock_event_stream("https://x.example", headers={}, body={}, timeout=1)):
            with patch("urllib.request.urlopen", side_effect=error), self.assertRaises(ProviderError) as refused:
                call()
            self.assertEqual(refused.exception.retry_after, 7)

    def test_a_lost_connection_is_a_provider_error(self):
        """So the retry and the next model can take over."""
        def reads(_response):
            yield b"data: {}\n"
            raise ConnectionResetError("reset")

        with socket.create_server(("127.0.0.1", 0)) as listener:
            url = f"http://127.0.0.1:{listener.getsockname()[1]}/"

            def drop():
                for _call in range(3):
                    listener.accept()[0].close()

            threading.Thread(target=drop, daemon=True).start()
            dropped = [url, url, url]
            calls = [lambda u: providers._post_json(u, headers={}, body={}, timeout=5),
                     lambda u: providers._open_stream(u, headers={}, body={}, timeout=5),
                     lambda u: bedrock._post_bedrock(u, headers={}, body={}, timeout=5)]
            for call, address in zip(calls, dropped):
                with self.assertRaises(ProviderError) as lost:
                    call(address)
                self.assertEqual(lost.exception.reason, "network_error")
        for call in calls:
            with self.assertRaises(ProviderError) as refused:
                call(url)  # nobody listens now
            self.assertEqual(refused.exception.reason, "network_error")
        with self.assertRaises(ProviderError) as lost:
            list(providers._iter_sse_data(reads(None)))
        self.assertEqual(lost.exception.reason, "network_error")

    def test_an_answer_that_is_no_object_and_a_slow_connect(self):
        post = lambda module: (module._post_json if module is providers else module._post_bedrock)
        slow = urllib.error.URLError(socket.timeout("timed out"))
        for module in (providers, bedrock):
            for given, reason in ((slow, "timeout"), (urllib.error.URLError("refused"), "network_error"),
                                  (b"null", "malformed_response"), (b"[1]", "malformed_response"),
                                  (b"[" * 100_000, "malformed_response"), (b"{", "malformed_response")):
                more = {"side_effect": given} if isinstance(given, Exception) else {
                    "side_effect": lambda *_a, body=given, **_k: io.BytesIO(body)}
                with self.subTest(module=module.__name__, reason=reason), \
                        patch("urllib.request.urlopen", **more), self.assertRaises(ProviderError) as bad:
                    post(module)("https://x.example", headers={}, body={}, timeout=1)
                self.assertEqual(bad.exception.reason, reason)

    def test_openai_names_a_slow_connect_a_timeout(self):
        from puppetmaster.adapters.openai import OpenAIAdapter

        for error, failure in ((urllib.error.URLError(socket.timeout("timed out")), "timeout"),
                               (socket.timeout("timed out"), "timeout"),
                               (urllib.error.URLError("refused"), "network_error")):
            task = Task("j", "r", "look", payload={"openai_api_key": "sk-test", "disable_codegraph": True})
            with self.subTest(error=error), patch("urllib.request.urlopen", side_effect=error):
                receipt = OpenAIAdapter().run(task, "goal", "w")[0].payload
            self.assertEqual((receipt["result"], receipt["failure"]), ("failed", failure))

    def test_openai_answers_without_text(self):
        from puppetmaster.adapters.openai import OpenAIAdapter

        for choice, result, failure in (
            ({"message": None, "finish_reason": "stop"}, "degraded", "empty_or_unstructured_openai_result"),
            ({"message": {"content": ""}, "finish_reason": "content_filter"}, "failed", "unexpected_finish_reason"),
        ):
            class Answer(io.BytesIO):
                getcode = lambda self: 200

            task = Task("j", "r", "look", payload={"openai_api_key": "sk-test", "disable_codegraph": True})
            with self.subTest(failure=failure), patch(
                    "urllib.request.urlopen", return_value=Answer(json.dumps({"choices": [choice]}).encode())):
                receipt = OpenAIAdapter().run(task, "goal", "w")[0].payload
            self.assertEqual((receipt["result"], receipt["failure"]), (result, failure))

    def test_a_limit_for_a_short_time_is_no_spent_quota(self):
        for text, spent in (("quota: 5 per 1.5 seconds", False), ("quota: 5 per 60s", False),
                            ("quota per 5-minute window", False), ("quota: 2 per 1M tokens", True), ("quota: 60 requests a minute", False), ("quota: 5 per 60000 ms", False), ("quota: 2 per 1m input tokens", True), ("quota exceeded for this month", True)):
            with self.subTest(text=text):
                self.assertIs(_is_spent_quota(ProviderError("x", reason="r", status=429, body=text)), spent)


if __name__ == "__main__":
    unittest.main()
