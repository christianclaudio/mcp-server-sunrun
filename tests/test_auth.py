"""Internal authentication: REST login sessions and the optional webhook OAuth2 client."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from sunrun_mcp import server
from sunrun_mcp.client import (
    SESSION_REFRESH_MARGIN_SECONDS,
    WEBHOOK_TOKEN_TTL_SECONDS,
    SunrunClient,
)
from sunrun_mcp.config import DEFAULT_LOGIN_URL, WEBHOOK_BASE_URLS, Settings
from sunrun_mcp.errors import (
    MASK,
    AuthenticationError,
    ConfigurationError,
    SunrunError,
    redact_message,
)
from tests.conftest import (
    FAKE_ACCESS_TOKEN,
    FAKE_PASSWORD,
    FAKE_SESSION_ID,
    FAKE_WEBHOOK_SECRET,
    LOGIN_URL,
    REST_BASE,
    WEBHOOK_BASE,
    FakeSunrun,
)

LEAD = "/services/apexrest/v2/leads/1001"
WEBHOOK = "/v3/webhooks/registration"


class Clock:
    """A settable monotonic clock."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
async def make_client(
    fake_sunrun: FakeSunrun, clock: Clock
) -> AsyncIterator[Callable[..., SunrunClient]]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake_sunrun.handler))

    def build(**kwargs: Any) -> SunrunClient:
        options: dict[str, Any] = {
            "username": "partner@example.com",
            "password": FAKE_PASSWORD,
            "sandbox": True,
            "login_url": LOGIN_URL,
            "webhook_username": "webhook-client",
            "webhook_password": FAKE_WEBHOOK_SECRET,
            "max_retries": 0,
            "http_client": http,
            "clock": clock,
        }
        options.update(kwargs)
        return SunrunClient(**options)

    yield build
    await http.aclose()


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def _logins(fake: FakeSunrun) -> list[httpx.Request]:
    return [r for r in fake.requests if r.url.path.endswith("/v2/login")]


def _tokens(fake: FakeSunrun) -> list[httpx.Request]:
    return fake.calls("/auth/oauth2/token")


def _login_body(body: Any, status: int = 200) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(status, json=body)


# ── REST login ────────────────────────────────────────────────────────────────


def test_settings_defaults_are_staging_and_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "SUNRUN_SANDBOX",
        "SUNRUN_READONLY",
        "SUNRUN_LOGIN_URL",
        "SUNRUN_SESSION_TTL_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    defaults = Settings(_env_file=None)  # type: ignore[call-arg]
    assert defaults.SANDBOX is True
    assert defaults.READONLY is True
    assert defaults.LOGIN_URL == DEFAULT_LOGIN_URL
    assert defaults.SESSION_TTL_SECONDS == 7200
    assert WEBHOOK_BASE_URLS == {
        True: "https://api.partners-sandbox.sunrun.com",
        False: "https://api.partners.sunrun.com",
    }


@pytest.mark.asyncio
async def test_login_posts_basic_auth_and_the_json_body(
    fake_sunrun: FakeSunrun, make_client: Callable[..., SunrunClient]
) -> None:
    client = make_client()
    assert await client.get_lead(1001) == {
        "prospectId": 1001,
        "firstName": "Ada",
        "leadStatus": "Qualified",
    }
    [login] = _logins(fake_sunrun)
    assert str(login.url) == f"{LOGIN_URL}/v2/login"
    assert login.headers["Authorization"] == _basic("partner@example.com", FAKE_PASSWORD)
    assert json.loads(login.content) == {
        "userName": "partner@example.com",
        "password": FAKE_PASSWORD,
        "sandbox": True,
    }
    [call] = fake_sunrun.calls(LEAD)
    assert str(call.url) == f"{REST_BASE}/v2/leads/1001"
    assert call.headers["Authorization"] == f"Bearer {FAKE_SESSION_ID}"


@pytest.mark.asyncio
async def test_production_login_sends_sandbox_false(
    fake_sunrun: FakeSunrun, make_client: Callable[..., SunrunClient]
) -> None:
    client = make_client(sandbox=False, webhook_base_url=None)
    await client.get_lead("1001")
    assert json.loads(_logins(fake_sunrun)[0].content)["sandbox"] is False
    assert client.webhook_base_url == "https://api.partners.sunrun.com"
    assert make_client(webhook_base_url=None).webhook_base_url == WEBHOOK_BASE


