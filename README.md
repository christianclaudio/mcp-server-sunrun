<!-- mcp-name: io.github.christianclaudio/sunrun -->

# ☀️ mcp-server-sunrun

[![CI](https://github.com/christianclaudio/mcp-server-sunrun/actions/workflows/ci.yml/badge.svg)](https://github.com/christianclaudio/mcp-server-sunrun/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Coverage](https://img.shields.io/badge/coverage-100%25-brightgreen.svg)](https://github.com/christianclaudio/mcp-server-sunrun)
[![CodeRabbit Reviews](https://img.shields.io/coderabbit/prs/github/christianclaudio/mcp-server-sunrun?labelColor=171717&color=FF570A&label=CodeRabbit+Reviews)](https://coderabbit.ai)

> **Model Context Protocol (MCP) server for the Sunrun Partner API, read-only by default.**
> Look up leads, service contracts, proposals, work orders and the webhook registration, export records with guarded SOQL, and, when you turn writes on, create leads, submit proposals and milestones, register meters and gateways, and run work order flows.

---

## 🧰 Tools

30 tools: 10 read tools and 20 write tools. By default only the read tools are listed and callable (`SUNRUN_READONLY=1`, profile `read-only`).

### Read tools

Every read tool is annotated `readOnlyHint=True`, `destructiveHint=False`, `idempotentHint=True` and `openWorldHint=True`.

| Tool | Sunrun API call | Returns |
| :--- | :--- | :--- |
| `sunrun_lead_get` | `GET /v2/leads/{prospectId}` | One lead or opportunity |
| `sunrun_contract_get` | `GET /v2/contracts/{prospectId}` | The service contract |
| `sunrun_proposal_get` | `GET /v2/proposals/{proposalId}` | One proposal |
| `sunrun_proposal_assets_get` | `GET /v2/{proposalId}/assetInfo` | Asset information on a proposal |
| `sunrun_proposal_documents_list` | `GET /v2/proposals/{proposalId}/attachments` | `{documents, count}` |
| `sunrun_meter_gateway_types` | `GET /v2/register/{type}` (`meter` or `gateway`) | Accepted meter or gateway types |
| `sunrun_sow_get` | `GET /v2/getPartnerSowDetail/{recordId}` | One work order or partner task |
| `sunrun_webhook_get` | `GET /v3/webhooks/registration` | The webhook URL; `sharedKey` is always `[REDACTED]`, `sharedKeyPresent` says whether Sunrun sent one |
| `sunrun_export_query` | `GET /services/data/v64.0/query?q=` | One page of records, plus the query sent |
| `sunrun_export_next` | `GET /services/data/v64.0/query/<locator>` | The next page of an export |

### Write tools

Every write tool is annotated `readOnlyHint=False` and `openWorldHint=True`; the Hints column gives `destructiveHint` / `idempotentHint`. `sunrun_credit_check_request` is a write: `GET /v2/creditCheck` has side effects (it emails the customer or starts an in-person check) and is never retried.

| Tool | Sunrun API call | Hints | `confirm` |
| :--- | :--- | :--- | :--- |
| `sunrun_lead_create` | `POST /v2/leads` | additive | — |
| `sunrun_lead_update` | `PATCH /v2/leads/{prospectId}` | destructive, idempotent | — |
| `sunrun_proposal_submit` | `PATCH /v2/modifyProposal` (`action: Submit`) | destructive | yes |
| `sunrun_proposal_document_attach` | `POST .../attachments/documentUploadUrl`, `PUT` to the presigned URL, `POST /v2/proposals/{proposalName}/attachments` | additive | yes |
| `sunrun_credit_check_request` | `GET /v2/creditCheck` (`action` `email` or `inPerson`) | additive | yes |
| `sunrun_milestone_submit` | `POST /v2/attachments/multiDocumentUpload` (`proof` `M1`, `M2`, `M3`) | destructive | yes |
| `sunrun_photo_proof_upload` | `POST /v2/attachments/multiDocumentUpload/` (`proof` `photoUpload`) | additive | — |
| `sunrun_meter_gateway_register` | `POST /v2/register/{type}` | additive | yes |
| `sunrun_workorder_note_create` | `POST /services/data/v66.0/sobjects/WF_Note__c` | additive | — |
| `sunrun_quote_submit` | flow `SubmitQuoteAPI` | destructive | yes |
| `sunrun_quote_decline` | flow `DeclineQuoteAPI` | destructive | yes |
| `sunrun_workorder_accept` | flow `AcceptWorkOrderAPI` | destructive | yes |
| `sunrun_workorder_decline` | flow `DeclineWorkOrderAPI` | destructive | yes |
| `sunrun_workorder_schedule` | flow `ScheduleWorkOrderAPI` | destructive | — |
| `sunrun_workorder_reschedule` | flow `RescheduleWorkOrderAPI` | destructive | — |
| `sunrun_workorder_submit` | flow `SubmitWorkOrderAPI` | destructive | yes |
| `sunrun_workorder_hic_schedule` | flow `HICSoldPendingSchedulingWorkOrderAPI` | destructive | — |
| `sunrun_workorder_redesign` | flow `RedesignWorkOrderAPI` | destructive | yes |
| `sunrun_webhook_register` | `POST /v3/webhooks/registration` | destructive, idempotent | yes |
| `sunrun_webhook_test` | `POST /v3/webhooks/registration/test` | additive | — |

Flows run as `POST /services/data/v64.0/actions/custom/flow/<Flow>` with `{"inputs": [{...}]}` on the Salesforce host. A flow only succeeds when Sunrun answers `isSuccess: true` and an `outputValues.status` that is missing or `Success`; any other status (for example "You can no longer submit quotes for this.") comes back as a `flow_rejected` error.

**`confirm` (dry run):** the 12 tools marked "yes" take `confirm: bool = false`. With `confirm` false (the default) the tool checks its arguments and files, sends nothing to Sunrun, and returns `{"dryRun": true, "sent": false, "request": {...}}`: the method, path and body it would send. File bodies are never shown; a preview gives each file's name, type, size and base64 MD5. Pass `confirm: true` to send.

**Files:** upload tools read local absolute paths: PDF, JPEG, PNG or TIFF (photos: JPEG or PNG), checked by extension and first bytes. `sunrun_proposal_document_attach` takes one file up to 25 MiB. `sunrun_milestone_submit` and `sunrun_photo_proof_upload` send files inline as base64, up to 10 files and 4 MiB in total per call.

**Document attach** runs three steps: `upload_url` (Sunrun returns a presigned upload URL), `s3_upload` (a `PUT` of the file to that URL with `Content-Type` and `Content-MD5` and no Sunrun `Authorization` header) and `metadata` (attach the uploaded file to the proposal). If a step fails, the error is `attach_failed` with `failedStep` and `completedSteps`, so you know what to retry. The upload URL is checked like every other outbound URL, and its signature never appears in errors or logs.

**Meter and gateway registration:** a serial already on another project fails as `duplicate_serial` (HTTP 409), an invalid serial or DIN as `invalid_serial` (HTTP 422).

**Webhooks:** `sunrun_webhook_register` replaces the one webhook a partner has per environment. The URL must be public `https://` (no private, loopback or metadata addresses). Both webhook writes are only in the `full` profile.

Sunrun leaves out fields that are null, so every field of every result is optional. Errors come back as tool errors (`isError: true`) with the HTTP status and Sunrun error code, whichever of the error shapes Sunrun sent (`{message, errorCode}`, a Salesforce list of `{message, errorCode}`, or OAuth `{error, error_description}`).

The server also has one resource, `sunrun://sunrun/reference/export` (the export rules), and one prompt, `sunrun_project_overview`.

### SOQL export guardrails

`sunrun_export_query` sends one plain `SELECT` and nothing else. String literals are blanked before the checks, so text inside quotes never counts as syntax.

* `FROM` must name exactly one of `Lead`, `Project__c`, `Opportunity` or `ServiceContract` (any letter case).
* Rejected: anything that does not start with `SELECT`, a second `SELECT` (subqueries and semi-joins), `;`, comments (`--`, `/*`, `*/`, `//`), control characters, an unterminated string, the words `INSERT`, `UPDATE`, `DELETE`, `UPSERT`, `MERGE` and `UNDELETE`, and `FOR VIEW` / `FOR REFERENCE`.
* `LIMIT`: left out, ` LIMIT 200` is added; 1 to 2000 is kept; anything else is rejected. A query with `OFFSET` must set its own `LIMIT`.
* `sunrun_export_next` takes only a `nextRecordsUrl` of the form `/services/data/v64.0/query/<locator>-<offset>`: no scheme or host, no `..`, no query string, no whitespace, CR or LF.

---

## 🔐 Authentication

There is no login tool: the server signs in for you.

* **REST and SOQL**: `POST /v2/login` with HTTP Basic auth and `{userName, password, sandbox}`. The `sessionId` is reused as the Bearer token for 2 hours (`SUNRUN_SESSION_TTL_SECONDS`), REST calls go under the returned `restApiBaseUrl` and SOQL under the same Salesforce host. A `401` renews the session once and retries once.
* **Webhooks** (`sunrun_webhook_get`, `sunrun_webhook_register`, `sunrun_webhook_test`): a separate OAuth2 `client_credentials` login on the webhook API (`https://api.partners-sandbox.sunrun.com` when `SUNRUN_SANDBOX` is on, `https://api.partners.sunrun.com` when off), with its own credentials. Tokens last 3599 seconds and are renewed on expiry or a `401`. Without webhook credentials the tool returns a `not_configured` error; every other tool still works.

Session ids, tokens, passwords, `Authorization` headers, the webhook `sharedKey`, presigned URL signatures, file contents and customer contact details (email addresses, phone numbers, Social Security numbers, street addresses) are redacted from error messages and logs. Credit check links are never logged.

---

## ⚙️ Configuration

| Variable | CLI Flag | Default | Description |
| :--- | :--- | :--- | :--- |
| `SUNRUN_USERNAME` | — | `""` | Sunrun partner API username (REST login) |
| `SUNRUN_PASSWORD` | — | `""` | Sunrun partner API password (REST login) |
| `SUNRUN_SANDBOX` | — | `true` | Log in to the Sunrun staging environment (`true`) or production (`false`) |
| `SUNRUN_LOGIN_URL` | — | `https://sunrun.my.site.com/partners/services/apexrest` | Login host Sunrun documents for both environments |
| `SUNRUN_SESSION_TTL_SECONDS` | — | `7200` | How long a REST session is reused |
| `SUNRUN_WEBHOOK_USERNAME` | — | `""` | Optional webhook OAuth2 client id |
| `SUNRUN_WEBHOOK_PASSWORD` | — | `""` | Optional webhook OAuth2 client secret |
| `SUNRUN_WEBHOOK_BASE_URL` | — | from `SUNRUN_SANDBOX` | Override for the webhook API host |
| `SUNRUN_ALLOWED_HOSTS` | — | `""` | Optional comma-separated host allowlist for every outbound call |
| `SUNRUN_READONLY` | — | `1` | Expose and allow only tools annotated `readOnlyHint=True`. Set `0` to use write tools |
| `SUNRUN_MCP_PROFILE` | `--profile` | `read-only` | `read-only`, `sales-ops`, `project-ops`, `workorder-ops` or `full` (see Profiles) |
| `SUNRUN_MCP_ENABLE_TOOL_SEARCH` | `--enable-tool-search` | `0` | Replace the flat catalog with `search_tools` and `call_tool` (`full` only) |
| `SUNRUN_MCP_ENABLE_CODE_MODE` | `--enable-code-mode` | `0` | Experimental Code Mode on `full`; needs the `code-mode` extra. `execute` is refused while `SUNRUN_READONLY` is on |
| `SUNRUN_MCP_ENABLE_SKILLS` | `--enable-skills` | `0` | Serve the packaged skills (`export-records`, `review-proposal`) |
| `SUNRUN_MCP_AUTH_TOKEN` | — | `""` | Shared bearer token required on the HTTP transports. Ignored on stdio |
| `SUNRUN_MCP_ALLOW_UNAUTHENTICATED_BIND` | — | `0` | Let an HTTP transport bind a non-localhost host with no token |

Skills need protocol `2026-07-28`; older clients can still read the `skill://` resources.

### Profiles

| Profile | Tools | What it is for |
| :--- | :--- | :--- |
| `read-only` (default) | 10 | The read tools only |
| `sales-ops` | 15 | Read tools plus lead create and update, proposal submit, document attach, credit check |
| `project-ops` | 14 | Read tools plus milestone submit, photo proof, meter and gateway registration, work order notes |
| `workorder-ops` | 21 | Read tools plus the 9 quote and work order flows, work order notes, photo proof |
| `full` | 30 | Every tool, including the two webhook writes |

Write tools also need `SUNRUN_READONLY=0`: while it is on, every profile shows and allows only the read tools.

Every outbound URL is HTTPS to a public address; the `restApiBaseUrl` from a login must also be a Salesforce-hosted name ending in `/services/apexrest`. Path ids that contain `/`, `?`, `#`, control characters, or are `.` / `..` are rejected before any request.

### HTTP transports and authentication

Stdio is the default and needs no token. On `127.0.0.1`, `::1` or `localhost`, HTTP runs with or without `SUNRUN_MCP_AUTH_TOKEN`. On any other host the server refuses to start unless `SUNRUN_MCP_AUTH_TOKEN` is set (or `SUNRUN_MCP_ALLOW_UNAUTHENTICATED_BIND=1`). With a token set, every HTTP request needs `Authorization: Bearer <token>`. Streamable HTTP rejects request bodies over 4 MiB with HTTP 413.

```bash
# Local HTTP, loopback only
sunrun-mcp --transport streamable-http

# Public HTTP with a token
SUNRUN_MCP_AUTH_TOKEN="$(openssl rand -hex 32)" \
  sunrun-mcp --transport streamable-http --host 0.0.0.0 --allowed-host mcp.example.com
```

### Docker

```bash
docker run -i --rm -e SUNRUN_USERNAME -e SUNRUN_PASSWORD ghcr.io/christianclaudio/mcp-server-sunrun
```

To serve Streamable HTTP from the container, bind `0.0.0.0` inside it and pass a token:

```bash
docker run --rm -p 8000:8000 \
  -e SUNRUN_USERNAME -e SUNRUN_PASSWORD \
  -e SUNRUN_MCP_AUTH_TOKEN=your-long-random-token \
  ghcr.io/christianclaudio/mcp-server-sunrun \
  --transport streamable-http --host 0.0.0.0 --port 8000 --allowed-host mcp.example.com
```

---

## 🔌 Client configuration

The server is published on PyPI as [`mcp-server-sunrun`](https://pypi.org/project/mcp-server-sunrun/), so you can run it with `uvx mcp-server-sunrun` without cloning or managing environments. The console script is `sunrun-mcp`; `uvx --from mcp-server-sunrun sunrun-mcp` runs it by that name.

```json
{
  "mcpServers": {
    "sunrun": {
      "command": "uvx",
      "args": ["mcp-server-sunrun"],
      "env": {
        "SUNRUN_USERNAME": "your-username",
        "SUNRUN_PASSWORD": "your-password"
      }
    }
  }
}
```

For Claude Code: `claude mcp add sunrun -- uvx mcp-server-sunrun`.

To run from a local clone instead, point `uv run --directory` at it (replace the path):

```json
{
  "mcpServers": {
    "sunrun": {
      "command": "uv",
      "args": ["run", "--directory", "/absolute/path/to/mcp-server-sunrun", "sunrun-mcp"],
      "env": {
        "SUNRUN_USERNAME": "your-username",
        "SUNRUN_PASSWORD": "your-password"
      }
    }
  }
}
```

---

## 🏃 Local development

```bash
uv sync --locked --extra dev
uv run pytest                      # offline, 100% coverage required
uv run mypy --strict src/
uv run ruff check .
uv run ruff format --check .
uv run python scripts/check_tool_contract.py
uv run python scripts/check_openapi_drift.py --spec-file upstream-openapi.json
```

`upstream-openapi.json` lists only the method, path and parameter names of the Sunrun routes this server calls, so the drift check runs in CI without the full vendor document.

Versions come from git tags, and release notes live on [GitHub Releases](https://github.com/christianclaudio/mcp-server-sunrun/releases).

---

## 📄 License

Licensed under the **Apache License 2.0**. See [`LICENSE`](LICENSE) for details.
