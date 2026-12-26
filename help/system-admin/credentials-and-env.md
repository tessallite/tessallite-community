---
title: "Credentials and the .env File"
audience: system-admin
area: system-admin
updated: 2026-12-17
---

# Credentials and the .env file

![Editor view of the .env file with bootstrap credentials.](../assets/screencaps/credentials-env-file.png)

## Why credentials are not in the UI

By design, bootstrap secrets stay out of ordinary database-backed settings tables. Source database passwords and LLM API keys are encrypted in the database with the Fernet key; the Fernet encryption key, JWT signing key, and bootstrap administrator password live in `.env` on the host. The UI surfaces environment values in the System Configuration page's read-only Environment tab — masked — so an operator can verify what is in effect without exposing any secret.

For Community Edition, `.env` is created by `install.sh` in the signed release bundle. After install, you manage the licence entirely from the browser on the **System Admin → License & edition** screen — see below.

This separation keeps two important properties true:

- Database snapshots, audit logs, and replication streams never contain a plaintext credential.
- Bootstrap secrets are updated on the host. Encryption-key rotation also uses the platform API to re-encrypt stored credentials.

## Installing or replacing a licence

![System Admin License & edition page showing the License manager card.](../assets/screencaps/license-manager.png)

The Licence Manager card is for system administrators only. It shows the current edition, whether enforcement is enabled, and whether a licence is installed.

The own-tenant limit applies to the installation. Each own tenant has its own limits for active users and for models across all projects. Sign-in and session renewal require a verified signed licence. On startup Tessallite checks the stored licence, or the mounted file if no licence is stored. If the licence expires, you can still sign in to renew it. The page keeps the edition visible and reports that you cannot create tenants, models or users. To be warned by email or in the application before the licence expires, add a [License Expiring alert](../admin/alert-configuration.md).

To get a licence, use the **Get a license** button on the Edition & capacity card — it opens the download page at tessallite.io. Download the licence, keep the licence number, and upload the signed `license.json`.

To install or replace it, use the **Upload license file** button on the Licence Manager card:

- Choose your signed `license.json`. Tessallite verifies it (signature and expiry) before applying it; a rejected, expired, or wrongly signed licence is refused and the current licence is untouched.
- A valid licence is **stored in the platform database** and applied immediately — no restart.
- Because the licence lives in the database rather than a file, this works on **every** deployment, including read-only/serverless hosts such as Cloud Run. You do not need to configure a verification key or a writable licence file; the public verification key is built in.

### Reading the edition indicators

The top-bar edition chip and the Edition & capacity card can show a few distinct states, each meaning something different:

- **A plain edition name** (e.g. "Community") with no other marker — check the Licence Manager card for activation and expiry details.
- **"Not activated" next to the edition name** — Tessallite could not verify an active licence. For a new installation, provide the signed licence file before signing in.
- **A distinct error chip on the Licence Manager card, with a plain-language explanation** — the licence manager itself failed to load (a broken compiled manager, not a missing licence). This is different from "no licence installed": it means the platform could not even evaluate whatever licence state exists. A brief technical detail is shown only to system administrators, never to other users, to help diagnose the failure without exposing internals broadly.

## Required variables

| Variable | Purpose |
|---|---|
| `CREDENTIAL_ENCRYPTION_KEY` | Fernet symmetric key used to encrypt every source-DB and LLM provider credential at rest. Generate once with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. Use the dual-key window below to keep stored credentials readable during rotation. |
| `JWT_SECRET_KEY` | HMAC signing key for issued JWTs. Long, random, and unique per environment. Rotation invalidates every active session. |
| `POSTGRES_PASSWORD` | System database password. Used in the constructed DSN unless `SYSTEM_DATABASE_URL` is set explicitly. |
| `SYSTEM_ADMIN_EMAIL` | Login email for the bootstrap system administrator. Default `admin@tessallite.local`. |
| `SYSTEM_ADMIN_PASSWORD` | Password for the bootstrap system administrator. Minimum 12 characters, with at least one uppercase letter, one lowercase letter, and one digit. |
| `LICENSE_FILE_HOST` | Legacy/bootstrap host path to a signed licence file, normally `./license.json` in the bundle directory. The active uploaded licence is stored in the platform database. |
| `LICENSE_PUBLIC_KEYS` | No longer supported. Licences are verified only against the Tessallite key built into the product; a value set here is ignored (the Community installer warns, and model-service logs an error at startup if the variable reaches it). Remove it from older `.env` files. |

## Optional but recommended

