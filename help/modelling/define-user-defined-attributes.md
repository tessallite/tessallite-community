---
title: "User-Defined Attributes"
audience: modeller
area: modelling
updated: 2026-10-02
---

## What a user-defined attribute is

A **user-defined attribute (UDA)** is a new column you compute from the columns a
table already has, without changing the source database. You write a small
expression — for example, join a region code and a branch code into one label, or
turn a raw amount into a rounded figure — and Tessallite stores that expression on
the model. From then on the computed value behaves like any other column on that
table: you can build a dimension or a measure on top of it.

Think of it as a spreadsheet formula column that lives inside the model instead of
inside one analyst's workbook. Define it once, and every dimension, measure, KPI,
and BI tool that uses it reads the same definition.

## Where UDAs live (this trips people up)

UDAs are **not** in the left Toolbelt next to Measures and Dimensions. You author
them **on the table itself**:

1. On the canvas, click a table node, or find the table in the **Sources** panel.
2. Click the **Edit** (pencil) button to open the table editor.
3. Open the **Attributes** tab.

The Attributes tab lists every column on the table and marks each one as **physical**
(it exists in the source) or **computed** (a UDA you added). This is the only place
UDAs are created and edited.

## UDA vs calculated measure vs plain column

Pick the right tool so the model stays simple:

| You want… | Use | Why |
|---|---|---|
| A value that lives in a source column | A plain column / [plain measure](define-measures.md) | Nothing to compute |
| A new value computed **row by row** from other columns on the **same table** | A **user-defined attribute** | The result is a column; you can group or aggregate by it |
| A number derived from **other measures** (e.g. gross-margin % from two measures) | A [calculated measure](calculated-measures.md) | The result is an aggregate, not a row-level column |
| The same measure shifted across time (YTD, prior year) | A [time variant](configure-time-variants.md) | Time intelligence, generated per query |

The rule of thumb: if the value makes sense on a single row **before** any grouping,
it is a UDA. If it only makes sense **after** aggregation, it is a calculated measure.

## Before you start

- The table must already have its **physical columns** synced from the source. A
  UDA references those columns, so if the table has none yet, sync from the source
  first (the Attributes tab tells you when this is the case).
- Decide whether the result is text, a number, or a date — you will set an
  **output type**.

## Step-by-step: add a user-defined attribute

1. Open the table editor and go to the **Attributes** tab (see above).
2. In **Add computed attribute**, enter a **Name**. Use a business-readable,
   lowercase identifier — for example `region_branch` — because BI tools surface
   this name to end users. Use a name that differs from every physical column
   and computed attribute on the table, ignoring letter case. Import, version
   restore, and deployment also check saved definitions for these collisions.
3. Enter the **Expression**. It is a row-level formula over the table's physical
   columns, for example:
   `CONCAT(region_code, '-', branch_code)`.
   Use the **Function** picker and **Insert** to drop a supported function into the
   expression if you are unsure of the exact name. Date parts work the way the date
   hierarchy writes them, for example `EXTRACT(YEAR FROM business_date)`, and
   `CASE WHEN ... THEN ... ELSE ... END` is available too.
   Byte literals such as `b'abc'` are not supported; use `CAST('...' AS BINARY)` or a hex function of the source.
   The expression can also use another computed attribute of the same table by its
   name, for example `business_date_year * 100 + business_date_month`. Tessallite
   puts that attribute's own formula in its place, so a later change to it carries
   through. A name that is also a physical column means the physical column, and an
   attribute cannot use itself, directly or through others.
4. Set the **Output type** (for example text, number, or date) to match what the
   expression returns.
5. Optionally add a **Description**. It is copied to the dimension or measure you
   build on the attribute, so it reaches the assistant and BI tools. Changing it
   later updates that dimension or measure too, unless you wrote a description of
   its own there.
6. Click **Validate**. Tessallite checks the expression against the real source and
   returns *Validation passed* or a specific error. Fix any error before saving —
   an invalid UDA is a wrong-numbers risk downstream.
7. In **Use as**, choose how the attribute is used: **Dimension** (the default),
   **Date key**, **Measure**, or **Classify later**. This is the same step as the
   **Classification** tab, done for you.
8. Click **Add**. The new attribute appears in the list marked **computed**, with
   its dimension or measure ready to use.

## Use a UDA as a dimension or a measure

A UDA is only a column definition — on its own it does not appear in queries.
**Use as** on the Attributes tab (step 7 above) does this for you when you add it.
To classify an existing attribute, or change its use, open the **Classification**
tab, or:

- Build a **dimension** on it (in the Dimensions area) to group or filter by the
  computed value.
- Build a **measure** on it (in the Measures area) to aggregate the computed value.

Both pick the UDA from the same table column list a physical column would appear in.

## Column security and persona access

Data tags apply to physical columns. A calculated attribute can use only the
columns available in the persona's model. For example, if column security
withholds `salary`, the persona's field list omits a dimension or measure built
from a `salary_band` attribute that reads `salary`. A query that names the field
is refused.

Persona allow-lists control access to published dimensions and measures. If you
exclude a `Salary` measure from a persona's allow-list and the persona can still
read the physical `salary` column, review the published fields based on
`salary_band` separately. Leave each field the persona should not use out of
its allow-list. See [Configure Personas](configure-personas.md) and
[Column-Level Security](column-level-security.md).

## Tips and pitfalls

- **One expression.** Use the columns of the attribute's table. Tessallite saves
  physical column references with the spelling registered for the source.
  Parameter placeholders and the pattern operators `LIKE`, `ILIKE`, and
  `SIMILAR TO` are refused.
- **Row-level only.** A UDA is evaluated per row before grouping. It cannot
  reference a measure or an aggregate; that is what a
  [calculated measure](calculated-measures.md) is for.
- **Validate before you trust it.** The Validate button runs the expression against
  the source. A UDA that saves but was never validated can silently produce wrong
  values. Expressions follow PostgreSQL typing on every source: comparing or
  combining text with numbers or dates needs an explicit `CAST`, even where the
  source itself would convert the value.
- **Repair an invalid attribute.** If the source has been corrected, open the
  attribute, select **Validate**, then select **Update** after validation passes.
  Update checks the result type again before saving the repair. Changing the
  expression or declared type of an invalid attribute also triggers this check.
  A metadata-only edit keeps the validation error. If a column the attribute
  reads changed type in the source, sync the table's columns first; until then
  the check is refused. The check also covers every attribute built on this
  one: an attribute the new expression breaks becomes invalid, and so do the
  measures built on it. Once the attribute is valid, you can use it as a
  measure's source.
- **Removing a UDA invalidates its dependents.** If a dimension or measure
  references the attribute, deleting the attribute makes them invalid. Repoint or
  remove those first. An attribute that another attribute uses cannot be deleted
  or renamed until you change the one that uses it.
- **A formula change is checked for the attributes that use it.** When you change
  an attribute's formula, every attribute built on it is run against the source
  with the new formula. If the source would reject one (for example `UPPER` over
  what is now a number), the change is not saved and the message names that
  attribute. Change or remove it first. When the update repairs the attribute,
  as described above, such an attribute becomes invalid instead.
- **A formula or type change rechecks the fields built on it.** An output type
  that a measure built on the attribute cannot aggregate, for example text under
  a sum, is not saved, and the message names the measure. Otherwise, when you
  change an attribute's formula or output type, every dimension and measure
  built on it is checked again, and one that no longer works is marked invalid
  with the reason. Fix the attribute or change that field. Summary tables that
  serve the deployed model keep serving it until you deploy the change.
- **Summary tables use the deployed model.** A summary table (aggregate) on a new
  attribute is built once you save and deploy the model.
- **Hierarchy-generated attributes are read-only.** Some computed attributes are
  created automatically by a date hierarchy. Their expression is managed for you —
  you can rename them, change the description, or adjust the output type, but you
  cannot edit the formula here.
- **Names reach end users.** The attribute name flows through to Excel, JDBC, and
  XMLA, so keep it stable and business-readable.

## Related

See the [supported-function reference](function-reference.md) for complete lists, worked examples and the rules for each expression type.
The [channel comparison](function-reference.md#function-support-by-channel) explains how to publish an attribute-backed dimension for JDBC, native Excel/XMLA and Agent use, even when a client cannot write the attribute's formula directly.

- [Define Measures](define-measures.md) — aggregate a column or a UDA
- [Calculated Measures](calculated-measures.md) — derive a number from other measures
- [Define Dimensions](define-dimensions.md) — group and filter by a column or a UDA
- [Add Tables to a Model](add-tables-to-a-model.md) — the table editor these live in
- [Business Glossary](business-glossary.md) — where UDA descriptions surface
- [Column-Level Security](column-level-security.md) — why a UDA needs its own restriction

---

← [Composite Measures](composite-measures.md) | [Home](../index.md) | [Configure Time Variants →](configure-time-variants.md)
