"""The one upstream error normalizer, and Sunrun secret and customer-PII redaction."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from sunrun_mcp.errors import (
    HTTP_CLIENT_LOGGER,
    MASK,
    MAX_ERROR_TEXT,
    REDACTING_FILTER,
    AuthenticationError,
    RateLimitError,
    ResourceNotFoundError,
    SunrunError,
    UpstreamRequestError,
    attach_redacting_filter,
    get_logger,
    normalize_error_body,
    redact_payload,
    redact_secrets,
    upstream_error,
)
from tests.conftest import FAKE_ACCESS_TOKEN, FAKE_SESSION_ID, FAKE_SHARED_KEY


@pytest.mark.parametrize(
    ("body", "text", "expected"),
    [
        (
            {"message": "Lead not found", "errorCode": "NOT_FOUND"},
            "",
            ("Lead not found", "NOT_FOUND"),
        ),
        (
            [
                {"message": "Bad field", "errorCode": "INVALID_FIELD"},
                {"message": "Second", "errorCode": "X"},
            ],
            "",
            ("Bad field; Second", "INVALID_FIELD"),
        ),
        (
            [{"message": "No code"}, "junk", {"errorCode": "ONLY_CODE"}],
            "",
            ("No code; ONLY_CODE", "ONLY_CODE"),
        ),
        ([{"message": "No code"}], "", ("No code", None)),
        (
            {"error": "invalid_client", "error_description": "Bad client"},
            "",
            ("Bad client", "invalid_client"),
        ),
        ({"error": "invalid_grant"}, "", ("invalid_grant", "invalid_grant")),
        ({"status": "error", "message": " Gateway down "}, "", ("Gateway down", None)),
        ({"errorMessage": "Register failed"}, "", ("Register failed", None)),
        ({"message": "", "detail": "x"}, "fallback", ("fallback", None)),
        ([], " <html>busy</html> ", ("<html>busy</html>", None)),
        (None, "x" * (MAX_ERROR_TEXT + 50), ("x" * MAX_ERROR_TEXT, None)),
        ("text body", "", ("", None)),
    ],
)
def test_normalize_error_body_shapes(
    body: Any, text: str, expected: tuple[str, str | None]
) -> None:
    assert normalize_error_body(body, text) == expected


@pytest.mark.parametrize(
    ("status", "error_class"),
    [
        (400, UpstreamRequestError),
        (401, AuthenticationError),
        (403, AuthenticationError),
        (404, ResourceNotFoundError),
        (409, UpstreamRequestError),
        (429, RateLimitError),
        (500, SunrunError),
        (503, SunrunError),
    ],
)
def test_upstream_error_maps_each_status(status: int, error_class: type[SunrunError]) -> None:
    error = upstream_error(status, {"message": "nope", "errorCode": "E1"})
    assert type(error) is error_class
    assert str(error) == f"HTTP {status} E1: nope"
    assert error.details == {"status": status, "code": "E1"}


def test_upstream_error_without_a_message_is_the_status_line() -> None:
    assert str(upstream_error(502, None, "")) == "HTTP 502"


def test_session_ids_are_redacted_wherever_they_appear() -> None:
    texts = [
        f"Bearer {FAKE_SESSION_ID}",
        f"Authorization: Bearer {FAKE_SESSION_ID}",
        f'{{"sessionId": "{FAKE_SESSION_ID}"}}',
        f"sessionId={FAKE_SESSION_ID}",
        f"upstream echoed {FAKE_SESSION_ID} in prose",
        f"https://x.my.salesforce.com/secur/frontdoor.jsp?sid={FAKE_SESSION_ID}",
    ]
    for text in texts:
        redacted = redact_secrets(text)
        assert FAKE_SESSION_ID not in redacted, text
        assert "AQ4AQfake" not in redacted, text
        assert MASK in redacted


def test_webhook_secrets_are_redacted() -> None:
    body = {
        "sharedKey": FAKE_SHARED_KEY,
        "access_token": FAKE_ACCESS_TOKEN,
        "url": "https://partner.example.com/h",
    }
    assert redact_payload(body) == {
        "sharedKey": MASK,
        "access_token": MASK,
        "url": "https://partner.example.com/h",
    }
    text = redact_secrets(f"sharedKey={FAKE_SHARED_KEY} access_token={FAKE_ACCESS_TOKEN}")
    assert FAKE_SHARED_KEY not in text and FAKE_ACCESS_TOKEN not in text


@pytest.mark.parametrize(
    ("text", "leaked"),
    [
        ("Duplicate lead for ada.lovelace+solar@example.co.uk", "ada.lovelace+solar@example.co.uk"),
        ("SSN 123-45-6789 failed validation", "123-45-6789"),
        ("Call (555) 010-4477 to confirm", "010-4477"),
        ("Call 555-010-4477", "555-010-4477"),
        ("Call +1 555.010.4477", "555.010.4477"),
        ("Install at 1234 Solar Panel Way, Austin", "1234 Solar Panel Way"),
        ("Ship to 77 Main St.", "77 Main St"),
    ],
)
def test_customer_pii_is_redacted_from_error_text(text: str, leaked: str) -> None:
    redacted = redact_secrets(text)
    assert leaked not in redacted
    assert MASK in redacted


@pytest.mark.parametrize(
    "text",
    [
        "Lead 1001 not found",
        "prospectId 5550104477 is closed",
        "HTTP 404 NOT_FOUND: The requested resource does not exist",
        "LIMIT must be an integer from 1 to 2000.",
    ],
)
def test_ids_and_ordinary_messages_stay_readable(text: str) -> None:
    assert redact_secrets(text) == text


def test_upstream_errors_carry_no_pii_or_session(caplog: pytest.LogCaptureFixture) -> None:
    error = upstream_error(
        400,
        [
            {
                "message": f"Email ada@example.com taken; session {FAKE_SESSION_ID}",
                "errorCode": "DUPLICATE_VALUE",
            }
        ],
    )
    assert "ada@example.com" not in str(error)
    assert FAKE_SESSION_ID not in str(error)
    assert str(error).startswith("HTTP 400 DUPLICATE_VALUE: Email ")


def test_logger_redacts_messages_and_arguments(caplog: pytest.LogCaptureFixture) -> None:
    logger = get_logger("sunrun_mcp.tests.redaction")
    assert get_logger("sunrun_mcp.tests.redaction").filters.count(REDACTING_FILTER) == 1
    with caplog.at_level(logging.INFO, logger="sunrun_mcp.tests.redaction"):
        logger.info("login for %s with sessionId=%s", "ada@example.com", FAKE_SESSION_ID)
        logger.info("Authorization: Bearer %s phone 555-010-4477", FAKE_ACCESS_TOKEN)
    text = caplog.text
    for secret in ("ada@example.com", FAKE_SESSION_ID, FAKE_ACCESS_TOKEN, "555-010-4477"):
        assert secret not in text
    assert text.count(MASK) >= 4


def test_httpx_info_log_masks_presigned_url_signatures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """httpx logs each request URL at INFO; a presigned upload URL loses its grant."""
    assert HTTP_CLIENT_LOGGER is logging.getLogger("httpx")
    assert attach_redacting_filter(HTTP_CLIENT_LOGGER).filters.count(REDACTING_FILTER) == 1
    url = (
        "https://bucket.s3.amazonaws.com/uploads/plan_set.pdf?AWSAccessKeyId=AKIAFAKEKEY0001"
        "&Expires=1893456000&Signature=fakeS3signature%2Babc%3D"
        "&X-Amz-Credential=AKIAFAKEKEY0002%2F20261211%2Fus-east-1%2Fs3%2Faws4_request"
        "&X-Amz-Security-Token=fakeSessionToken123&X-Amz-Signature=fakeAmzSignature456"
    )
    with caplog.at_level(logging.INFO, logger="httpx"):
        logging.getLogger("httpx").info(
            'HTTP Request: %s %s "%s %d %s"', "PUT", url, "HTTP/1.1", 200, "OK"
        )
        logging.getLogger("httpx").info(
            'HTTP Request: %s %s "%s %d %s"',
            "GET",
            "https://sunrun.example.com/services/apexrest/v2/leads/1001",
            "HTTP/1.1",
            200,
            "OK",
        )
    text = caplog.text
    for secret in (
        "AKIAFAKEKEY0001",
        "fakeS3signature",
        "AKIAFAKEKEY0002",
        "fakeSessionToken123",
        "fakeAmzSignature456",
        "1893456000",
    ):
        assert secret not in text
    assert "https://bucket.s3.amazonaws.com/uploads/plan_set.pdf?AWSAccessKeyId=" in text
    assert MASK in text
    assert (
        "HTTP Request: GET https://sunrun.example.com/services/apexrest/v2/leads/1001"
        ' "HTTP/1.1 200 OK"' in text
    )
