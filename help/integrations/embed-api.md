---
title: "Embed API"
audience: developer
area: Integrations
updated: 2026-06-21
---

## What this covers

The Embed API lets third-party applications embed Tessallite's conversational agent or query capabilities inside their own products. Instead of requiring users to log in to Tessallite directly, the host application requests a scoped, time-limited token from its backend, then passes it to the embedded component. The end user never sees Tessallite credentials.

---

## How embedding works

The flow has three participants: the ISV backend (your server), the Tessallite API, and the end user's browser.

1. The ISV backend authenticates to Tessallite as a tenant admin and calls `POST /api/v1/auth/embed-token`.
2. Tessallite returns a signed JWT with restricted scope (tenant, persona, models, capabilities, expiry).
3. The ISV backend passes the token to the browser (in page props, a cookie, or via a server-rendered attribute).
4. The browser-side embed component (iframe or React component) uses the token for all Tessallite API calls.
5. When the token nears expiry, the component fires a callback; the ISV backend requests a fresh token.

No Tessallite login page is shown. The end user's identity comes from the `user_identity` field in the token request, which appears in Tessallite's audit log.

`user_identity` is a display label, not a workspace login. An embed session has
its own tenant-scoped identity, so using an employee's email as the label does
not grant access to that employee's conversations or permissions. Renewing a
token with the same tenant and label retains the embed session's own history.

Query activity records the signed display label in `display_identity` for audit
filtering. `user_identity` and `actor_identity` retain the isolated ownership key. A workspace user
whose email matches that label cannot claim ownership of the embedded activity.

For existing 2.0 embed conversations stored under a display label, an operator
can repair explicitly identified records from a configured Tessallite runtime.
From the repository root, preview the tenant-scoped repair:

```bash
python tessallite/scripts/migrate_embed_conversation_identity.py \
  --tenant my-workspace --legacy-identity viewer@customer.com \
  --conversation-id <conversation-uuid>
```

Repeat `--conversation-id` for each verified embed-owned conversation. Add
`--apply` to commit the repair after checking the preview. Every selected record
must have `caller_kind=embed_user` and the specified legacy identity or its
already migrated ownership key; a missing or mismatched record refuses the
whole selection. The repair leaves other conversations and user grants intact,
and repeating it makes no further changes. Renewed tokens for the same tenant
and label can read and delete the repaired history.

---

## Requesting an embed token

In the account menu, open Tenant settings and choose Embed tokens. Select Issue embed token, a project, the capabilities and a lifetime. Optionally restrict the model, specify a persona and supply a row security subject. Copy the token for authentication. If you use individual row access, also copy the full Mapping identity before closing the dialog. The inventory shows the scope, issuer and status. Confirm Revoke to end access within a minute.

System administrators can select a tenant in System Administration and open Embed tokens. For the same inventory through the API, use GET /api/v1/auth/embed-tokens with the tenant_id query parameter set to the tenant slug. Tenant administrators can list only their own tenant.

**Endpoint:** `POST /api/v1/auth/embed-token`

**Authentication:** Requires a tenant admin or system admin JWT (via cookie or Bearer header).

**Request body:**

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `tenant_id` | string | yes | - | Target tenant slug |
| `user_identity` | string | yes | - | Display name for audit trail |
| `persona_id` | string | no | null | Lock Query Router to this model Persona's permissions |
| `project_persona_id` | string | no | null | Independently lock the agent to this ProjectPersona's field scope |
| `project_ids` | string[] | no | null | Restrict access to these project IDs only |
| `model_ids` | string[] | no | null | Restrict visible models |
| `capabilities` | string[] | no | `[]` (deny-all) | Allowed features: `query`, `chat`, `explore`. Omit or pass `[]` for no capabilities. |
| `rls` | object | no | null | Row-security subject with `role`, `groups` or `claims` |
| `expiry_minutes` | integer | no | 180 | Token lifetime (min 5, max 1440) |

