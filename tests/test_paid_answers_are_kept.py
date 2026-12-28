"""Faults around a paid model call that the last audit of 1.59.0 found."""
from __future__ import annotations

import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from puppetmaster import bedrock, providers
from puppetmaster.adapters import agentic
from puppetmaster.models import Task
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


if __name__ == "__main__":
    unittest.main()
