"""Tests for the Sunrun tools, resource, prompt, error mapping, and the server entrypoint."""

import json
import logging
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from scripts.check_tool_contract import DEFAULT_TOOLS
from sunrun_mcp import server
from sunrun_mcp.config import settings
from sunrun_mcp.errors import MASK
from tests.conftest import FAKE_SHARED_KEY, FakeSunrun


def _error(exc: ToolError) -> dict[str, Any]:
    """Return the ``error`` object of a ``tool_failure`` message."""
    payload: dict[str, Any] = json.loads(str(exc))["error"]
    return payload


@pytest.mark.asyncio
async def test_rest_tools_return_upstream_json(fake_sunrun: FakeSunrun) -> None:
    """Each REST tool calls its documented route and returns the upstream object."""
    lead = await server.lead_get(1001)
    assert lead == {"prospectId": 1001, "firstName": "Ada", "leadStatus": "Qualified"}
    assert (await server.contract_get("1001"))["contractStatus"] == "Signed"
    assert (await server.proposal_get("P-1"))["status"] == "Active"
    assert (await server.proposal_assets_get("P-1"))["assets"] == []
    documents = await server.proposal_documents_list("P-1")
    assert documents == {
        "documents": [{"documentName": "Plan Set", "documentType": "PDF"}],
        "count": 1,
    }
    assert (await server.meter_gateway_types("meter"))["types"] == ["Revenue Grade"]
    assert (await server.meter_gateway_types("gateway"))["types"] == ["Cellular"]
    assert (await server.sow_get("a0X000000000001"))["status"] == "Open"
    paths = [request.url.path for request in fake_sunrun.requests]
    assert paths.count("/partners/services/apexrest/v2/login") == 1
    assert all(request.method in ("GET", "POST") for request in fake_sunrun.requests)
    for request in fake_sunrun.requests[1:]:
        assert request.method == "GET"
        assert request.url.host == "sunrun--uat.sandbox.my.salesforce.com"
        assert request.url.path.startswith("/services/apexrest/v2/")


@pytest.mark.asyncio
async def test_non_object_results_are_wrapped(fake_sunrun: FakeSunrun) -> None:
    """A JSON array or scalar body is returned under a key, so every result is an object."""
    fake_sunrun.routes[("GET", "/services/apexrest/v2/leads/1001")] = [{"prospectId": 1001}]
    fake_sunrun.routes[("GET", "/services/apexrest/v2/proposals/P-1/attachments")] = {
        "documents": [{"documentName": "A"}, {"documentName": "B"}]
    }
    fake_sunrun.routes[("GET", "/services/apexrest/v2/register/meter")] = ["Revenue Grade"]
    fake_sunrun.routes[("GET", "/v3/webhooks/registration")] = ["unexpected"]
    assert await server.lead_get("1001") == {"lead": [{"prospectId": 1001}]}
    documents = await server.proposal_documents_list("P-1")
    assert documents["count"] == 2
    assert await server.meter_gateway_types("meter") == {"types": ["Revenue Grade"]}
    assert await server.webhook_get() == {"registration": ["unexpected"], "sharedKeyPresent": False}


@pytest.mark.asyncio
async def test_webhook_get_masks_shared_key(fake_sunrun: FakeSunrun) -> None:
    """The webhook sharedKey never reaches the result; sharedKeyPresent reports it."""
    result = await server.webhook_get()
    assert result == {
        "url": "https://partner.example.com/hooks/sunrun",
        "sharedKey": MASK,
        "sharedKeyPresent": True,
    }
    assert FAKE_SHARED_KEY not in json.dumps(result)
    token_calls = fake_sunrun.calls("/auth/oauth2/token")
    assert len(token_calls) == 1
    assert token_calls[0].url.host == "api.partners-sandbox.sunrun.com"
    registration = fake_sunrun.calls("/v3/webhooks/registration")[0]
    assert registration.headers["authorization"] == "Bearer fake-webhook-access-token-0001"
    assert not fake_sunrun.calls("/partners/services/apexrest/v2/login")


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{"url": "https://x.example.com"}, {"url": "u", "sharedKey": ""}])
async def test_webhook_get_without_shared_key(
    fake_sunrun: FakeSunrun, body: dict[str, str]
) -> None:
    """No (or an empty) sharedKey reports sharedKeyPresent false."""
    fake_sunrun.routes[("GET", "/v3/webhooks/registration")] = body
    result = await server.webhook_get()
    assert result["sharedKeyPresent"] is False
    if "sharedKey" in body:
        assert result["sharedKey"] == MASK


