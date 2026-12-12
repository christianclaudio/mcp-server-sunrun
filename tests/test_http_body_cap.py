"""HTTP request-body cap: 413 over ``MAX_REQUEST_BODY_SIZE``, on every path that builds the app."""

from __future__ import annotations

import inspect
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
import uvicorn
from fastmcp import FastMCP

import sunrun_mcp.server as srv
from sunrun_mcp.auth import AUTH_TOKEN_ENV, SharedTokenVerifier

TOKEN = "correct-horse-battery-staple-413"
SMALL_CAP = 8 * 1024
HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "MCP-Protocol-Version": "2026-07-28",
    "Mcp-Method": "server/discover",
}
DISCOVER = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "server/discover",
    "params": {
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {},
        }
    },
}
HTTP_APP_SIGNATURE = inspect.signature(FastMCP.http_app)


def _discover_body(size: int) -> bytes:
    """A valid ``server/discover`` request padded with trailing spaces to exactly ``size`` bytes."""
    raw = json.dumps(DISCOVER).encode()
    assert len(raw) <= size
    return raw.ljust(size)


@asynccontextmanager
async def _client(app: Any) -> AsyncIterator[httpx.AsyncClient]:
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000"
        ) as client:
            yield client


async def _status(
    client: httpx.AsyncClient, content: Any, extra: dict[str, str] | None = None
) -> int:
    res = await client.post("/mcp", content=content, headers={**HEADERS, **(extra or {})})
    return res.status_code


async def _chunks(total: int, size: int = 1024) -> AsyncIterator[bytes]:
    """A body with no Content-Length (chunked), ``total`` bytes in ``size``-byte pieces."""
    sent = 0
    while sent < total:
        piece = min(size, total - sent)
        yield b" " * piece
        sent += piece


@pytest.fixture
def small_cap(monkeypatch: pytest.MonkeyPatch) -> int:
    """Shrink the cap so over-cap bodies stay small. The constant is read at call time."""
    monkeypatch.setattr(srv, "MAX_REQUEST_BODY_SIZE", SMALL_CAP)
    return SMALL_CAP


def _bridge_app() -> Any:
    return srv.create_server().streamable_http_app(stateless_http=True, json_response=True)


# ── the constant ───────────────────────────────────────────────────────────────


def test_default_cap_is_four_mebibytes_in_bytes() -> None:
    assert srv.MAX_REQUEST_BODY_SIZE == 4 * 1024 * 1024 == 4194304


# ── (a) 413 through the bridge ─────────────────────────────────────────────────


async def test_bridge_rejects_declared_content_length_over_cap() -> None:
    """The real 4 MiB cap: the declared length alone gets 413, before any body is read."""
    cap = srv.MAX_REQUEST_BODY_SIZE
    async with _client(_bridge_app()) as client:
        res = await client.post(
            "/mcp", content=b"{}", headers={**HEADERS, "Content-Length": str(cap + 1)}
        )
    assert res.status_code == 413
    assert res.text == "Request body too large"


async def test_bridge_rejects_a_body_one_byte_over_the_cap(small_cap: int) -> None:
    async with _client(_bridge_app()) as client:
        res = await client.post("/mcp", content=_discover_body(small_cap + 1), headers=HEADERS)
    assert res.status_code == 413


async def test_bridge_rejects_a_chunked_body_over_the_cap(small_cap: int) -> None:
    """No Content-Length: the byte count of the streamed chunks is what trips the limit."""
    async with _client(_bridge_app()) as client:
        res = await client.post("/mcp", content=_chunks(small_cap + 1), headers=HEADERS)
    assert res.status_code == 413


# ── (b) normal and at-cap bodies pass ──────────────────────────────────────────


async def test_bridge_accepts_a_normal_body() -> None:
    async with _client(_bridge_app()) as client:
        res = await client.post("/mcp", json=DISCOVER, headers=HEADERS)
    assert res.status_code == 200
    assert "supportedVersions" in res.json()["result"]


