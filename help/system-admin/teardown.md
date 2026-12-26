---
title: "Teardown"
audience: system-admin
area: system-admin
updated: 2026-04-17
---

## What this covers

How to remove a Tessallite deployment for both local (Docker Compose) and GCP targets. Covers what data is destroyed, what is left behind, and how to clean up aggregate tables in your data source.

---

## What deleting the PostgreSQL data destroys

Removing the PostgreSQL data deletes the following:
- All workspace metadata (workspaces, users, connection definitions)
- All semantic model definitions (tables, joins, dimensions, measures, aggregates)
- The query miss log and optimizer recommendations
- Aggregate build history and refresh schedules

Teardown does **not** remove:
- Your source data — Tessallite never writes to your source tables.
- Aggregate tables built in your target schema. These are plain tables in your data source and must be dropped manually.

---

## Local teardown

### Stop containers and preserve data

- **Community bundle** — Run `./uninstall.sh` from the bundle directory and type `YES`. Start the installation again with `./install.sh`.
- **Developer source checkout** — From the repository root, run `bash deploy/local/teardown.sh --keep-data` or `deploy\local\teardown.bat --keep-data` and confirm. Start it again with [fast-deploy](deploy-local.md#starting-and-stopping).

### Stop containers and delete all data

Deleting the `postgres_data` volume permanently removes workspace metadata, models, and aggregate definitions. Back up the database and its configuration first.

- **Community bundle** — Run `./uninstall.sh --volumes` and type `YES`.
- **Developer source checkout** — Read the deletion prompt from `bash deploy/local/teardown.sh` on Linux or macOS, or run `deploy\local\teardown.bat` on Windows. Confirm only when you intend to delete the volume.

### Remove aggregate tables from your data source

Teardown preserves aggregate tables in your target schema. If you also want to delete those tables, verify the exact table names in your workspace connection settings before dropping them.

---

## GCP teardown

From the checkout used to deploy, run the teardown script in Bash. It reads the project, region, zone and deployment settings from `deploy/gcp/config.env`.

```bash
bash deploy/gcp/teardown.sh
```

Verify the displayed project, region and zone and type `delete everything` to start. The script uses the location saved in `config.env`. On Windows, run the Bash command in Git Bash or use `deploy\gcp\teardown.bat` from Command Prompt with Git for Windows installed.

Keep `config.env.teardown/` with `config.env`. Full teardown retains and reports Cloud Run services, Scheduler jobs, domain mappings and DNS, the PostgreSQL VM and its data disk, standard, archive and instant snapshots, gateway addresses, Artifact Registry resources and budgets. Verify each resource in the original project or billing account and check who uses it before removing it manually. Keep a verified recovery backup before removing the VM, disk or snapshots.

Teardown retains Secret Manager secrets for manual review. Another installation can add versions to a shared secret without changing its creation ETag. Verify ownership and check workload and backup dependencies before removing any secret. Keep the `CREDENTIAL_ENCRYPTION_KEY` and `CREDENTIAL_ENCRYPTION_KEY_PREVIOUS` versions needed to restore retained database disks, snapshots, or backups.

Keep the original project, region, zone and VM name with the saved ownership records. Full teardown reports retained data even when the gateway address or DNS is unverified. It lists recorded and unrecorded budget candidates for manual review. After cleaning up secrets manually, rerun full teardown so a later deployment can provision missing secrets.

Full teardown keeps the database setup state for recovery. A later deployment clears the migration, tenant and sample-data completion flags after it verifies creation of a blank database disk. Reusing a retained disk or restoring a snapshot preserves those flags.

A later deployment or standalone VM creation requires the original recovery key unless the operator confirms a first installation for the whole GCP project and the resource checks pass. Logical backups stored outside Compute Engine can still need that key after the VM, disk, snapshots and original configuration are gone.

Teardown captures ownership records before confirmation. It reports recorded service account IDs and any expected VM or Cloud Run service accounts without creation records for manual cleanup. An account with the same ID can serve a later installation, so check its current consumers before removing it. Setup records the exact IAM condition and the grantee's immutable service account ID for each new grant, including grants to pre-existing accounts. Teardown can revoke an eligible project or act-as grant when the IAM policy identifies a deleted grantee with the recorded ID and condition. Google Cloud checks the inspected policy's ETag before applying the update. Active grants, grants without creation evidence and grants without an enforceable policy ETag are reported for manual cleanup. Teardown keeps their ownership records. The logging grant stays while the database VM or another workload needs it. Artifact Registry writer grants, legacy grants without a grant-specific condition, the certificate DNS role and shared PostgreSQL, JDBC and XMLA firewall rules remain for manual review.

Use `--keep-db` to skip the database VM, gateway, registry, secret, snapshot and budget cleanup steps. This mode keeps the VM's act-as grant and the project and registry grants. The standalone `db-vm/db-vm-kill.sh` command reports the VM, disk and snapshots for manual cleanup and preserves their records. Rerun it after removing the VM and disk to clear the VM settings.

When inspection of retained resources is inconclusive, teardown lists them for manual review, keeps their settings and ownership records, and continues with independent cleanup. This includes the database VM, disk and snapshots. If the VM cannot be inspected, its service account and dependent grants are retained. Teardown keeps the saved frontend domain until its mapping and CNAMEs in the configured and previously recorded Cloud DNS zones are confirmed absent. It can report retained CNAMEs after changes to `APP_DOMAIN` or `DNS_ZONE`. Errors that prevent automatic cleanup are reported as incomplete cleanup. Keep the ownership records so later runs can verify resources after manual cleanup. See the GCP deployment README for gateway and budget recovery procedures.

---

## Related

- [Upgrade](upgrade.md)
- [Deploy Locally](deploy-local.md)
- [Deploy on GCP](../getting-started/install-gcp.md)

---

← [Service Reference](service-reference.md) | [Home](../index.md) | [Upgrade →](upgrade.md)
