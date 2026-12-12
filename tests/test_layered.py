"""Tests for FastMCP 4 Server Composition, parent middleware, profiles, and discovery."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastmcp import Client, FastMCP
from fastmcp.server.middleware import MiddlewareContext
from mcp.types import TextContent

from scripts.check_tool_contract import DEFAULT_TOOLS, EXPECTED_TOOLS, PROFILE_TOOLS
from sunrun_mcp import server
from sunrun_mcp.config import settings
from sunrun_mcp.errors import SafetyViolationError
from sunrun_mcp.middleware import ParentAuditMiddleware, ReadOnlyGateMiddleware
from sunrun_mcp.server import create_server

# Tests that run the Code Mode sandbox skip without the code-mode extra; in CI the
# conftest guard aborts the session instead, so these never skip silently there.
CODE_MODE_SKIP_REASON = "needs the code-mode extra (fastmcp[code-mode] / pydantic-monty)"

PROBE_WRITE = "sunrun_probe_write"


@pytest.fixture(autouse=True)
def _probe_and_readonly_off(probe_write: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Add the write probe; start with SUNRUN_READONLY off so each test sets it."""
    assert probe_write == PROBE_WRITE
    monkeypatch.setattr(settings, "READONLY", False)


@pytest.mark.asyncio
async def test_server_composition_mounting() -> None:
    """The root gateway mounts the product sub-server under the sunrun namespace."""
    app = create_server(profile="full", enable_tool_search=False)
    tool_names = {t.name for t in await app.list_tools()}
    assert tool_names == set(EXPECTED_TOOLS) | {PROBE_WRITE}
    assert all(name.startswith("sunrun_") for name in tool_names)

    resource_uris = {str(r.uri) for r in await app.list_resources()}
    assert any("reference/export" in uri for uri in resource_uris)

    prompt_names = {p.name for p in await app.list_prompts()}
    assert "sunrun_project_overview" in prompt_names


@pytest.mark.asyncio
async def test_parent_middleware_passes_through() -> None:
    """ParentAuditMiddleware calls the next handler and returns its result."""
    events: list[str] = []

    async def fake_call_next(ctx: MiddlewareContext) -> dict[str, str]:
        events.append("handler")
        return {"status": "ok"}

    context = MiddlewareContext(
        method="tools/call",
        message=SimpleNamespace(name="sunrun_lead_get", arguments={}),
    )
    assert await ParentAuditMiddleware().on_message(context, fake_call_next) == {"status": "ok"}
    assert events == ["handler"]


@pytest.mark.asyncio
async def test_parent_middleware_error_logging(caplog: pytest.LogCaptureFixture) -> None:
    """ParentAuditMiddleware logs errors with redacted secrets and re-raises."""

    async def error_call_next(ctx: MiddlewareContext) -> None:
        raise ValueError("Secret Bearer sk-secret-12345 leaked for ada@example.com")

    context = MiddlewareContext(
        method="tools/call",
        message=SimpleNamespace(name="sunrun_lead_get", arguments={"prospect_id": "123"}),
    )
    with caplog.at_level(logging.ERROR):
        with pytest.raises(ValueError):
            await ParentAuditMiddleware().on_message(context, error_call_next)
    assert "sk-secret-12345" not in caplog.text
    assert "ada@example.com" not in caplog.text


@pytest.mark.asyncio
async def test_readonly_gate_middleware(monkeypatch: pytest.MonkeyPatch) -> None:
    """ReadOnlyGateMiddleware blocks the write probe and allows read-only tools."""
    # Built before read-only is switched on, so the write stays resolvable (not filtered).
    serving = SimpleNamespace(fastmcp=create_server(profile="full"))
    monkeypatch.setattr(settings, "READONLY", True)
    gate = ReadOnlyGateMiddleware()

    async def allowed_call_next(ctx: MiddlewareContext) -> str:
        return "allowed"

    read_ctx = MiddlewareContext(
        method="tools/call",
        message=SimpleNamespace(name="sunrun_webhook_get", arguments={}),
        fastmcp_context=serving,  # type: ignore[arg-type]
    )
    assert await gate.on_message(read_ctx, allowed_call_next) == "allowed"

    mutate_ctx = MiddlewareContext(
        method="tools/call",
        message=SimpleNamespace(name=PROBE_WRITE, arguments={}),
        fastmcp_context=serving,  # type: ignore[arg-type]
    )
    with pytest.raises(SafetyViolationError) as exc_info:
        await gate.on_message(mutate_ctx, allowed_call_next)
    assert "read-only mode" in str(exc_info.value)


