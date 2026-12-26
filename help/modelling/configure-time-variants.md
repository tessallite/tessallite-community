---
title: "Configure Time Variants"
audience: modeller
area: modelling
---

## What this covers

A time variant is a derived form of a base measure that answers a time-intelligence question without forcing the modeller to write a separate measure. Examples are year-to-date revenue, prior-quarter order count, and 12-month trailing average. In Tessallite each variant you tick on a base measure becomes its own first-class measure row in the catalog, named `<base>_<variant>` (for example `revenue_ytd`). The variant row inherits the base measure's source column, format, data type and default aggregation at creation. Time variants are non-additive, even when their base measure is additive: adding January's and February's year-to-date values counts January twice. Their totals are calculated according to the variant definition at the requested total grain. This article explains which variants exist, when they are admissible, and how to create them.

---

## Before you start — the prerequisite chain

Creating a time variant requires a chain of configuration steps to be completed first. If any step is missing, the variant will appear as "not eligible" with a reason explaining which prerequisite is absent. The full chain is:

### 1. Define the base measure

The measure you want to extend must already exist and read a valid source column or calculated field, or be a calculated measure over inputs in one fact group with one default date dimension. If its source is invalid, the variant choices show the reason. Repair the base measure before adding a variant. See [Define Measures](define-measures.md) and [Calculated Measures](calculated-measures.md).

### 2. Set the base measure's default date dimension

