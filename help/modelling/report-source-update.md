---
title: "Report a Source Table Update"
audience: modeller
area: modelling
---

## When to send an update

Have your load pipeline tell Tessallite when a source table changes. Send the event **after the source commits the load**. An event sent during the load can rebuild a stored result from incomplete data.

Aggregates, pockets and materialised Named Queries keep serving their stored rows until an invalidation or replacement. A failed or skipped refresh is a refresh outcome. A source update is a separate event that invalidates the stored rows. Tessallite queues a full refresh of the affected stored results across the tenant's models that use the connection. A rebuild that started before the latest event cannot clear the invalidation.

For example, a daily load corrects an order from last month. Send an event for the whole orders table. Tessallite rebuilds the stored results that depend on the table, including results whose normal incremental window would have missed that correction.

## Give the pipeline a token

1. As a tenant administrator, open the account menu and choose **Personal Access Tokens**. Use the **Source update tokens** section and enter the pipeline name.
2. Generate a token and copy it into the pipeline's secrets manager immediately. Tessallite shows the token once.
3. Give each tenant its own token. Keep the token out of version control, build logs and command traces.
4. To rotate a token, generate a replacement, deploy it to the pipeline and verify a successful event. Revoke the old token in the same section. Issuing, revoking and using a token appear in the tenant audit log.

The source update token grants permission to send source updates for that tenant only.

![The Personal Access Tokens page shows the Source update tokens section with a pipeline name field and a Generate Token button.](../assets/screencaps/source-update-token-controls.png)

## Call the API after the load commits

Use the API URL of your Tessallite installation, your tenant slug, the source connection ID and physical table names. Match the names registered in the connection, including schema or dataset where applicable. Use a separate call for each connection. A single call accepts up to 100 whole tables.

### Shell pipeline

Set `TESSALLITE_URL`, `TESSALLITE_TENANT` and `TESSALLITE_SOURCE_CONNECTION` in your job configuration. Inject `TESSALLITE_SOURCE_UPDATE_TOKEN` from the secrets manager. Call this script after the load command has returned successfully.

```bash
#!/usr/bin/env bash
set -euo pipefail

payload=$(jq -n --arg connection "$TESSALLITE_SOURCE_CONNECTION" \
  '{connection_id: $connection, tables: ["sales.orders", "sales.order_lines"]}')

curl --fail-with-body --silent --show-error \
  --request POST "${TESSALLITE_URL}/api/v1/source-updates/${TESSALLITE_TENANT}" \
  --header "Authorization: Bearer ${TESSALLITE_SOURCE_UPDATE_TOKEN}" \
  --header "Content-Type: application/json" \
  --data "$payload"
```

### Scheduler task

In Airflow, save the shell example as `report_source_update.sh`. Put a `BashOperator` after the task that commits the load. Set the secret in the worker environment.

```python
from airflow.providers.standard.operators.bash import BashOperator

report_orders = BashOperator(
    task_id="report_orders_update",
    bash_command="bash /opt/pipelines/report_source_update.sh",
)
load_orders >> report_orders
```

### dbt run

In the job that runs dbt, call the same script after the selected models build successfully. Match the table names in the script to the physical relations written by dbt.

```bash
dbt build --select orders order_lines && bash /opt/pipelines/report_source_update.sh
```

## What users see

HTTP 202 means Tessallite has queued the rebuild. The response counts the affected models and stored results. Queries that fall back to the source report **Live after source update** and show the last successful refresh, when known. If another load commits while a rebuild runs, report that load too. Tessallite keeps serving from the source until a new full refresh succeeds.

A source update applies to a whole table. Send `sales.orders` for a one-day partition load as well as for a full reload.

---

← [Run a Refresh](run-a-refresh.md) | [Home](../index.md) | [Manage Aggregate Schedules →](manage-aggregate-schedules.md)
