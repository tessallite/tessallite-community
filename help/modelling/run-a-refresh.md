---
title: "Run a Refresh"
audience: modeller
area: modelling
updated: 2026-12-23
---

## What a refresh does

A refresh recalculates an aggregate from the model and source data. A valid build can answer while a separate replacement is built. An in-place rebuild marks the summary pending before the table changes. A pending or stale summary cannot answer. Tessallite uses another eligible route, including the source.

A new manual aggregate shows **Pending first build** until its first build succeeds. The hourly aggregate sweep can pick it up. To build it sooner, use **Rebuild now**. An **Outdated** aggregate needs a rebuild, and **Needs attention** points to a problem with the current definition or build.

## Rebuild one aggregate or the whole model

Modellers can rebuild aggregates on models they can edit.

1. Open **Aggregates → My Aggregates** in Model Builder.
2. Use **Rebuild now** on a card to trigger a full rebuild. You can also open the aggregate drawer and choose **Rebuild now**.
3. Use **Rebuild all** to build every stored result of the model: its aggregates, then its pocket tables, then its Named Queries. Named Lists store nothing; they are read live. Aggregates follow dependency order. If an upstream rebuild fails, its dependants are blocked for this batch and unrelated rebuilds continue. Check history before retrying an interrupted batch. The result names everything that failed, with the reason. Disabled and retired results are skipped, and pockets and Named Queries are built only for a deployed model.
4. Open **History** on the card for the result. A successful refresh changes the last successful refresh time reported to queries using that summary.

For example, if an old January invoice was corrected outside the lookback period of an incremental schedule, use **Rebuild now** on the monthly revenue summary to reread all dates. If several models use the corrected table, use a [source update event](report-source-update.md) instead so every affected summary is invalidated and queued.

### After importing a model or changing its connection

A model can be deployed before its data source can be reached. Its aggregates, pocket tables and Named Queries cannot be built until then. For example, you import a sales model from another installation and its connection still needs a password:

1. Enter the correct settings in **Connections** and test the connection.
2. Open **Aggregates → My Aggregates** and choose **Rebuild all**.
3. Read the result. If one item is still refused, fix its reason and choose **Rebuild all** again.

---

## Refresh failures

After a failed or skipped refresh, a previous build can still answer if it remains valid and readable. If the aggregate was already unavailable, it stays unavailable until a successful rebuild. The latest error and earlier runs are available in **History**. Fix the cause, such as a missing query-target permission, and rebuild again.

If an interrupted rebuild is recovered after its schedule was turned off, the schedule stays off. A timeout can mean Tessallite requested cancellation without confirmation that the source stopped. Have the source administrator check the job before retrying when cancellation is unconfirmed.

Spark, Snowflake and SQL Server table replacement uses several steps. If a failure leaves the table unavailable, the source administrator can check the live table, saved older copy and temporary replacement. Recover a complete copy if needed, then run a full rebuild before relying on it.

---

## Related

- [Configure Aggregates](configure-aggregates.md)
- [View Model Lineage](view-model-lineage.md)
- [Manage Aggregate Schedules](manage-aggregate-schedules.md)
- [Aggregates (concept)](../concepts/aggregates.md)

## Source update events

After a load commits, use a source update event to queue full refreshes across the affected models. For example, if orders and order lines both change, include both physical tables in the event. This works outside the regular refresh schedule. See [Report a Source Table Update](report-source-update.md).

---

← [Configure Pocket Tables](configure-pocket-tables.md) | [Home](../index.md) | [Report a Source Table Update →](report-source-update.md)
