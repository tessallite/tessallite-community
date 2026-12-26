---
title: "Named List MDX Composition"
audience: analyst
area: Integrations
updated: 2026-12-21
---

## What this covers

Named lists (called named sets in the underlying OLAP model) define reusable groups of dimension members. The Report Builder offers four builder types — Fixed Members, Top N, Filter, and Advanced MDX. This page explains the MDX expression that each builder type produces, how to read and hand-edit it, and how the resulting set is consumed by Excel CUBE formulas.

---

## How named lists become MDX

Every named list ultimately resolves to an MDX set expression stored in the `expression` field. The visual builders generate this expression automatically; Advanced MDX lets you type it directly.

| Builder type | What it does | Generated MDX pattern |
|---|---|---|
| Fixed Members | Enumerates specific members by key | `{[Dimension].[Hierarchy].[Member1], [Dimension].[Hierarchy].[Member2], ...}` |
| Top N | Picks the top or bottom N members ranked by a measure | `TopCount([Dimension].[Hierarchy].Members, N, [Measures].[Measure Name])` or `BottomCount(...)` |
| Filter | Keeps members matching one or more conditions | `Filter([Dimension].[Hierarchy].Members, [Measures].[Revenue] > 1000)` |
| Advanced MDX | Freeform expression | Whatever you type — the engine validates it at save time |

A Fixed Members, Top N or Filter list is saved with its expression and its definition (the field, the measure, and the count or the conditions you chose in the builder). Fixed Members keeps the authored values. Calculated Top N and Filter lists are evaluated for the person asking, using their perspective and data restrictions. In a PivotTable, report filters also narrow the ranking or filter query before members are chosen. The preview, the Excel add-in formula `TESSALLITE.LISTBYID` and the add-in zones use the governed definition; Advanced MDX keeps its authored expression.

Tessallite does not save or import a list of one of these three types without its definition. The message names the list and says the definition is missing. This matters when a list is created by a script through the API or comes from an imported file: send the definition (`builder_definition`) with the list, or save the list as Advanced MDX if it is an expression only.

A revert is not refused for a missing definition. If you revert a list, or the model, to a version that was saved before this rule and holds such a list without its definition, the revert succeeds. Model Health then shows an alert that names the list, and the list preview shows the same message instead of an empty result. To repair the list, open it in the list editor, complete its definition and save.

An Advanced MDX list has no definition. Its members show in a PivotTable and in CUBE formulas. `TESSALLITE.LISTBYID` cannot list them: the formula returns `#N/A` with the reason. The Report Builder pane asks the gateway to evaluate a published Advanced MDX list for your persona. When the complete membership belongs to one flat dimension, the pane shows the members and you can place the list in Rows, Columns or Filters. Otherwise the pane says why the list cannot be placed: access to the list is denied, the complete membership could not be retrieved, the list could not be evaluated, or its members do not form a filter on one flat dimension. The list is never placed with part of its members, and you can still insert it as a CUBESET. A list saved without its definition shows `#N/A` with the reason in `TESSALLITE.LISTBYID` and a message in the pane until it is repaired.

In a hand-written expression, name the dimension, the hierarchy and the level: `[Dimension].[Hierarchy].[Level].Members`. For a plain dimension all three have the same name, for example `[Customer].[Customer].[Customer].Members`. This means every customer, without the total, in every OLAP tool. The short form `[Customer].Members` puts no members on a PivotTable axis. A Top N or Filter list saved in the list editor before the builders wrote the full form keeps the short form in its expression: open it in the list editor and save it once, then save and deploy the model, and it works in a PivotTable.

---

## Fixed Members

Fixed Members is the simplest builder. You pick dimension members from a list, and Tessallite wraps them in an MDX set literal.

**Example:** A named list called "Top Regions" containing three specific regions:

```
{[Region].[Region].[North America],
 [Region].[Region].[Europe],
 [Region].[Region].[Asia Pacific]}
```

This expression is static — it always returns the same three members regardless of underlying data changes. Use Fixed Members when the list is curated by a human and should not change automatically.

---

## Top N (Dynamic)

Top N selects the N highest- or lowest-ranked members by a measure. The result changes when the data changes — if a new region overtakes an existing one, it appears in the list on the next query.

A generated Top N list cannot use a dimension and measure with the same name. Tessallite refuses the ambiguous definition and names both fields. Rename one field, select its new name in the list, and save the list again. Save and deploy the model to publish the corrected definition.

**Example:** Top 5 products by revenue:

```
TopCount(
  [Category].[Category].Members,
  5,
  [Measures].[Total Revenue]
)
```

For bottom-ranking (e.g. worst-performing stores), the builder uses `BottomCount`:

```
BottomCount(
  [Store].[Store].Members,
  10,
  [Measures].[Profit Margin]
)
```

---

## Filter

Filter keeps every member that satisfies one or more conditions. Use it when "top N" is too rigid — for example, "all products with revenue above $10,000" regardless of how many there are.

**Example:** Customers with order count above 50:

```
Filter(
  [Customer].[Customer].Members,
  [Measures].[Order Count] > 50
)
```

Multiple conditions are combined with `AND`:

```
Filter(
  [Customer].[Customer].Members,
  [Measures].[Order Count] > 50
    AND [Measures].[Total Revenue] > 10000
)
```

---

## Advanced MDX

Advanced MDX accepts any valid MDX set expression. Use it when the visual builders cannot express what you need — for example, a CrossJoin, an Except, or a time-relative calculation.

**Common patterns:**

