---
title: "Dimension Aliases"
audience: modeller
area: modelling
updated: 2026-04-26
---

## What this covers

Dimension aliases are how Tessallite handles one physical dimension table that participates in the same fact under more than one business role. This article explains the concept, the trade-offs, and the practical mechanics — when to use aliases, when not to, how the unified table editor works, and how aliases interact with the calendar and time-variant measures.

---

## What an alias is, and why this pattern exists

A row in the fact table often references the same dimension table multiple times. An order has a *merchant city* and a *payment city*, but both columns join to the same `cities` table. A flight has an *origin airport* and a *destination airport* — both rows in `airports`. Without aliases you have to either:

- duplicate the physical table, which doubles the storage and breaks the single source of truth; or
- pick one role and forfeit the others, leaving valid analytical questions unanswerable.

A dimension alias gives the modeller a third option: register the same physical table multiple times under distinct logical roles. Each alias carries its own joins, dimensions, and display name. Queries can group on each role independently. The physical table is unchanged — only the model's view of it is.

In dimensional modelling, this is the standard way to show that one lookup table is being used in several roles. In Tessallite specifically, every `ModelTable` row carries an `alias` field; when you have a single role, the alias is just an identifier; when you need multiple roles, the alias becomes the natural key the catalog, joins, and dimensions all key off.

---

## When to use an alias — and when not to

Use a dimension alias when:

- The same physical table is referenced from multiple foreign keys on the fact, and each reference has business meaning that should appear independently in queries (orders fact with merchant + payment cities, sales fact with order date + ship date, flights fact with origin + destination airports).
- You need to filter, group, or join differently per role (e.g. "EMEA merchants" is meaningful; "EMEA cities" is not).
- A model carries more than one calendar — fiscal and Gregorian, for example — and individual measures need to pin to a specific calendar.

Do **not** alias just because:

- You want a different display name. The display name is a separate field on the existing table; rename without aliasing.
- Two columns happen to be the same physical type. A `country_id` and a `region_id` both joining to a `geo_codes` table is one role unless the analyst genuinely needs both roles in the same query.
- You're trying to model a slowly changing dimension. SCD-Type-2 has its own treatment (versioned rows, effective dates) — aliasing is orthogonal.

A model with too many aliases ages badly: the catalog grows, naming discipline slips, and analysts struggle to remember which alias is which. Add an alias only when an actual analytical question requires it.

---

## How aliasing works under the hood

Every `ModelTable` row has a `physical_name` (the source table) and an `alias` (the logical role inside the model). Two `ModelTable` rows in the same model can share a `physical_name` but each must have a distinct alias. Joins, dimensions, and the published catalog all key off the alias, not the physical name. Renaming an alias updates every dimension and measure that references it because they store the row's id, not its alias string.

When you create an alias, Tessallite copies the column metadata (display names, descriptions, hidden flags, data types) from the sibling alias of the same physical table so the new role starts from a sensible default rather than a blank catalogue. User-defined attributes are not copied — their formulas reference specific physical columns and need explicit redefinition under the new alias if you want them in the new role.

The published catalog namespaces dimensions and columns by alias: a query that asks for `merchant_city.name` resolves only on the merchant role; a query that asks for `payment_city.name` resolves only on the payment role. This applies uniformly to the Measure Query panel, the Pivot grid, the Excel/JDBC interfaces, and aggregates.

---

## Before you start

- The source must already be added to the project. See [Add a data source](add-a-data-source.md).
- The physical table you want to alias must be added to the model at least once. See [Add tables to a model](add-tables-to-a-model.md).

---

## Create a second alias

1. Open the **Sources** panel in Model Builder.
2. Expand the source whose dimension you want to reuse.
3. On the dimension row (any non-fact table), click the **Create alias** icon (the clone icon next to the edit pencil).
4. Enter a new **Alias** — lowercase, digits, underscores; must be unique within the model. The default **Display name** mirrors the alias and is what BI tools show; edit it if you want a friendlier label.
5. Click **Create**. A new `ModelTable` row is added pointing at the same physical table, and the column metadata of the sibling alias is cloned onto the new alias automatically.

Aliases are independent: each carries its own display name, description, and join configuration. The original table stays unchanged.

---

## Edit a table — the unified dialog

Click the **Edit** pencil on a table row in the Sources panel or on its canvas node to open the **Edit table** dialog.

![The Edit table dialog showing table settings.](../assets/screencaps/edit-table-dialog-general.png)

- **Table Details** lets you save changes to the alias, display name and table type. After changing an alias, review any suggested attribute names. You can apply the names, keep the existing names or revert the alias. If a rename or revert fails, the dialog shows the reason and keeps your edits available for retry.

- **Classification** shows each attribute's declared role. Change the roles and select **Save classification** to apply them.

![The column settings for display names, key flags and visibility.](../assets/screencaps/edit-table-dialog-columns.png)

- **Business Description** lets you edit each physical column's display name, description, key flag and visibility. **Save** submits the edited columns. If one fails, the remaining edits stay in the dialog. **Sync columns from source** rediscovers columns and adds new columns to the registered occurrences of that table.

![The Attributes tab showing the catalogue of physical columns and the user-defined-attribute editor with a function picker and Validate action.](../assets/screencaps/edit-table-dialog-attributes.png)

- **Attributes** — the catalogue of physical columns and user-defined attributes. Add or edit a UDA from the form here; the function picker inserts a template, and **Validate** runs the expression against the live source before saving. UDAs become first-class columns of the alias they're defined on; they do not leak into sibling aliases.

Switching tabs or refreshing the table's data preserves unsaved edits. Use the **Create alias** icon in the table list to add an alias.

