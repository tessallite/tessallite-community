---
title: "SSO Configuration"
audience: tenant-admin
area: Admin
updated: 2026-12-16
---

# SSO Configuration

## What this covers

Tessallite supports SAML 2.0 and OpenID Connect (OIDC) for single sign-on. This page explains how SSO works, how to configure each protocol, how to set up group-to-role mappings, and what happens when a user signs in via SSO for the first time.

---

## How SSO fits into the authentication chain

Tessallite authenticates users through a chain of backends. Each tenant can enable one or more of: `local` (username/password), `ldap`, `gcp_iam`, `saml`, and `oidc`. Workspace-specific sign-in options are discovered only from the workspace's private sign-in link. A workspace administrator creates or replaces that link under *Tenant settings > Identity provider*; visiting it fills in the workspace and shows the enabled **Sign in with SSO** button. Share the complete link, including the part after #, only with intended recipients. The browser removes the key when the page opens. If the page is refreshed or the sign-in attempt expires, reopen the original link. Replace older links that put the key in the query string. Replacing or revoking a link invalidates outstanding provider selections. The public login page gives the same answer for an unknown, unavailable or valid workspace and never confirms whether a workspace exists.

SAML and OIDC are redirect-based. The user's browser is sent to the identity provider (IdP) for authentication. After successful authentication, the browser is redirected back to Tessallite, which validates the response, creates or updates the local user record, and issues a JWT for the session.

For a personal access token session, Tessallite verifies directory access on each request. LDAP verification needs a linked `entryUUID` or `objectGUID` and read access to group membership. LDAPS always checks the directory server's certificate and the host name in `LDAP_URL`. When an internal certificate authority signed that certificate, set `LDAP_CA_CERT_FILE` to the authority's PEM file (see [environment variables](../system-admin/configure-environment-variables.md)). Microsoft Entra ID and Okta SAML or OIDC deployments can verify supported groups and row-security claims using a dedicated read-only service application. Directly assigned grants still apply if directory verification is unavailable. See [personal access token setup](../integrations/api-authentication.md).

---

## SAML 2.0 setup

### Step 1 — Register Tessallite as a Service Provider

Tessallite publishes its SP metadata at:

```
GET /api/v1/auth/saml/metadata
```

Download this XML and upload it to your IdP (Auth0, Google Workspace, Okta, AD FS, or any SAML 2.0 IdP). The metadata contains the entity ID and the Assertion Consumer Service (ACS) URL. It describes the deployment's settings.

A workspace with its own SAML settings (its own service provider entity ID, or its own identity provider) registers its own metadata instead. As the workspace's tenant administrator, save the settings in **Identity provider**, then choose **Download SAML service provider metadata**. The file names the entity ID and ACS URL this workspace signs in with. It is served at `GET /api/v1/auth/sso-config/saml-metadata` to a tenant administrator of the workspace only.

### Step 2 — Configure the IdP in Tessallite

In the tenant settings, provide:

Open Tenant settings in the account menu and choose Identity provider. Each provider shows whether it is off, inherited from the deployment or set for this tenant. Clear the SAML metadata URL and save to turn SAML off for this tenant. For inline metadata, use Turn off SAML metadata XML.

| Setting | Purpose |
|---|---|
| `SAML_IDP_METADATA_URL` | URL to the IdP's SAML metadata. Tessallite fetches and parses it automatically at login time. Use this OR the XML field below — not both. The URL must be a public `https://` address the Tessallite host can reach; internal, loopback, and cloud-metadata addresses are refused for security. If the metadata cannot be fetched or parsed, SAML login fails cleanly (it never falls back to a half-configured state) and the reason is written to the service logs. |
| `SAML_IDP_METADATA_XML` | Paste the IdP metadata XML directly. Use when the metadata URL is not accessible from the Tessallite host. |
| `SAML_SP_ENTITY_ID` | The entity ID Tessallite uses to identify itself. Must match what is registered in the IdP. A workspace sets its own in **SAML service provider entity ID**; leave it blank to use the deployment's. Register the workspace's downloaded metadata (Step 1) at its IdP. |

### Step 3 — Map attributes

The IdP sends user attributes in the SAML assertion. Tessallite reads three:

| Setting | Workspace field | Default | What it maps to |
|---|---|---|---|
| `SAML_ATTR_EMAIL` | SAML e-mail attribute | `email` | The user's email address (used as the primary identifier). When the assertion has no such attribute, the NameID is used. When the attribute is present but empty or blank, or holds more than one address, sign-in is refused with a message naming the attribute. |
| `SAML_ATTR_DISPLAY_NAME` | SAML display name attribute | `displayName` | The user's display name. |
| `SAML_ATTR_GROUPS` | SAML groups attribute | `groups` | A multi-valued attribute containing group memberships. The provider may send one attribute with all groups or repeat the attribute once per group. Required for group-to-role mapping. |

