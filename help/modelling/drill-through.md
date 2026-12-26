---
title: "Drill-through"
audience: modeller
area: modelling
updated: 2026-10-08
---

## Why drill-through matters

Every number on every dashboard is a question waiting to be asked. "Revenue for EMEA in Q2 is €4.8M — great, but which orders made up that number?" Without drill-through, answering that question is an IT ticket, a SQL session, and a three-day wait. With drill-through, it's one click.

Drill-through in Tessallite is the bridge from a single aggregated cell to the raw fact-table rows behind it. It answers three questions a business reader always has and should not need to re-ask:

1. **Which rows actually contributed to this number?** (The auditability question.)
2. **Are any of those rows wrong or surprising?** (The trust question.)
3. **Can I export just the rows behind this cell?** (The "build the follow-up deck" question.)

This page explains how drill-through is configured per measure, what exactly comes back when you click a cell, how pagination works so you never freeze the browser on a 10-million-row export, the decomposed drawer used for calculated measures, and the current limits the modeller needs to know.

---

## How drill-through is configured

Drill-through is **not a separate feature you enable**. Every plain measure gets a **drill-through set** automatically the moment it is saved. The set is a tiny configuration object attached to the measure that records four things:

| Field | What it controls | Default |
|---|---|---|
| **Source fact table** | The fact table the measure aggregates. Modellers can override with a finer-grained sibling table; Tessallite asks them to pick a join path back to the original fact when more than one exists. | Auto-detected from the measure. |
| **Detail columns** | Which dimension-backed columns of the source table are returned when drilling. Only columns that are exposed as a dimension on the model can be projected. | The model's default drill-through columns; when the model has none, every attribute of the model that goes with the measure. |
| **Joined dimensions** | LEFT-JOINs human-readable dimension columns into the drilled rows. Each joined dimension is projected under its own dimension name (`customer_name`, `product_category`); there is no automatic prefix. | Empty. |
| **Row-limit override** | Caps the page size at a custom value; otherwise the global default applies. | Unset (default 1 000, cap 10 000). |

**Which columns come back.** The columns of the detail rows are decided by one rule: the measure's own column set; otherwise the model's default drill-through columns; otherwise every attribute of the model that goes with the measure (the dimensions on the measure's own table and on the tables it looks up, by name; a dimension whose join can repeat the measure's rows is left out so the rows add up to the number). No hierarchy is consulted, and a column outside the caller's persona model is left out. Curation lets the modeller choose the columns that matter, add human-readable columns LEFT-JOINed in from a dimension table, and keep out columns no drill-through consumer should see: internal IDs, PII, audit timestamps that confuse rather than help. The full curation workflow, with all four controls and worked business examples, is documented in [Curate drill-through](curate-drill-through.md).

![The Drill-through configuration sub-drawer, showing the detail-columns multi-select and row-limit override.](../assets/screencaps/drill-through-config-drawer.png)

*Figure 1 — Drill-through configuration on a measure. Leave it empty to use the model's default columns (or every attribute of the model that goes with the measure). Choose detail columns or joined dimensions when this measure needs its own; tighten the list when the fact has PII or noise columns. Full description: [drill-through-config-drawer.txt](../assets/screencaps/drill-through-config-drawer.txt).*

---

## What comes back when you click a cell

A drill-through call returns a structured response the frontend renders as a table:

- **`columns`** — the ordered list of column names. The frontend uses data types inferred from the values to right-align numerics and parse dates.
- **`rows`** — each row is a dictionary keyed by column name. Values come back typed (numbers as numbers, not strings) so the browser does not re-parse them.
- **`page`** — three opaque pagination fields: `cursor` (where the current page starts), `next_cursor` (what to send for the next page), `has_more` (is there another page).
- **`drill_mode`** — either `"hierarchy"` (the result is one level of a dimension hierarchy, and the user can drill deeper) or `"leaf"` (the result is fact-table detail rows with no further drill-down available). A request with `detail_rows: true` always returns `"leaf"`: it asks for the rows behind the cell and steps no hierarchy down. A request with `hierarchy_id` returns `"hierarchy"`: the next level of that hierarchy under the cell. A double-click on a number in an Excel PivotTable sends one or the other: `hierarchy_id` when exactly one hierarchy on the cell has a level below the cell's member, `detail_rows: true` otherwise (lowest level, plain fields, Grand Total, or two or more hierarchies that could be stepped down; no hierarchy is picked by name or position).
- **`drill_dimension`** — when `drill_mode` is `"hierarchy"`, identifies the dimension being drilled (its `id`, `name`, and `display_name`). Null for leaf-mode drills.
- **`hierarchy_path`** — a list of entries recording the levels already traversed to reach the current drill position. Each entry carries a `level_name`, `dimension_name`, and the `value` at that level. Empty on a fresh leaf drill.
- **`drillable_hierarchies`** — a list of hierarchies the user can drill into next from the current position. Each entry carries `hierarchy_id`, `hierarchy_name`, `current_level_name`, and `next_level_name`. The frontend uses this to render "drill into..." options on the result.
- **`fact_table`** — the physical name of the fact table, visible to model authors. Consumers receive `null`.
- **`route_type`** — the execution route that served this drill (for example `"source"` or `"aggregate"`), displayed in the Route badge. The response also includes the route reason, freshness when known and a truncation flag.
- **`execution_ms`** — wall-clock milliseconds the drill query took to execute.
- **`bytes_processed`** — bytes scanned by the source engine (where the connector reports it; zero otherwise).
- **`rows_returned`** — total row count in this page of the result.

