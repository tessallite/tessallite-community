---
title: "Define Joins"
audience: modeller
area: modelling
updated: 2026-12-17
---

![The Add Join dialog joins payment_transaction, marked Fact, to cal_fiscal, marked Calendar, and shows the join-type guidance for a fact and a calendar table.](../assets/screencaps/model-builder-join-drawer.png)

## What this covers

Joins tell Tessallite how tables relate to one another. Without joins, the query router cannot construct the SQL needed to pull dimension attributes into aggregate GROUP BY queries. This article covers the join creation flow, join properties, how to choose a join type, how cardinality differs from it, structural constraints, and how to edit or delete a join.

---

## Before you start

- All tables involved in a join must already be added to the model. See [Add Tables to a Model](add-tables-to-a-model.md).
- Identify the keys that match rows between the tables. Use synced source columns or validated calculated attributes defined on the corresponding table.

---

## Steps

1. Open the Model Builder for the project.
2. Open the **Joins** panel from the Toolbelt and click **Add**. Alternatively, drag from one table card to another in the Canvas.
3. In the **Add Join** dialog, set the **Left Table** and **Left Column** (the many-side, typically the fact table). Each table shows its type, such as Fact, Calendar or Unclassified.
4. Set the **Right Table** and **Right Column** (the one-side, typically a dimension table).
5. Choose the **Join type**: Inner, Left outer, Right outer, or Full outer. This answers *which rows survive*.
6. Optionally choose the **Cardinality**: many-to-one, one-to-many, one-to-one, or many-to-many. This answers *how many rows on each side match*. It never changes the SQL Tessallite writes; it tells Tessallite whether joining this table can duplicate rows.
7. Choose the **Population role** that describes whether this join is meant to change which rows count in the model.
8. Click **Add**. A line appears in the Canvas connecting the two table cards, labeled with the join type.

---

## Multiple keys and calculated fields

Select **Use multiple keys or calculated fields** in the Joins editor. Choose a left and right key for each pair. For a ledger, add one pair for company code and another for account number. A row matches when every pair is equal. For a date stored as text, create and validate a calculated attribute that converts it to a date, then choose that attribute as the left or right key.

## Join properties

| Property | Description |
|---|---|
| Left table | The table on the left side of the ON clause. |
| Left column | The foreign key column in the left table. |
| Right table | The table being joined to. Typically a dimension table. |
| Right column | The primary key or join key column in the right table. |
| Join type | Inner, Left outer, Right outer, or Full outer. Controls which rows survive the join. |
| Cardinality | Optional. How many rows on each side match. Does not change the SQL. |
| Population role | Whether filtering or adding rows through this join is an intended part of the model. |

---

## Choosing a join type

The join type decides **which rows survive**.

| Type | Keeps | Use it when |
|---|---|---|
| Inner | Only rows that match on both sides | You are certain every fact row has a matching dimension row |
| Left outer | Every row from the **left** table | The left table is your fact table |
| Right outer | Every row from the **right** table | The right table is your fact table (you drew the join dimension-first) |
| Full outer | Every row from both sides | Rare; you genuinely need unmatched rows from both tables |

**The rule of thumb: keep the fact rows.** Whichever side your fact table is on, choose the outer join that preserves it. If you drew the join fact-first (fact on the left) that is Left outer; if you drew it dimension-first (fact on the right) that is Right outer. Both describe the *same* relationship — Tessallite writes whichever SQL keyword preserves the fact table once it decides which table to start the query from.

Use **Inner** only when you are certain every fact row has a matching dimension row. A misapplied Inner join produces totals lower than expected with no error message.

**Fact and calendar joins.** Inner keeps only matches. With the fact on the left, Left outer keeps unmatched facts. Right outer keeps unmatched calendar rows and drops unmatched facts, such as transactions outside the calendar's date range. With the calendar on the left, reverse Left and Right. Full outer keeps unmatched rows from both tables in either direction.

An outer join preserves the rows on its chosen side even when those rows have no match. A fact row with several matches appears once for each matching calendar row. For example, joining a fact to a daily calendar on a month key can match the fact to every date in that month.

**Worked example.** A payments model has 100,000 transactions. Only 16,722 of them are card payments, so only those have a `card_entry_mode`. If the join to `dim_card_entry_mode` preserves the *dimension* instead of the fact, every report that so much as mentions the card entry mode silently answers for 16,722 transactions while every other report answers for 100,000 — and the two never agree on their own grand total. Preserving the fact instead keeps all 100,000, with a blank entry mode on the non-card rows, which is the honest answer.

> Every dimension table must be reachable from the fact table through a join path. A dimension table with no join connection will trigger a warning in the Health tab and cannot be used in aggregate queries.

---

## Cardinality (optional, and separate)

Cardinality is a different question from join type. Join type asks *which rows survive*; cardinality asks *how many rows on each side match*.

