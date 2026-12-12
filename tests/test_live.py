"""Live testing across every registered MCP tool.

Opt in with ``MCP_LIVE_TESTS=1`` plus ``SUNRUN_USERNAME`` and ``SUNRUN_PASSWORD``. The default
run deselects this module's live test (``-m 'not live'``). The live test calls read tools only.
Tools that need a record id run only when its ``SUNRUN_LIVE_*`` variable is set.
"""

from __future__ import annotations

import os
import time
from typing import Any

import httpx
import pytest
from fastmcp.exceptions import ToolError

from sunrun_mcp.errors import SafetyViolationError, redact_secrets
from sunrun_mcp.server import client, mcp

STATIC_ARGS: dict[str, dict[str, Any]] = {
    "sunrun_meter_gateway_types": {"type": "meter"},
    "sunrun_webhook_get": {},
    "sunrun_export_query": {"query": "SELECT Id FROM Lead LIMIT 1"},
}

# Tools that need a real record id: (argument name, environment variable with the id).
ID_ARGS: dict[str, tuple[str, str]] = {
    "sunrun_lead_get": ("prospect_id", "SUNRUN_LIVE_PROSPECT_ID"),
    "sunrun_contract_get": ("prospect_id", "SUNRUN_LIVE_PROSPECT_ID"),
    "sunrun_proposal_get": ("proposal_id", "SUNRUN_LIVE_PROPOSAL_ID"),
    "sunrun_proposal_assets_get": ("proposal_id", "SUNRUN_LIVE_PROPOSAL_ID"),
    "sunrun_proposal_documents_list": ("proposal_id", "SUNRUN_LIVE_PROPOSAL_ID"),
    "sunrun_sow_get": ("record_id", "SUNRUN_LIVE_SOW_ID"),
}

# Needs a nextRecordsUrl from a previous page, so it is not probed on its own.
SKIPPED_TOOLS: set[str] = {"sunrun_export_next"}


def tool_arguments(tool_name: str, environ: dict[str, str] | None = None) -> dict[str, Any] | None:
    """Return the probe arguments for ``tool_name``, or None when it cannot be probed."""
    env = os.environ if environ is None else environ
    if tool_name in STATIC_ARGS:
        return dict(STATIC_ARGS[tool_name])
    if tool_name in ID_ARGS:
        argument, variable = ID_ARGS[tool_name]
        value = env.get(variable, "").strip()
        return {argument: value} if value else None
    return None


async def dispatch_tool_call(
    tool_name: str,
    is_destructive: bool,
    environ: dict[str, str] | None = None,
) -> tuple[str, bool, str | None]:
    """Execute a single tool call and return (status, is_error, error_message)."""
    if is_destructive:
        return ("SKIP", False, "Skipped destructive tool to protect live state")
    if tool_name in SKIPPED_TOOLS:
        return ("SKIP", False, "Needs a value from another call")
    known = tool_name in STATIC_ARGS or tool_name in ID_ARGS
    if not known:
        return ("FAIL", True, f"Unclassified tool '{tool_name}' is not in a safety allowlist")
    arguments = tool_arguments(tool_name, environ)
    if arguments is None:
        return ("SKIP", False, "No live record id configured")
    try:
        res = await mcp.call_tool(tool_name, arguments)
    except SafetyViolationError:
        return ("EXPECTED_ERROR", False, None)
    except ToolError as exc:
        text = str(exc)
        if "not_configured" in text or "HTTP 404" in text:
            return ("EXPECTED_ERROR", False, None)
        return ("FAIL", True, redact_secrets(text))
    except Exception as exc:
        return ("FAIL", True, redact_secrets(str(exc)))
    return ("FAIL", True, "isError result") if res.is_error else ("PASS", False, None)


@pytest.mark.asyncio
async def test_dispatch_tool_call_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dispatch logic against the fake upstream: pass, skip, expected errors, and failures."""
    ids = {"SUNRUN_LIVE_PROSPECT_ID": "1001"}

    status, is_err, err = await dispatch_tool_call("sunrun_lead_get", False, ids)
    assert (status, is_err, err) == ("PASS", False, None)
    assert await dispatch_tool_call("sunrun_lead_get", False, {}) == (
        "SKIP",
        False,
        "No live record id configured",
    )
    assert (await dispatch_tool_call("sunrun_export_query", False, {}))[0] == "PASS"
    assert (await dispatch_tool_call("sunrun_export_next", False, {}))[0] == "SKIP"
    assert (await dispatch_tool_call("sunrun_lead_get", True, ids))[0] == "SKIP"

    status, is_err, err = await dispatch_tool_call("unknown_future_tool", False, {})
    assert status == "FAIL"
    assert is_err
    assert "is not in a safety allowlist" in str(err)

    # A missing record (HTTP 404) and missing webhook credentials are expected errors.
    assert (
        await dispatch_tool_call("sunrun_contract_get", False, {"SUNRUN_LIVE_PROSPECT_ID": "9"})
    )[0] == "EXPECTED_ERROR"
    monkeypatch.setattr(client, "webhook_password", "")
    assert (await dispatch_tool_call("sunrun_webhook_get", False, {}))[0] == "EXPECTED_ERROR"

    # A transport failure fails with secret redaction.
    def err_handler(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("transport broken with SUNRUN_PASSWORD=secret-password")

    monkeypatch.setattr(
        client, "_custom_client", httpx.AsyncClient(transport=httpx.MockTransport(err_handler))
    )
    status, is_err, err = await dispatch_tool_call("sunrun_meter_gateway_types", False, {})
    assert status == "FAIL"
    assert is_err
    assert err is not None
    assert "secret-password" not in err


@pytest.mark.asyncio
async def test_dispatch_reports_an_is_error_result(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tool result flagged isError counts as a failure."""

    class _Result:
        is_error = True

    async def call_tool(name: str, arguments: dict[str, Any]) -> _Result:
        return _Result()

    async def refuse(name: str, arguments: dict[str, Any]) -> None:
        raise SafetyViolationError("blocked")

    monkeypatch.setattr(mcp, "call_tool", call_tool)
    assert await dispatch_tool_call("sunrun_webhook_get", False, {}) == (
        "FAIL",
        True,
        "isError result",
    )
    monkeypatch.setattr(mcp, "call_tool", refuse)
    assert (await dispatch_tool_call("sunrun_webhook_get", False, {}))[0] == "EXPECTED_ERROR"


@pytest.mark.live
@pytest.mark.asyncio
async def test_all_discovered_tools_live() -> None:
    """Exercise every registered tool against the live Sunrun API (read-only)."""
    tools = await mcp.list_tools()
    assert len(tools) > 0, "No tools registered in MCPServer"

    results: list[dict[str, Any]] = []
    for tool in tools:
        t0 = time.perf_counter()
        is_destructive = bool(getattr(tool.annotations, "destructive_hint", False))
        status, is_err, err_msg = await dispatch_tool_call(tool.name, is_destructive)
        entry: dict[str, Any] = {
            "tool": tool.name,
            "status": status,
            "latency_ms": (time.perf_counter() - t0) * 1000,
            "is_error": is_err,
        }
        if err_msg:
            entry["error"] = err_msg
        results.append(entry)

    failed = [r for r in results if r["status"] == "FAIL"]
    assert not failed, f"E2E live tool verification failed for: {failed}"
    executed = [r for r in results if r["status"] == "PASS"]
    assert len(executed) > 0, "Expected at least one tool to be safely executed"