**Response:**

```json
{
  "token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "expires_at": "2026-05-19T15:30:00+00:00",
  "scope": {
    "tenant_id": "my-workspace",
    "user_identity": "viewer@customer.com",
    "mapping_identity": "embed:…",
    "persona_id": null,
    "project_persona_id": null,
    "project_ids": null,
    "model_ids": null,
    "capabilities": ["query", "chat", "explore"],
    "expiry_minutes": 180
  }
}
```

---

## Scope fields

**`persona_id`** locks Query Router to a specific model Persona. All row-level security filters and measure/dimension access rules for that persona apply. **`project_persona_id`** independently locks the conversational agent to a ProjectPersona's field scope. These are separate UUID namespaces; a legacy token with only `persona_id` has no ProjectPersona lock. If `persona_id` is omitted, query-router uses the normal authenticated-persona resolution. The signed token also carries the persona's display name (`persona_name`) for the embed header; it is display only, and access always follows `persona_id`.

**`project_ids`** restricts which projects the embedded session can access. API calls targeting a project not in the list return 403. The embedded chat only loads and displays projects that appear in this list. When several projects are available, the header lets the user switch projects and start a new conversation. If omitted, all projects in the tenant are accessible (subject to normal RBAC).

**`model_ids`** restricts which models the token can access. Any query or chat request targeting a model not in the list returns 403. If omitted, all models in the tenant are accessible.

**`capabilities`** controls which features the embed can use:
- `query` — execute semantic queries via the query-router
- `chat` — use the conversational agent
- `explore` — browse model metadata (dimensions, measures, hierarchies)

If omitted or an empty list is sent, **no** capabilities are granted (deny-all). Pass an explicit list such as `["query", "chat", "explore"]` to enable features. If a capability is excluded, API calls to the corresponding service return 403. This lets you embed only the chat, without exposing the query panel.

Scratchpad measures, personal model preferences and favourite-model lists are human workbench features. Embed tokens cannot read or change them; a signed-in human uses these features in Model Builder.

### Choosing a row-security subject

