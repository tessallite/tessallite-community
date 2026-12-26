---
title: "Excel PivotTable Features"
audience: analyst
area: Integrations
updated: 2026-10-31
---

## What this covers

Once Excel is connected to Tessallite over XMLA, the PivotTable behaves like any Analysis Services cube. This page covers the advanced PivotTable features Tessallite supports — value and label filters, Show Values As, timelines, calculated fields, drill-through, and `GETPIVOTDATA` — and how each maps onto the semantic model. To connect in the first place, see [Connect Excel via XMLA](../getting-started/connect-excel.md).

**Why this matters.** Every one of these features is evaluated *in the source database against the published model*, not in your workbook. That is the whole point of connecting Excel to Tessallite rather than pasting an extract: a "Top 10 customers" filter or a "% of grand total" calculation runs over the full data set the model can see, respects row security and your persona, and stays correct when someone refreshes the workbook tomorrow. The sections below first walk one example end to end, then describe each feature as a reference.

If Excel reports a source error while adding a field, resolve the reported
source problem, retry adding the field, and choose **Data → Refresh All** in
the same workbook.

---

## A worked example: top products by margin, this year

Imagine you are a category manager and you want the ten products contributing the most gross margin so far this year, each shown as a share of the whole category. Here is the whole journey, and what Tessallite does underneath at each step.

1. **Build the base layout.** Drag the `Product` dimension to Rows and the `Gross Margin` measure to Values. Excel shows every product and its margin. Underneath, Tessallite issues a `SELECT product, SUM(gross_margin) ... GROUP BY product` against the source — no data leaves the database except the grouped result.
2. **Keep only this year.** Insert a **Timeline**, choose the `Order Date` date field, and drag it to cover the current year. The PivotTable narrows instantly. Tessallite turns the timeline range into a date filter (`WHERE order_date >= ...`) on the same query, so the margin numbers are recomputed in the database, not trimmed in the sheet.
3. **Keep only the top ten.** Open **Value Filters → Top 10** on the Product field, by `Gross Margin`. Tessallite translates this to `ORDER BY SUM(gross_margin) DESC LIMIT 10`. Crucially, the ranking is decided over *all* products in the database first, then the top ten are returned — so you get the genuine leaders, not the top ten of whatever happened to be on screen.
4. **Show each as a share.** Right-click the value column → **Show Values As → % of Grand Total**. Each product now reads as a percentage. Because this is computed server-side as a calculated member, the percentages reconcile exactly with the subtotal and grand total rows, even after the Top 10 filter.
5. **Check the detail behind a number.** Double-click the leading product's cell to **drill through**. Tessallite returns rows on a new sheet (or the next hierarchy level), limited to the curated drill-through columns and your persona and row security. Excel can omit the Timeline range when requesting details for a Year cell, so those details may cover more dates than the clicked cell. Read the Timeline limitation under **Drill-through to detail** below before reconciling them.

The result is a live, governed report: refresh it next week and every step re-runs against current data, with the same security and the same definitions everyone else uses.

**Good habits this example shows.** Filter to the period *first* so later steps work on less data; prefer a server-side **Value Filter** over manually deleting rows (deleting rows breaks subtotals and is not refreshable); and reach for **drill-through** rather than rebuilding a detail query by hand, so the model governs the requested details. Check the Timeline limitation before reconciling them to a filtered cell.

**A common trap.** "Show Values As" and Excel **Calculated Fields** are presentation conveniences layered on the query result. They cannot invent a number the model does not expose — if you need a brand-new business metric (say a blended margin across two fact tables), define it as a **measure** in the model so it is governed, reusable, and available to every tool, not just this workbook.

---

## Show Values As

Right-click a value and choose **Show Values As** to display a measure as a percentage, running total, rank, or difference instead of the raw number. Tessallite supports % of Grand Total, % of Parent Row/Column, Difference From, % Difference From, Running Total, and Rank (largest or smallest). For percentages of a grand, row, column, or parent total, Tessallite recalculates non-additive measures at the requested total. A margin percentage uses total profit divided by total revenue as its denominator. A period measure can have a blank percentage when the total has no applicable period. A workbook ratio is recalculated from its inputs at the requested total. A workbook calculation that needs a member or peer set unavailable at that total returns a blank percentage. A calculated measure you write is a separate calculation, with the empty-value rules explained below. To see the raw number beside its share, add the same measure to **Values** twice and apply Show Values As to one copy; each copy gets its own column.

---

## Value filters and Top 10

