"""Configuration for the Sunrun Partner API MCP server.

Every setting reads from a ``SUNRUN_`` environment variable (or ``.env``). Credentials are
``SecretStr`` so a settings ``repr`` never shows them.

Two credential sets exist because Sunrun issues them separately: the REST/Salesforce login
(``SUNRUN_USERNAME`` / ``SUNRUN_PASSWORD``) and the optional webhook OAuth2 client
(``SUNRUN_WEBHOOK_USERNAME`` / ``SUNRUN_WEBHOOK_PASSWORD``). Webhook credentials do not work
against the non-webhook APIs.
"""

from typing import Any, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_LOGIN_URL = "https://sunrun.my.site.com/partners/services/apexrest"
"""Authentication server for both the staging and production environments (``POST /v2/login``)."""

WEBHOOK_BASE_URLS = {
    True: "https://api.partners-sandbox.sunrun.com",
    False: "https://api.partners.sunrun.com",
}
"""Webhook API and OAuth2 token host, keyed by ``SUNRUN_SANDBOX``."""


class Settings(BaseSettings):
    """Application settings with environment variable bindings."""

    model_config = SettingsConfigDict(
        env_prefix="SUNRUN_",
        env_file=".env",
        extra="ignore",
    )

    USERNAME: str = Field(default="", description="Sunrun partner API username (REST login)")
    PASSWORD: SecretStr = Field(
        default=SecretStr(""), description="Sunrun partner API password (REST login)"
    )
    SANDBOX: bool = Field(
        default=True,
        description="Log in to the Sunrun staging environment (default) instead of production",
    )
    LOGIN_URL: str = Field(
        default=DEFAULT_LOGIN_URL,
        description="Base URL of the Sunrun login endpoint (POST <LOGIN_URL>/v2/login)",
    )
    SESSION_TTL_SECONDS: float = Field(
        default=7200.0,
        gt=60,
        description="How long a login sessionId is reused; Sunrun documents 2 hours by default",
    )
    WEBHOOK_USERNAME: str = Field(default="", description="Optional webhook OAuth2 client id")
    WEBHOOK_PASSWORD: SecretStr = Field(
        default=SecretStr(""), description="Optional webhook OAuth2 client secret"
    )
    WEBHOOK_BASE_URL: str = Field(
        default="",
        description="Webhook API host override; blank picks the staging or production host",
    )
    ALLOWED_HOSTS: str = Field(
        default="",
        description="Optional comma-separated hostname allowlist for every outbound request",
    )
    TIMEOUT_SECONDS: float = Field(
        default=30.0,
        gt=0,
        description="HTTP request timeout in seconds",
    )
    MAX_RETRIES: int = Field(
        default=3,
        ge=0,
        le=10,
        description="Maximum retry attempts on HTTP 429 / 5xx for read requests",
    )

    # Safety Gating
    READONLY: bool = Field(
        default=True,
        description=(
            "Restrict the server to tools marked readOnlyHint=True (on by default); set it to "
            "0 to use the write tools"
        ),
    )

    # Transport Options (Spec 2026-07-28 / SEP-1049)
    MCP_STATELESS_HTTP: bool = Field(
        default=False,
        description="Enable stateless Streamable HTTP transport mode (Spec 2026-07-28 / SEP-1049)",
    )
    MCP_JSON_RESPONSE: bool = Field(
        default=False,
        description="Return direct application/json responses instead of SSE text/event-stream",
    )

    # Composition and Discovery
    MCP_ENABLE_TOOL_SEARCH: bool = Field(
        default=False,
        description=(
            "Opt-in Tool Search transform (search_tools + call_tool). "
            "Attached only when profile is 'full'."
        ),
    )
    MCP_TOOL_SEARCH_BACKEND: Literal["regex", "bm25"] = Field(
        default="regex",
        description="Tool Search backend: 'regex' (default) or 'bm25'",
    )
    MCP_ENABLE_CODE_MODE: bool = Field(
        default=False,
        description=(
            "Opt-in experimental Code Mode transform (search + execute). "
            "Attached only when profile is 'full'; mutually exclusive with Tool Search."
        ),
    )
    MCP_ENABLE_SKILLS: bool = Field(
        default=False,
        description=(
            "Opt-in experimental MCP skills. Off leaves the server unchanged. "
            "On serves packaged skills from a transform-free outer server."
        ),
    )

    MCP_PROFILE: str = Field(
        default="read-only",
        description=(
            "Server profile: 'read-only' (default), 'full', or the tool-name allowlists "
            "'sales-ops', 'project-ops' and 'workorder-ops' (see profiles.PROFILES)"
        ),
    )

    @field_validator("MCP_TOOL_SEARCH_BACKEND", mode="before")
    @classmethod
    def _normalize_tool_search_backend(cls, value: Any) -> Any:
        """Accept ``BM25`` or `` bm25 `` from the env; unknown values still fail the Literal."""
        return value.strip().lower() if isinstance(value, str) else value


settings = Settings()