| Cardinality | Meaning |
|---|---|
| Many to one | Many rows in the left table match one row in the right table. The usual fact-to-dimension shape. |
| One to many | One row in the left table matches many in the right. |
| One to one | At most one row on each side. Declare it only when the data keeps to it: Tessallite trusts it, and a repeated row is counted again, as in any database. The check after publishing warns about such a join. |
| Many to many | Rows can match many-to-many. Tessallite cannot prove such a join leaves totals unchanged. |

Declaring it never changes the SQL. What it does is tell Tessallite whether adding this table to a query can **duplicate** fact rows — which is what decides whether a summary table or a pocket table is allowed to answer a query instead of the source. Leaving it blank is safe; Tessallite simply falls back to the source database more often.

These two properties used to share one field, so a join labelled "many to one" was carrying a fan-out description in the slot that decides which rows survive. When the editor shows **Unknown join type**, choose a join type before saving and set the cardinality separately.

---

## Choosing a population role

The population role tells Tessallite whether this join is meant to change which rows count. It is separate from join type and cardinality.

| Population role | Choose it when |
|---|---|
| Keep base rows (default) | The join supplies optional labels or details and should not decide which base rows belong in the model. |
| Defines the population (`population_defining`) | The join deliberately decides which rows belong, such as keeping only completed orders. Tessallite includes both endpoints and any connector path in source SQL and materialisation plans, even when the query projects only fact fields. |
| Adds detail only (`enrichment_only`) | The join may add matching detail rows, and that extra detail is expected. It remains eligible for elision; this declaration excuses multiplication during validation, not filtering. |
| Not decided yet | You want to decide later. Tessallite keeps the join visible for review in Population governance. |

After a model is published, the **Population governance** banner reports whether each join behaved as declared. Tessallite measures each join on the connection shared by its two tables, even when the model uses several connections. A join across connections is reported as unmeasured and cannot block deployment. For a measured warning, open the join to compare the declaration that was checked with its current value, then publish again after correcting it.

### Serving and upgrades

The population role is part of the deployed model snapshot. Source queries,
aggregate creation and refresh, and pocket population checks use the same
declared role, so a `population_defining` join cannot disappear simply because
no selected column comes from its dimension. `preserve_base_rows`,
`enrichment_only`, and `undeclared` remain eligible for normal projection-based
elision. If an imported bundle contains an unknown role, Tessallite treats it as
`undeclared` rather than assuming that it is safe or mandatory.

When Tessallite invalidates a stored aggregate, pocket, or Named Query result,
it can serve again after a rebuild against the current published model.

---

## Structural constraints

- A relationship connects two distinct table occurrences. Use a dimension alias for another role of the same source table. Tessallite refuses duplicate relationships, including an equivalent relationship drawn in reverse.
- Two explicitly linked facts can share a fact group. Each measure keeps its own grain. Questions across groups aggregate each group separately and align the results.
- When two paths can answer a query and the model leaves the choice open, the query names the competing paths and asks the modeller to resolve them. Deploy reports the path warning.

The Joins panel also renders validation warnings returned for each saved join directly on its card. These warnings remain visible in read-only mode.

---

## Editing a join

Double-click the join line in the Canvas to open it in the Drawer. Edit any property and click **Save Join**. An imported join keeps its orientation unless you select a different join type.

---

## Deleting a join

Double-click the join line in the Canvas, then click **Delete Join** in the Drawer. If a stored drill-through path uses the join, Tessallite refuses the deletion. Change the drill-through path first. A successful deletion rechecks fields that depended on the disconnected table.

---

## Auto-hide of dimension join keys

When a join is created between a fact table and a dimension table, Tessallite automatically hides the dimension-side join key column. This prevents the same attribute from appearing twice in the virtual schema (once from the fact table's foreign key and once from the dimension table's primary/join key).

**How it works:**

| Event | What happens |
|---|---|
| Join created (fact to dimension) | The dimension table's join key column is hidden. Any dimension or measure referencing that column is also hidden. |
| Join deleted | If the column was auto-hidden (not manually set by the user), it becomes visible again. If other joins still reference the column, it stays hidden. |
| Join columns changed | The old dimension-side column is restored to visible; the new dimension-side column is hidden. |

**Manual override.** You can always change the visibility of any column manually. Open the table card in the Canvas, click the column, and toggle the **Hidden** checkbox.

- If you manually show an auto-hidden column, the system records your choice. Deleting the join later will not re-hide it.
- If you manually hide a column, creating a join through that column will not change your setting.

Automatic hiding applies to single physical keys in fact-to-dimension joins. Joins between two dimension tables (snowflake joins) do not trigger auto-hide.

---

## Related

- [Add Tables to a Model](add-tables-to-a-model.md)
- [Define Dimensions](define-dimensions.md)
- [Sources, Tables, and Joins](../concepts/sources-tables-and-joins.md)

---

← [Canvas Undo/Redo](canvas-undo-redo.md) | [Home](../index.md) | [Fact Groups and Drill-Across →](fact-groups-and-drill-across.md)
