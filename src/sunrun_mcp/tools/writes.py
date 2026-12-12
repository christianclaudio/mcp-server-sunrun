"""Sunrun Partner API write tools (Phase 3), mounted on the gateway as ``sunrun_*``.

Twenty tools that create or change data at Sunrun. Every one is annotated
``readOnlyHint=False``, so the ``read-only`` profile hides it and ``SUNRUN_READONLY=1`` (the
default) refuses it. Set ``SUNRUN_READONLY=0`` and pick ``sales-ops``, ``project-ops``,
``workorder-ops`` or ``full`` to use them.

High-impact tools take ``confirm: bool = False``. With ``confirm=False`` (the default) the tool
checks every input, reads and checks any local file, and returns the exact request it would
send (``dryRun: true``), without sending anything. Only ``confirm=True`` sends it.

Files are local paths, never bytes in the arguments (see ``sunrun_mcp.uploads``). A file body
or its base64 form never appears in a result, an error or a log line.

Request bodies follow the Sunrun Partner API v2.0.1 OpenAPI schemas. ``POST /v2/leads`` has no
``requestBody`` in the spec, so ``sunrun_lead_create`` sends the ``lead`` schema (required:
``customerLastName``, ``customerFirstName``, ``customerEmail``, ``customerPrimaryPhone``); that body
is inferred from the spec and still to be confirmed against the staging API.
"""

from __future__ import annotations

import math
import re
import urllib.parse
from collections.abc import Awaitable, Callable
from datetime import date, datetime
from typing import Annotated, Any, Literal

from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field

from sunrun_mcp.client import path_id
from sunrun_mcp.errors import (
    MASK,
    InputValidationError,
    SunrunError,
    UpstreamRequestError,
    redact_payload,
    tool_failure,
)
from sunrun_mcp.jsonsafe import finite_or_none
from sunrun_mcp.ssrf import SSRFValidationError, validate_outbound_url
from sunrun_mcp.tools.partner import ProspectId, _as_object, _failure, partner_server
from sunrun_mcp.uploads import (
    DOCUMENT_TYPES,
    MAX_ATTACHMENT_BYTES,
    PHOTO_TYPES,
    LocalFile,
    load_inline_files,
    load_local_file,
)

# Additive: creates something new; a repeat creates another.
ANNOTATION_ADDITIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=True,
)
# Changes state that cannot simply be undone (submit, decline, accept, schedule, redesign).
ANNOTATION_DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=True,
)
# Overwrites fields or a single registration; the same call twice leaves the same state.
ANNOTATION_OVERWRITE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=True,
)

DRY_RUN_MESSAGE = (
    "Checked only: nothing was sent to Sunrun. Call again with confirm=true to send this request."
)

Confirm = Annotated[
    bool,
    Field(
        description=(
            "false (default): check the inputs and return the request that would be sent, "
            "sending nothing. true: send it."
        )
    ),
]
RecordId = Annotated[str, Field(description="Salesforce id of the work order or quote record.")]
OptionalText = Annotated[str | None, Field(description="Optional text.")]
OptionalNumber = Annotated[float | None, Field(description="Optional number.")]
OptionalDate = Annotated[str | None, Field(description="Optional date, YYYY-MM-DD.")]
OptionalDateTime = Annotated[
    str | None, Field(description="Optional ISO 8601 date and time, e.g. 2026-01-31T09:00:00Z.")
]

_FIELD_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,79}")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_HTML_TAG = re.compile(r"</?[A-Za-z][^>]*>")
MAX_ID_LENGTH = 80
MAX_TEXT_LENGTH = 32000

LEAD_REQUIRED = ("customerFirstName", "customerLastName", "customerEmail", "customerPrimaryPhone")


class ProofFile(BaseModel):
    """One milestone proof file."""

    model_config = ConfigDict(extra="forbid")

    file_path: str = Field(description="Absolute path of a local PDF, JPEG, PNG or TIFF file.")
    document_type: str = Field(description="Sunrun documentType of the proof file.")
    file_name: str | None = Field(
        default=None, description="Name sent to Sunrun; defaults to the file's own name."
    )


class PhotoFile(BaseModel):
    """One photo proof file."""

    model_config = ConfigDict(extra="forbid")

    file_path: str = Field(description="Absolute path of a local JPEG or PNG photo.")
    tags: str | None = Field(default=None, description="Sunrun photo tags for this file.")
    file_name: str | None = Field(
        default=None, description="Name sent to Sunrun; defaults to the file's own name."
    )


class MeterEntry(BaseModel):
    """One meter to register."""

    model_config = ConfigDict(extra="forbid")

    serial_number: str = Field(description="Meter serial number.")
    meter_type: str | None = Field(
        default=None, description="Meter type, as sunrun_meter_gateway_types lists it."
    )
    ssi_code: str | None = Field(default=None, description="Optional SSI code.")


class GatewayEntry(BaseModel):
    """One gateway to register."""

    model_config = ConfigDict(extra="forbid")

    din: str = Field(description="Gateway DIN.")
    manufacturer: str | None = Field(default=None, description="Gateway manufacturer.")


# ---- Input checks ---------------------------------------------------------------------


