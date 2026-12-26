---
title: "Deploy on GCP"
audience: system-admin
area: system-admin
updated: 2026-12-06
---

## What this covers

GCP-specific architecture for a production Tessallite deployment: how services are distributed across Cloud Run and a Compute Engine VM, the database connection model, service account permissions, health check configuration, and instance scaling.

---

## Architecture on GCP

Most Tessallite services run as Cloud Run services. The PostgreSQL metadata database and the JDBC/XMLA gateway run together on a single **Compute Engine VM** (see `deploy/gcp/db-vm/`). This split exists because Cloud Run only serves HTTP — it cannot accept raw TCP connections on port 5433 that JDBC clients require, and it cannot host a persistent PostgreSQL process.

The Compute Engine VM hosts:
- PostgreSQL (the system database plus per-tenant schemas)
- The JDBC/XMLA gateway, which listens on TCP 5433 (JDBC) and TCP 8080 (XMLA)

The Cloud Run services (model-service, query-router, optimizer, scheduler, agent-service, frontend) connect to PostgreSQL using a full connection URL stored in Secret Manager.

---

## Environment variables for GCP

The three secrets that every Cloud Run service must have at startup are stored in Secret Manager and mounted as environment variables:

| Variable | Purpose |
|---|---|
| `SYSTEM_DATABASE_URL` | Full PostgreSQL connection URL pointing at the Compute Engine VM. Format: `postgresql+asyncpg://user:password@<vm-ip>:5432/tessallite_system` |
| `CREDENTIAL_ENCRYPTION_KEY` | Fernet key used to encrypt source database credentials at rest. Generate with `from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())` |
| `JWT_SECRET_KEY` | Secret used to sign user session tokens. Minimum 32 characters. |

The signed licence is stored there too. Before the first deployment, put the path of your `license.json` in `LICENSE_FILE_HOST` in `deploy/gcp/config.env`. The installer stops if it is missing, because nobody can sign in without a licence. When you renew it later, upload the new file on the [License & edition page](credentials-and-env.md).

The `SYSTEM_ADMIN_PASSWORD` is also required on first startup. The settings are explained in [Configure environment variables](configure-environment-variables.md); the complete list is in the file `docs/guides/guides_configuration-reference.md` of the source code.

---

## Service account permissions

| Role | Required by | Purpose |
|---|---|---|
| `roles/secretmanager.secretAccessor` | All Cloud Run services | Read secrets from Secret Manager at startup |
| `roles/run.invoker` | All services | Allow inter-service HTTP calls within Cloud Run |
| `roles/artifactregistry.writer` | Build / deploy service account | Push and pull images from Artifact Registry |
| `roles/run.admin` | Build / deploy service account | Deploy Cloud Run services |

---

## Health checks

Each Cloud Run service exposes `GET /health` on its HTTP port. A healthy response returns HTTP 200 with `{"status":"ok"}`. The scripted deploy configures Cloud Scheduler wake-up jobs that ping this endpoint to keep the scheduler and optimizer alive (see Instance scaling below).

---

## Instance scaling, scale-to-zero, and wake-up jobs

Cloud Run bills only while an instance is handling a request, so most Tessallite services are deployed to **scale to zero** — when no traffic arrives, Google stops the container and you pay nothing for it. The trade-off is the *cold start*: the first request after an idle period waits a second or two while a new instance boots.

How the scripted deploy (`deploy/gcp`) configures each service:

- **gateway** — keep warm where JDBC is in use (`--min-instances=1`), because JDBC clients hold long-lived connections that cannot tolerate a cold start mid-session. An XMLA-only gateway can tolerate scale-to-zero.
- **scheduler and optimizer** — deployed with `min-instances=0` and `cpu-throttling=false` on gen2 execution. They cost nothing while idle but keep full CPU during a request.
- **other platform services** — scale to zero; a cold start on the first request is acceptable.

**The wake-up problem.** The scheduler and optimizer fire their refresh and sweep jobs with an in-process scheduler (APScheduler). A container that has scaled to zero has *no running process*, so it cannot fire a job on its own — a refresh due at 02:00 would simply never run if nothing woke the service. To solve this without paying for an always-on instance, the deploy creates two **Cloud Scheduler** jobs that ping each service's `/health` endpoint on a `*/15 * * * *` schedule (every 15 minutes, on the quarter hour, UTC):

| Cloud Scheduler job | Wakes | What it does |
|---|---|---|
| `tessallite-scheduler-wakeup` | scheduler | Brings the scheduler up so any due refresh jobs fire |
| `tessallite-optimizer-wakeup` | optimizer | Brings the optimizer up so its sweeps fire |

Both jobs fire on the cadence set by `SCHEDULER_WAKEUP_CRON` (default `*/15 * * * *`; set it before deploying to change both jobs). The deploy enables the `cloudscheduler.googleapis.com` API automatically, and `teardown.sh` reports both jobs for manual cleanup.

**What this means for you as an operator.** Scheduled work runs on the quarter-hour grid, not to the exact second you configured — a job set for 02:07 effectively runs at the next wake-up (02:15), so with the default a scheduled job can start up to 15 minutes late. A longer `SCHEDULER_WAKEUP_CRON` interval widens that delay to the full interval. If refreshes look like they are being *missed*, do not suspect the scheduler first: confirm both wake-up jobs exist with `gcloud scheduler jobs list` and are not failing. A disabled or deleted wake-up job is the most common cause of "my aggregates stopped refreshing in the cloud".

---

## Non-interactive (autonomous) deploy

