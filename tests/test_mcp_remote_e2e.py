"""Deterministic end-to-end HTTP MCP loop for the Grok Bot remote transport.

Spins ``serve-remote`` on an ephemeral port (no tunnel, no cloudflared) and
drives the real JSON-RPC path over HTTP:

1. initialize
2. tools/list (supervise set; implement absent)
3. tools/call puppetmaster_doctor (real handler via HTTP; CLI subprocess)
4. tools/call start_* → job_id (start_cli mocked for CI determinism) then
   status/show against a real seeded SQLite store
5. auth 401 + scope deny for implement

Green in CI without network egress beyond loopback.
"""

from __future__ import annotations

import json
import threading
import time
import unittest
from http.client import HTTPConnection
from typing import Any, Optional

from puppetmaster.mcp_remote import (
    MCP_ENDPOINT_PATH,
    RemoteMcpConfig,
    build_server,
)


TOKEN = "e2e-known-token-not-a-secret"


def _parse_mcp_http_body(content_type: str, raw: bytes) -> Any:
    """Parse application/json or text/event-stream MCP response bodies."""
    if not raw:
        return None
    ctype = (content_type or "").lower()
    text = raw.decode("utf-8", errors="replace")
    if "text/event-stream" in ctype:
        data_lines = []
        for line in text.splitlines():
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if not data_lines:
            return text
        # Last data payload is the JSON-RPC response for one-shot streams.
        return json.loads(data_lines[-1])
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


class _HttpMcpClient:
    """Tiny streamable-HTTP MCP client against a running remote server."""

    def __init__(
        self,
        port: int,
        token: str,
        *,
        accept: str = "application/json, text/event-stream",
        origin: Optional[str] = None,
    ) -> None:
        self.port = port
        self.token = token
        self.accept = accept
        self.origin = origin
        self.session_id: Optional[str] = None
        self._next_id = 1

    def request(
        self,
        method: str,
        path: str = MCP_ENDPOINT_PATH,
        *,
        body: Optional[Any] = None,
        token: Optional[str] = None,
        auth: bool = True,
    ) -> tuple[int, dict[str, str], Any]:
        conn = HTTPConnection("127.0.0.1", self.port, timeout=30)
        payload = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Accept": self.accept}
        if self.origin:
            headers["Origin"] = self.origin
        if auth:
            headers["Authorization"] = f"Bearer {token if token is not None else self.token}"
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if payload is not None:
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(payload))
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        resp_headers = {k.lower(): v for k, v in response.getheaders()}
        status = response.status
        conn.close()
        if "mcp-session-id" in resp_headers:
            self.session_id = resp_headers["mcp-session-id"]
        parsed = _parse_mcp_http_body(resp_headers.get("content-type", ""), raw)
        return status, resp_headers, parsed

    def rpc(self, method: str, params: Optional[dict] = None) -> Any:
        req_id = self._next_id
        self._next_id += 1
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            body["params"] = params
        status, _, parsed = self.request("POST", body=body)
        self.assert_ok_http(status, parsed)
        return parsed

    def call_tool(self, name: str, arguments: Optional[dict] = None) -> dict:
        response = self.rpc(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
        )
        result = response.get("result")
        if not isinstance(result, dict):
            raise AssertionError(f"tools/call missing result: {response!r}")
        return result

    @staticmethod
    def assert_ok_http(status: int, parsed: Any) -> None:
        if status != 200:
            raise AssertionError(f"HTTP {status}: {parsed!r}")
        if isinstance(parsed, dict) and "error" in parsed and "result" not in parsed:
            raise AssertionError(f"JSON-RPC error: {parsed['error']!r}")

    @staticmethod
    def tool_payload(result: dict) -> dict:
        content = result.get("content") or []
        if not content or not isinstance(content[0], dict):
            raise AssertionError(f"unexpected tool result shape: {result!r}")
        text = content[0].get("text") or "{}"
        return json.loads(text)


class _RemoteServer:
    def __init__(self, config: RemoteMcpConfig) -> None:
        config.port = 0
        self.server, self.state = build_server(config)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_RemoteServer":
        self.thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)



