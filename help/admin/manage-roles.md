---
title: "Manage Roles"
audience: tenant-admin
area: Admin
updated: 2026-12-13
---

![Admin panel — user detail with the Role dropdown open.](../assets/screencaps/admin-role-dropdown.png)

## What this covers

Choose a workspace role when you create or edit an account. Grant project or model access separately.

## Role overview

**Member** (`member`) needs a grant to work with a project or model. **Tenant Admin** (`tenant_admin`) manages workspace users and has administrative access across the workspace. **Model Technical** (`model_technical`) selects a technical audience without granting project permissions.

System Admin manages the installation separately. Modeller and Viewer (also called Analyst) describe project or model access.

## The `model_technical` audience role

The technical persona controls which columns and data tags a user sees. Project and model roles determine what the user can do.

Use it for engineers and data stewards who need to see technical column detail that business personas hide. You set it two ways:

- **Per user** — in Project configuration → Users & Access, set the user's role to `model_technical`.
- **By SSO group** — map an identity-provider group to `model_technical` in Group Mappings, so members of that group inherit the technical persona automatically.

Because it confers no project access by itself, a `model_technical` user still needs an applicable project or model grant to reach a project at all. See [Configure personas](../modelling/configure-personas.md) for how the technical persona is defined and [Group mappings](group-mappings.md) for the SSO route.

**Database error messages.** When the database behind a model refuses a query, everyone sees a plain explanation and the database's error code (for example "Source error code 42803"). People who have the model's technical persona (administrators, Modellers, and users given the technical persona) also see the database's own message, word for word, so they can find and fix the problem. They see it on every query on that model, even when they did not pick the technical persona for that query. Data errors that can contain individual record values show only the explanation and error code, so a diagnostic message cannot reveal records excluded by row security. The full database message is always saved in the query log for administrators.

---

## Role capabilities reference

Viewer (`viewer`) and Model Viewer (`model_viewer`) are read-only roles. Modeller (`modeler`) adds authoring rights. A project Admin (`admin`) can also manage access to that project. Project administration grants no authority to manage workspace accounts.

## Changing a user's workspace role

In **Project configuration → Users & Access**, edit the account, choose the new **Role** and select **Save**. Changing the workspace role invalidates existing sessions immediately. The user must sign in again.

## Workspace-level vs. project-level access

Creating a project grants its creator project-wide Admin access. An empty access list grants nothing. Other workspace members need a direct grant or an applicable group grant. A Tenant Admin of the workspace can restore access if the project loses its administrator. A System Admin session belongs to the installation and cannot change project access inside a workspace; to recover a workspace’s Tenant Admin account, see [Manage Users](manage-users.md).

## Assigning project-level access

As a tenant administrator, open **Project configuration → Users & Access** and select **Grant access**. Choose the user and role, set **Scope** to **Project-wide (all models)** and save. To limit a grant to one model, select that model instead. See [Model-Scoped RBAC](rbac-model-scoped.md).

Viewers and Model Viewers can list version numbers, authors and save times. Reading save summaries, inspecting snapshots and comparing versions require Modeller access or higher for the model. Modellers can also save, deploy and undeploy. Reverting requires Admin access for the model. See [Save and version a model](../modelling/save-and-version-a-model.md).

## Every project keeps a project admin

To revoke or lower a project admin's role, another active user must hold project-wide admin access. If the other user's access comes from an SSO group, Tessallite checks their current membership and group mapping. During a directory outage, grant project-wide admin access directly to another active user before removing the original grant. If a project has lost its admin, a tenant administrator can restore one.

---

## Related

- [Manage Users](manage-users.md)
- [Workspace Settings](workspace-settings.md)
- [Roles and Permissions (concepts)](../concepts/roles-and-permissions.md)

---

← [Manage Users](manage-users.md) | [Home](../index.md) | [Model-Scoped RBAC →](rbac-model-scoped.md)
