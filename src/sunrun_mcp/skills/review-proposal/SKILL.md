---
name: review-proposal
description: Read a Sunrun proposal, its asset information, and its attached documents.
metadata:
  mcp-profiles: read-only full sales-ops project-ops workorder-ops
  mcp-tools: sunrun_proposal_get sunrun_proposal_assets_get sunrun_proposal_documents_list
---

# Review a proposal

Use this skill on any profile: `read-only`, `full`, `sales-ops`, `project-ops` or `workorder-ops`. The server selects its profile from `SUNRUN_MCP_PROFILE`.

1. Call `sunrun_proposal_get` with the proposalId.
2. Call `sunrun_proposal_assets_get` with the same proposalId.
3. Call `sunrun_proposal_documents_list` with the same proposalId.
4. Summarize the proposal, its assets and the documents. These tools only read; nothing is changed.
