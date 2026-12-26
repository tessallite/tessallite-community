---
title: "Calculated Measures"
audience: modeller
area: modelling
updated: 2026-12-17
---

## Why calculated measures exist

Business reports are full of numbers that are not stored anywhere — gross margin percent, year-on-year growth, average order value, sell-through rate. Each one is built from two or three measures that *are* stored. When every BI tool computes these on its own, every tool gets a slightly different answer, and the analyst ends up policing definitions in spreadsheets instead of answering questions.

A **calculated measure** is Tessallite's way of defining those derived numbers **once, in the model**, so every tool — dashboards, notebooks, pivot tables, agents — reads the same definition. If finance renames "gross margin percent" from a SUM to a safe-division ratio, they change it in one place and the next query everywhere reflects it.

This page walks through: what a calculated measure is, the small expression language, the aggregation-mode choice (the decision most new users get wrong the first time), validation behaviour, and a worked example you can copy.

---

## A calculated measure, in one sentence

> A calculated measure is a named expression over other measures, stored on the model, that the Query Router evaluates on every query.

It has no source column of its own. It borrows the values of the measures it references, combines them with arithmetic and a small set of safe functions, and returns a single number per cell — just like a plain measure.

![The Edit Measure dialog for a calculated measure, with its expression marked valid and the two measures it references listed.](../assets/screencaps/calculated-measure-form.png)

*Figure 1 — Editing the calculated measure Return rate. The editor checks the expression as you type and lists the measures it references. Full description: [calculated-measure-form.txt](../assets/screencaps/calculated-measure-form.txt).*

---

## Before you start