Use **Value Filters** on a row or column field to keep only the members whose measure passes a test — for example *greater than*, *between*, or **Top 10**. Tessallite translates value tests to a `HAVING` clause and Top/Bottom-N to an `ORDER BY` with a `LIMIT`, so the filter runs in the database rather than in the workbook. A Top 10 by **Percent** or by **Sum** ranks the members by the database's values and keeps them until together they reach the percentage of the total or the amount; **Sort by value** orders the members by the same values. Private grouped views have a separate Top/Bottom-N refusal, described below.

**What happens to empty values.** Sometimes a row has no number at all, for example "sales last year" for the very first year you have data. Tessallite counts an empty value as zero when it ranks, just like Microsoft Analysis Services. So in a **Top 10** of sales, the empty rows come after every row that sold something, and your top ten are the rows that really have the biggest numbers. If some rows are negative (for example a loss), an empty row sits between the positive rows and the negative rows, exactly where zero would be.

---

## Grouping items

### What grouping is

Grouping puts several items of a field under one new heading. Say your PivotTable lists six countries: AE, DE, EG, FR, GB and US. You want to see Germany and France as one block, because one sales team looks after both. You select DE and FR and choose **Group**. Excel now shows a heading called **Group1** with DE and FR inside it, and the numbers for Group1 cover both countries together. For a ratio such as margin, the group value uses the combined profit and revenue of those countries.

The group belongs to your PivotTable connection. It is not added to the model, and nobody else sees it. Think of it as a sticky note on your own report, not a change to the shared book.

### When to use it, and when not to

Use Excel's grouping for a quick, personal view: to try out a split, to answer a one-off question, or to tidy a long list while you work.

Ask your modeller for a grouping in the model instead when:

- several reports or several people need the same groups;
- the groups must keep their meaning over time, for example sales regions;
- you want to filter, rank or chart by the group in other tools too.

A grouping in the model appears for everyone in the field list, works in every tool, and needs no setup in each workbook.

### How to group items

1. Put the field you want to group on **Rows** or **Columns**, for example `country_code`.
2. Select two or more of its items. Hold **Ctrl** and click each one.
3. Right-click one of the selected items and choose **Group**. You can also use **PivotTable Analyze > Group Selection**.

Excel adds a new field above the original one. It is named after the field with a number at the end, for example `country_code1`. On this new level:

- each group you made is one row, named **Group1**, **Group2** and so on;
- every item you did not put in a group sits together under one row named **Other**.

**Worked example.** On the six countries, group DE and FR. You see two rows at the top level:

| Row | Holds |
|---|---|
| Group1 | DE, FR |
| Other | AE, EG, GB, US |

Click the expand button next to a row to see its countries by name, and collapse it again to see one line. To make a second group, select two items under **Other**, for example AE and EG, and choose **Group** again. They become **Group2**, and **Other** keeps only GB and US.

To give a group a better name, click its cell, type the new name and press **Enter**. The name **Other** is reserved for the items outside every group, so a group cannot be called Other.

To show a total row for each group, select a cell of the new field (for example `country_code1`), open **Field Settings** and choose **Automatic** under Subtotals.

### How the numbers are worked out

Tessallite does not add up the numbers Excel already shows. It works out each group again from the source rows of all the items in it, with your model and your access rules applied.

This matters for any measure that cannot simply be added:

- **Counts of distinct things.** One customer who buys in both Germany and France is counted once in each country. In Group1 that customer is counted once, not twice.
- **Averages.** The average of Group1 is the average of all German and French orders together. It is not the average of the two country averages, which would give a small country as much weight as a large one.

**Other** is worked out the same way, from the source rows of every item it holds.

### How to ungroup

1. Right-click the group row, for example **Group1**.
2. Choose **Ungroup**.

The items of that group return to the field as single items. When you ungroup the last group, the extra field (`country_code1`) disappears and the PivotTable shows the original field with all its items and their own numbers, as before you grouped.

### Saving, closing and reopening

You can save a workbook with groups, close Excel, open the file again and refresh. The groups and their numbers come back. When the workbook reconnects, Excel sends its group definitions to Tessallite again, so the numbers are always worked out fresh from the current data.

Saving does not turn your groups into model groupings. They stay private to the workbook.

### Who can see a group, and how long it lasts

A group lives in your connection to Tessallite. Another connection, whether another workbook, another person or another tool, cannot see it or use it. When Excel closes the connection, or the connection expires after a long idle time, Tessallite forgets the group. The workbook keeps its own copy and sends it again next time, as described above.

### Your current access still applies

Every time Excel asks for the numbers of a group, Tessallite checks the current model, your persona and your row and column permissions. A group cannot keep access to a field that was removed or that you may no longer see. Such a request is refused with a message. It never falls back to an older result.

### Limits

