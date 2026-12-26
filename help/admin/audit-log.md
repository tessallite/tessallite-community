---
title: "Audit Log"
audience: tenant-admin
area: Admin
updated: 2026-12-12
---

# Audit Log

## What this covers

System administrators can open System audit log in System Administration for platform actions, including tenant changes and restarts. This log is separate from tenant activity. Both views use local time, include the entire To minute and pause automatic refresh on later pages. CSV exports warn when the newest 10,000 matches omit older events.

The audit log records a trail of significant actions across the tenant: who did what, when, and to which object. This page explains what is logged, how to configure the logging level, how to search and export the log, and how to set a retention policy.

---

## Why audit logging matters

Compliance and governance require a record of material changes to data models, user accounts, security rules, and platform settings. Without an audit trail, investigating an incident means sifting through service logs or guessing from database state. The audit log gives tenant administrators a single, searchable, exportable record of every significant action, anchored to the actor who performed it.

Beyond compliance, the audit log is a diagnostic tool. When a model behaves unexpectedly after a settings change, the log shows exactly which setting was changed, by whom, and when — without needing shell access.

---

## What is logged

Events fall into six categories. Each event records the actor (email), the action performed, the target object (type, ID, and display name), a severity level, a JSONB detail payload with action-specific context, and the actor's IP address when available.

| Category | Example actions |
|---|---|
| Model lifecycle | `model.create`, `model.deploy`, `model.undeploy`, `model.revert`, `model.delete` |
| Connections | `connection.create`, `connection.update`, `connection.delete` |
| Users | `user.create`, `user.delete`, `user.role_change`, `user.password_reset` |
| Security | Row-security rule create/update/delete, persona changes |
| Settings | Tenant, project, and model setting changes |
| Refresh SLAs | `refresh_sla_config.create`, `refresh_sla_config.update`, `refresh_sla_config.delete` |
| Notification routes | `notification_route.create`, `notification_route.update`, `notification_route.delete` |
| Authentication | `auth.login_success`, `auth.login_failure` |

Refresh-SLA and notification-route changes are recorded at **warn** severity, with the project, the target object, and the fields that changed. For notification routes the audit detail deliberately **omits the channel configuration**, so email recipient addresses are never written into the audit log.

---

## Audit log level

The `audit.log_level` tenant setting controls which events are recorded. The four levels form a hierarchy — each level includes everything in the levels above it:

- **off** — optional events are disabled. Required events, including changes to audit policy, are still recorded.
- **critical** — authentication failures, security changes, and destructive actions (deletes, undeploys, reverts).
- **warn** — adds model deploy/undeploy, user CRUD, and settings changes.
- **info** (default) — adds all remaining CRUD, query execution logging, and connection changes.

In **System Admin → Workspaces**, open **Audit and query log settings** for the workspace. Only a system administrator can change the level or retention. The level applies to new events after the change is saved. The dialog loads the saved values when it opens. A refresh keeps your edits and pauses saving. If the refresh fails, select **Retry** in the error message. If a refresh finds a saved value that conflicts with your unsaved edit, choose **Use saved value** or **Keep my edit** to resolve the conflict.

Choose your level based on compliance requirements. Most organisations start with `info` and tighten to `warn` or `critical` only if storage or noise becomes a concern. Setting `off` is appropriate only for development environments where no compliance obligation exists.

---

## Viewing the audit log

Navigate to *Admin > Audit Log*. The page is available to tenant administrators only.

In the project setup drawer, open **Security Audit** and choose a security
activity. **Filtered queries** supports a model ID filter. The other views show
tenant audit records for row policy, persona, data tag and model access policy
changes, or for row-security bypass. Bypass records show the persona and the
number of rules skipped when available. A bypass flag that skipped no rules
has its own label.

### Filter bar

Five filters narrow the results:

- **Actor email** — enter the full address. The match ignores case.
- **Action** — exact match against the action string (e.g., `model.deploy`).
- **Target type** — filter by object category (`model`, `user`, `connection`, `setting`).
- **Severity** — `info`, `warn`, or `critical`.
- **Date range** — `from` and `to` dates (both inclusive).

Filters combine with AND logic. Clear a filter to remove it.

### Results table

Each row shows:

| Column | Content |
|---|---|
| Timestamp | When the event occurred (local time). |
| Actor | Email of the user or "system" for automated actions. |
| Action | The action string. |
| Target | Object type and display name. |
| Severity | Colour-coded chip. |
| Detail | Expandable — click to see the full JSONB payload. |

The table paginates. The API defaults to 50 events per page and accepts limits from 1 to 500.

### CSV export

Select **Export CSV** to download up to the 10,000 most recent matching events. A final notice row indicates truncation. Narrow the date range to retrieve older results. The `detail` column contains the Python text representation of the object, which can use single quotes. Empty details produce a blank cell. Use the list API for structured JSON.

---

## Retention

The `audit.retention_days` tenant setting controls how long events are kept:

- Default: **365 days**.
- Minimum: **30 days**.
- Set to **0** for indefinite retention (events are never auto-deleted).

A daily scheduler job (`audit_purge`) deletes events older than the retention threshold. The job runs once per day per tenant.

Each committed deletion batch writes an `audit.purge` event with the job, retention period, cutoff, number of events deleted in that batch and result (`batch_committed` or `batch_limit_reached` if older records remain at the limit). A separate run summary reports the total deleted and `complete` or `batch_limit_reached`. On error the job tries to record `failed` with the committed total. Do not add summary and batch counts together.

Saving a shorter retention period leaves existing events in place until the next daily cleanup runs.

---

## API reference

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/api/v1/admin/audit-events` | List events (paginated, filterable by `actor_email`, `action`, `target_type`, `severity`, `from_date`, `to_date`, `limit`, `offset`) |
| GET | `/api/v1/admin/audit-events/export` | CSV download with the same filter parameters |

Both require `tenant_admin` role.

---

## Best practices

- **Start with `info` level.** You can always tighten later. Starting restrictive means you miss the events you did not know you needed.
- **Set retention to match your compliance window.** If your organisation requires 2 years of audit records, set `audit.retention_days` to 730.
- **Export periodically.** For long-term archival, schedule a CSV export to your document management system. The audit log is not a permanent archive — it lives in the tenant's meta schema and is subject to retention policy.
- **Review after security incidents.** Filter by `severity=critical` and the incident timeframe to see authentication failures and security changes.

---

## Related

- [Workspace Settings](workspace-settings.md)
- [Manage Users](manage-users.md)
- [Manage Roles](manage-roles.md)

---

← [Model Configuration](model-configuration.md) | [Home](../index.md) | [Query Log →](query-log.md)
