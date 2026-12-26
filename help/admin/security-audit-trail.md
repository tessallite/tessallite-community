---
title: "Security Audit Trail"
audience: tenant_admin
area: admin
updated: 2026-12-12
---

## Reading the security audit trail

As a tenant administrator, open **Project configuration → Security Audit**. Select **Filtered queries** to inspect query log records with recorded security rules. Use the model ID filter to narrow the list. Each row represents a query and can include multiple rules. The report does not reconstruct individual rows returned to the user.

Choose another activity type to review row-security bypasses or changes to row policies, personas, data tags and model access policies. These views use tenant audit events. Project access alone does not grant access to these records.

## API access

`GET /api/v1/admin/security-audit` returns `items` and `total`. Filter by `model_id` (UUID) and inclusive timestamps `from` and `to`. The default `limit` is 50, with a range of 1 to 200. The `offset` starts at 0.

Each item includes `query_log_id`, `model_id`, `user_identity`, `protocol`, `route_type`, `security_rules_applied` and `created_at`. For policy changes and bypass events use `GET /api/v1/admin/audit-events`. See [Audit Log](audit-log.md).

## Retention

Tenant audit events default to **365 days** (`audit.retention_days`). Filtered queries follow query log retention, which defaults to **90 days** (`query_log.retention_days`).

Only a system administrator can change these periods. Open **System Admin → Workspaces → Audit and query log settings** for the workspace. Each period accepts at least 30 days or 0 for indefinite retention.

## Related

- [Configure Row Security](../modelling/configure-row-security.md)
- [Manage Roles](manage-roles.md)

---

← [Webhooks](webhooks.md) | [Home](../index.md) | [Refresh SLA Declarations →](scheduler-sla.md)
