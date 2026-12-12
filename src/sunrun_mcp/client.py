"""Async Sunrun Partner API client: internal auth, SSRF-safe transport, retries, path checks."""

import asyncio
import contextvars
import random
import re
import ssl
import time
import urllib.parse
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Literal
from urllib.parse import urlparse

import httpcore
import httpx

from sunrun_mcp import __version__
from sunrun_mcp.config import WEBHOOK_BASE_URLS, settings
from sunrun_mcp.errors import (
    AuthenticationError,
    ConfigurationError,
    InputValidationError,
    InvalidLocatorError,
    InvalidPathIdError,
    RateLimitError,
    SunrunError,
    redact_secrets,
    upstream_error,
)
from sunrun_mcp.soql import validate_soql
from sunrun_mcp.ssrf import SSRFValidationError, validate_outbound_url, validate_resolved_host


def _legacy_base_url_message(exc: SSRFValidationError) -> str:
    """Map shared SSRF errors onto the base-URL messages callers already match."""
    host = exc.hostname or ""
    if exc.reason in {"scheme", "insecure_http"}:
        return "Only HTTPS is permitted for base URL."
    if exc.reason == "missing_hostname":
        return "Invalid base URL: missing hostname."
    if exc.reason == "blocked_hostname":
        return f"Blocked internal/loopback hostname in base URL: {host}"
    if exc.reason == "allowlist":
        return f"Hostname '{host}' is not in allowed hosts allowlist."
    if exc.reason == "blocked_ip":
        return f"Blocked private/reserved IP address in base URL: {host}"
    return str(exc)


def _validate_base_url(
    url: str,
    allowed_hosts_str: str | None = None,
    check_dns: bool = False,
) -> str:
    """Validate a config-controlled base URL via the shared SSRF helper.

    Base URLs stay HTTPS-only and public; blank input is rejected. DNS rebinding
    checks stay opt-in here and always run again at
    request time inside ``SSRFSafeAsyncTransport``.
    """
    if not url:
        raise ValueError("Invalid base URL: empty.")

    allowed_raw = allowed_hosts_str if allowed_hosts_str is not None else settings.ALLOWED_HOSTS
    allowed_hosts = allowed_raw if allowed_raw.strip() else None
    try:
        validated = validate_outbound_url(url, allowed_hosts=allowed_hosts)
    except SSRFValidationError as exc:
        raise ValueError(_legacy_base_url_message(exc)) from exc

    if check_dns:
        hostname = urlparse(validated).hostname
        if hostname is not None:
            _validate_hostname_dns(hostname)
    return validated.rstrip("/")


def _validate_hostname_dns(hostname: str) -> tuple[str, ...]:
    """Validate resolved DNS IP addresses to defend against private IP binding and DNS rebinding.

    Returns the checked addresses (see ``validate_resolved_host``).
    """
    try:
        return validate_resolved_host(hostname)
    except SSRFValidationError as exc:
        if exc.reason == "dns_failure":
            raise ValueError(f"Could not resolve hostname in base URL: {hostname}") from exc
        if exc.resolved_ip is not None:
            raise ValueError(
                f"Blocked hostname '{hostname}' resolving to private/reserved IP: {exc.resolved_ip}"
            ) from exc
        if exc.reason == "blocked_ip":
            raise ValueError(f"Blocked private/reserved IP address: {hostname}") from exc
        raise ValueError(str(exc)) from exc


# ---- Connect to the checked IP --------------------------------------------------------
# The transport checks the host once per request and hands httpcore the addresses that
# passed; the network backend dials one of them, so httpcore never resolves the name
# again. The URL keeps the hostname, so the Host header, SNI and certificate
# verification all use the original name, and httpcore pools connections per hostname.

_PINNED_IPS: contextvars.ContextVar[dict[str, tuple[str, ...]] | None] = contextvars.ContextVar(
    "sunrun_pinned_ips", default=None
)