### Open the same dialog from the canvas

Click a table's name on the canvas to open the same dialog. You can edit the table without looking for it in the Sources panel.

---

## Joining each alias independently

After creating a second alias, open the **Joins** panel. Each alias appears as its own node, picking up the alias label rather than the physical name. Add a join from the fact table to each alias, mapping the appropriate fact column — for example, `fact.merchant_city_id → merchant_city.city_id` and `fact.payment_city_id → payment_city.city_id`. Dimensions on each alias then group and filter independently in queries.

Each alias needs its own join. You can edit a draft with an unjoined alias, but the model is invalid and deployment is blocked until you add the missing join.

---

## Calendar tables are also aliases

In **Sources → Calendar**, choose **Generate new** or **Bind existing** and enter the calendar name you want in the model. Either choice registers a calendar without assigning date columns. You can use **Create alias** on either kind of calendar, following the steps above. For example, create `order_dates` and `delivery_dates`, then join each to its own fact date column. The aliases share the source table; their names and joins are independent. Naming the model calendar or an alias does not rename the source table.

A time variant takes its periods from the time hierarchy on the report, never from a setting on the measure. A calendar table is one way to build such a hierarchy: its year, period and week columns become the hierarchy's levels. See [Configure Time Variants](configure-time-variants.md).

### Which calendar a time variant follows

A measure has no calendar of its own. Year to date on a report grouped by the fiscal hierarchy is fiscal year to date; the same measure on a report grouped by the standard calendar hierarchy is calendar year to date. To compare a measure by two calendars, build a hierarchy for each on the measure's date and put the one you want on the report.

1. Give the base measure its **Default date dimension** (Measures, **Edit**).
2. Build each calendar as a time hierarchy on that date: generated from the date column, or built on a calendar table that is joined to it.
3. Add the time variants. They work with every hierarchy built on that date.

The calendar type shown on a hierarchy describes it; it does no calculation.

---

## Naming conventions and best practices

- Use lowercase, digits, and underscores — same rules as snake_case identifiers. Avoid spaces and punctuation.
- Prefer **role-prefixed names**: `merchant_city`, `payment_city`, `order_date`, `ship_date`. Do not embed the physical table name in the alias; it adds noise without communicating role.
- The **display name** is the human label — feel free to title-case it (`Merchant City`); the alias stays in snake_case.
- Calendar aliases are auto-sequenced: `calendar`, `calendar_2`, `calendar_fiscal`, etc. Override at create time if you want a domain-specific name.
- Keep aliases purposeful. If you find yourself with `cities_1`, `cities_2`, `cities_3`, the model has lost role semantics — pause and rename to the actual roles.
- Aliasing the fact table is rarely correct. If you think you need to, you probably want a separate model, a bridge table, or a hierarchical measure instead.
- When a UDA exists on the original alias, recreate it on each new alias only if the analytical question on that role actually needs it. Copying every UDA forward is a smell.

---

## Common pitfalls

- **Forgetting to add the second join.** If deployment reports that an alias has no join, open the Joins panel. Connect the named alias to the correct fact column, save the model and deploy again.
- **Reusing an old alias name from a deleted alias.** The catalog rebuilds on save — refresh the model after delete-then-recreate so downstream caches see the new id, not the old one.
- **Editing the wrong alias.** When two aliases share a physical name, they appear under the same source in the Sources panel. The display name is your visual cue; the alias string is the authoritative identifier in tooltips and the catalog.
- **Treating aliases as a renaming shortcut.** Two aliases of the same physical table double the catalog's column count; keep aliases for genuine roles, not for cosmetic variation.
- **Looking for a calendar setting on the measure.** There is none. Put a period of the hierarchy you want on the report.

---

## What happens when you delete an alias

Deleting a `ModelTable` alias removes only that role from the model. The underlying physical table is never altered, and other aliases of the same physical table remain. Joins, dimensions, and measures attached to the deleted alias are removed with it — open Health to confirm there are no orphaned references before you publish.

---

## Worked example: orders with merchant city and payment city

Suppose `orders` is the fact and the source has a single `cities` table. The fact has `merchant_city_id` and `payment_city_id`, both pointing at `cities.city_id`. Without aliases, an analyst can ask "revenue by city" but cannot distinguish merchant city from payment city in the same query.

1. Add `cities` to the model under the alias `merchant_city`.
2. From the Sources panel, click **Create alias** on the `merchant_city` row and enter `payment_city`.
3. In the Joins panel: `orders.merchant_city_id → merchant_city.city_id` and `orders.payment_city_id → payment_city.city_id`.
4. Define dimensions: `Merchant City` on `merchant_city.name`, `Payment City` on `payment_city.name`.
5. In the Measure Query panel, ask for `Revenue` grouped by `Merchant City × Payment City` — the catalog now resolves both roles independently and a single query returns the cross-tabulation.

---

## Troubleshooting

- **"Alias must be unique"** — pick a name that is not already used by another `ModelTable` in this model.
- **Dim picker still shows one entry after creating an alias** — refresh the model; the catalog rebuilds on the next save.
- **A time variant has no value on a report** — the report has no period of the measure's date, or the hierarchy on it has no level the variant refers to (quarter to date needs a quarter level). See [Configure Time Variants](configure-time-variants.md).

---

## Related

- [Define Dimensions](define-dimensions.md)
- [Define Joins](define-joins.md)
- [Define Measures](define-measures.md)
- [Configure Calendar Table](configure-calendar-table.md)
- [Configure Time Variants](configure-time-variants.md)

---

← [Define Dimensions](define-dimensions.md) | [Home](../index.md) | [Dimension Attribute Relationships →](dimension-attribute-relationships.md)
