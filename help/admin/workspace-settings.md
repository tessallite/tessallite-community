---
title: "Workspace Settings"
audience: tenant-admin
area: Admin
updated: 2026-12-22
---

# Workspace Settings

## What this covers

Open Tenant settings in the account menu to manage users, branding, identity providers and embed tokens for the entire workspace, even before creating a project.

- **Project-level** — connections, LLM provider bundles and the conversational agent — lives in the project settings (the gear beside the project name).
- **Model-level** — aggregate cron, optimizer knobs, pocket / predictive policy, per-model ceilings — lives in the settings of the model (**More**, then **Settings**).
- **System-level** — scheduler cadences, gateway timeouts, rate limits, source-DB fallbacks, Spark Thrift, XMLA session cache — lives in the System Configuration screen (system admin only).

Workspace identity (display name, slug) and workspace deletion are managed by a system admin from System Administration.

SSO (SAML/OIDC) can be configured per workspace from the project drawer **Identity provider** section without restarting the process. Group-to-role mappings stay on the separate **SSO Mappings** section of the same drawer. The deployment still needs a trusted public origin (`PUBLIC_BASE_URL` or `CORS_ORIGINS`) so login redirects cannot be pointed at an attacker host.

## Where each setting lives

| Setting | Screen |
|---|---|
| Source / target connections (PostgreSQL, BigQuery, Hadoop / Spark) | Project settings, Connections |
| LLM provider bundles (OpenAI, Anthropic, Gemini, DeepSeek, GLM, Ollama) | Project settings, LLM |
| Conversational agent (brief, tone, safety, judge, webhook, retention) | Project settings, Conversational Agent |
| Default aggregate schedule | Model Configuration, Aggregates tab |
| AI optimizer sweep knobs | Model Configuration, AI Optimizer tab |
| Pocket-table behaviour | Model Configuration, Pocket tab |
| Predictive-aggregate thresholds | Model Configuration, Predictive tab |
| Per-model ceilings | Model Configuration, Limits tab |
| Query timeout, schema sync cadence, rate limits, Spark Thrift defaults | System Configuration |
| Workspace display name, slug, deletion | System Administration (system admin only) |
| SSO (SAML / OIDC overlay) | Tenant settings, Identity provider |
| SSO group mappings | Project settings, SSO Mappings |
| Embed token issuance and inventory | Tenant settings, Embed tokens |

## Related

- [Project settings](project-settings.md) — connections, AI providers and the conversational agent
- [Model configuration](model-configuration.md) — per-model overrides
- [System Configuration](../system-admin/system-configuration.md) — system-wide defaults
- [SSO Configuration](sso-configuration.md)
- [Create a Workspace](create-a-workspace.md)
- [Workspaces and Tenants (concepts)](../concepts/workspaces-and-tenants.md)

---

← [Model-Scoped RBAC](rbac-model-scoped.md) | [Home](../index.md) | [Project Settings →](project-settings.md)