async def test_bridge_accepts_a_body_exactly_at_the_cap(small_cap: int) -> None:
    async with _client(_bridge_app()) as client:
        res = await client.post("/mcp", content=_discover_body(small_cap), headers=HEADERS)
    assert res.status_code == 200
    assert "supportedVersions" in res.json()["result"]


# ── auth runs before the size check ────────────────────────────────────────────


@pytest.mark.parametrize(("auth_header", "expected"), [(None, 401), (f"Bearer {TOKEN}", 413)])
async def test_bearer_check_runs_before_the_size_check(
    monkeypatch: pytest.MonkeyPatch, small_cap: int, auth_header: str | None, expected: int
) -> None:
    monkeypatch.setenv(AUTH_TOKEN_ENV, TOKEN)
    server = srv.create_server()
    assert isinstance(server.auth, SharedTokenVerifier)
    app = server.streamable_http_app(stateless_http=True, json_response=True)
    headers = dict(HEADERS)
    if auth_header is not None:
        headers["Authorization"] = auth_header
    async with _client(app) as client:
        res = await client.post("/mcp", content=_discover_body(small_cap + 1), headers=headers)
    assert res.status_code == expected


# ── (c) run(transport="streamable-http") builds its app with the cap ───────────


def test_run_path_serves_an_app_with_the_cap(
    monkeypatch: pytest.MonkeyPatch, small_cap: int
) -> None:
    """``main()`` -> ``run`` -> ``run_http_async`` -> ``self.http_app``; the serve call is replaced.

    ``uvicorn.Server.serve`` is patched so no socket opens. In its place the test drives the
    very app uvicorn would have served, in process, through ``httpx.ASGITransport``.
    """
    fresh = srv.create_server()
    monkeypatch.setattr(srv, "mcp", fresh)
    seen: dict[str, Any] = {}

    async def fake_serve(self: uvicorn.Server, sockets: Any = None) -> None:
        seen["sockets"] = sockets
        async with _client(self.config.app) as client:
            seen["over"] = await _status(client, _discover_body(small_cap + 1))
            seen["declared"] = await _status(client, b"{}", {"Content-Length": str(small_cap + 1)})
            seen["normal"] = await _status(client, _discover_body(small_cap))

    monkeypatch.setattr(uvicorn.Server, "serve", fake_serve)
    monkeypatch.setattr(
        "sys.argv",
        ["sunrun-mcp", "--transport", "streamable-http", "--stateless", "--json-response"],
    )
    srv.main()
    assert seen == {"sockets": None, "over": 413, "declared": 413, "normal": 200}


# ── the shadow: fill when missing or None, explicit wins, the rest passes through ──


