"""Protocol integration tests for MCPServer JSON-RPC initialization and tool discovery."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

import pytest
from fastmcp import Client

from scripts.check_tool_contract import DEFAULT_TOOLS
from sunrun_mcp.server import mcp


def _stdio_initialize(protocol_version: str) -> dict[str, Any]:
    """Send one ``initialize`` over stdio and return its response."""
    proc = subprocess.Popen(
        [sys.executable, "-m", "sunrun_mcp.server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    init_payload: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": protocol_version,
            "capabilities": {},
            "clientInfo": {"name": "pytest-protocol-client", "version": "1.0.0"},
        },
    }

    try:
        stdout_data, stderr_data = proc.communicate(
            input=json.dumps(init_payload) + "\n", timeout=10
        )
    except subprocess.TimeoutExpired:
        proc.kill()
        pytest.fail("Stdio initialization handshake timed out.")

    lines = [line.strip() for line in stdout_data.split("\n") if line.strip()]
    assert lines, f"No stdio response received from server. Stderr: {stderr_data}"

    response: dict[str, Any] = json.loads(lines[0])
    assert "result" in response, f"Invalid handshake response: {response}"
    assert response["result"]["serverInfo"]["name"] == "sunrun-mcp"
    return response


def test_stdio_initialize_handshake() -> None:
    """A 2025-11-25 ``initialize`` over stdio negotiates 2025-11-25."""
    response = _stdio_initialize("2025-11-25")
    assert response["result"]["protocolVersion"] == "2025-11-25"


def test_stdio_initialize_with_modern_version_falls_back_to_handshake() -> None:
    """``initialize`` is handshake-era only, so asking it for 2026-07-28 is answered with
    the newest handshake version, per the 2025-11-25 lifecycle rule that a server answers
    an unsupported requested version with one it supports. 2026-07-28 clients use
    ``server/discover`` instead (tests/test_eras.py).
    """
    response = _stdio_initialize("2026-07-28")
    assert response["result"]["protocolVersion"] == "2025-11-25"


@pytest.mark.asyncio
async def test_dynamic_tools_listing() -> None:
    """Verify MCPServer dynamically advertises tools with valid schemas and annotations."""
    tools = await mcp.list_tools()
    assert len(tools) > 0

    for tool in tools:
        assert tool.name
        assert tool.description
        assert (
            getattr(tool, "input_schema", None) is not None
            or getattr(tool, "parameters", None) is not None
        )

        assert tool.annotations is not None
        # Assert MCP 2.x annotation schema presence
        assert hasattr(tool.annotations, "read_only_hint")
        assert hasattr(tool.annotations, "destructive_hint")


@pytest.mark.asyncio
async def test_upstream_tools_declare_open_world() -> None:
    """Every real tool calls the upstream API, so it declares openWorldHint=True.

    FastMCP's catalog-only synthetic tools never leave the server and keep
    openWorldHint=False (profiles.READ_ONLY_ANNOTATIONS).
    """
    from sunrun_mcp.profiles import READ_ONLY_ANNOTATIONS

    tools = {tool.name: tool for tool in await mcp.list_tools()}
    assert set(tools) == DEFAULT_TOOLS
    for name, tool in tools.items():
        assert tool.annotations is not None, name
        assert tool.annotations.open_world_hint is True, name
    assert READ_ONLY_ANNOTATIONS.open_world_hint is False


@pytest.mark.asyncio
async def test_dynamic_tool_call_dispatch() -> None:
    """Verify tool dispatch via FastMCP in-memory Client and direct call_tool."""
    async with Client(mcp) as client:
        res = await client.call_tool("sunrun_meter_gateway_types", {"type": "meter"})
        assert res is not None
        assert len(res.content) > 0
        assert not res.is_error

    direct_res = await mcp.call_tool("sunrun_meter_gateway_types", {"type": "meter"})
    assert direct_res is not None
    assert len(direct_res.content) > 0
    assert not direct_res.is_error


@pytest.mark.asyncio
async def test_in_memory_client_lifespan() -> None:
    """Verify FastMCP 4 in-memory Client initializes server lifespan context."""
    async with Client(mcp) as client:
        tools = await client.list_tools()
        # The tool contract owns the expected set and count (AGENTS.md Key Paths).
        assert {t.name for t in tools} == DEFAULT_TOOLS
        assert len(tools) == len(DEFAULT_TOOLS)
        res = await client.call_tool("sunrun_lead_get", {"prospect_id": "1001"})
        assert not res.is_error
        assert len(res.content) > 0


@pytest.mark.asyncio
async def test_dynamic_resources_and_prompts() -> None:
    """Verify native resources and prompts discovery on MCPServer."""
    resources = await mcp.list_resources()

    prompts = await mcp.list_prompts()
    assert any(str(r.uri) == "sunrun://sunrun/reference/export" for r in resources)
    assert any(p.name == "sunrun_project_overview" for p in prompts)


@pytest.mark.asyncio
async def test_stateless_streamable_http_standalone_post(fake_sunrun: object) -> None:
    """Verify Streamable HTTP in stateless mode accepts standalone requests without session ID."""
    import httpx

    app = mcp.streamable_http_app(stateless_http=True, json_response=True)
    meta = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000"
        ) as client:
            # 1. Standalone server/discover (MCP 2026-07-28 negotiation)
            discover_payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "server/discover",
                "params": {"_meta": meta},
            }
            res = await client.post(
                "/mcp",
                json=discover_payload,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "MCP-Protocol-Version": "2026-07-28",
                    "Mcp-Method": "server/discover",
                },
            )
            assert res.status_code == 200
            assert "Mcp-Session-Id" not in res.headers
            data = res.json()
            assert "result" in data
            assert "supportedVersions" in data["result"]
            assert "2026-07-28" in data["result"]["supportedVersions"]

            # 2. Standalone tools/list with routing headers and _meta
            list_payload = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/list",
                "params": {"_meta": meta},
            }
            res_list = await client.post(
                "/mcp",
                json=list_payload,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "MCP-Protocol-Version": "2026-07-28",
                    "Mcp-Method": "tools/list",
                },
            )
            assert res_list.status_code == 200
            assert "Mcp-Session-Id" not in res_list.headers
            list_data = res_list.json()
            assert "result" in list_data
            assert "tools" in list_data["result"]
            assert len(list_data["result"]["tools"]) > 0

            # 3. Standalone tools/call with Mcp-Name and _meta
            tool_payload = {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "sunrun_meter_gateway_types",
                    "arguments": {"type": "meter"},
                    "_meta": meta,
                },
            }
            res_tool = await client.post(
                "/mcp",
                json=tool_payload,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "MCP-Protocol-Version": "2026-07-28",
                    "Mcp-Method": "tools/call",
                    "Mcp-Name": "sunrun_meter_gateway_types",
                },
            )
            assert res_tool.status_code == 200
            assert "Mcp-Session-Id" not in res_tool.headers
            tool_data = res_tool.json()
            assert "result" in tool_data
            assert "content" in tool_data["result"]
            assert json.loads(tool_data["result"]["content"][0]["text"]) == {
                "types": ["Revenue Grade"]
            }