A variant is calculated over one date: the **Default date dimension** of its base measure. Set it in the measure drawer before creating variants; without it every variant is listed as not eligible. See [The date a variant works from](#the-date-a-variant-works-from) below.

### 3. Have a time hierarchy built on that date

A time hierarchy supplies the periods: its levels are the years, quarters, months, weeks and days your reports group by. A comparison such as year to date needs a level whose **time unit** is the unit it refers to (a year level for year to date, a quarter level for quarter to date). For rolling windows on a custom hierarchy, publish a supported calendar first.

To create one:

1. Open the **Hierarchies** panel in the Toolbelt.
2. Create a hierarchy with dimension kind **time**, and set its period date to the base measure's default date dimension. Generating it from the date column, or from a calendar table joined to that date, does both for you.
3. On each level set the **time unit** (year, half, quarter, month, week, day).

The hierarchy's calendar type (standard, fiscal, ISO week, retail, Hijri, Thai Buddhist) describes how the hierarchy was built and how its levels are labelled. Comparisons read the members of those levels. The published calendar sets the spacing of rolling windows.

### Prerequisite summary

| Variant group | Base measure with a default date dimension | A time hierarchy on that date with a level of the unit |
|---|---|---|
| To date (`ytd`, `qtd`, `mtd`, `wtd`, `ytd_prior_year`) | Required | Required (year, quarter, month, week) |
| Prior period (`prior_year`, `prior_quarter`, `prior_month`, `prior_week`) | Required | Required |
| Year over year (`yoy_growth`, `yoy_growth_pct`) | Required | Required (year) |
| Neighbours (`lag`, `trailing_n`, `moving_avg_n`) | Required | Not required |

---

## A period is what your hierarchy says it is

Tessallite holds no calendar of its own. It does not work out that 15 March belongs to the first quarter, or that a fiscal year starts in April. It reads that from your model:

- **Membership.** A date belongs to a period because the rows of your model say so: the row dated 15 March carries (or its calendar table row carries) year 2026, quarter 1, month 3. The periods a report can show are the periods that have rows.
- **Order.** Periods are ordered by the dates they contain, never by their names or numbers. A month keyed `202610`, `10` or `October` is ordered the same way.
- **Identity.** A period is identified together with its parents: month 3 of 2025 and month 3 of 2026 are two periods.

Every time comparison is one of four operations on those periods:

| Operation | What it does | Kinds |
|---|---|---|
| Running total inside a parent | Adds up from the first period of the parent to the current one | `ytd`, `qtd`, `mtd`, `wtd` |
| Same period, previous year | Reads the same period in the year before: January with January | `prior_year`, `yoy_growth`, `yoy_growth_pct`; `ytd_prior_year` is the running total up to that period |
| Same place, previous quarter, month or week | Reads the period at the same place in the quarter, month or week before: the first month of a quarter with the first month of the quarter before | `prior_quarter`, `prior_month`, `prior_week` |
| Neighbours and rolling windows | Lag reads the preceding member. Rolling windows include the current period and the preceding calendar periods within the window. | `lag`, `trailing_n`, `moving_avg_n` |

On a report that shows the quarter itself, prior quarter is simply the quarter before. The same holds for prior month and prior week.

### The comparison follows the hierarchy on the report

The same measure gives calendar year to date on a report grouped by your calendar hierarchy, and fiscal year to date on a report grouped by your fiscal hierarchy. You do not create one variant per calendar. A report takes its period fields from one hierarchy; mixing the year of one hierarchy with the month of another is refused with a message that names the fields.

### How the matching period is found

**Prior year matches the same period.** The prior year of January 2026 is January 2025. Every level below the year must match: in a Year, Quarter, Month hierarchy, both the quarter and the month. A prior-year figure never matches periods by counting. It does not pair January 2026 with October 2025 just because each is the first month your data has in its year.

Tessallite knows that two periods are the same in one of three ways. For each level it uses the first one that applies:

1. **A comparison value** set on the level: a field that holds the same value for matching periods in every year, such as the month number 1 to 12. See [Define Hierarchies](define-hierarchies.md#comparison-value).
2. **A key format** on a month level, such as "Year-month text, padded" for keys like `2025-01`. Tessallite reads the month from the key. See [Define Hierarchies](define-hierarchies.md#period-key-format).
3. **The key itself**, when the same key shows up under more than one year in your data, as month numbers 1 to 12 do.

If none of them applies to a level, its periods cannot be matched, and prior-year cells at that level are empty with a note.

**Prior quarter, month and week match by place.** October is the first month of a fourth quarter, so its prior-quarter figure is the first month of the third quarter: July. A period's place is learned from your data: its order among the periods of that kind across the whole history. Periods that match by comparison value, key format or key share one place. When keys never repeat and nothing is declared, a year, quarter, month or week level uses the period's order inside its own parent, and only when the parents hold the same number of periods. Otherwise, and at other levels, the cells are empty with a note.

Worked examples, for a hierarchy Year, Month:

- **Month numbers 1 to 12.** Prior year of October 2026 is October 2025.
- **Data that starts in October 2025.** January 2026 has no prior year, because there is no January 2025. The cell is empty, with no note.
- **Sparse months with a key format.** 2025 has the months `2025-01`, `2025-02` and `2025-05`; 2026 has `2026-01` and `2026-07`. With the key format "Year-month text, padded", January 2026 matches January 2025. July 2026 is empty, because there is no July 2025. Keys written `202501`, or the number 202501, work the same way with their key formats. Keys written `2025/01` need a comparison value, because no key format reads them.
- **The same months with nothing declared.** Tessallite cannot tell that `2026-01` matches `2025-01`. Prior year and growth are empty for the 2026 months, and the answer carries the note. Each month's own value, its year to date and its previous month keep their values.
- **Week 53, 29 February.** When the year before has no such period, the cell is empty.

For a Year, Quarter, Month hierarchy both lower levels must match. If quarter keys never repeat (`2025-Q1`), the quarter level needs its own comparison value, even when the month level has a key format.

### What an empty cell means

An empty comparison cell without a note means "there is no period to compare with": the matching period has no rows, the neighbouring period has no rows for this slice, or a rolling window contains no values. It never means zero.

A cell is also empty when its period cannot be matched. The answer then carries a note: *Some comparison cells are empty because the selected periods cannot be matched to a single member, an unbroken run or a reliable counterpart. Other figures keep their values.* This happens when a level has no comparison value, no key format and no key that repeats; when a period's comparison value is empty, or differs between its rows; when a key is not written in its declared key format; or when two periods of one parent have the same comparison value. In the last case only the comparisons that need one of those two periods are empty; other years still match. The query panel shows the note when you point at the **Route** badge, and the API returns it with the answer. SQL tools and Excel show the empty cells without the note. A filter on such a comparison, for example prior year above 50, leaves those periods out, as it does for any empty value.

To fix it, the modeller sets the level's key format or comparison value and deploys the model.

### What "no value at this level of detail" means

The report is asking for something the measure does not have at that grouping:

- **The kind refers to a level the hierarchy on the report does not have.** Quarter to date on a hierarchy of year, month and day: there is no quarter level, and Tessallite does not invent one. Add a quarter level, or group by a hierarchy that has one.
- **The report is above the level the kind refers to.** Month to date by year: a year holds twelve months.
- **A row of the report holds several periods.** Month shown without its year: "March" is March of every year. Add the levels above it.
- **No period at all.** A time comparison with no date field on the report and no period chosen in a filter. Add a period, or filter the report to a period.

**What each client shows.** When one row holds several periods, only the affected comparisons are empty. The route note explains why. For a missing period or level, SQL, the query panel, the API and an Excel add-in formula refuse the query with a message that names the measure and the cause. An Excel PivotTable depends on the cause. For the first two causes (the hierarchy has no such level, or the report is above it) the report holds a period, so it is drawn and the measure's cells are empty, as its Grand Total is. With no period at all the PivotTable request fails with the message. See [Excel PivotTable Features](../integrations/excel-pivottable-features.md#time-comparison-measures-need-a-date-on-the-report).

### Periods chosen by a filter

A period field that is filtered and not shown on the report chooses the report's periods. This is what a PivotTable report filter, a slicer and a Timeline do, and what a `WHERE` clause on a year, a month or the date does in SQL. The choice can be one period, several periods or a date range. Nothing has to be on rows or columns.

**The rule.** The value of a time comparison is the base measure, with its own aggregation, calculated over a set of rows that follows from the chosen periods:

| Kind | Rows it reads |
|---|---|
| The base measure and every ordinary measure | The rows of the chosen periods. |
| Prior year, prior quarter, prior month, prior week, same period last year | The rows of the counterpart of each chosen period. A chosen period with no counterpart adds nothing. |
| Growth and growth percent | The chosen periods' value against their counterparts' value, each calculated once over all its rows. |
| Year, quarter, month, week to date | The rows from the start of the year (quarter, month, week) up to the last chosen period. |
| Prior year to date | The same run in the year before, up to the counterpart of the last chosen period. |
| Previous period, next period, percent change | The chosen run of periods moved one period back or forward. |
| Trailing N, last N periods | The chosen run of periods extended N - 1 periods back. |
| Moving average | Defined for one chosen period: the average of the last N periods' values. |

An average is the average over all rows of the set, not an average of the periods' averages. The filter is applied after the comparison, so the rows of earlier periods are still read. A row of the report that has no data in the chosen period still shows its prior-period figure.

**Writing the query.** Write each measure's name on its own, as in `SELECT revenue, revenue_prior_year FROM sales WHERE order_year = 2026 AND order_month = 1`, or wrap every measure in an aggregation, as in `SUM(revenue), SUM(revenue_prior_year)`. A measure written on its own keeps the aggregation the modeller set for it, worked out over the rows of the chosen periods: a sum adds them, an average is the average over all of them, a count counts them. Mixing a name on its own with an aggregation is refused, as in PostgreSQL.

**Rows can count twice when you add values.** Filtered to 2025 and 2026, the 2025 rows are in the base measure and in prior year. Adding the two counts those rows in both, which is what the sum asks for. Tessallite does not remove the overlap.

**Worked example.** `base_amount` is 42,615,749.25 for 2025 and 137,826,292.03 for 2026. A report filtered to 2026, with nothing on rows, shows prior year 42,615,749.25 and year to date 137,826,292.03. Filtered to 2025 and 2026 together it shows the base measure 180,442,041.28, prior year 42,615,749.25 (the 2024 rows, of which there are none, plus the 2025 rows) and year to date 137,826,292.03 (the last chosen year). With months on rows and both years in the filter, the March row is March of both years: prior year is March 2025 (plus March 2024, which has no rows) and year to date is January to March 2026.

**A Timeline.** A Timeline is a range of the date itself, so each chosen period is one day. The prior-year figure is the sum over the same days one year earlier. This needs a hierarchy whose Day level is the day of the month, or has a comparison value (see "Day level" below); on a hierarchy whose Day level is the full date with nothing declared, a day cannot be matched and the prior-year figure is empty.

**When there is no value.** The affected cell is empty and the route note explains why. Other measures keep their values.

- A previous-period, next-period, percent-change or trailing measure and a broken run of periods (January and March without February). Choose an unbroken run.
- A moving average and more than one chosen period.
- A measure built on a distinct count, or a semi-additive measure, and more than one chosen period: its value over several periods cannot be put together from the periods' values. Choose one period, or show the period on the report.
- A chosen period that is not one member of the hierarchy (a month filtered without its year). Filter the levels above it as well.

**Pitfalls.**

- A filter on several years with a month-to-date measure has no value: the kind refers to a level below the one chosen. Choose months.
- Time comparisons that follow different hierarchies cannot share a report whose periods come only from a filter. Show the period on the report.

### Day level

Standard, fiscal and Thai Buddhist hierarchies generated from dates key the Day level on the day of the month (1 to 31). For example, the prior-year comparison for 5 October 2026 uses 5 October 2025. ISO Week hierarchies key the Day level on the weekday (Monday = 1 through Sunday = 7), matching the ISO calendar table. Hierarchies generated by earlier versions keyed the Day level on the full date. A full date occurs once, so it cannot be matched: prior-year, prior-quarter and prior-month figures at day level are empty with the note (to-date and previous-day figures work). The hierarchy health check names those levels (**Level has no counterpart in another period**). To fix one, set the Day level's comparison value to a field that holds the day of the month, or edit the Day level's attribute so that its expression is `EXTRACT(DAY FROM (<the date>))` with type integer, or generate the hierarchy again; then deploy.

The date field itself can also be on a report, or be chosen by a Timeline. When each period of the lowest level holds one date, the date is that period under another name and is matched the same way. Otherwise the date cannot be matched and its comparison cells are empty with the note.

### Short history

Prior-year figures do not depend on how much history you have: they match the same period, as described above. Prior-quarter, prior-month and prior-week figures use places, and places are learned from the data. If your data covers less than one full cycle of some parent (it starts in August, so no third quarter has been seen from its first month), the first periods of that parent are placed too early: October's prior quarter reads August. The number corrects itself once a complete parent exists.

The hierarchy health check, shown in the Hierarchies panel to a modeller, reads the periods of each time hierarchy as you are allowed to see them, and gives two warnings about the level directly below the top:

- **History starts part-way through a period.** The first year (or other top-level period) of the data starts part-way through, so prior-quarter, prior-month and prior-week figures below it can read a period at the wrong place. Nothing needs to be changed in the model. Read those figures with care until the periods have been seen again under a later year; the warning then goes away on the next check.
- **Periods cannot be matched with the previous year.** The level never shows the same key under two years, and it has no key format and no comparison value. Its prior-year figures, and those of the levels below it, are empty with the note. Set the level's key format or comparison value, then deploy.

Another persona can get a different result, because the check reads only the periods your own access shows. A calendar-table hierarchy is checked the same way: its periods are ordered by the date field the model joins to the calendar table.

### Reverting to a version that holds a refused time comparison

A model version saved by an earlier release can hold a time comparison that is no longer allowed, for example a trailing sum on a measure that is aggregated as an average. Reverting to such a version works. Model Health then lists the measure as a problem: it names the measure, its aggregation and the kinds that are allowed, and says to delete the measure and add one of the allowed kinds to its base measure. Until that is done a report that uses the measure is refused with the same explanation. Saving such a measure, and importing a model that defines one, stay refused.

### A stored Named Query

A time comparison is calculated from the model's periods when a report is read, so the stored copy of a Named Query cannot hold one. If a Named Query that is stored names a time-comparison measure, its refresh is refused with a message and the Named Query is answered from the model each time, with the right numbers and without the speed of the stored copy. Model Health lists each such Named Query with the measure it names (**Re-check** on the Model Health tab). Remove the measure from the definition, or stop storing that Named Query.

---

## The date a variant works from

Every time variant answers a question about periods: this year so far, the same month last year, the previous period. To answer it Tessallite needs to know **which date** places a row in a period. A model often has several: the transaction date, the posting date, the settlement date, a load timestamp. The same sale can be in March by one of them and in April by another, so "revenue last month" has a different value for each.

Tessallite never chooses that date for you. It is declared once, on the **base measure**, as its **Default date dimension** (see [Define Measures](define-measures.md)):

- **A variant has no date of its own.** `revenue_ytd`, `revenue_prior_year` and `revenue_lag` all work from the default date dimension of `revenue`. The measure drawer shows the field on a variant read-only, as inherited from the base measure.
- **Change it in one place.** Changing the base measure’s default date moves variants that can work on the new date. The confirmation identifies variants that will be refused or must be added again. Report users get the change when the model is deployed. See "Changing or clearing the date of a measure that has variants" below for what the drawer asks you to confirm.
- **A column or a calculated date.** The default date dimension can be a date or timestamp column, or a user-defined attribute of type date (for example a text date converted to a date, or "settlement date, else posting date"). Variants work from either.
- **The hierarchy supplies the periods, not the date.** A time hierarchy gives a variant its period levels (year, half, quarter, month, week, day) and its calendar rules. It must be built on the same date: its **period date** is the base measure's default date dimension, or the date key of a calendar table that the model joins to that date. A hierarchy built on another date cannot be used for the variant; the save is refused with a message that names the measure, the hierarchy and the setting.

### What a report shows

| On the report | Result |
|---|---|
| A period of the variant's own date (its year, month, day, or a level of a hierarchy built on it) | The variant is calculated for that period. |
| A period of another date as well (ship year beside order month) | The other date only groups: the variant is calculated inside each of its values, still over its own date. |
| Only a period of another date, or no period at all | The variant has no value. The query is refused with a message that names the measure and says which period to add; see "A variant needs a period on the report" below. |
| A period of its own date, and a Grand Total or a subtotal above the date | The variant shows its values for the periods; the total cell is empty. |
| The base measure has no default date dimension | The query is refused with a message that names the measure and the setting. No number is returned. |

### A variant needs a period on the report

**The idea.** A time variant is calculated for a period: the year before *this* year, the total *so far this month*. A report, a query or a formula that asks for a variant must therefore group by a period of the variant's own date. Without one there is no period to work from, and Tessallite gives no number: it does not choose a period and does not fall back to the base measure's total.

**What each client gets when no period is there.**

| Client | Result |
|---|---|
| SQL (JDBC, the query panel, the API) | The query is refused with a message that names the measure and says a date field is needed: "Time-comparison measure 'revenue_prior_year' needs a date field on the report. Add a period of its date (for example the year or the month) to the report." |
| Excel PivotTable, the variant placed in Values | The whole PivotTable request fails with the same message. Excel shows it and keeps the layout it had. |
| Excel PivotTable, a calculated measure written in Excel that reads the variant | The report is drawn and the calculated measure's cells show `#VALUE!`. Excel tests every new calculated measure with a query that has no date; failing that test would stop Excel creating the measure. |
| Excel PivotTable, a period on Rows or Columns | The variant shows its values. Its Grand Total cell, and a subtotal above the date, is empty: a total has no "previous period" either. |
| Excel PivotTable, a period on Rows or Columns above the level the variant compares by (prior month on a report of years) | The report is drawn and the variant's cells are empty. Open the hierarchy to the variant's level and the values appear. |
| Excel add-in formula | The cell shows the message. |

**What counts as a period.** A grouping by the variant's own date: the year, quarter, month or day of the base measure's default date dimension, or a level of a hierarchy built on it. A filter on a period of that date that the report does not show (a `WHERE` clause, a PivotTable report filter, a slicer, a Timeline) counts too: the periods it keeps are the report's periods. A period of another date does not count either; the message then names that field and says it is built on a different date.

**For the modeller.** Report users meet this rule without having seen the model, so help them:

- Say in the variant's description which date it works from ("compares by order date").
- Put the variant and the periods of its date in the same display folder, or name them so they are found together.
- When a model has several dates, consider a variant per date with distinct names (`revenue_prior_year_by_order_date`, `revenue_prior_year_by_ship_date`), each on its own base measure.

**Worked example.** `revenue_prior_year` works from the order date.

- `SELECT order_year, revenue, revenue_prior_year FROM sales GROUP BY order_year` returns 2025: 800 and empty; 2026: 1,000 and 800.
- `SELECT country, revenue_prior_year FROM sales GROUP BY country` is refused with the message above.
- `SELECT SUM(revenue_prior_year) FROM sales WHERE order_year = 2026` returns the 2025 figure: the filter chooses the period.
- In Excel: tick `revenue_prior_year` on an empty PivotTable and Excel shows the message; drag **Order date > Year** to Rows, tick the measure again, and the values appear. The full walk-through is in [Excel PivotTable Features](../integrations/excel-pivottable-features.md#time-comparison-measures-need-a-date-on-the-report).

### Changing or clearing the date of a measure that has variants

**You may always do it.** The default date dimension of a base measure can be changed or cleared even when the measure has time variants. Because the variants take their date from it, Tessallite first tells you what the change does to them and waits for your confirmation.

**What the confirmation says.** When you save, the drawer names each time variant and explains how the edit affects it.

| Change | What happens to the variant |
|---|---|
| The new date has the period levels the variant needs, and the variant has no hierarchy of its own or one built on the new date | It keeps working and is calculated over the new date. Its numbers change. |
| The new date lacks a period level the variant needs | Queries that use the variant are refused until a hierarchy on the new date supplies the level. The confirmation states the reason. |
| The new date has the period levels the variant needs, but the hierarchy chosen when the variant was created is not built on the new date | Reports could take its periods from a hierarchy on the new date, but the hierarchy of a variant cannot be edited. The variant is marked invalid and the model cannot be deployed until you delete the variant and add it again, without a hierarchy or with one built on the new date. |
| The same edit selects an aggregation that does not support the variant | The confirmation names the variant and explains which comparisons that aggregation supports. Restore a compatible aggregation or replace the variant with a supported comparison. |
| The date is cleared | Every variant is refused until a default date dimension is set again. |

Time comparisons are never stored in aggregates; they are calculated over the model's periods when a report reads them. After deployment, their queries use the new date setting.

**Choose Apply the change** to save, or cancel to leave the measure as it was. Nothing is changed until you confirm. The change reaches report users when the model is deployed.

**Afterwards.** Model Health lists every variant that is refused or invalid, with the reason, until it is repaired. To repair a variant whose own hierarchy is not built on the new date, delete it and create it again without a hierarchy or on one built on the new date.

**Worked example.** `revenue` works from the order date and has `revenue_ytd` (on the order calendar) and `revenue_lag`. Finance decides revenue is reported by invoice date. The modeller sets the default date dimension of `revenue` to the invoice date and saves. No hierarchy on the invoice date has a year level yet, so the drawer says: `revenue_lag` will be calculated over the new date; `revenue_ytd` will be refused because no hierarchy built on the new date has a year level, and its own hierarchy "Order calendar" is not built on the new date either, so it must be added again. The modeller confirms, creates the hierarchy "Invoice calendar" with a year level, deletes `revenue_ytd` and adds it again without a hierarchy, and deploys.

**Pitfall.** Confirming without reading which variants are refused. A refused variant makes every report that uses it fail with a message; check Model Health before you deploy.

### Changing the period date of a hierarchy

**The idea.** A time variant takes its periods from every time hierarchy built on its base measure's default date dimension. The period date of a hierarchy is therefore the other half of that link: move the hierarchy to another date and its levels stop being periods of those variants.

**What happens.** When you save a hierarchy with a new period date, and time variants work from the date it was built on, Tessallite names those variants and waits for your confirmation. Nothing is changed until you confirm. Afterwards a report that shows one of them by the levels of that hierarchy is refused with a message, and Model Health lists every variant that is left without a level it needs (for example a year-to-date variant when no other hierarchy on its date has a year level). A change that affects no variant is saved without a question.

**To keep the variants working,** leave the period date as it is, or set the default date dimension of their base measures to the new date as well.

**Worked example.** `revenue` works from the order date and `revenue_ytd` takes its periods from the hierarchy "Order calendar". The modeller changes the period date of "Order calendar" to the invoice date. The dialog says: changing the period date of "Order calendar" takes its levels away from `revenue_ytd`. The modeller cancels, creates a second hierarchy "Invoice calendar" on the invoice date, and leaves "Order calendar" as it was.

### Personas

The date is part of how the variant is calculated, so it follows the persona's access. A persona whose model does not include the date (the date dimension is left out, or its column carries a restricted data tag) still sees the variant in the field list, but a query that uses it is refused with a message that names the measure and the setting, not the hidden field. Give the persona the date, or build a separate measure for that audience.

### Worked example

A payments model has `business_date` and `settlement_ts` on the fact table. Finance reports revenue by business date.

1. Open `base_amount` and set **Default date dimension** to `business_date`.
2. Create the hierarchy **Business calendar** (year, quarter, month) with `business_date` as its period date.
3. Use **Add Time Variant** in the Measures panel to create **Year to Date** and **Prior Year** on `base_amount`.

`base_amount_ytd` by business month now accumulates within each business year. Put **Settlement year** beside it and each settlement year shows its own year-to-date series, still accumulated by business date. A variant built on a settlement calendar would be refused for this measure; a measure that should follow the settlement date needs its own base measure with `settlement_ts` as its default date dimension.

### Model Health

**Re-check** in Model Health lists every variant whose base measure has no default date dimension and every variant whose hierarchy is built on another date. Models built before this rule may hold such variants; queries that use them are refused until the base measure's date is set or the variant is recreated on a matching hierarchy.

---

## What a time variant can be used for

### One rule

A time variant is a measure. Once it exists, a report can use it wherever it uses any other measure of the model, whether that measure reads a source column or a user-defined attribute. The one thing a time variant asks for is a date: a period of its base measure's default date dimension, shown on the report or chosen in a filter. With a period it gives a number; without one it has no value and the request is answered with a message (see [A variant needs a period on the report](#a-variant-needs-a-period-on-the-report)).

Two things follow from what a time variant is, and they are true of every measure:

- **It has no value on a single source row.** "Prior year" is a figure for a group of rows and a period. A row of the fact table has an amount; it has no prior-year amount.
- **It is a value, not a grouping.** A report is grouped by dimensions and shows measures.

### What works, and what does not

| Use | Time variant | Notes |
|---|---|---|
| Show it on a report, in every client (SQL, the query panel, the API, Excel PivotTables, Excel add-in formulas, the assistant) | Yes | Needs a period of its date on the report or in a filter. |
| Totals and subtotals | Yes | The Grand Total cell, and a subtotal above the date, is empty: a total has no "previous period". |
| Sort a report by it | Yes | Whether or not the measure is a column of the report. |
| Rank by it: top or bottom N | Yes | Whether or not it is shown. Decide where the empty values go; see "Empty values when you rank" below. |
| Filter on its value per group (SQL `HAVING`, a value filter in a PivotTable, a measure filter in the query panel and the Excel add-in) | Yes | Whether or not it is shown. The filter is applied after the comparison is calculated. |
| Ask for another statistic of it (`AVG`, `MIN`, `MAX`, `COUNT`) in the column list, in a condition or in a sort | Yes | The statistic is taken over the rows of the comparison's period: `MAX(revenue_prior_year)` is last year's largest row. `COUNT` of a period with nothing to compare with is 0. For a comparison of an `expression_as_written` calculated measure the statistic reads its one value. A statistic the base measure's aggregation does not allow is refused with the reason. |
| Use it in any other SQL: a window function, a `WITH` query, a derived table, `UNION`, a calculation inside a function, `FILTER`, a percentile | Yes | The `SELECT` that reads it from the model has a `GROUP BY` with a period. A calculation inside the function, such as `SUM(revenue_prior_year * 2)`, reads the rows of the comparison's period. See "Time variants in larger SQL statements" below. |
| Test whether it has a value (`IS NULL`, `IS NOT NULL`, non-empty rows in a PivotTable) | Yes | Empty means there is no period to compare with. |
| A calculation written in the report: a SQL expression over aggregates, a calculated measure written in Excel | Yes | `SUM(revenue) - SUM(revenue_prior_year)` grouped by a period. |
| Open the next level of a hierarchy from a cell (expand, drill down) | Yes | Each member of the next level shows its own value. |
| Export a report that shows it | Yes | An export is the report. |
| Offered by the assistant as a value, a sort key and a filter on grouped values | Yes | |
| Detail rows behind a cell (drill-through to rows) | No | No row holds a prior-year value. Ask for the detail rows of the base measure for the period you want. |
| An operand of a calculated measure defined in the model | No | A time variant has a value only where a report gives it a period. Write the calculation in the report (see the row above). |
| A column of an aggregate, a pocket table or a stored Named Query | Not stored | It is calculated from the model's periods when the report is read. An eligible aggregate or pocket can supply the base values. See [Time comparisons and aggregates](#time-comparisons-and-aggregates). |
| Group a report by it, or put it on rows, columns or a slicer | No | It is a value, not a grouping. True of every measure. |
| Filter individual source rows by it (SQL `WHERE`) | No | A row has no prior-year value. True of every measure. Filter the rows through the base measure's column instead; see below. |

Which measures can be the base of a time variant is a different question: see [Admission rules](#admission-rules).

### Filtering rows, and filtering groups

These are two different questions, and only one of them can be asked of a time variant.

**Which groups to show.** "Countries whose prior-year revenue was above one million." This is a filter on the measure's value per group, and a time variant takes it like any measure:

```sql
SELECT order_year, country, revenue
FROM   sales
WHERE  order_year = 2026
GROUP BY order_year, country
HAVING SUM(revenue_prior_year) > 1000000
```

The year filter chooses the period; the prior-year figure is still read from 2025. `revenue_prior_year` does not have to be in the column list.

**Which rows to count.** "Only sales above 500 each." This is a filter on source rows. A row has no prior-year value, so the filter cannot name the time variant. It names the column the base measure reads, through a dimension built on that column (or a user-defined attribute such as an amount band):

```sql
SELECT order_year, revenue, revenue_prior_year
FROM   sales
WHERE  sale_amount > 500
GROUP BY order_year
```

Here `sale_amount` is a dimension on the same column that `revenue` sums. The rows are filtered first, in every period, so `revenue` is this year's sales above 500 and `revenue_prior_year` is last year's sales above 500.

The assistant follows the same rule: it offers a time variant as a filter on grouped values and never as a filter on rows.

### Time variants in larger SQL statements

A time variant has its value once a `SELECT` groups the model by a period. From there it is a number like any other, so the rest of the statement can be any SQL:

```sql
WITH by_month AS (
  SELECT order_year, order_month, SUM(revenue_prior_year) AS last_year
  FROM   sales
  GROUP BY order_year, order_month
)
SELECT order_year, order_month, last_year,
       SUM(last_year) OVER (PARTITION BY order_year ORDER BY order_month) AS running_last_year
FROM   by_month
```

- **Read it in a grouped `SELECT` of its own.** The `SELECT` that takes the time variant from the model has a `GROUP BY` with a period and reads the model alone. Join, combine or filter its result in the outer statement.
- **A calculation inside the function reads the rows of the comparison's period.** `SUM(revenue_prior_year * 2)` doubles each of last year's rows and adds them. `SUM(revenue_prior_year) FILTER (WHERE country = 'FR')` adds last year's French rows. A percentile is last year's percentile.
- **Do not mix two periods inside one function.** `SUM(revenue - revenue_prior_year)` is refused: the two come from the rows of different periods. Write `SUM(revenue) - SUM(revenue_prior_year)`.
- **A growth figure is one finished value.** `SUM(revenue_yoy_growth_pct * 100)` multiplies that value; a percentile or a count of such a calculation is refused.
- **A running total cannot be rebuilt for every function.** A percentile or a standard deviation of a year to date is refused, as it is without the calculation. A percentile of any time variant is also refused when the source is BigQuery or SQL Server.

### Empty values when you rank

A comparison is empty for a period that has nothing to compare with: the first year of your data has no prior year. When you sort or rank by a time variant, decide where those empty values go.

- In SQL an empty value sorts as PostgreSQL sorts `NULL`: last when ascending, first when descending. For "the top three months by prior-year revenue" write `ORDER BY revenue_prior_year DESC NULLS LAST LIMIT 3`, or leave the empty months out with `HAVING SUM(revenue_prior_year) IS NOT NULL`.
- A filter such as `HAVING SUM(revenue_prior_year) > 0` never keeps an empty value: a comparison with an empty value is not true.
- In an Excel Top 10 filter and in a Top N named list, an empty value counts as zero, as in Microsoft Analysis Services. So "the top year by last year's revenue" is the year with the most revenue last year, not your first year (which has nothing to compare with).

### Worked example: a comparison that is used and not shown

`revenue` works from the order date and has the variant `revenue_prior_year`. The data holds 2025 and 2026.

1. **Show.** `SELECT order_year, order_month, revenue, revenue_prior_year FROM sales GROUP BY order_year, order_month` lists every month; the 2025 months have an empty prior year.
2. **Filter without showing.** Add `HAVING SUM(revenue_prior_year) > 1000000` and remove `revenue_prior_year` from the column list: the report keeps the 2026 months whose month in 2025 was above one million, and shows only `revenue`.
3. **Rank without showing.** `SELECT order_year, order_month, revenue FROM sales GROUP BY order_year, order_month ORDER BY revenue_prior_year DESC NULLS LAST LIMIT 3` returns the three months of 2026 whose same month in 2025 was the highest. `revenue_prior_year` is not a column of the answer.
4. **Calculate in the report.** `SELECT order_year, SUM(revenue) - SUM(revenue_prior_year) AS change FROM sales GROUP BY order_year` gives the change per year; the first year is empty.
5. **No period.** `SELECT country, revenue FROM sales GROUP BY country ORDER BY revenue_prior_year DESC` is refused: "Time-comparison measure 'revenue_prior_year' needs a date field on the report." Sorting by a figure that has no value would give an arbitrary order, so no rows are returned.

### Named lists ranked or filtered by a time variant

A Top N or Filtered named list ranks the members of one field by a measure, with nothing else on the report. With a time variant this has a period only when the list's field is itself a period of the variant's date ("years whose prior year was above one million"). For any other field ("top five countries by prior-year revenue") the list has no period: its preview says that the measure needs a date field, and the list gives no members. Rank those fields in the report instead, where a period is present: a sort or a row limit on the time variant, as in the worked example.

### Pitfalls when using a time variant

- **Expecting a filter on a time variant to remove source rows.** It removes groups from the report. To count fewer rows, filter the base measure's column.
- **Ranking descending without `NULLS LAST`.** The periods with no comparison come first.
- **Sorting or filtering by a time variant on a report with no period.** The request is refused, shown or not. Add a period of the measure's date, or filter the report to one.
- **Asking for the detail rows of a time variant.** Ask for the base measure's rows for the period the figure was read from: for a prior-year figure of 2026, the base measure's rows of 2025.
- **Building a calculated measure of the model on a time variant.** The save is refused. Write the calculation in the report, where the period is known.

---

## Available variants

| Variant | Operation | Level it refers to |
|---|---|---|
| `lag` | previous period | (any) |
| `prior_year` | same period, previous year | year |
| `prior_quarter` | same place, previous quarter | quarter |
| `prior_month` | same place, previous month | month |
| `prior_week` | same place, previous week | week |
| `ytd` | running total | year |
| `qtd` | running total | quarter |
| `mtd` | running total | month |
| `wtd` | running total | week |
| `ytd_prior_year` | running total up to the same period, previous year | year |
| `yoy_growth` | same period, previous year, then difference | year |
| `yoy_growth_pct` | same period, previous year, then ratio | year |
| `trailing_n` | sum of the last N periods | (any) |
| `moving_avg_n` | average of the last N periods | (any) |

`trailing_n` and `moving_avg_n` require an explicit integer `N` from 1 to 1000. The editor suggests 12 and 30 respectively and sends the chosen value when you add the variant. The API does not supply a missing size. An update that omits `variant_n` keeps its stored value; clearing it is refused for these two kinds.

The API also accepts `lead` (next model period), `pct_change` (change divided by the previous model period's value), and `cagr` (compound growth against a corresponding period under an earlier year member). These are not choices in the canonical editor picker. For `cagr`, `variant_n` is the number of reference-year members to move back, defaulting to 1 when omitted; it is not an elapsed-calendar-year calculation. A missing counterpart, or a zero or NULL denominator, gives an empty value.

---

## Admission rules

A variant can be created on a base measure when all of the following are true. The same rules are applied when you save, when a model is imported, in Model Health, and when a report is answered.

1. The base measure reads a source column or a user-defined attribute, or is a calculated measure whose input measures belong to one fact group and work from the same default date dimension. For a calculated base, Tessallite shifts each input measure to the comparison period and then computes the calculation: last year's margin is last year's profit divided by last year's revenue. A composite measure and a measure taken from another model cannot be a base; the save is refused with a clear message. Create the variant on their input measures instead. See [What a time variant can be used for](#what-a-time-variant-can-be-used-for).
2. The base measure has a **Default date dimension**.
3. The base measure's **aggregation** allows the kind (table below).
4. For a kind that refers to a level, a time hierarchy built on that date has a level with that time unit.

| Base measure aggregation | Allowed | Not allowed, and why |
|---|---|---|
| Sum, count | Every kind | |
| Average, minimum, maximum | Every kind except `trailing_n` | A trailing sum adds up the periods' values, and a sum of averages (or of minima) is not the measure over those periods. Use `moving_avg_n` |
| Distinct count | Every kind except `trailing_n` and `moving_avg_n` | The periods share members, so their counts cannot be added or averaged. A running distinct count is allowed: each value is counted once per year, quarter, month or week |
| Semi-additive behaviour (a balance) | `lag`, the prior-period kinds, year over year | A balance has one value per period; nothing is accumulated across periods |
| Any other aggregation | The prior-period kinds, year over year, `lag`, `moving_avg_n` | A running total cannot be rebuilt from the periods' values |

For a calculated measure, apply the table to each value used in the formula. A per-row calculation counts as one value with its own aggregation. For example, a formula that uses a distinct customer count supports year to date, counting returning customers once. It cannot use a trailing sum. The drawer explains why a choice is disabled. Growth compares the finished values for the two periods. If margin rises from 40% to 60%, growth is 20 percentage points and percentage growth is 50%.

---

## Creating a variant

1. Set the base measure's **Default date dimension**. Add a time hierarchy on that date with the levels required by the comparison.
2. Open **Measures** and click **Add Time Variant**. Choose the base measure and variant type. Ineligible kinds show their reason; kinds already present show an "already added" label.
3. For `trailing_n` and `moving_avg_n`, enter the number of periods as a whole number from 1 to 1000. If you clear the suggested size, enter a new one before adding the variant. Review the suggested name and readable display name; your edits are kept if you change the variant type.
4. Click **Add**. The catalog refreshes and the variant appears as its own measure row beside the base, with the suggested name `<base>_<variant>` or the name you entered.

Once created, the variant appears in every measure surface — including the Measure Query Panel's **Add Measure** dropdown, where it shows a small label indicating the variant kind (e.g. "(ytd)"). Select it like any other measure to query it in the pivot.

### Managing variants

To remove a variant, delete its row in the Measures panel and confirm the displayed impact. Queries that referenced it will fail with an unknown-measure error.

Open the variant directly to rename it, change its format, or change the number of periods in a trailing or moving window. Enter a whole number from 1 to 1000, save, and deploy to apply the new window to reports. The variant keeps its identity. Edit the base measure to change the source column, aggregation, or data type.

### One variant, every calendar

Create each kind once. `revenue_ytd` is calendar year to date on a report grouped by the calendar hierarchy and fiscal year to date on a report grouped by the fiscal hierarchy. A second variant "for the fiscal calendar" would be a duplicate.

### What happens when you delete a hierarchy

If you delete a hierarchy that a variant depends on, the variant loses its period-boundary capability. The base measure still works, but the variant row becomes invalid and is marked with a warning. Either re-create the hierarchy or remove the variant.

---

## How variants are computed

A time comparison uses three parts: the report's cells (the base measure at the report's grouping, read from the model as your persona sees it), the list of periods of the level the report shows (read from the same model, with your row security and without the report's filters, so every period is known), and the comparison itself, calculated over the two. Filters on the period are applied last, so a report filtered to 2026 still reads 2025 for its prior-year column.

Tessallite calculates a time comparison when you run the report. An aggregate cannot supply the comparison directly. An eligible aggregate or pocket can supply the base values, while the governed source supplies the list of periods. If the router cannot prove that combining these parts gives the same result, it runs the whole comparison in one source statement. See [Time comparisons and aggregates](#time-comparisons-and-aggregates).

---

## Native period-to-date statistics and filtering

Native period-to-date variants support SUM, COUNT, AVG, MIN, MAX and exact distinct COUNT. AVG divides the elapsed sum by the non-null count of the same input. MIN/MAX use the elapsed population; distinct COUNT counts each member once across the whole elapsed population. Unsupported moving-window combinations and ambiguous business definitions still need a supported model definition.

A supported grouped period restriction is applied **after the completed figure**. For example, grouping `revenue_ytd` by the declared month and selecting March 2024 returns the January-through-March value. SQL may carry a required grouped period key internally while projecting only the requested measures. Completed-value thresholds likewise filter the completed result, such as dates whose YTD revenue exceeds 150,000.

A period filter does not have to be on the rows. A pivot with the year as a filter and the months on rows returns the year-to-date, or the prior-year value, of each month of that year: the figure is still calculated over every year and the asked year is shown afterwards. A filter on several values works the same way (two years with only months on rows): each row is that month of both years, and the figure is calculated for the periods the filter keeps, as described under "Periods chosen by a filter".

A period figure can be sorted by a total, for example the top ten months by `SUM(revenue)` with `revenue_ytd` alongside. The sort and the row limit apply after the asked period.

A filter on another date of the same record, such as a ship date or a due date, limits which records count; it does not move the figure's period. A time field that belongs to a different calendar, such as a customer's birth year, can be a grouping next to the figure's own period (birth year and sale month together). On its own it gives the figure no period to be calculated for, and the request is refused with that explanation.

A filter that selects displayed periods can still benefit from acceleration, even when the period appears only in the filter. For example, if you select 2022 and ask for prior-year sales, Tessallite must retain the 2021 sales for the calculation. The router must verify that the selected periods, comparison periods, base statistics and access rules give the same result as the governed source query.

Persona defaults, row security and declared population restrictions remain **inside the calculation**. A different date axis is not substituted for the figure's declared axis. A request whose period identity cannot be represented safely receives a diagnostic rather than a partial-period value.

Supported scalar formulas compose completed operands, preserving every requested alias and position. Ratios and conditionals keep the authored NULL and denominator policy; adding an operand as another output column does not change the calculation.

---

## Period-to-date variants restart at the parent period

A to-date variant accumulates inside one parent period and restarts at the next: January's `mtd` covers only January, and `ytd` for early January is small. "Parent period" is the member of the hierarchy level the kind refers to. On a week hierarchy the year above the week should be the week-numbering year, so that a week is never split across two years.

---

## Time comparisons and aggregates

No time comparison is stored in an aggregate, and a request to put one in an aggregate definition is refused. Leave it out of the aggregate definition.

**How Tessallite combines the parts.** Consider a report showing revenue by region and month alongside prior-year revenue. Tessallite can obtain the revenue for each region and month from stored measure statistics in an eligible aggregate or calculate it from raw records in an eligible pocket. It then uses the periods from the governed source to calculate prior-year revenue. The `composite` route explanation identifies which aggregate or pocket supplied the report values.

What this means in practice:

- **The result stays the same.** The router uses this route only when it can prove that the result matches the governed source query.
- **The period list comes from the source.** Even when the base values are available locally, Tessallite reads the calendar members needed for the comparison from the source.
- **Your access applies to both parts.** Your persona's fields, default filters and row security apply to the base values and to the period list. The router applies the stored result's freshness and invalidation rules and reports its refresh time.

**When the whole comparison runs on the source.** If the router cannot prove the parts give the same answer, it runs the complete comparison on the source. Examples include these cases.

- comparisons that divide or average: `yoy_growth_pct`, `pct_change`, `cagr`, `moving_avg_n`, and any to-date total of an average measure;
- comparisons of a distinct-count or semi-additive (balance) measure;
- a report that divides or multiplies a time comparison, or filters on a grouped value (`HAVING`);
- a report whose persona field list leaves out a level of the time hierarchy or its date;
- a source whose text, empty-value or overflow behaviour differs from Tessallite's working area, or whose text columns have their own collation;
- a report for which neither an eligible aggregate nor an eligible pocket can supply the required base values.

What you can do:

- Define an aggregate that holds the base measure at the grain of the report, including every period field of the hierarchy the report shows. See [Configure aggregates](configure-aggregates.md).
- Use population filters such as a region to limit the records counted. A filter selecting a displayed period still keeps the earlier periods needed for the comparison.

---

See [Known limitations: Time variants: partial and sparse windows](../concepts/known-limitations.md#time-variants-partial-and-sparse-windows) for the current constraints.

---

## Worked example — rolling 6-month average NPS score

Suppose a **customer onboarding** model records one row per customer application, with a `nps_score` and a `survey_date`. Its base measure `avg_nps_score` uses **Average** on `nps_score`. The model has one month member for every month in the reporting range.

**Goal:** average the monthly NPS averages over up to six consecutive model months. Each month has equal weight in this moving average; it is not the average of all applications pooled across six months.

### Step 1 — Create a date hierarchy on `survey_date`

1. Open **Hierarchies** and click **Generate Date Hierarchy**.
2. Select the `survey_date` date column and the **Year > Month > Day** (`y_m_d`) template. An expression-based standard hierarchy needs no calendar alias.
3. Create the hierarchy. Its generated year and month dimensions are `survey_date_year` and `survey_date_month`.

### Step 2 — Link the base measure to the hierarchy

1. Open `avg_nps_score` in **Measures**.
2. Set **Default date dimension** to `survey_date` and save.

The date is the authority. The hierarchy supplies its period levels; a hierarchy selection cannot replace the base measure's Default date dimension.

### Step 3 — Create the moving-average variant

1. In **Measures**, click **Add Time Variant** and choose `avg_nps_score` as the base.
2. Choose **Moving Average (N)** and set **N = 6**.
3. The suggested name is `avg_nps_score_moving_avg_n`. For this example, rename it to `avg_nps_score_moving_avg_6` and review the display name.
4. Click **Add**. The variant appears as its own measure row.

### Step 4 — Query the variant

Through a BI tool connected to the Tessallite gateway, group by both year and month so each row identifies one month:

```sql
SELECT "survey_date_year", "survey_date_month",
       "avg_nps_score_moving_avg_6"
FROM "customer_onboarding"
GROUP BY "survey_date_year", "survey_date_month"
ORDER BY "survey_date_year", "survey_date_month"
```

### What Tessallite does behind the scenes

The governed source query calculates each month's base average, then averages the non-NULL monthly values in the six calendar months ending at each output month. The first months use partial windows. Missing months never extend the window. See [Known limitations: time variants](../concepts/known-limitations.md#time-variants-partial-and-sparse-windows). No calendar join or second calculation engine is added by the variant.

### When to use this vs. a filtered measure

The rolling-window variant produces a **trend line** — one smoothed value per time period. It does not produce a single number.

If what you need is a single KPI value like "average NPS in the last 6 months", use a regular base measure query with a date filter instead:

```sql
SELECT AVG("nps_score")
FROM   "customer_onboarding"
WHERE  "survey_date" >= CURRENT_DATE - INTERVAL '6 months'
```

Use the rolling variant when you want to **plot** the trend; use a filtered query when you want a **single scorecard number**.

---

## Troubleshooting

| Message | Meaning | What to do |
|---|---|---|
| "'...' compares by year. No time hierarchy built on this measure's Default date dimension has a level whose time unit is 'year'." | The kind refers to a level that no hierarchy on the measure's date has. | Add a level with that time unit to a hierarchy built on that date. |
| "Measure '...' is aggregated as an average (avg). 'Trailing N' adds up the values of several periods ... Time comparisons allowed for this measure: ..." | The base measure's aggregation does not allow this kind. | Choose one of the kinds the message lists (for an average: `moving_avg_n`). |
| "Time-comparison measure '...' compares by quarter, and the hierarchy '...' has no quarter level at or above the level shown, so it has no value at this level of detail." | The report is grouped by a hierarchy without that level, or above it. An Excel PivotTable does not show this message: it draws the report with the measure's cells empty. | Group by a hierarchy that has the level, at that level or below. |
| A comparison is blank after filtering. | The filter keeps several periods and the comparison needs one period or an unbroken run. | Choose one period or an unbroken run, or show the period on the report. |
| A comparison is blank for a repeated level. | A level is shown without the levels above it (a month without its year). | Add the levels above it to the report. |
| A comparison is blank for an ambiguous counterpart. | A level of the hierarchy gives no way to match its periods with those of an earlier year, or a period's comparison value is empty, inconsistent or shared with another period of the same parent. | Set the level's key format or comparison value (see [Define Hierarchies](define-hierarchies.md#comparison-value)), then deploy. |
| "The period fields on this report (...) do not all belong to one hierarchy built on that date." | The report mixes levels of two hierarchies. | Use period fields of one hierarchy. |
| "Time-comparison measure '...' needs a date field on the report." | The report has no period of the variant's date: no field in its grouping and no period chosen in a filter. | Group by a period of that date (in Excel, put its year or month on Rows or Columns), or filter the report to a period of a hierarchy level. |
| "The time field '...' is built on a different date or calendar than the period figure '...'." | The report has a period, but of another date than the one the variant works from. | Add a period of the variant's own date; the other time field can stay as an ordinary grouping. |
| "A time comparison of '...' is not supported: a composite or cross-model measure combines facts across models or calendars ..." | A time variant was asked for on a composite measure or a measure taken from another model. | Create the variants on the input measures of that measure. |
| "Measure '...' is a calculated measure whose input measures use different Default date dimensions (or span more than one fact group) ..." | A calculated base combines inputs that do not share one fact group and one default date dimension. | Align the inputs on one fact group and one default date dimension, then add the variant. |
| "A calculated measure of the model cannot read a time variant ('...') ..." | A calculated measure defined in the model names a time variant. | Write the calculation in the report: a SQL expression over the aggregates, or a calculated measure in Excel. |
| "'...' is a time comparison. It is calculated from the periods of its base measure and has no rows of its own ..." | Detail rows were asked for a time variant. | Ask for the detail rows of the base measure, for the period the figure was read from. |
| "... works from the Default date dimension of '...', which is not set." | The base measure has no default date dimension, so its variants have no date. | Open the base measure and set its **Default date dimension**, then deploy. |
| "The hierarchy '...' is not built on the Default date dimension of '...'." | The hierarchy chosen for the variant has another period date than the base measure's default date dimension, or declares none. | Choose a hierarchy whose period date is that date (or a calendar table joined to it), or leave the hierarchy empty. |
| "That date is not available with your current access ..." | Column security withholds the column of the base measure's default date from the persona. A persona's dimension list does not withhold it. | Remove the restricted data tag from that column for the persona. |
| "A measure named '...' already exists in this model." | A variant with this name was previously created, or another measure uses the same name. | Delete or rename the conflicting measure, then try again. |
| A `trailing_n` or `moving_avg_n` value is blank. | The window contains no values for this group. See [Known limitations: time variants](../concepts/known-limitations.md#time-variants-partial-and-sparse-windows). | Compare the base values with the model's hierarchy members. Declare and verify the intended population if every calendar period is required. |

---

## Pitfalls

- **Creating one variant per calendar.** One variant follows whichever hierarchy the report uses. A fiscal copy of a year-to-date variant is a duplicate.
- **Expecting a quarter or a week the hierarchy does not have.** A comparison never works a period out from the date. Quarter to date needs a quarter level in the hierarchy on the report.
- **Showing a month without its year.** Each row then holds that month of every year, and a time comparison has no value there.
- **A trailing sum on an average.** Use the moving average: it is the average of the periods' values.
- **Reading an empty cell as zero.** Empty means there is no period to compare with.
- **Unique period keys with nothing declared.** Keys such as `2025-01` that never repeat give empty prior-year figures with a note. Declare the level's key format or comparison value.
- **Expecting the report's date to choose the variant's date.** A date on the report only groups. Which date a variant is calculated over is the base measure's default date dimension, whatever the report shows.
- **Putting variants of one base measure on calendars of different dates.** One base measure has one date. For a second date (settlement beside business date) create a second base measure with its own default date dimension and build its variants on a hierarchy of that date.

---

## Related

- [Define Measures](define-measures.md)
- [Configure Calendar Table](configure-calendar-table.md)
- [Associate Calendar with Dimensions](associate-calendar-with-dimensions.md)
- [Calendar Types](../concepts/calendar-types.md)
- [Use the AI optimiser](use-the-ai-optimiser.md)

---

← [User-Defined Attributes](define-user-defined-attributes.md) | [Home](../index.md) | [Understanding Window Functions →](window-functions.md)