@pytest.fixture
def http_app_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Record what reaches the real ``FastMCP.http_app`` (by parameter name), then delegate."""
    real = FastMCP.http_app
    calls: list[dict[str, Any]] = []

    def spy(self: FastMCP, *args: Any, **kwargs: Any) -> Any:
        arguments = dict(HTTP_APP_SIGNATURE.bind(self, *args, **kwargs).arguments)
        arguments.pop("self")
        calls.append(arguments)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(FastMCP, "http_app", spy)
    return calls


def test_shadow_fills_the_default_when_the_argument_is_missing(
    http_app_calls: list[dict[str, Any]],
) -> None:
    srv.create_server().http_app()
    assert http_app_calls == [{"max_request_body_size": srv.MAX_REQUEST_BODY_SIZE}]


def test_shadow_treats_an_explicit_none_as_the_house_default(
    http_app_calls: list[dict[str, Any]],
) -> None:
    srv.create_server().http_app(max_request_body_size=None)
    assert http_app_calls == [{"max_request_body_size": srv.MAX_REQUEST_BODY_SIZE}]


def test_shadow_lets_an_explicit_integer_win(http_app_calls: list[dict[str, Any]]) -> None:
    server = srv.create_server()
    server.http_app(max_request_body_size=123456)
    # The 12th positional parameter is max_request_body_size; positional values win too.
    server.http_app(*([None] * 4), "http", *([None] * 6), 654321)
    assert [call["max_request_body_size"] for call in http_app_calls] == [123456, 654321]


def test_shadow_passes_every_other_argument_through_unchanged(
    http_app_calls: list[dict[str, Any]],
) -> None:
    srv.create_server().http_app(
        "/custom",
        stateless_http=True,
        json_response=True,
        transport="http",
        allowed_hosts=["example.test"],
    )
    assert http_app_calls == [
        {
            "path": "/custom",
            "stateless_http": True,
            "json_response": True,
            "transport": "http",
            "allowed_hosts": ["example.test"],
            "max_request_body_size": srv.MAX_REQUEST_BODY_SIZE,
        }
    ]


def test_shadow_rejects_arguments_the_real_method_would_reject() -> None:
    with pytest.raises(TypeError):
        srv.create_server().http_app(no_such_option=1)


async def test_shadowed_app_still_serves_the_custom_path() -> None:
    app = srv.create_server().http_app(path="/custom", stateless_http=True, json_response=True)
    async with _client(app) as client:
        found = await client.post("/custom", json=DISCOVER, headers=HEADERS)
        missing = await client.post("/mcp", json=DISCOVER, headers=HEADERS)
    assert found.status_code == 200
    assert missing.status_code == 404


# ── (d) an explicit cap passed to http_app wins over the default ───────────────


async def test_explicit_cap_wins_over_the_default(small_cap: int) -> None:
    body = _discover_body(small_cap + 1024)
    default_app = srv.create_server().http_app(stateless_http=True, json_response=True)
    none_app = srv.create_server().http_app(
        stateless_http=True, json_response=True, max_request_body_size=None
    )
    wider_app = srv.create_server().http_app(
        stateless_http=True, json_response=True, max_request_body_size=small_cap + 2048
    )
    results = []
    for app in (default_app, none_app, wider_app):
        async with _client(app) as client:
            results.append((await client.post("/mcp", content=body, headers=HEADERS)).status_code)
    assert results == [413, 413, 200]


async def test_explicit_cap_also_wins_through_the_bridge_kwargs(small_cap: int) -> None:
    body = _discover_body(small_cap + 1024)
    app = srv.create_server().streamable_http_app(
        stateless_http=True, json_response=True, max_request_body_size=small_cap + 2048
    )
    async with _client(app) as client:
        res = await client.post("/mcp", content=body, headers=HEADERS)
    assert res.status_code == 200


def test_bridge_fills_the_default_for_missing_and_none(
    http_app_calls: list[dict[str, Any]],
) -> None:
    """The bridge sets the default itself, so a server without the shadow is capped too."""
    bare = FastMCP("bare")
    srv._streamable_http_app(bare)
    srv._streamable_http_app(bare, max_request_body_size=None)
    srv._streamable_http_app(bare, max_request_body_size=777)
    assert [call["max_request_body_size"] for call in http_app_calls] == [
        srv.MAX_REQUEST_BODY_SIZE,
        srv.MAX_REQUEST_BODY_SIZE,
        777,
    ]


# ── which servers carry the shadow, and SSE ────────────────────────────────────


def test_skills_outer_server_carries_the_shadow(monkeypatch: pytest.MonkeyPatch) -> None:
    outer = srv.create_server(enable_skills=True)
    assert outer is not srv.mcp
    assert outer.http_app.__func__ is srv._http_app  # type: ignore[attr-defined]
    assert srv.create_server().http_app.__func__ is srv._http_app  # type: ignore[attr-defined]


def test_sse_app_still_builds_and_is_not_capped_by_the_constant(
    http_app_calls: list[dict[str, Any]],
) -> None:
    """FastMCP ignores ``max_request_body_size`` for SSE; the SDK's own 4 MiB limit applies."""
    app = srv.create_server().http_app(transport="sse")
    assert app is not None
    assert http_app_calls[0]["transport"] == "sse"
