---
title: "Measure Query Panel"
audience: modeller
area: modelling
updated: 2026-12-11
---

## Why this panel exists

A semantic layer lives or dies by the moment a modeller defines a new measure and checks whether it agrees with the business's mental model. Without a sanity-check surface inside the product, that check happens in Excel, in a notebook, or worse — in a dashboard a week later when the VP asks why the number is wrong.

The **Measure Query Panel** is Tessallite's answer to that moment. It is a minimal, opinionated pivot grid embedded directly inside Model Builder. One or more measures, up to two dimension axes, totals, a Route badge, and click-to-drill. It is not meant to replace a full BI canvas — it is meant to let a modeller answer "does this measure do what I think it does?" without leaving the app.

The panel grew into a small working pivot: **multiple measures in one view**, **the same measure under several aggregate functions** (SUM, AVG, MAX side by side), a built-in **Record Count** column, **multi-row and multi-column dimension nesting**, **subtotals and grand totals with distinct shading**, **header-click sort**, **time-variant measures** (YTD, PY, YoY created via the Measures panel and queryable here like any other measure), **slicers**, **inline format editing**, **Excel/CSV/JSON export**, **saveable and shareable views**, and a **Route badge** that tells you which engine served the query. All of these are scoped so the panel remains a sanity-check tool, not a dashboard-builder.

The setup area is a **single line of selectors** — Add Measure, Add Row, Add Column — with the chosen items listed as plain-text rows underneath. After a successful Run the setup collapses to a one-line summary, leaving the result grid the full height of the panel; an **Edit** control reopens it.

This page walks through what the panel can and cannot do, how the selectors combine, why the Route badge matters, and a worked example from measure definition to drill-down.

![The Measure Query Panel with one measure, two row-dimensions, one column-dimension, subtotals, a Route badge reading "aggregate", and the slicer bar.](../assets/screencaps/measure-query-panel-overview.png)

*Figure 1 — The full panel. Everything the modeller needs to sanity-check a measure sits in one frame. Full description: [measure-query-panel-overview.txt](../assets/screencaps/measure-query-panel-overview.txt).*

---

## Before you start

- The model must have at least one deployed measure. Calculated measures are welcome — the panel handles drill-through for them specially (see below).
- At least one dimension is typical but not required — a "just the measure" query collapses to a single-cell result, which is a useful sanity check for "does the measure return anything at all?".
- A time variant needs a valid base measure with its **Default date dimension** configured. Period-boundary variants such as year to date and quarter to date also need a time hierarchy built on that date with a level of the period unit they need. A calendar table is not required: for standard, fiscal, ISO Week and Thai Buddhist calendars the hierarchy can be generated from the date column. Previous-member and rolling-window variant definitions do not have that same universal hierarchy prerequisite, although their aggregation and report-grain requirements still apply. See [Configure Time Variants](configure-time-variants.md) for the prerequisite table.

---

## Working selection, saved filters and drill

