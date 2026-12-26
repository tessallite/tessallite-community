---
title: "Aggregates Not Building"
audience: modeller
area: Troubleshooting
updated: 2026-12-22
---

## What this covers

Diagnosing situations where aggregates fail to build, are stuck building, or never appear. Aggregates are built by the Tessallite Scheduler service. Most failures trace back to a connectivity, permission, or configuration problem.

---

## Refresh history and defaults

Refresh history shows the most recent start first. Manual refresh means a user or API requested the rebuild. Optimiser: add missing measures means the optimiser replaced a summary to add eligible measures. Both can run at the same time. New models have Include all measures enabled by default; a saved off setting stays off.

## Symptom reference

| Symptom | Likely cause | Resolution |
|---------|-------------|------------|
| Aggregate stuck in "Building" for >30 minutes | Scheduler service crashed | Check scheduler status and logs using [Service Not Starting](service-not-starting.md). After fixing the reported cause, redeploy through the installer for your environment. |
| New aggregate stays "Pending" and its refresh says the live model differs from the deployed one | The aggregate uses a field added since the last deploy (for example a new calculated field); summary tables are built for the deployed model | Save and deploy the model. The aggregates are rebuilt right after the deploy. |
| Aggregate status shows "Error" | Build query failed | Model Builder → Health tab → "Aggregate build failed" → expand for error message. |
| "write permission denied on target schema" | DB user cannot write to aggregate target schema | Grant `CREATE TABLE`, `INSERT`, `DROP TABLE` on target schema to the Tessallite database user. |
| "source query timeout" | Source query exceeded timeout during aggregate build | Increase query timeout in Workspace Settings, or reduce the aggregate grain. |
| "source connection refused" | Source data source not reachable | Verify source connection params in project settings. Confirm source DB is running and reachable from Tessallite host. |
| No new aggregates after AI Optimizer run | Miss log is empty — no queries captured yet | Run several queries via a BI tool first, then re-open Optimizer. |
| AI Optimizer suggests nothing with query history | Score threshold too high | Reduce `OPTIMIZER_SCORE_THRESHOLD` env var and restart Optimizer service. |
| Existing aggregate disappears | Optimizer retired unused aggregate | Re-create manually in Model Builder, or lower the retirement threshold. |

---

## Optimiser database connections

The optimiser uses database connections to read settings and record its work. In Compose and local setup, OPTIMIZER_SYSTEM_DB_POOL_SIZE defaults to 0, meaning no application pool-size limit. A positive integer sets a limit, with no installer maximum. Existing explicit settings are preserved. The database server still enforces its own connection limit.

## View Scheduler logs

Use `docker ps -a` to find the scheduler container in your Community project, then run `docker logs -f CONTAINER`. In a source checkout, use `docker logs -f infra-core-1` and look for lines prefixed with `[scheduler]`.

The `-f` flag streams new lines. Press Ctrl+C to stop. Look for `ERROR` or `FATAL` entries.

For Cloud Run or other managed deployments, access logs through the platform's log viewer filtered by the scheduler service name.

---

## Common permission grant (PostgreSQL)

Run as a database superuser:

```sql
GRANT USAGE ON SCHEMA target_schema TO tessallite_user;
GRANT CREATE ON SCHEMA target_schema TO tessallite_user;
GRANT INSERT, SELECT, DROP ON ALL TABLES IN SCHEMA target_schema TO tessallite_user;
```

Replace `target_schema` and `tessallite_user` with the values from your data source configuration.

---

## Why a name-grouped query is not served by a key-grain aggregate

A query grouped by a name column (for example `country_name`) is served only by an aggregate whose grain includes `country_name`. An aggregate built on the key (`country_code`) does not serve it: the relabel route was retired on 2026-10-01. Add an aggregate at the name grain, or let the optimiser create one. See [Dimension Attribute Relationships](../modelling/dimension-attribute-relationships.md) and [Query Routing](../concepts/query-routing.md).

---

## Related

- [Query Returns Wrong Results](query-returns-wrong-results.md)
- [Service Not Starting](service-not-starting.md)
- [Common Errors](common-errors.md)
- [Supported Data Sources](../integrations/supported-data-sources.md)

---

← [Field Compatibility Warnings](field-compatibility-warnings.md) | [Home](../index.md) | [Service Not Starting →](service-not-starting.md)