Cross-join two dimensions:

```
CrossJoin(
  {[Region].[Region].[North America], [Region].[Region].[Europe]},
  [Category].[Category].[Category].Members
)
```

Exclude specific members:

```
Except(
  [Category].[Category].[Category].Members,
  {[Category].[Category].[Discontinued]}
)
```

Last 12 months:

```
LastPeriods(12, [Calendar].[Calendar].[Month].&[2026].&[5])
```

---

## How named lists appear in CUBE formulas

**Insert as CUBESET** in the Report Builder writes one of three layouts, starting at the selected cell. The examples start in A1 and use the connection name `Tessallite`.

If the MDX name exceeds 255 characters after brackets are added and closing brackets doubled, Excel reads the full expression from a text cell below the inserted formulas. Keep that cell intact. For an Advanced MDX list starting in A1, the helper is in A2. For three ranked members, it is in A5. The add-in asks before replacing existing content there.

**Advanced MDX list.** One cell names the published set; Excel evaluates it through your connection:

| Cell | Formula |
|---|---|
| A1 | `=CUBESET("Tessallite","[Top Regions]","Top Regions")` |

To show its members, add `=CUBERANKEDMEMBER("Tessallite",$A$1,1)`, `=CUBERANKEDMEMBER("Tessallite",$A$1,2)` and so on in empty cells, leaving any helper cell intact.

**Fixed Members, Top N or Filter list.** The published set by name, followed by one `CUBERANKEDMEMBER` per member in the preview:

| Cell | Formula |
|---|---|
| A1 | `=CUBESET("Tessallite","[Top Regions]","Top Regions")` |
| A2 | `=CUBERANKEDMEMBER("Tessallite",A1,1)` |
| A3 | `=CUBERANKEDMEMBER("Tessallite",A1,2)` |
| A4 | `=CUBERANKEDMEMBER("Tessallite",A1,3)` |

To add a measure column, use `CUBEVALUE` referencing the same dimension member:

| Cell | Formula |
|---|---|
| B2 | `=CUBEVALUE("Tessallite","[Measures].[Total Revenue]",A2)` |
| B3 | `=CUBEVALUE("Tessallite","[Measures].[Total Revenue]",A3)` |

**SQL Named List.** Select the dimension the list values belong to when the pane asks. The add-in writes native `CUBEMEMBER` cells and a live helper in the column to their right. For a list of two members inserted at A1:

| Cell | Formula |
|---|---|
| A1 | `=CUBESET("Tessallite",A2:A3,"Chosen Accounts")` |
| A2 | `=CUBEMEMBER("Tessallite",B2)` |
| A3 | `=CUBEMEMBER("Tessallite",B3)` |
| B2 | `=TESSALLITE.LISTREFS(...)`, which spills the member references into B2:B3 |

Keep B2:B3 free: it holds the helper's spill, and the `CUBEMEMBER` cells read their members from it. Writing over it, for example a measure in B2, removes the members of the set. Put measure columns to the right of the helper:

| Cell | Formula |
|---|---|
| C2 | `=CUBEVALUE("Tessallite","[Measures].[Total Revenue]",A2)` |
| C3 | `=CUBEVALUE("Tessallite","[Measures].[Total Revenue]",A3)` |

The helper refreshes the member references while the add-in uses the model, persona and fact group the list was inserted with; otherwise it returns `#N/A`. If the list then has a different number of members, the helper returns `#N/A` instead of filling only part of the range: preview the list and insert it again to resize the range.

The `CUBESET` recalculates on workbook refresh. For dynamic lists (Top N, Filter, calculated SQL lists), the members returned may change each time.

---

## Validation

The engine validates the MDX expression when you save a named list:

- **Syntax check:** The expression must parse as a valid MDX set expression.
- **Member resolution:** Every field, hierarchy, level, measure and other named list in the expression must exist in the model you are working in. If you are signed in with a persona, only the names your persona has count, and the message is the same whether a name is hidden from you or does not exist.
- **Evaluation:** A preview query runs the expression and returns the first 100 members so you can confirm the result before saving.

If a name is not available, the list is not saved and the message shows every such name. For example, `{[Shop].[Shop].Members}` is refused in a model that has no Shop field. Correct the name, or add the field to the model first.

The same rule applies when you revert a list or the model to an earlier version, or import a model or a project. The names are then checked against the model that is restored or imported. One list with an unknown name stops the whole revert or import, and the message names the list. To import such a file, correct the list in the model it comes from and export again. In an imported project, an older saved version that holds such a list is marked as unavailable, and the import tells you which version it is.

---

## Who can see a named list

A named list is offered to a user only when every dimension and measure its expression references is inside that user's perspective. A Top N list ranked by a measure a perspective does not include is therefore not listed for that perspective, and a query that names it is refused with a message saying so rather than returning an empty result.

When Excel runs a query, Tessallite matches names in that query to exact deployed named-list names before it checks access. Normal field names and Excel functions do not make it check unrelated lists. If one named list uses another, Tessallite checks both. If access cannot be checked, the query stops with a readable server error instead of returning empty or misleading data.

---

## Related

- [Tessallite Excel Add-in](excel-add-in.md)
- [Named List Parameterisation](named-list-parameterisation.md)
- [Define Dimensions](../modelling/define-dimensions.md)
- [Define Measures](../modelling/define-measures.md)

---

← [Excel Add-in](excel-add-in.md) | [Home](../index.md) | [Named List Parameterisation →](named-list-parameterisation.md)