def _text(
    value: object, name: str, *, max_length: int = MAX_ID_LENGTH, multiline: bool = False
) -> str:
    """Return ``value`` as stripped text, or raise ``InputValidationError``."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise InputValidationError(f"{name} must be a string.")
    text = str(value).strip()
    if not text:
        raise InputValidationError(f"{name} must not be empty.")
    if len(text) > max_length:
        raise InputValidationError(f"{name} must be at most {max_length} characters.")
    allowed = "\n\r\t" if multiline else ""
    if any((ord(char) < 32 and char not in allowed) or ord(char) == 127 for char in text):
        raise InputValidationError(f"{name} must not contain control characters.")
    return text


def _optional_text(value: str | None, name: str, *, multiline: bool = False) -> str | None:
    if value is None:
        return None
    limit = MAX_TEXT_LENGTH if multiline else 255
    return _text(value, name, max_length=limit, multiline=multiline)


def _number(value: float | None, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise InputValidationError(f"{name} must be a finite number.")
    return value


def _flag(value: bool | None, name: str) -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    raise InputValidationError(f"{name} must be true or false.")


def _date(value: str | None, name: str) -> str | None:
    if value is None:
        return None
    text = value.strip()
    try:
        if _DATE.fullmatch(text) is None:
            raise ValueError(text)
        date.fromisoformat(text)
    except ValueError:
        raise InputValidationError(f"{name} must be a date in YYYY-MM-DD form.") from None
    return text


def _datetime(value: str | None, name: str) -> str | None:
    if value is None:
        return None
    text = value.strip()
    try:
        if "T" not in text or _DATE.match(text) is None:
            raise ValueError(text)
        datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise InputValidationError(
            f"{name} must be an ISO 8601 date and time, e.g. 2026-01-31T09:00:00Z."
        ) from None
    return text


def _fields(value: object, name: str, reserved: tuple[str, ...]) -> dict[str, Any]:
    """Return a field map with Sunrun field-name keys; ``reserved`` keys have own arguments."""
    if not isinstance(value, dict):
        raise InputValidationError(f"{name} must be an object of Sunrun field names to values.")
    for key in value:
        if not isinstance(key, str) or _FIELD_KEY.fullmatch(key) is None:
            raise InputValidationError(
                f"{name} keys must be Sunrun field names (letters, digits and _): {key!r}."
            )
        if key in reserved:
            raise InputValidationError(f"{name} must not set {key}; use its own argument.")
        item = value[key]
        if isinstance(item, float) and not math.isfinite(item):
            raise InputValidationError(f"{name}.{key} must be a finite number.")
    return dict(value)


def _compact(values: dict[str, Any]) -> dict[str, Any]:
    """Drop the keys whose value is None (Sunrun treats a missing field as unchanged)."""
    return {key: item for key, item in values.items() if item is not None}


def _dry_run(
    tool: str,
    method: str,
    path: str,
    *,
    body: Any = None,
    params: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """The preview a confirm-gated tool returns when ``confirm`` is false."""
    request: dict[str, Any] = {"method": method, "path": path}
    if params is not None:
        request["params"] = params
    if body is not None:
        request["body"] = body
    return {
        "dryRun": True,
        "sent": False,
        "tool": tool,
        "request": request,
        **extra,
        "message": DRY_RUN_MESSAGE,
    }


def _plain(message: str) -> str:
    """Strip HTML tags Sunrun puts in some messages and collapse the spaces they leave."""
    return " ".join(_HTML_TAG.sub(" ", message).split())


def _masked_registration(data: dict[str, Any]) -> dict[str, Any]:
    """Return a webhook reply with ``sharedKey`` masked, plus ``sharedKeyPresent``."""
    shared_key = data.get("sharedKey")
    masked: dict[str, Any] = redact_payload(data)
    if "sharedKey" in masked:
        masked["sharedKey"] = MASK
        masked["sharedKeyPresent"] = isinstance(shared_key, str) and bool(shared_key)
    return masked


# ---- sales-ops ------------------------------------------------------------------------


@partner_server.tool(
    name="lead_create",
    description=(
        "Create a Sunrun lead (POST /v2/leads). The four customer arguments are required; "
        "fields adds any other lead field by its Sunrun name (e.g. customerStreet, "
        "customerZipCode, leadSource). Returns the created lead."
    ),
    annotations=ANNOTATION_ADDITIVE,
    tags={"leads", "write"},
)
async def lead_create(
    customer_first_name: Annotated[str, Field(description="Customer first name.")],
    customer_last_name: Annotated[str, Field(description="Customer last name.")],
    customer_email: Annotated[str, Field(description="Customer email address.")],
    customer_primary_phone: Annotated[str, Field(description="Customer primary phone.")],
    fields: Annotated[
        dict[str, Any] | None,
        Field(description="Other lead fields by Sunrun name, from the lead schema."),
    ] = None,
) -> dict[str, Any]:
    """Create a lead. The body is the spec's ``lead`` schema (inferred: the route has none)."""
    from sunrun_mcp import server

    try:
        body = _fields(fields or {}, "fields", LEAD_REQUIRED)
        body.update(
            {
                "customerFirstName": _text(customer_first_name, "customer_first_name"),
                "customerLastName": _text(customer_last_name, "customer_last_name"),
                "customerEmail": _text(customer_email, "customer_email", max_length=255),
                "customerPrimaryPhone": _text(customer_primary_phone, "customer_primary_phone"),
            }
        )
        return _as_object(await server.client.create_lead(body), "lead")
    except Exception as exc:
        failure = _failure(exc)
    raise failure from None


@partner_server.tool(
    name="lead_update",
    description=(
        "Update fields on a Sunrun lead or opportunity by prospectId "
        "(PATCH /v2/leads/{prospectId}). fields maps Sunrun lead or opportunity field names "
        "to new values; fields left out are unchanged."
    ),
    annotations=ANNOTATION_OVERWRITE,
    tags={"leads", "write"},
)
async def lead_update(
    prospect_id: ProspectId,
    fields: Annotated[
        dict[str, Any],
        Field(description="Lead or opportunity fields to change, by Sunrun name."),
    ],
) -> dict[str, Any]:
    """Update the lead or opportunity for ``prospect_id`` and return it."""
    from sunrun_mcp import server

    try:
        body = _fields(fields, "fields", ("prospectId",))
        if not body:
            raise InputValidationError("fields must set at least one field.")
        return _as_object(await server.client.update_lead(prospect_id, body), "lead")
    except Exception as exc:
        failure = _failure(exc)
    raise failure from None