@pytest.mark.asyncio
async def test_profile_based_composition() -> None:
    """read-only hides the write probe; full lists it; sales-ops lists only its allowlist."""
    ro_tools = {t.name for t in await create_server(profile="read-only").list_tools()}
    assert ro_tools == DEFAULT_TOOLS
    assert PROBE_WRITE not in ro_tools

    full_tools = {t.name for t in await create_server(profile="full").list_tools()}
    assert PROBE_WRITE in full_tools

    sales_tools = {t.name for t in await create_server(profile="sales-ops").list_tools()}
    assert sales_tools == PROFILE_TOOLS["sales-ops"]
    assert PROBE_WRITE not in sales_tools


@pytest.mark.asyncio
async def test_opt_in_tool_search() -> None:
    """--enable-tool-search on full replaces the flat list with search_tools + call_tool."""
    search_app = create_server(profile="full", enable_tool_search=True)
    tool_names = [t.name for t in await search_app.list_tools()]
    assert "search_tools" in tool_names
    assert "call_tool" in tool_names
    assert "sunrun_webhook_get" not in tool_names

    search_res = await search_app.call_tool("search_tools", {"pattern": "webhook"})
    assert not search_res.is_error
    assert "sunrun_webhook_get" in str(search_res.content)

    call_res = await search_app.call_tool(
        "call_tool", {"name": "sunrun_webhook_get", "arguments": {}}
    )
    assert not call_res.is_error
    assert "partner.example.com" in str(call_res.content)


def test_main_profile_and_tool_search_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI flags --profile and --enable-tool-search reconfigure the gateway."""
    fake_run = MagicMock()
    monkeypatch.setattr(server.mcp, "run", fake_run)
    monkeypatch.setattr(FastMCP, "run", fake_run)
    monkeypatch.setattr(
        "sys.argv",
        ["sunrun-mcp", "--profile", "sales-ops", "--enable-tool-search", "--transport", "stdio"],
    )
    server.main()
    assert server.mcp is not None


@pytest.mark.asyncio
async def test_curated_profile_stays_flat_without_discovery_meta(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Curated profiles keep a flat list; never search/Code Mode meta-tools."""
    with caplog.at_level(logging.WARNING):
        ro_app = create_server(profile="read-only", enable_tool_search=True, enable_code_mode=False)
    ro_names = {t.name for t in await ro_app.list_tools()}
    assert ro_names == DEFAULT_TOOLS
    for meta in ("search_tools", "call_tool", "search", "execute"):
        assert meta not in ro_names
    assert any(
        "Tool Search requested with profile='read-only'" in r.message for r in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["regex", "bm25"])
async def test_full_tool_search_lists_discovery_meta_only(backend: str) -> None:
    """full + enable_tool_search=True: tools/list is the two discovery meta-tools only."""
    search_app = create_server(profile="full", enable_tool_search=True, tool_search_backend=backend)  # type: ignore[arg-type]
    tool_names = [t.name for t in await search_app.list_tools()]
    assert tool_names == ["search_tools", "call_tool"]
    if backend == "bm25":
        search_res = await search_app.call_tool("search_tools", {"query": "webhook"})
        assert not search_res.is_error
        assert "sunrun_webhook_get" in str(search_res.content)


@pytest.mark.asyncio
async def test_readonly_blocks_mutations_via_search_call_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ReadOnlyGateMiddleware still raises SafetyViolationError through the call_tool proxy."""
    monkeypatch.setattr(settings, "READONLY", True)
    app = create_server(profile="full", enable_tool_search=True)
    with pytest.raises(SafetyViolationError) as exc_info:
        await app.call_tool("call_tool", {"name": PROBE_WRITE, "arguments": {"name": "blocked"}})
    assert "read-only mode" in str(exc_info.value)
    assert PROBE_WRITE in str(exc_info.value)


@pytest.mark.asyncio
async def test_readonly_gate_unwraps_call_tool_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unit: ReadOnlyGateMiddleware resolves the nested name inside call_tool arguments."""
    serving = SimpleNamespace(fastmcp=create_server(profile="full", enable_tool_search=True))
    monkeypatch.setattr(settings, "READONLY", True)
    gate = ReadOnlyGateMiddleware()

    async def allowed_call_next(ctx: MiddlewareContext) -> str:
        return "allowed"

    proxy_ctx = MiddlewareContext(
        method="tools/call",
        message=SimpleNamespace(
            name="call_tool", arguments={"name": PROBE_WRITE, "arguments": {"name": "x"}}
        ),
        fastmcp_context=serving,  # type: ignore[arg-type]
    )
    with pytest.raises(SafetyViolationError) as exc_info:
        await gate.on_message(proxy_ctx, allowed_call_next)
    assert PROBE_WRITE in str(exc_info.value)

    read_ctx = MiddlewareContext(
        method="tools/call",
        message=SimpleNamespace(
            name="call_tool", arguments={"name": "sunrun_webhook_get", "arguments": {}}
        ),
        fastmcp_context=serving,  # type: ignore[arg-type]
    )
    assert await gate.on_message(read_ctx, allowed_call_next) == "allowed"


