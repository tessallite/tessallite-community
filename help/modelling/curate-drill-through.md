---
title: "Curate drill-through"
audience: modeller
area: modelling
updated: 2026-10-08
---

## What this is

Every plain measure has a drill-through set the moment it is saved. An empty set returns the model's default columns, or, when the model has none, every attribute of the model that goes with the measure (see "Which columns the detail rows show" below). Curation lets the modeller change that in four directions:

1. **Detail columns** — narrow the column projection (hide PII, hide internal IDs, hide noise).
2. **Joined dimensions** — add model dimensions or calculated fields alongside the measure’s detail rows.
3. **Source-table override** — select detail columns from another table at the measure’s grain.
4. **Row-limit override** — cap the page size at something other than the default 1 000.

This page covers each control, the validation rules that protect the analyst, and worked examples.

---

## Where to configure

Modellers can view and edit the drill-through configuration. Report users see the detail columns returned for their persona.

Open the **Measures** drawer. Every plain measure row has an expand chevron (▸). Click it to reveal the **Drill-through configuration** sub-row.

The curation editor is available on measures with a source table. For a calculated measure, the [drill-through drawer](drill-through.md) can show the contributing base measures individually.

![Drill-through configuration sub-row, with the source override, join-path picker, detail columns, joined dimensions, and row-limit override.](../assets/screencaps/drill-through-curated-editor.png)

*Figure 1 — The curation editor expanded under a measure row. Empty fields fall back to the defaults documented above.*

---

## Which columns the detail rows show

**The idea.** A drill-through answers "which rows made up this number?". The rows come from the measure's own table; the question a modeller has to settle is which columns of those rows the analyst sees. Too few and the rows cannot be told apart; too many and the useful columns are lost among internal ids, audit timestamps and personal data.

**One rule, three steps.** Tessallite decides the columns from the first of these that is defined:

1. **The measure's own column set.** The detail columns and joined dimensions you choose on the measure (this page).
2. **The model's default columns.** One ordered list of dimensions for the whole model, used by every measure that has no column set of its own.
3. **The model's attributes that go with the measure.** When neither is defined: every dimension of the model that can be listed beside a row of the measure's table, ordered by name. That is the dimensions on the measure's own table and on the tables it looks up, where every join on the way is declared many-to-one or one-to-one from the measure's side (a payment has one merchant, one country, one calendar day). It is the same set of fields an analyst can put on a report with that measure, as far as their persona allows. Left out: a dimension reached through a join that can repeat the measure's rows (a payment has many line items) or whose join has no declared cardinality, because the rows would no longer add up to the number; a dimension with no join path to the measure; a dimension on a column you marked hidden; and an invalid dimension. On a model with many dimension tables this is a wide answer. Set a model default, or a column set for the measure, when a shorter list serves the analyst better.

The measure's value is always added as the last column, one value per row, so the rows add up to the number that was clicked. To enable signed continuation, include every primary-key component in the visible detail columns. If the complete key is absent, the product keeps the chosen columns and returns a bounded first page without a continuation token.

**No hierarchy decides the columns.** The model's hierarchies play no part in which columns the detail rows have. A model with five calendars and a geography hierarchy gets the same detail columns as a model with none.

**When a double-click steps down instead.** Detail rows are one of two answers to a double-click on a number in Excel. When the cell sits on exactly one hierarchy above its lowest level (a month of a calendar), the answer is the next level of that hierarchy: one row per child (the days of the month) with the measure's value, and the column rule on this page is not used. The detail rows are the answer when the cell is at the lowest level of its hierarchy, on plain fields only, or on the Grand Total, and when two or more hierarchies on the cell could each be stepped down: Tessallite then does not guess, and never picks a hierarchy by its name or position. The web panel and Excel add-in can request and export detail rows directly at any level. Full export needs a continuation key when more than 10,000 rows match.

**Personas.** The detail rows are read from the caller's own persona model. A column the persona's model does not contain is left out of the answer; the rest of the rows are returned. A persona that is limited to a list of dimensions gets the columns that are on its list. Whether the measure's value may be read is decided by the persona's list of measures, as on any report. When none of the detail columns is in the person's persona model there is nothing to list, and the person gets a message that says so (it names no column) instead of rows: add a column they can see to the measure's column set or to the model default. Nothing else has to be configured per persona.

