"""Tests for allowlist profiles, domain-mount profiles, and the annotation-driven readonly gate."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import NotFoundError, ToolError
from fastmcp.server.middleware import MiddlewareContext
from fastmcp.server.transforms.search import RegexSearchTransform
from mcp.types import ToolAnnotations

from scripts.check_tool_contract import DEFAULT_TOOLS, EXPECTED_TOOLS, PROFILE_TOOLS
from sunrun_mcp import middleware, profiles, server
from sunrun_mcp.config import settings
from sunrun_mcp.errors import SafetyViolationError
from sunrun_mcp.middleware import ReadOnlyGateMiddleware
from sunrun_mcp.profiles import (
    FULL_ONLY_TOOLS,
    PROFILES,
    Profile,
    ReadOnlyToolFilter,
    is_read_only_tool,
)
from sunrun_mcp.server import create_server

# Tests that run the Code Mode sandbox skip without the code-mode extra; in CI the
# conftest guard aborts the session instead, so these never skip silently there.
CODE_MODE_SKIP_REASON = "needs the code-mode extra (fastmcp[code-mode] / pydantic-monty)"

SALES = PROFILES["sales-ops"]
JOB_PROFILES = [p for p in PROFILES.values() if p.is_allowlist]


async def _tool_names(app: FastMCP) -> set[str]:
    return {t.name for t in await app.list_tools()}


PROBE_WRITE = "sunrun_probe_write"
PROBE_JOB = Profile(
    name="probe-job",
    job="Test only: one read and the write probe.",
    tools=frozenset({"sunrun_lead_get", PROBE_WRITE}),
)


@pytest.fixture(autouse=True)
def _probe_and_readonly_off(probe_write: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Add the write probe and its job profile; start with SUNRUN_READONLY off."""
    assert probe_write == PROBE_WRITE
    monkeypatch.setitem(profiles.PROFILES, PROBE_JOB.name, PROBE_JOB)
    monkeypatch.setattr(settings, "READONLY", False)


# ---------------------------------------------------------------------------
# Profile kinds: domain mounts and allowlists coexist
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_allowlist_profile_exposes_exactly_its_tools() -> None:
    """Each job profile exposes exactly its allowlist, all under the sunrun stamp."""
    for name in ("sales-ops", "project-ops", "workorder-ops"):
        profile = PROFILES[name]
        assert profile.tools is not None
        names = await _tool_names(create_server(profile=name))
        assert names == set(profile.tools) == PROFILE_TOOLS[name]
        assert {n.split("_", 1)[0] for n in names} == {"sunrun"}
        assert DEFAULT_TOOLS < names


def test_profiles_are_exactly_the_five_jobs() -> None:
    """Five profiles: read-only (default), three job allowlists and full; export is gone."""
    assert set(PROFILES) - {PROBE_JOB.name} == {
        "read-only",
        "sales-ops",
        "project-ops",
        "workorder-ops",
        "full",
    }
    counts = {name: len(tools) for name, tools in PROFILE_TOOLS.items()}
    assert counts == {
        "read-only": 10,
        "sales-ops": 15,
        "project-ops": 14,
        "workorder-ops": 21,
        "full": 30,
    }
    assert FULL_ONLY_TOOLS == {"sunrun_webhook_register", "sunrun_webhook_test"}
    assert profiles.READ_ONLY_TOOLS == DEFAULT_TOOLS


@pytest.mark.asyncio
async def test_domain_mount_and_allowlist_profiles_coexist() -> None:
    """A domain-mount profile (read-only) and an allowlist profile (sales-ops) both build."""
    assert not PROFILES["read-only"].is_allowlist
    assert SALES.is_allowlist
    read_only_names = await _tool_names(create_server(profile="read-only"))
    sales_names = await _tool_names(create_server(profile="sales-ops"))
    assert read_only_names == DEFAULT_TOOLS
    assert read_only_names < sales_names
    assert "sunrun_quote_submit" not in sales_names


@pytest.mark.asyncio
async def test_allowlist_keeps_prompts_and_resources() -> None:
    """Allowlist filtering is tools-only: prompts and resources match the full profile."""
    full = create_server(profile="full")
    sales = create_server(profile="sales-ops")
    assert {p.name for p in await sales.list_prompts()} == {
        p.name for p in await full.list_prompts()
    }
    assert {str(r.uri) for r in await sales.list_resources()} == {
        str(r.uri) for r in await full.list_resources()
    }
    assert "sunrun_project_overview" in {p.name for p in await sales.list_prompts()}
    rendered = await sales.render_prompt("sunrun_project_overview", {"prospect_id": "42"})
    assert "42" in str(rendered)


