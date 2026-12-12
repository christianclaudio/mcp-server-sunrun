"""Path ids and query locators are checked before any request."""

from __future__ import annotations

import pytest

from sunrun_mcp.client import QUERY_LOCATOR_PREFIX, path_id, validate_next_records_url
from sunrun_mcp.errors import InvalidLocatorError, InvalidPathIdError

LOCATOR = "/services/data/v64.0/query/01gD0000002HU6KIAW-2000"


@pytest.mark.parametrize(
    ("value", "segment"),
    [
        (5, "5"),
        ("1001", "1001"),
        ("a b", "a%20b"),
        ("P-1_x.y~", "P-1_x.y~"),
        ("%2F", "%252F"),
        ("ü", "%C3%BC"),
    ],
)
def test_path_id_encodes_one_segment(value: object, segment: str) -> None:
    assert path_id(value) == segment


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("", "must not be empty"),
        ("   ", "must not be empty"),
        ("a/b", "must not contain /"),
        ("a?b", "must not contain ?"),
        ("a#b", "must not contain #"),
        ("../x", "must not contain /"),
        ("a/b?c#d", "must not contain / ? #"),
        ("a\x00b", "control characters"),
        ("a\nb", "control characters"),
        ("a\x7f", "control characters"),
        (".", "dot segment"),
        ("..", "dot segment"),
    ],
)
def test_path_id_rejects_ids_that_leave_their_segment(value: str, message: str) -> None:
    with pytest.raises(InvalidPathIdError, match="prospect_id") as exc_info:
        path_id(value, "prospect_id")
    assert message in str(exc_info.value)


def test_a_valid_locator_is_returned_unchanged() -> None:
    assert QUERY_LOCATOR_PREFIX == "/services/data/v64.0/query/"
    assert validate_next_records_url(LOCATOR) == LOCATOR


@pytest.mark.parametrize(
    "value",
    [
        None,
        42,
        "",
        "https://evil.example.com" + LOCATOR,
        "//evil.example.com" + LOCATOR,
        "services/data/v64.0/query/01gD0000002HU6KIAW-2000",
        "/services/data/v63.0/query/01gD0000002HU6KIAW-2000",
        "/services/data/v64.0/query/../sobjects/Lead",
        "/services/data/v64.0/query/01gD0000002HU6KIAW",
        "/services/data/v64.0/query/01gD0000002HU6KIAW-",
        "/services/data/v64.0/query/-2000",
        "/services/data/v64.0/query/01gD0000002HU6KIAW-2000/",
        "/services/data/v64.0/query/01gD0000002HU6KIAW-2000?q=x",
        "/services/data/v64.0/query/01gD0000002HU6KIAW-2000#x",
        "/services/data/v64.0/query/01gD%30000002HU6KIAW-2000",
        "/services/data/v64.0/query/01gD0000002HU6KIAW-2000\r\nX: y",
        "/services/data/v64.0/query/01gD0000002HU6KIAW-2000 ",
        "/services/data/v64.0/query/" + "a" * 41 + "-1",
        "/services/data/v64.0/query/01gD0000002HU6KIAW-12345678901",
    ],
)
def test_bad_locators_are_rejected(value: object) -> None:
    with pytest.raises(InvalidLocatorError, match="next_records_url"):
        validate_next_records_url(value)