For a customer portal, set `rls` on your server when requesting the token.
Choose the role, groups or claims that your model's row rules expect for that
audience. Test the token against the portal model before sharing it with
viewers. The [row-security guide](../modelling/configure-row-security.md#how-a-signed-embed-token-affects-row-security)
explains the coverage exemption, how the signed subject matches rules and
how to lock the token to the intended persona. It includes a [worked portal example](../modelling/configure-row-security.md#worked-example--a-two-region-model).

### Granting individual row access

1. In the web dialog, copy the full Mapping identity. If you mint the token
   through the API as a tenant or system administrator, copy the full
   `scope.mapping_identity` value from the response. The key is stable across
   renewals for the same tenant and label. Another tenant gets a different key.
2. In the source table used by your existing [User mapping rule](../modelling/configure-row-security.md),
   add one row for each value you intend to grant. Put the full key in the
   configured `mapping_user_column` and the allowed value in `mapping_value_column`.
3. For older label-based entries, rekey only rows you have verified were intended
   exclusively for this embed identity. Leave workspace users' entries in place.
   Minting and renewal never copy or change grants. A missing mapping returns
   no matching rows when the rule applies.

These entries control row access. Set project, model, persona and query capability
scope separately when minting the token. Keep workspace permissions managed
through the existing workspace access controls. If the model also uses role or
attribute rules, set the applicable `rls` subject when minting.

---

## Token lifetime

The default token lifetime is 3 hours (180 minutes), long enough for demos and presentations without interruption. The maximum is 24 hours (1440 minutes). The minimum is 5 minutes.

For production embedding, set the expiry shorter (30-60 minutes) and implement token refresh via the `onTokenExpiring` callback in the embed component.

---

## Revoking a token early

A token normally stays valid until it expires. If a token leaks, or you simply want to cut a session short before its expiry, you can revoke it:

**Endpoint:** `DELETE /api/v1/auth/embed-token/{jti}`

The `{jti}` is the token's unique ID — the `jti` claim inside the signed JWT you minted. Only a tenant admin may revoke. Once revoked, the token stops working within about a minute (the platform refreshes its revocation list roughly once a minute), and every query or chat call made with it is rejected as unauthorised (401). The revocation is recorded in the Audit Log as `embed_token.revoked`.

A revocation only applies to tokens belonging to your own tenant, so naming a token id that is not yours does nothing. If you are signed in as a **system administrator** — whose account is not itself inside any tenant — add `?tenant_id=<tenant-slug>` to say which tenant's token you are revoking; without it the request is rejected rather than quietly having no effect.

The platform deletes the revocation record automatically once the token would have expired anyway (at most 24 hours, the maximum token lifetime), so the blocklist does not grow without bound.

Revocation fails safe: if the platform cannot confirm a token is still valid, it refuses the request rather than letting it through. Build a revoke call into your "sign out" or "rotate credentials" flow so a leaked link can be cut off immediately rather than waiting out its expiry.

---

## CORS configuration

Embedded components load from the ISV's domain. The Tessallite backend must allow cross-origin requests from that domain.

Set the `ALLOWED_EMBED_ORIGINS` environment variable (comma-separated list of allowed origins):

```
ALLOWED_EMBED_ORIGINS=https://app.customer.com,https://portal.customer.com
```

This is merged with the standard `CORS_ORIGINS` setting. Both model-service and agent-service read it.

---

## Example: Python

```python
import requests

TESSALLITE_URL = "http://localhost:3000"

# 1. Log in as tenant admin
login = requests.post(f"{TESSALLITE_URL}/api/v1/auth/login", json={
    "tenant_id": "my-workspace",
    "email": "you@example.com",
    "password": "YOUR_GENERATED_ADMIN_PASSWORD",
})
cookies = login.cookies

# 2. Request an embed token
resp = requests.post(
    f"{TESSALLITE_URL}/api/v1/auth/embed-token",
    json={
        "tenant_id": "my-workspace",
        "user_identity": "viewer@customer.com",
        "capabilities": ["chat"],
        "expiry_minutes": 60,
    },
    cookies=cookies,
)
embed_token = resp.json()["token"]

# 3. Pass embed_token to the browser-side component
```

## Example: curl

```bash
# Get admin session cookie
curl -s -c cookies.txt -X POST http://localhost:3000/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"tenant_id":"my-workspace","email":"you@example.com","password":"YOUR_GENERATED_ADMIN_PASSWORD"}'

# Request embed token
curl -s -b cookies.txt -X POST http://localhost:3000/api/v1/auth/embed-token \
  -H 'Content-Type: application/json' \
  -d '{
    "tenant_id": "my-workspace",
    "user_identity": "report-viewer",
    "capabilities": ["query", "chat"],
    "expiry_minutes": 180
  }'
```

---

## Security considerations

- Embed tokens carry no password — they are signed JWTs with scoped claims. Treat them as bearer tokens: anyone with the token can use it until it expires **or until you revoke it** (see *Revoking a token early* above). If a token leaks, revoke it immediately rather than waiting for it to expire.
- Never expose the admin credentials used to mint embed tokens in client-side code. The minting call must happen server-side.
- Use HTTPS in production. Embed tokens transmitted over plain HTTP can be intercepted.
- Set `ALLOWED_EMBED_ORIGINS` to specific domains in production. Do not use `*` outside of development.
- The `user_identity` field is logged in the audit trail. Use a meaningful identifier (email, employee ID) so admin can trace embedded usage.

---

## Related

- [API Authentication](api-authentication.md)
- [API Reference](api-reference.md)
- [Headless API](headless-api.md)

---

← [Headless API](headless-api.md) | [Home](../index.md) | [Embed Agent Chat →](embed-agent-chat.md)