@pytest.mark.asyncio
async def test_allowlist_hides_tools_outside_the_list() -> None:
    """A tool outside the allowlist cannot be called on that profile."""
    app = create_server(profile="sales-ops")
    with pytest.raises(Exception, match="Unknown tool"):
        await app.call_tool("sunrun_quote_submit", {"record_id": "a0X1"})


def test_unknown_allowlist_name_fails_at_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every allowlisted name must exist in the full catalog; no silent drop."""
    broken = Profile(
        name="broken",
        job="Test only.",
        tools=frozenset({"sunrun_lead_get", "sunrun_nonexistent", "sunrun_typo"}),
    )
    monkeypatch.setitem(profiles.PROFILES, "broken", broken)
    with pytest.raises(ValueError, match="sunrun_nonexistent, sunrun_typo"):
        create_server(profile="broken")


def test_unknown_profile_fails_at_build() -> None:
    """An unknown profile name raises instead of building an empty server."""
    with pytest.raises(ValueError, match="Unknown profile 'nope'"):
        create_server(profile="nope")


@pytest.mark.asyncio
async def test_full_is_exhaustive_and_every_tool_is_placed() -> None:
    """full lists every tool; each tool is in a job profile or marked full-only."""
    full_names = await _tool_names(create_server(profile="full")) - {PROBE_WRITE}
    assert full_names == set(EXPECTED_TOOLS)
    in_jobs = set().union(*(p.tools or frozenset() for p in JOB_PROFILES))
    assert in_jobs | FULL_ONLY_TOOLS == full_names
    assert not in_jobs & FULL_ONLY_TOOLS


def test_main_accepts_allowlist_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """--profile sales-ops is a valid CLI choice and rebuilds the gateway."""
    monkeypatch.setattr(FastMCP, "run", MagicMock())
    monkeypatch.setattr("sys.argv", ["sunrun-mcp", "--profile", "sales-ops"])
    server.main()
    assert server.mcp is not None


# ---------------------------------------------------------------------------
# Discovery stays full-only on allowlist profiles
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_allowlist_profile_with_search_stays_flat(caplog: pytest.LogCaptureFixture) -> None:
    """Requesting Tool Search or Code Mode on an allowlist profile logs and stays flat."""
    with caplog.at_level(logging.WARNING):
        searched = create_server(profile="sales-ops", enable_tool_search=True)
        coded = create_server(profile="sales-ops", enable_code_mode=True)
    assert SALES.tools is not None
    assert await _tool_names(searched) == set(SALES.tools)
    assert await _tool_names(coded) == set(SALES.tools)
    messages = [r.message for r in caplog.records]
    assert any("Tool Search requested with profile='sales-ops'" in m for m in messages)
    assert any("Code Mode requested with profile='sales-ops'" in m for m in messages)


def test_discovery_modes_mutually_exclusive_on_allowlist_profile() -> None:
    """Mutual exclusion is checked before profile handling."""
    with pytest.raises(ValueError, match="mutually exclusive"):
        create_server(profile="sales-ops", enable_tool_search=True, enable_code_mode=True)


# ---------------------------------------------------------------------------
# Read-only: readOnlyHint is the single source of truth
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_readonly_profile_equals_read_only_annotated_set() -> None:
    """The readonly profile exposes exactly the full tools annotated readOnlyHint=True."""
    full_tools = await create_server(profile="full").list_tools()
    annotated = {t.name for t in full_tools if is_read_only_tool(t)}
    assert annotated == {n for n, spec in EXPECTED_TOOLS.items() if spec["read_only"]}
    assert await _tool_names(create_server(profile="read-only")) == annotated


@pytest.mark.asyncio
async def test_readonly_profile_gate_enforced_without_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """profile=readonly enforces the gate itself, even with READONLY unset."""
    monkeypatch.setattr(settings, "READONLY", False)
    app = create_server(profile="read-only")
    with pytest.raises(SafetyViolationError, match="sunrun_probe_write"):
        await app.call_tool("sunrun_probe_write", {"name": "x"})
    res = await app.call_tool("sunrun_webhook_get", {})
    assert not res.is_error


@pytest.mark.asyncio
async def test_readonly_enforced_under_allowlist_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """READONLY on an allowlist profile hides and refuses its write tools."""
    monkeypatch.setattr(settings, "READONLY", True)
    app = create_server(profile=PROBE_JOB.name)
    assert await _tool_names(app) == {"sunrun_lead_get"}
    with pytest.raises(SafetyViolationError, match="sunrun_probe_write"):
        await app.call_tool("sunrun_probe_write", {"name": "x"})
    res = await app.call_tool("sunrun_lead_get", {"prospect_id": "1001"})
    assert not res.is_error


def _annotation_probe_server() -> FastMCP:
    """Minimal server with one tool per annotation state, gate on, and Tool Search."""
    app = FastMCP("annotation-probe")
    app.add_middleware(ReadOnlyGateMiddleware())

    @app.tool(annotations=ToolAnnotations(read_only_hint=True))
    def annotated_read() -> str:
        return "read"

    @app.tool(annotations=ToolAnnotations(read_only_hint=False))
    def annotated_write() -> str:
        return "write"

    @app.tool
    def unannotated() -> str:
        return "unannotated"

    app.add_transform(RegexSearchTransform())
    return app


@pytest.mark.asyncio
async def test_gate_allows_read_only_annotation_directly_and_via_call_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """readOnlyHint=True is allowed under readonly, directly and through call_tool."""
    monkeypatch.setattr(settings, "READONLY", True)
    app = _annotation_probe_server()
    direct = await app.call_tool("annotated_read", {})
    assert "read" in str(direct.content)
    proxied = await app.call_tool("call_tool", {"name": "annotated_read", "arguments": {}})
    assert "read" in str(proxied.content)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["annotated_write", "unannotated"])
async def test_gate_refuses_false_or_missing_annotation(
    monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    """readOnlyHint=False or no annotation is a write: refused directly and via call_tool."""
    monkeypatch.setattr(settings, "READONLY", True)
    app = _annotation_probe_server()
    with pytest.raises(SafetyViolationError, match=tool_name):
        await app.call_tool(tool_name, {})
    with pytest.raises(SafetyViolationError, match=tool_name):
        await app.call_tool("call_tool", {"name": tool_name, "arguments": {}})


@pytest.mark.asyncio
async def test_readonly_tool_filter_get_tool() -> None:
    """ReadOnlyToolFilter.get_tool returns read-only tools and drops the rest."""
    app = _annotation_probe_server()
    app.add_transform(ReadOnlyToolFilter())
    assert await app.get_tool("annotated_read") is not None
    assert await app.get_tool("annotated_write") is None
    assert await app.get_tool("unannotated") is None


# ---------------------------------------------------------------------------
# Read-only through the Tool Search proxy on full
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_search_readonly_read_succeeds_write_refused_on_wire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On full + Tool Search + readonly: a READ via call_tool works; a WRITE is isError."""
    monkeypatch.setattr(settings, "READONLY", True)
    app = create_server(profile="full", enable_tool_search=True)
    async with Client(app) as client:
        read = await client.call_tool(
            "call_tool",
            {"name": "sunrun_webhook_get", "arguments": {}},
            raise_on_error=False,
        )
        assert not read.is_error
        assert "partner.example.com" in str(read.content)

        write = await client.call_tool(
            "call_tool",
            {"name": "sunrun_probe_write", "arguments": {"name": "blocked"}},
            raise_on_error=False,
        )
        assert write.is_error
        assert "read-only mode" in str(write.content)
        assert "sunrun_probe_write" in str(write.content)


