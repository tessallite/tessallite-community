---
title: "API Authentication"
audience: modeller
area: Integrations
updated: 2026-12-12
---

## What this covers

Protected REST requests use a Bearer access token or a session cookie. HTTP Basic credentials do not authenticate these requests.

## How authentication works

For a token client, send a JSON object with `tenant_id` (workspace slug), `email` and `password` to `POST /api/v1/auth/login` over HTTPS. Set `X-Tessallite-Client: api`. Use the returned `access_token` on subsequent requests.

```
GET /api/v1/projects
Authorization: Bearer <access_token>
```

The web app uses an HTTP-only session cookie and supplies the CSRF token for protected changes. A Bearer header takes precedence over cookies. An empty or invalid Bearer token fails authentication even with a valid cookie.

## Permissions

Each endpoint checks the caller’s permissions. Listing projects returns the caller’s visible projects. A successful sign-in alone grants no project role. See [Manage Roles](../admin/manage-roles.md).

## Personal Access Tokens (for single sign-on users)

If you sign in to Tessallite through single sign-on (SAML or OIDC), you do not have a password to type into a BI tool such as Excel or Power BI. Instead, generate a **Personal Access Token** and use it in place of the password.

**How to create one:**

1. Sign in to the Tessallite web app.
2. Open the account menu (top right) and choose **Personal Access Tokens**.
3. Click **Generate token**, give it a label (for example, "Excel on my laptop"), and choose a lifetime. The default is 90 days for every user, including administrators. The API accepts 1 to 365 days.
4. Copy the token immediately. It is shown **once** and cannot be retrieved again. Store it somewhere safe, like a password manager. Confirm that you copied it to close the dialog.

**How to use one:**

- In Excel (Analysis Services / XMLA), Power BI (PostgreSQL connector on port 5433, or the Analysis Services connector with Power BI Desktop started by `runas /netonly` under your e-mail when your administrator has turned on NTLM sign-in with access tokens), or any JDBC/SQL client, enter your Tessallite **email** as the username and the **token** as the password.
- The token carries your own permissions. Revoking it stops new connections; deactivating your account stops it working everywhere.

Token sessions use directory groups and row-security claims verified by LDAP, Microsoft Graph for Entra ID, or the Okta Users API. Entra and Okta verification support SAML and OIDC. Sign in through your provider to link your account before connecting with a token. Tessallite checks directory access at token sign-in and on requests from open sessions. If the directory removes a group or verification is unavailable, the affected directory grants stop applying. Grants assigned directly in Tessallite still apply. Reconnect with the same valid token if your BI client ends the session after a directory change.

If the directory reports the account disabled or deleted, Tessallite refuses token sign-in, browser renewal and requests from open browser and token sessions for that account, including grants assigned directly in Tessallite. Entra reports a disabled or deleted user, Okta a suspended, deactivated or deleted user, and Active Directory a disabled account or an account no longer in the configured user search base. Token access returns when the directory enables the account again, unless the token has expired or been revoked in the meantime.

A SAML or OIDC provider that signs users in from the same directory as Tessallite's LDAP settings, such as Keycloak or AD FS over Active Directory, needs no further setup. Sign in on the website to establish the link to the unique LDAP entry with your e-mail address. Later sign-ins must match the same entry and provider. Token sessions then keep a group the provider released at that sign-in only while the LDAP entry is still a direct member of it, matched by the group's common name or its full distinguished name. For row access based on other claims, release the claim under its LDAP attribute name, such as department. The value must still match the directory entry. A changed or missing value no longer grants those rows.

### Set up Microsoft Entra ID verification

