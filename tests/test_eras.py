"""Both protocol eras over stdio, as one server process serves them.

The first message picks the era: ``initialize`` starts a 2025-11-25 handshake
session, and a request whose ``_meta`` names ``2026-07-28`` is served sessionless
(``server/discover`` advertises it). Each test talks raw JSON-RPC to
``python -m sunrun_mcp.server`` and waits for every response before closing stdin,
and asserts only what the spec defines and FastMCP sends:

* 2025-11-25 lifecycle: https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle
* 2026-07-28 discovery: https://modelcontextprotocol.io/specification/2026-07-28/server/discover
* ``ping`` is removed in 2026-07-28 (SEP-2575):
  https://modelcontextprotocol.io/specification/2026-07-28/changelog
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from queue import Empty, Queue
from typing import Any

import pytest

from scripts.check_tool_contract import DEFAULT_TOOLS

LEGACY = "2025-11-25"
MODERN = "2026-07-28"
CLIENT_INFO = {"name": "pytest-eras-client", "version": "1.0.0"}
MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientInfo": CLIENT_INFO,
    "io.modelcontextprotocol/clientCapabilities": {},
}
TIMEOUT_S = 15


class StdioServer:
    """One ``sunrun_mcp.server`` stdio process driven one request at a time."""

    def __init__(self, proc: subprocess.Popen[str]) -> None:
        self._proc = proc
        self._lines: Queue[str] = Queue()
        self._next_id = 0
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        assert self._proc.stdout is not None
        for line in self._proc.stdout:
            if line.strip():
                self._lines.put(line)

    def _send(self, message: dict[str, Any]) -> None:
        assert self._proc.stdin is not None
        self._proc.stdin.write(json.dumps(message) + "\n")
        self._proc.stdin.flush()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send one request and return the response with the same id."""
        self._next_id += 1
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)
        while True:
            try:
                line = self._lines.get(timeout=TIMEOUT_S)
            except Empty:
                pytest.fail(f"No response to {method} within {TIMEOUT_S}s")
            response: dict[str, Any] = json.loads(line)
            if response.get("id") == self._next_id:
                return response


@contextmanager
def stdio_server() -> Iterator[StdioServer]:
    proc = subprocess.Popen(
        [sys.executable, "-m", "sunrun_mcp.server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        yield StdioServer(proc)
    finally:
        assert proc.stdin is not None
        proc.stdin.close()
        try:
            proc.wait(timeout=TIMEOUT_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


@contextmanager
def legacy_session() -> Iterator[tuple[StdioServer, dict[str, Any]]]:
    """A 2025-11-25 session: ``initialize``, then ``notifications/initialized``."""
    with stdio_server() as srv:
        init = srv.request(
            "initialize",
            {"protocolVersion": LEGACY, "capabilities": {}, "clientInfo": CLIENT_INFO},
        )
        srv.notify("notifications/initialized")
        yield srv, init


def modern_params(**params: Any) -> dict[str, Any]:
    """Request params for the sessionless 2026-07-28 era (version and caps in ``_meta``)."""
    return {**params, "_meta": MODERN_META}


def test_legacy_initialize_negotiates_2025_11_25() -> None:
    with legacy_session() as (_, init):
        result = init["result"]
        assert result["protocolVersion"] == LEGACY
        assert result["serverInfo"]["name"] == "sunrun-mcp"
        assert "tools" in result["capabilities"]


def test_modern_server_discover_advertises_2026_07_28() -> None:
    with stdio_server() as srv:
        response = srv.request("server/discover", modern_params())
        result = response["result"]
        assert MODERN in result["supportedVersions"]
        assert "tools" in result["capabilities"]
        assert result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "sunrun-mcp"


def test_ping_answered_on_legacy_era() -> None:
    with legacy_session() as (srv, _):
        assert srv.request("ping") == {"jsonrpc": "2.0", "id": 2, "result": {}}


def test_ping_refused_on_modern_era() -> None:
    """2026-07-28 removes ``ping``, so it is an unknown method (JSON-RPC -32601)."""
    with stdio_server() as srv:
        response = srv.request("ping", modern_params())
        assert "result" not in response
        assert response["error"]["code"] == -32601


def _tools(response: dict[str, Any]) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = response["result"]["tools"]
    return tools


def test_tools_list_is_stable_across_eras_and_calls() -> None:
    """Both eras list the same tools, with the same definitions, in the same order."""
    with legacy_session() as (srv, _):
        legacy = [_tools(srv.request("tools/list")) for _ in range(2)]
    with stdio_server() as srv:
        modern = [_tools(srv.request("tools/list", modern_params())) for _ in range(2)]

    names = [tool["name"] for tool in legacy[0]]
    assert sorted(names) == sorted(DEFAULT_TOOLS)
    assert legacy[0] == legacy[1]
    assert modern[0] == modern[1]
    assert modern[0] == legacy[0]