@pytest.mark.asyncio
async def test_gate_refuses_on_outer_call_tool_invocation(monkeypatch: pytest.MonkeyPatch) -> None:
    """The refusal comes from the gate unwrapping the outer call_tool, not an inner re-run."""
    monkeypatch.setattr(settings, "READONLY", True)
    seen: list[tuple[str, str]] = []
    real_resolve = middleware._resolve_effective_tool_name

    def spy(context: MiddlewareContext) -> str:
        effective = real_resolve(context)
        seen.append((context.message.name, effective))
        return effective

    monkeypatch.setattr(middleware, "_resolve_effective_tool_name", spy)
    app = create_server(profile="full", enable_tool_search=True)
    with pytest.raises(SafetyViolationError, match="sunrun_probe_write"):
        await app.call_tool("call_tool", {"name": "sunrun_probe_write", "arguments": {}})
    # Exactly one gate decision: on the outer proxy call. The inner call never ran.
    assert seen == [("call_tool", "sunrun_probe_write")]


@pytest.mark.asyncio
async def test_without_unwrap_the_proxy_gate_behaviour_breaks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression guard: with the unwrap removed, reads via call_tool are refused and the
    write refusal names the proxy instead of the proxied tool."""
    monkeypatch.setattr(settings, "READONLY", True)

    def no_unwrap(context: MiddlewareContext) -> str:
        name: Any = getattr(context.message, "name", "")
        return str(name)

    monkeypatch.setattr(middleware, "_resolve_effective_tool_name", no_unwrap)
    app = create_server(profile="full", enable_tool_search=True)
    with pytest.raises(SafetyViolationError, match="'call_tool' blocked"):
        await app.call_tool("call_tool", {"name": "sunrun_webhook_get", "arguments": {}})
    with pytest.raises(SafetyViolationError) as exc_info:
        await app.call_tool("call_tool", {"name": "sunrun_probe_write", "arguments": {}})
    assert "sunrun_probe_write" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_search_tools_annotated_read_only_and_usable_under_readonly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """search_tools carries readOnlyHint=True, works under readonly, and finds only reads."""
    monkeypatch.setattr(settings, "READONLY", True)
    app = create_server(profile="full", enable_tool_search=True)
    listed = {t.name: t for t in await app.list_tools()}
    assert is_read_only_tool(listed["search_tools"])
    assert not is_read_only_tool(listed["call_tool"])
    res = await app.call_tool("search_tools", {"pattern": "webhook"})
    assert not res.is_error
    assert "sunrun_webhook_get" in str(res.content)
    assert "sunrun_probe_write" not in str(res.content)
    assert await app.get_tool("not_a_tool") is None


@pytest.mark.asyncio
async def test_code_mode_discovery_read_only_and_execute_refused_under_readonly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Code Mode search/get_schema are annotated read-only; execute is refused under readonly."""
    pytest.importorskip("pydantic_monty", reason=CODE_MODE_SKIP_REASON)

    monkeypatch.setattr(settings, "READONLY", True)
    app = create_server(profile="full", enable_code_mode=True)
    listed = {t.name: t for t in await app.list_tools()}
    assert is_read_only_tool(listed["search"])
    assert is_read_only_tool(listed["get_schema"])
    assert not is_read_only_tool(listed["execute"])
    with pytest.raises(SafetyViolationError, match="'execute' blocked"):
        await app.call_tool("execute", {"code": "return 1"})


