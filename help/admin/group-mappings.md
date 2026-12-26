---
title: "SSO Group Mappings"
audience: tenant-admin
area: admin
updated: 2026-12-05
---

![Live SSO Group Mappings administration screen.](../assets/screencaps/group-mappings.png)

## What this covers

SSO group mappings translate identity-provider groups into Tessallite workspace and project roles. They are evaluated when a user signs in through SAML, OIDC or LDAP, allowing access to follow the user's IdP group membership instead of being managed only by local Tessallite user records.

The project settings drawer shows and manages mappings for the open project. Use the tenant administration page to manage tenant-wide mappings. The **Tenant administrator** role requires confirmation because it grants administration of the tenant and every project.

## What a mapping contains

| Field | Meaning |
|---|---|
| Provider group | Group name or claim value received from the identity provider. |
| Workspace | Tenant workspace where the mapping applies. |
| Project | Required for `modeler`. An `admin` mapping with a blank project grants workspace administration. Leave the project blank for `model_technical`. A `viewer` or `model_viewer` mapping with a blank project grants that audience label only and no project access; the screen asks you to confirm it. Project access follows project bindings. |
| Role | Choose `admin`, `viewer`, or `model_viewer` for either scope. Choose `modeler` for a project or `model_technical` for the workspace. A project `model_viewer` binding opens Model Builder read-only. |

### Mapping a group to `model_technical`

Besides the three access roles, you can map an IdP group to `model_technical`. This is an *audience* role: it does not grant project permissions, it gives everyone in that group the **technical persona** by default, so column-level security and data tags show them the technical view of the data. Use it for an "engineers" or "data platform" IdP group that should always see technical column detail. Because `model_technical` confers no access by itself, those users still need a `viewer`/`modeler`/`admin` mapping (or a local project binding) to actually reach a project. See [Manage roles](manage-roles.md) and [Configure personas](../modelling/configure-personas.md).

## How mappings are applied

On SSO login, Tessallite reads the configured group claim and looks up matching
mappings. A workspace mapping can set the role on the account. A project
mapping creates or updates an SSO-managed access binding for that project.
When the identity provider confirms the group is gone, the next sign-in
removes the stale SSO-managed project binding. Manually assigned bindings
are managed separately. See [where privileges come from](../modelling/configure-row-security.md#where-privileges-come-from)
for the difference between the directory claim, the saved grant and the JIT
default for new accounts.

### Who is let in

A user's first sign-in through SAML, OIDC or LDAP is refused ("External identity is not admitted
to this tenant") unless at least one of their groups matches a mapping, workspace or project.
Map every group whose members should reach Tessallite; a group that only labels people for row
rules does not let them in. Each external account signs in through one provider only. Once
Tessallite has created the account, that provider's user is admitted again even when no mapped
group remains. Use separate accounts when testing multiple providers in the same workspace.

### Group names by protocol

Enter the provider group exactly as the sign-in delivers it. SAML and OIDC send the value of the
group attribute or claim, often a short name such as `Sales-Authors`. For LDAP, match the values
returned by the attribute configured in `LDAP_GROUP_ATTRIBUTE`. In a default Active Directory
setup, `memberOf` returns distinguished names such as `CN=Sales-Authors,OU=Groups,DC=example,DC=com`.
Map the returned values for the groups that should receive access.

### When the provider sends no group list

Tessallite removes SSO-derived access only when the provider confirms the groups. Some identity
providers leave the group claim out entirely when a user belongs to no group, rather than sending
an empty list. Tessallite treats a missing claim as "no information" and keeps the user's
current roles. To take access away from such a user, remove the mapped group while they still
belong to another group, or disable the account. Before revoking access from or deactivating the
last active tenant administrator, establish another active tenant administrator.

### Keeping a project administrator

Changing a project `admin` mapping to another role, or deleting it, is refused when the
change would leave the project with no active administrator. Members of the group count as
administrators while their last sign-in or the directory gives them the project `admin`
role. When the directory cannot confirm a member's groups, for example during an outage,
that member may still be an administrator, so the change is also refused unless another
active administrator is confirmed. Grant `admin` to another active user on the project
first, then change the mapping.

The same rule applies at sign-in. When a member's groups no longer give them the project
`admin` role and no other active administrator remains, the sign-in keeps their admin binding
and the audit log records the refused change. A project `modeler` mapping also replaces the
member's `model_viewer` grants in that project, as granting Modeller on the access screen does.

## Worked example

Map the directory group `Sales-Authors` to `modeler` on the Sales project.
When a group member signs in through SSO, their Sales binding lets them edit
Sales models. They need a separate binding to edit models in another project.
If they cannot edit Sales, check that the identity provider sent
`Sales-Authors`, the mapping names Sales, and a manual binding is not already
setting their access there.

## Good practice

Use narrow IdP groups that match business responsibilities. Avoid mapping broad groups such as "all employees" to modeler or admin roles. Review mappings alongside [Project Settings](project-settings.md), [Manage Users](manage-users.md), and [Audit Log](audit-log.md) when investigating access issues.

## Related

- [SSO Configuration](sso-configuration.md)
- [Manage Roles](manage-roles.md)
- [Model-Scoped RBAC](rbac-model-scoped.md)
- [Security Audit Trail](security-audit-trail.md)

---

← [SSO Configuration](sso-configuration.md) | [Home](../index.md) | [Webhooks →](webhooks.md)
