"""Pytest fixtures and mocked HTTP transports."""

import importlib.util
import json
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

# The floor test drives a child pytest with this plugin's pytester fixture.
pytest_plugins = ["pytester"]

# ``sunrun_mcp.server`` builds its module-level ``mcp`` from these variables when it
# is imported, which happens at collection, before any fixture runs. Clear the shell's
# values first so a token exported for a manual run can't leak into the suite.
AUTH_ENV_NAMES = (
    "SUNRUN_MCP_AUTH_TOKEN",
    "SUNRUN_MCP_ALLOW_UNAUTHENTICATED_BIND",
)
for _name in AUTH_ENV_NAMES:
    os.environ.pop(_name, None)
os.environ.pop("SUNRUN_MCP_ENABLE_SKILLS", None)


@pytest.fixture(autouse=True)
def _clear_server_auth_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a token or opt-in already set in the shell out of every test.

    Tests that need auth set the variables themselves with ``monkeypatch.setenv``.
    """
    for name in AUTH_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("SUNRUN_MCP_ENABLE_SKILLS", raising=False)
    # The module-level ``mcp`` was built at import, so a shell token may already be
    # attached to it even after the env vars are cleared.
    import sunrun_mcp.server as server_mod

    if getattr(server_mod, "mcp", None) is not None:
        monkeypatch.setattr(server_mod.mcp, "auth", None)


def code_mode_ci_guard_error(environ: dict[str, str] | None = None) -> str | None:
    """Return an error when CI runs without the Code Mode sandbox, else None.

    Code Mode tests ``pytest.importorskip("pydantic_monty")`` so a local run without the
    ``code-mode`` extra still passes. In CI (``CI`` set, as on GitHub Actions) a missing
    sandbox would turn those tests into silent skips, so the session aborts instead.
    """
    env = os.environ if environ is None else environ
    if not env.get("CI"):
        return None
    if importlib.util.find_spec("pydantic_monty") is not None:
        return None
    return (
        "CI is set but pydantic_monty is not installed: install the code-mode extra "
        "(uv sync --locked --extra dev --extra code-mode) so Code Mode tests run, not skip."
    )


def pytest_sessionstart(session: pytest.Session) -> None:
    """Abort a CI session that would silently skip the Code Mode tests."""
    error = code_mode_ci_guard_error()
    if error is not None:
        pytest.exit(error, returncode=3)


LIVE_REQUIRED_ENV = ("SUNRUN_USERNAME", "SUNRUN_PASSWORD")


def live_skip_reason(environ: dict[str, str] | None = None) -> str | None:
    """Return why a live test must skip, or None when it may run.

    Live tests run only when ``MCP_LIVE_TESTS`` is ``1`` and every name in
    ``LIVE_REQUIRED_ENV`` is non-empty. The reason lists missing names and never a value.
    """
    env = os.environ if environ is None else environ
    if env.get("MCP_LIVE_TESTS") != "1":
        return "MCP_LIVE_TESTS is not 1"
    missing = [name for name in LIVE_REQUIRED_ENV if not env.get(name, "").strip()]
    if missing:
        return "missing or empty: " + ", ".join(missing)
    return None


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip live items unless the opt-in and credentials are set."""
    del config
    reason = live_skip_reason()
    if reason is None:
        return
    skip = pytest.mark.skip(reason=reason)
    for item in items:
        if item.get_closest_marker("live") is not None:
            item.add_marker(skip)


# ── Fake Sunrun upstream ──────────────────────────────────────────────────────────

LOGIN_URL = "https://sunrun.my.site.com/partners/services/apexrest"
REST_BASE = "https://sunrun--uat.sandbox.my.salesforce.com/services/apexrest"
DATA_ROOT = "https://sunrun--uat.sandbox.my.salesforce.com"
WEBHOOK_BASE = "https://api.partners-sandbox.sunrun.com"
FAKE_SESSION_ID = "00DfakeSession0001!AQ4AQfakeSessionToken"
FAKE_ACCESS_TOKEN = "fake-webhook-access-token-0001"
FAKE_SHARED_KEY = "fake-shared-key-0123456789"
FAKE_PASSWORD = "fake-rest-password"
FAKE_WEBHOOK_SECRET = "fake-webhook-secret"

Responder = Callable[[httpx.Request], httpx.Response]