Defaults work for Auth0 and Google Workspace. Other IdPs may use different attribute names — check your IdP's attribute configuration. Each workspace can name its own attributes in **Identity provider**; a blank field uses the deployment setting.

### SAML endpoints

| Endpoint | Method | Purpose |
|---|---|---|
| `/api/v1/auth/saml/metadata` | GET | Returns the deployment's SP metadata XML for IdP registration. |
| `/api/v1/auth/sso-config/saml-metadata` | GET | Returns the SP metadata XML of the signed-in tenant administrator's workspace. |
| `/api/v1/auth/saml/login` | GET | Initiates the SSO flow (redirects to IdP). |
| `/api/v1/auth/saml/acs` | POST | Receives the SAML assertion from the IdP. |

---

## OIDC setup

### Step 1 — Register Tessallite with the IdP

Create an OAuth 2.0 / OIDC client in your IdP. Set the redirect URI to:

```
GET /api/v1/auth/oidc/callback
```

Note the client ID and client secret.

### Step 2 — Configure the IdP in Tessallite

| Setting | Purpose |
|---|---|
| `OIDC_ISSUER` | The issuer URL. Tessallite fetches `.well-known/openid-configuration` from this URL to discover endpoints. |
| `OIDC_CLIENT_ID` | The client ID from step 1. |
| `OIDC_CLIENT_SECRET` | The client secret from step 1. Stored Fernet-encrypted at rest. |
| `OIDC_SCOPES` | OAuth scopes to request. Default: `openid email profile`. |
| `OIDC_GROUPS_CLAIM` | The claim name in the ID token containing group memberships. Default: `groups`. A workspace sets its own in **OIDC groups claim**; leave it blank to use the deployment's. |

The ID token must carry an `email` claim. When the provider marks that address as not verified (`email_verified` is false), sign-in is refused with a message saying so: such an address does not prove whose account it is.

A tenant that sets its own issuer must provide its own client ID and secret. Enter the new client's secret when changing the issuer or client ID. Until configured, the tenant inherits deployment settings. Clearing the issuer and saving turns OIDC off for this tenant.

### OIDC endpoints

| Endpoint | Method | Purpose |
|---|---|---|
| `/api/v1/auth/oidc/login` | GET | Initiates the authorization-code flow (redirects to IdP). |
| `/api/v1/auth/oidc/callback` | GET | Receives the authorization code, exchanges it for tokens. |

---

## Group-to-role mapping