@pytest.mark.asyncio
async def test_session_is_reused_until_the_refresh_margin(
    fake_sunrun: FakeSunrun, make_client: Callable[..., SunrunClient], clock: Clock
) -> None:
    client = make_client(session_ttl=7200)
    await client.get_lead(1001)
    clock.now += 7200 - SESSION_REFRESH_MARGIN_SECONDS - 1
    await client.get_lead(1001)
    assert len(_logins(fake_sunrun)) == 1
    clock.now += 1
    await client.get_lead(1001)
    assert len(_logins(fake_sunrun)) == 2


@pytest.mark.asyncio
async def test_close_forgets_the_session(
    fake_sunrun: FakeSunrun, make_client: Callable[..., SunrunClient]
) -> None:
    client = make_client()
    await client.get_lead(1001)
    await client.close()
    await client.get_lead(1001)
    assert len(_logins(fake_sunrun)) == 2


@pytest.mark.asyncio
async def test_a_401_logs_in_again_and_retries_once(
    fake_sunrun: FakeSunrun, make_client: Callable[..., SunrunClient]
) -> None:
    answers = iter(
        [
            httpx.Response(
                401, json=[{"message": "Session expired", "errorCode": "INVALID_SESSION_ID"}]
            )
        ]
    )

    def lead(request: httpx.Request) -> httpx.Response:
        return next(answers, httpx.Response(200, json={"prospectId": 1001}))

    fake_sunrun.routes[("GET", LEAD)] = lead
    client = make_client()
    assert await client.get_lead(1001) == {"prospectId": 1001}
    assert len(_logins(fake_sunrun)) == 2
    assert len(fake_sunrun.calls(LEAD)) == 2


@pytest.mark.asyncio
async def test_a_second_401_is_an_authentication_error(
    fake_sunrun: FakeSunrun, make_client: Callable[..., SunrunClient]
) -> None:
    fake_sunrun.routes[("GET", LEAD)] = lambda request: httpx.Response(
        401, json=[{"message": "Session expired or invalid", "errorCode": "INVALID_SESSION_ID"}]
    )
    client = make_client()
    with pytest.raises(AuthenticationError, match="INVALID_SESSION_ID"):
        await client.get_lead(1001)
    assert len(fake_sunrun.calls(LEAD)) == 2
    assert len(_logins(fake_sunrun)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("username", "password"), [("", "pw"), ("  ", "pw"), ("user", "")])
async def test_missing_rest_credentials_are_a_configuration_error(
    fake_sunrun: FakeSunrun,
    make_client: Callable[..., SunrunClient],
    username: str,
    password: str,
) -> None:
    client = make_client(username=username, password=password)
    with pytest.raises(ConfigurationError, match="SUNRUN_USERNAME and SUNRUN_PASSWORD"):
        await client.get_lead(1001)
    assert fake_sunrun.requests == []


@pytest.mark.asyncio
async def test_a_rejected_login_names_the_reason_but_not_the_password(
    fake_sunrun: FakeSunrun, make_client: Callable[..., SunrunClient]
) -> None:
    fake_sunrun.login = _login_body(
        {"message": f"bad login for password={FAKE_PASSWORD}", "errorCode": "INVALID_LOGIN"}, 401
    )
    client = make_client()
    with pytest.raises(AuthenticationError) as exc_info:
        await client.get_lead(1001)
    text = str(exc_info.value)
    assert text.startswith("Sunrun login failed: HTTP 401")
    assert "INVALID_LOGIN" in text
    assert FAKE_PASSWORD not in text
    assert FAKE_PASSWORD not in repr(client)
    assert fake_sunrun.calls(LEAD) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "error", "message"),
    [
        (["not", "an", "object"], AuthenticationError, "not a JSON object"),
        (
            {"sessionId": FAKE_SESSION_ID, "restApiBaseUrl": REST_BASE, "passwordExpired": True},
            AuthenticationError,
            "password has expired",
        ),
        ({"restApiBaseUrl": REST_BASE}, AuthenticationError, "has no sessionId"),
        ({"sessionId": "  ", "restApiBaseUrl": REST_BASE}, AuthenticationError, "has no sessionId"),
        ({"sessionId": FAKE_SESSION_ID}, AuthenticationError, "has no restApiBaseUrl"),
        (
            {"sessionId": FAKE_SESSION_ID, "restApiBaseUrl": 7},
            AuthenticationError,
            "has no restApiBaseUrl",
        ),
        (
            {
                "sessionId": FAKE_SESSION_ID,
                "restApiBaseUrl": "http://sunrun.my.salesforce.com/services/apexrest",
            },
            SunrunError,
            "unsafe restApiBaseUrl",
        ),
        (
            {"sessionId": FAKE_SESSION_ID, "restApiBaseUrl": "https://10.0.0.5/services/apexrest"},
            SunrunError,
            "unsafe restApiBaseUrl",
        ),
        (
            {
                "sessionId": FAKE_SESSION_ID,
                "restApiBaseUrl": "https://evil.example.com/services/apexrest",
            },
            SunrunError,
            "outside Salesforce: evil.example.com",
        ),
        (
            {
                "sessionId": FAKE_SESSION_ID,
                "restApiBaseUrl": "https://salesforce.com.evil.example/services/apexrest",
            },
            SunrunError,
            "outside Salesforce",
        ),
        (
            {
                "sessionId": FAKE_SESSION_ID,
                "restApiBaseUrl": "https://x.my.salesforce.com/services/data",
            },
            SunrunError,
            "not an Apex REST base",
        ),
        (
            {
                "sessionId": FAKE_SESSION_ID,
                "restApiBaseUrl": "https://x.my.salesforce.com/services/apexrest?x=1",
            },
            SunrunError,
            "not an Apex REST base",
        ),
    ],
)
async def test_bad_login_responses_fail_closed(
    fake_sunrun: FakeSunrun,
    make_client: Callable[..., SunrunClient],
    body: Any,
    error: type[Exception],
    message: str,
) -> None:
    fake_sunrun.login = _login_body(body)
    client = make_client()
    with pytest.raises(error, match=message) as exc_info:
        await client.get_lead(1001)
    assert FAKE_SESSION_ID not in str(exc_info.value)
    assert fake_sunrun.calls(LEAD) == []


