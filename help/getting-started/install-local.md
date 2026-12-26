---
title: "Install Tessallite Locally"
audience: system-admin
area: getting-started
updated: 2026-12-17
---

## What this covers

Installing Tessallite Community Edition on a local machine from the signed release bundle downloaded from the Tessallite website. This is the normal install path for users and evaluators. A Git repository clone is only for developers working on the source code.

## Before you start

- Role required: System Admin. You are setting up the platform itself.
- Docker Desktop with Compose 2.26 or later must be installed and running.
- At least 4 GB of RAM is required. 8 GB is recommended.
- Ports 3000, 3443, 8001, 8080, and 5433 must be free on your machine before running the installer.
- You need a signed Community licence file from https://tessallite.io.
- OpenSSL, python3 and curl must be available on the host; the installer stops if one is missing. Signature verification needs OpenSSL 3 or Python's `cryptography` package.

## Steps

1. Open https://tessallite.io/register.html, download the signed Community licence and keep the licence number. You do not enter any personal data. The number is also in the file, as `license_id`. Quote it when you contact Tessallite about the licence.
2. Download the current Tessallite Community release bundle from the website.
3. Save [`verify-bundle.sh`](https://github.com/tessallite/tessallite-community/blob/main/verify-bundle.sh) from the official Community
   source repository alongside the archive and its two detached verification
   files.
4. Run the trusted launcher with your licence. It verifies the archive before
   starting the bundle installer.

   ```bash
   bash verify-bundle.sh --install tessallite-community-X.Y.Z.tar.gz --license /path/to/license.json
   ```

5. The installer checks Docker, ports, disk space, the bundle signature, and the licence file. The key that verifies the licence is built into the product, so there is no key to configure. It creates `.env` from `.env.example` if needed, generates strong secrets, loads the required archive `images/images.tar`, starts the stack, and runs the system schema migration. It does **not** seed the demo tenant by default: a fresh install starts empty. The demo administrator's password is generated when the demo is seeded; see [Demo tenant](acme-demo-tenant.md). To include the demo dataset, set `SEED_DEMO_TENANT=true` in `.env` before running `./install.sh` (or seed it later from the in-app demo-reseed control).
6. When the installer completes, open `http://localhost:3000`. From another computer, open the HTTPS address the installer prints, for example `https://reports-server:3443`. A browser keeps you signed in only over HTTPS, and that computer must first trust the certificate authority file the installer names.

## What starts

After the script completes, the following services are running. Only the first five addresses are published on the host; the other services are reached only inside the installation's own Docker network.

| Service | Address | What it does |
|---|---|---|
| Frontend | http://localhost:3000 | Web management interface |
| Excel add-in (HTTPS) | https://localhost:3443 | Excel add-in files and the web interface over HTTPS |
| Gateway (JDBC) | localhost:5433 | BI tool database connection (PostgreSQL wire protocol, a TCP port rather than HTTP; TLS is required) |
| Gateway (XMLA) | http://localhost:8080 (https when `GATEWAY_XMLA_TLS_ENABLED=true`) | Excel and Power BI connection |
| Model Service | http://127.0.0.1:8001, this machine only | Metric definitions and access control; used by the installer and the health check |
| Query Router | Internal only | Query parsing, routing, and execution |
| Optimizer | Internal only | Automatic aggregate creation |
| Scheduler | Internal only | Aggregate refresh and drift detection |
| Agent service | Internal only | Conversational questions about your models |
| PostgreSQL | Internal only | Platform database |

The host port numbers follow `FRONTEND_HOST_PORT`, `ADDIN_HOST_PORT`, `JDBC_HOST_PORT`, `XMLA_HOST_PORT` and `MODEL_SERVICE_HOST_PORT` in `.env`. The bundle's `evidence/port-matrix.md` lists every port. To check every service, including the internal ones, run `./healthcheck.sh` in the bundle directory.

## Configuration

All bootstrap settings live in one file: `.env` in the bundle directory, created from `.env.example`. `install.sh` fills empty secret values such as `POSTGRES_PASSWORD`, `JWT_SECRET_KEY`, `SYSTEM_ADMIN_PASSWORD`, and `CREDENTIAL_ENCRYPTION_KEY`; it does not overwrite values you already set.

Licence activation starts from a signed `license.json` file. The installer can check the file beside the bundle, and the in-product License Manager can then store an uploaded licence in the platform database. The signed licence is verified locally before it is applied.

Every licence carries its expiry date inside its signed content and lasts one year from its issue date unless your agreement sets another term. Tessallite checks the date against the server clock and never contacts Tessallite to do so, so an air-gapped installation works the same way. Before the licence expires, get a new licence (Community: download a new one from the same page) and upload it on the License & edition page.

![System Admin License & edition page showing the License manager card.](../assets/screencaps/license-manager.png)

After first install, a system administrator can open **System Admin → License & edition** to see the active edition, capacity, enforcement state, and whether a licence is installed. The **Upload license file** button lets the admin choose a replacement `license.json`; Tessallite verifies the signature and expiry, stores the licence in the platform database, and applies it without a restart.

Day-to-day operational tuning (rate limits, cache, scheduler cadence) is editable later from the **System Admin → Configuration** screen, so you rarely touch `.env` again after setup except for secrets, host ports, licence replacement, or upgrades.

### Important: LLM cost safety

If you turn on the conversational agent, each project supplies its own LLM API key, so usage is billed to your own provider account. One setting protects you from accidental platform-side charges:

- **`LLM_ALLOW_SERVICE_ACCOUNT_AUTH`** — leave this `false` (the default). While `false`, an agent can authenticate **only** with a bring-your-own API key. Setting it `true` would also allow cloud service-account billing (for example Google Vertex AI), which charges the **machine's** cloud project instead of the key — an easy way to run up unexpected cost. Only enable it if you intend to pay for LLM usage from the host's cloud account.

The full per-parameter catalogue, including which file carries it in each deployment mode, is in the configuration reference (`docs/guides/guides_configuration-reference.md`).

## Re-running the script

The installer is idempotent. Re-running `./install.sh` preserves existing `.env` values and re-checks the stack. This is useful after an interrupted first install or a host restart.

## Stopping the services

In the bundle directory, run `./uninstall.sh` and type `YES` to stop the services and keep the database. To start them again, run `./install.sh`.

To delete the database as well, back up `.env`, `license.json`, and the PostgreSQL volume first. Run `./uninstall.sh --volumes` and type `YES`.

## Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| Port already in use | Another application is using port 3000, 3443, 8001, 8080, or 5433 | Stop the conflicting application or change the port in `.env` before re-running `install.sh` |
| Docker not found | Docker Desktop is not installed or not running | Install Docker Desktop and start it before running the script |
| Licence rejected | `license.json` is missing, corrupt, expired, or not signed by a trusted Tessallite key | Copy the downloaded licence file again, or download a new licence from tessallite.io, and upload that signed file |
| License manager cannot upload a file | The selected file is not valid JSON, is expired, or is not signed by a trusted Tessallite key | Download the latest licence again from tessallite.io and upload that signed `license.json` |
| Bundle signature fails | Wrong release key or modified bundle | Stop. Re-download the bundle and verify the key from tessallite.io |
| `images/images.tar` is missing | Incomplete download or extraction | Stop. Verify the archive checksum and the signature on the checksum manifest. Extract the verified archive again in a clean directory. If verification fails or the file is still missing, download a fresh release and verify it before extracting. |
| localhost:3000 shows nothing | Services still starting | Wait 60 seconds and refresh |

## Related

- [First-time setup](first-time-setup.md)
- [Install on GCP](install-gcp.md)
- [Service reference](../system-admin/service-reference.md)

---

← [Demo tenant: acme-demo](acme-demo-tenant.md) | [Home](../index.md) | [Deploy Tessallite to Google Cloud Platform →](install-gcp.md)
