---
title: "API Reference"
audience: modeller
area: Integrations
updated: 2026-12-15
---

## What this covers

REST API endpoint reference for Tessallite. Protected requests use a Bearer access token or session cookie. See [API Authentication](api-authentication.md) for credential and role details.

Append workspace, project and model paths to the model service base URL `http://HOST:3000/api/v1`. Aggregate refresh uses the scheduler base URL `http://HOST:3000/scheduler/api/v1`. For HTTPS installations, replace `http://HOST:3000` in every example with your published HTTPS origin.

> REST API endpoint paths are subject to change between major versions. Check release notes when upgrading across major versions.

---

## Health

| Method | Path | Auth required | Description |
|--------|------|---------------|-------------|
| `GET` | `http://HOST:3000/health` | No | The frontend checks the model service, query router and gateway. It returns HTTP 200 with status `ok` or HTTP 503 with status `degraded`. |

---

## Workspaces

These operations require a System Admin. The API calls them tenants and uses the workspace slug as `tenant_id`.

| Method | Path | Auth required | Description |
|--------|------|---------------|-------------|
| `GET` | `/tenants` | System Admin | List all workspaces |
| `POST` | `/tenants` | System Admin | Create a workspace. Body: `{"slug":"acme","display_name":"Acme Corp"}` |
| `GET` | `/tenants/{tenant_id}` | System Admin | Get workspace details |
| `DELETE` | `/tenants/{tenant_id}` | System Admin | Delete workspace (irreversible — removes all projects, models, and aggregates) |

---

## Projects

The authenticated session or token identifies the workspace. A model grant can make a project visible in the list without granting project-wide access. Project-wide Admin access permits deletion even without the Tenant Admin role. Service identities cannot list projects. Embedded callers need `explore` for the project list and see only projects within their token’s project and model scope. A chat client lists the same projects, with their names only, from `/projects/chat`, which needs `chat` instead of `explore`.

Project creation and aggregate refresh have no parameter that selects a workspace: they run in the workspace of the session that calls them. Sign in to that workspace with the role the table names. The System Admin manages the installation; a System Admin session belongs to the installation, not to a customer workspace, so it cannot create a project or refresh an aggregate in one.

| Method | Path | Auth required | Description |
|--------|------|---------------|-------------|
| `GET` | `/projects` | Authenticated user | List only projects visible to the caller |
| `GET` | `/projects/chat` | Authenticated user; embedded callers need `chat` | List the projects visible to the caller, with their names only, for choosing a project in chat |
| `POST` | `/projects` | Tenant Admin of the workspace | Create a project in the caller’s workspace |
| `GET` | `/projects/{project_id}` | Project-wide Viewer or higher | Get project details |
| `DELETE` | `/projects/{project_id}` | Project-wide Admin | Delete the project and its models and aggregates |

---

## Aggregates and diagnostics

For model operations, a model-specific grant takes precedence over the project role.

| Method | Path | Auth required | Description |
|--------|------|---------------|-------------|
| `GET` | `/projects/{project_id}/models/{model_id}/aggregates` | Viewer or higher | List aggregates for the model |
| `POST` | `http://HOST:3000/scheduler/api/v1/scheduler/trigger/refresh` | Tenant Admin of the aggregate’s workspace, or Modeller or higher on its model | To refresh an aggregate in the caller’s workspace, send its UUID as `aggregate_id` in the JSON body. The optional `mode` defaults to `full` and also accepts `incremental`. A System Admin session cannot refresh a workspace’s aggregate. |
| `POST` | `/projects/{project_id}/models/{model_id}/validate` | Modeller or higher | Check model structure for violations and warnings |

---

## Model definition

| Method | Path | Auth required | Description |
|--------|------|---------------|-------------|
| `GET` | `/projects/{project_id}/models/{model_id}/export` | Modeller or higher | Export the model definition |

---

## Headless API (query-router)

The headless API accepts and returns JSON. Embedded callers need `query` to run queries and `explore` to browse models and fields. Base URL for headless: `http://HOST:3000/query-router/api/v1/headless`.

| Method | Path | Auth required | Description |
|--------|------|---------------|-------------|
| `POST` | `/query` | JWT | Execute a semantic query. Body: `{project_id, model_id, measures, dimensions, filters, measure_filters, limit, offset, order_by, persona_id}`. `offset` above 0 needs `order_by`; see [Headless API](headless-api.md). Returns `{columns, column_descriptors, rows, page_row_count, total_rows, row_limit, has_more, complete, security_rules_applied, query_id, route, receipt_id, part_receipt_ids}`. |
| `GET` | `/models` | JWT | List models the caller can access. |
| `GET` | `/models/{model_id}/measures` | JWT | List measures in a model with name, display_name, format, aggregation_type, variant_kind. |
| `GET` | `/models/{model_id}/dimensions` | JWT | List dimensions in a model with name, display_name, is_time_dim. |
| `GET` | `/models/{model_id}/hierarchies` | JWT | List visible hierarchies. |
| `GET` | `/models/{model_id}/joins` | JWT | List visible joins. |

The query endpoint allows 100 requests per minute per authenticated user within a tenant by default. Set `HEADLESS_RATE_LIMIT` to change it. A successful query includes `X-RateLimit-Remaining`. A `429` response includes `Retry-After` and `X-RateLimit-Remaining: 0`. Model and field browsing uses no query allowance.

See [Headless API](headless-api.md) for full documentation with worked examples.

---

## Related

- [API Authentication](api-authentication.md)
- [Headless API](headless-api.md)
- [Supported Data Sources](supported-data-sources.md)
- [Common Errors](../troubleshooting/common-errors.md)

---

← [API Authentication](api-authentication.md) | [Home](../index.md) | [Headless API →](headless-api.md)
