---
title: "Model Details"
audience: modeller
area: modelling
updated: 2026-10-09
---

## What this covers

The **Model Details** panel is a quick reference for everything inside the open
model. It has two tabs: **Model**, which lists the model's attributes and shows
the SQL that produces them, and **Documents**, which holds the auto-generated
model documentation. Open it from the toolbelt on the right of the Model
Builder (the document icon).

---

Model viewers see the published dimensions, measures and hierarchies available
to their selected persona and fact group. Modellers can inspect the draft
attributes and open generated documentation.

## The Model tab

The Model tab answers one question: *what does this model expose, and to whom?*

### Data refreshed

Next to the persona selector the tab shows **Data refreshed**: the time the
most recent scheduled aggregate refresh sweep that refreshed this model
started. The scheduler refreshes every due aggregate in one sweep each hour.
When the sweep finishes, every model with at least one aggregate it refreshed
gets the sweep's start time as its date. Individual refreshes do not move it:
a manual **Refresh now**, a pocket table refresh or a Named Query refresh
leaves the date where it is. A model that no scheduled sweep has refreshed
yet shows **not yet refreshed**.

The date is about data, not definitions. Saving, deploying or reverting the
model does not change it, and a revert never moves it backwards.

**Why it matters.** Each aggregate, pocket table and Named Query keeps its own
refresh time. Everything a sweep refreshed finished after the sweep started, so
none of it is marked. When an object was last refreshed before the model's data
date (the latest sweep skipped it because it was not due, its refresh failed,
or it is a pocket table or Named Query last refreshed before that sweep began),
its panel shows **Older than model data**. That object still serves queries,
and still shows its own refresh time, but its numbers come from an older read
of the source than the rest of the model. Two answers from the same model can
then disagree for a while. If the difference matters to a report, refresh that
object, or check its schedule so it keeps pace with the rest of the model.

### Persona and fact group

The paired controls share the [canvas working selection](model-canvas-tour.md#working-persona-and-fact-group). **Full model** means no explicit working persona, not a bypass of your access rules. **Automatic** leaves fact-group selection to the governed query owner; an explicit group constrains it.

For an authorized author inspecting model definitions, unavailable attributes remain visible in gray with a reason. This is inspection metadata, not a query catalogue or an access grant. Loading, failed or unknown applicability cannot authorize a query.

### Attribute table

Each row is one attribute (a physical column or a user-defined attribute).

| Column | Meaning |
|---|---|
| **#** | Row number in the current view |
| **Attribute** | The canonical (technical) name of the column |
| **Data type** | The column's data type, e.g. `varchar`, `numeric` |
| **Display name** | The friendly name shown to business users |
| **Description** | The business description. If the attribute is linked to a Business Glossary term, the glossary definition is shown; otherwise the attribute's own description is used |
| **Type** | **Physical** for a real source column, **UDA** for a user-defined attribute |
| **Source table** | The table the attribute belongs to |
| **Formula** | For UDAs, the expression that defines the attribute; blank for physical columns |

### Export

The **Export** button downloads the shown attribute metadata, including gray
inspection rows, in your choice of format. It does not export query results or
prove that those attributes can be queried in the working scope:

- **Excel (.xlsx)** — a formatted spreadsheet
- **CSV** — comma-separated values
- **JSON** — structured data for integrations
- **Text** — a plain, column-aligned table

### Source SELECT statement

Below the table is a read-only **SELECT statement** built from the currently available semantic dimensions and base measures. Explain uses the current persona and fact group. Hidden fields are excluded from the projection.

The heading identifies the **Source SELECT statement**, another **Routed SELECT statement**, or the **Logical model SELECT statement**. When Explain returns SQL, the panel displays and copies it exactly as returned. If Explain refuses or cannot supply SQL, the panel shows the logical statement with the router's message. Copy becomes available when the current selection is ready. Use Query Panel to validate or run the logical statement in that context.

---

## The Documents tab

The Documents tab shows generated documentation for the model — its tables,
measures, dimensions, and relationships. It is produced automatically when you
open the tab; there is no button to press. Use the **copy** and **download**
icons to take the documentation as Markdown.

---

## Tips

- Gray metadata rows are not selectable query fields. The Source SELECT uses the current server verdict rather than captions or the set of displayed metadata rows.
- A physical column uses the description from its linked, approved **Business Glossary** entry if that entry is current. Otherwise, the panel and exports use the attribute's own description.

---

## Related

- [Configure Personas](configure-personas.md)
- [Business Glossary](business-glossary.md)
- [Query Panel](query-panel.md)

---

<- [Model Translations](model-translations.md) | [Home](../index.md) | [Agent Chat ->](../agent/agent-chat.md)