| Variable | Purpose |
|---|---|
| `SYSTEM_DATABASE_URL` | Full DSN override when PostgreSQL lives outside the docker-compose stack. |
| `JWT_ALGORITHM` | JWT signing algorithm. Default `HS256`. |
| `JDBC_PORT`, `XMLA_PORT` | Gateway listen ports. Defaults `5433` and `8080`. |
| `QUERY_ROUTER_URL`, `MODEL_SERVICE_URL`, `OPTIMIZER_URL` | Internal service URLs. Defaults assume the docker-compose service names. |
| `CORS_ORIGINS` | Comma-separated CORS allow-list. Use machine names for LAN access. This replaces the default loopback list. |
| `CREDENTIAL_ENCRYPTION_KEY_PREVIOUS` | Comma-separated list of *old* encryption keys, set **only during a key-rotation window**. While set, the platform encrypts new values with `CREDENTIAL_ENCRYPTION_KEY` and can still decrypt anything that was written under a listed previous key. Leave it unset in normal running; add the old key here when you start a rotation, and remove it once the rotation is complete. |

## LLM provider keys

LLM API keys are never written to the database settings tables. When you create an **LLM Provider Config** row from the Model Builder Settings panel, the API key you supply is encrypted with `CREDENTIAL_ENCRYPTION_KEY` before it is stored in `llm_provider_configs`. To seed the bootstrap value, set the relevant variable in `.env` (e.g. `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`) and the bootstrap script reads it.

The non-secret routing fields — provider base URLs, model-name suggestions, the Anthropic API version header — live in `system_settings` under the `llm.*` keys and are editable from System Admin → Configuration.

## Rotating a secret

Apply each environment change from a shell without exported copies of the secrets. Schedule a maintenance window for service replacement and ask users to close Excel before redeploying the local development stack.

- **Community bundle** — Edit `.env` in the installed bundle and run `./install.sh` from that directory. Set `SEED_DEMO_TENANT=false` for this maintenance run to preserve any existing demo data. The installer recreates model-service, query-router, optimizer, scheduler, agent-service, and gateway when their key settings change. Wait for the installer and `./healthcheck.sh` to succeed.
- **Developer source checkout** — Edit `tessallite/.env` and run `bash deploy/fast-rebuild-deploy/fast-deploy.sh --force-recreate` from the repository root. Wait for the migration and smoke checks to pass.

### JWT signing key

Set the new `JWT_SECRET_KEY` and apply the change using the workflow above. The recreated services reject tokens signed with the old key. Verify a fresh sign-in and check that an old token is rejected.

### Credential encryption key

For Community, take a fresh checkpoint before editing either key. Follow “Recovery checkpoints” in the bundled Secret Rotation Runbook listed below. Retain the archive with its matching environment and referenced files.

1. Generate a new Fernet key using the command above. In the same edit, move the current value to `CREDENTIAL_ENCRYPTION_KEY_PREVIOUS` and set `CREDENTIAL_ENCRYPTION_KEY` to the new key.
2. Apply the change using the workflow above. New writes use the new key and stored credentials remain readable with the previous key.
3. As a system administrator, call `POST /api/v1/admin/rotate-credentials` to re-encrypt stored credentials. Keep both keys in place if the call fails. Resolve the reported failures and retry until the endpoint returns HTTP 200. Then call it once more and check that every count under `rotated` is 0, which shows nothing is left under the previous key.
4. Remove `CREDENTIAL_ENCRYPTION_KEY_PREVIOUS` and apply the change again using the same workflow. Verify that an existing source connection still works.

### Database password (Community bundle)

Do not change `POSTGRES_PASSWORD` in `.env` on its own. The database takes that value only when its volume is first created, so a changed `.env` value alone locks every service out of the existing database. Take a separate, fresh password checkpoint, change the password of the `tessallite` database role inside the bundle's PostgreSQL container, then put the same value in `.env`, set `SEED_DEMO_TENANT=false` and run `./install.sh` and `./healthcheck.sh`. Services cannot open new database connections between the two steps, so plan a short maintenance window.

See the Secret Rotation Runbook in the extracted Community bundle at `docs/guides/guides_secret-rotation-runbook.md` for checkpoint instructions and interrupted password recovery in section 3.1. For database restoration, see Day-2 operations, Restore in the bundle’s root README.md.

## What lives where

| Item | Lives in |
|---|---|
| Source DB passwords (per project_connection) | `project_connections.encrypted_credentials` — encrypted with `CREDENTIAL_ENCRYPTION_KEY` |
| LLM API keys (per llm_provider_config) | `llm_provider_configs.encrypted_api_key` — encrypted with the same key |
| JWT signing key, Fernet key, system admin password | `.env` only |
| Signed licence document | Uploaded from **System Admin → License & edition**, stored in `system_settings` as `license.document`; downloaded `license.json` files are operator records |
| JWT lifetime, rate limits, scheduler cadences, etc. | `system_settings` table (editable from the UI) |

> **Never commit `.env` or `license.json` to source control.** `.env.example` is the safe template to commit. Back up `.env` securely with the installation, and keep downloaded licence files in a secure operator archive.

## Related

- [System Configuration](system-configuration.md)
- [Configure environment variables](configure-environment-variables.md)
- [Workspace settings (tenant level)](../admin/workspace-settings.md)

---

← [System Configuration](system-configuration.md) | [Home](../index.md) | [Service Reference →](service-reference.md)
