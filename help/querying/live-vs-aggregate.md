---
title: "Live vs Aggregate"
audience: modeller
area: querying
updated: 2026-12-15
---

## Why this matters

Use the **Route** badge and the result's freshness information to see how a report was answered. A report can use a maintained summary or a copy of selected detail rows, or read the source. The model and your access rules apply to all three.

## The three routes

### Aggregate

An aggregate stores statistics for each combination of its grain dimensions. For example, a summary of sales by month and region can answer a monthly sales report if it has the required measures and can apply the report's filters and access rules. A ready summary reflects its last successful build. An invalidated summary stays out of use until it is rebuilt.

### Pocket

A pocket stores the model's detail rows within a predicate. For example, a pocket for Region = EMEA contains the individual model rows in EMEA, including repeated rows. A report filtered to Region = EMEA and Country = France can use it if the router proves that the requested rows lie within the stored slice and that it can apply the report's rules.

### Live (source)

The router runs the governed model query against the source. It uses the source when no stored result can answer safely or when you choose **Force Live**. Query time depends on the source and the work the report requires.

A report can also use a stored Named Query, or combine answers whose parts take different routes. See [Query Routing](../concepts/query-routing.md).

`SUM(DISTINCT column)` and `AVG(DISTINCT column)` use the source. For a query with no matching rows, a scalar count returns zero and a scalar sum returns NULL. A grouped query does not create a missing-member row.

---

## The Route badge

Check the badge in the query result to see the route and its reason. A stored result reports its last successful refresh. An overdue or failed refresh can leave a previous valid build eligible. If a source update invalidated it, freshness information can show when that happened and the time of the previous successful build.

![The query result shows Live source, the source update time, and the previous successful refresh time.](../assets/screencaps/source-update-freshness.png)

## The Force Live toggle

In the [Measure Query Panel](../modelling/measure-query-panel.md), use **Force Live** to compare a report against the source under the same filters and permissions. Turn it off to let the router consider acceleration again.

## Worked example — compare a sales total after a load

1. Run **Revenue by region** normally. The result uses a sales aggregate built at 02:00 and shows £125,000 for EMEA.
2. Switch on **Force Live** and run it again with the same filters. The source shows £128,000 after the 10:00 load.
3. Check whether the load pipeline [reported the source update](../modelling/report-source-update.md). A reported update invalidates the affected summary and queues a rebuild. If no event was sent, the old valid build can still serve. Use [Rebuild now](../modelling/run-a-refresh.md) for an individual summary.
4. After a successful rebuild, turn off **Force Live** and run the report again. Check the new refresh time and compare the values against the same source data.

---

## Related

- [Query Routing](../concepts/query-routing.md)
- [Measure Query Panel](../modelling/measure-query-panel.md)
- [Drill-through](../modelling/drill-through.md)
- [Configure Row Security](../modelling/configure-row-security.md)

---

← [Query Panel](../modelling/query-panel.md) | [Home](../index.md) | [Freshness →](freshness.md)
