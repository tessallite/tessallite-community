---
title: "Field Compatibility Warnings"
audience: analyst
area: Troubleshooting
updated: 2026-10-09
---

## What this covers

Tessallite warns or blocks a query when a selected measure cannot be grouped by a selected dimension. The common message is:

```text
There is no aggregation path between <Measure> and <Dimension>.
<Measure> can be used with: <Dimension A>, <Dimension B>, <Dimension C>.
```

An aggregation path means the model has a valid semantic relationship from the data behind the measure to the dimension you want to group by. This protects you from invalid pivots and misleading totals.

---

## What decides compatibility

Whether a measure can be grouped by a dimension follows from the model, and from nothing else:

| The model says | Result |
|----------------|--------|
| The table behind the measure is joined to the table behind the dimension, by one path | The pair is compatible. |
| There is no join between the two tables | Blocked: there is no aggregation path. |
| There is more than one possible path | Warning: a model owner should mark the intended path. The query is not blocked. |
| The only path runs through a many-to-many relationship | Blocked: the total would count rows more than once. |
| A calculated measure refers to a measure that cannot be reached | Blocked: the measure depends on fields that are not reachable. |
| Your persona does not include the field | The field is not offered. |

The rule is the same for every kind of measure: sums, averages, minimums and maximums, distinct counts, percentiles, calculated measures, time comparisons such as prior year or year to date, and measures with a semi-additive behaviour such as a closing balance.

### Aggregates and pockets do not change the answer

Aggregates and pockets are stored summaries that make a query faster. They never decide which fields you may combine, which fields are offered to you, or which number you get.

- If a stored summary holds exactly the detail your query asks for, Tessallite reads it.
- If it does not, Tessallite calculates the result from the source. An average, a distinct count or a closing balance is never rebuilt from a summary stored at another level of detail, because that would give a different number (an average of averages is not the average).
- Building, refreshing, disabling or removing an aggregate changes how long a query takes. It does not make a valid query invalid, and it does not change a result.

If a query that is valid by the table above is slow, ask a model owner whether an aggregate at that level of detail would help. If a query is blocked, the cause is in the model's relationships or in your access, never in the aggregates.

---

## Example

`Average Student Age` may be valid by `Student Grade` and `School`, but not by `Teacher Name` unless the model defines a valid relationship between those business areas.

Use one of the suggested compatible dimensions, remove the incompatible dimension, or ask a model owner to add the relationship if the business relationship is real.

---

## Where you see it

| Surface | Behavior |
|---------|----------|
| Web pivot table | Incompatible dimensions are disabled where possible. Saved layouts that already contain incompatible fields show a warning and Execute is blocked. |
| Query validation and dry run | Validation returns the same message before execution. Freeform SQL is not blocked while typing, but validation can block execution once the fields are resolved. |
| Excel Report Builder | Incompatible dimensions are disabled after measures are placed in Values. Run, Insert Table, and Pivot are blocked while incompatible fields remain. |
| Excel CUBE Formula Wizard | Optional dimension filters are limited to compatible dimensions. Unavailable fields may appear disabled when the workflow offers a show-unavailable option. |
| Native Excel pivots over inserted tables | Existing local worksheet pivots are not dynamically restricted. Compatibility is checked before Tessallite generates or refreshes the source table. |
| XMLA and JDBC clients | The query fails during validation or execution with the aggregation-path message. |
| Conversational agent | The agent may try the requested analysis, then explain the structured compatibility failure and suggest valid dimensions. |

---

## Multiple measures

When a pivot contains multiple measures, a dimension must be compatible with every selected measure. Tessallite uses the common compatible dimensions across the selected measures.

A field can become compatible after another selected measure or dimension identifies the business area. The web pivot and Excel Report Builder check each available addition together with your current selection, including its filters. Removing that companion can make the combination unavailable again.

If no common dimensions exist, split the analysis into separate pivots or choose measures from the same business area.

---

## Security-filtered suggestions

Suggested dimensions are filtered by your current persona and column-level-security rules. You may see fewer options than a model owner sees.

Tessallite does not reveal hidden or unauthorized dimensions as alternatives. If your access level restricts a measure to aggregated use only, the warning uses security-aware language and suggests only dimensions available to your persona.

Compatibility is worked out only over the fields your persona has. A query that names a field outside your persona is refused before compatibility is considered, with a general message that does not say whether the field exists. In the builders such a field is simply not part of the model you see.

---

## When the field list cannot load

The first field list after a model is deployed or a service restarts can take
longer to prepare. If loading fails, retry once. A temporary service or access
check failure is not an empty model and does not mean your fields were deleted.
If it keeps happening, tell your administrator which model and persona you used.

Each fresh request checks your current access before reusing prepared fields.
A combined measure may need fields from another model. If that model cannot be
checked, the list fails to load instead of quietly hiding the measure. A measure
your persona cannot use is simply left out.

---

## What to do

1. Choose one of the suggested compatible dimensions.
2. Remove the incompatible dimension or slicer.
3. Split multi-measure pivots into separate analyses when the measures do not share dimensions.
4. Ask a model owner to add or correct relationships if the business relationship should be valid.
5. Switch persona only when you are authorized to do so and need a different access scope.

---

## Related

- [Measure Query Panel](../modelling/measure-query-panel.md)
- [Query Panel](../modelling/query-panel.md)
- [Tessallite Excel Add-in](../integrations/excel-add-in.md)
- [Excel XMLA Connection Guide](../integrations/excel-xmla-connection-guide.md)
- [JDBC Connection Guide](../integrations/jdbc-connection-guide.md)
- [Agent Chat](../agent/agent-chat.md)
- [Column-Level Security](../modelling/column-level-security.md)

---

← [Query Returns Wrong Results](query-returns-wrong-results.md) | [Home](../index.md) | [Aggregates Not Building →](aggregates-not-building.md)
