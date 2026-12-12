"""Server profiles and annotation-driven tool visibility.

A profile is one of two kinds; both coexist and both are selected with
``--profile`` / ``SUNRUN_MCP_PROFILE``:

* **Domain-mount profile** — ``domains`` names the domain sub-servers to mount.
  Use it when a job maps cleanly onto whole domains (``read-only``, ``full``).
* **Allowlist profile** — ``tools`` is an explicit set of client-visible tool names
  applied over the full mounted catalog. Use it for job-shaped profiles
  (``sales-ops``, ``project-ops``, ``workorder-ops``). Filtering is tools-only: prompts
  and resources stay.

``SUNRUN_READONLY`` (on by default) applies the read-only filter on every profile, so a job
profile lists its write tools only with ``SUNRUN_READONLY=0``.

``readonly=True`` keeps only tools whose MCP ``readOnlyHint`` annotation is ``True``.
The annotation is the single source of truth for read-only classification; a missing
annotation or ``readOnlyHint`` other than ``True`` counts as a write (fail closed).
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass

from fastmcp.server.transforms import GetToolNext, Transform
from fastmcp.tools import Tool
from fastmcp.utilities.versions import VersionSpec
from mcp.types import ToolAnnotations

ALL_DOMAINS: tuple[str, ...] = ("sunrun",)


@dataclass(frozen=True)
class Profile:
    """A named server profile: domain mounts or a tool-name allowlist."""

    name: str
    job: str
    domains: tuple[str, ...] = ALL_DOMAINS
    tools: frozenset[str] | None = None
    readonly: bool = False

    @property
    def is_allowlist(self) -> bool:
        """True when the profile is an explicit tool-name allowlist."""
        return self.tools is not None


READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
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
    }
)
"""The 10 read tools. Every job profile includes them, so each job can look records up."""

SALES_OPS_WRITES: frozenset[str] = frozenset(
    {
        "sunrun_lead_create",
        "sunrun_lead_update",
        "sunrun_proposal_submit",
        "sunrun_proposal_document_attach",
        "sunrun_credit_check_request",
    }
)
PROJECT_OPS_WRITES: frozenset[str] = frozenset(
    {
        "sunrun_milestone_submit",
        "sunrun_photo_proof_upload",
        "sunrun_meter_gateway_register",
        "sunrun_workorder_note_create",
    }
)
WORKORDER_OPS_WRITES: frozenset[str] = frozenset(
    {
        "sunrun_quote_submit",
        "sunrun_quote_decline",
        "sunrun_workorder_accept",
        "sunrun_workorder_decline",
        "sunrun_workorder_schedule",
        "sunrun_workorder_reschedule",
        "sunrun_workorder_submit",
        "sunrun_workorder_hic_schedule",
        "sunrun_workorder_redesign",
        "sunrun_workorder_note_create",
        "sunrun_photo_proof_upload",
    }
)

PROFILES: dict[str, Profile] = {
    profile.name: profile
    for profile in (
        # Domain-mount profiles
        Profile(
            name="read-only",
            job="Default: only the 10 tools annotated readOnlyHint=True.",
            readonly=True,
        ),
        # Allowlist (job-shaped) profiles; names are client-visible names. Their writes
        # also need SUNRUN_READONLY=0, or the read-only filter hides them.
        Profile(
            name="sales-ops",
            job="Sales: create and update leads, submit proposals, attach documents, credit check.",
            tools=READ_ONLY_TOOLS | SALES_OPS_WRITES,
        ),
        Profile(
            name="project-ops",
            job="Projects: milestone proof, photo proof, meter and gateway registration, notes.",
            tools=READ_ONLY_TOOLS | PROJECT_OPS_WRITES,
        ),
        Profile(
            name="workorder-ops",
            job="Work orders: quote and work order flow actions, notes and photo proof.",
            tools=READ_ONLY_TOOLS | WORKORDER_OPS_WRITES,
        ),
        Profile(
            name="full",
            job="Complete catalog; the only profile where Tool Search or Code Mode attach.",
        ),
    )
}

# Tools in no job (allowlist) profile. They stay reachable in ``full`` only.
# Tests require every tool in ``full`` to be in a job profile or listed here, so a new
# tool is placed on purpose.
FULL_ONLY_TOOLS: frozenset[str] = frozenset({"sunrun_webhook_register", "sunrun_webhook_test"})

READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


def get_profile(name: str) -> Profile:
    """Return the named profile or raise ``ValueError`` listing valid profiles."""
    key = name.lower()
    if key not in PROFILES:
        valid = ", ".join(sorted(PROFILES))
        raise ValueError(f"Unknown profile {name!r}; valid profiles: {valid}.")
    return PROFILES[key]


def validate_allowlist(profile: Profile, catalog: Collection[str]) -> frozenset[str]:
    """Return the profile allowlist, raising ``ValueError`` on any name not in ``catalog``."""
    allowlist = profile.tools or frozenset()
    unknown = sorted(allowlist - set(catalog))
    if unknown:
        raise ValueError(
            f"Profile {profile.name!r} allowlists tools not in the full catalog: "
            f"{', '.join(unknown)}."
        )
    return allowlist


def is_read_only_tool(tool: Tool | None) -> bool:
    """Return True only for a tool annotated ``readOnlyHint=True`` (fail closed)."""
    if tool is None or tool.annotations is None:
        return False
    return tool.annotations.read_only_hint is True


class ReadOnlyToolFilter(Transform):
    """Keep only tools annotated ``readOnlyHint=True``; other component types pass through."""

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [tool for tool in tools if is_read_only_tool(tool)]

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        tool = await call_next(name, version=version)
        return tool if is_read_only_tool(tool) else None


class ReadOnlyAnnotations(Transform):
    """Annotate named synthetic discovery tools as ``readOnlyHint=True``.

    FastMCP's synthetic discovery tools (``search_tools``; Code Mode ``search`` /
    ``get_schema``) ship without annotations. They only read the catalog, so the
    server marks them read-only to keep discovery usable under the read-only gate.
    ``call_tool`` / ``execute`` are deliberately not annotated: the gate classifies
    ``call_tool`` by the tool it proxies, and ``execute`` stays refused under readonly.
    """

    def __init__(self, names: Collection[str]) -> None:
        self.names = frozenset(names)

    def _annotate(self, tool: Tool) -> Tool:
        if tool.name not in self.names:
            return tool
        return tool.model_copy(update={"annotations": READ_ONLY_ANNOTATIONS})

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [self._annotate(tool) for tool in tools]

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        tool = await call_next(name, version=version)
        return None if tool is None else self._annotate(tool)
