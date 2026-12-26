---
title: "Query Routing"
audience: modeller
area: concepts
updated: 2026-12-16
---

## What this covers

This article explains how Tessallite decides whether a query is answered from a pre-computed summary or from the governed source path. It covers the routing conditions, the behaviour of non-additive measures, and what happens when no summary matches.

---

## The routing decision

Tessallite routes a query to a pre-computed aggregate when all three of the following conditions are true.

**The aggregate contains every dimension the query groups by.** The grain is the combination of dimensions at which an aggregate was computed. If a query asks for sales by Country, an aggregate computed at Country level satisfies the condition, and so does a more detailed aggregate computed at Country + Product level. A more detailed aggregate answers the less detailed query only when the router can roll its stored statistics up to Country without changing the result: it adds up the Product rows of an eligible additive SUM measure, but not those of a distinct count (see *Non-additive measures* below). An aggregate computed only at Region level cannot answer a query by Country, because it never stored the Country detail.

**All measures the query requests exist in the aggregate.** A query asking for revenue and unit count cannot be routed to an aggregate that contains only revenue.

**Any column the query uses to filter is part of the aggregate's grain.** If a query filters by product category, the aggregate must have been computed with product category as a dimension.

If any one of these conditions is not met, the query runs through the governed source path.

![Query routing flow.](../assets/illustrations/query-routing-flow.svg)

---

## Non-additive measures

An aggregate must contain the dimensions required by the report and its filters. An aggregate at a finer grain can serve a less detailed report only when the router permits the required roll-up. Operations requiring exact grain cannot use a finer-grained aggregate merely because it contains all the required dimensions. An aggregate at a coarser grain cannot reconstruct missing detail.

COUNT DISTINCT, ordinary named MIN and MAX measures, ordinary named measures declared non-additive, and other operations that cannot be rolled up require an exact grain match: the aggregate's grain must be exactly the dimensions the query groups by. Distinct customer counts stored separately by region cannot generally be combined into a distinct customer count across all regions, because the same customer may appear in several regions. In the same way, a Country + Product aggregate cannot answer a distinct customer count by Country. Because the aggregate must also contain every filter column, a query that filters on a column it does not group by cannot use an exact-grain aggregate for these measures. The query falls through to the source path unless an aggregate was computed at exactly the query's grain.

AVG is non-additive but is an exception: when a finer-grained aggregate stores the sum and count, the router can reconstruct the average for the less detailed report. See [Dimensions and Measures](dimensions-and-measures.md) for the additivity and roll-up rules.

---

## Related columns are not substituted

A query that groups by a column is matched only to an aggregate whose grain includes that same column. Tessallite does not substitute a related column: an aggregate built at the `country_code` grain does not serve a query grouped by `country_name`, even when the two columns describe the same members. Build an aggregate at the `country_name` grain for those queries, or let the optimiser create one from query history.

The former relabel route, which served such queries from a key-grain aggregate through a declared one-to-one attribute relationship, was retired on 2026-10-01. See [Dimension Attribute Relationships](../modelling/dimension-attribute-relationships.md).

---

## What happens on a miss

When no suitable aggregate exists, the query runs through the governed source path. The miss is logged with the query's grain and measure pattern. The Optimizer reads the miss log. When the same pattern appears frequently enough, the Optimizer creates a new aggregate. Future queries matching that pattern are routed to the new aggregate.

---

## Hit rate

The hit rate is the proportion of queries that were served from an aggregate, a pocket or a materialised Named Query rather than the source path. A higher hit rate indicates that more queries are being answered without scanning detailed source rows. The hit rate metric is visible in the Diagnostics panel of the Model Builder.

---

## Grain

The grain of a query is the finest level of detail it requests. A query asking for total sales by country and year has a grain of (country, year). A query asking for a grand total with no grouping has a grain of () — the empty set. An aggregate's grain is the set of dimensions it was computed over.

---

## Routing conditions reference

| Condition | Required for routing to aggregate |
|---|---|
| Aggregate grain contains every dimension the query groups by | Yes |
| All requested measures present in aggregate | Yes |
| All filter columns are part of the aggregate grain | Yes |
| Exact grain match | Only for measures and operations the router cannot roll up, such as COUNT DISTINCT, ordinary named MIN and MAX measures and ordinary named measures declared non-additive (AVG can use stored sum and count) |

---

## Raw route (ungrouped queries)

Some BI tools request individual rows when they load a table over the PostgreSQL connection. The query router can serve these requests through the **raw route**.

**When the raw route is used:** The query router automatically checks queries from the PostgreSQL connection (JDBC, ODBC and BI tools that use it) and MCP unless a route is specified explicitly. It looks for a query without `GROUP BY` that selects `*` or plain columns with at least one value that the model resolves at row level. Even a published measure can supply that value. If `amount` is an ordinary measure backed by a column, `SELECT amount FROM sales` can return individual amounts, while `SELECT SUM(amount) FROM sales` requests a total.

Explicit aggregates, including those mixed with plain columns, follow normal routing. So do window functions, subqueries, CTEs, DISTINCT and expressions in the SELECT list. The router does not automatically classify XMLA queries from Excel or Power BI as detail queries. A query API request can specify the raw route explicitly. Detail queries on a fact group linking two fact tables, such as an order header and its lines, use the source path to preserve each measure’s grain.

**How a detail-row query is answered:** Without row security, a pocket can serve eligible ordinary detail queries, including `SELECT *`. The router skips aggregates because they hold grouped totals. If no pocket can serve the query, the raw query joins the required tables using the declared join types. Ordinary measures return their underlying column values.