**Where each client uses it.** Double-clicking a number in an Excel PivotTable (when the answer is detail rows), the detail panel under the web query grid, and the drill-through API all return the same columns for the same measure.

### Model default columns

Set them once for the model: open any measure's **Drill-through configuration**; under the measure's own settings is **Model default**. Choose the dimensions in the order the columns should appear and select **Save default**. The list applies to every measure of the model that has no detail columns of its own, takes effect for report users when the model is deployed, and travels with the model in exports and imports. Deleting a dimension removes it from the list.

Choose dimensions that are meaningful for every measure: the transaction id, the date, the customer, the product. A dimension that cannot be reached from a measure's table makes that measure's drill-through fail; give such a measure its own column set.

### A worked example

A payments model has two measures on `payment_transaction`: `base_amount` and `fee_amount`, and 55 dimensions on that table.

- Nothing is configured. An analyst double-clicks a `base_amount` cell in Excel and gets the first 1,000 contributing transactions with all 55 attributes, by name, and `base_amount`. Correct, but wide.
- The modeller sets the **Model default** to `payment_id`, `business_date`, `customer_id`, `merchant_name`, `country_code`. Both measures now return those five columns and the measure.
- Fee analysts need the pricing plan. The modeller opens `fee_amount`, chooses the detail columns `payment_id`, `business_date`, `pricing_plan`, and saves. `fee_amount` returns those three; `base_amount` still returns the model default.
- A persona that is not allowed `merchant_name` drills `base_amount`: four columns come back, without the merchant.

### Pitfalls

- Leaving everything empty on a wide fact table. The fallback is complete, not curated; set a model default.
- Putting a dimension in the model default that only one table can reach.
- Expecting a hidden column to appear. A hidden column is left out of the fallback; name it in a column set if the analyst should see it.
- Expecting the choice to take effect before the model is deployed.

---

## Detail columns

Pick the columns the analyst should see when they drill into a cell. The picker lists the dimension-backed columns on the source fact table; selected entries become the SELECT projection.

- **Empty selection** (and no joined dimensions) means the measure has no column set of its own: the model's default columns are used, and without those every attribute of the model that goes with the measure.
- Only columns that are exposed as a dimension on the model can be projected — drill-through runs through the semantic layer, so a raw column with no dimension over it is not selectable. Curate from the dimension-backed column set the editor lists.
- Columns that exist on the model but on a *different* table are rejected at save time with `DRILL_DETAIL_COLUMN_OFF_TABLE`, even if the override source points elsewhere — the projection list is always validated against the table that will actually be read.

**Pick the columns the analyst would name themselves.** Internal IDs, audit timestamps, and `created_by` columns rarely answer the analyst's "which rows made up this number" question; they push the useful columns off the right edge of the drawer. Tighten ruthlessly.

---

## Joined dimensions

Use **Joined dimensions** to add a model field such as Product Category to the order-line detail. A category can sit two joins away, through Product. Calculated dimensions and dimensions backed by a user-defined attribute are available here too.

- Each dependency needs a unique path from the measure’s table. Every hop must be declared many-to-one or one-to-one in that direction so the measure appears once per contributing row. Tessallite trusts what you declare. If the data does not keep to it, the detail rows repeat, as they would in the database; the Population governance banner reports such a join after publishing.
- The detail grid uses the published dimension name. For a configured physical column that carries several dimensions, it uses the first one available to the caller.
- Report users receive only fields that bind over their persona model. A calculation that reads a withheld column is unavailable to that persona. Publish the model to make the new curation available to reports.

## Source-table override and join path

The measure’s backing table supplies the default detail columns. Select an override when the required columns are on another table and the link preserves one row per measure value. For example, an order can look up one customer. A measure of line amounts can show line details from its own table.

The picker lists eligible paths of up to four hops. It shows their direction and cardinality from the measure’s table, so a lookup is labelled many-to-one. A single eligible path is selected automatically. Choose a path when several are available. If no path qualifies, select a different table or review the joins.

An override that repeats a measure value is refused when you save. A published configuration with an expanding path is also refused when someone drills. For example, showing an order amount beside each of its five line items would repeat that amount five times. Use a line-level measure for that view.

