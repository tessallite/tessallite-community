---
title: "Column-Level Security"
audience: modeller
area: modelling
updated: 2026-10-02
---

## What this covers

Column-level security restricts which columns a persona can see. It works through data tag restrictions: you tag sensitive columns, then configure a persona to be restricted from specific tags. At query time, the persona gate either blocks the query (if a restricted column is explicitly requested) or silently excludes the column (if it would have been auto-included via SELECT *). This article explains how the mechanism works, how to configure it, and how it composes with row-level security.

---

## How it works

Modeller access is required to view data tags and persona tag restrictions. Viewers see the fields and persona choices available to their audience.

Column-level security is a two-layer system:

1. **Data tags** label columns by sensitivity (e.g. `PII`, `Financial`). See [Data Tags](data-tags.md).
2. **Persona tag restrictions** define which tags a persona cannot access.

When a query arrives under a persona:

- If the query explicitly requests a column tagged with a restricted tag → the query is rejected with a generic `OBJECT_NOT_AVAILABLE` 403 (the error does not name the column, tag, or persona).
- If the query uses SELECT * and a restricted column would be included → the column is silently dropped from the result set. If **every** column the star resolves to is restricted, the query is rejected — there is nothing left to return.
- If the query uses advanced SQL shapes (subqueries, CTEs, set operations, window functions, and similar) → it runs over the persona's model like any other query. It is rejected only when one of its clauses reads a restricted column, with the same `OBJECT_NOT_AVAILABLE` 403.

**Hidden is not column security.** A measure or column marked hidden (`is_hidden`) is hidden from everyone: it is left out of every field list, and a query that names it is refused for every caller until it is unhidden. To stop only a Sales persona from reading cost, put the measure on a persona allow-list or restrict its column with a data tag. Then both `SELECT fee_amount` and `SELECT SUM(fee_amount)` return `OBJECT_NOT_AVAILABLE`. See [Configure Personas](configure-personas.md).

Restrictions follow a column wherever it is used, not just when it is named directly:

- A **calculated measure** whose formula aggregates a restricted column is not part of the persona's model, so it is blocked too.
- A **time-variant measure** (YTD, prior year, ...) of a measure built on a restricted column is blocked too.

Calculated fields follow the same rule. See the next section.

---

## Calculated fields follow the columns they read

A calculated field is a computed attribute (user-defined attribute) or calculated dimension, together with the dimensions and measures built on it. It is computed over the persona's model, which holds only the columns that column security leaves. When a column it reads carries a tag the persona is restricted from, the calculated field cannot be computed for that persona: it is left out of the persona's field lists and `SELECT *`, and a query that names it is refused with `OBJECT_NOT_AVAILABLE`, like a field that does not exist.

For example, `employees.salary` is tagged `Financial`, and the Sales persona is restricted from `Financial`. A computed attribute `salary_band` built from `salary` is not available to the Sales persona. A computed attribute built only from untagged columns is available.

Data tags apply only to physical columns, so a computed attribute cannot be tagged itself. To withhold a calculated field that reads only untagged columns, leave the dimensions and measures built on it out of that persona's allow-list (see [Configure Personas](configure-personas.md)). A persona that cannot see a calculated field cannot use it anywhere: not in the select list, a filter, a sort, an aggregate, or anything built from the model.

---

## Relationship to row-level security

Row security and column security are independent axes that compose:

| Axis | Controls | Mechanism |
|---|---|---|
| Row security | Which rows a user sees | WHERE clause filters injected by the security rule compiler |
| Column security | Which columns a user sees | Column exclusion based on persona tag restrictions |

A persona can have both row rules and column restrictions. They apply simultaneously: first the column gate narrows the visible columns, then the row security filter narrows the visible rows. Neither depends on the other.

---

## Everything built from the model inherits this restriction

A restricted column is not just missing from a plain query. It is missing from the model itself, for that persona.

Everything else builds from that same smaller model too. This includes a named set, a saved Named Query, and a KPI. It also includes a summary table, a subtotal, a preview, and an export. It even includes an answer from the assistant. So the restricted column cannot appear in any of them either.

Some measures and KPIs are built from other measures. If one of them uses a measure on a restricted column, that measure or KPI is blocked too. You restrict the raw column once. You do not have to find and restrict every measure built from it. The same holds for calculated fields.

