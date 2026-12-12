#!/usr/bin/env python3
"""Validate the tool catalog, every profile's tool set, MCP annotations and confirm gates.

* The default server (``read-only`` profile, ``SUNRUN_READONLY=1``) lists exactly the 10 read
  tools.
* With ``SUNRUN_READONLY=0``, each of the 5 profiles lists exactly its expected tools:
  read-only 10, sales-ops 15, project-ops 14, workorder-ops 21, full 30.
* Every tool carries the expected ``readOnlyHint``, ``destructiveHint`` and ``idempotentHint``
  and ``openWorldHint=True``.
* Every high-impact write takes ``confirm`` (boolean, default false); no other tool does.
"""

import asyncio
import sys
from typing import Any

from sunrun_mcp.config import settings
from sunrun_mcp.server import create_server, mcp

READ = {"read_only": True, "destructive": False, "idempotent": True}
ADDITIVE = {"read_only": False, "destructive": False, "idempotent": False}
DESTRUCTIVE = {"read_only": False, "destructive": True, "idempotent": False}
OVERWRITE = {"read_only": False, "destructive": True, "idempotent": True}

READ_TOOLS = (
    "sunrun_lead_get",
    "sunrun_contract_get",
    "sunrun_proposal_get",
    "sunrun_proposal_assets_get",
    "sunrun_proposal_documents_list",
    "sunrun_meter_gateway_types",
    "sunrun_sow_get",
    "sunrun_webhook_get",
    "sunrun_export_query",
    "sunrun_export_next",
)
SALES_OPS = {
    "sunrun_lead_create": ADDITIVE,
    "sunrun_lead_update": OVERWRITE,
    "sunrun_proposal_submit": DESTRUCTIVE,
    "sunrun_proposal_document_attach": ADDITIVE,
    "sunrun_credit_check_request": ADDITIVE,
}
PROJECT_OPS = {
    "sunrun_milestone_submit": DESTRUCTIVE,
    "sunrun_photo_proof_upload": ADDITIVE,
    "sunrun_meter_gateway_register": ADDITIVE,
    "sunrun_workorder_note_create": ADDITIVE,
}
WORKORDER_FLOWS = {
    name: DESTRUCTIVE
    for name in (
        "sunrun_quote_submit",
        "sunrun_quote_decline",
        "sunrun_workorder_accept",
        "sunrun_workorder_decline",
        "sunrun_workorder_schedule",
        "sunrun_workorder_reschedule",
        "sunrun_workorder_submit",
        "sunrun_workorder_hic_schedule",
        "sunrun_workorder_redesign",
    )
}
WEBHOOK_WRITES = {
    "sunrun_webhook_register": OVERWRITE,
    "sunrun_webhook_test": ADDITIVE,
}

EXPECTED_TOOLS: dict[str, dict[str, bool]] = {
    **{name: READ for name in READ_TOOLS},
    **SALES_OPS,
    **PROJECT_OPS,
    **WORKORDER_FLOWS,
    **WEBHOOK_WRITES,
}
"""Every tool in the full catalog (30) and its expected annotations."""

DEFAULT_TOOLS = frozenset(READ_TOOLS)
"""What the default server lists: the read-only profile under SUNRUN_READONLY=1."""

PROFILE_TOOLS: dict[str, frozenset[str]] = {
    "read-only": DEFAULT_TOOLS,
    "sales-ops": DEFAULT_TOOLS | set(SALES_OPS),
    "project-ops": DEFAULT_TOOLS | set(PROJECT_OPS),
    "workorder-ops": DEFAULT_TOOLS
    | set(WORKORDER_FLOWS)
    | {"sunrun_workorder_note_create", "sunrun_photo_proof_upload"},
    "full": frozenset(EXPECTED_TOOLS),
}
"""Each profile's tool set with SUNRUN_READONLY=0."""

PROFILE_COUNTS = {
    "read-only": 10,
    "sales-ops": 15,
    "project-ops": 14,
    "workorder-ops": 21,
    "full": 30,
}

CONFIRM_TOOLS = frozenset(
    {
        "sunrun_credit_check_request",
        "sunrun_milestone_submit",
        "sunrun_meter_gateway_register",
        "sunrun_proposal_submit",
        "sunrun_proposal_document_attach",
        "sunrun_webhook_register",
        "sunrun_quote_submit",
        "sunrun_quote_decline",
        "sunrun_workorder_accept",
        "sunrun_workorder_decline",
        "sunrun_workorder_submit",
        "sunrun_workorder_redesign",
    }
)
"""The 12 high-impact writes that take confirm (default false: dry run, nothing sent)."""


def _hint(ann: Any, snake: str, camel: str) -> Any:
    return getattr(ann, snake) if hasattr(ann, snake) else getattr(ann, camel, None)


def check_tool(tool: Any) -> str | None:
    """Return the first contract problem of one listed tool, or None."""
    name = tool.name
    expected = EXPECTED_TOOLS[name]
    ann = tool.annotations
    if ann is None:
        return f"Tool '{name}' has no MCP annotations"
    actual = {
        "read_only": _hint(ann, "read_only_hint", "readOnlyHint"),
        "destructive": _hint(ann, "destructive_hint", "destructiveHint"),
        "idempotent": _hint(ann, "idempotent_hint", "idempotentHint"),
    }
    for key, value in expected.items():
        if actual[key] != value:
            return f"Tool '{name}' {key}_hint mismatch: {actual[key]} != {value}"
    if _hint(ann, "open_world_hint", "openWorldHint") is not True:
        return f"Tool '{name}' must be annotated openWorldHint=True"
    confirm = (tool.parameters.get("properties") or {}).get("confirm")
    if name in CONFIRM_TOOLS:
        if not confirm or confirm.get("type") != "boolean" or confirm.get("default") is not False:
            return f"Tool '{name}' must take confirm: bool = False"
    elif confirm is not None:
        return f"Tool '{name}' takes confirm but is not a confirm-gated tool"
    return None


async def _listed(server: Any) -> dict[str, Any]:
    return {t.name: t for t in await server.list_tools()}


async def verify_contracts() -> int:
    default = await _listed(mcp)
    print(f"[*] Default server lists {len(default)} tools (read-only, SUNRUN_READONLY=1)")
    if set(default) != DEFAULT_TOOLS:
        print(f"[x] Error: default tools differ: {sorted(set(default) ^ DEFAULT_TOOLS)}")
        return 1

    saved = settings.READONLY
    settings.READONLY = False
    try:
        for profile, expected in PROFILE_TOOLS.items():
            listed = await _listed(create_server(profile=profile))
            print(f"[*] Profile {profile}: {len(listed)} tools")
            if set(listed) != expected or len(listed) != PROFILE_COUNTS[profile]:
                missing = sorted(expected - set(listed))
                unexpected = sorted(set(listed) - expected)
                print(f"[x] Error: {profile} missing {missing}, unexpected {unexpected}")
                return 1
            for tool in listed.values():
                problem = check_tool(tool)
                if problem:
                    print(f"[x] Error: {problem}")
                    return 1
    finally:
        settings.READONLY = saved

    print(
        f"[✓] All tool contracts verified: {len(EXPECTED_TOOLS)} tools, "
        f"{len(PROFILE_TOOLS)} profiles, {len(CONFIRM_TOOLS)} confirm-gated writes."
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(verify_contracts()))
