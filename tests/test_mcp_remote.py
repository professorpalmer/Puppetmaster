"""Tests for the remote (streamable HTTP) MCP transport."""

from __future__ import annotations

import json
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Optional
from unittest.mock import patch

from puppetmaster.mcp_remote import (
    RemoteMcpConfig,
    build_server,
    config_from_env_and_args,
    connector_snippet,
    generate_token,
    handle_remote_message,
    origin_allowed,
    resolve_scope,
    resolve_token,
    token_matches,
)


class TokenAndScopeUnitTests(unittest.TestCase):

    def test_token_matches_uses_constant_time_compare(self) -> None:
        token = generate_token()
        self.assertTrue(token_matches(token, token))
        self.assertFalse(token_matches("nope", token))
        self.assertFalse(token_matches(None, token))
        self.assertFalse(token_matches(token, ""))
        self.assertFalse(token_matches("caf\xe9", token))
        self.assertFalse(token_matches(token + "\udcff", token))
        self.assertTrue(token_matches("caf\xe9", "caf\xe9"))

    def test_resolve_token_precedence(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "token.txt"
            path.write_text("from-file\n", encoding="utf-8")
            self.assertEqual(
                resolve_token(explicit="flag", token_file=str(path), env={"PUPPETMASTER_MCP_TOKEN": "env"}),
                "flag",
            )
            self.assertEqual(
                resolve_token(explicit=None, token_file=str(path), env={"PUPPETMASTER_MCP_TOKEN": "env"}),
                "from-file",
            )
            self.assertEqual(
                resolve_token(explicit=None, token_file=None, env={"PUPPETMASTER_MCP_TOKEN": "env"}),
                "env",
            )
            self.assertEqual(resolve_token(explicit=None, token_file=None, env={}), "")

    def test_resolve_scope_defaults_supervise(self) -> None:
        self.assertEqual(resolve_scope(explicit=None, env={}), "supervise")
        self.assertEqual(resolve_scope(explicit="IMPLEMENT", env={}), "implement")
        self.assertEqual(
            resolve_scope(explicit=None, env={"PUPPETMASTER_MCP_REMOTE_SCOPE": "implement"}),
            "implement",
        )

    def test_prefer_sse_only_when_json_absent(self) -> None:
        from puppetmaster.mcp_remote import prefer_sse_response

        self.assertFalse(prefer_sse_response("application/json, text/event-stream"))
        self.assertFalse(prefer_sse_response("text/event-stream, application/json"))
        self.assertFalse(prefer_sse_response("application/json"))
        self.assertFalse(prefer_sse_response(""))
        self.assertFalse(prefer_sse_response(None))
        self.assertFalse(prefer_sse_response("*/*"))
        self.assertTrue(prefer_sse_response("text/event-stream"))

    def test_origin_allowlist(self) -> None:
        self.assertTrue(origin_allowed(None, ()))
        self.assertTrue(origin_allowed("http://127.0.0.1:3000", ()))
        self.assertTrue(origin_allowed("https://localhost:5173", ()))
        self.assertTrue(origin_allowed("http://[::1]:3000", ()))
        self.assertFalse(origin_allowed("http://127.0.0.1.evil.com", ()))
        self.assertFalse(origin_allowed("https://localhost.evil.com", ()))
        self.assertFalse(origin_allowed("https://localhostfoo", ()))
        self.assertFalse(origin_allowed("https://evil.example", ()))
        self.assertTrue(origin_allowed("https://evil.example", ("*",)))
        self.assertTrue(origin_allowed("https://app.example", ("https://app.example",)))
        self.assertFalse(origin_allowed("https://other.example", ("https://app.example",)))

    def test_config_from_env_generates_token(self) -> None:
        config, generated = config_from_env_and_args(
            env={}, generate_if_missing=True
        )
        self.assertTrue(generated)
        self.assertTrue(config.token)
        self.assertEqual(config.scope, "supervise")

    def test_connector_snippet(self) -> None:
        snippet = connector_snippet(base_url="http://127.0.0.1:8743", token="secret")
        self.assertEqual(snippet["url"], "http://127.0.0.1:8743/mcp")
        self.assertEqual(snippet["headers"]["Authorization"], "Bearer secret")
        self.assertEqual(snippet["transport"], "streamable-http")


class HandleRemoteMessageTests(unittest.TestCase):

    def test_tools_call_denied_outside_scope(self) -> None:
        for blocked_name in (
            "puppetmaster_start_implement",
            "puppetmaster_start_prewalk",
            "puppetmaster_dashboard",
            "puppetmaster_mcp_cleanup",
            "puppetmaster_gate",
        ):
            response = handle_remote_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": blocked_name,
                        "arguments": {"goal": "nope"},
                    },
                },
                scope="supervise",
            )
            assert response is not None
            result = response["result"]
            self.assertTrue(result.get("isError"))
            body = json.loads(result["content"][0]["text"])
            self.assertEqual(body["code"], "remote_scope_denied")
            self.assertEqual(body["tool"], blocked_name)

    def test_remote_tool_to_json_compacts_schema(self) -> None:
        from types import SimpleNamespace

        from puppetmaster.mcp_remote import (
            REMOTE_PROPERTY_DESCRIPTION_MAX,
            REMOTE_TOOL_DESCRIPTION_MAX,
            remote_tool_to_json,
        )

        long_tool_desc = "T" * (REMOTE_TOOL_DESCRIPTION_MAX + 40)
        long_prop_desc = "P" * (REMOTE_PROPERTY_DESCRIPTION_MAX + 40)
        tool = SimpleNamespace(
            name="demo_tool",
            description=long_tool_desc,
            input_schema={
                "type": "object",
                "properties": {
                    "goal": {
                        "type": "string",
                        "description": long_prop_desc,
                        "$comment": "strip me",
                    },
                    "cwd": {"type": "string", "description": "ok"},
                },
                "required": ["goal", "missing_required"],
                "$defs": {"x": {"type": "string"}},
                "examples": [{"goal": "x"}],
            },
        )
        listed = remote_tool_to_json(tool)
        self.assertEqual(listed["name"], "demo_tool")
        self.assertLessEqual(len(listed["description"]), REMOTE_TOOL_DESCRIPTION_MAX)
        self.assertTrue(listed["description"].endswith("..."))
        schema = listed["inputSchema"]
        self.assertEqual(schema.get("additionalProperties"), False)
        self.assertNotIn("$defs", schema)
        self.assertNotIn("examples", schema)
        self.assertEqual(schema["required"], ["goal"])
        self.assertNotIn("$comment", schema["properties"]["goal"])
        self.assertLessEqual(
            len(schema["properties"]["goal"]["description"]),
            REMOTE_PROPERTY_DESCRIPTION_MAX,
        )


