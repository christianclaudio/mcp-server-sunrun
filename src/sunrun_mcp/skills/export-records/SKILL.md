---
name: export-records
description: Export Sunrun records with one read-only SOQL query and page through every result.
metadata:
  mcp-profiles: read-only full sales-ops project-ops workorder-ops
  mcp-tools: sunrun_export_query sunrun_export_next
---

# Export records

Use this skill on any profile: `read-only`, `full`, `sales-ops`, `project-ops` or `workorder-ops`. The server selects its profile from `SUNRUN_MCP_PROFILE`.

1. Write one SOQL `SELECT` on `Lead`, `Project__c`, `Opportunity` or `ServiceContract`. Do not use subqueries, comments or semicolons.
2. Set `LIMIT` from 1 to 2000, or leave it out to get 200 records.
3. Call `sunrun_export_query` with the query.
4. While `done` is false, call `sunrun_export_next` with the `nextRecordsUrl` of the last page.