class _PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Dial only an address that passed ``validate_resolved_host`` for the requested host.

    The connect timeout httpcore passes in is one deadline for the whole call, shared by
    every checked address, not a fresh timeout per address: each attempt gets only the
    time left, and no further address is tried once it has run out.
    """

    def __init__(
        self,
        inner: httpcore.AsyncNetworkBackend | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._inner = inner or httpcore.AnyIOBackend()
        self._clock = clock

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        pins = _PINNED_IPS.get() or {}
        ips = pins.get(host.lower())
        if not ips:
            raise SunrunError(f"SSRF validation blocked request to {host}: no checked address")
        deadline = None if timeout is None else self._clock() + timeout
        last: Exception | None = None
        for ip in ips:
            attempt_timeout = timeout
            if deadline is not None:
                remaining = deadline - self._clock()
                if last is not None and remaining <= 0:
                    break
                # The first address is always tried; later ones only while time is left.
                attempt_timeout = max(remaining, 0.0)
            try:
                return await self._inner.connect_tcp(
                    ip,
                    port,
                    timeout=attempt_timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last = exc
        assert last is not None
        raise last

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise SunrunError("SSRF validation blocked request: unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class SSRFSafeAsyncTransport(httpx.AsyncHTTPTransport):
    """Async transport that connects only to an address checked for the request's host.

    The hostname is resolved once per request, in a worker thread, and every address is
    checked. The connection pool is built with a network backend that dials only those
    addresses, in resolver order, so a second DNS answer cannot send the request
    somewhere unchecked. A host with no checked address (an ``example.com`` placeholder)
    is refused at connect. Proxies and Unix sockets are not supported: both would bypass
    the pin.
    """

    def __init__(
        self,
        verify: ssl.SSLContext | str | bool = True,
        cert: Any = None,
        trust_env: bool = True,
        http1: bool = True,
        http2: bool = False,
        limits: httpx.Limits | None = None,
        retries: int = 0,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> None:
        limits = limits or httpx.Limits(max_connections=100, max_keepalive_connections=20)
        ssl_context = httpx.create_ssl_context(verify=verify, cert=cert, trust_env=trust_env)
        super().__init__(verify=ssl_context, limits=limits)
        # httpcore documents ``network_backend`` as a public AsyncConnectionPool argument
        # (https://www.encode.io/httpcore/network-backends/). httpx.AsyncHTTPTransport does
        # not take one, so the pool it serves requests through is rebuilt here with the
        # same settings plus the pinned backend.
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            http1=http1,
            http2=http2,
            retries=retries,
            local_address=local_address,
            socket_options=socket_options,
            network_backend=_PinnedNetworkBackend(),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Check the destination off the event loop, then connect only to a checked address."""
        # httpcore dials, and TLS checks, the ASCII (IDNA) form of the host, so the check
        # resolves that same name and the pin is keyed by it.
        hostname = request.url.raw_host.decode("ascii")
        if not hostname:
            return await super().handle_async_request(request)
        try:
            ips = await asyncio.to_thread(_validate_hostname_dns, hostname)
        except ValueError as exc:
            raise SunrunError(f"SSRF validation blocked request to {hostname}: {exc}") from exc
        token = _PINNED_IPS.set({hostname.lower(): ips})
        try:
            return await super().handle_async_request(request)
        finally:
            _PINNED_IPS.reset(token)


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """Return the wait a ``Retry-After`` header asks for, or None if absent or malformed.

    RFC 9110 section 10.2.3 allows delta-seconds or an HTTP-date. A date is taken
    relative to now and a past date counts as zero; a negative number is malformed.
    """
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    value = value.strip()
    if re.fullmatch(r"[0-9]+", value):
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


MAX_RETRY_AFTER_SECONDS = 120
"""Maximum ``Retry-After``, in seconds, that is honored in full.

A value at or under this limit is waited out. A larger value, or a header
that cannot be parsed, is hostile: the call raises ``RateLimitError`` on a
429 and ``SunrunError`` on a 5xx at once and does not retry, so the client
never waits less than the server asked. This limit is not the request timeout.
"""

# Only these methods are retried on 429, 5xx, or a transport error.
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


SESSION_REFRESH_MARGIN_SECONDS = 60.0
"""A cached session or token this close to expiry is renewed before the call, not after a 401."""

WEBHOOK_TOKEN_TTL_SECONDS = 3599.0
"""Webhook OAuth2 token lifetime Sunrun documents (``expires_in``), used when a reply omits it."""

REST_BASE_SUFFIX = "/services/apexrest"
"""``restApiBaseUrl`` ends here; the Salesforce data API (SOQL) lives at the URL before it."""

SALESFORCE_HOST_SUFFIXES = (".salesforce.com", ".force.com", ".site.com")
"""A login response may only point the client at a Salesforce-hosted domain."""

QUERY_LOCATOR_PREFIX = "/services/data/v64.0/query/"
_LOCATOR_RE = re.compile(r"[A-Za-z0-9]{1,40}-[0-9]{1,10}")
_PATH_ID_FORBIDDEN = ("/", "?", "#")
REGISTER_TYPES = ("meter", "gateway")
CREDIT_CHECK_ACTIONS = ("email", "inPerson")
# The ``<Code>`` of an S3 XML error; the rest of that body (it echoes the signature) is dropped.
_S3_ERROR_CODE = re.compile(r"<Code>([A-Za-z]{1,64})</Code>")

ApiBase = Literal["rest", "data", "webhook"]