- **Top and bottom filters.** **Top 10** and the other top or bottom value filters are refused on a grouped field. Remove the filter, or apply it to a field that is not grouped.
- **Views per connection.** By default there is no limit on how many grouped views one connection keeps. An administrator can set a limit; the refusal message then names it. Replacing a view does not use another slot.
- **Large fields.** A grouped view reads every item of the field, including the items the PivotTable filters out, so filtering the field first does not help. A field with more items than the supported number is refused; ask for a grouping in the model instead.
- **Complex selections.** The items outside every group are read together as one row. A selection that combines too many grouped items or exceeds the query-work limits is refused. Group fewer items, or ask for a grouping in the model.
- **Dates.** For months, quarters and years, use the calendar hierarchy in the **Time** folder of the field list rather than Excel's date grouping.

### If Excel closes while you group

Excel itself sometimes closes unexpectedly while it creates a group. The fault is inside Excel, not in your data: nothing in the model or the source changes. A half-made group that Excel already sent is forgotten when that connection expires. Open the workbook again and repeat the grouping. If it keeps happening, save your work first, or ask for the grouping to be added to the model.

### Good practice

- Group on a field that is already on **Rows** or **Columns**, and select the items in one go.
- Rename groups straight away, so a saved report reads clearly to the next person.
- Check the total row of a group against a known figure the first time you use a new grouping.
- Move a grouping you use every week into the model. It is then shared, documented and works in every tool.

---

## Label filters

**Label Filters** (begins with, contains, ends with, and their negations) filter members by their caption. Tessallite maps these to SQL `LIKE` / `NOT LIKE` patterns with the wildcards escaped, so a search for a literal percent sign matches that character rather than everything.

One condition per field is supported — which is what Excel's Label Filter dialog offers. To narrow further, apply a label filter to a second field, or combine a label filter with a value filter. If a workbook or a hand-written query ever sends two label conditions joined by *and* / *or* inside a single filter, Tessallite refuses the query with a clear message rather than guessing which rows you meant; a query that would return the wrong number of rows is never run silently.

---

## Timeline slicers

Insert a **Timeline** to filter the PivotTable to a date range with a drag handle. Excel lists the date and timestamp fields of the **Time** group; pick the one to filter by. Tessallite exposes these fields as dates, so Excel offers Year, Quarter, Month, and Day granularities, and translates the selected range into a date filter on the query. The range also limits any calendar hierarchy placed on the report. Combine a timeline with ordinary slicers to filter by date and by another dimension at the same time.

**Which fields a Timeline can use.** A Timeline works on a single date field, such as `business_date`. The Year - Quarter - Month hierarchies in the same group are for Rows, Columns and Filters; Excel does not accept them as the source of a Timeline. A Timeline on a timestamp field works too; Tessallite reads only the first and the last timestamp to place it.

