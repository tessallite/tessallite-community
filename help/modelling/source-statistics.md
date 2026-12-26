---
title: "Source Statistics"
audience: modeller
area: modelling
updated: 2026-12-15
---

Optimizer history, source statistics, predictive previews and lifecycle diagnostics require model authoring access. Read-only model viewers see an access notice; failed reads show an error rather than an empty history.

## What this covers

The **Source Statistics** panel shows table and column profiling data collected from model sources. Tessallite uses these statistics to explain data shape, identify low-cardinality dimensions, and feed optimiser decisions for aggregates and query routing.

Reading source statistics requires modeller access to the model. Viewers, model viewers and embedded dashboards cannot read the profiles, which can contain values from every source column.

This page is for the Source Statistics drawer, not predictive aggregates. Predictive aggregates are recommendations; source statistics are the measured facts those recommendations can use.

---

## What the panel shows

| Area | Meaning |
|---|---|
| Source selector | Chooses the model source whose table statistics are displayed. |
| Recompute | A tenant administrator can run the profiler again for the selected source. |
| Table rows and bytes | Approximate size signals used for modelling and optimisation decisions. |
| Column null rate | Share of profiled rows where the column is null. |
| Distinct values | Cardinality estimate for filtering, grouping, and aggregate grain choices. |
| Refresh cadence | A tenant administrator sets the collection schedule for each table. |

---

Modellers can inspect the profiles. Only tenant administrators see **Recompute** and the table refresh cadence controls. If you need fresh figures or a different schedule, ask a tenant administrator.

### Refresh statistics as a tenant administrator

Select the source. Tessallite enables the refresh controls once it confirms that the source supports statistics. A source can support queries without supporting statistics. If the capability check fails, the controls stay disabled.

Choose **Recompute** to profile the source. Use the default sample for routine checks, a larger sample to investigate skew or a full scan where permitted. For recurring collection, set the cadence on the table to daily, weekly or monthly. Choose **Manual** to stop scheduled collection.

Manual recomputes use the low-cardinality preference saved in this browser when it has a positive value. Otherwise the profiler uses its default. A lower threshold makes fewer columns qualify as low-cardinality.

---

## How to read the output

A refresh reports failures next to the affected table, column, or join. The previous successful values stay visible until a probe succeeds. A failed first refresh can still show a catalogue estimate. Only a prior successful observation is labelled as retained. If either probe fails, the distinct percentage is available only when the column has its own recorded row count. A partial sample gives a lower bound (≥). PostgreSQL catalogue counts are estimates (≈). The optimizer can use them to estimate aggregate size, but only measured counts establish that a column has few distinct values. Spark statistics require the Spark SQL Thrift Server.

High distinct counts are useful for identifiers but usually poor aggregate grains. Low distinct counts are often good dimension candidates, especially for status, channel, geography, product family, and calendar attributes.

A high null percentage does not automatically make a column unusable. It means analysts need to understand whether null is meaningful, missing, or caused by incomplete source modelling.

---

## Worked example — select a grouping column

As a tenant administrator, recompute statistics for the sales source. As a modeller, open the resulting profile and compare its **Order ID** and **Channel** distinct counts. A channel with four values is a more useful starting point for a small summary than a unique order ID. If a distinct count is labelled as a sample, use it as a lower bound on the whole table.

---

## Related

- [Table Auto-Analysis](table-auto-analysis.md)
- [Use the AI Optimiser](use-the-ai-optimiser.md)
- [Configure Aggregates](configure-aggregates.md)

---

← [Add Tables to a Model](add-tables-to-a-model.md) | [Home](../index.md) | [Table Auto-Analysis →](table-auto-analysis.md)
