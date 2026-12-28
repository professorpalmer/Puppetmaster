"""``allow_web`` works with each adapter that has a web, and is refused with the others."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from puppetmaster.adapters.claude_code import implement_allowed_tools
from puppetmaster.adapters.codex import CodexAdapter
from puppetmaster.adapters.hermes import _toolsets
from puppetmaster.adapters.registry import has_web_access
from puppetmaster.model_registry import ModelSpec
from puppetmaster.models import Task
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.router import NoEligibleModelError, route_task, signals_from_worker_spec
from puppetmaster.store_factory import create_store
from puppetmaster.workers import WorkerSpec


class WebForEachAdapterTests(unittest.TestCase):
    def test_claude_code_gets_a_rule_for_both_web_tools(self) -> None:
        tools = implement_allowed_tools({"allow_web": True}, write_capable=False)
        self.assertEqual(tools, ["Read", "Grep", "Glob", "WebSearch", "WebFetch"])
        for own, tools in ((["Read", "WebSearch"], ["Read", "WebSearch", "WebFetch"]),
                           ("Bash(grep 'a,b':*), WebFetch", "Bash(grep 'a,b':*), WebFetch,WebSearch"),
                           ("Read,Bash(echo (x) WebFetch),mcp__a__WebSearch",
                            "Read,Bash(echo (x) WebFetch),mcp__a__WebSearch,WebSearch,WebFetch"),
                           (["WebFetch(domain:a.example)"], ["WebFetch(domain:a.example)", "WebSearch"]),
                           ("", "WebSearch,WebFetch")):
            self.assertEqual(implement_allowed_tools({"allow_web": True, "allowed_tools": own}, write_capable=False), tools)
        self.assertNotIn("WebSearch", implement_allowed_tools({"allow_web": "false"}, write_capable=False))

    def test_codex_searches_the_live_web_read_only_and_with_no_repository(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            def command(**payload):
                task = Task("job", "research", "Find it", adapter="codex",
                            payload={"cwd": folder, "disable_codegraph": True, **payload})
                adapter = CodexAdapter()
                return adapter._prepare_cli_invocation(task, "goal", "w", Path(folder), "codex").command

            web = command(allow_web=True, read_only=True)
            self.assertIn('web_search="live"', web)
            self.assertIn("--skip-git-repo-check", web)
            self.assertEqual(web[web.index("--sandbox") + 1], "read-only")
            self.assertNotIn('web_search="live"', command())

    def test_hermes_gets_its_web_tools_also_with_an_own_list(self) -> None:
        self.assertEqual(_toolsets({"allow_web": True, "toolsets": "file"}, "file,web"), ["file", "web"])
        for default in ("", None, "file,Web"):  # No list is the full set of Hermes.
            self.assertEqual(_toolsets({"allow_web": True, "toolsets": default}, "file,web"), default)
        self.assertEqual(_toolsets({"toolsets": "file"}, "file,web"), "file")

    def test_an_adapter_with_no_web_is_refused_before_a_start(self) -> None:
        self.assertEqual([n for n in ("agentic", "claude-code", "codex", "hermes", "shell") if not has_web_access(n)], [])
        with tempfile.TemporaryDirectory() as folder:
            store = create_store("sqlite", Path(folder))
            job = store.create_job("research")
            for name in ("openai", "local", "fx", "cursor", "antigravity"):
                with patch("puppetmaster.platform_lock.is_adapter_enabled", return_value=True), \
                        self.assertRaisesRegex(ValueError, "cannot; use one of: agentic, claude-code, codex, hermes"):
                    Orchestrator(store)._create_tasks(job, [WorkerSpec("r", "Find it", adapter=name, payload={"allow_web": True})])
            self.assertEqual(store.list_tasks(job.id), [])

    def test_the_router_picks_only_an_adapter_with_a_web(self) -> None:
        def model(name, adapter, capability):
            return ModelSpec(id=name, adapter=adapter, adapter_model_name=name, capability_score=capability,
                             input_per_mtok_usd=1.0, output_per_mtok_usd=1.0, billing="api")
        spec = WorkerSpec("r", "Find it", payload={"allow_web": True, "allowed_adapters": ["fx", "codex"]})
        signals = signals_from_worker_spec(spec)
        both = [model("a", "fx", 90), model("b", "codex", 90)]
        self.assertEqual(route_task(signals, both).model.id, "b")
        with self.assertRaisesRegex(NoEligibleModelError, "can search the web"):
            route_task(signals, both[:1])


if __name__ == "__main__":
    unittest.main()