@pytest.mark.asyncio
async def test_webhook_get_shared_key_masked_on_the_wire() -> None:
    """Through a real MCP client the structured and text content both hold the mask only."""
    async with Client(server.create_server()) as client:
        result = await client.call_tool("sunrun_webhook_get", {})
    assert not result.is_error
    assert result.structured_content is not None
    assert result.structured_content["sharedKey"] == MASK
    assert FAKE_SHARED_KEY not in str(result.content)
    assert FAKE_SHARED_KEY not in json.dumps(result.structured_content)


@pytest.mark.asyncio
async def test_webhook_get_without_credentials_is_not_configured() -> None:
    """Missing webhook credentials give a clean not_configured error and no request."""
    server.client.webhook_username = ""
    with pytest.raises(ToolError) as exc_info:
        await server.webhook_get()
    error = _error(exc_info.value)
    assert error["type"] == "not_configured"
    assert "SUNRUN_WEBHOOK_USERNAME" in error["message"]


@pytest.mark.asyncio
async def test_rest_tool_without_credentials_is_not_configured(fake_sunrun: FakeSunrun) -> None:
    """Missing REST credentials give not_configured before any login request."""
    server.client.password = ""
    with pytest.raises(ToolError) as exc_info:
        await server.lead_get("1001")
    assert _error(exc_info.value)["type"] == "not_configured"
    assert fake_sunrun.requests == []


@pytest.mark.asyncio
async def test_export_query_applies_guardrails_and_limit(fake_sunrun: FakeSunrun) -> None:
    """export_query sends the guarded query (LIMIT added) to the Salesforce data root."""
    result = await server.export_query("SELECT Id FROM Lead")
    assert result["query"] == "SELECT Id FROM Lead LIMIT 200"
    assert result["done"] is False
    assert result["records"] == [{"Id": "00Q1"}, {"Id": "00Q2"}]
    sent = fake_sunrun.calls("/services/data/v64.0/query")[0]
    assert sent.url.host == "sunrun--uat.sandbox.my.salesforce.com"
    assert sent.url.params["q"] == "SELECT Id FROM Lead LIMIT 200"
    assert sent.headers["authorization"].startswith("Bearer 00D")

    page = await server.export_next(result["nextRecordsUrl"])
    assert page == {"totalSize": 3, "done": True, "records": [{"Id": "00Q3"}]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call", "needle"),
    [
        (lambda: server.export_query("DELETE FROM Lead"), "SELECT"),
        (lambda: server.export_query("SELECT Id FROM Account"), "Account"),
        (
            lambda: server.export_next("https://evil.example.com/services/data/v64.0/query/x-1"),
            "start",
        ),
        (lambda: server.lead_get("1/../2"), "prospect_id"),
        (lambda: server.proposal_get("P-1?x=1"), "proposal_id"),
        (lambda: server.sow_get("a#b"), "record_id"),
        (lambda: server.meter_gateway_types("battery"), "meter or gateway"),
    ],
    ids=["dml", "object", "locator", "lead-id", "proposal-id", "sow-id", "register-type"],
)
async def test_invalid_input_is_invalid_request_with_no_request(
    fake_sunrun: FakeSunrun, call: Any, needle: str
) -> None:
    """Rejected input raises invalid_request before any HTTP request."""
    with pytest.raises(ToolError) as exc_info:
        await call()
    error = _error(exc_info.value)
    assert error["type"] == "invalid_request"
    assert needle in error["message"]
    assert fake_sunrun.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (
            404,
            [{"message": "Lead not found", "errorCode": "NOT_FOUND"}],
            "HTTP 404 NOT_FOUND: Lead not found",
        ),
        (
            400,
            {"message": "Bad prospect", "errorCode": "INVALID_ID"},
            "HTTP 400 INVALID_ID: Bad prospect",
        ),
        (
            403,
            {"error": "access_denied", "error_description": "No access"},
            "HTTP 403 access_denied: No access",
        ),
        (500, None, "HTTP 500: upstream down"),
    ],
    ids=["salesforce-list", "sunrun-object", "oauth", "plain-text"],
)
async def test_upstream_errors_are_normalized(
    fake_sunrun: FakeSunrun, status: int, body: Any, expected: str
) -> None:
    """Every documented error shape becomes one ``HTTP <status> <code>: <message>`` error."""

    def respond(request: httpx.Request) -> httpx.Response:
        if body is None:
            return httpx.Response(status, text="upstream down")
        return httpx.Response(status, json=body)

    fake_sunrun.routes[("GET", "/services/apexrest/v2/leads/1001")] = respond
    server.client.max_retries = 0
    try:
        with pytest.raises(ToolError) as exc_info:
            await server.lead_get("1001")
    finally:
        server.client.max_retries = settings.MAX_RETRIES
    assert str(exc_info.value) == expected