def path_id(value: object, name: str = "id") -> str:
    """Return ``value`` as one percent-encoded URL path segment.

    ``str(value)`` is used, so an int id ``5`` becomes ``"5"``. An id that is empty, a dot
    segment, or holds ``/``, ``?``, ``#`` or a control character raises ``InvalidPathIdError``
    before any request: such an id could leave its path segment (``../``), start a query
    string, or start a fragment. Every other character is percent-encoded.
    """
    text = str(value)
    if not text.strip():
        raise InvalidPathIdError(f"{name} must not be empty.")
    found = " ".join(char for char in _PATH_ID_FORBIDDEN if char in text)
    if found:
        raise InvalidPathIdError(
            f"{name} must not contain {found}: an id must stay within one URL path segment."
        )
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise InvalidPathIdError(f"{name} must not contain control characters.")
    if text in (".", ".."):
        raise InvalidPathIdError(f"{name} must not be a dot segment.")
    return urllib.parse.quote(text, safe="")


def validate_next_records_url(value: object) -> str:
    """Return ``value`` when it is a Salesforce query locator path, else raise.

    ``nextRecordsUrl`` must be exactly ``/services/data/v64.0/query/<locator>``, where the
    locator is letters and digits, one ``-``, then the record offset (as Salesforce returns
    it, for example ``01gD0000002HU6KIAW-2000``). That rules out a scheme or host, ``..``,
    encoded characters, a query string, whitespace, CR and LF.
    """
    if not isinstance(value, str) or not value:
        raise InvalidLocatorError("next_records_url must be a non-empty string.")
    if not value.startswith(QUERY_LOCATOR_PREFIX):
        raise InvalidLocatorError(
            f"next_records_url must start with {QUERY_LOCATOR_PREFIX} (a relative query locator,"
            " no scheme or host)."
        )
    locator = value[len(QUERY_LOCATOR_PREFIX) :]
    if _LOCATOR_RE.fullmatch(locator) is None:
        raise InvalidLocatorError(
            "next_records_url must end with a query locator such as 01gD0000002HU6KIAW-2000."
        )
    return value


def _session_bases(raw: Any, allowed_hosts: str) -> tuple[str, str]:
    """Return ``(rest_base, data_root)`` from a login ``restApiBaseUrl``, or raise.

    The URL must be HTTPS, a public Salesforce-hosted name (``SALESFORCE_HOST_SUFFIXES``),
    in ``allowed_hosts`` when that is set, and end with ``/services/apexrest``. REST calls
    go under it; SOQL goes under the same URL with ``/services/apexrest`` removed (the
    Salesforce host root, or a site prefix such as ``/partners``).
    """
    if not isinstance(raw, str) or not raw.strip():
        raise AuthenticationError("Sunrun login response has no restApiBaseUrl.")
    allowed = allowed_hosts if allowed_hosts.strip() else None
    try:
        validated = validate_outbound_url(raw, allowed_hosts=allowed)
    except SSRFValidationError as exc:
        raise SunrunError(f"Sunrun login returned an unsafe restApiBaseUrl: {exc}") from None
    parsed = urlparse(validated)
    host = (parsed.hostname or "").lower()
    if not host.endswith(SALESFORCE_HOST_SUFFIXES):
        raise SunrunError(f"Sunrun login returned a restApiBaseUrl outside Salesforce: {host}")
    path = parsed.path.rstrip("/")
    if parsed.query or parsed.fragment or not path.endswith(REST_BASE_SUFFIX):
        raise SunrunError("Sunrun login returned a restApiBaseUrl that is not an Apex REST base.")
    origin = f"https://{parsed.netloc.lower()}"
    return f"{origin}{path}", f"{origin}{path[: -len(REST_BASE_SUFFIX)]}"


@dataclass(frozen=True)
class _Session:
    """A cached ``POST /v2/login`` result."""

    session_id: str
    rest_base: str
    data_root: str
    expires_at: float


@dataclass(frozen=True)
class _Token:
    """A cached webhook OAuth2 ``client_credentials`` access token."""

    access_token: str
    expires_at: float


