---
title: "Query Returns Wrong Results"
audience: analyst
area: Troubleshooting
updated: 2026-12-17
---

![The Re-check model result in Model Health, with recorded schema changes and a warning that one measure may be misclassified.](../assets/screencaps/health-tab-wrong-results.png)

## What this covers

Diagnosing incorrect values returned by Tessallite queries. If values are wrong, the cause is almost always in the model definition, data freshness, or the underlying source data — not in the routing layer.

---

## Step 1 — Check the measure definition

Open **Model Builder** and navigate to the measure returning unexpected values.

- Verify the source column is correct. A column rename in the source table can produce wrong results if schema drift has not been detected.
- Verify the aggregation type: SUM, COUNT, COUNT DISTINCT, AVG, MIN, MAX.
- Check whether any filters are applied to the measure definition.

---

## Step 2 — Check for grain mismatch

If a query asks for totals and an aggregate exists only at a finer grain, Tessallite rolls the aggregate up only where the result stays the same: it adds up eligible additive SUM and COUNT measures and rebuilds averages from stored sums and counts. Distinct counts, ordinary named MIN and MAX measures, ordinary named measures declared non-additive and other measures the router cannot roll up are read from an aggregate only at exactly the query's grain; otherwise the query runs on the source. A grain mismatch therefore makes such a query slower, not wrong.

To check whether the route explains a value, ask your Modeller to run the query again with **Force Live** turned on in the Query panel. If the source answer matches, the route is not the cause; continue with the steps below. If a distinct count is slow because no aggregate exists at its exact grain, ask your Modeller to build one at that grain.

---

## Step 3 — Check for stale data

In Model Builder, check the status column for each aggregate:

| Status | Meaning |
|--------|---------|
| Ready | Aggregate is current |
| Stale | Source has changed since last build — run a refresh |
| Building | Refresh in progress — wait for completion |
| Error | Last build failed — see [Aggregates Not Building](aggregates-not-building.md) |

---

## Step 4 — Check for schema drift

1. Open the model in **Model Builder** and select the **Model Health** tab.
2. Click **Re-check model**. The result counts unacknowledged schema changes and warns about any measure that may be misclassified, such as a measure column with very few distinct values.
3. In the **Schema drift** section, review each new change (column added, column removed or type changed) and the model objects it affects.
4. Update the model to reference the correct column, re-publish, and rebuild aggregates.

---

## Step 5 — Compare with a direct query

Run the equivalent query directly against the source database (bypassing Tessallite). If the direct query also returns wrong values, the problem is in the source data. If the direct query returns correct values, return to Steps 1–4.

---

## A query now returns an error where it used to "work"

Tessallite was deliberately made stricter, so a couple of cases that used to be *guessed* silently now fail with a clear error instead. If a query that ran before now errors, this is usually why — and the error is the safer outcome:

- **An unrecognised filter operator is rejected** instead of being quietly treated as equals (`=`). Previously a typo or an unsupported operator could slip through as an equality match and return the wrong rows; now it stops with an error. Check the operator on the filter and use one the model supports.
- **Sorting by a column the query does not actually select is rejected** instead of being matched to a guessed table. Previously an `ORDER BY` on an unknown column could be silently bound to the wrong column; now it errors. Add the column to the query, or sort by one that is already present.

A clear error is better than a result that *looks* right but was built on a guess. Fix the operator or the sort column and re-run — you are not losing a feature, you are being protected from a silently wrong answer.

---

## Related

- [Query Routing](../concepts/query-routing.md)
- [Aggregates Not Building](aggregates-not-building.md)
- [Common Errors](common-errors.md)
- [Excel Connection Problems](excel-connection-problems.md)

---

← [Excel Connection Problems](excel-connection-problems.md) | [Home](../index.md) | [Field Compatibility Warnings →](field-compatibility-warnings.md)
