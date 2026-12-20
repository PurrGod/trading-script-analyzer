"""Minimal MCP Streamable-HTTP client (initialize + tools/call).

GEXfocus exposes a remote MCP server at mcp.gexfocus.app/mcp. This client
speaks the subset we need over plain JSON-RPC/SSE so the context window can
pull structured macro/calendar data on demand — no mcp-remote bridge, no
extra process. Only read tools are called; nothing here writes to the vendor.
"""

from __future__ import annotations

import json
import threading

import httpx

DEFAULT_URL = "https://mcp.gexfocus.app/mcp"
PROTOCOL_VERSION = "2025-06-18"
_CLIENT_LOCK = threading.Lock()
_CLIENTS: dict[tuple[str, str, float], McpClient] = {}


class McpError(RuntimeError):
    """Any failure talking to the MCP server (auth, transport, denied tool)."""


def _first_json_line(text: str) -> dict | None:
    """Streamable HTTP replies arrive as SSE; the payload is the data: line(s)."""
    for line in text.splitlines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload:
                try:
                    return json.loads(payload)
                except ValueError:
                    continue
    # Some servers answer a POST with a bare JSON body instead of SSE.
    try:
        return json.loads(text)
    except ValueError:
        return None


class McpClient:
    """Thread-safe MCP Streamable-HTTP client that reuses its session.

    Reusing `Mcp-Session-Id` cuts per-call HTTP traffic by 3x (no repeated
    initialize + notifications/initialized handshake on every poll). If the
    server expires a session, the client re-initializes once automatically.
    """

    def __init__(self, api_key: str, url: str = DEFAULT_URL, timeout: float = 30.0):
        if not api_key:
            raise McpError("no MCP api key configured")
        self.api_key = api_key
        self.url = url
        self.timeout = timeout
        self._session: str | None = None
        self._lock = threading.Lock()
        self._http: httpx.Client | None = None

    def _client(self) -> httpx.Client:
        if self._http is None or self._http.is_closed:
            self._http = httpx.Client(timeout=self.timeout)
        return self._http

    def close(self) -> None:
        with self._lock:
            if self._http is not None and not self._http.is_closed:
                self._http.close()
            self._http = None
            self._session = None

    def _headers(self) -> dict:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self.api_key}",
        }
        if self._session:
            h["Mcp-Session-Id"] = self._session
        return h

    def _request(self, client: httpx.Client, method: str, params: dict | None,
                 *, notify: bool = False, rid: int = 1) -> dict | None:
        body: dict = {"jsonrpc": "2.0", "method": method}
        if not notify:
            body["id"] = rid
        if params is not None:
            body["params"] = params
        resp = client.post(self.url, headers=self._headers(), json=body)
        sid = resp.headers.get("mcp-session-id")
        if sid:
            self._session = sid
        if resp.status_code == 401:
            raise McpError("MCP unauthorized (check the API key)")
        if notify:
            return None
        data = _first_json_line(resp.text)
        if data is None:
            raise McpError(f"MCP empty reply for {method} (HTTP {resp.status_code})")
        if "error" in data:
            raise McpError(f"MCP error on {method}: {data['error']}")
        return data.get("result")

    def initialize(self, client: httpx.Client) -> None:
        self._session = None
        self._request(client, "initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "scalpmaster-v3", "version": "1.0"},
        })
        self._request(client, "notifications/initialized", None, notify=True)

    def _call_with_session(self, method: str, params: dict | None) -> dict | None:
        with self._lock:
            client = self._client()
            if not self._session:
                self.initialize(client)
            try:
                return self._request(client, method, params)
            except (McpError, httpx.HTTPError):
                # Session may have expired server-side: re-initialize once.
                self.initialize(client)
                return self._request(client, method, params)

    def call_tool(self, name: str, arguments: dict | None = None) -> dict | list:
        """Call a tool and return its parsed content (JSON when the tool sends JSON)."""
        result = self._call_with_session(
            "tools/call", {"name": name, "arguments": arguments or {}})
        content = (result or {}).get("content") or []
        text = ""
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                text += part.get("text") or ""
        if not text:
            raise McpError(f"tool {name} returned no text content")
        try:
            parsed = json.loads(text)
        except ValueError:
            return {"text": text}
        if isinstance(parsed, dict) and str(parsed.get("acceso", "")).lower() == "denegado":
            raise McpError(f"tool {name} denied: {parsed.get('mensaje', 'inactive key')}")
        return parsed

    def list_tool_schemas(self) -> list[dict]:
        """Raw tool definitions (name, description, inputSchema)."""
        result = self._call_with_session("tools/list", None)
        return list((result or {}).get("tools", []))

    def list_tools(self) -> list[str]:
        return [t.get("name", "") for t in self.list_tool_schemas()]


def get_client(api_key: str, url: str = DEFAULT_URL, timeout: float = 30.0) -> McpClient:
    """Shared session-reusing McpClient keyed by (api_key, url, timeout)."""
    key = (api_key, url, float(timeout))
    with _CLIENT_LOCK:
        client = _CLIENTS.get(key)
        if client is None:
            client = McpClient(api_key, url=url, timeout=timeout)
            _CLIENTS[key] = client
        return client
