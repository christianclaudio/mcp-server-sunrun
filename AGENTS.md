# AGENTS.md

Instructions for AI coding agents working on `mcp-server-sunrun`.

---

## 🎯 Project Overview

`mcp-server-sunrun` is a Python Model Context Protocol (MCP) server for the **Sunrun Partner API**. It has 30 tools: 10 read tools and 20 write tools in 5 profiles, read-only by default (`SUNRUN_READONLY=1`, profile `read-only`). Authentication is internal (there is no login tool). `scripts/check_tool_contract.py` owns the expected tool set and annotations.

---

## 📚 Canonical Documentation & Live Doc MCPs

Consult these before designing or changing tools, and never invent wire behavior: the order of truth is the MCP specification, then FastMCP, then the Sunrun Partner API document.

| Resource | `llms.txt` index | Live doc MCP |
| :--- | :--- | :--- |
| **FastMCP 4 Framework** | [`https://gofastmcp.com/llms.txt`](https://gofastmcp.com/llms.txt) | `https://gofastmcp.com/mcp` |
| **Model Context Protocol (Official)** | [`https://modelcontextprotocol.io/llms.txt`](https://modelcontextprotocol.io/llms.txt) | `https://modelcontextprotocol.io/mcp` |

---

## 🗺️ Key Paths

- `src/sunrun_mcp/server.py` — root gateway, `create_server` factory, parent middleware, `mount(partner_server, namespace="sunrun")`, profiles, opt-in Tool Search / Code Mode (`full` only) and skills. Streamable HTTP and legacy SSE pass `host_origin_protection=True` with `allowed_hosts` / optional `allowed_origins`.
- `src/sunrun_mcp/tools/writes.py` — the 20 write tools (sales-ops, project-ops, work order flows, webhooks), their `confirm` dry runs and input checks.
- `src/sunrun_mcp/uploads.py` — local file checks for uploads: absolute path, extension and first-byte type check, size caps, base64 MD5.
- `src/sunrun_mcp/tools/partner.py` — the 10 read-only tools, the export rules resource (served as `sunrun://sunrun/reference/export`) and the `project_overview` prompt (served as `sunrun_project_overview`); re-exported from `tools/__init__.py`.
- `src/sunrun_mcp/client.py` — `SunrunClient`: `POST /v2/login` session cache (Basic auth + `{userName, password, sandbox}`, `sessionId` Bearer, 2 h TTL, one re-auth on 401), webhook OAuth2 `client_credentials` token cache (3599 s), `path_id()` path-segment checks, `validate_next_records_url()`, retries, and `SSRFSafeAsyncTransport`.
- `src/sunrun_mcp/soql.py` — `validate_soql()`: the read-only SOQL guardrails (one `SELECT`, `FROM` one of `Lead`, `Project__c`, `Opportunity`, `ServiceContract`, no subqueries, comments, `;` or DML, `LIMIT` 1–2000 with 200 added when missing).
- `src/sunrun_mcp/errors.py` — exceptions, the error-body normalizer (`{message, errorCode}`, Salesforce lists, OAuth `{error, error_description}`), secret and customer-PII redaction, and `get_logger()` (redacting log filter).
- `src/sunrun_mcp/{auth,config,middleware,profiles,skill_catalog,ssrf}.py` — HTTP bearer auth and bind policy, settings (`SUNRUN_*`), parent middleware and the read-only gate, profiles, skills, SSRF guard.
- `scripts/check_tool_contract.py` — source of truth for expected tools and annotations (never hard-code tool counts elsewhere).
- `scripts/check_openapi_drift.py` + `upstream-openapi.json` — route/parameter drift check. `upstream-openapi.json` is a route-only digest (method, path, parameter names) of the Sunrun document for the routes this server calls; refresh it from a new Sunrun document and never commit the full vendor document. Deliberate unresolvable calls need `# drift-ignore: <reason>`.
- `scripts/check_conformance.sh` + `conformance-baseline.yml` — MCP 2026-07-28 conformance.
- `scripts/release_notes.py`, `scripts/check_version.py` — release notes from squash commits since the last `v*` tag; wheel version check after `uv build`. CI runs `scripts/check_version.py` without `--allow-untagged`, since `v0.0.1` is tagged.
- `tests/` — 100% offline tests (`httpx.MockTransport` fakes the login, token and API routes); `test_live.py` is opt-in (`-m live`, `MCP_LIVE_TESTS=1` + credentials).
- `.github/workflows/` — `ci.yml`, `dependabot-automerge.yml`, `release.yml`.
- `server.json`, `Dockerfile`, `pyproject.toml`, `fastmcp.json`.

---

## 🧩 Composition, Profiles & Read-Only

- **Naming:** one product sub-server mounted with `namespace="sunrun"`, so every tool is `sunrun_<object>_<verb>` (`sunrun_lead_get`, `sunrun_export_query`).
- **Profiles (`profiles.py`):** exactly five: `read-only` (default, `readonly=True`, 10 tools), the allowlist profiles `sales-ops` (15), `project-ops` (14) and `workorder-ops` (21), and `full` (30; the only profile where Tool Search or Code Mode attach). Tools in no allowlist profile (`sunrun_webhook_register`, `sunrun_webhook_test`) are listed in `FULL_ONLY_TOOLS`. Unknown profiles or allowlisted names raise `ValueError` at build time.
- **Read-only = `readOnlyHint`:** `SUNRUN_READONLY` defaults to on, on every profile. `ReadOnlyToolFilter` keeps only `readOnlyHint=True` tools and `ReadOnlyGateMiddleware` refuses every other real tool, including through `call_tool`. Code Mode `execute` is refused while read-only is on.
- **Skills (`SUNRUN_MCP_ENABLE_SKILLS` / `--enable-skills`, off by default):** `export-records` and `review-proposal`, served from a transform-free outer server. Requires protocol `2026-07-28`; older clients still read `skill://` resources.

---

## ⚡ Adding a Tool

1. **Client method (`client.py`):** typed `async def`; build path segments with `path_id()`; call `await self.request("GET", "v2/...")` with a literal path so the drift check can read it.
2. **Tool handler (`tools/partner.py`):** `@partner_server.tool(name=..., description=..., annotations=...)`, explicit docstring, re-export in `tools/__init__.py` and `server.py`. Assign `failure = _failure(exc)` inside `except` and `raise failure from None` after the block. Never return an error as a normal payload.
3. **Annotations:** set `readOnlyHint`, `destructiveHint`, `idempotentHint` and `openWorldHint` on every tool. Write tools are `readOnlyHint=False`. A new write tool needs a design review and its own profile placement first; a destructive or customer-visible write gets a `confirm: bool = False` dry run that sends nothing and returns a `{"dryRun": true, "sent": false, "request": {...}}` preview.
4. **Tests & contract:** offline tests only, update `scripts/check_tool_contract.py` and `profiles.py`, keep **100%** coverage.

---

## 🛡️ Safety & Security Rules

1. **Writes:** write tools are off unless `SUNRUN_READONLY=0`. These 12 take `confirm` and send nothing until it is true: `credit_check_request`, `milestone_submit`, `meter_gateway_register`, `proposal_submit`, `proposal_document_attach`, `webhook_register`, `quote_submit`, `quote_decline`, `workorder_accept`, `workorder_decline`, `workorder_submit`, `workorder_redesign`. A dry run never shows file contents. `GET /v2/creditCheck` is a write (side effects) and is never retried.
2. **Redaction:** `sessionId`, tokens, passwords, `Authorization` headers, the webhook `sharedKey`, presigned URL signature parameters, credit check links in logs, file contents and long base64 runs, and customer email addresses, phone numbers, Social Security numbers and street addresses are masked as `[REDACTED]` in errors and logs; `sunrun_webhook_get` also masks `sharedKey` in its result. Use `get_logger()` for module loggers.
3. **SSRF:** every URL is HTTPS to a public address. A login `restApiBaseUrl` must be a Salesforce-hosted name (`.salesforce.com`, `.force.com`, `.site.com`) ending in `/services/apexrest`. `nextRecordsUrl` must be `/services/data/v64.0/query/<locator>-<offset>`. Presigned upload URLs pass the same check (and `SUNRUN_ALLOWED_HOSTS` when set) and the `PUT` carries no Sunrun `Authorization` header. A webhook URL must be public `https://`.
4. **Containers (`Dockerfile`):** multi-stage, digest-pinned, non-root `USER mcp`, stdio default, `LABEL io.modelcontextprotocol.server.name` matching `server.json`. Regenerate `docker/build-backend.txt` after `uv lock` with `uv run python scripts/gen_build_backend.py` (never hand-edit).
5. **Registry metadata (`server.json`):** root `description` ≤ 100 characters; default transport `stdio`.
6. **HTTP auth & bind policy:** `SUNRUN_MCP_AUTH_TOKEN` enables `SharedTokenVerifier`; non-localhost HTTP binds without a token refuse to start unless `SUNRUN_MCP_ALLOW_UNAUTHENTICATED_BIND=1`. Streamable HTTP bodies are capped at 4 MiB (`MAX_REQUEST_BODY_SIZE`).
7. **Git & releases:** never commit secrets or push to `main`. The git tag sets the version (`uv-dynamic-versioning`, `server.json` commits `0.0.0`); never edit versions in a PR. `CHANGELOG.md` is frozen; GitHub Releases are the changelog. Tag only on the maintainer's go.

---

## 🛠️ Development & Verification Commands

Requires `uv >= 0.13.4`.

```bash
uv sync --locked --extra dev
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src/
uv run pytest
uv run python scripts/check_tool_contract.py
uv run python scripts/check_openapi_drift.py --spec-file upstream-openapi.json
uv run pytest tests/test_protocol.py
MCP_LIVE_TESTS=1 uv run pytest tests/test_live.py -m live   # on demand, needs credentials
./scripts/check_conformance.sh
```

---

## 🔄 CI & Releases

- **CI (`.github/workflows/ci.yml`):** lint and types, tests on Python 3.11–3.15, tool contract, conformance, build check, Docker build, and the drift check.
- **Dependabot (`.github/dependabot.yml` + `dependabot-automerge.yml`):** squash-merges minor/patch PRs after CI passes; major and `docker` updates wait for human review.
- **Releases (`.github/workflows/release.yml`):** triggered on `v*` tags (`fetch-depth: 0`); builds & verifies wheel version matches tag, publishes to PyPI via OIDC, creates GitHub Release from `scripts/release_notes.py`, pushes container image to GHCR, attests provenance for wheel and container digests (`actions/attest-build-provenance`), and publishes `server.json` to the MCP Registry. No tag has been cut yet.

---

## VCS

```yaml
vcs:
  host: github
  remote: origin
  repository: christianclaudio/mcp-server-sunrun
  default_branch: main
  protected_branches: [main]
  branch_policy: pr_only
  merge_strategy: squash
  delete_branch_on_merge: true
  require_coderabbit: true
  branch_naming: type/scope-desc
```
