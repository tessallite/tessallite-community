---
title: "Manage Users"
audience: tenant-admin
area: Admin
updated: 2026-12-13
---

![Admin panel Users tab listing tenant users.](../assets/screencaps/admin-users-tab.png)

## What this covers

This article covers all user management tasks available to a Tenant Admin: viewing the user list, adding new users, removing users, resetting passwords, and reading user details.

---

## Navigating to the user list

1. Sign in to your workspace.
2. In the account menu, choose **Tenant settings**.
3. Click the **Users** tab.

The Users tab lists email, username, role, role source and active status. To suspend an account, choose Edit user, turn off Active and save. To restore the account, turn Active back on. Project grants remain in the project drawer: **Project configuration → Users & Access** opens the same user list together with the grants for the selected project and its models.

---

## Adding a user

You create each account directly, set its first password, and pass the
credentials to the person yourself, because Tessallite sends no invitation
emails. They can also sign in through single sign-on -- see below.

1. On the **Users** tab, click **New user**.
2. Enter a username and the user's email address.
3. Type an initial password. It must meet the complexity rule shown under the
   field (see [Password rules](#password-rules) below); the **Save** button
   stays greyed out until it does.
4. Select the role to assign: Member (`member`), Tenant Admin (`tenant_admin`) or Model Technical (`model_technical`).
5. Optionally choose one or more **Personas** (see [Giving personas to a user](#giving-personas-to-a-user)).
6. Click **Save**, then give the email address and password to the new user so
   they can sign in. They can change their password later from the account menu, or a tenant administrator can reset it.

The `model_technical` choice is a special **audience** role rather than a permission level: it gives the user the Technical persona by default on every model, and grants no project access on its own. Pick it only for users who should see technical column detail; they will still need an applicable project or model grant to open a project. See [Manage roles](manage-roles.md) and [Configure personas](../modelling/configure-personas.md).

### Giving personas to a user

A [persona](../modelling/configure-personas.md) decides which measures, dimensions and rows of a model a person sees. The **Personas** field of the user form lists every persona of the workspace, grouped by project and model. Tick as many as the user needs and click **Save**. The **Personas** column of the Users table shows what you gave to each user.

- The personas you give here are added to the ones the user's role already gives through the persona's audience roles.
- One user can hold several personas, and one persona can be given to several users. Two members can therefore hold different personas.
- A user who holds several personas of one model chooses one when connecting: a catalogue in Excel, the database name in JDBC, or the persona picker in Tessallite.
- A persona gives no project access. The user still needs an access grant on the project or model.
- A change applies to the user's next query. The user does not need to sign in again. Field lists already open in a BI tool can take up to 30 seconds and a refresh to follow.
- This works for single sign-on accounts too, after their first sign-in.

For example, give **North region** of the *Orders* model to Anna and **South region** to Ben. Both have the role Member, and each sees only the fields and rows of their own persona.

The rows come from two places. A persona limits rows with its own default filters. [Row rules](../modelling/configure-row-security.md) limit rows by the user's roles and groups. So in this example **North region** needs a default filter, "region is North". If only a row rule for the role `north_team` hides the other regions, giving Anna the persona is not enough: she also needs that role.

### Single sign-on users

For first sign-in through LDAP, OIDC or SAML, at least one of the user’s groups must match a workspace or project mapping. Without a match, Tessallite refuses admission even if the provider authenticates the user. After admission, Tessallite creates the account and applies the mapped access. The provider manages the password. The username defaults to the full email address. If that username is taken, Tessallite generates a unique username. The user still signs in with their directory identity. A deactivated account is refused at sign-in, and the audit log records a failed sign-in.

Use a separate account for each provider. An active user can sign in again through the same linked provider even if no mapping still matches. A matching email address alone does not establish that link.

If the provider omits group information, Tessallite keeps existing grants. An explicitly empty group list confirms that membership has ended. Tessallite can then remove SSO-derived project grants and demote an SSO-derived Tenant Admin. Demotion invalidates prior sessions. Tessallite preserves manual grants and protects the last active Tenant Admin from demotion. A project's only administrator also loses a directory grant that the directory no longer gives; a Tenant Admin or the platform administrator can always name another. See [Group Mappings](group-mappings.md).

If an SSO or LDAP tenant administrator loses access, a system administrator can
set a Tessallite recovery password in the system console. The password expires
after one hour. Once the tenant is active, the tenant administrator can sign in
with their usual email address and enter `tessrecover_` followed by the
recovery password. Their SSO or LDAP account stays linked.

---

## Removing a user

1. On the **Users** tab, find the user you want to remove.
2. Click **Delete user** in that user's row.
3. Confirm the action in the dialog.

Removal takes effect immediately. All active sessions are invalidated. Removal also deletes the user's project and model access grants, so a new account with the same email address starts without them; the audit record lists the grants removed. Historical activity (query logs, model edits) is retained.

A Tenant Admin can remove, deactivate or demote another Tenant Admin and reset a peer’s local password. At least one active Tenant Admin must remain. Promote another active user first if necessary.

---

## Changing your own password

If you use a local account, save your work and open the account menu. Choose
**Change password**, enter your current password, then enter and confirm the
new password. Select **Change password** to end all your sessions. Sign in
again with the new password. If you use single sign-on or LDAP, change your
password with your identity provider.

## Resetting a user's password

1. On the **Users** tab, find the local account.
2. Select **Reset password** on that row.
3. Enter a password that meets the same requirements and select **Save**.

You set the new password directly; Tessallite does not email a reset link. The
change takes effect immediately and ends the user's active sessions, so pass the
new password to them out of band. This action does not apply to single sign-on
users, whose password is managed by the identity provider.

---

### Password rules

Where you type a password directly — creating a user, or setting a new one for
someone — Tessallite requires at least **12 characters**, with at least one
**capital letter**, one **small letter**, and one **number**. The form states
this under the password box and the Save button stays greyed out until the
password satisfies it, so you find out before you submit rather than after.

## How quickly access changes take effect

Disabling or removing a user revokes their sessions and Personal Access Tokens.
The next authenticated request is refused, including queries from an already
connected Excel, Power BI, or other XMLA or JDBC client.

Changing a user's role, active status or email, or resetting their password,
ends their current sessions. Saving the Edit user drawer with only a new
username keeps the sessions, and a single sign-on user's role stays managed by
the directory.

Revoking an individual Personal Access Token stops new sign-ins and refreshes
using that token. A session token already issued from it stays valid until
its original expiry.

---

## Viewing user details

The user table shows email, username, role, role source and active status. Check the access list separately for the scope of each grant on this project.

## Related

- [Manage Roles](manage-roles.md)
- [Create a Workspace](create-a-workspace.md)
- [Roles and Permissions (concepts)](../concepts/roles-and-permissions.md)

---

← [Create a Workspace](create-a-workspace.md) | [Home](../index.md) | [Manage Roles →](manage-roles.md)