**How it combines with other selections.** The Timeline range and a selection made elsewhere (a report filter, or ticked members on Rows) both apply to the PivotTable. Excel can leave that range out when you use Show Details; see [Excel limitation: Show Details can ignore your filter](#excel-limitation-show-details-can-ignore-your-filter).

## Slicers

Insert a **Slicer** on any field, including a level of a hierarchy or a date field. A slicer shows one tile per member of the field. A selection in the slicer becomes a filter on the query, like a report filter.

**Tiles with and without data.** Excel greys a tile whose member has no data for the measures in **Values** under the other selections on the report. For example, with a report filter on one city, a Country slicer keeps only that city's country in full colour and greys the rest. A greyed tile can still be clicked; the PivotTable is then empty for it. Tessallite works this out from the measures you placed in Values and from nothing else. With no measure in Values, a tile has data when its member exists in the model under the other selections; no measure is chosen for you.

**Several slicers.** Each slicer takes the selections of the others into account, so the tiles of a second slicer show data only for members that exist under the first slicer's selection.

## Reopening a filter that already has a selection

When you reopen a filter list in which members are already ticked, Excel shows the whole list again with your ticks in place, opened down to the ticked members. You can expand any other member and tick or untick it. For a hierarchy the ticks may sit at different levels, for example the whole of one year and a single month of another.

---

## Calculated fields

On a Tessallite connection you create a calculation of your own with **PivotTable Analyze > OLAP Tools > MDX Calculated Measure**: give it a name and a formula over existing measures, for example `[Measures].[margin] / [Measures].[revenue]`. The new measure appears in the field list and can be placed in Values like any other. Excel defines it for the current connection session; Tessallite evaluates it on the values the query returns and preserves number formatting. The calculated measure is stored in your workbook, not in the published model, and Excel defines it again each time the workbook connects. If Excel signs in again on the same session after your sign-in expires, Tessallite keeps the session’s calculated measures and groupings. One connection holds up to 200 calculated members unless your administrator sets another limit (**Calculated members per connection**); beyond it Excel reports that the connection has reached its limit, and you remove a calculated member before creating another.

A formula may combine measures and numbers with `+ - * /`, `IIF`, `IsEmpty`, `Round`, `Abs` and `CoalesceEmpty`. The result may also be a text: a quoted text as the whole formula, or as a result of `IIF`, for example `IIF([Measures].[Returns] > 0, "has returns", "none")`; the cell shows the text. A text cannot take part in `+ - * /`. A formula Tessallite cannot evaluate is reported as an error when the PivotTable uses it; it never shows as a blank column.

### Mathematical calculated fields

Use mathematical functions when you need a root, a power, a logarithm or a
trigonometric value. The calculation uses the completed measure value for the
cell, with your model and access rules applied. It does not apply the function
to each source row and then add the results.

| Purpose | MDX formula | Example result |
|---|---|---|
| Take a square root | `Sqr([Measures].[Sales])` | Sales of `25` give `5`. |
| Round a square root | `Round(Sqr([Measures].[Sales]), 0)` | Sales of `6.25` give a root of `2.5`, rounded to `2`; Sales of `12.25` give `3.5`, rounded to `4`. |
| Replace an empty result | `CoalesceEmpty(Sqr([Measures].[Sales]), 0)` | Empty Sales give `0`; a real zero stays `0`. |
| Leave negative inputs blank | `IIF([Measures].[Sales] >= 0, Sqr([Measures].[Sales]), NULL)` | Sales of `9` give `3`; Sales of `-4` give a blank cell instead of an invalid square root. |
| Use an angle in radians | `Sin(Pi() / 6)` | An angle of one sixth of pi radians gives approximately `0.5`. |

**Read totals correctly.** If two groups have Sales of `9` and `16`, their
square roots are `3` and `4`. The grand total is the square root of total Sales:
`sqrt(9 + 16) = 5`, not `3 + 4 = 7`. Custom groups follow the same rule. A
closing-balance measure is completed using its own date rule before a function
is applied.

**Understand midpoint rounding.** Native MDX `Round` rounds an exact midpoint
to the nearest even last digit. It differs from PostgreSQL decimal rounding in
a model expression. See [Microsoft's Round reference](https://learn.microsoft.com/en-us/office/vba/language/reference/user-interface-help/round-function).
Precision `2` or `+2` means two decimal places; `0` or `-0` means whole numbers.
For example, `Round(Sqr([Measures].[Sales]), +2)` gives `1.41` for Sales of `2`.
Use a [model calculation](../modelling/calculated-measures.md) when you want a
shared definition for Excel, JDBC and the assistant.

**Check inputs and units.** Square roots need non-negative inputs and logarithms
need positive inputs. Trigonometric functions such as `Sin` use radians. A
function must be available on the source, or have an exact translation;
unsupported functions and invalid inputs return an error rather than an
approximate answer.

### Empty values in calculated fields

**Why this matters.** A cell is empty when the model has no value for that combination, for example a month with no returns. Empty is not the same as zero: zero is a real figure, empty means there is nothing to report. A calculated field has to decide what to do when one of its inputs is empty, and the answer changes the number you see.

**The rule Tessallite follows.** A calculated field you create in Excel is written in MDX, the formula language of Analysis Services. Tessallite evaluates it by Microsoft's MDX rules, so the same formula gives the same result it would give on an Analysis Services cube.

- In arithmetic (`+`, `-`, `*`, `/`), an empty input counts as zero when the other input has a value.
- When both inputs are empty, the result is empty and the cell stays blank.
- In a comparison (`=`, `<>`, `<`, `>`, `<=`, `>=`), an empty input counts as zero.
- Dividing by an empty or zero value gives a blank cell, not an error.

**A worked example.** Sales and Returns by month, with a calculated field `Net = Sales - Returns`:

- January: Sales 100, Returns 10. Net is 90.
- February: Sales 80, no Returns. Net is 80, because the missing Returns counts as zero.
- March: no Sales and no Returns. Net is blank, because both inputs are empty.

**Comparing members.** A calculation you write as a value minus the previous member uses the same subtraction rule. If the previous member is empty, the result is the current value. If the current value is empty and the previous value is 10, the result is -10. Two empty values give a blank. A running total stays blank until its first number, then carries that total through empty members. A numeric rank counts empty as zero; a rank by position gives each member its place in the ordered list.

**Telling empty from zero.** Because an empty input counts as zero in a comparison, `[Measures].[Returns] = 0` is true for February as well as for a month whose Returns really are zero. When the difference matters, test for empty directly: `IsEmpty([Measures].[Returns])` is true only when there is no value, and false for a real zero. To replace an empty value with a number of your choice, use `CoalesceEmpty([Measures].[Returns], 0)`.

**Measures defined in the model behave differently, on purpose.** A measure or calculated field defined in the model is calculated by the data source in SQL. In SQL a missing value stays missing: 9 plus a missing value is missing, not 9. That figure is the same in Excel, in BI tools and in the assistant, because it is always calculated in one place. An Excel calculated field exists only in your workbook.

**Best practice.** If a calculation must give the same answer to everyone, ask your modeller to define it in the model rather than building it as an Excel calculated field. Use Excel calculated fields for quick, personal arithmetic on a report.

**Common pitfalls.**

- Reading a blank Net as "zero net". Blank means both inputs were empty; a real zero is shown as 0.
- Using `= 0` to find months with no activity. It also matches months with a real zero. Use `IsEmpty`.
- Expecting an Excel calculated field to match a model measure with the same formula when inputs are empty. The two follow different rules, as described above.

---

## Drill-through to detail

Double-click a value cell to see what is behind the number. Excel issues an XMLA `DRILLTHROUGH` statement and puts the answer on a new sheet, with row security and your persona scope applied. What the sheet holds depends on where the number sits:

- **On one hierarchy, above its lowest level** (a year, quarter or month of a calendar; a country of a geography hierarchy): the next level down. Double-click a month and the sheet has one row per day of that month, each with the measure's value; the fields of the cell you clicked (year, quarter, month) come first, then the day, then the measure. For a measure that adds up, the rows add up to the number you clicked.
- **On the lowest level of its hierarchy, on plain fields only, or on the Grand Total:** the detail rows behind the number (the transactions), with the drill-through columns described below. Their amounts add up to the number you clicked when the sheet holds all of them.
- **On two or more hierarchies that could each be stepped down** (a year of the calendar crossed with a country of the geography hierarchy): Tessallite does not guess which hierarchy you mean, and never picks one by its name or position. You get the detail rows. Tessallite sends a notice with the detail rows that says the cell is on more than one hierarchy and names them. The notice is in the answer, but Excel does not display it: in Excel you see the detail rows and no notice. A client that displays the warnings of a result shows it. To see the next level of one of the hierarchies, expand it in the PivotTable (the plus sign, or double-click the row label).

Expanding a member in the PivotTable (the plus sign, **Expand**, or a double-click on a row label) is a different action: it always shows the next level of that hierarchy inside the PivotTable.

**Which columns the detail rows have.** The modeller decides, not the layout of your PivotTable: the columns chosen for that measure; if none were chosen, the model's default drill-through columns; if the model has none either, every attribute of the model that goes with the measure (the fields of the measure's own table and of the tables it looks up), by name. The measure's value is the last column, and the fields of the cell you clicked (for example the year and the country) are placed in front when they are not already among the columns. A column your persona may not see is left out; if your persona sees none of the columns, Excel shows a message saying so instead of a detail sheet. The same cell gives the same columns whether the date on your report is a calendar, a fiscal calendar or a plain date field. If the rows are too wide or miss a column you need, ask the modeller to set the measure's drill-through columns (see [Curate drill-through](../modelling/curate-drill-through.md)).

**How many rows.** Excel asks for a limited number of rows (1,000 by default; the connection property *Maximum number of records to retrieve* changes it). When the cell has more rows behind it, the sheet holds the first rows only.

If the drill selection combines alternative members that cannot be preserved in
the detail request, Tessallite returns an unsupported-selection error. Select
one member of each dimension and try again.

If the sheet lists rows that you filtered out, see [Excel limitation: Show Details can ignore your filter](#excel-limitation-show-details-can-ignore-your-filter).

---

## GETPIVOTDATA

Reference a single PivotTable value from elsewhere in the workbook with `GETPIVOTDATA`. Tessallite resolves the function as a point query against the model, so a dashboard cell that uses `GETPIVOTDATA` stays correct when the PivotTable refreshes.

---

## Hierarchies and subtotals

The field list is grouped so you can find things quickly: **Measures**, **KPIs**, **Dimensions** (single-level attributes such as account type), **Time** (every date field together with its calendar hierarchy — Year, Quarter, Month, Day — so a date is one place to look, and Excel's Timeline filter works on it) and **Hierarchies** (the other multi-level hierarchies, such as Country > City > Channel). Date, geography, and entity hierarchies appear with working expand/collapse. When you place more than one hierarchy on an axis, Tessallite computes the cross-product of subtotal levels so each subtotal and grand total is correct for additive measures. Non-additive measures (such as a ratio) show a dash in the total row instead of a misleading sum.

**Time-comparison measures in totals.** A measure such as *prior year* or *year to date* is calculated for a period. On a row that has a period (a year, a quarter, a month) it shows its value. On a row with no period -- the Grand Total, or a subtotal of a field placed above the date -- it has no meaning, so the cell is empty; the other measures on that row keep their totals. A report with no date at all is a different case: see [Time-comparison measures need a date on the report](#time-comparison-measures-need-a-date-on-the-report).

Tessallite uses the same stable member identity in the field-list metadata and in plain, subtotal, and grand-total query results. Captions can stay business-friendly without changing that identity, so Excel can match refreshed members to the PivotCache stored in the workbook.

Row security applies while Excel is building the member list, before you add a
measure. If you may read Web transactions but not Store transactions, a
channel-only list contains Web and leaves out Store. A flat date field also
behaves like any other PivotTable field when it is combined with another field:
the requested field totals and grand total are calculated from the rows you may
see.

### Subtotals: one switch per level

**What a hierarchy is in a PivotTable.** A hierarchy is a ladder of levels, from the widest to the narrowest: Country, then City, then Channel. In the Rows pane the whole ladder appears as one box. Underneath that box, Excel keeps one field for each rung. Each rung has its own settings, and one of those settings is whether it shows a total row.

**What a total row is for.** When you expand a country to see its cities, the country's own number moves off its own line and onto a line called `GB Total`, below its cities. The same happens one rung down: expand London to see its channels and London's number moves to `London Total`. A member you have not expanded keeps its number on its own line. This is how every OLAP PivotTable works, in Excel and in Analysis Services.

**Why a level can look empty.** If a rung's total switch is off, an expanded member on that rung has nowhere to put its number, so its line stays blank. Nothing is missing; the number is simply not shown. Turn the switch on for that rung and the total line appears with the number on it.

**Why one switch is not enough.** The Field Settings dialog only ever changes the rung it was opened for. Open it from the box in the Rows pane, or from a country cell, and it changes Country alone. That gives you `GB Total` but not `London Total`, and London's line stays blank while Manchester, which is not expanded, shows its number. This surprises many people the first time.

**How to turn totals on.**

- **Every rung at once, the simple way:** on the PivotTable **Design** tab choose **Subtotals**, then **Show all Subtotals at Bottom of Group** (or at Top of Group). Every rung of every hierarchy on the axis gets its total row.
- **One rung at a time:** right-click a cell that sits on that rung, for example the London cell, and choose **Field Settings**. The dialog names the rung you are changing next to *Source Name* (here `City`). Choose **Automatic** under Subtotals. Repeat for any other rung.

**How to check it is right.** Each total is one figure calculated by Tessallite, not a number Excel adds up on screen. A country total is exactly the sum of its cities, and a city total is exactly the sum of its channels. If you add the lines yourself you will get the same figure to the last penny.

**Tip.** Set the subtotal choice once, on the Design tab, before you start expanding. Then every member you open later already has its total line, and the table reads the same way at every depth.

**A PivotTable with no measure.** A field on Rows or Columns with nothing in Values is a valid report: it lists the members of the field that exist in the model, narrowed by any report filter or slicer selection. Tessallite does not pick a measure for such a report, so the list never depends on which measures the model has.

---

## Time-comparison measures need a date on the report

**What a time-comparison measure is.** Some measures compare periods or build on them: prior year, year to date, growth against last year, a moving average, the previous period. The modeller defines them in the model as time variants of an ordinary measure. In the field list they look like any other measure.

**Why such a measure needs a date.** A time-comparison measure answers a question that contains a period: "what was this figure in the year before *this* year?", "what is the total *so far this year*?". On a row for 2026 the prior-year measure shows the 2025 figure. On a report with no date field there is no "this year", so there is nothing to compare with. Tessallite does not pick a period for you and does not show the ordinary total in its place: either would be a number that looks right and means something else.

**The date that counts.** Each time-comparison measure works from one date, chosen by the modeller on the measure it is built from (its default date dimension). A period of *that* date must be on **Rows** or **Columns**: its year, quarter, month or day, or a level of a calendar hierarchy built on it. A period chosen only in a report filter, a slicer or a Timeline also counts: one period, several periods or a date range See [Periods chosen by a filter](../modelling/configure-time-variants.md#periods-chosen-by-a-filter). A period of another date (for example settlement year, when the measure works from the business date) only groups the rows; the message then says that the time field is built on a different date.

### What you see

| Report | What Excel shows |
|---|---|
| A time-comparison measure in Values and no date on Rows or Columns | The PivotTable is not updated. Excel shows a message from Tessallite that names the measure and says a date field is needed, for example: "Time-comparison measure 'revenue_prior_year' needs a date field on the report. Add a period of its date (for example the year or the month) to the report." |
| The same measure with a period of its date on Rows or Columns | The measure shows its value for each period. |
| A calculated measure you wrote in Excel that uses a time-comparison measure, and no date on Rows or Columns | The report is drawn. The calculated measure's cells show `#VALUE!`; the other measures show their numbers. |
| Both of the above on one report with no date | The message, as in the first row. The measure placed on the report decides. |
| The Grand Total row (or a subtotal of a field placed above the date) when a date is on the report | The time-comparison measure's cell is empty; the other measures keep their totals. |
| A time-comparison measure on a report that shows a level above the one it compares by: a prior-month measure on a report of years, or a quarter-to-date measure on a hierarchy with no quarter level | The report is drawn. The measure's cells are empty on every row and in the Grand Total; the other measures show their numbers. Open the hierarchy to the level the measure compares by (the month, for a prior-month measure) and the numbers appear on those rows. |

**Why a report with no date fails instead of showing blanks.** An empty column would tell you nothing: you could not tell "no sales last year" from "the report cannot answer this". A message that names the measure and says what to add can be acted on at once.

**Why a calculated measure shows `#VALUE!` instead of failing.** When you create an MDX calculated measure, Excel immediately tests it with a small query that has no date on it. If that test failed, Excel would discard the measure and you could never create, for example, `growth = revenue - revenue prior year`. So Tessallite answers the test and marks the cells as having no value. Excel displays that as `#VALUE!` and does not show the reason; this page is where it is explained. The cells fill in as soon as a period is on Rows or Columns.

**Why a level above the comparison shows empty cells and not a message.** A report of years does hold a period, so the question is a fair one; the measure just has no single answer there (a year holds twelve "previous months"). This is the same situation as the Grand Total, so it is shown the same way: an empty cell. You can add the measure first and open the hierarchy afterwards. A calculated measure you write in Excel reads those empty cells by the empty-value rule (empty counts as zero beside a value; two empty operands stay empty). You cannot rank or filter by a measure at a level where it has no value (Top 10, a value filter): Excel shows a message that says so; open the report to the measure's level first. The message for a report with no date at all is unchanged.

**Why the Grand Total is empty.** The Grand Total row covers every period, so it has no "previous period" either. The cell is left empty instead of failing the report, because the rows above it are correct and useful. A calculated measure you write in Excel treats that empty cell as zero when its other operand has a value, and stays empty when both are empty.

### How to build the report

1. Put the date on the report first: drag the year, the month, or the calendar hierarchy of the measure's date to **Rows** or **Columns**.
2. Then tick the time-comparison measure.
3. To remove the date later, remove the time-comparison measure first. While the measure is in Values the report needs a period; if you remove the last one, Excel shows the message and the PivotTable keeps the layout it had.

If you see the message, nothing is lost and nothing has to be rebuilt: choose **OK**, add a period of the measure's date to Rows or Columns, and add the measure again.

### A worked example

A model has `revenue`, and the modeller has added `revenue prior year`. Both work from the order date.

1. A new PivotTable. Tick `revenue`: one cell, 1,800.
2. Tick `revenue prior year`. Excel shows: "Time-comparison measure 'revenue_prior_year' needs a date field on the report. Add a period of its date (for example the year or the month) to the report." The PivotTable still shows `revenue` only.
3. Drag **Order date > Year** to Rows. The rows 2025 and 2026 appear with `revenue` 800 and 1,000.
4. Tick `revenue prior year` again. Row 2025 is empty (the model has no 2024 data), row 2026 shows 800, and the Grand Total cell of `revenue prior year` is empty.
5. Create a calculated measure `growth` as `[Measures].[revenue] - [Measures].[revenue prior year]`. Row 2026 shows 200. If you had created `growth` on a report with no year, its cell would show `#VALUE!` until the year was added.

### Common pitfalls

- Choosing several separate periods in a filter (January and March, not February) and expecting a previous-period or trailing measure to work. Those measures need one period or an unbroken run; a prior-year or to-date measure works with any selection.
- Putting a period of another date on the report. Use a period of the date the measure works from. The modeller can tell you which date that is; the measure's description is the best place for it.
- Reading `#VALUE!` in a calculated measure as a broken formula. Check first whether the report has a period of the right date.
- Reading the empty Grand Total as zero. It means "not defined for a total", not "nothing".
- Reading an empty prior-month or to-date column on a report of years as "no data". The report is above the level the measure compares by; open the hierarchy to that level.

---

## KPIs in a PivotTable

The field list groups each published KPI under a KPI folder with up to four members you can tick: **Value**, **Goal**, **Status**, and **Trend**. Value is the headline number, Goal is the target, and Status and Trend are the governed verdicts.

The important idea is that **Status and Trend are governed**. When you tick Status, the cell does not show the raw business number and it is not a colour Excel guessed. It shows the single traffic-light verdict the model owner defined — a green result is `1`, on-watch is `0`, and off-target is `-1` — the exact same verdict you see on the Tessallite scorecard and in the Excel formula functions. Because a real verdict lives behind the checkbox, Excel can draw the traffic-light icon over it correctly. If a KPI has no target or bands to judge against, Status stays blank rather than inventing a verdict.

A worked example: drop the "Net Revenue" KPI's Value and Status onto a pivot. Value shows the revenue figure; Status shows a single `1`, `0`, or `-1` and a red/amber/green light, matching the scorecard.

A few rules keep the number honest:

- Values and Goals based on a measure, an expression or a prior period follow each declared hierarchy member. If two cities share a name, their parent regions keep their results separate.
- Status follows each row too: it compares the value of that row with the goal. For example, with a fixed goal of 1,000, a country that sells 300 shows `-1` even when all countries together reach the goal.
- Use a summary pivot without dimension fields on rows or columns for fixed Goals and for Trend. The model information measures in the Info folder also require a summary pivot.
- Scoped Values and Goals use the KPI's number format, including the model currency and any configured units. Abbreviations such as K and M change the display while preserving the cell's numeric value. Excel can apply custom fixed-point, percentage and scientific patterns with an explicit precision. For other custom patterns, the gateway sends the formatted display text and Excel can format the numeric cell as General.
- Use the KPI's published name to identify it when several KPIs share a display caption.

If a saved workbook reports that its KPI Goal or Status member cannot be verified, refresh the connection. In **PivotTable Fields**, remove the old field, expand the intended KPI, and select **Goal** or **Status** again. For a cube formula, replace the old measure reference with `CUBEKPIMEMBER` using the workbook connection and the KPI's published name. Use property `2` for Goal or `3` for Status, and pass the resulting member to `CUBEVALUE`.

If Excel reports that a custom KPI status cannot be calculated, refresh the connection and select a KPI with a supported status in **PivotTable Fields**. The original KPI’s Value and Goal remain available. A modeller can replace the custom status with KPI status bands and publish the updated KPI.

## Notes

- A sum, minimum or maximum of a whole-number column, and every count, arrives over XMLA as an exact 64-bit whole number. For a sum, minimum or maximum of a source money column, XMLA carries numeric results as Currency with four decimal places. PostgreSQL can return native money as display text, which appears as a cell error. Period selections, cumulative values and absolute year-over-year differences retain the underlying measure's type. A KPI Value or Goal that selects or sums periods can also keep that exact type. Ordinary decimal measures, averages and percentage growth use Double. Excel applies its own 15-significant-digit limit in worksheet cells. For spreadsheet formats the gateway cannot render, it sends the original format and the numeric value so Excel can format the cell.

See [Known limitations: Excel PivotTable features](../concepts/known-limitations.md#excel-pivottable-features) for the current constraints.

---

## Excel limitation: Show Details can ignore your filter

When you double-click a number, Excel asks Tessallite for the rows behind it. In some reports Excel leaves your filter out of that question. The new sheet then lists more rows than the number stands for.

**This is a limitation of Excel, not of Tessallite.** The number in your report is right. Tessallite answers exactly what Excel asks, and Excel does not say that a filter was left out. So Tessallite cannot add the filter or warn you.

| You double-click | What Excel does | What to do |
|---|---|---|
| A subtotal in a report where you unticked members on **Rows** or **Columns** | Excel names only the subtotal, not the members you unticked. The sheet also lists the rows of the unticked members. | Double-click the number of one member below the subtotal. That sheet is right. |
| The Grand Total of such a report | Excel can refuse with its own message. | Double-click the number of one member. |
| A number in a report with a Timeline | Excel can leave out the dates you chose. A cell for January and February can open the rows of the whole year. | Put the month or the day on **Rows**, and double-click the number of one month or day. |

**Example.** A report has shops, and below each shop its regions. You untick the region North. The subtotal of a shop shows 5 orders, and that is right. You double-click the 5. Excel asks for all rows of that shop, so the sheet also lists the orders from North. Double-click the number of one region instead.

---

## Related

See the [supported-function reference](../modelling/function-reference.md) for complete lists, worked examples and the rules for each expression type.
The [channel comparison](../modelling/function-reference.md#function-support-by-channel) distinguishes native MDX/DAX expressions, published model fields and Agent/Excel Ask functions, including text-filter and date-function limits.

- [Connect Excel via XMLA](../getting-started/connect-excel.md)
- [Tessallite Excel Add-in](excel-add-in.md)
- [Excel XMLA Connection Guide](excel-xmla-connection-guide.md)
- [Step-by-step Excel Scenarios](../analyst-guides/excel-scenarios-step-by-step.md)
- [Drill-through](../modelling/drill-through.md)

---

← [Excel Catalogues per Fact Group](excel-fact-group-catalogues.md) | [Home](../index.md) | [Tessallite Excel Add-in →](excel-add-in.md)
