---
title: "Upgrade"
audience: system-admin
area: system-admin
updated: 2026-12-13
---

## What this covers

How to upgrade a running Tessallite installation to a new version for both local (Docker Compose) and GCP deployments. Includes database backup, image update, health verification, and rollback procedure.

> **Warning:** Always back up the internal PostgreSQL database before upgrading. A new version may apply schema migrations that cannot be reversed automatically.

---

## Local upgrade

### Community bundle

Each release unpacks into its own `tessallite-community-<version>` folder. The new folder has no `.env` until you carry the current one into it. The `.env` holds the database password and the key that decrypts stored source credentials, so the installer refuses to start against the existing database without it.

1. In the current bundle folder, stop the stack with `./uninstall.sh` (type `YES`, keep the volumes) so that no service writes, the scheduler and optimizer included, then run `ENV_FILE=.env ./backup_restore.sh backup-volume ./pre-upgrade.tgz`. The helper backs up the bundled PostgreSQL only. If `.env` sets `RUNTIME_*_DATABASE_URL` to another PostgreSQL server, the installer also migrates that runtime database: back it up now, while the stack is still stopped, with your own PostgreSQL tools, and make sure nothing else writes to it. The two backups then hold the same moment, which a rollback needs; if the old stack is started again before the upgrade, take both again. Keep a copy of the backups, `.env` and the files `.env` names (licence, XMLA publication archives, certificates) securely outside the bundle.
2. Verify the new signed release archive, unpack it beside the current folder, and in the new folder run `python3 installation_files.py carry ../tessallite-community-OLD`. It copies `.env` and every host file `.env` names: the licence (`LICENSE_FILE_HOST`), the gateway certificates and the Kerberos keytab (`KRB5_KTNAME`). A relative path is copied to the same place in the new folder with its permissions, owner and access list; an absolute path is checked and used in place, and a file named by several settings is copied once. A relative path with a `..` step, such as `./extra/../license.json`, stops the upgrade before any files are copied. The message identifies the setting, its current value and the previous installation’s `.env` file. Edit that setting in the previous `.env` to point to the intended file without `..` steps. Use an absolute path for a file outside the bundle. Quote the path if it contains spaces or `#`, then rerun the carry command. Run it as root or as the files' owner: it checks everything before copying and refuses when it cannot give a copy its owner or access list, or when a file already in the new folder differs in content, permissions, owner or access list. To keep a generated JDBC pair during upgrade or rollback, name both files in the previous `.env` as described in the bundle README under JDBC transport. Run the transfer and installer as the owner of `.jdbc`. The directory must have mode `0700` and neither it nor the files may be symbolic links. Replace any exposed pair and update client trust. It never overwrites a file and prints no secret values. When the runtime database is on another server, add `--runtime-backup-taken` to confirm its backup from step 1, taken while the stack was stopped. Set `SEED_DEMO_TENANT=false` in the new `.env` unless you intend to reseed the built-in demo tenant.
3. Run `./install.sh` from the new folder. It starts the updated services, runs system, runtime, and tenant migrations, and verifies that the deployment serves requests.
4. Run `./healthcheck.sh`. If a check fails, follow [Service Not Starting](../troubleshooting/service-not-starting.md). Keep the previous folder and the backups until the upgraded installation has been checked.

### Developer source checkout

Update the checkout to the desired revision. Save open work and close Excel, then run `bash deploy/fast-rebuild-deploy/fast-deploy.sh` from the repository root, or `deploy\fast-rebuild-deploy\fast-deploy.bat` on Windows. The script runs migrations and the post-deployment smoke check.

---

## GCP upgrade

Deploy the new release with the procedure in [Deploy on GCP](deploy-gcp.md) and the GCP deployment guide, `deploy/gcp/README.md`. Before upgrading, take the database backup that guide's "Backup and retention" section describes.

## Rollback

If a service fails after upgrade:

- **Community:** Migrations only move forward, so the previous release cannot run on an upgraded database. Recover into a separate installation with its own Compose project and leave the failed one and its data untouched until the recovered one passes its checks. Changes made since the step 1 backup are lost. The previous release has no `installation_files.py`, so the commands below run the one in the new folder. The examples keep `tessallite-community-OLD` (the previous installation) and `tessallite-community-NEW` (the failed upgrade) side by side.
  1. To keep the failed state for investigation, stop all application services and external writers. Leave only PostgreSQL running. The logical dump copies databases separately, so writes during the dump can leave them inconsistent. Back up any external runtime database separately while writers remain stopped. In the new folder run `ENV_FILE=.env ./backup_restore.sh backup-logical ./failed-upgrade.sql.gz`. If its PostgreSQL does not start, run `./uninstall.sh` (type `YES`, keep the volumes), then `ENV_FILE=.env ./backup_restore.sh backup-volume ./failed-upgrade.tgz`.
  2. In the folder that holds both bundle folders, unpack the verified archive of the previous release into a new `recovery` folder, then run `python3 tessallite-community-NEW/installation_files.py carry tessallite-community-OLD --into recovery/tessallite-community-OLD --project tessallite-community-recovery` (add `--runtime-backup-taken` when the runtime database is on another server). The archive itself is not changed. The command refuses a recovery folder that is the previous or the new folder or already has a `.env`, and a project name that belongs to the previous or the failed installation or that Docker already knows. It copies the same files as an upgrade and sets `COMPOSE_PROJECT_NAME` and `SEED_DEMO_TENANT=false` in the recovery `.env`. A setting in the previous `.env` that refers to either of them stops the command before any copy; write that setting there without the reference. The passwords and `CREDENTIAL_ENCRYPTION_KEY` stay those of the previous installation. In the recovery `.env`, set host ports that are free while the failed installation runs (`FRONTEND_HOST_PORT`, `JDBC_HOST_PORT`, `XMLA_HOST_PORT`, `MODEL_SERVICE_HOST_PORT`). If the runtime database is on another server, restore its step 1 backup into a new database there, keeping its three roles, and point the three `RUNTIME_*_DATABASE_URL` settings in the recovery `.env` at it, never at the database the failed upgrade migrated.
  3. The installer, `uninstall.sh` and `backup_restore.sh` prefer an exported `COMPOSE_PROJECT_NAME`, other `COMPOSE_*` variable, `*_HOST_PORT` or `ENV_FILE` to `.env`, so a shell that still exports the original values would act on the failed installation. In the recovery folder, define `check() { python3 ../../tessallite-community-NEW/installation_files.py check-recovery ../../tessallite-community-OLD . ; }` and put `check &&` before every command: it refuses, and nothing runs, while the shell exports one of those variables or the recovery `.env` no longer selects the recovery project. Run `check && ./install.sh`, then `check && ./uninstall.sh` (type `YES`, keep the volumes), then `check && ENV_FILE=.env ./backup_restore.sh restore-volume ../../tessallite-community-OLD/pre-upgrade.tgz`, then `check && ./install.sh` and `check && ./healthcheck.sh`. If the restore or a check fails, only the recovery installation is affected: run `check && ./uninstall.sh --volumes` in the recovery folder, delete the recovery folder and start again from step 2. Once the recovery installation is checked, remove the `<volume>_pre_restore_<time>` volume the restore kept.
  4. When the recovery installation passes, sign in and run a known query on its ports. Then stop the failed installation with `./uninstall.sh` in the new folder, keeping its volumes for investigation. To serve on the original ports, set them back in the recovery `.env` and run `check && ./install.sh` again there. Run later day-2 commands from the recovery folder.

- **GCP:** Follow "Operator image rollback" in the GCP deployment guide, `deploy/gcp/README.md`. Migrations only move forward, so rolling images back across an incompatible schema change needs a compatible database first. Restoring a hosted database is a separate operation: it names its target database, runs only on an environment designated for resets, and starts only after a backup of the current database has been taken and a test restore of that backup has succeeded. Use the operator-controlled reset that guide describes.

## Which installations can be upgraded

Each release can read the databases of recent releases and knows the steps that bring them up to date. A database from a much older release is like a book in an old language: the new release cannot read it, so it leaves it unchanged and refuses to start with it.

You then see: `This release cannot upgrade this database`. Your data is still there. Choose one of these:

- Keep using the release that made the database.
- Install the new release with a new, empty database. In the old release, [export each project](../modelling/export-and-import-a-project.md), then import the files into the new installation. The new release may refuse a file from an old release; it then names the part it cannot read.

Releases before 2.0 cannot be upgraded to 2.0 or later.

---

## Related

- [Teardown](teardown.md)
- [Deploy Locally](deploy-local.md)
- [Deploy on GCP](deploy-gcp.md)
- [JDBC Connection Guide](../integrations/jdbc-connection-guide.md)

---

← [Teardown](teardown.md) | [Home](../index.md) | [Monitoring Stack →](monitoring-stack.md)