@pytest.mark.asyncio
async def test_list_tools_annotations_and_default_profile() -> None:
    """The default server is read-only with exactly the 10 tools, all read-only annotated."""
    assert settings.READONLY is True
    assert settings.MCP_PROFILE == "read-only"
    tools = {tool.name: tool for tool in await server.create_server().list_tools()}
    assert set(tools) == DEFAULT_TOOLS
    assert len(tools) == 10
    for tool in tools.values():
        annotations = tool.annotations
        assert annotations is not None
        assert annotations.read_only_hint is True
        assert annotations.destructive_hint is False
        assert annotations.idempotent_hint is True
        assert annotations.open_world_hint is True
    assert not any("credit" in name for name in tools)


@pytest.mark.asyncio
async def test_lead_get_over_the_wire_returns_structured_content() -> None:
    """A real MCP client gets the lead as structured content."""
    async with Client(server.create_server()) as client:
        result = await client.call_tool("sunrun_lead_get", {"prospect_id": 1001})
    assert result.structured_content == {
        "prospectId": 1001,
        "firstName": "Ada",
        "leadStatus": "Qualified",
    }


def _exception_chain(exc: BaseException) -> list[BaseException]:
    """Every exception reachable from ``exc`` through ``__cause__`` and ``__context__``."""
    seen: list[BaseException] = []
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or any(current is s for s in seen):
            continue
        seen.append(current)
        pending.extend([current.__cause__, current.__context__])
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call",
    [
        lambda: server.lead_get("1"),
        lambda: server.contract_get("1"),
        lambda: server.proposal_get("1"),
        lambda: server.proposal_assets_get("1"),
        lambda: server.proposal_documents_list("1"),
        lambda: server.meter_gateway_types("meter"),
        lambda: server.sow_get("1"),
        lambda: server.webhook_get(),
        lambda: server.export_query("SELECT Id FROM Lead"),
        lambda: server.export_next("/services/data/v64.0/query/01g-1"),
    ],
    ids=[
        "lead_get",
        "contract_get",
        "proposal_get",
        "proposal_assets_get",
        "proposal_documents_list",
        "meter_gateway_types",
        "sow_get",
        "webhook_get",
        "export_query",
        "export_next",
    ],
)
async def test_tool_error_original_is_not_reachable_via_context(
    monkeypatch: pytest.MonkeyPatch, call: Any
) -> None:
    """A raw RuntimeError with a bearer token is not on the ToolError's __context__ chain."""
    raw_token = "sk-live-context-abc123"

    async def request(method: str, path: str, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"upstream rejected Authorization: Bearer {raw_token}")

    monkeypatch.setattr(server.client, "request", request)
    with pytest.raises(ToolError) as exc_info:
        await call()
    err = exc_info.value
    assert "Bearer [REDACTED]" in str(err)
    assert err.__cause__ is None
    assert err.__context__ is None
    chain = _exception_chain(err)
    assert not any(isinstance(e, RuntimeError) for e in chain)
    assert not any(raw_token in str(e) for e in chain)