# ---------------------------------------------------------------------------
# Read-only: unknown names keep FastMCP's "Unknown tool"; real writes are refused
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_readonly_unknown_name_direct_is_unknown_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct call to a name outside the catalog gets Unknown tool, not the read-only refusal."""
    monkeypatch.setattr(settings, "READONLY", True)
    app = create_server(profile="full")
    with pytest.raises(NotFoundError, match="Unknown tool: 'sunrun_nope'"):
        await app.call_tool("sunrun_nope", {})
    async with Client(app) as client:
        res = await client.call_tool("sunrun_nope", {}, raise_on_error=False)
    assert res.is_error
    assert "Unknown tool" in str(res.content)
    assert "read-only" not in str(res.content)


@pytest.mark.asyncio
async def test_readonly_unknown_name_via_call_tool_is_unknown_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """call_tool with a name outside the catalog gets Unknown tool on full + search."""
    monkeypatch.setattr(settings, "READONLY", True)
    app = create_server(profile="full", enable_tool_search=True)
    with pytest.raises(ToolError, match="Unknown tool: 'sunrun_nope'") as exc_info:
        await app.call_tool("call_tool", {"name": "sunrun_nope", "arguments": {}})
    assert not isinstance(exc_info.value, SafetyViolationError)
    async with Client(app) as client:
        res = await client.call_tool(
            "call_tool", {"name": "sunrun_nope", "arguments": {}}, raise_on_error=False
        )
    assert res.is_error
    assert "Unknown tool" in str(res.content)
    assert "read-only" not in str(res.content)


@pytest.mark.asyncio
@pytest.mark.parametrize("via_proxy", [False, True])
async def test_readonly_hidden_write_refused_and_read_succeeds(
    monkeypatch: pytest.MonkeyPatch, via_proxy: bool
) -> None:
    """A real write hidden by the read-only filter is refused; a real read still works."""
    monkeypatch.setattr(settings, "READONLY", True)
    app = create_server(profile="full", enable_tool_search=via_proxy)

    def call(name: str, arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        if via_proxy:
            return "call_tool", {"name": name, "arguments": arguments}
        return name, arguments

    async with Client(app) as client:
        write = await client.call_tool(
            *call("sunrun_probe_write", {"name": "x"}), raise_on_error=False
        )
        read = await client.call_tool(
            *call("sunrun_lead_get", {"prospect_id": "1001"}), raise_on_error=False
        )
    assert write.is_error
    assert "read-only mode" in str(write.content)
    assert "sunrun_probe_write" in str(write.content)
    assert not read.is_error
    assert "Qualified" in str(read.content)
    with pytest.raises(SafetyViolationError, match="sunrun_probe_write"):
        await app.call_tool(*call("sunrun_probe_write", {"name": "x"}))


@pytest.mark.asyncio
async def test_readonly_outside_allowlist_is_unknown_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under read-only, a tool outside the active allowlist profile is unknown, like without it."""
    monkeypatch.setattr(settings, "READONLY", True)
    app = create_server(profile=PROBE_JOB.name)
    with pytest.raises(NotFoundError, match="Unknown tool"):
        await app.call_tool("sunrun_webhook_get", {})
    with pytest.raises(SafetyViolationError, match="sunrun_probe_write"):
        await app.call_tool("sunrun_probe_write", {"name": "x"})