1. In your Entra directory, register a separate single-tenant application for each Tessallite tenant. Give it only the Microsoft Graph application permission `User.Read.All` and grant admin consent. This application uses its own client secret, separate from the SSO sign-in credentials. [Microsoft Graph permissions for reading user memberships](https://learn.microsoft.com/en-us/graph/api/user-list-transitivememberof)
2. Configure Tessallite's sign-in provider for the same Entra directory. For OIDC, use issuer `https://login.microsoftonline.com/<directory-id>/v2.0` and group claim `groups`. For SAML, use the tenant-specific App Federation Metadata URL ending in `federationmetadata/2007-06/federationmetadata.xml?appid=<app-id>`. In `PUT /api/v1/auth/sso-config`, set `saml.groups_attribute` to `http://schemas.microsoft.com/ws/2008/06/identity/claims/groups`. Configure Entra to release the tenant and user object IDs and transitive memberships as group object IDs. [Microsoft Entra SAML claims](https://learn.microsoft.com/en-us/entra/identity-platform/reference-saml-tokens)
3. Set `AUTH_ENTRA_PAT_DIRECTORIES` as a protected environment variable for model-service. In the Compose installers, set it in the ignored deployment `.env` file. On Cloud Run, set the matching Secret Manager secret and redeploy model-service. Use a JSON object keyed by Tessallite tenant slug. Each entry contains `directory_id`, `graph_client_id`, `graph_client_secret`, and the sign-in identifier `oidc_client_id` or `saml_app_id`. Include both sign-in identifiers if the tenant uses both protocols.
4. Ask users to sign in interactively once after setup, then reconnect their BI clients. When adding access through a newly released group, repeat those steps so the group can be included in a new session. Group removal takes effect when Graph reports it, without an interactive sign-in.

Entra verification supports released group object IDs and the tenant and user object IDs. It also verifies the `department` and `jobTitle` claims. Use the optional `profile_claims` object to map a signed claim name to a string-valued Graph property. For example, `{"https://example.com/claims/site":"officeLocation"}` verifies a SAML site claim against the current office location. The additional fields are `companyName`, `employeeId`, `officeLocation`, `city`, `country`, and string-valued directory extensions such as `extension_<app-id-without-hyphens>_costCenter`. [Microsoft Graph user properties](https://learn.microsoft.com/en-us/graph/api/user-get)

### Set up Okta verification

1. Create a dedicated Okta OAuth service application for each Tessallite tenant. Register its RSA public key, grant only `okta.users.read`, and assign a read-only role scoped to the reporting users. Use a separate key and client ID from the sign-in application and from other Tessallite tenants. [Okta service app setup](https://developer.okta.com/docs/guides/implement-oauth-for-okta-serviceapp/)
2. Use the Okta org's HTTPS domain for OIDC issuer or SAML app metadata. For SAML, release the immutable user ID as a single signed `okta_user_id` attribute. For a custom OIDC authorization server, include the same claim in the signed ID token using the Okta user ID expression. For the org OIDC authorization server, Tessallite uses the ID token's subject. Configure the sign-in application to release group IDs or exact unique group names as group values. [Okta user ID expressions](https://developer.okta.com/docs/reference/okta-expression-language/) · [Okta ID tokens](https://developer.okta.com/docs/api/openapi/okta-oauth/guides/overview)
3. Set `AUTH_OKTA_PAT_DIRECTORIES` as protected model-service configuration, using the same deployment method as Entra. The JSON object is keyed by Tessallite tenant slug. Each entry contains `org_url`, `service_client_id`, `service_key_id`, and `service_private_key` (an RSA private key of at least 2048 bits, in PEM format with JSON-escaped newlines). For OIDC, set `oidc_issuer` and `oidc_client_id`. For SAML, set `saml_metadata_url` and `saml_entity_id`. Set `oidc_groups_claim` or `saml_groups_attribute` to match the tenant's sign-in settings when the name differs from `groups`.
4. Set `groups_by_id` to map each Okta group ID to the exact ID or unique name sent at sign-in. For example, `{"00gExample":"Sales"}`. For other row claims, optionally set `profile_claims` to map signed claim names to administrator-managed string fields in the Okta user profile. For example, `{"cost_center":"costCenter"}`. [Okta user membership API](https://developer.okta.com/docs/api/openapi/okta-management/management/tags/userresources/other/listusergroups)
5. Ask users to sign in on the website after setup or a mapping change, then reconnect their reporting clients. Removed membership stops granting access as soon as the Okta API reports it, including during an open token session.

If an OIDC group name contains spaces and a row rule reads the configured groups claim, sign in on the website again and reconnect reporting clients after upgrading. This records whether Okta sent a single string or a list so that row rules can interpret the claim the same way in both sessions.

For both providers, a mapped profile value must match the latest bounded interactive claim and the current directory value. Sign in on the website again after a profile change to use the updated claim in token sessions. Coverage is limited to the documented providers and values. Arbitrary assertion transformations, OAuth scopes, Okta custom domains, sovereign Entra clouds, hidden Entra memberships, and Entra group overage without released IDs have no live verification.

**Managing tokens:** the same page lists your tokens (label, a masked preview, when each was created, and when it was last used) and lets you **revoke** any token. A revoked or expired token is refused on its next connection. A connection that is already open keeps working until its session expires — at most the session lifetime your administrator sets (60 minutes by default). To cut off an open session, an administrator can deactivate the account: its open sessions are refused on their next query.

> A Personal Access Token is a secret, just like a password. Anyone who has it can query Tessallite as you until it is revoked or expires. Do not paste it into email, chat, or source code.

Password users can also generate a token — it is a convenient way to connect a BI tool without embedding your account password in a connection string.

---

## Common authentication errors

| HTTP status | Meaning | Resolution |
|-------------|---------|------------|
| `401 Unauthorized` | No credentials or wrong credentials | Check the session or Bearer token and sign in again if needed |
| `403 Forbidden` | Credentials correct but role insufficient | Use an account with the required role |

---

## Security recommendations

- Always use HTTPS in production.
- Do not store credentials in source code. Use environment variables or a secrets manager.
- Use a dedicated service account with the minimum required role for API automation.
- Rotate the service account password if it may have been exposed.

---

## Related

- [API Reference](api-reference.md)
- [Supported Data Sources](supported-data-sources.md)
- [Common Errors](../troubleshooting/common-errors.md)

## Source update events

The source update endpoint accepts a dedicated token issued by a tenant administrator. For example, give the orders pipeline a token for its own tenant, store it in the pipeline’s secrets manager and revoke it when the job is retired. The token permits source update events only. See [Report a Source Table Update](../modelling/report-source-update.md).

---

← [Supported Data Sources](supported-data-sources.md) | [Home](../index.md) | [API Reference →](api-reference.md)
