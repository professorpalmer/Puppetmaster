"""Marionette trackable-swarm MCP refuse (env-gated)."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from puppetmaster.mcp_server import call_tool


class TrackableSwarmMcpTests(unittest.TestCase):

    def test_call_tool_refuses_without_dispatch(self) -> None:
        with patch.dict("os.environ", {"MARIONETTE_TRACKABLE_SWARMS": "1"}, clear=False):
            result = call_tool(
                "puppetmaster_start_cursor_swarm",
                {"goal": "should refuse"},
            )
        self.assertTrue(result.get("isError"))
        body = json.loads(result["content"][0]["text"])
        self.assertIn("tracker-visible", body.get("error", "").lower())


if __name__ == "__main__":
    unittest.main()