@pytest.mark.asyncio
async def test_readonly_switched_on_after_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """With read-only switched on at runtime (no filter, empty gate catalog), unknown names
    still reach Unknown tool and real writes are still refused."""
    monkeypatch.setattr(settings, "READONLY", False)
    app = create_server(profile="full")
    monkeypatch.setattr(settings, "READONLY", True)
    with pytest.raises(NotFoundError, match="Unknown tool"):
        await app.call_tool("sunrun_nope", {})
    with pytest.raises(SafetyViolationError, match="sunrun_probe_write"):
        await app.call_tool("sunrun_probe_write", {"name": "x"})


# ---------------------------------------------------------------------------
# Read-only without Tool Search: call_tool is an unknown name, not a proxy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["full", "sales-ops", "read-only"])
@pytest.mark.parametrize("inner", ["sunrun_probe_write", "sunrun_webhook_get"])
async def test_readonly_call_tool_without_search_is_unknown_tool(
    monkeypatch: pytest.MonkeyPatch, profile: str, inner: str
) -> None:
    """Without Tool Search, call_tool is not on the server: Unknown tool 'call_tool' for both
    a write and a read inner name, never the read-only refusal."""
    monkeypatch.setattr(settings, "READONLY", True)
    app = create_server(profile=profile, enable_tool_search=False)
    arguments = {"name": inner, "arguments": {}}
    with pytest.raises(NotFoundError, match="Unknown tool: 'call_tool'") as exc_info:
        await app.call_tool("call_tool", arguments)
    assert not isinstance(exc_info.value, SafetyViolationError)
    async with Client(app) as client:
        res = await client.call_tool("call_tool", arguments, raise_on_error=False)
    assert res.is_error
    assert "Unknown tool: 'call_tool'" in str(res.content)
    assert "read-only" not in str(res.content)


@pytest.mark.asyncio
async def test_readonly_call_tool_with_search_still_unwraps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With Tool Search on full, call_tool is real: unwrap and judge the proxied tool."""
    monkeypatch.setattr(settings, "READONLY", True)
    app = create_server(profile="full", enable_tool_search=True)
    with pytest.raises(SafetyViolationError, match="sunrun_probe_write"):
        await app.call_tool("call_tool", {"name": "sunrun_probe_write", "arguments": {}})
    read = await app.call_tool("call_tool", {"name": "sunrun_webhook_get", "arguments": {}})
    assert not read.is_error