@pytest.mark.asyncio
async def test_login_rest_base_outside_allowed_hosts_is_refused(
    fake_sunrun: FakeSunrun, make_client: Callable[..., SunrunClient]
) -> None:
    client = make_client(allowed_hosts="sunrun.my.site.com,api.partners-sandbox.sunrun.com")
    with pytest.raises(SunrunError, match="unsafe restApiBaseUrl"):
        await client.get_lead(1001)


@pytest.mark.asyncio
async def test_a_site_prefixed_rest_base_keeps_its_prefix_for_soql(
    fake_sunrun: FakeSunrun, make_client: Callable[..., SunrunClient]
) -> None:
    fake_sunrun.login = _login_body(
        {
            "sessionId": FAKE_SESSION_ID,
            "restApiBaseUrl": "https://Sunrun.my.site.com/partners/services/apexrest/",
        }
    )
    fake_sunrun.routes[("GET", "/partners/services/data/v64.0/query")] = {"records": []}
    fake_sunrun.routes[("GET", "/partners/services/apexrest/v2/leads/1001")] = {"prospectId": 1001}
    client = make_client()
    assert await client.query("SELECT Id FROM Lead LIMIT 1") == {"records": []}
    assert await client.get_lead(1001) == {"prospectId": 1001}
    [query] = fake_sunrun.calls("/partners/services/data/v64.0/query")
    assert query.url.host == "sunrun.my.site.com"


# ── Webhook OAuth2 client ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_webhook_token_uses_client_credentials_and_is_cached(
    fake_sunrun: FakeSunrun, make_client: Callable[..., SunrunClient], clock: Clock
) -> None:
    client = make_client()
    await client.get_webhook_registration()
    [token] = _tokens(fake_sunrun)
    assert str(token.url) == f"{WEBHOOK_BASE}/auth/oauth2/token"
    assert token.headers["Authorization"] == _basic("webhook-client", FAKE_WEBHOOK_SECRET)
    assert token.content == b"grant_type=client_credentials"
    [call] = fake_sunrun.calls(WEBHOOK)
    assert call.url.host == "api.partners-sandbox.sunrun.com"
    assert call.headers["Authorization"] == f"Bearer {FAKE_ACCESS_TOKEN}"
    assert _logins(fake_sunrun) == []

    clock.now += 3599 - SESSION_REFRESH_MARGIN_SECONDS - 1
    await client.get_webhook_registration()
    assert len(_tokens(fake_sunrun)) == 1
    clock.now += 1
    await client.get_webhook_registration()
    assert len(_tokens(fake_sunrun)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expires_in", "lifetime"),
    [
        (600, 600.0),
        (900.5, 900.5),
        (None, WEBHOOK_TOKEN_TTL_SECONDS),
        ("600", WEBHOOK_TOKEN_TTL_SECONDS),
        (True, WEBHOOK_TOKEN_TTL_SECONDS),
        (0, WEBHOOK_TOKEN_TTL_SECONDS),
        (-5, WEBHOOK_TOKEN_TTL_SECONDS),
    ],
)
async def test_webhook_token_lifetime_follows_expires_in(
    fake_sunrun: FakeSunrun,
    make_client: Callable[..., SunrunClient],
    clock: Clock,
    expires_in: Any,
    lifetime: float,
) -> None:
    body: dict[str, Any] = {"access_token": FAKE_ACCESS_TOKEN}
    if expires_in is not None:
        body["expires_in"] = expires_in
    fake_sunrun.token = _login_body(body)
    client = make_client()
    await client.get_webhook_registration()
    clock.now += lifetime - SESSION_REFRESH_MARGIN_SECONDS - 0.25
    await client.get_webhook_registration()
    assert len(_tokens(fake_sunrun)) == 1
    clock.now += 0.25
    await client.get_webhook_registration()
    assert len(_tokens(fake_sunrun)) == 2


