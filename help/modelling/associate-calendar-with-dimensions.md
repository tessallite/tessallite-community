---
title: "Associate Calendar with Dimensions"
audience: modeller
area: modelling
updated: 2026-12-11
---

## What this covers

When you add a date or timestamp dimension to a model, Tessallite offers to associate it with a calendar table. This association is **optional** for standard, fiscal, ISO Week, and Thai Buddhist time variants: a time variant reads its periods from the levels of a time hierarchy built on the measure's date, and a hierarchy generated from the date column supplies those periods without a calendar table. The published calendar sets the spacing of rolling windows. Calendar association is required only when you need Retail periods, Hijri periods, dense date enumeration, custom period columns, coverage checks, or calendar dimension aliases.

This article explains the calendar association dialog, when to create aliases, and how the association interacts with time variants.

---

## Before you start

- The dimension must reference a date or timestamp column. Non-date dimensions do not show the calendar association dialog.
- A calendar table is only needed if you require Retail periods, Hijri periods, dense date enumeration, custom period columns, coverage checks, or calendar dimension aliases. For standard, fiscal, ISO Week, or Thai Buddhist time variants, generate a time hierarchy from the date column instead; no calendar table is required. See [Configure Time Variants](configure-time-variants.md).
- If you do want to associate a calendar table, at least one must be registered on the model's data source. See [Configure Calendar Table](configure-calendar-table.md).

---

## When the dialog appears

The calendar association dialog appears when:

1. You add a new dimension whose source column is a date or timestamp type.
2. You edit an existing date dimension and change its source column.

Tessallite detects the data type from the source column metadata and shows the calendar dropdown automatically.

---

## Reading the calendar dropdown

The **Add calendar join** picker lists registered calendars on the source that are available to join to the selected date. Each entry shows the calendar table name and its type (Standard, Fiscal, ISO Week, etc.).

Select a calendar and save the dimension to join its date column to the calendar's declared date key. Choose **Do not add a join** to save the dimension alone. The dialog lists current joins above the picker. Use the **Joins** editor to remove or replace an existing relationship. If the source has no registered calendars, choose **Generate new** or **Bind existing** in [Configure Calendar Table](configure-calendar-table.md) first.

A calendar needs one row per join key. Tessallite checks for duplicates when you add the join and when you publish the model. If the source does not answer while you publish, the model is still published and the check is skipped. A date joined to a timestamp calendar key matches by day, so that calendar needs one row per day.

For several dates, use **Hierarchies → New → Date intelligence**. Select the calendar and the date columns yourself, then click **Set Up Selected**. Unselected dates are left alone. A date with a calendar join and no hierarchy is still eligible. Date intelligence can reuse a join declared one-to-one or a join that declares the calendar as the one side.

Standard, ISO Week and Thai Buddhist hierarchies can use a calculated date. If the hierarchy joins to a calendar table for its period keys, select a physical date column. If a calendar edit names an older hierarchy based on a calculated date, use a physical date for that calendar-table hierarchy or keep the calculation in a separate hierarchy.

---

## When to use an alias vs the table directly

### Direct use

When a calendar table is used by exactly one date column in the model. Example: you have one fact table with one `order_date` column, and one standard calendar. The join from `order_date` to `calendar.date_key` is unambiguous.

### Alias required

When the same calendar table serves multiple date columns. Example: your fact table has both `order_date` and `ship_date`, and both need the standard calendar. If both dimensions join to the same `calendar` table, the query router cannot distinguish which join path belongs to which dimension. Creating an alias — `order_date_standard` and `ship_date_standard` — gives each path a distinct identity.

The first date can join the registered calendar directly. Each additional date gets a separate alias. Select **Create alias** to give a date its own named calendar alias.

---

## Naming aliases

Use the pattern `<fact_column>_<calendar_type>`:

| Fact column | Calendar type | Alias name |
|---|---|---|
| `order_date` | Standard | `order_date_standard` |
| `ship_date` | Standard | `ship_date_standard` |
| `fiscal_close_date` | Fiscal | `fiscal_close_date_fiscal` |

Consistent naming makes the model self-documenting and avoids confusion when reading the lineage graph.

---

## Manage hierarchy levels

Use the **Hierarchies** panel to create and edit date hierarchies. The calendar selector associates a dimension with a calendar; hierarchy levels are managed in the hierarchy tools.

---

## Worked example

A sales fact table has a date column `order_date`. You want year-to-date revenue on the standard calendar and on a fiscal year that starts in April.

### Without calendar tables

1. **Set the measure's date:** On the `revenue` measure, set **Default date dimension** to `order_date`. Every time variant of `revenue` is calculated over this date.

2. **Generate the time hierarchies:** In the Hierarchies panel, generate two date hierarchies from `order_date` with the grain Year / Quarter / Month / Day:
   - `Standard Calendar` — calendar type: standard.
   - `Fiscal Calendar` — calendar type: fiscal, fiscal year start month: April.

   Each level of a generated hierarchy is a field calculated from `order_date`, with its time unit set. These fields give every row of the model its year, quarter, month and day.

3. **Create the time variant:** On the `revenue` measure, create one `ytd` variant, `revenue_ytd`. On a report grouped by `Standard Calendar` it gives calendar year to date; on a report grouped by `Fiscal Calendar` it gives fiscal year to date.

The periods are the members of the hierarchy levels, as the rows of your model hold them. The calendar type determines the generated level fields and the spacing of rolling windows. See [Configure Time Variants](configure-time-variants.md#a-period-is-what-your-hierarchy-says-it-is).

### With a calendar table (for Retail, Hijri or dense enumeration)

1. **Create the calendar table:** In [Configure Calendar Table](configure-calendar-table.md), choose Generate new and select Retail calendar and the 4-5-4 pattern to create `calendar_retail` with the default NRF pattern. You can also generate 4-4-5 or 5-4-4. For other periods, choose Bind existing and map the date and period columns of your own source calendar. Time variants follow the members of the hierarchy built from those columns.

2. **Join it to `order_date`:** Edit the `order_date` dimension. In the calendar dropdown, select `calendar_retail`. No alias is needed while only one date uses this calendar.

3. **Create the hierarchy:** Use **Hierarchies → New → Date intelligence**, select `calendar_retail` and `order_date`, and click **Set Up Selected**. The hierarchy's levels are the calendar table's period columns.

4. **Use the time variant:** The same `revenue_ytd` gives retail year to date on a report grouped by the retail hierarchy, because its periods come from the calendar table's rows.

---

## Related

- [Configure Calendar Table](configure-calendar-table.md)
- [Calendar Types](../concepts/calendar-types.md)
- [Configure Time Variants](configure-time-variants.md)
- [Dimension Aliases](dimension-aliases.md)

---

← [Configure Calendar Table](configure-calendar-table.md) | [Home](../index.md) | [Multi-Calendar Best Practices →](multi-calendar-best-practices.md)