Rows are ordered by every projected column on each call — the detail columns first, then the measure value. A **strict total order is required for a server continuation**. Every component of the fact table's primary key must already be included in the visible detail columns as a dimension. Pagination never adds a column that the modeller removed. A partial composite key is not unique. When any component is missing and the result exceeds one page, the endpoint returns the first page with `has_more` true and no `next_cursor`, instead of risking repeated or skipped rows on later pages. Detail columns of any type the source can sort take part in the order key, including times, timestamps, identifiers and binary values. A value that the continuation token cannot carry exactly, such as an interval, is treated the same way: the first page comes back with `has_more` true and no `next_cursor`.

Filter values are never spliced into the SQL as raw text. Each value is turned into a typed SQL literal by the query compiler (numbers as numbers, strings as quoted-and-escaped strings, nulls as `IS NULL`), and the whole statement is then re-parsed, bound to the semantic model, and security-checked before it reaches the database. A fact table with a column named `"; DROP TABLE orders; --` is handled as an ordinary identifier — the crafted text never escapes its quotes.

![The Measure Query panel opened from the model canvas, with controls for the measure, rows, columns, execution mode, and filters.](../assets/screencaps/drill-through-drawer.png)

*Figure 2 — Where drill-through starts. Build and run a measure query in this panel; after the result grid appears, select a measure cell to show its detail rows inline below the grid. Full description: [drill-through-drawer.txt](../assets/screencaps/drill-through-drawer.txt).*

For a plain measure, clicking a cell now renders the drill-through result **inline, directly below the pivot grid** in the same result panel, rather than sliding a separate side panel in from the right. Use the close (X) control in the panel header to dismiss it. (Calculated measures still open the decomposed drawer described below, because they stack one mini-panel per referenced base measure.)

---

## Calling the endpoint directly

The inline result panel is the common path, but drill-through is also a stable REST endpoint so a notebook, a Slack bot, or an MCP agent can call it without a UI.

```
POST /api/v1/measures/{measure_id}/drill-through
{
  "filters": [
    { "column": "country", "op": "eq", "value": "DE" }
  ],
  "grouping_levels": [
    { "column": "quarter", "op": "eq", "value": "2024-Q2" }
  ],
  "cursor": null,
  "limit": 500
}
```

`filters` and `grouping_levels` both become `WHERE` predicates. The distinction is semantic:

- **`grouping_levels`** carries the coordinates of the cell you clicked — the dimension values that identify the pivot position. In a pivot with `region` on rows and `quarter` on columns, a click on the EMEA / Q2 cell posts `grouping_levels: [{region: "EMEA"}, {quarter: "2024-Q2"}]`.
- **`filters`** carries any additional global constraints the caller wants to impose on top — for example, a slicer that is set to "only completed orders".

Keeping these separate in the payload (rather than collapsing both into one filter list) matters because the Query Router can validate grouping levels against the model's dimensions before executing — a drill with `grouping_levels: [{not_a_real_dimension: "x"}]` fails with a structured error instead of reaching the database.

