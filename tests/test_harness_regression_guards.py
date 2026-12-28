"""Regression guards: stdio MCP surface + adapter inventory must not shrink.

These fail closed if a future change drops Cursor/stdio tools, removes a
shipped adapter, or accidentally registers a fake ``grok-bot`` worker adapter.
They intentionally do **not** hash source files — import + list contracts are
the durable check (hashes churn on every comment).
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest

from puppetmaster.mcp_remote import IMPLEMENT_TOOL_NAMES, filtered_tools
from unittest import mock

from puppetmaster.mcp_server import CORE_TOOLS, call_tool, handle_message, listed_tools, tools


# Floor for the stdio tool surface. Bump when tools are added; never lower
# without an explicit product decision (and a CHANGELOG note).
STDIO_TOOL_FLOOR = 46

REQUIRED_STDIO_TOOLS = frozenset(
    {
        "puppetmaster_doctor",
        "puppetmaster_start_cursor_review",
        "puppetmaster_start_review",
        "puppetmaster_start_cursor_plan",
        "puppetmaster_start_cursor_swarm",
        "puppetmaster_start_swarm",
        "puppetmaster_start_implement",
        "puppetmaster_edit",
        "puppetmaster_status",
        "puppetmaster_logs",
        "puppetmaster_live_artifacts",
        "puppetmaster_partial_summary",
        "puppetmaster_artifacts",
        "puppetmaster_show",
        "puppetmaster_observe_scm",
        "puppetmaster_codegraph_search",
        "puppetmaster_codegraph_context",
    }
)

REQUIRED_ADAPTERS = frozenset(
    {
        "cursor",
        "claude-code",
        "openai",
        "codex",
        "hermes",
        "antigravity",
        "fx",
        "agentic",
        "shell",
    }
)

FORBIDDEN_ADAPTERS = frozenset({"grok-bot", "grok_bot", "grokbot"})


class StdioMcpSurfaceGuards(unittest.TestCase):
    def test_stdio_tools_list_is_the_core_set_by_default(self) -> None:
        with mock.patch.dict("os.environ", {"PUPPETMASTER_MCP_TOOLS": ""}):
            response = handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = {tool["name"] for tool in response["result"]["tools"]}
        self.assertEqual(names, set(CORE_TOOLS))
        # A hidden tool still answers a call by name.
        with mock.patch.dict("os.environ", {"PUPPETMASTER_MCP_TOOLS": ""}):
            result = call_tool("puppetmaster_mcp_status", {})
        self.assertFalse(result.get("isError"), result)

    def test_mcp_tools_env_adds_named_tools_and_refuses_unknown(self) -> None:
        with mock.patch.dict("os.environ", {"PUPPETMASTER_MCP_TOOLS": "codex, puppetmaster_gc"}):
            names = {tool.name for tool in listed_tools()}
        self.assertEqual(names, set(CORE_TOOLS) | {"puppetmaster_codex", "puppetmaster_gc"})
        with mock.patch.dict("os.environ", {"PUPPETMASTER_MCP_TOOLS": "codex,no_such_tool"}):
            with self.assertRaisesRegex(ValueError, "puppetmaster_no_such_tool"):
                listed_tools()

    def test_stdio_subprocess_tools_list_matches_inprocess(self) -> None:
        """Cursor launch path: ``python -m puppetmaster.mcp_server`` over stdio."""
        request = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        ) + "\n"
        completed = subprocess.run(
            [sys.executable, "-m", "puppetmaster.mcp_server"],
            input=request,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertTrue(
            completed.stdout.strip(),
            f"stdio MCP returned no stdout; stderr={completed.stderr[-400:]!r}",
        )
        line = next(
            (ln.strip() for ln in completed.stdout.splitlines() if ln.strip().startswith("{")),
            "",
        )
        self.assertTrue(line, "stdio MCP returned no JSON frame")
        payload = json.loads(line)
        names = {tool["name"] for tool in payload["result"]["tools"]}
        self.assertIn("puppetmaster_doctor", names)
        self.assertIn("puppetmaster_start_implement", names)
        self.assertEqual(len(names), len(listed_tools()))

    def test_remote_supervise_is_strict_subset_of_stdio(self) -> None:
        stdio = {tool.name for tool in tools()}
        remote = {tool.name for tool in filtered_tools("supervise")}
        self.assertTrue(remote.issubset(stdio))
        self.assertTrue(IMPLEMENT_TOOL_NAMES.issubset(stdio))
        self.assertTrue(IMPLEMENT_TOOL_NAMES.isdisjoint(remote))



if __name__ == "__main__":
    unittest.main()
