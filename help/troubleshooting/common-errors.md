---
title: "Common Errors"
audience: all
area: Troubleshooting
updated: 2026-12-07
---

## What this covers

A reference table of error messages returned by Tessallite services and the Gateway, grouped by category.

---

## Connection errors

| Error message | Likely cause | Resolution |
|---------------|-------------|------------|
| `FATAL: database "X" does not exist` | Workspace slug wrong in Database field | Verify slug with Tenant Admin. Slug is case-sensitive. |
| `FATAL: password authentication failed for user "X"` | Wrong username or password | Use Tessallite email and password. Reset via Admin panel if needed. |
| `Connection refused (port 5433)` | Gateway not running or wrong host | Verify the hostname and port, then check gateway health using [Service Not Starting](service-not-starting.md). |
| `SSL SYSCALL error: EOF detected` | Server requires SSL, client not configured | Append `?sslmode=require` to the JDBC URL or enable SSL in client settings. |

---

## Query errors

| Error message | Likely cause | Resolution |
|---------------|-------------|------------|
| `ERROR: column "X" does not exist` | Schema drift — column renamed or removed in source | Model Builder → Health tab → fix schema drift → re-publish and rebuild aggregates. |
| `Field 'X' is hidden in model 'Y'` | The field is explicitly hidden. Administrator privileges alone do not reveal it. | Ask the modeller to unhide it, or select the built-in Technical persona if you are authorized to use it. |
| `ERROR: Query timeout exceeded` | Query exceeded workspace timeout | Increase timeout in Workspace Settings, or ask Modeller to build a matching aggregate. |
| `ERROR: permission denied for schema "X"` | DB user lacks read access to source schema | Grant `USAGE` on schema and `SELECT` on tables to the Tessallite database user. |
| `Unknown column(s) X in model "Y". Complex SQL may only reference columns exposed by the deployed model.` | The query names something the model does not publish. Usually a typo, or a column that exists in the source table but was never added to the model. | Check the spelling against the model's field list. If the column really is in the source but missing from the model, ask the Modeller to add it and re-deploy. Naming your own result — `SUM(amount) AS total` — and then sorting by it (`ORDER BY total`) is fine and does not cause this. |
| `This query selects a column that is neither grouped nor aggregated.` | A measure is named inside a subquery or `WITH` block that has a `GROUP BY`. There a measure is a per-row value and is not aggregated automatically. | Aggregate it explicitly (`SUM(measure)`), or select the measure directly from the model with `GROUP BY`. |
| Same message, but the name is one **you** created in the query and used in `GROUP BY` | Grouping by a name the query invents is not accepted yet in a single query block, because the platform cannot tell it apart from a source column of the same name. | Either repeat the expression in the `GROUP BY`, or wrap the calculation in a `WITH` block and group in the outer query. Both are ordinary SQL and both work today. |
| `'X' is a calculated measure; it has no per-row value and cannot be used inside a subquery or row-level expression.` (also composite) | The query reads the measure inside a subquery, where it has no per-row value. A measure the subquery only lists and the outer query never reads is normally removed, except when the subquery takes part in a `NATURAL JOIN`, or a nested query reads a whole row as `q.*` and the subquery has the same name `q`: then every listed column is kept. | Select the measure directly from the model with `GROUP BY`. If the query does not use it, remove it from the inner subquery, or rename one of the two subqueries named `q`. |
| `The time comparison 'X' has one value for each group and no value for a row of the model.` | A `SELECT` that reads a time comparison from the model has no `GROUP BY`. Subqueries and `WITH` blocks follow the same rule. | Add `GROUP BY` with a period field to that `SELECT`, for example `SELECT order_year, SUM(revenue_prior_year) FROM sales GROUP BY order_year`. The outer query can then use the result freely. |
| A message that measure X has no value on a single row, no per-row value, or that a condition on the rows cannot use its finished value, when X is in a `WHERE` condition | `WHERE` looks at one row at a time. A count, a closing balance or a calculated measure exists only for a group of rows. | Filter on a dimension, or filter the grouped results with `HAVING`. |

---

### Unsupported DAX ROW requests

`ROW` accepts several label/value pairs when every value uses a supported
expression. For example:

```dax
EVALUATE ROW("Revenue total", [Revenue], "Cost total", [Cost])
```

If the model's totals are 120 and 80, this returns one row with `Revenue total`
equal to 120 and `Cost total` equal to 80. The labels name the output columns;
they do not change how the model calculates the measures.

An unsupported scalar expression, such as `DIVIDE([Revenue], [Cost])`, causes
the whole request to fail; no partial result is returned. For a reusable ratio
or mathematical calculation,
define a calculated measure in the model and select that measure. See the
[DAX query forms and channel differences](../modelling/function-reference.md#dax-query-forms)
before choosing an expression.

### Unsupported custom-group selections

An explicit custom-group selection supports the group on its own, several
custom groups of the same field together, the group beside the full member
list of the same hierarchy, and the group beside individual members of the
same field. Combining a group with a function or with members of another field
in one enumerated set returns an unsupported-selection error. Select those in
separate sets, for example with `CrossJoin`.
A group that identifies members by several keys, such as year and month, is
also refused when those parent keys cannot be preserved.

A custom group can have the same name as a member of its field, for example a
group named `A` on a `Region` field that also has the member `A`. A plain
reference such as `[Region].[Region].[A]` could then mean either one, so it is
refused with an `Ambiguous plain member reference` error. Select the original
member by its key, for example `[Region].[Region].&[A]`, select the group by
the unique name Tessallite returned for it, or give the group a different name.

---

## Aggregate errors

| Error message | Likely cause | Resolution |
|---------------|-------------|------------|
| `Aggregate build failed: write permission denied` | Scheduler cannot write to target schema | Grant `CREATE TABLE`, `INSERT`, `DROP TABLE` on target schema. See [Aggregates Not Building](aggregates-not-building.md). |
| `Aggregate build failed: source timeout` | Source query timed out during aggregate build | Reduce aggregate grain or increase source query timeout. |
| `Aggregate retired` | Optimizer retired unused aggregate | Re-create manually in Model Builder, or lower the retirement threshold. |

---

## Related

- [Excel Connection Problems](excel-connection-problems.md)
- [Query Returns Wrong Results](query-returns-wrong-results.md)
- [Aggregates Not Building](aggregates-not-building.md)
- [Service Not Starting](service-not-starting.md)
- [JDBC Connection Guide](../integrations/jdbc-connection-guide.md)

---

← [Service Not Starting](service-not-starting.md) | [Home](../index.md) | [Tessallite Help →](../index.md)
