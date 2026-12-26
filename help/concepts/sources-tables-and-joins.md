---
title: "Sources, Tables, and Joins"
audience: modeller
area: concepts
updated: 2026-09-11
---

![Star schema diagram: fact table at the centre connected to dim_aggregate tables (extends grain) and a dim_detail table (filter only, no grain).](../assets/illustrations/model-table-types.svg)

## What this covers

This article explains what a source is in Tessallite, how tables are classified within a model, how joins connect them, and why these classifications directly affect query routing and aggregate building.

---

## Sources

A source is the database, analytics engine, or managed query service that a project connects to. Tessallite supports three source types: **PostgreSQL**, **Google BigQuery**, and **Hadoop/Spark Thrift Server**. The source connection is configured at the workspace level and is shared by all models in that workspace.

When you add a table to a model, you are selecting a table or view that exists in the connected source. Tessallite reads the schema from the source to populate column lists. The source itself is never modified. Pre-computed aggregate tables are written to a separate target schema, which may be in the same source or a different one.

---

## The three table types

Every table added to a model is assigned one of three types. The type tells Tessallite how the table participates in aggregation and query routing.

| Type | Role | Participates in aggregate grain | Typical example |
|---|---|---|---|
| `fact` | An event or transaction table. Drives the grain of its FactGroup. | Yes | `orders`, `sales_events`, `page_views` |
| `dim_aggregate` | A dimension table whose columns may extend the aggregate grain. | Yes | `dim_product`, `dim_date`, `dim_store` |
| `dim_detail` | A dimension table used for filtering and labelling only. Cannot define an aggregate grain. | No | `dim_customer_contact`, `dim_employee_notes` |

Use `dim_detail` sparingly. Any dimension drawn from a `dim_detail` table bypasses aggregates entirely. If a column is frequently used for grouping, its source table should be classified as `dim_aggregate`.

---

## Fact tables and FactGroups

A FactGroup may contain several linked fact-table occurrences. Each canonical
fact occurrence belongs to one group; an explicit alias can participate in
another without copied measures or dimensions. The group declares membership,
not a starting table or stored join path. The existing planner uses the query's
required fields and declared joins. A shared parent table alone does not prove
that two facts have a valid row-level relationship.

Selected groups can query aliases using their canonical field definitions,
including hierarchy captions and configured time-variant date anchors.
Group selection checks that row security can be applied while preserving each
measure's result. Queries with no selected physical columns
use the selected group's source scope when choosing their base table.
Several eligible groups are accepted only when their governed populations are
proven equivalent; otherwise the query refuses ambiguous group selection.
Explicit source requests now preserve each physical measure row in linked
two-, three- and four-fact joins, including duplicate-valued rows and row security.
Sparse, NULL and empty populations follow the declared inner or outer joins.
Reordering selected fields does not change totals. A source plan that cannot
include every population-defining join is refused before execution.
A declared relationship alone does not make a flat
sum safe when a join repeats source rows.

---

## Joins

A join connects two tables within a model. Each join is defined by:

- **Left table and left column** — the column on the driving side of the join.
- **Right table and right column** — the column being joined to.
- **Join type** — either `LEFT` or `INNER`.

Use `INNER` when every row in the fact table is guaranteed to have a matching row in the dimension table. Use `LEFT` when the dimension is optional.

```sql
LEFT JOIN dim_product
  ON orders.product_id = dim_product.product_id
```

Joins are not transitive by default. If you want to access a column from a table that is not directly joined to the fact table, you must define each join step explicitly.

If a column named in a join definition is later removed from the source schema, Tessallite will raise a "Join column not found" error in the Health tab after the next schema sync. The affected join must be updated or removed before aggregate builds resume.

---

## Why table type matters for routing

When the Query Router evaluates an incoming query, it checks whether every `GROUP BY` column is drawn from a `fact` or `dim_aggregate` table. A column from a `dim_detail` table is not tracked in any aggregate grain, so the router cannot confirm a match and the query falls through to raw data.

Classifying a frequently-grouped column's source table as `dim_detail` instead of `dim_aggregate` silently prevents aggregate acceleration for all queries that include that column.

---

## Related

- [Projects and models](projects-and-models.md)
- [Dimensions and measures](dimensions-and-measures.md)
- [Add tables to a model](../modelling/add-tables-to-a-model.md)
- [Define joins](../modelling/define-joins.md)

---

← [Projects and Models](projects-and-models.md) | [Home](../index.md) | [Dimensions and Measures →](dimensions-and-measures.md)
