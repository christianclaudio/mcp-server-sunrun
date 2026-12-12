"""Sunrun Partner API read tools, mounted on the gateway as ``sunrun_*``.

The sub-server is mounted with the ``sunrun`` namespace, so ``lead_get`` here is
``sunrun_lead_get`` on the wire. Every tool here is annotated ``readOnlyHint=True``,
``destructiveHint=False``, ``idempotentHint=True`` and ``openWorldHint=True``. The write
tools, including ``GET /v2/creditCheck`` (it runs a credit check on the customer), live in
``sunrun_mcp.tools.writes`` on the same sub-server.

Sunrun omits null fields, so every field of every result is optional. Failures raise a
redacted ``ToolError`` (``isError: true``): invalid arguments as ``invalid_request``,
missing credentials as ``not_configured``, and upstream errors with their HTTP status and
Sunrun error code.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from sunrun_mcp.errors import (
    MASK,
    ConfigurationError,
    InputValidationError,
    redact_payload,
    tool_error,
    tool_failure,
)
from sunrun_mcp.jsonsafe import finite_or_none
from sunrun_mcp.soql import ALLOWED_OBJECTS, DEFAULT_LIMIT, MAX_LIMIT, validate_soql

ANNOTATION_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)

partner_server = FastMCP(
    "sunrun-partner",
    instructions=(
        "Sunrun Partner API: leads, service contracts, proposals and their assets and "
        "documents, work orders, meter and gateway types, the webhook registration, and SOQL "
        "data export. Write tools are hidden unless SUNRUN_READONLY=0; high-impact writes "
        "take confirm=false (preview only) by default."
    ),
)

ProspectId = Annotated[
    str | int,
    Field(description="Sunrun prospectId of the lead, opportunity or customer."),
]
ProposalId = Annotated[str, Field(description="Sunrun proposalId.")]


def _failure(exc: Exception) -> ToolError:
    """Return the redacted tool error for ``exc``; raise it ``from None`` outside ``except``."""
    if isinstance(exc, InputValidationError):
        return tool_failure("invalid_request", str(exc))
    if isinstance(exc, ConfigurationError):
        return tool_failure("not_configured", str(exc))
    return tool_error(exc)


def _as_object(value: Any, key: str) -> dict[str, Any]:
    """Return the upstream JSON as an object: a dict as is, anything else under ``key``."""
    safe = finite_or_none(value)
    if isinstance(safe, dict):
        return safe
    return {key: safe}


@partner_server.tool(
    name="lead_get",
    description=(
        "Get one Sunrun lead or opportunity by prospectId (GET /v2/leads/{prospectId}). "
        "Fields Sunrun leaves null are omitted."
    ),
    annotations=ANNOTATION_READ_ONLY,
    tags={"leads", "read_only"},
)
async def lead_get(prospect_id: ProspectId) -> dict[str, Any]:
    """Return the lead or opportunity record for ``prospect_id``."""
    from sunrun_mcp import server

    try:
        return _as_object(await server.client.get_lead(prospect_id), "lead")
    except Exception as exc:
        failure = _failure(exc)
    raise failure from None


@partner_server.tool(
    name="contract_get",
    description=(
        "Get the Sunrun service contract for a prospectId (GET /v2/contracts/{prospectId})."
    ),
    annotations=ANNOTATION_READ_ONLY,
    tags={"contracts", "read_only"},
)
async def contract_get(prospect_id: ProspectId) -> dict[str, Any]:
    """Return the service contract for ``prospect_id``."""
    from sunrun_mcp import server

    try:
        return _as_object(await server.client.get_contract(prospect_id), "contract")
    except Exception as exc:
        failure = _failure(exc)
    raise failure from None


@partner_server.tool(
    name="proposal_get",
    description="Get one Sunrun proposal by proposalId (GET /v2/proposals/{proposalId}).",
    annotations=ANNOTATION_READ_ONLY,
    tags={"proposals", "read_only"},
)
async def proposal_get(proposal_id: ProposalId) -> dict[str, Any]:
    """Return the proposal for ``proposal_id``."""
    from sunrun_mcp import server

    try:
        return _as_object(await server.client.get_proposal(proposal_id), "proposal")
    except Exception as exc:
        failure = _failure(exc)
    raise failure from None


@partner_server.tool(
    name="proposal_assets_get",
    description=(
        "Get asset information on a Sunrun proposal by proposalId (GET /v2/{proposalId}/assetInfo)."
    ),
    annotations=ANNOTATION_READ_ONLY,
    tags={"proposals", "read_only"},
)
async def proposal_assets_get(proposal_id: ProposalId) -> dict[str, Any]:
    """Return the asset information for ``proposal_id``."""
    from sunrun_mcp import server

    try:
        return _as_object(await server.client.get_proposal_assets(proposal_id), "assets")
    except Exception as exc:
        failure = _failure(exc)
    raise failure from None


@partner_server.tool(
    name="proposal_documents_list",
    description=(
        "List the documents attached to a Sunrun proposal by proposalId "
        "(GET /v2/proposals/{proposalId}/attachments). Returns {documents: [...], count}."
    ),
    annotations=ANNOTATION_READ_ONLY,
    tags={"proposals", "documents", "read_only"},
)
async def proposal_documents_list(proposal_id: ProposalId) -> dict[str, Any]:
    """Return ``{"documents": [...], "count": n}`` for ``proposal_id``."""
    from sunrun_mcp import server

    try:
        data = finite_or_none(await server.client.list_proposal_documents(proposal_id))
    except Exception as exc:
        failure = _failure(exc)
    else:
        documents = (
            data if isinstance(data, list) else server.client.extract_list(data, "documents")
        )
        return {"documents": documents, "count": len(documents)}
    raise failure from None


@partner_server.tool(
    name="meter_gateway_types",
    description=(
        "List the meter or gateway types Sunrun accepts for registration "
        "(GET /v2/register/{type}; type is meter or gateway)."
    ),
    annotations=ANNOTATION_READ_ONLY,
    tags={"register", "read_only"},
)
async def meter_gateway_types(
    type: Annotated[Literal["meter", "gateway"], Field(description="meter or gateway")],
) -> dict[str, Any]:
    """Return the meter or gateway type list."""
    from sunrun_mcp import server

    try:
        return _as_object(await server.client.get_register_types(type), "types")
    except Exception as exc:
        failure = _failure(exc)
    raise failure from None


@partner_server.tool(
    name="sow_get",
    description=(
        "Get one Sunrun work order or partner task (scope of work) by its Salesforce record id "
        "(GET /v2/getPartnerSowDetail/{recordId})."
    ),
    annotations=ANNOTATION_READ_ONLY,
    tags={"work_orders", "read_only"},
)
async def sow_get(
    record_id: Annotated[str, Field(description="Salesforce id of the work order or task.")],
) -> dict[str, Any]:
    """Return the work order or partner task for ``record_id``."""
    from sunrun_mcp import server

    try:
        return _as_object(await server.client.get_partner_sow(record_id), "sow")
    except Exception as exc:
        failure = _failure(exc)
    raise failure from None


@partner_server.tool(
    name="webhook_get",
    description=(
        "Get the registered Sunrun webhook URL (GET /v3/webhooks/registration). Needs the "
        "separate webhook credentials. The sharedKey is never returned: it is replaced by "
        "[REDACTED], and sharedKeyPresent says whether Sunrun sent one."
    ),
    annotations=ANNOTATION_READ_ONLY,
    tags={"webhooks", "read_only"},
)
async def webhook_get() -> dict[str, Any]:
    """Return the webhook registration with ``sharedKey`` masked."""
    from sunrun_mcp import server

    try:
        data = _as_object(await server.client.get_webhook_registration(), "registration")
    except Exception as exc:
        failure = _failure(exc)
    else:
        shared_key = data.get("sharedKey")
        masked: dict[str, Any] = redact_payload(data)
        if "sharedKey" in masked:
            masked["sharedKey"] = MASK
        masked["sharedKeyPresent"] = isinstance(shared_key, str) and bool(shared_key)
        return masked
    raise failure from None


@partner_server.tool(
    name="export_query",
    description=(
        "Export Sunrun records with one read-only SOQL SELECT "
        "(GET /services/data/v64.0/query). FROM must be Lead, Project__c, Opportunity or "
        "ServiceContract; no subqueries, comments, semicolons or writes. LIMIT defaults to "
        f"{DEFAULT_LIMIT} and may not exceed {MAX_LIMIT}. When done is false, pass "
        "nextRecordsUrl to sunrun_export_next."
    ),
    annotations=ANNOTATION_READ_ONLY,
    tags={"export", "read_only"},
)
async def export_query(
    query: Annotated[
        str, Field(description="SOQL SELECT on Lead, Project__c, Opportunity or ServiceContract.")
    ],
) -> dict[str, Any]:
    """Return ``{"query": <sent>, "totalSize", "done", "nextRecordsUrl"?, "records"}``."""
    from sunrun_mcp import server

    try:
        sent = validate_soql(query)
        data = _as_object(await server.client.query(sent), "records")
    except Exception as exc:
        failure = _failure(exc)
    else:
        return {"query": sent, **data}
    raise failure from None


@partner_server.tool(
    name="export_next",
    description=(
        "Fetch the next page of a SOQL export: pass the nextRecordsUrl from sunrun_export_query "
        "or from a previous page (/services/data/v64.0/query/<locator>)."
    ),
    annotations=ANNOTATION_READ_ONLY,
    tags={"export", "read_only"},
)
async def export_next(
    next_records_url: Annotated[
        str, Field(description="nextRecordsUrl exactly as the previous page returned it.")
    ],
) -> dict[str, Any]:
    """Return the next page of records."""
    from sunrun_mcp import server

    try:
        return _as_object(await server.client.query_next(next_records_url), "records")
    except Exception as exc:
        failure = _failure(exc)
    raise failure from None


@partner_server.resource(
    "sunrun://reference/export",
    name="export_reference",
    description="Objects and limits the read-only SOQL export accepts.",
)
def export_reference() -> str:
    """Return the export rules as plain text."""
    objects = ", ".join(ALLOWED_OBJECTS.values())
    return (
        f"sunrun_export_query accepts one SOQL SELECT on {objects}. "
        f"LIMIT defaults to {DEFAULT_LIMIT} and may be 1 to {MAX_LIMIT}. Subqueries, comments, "
        "semicolons, DML words and FOR VIEW / FOR REFERENCE are rejected. Page with "
        "sunrun_export_next and the nextRecordsUrl of each page."
    )


@partner_server.prompt("project_overview")
def project_overview_prompt(prospect_id: str) -> str:
    """Prompt that reviews one customer project with the read-only tools."""
    return (
        f"Use sunrun_lead_get and sunrun_contract_get for prospectId {prospect_id!r} and "
        "summarize the project status, milestones and any missing information."
    )
