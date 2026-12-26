---
title: "Service Not Starting"
audience: system-admin
area: Troubleshooting
updated: 2026-04-17
---

![Terminal — service in restart loop with ECONNREFUSED logs.](../assets/screencaps/service-not-starting-terminal.png)

## What this covers

Diagnosing a Tessallite service that fails to start, exits immediately, or restarts in a loop. The commands below apply to the Community bundle. For a source checkout, use the [local development deployment workflow](../system-admin/deploy-local.md#starting-and-stopping).

---

## General diagnostic approach

1. In the Community bundle directory, run `./healthcheck.sh` to identify the failing service. Use `docker ps -a` to find its container. Match the container to the project name in the bundle's `.env`.
2. Read the last messages with `docker logs --tail 50 CONTAINER`. Look for the first configuration, dependency, or port error.
3. After correcting the cause, run `./install.sh` and then `./healthcheck.sh`. The installer starts PostgreSQL, waits for it to become healthy, and then verifies the complete stack. Set `SEED_DEMO_TENANT=false` unless you want to reseed the demo tenant.

## Common causes by service

| Service | Symptom | What to check |
|---|---|---|
| `postgres` | Exits immediately | Check the database logs for the affected path. If the logs report a permission error, inspect the data mount with `docker inspect CONTAINER` and restore access for the PostgreSQL process while preserving the existing data. If the data cannot be recovered in place, follow the [backup and recovery procedure](../system-admin/upgrade.md). |
| `model-service` | Restarts in a loop | Verify that PostgreSQL is healthy and that the database settings in `.env` match the installation. |
| `gateway` | Reports an address already in use | Identify the conflicting listener. To remap a Community host port, set `JDBC_HOST_PORT` or `XMLA_HOST_PORT` in `.env` and re-run the installer. |
| `scheduler` | Reports a failed source connection or target write | Verify the source connection and target schema permissions. See [Aggregates Not Building](aggregates-not-building.md). |

---

## Related

- [Aggregates Not Building](aggregates-not-building.md)
- [Common Errors](common-errors.md)
- [API Authentication](../integrations/api-authentication.md)

---

← [Aggregates Not Building](aggregates-not-building.md) | [Home](../index.md) | [Common Errors →](common-errors.md)
