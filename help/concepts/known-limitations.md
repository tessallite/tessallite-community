---
title: "Known Limitations"
audience: all users
area: concepts
---

## What this covers

These are the current limits to check when a result comes from a stored aggregate or pocket, when you model data, or when you connect a client. Each section links to the feature it affects.

For example, a source may return a very large whole-number total while the database storing its aggregate raises an overflow error. A connection warning may flag the risk; check the route and use the source when you need to investigate such an extreme total.

## Data types and numbers on another connection

See [Configure aggregates](../modelling/configure-aggregates.md), [Configure pocket tables](../modelling/configure-pocket-tables.md), [Aggregates](aggregates.md), and [Measured behaviour](../modelling/add-a-data-source.md#measured-behaviour).

When an aggregate is stored on another connection, Tessallite chooses a physical type for each stored statistic. SUM, MIN and MAX follow the source column: an exact decimal keeps its scale where the storing database can represent it, a floating-point column stays floating point, and an integer stays whole. SUM of an integer uses a widened exact decimal type; MIN and MAX use a whole-number type. If the source numeric type is unknown, these statistics use an exact decimal with nine decimal places. In the table, `s` is the source column's decimal scale; BigQuery chooses `p` from its available NUMERIC or BIGNUMERIC range. A build cannot use an exact type that would lose a required decimal place.

| Storing database | Exact SUM/MIN/MAX and integer SUM | Integer MIN/MAX | Floating SUM/MIN/MAX | AVG | COUNT and COUNT(DISTINCT) | Percentile |
|---|---|---|---|---|---|---|
| PostgreSQL | `NUMERIC(38,s)` | `BIGINT` | `DOUBLE PRECISION` | `DOUBLE PRECISION` | `BIGINT` | `DOUBLE PRECISION` |
| Redshift | `DECIMAL(38,s)` | `BIGINT` | `DOUBLE PRECISION` | `DOUBLE PRECISION` | `BIGINT` | `DOUBLE PRECISION` |
| BigQuery | `NUMERIC(p,s)` or `BIGNUMERIC(p,s)` | `INT64` | `FLOAT64` | `FLOAT64` | `INT64` | `FLOAT64` |
| Snowflake | `NUMBER(38,s)` | `BIGINT` | `FLOAT` | `FLOAT` | `NUMBER` | `FLOAT` |
| Spark and Databricks | `DECIMAL(38,s)` | `BIGINT` | `DOUBLE` | `DOUBLE` | `BIGINT` | `DOUBLE` |

These are stored types, not a promise that every percentile query can use an aggregate. [Configure aggregates](../modelling/configure-aggregates.md) explains which statistics can answer at a matching grain.

For aggregates and pockets, exact numbers stored and rolled up in exact types must equal the source exactly. A floating-point value, or a value accumulated in a different order or type, counts as equal when it agrees with the source to 12 significant digits. AVG of a whole-number measure read from an aggregate is floating point and agrees with the source to 12 significant digits, with one exception on BigQuery, Databricks and Spark: these databases round each whole number to floating point as they add it up, while an aggregate keeps the exact SUM and COUNT and divides once. For values larger than 2^53 (about 9 quadrillion) that partly cancel, the two answers can differ; for example, the source can return 0.0 where the aggregate returns 0.5. Values within that range are unaffected. At the aggregate's own grain Tessallite can read its AVG column; at a coarser grain it divides the stored SUM by the stored COUNT rather than averaging averages. On Redshift, an aggregate cannot return the source's exact average of a whole-number or decimal measure: dividing a stored total by its count cannot keep the source's decimal places within Redshift's 38 digits. Such averages are answered from the source, and the route reason names the measured difference. A pocket table on Redshift still answers them.

A narrower stored type can overflow when the source does not. The reverse can also happen: the source may raise an error on SUM overflow while the storing database widens and returns a number. These extreme-value differences are a known limitation. Tessallite probes sums beyond 32-bit and 64-bit whole-number ranges and shows a connection warning when a 64-bit sum raises an overflow error. An overflow probe that fails for another reason does not produce the general behaviour-check warning, because overflow is not compared. Tessallite never compares overflow between connections to decide whether an aggregate or pocket can answer. Other measured differences can still send a query to the source; the route reason explains why.

**Dates and times.** A date or time column stored in an aggregate or pocket on another connection keeps its kind: a date stays a date, a timestamp without a time zone stays a clock time, and a timestamp with a time zone stays a point in time. The storing database writes it in its own type:

| Storing database | Date | Timestamp without time zone | Timestamp with time zone | Time of day |
|---|---|---|---|---|
| PostgreSQL | `DATE` | `TIMESTAMP` | `TIMESTAMPTZ` | `TIME` |
| Redshift | `DATE` | `TIMESTAMP` | `TIMESTAMPTZ` | `TIME` |
| BigQuery | `DATE` | `DATETIME` | `TIMESTAMP` | `TIME` |
| Snowflake | `DATE` | `TIMESTAMP_NTZ` | `TIMESTAMPTZ` | `TIME` |
| SQL Server | `DATE` | `DATETIME2` | `DATETIMEOFFSET` | `TIME` |
| Spark and Databricks | `DATE` | `TIMESTAMP_NTZ` | `TIMESTAMP` | `TIMESTAMP` |

These are different representations of the same value. Three differences can show: for the supported timestamp and time types, database drivers return fractional seconds to microseconds, and a copy on another connection stores those values to microseconds. A copy built on the same connection may retain finer digits inside its table, even though its returned values still pass through the driver. When a source holds finer values (Snowflake nanoseconds or SQL Server 100-nanosecond steps), a query that groups, counts or filters on values differing only below a microsecond can give a different result from a copy that holds them as one value. Optional preview timestamp types with more than six fractional digits (for example Databricks `TIMESTAMP_NTZ(7)` to `TIMESTAMP_NTZ(9)`) are not supported for copies: their driver returns nanoseconds, so a copy on another connection can hold a different value. Spark and Databricks have no time-of-day type, so a time of day is stored as a timestamp and carries a date part. Each database displays a timestamp with a time zone in its own format.

**Expressions in a query.** When an aggregate or pocket on another connection answers a query, the storing database evaluates the query's own expressions with its own types:

- An explicit cast follows the storing database's type. `CAST(x AS REAL)` is a 4-byte value on PostgreSQL and Redshift but an 8-byte value on BigQuery and Snowflake, so digits after about the seventh can differ.
- A plain decimal number such as `1.1` is an exact decimal on PostgreSQL and a floating-point number on BigQuery. In ordinary use the results agree to 12 significant digits; subtracting two nearly equal, very large numbers can give a different answer.
- Time-of-query functions such as `NOW()` and `CURRENT_DATE` are evaluated in the time zone set on the connection that answers. When a source and the connection that stores its copies use the same time zone, the values agree and only their representation differs. Set both connections to the same time zone.
- Functions that return a new value on every run, such as `RANDOM()`, are not compared between connections: the source itself returns a different value each time.

**Whole numbers that are too big, on Snowflake.** PostgreSQL stops with "out of range" when a whole number does not fit its type. Snowflake keeps every whole number in one very large type, so it returns the larger number instead. For example, `CAST(40000 AS SMALLINT)` is an error on PostgreSQL and 40000 on Snowflake. The number is correct; only the error is missing. This applies to conversions, to changing the sign and to adding, subtracting and multiplying. Comparisons with `ANY` and `ALL` report the error on both. If you need a limit, write it as a condition, such as `amount <= 32767`. See [Exact Numbers from Every Route](exact-numbers.md).

**Ratios, rounding and text on Redshift.** Redshift has its own rules for stored data:

- Dividing one decimal total by another can keep only four decimals. A ratio of 0.83472 is returned as 0.8347, and a ratio of 0.00014 as 0.0001. This is Redshift's own arithmetic and applies in every tool. For very small ratios, use a `DOUBLE PRECISION` column for the measure above the line; the result then has about 15 digits.
- It ignores spaces at the end of a text, so `East` and `East` followed by a space are one group. PostgreSQL and most other databases keep them apart.
- It rounds halves of floating-point numbers, and converts halves to whole numbers, differently from PostgreSQL.

When the source is Redshift and the aggregate or pocket is on another type of database, or the other way round, the source answers every query that groups, filters or sorts by text, divides, rounds or converts to a whole number. Copies stored on Redshift for a Redshift source are not affected, except averages, which the source always answers.

Measured behaviour is kept with each connection. After an upgrade that changes how Tessallite measures or rolls up a value, test the connection again: this refreshes its measured behaviour, so operations the new version supports can be answered from aggregates. Until then the source answers those queries with the correct result.

## Pocket tables

See [Configure pocket tables](../modelling/configure-pocket-tables.md).

- **A query uses one pocket.** A query whose rows span two pockets is answered from the source.
- **No `OR` in a pocket filter.** Conditions use `AND`; use a literal `IN (...)` list for values of one column. Queries with unsupported `OR` shapes use the source.
- **No predicate subqueries.** `col IN (SELECT ...)` is refused; write a literal list.
- **No set operations.** One SELECT copies each matching model row once and retains repeated rows. `UNION` and overlapping `UNION ALL` slices cannot build a pocket.
- **Size can change.** The pre-build row measurement and byte estimate describe the current source. Refresh checks actual rows and storage again before admission.
- **Serving still needs proof.** Persona binding, CLS, RLS, population, version, freshness and connection behaviour gates apply to merged, relaxed and whole-model pockets.
- **Demand and hits are separate.** Demand is eligible source traffic in the optimizer window; a hit is a query a pocket actually served.

## Measure Query Panel

See [Measure Query Panel](../modelling/measure-query-panel.md).

| Feature | Current behaviour or limitation |
|---|---|
| Multiple measures per view | Add several measures; reorder and remove each independently. |
| Same measure under multiple aggregate functions | Add a measure more than once, each with its own function (SUM, AVG, MAX…). |
| Built-in Record Count column | `COUNT(*)` per cell is additive in totals. |
| Multi-row and multi-column dimensions | Cross-tab layout is supported. |
| In-grid row hierarchy drill-down | Walk a hierarchy on rows (Year → Month → Day) with a hover hint and breadcrumb; the query re-runs on each step. |
| Global slicers | Global slicers work; saved slicer presets are unavailable. |
| Subtotals and grand totals | Totals work; alternate total functions such as averages or medians of subtotals are unavailable. |
| Time variants (YTD, YoY and others) | Built-in variants work. Custom user-defined variant formulas are unavailable; use a calculated measure. |
| Excel (XLSX), CSV and JSON export | All three formats export every measure, the totals and the current sort. |
| Saved views | Save a pivot layout, including its stable sort target and direction, and reload it later or copy a shareable link. |

## Model lineage

See [View Model Lineage](../modelling/view-model-lineage.md).

- The lineage view is read-only. All changes to the model are made in the Canvas view.
- The graph reflects only the saved model state. Unsaved Canvas changes do not appear.
- Query patterns (which BI queries matched which aggregates) are visible in the Optimizer panel, not in the lineage view.
- Auto-created aggregates from the Optimizer appear in the lineage graph alongside manually configured ones. There is no visual distinction in the lineage view between the two origins; check the Aggregates list in the Toolbelt to see the origin label.

## Time variants: partial and sparse windows

See [Configure Time Variants](../modelling/configure-time-variants.md).

Rolling windows count calendar periods. The visible values come from the persona model with its default filters and row security. A report filter on the period still allows earlier periods to contribute.

### The start of a series

A trailing or moving window uses up to N members, including the current member. At the start of the series it uses the members available so far: a moving average with N = 6 averages one member at the first period and three at the third. Its name does not indicate that an early window is partial.

### Gaps in an existing series

A gap has the same effect whether it affects one product or the whole report.

- A three-month trailing sum at April covers February, March and April. If March is missing, it adds February and April. January stays outside the window.
- The corresponding moving average averages the available non-NULL monthly values. With no values in the window, both measures are empty.
- `lag` and `pct_change` use the preceding model member. If that member is missing in the output group, the comparison is empty. `pct_change` is also empty when the preceding value is zero or NULL.

For a custom hierarchy, publish a supported calendar before using a rolling window. A calendar alone does not supply zero values.

## Canvas undo and redo

See [Canvas Undo/Redo](../modelling/canvas-undo-redo.md).

- Only content edits recorded by their owning panels are replayable. A scoped step with missing or unavailable declared targets is refused with a reason; undo/redo never changes your grants.
- The stack has a fixed maximum depth. Very long editing sessions may lose the earliest steps.
- The history stack clears on reload or when you switch to a different model (the *results* of your undos are kept; see [Canvas Undo/Redo](../modelling/canvas-undo-redo.md)).

## dbt import

See [Import from dbt](../modelling/import-from-dbt.md).

- The importer maps structure and definitions, not data. You still bind a live connection to query.
- Complex metric types (ratio, derived, cumulative) generate warnings and may need to be re-expressed as calculated measures or time variants.
- dbt tests and freshness checks are not imported; use [Data Quality Rules](../modelling/data-quality-rules.md) for equivalent validation in Tessallite.

## Data preview

See [Data Preview](../modelling/data-preview.md).

- **Reads source rows for modelling checks.** Each page load issues a limited preview query through Tessallite's source preview path. This is not cached and not aggregate-routed.
- **Large tables may be slow.** On BigQuery or Spark sources, even a `LIMIT 100` query has a minimum latency due to job startup overhead.
- **No filtering or sorting.** The preview shows raw data in source order. For filtered or sorted views, use the Measure Query Panel.
- **Row security not applied.** The preview shows source rows regardless of persona or row security rules. It is a modeller tool, not an end-user view.
- **Modeller role required.** Because the preview reads the physical table with no persona, column security or row security applied, it is restricted to the modeller role and above. A viewer is not offered the Preview Data button and a viewer's request is rejected.

## Personas

See [Configure Personas](../modelling/configure-personas.md).

| Limitation | Impact | Workaround |
|---|---|---|
| **Audience-role matching is union-based.** | A user carrying multiple roles sees every persona that any of their roles advertises. | Keep role strings narrow; avoid multi-audience superuser JWTs. |
| **Per-connection binding ships via catalog name.** | Each persona is a separate virtual catalog (`<tenant>__<project>__<model>__<persona>`). External BI tools (Excel, Power BI, JDBC clients) pick a persona by connecting to the matching catalog, not by sending a header. | Point each audience's connection string at the persona catalog intended for it. |
| **Hidden (`is_hidden`) applies to everyone.** | A hidden measure is refused for every caller except the built-in Technical persona. | Use a persona allow-list or a data-tag restriction when the intent is "this audience must not read it" but others may. |

## Drill-through

See [Drill-through](../modelling/drill-through.md).

| Limitation | Impact | Workaround |
|---|---|---|
| No multi-fact joins in drill | The drilled rows come from a single source fact (possibly with the override + join-path expansion documented in [Curate drill-through](../modelling/curate-drill-through.md)) | Drill each measure separately for cross-fact investigations |
| Per-page limit ≤ 10 000 | Very large drills are paginated, not one-shot | Use the page-aware API, or export the underlying pivot via CSV |
| Drill reflects the **deployed** model | Drill picks its dimensions and detail columns from the deployed version of the model. An edit you have not deployed yet (a renamed dimension, a re-ordered hierarchy level, a changed drill-through set) is not reflected, and a drill that references a not-yet-deployed object returns a binding error rather than a partial result | Deploy the model, then drill |

## Row security

See [Configure Row Security](../modelling/configure-row-security.md).

| Limitation | Impact | Workaround |
|---|---|---|
| **Every scanned table must expose the security dimension column.** The Router ANDs the predicate (referenced by the path's last segment, e.g. `region.region_code` → `region_code`) into the WHERE of every SELECT that reads a physical table. | If a scanned scope does not expose that column, the source database rejects the query with "column does not exist" — it fails **closed**, never returning unfiltered rows. Query shapes the Router cannot safely constrain are rejected with a `row_security_unsupported_shape` error. | Ensure the fact table exposes the security column, or rewrite the query as a plain SELECT (or a UNION of plain SELECTs) over the model. |
| **Aggregate and pocket fast paths are used under row security only when they can be proved safe.** An aggregate needs every security column in its grouping; a pocket needs to be a straight row-preserving copy whose recorded materialised columns include every security column, matched exactly (including upper/lower case). | A filtered audience gets the fast answer when the proof holds and the source-speed answer when it does not — never a wrong or unfiltered one. A pocket that drops or renames the security column, or whose column record is missing or out of date, quietly routes to source. | If a filtered audience is slower than you expect, check that the security dimension column is actually materialised in the aggregate's grain or the pocket's copy, spelled identically. A per-audience pre-filtered pocket is still a good option when the general artifact cannot carry the column. |
| **Decimal and floating-point row-security columns use the source when a copy is on a different connection.** | A query under a row-security rule on such a column is answered from the source when the aggregate or pocket is stored on a different connection. This includes decimals with no decimal places, such as NUMERIC(10,0) or Snowflake NUMBER(38,0). | Integer-typed security columns (such as INT and BIGINT) can be answered from the copy when its stored type holds every source value. |
| **Each table must be classified correctly as a fact table or a dimension table.** Row security trusts the classification. A dimension table is treated as holding one row per key (one row per customer, per region), so joining it never repeats your fact rows. | If a table that holds several rows per key (for example a second table of transactions or balances) is classified as a dimension, a filtered user's totals can be counted more than once. Tessallite cannot detect this when the join has no declared cardinality and no key information. | Classify every table that holds measures over many rows as a **fact** table, or declare the join's cardinality (for example many-to-one). Checking the classification is the modeller's job. |
| **A number in a rule must compare exactly with its security column.** On a numeric security column, a rule value is compared as a number of the column's own type: a whole number for an integer column, the column's precision and scale for a decimal column, the column's width for a floating-point column. A value that does not fit, for example 1.5 for an integer column or 1.234 for a column with two decimal places, is refused when the rule is compiled. | A rule on a decimal column whose precision and scale are not recorded is refused with "the security column's decimal precision and scale are unknown; sync the table's columns so they are recorded". This affects older models on Snowflake (bare NUMBER or DECIMAL), SQL Server (bare DECIMAL or NUMERIC), and Redshift, Databricks or Spark decimals recorded without a size. On a PostgreSQL `money` column the rule value is converted to money the way PostgreSQL converts a query parameter: the server's money setting decides the decimal places, and a value with more decimals is rounded. On a server with two decimals, a rule value of 1.255 becomes 1.26 and selects the 1.26 rows. Such rules are answered from the source, never from a copy stored in another database. Queries for the affected users fail; they never return unfiltered rows. | Open the table in the model and sync its columns, which records the precision and scale. A PostgreSQL `money` column as a security key is not advised; use a numeric column. If you keep one, write rule values with no more decimals than the server's money setting; whole amounts are always safe. PostgreSQL decimals without a declared size, BigQuery NUMERIC and BIGNUMERIC, and SQL Server `money` keep working without a sync. |
| **Roles are strings carried on the JWT.** No central role registry today. | Typos in `applies_to_roles` silently match nothing. | Keep a canonical list of role strings in the team's runbook and use Simulate as user to check each rule. |
| **One security dimension per rule.** A rule filters on exactly one `dimension_path`. | Compound restrictions need more than one rule. | Author a wildcard (AND floor) plus named grants (OR entitlements), or a single `and(...)` DSL expression. Named grants for a multi-role user union; they do not intersect. |
| **Embed sessions apply row-security rules only when the embed token carries a security subject.** When you mint an embed token you can set an `rls` subject — a role, a set of groups, and/or a set of claims — for the end user the token represents. That subject drives `role_predicate` / `idp_group` / `saml_claim` / `oidc_scope` rules exactly like an ordinary sign-in does. If you leave the subject off, the embedded view carries no role/group/claim. | On a model that has row-security rules, an embed token **without** a matching subject is denied every row (it fails closed) — it never sees the unrestricted set. | Set the `rls` subject on the embed token to the role/groups/claims the end user should be filtered by. Embed persona default filters still apply as an additional layer. |

## Web browsers

The web application supports current Chrome, Edge and Firefox, and Safari 16.4 or later. Safari 16.4 shipped with macOS Ventura 13.3 and iOS 16.4.

- On an older Safari, such as an iPad that has not been updated past iOS 16.3, parts of the application can fail to load. For example, the Builder canvas or formatted text may not appear.
- Update Safari, or use another supported browser.

## BI tool compatibility

See [BI Tool Compatibility Matrix](../integrations/bi-compatibility.md).

- JDBC clients see a flat relational view. Hierarchies and measure formatting defined in the semantic model are not exposed over the PostgreSQL wire protocol.
- XMLA connections require models to be deployed (published). JDBC connections also require deployment.
- MDX `Descendants(set, level)` is unavailable on a report axis or slicer. Use your client's hierarchy expand or drill action (`DrilldownMember`) to display the next level. An unsupported selection returns an explanation before a data query runs.
- An MDX set that filters or ranks (`Filter`, `TopCount`, `BottomCount`) cannot also name the total of the same field, for example `Filter({[Region].[Region].[All]}, [Measures].[Sales] > 500)`. The message names the level to write instead: `[Region].[Region].[Region].Members`. Ask for the total in a separate statement.
- In MDX and in cube formulas, `.Members` of a field that is not a hierarchy means the members of the field without the total. For example, `TopCount([Region].[Region].Members, 5, [Measures].[Sales])` returns five regions. Other OLAP servers can count the total as one of the five. To show the total beside the full list, name it: `{[Region].[Region].[All], [Region].[Region].[Region].Members}`. Beside a filtered or ranked list, ask for the total in a separate statement or cell. Two or more `.Members` lists crossed with `CrossJoin` do include their totals, because Excel shows them as subtotals.
- Concurrent connection limits depend on the gateway configuration and deployment scale.
- A metadata statement that the gateway answers itself (a table or column listing) is stopped after 10 seconds by default, and may return at most as many rows as the JDBC portal row buffer cap and as many bytes as the query byte ceiling allow. In such statements, regular-expression matches (`~`, `~*`) do not support back-references or look-around. The cursors a JDBC connection keeps open inside a transaction share those two limits; a result that does not fit beside them is refused until a cursor is closed or the transaction ends.
- Direct Data Studio live-product validation is still pending recorded evidence. The optional generated-LookML relation surface is default-off and rejects unsupported symmetric-aggregate window shapes instead of executing uncertain results.

## Filters with many members

A filter can select up to 1,000 members of one field. A filter that selects more is refused. Tessallite tells you how many you selected and never leaves members out by itself.

*Example:* a shop has 12,000 products. A filter that names 1,001 of them is refused. A filter on 20 product groups works, and so does a condition such as "price greater than 10". A report without a filter works too, and lists all 12,000 products.

- **What to do.** Filter on a higher level, use a condition such as a range, or remove the filter to see everything.
- **Where it applies.** PivotTables and cube formulas in Excel, the Excel add-in and the [Headless REST API](../integrations/headless-api.md).
- **Unticking one member in a PivotTable.** Excel does not send the member you left out. It sends every member that is still ticked. *Example:* you untick 1 of 12,000 products, so Excel names the other 11,999, and the filter is refused. Filter on the product group instead, or use a **Label Filter** or a **Value Filter**. If you tick **(Select All)** again, Excel names no members, and the report works.
- **Leaving out a few members of a large field.** Tell Excel to name the members you leave out. Put the field on **Rows** or **Columns**. Right-click one of its members and choose **Field Settings**. Tick **Include new items in manual filter**, click **OK**, and then untick the members. *Example:* you untick 1 of 12,000 products. Excel now names only that one product, and the report shows the other 11,999. You can leave out up to 1,000 members this way. New products appear in the report by themselves.
- **Saved lists.** A saved list used as a filter counts the same way. The two limits are separate settings: `NAMED_LIST_MEMBER_CAP` for the list and `FILTER_MEMBER_LIMIT` for the filter. An administrator who raises the list limit must raise the filter limit too, or a filter by a longer list is refused.

## Named list parameterisation

See [Named List Parameterisation](../integrations/named-list-parameterisation.md).

- **No user prompts at refresh.** Unlike parameterised SQL queries in some tools, CUBE formulas do not prompt the user for input. Use cell references (Strategy 3) to achieve the same effect.
- **String escaping.** Member keys containing special characters (`]`, `"`) must be escaped in the MDX expression. The named list builder handles this automatically; if writing Advanced MDX by hand, double the closing bracket (`]]`) inside member references.
- **Set size.** Very large sets (thousands of members) may cause slow formula evaluation. Use `TopCount` or `Filter` to keep sets to a practical size.

## Glossary PDF

See [Glossary](../modelling/business-glossary.md).

- **Some other scripts.** Korean, Thai and Indian scripts are not in the fonts of the PDF. Use the web page or the Excel file.

## Agent Stop button

See [Agent Stop Button](../agent/agent-stop-button.md).

- **Stopping an answer.** Stop asks the service to end the current turn. A model call already in progress may still run and incur charges.
- **Partial responses.** The assistant's response will be truncated at whatever point the stream was when you clicked Stop. There is no automatic "resume from where it left off" — send a follow-up message to continue.
- **Token billing.** Tokens generated by the LLM before the abort are still billed. The stop button reduces wait time, not cost.

## Excel PivotTable features

See [Excel PivotTable Features](../integrations/excel-pivottable-features.md).

- These features require an XMLA connection. SQL-based tools over JDBC see a flat relational view without PivotTable semantics.
- Calculated measures you create in Excel belong to your workbook: they are not saved to the model and are not shared with other users.
- A Timeline needs a single date field; a Year - Quarter - Month hierarchy cannot be its source.
- An Excel Top or Bottom filter on an inner PivotTable field can rank children of up to 64 parent members by default. If the pivot exceeds the gateway’s configured limit, filter the outer field to fewer members.
- **Show Details can list too many rows. This is a limitation of Excel, not of Tessallite.** When you double-click a subtotal, or a number in a report with a Timeline, Excel can leave your filter out of its request. The number in the report is right, but the new sheet also lists rows that you filtered out. Double-click the number of one member instead. See [Excel limitation: Show Details can ignore your filter](../integrations/excel-pivottable-features.md#excel-limitation-show-details-can-ignore-your-filter).
- **Show items with no data has a size limit.** With several fields on Rows or on Columns, the report shows every combination of their items, with and without data. When that gives more rows than the result row limit (100,000 by default), Excel shows a message instead of the report. Example: 2,000 customers and 100 products give 200,000 combinations. Filter the fields, use fewer of them, or turn the option off. Beside a grouped or calculated item, only the combinations that have data appear.
- Power BI connects over the same XMLA endpoint but does not support XMLA drill-through natively.

---

← [Exact Numbers from Every Route](exact-numbers.md) | [Home](../index.md) | [Model Health →](model-health.md)
