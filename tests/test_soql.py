"""Read-only SOQL guardrails (``sunrun_mcp.soql``) and the export client path."""

from __future__ import annotations

import httpx
import pytest

from sunrun_mcp.client import SunrunClient
from sunrun_mcp.errors import InputValidationError, SoqlValidationError
from sunrun_mcp.soql import (
    ALLOWED_OBJECTS,
    DEFAULT_LIMIT,
    MAX_LIMIT,
    MAX_QUERY_LENGTH,
    validate_soql,
)
from tests.conftest import FakeSunrun


@pytest.mark.parametrize("obj", ["Lead", "Project__c", "Opportunity", "ServiceContract"])
def test_every_allowed_object_is_accepted_with_the_default_limit(obj: str) -> None:
    assert validate_soql(f"SELECT Id FROM {obj}") == f"SELECT Id FROM {obj} LIMIT {DEFAULT_LIMIT}"


def test_allowed_objects_are_the_vendor_examples() -> None:
    assert sorted(ALLOWED_OBJECTS.values()) == [
        "Lead",
        "Opportunity",
        "Project__c",
        "ServiceContract",
    ]
    assert (DEFAULT_LIMIT, MAX_LIMIT, MAX_QUERY_LENGTH) == (200, 2000, 10_000)


@pytest.mark.parametrize(
    ("query", "sent"),
    [
        ("select Id from lead", "select Id from lead LIMIT 200"),
        (
            "  SELECT\tId,\nName\r\nFROM   Opportunity  ",
            "SELECT\tId,\nName\r\nFROM   Opportunity LIMIT 200",
        ),
        ("SELECT Id FROM Lead LIMIT 1", "SELECT Id FROM Lead LIMIT 1"),
        ("SELECT Id FROM Lead limit 2000", "SELECT Id FROM Lead limit 2000"),
        (
            "SELECT Id FROM Lead ORDER BY Id LIMIT 10 OFFSET 20",
            "SELECT Id FROM Lead ORDER BY Id LIMIT 10 OFFSET 20",
        ),
        (
            "SELECT Id FROM Lead WHERE Name = 'DELETE; -- FROM Account /* SELECT */'",
            "SELECT Id FROM Lead WHERE Name = 'DELETE; -- FROM Account /* SELECT */' LIMIT 200",
        ),
        (
            "SELECT Id FROM Lead WHERE LastName = 'O\\'Brien' AND City = 'a\\\\'",
            "SELECT Id FROM Lead WHERE LastName = 'O\\'Brien' AND City = 'a\\\\' LIMIT 200",
        ),
        (
            "SELECT Id, CreatedDate FROM ServiceContract WHERE Status__c = 'LIMIT 5'",
            "SELECT Id, CreatedDate FROM ServiceContract WHERE Status__c = 'LIMIT 5' LIMIT 200",
        ),
        (
            "SELECT Id, From_Date__c FROM Project__c",
            "SELECT Id, From_Date__c FROM Project__c LIMIT 200",
        ),
    ],
)
def test_accepted_queries(query: str, sent: str) -> None:
    assert validate_soql(query) == sent


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("", "non-empty"),
        ("   \n", "non-empty"),
        (123, "non-empty"),
        ("SELECT Id FROM Lead WHERE Name = '" + "x" * MAX_QUERY_LENGTH + "'", "longer than 10000"),
        ("SELECT Id FROM Lead\x00", "control characters"),
        ("SELECT Id FROM Lead\x7f", "control characters"),
        ("SELECT Id FROM Lead\x1b[0m", "control characters"),
        ("DELETE FROM Lead", "must start with SELECT"),
        ("UPDATE Lead SET Name = 'x'", "must start with SELECT"),
        ("INSERT INTO Lead (Name) VALUES ('x')", "must start with SELECT"),
        ("SELECTId FROM Lead", "must start with SELECT"),
        ("(SELECT Id FROM Lead)", "must start with SELECT"),
        ("SELECT Id FROM Lead; DELETE FROM Lead", "only one statement"),
        ("SELECT Id FROM Lead;", "only one statement"),
        ("SELECT Id FROM Lead -- note", "comments are not allowed (--)"),
        ("SELECT Id /* x */ FROM Lead", "comments are not allowed (/*)"),
        ("SELECT Id FROM Lead */", "comments are not allowed (*/)"),
        ("SELECT Id FROM Lead // note", "comments are not allowed (//)"),
        ("SELECT Id, (SELECT Id FROM Contacts) FROM Lead", "subqueries are not allowed"),
        (
            "SELECT Id FROM Lead WHERE Id IN (SELECT LeadId FROM Opportunity)",
            "subqueries are not allowed",
        ),
        (
            "SELECT Id FROM Lead WHERE Id NOT IN (select LeadId FROM Opportunity)",
            "subqueries are not allowed",
        ),
        ("SELECT Id FROM Lead FOR UPDATE", "UPDATE is not allowed"),
        ("SELECT Id FROM Lead UPDATE TRACKING", "UPDATE is not allowed"),
        ("SELECT Id FROM Lead update viewstat", "UPDATE is not allowed"),
        ("SELECT Id FROM Lead WHERE Merge = 1", "MERGE is not allowed"),
        ("SELECT Upsert FROM Lead", "UPSERT is not allowed"),
        ("SELECT Id FROM Lead WHERE x = 1 UNDELETE", "UNDELETE is not allowed"),
        ("SELECT Id FROM Lead WHERE Insert = 1", "INSERT is not allowed"),
        ("SELECT Id FROM Lead WHERE Delete = 1", "DELETE is not allowed"),
        ("SELECT Id FROM Lead FOR VIEW", "FOR VIEW is not allowed"),
        ("SELECT Id FROM Lead for   reference", "FOR REFERENCE is not allowed"),
        ("SELECT Id, Name", "exactly one FROM"),
        ("SELECT Id FROM Lead WHERE x = 1 FROM Lead", "exactly one FROM"),
        ("SELECT Id FROM 'Lead'", "FROM must name one object"),
        ("SELECT Id FROM", "FROM must name one object"),
        ("SELECT Id FROM Lead, Account", "FROM must name exactly one object"),
        ("SELECT Id FROM Lead.Owner", "FROM must name exactly one object"),
        ("SELECT Id FROM Account", "FROM Account is not allowed; use one of Lead, Project__c"),
        ("SELECT Id FROM User", "FROM User is not allowed"),
        ("SELECT Id FROM Project", "FROM Project is not allowed"),
        ("SELECT Id FROM Leads", "FROM Leads is not allowed"),
        ("SELECT Id FROM Lead LIMIT 1 LIMIT 2", "only one LIMIT"),
        ("SELECT Id FROM Lead OFFSET 5", "OFFSET must set its own LIMIT"),
        ("SELECT Id FROM Lead LIMIT 0", "LIMIT must be an integer from 1 to 2000"),
        ("SELECT Id FROM Lead LIMIT 2001", "LIMIT must be an integer from 1 to 2000"),
        ("SELECT Id FROM Lead LIMIT -1", "LIMIT must be an integer from 1 to 2000"),
        ("SELECT Id FROM Lead LIMIT abc", "LIMIT must be an integer from 1 to 2000"),
        ("SELECT Id FROM Lead LIMIT", "LIMIT must be an integer from 1 to 2000"),
        ("SELECT Id FROM Lead LIMIT :size", "LIMIT must be an integer from 1 to 2000"),
        ("SELECT Id FROM Lead LIMIT \u00b2", "LIMIT must be an integer from 1 to 2000"),
        (
            "SELECT Id FROM Lead LIMIT 99999999999999999999",
            "LIMIT must be an integer from 1 to 2000",
        ),
        ("SELECT Id FROM Lead WHERE Name = 'open", "unterminated string literal"),
        ("SELECT Id FROM Lead WHERE Name = 'x\\'", "unterminated string literal"),
        ("SELECT Id FROM Lead WHERE Name = 'x\\", "unterminated string literal"),
    ],
)
def test_rejected_queries(query: object, message: str) -> None:
    with pytest.raises(SoqlValidationError) as exc_info:
        validate_soql(query)  # type: ignore[arg-type]
    assert message in str(exc_info.value)
    assert isinstance(exc_info.value, InputValidationError)