Persona and Fact group are paired with the [canvas working selection](model-canvas-tour.md#working-persona-and-fact-group). Available measures, row/column dimensions and hierarchy choices come from the existing server owner. Excluded saved selections remain visible with a reason; they are not silently removed from the question.

If a composite measure needs a persona or fact group for another model, choose it in that model's selector. A composite measure appears once it can run under your selections.

The pivot uses the deployed field names, translated labels, and default aggregations. Save and deploy model edits to make them available in the pivot.

Run, Save, slicer member search, hierarchy navigation, subtotal queries and drill-through use the same current context. An old result cannot supply drill or query-producing export actions after a scope change. When you switch panels within Model Builder and return, the pivot keeps your slicers and execution mode. If you edit the measures, axes, slicers or execution mode, click **Run** to refresh the detail rows and totals together.

Catalogue visibility and an explicit saved filter are different. A field outside the current catalogue is not added to discovery or field pickers. An explicitly hidden field is refused in a filter too, for every persona except the built-in Technical persona. For any other field, a previously saved WHERE filter may remain usable only when the existing persona/group-bound owner approves that explicit field; CLS, persona or group refusal blocks Run and Save. Its caption does not confer availability.

For a saved filter on a field you can filter but cannot list, type the new value and press **Enter**.

---

## The three-selector shape

The panel has three primary selectors and two toggles. This shape is intentional: every BI tool in the world overloads the "row / column / filter" choice with nine other decisions, and every business user spends the first five minutes with a new tool trying to work out what they are being asked. Tessallite's panel keeps the choice to the irreducible three.

| Selector | What it does | Can be empty? |
|---|---|---|
| **Add Measure** | Adds a measure column. Add the same measure more than once to compare aggregate functions; add the built-in **Record Count** for a row tally. Plain or calculated; standard or a time variant. | No — a pivot without a measure is a dimension list, not a pivot. |
| **Add Row** | One or more dimensions that appear as rows. Multiple dimensions nest top-down — outermost first. | Yes — the grid collapses to a single row. |
| **Add Column** | One or more dimensions that appear as columns. Multiple dimensions nest left-to-right. | Yes — the grid collapses to a single column. |

Each selection appears as a **plain-text row** beneath the selector line — no chips or coloured badges. A measure row carries its own aggregate-function dropdown, a format button, up/down reorder buttons, and a remove button. A dimension row carries left/right reorder buttons and a remove button.

Plus two toggles:

- **Subtotals / grand totals** — show roll-up rows and columns. Off by default to keep the grid easy to scan for the sanity-check use case; on for anything headed toward a report.
- **Force Live** — bypass aggregate and pocket matchers and run against the source. Covered in [Live vs Aggregate](../querying/live-vs-aggregate.md).

If both row and column selectors are empty, the grid renders one cell per measure with each measure's overall value. This is the fastest way to answer "is this measure even wired up?".

Changing the **Persona**, including a persona selected for a composite measure's other model, clears the previous result and its export controls. Run the query again in the new context. Returning to the panel without changing persona keeps the valid result and its persona selection.

---

## Multi-dimension nesting

Row and column dimensions both accept multiple selections. Nesting reads **outermost first** on rows and **leftmost first** on columns:

```
Row dimensions:    region, quarter
Column dimensions: product_category

          | Furniture | Electronics | Grocery | (grand)
----------+-----------+-------------+---------+--------
EMEA      |           |             |         |
  Q1      |   120 000 |     80 000  |  60 000 | 260 000
  Q2      |   140 000 |     90 000  |  70 000 | 300 000
  total   |   260 000 |    170 000  | 130 000 | 560 000
NA        |
  Q1      |   220 000 |    160 000  | 110 000 | 490 000
  ...
```

Subtotals appear on the second-and-beyond row levels (one per outer-level value). Grand totals are always the last row and last column. The header depth scales with the number of nested dimensions.

**Why outermost-first and not some other order.** Reading top-down matches the way finance tables are taught at school and read by stakeholders. The alternative (innermost-first) is mathematically identical but reads "by quarter, within region" where stakeholders expect "by region, then by quarter". Tessallite picks the convention that matches the reader, not the query planner.

**Empty values.** A dimension value that is missing (SQL NULL) shows as *(null)* in italics, and an empty text value shows as *(empty)* in italics. A real text value is shown as written, in normal type, even when it reads "(null)". Each is its own row or column with its own numbers, and drilling into it returns only its rows. Missing values sort after every other value.

---

## Multiple measures and aggregate functions

A view can show more than one measure column. Each click of **Add Measure** appends a new column; the columns appear left to right in the order you add them, and the up/down reorder buttons on each measure row change that order.

New measure columns use **As defined**. The pivot and hierarchy drill use the calculation set by the modeller, including closing balances and percentiles. Choose a function from the dropdown to override that calculation for the column.

An older saved pivot or shareable link may ask you to review its aggregations. Choose **As defined** to use the model's calculation, or keep the saved function for each column. A saved function the dropdown does not offer, such as a percentile, uses **As defined**. Save the view or copy a new link to retain your choices.

A calculated measure whose formula is calculated as written, such as a margin percentage, has one value at each grouping, so its row shows **As defined** in place of the dropdown and a function saved for it in an older view or link is not applied. A calculated measure set to calculate per row, then aggregate keeps the dropdown, because each function summarises its per-row values differently.

If the pivot cannot load the measures it needs, choose **Retry** to try opening it again or **Cancel** to close it. The pivot can run after its measures have loaded and you have confirmed any ambiguous aggregations.

The same measure can appear more than once, each instance with its own aggregate function. Add `Revenue` three times and set the per-row dropdowns to **SUM**, **AVG** and **MAX**, and the grid shows three Revenue columns side by side — the total, the average and the largest — all from one Run. Each column header reads `Revenue (Sum)`, `Revenue (Average)`, `Revenue (Max)` so the function is never ambiguous.

**Totals are aggregate-aware.** The panel computes additive **SUM** and **COUNT** totals from the displayed detail values. For **AVG**, **MIN**, **MAX**, **COUNT DISTINCT**, and other non-composable measures, it requests each total from the query router at the corresponding grouping. For model-defined calculated and composite measures set to **As defined**, the router evaluates the published formula at that grouping. A balance set to **As defined** applies its period rule at every grain, including subtotals and the grand total. The CSV and Excel exports use the same rule. An em-dash (—) marks a grouping for which the router reports that the measure has no defined value. A total shows … while its answer is pending. If its request fails, the cell shows a dash and the panel reports the failure. The **Zero** display option applies to empty cells from completed queries. A time comparison (YTD, prior year, year-on-year) has a value only where each total row covers one period: a Year total of a year-on-year measure is shown, while a total that would mix periods, such as Month without Year, shows the em-dash for that total only.

A total the panel added up from the displayed cells is marked as such: hover it to read **Added up in your browser from the cells shown**. Totals answered by the query router carry no mark. The panel asks only for the totals the grid shows, and for the grand-total column when the rows are sorted by it while grand totals are hidden. Each grouping is one request that answers every measure needing a router total, so a pivot normally needs at most eight total requests whatever the number of measures; with only grand totals shown it needs at most three. The grid and any export in progress share a limit of four simultaneous total requests. Changing which totals are visible updates the grid while the export keeps the layout selected when it started. When the router answers that a measure has no value at a grouping, the panel asks for that grouping again once per measure, still at most four at a time, so that measure shows the em-dash and the others keep their totals. Any other failure, such as an unavailable source, marks that grouping's totals as failed without asking again.

## Record Count

The **Record Count** entry in the Add Measure list adds a `COUNT(*)` column — the number of source rows behind each cell. It behaves like any other measure column: it can be reordered, removed, and it participates in subtotals and grand totals (counts are additive). Record Count is a fast way to confirm a cell is backed by the row volume you expect — a region showing a large revenue but a record count of 1 is usually a data problem, not a sales record. Record Count cells are not drillable (there is no single measure to decompose).

---

## The Route badge

Every executed query shows a Route badge above the grid. The badge names how the answer was served: Aggregate, Pocket, Named query, Combined queries (parts from one or more models), or Source. A cache hit shows Result cache and the original route. A combined answer that reused parts from the result cache says so beside Combined queries. Hover the badge and a tooltip shows the routing reason — which aggregate / pocket matched, or why no match was found.

The Route badge is the single most useful piece of information on the panel when something looks wrong. A cell value that surprises you almost always has one of three origins:

1. **The measure is wrong.** Rare once the measure is saved cleanly — the DSL validator catches most of this.
2. **The aggregate is stale.** Common. The badge reads `aggregate`, the number is the one from when the aggregate last built, and the source has moved since.
3. **The slicer is filtering more than you remember.** Common. The badge does not tell you this directly, but the row / column totals do — if the grand total looks too small, check the slicer chips.

See [Live vs Aggregate](../querying/live-vs-aggregate.md) for a full walkthrough of the three routes and when to Force Live.

---

## Time-variant measures in the pivot

Create time-variant measures such as YTD, prior year, trailing average, and year-over-year growth in the **Measures panel**. After you deploy the model, they appear in the pivot's **Add Measure** dropdown with their variant kind, such as "(ytd)". Select them and run the query to see them as measure columns in the grid.

### Creating a variant

Open the Toolbelt, go to **Measures**, open the base measure you want to derive from, tick the variant(s) you want under **Time variants**, and save. The Measures panel shows each variant kind's eligibility status inline: ineligible kinds are disabled and display the specific reason (for example, "This measure has no associated time hierarchy"), and variants that already exist are disabled with an "already added" label. For parametric variants (`trailing_n` and `moving_avg_n`), a number field lets you set the window size N.

See [Configure Time Variants](configure-time-variants.md) for the full setup walkthrough, prerequisite chain, and troubleshooting table.

### What happens under the hood

Each variant you create becomes a first-class measure row in the catalog, named `<base>_<variant>` (for example `revenue_ytd`). The variant row inherits the base measure's source column, aggregation, format, and data type. At query time, the query router calculates the variant over the periods of the hierarchy level on the report, as the model's rows define them. The published calendar sets the spacing of rolling windows. No data is duplicated in storage.

**A modelling note.** Variants only make sense on additive measures. A "Gross margin % YoY" is a ratio of ratios and almost always misleading — Tessallite will let you compute it, but the variant tooltip shows the raw formula so the analyst can see what they are asking for.

---

## Slicer chips

Slicer chips sit below the Route badge and function as global `WHERE` predicates on the whole grid. Each chip is one predicate — `region in (EMEA, APAC)`, `year = 2024`, `channel != marketplace` — and every chip is AND'd. A click on a chip's body opens an edit popover; a click on the X removes the chip.

Choose **(empty)** to match empty text and **Is Null** to match missing values. A stored value such as `(blank)` has its own choice. The selected members also filter drill-through rows.

For a filter-only field, enter a value manually or click **Use empty text** with **Equals** or **In** to include the empty string. **Clear** removes the selected values.

The design intent is that slicers carry **global context** and the row / column dropdowns carry **what you are slicing by**. Mixing the two is the most common first-week mistake for a business user — they put a single-value dimension on rows, see one row, and wonder why. The slicer bar is always at the bottom so "what's constraining my result" is one glance away.

### Filter types

The slicer supports multiple filter modes depending on the dimension type and selected operator:

| Filter mode | Operators | UI control | Best for |
|---|---|---|---|
| Multi-value | `in` | Autocomplete with type-ahead search | Categorical dimensions (region, product) |
| Single-value comparison | `eq`, `ne`, `gt`, `gte`, `lt`, `lte` | Text field | Numeric or string comparisons |
| Date range | `between`, `eq`, `gt`, `gte`, `lt`, `lte` | Native date picker | Date/timestamp dimensions |
| Null check | `is null`, `is not null` | (no value input) | Finding missing data |

**Date-aware slicers.** When you add a slicer on a date dimension (`is_time_dim = true`), the operator defaults to `between` and the value inputs are date pickers. This is faster than scrolling through thousands of date value chips. On a timestamp dimension a chosen date stands for the whole day: **Equals** 31 January matches every time on that day, **Between** 1 and 31 January runs to the end of 31 January, **Less than or equal** includes the whole of the chosen day, and **Greater than** starts at the beginning of the next day. A value typed with a time of day is compared as written, and each end of a range is read on its own: **Between** `2024-01-01 12:00:00` and `2024-01-31` starts at noon on 1 January and runs to the end of 31 January. **In** is not offered on a date; use **Equals** for one date or **Between** for a range. A saved view that already filters by a list of dates still applies it, each date standing for its whole day, until you choose another operator. Drill-through cannot apply **Not equal** to a day, or a list of days, on a timestamp, so it shows a message instead of rows; use a range such as before or after the day.

**Typed values.** A filter on a numeric dimension sends its value as a number, and a filter on a true/false dimension sends `true` or `false`, so every source compares like with like. On numeric dimensions, 0042 and 42 match the same value. On text dimensions they remain distinct. A value that is not a number on a numeric dimension is sent as text and the source refuses or matches nothing; it is never read as part of the query.

**Type-ahead search.** Multi-value slicers on text dimensions include a search field. Type at least 2 characters and the autocomplete filters the value list after a 300ms debounce. This makes slicing on high-cardinality dimensions (e.g. product SKU, customer name) practical.

**Numeric range filters.** For numeric dimensions, operators like `gt`, `gte`, `lt`, `lte` let you define range filters (e.g. "order_amount > 1000"). Combine two slicers for a range: `order_amount >= 100` AND `order_amount <= 500`.

---

## Inline format editing

Use the format button beside a selected measure and choose a preset. Choose None (raw) to remove the display format. Viewers can change the grid and Excel number format for that column without editing the model. Other columns keep their own formats. The choice lasts for the current panel and working scope. Saved views and shared links omit it. The presets do not support custom suffixes or currency symbols selected from a column.

---

## Header-click sort

Every value-column header carries a sort glyph. When the column is unsorted the glyph is a faint neutral up/down marker; click it once to sort ascending (arrow up), again for descending (arrow down), and a third time to clear. The glyph is always visible, so you can see at a glance which columns are sortable and which way the active sort runs. The grand-total column header is sortable too.

Click a column header to sort the rows already in the grid. Sorting does not run the query again.

Sorting is stable across pagination within the grid view (for large result sets). The Route badge and slicers are unaffected by sort.

Saving the view also saves the active sort. Older views that saved only a caption restore that sort only when the caption identifies one column; a collision between numeric, date or text members clears the sort and shows the existing warning. Reloading identifies the target by measure, aggregation, repeated-measure occurrence, and exact column tuple (or the grand-total column), so the same sort direction is restored even when a measure appears more than once. If that measure or column no longer exists, or the saved-sort version is unsupported, the panel shows a warning and clears the stale sort before the view can be saved again.

## Total and subtotal shading

In Options, set Cell shading to Threshold to compare the first measure with an exact decimal. Values equal to the threshold use the same colour as higher values. Saved views and shared links keep the decimal you entered.

Subtotal rows and columns use a light brand-green tint; grand totals use a deeper tint of the same green. The two shades are distinct from each other and from the header, so when several total levels stack you can tell a region subtotal from the grand total without reading the labels.

---

## Export

The **Export** split-button offers Excel (XLSX), CSV, and JSON. The CSV and Excel exports contain the same grid that is on screen: **every measure column** (not just the first), the **subtotals and grand totals** when those are switched on, the user's **current sort order**, and the active slicers. JSON exports the raw result set as returned by the query router. Excel preserves the per-measure number formats and the total shading; CSV is plain text for spreadsheet or automated workflow use. Totals the panel added up from the displayed cells are named in a heading, and their values stay unchanged numbers: the measure's column heading reads, for example, `Revenue (Sum) [totals added up in browser]`. When a single measure is exported with column members as headings, the total headings carry the note instead, for example `Grand Total [totals added up in browser]`. Totals answered by the query router carry no note. With no row or column dimensions, each measure appears once without a separate total.

Choosing a file format refreshes the query using your current persona and access rules, and updates the displayed answer. Non-additive totals are refreshed at their required grains too. If access was revoked, the query fails, or you change persona while the export is being prepared, no file is created and the previous answer is cleared.

CSV and Excel use the captions you see in the grid, including the labels for missing and empty members. Excel stores numbers, dates and Booleans in native cells when it can preserve them exactly. Missing measures stay blank in both files, even when the grid shows zero or a dash.

Choose CSV with member keys or Excel with member keys to distinguish members with identical captions. These files encode typed members as JSON pairs, for example ["number","1"]. Ordinary text stays readable. Empty text, text beginning with [ and text that spreadsheets could interpret as a formula also use pairs. For example, =North becomes ["string","=North"]. Dates and numbers keep their type and exact spelling even when the query returns them as text. Import CSV member columns as text to retain the keys.

Whole-number dimension keys too large for a browser number (beyond 9007199254740991) keep every digit in the grid, in numeric order, and in every export. Excel stores them as text because its numbers keep 15 digits. The exports with member keys write them as number pairs, for example ["number","9007199254740993"].

---

## Saving and sharing a view

A pivot layout — its measures, dimensions, slicers, totals, and exact sort target and direction — can be saved as a **view** and reloaded later, so you do not have to rebuild a familiar cut every time.

**Link** copies the current layout with its aggregation choices and sort.

A saved view is **personal by default**. Open it and choose **Share** to make it available to teammates whose selected persona can use the measures, axes and slicers together and who have unrestricted row access to the deployed model and every model used by its composite measures. The saved views list refreshes when the working context changes. A modeller can edit or delete shared views they can see. As the owner, you can choose **Make private** at any time.

Use sharing for layouts the whole team relies on — a standard revenue cut, a month-end pivot — and keep experimental layouts private until they are worth promoting.

---

## Drilling down a hierarchy in the grid

When a row dimension is the top of a defined hierarchy (for example `Year` in a Year → Month → Day date hierarchy), the panel lets you walk down that hierarchy without leaving the grid. Drillable row labels show a small ▸ marker, and hovering the label displays a hint naming the hierarchy the drill goes through — for example **"Drill down through application_date_hierarchy"**. This tells you, before you click, that a deeper level exists and which hierarchy it belongs to.

Clicking a drillable row label swaps that row for its child level (Year becomes Month), pins the clicked value as a slicer, and **re-runs the query automatically** so the grid shows the child rows with their real values. A breadcrumb appears above the grid (`All / Year: 2024 / ...`); click any earlier crumb to climb back up. Each step re-runs immediately, so the row labels always reflect the level you are actually viewing.

---

## Drill-through on calculated measures

Clicking a calculated-measure cell opens a **decomposed drill drawer** that fires one drill-through per referenced base measure and stacks the mini-panels — each paginating independently at 50 rows per page. The header also carries an **Expand panel** button (double arrow, next to the close button) that widens the drawer to the full window; click it again to retract. See the [Drill-through](drill-through.md) page for the full description. Ordinary cells and all six subtotal/grand-total cell shapes are clickable for standard and calculated measures. Total drills send only the row and column levels retained by that total, while preserving active slicers and the selected measure's exact aggregation. The two exceptions are **Record Count** and scratchpad-expression columns, which have no single underlying measure to decompose and so are not clickable.

---

## Worked example — sanity-check a new calculated measure

**Context.** A modeller just defined `gross_margin_pct` as a calculated measure. They want to confirm it reads sensibly before inviting finance to the model.

**Steps.**

1. Open **Model Builder** → **Measure Query** in the Toolbelt.
2. Pick `Gross margin %` as the measure. Leave row and column dimensions empty.
3. Click **Run**. Expected result: a single cell with an overall percentage value. If it is `NULL`, the denominator is zero at the global grain — usually a sign that the base measure `net_sales` has no data, not that the calculated expression is broken.
4. Add `region` as a row dimension. Click **Run**. Expected result: one percent per region, values in the 20-40% band for a typical retail model. If one region reads 300%, the calculated expression is probably in the wrong mode — switch to `expression_as_written` (see [Calculated Measures](calculated-measures.md)).
5. Add `quarter` as a column dimension. Click **Run**. The grid now reads regions × quarters.
6. Enable subtotals. Confirm subtotals make financial sense — each region's "total" column should read as the overall margin for that region, not a sum of percentages.
7. Click any cell to open the decomposed drill drawer. Confirm the numerator and denominator rows match what you expect.
8. If the number is surprising, click the Route badge. If it reads `aggregate`, turn **Force Live** on, re-run, and compare. A matching number confirms the aggregate is fresh; a different number says refresh the aggregate.

The whole loop takes under two minutes. The measure is then safe to expose to a BI tool.

---

See [Known limitations: Measure Query Panel](../concepts/known-limitations.md#measure-query-panel) for the current constraints.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| "Run" button greyed out | No measure selected | Pick a measure; dimensions alone are not a query |
| Grid empty after Run | Slicer chips exclude every row | Check the chip row below the Route badge; remove the offending chip |
| Cell values look right but totals look wrong | Subtotals off while dimension nesting on | Enable the subtotals toggle |
| All variant kinds disabled in the Measures panel | The base measure is invalid or has no **Default date dimension** | Check that the base measure is valid and has a Default date dimension configured. Read the reason text next to each disabled kind. See [Configure Time Variants](configure-time-variants.md) for the full prerequisite chain. |
| Period-boundary variants disabled in the Measures panel | No time hierarchy on the measure's default date has a level of the unit the variant needs (a year level for `ytd`, a quarter level for `qtd`) | Edit the hierarchy in the Hierarchies panel and set the **time unit** on its levels. See [Configure Time Variants](configure-time-variants.md). |
| Cell click on calculated measure errors | Very old frontend cache | Refresh the page to load the latest drill drawer |
| "The result has more than … cells" | The pivot limits rows requested and cells displayed to the system cell limit (50,000 by default) | Remove a row or column dimension, or add a slicer |
| Two rows both read "(null)" | One is a missing value (italic *(null)*), the other is a real text value "(null)" | Nothing to fix: they are different members with separate numbers |
| Row labels read "(null)" after drilling into a hierarchy | Old frontend cache (pre-fix the grid did not re-run after an in-grid drill) | Hard-refresh; the grid now re-runs the query automatically on each drill step |

---

## Related

- [Calculated Measures](calculated-measures.md)
- [Drill-through](drill-through.md)
- [Live vs Aggregate](../querying/live-vs-aggregate.md)
- [Configure Time Variants](configure-time-variants.md)
- [Configure Calendar Table](configure-calendar-table.md)

---

← [Multi-Calendar Best Practices](multi-calendar-best-practices.md) | [Home](../index.md) | [Pivot Conditional Formatting →](pivot-conditional-formatting.md)