def default_routes() -> dict[tuple[str, str], Any]:
    """Return the JSON body for each route the fake upstream answers by default."""
    return {
        ("GET", "/services/apexrest/v2/leads/1001"): {
            "prospectId": 1001,
            "firstName": "Ada",
            "leadStatus": "Qualified",
        },
        ("GET", "/services/apexrest/v2/contracts/1001"): {
            "prospectId": 1001,
            "contractStatus": "Signed",
        },
        ("GET", "/services/apexrest/v2/proposals/P-1"): {"proposalId": "P-1", "status": "Active"},
        ("GET", "/services/apexrest/v2/P-1/assetInfo"): {"proposalId": "P-1", "assets": []},
        ("GET", "/services/apexrest/v2/proposals/P-1/attachments"): [
            {"documentName": "Plan Set", "documentType": "PDF"}
        ],
        ("GET", "/services/apexrest/v2/register/meter"): {"types": ["Revenue Grade"]},
        ("GET", "/services/apexrest/v2/register/gateway"): {"types": ["Cellular"]},
        ("GET", "/services/apexrest/v2/getPartnerSowDetail/a0X000000000001"): {
            "recordId": "a0X000000000001",
            "status": "Open",
        },
        ("GET", "/v3/webhooks/registration"): {
            "url": "https://partner.example.com/hooks/sunrun",
            "sharedKey": FAKE_SHARED_KEY,
        },
        ("GET", "/services/data/v64.0/query"): {
            "totalSize": 3,
            "done": False,
            "nextRecordsUrl": "/services/data/v64.0/query/01gD0000002HU6KIAW-2",
            "records": [{"Id": "00Q1"}, {"Id": "00Q2"}],
        },
        ("GET", "/services/data/v64.0/query/01gD0000002HU6KIAW-2"): {
            "totalSize": 3,
            "done": True,
            "records": [{"Id": "00Q3"}],
        },
    }


@dataclass
class FakeSunrun:
    """In-memory Sunrun Partner API: login, webhook OAuth2, and the read-only routes.

    ``routes`` maps ``(method, path)`` to a JSON body or a responder; ``login`` and
    ``token`` override the auth responses; ``requests`` records every request.
    """

    routes: dict[tuple[str, str], Any] = field(default_factory=default_routes)
    login: Responder | None = None
    token: Responder | None = None
    requests: list[httpx.Request] = field(default_factory=list)
    session_id: str = FAKE_SESSION_ID
    access_token: str = FAKE_ACCESS_TOKEN

    def calls(self, path: str) -> list[httpx.Request]:
        """Return the recorded requests to ``path``."""
        return [request for request in self.requests if request.url.path == path]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "POST" and path.endswith("/v2/login"):
            if self.login is not None:
                return self.login(request)
            return httpx.Response(
                200,
                json={
                    "sessionId": self.session_id,
                    "restApiBaseUrl": REST_BASE,
                    "passwordExpired": False,
                },
            )
        if request.method == "POST" and path == "/auth/oauth2/token":
            if self.token is not None:
                return self.token(request)
            return httpx.Response(
                200,
                json={
                    "access_token": self.access_token,
                    "token_type": "Bearer",
                    "expires_in": 3599,
                },
            )
        route = self.routes.get((request.method, path))
        if route is None:
            return httpx.Response(
                404,
                json=[
                    {"message": "The requested resource does not exist", "errorCode": "NOT_FOUND"}
                ],
            )
        if callable(route):
            response: httpx.Response = route(request)
            return response
        return httpx.Response(
            200, content=json.dumps(route).encode(), headers={"content-type": "application/json"}
        )


@pytest.fixture
def fake_sunrun() -> FakeSunrun:
    """A fresh fake Sunrun upstream for one test."""
    return FakeSunrun()


@pytest.fixture
def mock_transport(fake_sunrun: FakeSunrun) -> httpx.MockTransport:
    """``httpx.MockTransport`` that answers from ``fake_sunrun``."""
    return httpx.MockTransport(fake_sunrun.handler)


@pytest.fixture(autouse=True)
def mock_server_client(
    request: pytest.FixtureRequest, mock_transport: httpx.MockTransport
) -> Iterator[None]:
    """Point ``sunrun_mcp.server.client`` at the fake upstream with test credentials.

    A live item keeps the real client. The autouse mock must not wrap it, or
    ``-m live`` never reaches an upstream.
    """
    if request.node.get_closest_marker("live") is not None:
        yield
        return
    from sunrun_mcp import server

    client = server.client
    saved = {
        name: getattr(client, name)
        for name in (
            "_custom_client",
            "username",
            "password",
            "webhook_username",
            "webhook_password",
            "_session",
            "_token",
        )
    }
    client._custom_client = httpx.AsyncClient(transport=mock_transport)
    client.username = "partner@example.com"
    client.password = FAKE_PASSWORD
    client.webhook_username = "webhook-client"
    client.webhook_password = FAKE_WEBHOOK_SECRET
    client._session = None
    client._token = None
    yield
    for name, value in saved.items():
        setattr(client, name, value)


@pytest.fixture
def probe_write() -> Iterator[str]:
    """Add a write tool (``readOnlyHint=False``) to the product sub-server for gate tests.

    A throwaway write tool for gate tests that need a tool outside the product catalog. It
    is removed again after the test.
    """
    from fastmcp.tools import Tool
    from mcp.types import ToolAnnotations

    from sunrun_mcp.tools import partner_server

    def probe_write(name: str = "x") -> dict[str, str]:
        return {"written": name}

    partner_server.add_tool(
        Tool.from_function(
            probe_write,
            name="probe_write",
            annotations=ToolAnnotations(
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=False,
                open_world_hint=False,
            ),
        )
    )
    yield "sunrun_probe_write"
    partner_server.local_provider.remove_tool("probe_write")
