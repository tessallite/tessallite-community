---
title: "Query Log"
audience: tenant-admin
area: Admin
updated: 2026-05-18
---

# Query Log

## What this covers

The query log records every SQL, DAX, and MDX query that flows through the Tessallite gateway and query-router. This page explains what information is captured, how to filter and search the log, how to export it as CSV, and how to configure retention.

---

## Why query logging matters

The query log serves three audiences:

- **Administrators** need to know which users are running queries, how often, and whether those queries are hitting aggregates or falling through to the source database.
- **Modellers** use their own query activity to identify slow queries and discuss acceleration with the tenant administrator.
- **Security teams** need a record of which data was accessed, by whom, and whether row-level security rules were applied.

Without a query log, diagnosing a slow PivotTable refresh or an unexpected data access means searching raw service logs. The query log gives each user a filterable view appropriate to their access.

---

## What is captured

Each query log entry records:

| Field | Description |
|---|---|
| Timestamp | When the query was received. |
| User identity | The effective security identity, including a simulated identity when an administrator uses simulate-as. |
| Actor identity | The authenticated caller, recorded separately in the API and CSV export. Query activity belongs to this caller. |
| Protocol | `jdbc`, `xmla`, `rest`, or `internal`. |
| Raw query | The original SQL, DAX, or MDX text. |
| Route type | How the query was served: `source` (direct to database), `aggregate` (hit a pre-built aggregate), `pocket` (hit a pocket table), `named_query` (a materialised Named Query table), or `composite` (an answer combined across fact groups or models). A combined answer is logged as its own line plus one line per part, each part with its own route. |
| Served | Shown in Diagnostics: **Hit** (a ready table served it), **Miss** (the source served it), **Cache** (re-served from the short-term cache). A combined answer is **Hit** when every part was served without the source, **Partial** when some were, and **Miss** when none were. An unrecognised outcome appears as Unknown. Combined-answer lines are left out of Model Health and usage statistics, which count their parts. |
| Status | `success` or `error`. |
| Error type | If the query failed: `timeout`, `result_too_large`, `parse_error`, `auth_error`, etc. |
| Execution time | Wall-clock milliseconds from receive to response. |
| Rows returned | Number of result rows. |
| Rewritten query | If the query-router rewrote the SQL (e.g., to target an aggregate), the rewritten version. |
| Query fingerprint | A normalised hash of the query structure, used to group similar queries. |

---

## The internal execution log

Besides the query log, the query service keeps an internal execution log in the `tessallite_runtime` database: one record for each answered query, used by the system for its own bookkeeping. It is written on a best-effort basis. An answer is returned whether or not its record could be written, so the log can never stop a query.

There is no screen and no API for reading these records. To see what ran, who ran it and how it was served, use the query log on this page. Query-log retention and CSV export do not touch the internal log; its records are removed after 30 days by default.

---

## Accessing the query log

Open any model in the Explorer. The Diagnostics panel appears in the lower section. Select the **Query Log** tab.

The query log is scoped to the current project. Users with project access see only their own query activity, including the original query, route, status and timings. The user filter narrows this activity; it never grants access to another user’s records. MCP query history uses the same access rules. Simulate-as activity belongs to the administrator who submitted it, including failed queries. Activity belongs to the original account even if a new account is created with the same email. Records that lack verified account ownership, including older records that stored only an email, are available only to tenant administrators.

Tenant administrators can see all users’ activity in the project and its full diagnostics. For other users, rewritten source SQL, applied row-security rules, detailed errors and aggregate or pocket IDs are withheld. CSV export, stored route traces and miss logs require tenant administrator access.

---

## Filtering

All selected filters apply together.

| Filter | Behaviour |
|---|---|
| **From / To** | Date-time range. Only queries within this window are shown. |
| **User** | Partial text match against the user identity field. |
| **Client** | Choose Unlabelled JDBC or XMLA to see wire queries with no recorded client kind. The same filter applies to CSV exports. |
| **Status** | Dropdown: All, Success, Error. |
| **Route** | Dropdown: All, Source, Aggregate, Pocket. |
| **Error type** | Available via the API: exact match against the error type field. |
| **Model** | Available via the API: filter to a single model within the project. |

Type a date range and press Enter or click away to apply. Text filters apply as you type with a short debounce.

---

## Viewing query details

Click any row to open the detail dialog. Available details depend on your access:

- Status, route type, protocol, execution time, and rows returned as badges.
- The user identity (if present).
- The full original query text.
- The rewritten query (if the query-router rewrote it).
- Error type and error detail (for failed queries).
- Aggregate or pocket ID (if the query hit a cached result).
- The query fingerprint.


## Field surface

The **Field surface** tab in Diagnostics lists the measures, dimensions and hierarchies that the persona and fact group selected in the Model Builder header can use on the deployed model, as the model service binds them. Fields hidden from that persona are not listed; their count is shown instead. Deploy the model first.

---

## CSV export

Tenant administrators can click the download icon in the toolbar to export the current filtered view as a CSV file. The table shows 100 matches per page. From and To use local time and include the selected minutes. CSV exports contain up to the newest 50,000 matching rows across all pages. The page and the last CSV line indicate when older results were omitted. Narrow the date range to retrieve them. The columns are listed below.

`created_at`, `user_identity`, `protocol`, `raw_query`, `route_type`, `status`, `error_type`, `execution_ms`, `rows_returned`, `query_fingerprint`

Use the filters to narrow the export before downloading. For large tenants with millions of queries, apply a date range to keep the export manageable.

---

## Retention

The `query_log.retention_days` tenant setting controls how long query logs are kept:

- Default: **90 days**.
- Minimum: **30 days**.
- Set to **0** for indefinite retention (logs are never auto-deleted).

A daily scheduler job (`query_log_purge`) deletes query log entries and their associated route log entries older than the retention threshold. The job runs once per day per tenant at 05:30 UTC.

In **System Admin → Workspaces**, open **Audit and query log settings** for the workspace and save **Query log retention**. Only a system administrator can change it. The next daily cleanup uses the saved period.

---

## API reference

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/api/v1/projects/{project_id}/logs/queries` | List query logs (paginated). Params: `model_id`, `status`, `error_type`, `route_type`, `user_identity`, `date_from`, `date_to`, `page`, `page_size`. |
| GET | `/api/v1/projects/{project_id}/logs/queries/export` | CSV download with the same filter parameters. |
| GET | `/api/v1/projects/{project_id}/logs/misses` | List query miss logs (cache misses tracked by the optimizer). |

All endpoints require authentication and project membership.

---

## Best practices

- **Review the hit/miss ratio regularly.** A high miss rate means queries are bypassing aggregates and hitting the source database directly. Use the route filter to isolate misses and check whether the optimizer has candidates queued.
- **Export before retention purges.** If you need query logs for capacity planning or billing, schedule a periodic CSV export. The query log is not a permanent archive.
- **Use the user filter for access reviews.** Filter by a specific user to see what data they queried and when.
- **Set retention to match your needs.** 90 days is sufficient for most operational use. Extend to 365 for compliance-heavy environments.

---

## Related

- [Audit Log](audit-log.md) -- platform action audit trail (separate from query execution logs)
- [Workspace Settings](workspace-settings.md)

---

<- [Audit Log](audit-log.md) | [Home](../index.md) | [Alert Configuration ->](alert-configuration.md)
