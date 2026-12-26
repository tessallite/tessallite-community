---
title: "Model-Scoped RBAC"
audience: tenant_admin
area: admin
updated: 2026-12-12
---

## What this covers

Model-scoped RBAC lets you grant a user a different access level on a specific model than they have at the project level. This page explains the binding hierarchy, the fallback rules, and when model-scoped bindings are the right tool.

## The binding hierarchy

A human Tenant Admin passes project role checks in their own workspace without a binding. A System Admin session belongs to the installation, not to a customer workspace, so it does not reach a workspace’s projects. For other workspace users, Tessallite checks the model grant first for a model operation, then falls back to the project grant if there is no model grant.

A model grant alone gives no project-wide authority. Without an applicable grant the role check returns HTTP 403, even when the project has no bindings. See [Manage Roles](manage-roles.md).

## Why model-scoped bindings exist

The typical use case is a project with multiple models where different teams own different models:

- The Data Engineering team needs `modeler` rights on the raw-data model but should be `viewer` only on the marketing attribution model.
- An external partner can be granted `viewer` on one model without having any access to the rest of the project.
- A model under active development can be scoped to `modeler`-only access while all other models in the project remain available to viewers.

Without model-scoped bindings, you would need a separate project per team — duplicating connections, targets, and shared dimension definitions.

## Creating a model-scoped binding

As a tenant administrator, open **Project configuration → Users & Access → Grant access**. Select the user and role, choose the model under **Scope** and save.

As a project Admin, you can also grant access through the API. For a model grant, send the user’s identity and model ID. Omit `model_id` for a project-wide grant.

```
POST /api/v1/projects/{project_id}/access
{
  "user_identity": "<user email>",
  "role": "modeler",
  "model_id": "<model UUID>"
}
```

## Revoking a model-scoped binding

Delete the model grant by its binding ID. Any remaining project grant then applies to that model as well.

```
DELETE /api/v1/projects/{project_id}/access/{binding_id}
```

## Interaction with row security and personas

Model-scoped bindings control which CRUD operations a user can perform on model metadata. They do not affect which rows the user sees in queries. Row security and persona restrictions apply independently of the binding level.

## Roles reference

`viewer` and `model_viewer` give read access. `modeler` adds editing rights. `admin` allows administrative operations within the granted scope. Only a project-wide Admin grant gives a member authority to manage project access.

## Related

- [Manage Roles](manage-roles.md)
- [Configure Row Security](../modelling/configure-row-security.md)
- [Project Settings](project-settings.md)

---

← [Manage Roles](manage-roles.md) | [Home](../index.md) | [Workspace Settings →](workspace-settings.md)
