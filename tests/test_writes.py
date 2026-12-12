"""Phase 3 write tools: confirm gates, read-only refusal, uploads, flows and webhooks."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from scripts.check_tool_contract import CONFIRM_TOOLS, DEFAULT_TOOLS, EXPECTED_TOOLS
from sunrun_mcp import server, uploads
from sunrun_mcp.client import SunrunClient
from sunrun_mcp.config import settings
from sunrun_mcp.errors import InputValidationError, SafetyViolationError, SunrunError
from tests.conftest import DATA_ROOT, FakeSunrun

APEX = "/services/apexrest"
PDF = b"%PDF-1.7\n" + b"proof body " * 40
PNG = b"\x89PNG\r\n\x1a\n" + b"png body " * 40
JPEG = b"\xff\xd8\xff\xe0" + b"jpeg body " * 40
TIFF = b"MM\x00*" + b"tiff body " * 40
S3_URL = (
    "https://sunrun-docs.s3.amazonaws.com/uploads/plan_set.pdf?AWSAccessKeyId=AKIAFAKEKEY0001"
    "&Expires=1893456000&Signature=fakeS3signature%2Babc%3D"
)
WRITE_TOOLS = sorted(set(EXPECTED_TOOLS) - DEFAULT_TOOLS)

Call = Callable[[], Awaitable[Any]]


def _file(tmp_path: Path, name: str, data: bytes) -> str:
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def _md5(data: bytes) -> str:
    return base64.b64encode(hashlib.md5(data, usedforsecurity=False).digest()).decode()


def _json(request: httpx.Request) -> Any:
    return json.loads(request.content)


def _respond(status: int, body: Any) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(status, json=body)


async def _error(call: Call) -> dict[str, Any]:
    """Run a tool call that must fail with a structured tool_failure; return its error."""
    with pytest.raises(ToolError) as exc_info:
        await call()
    payload: dict[str, Any] = json.loads(str(exc_info.value))["error"]
    return payload


def _writes(fake: FakeSunrun) -> list[httpx.Request]:
    """Every recorded request except the login and token exchanges."""
    return [
        r
        for r in fake.requests
        if not r.url.path.endswith("/v2/login") and r.url.path != "/auth/oauth2/token"
    ]


# ── Catalog, read-only refusal and confirm gates ──────────────────────────────────


def test_twenty_writes_and_twelve_confirm_gates() -> None:
    assert len(WRITE_TOOLS) == 20
    assert len(CONFIRM_TOOLS) == 12
    assert CONFIRM_TOOLS < set(WRITE_TOOLS)
    assert all(not EXPECTED_TOOLS[name]["read_only"] for name in WRITE_TOOLS)


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["full", "sales-ops", "project-ops", "workorder-ops"])
async def test_readonly_default_hides_every_write(profile: str) -> None:
    """With SUNRUN_READONLY=1 (the default) every profile lists only the 10 read tools."""
    assert settings.READONLY is True
    names = {tool.name for tool in await server.create_server(profile=profile).list_tools()}
    assert names == DEFAULT_TOOLS


@pytest.mark.asyncio
@pytest.mark.parametrize("name", WRITE_TOOLS)
async def test_readonly_refuses_every_write_tool(name: str, fake_sunrun: FakeSunrun) -> None:
    """Each write, credit check included, is refused under SUNRUN_READONLY=1, sending nothing."""
    assert settings.READONLY is True
    app = server.create_server(profile="full")
    with pytest.raises(SafetyViolationError, match=name):
        await app.call_tool(name, {})
    async with Client(app) as client:
        result = await client.call_tool(name, {}, raise_on_error=False)
    assert result.is_error
    assert "read-only mode" in str(result.content)
    assert fake_sunrun.requests == []


@pytest.mark.asyncio
async def test_read_only_profile_refuses_writes_even_with_readonly_off(
    monkeypatch: pytest.MonkeyPatch, fake_sunrun: FakeSunrun
) -> None:
    monkeypatch.setattr(settings, "READONLY", False)
    app = server.create_server(profile="read-only")
    with pytest.raises(SafetyViolationError, match="sunrun_credit_check_request"):
        await app.call_tool("sunrun_credit_check_request", {})
    assert fake_sunrun.requests == []


@pytest.mark.asyncio
async def test_writes_over_the_wire_default_to_dry_run(
    monkeypatch: pytest.MonkeyPatch, fake_sunrun: FakeSunrun, tmp_path: Path
) -> None:
    """Over MCP, a confirm-gated tool called without confirm previews and sends nothing."""
    monkeypatch.setattr(settings, "READONLY", False)
    proof = _file(tmp_path, "m1.pdf", PDF)
    async with Client(server.create_server(profile="full")) as client:
        submitted = await client.call_tool("sunrun_proposal_submit", {"proposal_name": "P:001"})
        milestone = await client.call_tool(
            "sunrun_milestone_submit",
            {
                "parent_id": "a1B000000000001",
                "proof": "M1",
                "files": [{"file_path": proof, "document_type": "Install Photos"}],
            },
        )
        register = await client.call_tool(
            "sunrun_meter_gateway_register",
            {"type": "meter", "prospect_id": 1001, "meters": [{"serial_number": "S-1"}]},
        )
        bad = await client.call_tool(
            "sunrun_milestone_submit",
            {"parent_id": "a1", "proof": "M9", "files": []},
            raise_on_error=False,
        )
    for result in (submitted, milestone, register):
        assert result.structured_content is not None
        assert result.structured_content["dryRun"] is True
        assert result.structured_content["sent"] is False
    assert bad.is_error
    assert fake_sunrun.requests == []
    assert base64.b64encode(PDF).decode() not in str(milestone.structured_content)


# ── Input checks ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call", "fragment"),
    [
        (lambda: server.lead_create("", "L", "e@example.com", "555"), "must not be empty"),
        (lambda: server.lead_create("A" * 81, "L", "e", "5"), "at most 80"),
        (lambda: server.lead_create("A\x01", "L", "e", "5"), "control characters"),
        (lambda: server.lead_create(None, "L", "e", "5"), "must be a string"),
        (lambda: server.lead_create(True, "L", "e", "5"), "must be a string"),
        (lambda: server.lead_create("A", "L", "e", "5", fields=[1]), "must be an object"),
        (lambda: server.lead_create("A", "L", "e", "5", {"bad key": 1}), "field names"),
        (lambda: server.lead_create("A", "L", "e", "5", {"customerEmail": "x"}), "own argument"),
        (lambda: server.lead_create("A", "L", "e", "5", {"x": math.nan}), "finite number"),
        (lambda: server.lead_update(1001, {}), "at least one field"),
        (lambda: server.lead_update(1001, {"prospectId": 2}), "own argument"),
        (lambda: server.lead_update("../1", {"leadStatus": "x"}), "must not contain /"),
        (lambda: server.proposal_submit(" "), "must not be empty"),
        (lambda: server.credit_check_request(1, "003", "phone", confirm=True), "email or"),
        (lambda: server.quote_submit("r", quote_amount=math.inf), "finite number"),
        (lambda: server.quote_submit("r", quote_amount=True), "finite number"),
        (lambda: server.quote_submit("r", estimated_start_date="2026-13-01"), "YYYY-MM-DD"),
        (lambda: server.quote_submit("r", estimated_start_date="20260101"), "YYYY-MM-DD"),
        (lambda: server.workorder_submit("r", start_date_time="2026-01-31"), "ISO 8601"),
        (lambda: server.workorder_submit("r", end_date_time="2026-01-31Tnope"), "ISO 8601"),
        (lambda: server.workorder_submit("r", any_inventory_activity="yes"), "true or false"),
        (lambda: server.workorder_note_create("w", "c", name="n\x00"), "control characters"),
        (lambda: server.meter_gateway_register("solar", 1, confirm=True), "meter or gateway"),
        (lambda: server.meter_gateway_register("meter", 1), "at least one meter"),
        (lambda: server.milestone_submit("a1", "M4", []), "M1, M2 or M3"),
        (lambda: server.webhook_register("http://partner.example.com/hook"), "https://"),
        (lambda: server.webhook_register("https://127.0.0.1/hook"), "public HTTPS URL"),
        (lambda: server.webhook_register("https://partner.example.com/a b"), "whitespace"),
    ],
)
async def test_invalid_arguments_are_invalid_request(
    call: Call, fragment: str, fake_sunrun: FakeSunrun
) -> None:
    error = await _error(call)
    assert error["type"] == "invalid_request"
    assert fragment in error["message"]
    assert fake_sunrun.requests == []


@pytest.mark.asyncio
async def test_client_write_guards_reject_bad_kinds() -> None:
    client = SunrunClient(username="u", password="p")
    with pytest.raises(InputValidationError, match="meter or gateway"):
        await client.register_meter_gateway("solar", {})
    with pytest.raises(InputValidationError, match="email or inPerson"):
        await client.request_credit_check(1, "003", "phone")


# ── sales-ops ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_lead_create_posts_the_lead_schema(fake_sunrun: FakeSunrun) -> None:
    fake_sunrun.routes[("POST", f"{APEX}/v2/leads")] = _respond(200, {"prospectId": "1002"})
    result = await server.lead_create(
        " Ada ", "Lovelace", "ada@example.com", "555-010-0000", fields={"leadSource": "Web"}
    )
    assert result == {"prospectId": "1002"}
    (request,) = fake_sunrun.calls(f"{APEX}/v2/leads")
    assert request.method == "POST"
    assert _json(request) == {
        "leadSource": "Web",
        "customerFirstName": "Ada",
        "customerLastName": "Lovelace",
        "customerEmail": "ada@example.com",
        "customerPrimaryPhone": "555-010-0000",
    }
    assert request.headers["authorization"].startswith("Bearer ")


@pytest.mark.asyncio
async def test_lead_update_patches_by_prospect_id(fake_sunrun: FakeSunrun) -> None:
    fake_sunrun.routes[("PATCH", f"{APEX}/v2/leads/1001")] = _respond(200, {"prospectId": 1001})
    assert await server.lead_update(1001, {"leadStatus": "Working"}) == {"prospectId": 1001}
    (request,) = fake_sunrun.calls(f"{APEX}/v2/leads/1001")
    assert request.method == "PATCH"
    assert _json(request) == {"leadStatus": "Working"}


@pytest.mark.asyncio
async def test_proposal_submit_dry_run_then_confirm(fake_sunrun: FakeSunrun) -> None:
    preview = await server.proposal_submit("PKK3DZZZ7VC9:001-D")
    assert preview["dryRun"] is True
    assert preview["request"] == {
        "method": "PATCH",
        "path": "/v2/modifyProposal",
        "body": {"action": "Submit", "proposalName": "PKK3DZZZ7VC9:001-D"},
    }
    assert fake_sunrun.requests == []
    fake_sunrun.routes[("PATCH", f"{APEX}/v2/modifyProposal")] = _respond(
        200, {"message": "This proposal has been submitted successfully", "errorCode": "Success"}
    )
    result = await server.proposal_submit("PKK3DZZZ7VC9:001-D", confirm=True)
    assert result["errorCode"] == "Success"
    (request,) = fake_sunrun.calls(f"{APEX}/v2/modifyProposal")
    assert _json(request) == {"action": "Submit", "proposalName": "PKK3DZZZ7VC9:001-D"}


@pytest.mark.asyncio
async def test_proposal_submit_not_found_is_an_upstream_error(fake_sunrun: FakeSunrun) -> None:
    fake_sunrun.routes[("PATCH", f"{APEX}/v2/modifyProposal")] = _respond(
        404,
        {
            "message": "Proposal with specified proposal name is not found",
            "errorCode": "RECORD_NOT_FOUND",
        },
    )
    with pytest.raises(ToolError, match="HTTP 404 RECORD_NOT_FOUND"):
        await server.proposal_submit("P-9", confirm=True)


@pytest.mark.asyncio
async def test_credit_check_dry_run_then_single_request(fake_sunrun: FakeSunrun) -> None:
    preview = await server.credit_check_request(1001, "003000000000000AAA", "inPerson")
    assert preview["request"]["params"] == {
        "prospectId": "1001",
        "contactId": "003000000000000AAA",
        "action": "inPerson",
    }
    assert fake_sunrun.requests == []
    link = "https://credit.example.com/apply?token=abc123secret"
    fake_sunrun.routes[("GET", f"{APEX}/v2/creditCheck")] = _respond(
        200, {"url": link, "contactId": "003000000000000AAA", "message": "ok"}
    )
    result = await server.credit_check_request(1001, "003000000000000AAA", "inPerson", confirm=True)
    assert result["url"] == link
    (request,) = fake_sunrun.calls(f"{APEX}/v2/creditCheck")
    assert dict(request.url.params) == {
        "prospectId": "1001",
        "contactId": "003000000000000AAA",
        "action": "inPerson",
    }


@pytest.mark.asyncio
async def test_credit_check_is_never_retried(fake_sunrun: FakeSunrun) -> None:
    """GET /v2/creditCheck has side effects: a 5xx is not retried like other GETs."""
    fake_sunrun.routes[("GET", f"{APEX}/v2/creditCheck")] = _respond(
        500, {"message": "Internal error", "errorCode": "INTERNAL_SERVER_ERROR"}
    )
    with pytest.raises(ToolError, match="HTTP 500 INTERNAL_SERVER_ERROR"):
        await server.credit_check_request(1001, "003", "email", confirm=True)
    assert len(fake_sunrun.calls(f"{APEX}/v2/creditCheck")) == 1


# ── Composite proposal document attach ───────────────────────────────────────────

UPLOAD_URL_PATH = f"{APEX}/v2/proposals/P-001/attachments/documentUploadUrl"
METADATA_PATH = f"{APEX}/v2/proposals/P-001/attachments"


def _attach_routes(fake: FakeSunrun, url: Any = S3_URL, s3_status: int = 200) -> None:
    fake.routes[("POST", UPLOAD_URL_PATH)] = _respond(200, [{"url": url, "contentMd5": "x"}])
    fake.routes[("PUT", "/uploads/plan_set.pdf")] = lambda request: httpx.Response(
        s3_status,
        text=(
            "<Error><Code>AccessDenied</Code><SignatureProvided>fakeS3signature"
            "</SignatureProvided></Error>"
        ),
    )
    fake.routes[("POST", METADATA_PATH)] = _respond(
        200, [{"documentType": "Utility Bill", "documentName": "bill.pdf"}]
    )


@pytest.mark.asyncio
async def test_attach_dry_run_checks_the_file_and_sends_nothing(
    fake_sunrun: FakeSunrun, tmp_path: Path
) -> None:
    path = _file(tmp_path, "bill.pdf", PDF)
    preview = await server.proposal_document_attach("P-001", "Utility Bill", path)
    assert preview["dryRun"] is True
    assert preview["file"] == {
        "fileName": "bill.pdf",
        "contentType": "application/pdf",
        "size": len(PDF),
        "contentMd5": _md5(PDF),
    }
    assert [step["step"] for step in preview["steps"]] == ["upload_url", "s3_upload", "metadata"]
    assert preview["steps"][0]["path"] == "/v2/proposals/P-001/attachments/documentUploadUrl"
    assert preview["steps"][1]["sunrunAuthorization"] is False
    assert fake_sunrun.requests == []


@pytest.mark.asyncio
async def test_attach_runs_three_steps_without_auth_on_the_s3_put(
    fake_sunrun: FakeSunrun, tmp_path: Path
) -> None:
    _attach_routes(fake_sunrun)
    path = _file(tmp_path, "bill.pdf", PDF)
    result = await server.proposal_document_attach(
        "P-001", "Utility Bill", path, file_name="Bill Jan.pdf", confirm=True
    )
    assert result["attached"] is True
    assert result["completedSteps"] == ["upload_url", "s3_upload", "metadata"]
    assert result["documentNameOnFileServer"] == "uploads/plan_set.pdf"
    (grant,) = fake_sunrun.calls(UPLOAD_URL_PATH)
    assert _json(grant) == [
        {
            "contentMd5": _md5(PDF),
            "contentType": "application/pdf",
            "documentType": "Utility Bill",
            "filename": "Bill Jan.pdf",
        }
    ]
    (put,) = fake_sunrun.calls("/uploads/plan_set.pdf")
    assert put.method == "PUT"
    assert put.url.host == "sunrun-docs.s3.amazonaws.com"
    assert "authorization" not in put.headers
    assert put.headers["content-md5"] == _md5(PDF)
    assert put.headers["content-type"] == "application/pdf"
    assert put.content == PDF
    (meta,) = fake_sunrun.calls(METADATA_PATH)
    assert _json(meta) == [
        {
            "documentType": "Utility Bill",
            "documentNameOnFileServer": "uploads/plan_set.pdf",
            "documentName": "Bill Jan.pdf",
        }
    ]
    assert "Signature" not in json.dumps(result)


@pytest.mark.asyncio
async def test_attach_accepts_object_replies_and_a_bare_url(
    fake_sunrun: FakeSunrun, tmp_path: Path
) -> None:
    """A single object (not a list) from either step, and a URL with no path, still work."""
    fake_sunrun.routes[("POST", UPLOAD_URL_PATH)] = _respond(
        200, {"url": "https://bucket.s3.amazonaws.com?X-Amz-Signature=abc"}
    )
    fake_sunrun.routes[("PUT", "/")] = _respond(200, {})
    fake_sunrun.routes[("POST", METADATA_PATH)] = _respond(200, {"documentName": "a.png"})
    path = _file(tmp_path, "a.png", PNG)
    result = await server.proposal_document_attach("P-001", "Photo", path, confirm=True)
    assert result["documentNameOnFileServer"] == "a.png"
    assert result["attachments"] == [{"documentName": "a.png"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setup", "step", "done", "fragment"),
    [
        (
            lambda f: f.routes.__setitem__(
                ("POST", UPLOAD_URL_PATH), _respond(400, {"message": "bad md5"})
            ),
            "upload_url",
            [],
            "HTTP 400: bad md5",
        ),
        (
            lambda f: f.routes.__setitem__(("POST", UPLOAD_URL_PATH), _respond(200, [{}])),
            "upload_url",
            [],
            "no upload URL",
        ),
        (lambda f: _attach_routes(f, s3_status=403), "s3_upload", ["upload_url"], "AccessDenied"),
        (
            lambda f: _attach_routes(f, url="https://169.254.169.254/latest?Signature=x"),
            "s3_upload",
            ["upload_url"],
            "unsafe upload URL",
        ),
        (
            lambda f: (
                _attach_routes(f),
                f.routes.__setitem__(("POST", METADATA_PATH), _respond(500, {"message": "down"})),
            ),
            "metadata",
            ["upload_url", "s3_upload"],
            "not attached",
        ),
    ],
    ids=["grant-error", "grant-empty", "s3-denied", "s3-unsafe", "metadata-error"],
)
async def test_attach_partial_failure_names_the_step(
    fake_sunrun: FakeSunrun,
    tmp_path: Path,
    setup: Callable[[FakeSunrun], Any],
    step: str,
    done: list[str],
    fragment: str,
) -> None:
    setup(fake_sunrun)
    path = _file(tmp_path, "bill.pdf", PDF)
    error = await _error(
        lambda: server.proposal_document_attach("P-001", "Utility Bill", path, confirm=True)
    )
    assert error["type"] == "attach_failed"
    assert error["failedStep"] == step
    assert error["completedSteps"] == done
    assert fragment in error["message"]
    assert error["file"]["contentMd5"] == _md5(PDF)
    text = json.dumps(error)
    assert "fakeS3signature" not in text
    assert "AKIAFAKEKEY0001" not in text
    assert base64.b64encode(PDF).decode() not in text


@pytest.mark.asyncio
async def test_attach_bad_file_is_invalid_before_any_request(
    fake_sunrun: FakeSunrun, tmp_path: Path
) -> None:
    for args in (
        ("P-001", "Utility Bill", str(tmp_path / "missing.pdf")),
        ("P-001", " ", _file(tmp_path, "bill.pdf", PDF)),
    ):
        error = await _error(lambda a=args: server.proposal_document_attach(*a, confirm=True))
        assert error["type"] == "invalid_request"
    assert fake_sunrun.requests == []


@pytest.mark.asyncio
async def test_presigned_put_guards(fake_sunrun: FakeSunrun) -> None:
    """No URL, an allowlist miss, and an S3 error without a <Code> all fail cleanly."""
    client = server.client
    with pytest.raises(SunrunError, match="no upload URL"):
        await client.upload_to_presigned_url(None, b"x", "application/pdf", "m")
    for status, expected in (
        (400, "HTTP 400: S3 upload rejected."),
        (500, "HTTP 500: S3 upload failed."),
    ):
        fake_sunrun.routes[("PUT", "/k")] = lambda request, s=status: httpx.Response(
            s, text="<Error><SignatureProvided>sig</SignatureProvided></Error>"
        )
        with pytest.raises(SunrunError) as exc_info:
            await client.upload_to_presigned_url(
                "https://b.s3.amazonaws.com/k?X-Amz-Signature=sig", b"x", "application/pdf", "m"
            )
        assert str(exc_info.value) == expected
    client.allowed_hosts = "sunrun--uat.sandbox.my.salesforce.com"
    try:
        with pytest.raises(SunrunError, match="not in the outbound host allowlist"):
            await client.upload_to_presigned_url(
                "https://b.s3.amazonaws.com/k", b"x", "application/pdf", "m"
            )
    finally:
        client.allowed_hosts = ""


# ── project-ops ────────────────────────────────────────────────────────────────

MULTI = f"{APEX}/v2/attachments/multiDocumentUpload"


@pytest.mark.asyncio
async def test_milestone_dry_run_then_inline_upload(
    fake_sunrun: FakeSunrun, tmp_path: Path
) -> None:
    pdf = _file(tmp_path, "permit.pdf", PDF)
    tiff = _file(tmp_path, "site.tiff", TIFF)
    files = [
        {"file_path": pdf, "document_type": "Permit"},
        {"file_path": tiff, "document_type": "Site Photo", "file_name": "Site.tif"},
    ]
    preview = await server.milestone_submit("a0X1", "M2", files)
    body = preview["request"]["body"]
    assert body["fileRequestList"][1] == {
        "documentType": "Site Photo",
        "fileName": "Site.tif",
        "contentType": "image/tiff",
        "size": len(TIFF),
        "contentMd5": _md5(TIFF),
    }
    assert "fileContent" not in json.dumps(preview)
    assert fake_sunrun.requests == []
    fake_sunrun.routes[("POST", MULTI)] = _respond(200, {"Status": "Success", "Message": "ok"})
    result = await server.milestone_submit("a0X1", "M2", files, confirm=True)
    assert result["submitted"] is True
    assert result["Status"] == "Success"
    (request,) = fake_sunrun.calls(MULTI)
    sent = _json(request)
    assert sent["parentId"] == "a0X1"
    assert sent["proof"] == "M2"
    assert sent["fileRequestList"][0] == {
        "fileName": "permit.pdf",
        "documentType": "Permit",
        "contentType": "application/pdf",
        "fileContent": base64.b64encode(PDF).decode(),
    }
    assert base64.b64encode(PDF).decode() not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("responder", "kind", "fragment"),
    [
        (
            _respond(200, {"Status": "Failure", "FailureMessage": "<b>NTP</b> not granted"}),
            "upload_rejected",
            "NTP not granted",
        ),
        (_respond(200, {"Status": "Error"}), "upload_rejected", "Error"),
    ],
    ids=["failure-message", "bare-status"],
)
async def test_milestone_rejections(
    fake_sunrun: FakeSunrun,
    tmp_path: Path,
    responder: Callable[[httpx.Request], httpx.Response],
    kind: str,
    fragment: str,
) -> None:
    fake_sunrun.routes[("POST", MULTI)] = responder
    pdf = _file(tmp_path, "permit.pdf", PDF)
    error = await _error(
        lambda: server.milestone_submit(
            "a0X1", "M1", [{"file_path": pdf, "document_type": "Permit"}], confirm=True
        )
    )
    assert error["type"] == kind
    assert fragment in error["message"]


@pytest.mark.asyncio
async def test_milestone_gate_error_is_the_tool_error(
    fake_sunrun: FakeSunrun, tmp_path: Path
) -> None:
    fake_sunrun.routes[("POST", MULTI)] = _respond(
        400, {"message": "Meter registration missing", "errorCode": "GATE"}
    )
    pdf = _file(tmp_path, "permit.pdf", PDF)
    with pytest.raises(ToolError, match="HTTP 400 GATE: Meter registration missing"):
        await server.milestone_submit(
            "a0X1", "M3", [{"file_path": pdf, "document_type": "Permit"}], confirm=True
        )


@pytest.mark.asyncio
async def test_photo_proof_uses_the_trailing_slash_route(
    fake_sunrun: FakeSunrun, tmp_path: Path
) -> None:
    jpeg = _file(tmp_path, "roof.jpg", JPEG)
    png = _file(tmp_path, "panel.png", PNG)
    route = f"{MULTI}/"
    fake_sunrun.routes[("POST", route)] = _respond(200, {"Status": "Success"})
    result = await server.photo_proof_upload(
        "a0X2", [{"file_path": jpeg, "tags": "Roof"}, {"file_path": png}]
    )
    assert result["uploaded"] is True
    assert result["files"][0]["tags"] == "Roof"
    assert "tags" not in result["files"][1]
    (request,) = fake_sunrun.calls(route)
    sent = _json(request)
    assert sent["proof"] == "photoUpload"
    assert sent["fileRequestList"][0]["tags"] == "Roof"
    assert sent["fileRequestList"][0]["contentType"] == "image/jpeg"
    assert "tags" not in sent["fileRequestList"][1]
    assert fake_sunrun.calls(MULTI) == []


@pytest.mark.asyncio
async def test_photo_proof_rejects_pdf(fake_sunrun: FakeSunrun, tmp_path: Path) -> None:
    pdf = _file(tmp_path, "a.pdf", PDF)
    error = await _error(lambda: server.photo_proof_upload("a0X2", [{"file_path": pdf}]))
    assert error["type"] == "invalid_request"
    assert "not allowed here" in error["message"]
    assert fake_sunrun.requests == []


@pytest.mark.asyncio
async def test_meter_gateway_dry_run_then_register(fake_sunrun: FakeSunrun) -> None:
    meters = [{"serial_number": " SN1 ", "meter_type": "Locus"}]
    gateways = [{"din": "DIN-1"}]
    preview = await server.meter_gateway_register("gateway", 1001, meters, gateways)
    assert preview["request"] == {
        "method": "POST",
        "path": "/v2/register/gateway",
        "body": {
            "prospectId": "1001",
            "meterWrapperList": [{"serialNumber": "SN1", "meterType": "Locus"}],
            "gatewayWrapperList": [{"din": "DIN-1"}],
        },
    }
    assert fake_sunrun.requests == []
    fake_sunrun.routes[("POST", f"{APEX}/v2/register/meter")] = _respond(
        200, {"Status": "Success", "Message": "Registered"}
    )
    result = await server.meter_gateway_register("meter", 1001, meters, confirm=True)
    assert result == {"Status": "Success", "Message": "Registered"}
    (request,) = fake_sunrun.calls(f"{APEX}/v2/register/meter")
    assert _json(request)["gatewayWrapperList"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (409, "duplicate_serial"),
        (422, "invalid_serial"),
        (400, "missing_parameter"),
    ],
)
async def test_meter_gateway_error_statuses(
    fake_sunrun: FakeSunrun, status: int, kind: str
) -> None:
    fake_sunrun.routes[("POST", f"{APEX}/v2/register/meter")] = _respond(
        status, {"Status": "Failure", "Message": "<p>Serial SN1 rejected</p>"}
    )
    error = await _error(
        lambda: server.meter_gateway_register(
            "meter", 1001, [{"serial_number": "SN1"}], confirm=True
        )
    )
    assert error["type"] == kind
    assert "Serial SN1 rejected" in error["message"]
    assert "<p>" not in error["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 418])
async def test_meter_gateway_other_statuses(fake_sunrun: FakeSunrun, status: int) -> None:
    fake_sunrun.routes[("POST", f"{APEX}/v2/register/meter")] = _respond(
        status, {"Status": "Failure", "Message": "Serial SN1 rejected"}
    )
    with pytest.raises(ToolError, match=f"HTTP {status} Failure: Serial SN1 rejected"):
        await server.meter_gateway_register("meter", 1001, [{"serial_number": "SN1"}], confirm=True)


@pytest.mark.asyncio
async def test_meter_gateway_failure_status_in_a_200(fake_sunrun: FakeSunrun) -> None:
    fake_sunrun.routes[("POST", f"{APEX}/v2/register/meter")] = _respond(200, {"Status": "Failure"})
    error = await _error(
        lambda: server.meter_gateway_register(
            "meter", 1001, [{"serial_number": "SN1"}], confirm=True
        )
    )
    assert error == {"type": "register_rejected", "message": "Failure", "status": "Failure"}


@pytest.mark.asyncio
async def test_meter_gateway_server_error(fake_sunrun: FakeSunrun) -> None:
    fake_sunrun.routes[("POST", f"{APEX}/v2/register/meter")] = _respond(500, {"message": "boom"})
    with pytest.raises(ToolError, match="HTTP 500"):
        await server.meter_gateway_register("meter", 1001, [{"serial_number": "SN1"}], confirm=True)
    assert len(fake_sunrun.calls(f"{APEX}/v2/register/meter")) == 1


# ── workorder-ops ───────────────────────────────────────────────────────────────

NOTE = "/services/data/v66.0/sobjects/WF_Note__c"


@pytest.mark.asyncio
async def test_workorder_note_posts_to_the_data_api_root(fake_sunrun: FakeSunrun) -> None:
    fake_sunrun.routes[("POST", NOTE)] = _respond(
        201, {"id": "a1N000000000001", "success": True, "errors": []}
    )
    result = await server.workorder_note_create(
        "a0W1", "Crew arrives\nat 9", name="Visit", project_id="a0P1", note_type="General"
    )
    assert result["success"] is True
    (request,) = fake_sunrun.calls(NOTE)
    assert str(request.url) == DATA_ROOT + NOTE
    assert _json(request) == {
        "Name": "Visit",
        "Comments__c": "Crew arrives\nat 9",
        "Project__c": "a0P1",
        "Work_Order__c": "a0W1",
        "Type__c": "General",
    }


@pytest.mark.asyncio
async def test_workorder_note_rejected(fake_sunrun: FakeSunrun) -> None:
    fake_sunrun.routes[("POST", NOTE)] = _respond(
        200, {"id": None, "success": False, "errors": ["REQUIRED_FIELD_MISSING"]}
    )
    error = await _error(lambda: server.workorder_note_create("a0W1", "x"))
    assert error["type"] == "note_rejected"
    assert error["errors"] == ["REQUIRED_FIELD_MISSING"]


FLOW = "/services/data/v64.0/actions/custom/flow/"

FLOW_CASES: list[tuple[str, str, dict[str, Any], dict[str, Any], bool]] = [
    (
        "quote_submit",
        "SubmitQuoteAPI",
        {
            "quote_amount": 1200.5,
            "estimated_duration": 3,
            "estimated_start_date": "2026-12-20",
            "estimated_weeks_till_completion": 2,
            "first_available_start_date": "2026-12-18",
            "full_scope_price_breakdown": "Labor 800\nParts 400",
            "full_scope_discounted_price_per_watt": 2.5,
            "potential_start_quarter_year": "Q1 2027",
            "response_price": 1100,
            "entire_home_quote_amount": 9000,
            "entire_home_roofing_area": 30,
            "multi_square_quote_amount": 4000,
            "multi_square_roofing_area": 12,
        },
        {
            "quoteAmount": 1200.5,
            "estimatedDuration": 3,
            "estimatedStartDate": "2026-12-20",
            "estimatedWeeksTillCompletion": 2,
            "firstAvailableStartDate": "2026-12-18",
            "fullScopePriceBreakdown": "Labor 800\nParts 400",
            "fullScopeDiscountedPricePerWatt": 2.5,
            "potentialStartQuarterYear": "Q1 2027",
            "responsePrice": 1100,
            "entireHomeQuoteAmount": 9000,
            "entireHomeRoofingArea": 30,
            "multiSquareQuoteAmount": 4000,
            "multiSquareRoofingArea": 12,
        },
        True,
    ),
    (
        "quote_decline",
        "DeclineQuoteAPI",
        {"decline_comment": "Out of area"},
        {"declineComment": "Out of area"},
        True,
    ),
    (
        "workorder_accept",
        "AcceptWorkOrderAPI",
        {"estimated_duration": 2, "estimated_start_date_of_work": "2026-12-21"},
        {"estimatedDuration": 2, "estimatedStartDateOfWork": "2026-12-21"},
        True,
    ),
    (
        "workorder_decline",
        "DeclineWorkOrderAPI",
        {"submission_notes": "No crew"},
        {"submissionNotes": "No crew"},
        True,
    ),
    (
        "workorder_schedule",
        "ScheduleWorkOrderAPI",
        {
            "scheduled_start_date": "2026-12-22",
            "scheduled_end_date": "2026-12-23",
            "reinstall_building_permit_number": "B-1",
            "reinstall_electrical_permit_number": "E-1",
            "removal_permit_number": "R-1",
            "sold_product_type": "Roof",
        },
        {
            "scheduledStartDate": "2026-12-22",
            "scheduledEndDate": "2026-12-23",
            "reinstallBuildingPermitNumber": "B-1",
            "reinstallElectricalPermitNumber": "E-1",
            "removalPermitNumber": "R-1",
            "soldProductType": "Roof",
        },
        False,
    ),
    (
        "workorder_reschedule",
        "RescheduleWorkOrderAPI",
        {
            "scheduled_start_date": "2026-12-28",
            "scheduled_end_date": "2026-12-29",
            "reschedule_reason": "Weather",
        },
        {
            "scheduledStartDate": "2026-12-28",
            "scheduledEndDate": "2026-12-29",
            "rescheduleReason": "Weather",
        },
        False,
    ),
    (
        "workorder_submit",
        "SubmitWorkOrderAPI",
        {
            "any_inventory_activity": True,
            "customer_quote_amount": 500,
            "start_date_time": "2026-12-22T09:00:00Z",
            "end_date_time": "2026-12-22T17:00:00Z",
            "invoice_amount": 480,
            "invoice_number": "INV-1",
            "product_serial_number": "PSN-1",
            "re_roof_completion_date": "2026-12-23",
            "sub_k_name": "Crew A",
            "submission_notes": "Done",
        },
        {
            "anyInventoryActivity": True,
            "customerQuoteAmount": 500,
            "startDateTime": "2026-12-22T09:00:00Z",
            "endDateTime": "2026-12-22T17:00:00Z",
            "invoiceAmount": 480,
            "invoiceNumber": "INV-1",
            "productSerialNumber": "PSN-1",
            "reRoofCompletionDate": "2026-12-23",
            "subKName": "Crew A",
            "submissionNotes": "Done",
        },
        True,
    ),
    ("workorder_hic_schedule", "HICSoldPendingSchedulingWorkOrderAPI", {}, {}, False),
    (
        "workorder_redesign",
        "RedesignWorkOrderAPI",
        {"redesign_notes": "Move array"},
        {"redesignNotes": "Move array"},
        True,
    ),
]


def _flow_ok(flow: str) -> list[dict[str, Any]]:
    return [
        {
            "actionName": flow,
            "errors": None,
            "isSuccess": True,
            "outputValues": {"status": "Success", "Flow__InterviewStatus": "Finished"},
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "flow", "kwargs", "inputs", "gated"), FLOW_CASES)
async def test_flows_post_inputs_to_the_data_api(
    fake_sunrun: FakeSunrun,
    tool: str,
    flow: str,
    kwargs: dict[str, Any],
    inputs: dict[str, Any],
    gated: bool,
) -> None:
    func = getattr(server, tool)
    expected = {"inputs": [{"recordId": "a0W1", **inputs}]}
    if gated:
        preview = await func("a0W1", **kwargs)
        assert preview["request"] == {"method": "POST", "path": FLOW + flow, "body": expected}
        assert fake_sunrun.requests == []
        kwargs = {**kwargs, "confirm": True}
    fake_sunrun.routes[("POST", FLOW + flow)] = _respond(200, _flow_ok(flow))
    result = await func("a0W1", **kwargs)
    assert result["flow"] == flow
    assert result["isSuccess"] is True
    assert result["status"] == "Success"
    (request,) = fake_sunrun.calls(FLOW + flow)
    assert str(request.url) == DATA_ROOT + FLOW + flow
    assert _json(request) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            [{"isSuccess": True, "outputValues": {"status": "You can no longer submit quotes"}}],
            "You can no longer submit quotes",
        ),
        ([{"isSuccess": False, "errors": [{"message": "bad"}]}], "bad"),
        ([], "Sunrun did not run the flow."),
        ([{"isSuccess": False, "outputValues": "x"}], "Sunrun did not run the flow."),
        ({"isSuccess": True, "outputValues": {"status": "  "}}, "Sunrun did not run the flow."),
    ],
    ids=["status-text", "errors", "empty", "bad-output", "blank-status"],
)
async def test_flow_rejections(fake_sunrun: FakeSunrun, body: Any, message: str) -> None:
    fake_sunrun.routes[("POST", FLOW + "SubmitQuoteAPI")] = _respond(200, body)
    error = await _error(lambda: server.quote_submit("a0W1", confirm=True))
    assert error["type"] == "flow_rejected"
    assert message in error["message"]
    assert error["flow"] == "SubmitQuoteAPI"
    assert error["recordId"] == "a0W1"


@pytest.mark.asyncio
async def test_flow_object_reply_is_accepted(fake_sunrun: FakeSunrun) -> None:
    fake_sunrun.routes[("POST", FLOW + "HICSoldPendingSchedulingWorkOrderAPI")] = _respond(
        200, {"isSuccess": True, "outputValues": {}}
    )
    result = await server.workorder_hic_schedule("a0W1")
    assert result["status"] is None
    assert result["results"] == [{"isSuccess": True, "outputValues": {}}]


@pytest.mark.asyncio
async def test_flow_http_error(fake_sunrun: FakeSunrun) -> None:
    fake_sunrun.routes[("POST", FLOW + "ScheduleWorkOrderAPI")] = _respond(
        400, [{"message": "Invalid date", "errorCode": "INVALID_INPUT"}]
    )
    with pytest.raises(ToolError, match="HTTP 400 INVALID_INPUT"):
        await server.workorder_schedule("a0W1", scheduled_start_date="2026-12-22")


# ── full-only: webhooks ──────────────────────────────────────────────────────────

REG = "/v3/webhooks/registration"


@pytest.mark.asyncio
async def test_webhook_register_dry_run_then_masked_reply(fake_sunrun: FakeSunrun) -> None:
    preview = await server.webhook_register("https://hooks.example.com/sunrun")
    assert preview["request"]["body"] == {"url": "https://hooks.example.com/sunrun"}
    assert fake_sunrun.requests == []
    fake_sunrun.routes[("POST", REG)] = _respond(
        200, {"url": "https://hooks.example.com/sunrun", "sharedKey": "s3cr3t-shared"}
    )
    result = await server.webhook_register("https://hooks.example.com/sunrun", confirm=True)
    assert result["sharedKeyPresent"] is True
    assert "s3cr3t-shared" not in json.dumps(result)
    (request,) = fake_sunrun.calls(REG)
    assert request.method == "POST"
    assert _json(request) == {"url": "https://hooks.example.com/sunrun"}
    assert request.headers["authorization"].startswith("Bearer ")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "fragment"),
    [
        ("http://hooks.example.com/x", "https://"),
        ("https://hooks.example.com/a b", "whitespace"),
        ("https://10.0.0.5/hook", "public HTTPS URL"),
        ("https://localhost/hook", "public HTTPS URL"),
    ],
)
async def test_webhook_register_rejects_unsafe_urls(
    fake_sunrun: FakeSunrun, url: str, fragment: str
) -> None:
    error = await _error(lambda: server.webhook_register(url, confirm=True))
    assert error["type"] == "invalid_request"
    assert fragment in error["message"]
    assert fake_sunrun.requests == []


@pytest.mark.asyncio
async def test_webhook_test_reports_delivery(fake_sunrun: FakeSunrun) -> None:
    fake_sunrun.routes[("POST", f"{REG}/test")] = _respond(
        200, {"delivered": True, "statusCode": 200, "sharedKey": ""}
    )
    result = await server.webhook_test()
    assert result["delivered"] is True
    assert result["sharedKeyPresent"] is False
    assert len(fake_sunrun.calls(f"{REG}/test")) == 1


@pytest.mark.asyncio
async def test_webhook_writes_need_credentials(
    fake_sunrun: FakeSunrun, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server.client, "webhook_password", "")
    for call in (
        lambda: server.webhook_register("https://hooks.example.com/x", confirm=True),
        lambda: server.webhook_test(),
    ):
        error = await _error(call)
        assert error["type"] == "not_configured"
    assert fake_sunrun.requests == []


# ── uploads ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_local_file_checks(tmp_path: Path) -> None:
    pdf = _file(tmp_path, "a.pdf", PDF)
    item = await uploads.load_local_file(pdf, allowed=uploads.DOCUMENT_TYPES, max_bytes=10_000)
    assert item.content_md5 == _md5(PDF)
    assert "proof body" not in repr(item)
    assert item.base64() == base64.b64encode(PDF).decode()
    odd = _file(tmp_path, "scan.bin", TIFF)
    typed = await uploads.load_local_file(
        odd, allowed=uploads.DOCUMENT_TYPES, max_bytes=10_000, content_type=" IMAGE/TIFF "
    )
    assert typed.content_type == "image/tiff"
    (tmp_path / "dir.pdf").mkdir()
    cases = {
        "": "non-empty path",
        "a\x00b": "NUL",
        "relative.pdf": "absolute path",
        str(tmp_path / "missing.pdf"): "does not exist",
        str(tmp_path / "dir.pdf"): "not a regular file",
        _file(tmp_path, "notes.txt", b"hello"): "unsupported file extension",
        _file(tmp_path, "noext", b"hello"): "(none)",
        _file(tmp_path, "empty.pdf", b""): "is empty",
        _file(tmp_path, "fake.pdf", PNG): "does not look like application/pdf",
        _file(tmp_path, "big.pdf", PDF * 40): "larger than the 10000-byte limit",
    }
    for path, fragment in cases.items():
        with pytest.raises(InputValidationError, match=re.escape(fragment)):
            await uploads.load_local_file(path, allowed=uploads.DOCUMENT_TYPES, max_bytes=10_000)
    for bad in ("", "a/b.pdf", "..", "x\x01.pdf", "n" * 256):
        with pytest.raises(InputValidationError):
            uploads.check_filename(bad)


@pytest.mark.asyncio
async def test_local_file_read_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pdf = _file(tmp_path, "a.pdf", PDF)

    def broken(self: Path, *args: Any, **kwargs: Any) -> Any:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "open", broken)
    with pytest.raises(InputValidationError, match="cannot be read"):
        await uploads.load_local_file(pdf, allowed=uploads.DOCUMENT_TYPES, max_bytes=10_000)


@pytest.mark.asyncio
async def test_inline_file_caps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pdf = _file(tmp_path, "a.pdf", PDF)
    with pytest.raises(InputValidationError, match="at least one"):
        await uploads.load_inline_files([], allowed=uploads.DOCUMENT_TYPES)
    with pytest.raises(InputValidationError, match="at most 10"):
        await uploads.load_inline_files([(pdf, None)] * 11, allowed=uploads.DOCUMENT_TYPES)
    monkeypatch.setattr(uploads, "MAX_INLINE_TOTAL_BYTES", len(PDF) + 1)
    with pytest.raises(InputValidationError, match="total"):
        await uploads.load_inline_files([(pdf, None)] * 2, allowed=uploads.DOCUMENT_TYPES)
    loaded = await uploads.load_inline_files([(pdf, "x.pdf")], allowed=uploads.DOCUMENT_TYPES)
    assert loaded[0].filename == "x.pdf"


# ── redaction for write payloads ─────────────────────────────────────────────────


def test_presigned_urls_file_contents_and_base64_runs_are_redacted() -> None:
    from sunrun_mcp.errors import normalize_error_body, redact_payload, redact_secrets

    text = redact_secrets(f"PUT {S3_URL} failed")
    assert "fakeS3signature" not in text
    assert "AKIAFAKEKEY0001" not in text
    assert "1893456000" not in text
    assert "sunrun-docs.s3.amazonaws.com/uploads/plan_set.pdf" in text
    amz = redact_secrets(
        "https://b.s3.amazonaws.com/k?X-Amz-Credential=AKIA%2F1&X-Amz-Signature=ab12"
    )
    assert "ab12" not in amz
    assert "AKIA%2F1" not in amz
    blob = base64.b64encode(PDF * 2).decode()
    assert blob not in redact_secrets(f"body {blob} end")
    assert redact_payload({"fileContent": blob, "fileName": "a.pdf"})["fileName"] == "a.pdf"
    assert blob not in json.dumps(redact_payload({"fileContent": blob}))
    assert normalize_error_body({"Status": "Failure", "Message": "NTP not granted"}, "") == (
        "NTP not granted",
        "Failure",
    )


@pytest.mark.asyncio
async def test_quote_submit_description_is_sent_only_when_given(
    fake_sunrun: FakeSunrun,
) -> None:
    """submitQuoteRequest has an optional description; it is sent only when passed."""
    route = FLOW + "SubmitQuoteAPI"
    preview = await server.quote_submit("a0W1", description="Roof and panels\nPhase 2")
    assert preview["request"]["body"] == {
        "inputs": [{"recordId": "a0W1", "description": "Roof and panels\nPhase 2"}]
    }
    assert fake_sunrun.requests == []
    fake_sunrun.routes[("POST", route)] = _respond(200, _flow_ok("SubmitQuoteAPI"))
    await server.quote_submit("a0W1", description=" Roof work ", confirm=True)
    await server.quote_submit("a0W1", confirm=True)
    first, second = fake_sunrun.calls(route)
    assert _json(first) == {"inputs": [{"recordId": "a0W1", "description": "Roof work"}]}
    assert _json(second) == {"inputs": [{"recordId": "a0W1"}]}


@pytest.mark.asyncio
async def test_presigned_put_logs_no_signature_at_info(
    fake_sunrun: FakeSunrun, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The real httpx INFO line for the presigned PUT carries no signature."""
    _attach_routes(fake_sunrun)
    path = _file(tmp_path, "bill.pdf", PDF)
    with caplog.at_level(logging.INFO):
        result = await server.proposal_document_attach("P-001", "Utility Bill", path, confirm=True)
    assert result["attached"] is True
    put_lines = [
        r.getMessage()
        for r in caplog.records
        if r.name == "httpx" and "/uploads/plan_set.pdf" in r.getMessage()
    ]
    assert put_lines
    for line in put_lines:
        assert "fakeS3signature" not in line
        assert "AKIAFAKEKEY0001" not in line
