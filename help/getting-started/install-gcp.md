---
title: "Deploy Tessallite to Google Cloud Platform"
audience: system-admin
area: getting-started
updated: 2026-06-24
---

## What this covers

Deploying Tessallite to Google Cloud Platform for an operator-managed environment. This is not the Community desktop bundle flow: local Community installs come from the signed website bundle, while GCP deployments use the `deploy/gcp` automation because they create cloud infrastructure.

## Before you start

- Role required: System Admin.
- A Google Cloud project with billing enabled is required.
- The gcloud CLI must be installed and authenticated. Run `gcloud auth login` before proceeding.
- Docker must be installed and running on your machine.
- The following GCP APIs must be enabled: Cloud Run, Artifact Registry, Secret Manager, Compute Engine, IAM, Cloud Build and Cloud Scheduler. The script enables them automatically if your account has permission.

## Steps

1. Open a terminal and navigate to `deploy/gcp/`.
2. For the first Tessallite installation in a new GCP project, run `deploy.bat --first-install-project PROJECT_ID` on Windows or `./deploy.sh --first-install-project PROJECT_ID` on Mac or Linux. Replace `PROJECT_ID` with the actual project ID. Use this confirmation only when the project has never hosted Tessallite and no backup depends on an earlier encryption key. For a previously used project, restore access to the original key in Secret Manager and run the script without the flag.
3. When prompted, enter your GCP project ID and the region you want to deploy to (for example, `us-central1`).
4. The script enables the required GCP APIs, creates the database/gateway infrastructure, stores secrets in Secret Manager, and sets IAM permissions for the Cloud Run service account.
5. The script builds Docker images for the platform services and pushes them to Artifact Registry.
6. The script deploys the Cloud Run services: model-service, query-router, optimizer, scheduler, agent-service, and frontend. The gateway and PostgreSQL run together on the Compute Engine VM.
7. The script runs database migrations and creates the first workspace and admin user. It prints prompts for the workspace slug and admin credentials.
8. When deployment completes, the script prints the public URL of each service. The XMLA endpoint is reachable over HTTPS. JDBC needs the gateway VM or another TCP-capable gateway host.

For an existing installation with legacy Artifact Registry images, rerun the full deploy script with its existing `config.env` to move future builds into an installation-specific path. Keep `config.env.teardown/` with the configuration so teardown can verify ownership.

Clear conflicting region and zone overrides before resuming an existing deployment. Use a separate configuration to install in a different location.

If a fresh hosted-demo deployment stops before demo bootstrap, fix the reported error and rerun the same launcher with the original `config.env`, its `config.env.teardown/` directory, and access to the original key in Secret Manager. Setup can resume without an administrator sign-in when a readable pending record and the creation records verify the disk and VM. This also applies if you disable public demo login after disk provisioning. If the interruption left a disk without a VM, `db-vm-create.sh` can provision the VM using the installation's recorded gateway address. Then rerun either deployment launcher to finish setup. For public demo login, a missing or unreadable pending record requires the protected administrator to sign in before rollout, even if sample-data completion was interrupted. If the administrator cannot sign in, use System Administration to restore access before retrying.

If you disable public demo login after bootstrap starts and before it finishes, rerun deployment with the original disk and VM. Successful sample-data setup records bootstrap completion. Finish this step before restoring a snapshot or replacing the VM.

After restoring a completed hosted-demo database or recreating its VM, keep the original key in Secret Manager and retain the installation records. When public demo login is disabled, deployment verifies the current disk and VM against those records.

## JDBC on GCP

The gateway VM serves JDBC on port 5433 and XMLA over HTTPS. Use the configured gateway hostname and allow access from your client networks in the gateway firewall rules.

If deployment reports a shared or unverified gateway DNS record, review that record with your DNS operator before retrying. Deployment leaves the existing record in place.

## Configuration

On GCP, deployment settings live in `deploy/gcp/config.env`. Non-secret values are written into the Cloud Run service manifests at deploy time; secrets such as the database URL, encryption key, JWT key, and admin password are stored in Secret Manager, not committed to the repo. The full list of every parameter — and which file carries it in each deployment mode — is in the configuration reference (`docs/guides/guides_configuration-reference.md`).

For GCP, install or replace the signed licence from **System Admin → License & edition** after the deployment is running. Tessallite verifies the uploaded `license.json`, stores it in the platform database, and applies it immediately.

The **System Admin → License & edition** page also shows edition, enforcement, capacity, and whether a licence is installed.

### Important: LLM cost safety

A hosted deployment is where LLM cost can run away fastest, so this setting matters most here:

- **`LLM_ALLOW_SERVICE_ACCOUNT_AUTH`** — keep it `false` (the default). While `false`, the conversational agent can authenticate **only** with a bring-your-own API key, so usage is billed to the key's owner. Setting it `true` would also allow cloud service-account billing (for example Google Vertex AI), which charges **your** GCP project directly — including for the public demo agent. Only enable it if you intend to pay for LLM usage from this project's billing account, and pair it with a hard quota on the Generative Language / Vertex AI API.

## Re-running the script

The script skips completed steps. To force a step to re-run, set its flag to `0` in `deploy/gcp/config.env`.

## Updating after code changes

Re-run the script. It always rebuilds images and redeploys services, even if other steps are skipped.

## Removing the deployment

Run `bash deploy/gcp/teardown.sh` from the repository root. On Windows, run it in Git Bash or use the batch launcher with Git for Windows installed. Full teardown reports the PostgreSQL VM and its data disk for manual cleanup. Use `--keep-db` to skip database-related cleanup. See [GCP teardown](../system-admin/teardown.md#gcp-teardown) for the resource list and cleanup instructions.

## Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| "API not enabled" | Script could not enable APIs automatically | Enable them manually in the GCP console and re-run |
| Build fails | Docker not running or network issue | Start Docker and check connectivity |
| JDBC connection refused | Gateway VM is unreachable on port 5433 | Verify the gateway hostname, VM status and client network firewall access |
| Services show unhealthy | Secrets not created before deploy | Re-run; the script creates secrets before deploying |

## Limitations

- **Installing from Windows.** The Windows launcher is not verified for version 2.0.1: the step that loads the demo data has not been confirmed from Windows. Install from Linux or macOS with `deploy.sh`.

## Related

- [Install locally](install-local.md)
- [First-time setup](first-time-setup.md)
- [Configure environment variables](../system-admin/configure-environment-variables.md)

---

← [Install Tessallite Locally](install-local.md) | [Home](../index.md) | [Connect a BI Tool via JDBC →](connect-a-bi-tool.md)