A summary table built with the restricted column is not served to that persona at all. Tessallite computes the answer live instead, from the model as the persona sees it. A named set built on a restricted measure is not offered to the persona in the picker. The assistant is grounded on the same restricted catalogue. So it cannot describe, name, or chart a column the persona could not query directly. If a question names a field the persona cannot see, the assistant answers as it would for a field that does not exist: it asks what was meant or declines, never runs a query on a similar field instead, and never says the field exists but is hidden.

Restrict a column once, here. It stays restricted everywhere that column feeds into, calculated fields included.

---

## Setting restrictions

1. Open the persona in the **Personas** panel (Toolbelt → Personas → click the persona name).
2. Scroll to the **Column Restrictions** section.
3. Toggle the data tags that this persona should NOT see. Each toggled tag restricts all columns assigned to it.
4. Click **Save**.

---

## What happens at query time

### Explicit column request

If a persona restricted from `PII` runs:

```sql
SELECT customer_name, email, revenue FROM sales
```

And `email` is tagged `PII`, the query is rejected with:

```
403 OBJECT_NOT_AVAILABLE
```

The error does not name the column, the tag, or the persona.

### SELECT * (auto-inclusion)

If the same persona runs:

```sql
SELECT * FROM sales
```

The `email` column is silently excluded from the result. The persona sees `customer_name`, `revenue`, and all other non-restricted columns. No error is raised.

---

## Worked example

**Scenario:** An "External Partner" persona should not see PII data.

1. **Create the PII tag:** In Data Tags, create a tag named `PII`.
2. **Assign columns:** Tag `customers.email`, `customers.phone`, `orders.shipping_address` as `PII`.
3. **Create the persona:** In Personas, create "External Partner".
4. **Set restrictions:** In the persona's Column Restrictions, toggle `PII` to restricted.
5. **Test:** Query as the persona. `SELECT *` returns all columns except email, phone, and shipping_address. `SELECT email FROM ...` returns `OBJECT_NOT_AVAILABLE`.

---

## Pitfalls

- **New columns are visible by default.** When you add a column to a table that has tagged columns, the new column is untagged and therefore visible to all personas. Always review new columns after schema changes.
- **Time variants follow their base measure.** A time variant of a restricted physical measure is blocked.
- **Calculated measures follow the columns they aggregate.** A calculated measure is computed over the persona's scoped model: the model with only the columns that column security leaves. If its formula aggregates a column that column security withholds, directly or through another calculated measure or a time variant, the calculated measure does not exist for that persona: a query naming it is refused as an unknown field, and field lists and `SELECT *` leave it out. Measure allow-lists do not remove it; only column security on a column does. For example, if the `fee` column is restricted for a persona, `net = amount - fee` is refused for that persona too.
- **Calculated fields follow the columns they read.** A computed attribute or calculated dimension that reads a restricted column is not available to the persona. One that reads only untagged columns is available until you leave it out of the persona's allow-list.
- **Tag assignment is model-scoped.** Restricting `PII` in one model doesn't affect another model, even if they share the same source tables. Each model's tags and restrictions are independent.
- **Restrictions travel with exports.** Data tags and persona restrictions are part of the model snapshot, so project export/import and version restore keep your column security intact.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `SELECT *` returns fewer columns than expected | One or more columns carry a tag this persona is restricted from | Check the column's data tags in Data Tags, and the persona's Column Restrictions |
| Query returns `OBJECT_NOT_AVAILABLE` for a column you expect to see | The physical column is tagged with a restricted tag, or the field is excluded from the persona | Review the field's own tag restriction or persona membership |
| A calculated field is visible to a persona that should not see it | It reads only untagged columns; data tags apply only to physical columns | Leave the field's dimensions and measures out of the persona's allow-list, or tag the column it reads |
| A new column shows up for a persona that should not see it | New columns are untagged by default and visible until tagged | Tag the column and confirm the persona's Column Restrictions cover the tag |
| A named set, KPI, or summary table is missing for this persona but present for another | It reads a restricted column somewhere in its definition | Expected. It cannot be built from this persona's smaller model, so it is not offered |
| Restriction disappeared after importing a project | The tag or the restriction was not part of the imported snapshot | Re-check Data Tags and Column Restrictions after import. Both travel with the model snapshot. But they only travel if they existed at export time |

---

## Related

- [Data Tags](data-tags.md)
- [Configure Personas](configure-personas.md)
- [Configure Row Security](configure-row-security.md)

---

← [Data Tags](data-tags.md) | [Home](../index.md) | [Configure Personas →](configure-personas.md)