class _RemoteServerHarness:
    """Spin up the remote MCP server on an ephemeral port for HTTP tests."""

    def __init__(self, config: RemoteMcpConfig) -> None:
        config.port = 0  # ephemeral
        self.server, self.state = build_server(config)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_RemoteServerHarness":
        self.thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(
        self,
        method: str,
        path: str,
        *,
        body: Optional[Any] = None,
        headers: Optional[dict[str, str]] = None,
        token: Optional[str] = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        payload = None if body is None else json.dumps(body).encode("utf-8")
        # Prefer JSON in unit tests that assert on raw JSON bodies; e2e covers SSE.
        hdrs = {"Accept": "application/json"}
        if headers:
            hdrs.update(headers)
        if token is not None:
            hdrs["Authorization"] = f"Bearer {token}"
        if payload is not None:
            hdrs["Content-Type"] = "application/json"
            hdrs["Content-Length"] = str(len(payload))
        conn.request(method, path, body=payload, headers=hdrs)
        response = conn.getresponse()
        data = response.read()
        resp_headers = {k.lower(): v for k, v in response.getheaders()}
        status = response.status
        conn.close()
        return status, resp_headers, data


class RemoteHttpTransportTests(unittest.TestCase):

    def test_mcp_requires_bearer(self) -> None:
        config = RemoteMcpConfig(token="secret-token")
        with _RemoteServerHarness(config) as harness:
            status, headers, raw = harness.request(
                "POST",
                "/mcp",
                body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            self.assertEqual(status, 401)
            self.assertIn("www-authenticate", headers)
            payload = json.loads(raw.decode("utf-8"))
            self.assertEqual(payload["error"], "unauthorized")

    def test_x_puppetmaster_token_header(self) -> None:
        token = "alt-header-token"
        config = RemoteMcpConfig(token=token)
        with _RemoteServerHarness(config) as harness:
            status, init_headers, _ = harness.request(
                "POST",
                "/mcp",
                headers={"X-Puppetmaster-Token": token},
                body={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
                },
            )
            self.assertEqual(status, 200)
            status, _, raw = harness.request(
                "POST",
                "/mcp",
                headers={
                    "X-Puppetmaster-Token": token,
                    "Mcp-Session-Id": init_headers["mcp-session-id"],
                },
                body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
            self.assertEqual(status, 200)
            self.assertIn("result", json.loads(raw.decode("utf-8")))

    def test_origin_denied(self) -> None:
        token = "secret-token"
        config = RemoteMcpConfig(token=token, allow_origins=("https://allowed.example",))
        with _RemoteServerHarness(config) as harness:
            status, _, raw = harness.request(
                "POST",
                "/mcp",
                token=token,
                headers={"Origin": "https://evil.example"},
                body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            self.assertEqual(status, 403)
            self.assertEqual(json.loads(raw.decode("utf-8"))["error"], "origin_denied")

    def test_tools_call_doctor_through_http(self) -> None:
        token = "secret-token"
        config = RemoteMcpConfig(token=token, scope="supervise")
        fake_doctor = {
            "content": [{"type": "text", "text": json.dumps({"ok": True})}],
        }
        with _RemoteServerHarness(config) as harness:
            status, init_headers, _ = harness.request(
                "POST",
                "/mcp",
                token=token,
                body={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
                },
            )
            self.assertEqual(status, 200)
            with patch("puppetmaster.mcp_server.call_tool", return_value=fake_doctor):
                status, _, raw = harness.request(
                    "POST",
                    "/mcp",
                    token=token,
                    headers={"Mcp-Session-Id": init_headers["mcp-session-id"]},
                    body={
                        "jsonrpc": "2.0",
                        "id": 9,
                        "method": "tools/call",
                        "params": {"name": "puppetmaster_doctor", "arguments": {}},
                    },
                )
            self.assertEqual(status, 200)
            payload = json.loads(raw.decode("utf-8"))
            self.assertEqual(payload["id"], 9)
            self.assertIn("result", payload)


if __name__ == "__main__":
    unittest.main()