**Supported operators** for both: `eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `like`, `ilike`, `in`, `between`, `is_null`, `is_not_null`. Each is compiled to the matching SQL predicate — an unrecognised operator is rejected with `DrillThroughUnsupportedOperator`, and a wrong operand shape (an `in` without a list, a `between` without two bounds) with `DrillThroughBadOperand`. Operators are never silently downgraded to equality. `in` takes a list value; `between` takes a `[low, high]` pair; `is_null` / `is_not_null` take no value.

---

## Pagination

Drill-through uses a signed cursor bound to the tenant, project, deployed version, data and deployment epochs, measure, coordinates, filters, session variables, page size, route, persona and security principal. Keep these settings unchanged between pages. A changed scope requires a restart. If a value cannot be encoded exactly or the signed key exceeds 16,384 characters, the service returns the rows without a next cursor.

Use it like this:

1. First call: `cursor: null, limit: 500`. The response comes back with `next_cursor: "<opaque-string>"` and `has_more: true`.
2. Second call: pass the `next_cursor` from the previous response back as `cursor`.
3. Continue while a next cursor is available. A complete result ends with `next_cursor: null` and `has_more: false`.

The cursor is opaque by design. Do not parse or edit it. Reuse it only with the same request and security context.

The service defaults to 1,000 rows and accepts up to 10,000 per request. The model can impose a smaller limit. Even a limit of one allows a single row per page. The service checks for another row separately. When a page has more rows but no next cursor, **Next** in the web panel reads a larger first page and pages through it locally. If more rows remain beyond that window, narrow the filters or ask the modeller to include the full primary key in the detail columns. The panel shows the route reason and available freshness information, identifies cached results and warns when results are incomplete. If the model version or your access changes, refresh the original result before drilling again. Excel retains the executed persona, dimension filters and row grouping, including filters on fields outside the table. A table becomes undrillable while a refresh replaces its rows and becomes drillable again when the refresh completes. If Excel cannot verify the original deployment, access, filters or row grouping, refresh the table, or run the query again with supported dimension filters and insert a new table.

---

## Exporting the rows behind a cell

Choose **Show detail rows** at any hierarchy level in the web panel, or **Detail rows** in the Excel add-in. **Export current page to CSV** saves the visible columns on that page. **Export all detail rows to CSV** and Excel’s **Insert all detail rows** start from the first row behind the selected cell and follow each available continuation. They include all detail columns available to your persona. If the service cannot return all rows, the action stops with a message. Excel marks partial results when you copy or insert only the loaded rows. The pivot grid export contains the summarised grid.

**Drilling straight to the live source.** With **Force Live** switched on, the drill-through itself reads from the source as well, not just the pivot above it (the drill request is sent with the route forced to `source`). That lets you click into a cell and see the live source rows behind it directly — the fastest way to confirm whether an aggregate is stale, because you are comparing the accelerated number against the source detail in one step.

---

## Drill-through on calculated measures

Calculated measures have no single source column, so a straightforward drill-through query would not know which fact table to scan. Clicking a calculated-measure cell opens a **decomposed drill drawer** that handles this by running one drill-through per referenced base measure and stacking the mini-panels.

The drawer shows:

1. A read-only **calculated-value card** at the top with the cell's value and the raw expression, so you can always see what you are drilling into.
2. One **mini drill-panel per referenced base measure**. Each panel is a self-contained drill-through surface with its own 50-row pagination — so you can walk the numerator rows and the denominator rows independently without one disturbing the other.

This trades "one table of rows" for "one table per base measure". In exchange, analysts can answer the follow-up question that otherwise requires running two separate queries: "what are the rows behind the numerator, and what are the rows behind the denominator, for exactly this cell?"

![The decomposed drill drawer for a calculated measure, showing the calculated value on top and two stacked mini drill-panels — one per referenced base measure.](../assets/screencaps/drill-through-calc-decomposed.png)

*Figure 3 — A calculated measure's decomposed drill drawer. The numerator and denominator panels paginate independently. Full description: [drill-through-calc-decomposed.txt](../assets/screencaps/drill-through-calc-decomposed.txt).*

---

## When drill-through is not available

Drill-through is deliberately **not** offered for:

- **Composite or multi-fact measures** — A measure that combines rows from two fact tables has no single fact table to drill into.
- **The detail rows of a time variant** (prior year, year to date and the other time comparisons). A time comparison is calculated from the periods of its base measure; no source row holds a prior-year value, so there are no rows to list for it. The request is answered with a message that names the base measure. To see the rows behind a prior-year figure, ask for the detail rows of the base measure for the period the figure was read from (for the prior year of 2026, the base measure's rows of 2025). Opening the next level of a hierarchy from a time-variant cell works as for any measure.

Drill-through has **no connector-specific restriction**. It runs through the same rewrite-and-execute path as every other query — the SQL is transpiled to the connector's dialect and executed through the source gateway — so any source your model can query, it can drill. There is no gate that switches drill-through off for particular sources.

Calculated measures are handled differently — clicking one opens the decomposed drawer (below) rather than erroring. For the composite / multi-fact case the inline panel opens with a structured error whose payload carries a stable `error_code` so an integration can branch on the code rather than parsing the message string. See the error-code reference below for the actual codes the endpoint returns.

---

## Worked example — trace a suspicious revenue number

**Context.** A dashboard shows EMEA Q2 revenue at €4.8M. Finance thinks it should be closer to €5.2M. The analyst wants to find the missing ~€400K without waiting for IT.

**Steps.**

1. Open the [Measure Query Panel](measure-query-panel.md). Pick `Revenue` as the measure, `region` on rows, `quarter` on columns. Click **Run**.
2. Click the cell at row `EMEA`, column `2024-Q2`. The drill-through panel opens inline below the grid with the 312 order lines that contributed.
3. Click the Route badge tooltip. It says `aggregate · rev_by_region_quarter`. So the dashboard reads the aggregate, and the drill-through reads from the source — if they disagree, one of the two is stale.
4. Scan the drilled rows (page through them, or use **Export current page to CSV** and inspect in a spreadsheet). The latest `order_date` present is 2024-03-31 — orders from the final weeks of Q2 (2024-06-28, 29, 30) never appear. The drill panel returns rows in a fixed deterministic order and has no column-sort control, so you read them as returned rather than re-sorting in place.
5. Run the same query with **Force Live** on (see [Live vs Aggregate](../querying/live-vs-aggregate.md)). The number reads €5.2M — the aggregate is behind. Now the conversation is "refresh the aggregate" rather than "investigate a data bug".

Drill-through did not fix the problem. It made the problem visible in under a minute.

---

See [Known limitations: Drill-through](../concepts/known-limitations.md#drill-through) for the current constraints.

### Error-code reference

Errors carry stable codes. Integrations should branch on the code, not the human-readable message.

| Code | Meaning |
|---|---|
| `MEASURE_NOT_FOUND` | The measure id does not exist (or is out of scope for the caller). HTTP 404. |
| `OBJECT_NOT_AVAILABLE` | The measure or hierarchy is not in the caller's persona or chosen fact group. HTTP 403. The message does not name the object. |
| `INVALID_HIERARCHY_ID` | `hierarchy_id` is not a valid id. HTTP 400. |
| `drill_execution_failed` | The detail query failed for a reason outside the request. HTTP 502. The cause is in the query-router log, not in the reply. |
| `MODEL_NOT_FOUND` | The measure's model could not be resolved. |
| `INVALID_CURSOR` | The cursor is malformed, unsigned, or its signature does not verify. Restart from `cursor: null`. |
| `STALE_CURSOR` | The cursor belongs to a different request, security scope, deploy epoch, or data epoch. The endpoint returns HTTP 409; restart from `cursor: null`. |
| `DrillThroughUnsupportedOperator` | A filter / grouping-level `op` is not one of the supported operators. |
| `DrillThroughBadOperand` | An operator received the wrong operand shape (e.g. `in` without a list). |
| `DRILL_MEASURE_NOT_DEPLOYED` | The measure exists but is not in the deployed model version. Deploy the model, then drill. |
| `DRILL_JOIN_PATH_REQUIRED` | The measure's drill-through set has a source-table override with no saved join path. The modeller must pick and save a join path first (see [Curate drill-through](curate-drill-through.md)). |
| `DRILL_TIME_COMPARISON_HAS_NO_ROWS` | Detail rows were asked for a time variant. It has no rows of its own; ask for the detail rows of its base measure. HTTP 400. |
| `DRILL_DETAIL_COLUMN_NOT_PROJECTABLE` | A curated detail column has no dimension over it, so it cannot be projected through the semantic layer. Create a dimension over the column, or drop it from the drill-through set. When a detail column has several dimensions over it, the column is listed under the first one the caller's persona contains. |

The last four are raised at drill time because they depend on the deployed model state and the measure's curation. Curation-side validation (the modeller's PATCH endpoint) returns the additional `DRILL_*` codes documented in [Curate drill-through](curate-drill-through.md).

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Cell click returns a binding error naming an unknown column | A grouping-level column is not a dimension the deployed model exposes | Re-run the pivot after deploying the model, or curate the detail columns to include a dimension over that column |
| Drill rows don't add up to the clicked cell | A slicer was active on the pivot but an integration posted no `filters` | Pass the active slicer predicates in `filters`; the SPA does this automatically |
| Drill panel shows zero rows on a non-zero cell | The cell was served from an aggregate that rolls up a now-deleted source row; live re-run returns zero | Refresh the aggregate, or use Force Live to confirm source state |
| Drilling on a calculated measure shows only one mini-panel | The calculated expression references only one base measure | Expected — decomposition produces one panel per *distinct* referenced base measure |
| Drill returns a `DRILL_MEASURE_NOT_DEPLOYED` error | The measure was added or changed after the last deploy | Deploy the model, then drill |

---

## Related

- [Curate drill-through](curate-drill-through.md) — the modeller-side curation workflow
- [Measure Query Panel](measure-query-panel.md)
- [Calculated Measures](calculated-measures.md)
- [Live vs Aggregate](../querying/live-vs-aggregate.md)

---

← [Questions Across Fact Groups](../querying/questions-across-fact-groups.md) | [Home](../index.md) | [Curate drill-through →](curate-drill-through.md)