@partner_server.tool(
    name="proposal_submit",
    description=(
        "Submit a Sunrun proposal by proposal name (PATCH /v2/modifyProposal, action Submit). "
        "confirm=false (default) only checks and previews the request."
    ),
    annotations=ANNOTATION_DESTRUCTIVE,
    tags={"proposals", "write"},
)
async def proposal_submit(
    proposal_name: Annotated[str, Field(description="Proposal name, e.g. PKK3DZZZ7VC9:001-D.")],
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Submit the proposal, or preview the request when ``confirm`` is false."""
    from sunrun_mcp import server

    try:
        name = _text(proposal_name, "proposal_name")
        body = {"action": "Submit", "proposalName": name}
        if not confirm:
            return _dry_run("sunrun_proposal_submit", "PATCH", "/v2/modifyProposal", body=body)
        return _as_object(await server.client.submit_proposal(name), "result")
    except Exception as exc:
        failure = _failure(exc)
    raise failure from None


ATTACH_STEPS = ("upload_url", "s3_upload", "metadata")
_ATTACH_HINTS = {
    "upload_url": "Nothing was uploaded or attached.",
    "s3_upload": "Sunrun issued an upload URL but the file did not reach storage; "
    "nothing was attached.",
    "metadata": "The file reached storage but is not attached to the proposal; "
    "run the tool again to retry.",
}


class _StepError(Exception):
    """One step of the composite document attach failed (the cause is kept, not shown)."""

    def __init__(self, step: str, cause: Exception) -> None:
        super().__init__(step)
        self.step = step
        self.cause = cause


def _server_file_name(url: str, fallback: str) -> str:
    """The object name in a presigned URL's path (``/[AttachmentFilename]``), else ``fallback``."""
    name = urllib.parse.unquote(urllib.parse.urlsplit(url).path).lstrip("/")
    return name or fallback


async def _attach(proposal_name: str, document_type: str, local: LocalFile) -> dict[str, Any]:
    """Run the three attach steps; raise ``_StepError`` naming the step that failed."""
    from sunrun_mcp import server

    client = server.client
    request = {
        "contentMd5": local.content_md5,
        "contentType": local.content_type,
        "documentType": document_type,
        "filename": local.filename,
    }
    try:
        issued = finite_or_none(await client.get_document_upload_urls(proposal_name, [request]))
        grants = issued if isinstance(issued, list) else [issued]
        url = next(
            (g["url"] for g in grants if isinstance(g, dict) and isinstance(g.get("url"), str)),
            None,
        )
        if url is None:
            raise SunrunError("Sunrun returned no upload URL.")
    except Exception as exc:
        raise _StepError("upload_url", exc) from None
    try:
        await client.upload_to_presigned_url(url, local.data, local.content_type, local.content_md5)
    except Exception as exc:
        raise _StepError("s3_upload", exc) from None
    stored = _server_file_name(url, local.filename)
    item = {
        "documentType": document_type,
        "documentNameOnFileServer": stored,
        "documentName": local.filename,
    }
    try:
        attached = finite_or_none(await client.create_attachment_metadata(proposal_name, [item]))
    except Exception as exc:
        raise _StepError("metadata", exc) from None
    return {
        "attached": True,
        "proposalName": proposal_name,
        "file": local.preview(),
        "documentNameOnFileServer": stored,
        "attachments": attached if isinstance(attached, list) else [attached],
        "completedSteps": list(ATTACH_STEPS),
    }


@partner_server.tool(
    name="proposal_document_attach",
    description=(
        "Attach a local PDF, JPEG, PNG or TIFF file (up to 25 MiB) to a Sunrun proposal in "
        "three steps: get a presigned upload URL, PUT the file to storage, then record the "
        "attachment. A failure names the step that failed and what was already done. "
        "confirm=false (default) checks the file and previews the steps, sending nothing."
    ),
    annotations=ANNOTATION_ADDITIVE,
    tags={"proposals", "documents", "write"},
)
async def proposal_document_attach(
    proposal_name: Annotated[str, Field(description="Proposal name, e.g. PKK3DZZZ7VC9:001-D.")],
    document_type: Annotated[str, Field(description="Sunrun documentType of the file.")],
    file_path: Annotated[str, Field(description="Absolute path of the local file.")],
    file_name: Annotated[
        str | None, Field(description="Name shown at Sunrun; defaults to the file's name.")
    ] = None,
    content_type: Annotated[
        str | None,
        Field(
            description=(
                "application/pdf, image/jpeg, image/png or image/tiff; "
                "defaults from the file extension."
            )
        ),
    ] = None,
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Attach the file, or check it and preview the three requests when ``confirm`` is false."""
    try:
        name = _text(proposal_name, "proposal_name")
        segment = path_id(name, "proposal_name")
        doc_type = _text(document_type, "document_type", max_length=255)
        local = await load_local_file(
            file_path,
            allowed=DOCUMENT_TYPES,
            max_bytes=MAX_ATTACHMENT_BYTES,
            content_type=content_type,
            filename=file_name,
        )
        if not confirm:
            return {
                "dryRun": True,
                "sent": False,
                "tool": "sunrun_proposal_document_attach",
                "file": local.preview(),
                "steps": [
                    {
                        "step": "upload_url",
                        "method": "POST",
                        "path": f"/v2/proposals/{segment}/attachments/documentUploadUrl",
                        "body": [
                            {
                                "contentMd5": local.content_md5,
                                "contentType": local.content_type,
                                "documentType": doc_type,
                                "filename": local.filename,
                            }
                        ],
                    },
                    {
                        "step": "s3_upload",
                        "method": "PUT",
                        "url": "the presigned URL from step upload_url",
                        "headers": ["Content-Type", "Content-MD5"],
                        "sunrunAuthorization": False,
                    },
                    {
                        "step": "metadata",
                        "method": "POST",
                        "path": f"/v2/proposals/{segment}/attachments",
                        "body": [
                            {
                                "documentType": doc_type,
                                "documentNameOnFileServer": "the object name in the upload URL",
                                "documentName": local.filename,
                            }
                        ],
                    },
                ],
                "message": DRY_RUN_MESSAGE,
            }
        return await _attach(name, doc_type, local)
    except _StepError as exc:
        done = list(ATTACH_STEPS[: ATTACH_STEPS.index(exc.step)])
        failure = tool_failure(
            "attach_failed",
            f"Step {exc.step} failed: {str(exc.cause).rstrip('.')}. {_ATTACH_HINTS[exc.step]}",
            failedStep=exc.step,
            completedSteps=done,
            proposalName=name,
            file=local.preview(),
        )
    except Exception as exc:
        failure = _failure(exc)
    raise failure from None


@partner_server.tool(
    name="credit_check_request",
    description=(
        "Start a Sunrun credit check for a customer (GET /v2/creditCheck): action email sends "
        "the customer the credit application; inPerson returns its link in url. This has side "
        "effects despite being a GET. Treat the returned url as sensitive: it is the "
        "customer's own credit application link. confirm=false (default) only previews."
    ),
    annotations=ANNOTATION_ADDITIVE,
    tags={"credit", "write"},
)
async def credit_check_request(
    prospect_id: ProspectId,
    contact_id: Annotated[str, Field(description="Salesforce contact id, e.g. 003...")],
    action: Annotated[
        Literal["email", "inPerson"],
        Field(description="email: Sunrun emails the customer. inPerson: return the link."),
    ],
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Request the credit check, or preview it when ``confirm`` is false.

    The reply's ``url`` (and the customer's name and email) are returned to the caller but
    never logged; error text never carries them.
    """
    from sunrun_mcp import server

    try:
        prospect = _text(prospect_id, "prospect_id")
        contact = _text(contact_id, "contact_id")
        if action not in ("email", "inPerson"):
            raise InputValidationError("action must be email or inPerson.")
        params = {"prospectId": prospect, "contactId": contact, "action": action}
        if not confirm:
            return _dry_run("sunrun_credit_check_request", "GET", "/v2/creditCheck", params=params)
        data = await server.client.request_credit_check(prospect, contact, action)
        return _as_object(data, "result")
    except Exception as exc:
        failure = _failure(exc)
    raise failure from None


# ---- project-ops ----------------------------------------------------------------------


def _upload_result(data: Any, **context: Any) -> dict[str, Any]:
    """Return an upload reply; a ``Status`` other than ``Success`` is a failed call."""
    body = _as_object(data, "result")
    status = body.get("Status")
    if isinstance(status, str) and status != "Success":
        message = body.get("FailureMessage") or body.get("Message") or status
        raise tool_failure("upload_rejected", _plain(str(message)), status=status)
    return {**context, **body}


@partner_server.tool(
    name="milestone_submit",
    description=(
        "Upload M1, M2 or M3 milestone proof files and submit the service contract for that "
        "milestone (POST /v2/attachments/multiDocumentUpload). files are local PDF, JPEG, PNG "
        "or TIFF paths (up to 10 files, 4 MiB in total), sent base64-encoded. Sunrun's gate "
        "errors (NTP not granted, missing meter or gateway registration) come back as the "
        "error. confirm=false (default) checks the files and previews, sending nothing."
    ),
    annotations=ANNOTATION_DESTRUCTIVE,
    tags={"milestones", "write"},
)
async def milestone_submit(
    parent_id: Annotated[str, Field(description="Salesforce id of the service contract.")],
    proof: Annotated[Literal["M1", "M2", "M3"], Field(description="Milestone: M1, M2 or M3.")],
    files: Annotated[list[ProofFile], Field(description="Proof files to upload.")],
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Upload the proof and submit the milestone, or preview when ``confirm`` is false."""
    from sunrun_mcp import server

    try:
        parent = _text(parent_id, "parent_id")
        if proof not in ("M1", "M2", "M3"):
            raise InputValidationError("proof must be M1, M2 or M3.")
        entries = [ProofFile.model_validate(item) for item in files]
        doc_types = [
            _text(e.document_type, f"files[{i}].document_type", max_length=255)
            for i, e in enumerate(entries)
        ]
        loaded = await load_inline_files(
            [(e.file_path, e.file_name) for e in entries], allowed=DOCUMENT_TYPES
        )
        previews = [
            {"documentType": t, **f.preview()} for t, f in zip(doc_types, loaded, strict=True)
        ]
        if not confirm:
            body = {"parentId": parent, "proof": proof, "fileRequestList": previews}
            return _dry_run(
                "sunrun_milestone_submit",
                "POST",
                "/v2/attachments/multiDocumentUpload",
                body=body,
            )
        request = {
            "parentId": parent,
            "proof": proof,
            "fileRequestList": [
                {
                    "fileName": f.filename,
                    "documentType": t,
                    "contentType": f.content_type,
                    "fileContent": f.base64(),
                }
                for t, f in zip(doc_types, loaded, strict=True)
            ],
        }
        data = await server.client.upload_milestone_proof(request)
        return _upload_result(data, submitted=True, proof=proof, parentId=parent, files=previews)
    except Exception as exc:
        failure = exc if isinstance(exc, ToolError) else _failure(exc)
    raise failure from None


@partner_server.tool(
    name="photo_proof_upload",
    description=(
        "Upload photo proof to a Sunrun record's photo album "
        "(POST /v2/attachments/multiDocumentUpload/ with proof photoUpload). files are local "
        "JPEG or PNG paths with optional tags (up to 10 files, 4 MiB in total)."
    ),
    annotations=ANNOTATION_ADDITIVE,
    tags={"milestones", "photos", "write"},
)
async def photo_proof_upload(
    parent_id: Annotated[str, Field(description="Salesforce id of the record (album) to tag.")],
    files: Annotated[list[PhotoFile], Field(description="Photos to upload.")],
) -> dict[str, Any]:
    """Upload the photos and return Sunrun's reply."""
    from sunrun_mcp import server

    try:
        parent = _text(parent_id, "parent_id")
        entries = [PhotoFile.model_validate(item) for item in files]
        tags = [
            _optional_text(e.tags, f"files[{i}].tags", multiline=False)
            for i, e in enumerate(entries)
        ]
        loaded = await load_inline_files(
            [(e.file_path, e.file_name) for e in entries], allowed=PHOTO_TYPES
        )
        request = {
            "parentId": parent,
            "proof": "photoUpload",
            "fileRequestList": [
                _compact(
                    {
                        "fileName": f.filename,
                        "contentType": f.content_type,
                        "fileContent": f.base64(),
                        "tags": tag,
                    }
                )
                for tag, f in zip(tags, loaded, strict=True)
            ],
        }
        data = await server.client.upload_photo_proof(request)
        previews = [
            _compact({**f.preview(), "tags": tag}) for tag, f in zip(tags, loaded, strict=True)
        ]
        return _upload_result(data, uploaded=True, parentId=parent, files=previews)
    except Exception as exc:
        failure = exc if isinstance(exc, ToolError) else _failure(exc)
    raise failure from None


_REGISTER_FAILURES = {409: "duplicate_serial", 422: "invalid_serial", 400: "missing_parameter"}


@partner_server.tool(
    name="meter_gateway_register",
    description=(
        "Register meter and/or gateway serial numbers on a Sunrun project "
        "(POST /v2/register/{type}; type is meter or gateway). A serial already on another "
        "project fails as duplicate_serial (HTTP 409); an invalid serial or DIN as "
        "invalid_serial (HTTP 422). confirm=false (default) only checks and previews."
    ),
    annotations=ANNOTATION_ADDITIVE,
    tags={"register", "write"},
)
async def meter_gateway_register(
    type: Annotated[Literal["meter", "gateway"], Field(description="meter or gateway")],
    prospect_id: ProspectId,
    meters: Annotated[list[MeterEntry] | None, Field(description="Meters to register.")] = None,
    gateways: Annotated[
        list[GatewayEntry] | None, Field(description="Gateways to register.")
    ] = None,
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Register the serials, or preview the request when ``confirm`` is false."""
    from sunrun_mcp import server

    try:
        if type not in ("meter", "gateway"):
            raise InputValidationError("type must be meter or gateway.")
        prospect = _text(prospect_id, "prospect_id")
        meter_list = [
            _compact(
                {
                    "serialNumber": _text(m.serial_number, f"meters[{i}].serial_number"),
                    "meterType": _optional_text(m.meter_type, f"meters[{i}].meter_type"),
                    "ssiCode": _optional_text(m.ssi_code, f"meters[{i}].ssi_code"),
                }
            )
            for i, m in enumerate(MeterEntry.model_validate(item) for item in meters or [])
        ]
        gateway_list = [
            _compact(
                {
                    "din": _text(g.din, f"gateways[{i}].din"),
                    "manufacturer": _optional_text(g.manufacturer, f"gateways[{i}].manufacturer"),
                }
            )
            for i, g in enumerate(GatewayEntry.model_validate(item) for item in gateways or [])
        ]
        if not meter_list and not gateway_list:
            raise InputValidationError("Give at least one meter or gateway to register.")
        body = {
            "prospectId": prospect,
            "meterWrapperList": meter_list,
            "gatewayWrapperList": gateway_list,
        }
        if not confirm:
            return _dry_run(
                "sunrun_meter_gateway_register", "POST", f"/v2/register/{type}", body=body
            )
        data = _as_object(await server.client.register_meter_gateway(type, body), "result")
        status = data.get("Status")
        if isinstance(status, str) and status != "Success":
            message = _plain(str(data.get("Message") or status))
            raise tool_failure("register_rejected", message, status=status)
        return data
    except UpstreamRequestError as exc:
        code = exc.details.get("status")
        if code in _REGISTER_FAILURES:
            failure = tool_failure(
                _REGISTER_FAILURES[code],
                _plain(exc.message),
                status=code,
                code=exc.details.get("code"),
            )
        else:
            failure = _failure(exc)
    except Exception as exc:
        failure = exc if isinstance(exc, ToolError) else _failure(exc)
    raise failure from None


@partner_server.tool(
    name="workorder_note_create",
    description=(
        "Add a note to a Sunrun work order "
        "(POST /services/data/v66.0/sobjects/WF_Note__c on the Salesforce data API)."
    ),
    annotations=ANNOTATION_ADDITIVE,
    tags={"work_orders", "write"},
)
async def workorder_note_create(
    work_order_id: Annotated[str, Field(description="Salesforce id of the work order.")],
    comments: Annotated[str, Field(description="Note text (Comments__c).")],
    name: Annotated[str | None, Field(description="Optional note title (Name).")] = None,
    project_id: Annotated[
        str | None, Field(description="Optional Salesforce id of the project (Project__c).")
    ] = None,
    note_type: Annotated[str | None, Field(description="Optional note type (Type__c).")] = None,
) -> dict[str, Any]:
    """Create the note and return ``{id, success, errors}``."""
    from sunrun_mcp import server

    try:
        body = _compact(
            {
                "Name": _optional_text(name, "name"),
                "Comments__c": _text(
                    comments, "comments", max_length=MAX_TEXT_LENGTH, multiline=True
                ),
                "Project__c": _optional_text(project_id, "project_id"),
                "Work_Order__c": _text(work_order_id, "work_order_id"),
                "Type__c": _optional_text(note_type, "note_type"),
            }
        )
        data = _as_object(await server.client.create_workorder_note(body), "result")
        if data.get("success") is False:
            raise tool_failure(
                "note_rejected", "Sunrun did not create the note.", errors=data.get("errors")
            )
        return data
    except Exception as exc:
        failure = exc if isinstance(exc, ToolError) else _failure(exc)
    raise failure from None


# ---- workorder-ops: Salesforce flow actions -------------------------------------------

FLOW_PATH = "/services/data/v64.0/actions/custom/flow/"
FlowCall = Callable[[dict[str, Any]], Awaitable[Any]]


def _flow_result(flow: str, record_id: str, data: Any) -> dict[str, Any]:
    """Normalize a flow reply (the spec's ``submitQuoteResponse`` array) or raise.

    The call succeeded only when the first result has ``isSuccess: true`` and an
    ``outputValues.status`` that is missing or ``Success``. Any other status (for example
    "You can no longer submit quotes for this.") is a rejected call: ``flow_rejected``.
    """
    items = data if isinstance(data, list) else [data]
    first = items[0] if items and isinstance(items[0], dict) else {}
    output = first.get("outputValues")
    output = output if isinstance(output, dict) else {}
    status = output.get("status")
    errors = first.get("errors")
    if first.get("isSuccess") is True and status in (None, "Success"):
        return {
            "flow": flow,
            "recordId": record_id,
            "isSuccess": True,
            "status": status,
            "outputValues": output,
            "results": items,
        }
    if isinstance(status, str) and status.strip():
        message = status.strip()
    elif errors:
        message = str(errors)
    else:
        message = "Sunrun did not run the flow."
    raise tool_failure(
        "flow_rejected",
        message,
        flow=flow,
        recordId=record_id,
        isSuccess=first.get("isSuccess"),
        errors=errors,
    )


async def _run_flow(
    tool: str,
    flow: str,
    call: Callable[[Any], FlowCall],
    inputs: Callable[[], dict[str, Any]],
    confirm: bool | None,
) -> dict[str, Any]:
    """Build the flow inputs, preview them (``confirm=False``) or run the flow."""
    from sunrun_mcp import server

    try:
        built = _compact(inputs())
        if confirm is False:
            return _dry_run(tool, "POST", FLOW_PATH + flow, body={"inputs": [built]})
        data = finite_or_none(await call(server.client)(built))
        return _flow_result(flow, built["recordId"], data)
    except Exception as exc:
        failure = exc if isinstance(exc, ToolError) else _failure(exc)
    raise failure from None


@partner_server.tool(
    name="quote_submit",
    description=(
        "Submit a quote on a Sunrun partner record (SubmitQuoteAPI flow, "
        "POST /services/data/v64.0/actions/custom/flow/SubmitQuoteAPI). Only the fields you "
        "pass are sent. confirm=false (default) only checks and previews."
    ),
    annotations=ANNOTATION_DESTRUCTIVE,
    tags={"work_orders", "quotes", "write"},
)
async def quote_submit(
    record_id: RecordId,
    quote_amount: OptionalNumber = None,
    estimated_duration: Annotated[int | None, Field(description="Estimated duration.")] = None,
    estimated_start_date: OptionalDate = None,
    description: OptionalText = None,
    estimated_weeks_till_completion: OptionalNumber = None,
    first_available_start_date: OptionalDate = None,
    full_scope_price_breakdown: OptionalText = None,
    full_scope_discounted_price_per_watt: OptionalNumber = None,
    potential_start_quarter_year: OptionalText = None,
    response_price: OptionalNumber = None,
    entire_home_quote_amount: OptionalNumber = None,
    entire_home_roofing_area: OptionalNumber = None,
    multi_square_quote_amount: OptionalNumber = None,
    multi_square_roofing_area: OptionalNumber = None,
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Submit the quote, or preview the flow inputs when ``confirm`` is false."""
    return await _run_flow(
        "sunrun_quote_submit",
        "SubmitQuoteAPI",
        lambda c: c.flow_submit_quote,
        lambda: {
            "recordId": _text(record_id, "record_id"),
            "quoteAmount": _number(quote_amount, "quote_amount"),
            "estimatedDuration": _number(estimated_duration, "estimated_duration"),
            "estimatedStartDate": _date(estimated_start_date, "estimated_start_date"),
            "description": _optional_text(description, "description", multiline=True),
            "estimatedWeeksTillCompletion": _number(
                estimated_weeks_till_completion, "estimated_weeks_till_completion"
            ),
            "firstAvailableStartDate": _date(
                first_available_start_date, "first_available_start_date"
            ),
            "fullScopePriceBreakdown": _optional_text(
                full_scope_price_breakdown, "full_scope_price_breakdown", multiline=True
            ),
            "fullScopeDiscountedPricePerWatt": _number(
                full_scope_discounted_price_per_watt, "full_scope_discounted_price_per_watt"
            ),
            "potentialStartQuarterYear": _optional_text(
                potential_start_quarter_year, "potential_start_quarter_year"
            ),
            "responsePrice": _number(response_price, "response_price"),
            "entireHomeQuoteAmount": _number(entire_home_quote_amount, "entire_home_quote_amount"),
            "entireHomeRoofingArea": _number(entire_home_roofing_area, "entire_home_roofing_area"),
            "multiSquareQuoteAmount": _number(
                multi_square_quote_amount, "multi_square_quote_amount"
            ),
            "multiSquareRoofingArea": _number(
                multi_square_roofing_area, "multi_square_roofing_area"
            ),
        },
        confirm,
    )


@partner_server.tool(
    name="quote_decline",
    description=(
        "Decline a quote on a Sunrun partner record (DeclineQuoteAPI flow). "
        "confirm=false (default) only checks and previews."
    ),
    annotations=ANNOTATION_DESTRUCTIVE,
    tags={"work_orders", "quotes", "write"},
)
async def quote_decline(
    record_id: RecordId,
    decline_comment: Annotated[str | None, Field(description="Why the quote is declined.")] = None,
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Decline the quote, or preview the flow inputs when ``confirm`` is false."""
    return await _run_flow(
        "sunrun_quote_decline",
        "DeclineQuoteAPI",
        lambda c: c.flow_decline_quote,
        lambda: {
            "recordId": _text(record_id, "record_id"),
            "declineComment": _optional_text(decline_comment, "decline_comment", multiline=True),
        },
        confirm,
    )


@partner_server.tool(
    name="workorder_accept",
    description=(
        "Accept a Sunrun work order (AcceptWorkOrderAPI flow). "
        "confirm=false (default) only checks and previews."
    ),
    annotations=ANNOTATION_DESTRUCTIVE,
    tags={"work_orders", "write"},
)
async def workorder_accept(
    record_id: RecordId,
    estimated_duration: OptionalNumber = None,
    estimated_start_date_of_work: OptionalDate = None,
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Accept the work order, or preview the flow inputs when ``confirm`` is false."""
    return await _run_flow(
        "sunrun_workorder_accept",
        "AcceptWorkOrderAPI",
        lambda c: c.flow_accept_work_order,
        lambda: {
            "recordId": _text(record_id, "record_id"),
            "estimatedDuration": _number(estimated_duration, "estimated_duration"),
            "estimatedStartDateOfWork": _date(
                estimated_start_date_of_work, "estimated_start_date_of_work"
            ),
        },
        confirm,
    )


@partner_server.tool(
    name="workorder_decline",
    description=(
        "Decline a Sunrun work order (DeclineWorkOrderAPI flow). "
        "confirm=false (default) only checks and previews."
    ),
    annotations=ANNOTATION_DESTRUCTIVE,
    tags={"work_orders", "write"},
)
async def workorder_decline(
    record_id: RecordId,
    submission_notes: Annotated[
        str | None, Field(description="Why the work order is declined.")
    ] = None,
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Decline the work order, or preview the flow inputs when ``confirm`` is false."""
    return await _run_flow(
        "sunrun_workorder_decline",
        "DeclineWorkOrderAPI",
        lambda c: c.flow_decline_work_order,
        lambda: {
            "recordId": _text(record_id, "record_id"),
            "submissionNotes": _optional_text(submission_notes, "submission_notes", multiline=True),
        },
        confirm,
    )


@partner_server.tool(
    name="workorder_schedule",
    description="Schedule a Sunrun work order (ScheduleWorkOrderAPI flow).",
    annotations=ANNOTATION_DESTRUCTIVE,
    tags={"work_orders", "write"},
)
async def workorder_schedule(
    record_id: RecordId,
    scheduled_start_date: OptionalDate = None,
    scheduled_end_date: OptionalDate = None,
    reinstall_building_permit_number: OptionalText = None,
    reinstall_electrical_permit_number: OptionalText = None,
    removal_permit_number: OptionalText = None,
    sold_product_type: OptionalText = None,
) -> dict[str, Any]:
    """Schedule the work order and return the normalized flow result."""
    return await _run_flow(
        "sunrun_workorder_schedule",
        "ScheduleWorkOrderAPI",
        lambda c: c.flow_schedule_work_order,
        lambda: {
            "recordId": _text(record_id, "record_id"),
            "reinstallBuildingPermitNumber": _optional_text(
                reinstall_building_permit_number, "reinstall_building_permit_number"
            ),
            "reinstallElectricalPermitNumber": _optional_text(
                reinstall_electrical_permit_number, "reinstall_electrical_permit_number"
            ),
            "removalPermitNumber": _optional_text(removal_permit_number, "removal_permit_number"),
            "scheduledEndDate": _date(scheduled_end_date, "scheduled_end_date"),
            "scheduledStartDate": _date(scheduled_start_date, "scheduled_start_date"),
            "soldProductType": _optional_text(sold_product_type, "sold_product_type"),
        },
        None,
    )


@partner_server.tool(
    name="workorder_reschedule",
    description="Reschedule a Sunrun work order (RescheduleWorkOrderAPI flow).",
    annotations=ANNOTATION_DESTRUCTIVE,
    tags={"work_orders", "write"},
)
async def workorder_reschedule(
    record_id: RecordId,
    scheduled_start_date: OptionalDate = None,
    scheduled_end_date: OptionalDate = None,
    reschedule_reason: OptionalText = None,
) -> dict[str, Any]:
    """Reschedule the work order and return the normalized flow result."""
    return await _run_flow(
        "sunrun_workorder_reschedule",
        "RescheduleWorkOrderAPI",
        lambda c: c.flow_reschedule_work_order,
        lambda: {
            "recordId": _text(record_id, "record_id"),
            "rescheduleReason": _optional_text(
                reschedule_reason, "reschedule_reason", multiline=True
            ),
            "scheduledEndDate": _date(scheduled_end_date, "scheduled_end_date"),
            "scheduledStartDate": _date(scheduled_start_date, "scheduled_start_date"),
        },
        None,
    )


@partner_server.tool(
    name="workorder_submit",
    description=(
        "Submit a completed Sunrun work order with its invoice (SubmitWorkOrderAPI flow). "
        "confirm=false (default) only checks and previews."
    ),
    annotations=ANNOTATION_DESTRUCTIVE,
    tags={"work_orders", "write"},
)
async def workorder_submit(
    record_id: RecordId,
    any_inventory_activity: Annotated[
        bool | None, Field(description="Whether any inventory was used.")
    ] = None,
    customer_quote_amount: OptionalNumber = None,
    start_date_time: OptionalDateTime = None,
    end_date_time: OptionalDateTime = None,
    invoice_amount: OptionalNumber = None,
    invoice_number: OptionalText = None,
    product_serial_number: OptionalText = None,
    re_roof_completion_date: OptionalDate = None,
    sub_k_name: OptionalText = None,
    submission_notes: OptionalText = None,
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Submit the work order, or preview the flow inputs when ``confirm`` is false."""
    return await _run_flow(
        "sunrun_workorder_submit",
        "SubmitWorkOrderAPI",
        lambda c: c.flow_submit_work_order,
        lambda: {
            "recordId": _text(record_id, "record_id"),
            "anyInventoryActivity": _flag(any_inventory_activity, "any_inventory_activity"),
            "customerQuoteAmount": _number(customer_quote_amount, "customer_quote_amount"),
            "endDateTime": _datetime(end_date_time, "end_date_time"),
            "invoiceAmount": _number(invoice_amount, "invoice_amount"),
            "invoiceNumber": _optional_text(invoice_number, "invoice_number"),
            "productSerialNumber": _optional_text(product_serial_number, "product_serial_number"),
            "reRoofCompletionDate": _date(re_roof_completion_date, "re_roof_completion_date"),
            "startDateTime": _datetime(start_date_time, "start_date_time"),
            "subKName": _optional_text(sub_k_name, "sub_k_name"),
            "submissionNotes": _optional_text(submission_notes, "submission_notes", multiline=True),
        },
        confirm,
    )


@partner_server.tool(
    name="workorder_hic_schedule",
    description=(
        "Move a Sunrun work order from HIC Sold, Pending Scheduling to scheduling "
        "(HICSoldPendingSchedulingWorkOrderAPI flow)."
    ),
    annotations=ANNOTATION_DESTRUCTIVE,
    tags={"work_orders", "write"},
)
async def workorder_hic_schedule(record_id: RecordId) -> dict[str, Any]:
    """Run the HIC scheduling flow and return the normalized flow result."""
    return await _run_flow(
        "sunrun_workorder_hic_schedule",
        "HICSoldPendingSchedulingWorkOrderAPI",
        lambda c: c.flow_hic_schedule_work_order,
        lambda: {"recordId": _text(record_id, "record_id")},
        None,
    )


@partner_server.tool(
    name="workorder_redesign",
    description=(
        "Request a redesign on a Sunrun work order (RedesignWorkOrderAPI flow). "
        "confirm=false (default) only checks and previews."
    ),
    annotations=ANNOTATION_DESTRUCTIVE,
    tags={"work_orders", "write"},
)
async def workorder_redesign(
    record_id: RecordId,
    redesign_notes: Annotated[str | None, Field(description="What needs redesign.")] = None,
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Request the redesign, or preview the flow inputs when ``confirm`` is false."""
    return await _run_flow(
        "sunrun_workorder_redesign",
        "RedesignWorkOrderAPI",
        lambda c: c.flow_redesign_work_order,
        lambda: {
            "recordId": _text(record_id, "record_id"),
            "redesignNotes": _optional_text(redesign_notes, "redesign_notes", multiline=True),
        },
        confirm,
    )


# ---- full only: webhook registration --------------------------------------------------


def _webhook_url(value: object) -> str:
    """Return a public ``https://`` URL for Sunrun to call, or raise."""
    text = _text(value, "url", max_length=2048)
    if urllib.parse.urlsplit(text).scheme.lower() != "https":
        raise InputValidationError("url must be an https:// URL.")
    if any(char.isspace() for char in text):
        raise InputValidationError("url must not contain whitespace.")
    try:
        return validate_outbound_url(text)
    except SSRFValidationError as exc:
        raise InputValidationError(f"url is not a public HTTPS URL: {exc}") from None


@partner_server.tool(
    name="webhook_register",
    description=(
        "Register the HTTPS URL where Sunrun sends webhook notifications "
        "(POST /v3/webhooks/registration). A partner has one webhook per environment, so this "
        "replaces any registered URL. The URL must be public https (no private, loopback or "
        "metadata hosts). Needs the webhook credentials. confirm=false (default) only previews."
    ),
    annotations=ANNOTATION_OVERWRITE,
    tags={"webhooks", "write"},
)
async def webhook_register(
    url: Annotated[str, Field(description="Public https:// URL that receives Sunrun events.")],
    confirm: Confirm = False,
) -> dict[str, Any]:
    """Register the webhook URL, or preview the request when ``confirm`` is false."""
    from sunrun_mcp import server

    try:
        target = _webhook_url(url)
        if not confirm:
            return _dry_run(
                "sunrun_webhook_register",
                "POST",
                "/v3/webhooks/registration",
                body={"url": target},
            )
        data = _as_object(await server.client.register_webhook(target), "result")
        return _masked_registration(data)
    except Exception as exc:
        failure = _failure(exc)
    raise failure from None


@partner_server.tool(
    name="webhook_test",
    description=(
        "Ask Sunrun to send a SunrunTest event to the registered webhook and report the "
        "delivery (POST /v3/webhooks/registration/test). Needs the webhook credentials."
    ),
    annotations=ANNOTATION_ADDITIVE,
    tags={"webhooks", "write"},
)
async def webhook_test() -> dict[str, Any]:
    """Send the test event and return Sunrun's delivery report."""
    from sunrun_mcp import server

    try:
        data = _as_object(await server.client.send_webhook_test(), "result")
        return _masked_registration(data)
    except Exception as exc:
        failure = _failure(exc)
    raise failure from None
