"""Read-only SOQL guardrails for the data export tool.

Sunrun documents its data export as ``GET /services/data/v64.0/query?q=<SOQL>`` on four
objects: ``Lead``, ``Project__c``, ``Opportunity`` and ``ServiceContract`` (the vendor
examples end ``FROM Lead``, ``FROM Project__c``, ``FROM Opportunity`` and
``FROM ServiceContract``). ``validate_soql`` accepts only a single plain ``SELECT`` on one of
those objects and returns the query it will send.

Every structural check runs on a skeleton of the query in which the contents of each
single-quoted string literal are blanked, so text inside quotes never counts as syntax and
quotes cannot hide syntax either. The rules:

1. One statement that starts with ``SELECT``: no ``;``, no second ``SELECT`` (that rejects
   subqueries, semi-joins and anti-joins), at most ``MAX_QUERY_LENGTH`` characters.
2. No comments or hidden characters: no ``--``, ``/*``, ``*/`` or ``//``, no control
   character other than tab, CR and LF, and no unterminated string literal.
3. No writes or side effects: the words ``INSERT``, ``UPDATE``, ``DELETE``, ``UPSERT``,
   ``MERGE`` and ``UNDELETE`` are rejected (that covers ``FOR UPDATE``, ``UPDATE TRACKING``
   and ``UPDATE VIEWSTAT``), and so are ``FOR VIEW`` and ``FOR REFERENCE``, which change
   record view dates.
4. Exactly one ``FROM``, naming an allowed object (any letter case), not followed by a
   comma or a dot.
5. ``LIMIT``: when omitted, `` LIMIT 200`` (``DEFAULT_LIMIT``) is appended; an integer from
   1 to ``MAX_LIMIT`` (2000) is kept; anything else, or a second ``LIMIT``, is rejected. A
   query with ``OFFSET`` must set its own ``LIMIT``, since ``LIMIT`` must come before it.
"""

from __future__ import annotations

import re

from sunrun_mcp.errors import SoqlValidationError

ALLOWED_OBJECTS: dict[str, str] = {
    name.lower(): name for name in ("Lead", "Project__c", "Opportunity", "ServiceContract")
}
"""Exportable objects, keyed by lower-case name, as the vendor examples spell them."""

DEFAULT_LIMIT = 200
"""``LIMIT`` appended when a query sets none."""

MAX_LIMIT = 2000
"""Largest ``LIMIT`` accepted (one Salesforce query batch); larger values are rejected."""

MAX_QUERY_LENGTH = 10_000
"""Longest query accepted, in characters (the query travels in the URL)."""

_ALLOWED_WHITESPACE = frozenset("\t\r\n")
_COMMENT_TOKENS = ("--", "/*", "*/", "//")
_WRITE_WORDS = re.compile(r"\b(INSERT|UPDATE|DELETE|UPSERT|MERGE|UNDELETE)\b", re.IGNORECASE)
_SIDE_EFFECT_CLAUSES = re.compile(r"\bFOR\s+(VIEW|REFERENCE)\b", re.IGNORECASE)
_SELECT = re.compile(r"\bSELECT\b", re.IGNORECASE)
_FROM = re.compile(r"\bFROM\b", re.IGNORECASE)
_FROM_OBJECT = re.compile(r"\bFROM\s+([A-Za-z][A-Za-z0-9_]*)(\s*[,.])?", re.IGNORECASE)
_LIMIT = re.compile(r"\bLIMIT\b(\s+(\S+))?", re.IGNORECASE)
_OFFSET = re.compile(r"\bOFFSET\b", re.IGNORECASE)


def _skeleton(query: str) -> str:
    """Return ``query`` with the inside of every single-quoted literal replaced by ``x``.

    SOQL strings are single-quoted with backslash escapes. Raises on an unterminated string.
    """
    out: list[str] = []
    in_string = False
    i = 0
    while i < len(query):
        char = query[i]
        if in_string:
            if char == "\\":
                out.append("xx")
                i += 2
                continue
            if char == "'":
                in_string = False
                out.append(char)
            else:
                out.append("x")
        else:
            if char == "'":
                in_string = True
            out.append(char)
        i += 1
    if in_string:
        raise SoqlValidationError("query has an unterminated string literal.")
    return "".join(out)


def validate_soql(query: str) -> str:
    """Return the query to send (stripped, with a ``LIMIT``), or raise ``SoqlValidationError``.

    See the module docstring for every rule.
    """
    if not isinstance(query, str) or not query.strip():
        raise SoqlValidationError("query must be a non-empty SOQL SELECT statement.")
    text = query.strip()
    if len(text) > MAX_QUERY_LENGTH:
        raise SoqlValidationError(f"query is longer than {MAX_QUERY_LENGTH} characters.")
    if any(
        (ord(char) < 32 and char not in _ALLOWED_WHITESPACE) or ord(char) == 127 for char in text
    ):
        raise SoqlValidationError("query must not contain control characters.")
    skeleton = _skeleton(text)

    if not re.match(r"SELECT\s", skeleton, re.IGNORECASE):
        raise SoqlValidationError(
            "only SELECT queries are allowed; the query must start with SELECT."
        )
    if ";" in skeleton:
        raise SoqlValidationError("only one statement is allowed; remove ;.")
    for token in _COMMENT_TOKENS:
        if token in skeleton:
            raise SoqlValidationError(f"comments are not allowed ({token}).")
    if len(_SELECT.findall(skeleton)) != 1:
        raise SoqlValidationError("subqueries are not allowed; use one SELECT on one object.")
    write = _WRITE_WORDS.search(skeleton)
    if write:
        raise SoqlValidationError(f"{write.group(1).upper()} is not allowed in a read-only query.")
    clause = _SIDE_EFFECT_CLAUSES.search(skeleton)
    if clause:
        raise SoqlValidationError(
            f"FOR {clause.group(1).upper()} is not allowed: it updates record view dates."
        )

    if len(_FROM.findall(skeleton)) != 1:
        raise SoqlValidationError("the query must have exactly one FROM clause.")
    match = _FROM_OBJECT.search(skeleton)
    if match is None:
        raise SoqlValidationError("FROM must name one object.")
    allowed = ", ".join(ALLOWED_OBJECTS.values())
    if match.group(2):
        raise SoqlValidationError(f"FROM must name exactly one object: {allowed}.")
    if match.group(1).lower() not in ALLOWED_OBJECTS:
        raise SoqlValidationError(f"FROM {match.group(1)} is not allowed; use one of {allowed}.")

    limits = list(_LIMIT.finditer(skeleton))
    if len(limits) > 1:
        raise SoqlValidationError("only one LIMIT is allowed.")
    if not limits:
        if _OFFSET.search(skeleton):
            raise SoqlValidationError("a query with OFFSET must set its own LIMIT.")
        return f"{text} LIMIT {DEFAULT_LIMIT}"
    value = limits[0].group(2) or ""
    if not value.isascii() or not value.isdigit():
        raise SoqlValidationError(f"LIMIT must be an integer from 1 to {MAX_LIMIT}.")
    if not 1 <= int(value) <= MAX_LIMIT:
        raise SoqlValidationError(f"LIMIT must be an integer from 1 to {MAX_LIMIT}.")
    return text