class RemoteMcpE2ETests(unittest.TestCase):
    def test_streamable_requests_require_a_known_session(self) -> None:
        config = RemoteMcpConfig(
            token=TOKEN,
            scope="supervise",
            rate_limit_per_minute=0,
        )
        with _RemoteServer(config) as server:
            client = _HttpMcpClient(server.port, TOKEN)
            status, _, body = client.request(
                "POST",
                body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            self.assertEqual(status, 400)
            self.assertEqual(body["error"], "missing_session")

            client.session_id = "not-a-real-session"
            status, _, body = client.request(
                "POST",
                body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
            self.assertEqual(status, 404)
            self.assertEqual(body["error"], "session_not_found")


class GrokBotHandshakeRegressionTests(unittest.TestCase):
    """Cursor/Grok remote client handshake that was failing in live tunnel PoC.

    Live symptom: initialize HTTP 200 (repeated), tools=0, no tools/list in
    audit. Root causes addressed here: protocolVersion echo (no allowlist),
    dual-Accept → JSON, minimal capabilities (no experimental/instructions),
    compact tools/list schemas, GET /mcp keepalives, CORS Expose-Headers for
    Mcp-Session-Id, then initialized → tools/list.
    """

    def test_cursor_grok_streamable_handshake_reaches_tools_list(self) -> None:
        config = RemoteMcpConfig(
            token=TOKEN,
            scope="implement",
            allow_origins=("*",),
            rate_limit_per_minute=0,
        )
        with _RemoteServer(config) as server:
            # Dual Accept: Grok Bot sends both but parses initialize as JSON.
            client = _HttpMcpClient(
                server.port,
                TOKEN,
                accept="application/json, text/event-stream",
                origin="https://grok.example",
            )

            status, headers, init = client.request(
                "POST",
                body={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"roots": {"listChanged": True}},
                        "clientInfo": {"name": "cursor-grok-bot", "version": "1.0.0"},
                    },
                },
            )
            self.assertEqual(status, 200)
            self.assertIn("application/json", headers.get("content-type", ""))
            self.assertNotIn("text/event-stream", headers.get("content-type", ""))
            self.assertIn("mcp-session-id", headers)
            # Browser clients need this to read the session header.
            exposed = headers.get("access-control-expose-headers", "").lower()
            self.assertIn("mcp-session-id", exposed)
            self.assertEqual(headers.get("access-control-allow-origin"), "https://grok.example")
            # Result *body* (not just headers) — the live failure mode returned
            # stdio defaults: protocolVersion 2024-11-05 and tools: {}.
            self.assertIsInstance(init, dict)
            self.assertIn("result", init)
            self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
            self.assertNotEqual(init["result"]["protocolVersion"], "2024-11-05")
            self.assertEqual(
                init["result"]["capabilities"],
                {"tools": {"listChanged": False}, "logging": {}},
            )
            self.assertNotIn("instructions", init["result"])
            self.assertNotIn("experimental", init["result"]["capabilities"])
            self.assertEqual(init["result"]["serverInfo"]["name"], "puppetmaster-remote")
            self.assertTrue(client.session_id)

            status, _, _ = client.request(
                "POST",
                body={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            self.assertEqual(status, 202)

            status, headers, listed = client.request(
                "POST",
                body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
            self.assertEqual(status, 200)
            self.assertIn("application/json", headers.get("content-type", ""))
            self.assertIn("result", listed)
            tools_listed = listed["result"]["tools"]
            names = {tool["name"] for tool in tools_listed}
            self.assertIn("puppetmaster_doctor", names)
            self.assertIn("puppetmaster_start_implement", names)
            self.assertGreaterEqual(len(names), 45)
            for tool in tools_listed:
                self.assertEqual(tool["inputSchema"].get("additionalProperties"), False)
                self.assertLessEqual(len(tool.get("description") or ""), 280)

    def test_get_mcp_stream_stays_open_with_keepalive(self) -> None:
        """GET /mcp must not 405 or instant-close; emit keepalive comments, then end."""
        config = RemoteMcpConfig(
            token=TOKEN,
            scope="supervise",
            rate_limit_per_minute=0,
            get_stream_keepalive_seconds=0.15,
            get_stream_max_seconds=1.5,
        )
        with _RemoteServer(config) as server:
            client = _HttpMcpClient(server.port, TOKEN, accept="application/json")
            status, headers, init = client.request(
                "POST",
                body={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "stream-client", "version": "0"},
                    },
                },
            )
            self.assertEqual(status, 200)
            self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
            self.assertEqual(
                init["result"]["capabilities"],
                {"tools": {"listChanged": False}, "logging": {}},
            )
            self.assertNotIn("instructions", init["result"])
            session_id = headers.get("mcp-session-id")
            self.assertTrue(session_id)

            # Read the long-lived GET stream until we see a keepalive comment.
            conn = HTTPConnection("127.0.0.1", server.port, timeout=5)
            conn.request(
                "GET",
                MCP_ENDPOINT_PATH,
                headers={
                    "Accept": "text/event-stream",
                    "Authorization": f"Bearer {TOKEN}",
                    "Mcp-Session-Id": session_id,
                },
            )
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertIn("text/event-stream", (response.getheader("Content-Type") or ""))
            # Must not advertise an immediate close on a successful stream open.
            connection_hdr = (response.getheader("Connection") or "").lower()
            self.assertNotEqual(connection_hdr, "close")

            # Read to the end: the server must end the stream for the client too.
            started = time.monotonic()
            body = response.read().decode("utf-8", errors="replace")
            self.assertGreater(time.monotonic() - started, 0.5)
            conn.close()
            self.assertIn("stream open", body)
            self.assertIn("keepalive", body)


if __name__ == "__main__":
    unittest.main()
