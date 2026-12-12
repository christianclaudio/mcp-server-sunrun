"""Non-finite floats in upstream payloads become None before FastMCP serializes them."""

from __future__ import annotations

import json

import httpx
import pytest
from fastmcp import Client

from sunrun_mcp import server
from sunrun_mcp.jsonsafe import finite_or_none
from tests.conftest import FakeSunrun

_NON_FINITE = b'{"score": NaN, "hi": Infinity, "lo": -Infinity}'


def test_finite_or_none_maps_non_finite_and_keeps_ordinary_values() -> None:
    """NaN, Infinity, and -Infinity become None inside dict, list, and tuple."""
    payload = {
        "score": float("nan"),
        "nested": {"hi": float("inf"), "items": [float("-inf"), 0.0, 1.5, True, 2]},
        "pair": (float("nan"), "ok", 1),
    }
    result = finite_or_none(payload)
    assert result == {
        "score": None,
        "nested": {"hi": None, "items": [None, 0.0, 1.5, True, 2]},
        "pair": (None, "ok", 1),
    }
    assert result is not payload
    assert result["nested"] is not payload["nested"]
    assert result["pair"] is not payload["pair"]
    assert finite_or_none(True) is True
    assert finite_or_none(0.0) == 0.0
    assert finite_or_none(1.5) == 1.5


@pytest.mark.asyncio
async def test_tools_return_nulls_for_non_finite_floats(fake_sunrun: FakeSunrun) -> None:
    """A mocked NaN/Infinity/-Infinity body comes back as nulls and not a ToolError."""

    def non_finite(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=_NON_FINITE, headers={"content-type": "application/json"}
        )

    fake_sunrun.routes[("GET", "/services/apexrest/v2/leads/1001")] = non_finite
    fake_sunrun.routes[("GET", "/services/data/v64.0/query")] = non_finite
    async with Client(server.create_server()) as mcp_client:
        fetched = await mcp_client.call_tool("sunrun_lead_get", {"prospect_id": "1001"})
        exported = await mcp_client.call_tool(
            "sunrun_export_query", {"query": "SELECT Id FROM Lead LIMIT 5"}
        )

    assert fetched.is_error is False
    assert exported.is_error is False
    expected = {"score": None, "hi": None, "lo": None}
    assert json.loads(fetched.content[0].text) == expected  # type: ignore[union-attr]
    assert json.loads(exported.content[0].text) == {  # type: ignore[union-attr]
        "query": "SELECT Id FROM Lead LIMIT 5",
        **expected,
    }
