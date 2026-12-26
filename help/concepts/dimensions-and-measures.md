---
title: "Dimensions and Measures"
audience: modeller
area: concepts
updated: 2026-12-17
---

![Diagram showing how dimensions map to GROUP BY clauses and measures map to aggregate SELECT expressions, with additive and non-additive types distinguished.](../assets/illustrations/dimensions-and-measures.svg)

## What this covers

This article explains what dimensions and measures are, how they map to source columns, what role they play at query time, and the key distinction between additive and non-additive measures.

---

## Dimensions

A dimension is a named grouping attribute. It is defined by pointing to a column in one of the model's source tables and giving it a logical name that BI tools and users will see. For example, a dimension called **Region** might map to `dim_store.region_code`, and **Product Category** might map to `dim_product.category_name`.

At query time, dimensions translate to `GROUP BY` clauses. When a BI tool issues a query grouped by Region, Tessallite maps that to `GROUP BY dim_store.region_code`.

Dimensions also define the **grain** of an aggregate. The grain is the set of dimensions at which the aggregate was pre-computed. A query can only be served by an aggregate whose grain contains every dimension the query groups or filters by. Whether a more detailed aggregate can answer a less detailed query depends on its measures, as described below.

---

## Measures

A measure is a named aggregation. It is defined by selecting an aggregation function and a source column, then giving the result a logical name. For example, **Total Revenue** might be `SUM(orders.order_total)`, and **Order Count** might be `COUNT(orders.order_id)`.

At query time, measures translate to aggregate expressions in the `SELECT` list. Every measure in a model must be explicitly named — anonymous expressions are not permitted. This ensures Tessallite can match query requests to specific aggregate columns without ambiguity.

Measures are exposed through the JDBC gateway as computed columns and through the XMLA gateway as measures in the OLAP cube.

---

## Aggregation types

| Aggregation | Potentially additive | Requires exact grain match | Example use |
|---|---|---|---|
| `SUM` | Yes, when eligible | No, for eligible additive measures; ordinary named measures declared non-additive require exact grain | Total revenue, total quantity sold |
| `COUNT` | Yes, when eligible | No, for eligible additive measures; ordinary named measures declared non-additive require exact grain | Number of orders, number of events |
| `AVG` | No | No, when the aggregate stores the sum and count | Average order value, average session duration |
| `MAX` | No | Yes | Highest single-order value, latest event timestamp |
| `MIN` | No | Yes | Earliest date, lowest price observed |
| `COUNT DISTINCT` | No | Yes | Unique customers, unique SKUs sold |

An ordinary named `SUM` or `COUNT` measure whose **Allow additive totals when supported** option is turned off is non-additive, and the router serves it only from an aggregate at exactly the report's grain. Other measure shapes have their own serving rules, so a matching grain alone does not decide whether an aggregate serves them:

- A calculated measure computed per row and then aggregated behaves like an ordinary measure with its default aggregation. A calculated measure computed as written is evaluated from an aggregate's stored statistics only at the aggregate's exact grain.
- A semi-additive measure named without an explicit function is not served from an aggregate: its period rule is applied on the source.
- A composite measure routes each of its operands separately.
- A time variant, such as year-to-date or prior year, is not a stored aggregate statistic, and no aggregate serves it directly, even one at the report's grain. It is calculated from its base measure over the model's declared calendar periods. An eligible aggregate or pocket can supply the base values, even with a period filter. The governed source supplies the periods. If the router cannot prove that combining these parts preserves the result, the whole comparison runs on the source. See [Time comparisons and aggregates](../modelling/configure-time-variants.md#time-comparisons-and-aggregates).

---

## Additive vs non-additive measures

Additivity determines whether displayed measure values can be added together. Only SUM and COUNT measures are potentially additive. A measure using either is still non-additive if it is semi-additive, a time variant, calculated or composite, reads a measure of another model, or explicitly refuses additive totals.

Aggregate roll-up is a separate routing decision. An aggregate must contain the required report and filter grain, and may answer a less detailed report by combining its stored statistics only when the query router admits the operation. An aggregate containing revenue at Country + Product grain can answer a Country-only revenue report by summing the stored product totals, provided the measure is eligible and the router admits the candidate. The fields the report groups or filters by must be stored in the aggregate itself; Tessallite does not work out a missing field from a more detailed one. An aggregate containing Month but not Year cannot answer a report that groups or filters by Year merely because months are more detailed than years: the aggregate has no Year field to group or filter on. Include Year in the aggregate's grain for such reports. A less detailed aggregate cannot reconstruct detail that was not stored either: a monthly total cannot answer a query that asks for daily values.

MIN and MAX are mathematically composable by applying the same function again — the largest of the monthly maximums is the yearly maximum — but their values cannot be added up, so the measures are marked non-additive. The current router requires an **exact grain match** for ordinary named measures whose default aggregation is MIN or MAX, so they are not served from a finer-grained aggregate. An average is non-additive too, but Tessallite can reconstruct it from the sum and count a more detailed aggregate stores, for a less detailed report, when the router admits the candidate.

A non-additive measure cannot be combined by addition this way:

- **AVG**: the average of a set of averages is not the overall average unless the group sizes are equal. Tessallite therefore reconstructs an average from the sum and count a more detailed aggregate stores (for example, a Country average from Country + Product sums and counts), when the router admits the candidate.
- **COUNT DISTINCT**: adding distinct counts from two groups double-counts values that appear in both. A customer who bought two products is counted once in each product's distinct count, so adding a Country + Product aggregate's counts overstates that country's distinct customers.

For COUNT DISTINCT, for ordinary named MIN and MAX measures, for ordinary named measures declared non-additive, and for an average whose aggregate stores only the average, Tessallite requires an **exact grain match**. The aggregate must have been built at exactly the dimensions the query groups by; a more detailed aggregate is not used even when it contains every requested dimension. If no exact match exists, the query falls through to raw data.

COUNT DISTINCT is the most common source of unexpected fallthrough to raw data. Define an aggregate explicitly at the grain used by your most frequent COUNT DISTINCT queries.

---

## Hidden columns

A modeller may mark a column as **hidden**. A hidden column, and every dimension and measure built on it, is left out of every field list on every channel, and a query that names it is refused until the modeller unhides it. The refusal comes from Tessallite's model service, whichever tool sent the query (Excel, Power BI, JDBC, Looker, the add-in or the assistant), and it applies to every caller, admins included. Only the built-in **Technical** persona can see and query hidden fields.

**Example.** Suppose `fee_amount` and `base_amount` are hidden measures and `fee_ratio` is a visible calculated measure built from them:

| Query | Result |
|---|---|
| `SELECT fee_amount FROM modely` | Refused — `fee_amount` is hidden. |
| `SELECT SUM(fee_amount) FROM modely` | Refused — a hidden field is refused inside an aggregate too. |
| `SELECT * FROM modely WHERE fee_amount > 100` | Refused — a hidden field cannot be used as a filter either. |
| `SELECT fee_ratio FROM modely` | Allowed — the query names only the visible calculated measure. |

This lets modellers keep internal detail columns (like individual fee components) out of every report while still using them inside visible calculated measures.

Two kinds of hidden column are not refused by name. A key column that Tessallite hid automatically because a join uses it stays out of field lists but can still be named in a query. A hierarchy level keyed on a hidden column is its own field: it is listed with its hierarchy and can be queried.

---

## Attribute relationships

A dimension often carries more than one column that describes the same member — a country dimension keyed on `country_code` may also hold `country_name`. Tessallite treats each of them as an ordinary dimension: a query grouped by `country_name` is answered from an aggregate whose grain includes `country_name`, or from the source. It never swaps one column for the other inside a query (the former "relabel" routing was retired on 2026-10-01).

To show a name beside a key as the member caption, define a hierarchy level keyed on the code and give it a **Display Attribute**. A flat dimension shows its own values. See [Dimension Attribute Relationships](../modelling/dimension-attribute-relationships.md) and [Define Hierarchies](../modelling/define-hierarchies.md).

---

## How dimensions and measures appear in the Model Builder

In the Model Builder Canvas, each table node lists its defined dimensions and measures. The Toolbelt on the left allows you to add, rename, or remove them. The Drawer on the right shows the full definition of whichever object is selected — source column, aggregation type, and logical name.

The Summary Bar at the bottom of the canvas shows a count of total dimensions and measures in the model. This count is used during Health checks to verify that no measures are defined on non-numeric columns.

---

## Related

- [Sources, tables, and joins](sources-tables-and-joins.md)
- [Aggregates](aggregates.md)
- [Query routing](query-routing.md)
- [Define dimensions](../modelling/define-dimensions.md)
- [Define measures](../modelling/define-measures.md)

---

← [Sources, Tables, and Joins](sources-tables-and-joins.md) | [Home](../index.md) | [Aggregates →](aggregates.md)
