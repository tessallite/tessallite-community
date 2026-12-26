---
title: "Schema Changes"
audience: modeller
area: modelling
updated: 2026-05-15
---

![Live Schema Changes drawer opened from the Model Builder toolbelt.](../assets/screencaps/schema-changes-panel.png)

## What this covers

The Schema Changes panel compares the source schema with the version of that schema currently stored in the model. It is the review surface for drift: added columns, removed columns, type changes, and source objects that no longer match the semantic model.

## Why it matters

A semantic model is only reliable while its source bindings are reliable. If a source column is removed, a measure may become invalid. If a data type changes, a dimension may still compile but produce different grouping or sorting behavior. Schema Changes gives the modeller a controlled review step before syncing those changes into the model.

Syncing a column from bare `numeric` or `decimal` to a type with precision and scale records a type change and raises a schema-drift alert. If a measure or dimension uses the column, fresh pockets become stale. Review the change before deploying the updated draft; the current deployed snapshot stays pinned.

If a removed column returns, syncing restores its existing model binding and rechecks the dimensions and measures that use it. A calculated attribute and its dependent fields stay invalid until the source confirms that the calculation returns the declared type. Measures also need a compatible aggregation. For example, SUM requires a numeric result. Check Model Health for fields that still need repair. Dependent aggregates need a successful refresh before they can serve again.

When a column of a source table is removed, changes type or returns, every aggregate, pocket and Named Query result built from that table stops serving until it is rebuilt. This includes results that depend on the column only as a join key or a filter, and results that read no changed column at all, because their stored rows were computed from the old table. A refresh that started before the change cannot publish. Results built only from other tables keep serving. Each aggregate is then checked against the deployed model, the definition it serves: it is disabled, with the reason shown in Model Health, only when the deployed definition no longer fits the new column type. For example, a deployed SUM over a column that is now text. Unsaved or undeployed edits in the draft do not decide this.

## Reading the panel

| Field | Meaning |
|---|---|
| Table | Model table whose physical source changed. |
| Change type | Added column, removed column, renamed column, type change, or metadata-only change. |
| Column | The affected source column. |
| Impact | Whether dimensions, measures, joins, data tags, row-security rules, or downstream assets depend on it. |
| Action | Import, acknowledge, review, or fix the affected model object. |

## Recommended workflow

1. Open Model Builder and click **Schema Changes** in the toolbelt.
2. Review removed and type-changed columns first. These are most likely to break queries.
3. For a removed column, check whether it backs a measure, dimension, row-security rule, data tag, or drill-through set.
4. For an added column, decide whether to import it, hide it, tag it, or leave it out of the model.
5. After syncing columns, re-run validation from Model Health.
6. If the changed column is used by dashboards or jobs, check [Usage & Downstream Assets](usage-downstream-assets.md) before renaming or deleting semantic objects.

## What not to do

Do not blindly sync every new source column into the business catalogue. New columns are visible to modellers, and if promoted into dimensions or measures they can reach BI users. Review sensitivity first, then apply [Data Tags](data-tags.md) where needed.

## Related

- [Data Preview](data-preview.md)
- [Usage & Downstream Assets](usage-downstream-assets.md)
- [Data Tags](data-tags.md)
- [Model Health](../concepts/model-health.md)

---

← [Data Preview](data-preview.md) | [Home](../index.md) | [View Model Lineage →](view-model-lineage.md)
