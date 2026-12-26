---
title: "Deploy Locally"
audience: system-admin
area: system-admin
updated: 2026-12-23
---

![Terminal showing healthy services.](../assets/screencaps/deploy-local-docker-ps.png)

## What this covers

Detailed operations reference for a local Docker Compose deployment. For Community Edition, start from the signed release bundle and `install.sh`; this page explains what to do after the bundle is installed, how to manage the Compose stack, and how `.env` is used. A source checkout is a developer workflow, not the normal install path.

---

## Community licence activation

Before the first Community startup, put the signed licence file at the path specified by `LICENSE_FILE_HOST`. Tessallite checks the licence at every startup. Sign-in is blocked if no verified licence is available. If a signed licence expires, a system administrator can still sign in to renew it.

## Requirements

- Docker Desktop 24 or later with Compose v2.
- Minimum 2 CPUs and 4 GB RAM for a development deployment. 4 CPUs and 8 GB RAM recommended for sustained use.
- Ports 3000, 8001, 8080, and 5433 free on the host. If you use the developer Excel add-in path, port 3443 must also be free for HTTPS.
- A signed Community licence at `./license.json` when licence enforcement is enabled.
- For development deployments, install Python 3, OpenSSL, and Node.js. For first-time Linux setup without the add-in, set `SKIP_CERTS=1` to skip the Node.js step. The installer still prepares both TLS pairs and validates the frontend certificate mounts using `tessallite/.env`. On Windows, install Git for Windows for Git Bash.

---

## Starting and stopping

In the signed Community bundle directory, run `./install.sh` to start the stack or apply configuration changes. Run `./healthcheck.sh` to verify it. To stop the stack and keep the data, run `./uninstall.sh` and confirm with `YES`. Run `./install.sh` again to bring it back.

For a source checkout, complete the first-time setup with `deploy/local/deploy.sh` or `deploy\local\deploy.bat`. For subsequent rebuilds and redeployments, save your work and close Excel, then run fast-deploy from the repository root. It reads `tessallite/.env`, runs the required migrations, and checks the stack.

```bash
bash deploy/fast-rebuild-deploy/fast-deploy.sh   # Linux / macOS
deploy\fast-rebuild-deploy\fast-deploy.bat      # Windows
```

To stop the development stack and preserve the database, run `bash deploy/local/teardown.sh --keep-data` or `deploy\local\teardown.bat --keep-data`. See [Teardown](teardown.md) for both paths.

The first-time development installer verifies that the configured account can sign in as an active Tenant Admin for the selected workspace. On later runs it checks that the saved account is still active and has the Tenant Admin role. If verification fails, sign in as System Admin and check the account in System Administration. Set `ADMIN_EMAIL` in `deploy/local/config.env` to an active Tenant Admin for that workspace, then rerun the installer. Use fast-deploy to start the web UI if needed.

---

## Accessing the web UI (HTTP and HTTPS)

A Community bundle deployment serves the web UI at:

- **`http://localhost:3000`** — the main local UI.

A developer source checkout may also serve HTTPS for the Excel add-in:

- **`https://localhost:3443`** — HTTPS, using a locally-generated certificate. This is the address you use for the **Excel add-in**: Microsoft Office only loads add-ins served over HTTPS, so the add-in's manifest points at `https://localhost:3443`, not the HTTP port.

Fast-deploy on Linux and Windows validates and renews the frontend and gateway certificates using the local development CA. The Windows batch launcher leaves the Windows trust store unchanged, including when run over SSH. Follow the [Excel add-in setup instructions](../analyst-guides/excel-add-in-scenarios-step-by-step.md) to install trust on each client PC.

---

## Persistent data

Tessallite uses one named volume: `postgres_data` (Community Compose and the local developer stack). It stores workspace metadata, model definitions, aggregate build history, and the query miss log. Some older help pages said `tessallite_pgdata`; that name is not the Compose volume.

The installation uses the official PostgreSQL 15 image, and a Tessallite upgrade can bring a newer PostgreSQL 15 image with it. Updating PostgreSQL at any other time, or moving to another major version, is the operator's own task.

The data-preserving stop procedures keep this volume across deployments. See [Teardown](teardown.md) for the commands that explicitly delete it.

---

## Environment variable configuration

For Community, `install.sh` creates `.env` from `.env.example` if needed, generates missing secrets, and preserves values already present. Review `.env` before first use if you need to change ports, public URLs, or licence paths. The minimum important values are:

```
POSTGRES_PASSWORD=your-strong-password
CREDENTIAL_ENCRYPTION_KEY=your-fernet-key-here
JWT_SECRET_KEY=your-jwt-secret-minimum-32-characters
SYSTEM_ADMIN_PASSWORD=your-admin-password
LICENSE_FILE_HOST=./license.json
```

Never commit `.env` or `license.json` to source control. In the release bundle, `.env` is runtime state; in a source checkout, `.env` is still local-only and ignored by git. See [Configure Environment Variables](configure-environment-variables.md) for the full variable list and ownership rules.

To replace a licence after the stack is running, open **System Admin → License & edition** and click **Upload license file**. Tessallite verifies the signed `license.json`, stores it in the platform database, and applies it immediately without restarting the stack.

---

## Environment variable reference

| Variable | Required | Default | Description |
|---|---|---|---|
| `POSTGRES_PASSWORD` | Yes | — | Password for the internal PostgreSQL user. Docker Compose uses this to build the connection URL for every service. |
| `CREDENTIAL_ENCRYPTION_KEY` | Yes | — | Fernet key for encrypting source database credentials. Generate with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |
| `JWT_SECRET_KEY` | Yes | — | Signs user session tokens. Minimum 32 characters. |
| `SYSTEM_ADMIN_EMAIL` | No | `admin@tessallite.local` | System admin login email. |
| `SYSTEM_ADMIN_PASSWORD` | Yes | — | System admin password. Minimum 12 characters, with at least one uppercase letter, one lowercase letter, and one digit. |
| `LICENSE_FILE_HOST` | No | `./license.json` | Legacy/bootstrap host path to a signed local licence file. The License Manager upload stores the active licence in the platform database. |
| `LICENSE_PUBLIC_KEYS` | No | — | No longer supported. Licences are verified only against the Tessallite built-in key; a value set here is ignored (the Community installer warns, and model-service logs an error at startup if the variable reaches it). Remove it from older `.env` files. |
| `JDBC_PORT` | No | `5433` | Host port for the JDBC listener. |
| `XMLA_PORT` | No | `8080` | Host port for the XMLA listener. |
| `GATEWAY_LOG_LEVEL` | No | `INFO` | Gateway logging level for the development stack. |

---

## Enabling debug logging

```
GATEWAY_LOG_LEVEL=DEBUG
```

For a source checkout, set this value in `tessallite/.env` and apply it with [fast-deploy](#starting-and-stopping). Return the level to `INFO` after troubleshooting.

---

## Related

- [Architecture Overview](architecture-overview.md)
- [Configure Environment Variables](configure-environment-variables.md)
- [Install Tessallite Locally](../getting-started/install-local.md)

---

← [Architecture Overview](architecture-overview.md) | [Home](../index.md) | [Deploy on GCP →](deploy-gcp.md)