Use [SSO Group Mappings](group-mappings.md) when directory membership should
drive workspace roles or project access. Both SSO backends read group
memberships from the identity provider's response. Tessallite then applies
the mappings your workspace administrator has configured. See
[where privileges come from](../modelling/configure-row-security.md#where-privileges-come-from)
for how those saved grants differ from the group values used by row rules.

### How it works

1. On each SSO login, Tessallite reads the user's groups from the IdP response.
2. It looks up every group name in the `idp_group_role_mappings` table.
3. It applies matching workspace grants and creates or updates bindings for matching project roles.
4. A new account with no matching workspace mapping gets the default role for new accounts. A workspace administrator sets it under *Identity provider*, **Default role for new accounts**: `viewer`, `model_viewer`, `member` or `model_technical`. When it is not set, a default carried by an imported project applies, otherwise `viewer`.
5. A first sign-in where no group matches any mapping, workspace or project, is refused: the user is not admitted to the tenant. See [who is let in](group-mappings.md#who-is-let-in).

### Managing mappings

Navigate to *Admin > Settings > Group Mappings*. Each mapping has three fields:

- **IdP group name** — the exact group name as sent by the IdP (case-sensitive). LDAP sends the group's full directory name (`CN=...,DC=...`); see [group names by protocol](group-mappings.md#group-names-by-protocol).
- **Project** — required for `modeler`. Leave blank for workspace administration or a `model_technical` audience grant. A `viewer` or `model_viewer` mapping with a blank project grants that audience label only and no project access; the screen asks you to confirm it. Project access follows project bindings.
- **Role** — choose `admin`, `modeler`, `viewer`, or `model_viewer` for a project. Choose `admin`, `viewer`, `model_viewer`, or `model_technical` for the workspace. A project `model_viewer` binding opens Model Builder read-only.

A group can map to different roles in different projects. The highest matching role applies at each scope. If the identity provider confirms that a user lost their Technical group, the next sign-in reconciles their SSO-derived role. A role change invalidates their older sessions.

The API is `GET/POST/PUT/DELETE /api/v1/admin/group-mappings` (tenant admin only).

---

## What ends up inside the login token

When a user signs in through SAML or OIDC, Tessallite does **not** copy every attribute the identity provider sends into the session token. It keeps only what it actually needs:

- the attributes your **row-security rules** reference (so those rules can evaluate per-user), and
- any extra attribute names you explicitly list in `AUTH_JWT_CLAIMS_ALLOWLIST` (comma-separated).

Everything else the identity provider released is dropped. This keeps the token small and stops attributes a rule never uses from riding along inside it.

There is a size limit, `AUTH_JWT_CLAIMS_MAX_BYTES` (4096 bytes by default). If the attributes Tessallite must keep do not fit inside that cap, the login is **refused with HTTP 413** rather than quietly trimming an attribute a rule depends on. That is deliberate: a silently-dropped attribute would make a row-security rule match the wrong rows, so Tessallite fails the login rather than risk leaking data to the wrong person.

**If an admin sees a 413 on login**, the fix is one of: shorten the identity provider's attribute *values*, narrow which attributes the row-security rules reference, or raise `AUTH_JWT_CLAIMS_MAX_BYTES`. Every dropped attribute name is logged, so the service logs tell you exactly what was trimmed.

---

## JIT user creation

When a user authenticates via SSO for the first time and no local user record exists, Tessallite automatically creates one. The new user's:

- **Email** comes from the SAML assertion or OIDC ID token.
- **Display name** comes from the mapped attribute/claim (if configured).
- **Auth source** is set to `saml` or `oidc`.
- **Username** defaults to the full email address. If another account already uses that username, Tessallite generates a unique username for the new account. The user still signs in with their directory identity.
- **Workspace role** follows the matching workspace mapping or, if none
  matches, the just-in-time (JIT) default saved on the new account. A project
  mapping can still create a project binding for that account. See
  [the JIT fallback, including the legacy modeller default](../modelling/configure-row-security.md#where-privileges-come-from).

**Example.** An analyst signs in through OIDC for the first time. Their
directory group maps to `viewer` on the Sales project. Tessallite creates the
account and saves a viewer binding for Sales. With no matching workspace
mapping, the account also gets the JIT default. If the analyst can sign in
but Sales is missing, check that the identity provider sent the group and
that the mapping names Sales.

Users with a non-local auth source cannot change their password via Tessallite — the identity provider manages their credentials.

---

## Power BI Windows sign-in

Windows sign-in uses the gateway HTTPS address supplied by your administrator. Use that address in saved connections; the web application address is not a Windows XMLA endpoint. Its host name must match the gateway certificate and Kerberos service principal.

Power BI Desktop's Analysis Services connector signs in with Windows only. Tessallite accepts it on the XMLA endpoint in two ways; Excel and other clients keep signing in with e-mail and password (or a personal access token).

**Deployment switch.** A system administrator turns on **XMLA Windows sign-in** in **System Configuration**, **Auth** tab. It takes effect when the services restart.

**Kerberos (computers in the domain).**

1. Create a service account for the gateway and register the service principal name `HTTP/<gateway host name>` on it (`setspn -S` on Windows, `samba-tool spn add` on Samba).
2. Export its keytab (`ktpass` on Windows, `samba-tool domain exportkeytab` on Samba), mount it into the model-service container and set `KRB5_KTNAME` to its path inside the container. On the Community bundle, copy the keytab to the host, set `KRB5_KTNAME` in the bundle's `.env` to its path on the host, and run `./install.sh`: the bundle mounts the file read-only into model-service and sets the path inside the container. The file must be readable by the container user (uid 1001). An upgrade's `installation_files.py carry` copies a keytab named by a relative path into the new bundle folder with its permissions, owner and access list, so a keytab the container user reads through an access-list entry stays readable by it; a keytab at an absolute path stays where it is.
3. Configure LDAP (`AUTH_BACKENDS` including `ldap`, `LDAP_ENABLED=true` and the other `LDAP_*` settings) so the Windows principal maps to a directory user with a `mail` attribute, admitted to the workspace through the usual group mappings. `LDAP_PRINCIPAL_SEARCH_FILTER` sets how the principal is found. On the Community bundle, set these in the bundle's `.env` (its `.env.example` lists them) and run `./install.sh`.
4. Users connect to the XMLA address with the host name the service principal names, signed in to Windows as the domain user.

**Workspace settings** (workspace administrator, **Identity provider**, section **Power BI Windows sign-in**):

- **Delegating accounts**: the Windows principals (`user@REALM`) allowed to name another user in `EffectiveUserName`, such as the service account of the on-premises data gateway Power BI Service uses. A query then runs as the named user. On later requests in that XMLA session, the same `EffectiveUserName` is accepted; a different name or an unverified session is refused.
- **Accept NTLM sign-in with personal access tokens**: for computers outside the domain, and for DAX Studio, Tabular Editor and other ADOMD.NET-based tools, which sign in with Windows once it is on. Users sign in with their e-mail as user name and a personal access token as password; in Power BI Desktop by starting it with `runas /netonly` under that e-mail and choosing **Use my current credentials** (see the Power BI connection guide). Only tokens created after the switch is turned on work for this sign-in. Turning the token switch off blocks new NTLM sign-ins and retains the encrypted token hashes. Turning it back on restores access for those tokens if they are still valid; revoking a token removes its stored hash.
- **Accept NTLM sign-in with passwords**: the same, with the user's Tessallite password instead of a token. It applies to accounts whose password Tessallite holds (not directory or SSO accounts), from the user's next password sign-in or password reset. Tessallite then keeps an encrypted NTLM hash of the password; turning the switch off deletes every stored hash.

A failed NTLM password or personal access token check counts once toward the
tenant-account limit and once toward the client-address limit. Web, JDBC and
XMLA Basic sign-in share the tenant-account limit. Negotiation and refusals
before a credential check leave both allowances available.

When the gateway refuses Windows authentication with a Basic-only challenge,
Excel can retry with its password. The normal sign-in limits apply to the
Basic attempt, which may receive HTTP 429 if an allowance is exhausted.
ADOMD.NET clients given a password do not retry with Basic after a refused
NTLM attempt. Enable **Accept NTLM sign-in with passwords** for eligible local
accounts, or use a personal access token with its NTLM switch on.

## Best practices

- **Test with one user first.** Enable SSO, sign in yourself, and verify the attribute mapping before rolling out to the team.
- **Keep local auth enabled as a fallback.** Until SSO is stable, keep `local` in the `AUTH_BACKENDS` list so administrators can still sign in with credentials if the IdP is unreachable.
- **Set `SAML_ATTR_GROUPS` or `OIDC_GROUPS_CLAIM` early.** Group-to-role mapping only works when the IdP sends group information. Some IdPs require explicit configuration to include groups in the assertion or token.
- **Use tenant-wide mappings sparingly.** A tenant-wide `admin` mapping gives the group admin access to every project. Prefer project-scoped mappings for least-privilege.

---

## Troubleshooting

- **"Sign in with SSO" button does not appear.** Open the workspace from its current private sign-in link (created or replaced under *Tenant settings > Identity provider*). Check that `saml` or `oidc` is listed in the `AUTH_BACKENDS` tenant setting and that the IdP configuration fields are non-empty.
- **"Invalid assertion" error after redirect.** The SP entity ID in Tessallite does not match what is registered in the IdP, or the ACS URL is wrong. Compare the SP metadata XML with the IdP's configuration.
- **SAML login fails immediately when using a metadata URL.** Tessallite could not fetch or parse the document at `SAML_IDP_METADATA_URL`. Check the service logs for the exact reason. Common causes: the URL is not reachable from the Tessallite host, it points at an internal/loopback/cloud-metadata address (these are refused on purpose), it is served over plain `http://` (only `https://` is accepted unless `WEBHOOK_ALLOW_HTTP` is enabled in `.env`; an installation from the Helm chart always requires `https://`), or the returned document is not valid SAML metadata. As a workaround, paste the metadata into `SAML_IDP_METADATA_XML` instead.
- **Directory (LDAP) users are refused although their password is right.** The sign-in page gives the same refusal for every cause. In the audit log, a failed sign-in with the reason `directory_unavailable` means the directory could not check the password: it is unreachable, its certificate is not accepted, or Tessallite's service account cannot bind. The attempt does not count toward the account lock. A local account (with `local` in `AUTH_BACKENDS`) still signs in while the directory is down, in either order. The model service log names the reason in one line. Correct it in the directory or in the `LDAP_*` settings. A line with `certificate verify failed` means that the directory's certificate must be issued again or its issuer added to `LDAP_CA_CERT_FILE`. The certificate must name the host in `LDAP_URL` and carry the extension *Authority Key Identifier*, which some self-made certificates lack.
- **User created but has no project access.** Check whether the user's IdP groups match a mapping for the project. Add the project mapping or grant a project binding locally.

---

## Related

- [Manage Users](manage-users.md)
- [Manage Roles](manage-roles.md)
- [Workspace Settings](workspace-settings.md)

---

← [Alert Configuration](alert-configuration.md) | [Home](../index.md) | [SSO Group Mappings →](group-mappings.md)
