---
title: "Composite Measures"
audience: modeller
area: modelling
updated: 2026-12-15
---

## What this covers

A **composite measure** combines measures that live in different fact groups or different models — for example `variance = payments − budget`. This article explains when to use one, how to create it, and how Tessallite answers it.

---

## When to use a composite measure

| You want | Use |
|---|---|
| A formula over measures of the **same** fact (margin %, average order value) | a [calculated measure](calculated-measures.md) |
| A formula over measures of **different** fact groups or **different** models (actual vs budget, cost per onboarded customer) | a composite measure |

A composite measure is a measure like any other: Excel, Power BI, SQL clients, the REST API and the conversational agent all list it and query it by name. It replaces the older agent *recipes*.

---

## Create a composite measure

1. Open the home model in the Model Builder and choose **Measures**, then add a measure.
2. Set the type to **Composite**.
3. Under **Operands**, click **Add operand** and choose a **Model** and a **Measure** for each input. Operands may all come from other models in the project. **Fact group** is *Automatic* by default; choose a group when the measure is a calculated measure or its table is in more than one group (saving tells you when). Changing an operand's measure updates the expression to the new measure.
4. Build the expression over the operands (for example operand 1 − operand 2) with the expression builder.
5. Save and deploy.

The expression builder supports numeric constants, arithmetic, minimum, maximum,
sum, negation, absolute value and rounding. Saving a constant keeps the digits
you enter. Add an integer second argument to
`round` to set the decimal places. Use **if / else** with a comparison such as
**budget equals 0**, and combine comparisons with **and**, **or** or **not**.
For a variance percentage, choose a fallback of 0 when budget is 0 and calculate
`round(abs(actual − budget) / budget × 100, 2)` in the other branch. When a
condition evaluates to NULL, the expression uses the else branch. Save rejects
expressions outside the supported grammar.

Arithmetic means addition, subtraction, multiplication and division. Remainder,
powers and integer division are not available. Dividing by zero gives an empty
value rather than an error.

For operands from different fact groups or models to line up by region, month or customer, the dimension must be shared: bind it as a [conformed dimension](fact-groups-and-drill-across.md#drill-across-measures-from-different-groups). For a dimension of another model, **Map here** under *Shared dimensions from other models* suggests the matching dimension of this model, ranked on the data itself.

---

If an aggregation or date change invalidates a time variant used by a composite measure, Model Health flags the composite in its home model. Repairing the time variant clears the finding once its inputs pass validation.

## How it is answered

- Each operand runs as its own governed query, under the persona, column and row security of its own model. The composite value is then computed from those governed answers — it can never reveal rows an operand's security hides.
- A persona sees the composite in discovery only when the home measure and every operand can bind under that caller's persona in its own model. If any operand is unavailable when queried, the whole request is refused without returning a partial value.
- With a dimension in the question, operands are lined up on it; without one, the composite returns one total.
- A **cross-model reference**, set in the measure editor, links a measure to one measure of another model in the same project. It is answered the same way, with the referenced measure as its one operand, and the same limits apply.
- Repeated questions reuse the operands' saved working results while they are fresh, so they come back faster; the numbers are the same.

Example (model *Budget vs Actual*): `variance` by region returns EMEA −300 and NA −250, and −575 in total.

---

## Limits

- A question may hold several composite measures. Grouped, each is its own column over its own parts, lined up by the same fields. An ungrouped grand total places composite and ordinary measure totals side by side; each is a separate governed answer, and a filter applies to every total.
- A composite measure is shown by a field only when every one of its parts reaches that field; otherwise the question is refused. An ordinary measure whose fact group does not reach an asked shared field shows empty cells beside the measures that do reach it.
- Combined queries support `COUNT(DISTINCT ...)`. Other `DISTINCT` aggregates, including `SUM(DISTINCT ...)` and `AVG(DISTINCT ...)`, require separate fact-group queries.
- Aggregates accelerate each operand. If you want to accelerate a composite measure, build an aggregate for each operand's fact group.
- When a local dimension name differs from its shared dimension name, qualify the local field with its XMLA model catalog. Quote a catalog that contains a hyphen, for example `"my-workspace__project1__modely".channel_code`. The output keeps the local field name.

---

## Related

- [Calculated Measures](calculated-measures.md)
- [Fact Groups and Drill-Across](fact-groups-and-drill-across.md)
- [Define Measures](define-measures.md)
- [Configure Personas](configure-personas.md)

---

← [Supported functions and expressions](function-reference.md) | [Home](../index.md) | [User-Defined Attributes →](define-user-defined-attributes.md)
