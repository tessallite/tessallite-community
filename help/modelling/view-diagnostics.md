---
title: "View Diagnostics"
audience: modeller
area: Modelling
updated: 2026-12-22
---

![The Model Health tab after Re-check model, showing the alert summary, the check result and model information.](../assets/screencaps/model-health-tab.png)

## What this covers

Model Health shows whether the saved model is usable: its open alerts, invalid fields, schema changes and overdue refreshes. This article explains how to open it, how to read it, and where to correct what it reports.

---

## Inspect an AI run

Open **Diagnostics → Optimisation** and expand the completed **AI** row in the **Optimisation Log**. Look for **Dry run** for a preview. See [Use the AI Optimiser](use-the-ai-optimiser.md) for a worked example using **Recommendations** and the **Decision Log**.

## Opening the Health tab

1. Open your project in Model Builder.
2. Click the **Model Health** tab at the top of the screen, beside **Canvas**.
3. Click **Re-check model** to run the structural checks again. The result reflects the current saved state of the model — unsaved Canvas changes are not included.

The Health tab is read-only. You make corrections in the Canvas, the model panels or the source, then return here to confirm that the issue has cleared.

---

## Reading the result

The figures at the top count the open alerts: all of them, then errors, warnings and critical alerts. **Re-check model** adds a result below them with the number of invalid dimensions, measures, fact groups and shared calculations, the hierarchy issues, failed pockets and schema changes, and how many source tables could be checked.

Below the result, each section answers one question:

| Section | Question it answers | What to do |
|---|---|---|
| **Alerts** | What needs attention now? Filter by severity. A modeller can dismiss an alert. | Read the message, correct the cause, then select **Re-check model**. |
| **Invalid objects** | Which dimensions and measures cannot be used, and why? | Open the object from its Model Builder panel and correct what the reason names, for example a column that no longer exists. |
| **Shared calculations and composite measures** | Which calculations have a fault? | Correct the calculation or the measure it refers to. |
| **Schema drift** | Which source columns were added, removed or changed type, and which model objects do they affect? | Update the affected objects, then acknowledge the change. |
| **Aggregate health and refresh** | Which aggregates are failing, disabled or overdue? | Open **Aggregates**, find the card in **My Aggregates** and check its **History**. |
| **Data Quality** | Which data quality rules found violations? | Correct the source data, or the rule. |

For example, a source administrator removes the column `region_code`. After **Re-check model**, **Schema drift** lists the removed column and the dimension it affects, and **Invalid objects** lists that dimension with the reason. Open **Dimensions**, point the dimension at the replacement column, save, and check again: the dimension leaves the list.

Sections about aggregates appear for modellers only. For the individual checks and their causes, see [Model Health](../concepts/model-health.md).

---

## Route trace

For a query that has already run, the Diagnostics panel can show **why** it took the route it did. Open the query's detail and click **Show route trace** to expand the stored decision trail — how the query was parsed and bound, which aggregates or pocket tables were considered, why each was accepted or skipped, and which engine finally served the result. Click **Hide route trace** to collapse it.

This is the fastest way to answer "why was this query slow?" or "why did it hit the source instead of my aggregate?". The trace usually points straight at the cause: an aggregate that was missing, stale, or simply did not match the query's shape. If a query has no stored trace yet, the panel says **"No stored trace for this query"** — run the query again to capture one.

---

## Source statistics

Tessallite collects column-level statistics from your data sources to inform aggregate design and model health. The statistics collector works differently depending on the source type:

| Source type | Statistics method | Precision |
|---|---|---|
| PostgreSQL | `pg_stats` system catalog (no extra query) | Exact (from ANALYZE) |
| BigQuery | `INFORMATION_SCHEMA.COLUMN_FIELD_PATHS` + `APPROX_COUNT_DISTINCT` | Approximate cardinality (HyperLogLog) |
| Spark / Hive | `DESCRIBE EXTENDED` + `ANALYZE TABLE COMPUTE STATISTICS` | Exact (from COMPUTE STATISTICS) |
| Redshift, Snowflake, Databricks, SQL Server | Catalogue row count (`SVV_TABLE_INFO`, `INFORMATION_SCHEMA.TABLES`, `DESCRIBE TABLE EXTENDED`, `sys.partitions`); distinct count, null %, `MIN`/`MAX` and top values over a bounded row sample | Exact when the sample covers the table; otherwise marked as a sample, with the distinct count a lower bound |

**What statistics are collected:**
- Row count per table
- Cardinality (distinct value count) per column
- NULL percentage per column
- Min/max values for numeric and date columns

Modellers can inspect [Source Statistics](source-statistics.md). Ask a tenant administrator to use **Recompute** or change the table’s refresh cadence on a supported source.

**Precision differences:** BigQuery uses `APPROX_COUNT_DISTINCT`, which is based on HyperLogLog and may differ from the exact count by up to 1-2% for high-cardinality columns. PostgreSQL and Spark provide exact counts; the sampled sources are exact only when the sample covers the whole table. Otherwise the statistics view marks the column **Sample: N rows**, shows its distinct count as a lower bound (≥ N) and its cardinality share over the sampled rows, and its null %, min, max and top values describe the sample. Statistics collected before Tessallite recorded how they were read show their cardinality share as an estimate (≈). The statistics view displays an "(approx)" label next to BigQuery cardinality values.

---

## Related

- [View Model Lineage](view-model-lineage.md)
- [Use the AI Optimiser](use-the-ai-optimiser.md)
- [Model Health](../concepts/model-health.md)

---

← [View Model Lineage](view-model-lineage.md) | [Home](../index.md) | [Save and Version a Model →](save-and-version-a-model.md)