When a detail query explicitly selects a row-level field alongside a named calculated or time-variant measure that requires raw rendering, the router sends the query directly to the raw renderer. It checks neither pockets nor aggregates. If the renderer cannot represent the query safely, Tessallite refuses it. Supported calculated measures use the inputs available on each row. For example, if `total_value` multiplies price by quantity, `SELECT dummy, total_value FROM sales` goes directly to the raw renderer and returns 30 for `total_value` on a row with price 10 and quantity 3.

Time comparisons and the internal row count have no individual row value and return a typed NULL. A calculation can also return a typed NULL if it depends on one of these values or an input from an unreachable table. Invalid expressions and references to unknown measures cause the query to be refused.

Filters apply even when the filtered field is absent from the SELECT list. For ordinary detail queries, the router uses the source path where possible if the raw query cannot reproduce a filter (such as a column-to-column comparison) or join. The router never silently drops a filter.

**Schema preservation:** If a requested column belongs to a table that is not reachable through the join graph, the column still appears in the result as a typed NULL (`CAST(NULL AS TEXT)` for text, `CAST(NULL AS NUMERIC)` for numbers). This keeps the result schema stable regardless of which tables are connected.

**Row security:** Row-level security rules are applied to raw-route queries. If a user's persona restricts which rows they can see, the row predicate is placed inside every scan of the generated SQL. Under row security, a detail-row query is answered from the source; pockets and aggregates are not tried.

**Cache keys:** Raw queries are cached separately from grouped queries for the same model. A raw `SELECT * FROM modelx` does not share a cache entry with a grouped `SELECT region, SUM(amount) FROM modelx GROUP BY region`.

---

## Complex SQL (CTEs, subqueries, set operations)

A statement with a CTE, a derived table, a set operation (`UNION`, `INTERSECT`, `EXCEPT`) or a window or `ROLLUP` over a summary is answered in parts.

**How it works.** Each summary the statement reads from the model, such as `SELECT region, SUM(amount) AS total FROM sales GROUP BY region` inside a `WITH` clause, is a part. Tessallite answers each part as a query of its own: it can come from an aggregate or pocket, or from the source. Your persona, column restrictions and row security apply to every part. The parts are held in temporary working tables, and the rest of the statement (the ranking, the union, the outer totals) runs over them. The working tables are removed when the answer is returned. A statement that reads the model several times, for example this year's and last year's totals, has one part per read. Each part is read when it is answered, so parts may reflect different refresh times; the answer lists each part's route and last refresh time.

**Worked example.** `WITH t AS (SELECT region, SUM(amount) AS total FROM sales GROUP BY region) SELECT region, total, RANK() OVER (ORDER BY total DESC) AS place FROM t` has one part, the `WITH` body. If an aggregate at region grain exists, the part is read from it; the ranking is then computed over the few region rows. The route badge shows `composite`, and the reason lists the route of each part.

**When the statement runs at the source in one piece.** Tessallite answers the whole statement at the source, as before, when:

- a model read cannot be asked on its own: it is joined to another relation in the same `SELECT` (for example to a `VALUES` list), it sits in a `WHERE` subquery, it returns detail rows rather than a summary, or it has a window or `ROLLUP` inside it;
- a part returns more rows than its share of the working area;
- the working area is not available;
- a part returns floating-point numbers, or its empty values do not establish the original numeric type. Converting them to the working area's NUMERIC type can change calculations such as rounding, so the source answers with its original numeric types;
- the rest of the statement sorts, compares, joins, groups or removes duplicates using text, takes the `MIN` or `MAX` of text, or changes its case. This includes `=`, `IN`, `GROUP BY`, `DISTINCT`, `UNION`, `INTERSECT` and `EXCEPT`. The source may treat uppercase and lowercase text as equal while the working area treats them as different. The source answers these statements to preserve the same rows and numbers. Implicit text comparisons in `CASE` and `NULLIF` follow the same rule.

Operations that depend on an unproven original SQL type also run at the source. Fixed-length text and ordinary text handle trailing spaces differently; whole numbers may have different widths. This applies to functions, casts, arithmetic and combining types with `UNION ALL`. Exact numeric calculations and simple value projections can still run in parts.

The rest of the statement returns at most the rows you may receive and has the same time limit as a source query.

The numbers are the same either way. A statement answered in one piece runs on the source of the tables it actually reads. It is refused as cross-source only when those tables are on two different sources; an unrelated table of the model on another source does not affect it.

**Pitfalls.** Name every column of a part (`SUM(amount) AS total`, not `SUM(amount)`); an unnamed summary column keeps the statement on the one-piece path. A part that the persona cannot see refuses the whole statement, with the same message the part would give on its own.

---

## Route badge and force-live toggle

The Query panel shows a badge on every executed query so you can see which path served it. The badge reads `aggregate`, `pocket`, `composite` (a statement answered in parts), or `live (source)`. Hovering the badge reveals the routing reason — the same text the `/explain` endpoint returns — so you do not need a second round-trip to understand why a query took its path.

The **Force Live** toggle, sitting next to the Execute button, forces the next query to bypass the aggregate and pocket matchers and run directly against the source. Use it when you need to verify raw-source behaviour or compare pre-computed results against the underlying data. Row security is still applied — the force-live switch does not grant access to rows the principal would otherwise be filtered away from.

Force Live is a per-query flag. The pivot keeps your current choice as you switch panels within Model Builder. The freeform Query panel starts in its default mode each time it opens.

---

## Related

- [How Tessallite works](../getting-started/how-tessallite-works.md)
- [Configure aggregates](../modelling/configure-aggregates.md)
- [View diagnostics](../modelling/view-diagnostics.md)

---

← [Aggregates](aggregates.md) | [Home](../index.md) | [Exact Numbers from Every Route →](exact-numbers.md)