def test_a_string_literal_cannot_hide_syntax() -> None:
    """A quote that closes early exposes what follows it to every check."""
    with pytest.raises(SoqlValidationError, match="only one statement"):
        validate_soql("SELECT Id FROM Lead WHERE Name = 'a'; DELETE FROM Lead")


@pytest.mark.asyncio
async def test_query_sends_the_guarded_soql_under_the_salesforce_root(
    fake_sunrun: FakeSunrun,
) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_sunrun.handler)) as http:
        client = SunrunClient("partner@example.com", "pw", http_client=http, max_retries=0)
        result = await client.query("SELECT Id FROM Lead")
    assert result["records"] == [{"Id": "00Q1"}, {"Id": "00Q2"}]
    [sent] = fake_sunrun.calls("/services/data/v64.0/query")
    assert sent.url.host == "sunrun--uat.sandbox.my.salesforce.com"
    assert sent.url.params["q"] == "SELECT Id FROM Lead LIMIT 200"


@pytest.mark.asyncio
async def test_a_rejected_query_sends_nothing(fake_sunrun: FakeSunrun) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_sunrun.handler)) as http:
        client = SunrunClient("partner@example.com", "pw", http_client=http, max_retries=0)
        with pytest.raises(SoqlValidationError):
            await client.query("SELECT Id FROM Account")
    assert fake_sunrun.requests == []
