---
title: "Data Quality Rules"
audience: modeller
area: modelling
updated: 2026-12-17
---

## What this covers

A data quality rule checks the results of a model query when you add the rule.
The check runs once as the model's Technical persona. Failed or incomplete checks
appear in Model Health. Rules do not scan source tables, run after refreshes or
run again from a manual check button.

## Add a rule

Modellers can open **Data Quality**, choose **Add Rule**, and select a target
type, a field from the current model, and a rule type. The rule list shows
the field by name. Columns are shown with their table name. The target identifies
a dimension, measure or column of the Technical model view. A column target
must back exactly one direct model dimension. Choose the
dimension explicitly when several dimensions use that column. Physical-only
columns cannot be checked. The model and field must be deployed for their query
to be evaluated.

An existing rule stays in the list while its field name loads. The field cell
shows a loading error if the catalogue request fails.

The Technical persona's own field visibility, filters and row-security settings
apply through the normal model query. An unpublished rename or formula edit does
not replace the deployed field being checked. A deployment that cannot match the
check's captured version produces an incomplete check instead of a different answer.

A measure is checked at its ordinary model query grain: without grouping, it is
one total. It is never replaced with a formula over individual source rows. A
range failure on that total contributes one violation. Dimension and column checks
use values returned by their model query. Use custom SQL to state a different
model query or grouping.

## Rule types

| Rule type | Check of model query results | Configuration |
|---|---|---|
| `not_null` | Count NULL values | None |
| `unique` | Count distinct values occurring more than once | None |
| `range` | Count values outside the supplied bounds | `{ "min": 0, "max": 100 }`; either bound may be omitted |
| `regex` | Count text values that do not match the pattern | `{ "pattern": "^[A-Z]{3}$" }` |
| `custom_sql` | Run your model query and read its violation count | `{ "sql": "..." }` |

Calculated fields and attribute-backed fields use their normal model expressions,
including `CASE`, `NULLIF`, `COALESCE`, `LEAST` and `GREATEST`. No separate formula
language is needed. A uniqueness rule on a single measure total has no duplicate
values; group a custom query explicitly if you want to compare several results.

Range bounds must be finite numbers, and the minimum cannot exceed the maximum.
Tessallite preserves exact BIGINT and decimal thresholds even when they require
numeric text to retain every digit.
Invalid configuration or an ID outside the model is refused before the rule is saved.

## Custom SQL

Use canonical PostgreSQL SQL and the model's field names. Tessallite translates
the query for the source. Return exactly one row and one column containing a
nonnegative integer: `0` means no violations.

For example, checking the ordinary `Profit` total of a model named `sales`:

```sql
SELECT COUNT(*) AS violations
FROM (SELECT "Profit" AS value FROM sales GROUP BY ()) AS checked
WHERE value < 0
```

Two placeholders save typing the names: the check replaces `{{model}}` with this
model's name and `{{field}}` with the rule's target field, both quoted. The same
check written with them:

```sql
SELECT COUNT(*) AS violations
FROM (SELECT {{field}} AS value FROM {{model}} GROUP BY ()) AS checked
WHERE value < 0
```

Inside string literals, quoted identifiers and comments, the check preserves the original text. Outside them, any other `{{name}}` is refused when the rule is saved.

Queries use the Technical model surface. Physical source or aggregate table names,
session state and write statements are not a separate execution option.

## Results and Model Health

The new rule stores its check time and violation count. Positive counts create
violation history and a Model Health issue, including for an informational rule.
If the check could not run, the rule list and Model Health show **Could not run**
with the reason. A count withheld by access rules is shown as **Result
unavailable**. A passing check records zero violations and creates no health
issue. An error loading the rule list or its violation history is shown in the
affected panel.

Severity controls the health issue's level. **Report failures as errors** escalates
a failed check to error severity. It does not add a query-blocking policy.
Disabling a rule hides its active health issue; enabling it restores the recorded
finding without running another check.

Only adding a rule executes a check. Renaming it or changing severity does not.
Editing a condition clears its current result and marks it as unchecked in
Model Health. To run that condition, or check again after repairing a model/query,
delete the rule and add the corrected rule. Clearing violation history retains the saved
check result and its health finding. Deleting a rule resolves its health issue.

A model that is not deployed, a missing Technical persona, an unavailable field or
a query error creates an incomplete-check health issue when the rule is added.
Deploying or refreshing later does not silently rerun the check.

## Related

- [View diagnostics](view-diagnostics.md)
- [Configure aggregates](configure-aggregates.md)

---

← [Parameterized Filters](parameterized-filters.md) | [Home](../index.md) | [Usage & Downstream Assets →](usage-downstream-assets.md)