- The model must already contain the **base measures** you want to combine. Use ordinary measures backed by a source column or user-defined attribute, or another calculated measure in this model. Calculated measures reference them by `name` — if you plan to write `safe_div(measure("margin"), measure("sales"))`, both `margin` and `sales` must exist first. See [Define Measures](define-measures.md).
- Decide the **aggregation mode** in advance. This is the "think about this for a minute" decision — the same expression in the two modes typically produces different numbers. Skip ahead to [Aggregation mode](#aggregation-mode) if you are unsure.
- If the business question is truly row-level (for example, "profit per order where order is a row on the fact table"), a calculated measure may be the wrong tool — consider whether a plain measure over a derived column is simpler.

---

## Expression language

The expression combines existing model measures with arithmetic and allowed scalar functions. Reference a measure with `measure("name")`; the governed services resolve it and calculate the result. Mathematical functions include roots, logarithms, trigonometry and hyperbolic functions. A deployed measure uses the same definition in JDBC, native Excel, the Excel add-in and the Conversational Agent.

The formula can contain up to 8,192 characters. Function names are case-insensitive. The source must support the requested function or its exact SQLGlot translation. `random()` and `random_normal()` are query-time operations, so they are not saved model-field definitions. Persistent seed controls are not offered.

| Construct | Example | When to use it |
|---|---|---|
| Reference another measure | `measure("sales")` | Pulls the value of another measure in the same model. Use the measure's `name`, not its `display_name`. |
| Safe division | `safe_div(measure("margin"), measure("sales"))` | Division that returns `NULL` when the denominator is zero, so a ratio on a row with no sales does not blow up the whole query. |
| Safe ratio | `safe_ratio(measure("a"), measure("b"))` | Alias for `safe_div`. Use whichever reads more naturally. |
| Arithmetic | `measure("a") + measure("b")`, `measure("a") * 1.1` | Addition, subtraction, multiplication, division, remainder (`%`), powers (`^`), unary signs and parentheses. Use parentheses to make the intended order clear. |
| Literals | `0.5`, `100`, `1e-3`, `'EMEA'` | Numbers, and quoted text values for comparisons inside a condition. |
| Conditions | `CASE WHEN measure("units") > 0 THEN measure("sales") / measure("units") END` | `CASE` and `IF` choose between values. Comparisons (`=`, `<>`, `<`, `<=`, `>`, `>=`) and `AND`, `OR`, `NOT` build the condition. |
| Other functions | `coalesce(measure("returns"), 0)` | `coalesce`, `nullif`, `greatest`, `least`, `abs`, `round` and the mathematical functions listed in [Supported functions and expressions](function-reference.md). |

### Mathematical examples

The examples below use `expression_as_written`: combine the input rows first,
then apply the function. Replace each measure name with one in your model.
The sample inputs illustrate the calculation; they are not expected values for
your data.

| Purpose | Expression | Sample input and result |
|---|---|---|
| Ignore an adjustment's sign | `abs(measure("adjustment"))` | An adjustment of `-12` becomes `12`. |
| Round a number | `round(measure("sales"), 2)` | Sales of `12.345` become `12.35` for a decimal input. |
| Take a square root | `sqrt(measure("units"))` | Units of `81` give `9`. Negative inputs have no real square root. |
| Raise a number to a power | `power(measure("units"), 2)` | Units of `9` give `81`. `measure("units") ^ 2` expresses the same power. |
| Use a base-10 logarithm | `log(10, measure("sales"))` | Sales of `1000` give `3`. The input must be positive. |
| Calculate a sine in degrees | `sind(measure("angle"))` | An angle of `30` degrees gives `0.5`. `sin()` expects radians instead. |
| Put a value into an equal-width bucket | `width_bucket(measure("sales"), 0, 100, 5)` | Sales of `45` fall in bucket `3`, covering values from `40` up to, but not including, `60`. |

Choosing when to calculate matters. With input rows `3` and `4`, squaring their
total gives `(3 + 4) ^ 2 = 49`; squaring each row and adding gives
`3 ^ 2 + 4 ^ 2 = 25`. Choose the aggregation mode for the business meaning, not
just the desired appearance. See [Aggregation mode](#aggregation-mode).

Use `safe_div()` when a zero denominator should produce an empty result rather
than fail the calculation. Rounding is different from formatting: `round()`
changes the calculated value; a display format changes only how it is shown.

### Expression limits

Things the expression language deliberately does **not** support:

- Column references. You cannot write `orders.price * 0.9` — wrap `price` in a plain measure first.
- Functions outside the accepted scalar catalogue, inline aggregates, window functions and subqueries.
- Dimension references. Calculated measures are measure-over-measure; slicing by dimension happens at query time, not in the expression.
- References to a semi-additive measure. Its period rule (for example, the closing balance of each period) cannot be kept inside an expression.
- References to a time variant (`measure("revenue_prior_year")`). A time variant has a value only where a report gives it a period, so the save is refused. Write that calculation in the report instead: a SQL expression such as `SUM(revenue) - SUM(revenue_prior_year)` grouped by a period, or a calculated measure in Excel. See [What a time variant can be used for](configure-time-variants.md#what-a-time-variant-can-be-used-for).
- Cycles between calculated measures (`A → B → A`). A calculated measure may reference another calculated measure; Tessallite expands the references in calculation order. A `per_row_then_aggregate` calculation cannot reference an `expression_as_written` calculation because that calculation has no row-level value.

If you find yourself wanting any of these, the solution is almost always a new base measure or a new column in the source, not a bigger expression.

---

## Aggregation mode

Every calculated measure carries a `calc_agg_mode` flag. It controls **when** the expression is evaluated relative to the `GROUP BY`. The choice is small on paper and enormous in practice.

![A two-panel diagram showing the same three rows of data producing 16% under expression_as_written and 62.9% under per_row_then_aggregate.](../assets/screencaps/calculated-measure-agg-mode-compare.png)

*Figure 2 — Why aggregation mode matters. Same expression, same rows, dramatically different answers. Full description: [calculated-measure-agg-mode-compare.txt](../assets/screencaps/calculated-measure-agg-mode-compare.txt).*

| Mode | How it evaluates | Reads as |
|---|---|---|
| `expression_as_written` | Aggregate **first**, then apply the expression once on the aggregated values. | `safe_div(SUM(margin), SUM(sales))` — **overall** margin percent for whatever is being sliced. |
| `per_row_then_aggregate` | Apply the expression **per input row**, then aggregate the result with the default aggregation (usually SUM). | `SUM(margin / sales)` — a sum of per-row ratios, which is almost never what the business wants for a percentage. |

**Rule of thumb for ratios and percentages:** use `expression_as_written`. It gives the overall ratio, which is what a finance or marketing reader expects when they see "Gross Margin %" in a report.

**When `per_row_then_aggregate` is right:** when the expression truly is an additive quantity per row — for example, `measure("base_price") - measure("discount")` expressed as a calculated measure rather than a column. The per-row subtraction followed by a SUM gives net revenue; evaluating SUM(base_price) - SUM(discount) happens to give the same number, so the mode does not matter for simple addition and subtraction. The modes only diverge on division, multiplication, and non-linear operations.

The mode is stored on the measure. The rewriter always applies the same mode, so the answer is deterministic across the canvas pivot, BI tools, and drill-through.

In per-row mode, a referenced count contributes `1` for a non-NULL value and `0` for a NULL value. Use `expression_as_written` for distinct-count and quantile references, or when the calculated measure has a distinct-count default and references a count.

### Calculated measures in SQL

A SQL query can use a calculated measure wherever it can use a column inside an aggregate: in an expression, with `FILTER`, `DISTINCT` or a percentile, in `HAVING` and `ORDER BY` without showing it, in a subquery, a `WITH` query, a `UNION` and a window function. The aggregation mode decides which rows the function reads:

| Query, grouped by region | `per_row_then_aggregate` | `expression_as_written` |
|---|---|---|
| `SUM(net * 2)` | The formula for each row, doubled, then added. | The region's one value, doubled. |
| `COUNT(net)` | The rows that have a value. | 1, or 0 when the region's value is empty. |
| `STDDEV(net)` | The deviation of the row values. | Empty: one value has no sample deviation. |

An `expression_as_written` measure has one value for each group, so one function cannot combine it with a field that is not in `GROUP BY`. A calculated measure cannot be used in `WHERE`; use `HAVING`.

---

## Sample value before saving

In the Measure drawer, **Show sample value** runs a bounded, read-only sample of a proposed calculated or composite measure on the model's registered source without saving or deploying anything. The sample is available when the input measures read one table; otherwise the drawer explains why it cannot show a sample. Use it to catch a missing source function, a zero divisor or a wrong reference before publishing. If the sample completes without a value, the drawer shows empty (NULL). A sampling error appears separately. The sample is for authoring only and is never served to report users.

## Validation and what happens when things break

The editor checks the expression as you type, and the model service checks it again when you save, so a broken expression cannot be saved. When the expression is valid, a green message under the editor lists the measures it references. When it is not, a red message under the editor states the problem. The common failures are:

1. **Syntax error** — a mistyped function name or an unbalanced parenthesis. The message describes what could not be read.
2. **Unknown reference** — `measure("gross_margin")` where no measure named `gross_margin` exists. The message names every reference that was not found. Check each one against the measure's `name`.
3. **Reference that is not allowed** — a semi-additive measure, a time variant, a calculation that has no row-level value inside a per-row calculation, or a cycle such as `A → B → A`. The message names the measures concerned.

Expression validation and saving both check the source of each referenced measure. If a source column is missing or a calculated field fails validation, the error names the measure and explains what to fix.

**Renaming a base measure** rewrites the calculated measures that reference it, and other model objects that use the name such as KPIs, so they keep working. The rename is refused while a Named Query or a named set uses the old name; the message lists them. Change those first, then rename.

**Deleting a base measure** that a calculated measure references is refused, and the delete dialog names the calculated measure. Change or delete the calculated measure first.

A calculated measure is marked **Invalid**, rather than deleted, when model validation finds that one of its references no longer resolves or can no longer be used. An invalid measure:

- Keeps its expression, so you can see what it was meant to calculate.
- Shows an **Invalid** badge in the Measures panel, with the reason, and is listed in **Model Health**.
- Blocks deployment: a version that contains it cannot be deployed until you fix or remove it. Query clients keep using the version deployed before.
- Becomes valid again when its references resolve, for example after you edit the expression to use an existing measure.

![The Edit Measure dialog reporting an unknown measure reference, with Save disabled.](../assets/screencaps/calculated-measure-invalid-chip.png)

*Figure 3 — An expression that names a measure the model does not have. The editor names the unknown reference and Save stays disabled until it resolves. Full description: [calculated-measure-invalid-chip.txt](../assets/screencaps/calculated-measure-invalid-chip.txt).*

---

## Drill-through on calculated measures

The [Measure Query Panel](measure-query-panel.md) opens a **decomposed drill drawer** for a calculated measure. It runs one drill-through for each base measure the formula uses, because the calculated value itself has no source column, and shows the mini-panels stacked. The calculated value sits read-only at the top of the drawer, and each base-measure panel paginates independently.

This means a cell like "Gross margin % = 31.4%" drills into "the rows behind `margin`" and "the rows behind `net_sales`" side by side — the analyst can see both the numerator and the denominator behind the ratio without leaving the page.

---

## Worked example — Gross margin percent

A minimal, copyable recipe for the single most-requested calculated measure.

**Context.** The model already has two base measures: `gross_margin` (SUM of the `margin` column on the `orders` fact) and `net_sales` (SUM of `net_sales` on the same fact).

**Goal.** Add a calculated measure `gross_margin_pct` that reads as a percentage and always shows the overall margin at whatever grain the report asks for — by month, by region, by product, or overall.

**Steps.**

1. Open the model in **Model Builder** → **Measures**.
2. Click **Add Measure**. Set **Derivation** to **Calculated**.
3. Fill the form:
   - **Name:** `gross_margin_pct`
   - **Display name:** `Gross margin %`
   - **Expression:** `safe_div(measure("gross_margin"), measure("net_sales"))`
   - **Aggregation mode:** **Aggregate the expression**
   - **Format:** `percent_2dp`
4. Confirm that the green message under the expression lists both referenced measures. A red message naming a reference means the name is misspelled — fix it before saving.
5. Click **Save** to retain the model change, then **Deploy** to publish it to JDBC, Excel and other query clients. Saving alone does not change the deployed model.
6. Open the [Measure Query Panel](measure-query-panel.md), pick `Gross margin %` as the measure and `region` as the row dimension, and click **Run**. Check each returned ratio against that region's gross margin and net sales. For example, a margin of `25` and sales of `100` give `25%`; a zero denominator gives an empty result with `safe_div()`.
7. Click any cell to open the decomposed drill drawer. You will see two mini drill-through panels — one for the numerator rows, one for the denominator rows — each paginating at 50 rows per page.

---

## Steps (reference)

1. Open a model in Model Builder and click **Measures** in the Toolbelt.
2. Click **Add Measure** and set **Derivation** to **Calculated**.
3. Enter a **Name** and **Display name**.
4. Write the expression in the **Expression** field. The form validates as you type; a valid expression lists the measures it references below the editor.
5. Choose a **Calc aggregation mode** — see the table above.
6. Optionally set a **Format** (for example `percent_2dp` for a ratio).
7. Click **Save**, then **Deploy** to publish the change to query clients.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Red message "Unknown measure references" under the expression | Typed the `display_name` instead of `name` | Use the measure's `name` (lowercase, underscore) |
| Measure saves but the pivot shows `NULL` everywhere | Denominator is always zero at the chosen grain | Check the base measure; `safe_div` intentionally returns `NULL` on zero |
| Mode switch changes every cell's value | Expected — the two modes are not interchangeable for ratios | Pick `expression_as_written` for percentages and ratios |
| "Invalid" badge on a calculated measure | A reference no longer resolves or can no longer be used; the badge's tooltip gives the reason | Edit the expression to use a valid measure, or remove the calculated measure |
| Renaming a base measure is refused | A Named Query or named set uses the old name | Change the Named Query or named set the message lists, then rename again |

---

## Related

- [Define Measures](define-measures.md)
- [Measure Query Panel](measure-query-panel.md)
- [Drill-through](drill-through.md)

---

← [Semi-Additive Measures](semi-additive-measures.md) | [Home](../index.md) | [Supported functions and expressions →](function-reference.md)