@pytest.mark.asyncio
async def test_tool_errors_reach_client_as_is_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A transport failure reaches the client as isError: true, redacted on the wire and in logs."""

    def error_transport(request: httpx.Request) -> httpx.Response:
        raise httpx.RequestError("Bearer secret-token-abc failure")

    monkeypatch.setattr(
        server.client,
        "_custom_client",
        httpx.AsyncClient(transport=httpx.MockTransport(error_transport)),
    )
    monkeypatch.setattr(server.client, "max_retries", 0)
    caplog.set_level(logging.DEBUG)
    async with Client(server.create_server()) as mcp_client:
        result = await mcp_client.call_tool(
            "sunrun_lead_get", {"prospect_id": "1"}, raise_on_error=False
        )
    assert result.is_error
    text = result.content[0].text  # type: ignore[union-attr]
    assert "secret-token-abc" not in text
    logged = "\n".join(
        record.getMessage()
        + (logging.Formatter().formatException(record.exc_info) if record.exc_info else "")
        for record in caplog.records
    )
    assert "secret-token-abc" not in logged


def test_server_resource_and_prompt() -> None:
    """The export reference resource and the project prompt render their text."""
    reference = server.export_reference()
    assert "Lead, Project__c, Opportunity, ServiceContract" in reference
    assert "LIMIT defaults to 200" in reference
    assert "1 to 2000" in reference
    prompt = server.project_overview_prompt(prospect_id="1001")
    assert "'1001'" in prompt
    assert "sunrun_lead_get" in prompt


def test_cache_hints():
    """Verify RFC 9111 catalog cache hints configuration."""
    expected_keys = {
        "tools/list",
        "prompts/list",
        "resources/list",
        "resources/templates/list",
        "server/discover",
    }
    assert set(server.CACHE_HINTS.keys()) == expected_keys
    for _, hint in server.CACHE_HINTS.items():
        assert hint.ttl_ms == 3600000
        assert hint.scope == "public"


def test_server_main_transports(monkeypatch):
    """Verify CLI transport selection, flag parsing, and deprecation warnings."""
    run_args = {}

    def fake_run(**kwargs):
        nonlocal run_args
        run_args = kwargs

    monkeypatch.setattr(server.mcp, "run", fake_run)

    # stdio
    monkeypatch.setattr("sys.argv", ["sunrun-mcp", "--transport", "stdio"])
    server.main()
    assert run_args.get("transport") == "stdio"

    # streamable-http (default stateful)
    monkeypatch.setattr(
        "sys.argv",
        ["sunrun-mcp", "--transport", "streamable-http", "--port", "9000"],
    )
    server.main()
    assert run_args.get("transport") == "streamable-http"
    assert run_args.get("host") == "127.0.0.1"
    assert run_args.get("port") == 9000
    assert run_args.get("stateless_http") is False
    assert run_args.get("json_response") is False
    assert run_args.get("host_origin_protection") is True

    # streamable-http (explicit stateless + json_response)
    monkeypatch.setattr(
        "sys.argv",
        [
            "sunrun-mcp",
            "--transport",
            "streamable-http",
            "--port",
            "9000",
            "--stateless",
            "--json-response",
        ],
    )
    server.main()
    assert run_args.get("transport") == "streamable-http"
    assert run_args.get("stateless_http") is True
    assert run_args.get("json_response") is True

    # stdio with stateless and json_response flags triggers warnings
    monkeypatch.setattr(
        "sys.argv",
        ["sunrun-mcp", "--transport", "stdio", "--stateless", "--json-response"],
    )
    server.main()
    assert run_args.get("transport") == "stdio"

    # sse
    monkeypatch.setattr("sys.argv", ["sunrun-mcp", "--transport", "sse", "--port", "9001"])
    server.main()
    assert run_args.get("transport") == "sse"
    assert run_args.get("host") == "127.0.0.1"
    assert run_args.get("port") == 9001

    # streamable-http with allowed-host and allowed-origin
    monkeypatch.setattr(
        "sys.argv",
        [
            "sunrun-mcp",
            "--transport",
            "streamable-http",
            "--allowed-host",
            "custom.local",
            "--allowed-origin",
            "https://app.example.com",
        ],
    )
    server.main()
    assert run_args.get("allowed_hosts") == ["custom.local"]
    assert run_args.get("allowed_origins") == ["https://app.example.com"]

    # sse with allowed-host and allowed-origin
    monkeypatch.setattr(
        "sys.argv",
        [
            "sunrun-mcp",
            "--transport",
            "sse",
            "--allowed-host",
            "custom.local",
            "--allowed-origin",
            "https://app.example.com",
        ],
    )
    server.main()
    assert run_args.get("allowed_hosts") == ["custom.local"]
    assert run_args.get("allowed_origins") == ["https://app.example.com"]

    # wildcard bind on streamable-http without --allowed-host fails closed with parser.error,
    # even once the bind policy is satisfied (opt-in here; a token behaves the same)
    monkeypatch.setenv("SUNRUN_MCP_ALLOW_UNAUTHENTICATED_BIND", "1")
    monkeypatch.setattr(
        "sys.argv",
        ["sunrun-mcp", "--transport", "streamable-http", "--host", "0.0.0.0"],
    )
    with pytest.raises(SystemExit):
        server.main()

    # wildcard "*" in --allowed-host fails closed with parser.error
    monkeypatch.setattr(
        "sys.argv",
        ["sunrun-mcp", "--transport", "streamable-http", "--allowed-host", "*"],
    )
    with pytest.raises(SystemExit):
        server.main()


def test_streamable_http_app_allowed_hosts_dynamic_port(monkeypatch):
    """Verify _streamable_http_app uses dynamic port binding for default allowed_hosts."""
    captured_kwargs = {}

    def fake_http_app(**kwargs):
        captured_kwargs.update(kwargs)
        return MagicMock()

    monkeypatch.setattr(server.mcp, "http_app", fake_http_app)
    server.mcp.streamable_http_app(host="0.0.0.0", port=9999)
    assert captured_kwargs["allowed_hosts"] == [
        "0.0.0.0",
        "localhost",
        "0.0.0.0:9999",
        "localhost:9999",
    ]

    captured_kwargs.clear()
    server.mcp.streamable_http_app(allowed_hosts=["explicit.domain"])
    assert captured_kwargs["allowed_hosts"] == ["explicit.domain"]


def test_handle_shutdown():
    """Verify graceful process termination on shutdown signals."""
    with pytest.raises(SystemExit) as exc_info:
        server._handle_shutdown(15, None)
    assert exc_info.value.code == 0


@pytest.mark.asyncio
async def test_server_streamable_http_dispatch() -> None:
    """Verify Streamable HTTP ASGI app dispatches tool calls with MockTransport backend."""
    app = server.mcp.streamable_http_app(stateless_http=True, json_response=True)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000"
        ) as http_c:
            meta = {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
            }
            call_payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "sunrun_lead_get",
                    "arguments": {"prospect_id": "1001"},
                    "_meta": meta,
                },
            }
            res = await http_c.post(
                "/mcp",
                json=call_payload,
                headers={
                    "Content-Type": "application/json",
                    "MCP-Protocol-Version": "2026-07-28",
                    "Mcp-Method": "tools/call",
                    "Mcp-Name": "sunrun_lead_get",
                },
            )
            assert res.status_code == 200
            data = res.json()
            assert "result" in data
            assert "content" in data["result"]


@pytest.mark.asyncio
async def test_tool_error_chain_and_logs_hold_no_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """A chained upstream failure reaches the client and the logs only in redacted form.

    Python keeps a caught exception on ``__context__`` unless the new one is raised outside
    the ``except`` block, and ``from None`` sets ``__suppress_context__``
    (https://docs.python.org/3/library/exceptions.html#exception-context).
    """
    import io
    import traceback

    inner, outer = "hunter2-inner-secret", "sk-outer-secret-12345"

    async def request(method: str, path: str, *args: Any, **kwargs: Any) -> Any:
        try:
            raise RuntimeError(f"pool failed password={inner}")
        except RuntimeError as exc:
            raise ValueError(f"upstream rejected Authorization: Bearer {outer}") from exc

    monkeypatch.setattr(server.client, "request", request)

    with pytest.raises(ToolError) as exc_info:
        await server.lead_get("1001")
    err = exc_info.value
    assert err.__cause__ is None
    assert err.__context__ is None
    assert err.__suppress_context__
    formatted = "".join(traceback.format_exception(err))
    assert inner not in formatted
    assert outer not in formatted
    assert "Bearer [REDACTED]" in formatted

    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(logging.Formatter("%(name)s %(message)s"))
    loggers = [logging.getLogger(), logging.getLogger("fastmcp"), logging.getLogger("mcp")]
    for log in loggers:
        log.addHandler(handler)
    try:
        async with Client(server.create_server()) as client:
            result = await client.call_tool(
                "sunrun_lead_get", {"prospect_id": "1001"}, raise_on_error=False
            )
    finally:
        for log in loggers:
            log.removeHandler(handler)
    assert result.is_error
    text = result.content[0].text  # type: ignore[union-attr]
    assert text == "upstream rejected Authorization: Bearer [REDACTED]"
    logged = buf.getvalue()
    assert "Bearer [REDACTED]" in logged
    assert inner not in logged
    assert outer not in logged
