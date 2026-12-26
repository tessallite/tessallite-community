---
title: "Aggregates"
audience: modeller
area: concepts
updated: 2026-12-15
---

![Aggregate lifecycle state diagram: query miss leads to Optimizer scoring, then Building, Ready, Stale, Refreshing back to Ready, and Retired for unused aggregates.](../assets/illustrations/aggregate-lifecycle.svg)

## What this covers

This article explains what aggregate tables are, how they are created and maintained, when the Query Router uses them, and how the Optimizer and Scheduler manage their lifecycle.

---

## What an aggregate is

An aggregate is a pre-computed summary table stored in a target schema. Where the fact table might contain hundreds of millions of individual transaction rows, an aggregate compresses that data into thousands of summary rows — one per unique combination of grouped dimensions. A query that previously required a full scan of the fact table can instead read a small number of aggregate rows.

Aggregates are physical tables, not views. They exist in the target schema until the Optimizer retires them. Tessallite manages their creation, refresh, and deletion through the Scheduler and Optimizer services.

---

## Grain and measures

Each aggregate is defined by two things:

- **Grain** — the set of dimensions at which the data was grouped. Example: {Region, Product Category, Month}.
- **Measures** — the aggregated values stored at that grain. Example: SUM(order_total), COUNT(order_id).

The aggregate table has one column per grain dimension and multiple columns per measure — one for each type-compatible aggregation. For example, a SUM-default measure also stores COUNT, MIN, and MAX so that queries requesting any of those stat types can route to the aggregate instead of falling back to the source. The example above would produce columns like: `region`, `product_category`, `month`, `order_total__sum`, `order_total__count`, `order_total__min`, `order_total__max`, `order_id__count`, `order_id__min`, `order_id__max`.


---

## The aggregate lifecycle

| Situation | How Tessallite answers |
|---|---|
| Initial build is pending | The router uses another eligible route until the first build succeeds. |
| An eligible summary is ready | The router can use it and reports its last successful refresh. |
| A scheduled refresh is overdue, skipped or fails | The last valid build can still answer. The result can report that it is overdue or that the latest refresh failed. Explicit freshness requirements still apply. |
| The summary is stale (invalidated) | A relevant model deployment, detected source structure change or reported source update can withdraw the old build. Queries use another eligible route, including the source, until a fresh build succeeds. |
| A refresh is running | A separate replacement can leave a valid build serving. An in-place rebuild marks the summary pending before modifying the table. While pending, it cannot answer. |
| The aggregate is disabled or retired | It cannot answer queries. |

## Manual vs automated aggregates

Create a manual aggregate in Model Builder when you know the grain and measures a report needs. New manual aggregates are protected against automatic retirement or replacement. Change protection from the aggregate card.

The Optimiser analyses recorded demand and model statistics to decide what to build within the model's configured limits. Automatic aggregates are unprotected by default. See [Use the AI Optimiser](../modelling/use-the-ai-optimiser.md).

## Refresh policy

Set the schedule for each aggregate in [Manage Aggregate Schedules](../modelling/manage-aggregate-schedules.md). To invalidate affected summaries and request fresh builds after a data load, have the load pipeline [report a source table update](../modelling/report-source-update.md) after the load commits.

For example, a daily sales summary last refreshed at 02:00 may still serve at 11:00 if the morning load sends no event. The result identifies the 02:00 build. If the pipeline reports its committed 10:00 load, the router skips that summary until a rebuild includes the new data.

---

## Aggregates stored on another connection

An aggregate is usually stored in the source database itself. It can also be stored on another connection (a different database or engine). The rule is the same either way: an aggregate gives exactly the answer the source would give, or it does not answer.

- **Text.** A query that filters, groups or sorts on a text field is answered from the source unless both connections were measured to compare text the same way (see [Measured behaviour](../modelling/add-a-data-source.md#measured-behaviour)). Different databases can disagree on upper and lower case, accents, trailing spaces and sort order.
- **Empty values in a sort.** Empty (NULL) values are placed as PostgreSQL places them (last when ascending, first when descending), whatever the storing database's default.
- **Time zone.** A daily or monthly roll-up of a time-zone-aware value is answered from the aggregate only when both connections were measured to fall in the same day and month (see the optional **Time zone** in [Measured behaviour](../modelling/add-a-data-source.md#measured-behaviour)).
- **Numbers.** See [Known limitations: data types and numbers on another connection](known-limitations.md#data-types-and-numbers-on-another-connection).

The route reason on the result tells you when a query went to the source for one of these reasons.

---

## Related

- [Dimensions and measures](dimensions-and-measures.md)
- [Query routing](query-routing.md)
- [Exact numbers from every route](exact-numbers.md)
- [Configure aggregates](../modelling/configure-aggregates.md)
- [Run a refresh](../modelling/run-a-refresh.md)
- [Use the AI Optimizer](../modelling/use-the-ai-optimiser.md)

---

← [Dimensions and Measures](dimensions-and-measures.md) | [Home](../index.md) | [Query Routing →](query-routing.md)