def test_tool_search_and_code_mode_are_mutually_exclusive() -> None:
    """Enabling both discovery modes raises ValueError."""
    with pytest.raises(ValueError, match="mutually exclusive"):
        create_server(profile="full", enable_tool_search=True, enable_code_mode=True)


@pytest.mark.asyncio
async def test_full_code_mode_attaches_when_available(caplog: pytest.LogCaptureFixture) -> None:
    """full + enable_code_mode attaches the experimental meta-tools when the sandbox exists."""
    pytest.importorskip("pydantic_monty", reason=CODE_MODE_SKIP_REASON)
    app = create_server(profile="full", enable_code_mode=True, enable_tool_search=False)
    names = {t.name for t in await app.list_tools()}
    assert "execute" in names
    assert "search_tools" not in names
    assert "sunrun_webhook_get" not in names

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        curated = create_server(profile="sales-ops", enable_code_mode=True)
    curated_names = {t.name for t in await curated.list_tools()}
    assert "execute" not in curated_names
    assert "sunrun_export_query" in curated_names
    assert any("Code Mode requested with profile='sales-ops'" in r.message for r in caplog.records)


def test_main_code_mode_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI --enable-code-mode reconfigures the gateway on profile=full."""
    fake_run = MagicMock()
    monkeypatch.setattr(server.mcp, "run", fake_run)
    monkeypatch.setattr(FastMCP, "run", fake_run)
    monkeypatch.setattr(
        "sys.argv",
        ["sunrun-mcp", "--profile", "full", "--enable-code-mode", "--transport", "stdio"],
    )
    server.main()
    assert server.mcp is not None


@pytest.mark.asyncio
async def test_code_mode_skips_attach_without_sandbox(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Without pydantic-monty (no fastmcp[code-mode]), Code Mode is skipped with a warning."""
    real_find_spec = server.importlib.util.find_spec

    def fake_find_spec(name: str, *args: object, **kwargs: object) -> object:
        if name == "pydantic_monty":
            return None
        return real_find_spec(name, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(server.importlib.util, "find_spec", fake_find_spec)
    with caplog.at_level(logging.WARNING):
        app = create_server(profile="full", enable_code_mode=True, enable_tool_search=False)
    names = {t.name for t in await app.list_tools()}
    assert "execute" not in names
    assert "search" not in names
    assert "sunrun_webhook_get" in names
    assert any(
        "pydantic-monty" in r.message and "mcp-server-sunrun[code-mode]" in r.message
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_code_mode_execute_runs_real_tool() -> None:
    """execute runs Python in the Code Mode sandbox and reaches a real catalog tool."""
    pytest.importorskip("pydantic_monty", reason=CODE_MODE_SKIP_REASON)
    app = create_server(profile="full", enable_code_mode=True, enable_tool_search=False)
    code = "res = await call_tool('sunrun_lead_get', {'prospect_id': '1001'})\nreturn res"
    async with Client(app) as client:
        arith = await client.call_tool("execute", {"code": "return 1 + 1"}, raise_on_error=False)
        res = await client.call_tool("execute", {"code": code}, raise_on_error=False)
    assert not arith.is_error, arith.content
    assert [c.text for c in arith.content if isinstance(c, TextContent)] == ["2"]
    assert not res.is_error, res.content
    assert "Qualified" in str(res.content)


@pytest.mark.asyncio
async def test_readonly_gate_call_tool_without_nested_name_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """call_tool without a usable nested name is classified as itself: unannotated, refused."""
    monkeypatch.setattr(settings, "READONLY", True)
    gate = ReadOnlyGateMiddleware()
    serving = SimpleNamespace(fastmcp=create_server(profile="full", enable_tool_search=True))

    async def allowed_call_next(ctx: MiddlewareContext) -> str:
        return "allowed"

    for message in (
        SimpleNamespace(name="call_tool", arguments=None),
        SimpleNamespace(name="call_tool", arguments={"name": 123}),
        SimpleNamespace(name="call_tool", arguments={"name": ""}),
    ):
        ctx = MiddlewareContext(
            method="tools/call",
            message=message,
            fastmcp_context=serving,  # type: ignore[arg-type]
        )
        with pytest.raises(SafetyViolationError, match="'call_tool' blocked"):
            await gate.on_message(ctx, allowed_call_next)


@pytest.mark.asyncio
async def test_readonly_gate_without_server_context_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no serving FastMCP context the annotation cannot be read, so the call is refused."""
    monkeypatch.setattr(settings, "READONLY", True)
    gate = ReadOnlyGateMiddleware()

    async def allowed_call_next(ctx: MiddlewareContext) -> str:
        return "allowed"

    ctx = MiddlewareContext(
        method="tools/call",
        message=SimpleNamespace(name="sunrun_webhook_get", arguments={}),
    )
    with pytest.raises(SafetyViolationError, match="sunrun_webhook_get"):
        await gate.on_message(ctx, allowed_call_next)