Moving a measure to a field on another table resets its table override, detail fields and join path. The page-size setting is kept. Review the configuration before publishing the moved measure.

---

## Row-limit override

Per-measure cap on page size. Empty falls back to the global default (currently 1 000; max 10 000). Use this when:

- The fact is so wide that 1 000 rows × 100 columns swamps the browser. Drop to 250.
- The fact is so narrow that bumping to 5 000 rows per page improves the analyst's flow.

Negative values, zeros, non-integers, and anything above 10 000 are rejected before the save fires — both in the editor and by the server, so a value the runtime would otherwise clamp is never silently accepted.

---

## Reset to defaults

The **Reset to defaults** button clears every curation choice and returns the measure to the model default, or to the eligible model attributes when there is no model default. The implicit drill-through row is preserved — the measure never loses drill-through entirely.

The editor confirms before resetting because the change is destructive: previous curations are not retained as a draft.

---

## Best practices

| Situation | Curation choice | Why |
|---|---|---|
| Fact has 60+ columns including audit metadata | Detail columns: only the 8 the analyst would name | Wider drawers force horizontal scroll and hide the answer |
| Fact stores `customer_id`, dimension stores `customer.name` | Joined dimensions: add `customer` | Surrogate keys are not an answer to "which customer?" |
| Analyst wants line items | Drill a line-level measure | Each line carries its own value |
| Fact has 10M+ rows; analyst rarely needs > 250 in a session | Row-limit override: 250 | Smaller payloads, faster TTFB, same investigative power |

---

## Business examples

**Retail cohort analysis.** `revenue_sum` on the `sales` fact. Modeller curates: detail columns `order_id, store_id, region, ts, gross, net`; joined dimensions `product_category` and `product_season`; no source override. An analyst drills into Q3 / EMEA and immediately sees the line-level revenue with the product category the row belongs to — no follow-up query.

**Finance transaction audit.** Curate the cash movement measure on journal lines. Add the line memo, debit or credit indicator, and counterparty code. Auditors can drill from a month and account to the journal lines contributing to that cell.

**Multi-hop logistics.** A delivery points to a route and the route points to a carrier. Add Carrier and a calculated route label as joined dimensions. Each delivery keeps its own row and shows both fields when the caller can use them.

---

## Validation error reference

Stable error codes returned by the PATCH endpoint. Frontends and integrations should branch on the code, not the message text.

| Code | Cause |
|---|---|
| `DRILL_NO_SOURCE_TABLE` | Override source removed without a fallback; the measure has no resolvable fact table |
| `DRILL_DETAIL_COLUMN_OFF_TABLE` | Detail column belongs to a different table than the source (or override) |
| `DRILL_DIMENSION_NOT_IN_MODEL` | Joined dimension id does not belong to this model |
| `DRILL_DIMENSION_MULTIPLIES_MEASURE` | A joined field has no unique path that preserves detail rows |
| `DRILL_EXPANDING_OVERRIDE_MULTIPLIES_MEASURE` | The selected override path cannot preserve one row per measure value |
| `DRILL_COMPOSITE_HAS_NO_ROWS` | The composite measure has no detail rows of its own |
| `DRILL_SOURCE_TABLE_NOT_IN_MODEL` | Override source table id does not belong to this model |
| `DRILL_OVERRIDE_NO_JOIN_PATH` | Override is set but no join path was provided, and the number of candidate paths is not exactly one (zero or several); or a provided join path references unknown joins or is not a contiguous chain from the source table |
| `DRILL_DETAIL_COLUMN_NOT_PROJECTABLE` | Detail column belongs to the effective table but has no dimension defined over it, so it cannot be projected through the semantic layer — create a dimension for the column first, or drop it from the selection |

---

## Permissions

Modellers view and change curation. When a report user opens a drill, the returned rows and columns follow that user's persona, row security and column security.

## Related

- [Drill-through](drill-through.md) — the analyst-side workflow
- [Define measures](define-measures.md) — where measures and their source columns come from
- [Define joins](define-joins.md) — the joins the source-override picker walks

---

← [Drill-through](drill-through.md) | [Home](../index.md) | [Set a Query Target →](set-a-query-target.md)
