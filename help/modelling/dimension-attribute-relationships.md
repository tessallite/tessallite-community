---
title: "Dimension Attribute Relationships"
audience: modeller
area: modelling
updated: 2026-10-01
---

## What this covers

Earlier releases could answer a query grouped by a name column (for example `country_name`) from a summary built on its key column (`country_code`), by swapping one column for the other inside the query. Tessallite called this a *relabel*, and it relied on a declared, proven one-to-one **attribute relationship** between the two columns.

That routing feature was retired on 2026-10-01, and the declarations themselves were removed from the product the same day. This page explains what changed and how to get the same results today.

---

## What changed

Tessallite no longer swaps a name for a key, or a key for a name, when it answers a query. A key column and a name column are both ordinary dimensions:

- A query grouped by `country_name` is answered like any other query: from an aggregate whose grain includes `country_name`, or from the source.
- A query grouped by `country_code` is answered from an aggregate whose grain includes `country_code`, or from the source.

The numbers are always correct. The only difference from before is speed: a summary built only on `country_code` no longer serves a query grouped by `country_name`.

---

## Declarations were removed

The **Attribute relationships** section of the **Edit dimension** dialog, the **Relationship health** section of Model Health, and the related settings are gone. Upgrading removes any existing declarations:

- A dimension that was added as "detail of [owning dimension]" is kept as an ordinary dimension. Reports that group by it keep working.
- An aggregate that the optimiser enriched with a detail column is rebuilt without it on its next refresh. The numbers do not change.
- A project export or model snapshot written before the removal still imports and deploys. Its attribute relationships are ignored.

---

## How to make name-grouped queries fast

Build, or let the optimiser build, an aggregate at the grain the analysts actually use. If reports group by `country_name`, an aggregate whose grain includes `country_name` serves them directly. See [Configure Aggregates](configure-aggregates.md).

---

## How to show a name next to a key

Showing a friendly name beside a key is a **hierarchy** feature. Define a hierarchy level whose key attribute is the code, and pick the name as that level's **Display Attribute**. Excel and other XMLA clients then show the name as the member caption, while the code stays the member's identity. See [Define Hierarchies](define-hierarchies.md).

A flat dimension always shows its own values; the former flat-dimension **Display column** field was removed. To see the name in a report, add the name dimension itself.

---

## Related

- [Define Dimensions](define-dimensions.md)
- [Define Hierarchies](define-hierarchies.md)
- [Dimension Aliases](dimension-aliases.md)
- [Dimensions and Measures](../concepts/dimensions-and-measures.md)
- [Query Routing](../concepts/query-routing.md)
- [Configure Aggregates](configure-aggregates.md)

---

← [Dimension Aliases](dimension-aliases.md) | [Home](../index.md) | [Business Glossary →](business-glossary.md)