def _json_or_none(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


class SunrunClient:
    """Hardened async client for the Sunrun Partner API (no login tool: auth is internal).

    * REST and SOQL: ``POST <login_url>/v2/login`` with HTTP Basic auth and the JSON body
      ``{userName, password, sandbox}``. The returned ``sessionId`` is the Bearer token for
      ``session_ttl`` seconds (Sunrun: 2 hours by default). REST calls go under
      ``restApiBaseUrl`` (``.../services/apexrest``); SOQL goes under the Salesforce root.
    * Webhooks: a separate, optional OAuth2 ``client_credentials`` client against
      ``<webhook_base_url>/auth/oauth2/token`` (3599 s tokens). Used only for ``/v3/webhooks``.
    * A 401 on an authenticated call renews the session or token once and retries once.

    Every URL goes through ``SSRFSafeAsyncTransport`` (HTTPS, public addresses only, DNS
    checked off the event loop). Credentials never appear in ``repr`` or in error text.
    """

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        *,
        sandbox: bool | None = None,
        login_url: str | None = None,
        webhook_username: str | None = None,
        webhook_password: str | None = None,
        webhook_base_url: str | None = None,
        allowed_hosts: str | None = None,
        session_ttl: float | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
        http_client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.username = settings.USERNAME if username is None else username
        self.password = settings.PASSWORD.get_secret_value() if password is None else password
        self.sandbox = settings.SANDBOX if sandbox is None else sandbox
        self.allowed_hosts = settings.ALLOWED_HOSTS if allowed_hosts is None else allowed_hosts
        self.login_url = _validate_base_url(login_url or settings.LOGIN_URL, self.allowed_hosts)
        self.webhook_username = (
            settings.WEBHOOK_USERNAME if webhook_username is None else webhook_username
        )
        self.webhook_password = (
            settings.WEBHOOK_PASSWORD.get_secret_value()
            if webhook_password is None
            else webhook_password
        )
        raw_webhook = settings.WEBHOOK_BASE_URL if webhook_base_url is None else webhook_base_url
        self.webhook_base_url = _validate_base_url(
            raw_webhook or WEBHOOK_BASE_URLS[self.sandbox], self.allowed_hosts
        )
        self.session_ttl = settings.SESSION_TTL_SECONDS if session_ttl is None else session_ttl
        self.timeout = timeout if timeout is not None else settings.TIMEOUT_SECONDS
        self.max_retries = max_retries if max_retries is not None else settings.MAX_RETRIES
        self._custom_client = http_client
        self._client: httpx.AsyncClient | None = None
        self._clock = clock
        self._session: _Session | None = None
        self._token: _Token | None = None

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(login_url={self.login_url!r}, sandbox={self.sandbox!r}, "
            f"webhook_base_url={self.webhook_base_url!r}, credentials=***REDACTED***)"
        )

    @property
    def webhook_configured(self) -> bool:
        """True when both webhook OAuth2 credentials are set."""
        return bool(self.webhook_username.strip() and self.webhook_password)

    async def get_client(self) -> httpx.AsyncClient:
        """Retrieve or initialize the persistent AsyncClient pool (no default auth header)."""
        if self._custom_client is not None:
            return self._custom_client
        if self._client is None or self._client.is_closed:
            headers = {
                "Accept": "application/json",
                "User-Agent": f"mcp-server-sunrun/{__version__}",
            }
            transport = SSRFSafeAsyncTransport(
                verify=True,
                limits=httpx.Limits(max_keepalive_connections=20, max_connections=50),
            )
            self._client = httpx.AsyncClient(
                headers=headers,
                timeout=httpx.Timeout(self.timeout),
                transport=transport,
            )
        return self._client

    async def close(self) -> None:
        """Close the connection pool and forget cached sessions and tokens."""
        self._session = None
        self._token = None
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    def sanitize_path_param(self, segment: object) -> str:
        """Encode a path parameter as one segment (``path_id``); reject ``/``, ``?`` and ``#``."""
        return path_id(segment)

    @staticmethod
    def extract_list(container: Any, key: str | None = None) -> list[Any]:
        """Safely extract a list from a polymorphic upstream JSON response or field."""
        if key is not None:
            target = container.get(key) if isinstance(container, dict) else None
        else:
            target = container
        return target if isinstance(target, list) else []

    @staticmethod
    def extract_dict(container: Any, key: str | None = None) -> dict[str, Any]:
        """Safely extract a dictionary from a polymorphic upstream JSON response or field."""
        if key is not None:
            target = container.get(key) if isinstance(container, dict) else None
        else:
            target = container
        return target if isinstance(target, dict) else {}

    def _retry_delay(self, attempt: int, response: httpx.Response) -> float:
        """Seconds to wait before retrying a 429 or 5xx response.

        The longer of the jittered exponential backoff and a ``Retry-After`` at
        or under ``MAX_RETRY_AFTER_SECONDS``. A hostile header is rejected by
        the caller before this runs, so the wait is never shorter than the
        server asked.
        """
        backoff = float(2**attempt) + random.uniform(0.1, 0.5)
        retry_after = _retry_after_seconds(response)
        if retry_after is None:
            return backoff
        return max(backoff, retry_after)

    def _reject_hostile_retry_after(self, response: httpx.Response) -> None:
        """Fail at once when a present ``Retry-After`` is over the cap or unreadable."""
        if response.headers.get("Retry-After") is None:
            return
        seconds = _retry_after_seconds(response)
        if seconds is None or seconds > MAX_RETRY_AFTER_SECONDS:
            if response.status_code >= 500:
                raise SunrunError(f"HTTP {response.status_code}: Upstream server error.")
            raise RateLimitError(
                f"HTTP {response.status_code}: Retry-After exceeds "
                f"{MAX_RETRY_AFTER_SECONDS}s or cannot be parsed."
            )

    async def send(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_data: Any = None,
        data: dict[str, str] | None = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
        auth: httpx.Auth | None = None,
        idempotent: bool | None = None,
    ) -> httpx.Response:
        """Send one logical request with backoff and return the final response.

        A 429, a 5xx, or a transport error is retried only for GET, HEAD, and OPTIONS. The
        wait is the longer of the jittered backoff and a ``Retry-After`` at or under
        ``MAX_RETRY_AFTER_SECONDS``; a longer or unparseable ``Retry-After`` fails at once.
        When retries run out, a 429 raises ``RateLimitError`` and a 5xx ``SunrunError``. Any
        other status is returned for the caller (``decode``) to map. ``idempotent=False`` turns
        retries off for a GET with side effects (``GET /v2/creditCheck`` emails the customer).
        """
        client = await self.get_client()
        if idempotent is None:
            idempotent = method.upper() in _IDEMPOTENT_METHODS
        last_exception: Exception | None = None

        for attempt in range(self.max_retries + 1):
            try:
                # Endpoint methods call request() with a literal method and path; drift checks them.
                response = await client.request(  # drift-ignore: transport wrapper
                    method=method,
                    url=url,
                    params=params,
                    json=json_data,
                    data=data,
                    content=content,
                    headers=headers,
                    auth=auth if auth is not None else httpx.USE_CLIENT_DEFAULT,
                )
            except httpx.RequestError as exc:
                last_exception = exc
                # Transport errors retry only for GET, HEAD and OPTIONS.
                if idempotent and attempt < self.max_retries:
                    await asyncio.sleep((2**attempt) + random.uniform(0.1, 0.5))
                    continue
                break

            status = response.status_code
            if status == 429 or status >= 500:
                self._reject_hostile_retry_after(response)
                if idempotent and attempt < self.max_retries:
                    await asyncio.sleep(self._retry_delay(attempt, response))
                    continue
                if status == 429:
                    raise RateLimitError("HTTP 429: Rate limit exceeded after retries.")
                raise upstream_error(status, _json_or_none(response), response.text)
            return response

        raise SunrunError(f"Request failed: {redact_secrets(str(last_exception))}")

    @staticmethod
    def decode(response: httpx.Response) -> Any:
        """Return the JSON body of a 2xx response, ``{}`` when empty; map anything else."""
        if not 200 <= response.status_code < 300:
            raise upstream_error(response.status_code, _json_or_none(response), response.text)
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            raise SunrunError(
                f"HTTP {response.status_code}: Sunrun returned a body that is not JSON."
            ) from None

    # ---- Authentication -------------------------------------------------------------------

    async def _login(self) -> _Session:
        """``POST /v2/login`` and return a fresh session (raises on any failure)."""
        if not self.username.strip() or not self.password:
            raise ConfigurationError(
                "Sunrun REST credentials are not configured: set SUNRUN_USERNAME and "
                "SUNRUN_PASSWORD."
            )
        response = await self.send(
            "POST",
            f"{self.login_url}/v2/login",
            json_data={
                "userName": self.username,
                "password": self.password,
                "sandbox": self.sandbox,
            },
            auth=httpx.BasicAuth(self.username, self.password),
        )
        if not response.is_success:
            failure = upstream_error(response.status_code, _json_or_none(response), response.text)
            raise AuthenticationError(f"Sunrun login failed: {failure.message}", failure.details)
        body = self.decode(response)
        if not isinstance(body, dict):
            raise AuthenticationError("Sunrun login response is not a JSON object.")
        if body.get("passwordExpired") is True:
            raise AuthenticationError(
                "Sunrun login failed: the password has expired; contact Sunrun partner support."
            )
        session_id = body.get("sessionId")
        if not isinstance(session_id, str) or not session_id.strip():
            raise AuthenticationError("Sunrun login response has no sessionId.")
        rest_base, data_root = _session_bases(body.get("restApiBaseUrl"), self.allowed_hosts)
        return _Session(session_id, rest_base, data_root, self._clock() + self.session_ttl)

    async def _get_session(self, force: bool = False) -> _Session:
        """Return the cached session, logging in when there is none, it is stale, or forced."""
        session = self._session
        if (
            force
            or session is None
            or self._clock() + SESSION_REFRESH_MARGIN_SECONDS >= (session.expires_at)
        ):
            session = await self._login()
            self._session = session
        return session

    async def _fetch_webhook_token(self) -> _Token:
        """``POST /auth/oauth2/token`` (``client_credentials``) and return a fresh token."""
        response = await self.send(
            "POST",
            f"{self.webhook_base_url}/auth/oauth2/token",
            data={"grant_type": "client_credentials"},
            auth=httpx.BasicAuth(self.webhook_username, self.webhook_password),
        )
        if not response.is_success:
            failure = upstream_error(response.status_code, _json_or_none(response), response.text)
            raise AuthenticationError(
                f"Sunrun webhook token request failed: {failure.message}", failure.details
            )
        body = self.decode(response)
        token = body.get("access_token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise AuthenticationError("Sunrun webhook token response has no access_token.")
        expires_in = body.get("expires_in")
        lifetime = WEBHOOK_TOKEN_TTL_SECONDS
        if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool):
            if expires_in > 0:
                lifetime = float(expires_in)
        return _Token(token, self._clock() + lifetime)

    async def _get_webhook_token(self, force: bool = False) -> str:
        """Return a cached webhook access token, requesting one when needed."""
        if not self.webhook_configured:
            raise ConfigurationError(
                "Sunrun webhook credentials are not configured: set SUNRUN_WEBHOOK_USERNAME and "
                "SUNRUN_WEBHOOK_PASSWORD. REST login credentials do not work for webhooks."
            )
        token = self._token
        if (
            force
            or token is None
            or self._clock() + SESSION_REFRESH_MARGIN_SECONDS >= (token.expires_at)
        ):
            token = await self._fetch_webhook_token()
            self._token = token
        return token.access_token

    async def _target(self, base: ApiBase, path: str, force: bool) -> tuple[str, str]:
        """Return ``(absolute_url, bearer_token)`` for ``path`` under the chosen API base."""
        relative = path.lstrip("/")
        if base == "webhook":
            token = await self._get_webhook_token(force)
            return f"{self.webhook_base_url}/{relative}", token
        session = await self._get_session(force)
        root = session.rest_base if base == "rest" else session.data_root
        return f"{root}/{relative}", session.session_id

    async def request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        base: ApiBase = "rest",
        json_data: Any = None,
        idempotent: bool | None = None,
    ) -> Any:
        """Authenticated call; on a 401 renew the session or token once and retry once.

        ``base`` picks the root: ``rest`` (``restApiBaseUrl``), ``data`` (the Salesforce
        root, for SOQL, flow actions and sObjects), or ``webhook`` (the webhook API host,
        OAuth2 token). ``json_data`` is the JSON body; ``idempotent`` overrides the retry rule
        (see ``send``). A 401 means Sunrun did not run the call, so the one retry is safe for
        writes too.
        """
        url, token = await self._target(base, path, force=False)
        response = await self.send(
            method,
            url,
            params=params,
            json_data=json_data,
            headers={"Authorization": f"Bearer {token}"},
            idempotent=idempotent,
        )
        if response.status_code == 401:
            url, token = await self._target(base, path, force=True)
            response = await self.send(
                method,
                url,
                params=params,
                json_data=json_data,
                headers={"Authorization": f"Bearer {token}"},
                idempotent=idempotent,
            )
        return self.decode(response)

    # ---- Read-only endpoints --------------------------------------------------------------

    async def get_lead(self, prospect_id: object) -> Any:
        """``GET /v2/leads/{prospectId}``: one lead or opportunity."""
        segment = path_id(prospect_id, "prospect_id")
        return await self.request("GET", f"v2/leads/{segment}")

    async def get_contract(self, prospect_id: object) -> Any:
        """``GET /v2/contracts/{prospectId}``: the service contract for a prospect."""
        segment = path_id(prospect_id, "prospect_id")
        return await self.request("GET", f"v2/contracts/{segment}")

    async def get_proposal(self, proposal_id: object) -> Any:
        """``GET /v2/proposals/{proposalId}``: one proposal."""
        segment = path_id(proposal_id, "proposal_id")
        return await self.request("GET", f"v2/proposals/{segment}")

    async def get_proposal_assets(self, proposal_id: object) -> Any:
        """``GET /v2/{proposalId}/assetInfo``: asset information on a proposal."""
        segment = path_id(proposal_id, "proposal_id")
        return await self.request("GET", f"v2/{segment}/assetInfo")

    async def list_proposal_documents(self, proposal_id: object) -> Any:
        """``GET /v2/proposals/{proposalId}/attachments``: documents on a proposal."""
        segment = path_id(proposal_id, "proposal_id")
        return await self.request("GET", f"v2/proposals/{segment}/attachments")

    async def get_register_types(self, kind: str) -> Any:
        """``GET /v2/register/{type}``: the meter or gateway types Sunrun accepts."""
        if kind not in REGISTER_TYPES:
            raise InputValidationError("type must be meter or gateway.")
        return await self.request("GET", f"v2/register/{kind}")

    async def get_partner_sow(self, record_id: object) -> Any:
        """``GET /v2/getPartnerSowDetail/{recordId}``: one work order or partner task."""
        segment = path_id(record_id, "record_id")
        return await self.request("GET", f"v2/getPartnerSowDetail/{segment}")

    async def get_webhook_registration(self) -> Any:
        """``GET /v3/webhooks/registration`` on the webhook API (OAuth2 token)."""
        return await self.request("GET", "v3/webhooks/registration", base="webhook")

    async def query(self, soql: str) -> Any:
        """``GET /services/data/v64.0/query?q=...`` after the read-only SOQL guardrails."""
        guarded = validate_soql(soql)
        return await self.request(
            "GET", "services/data/v64.0/query", params={"q": guarded}, base="data"
        )

    async def query_next(self, next_records_url: str) -> Any:
        """Follow a ``nextRecordsUrl`` query locator under the Salesforce root."""
        locator_path = validate_next_records_url(next_records_url)
        # The locator path is validated above to sit under QUERY_LOCATOR_PREFIX.
        return await self.request("GET", locator_path, base="data")  # drift-ignore: query locator

    # ---- Write endpoints (Phase 3) --------------------------------------------------------
    # Every write is a POST, PUT or PATCH and is never retried on 429, 5xx or a transport
    # error (only a 401 is retried once, after a new login). The tools validate and build
    # each body; these methods only route it.

    async def create_lead(self, body: dict[str, Any]) -> Any:
        """``POST /v2/leads``: create a lead (the body follows the spec's ``lead`` schema)."""
        return await self.request("POST", "v2/leads", json_data=body)

    async def update_lead(self, prospect_id: object, body: dict[str, Any]) -> Any:
        """``PATCH /v2/leads/{prospectId}``: update lead or opportunity fields."""
        segment = path_id(prospect_id, "prospect_id")
        return await self.request("PATCH", f"v2/leads/{segment}", json_data=body)

    async def submit_proposal(self, proposal_name: str) -> Any:
        """``PATCH /v2/modifyProposal`` with ``{action: "Submit", proposalName}``."""
        return await self.request(
            "PATCH",
            "v2/modifyProposal",
            json_data={"action": "Submit", "proposalName": proposal_name},
        )

    async def get_document_upload_urls(
        self, proposal_name: object, files: list[dict[str, Any]]
    ) -> Any:
        """``POST /v2/proposals/{proposalname}/attachments/documentUploadUrl``: presigned URLs."""
        segment = path_id(proposal_name, "proposal_name")
        return await self.request(
            "POST", f"v2/proposals/{segment}/attachments/documentUploadUrl", json_data=files
        )

    async def upload_to_presigned_url(
        self, url: object, content: bytes, content_type: str, content_md5: str
    ) -> None:
        """``PUT`` a file body to a presigned S3 URL, without any Sunrun credential.

        The URL must pass the outbound check (HTTPS, a public host, ``SUNRUN_ALLOWED_HOSTS``
        when set) and the transport checks its DNS answer. The request carries only the
        file, ``Content-Type`` and ``Content-MD5``: no ``Authorization`` header, since the
        signature in the URL is the grant. Error text never includes the URL or the S3
        error body (it echoes the signature); only the HTTP status and the S3 error code.
        """
        if not isinstance(url, str) or not url.strip():
            raise SunrunError("Sunrun returned no upload URL.")
        allowed = self.allowed_hosts if self.allowed_hosts.strip() else None
        try:
            target = validate_outbound_url(url, allowed_hosts=allowed)
        except SSRFValidationError as exc:
            raise SunrunError(f"Sunrun returned an unsafe upload URL: {exc}") from None
        try:
            response = await self.send(
                "PUT",
                target,
                content=content,
                headers={"Content-Type": content_type, "Content-MD5": content_md5},
            )
        except SunrunError as exc:
            # A 5xx (or 429) after retries: the raised text would carry the S3 error body.
            status = exc.details.get("status")
            label = f"HTTP {status}: S3 upload failed." if status else "S3 upload failed."
            raise SunrunError(label, {"status": status}) from None
        if not response.is_success:
            match = _S3_ERROR_CODE.search(response.text)
            code = f" {match.group(1)}" if match else ""
            raise upstream_error(response.status_code, None, f"S3 upload rejected{code}.")

    async def create_attachment_metadata(
        self, proposal_name: object, items: list[dict[str, Any]]
    ) -> Any:
        """``POST /v2/proposals/{proposalname}/attachments``: attach uploaded files."""
        segment = path_id(proposal_name, "proposal_name")
        return await self.request("POST", f"v2/proposals/{segment}/attachments", json_data=items)

    async def request_credit_check(self, prospect_id: object, contact_id: str, action: str) -> Any:
        """``GET /v2/creditCheck``: start a credit check (emails the customer or returns a link).

        It has side effects, so it is never retried on 429, 5xx or a transport error.
        """
        if action not in CREDIT_CHECK_ACTIONS:
            raise InputValidationError("action must be email or inPerson.")
        return await self.request(
            "GET",
            "v2/creditCheck",
            params={"prospectId": str(prospect_id), "contactId": contact_id, "action": action},
            idempotent=False,
        )

    async def upload_milestone_proof(self, body: dict[str, Any]) -> Any:
        """``POST /v2/attachments/multiDocumentUpload``: M1, M2 or M3 proof files."""
        return await self.request("POST", "v2/attachments/multiDocumentUpload", json_data=body)

    async def upload_photo_proof(self, body: dict[str, Any]) -> Any:
        """``POST /v2/attachments/multiDocumentUpload/`` (trailing slash): photo proof files."""
        return await self.request("POST", "v2/attachments/multiDocumentUpload/", json_data=body)

    async def register_meter_gateway(self, kind: str, body: dict[str, Any]) -> Any:
        """``POST /v2/register/{type}``: register meter and/or gateway serial numbers."""
        if kind not in REGISTER_TYPES:
            raise InputValidationError("type must be meter or gateway.")
        return await self.request("POST", f"v2/register/{kind}", json_data=body)

    async def create_workorder_note(self, body: dict[str, Any]) -> Any:
        """``POST /services/data/v66.0/sobjects/WF_Note__c`` on the Salesforce root."""
        return await self.request(
            "POST", "services/data/v66.0/sobjects/WF_Note__c", json_data=body, base="data"
        )

    # Work order and quote flows: ``POST /services/data/v64.0/actions/custom/flow/<Flow>`` on the
    # Salesforce root with ``{"inputs": [{...}]}``. One method per flow keeps every path literal.

    async def flow_submit_quote(self, inputs: dict[str, Any]) -> Any:
        """``SubmitQuoteAPI`` flow."""
        return await self.request(
            "POST",
            "services/data/v64.0/actions/custom/flow/SubmitQuoteAPI",
            json_data={"inputs": [inputs]},
            base="data",
        )

    async def flow_decline_quote(self, inputs: dict[str, Any]) -> Any:
        """``DeclineQuoteAPI`` flow."""
        return await self.request(
            "POST",
            "services/data/v64.0/actions/custom/flow/DeclineQuoteAPI",
            json_data={"inputs": [inputs]},
            base="data",
        )

    async def flow_accept_work_order(self, inputs: dict[str, Any]) -> Any:
        """``AcceptWorkOrderAPI`` flow."""
        return await self.request(
            "POST",
            "services/data/v64.0/actions/custom/flow/AcceptWorkOrderAPI",
            json_data={"inputs": [inputs]},
            base="data",
        )

    async def flow_decline_work_order(self, inputs: dict[str, Any]) -> Any:
        """``DeclineWorkOrderAPI`` flow."""
        return await self.request(
            "POST",
            "services/data/v64.0/actions/custom/flow/DeclineWorkOrderAPI",
            json_data={"inputs": [inputs]},
            base="data",
        )

    async def flow_schedule_work_order(self, inputs: dict[str, Any]) -> Any:
        """``ScheduleWorkOrderAPI`` flow."""
        return await self.request(
            "POST",
            "services/data/v64.0/actions/custom/flow/ScheduleWorkOrderAPI",
            json_data={"inputs": [inputs]},
            base="data",
        )

    async def flow_reschedule_work_order(self, inputs: dict[str, Any]) -> Any:
        """``RescheduleWorkOrderAPI`` flow."""
        return await self.request(
            "POST",
            "services/data/v64.0/actions/custom/flow/RescheduleWorkOrderAPI",
            json_data={"inputs": [inputs]},
            base="data",
        )

    async def flow_submit_work_order(self, inputs: dict[str, Any]) -> Any:
        """``SubmitWorkOrderAPI`` flow."""
        return await self.request(
            "POST",
            "services/data/v64.0/actions/custom/flow/SubmitWorkOrderAPI",
            json_data={"inputs": [inputs]},
            base="data",
        )

    async def flow_hic_schedule_work_order(self, inputs: dict[str, Any]) -> Any:
        """``HICSoldPendingSchedulingWorkOrderAPI`` flow."""
        return await self.request(
            "POST",
            "services/data/v64.0/actions/custom/flow/HICSoldPendingSchedulingWorkOrderAPI",
            json_data={"inputs": [inputs]},
            base="data",
        )

    async def flow_redesign_work_order(self, inputs: dict[str, Any]) -> Any:
        """``RedesignWorkOrderAPI`` flow."""
        return await self.request(
            "POST",
            "services/data/v64.0/actions/custom/flow/RedesignWorkOrderAPI",
            json_data={"inputs": [inputs]},
            base="data",
        )

    async def register_webhook(self, url: str) -> Any:
        """``POST /v3/webhooks/registration`` on the webhook API (OAuth2 token)."""
        return await self.request(
            "POST", "v3/webhooks/registration", json_data={"url": url}, base="webhook"
        )

    async def send_webhook_test(self) -> Any:
        """``POST /v3/webhooks/registration/test``: Sunrun sends a test event to the webhook."""
        return await self.request("POST", "v3/webhooks/registration/test", base="webhook")