@pytest.mark.asyncio
async def test_a_webhook_401_fetches_a_new_token_once(
    fake_sunrun: FakeSunrun, make_client: Callable[..., SunrunClient]
) -> None:
    answers = iter([httpx.Response(401, json={"error": "invalid_token"})])
    fake_sunrun.routes[("GET", WEBHOOK)] = lambda request: next(
        answers, httpx.Response(200, json={"url": "https://partner.example.com/hook"})
    )
    client = make_client()
    assert await client.get_webhook_registration() == {"url": "https://partner.example.com/hook"}
    assert len(_tokens(fake_sunrun)) == 2


MISSING_WEBHOOK_CREDS = (
    "Sunrun webhook credentials are not configured: set SUNRUN_WEBHOOK_USERNAME and "
    "SUNRUN_WEBHOOK_PASSWORD. REST login credentials do not work for webhooks."
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("username", "password"), [("", FAKE_WEBHOOK_SECRET), (" ", "x"), ("id", "")]
)
async def test_missing_webhook_credentials_are_a_clean_error(
    fake_sunrun: FakeSunrun,
    make_client: Callable[..., SunrunClient],
    username: str,
    password: str,
) -> None:
    """The missing-webhook-credentials error reaches the client whole, with nothing masked."""
    client = make_client(webhook_username=username, webhook_password=password)
    assert client.webhook_configured is False
    with pytest.raises(ConfigurationError) as exc_info:
        await client.get_webhook_registration()
    assert str(exc_info.value) == MISSING_WEBHOOK_CREDS
    assert MASK not in str(exc_info.value)
    assert fake_sunrun.requests == []


def test_missing_webhook_credentials_message_survives_redaction() -> None:
    """redact_message leaves the missing-webhook-credentials message exactly as written."""
    assert redact_message(MISSING_WEBHOOK_CREDS) == MISSING_WEBHOOK_CREDS
    assert MASK not in redact_message(MISSING_WEBHOOK_CREDS)


@pytest.mark.asyncio
async def test_webhook_tool_reports_missing_credentials_ungarbled(
    fake_sunrun: FakeSunrun, monkeypatch: pytest.MonkeyPatch
) -> None:
    """sunrun_webhook_get returns the full not_configured message through the tool path."""

    monkeypatch.setattr(server.client, "webhook_password", "")
    async with Client(server.create_server()) as mcp_client:
        with pytest.raises(ToolError) as exc_info:
            await mcp_client.call_tool("sunrun_webhook_get", {})
    error = json.loads(str(exc_info.value))["error"]
    assert error == {"type": "not_configured", "message": MISSING_WEBHOOK_CREDS}
    assert MASK not in str(exc_info.value)
    assert fake_sunrun.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (
            401,
            {"error": "invalid_client", "error_description": "Bad client"},
            "token request failed: HTTP 401",
        ),
        (200, {"token_type": "Bearer"}, "has no access_token"),
        (200, {"access_token": "  "}, "has no access_token"),
        (200, ["x"], "has no access_token"),
    ],
)
async def test_bad_webhook_token_responses_fail_closed(
    fake_sunrun: FakeSunrun,
    make_client: Callable[..., SunrunClient],
    status: int,
    body: Any,
    message: str,
) -> None:
    fake_sunrun.token = _login_body(body, status)
    client = make_client()
    with pytest.raises(AuthenticationError, match=message) as exc_info:
        await client.get_webhook_registration()
    assert FAKE_WEBHOOK_SECRET not in str(exc_info.value)
    assert fake_sunrun.calls(WEBHOOK) == []