`deploy/gcp/deploy.sh` is the interactive, step-tracked deploy used for the first bring-up. For repeat deploys, CI, or unattended runs, use `deploy/gcp/auto-deploy.sh`, which builds and deploys without prompts:

```bash
bash auto-deploy.sh                 # all 8 services (default)
bash auto-deploy.sh platform        # the 7 platform services only
bash auto-deploy.sh chat            # conversational-client only
bash auto-deploy.sh <service-name>  # one named service, e.g. tessallite-scheduler
```

Useful flags: `--skip-build` (deploy existing images without rebuilding), `--skip-iam` (skip the public-invoker IAM binding), and `--dry-run` (print the plan and resolved URLs without changing anything). Run the interactive `deploy.sh` once first — `auto-deploy.sh` assumes the one-time bootstrap (project/API enablement, IAM, database, Artifact Registry) is already in place.

---

## Database firewall (scripted deploy)

The metadata database has no public exposure. The Cloud Run services that use it (model service, query router, scheduler, optimizer and agent service) are attached to the VPC with **Direct VPC egress**, and every database URL points at the database VM's **private** address. Port 5432 is therefore never opened to the internet: the built-in `default-allow-internal` firewall rule already lets the services reach it.

How the deploy keeps it that way:

- Step 3 records the VM's private address as `VM_INTERNAL_IP` and writes it into `SYSTEM_DATABASE_URL` and the three `RUNTIME_*_DATABASE_URL` secrets.
- Step 7 renders the network settings into each service from `VPC_NETWORK` and `VPC_SUBNET` (both `default` unless you set them in `config.env`). Only private-range traffic goes through the VPC; calls to the internet, such as an AI provider, leave Cloud Run directly as before.
- Step 9 initializes sample schemas on the VM over SSH (IAP). It keeps existing sample data and can retry a completed load without reseeding.
- `POSTGRES_SOURCE_RANGES` still controls the optional `allow-postgres-from-cloudrun` rule. Set it to the private subnet (for example `10.138.0.0/20`). Do not set `0.0.0.0/0`: the deploy refuses it unless `ALLOW_PUBLIC_POSTGRES=true`, which is for a disposable demo only.

**Pitfall:** a redeploy that replaces a service without the network settings cuts it off from the database. Always deploy through the scripts (steps 7 and `redeploy.sh`), which carry the settings in the service templates.

**Example:** to connect to the database yourself, open an SSH session to the VM with `gcloud compute ssh tessallite-db --zone us-west1-b --tunnel-through-iap` and run `sudo docker exec -it tessallite-postgres psql -U postgres -d tessallite_system`.

---

## Reset a hosted system database

`deploy/gcp/db-vm/db-vm-reset.sh` replaces the hosted system database with a trusted archive during a maintenance window. The full procedure, prerequisites and backup handling are in `deploy/gcp/README.md`, section "Reset a hosted system database".

Before the swap, the reset checks the restored tenant registry. The replacement must contain at least one active organisation (tenant).

- **Active organisations** get the full check: their registry entry, a tenant session to the staging database, their own metadata schema and tables, the tenant migration revision, and the governed-read probe.
- **Disabled organisations** cannot open a tenant session, so they get only two checks: their registry entry (valid slug, display name, active flag, and a schema prefix equal to the slug) and that their stored database credentials decrypt with the configured keys. They are not probed. The reset output lists each one as `Skipping disabled tenant <slug>`.

If a disabled organisation's stored credentials cannot be decrypted, the reset stops and the hosted database stays in place. Fix the credential key configuration or the archive before retrying.

**Pitfall:** a disabled organisation's metadata is not verified by the reset. Before you enable it again after a reset, check that it opens and answers a known query.

---

## Demo login on cloud builds

The frontend can be built with a one-click **"Sign in to demo"** button, controlled by build-time variables baked into the served bundle:

- `VITE_ENABLE_DEMO_LOGIN` — set to `true` to show the demo-login button.
- `VITE_DEMO_TENANT_SLUG`, `VITE_DEMO_EMAIL`, `VITE_DEMO_PASSWORD` — the demo credentials the button signs in with.

Because these are compiled into the JavaScript bundle, the demo password is **not a secret** — anyone who opens the page can read it. Only enable demo login on a throwaway demo tenant, never on a deployment that holds real data. To disable it, leave `VITE_ENABLE_DEMO_LOGIN` unset (or `false`) and rebuild the frontend image.

---

## Estimated cost

Cost depends on region, VM shape, disk type and size, reserved external-IP state, Cloud Run traffic, and network egress. Suspending stops VM compute, but the persistent disk and a reserved external IP can continue to incur charges while idle. Check the current [Compute Engine disk pricing](https://cloud.google.com/compute/disks-image-pricing), [external IP pricing](https://cloud.google.com/vpc/network-pricing#ipaddress), and [Cloud Run pricing](https://cloud.google.com/run/pricing) for the deployment region before budgeting. Use `suspend.sh` to stop compute between sessions; do not treat suspension as zero cost.

Suspend and resume now fail closed: success is printed only after the wake-up scheduler
jobs, public IAM, gateway, database readiness, and VM state have been verified. A partial
transition exits nonzero; correct the reported state before retrying.

---

## Related

- [Deploy Locally](deploy-local.md)
- [Configure Environment Variables](configure-environment-variables.md)
- [Install on GCP](../getting-started/install-gcp.md)

---

← [Deploy Locally](deploy-local.md) | [Home](../index.md) | [Deploy on Kubernetes →](deploy-kubernetes.md)
