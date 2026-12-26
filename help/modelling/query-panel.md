---
title: "Query Panel"
audience: modeller
area: modelling
updated: 2026-10-09
---

## What this covers

The **Query** panel is a SQL workbench inside Model Builder. Paste a SQL statement, choose a dialect, validate it, explain the route, or execute it against the model. Use it when you need to test the query router directly instead of building a pivot in the Measure Query Panel.

---

## Main controls

| Control | Purpose |
|---|---|
| SQL editor | Holds the raw query sent to the router. |
| Dialect | Tells the validator how to parse the query: PostgreSQL, BigQuery, JDBC/Hadoop, or Spark SQL. |
| Force route | Optional override for source, aggregate, or pocket routing during investigation. |
| Persona | Runs the query as a selected persona so security and parameter filters can be checked. |
| Fact group | Automatic uses the governed selection owner; an explicit declared group constrains the current query. |
| Validate | Parses and checks the query without execution. |
| Explain | Shows the route and compiler trace without returning result rows. |
| Execute | Runs the query and displays rows, timing, route, and trace output. Under the result, a line states how current the data is: read live from the source, served from the result cache without another source read, or as of the time the stored summary was built (flagged when it may be behind). Combined results show Hit, Partial or Miss according to the routes of their parts. |

---

## Current working context

The paired Persona/Fact group controls use the same model selection as the [canvas](model-canvas-tour.md#working-persona-and-fact-group). Validate, Explain and Execute carry that context to the existing governed owner. An explicit group is a constraint, not a display filter; manual SQL that cannot bind in it is refused.

Use the field names published by the deployed model throughout SQL, including in filters, grouping, aggregate arguments, and sorting. If the model publishes `Sales Region` for the source column `region_code`, write `"Sales Region"` in every clause that reads that field. Use the model name shown in your connection. If you include a schema or catalogue, it must identify that same model.

Saved SQL is qualified again in the current context before run or mutation. It is not silently rewritten to remove excluded fields or replace a missing group. Scratchpad validation likewise uses the current persona and home/per-model group choices before saving; an unavailable validator or a stale verdict cannot authorize a save.

After a model, principal, persona, group or deployed-version change, an older validation/result is not fresh evidence. Wait for the current verdict and run again. Loading or failed metadata does not silently switch to Automatic.

When the model has measures that use other models, the panel shows a persona control for each of those models, even when Automatic works and whatever the SQL names, so a query that reads such a measure through a Named Query (for example `SELECT * FROM @BoardSummary`) can use the persona you choose. Leave a control on Automatic to let the server resolve your access, including when no persona applies; if it cannot, the query is refused with a message and you choose a persona. Execute does not wait for another model's details to load. Every persona you chose for another model is sent with each query, and the server applies it only where the query reads that model. If a chosen persona is no longer assigned to you, only queries that read that model are refused, with a message, until you choose again; your other queries keep working.

---

## When to use it

Use the Query panel to reproduce a BI-tool query, debug routing, compare forced routes, inspect generated SQL, and confirm row-security behavior for a persona. Use the Measure Query Panel when the question starts from one model measure and a few dimensions.

---

## Add up only some of the rows

Sometimes you want a total that leaves small values out. "Sales by region, counting only payments over 100" is one example. Put the condition on the measure in `WHERE`:

```sql
SELECT region, SUM(sales) AS sales
FROM shop
WHERE sales > 100
GROUP BY region
```

Think of a pile of receipts. `WHERE` throws away every receipt of 100 or less. Then the rest are added up for each region.

| Region | Receipts | Without the condition | With `WHERE sales > 100` |
|---|---|---|---|
| North | 40, 150, 300 | 490 | 450 |
| South | 90, 200 | 290 | 200 |

`HAVING` asks a different question. It looks at the finished total of each region and keeps or drops the whole region: `HAVING SUM(sales) > 300` keeps North (490) and drops South (290).

Write the function around each measure, as in `SUM(sales)`. Counts, closing balances and calculated measures cannot be used in `WHERE`, because a single row has no such value. Use `HAVING` for those.

---

## Reading the route

The route trace explains whether Tessallite used an aggregate, a pocket table, or the live source. If the route is unexpected, run **Explain** first, then use **Force route** only for diagnosis. A forced route is not a model setting and should not be used to hide incomplete modelling.

When the source answered, two short lines under the route chip say why the fast paths were not used: **Why no aggregate was used** and **Why no pocket was used**, each with the router's reasons in plain words (for example, *Not available at this level of detail* or *Table links could change the rows*). They appear only when the router recorded a reason.

The web Query Panel and Excel query trace show generated SQL and physical route details for models you can author. Viewers and embedded users see the route summary and query timings. When a query combines models, Explain shows each model's generated SQL according to your authoring access to that model.

When the source serves a query because acceleration could change the answer, the route summary names the difference or the behaviour that could not be verified. When complex SQL or time comparisons are answered in separate governed parts, the Execute API reports each part's route and any known last refresh time.

---

## Saving and reusing a query

A query you run often can be saved to the model's **Saved Queries** without retyping it. Give the query a name and an optional description. New saved queries are **personal by default**. The sharing option marks a query **Shared**. A teammate sees it when its SQL or DAX binds under their selected persona and they have unrestricted row access to the deployed model and every model used by its composite measures. The Saved Queries list refreshes when the working context changes. A query whose scope Tessallite cannot verify stays visible to its author.

Saved SQL uses PostgreSQL syntax. Before saving, select PostgreSQL in the editor and adjust the SQL to that syntax. Saving another declared dialect or invalid PostgreSQL SQL is refused. Play uses PostgreSQL even if the editor previously used another dialect; the governed query path still renders the SQL for the model’s source. Existing definitions are never converted by guessing their source dialect.

Select **Play** to open Query Panel and run the saved SQL immediately through the current governed model context.

Select **Run DAX** to run a saved DAX query through the Gateway and see its result tables. The query uses your current model and persona.

Changing or deleting a saved query is governed:

- You may always edit or delete a query **you** created.
- Only the owner can publish a personal query or make a shared query personal again.
- A **Modeller** (or higher) may edit or delete another user's **shared** query if they can see it.
- A Viewer who did not create a query cannot change or delete it — the panel shows the server's message ("Only the query owner or a modeler can modify this saved query") rather than failing silently.

Deleting always asks you to **confirm first**, because a delete cannot be undone.

---

## Scratchpad measures

The **Scratchpad** panel, next to the Query panel in the Toolbelt, holds your own private calculations. A scratchpad measure is just a name and a SQL expression — `SUM(amount) / COUNT(DISTINCT customer_id)`, say — that you can then drop into the Measure Query Panel like any other measure. Nobody else sees your scratchpad measures, and they are not part of the deployed model, so this is the safe place to try an idea out before proposing it as a real measure.

The scratchpad needs a binding verdict before saving an expression. If validation is unavailable, retry the save. Use a name of up to 255 characters without quotation marks. A custom number format is optional and can contain up to 255 characters.

### What happens when you click Save

Before the measure is stored, Tessallite runs your expression past the model to check that everything it mentions actually exists. Three things can happen:

| What you see | What it means | What to do |
|---|---|---|
| The measure appears in the list | The expression checked out against the model | Nothing — go and use it |
| A message naming something in your expression, e.g. *unknown column `custmer_id`* | A real verdict: the expression refers to something the model does not have | Fix the expression. Saving again without changing it will fail the same way |
| *"Your measure was not saved because the query validator could not be reached... Try saving again in a moment."* | Nothing is wrong with your expression — the service that does the checking was momentarily unavailable and could not look at it | Wait a few seconds and click **Save** again |

That third case is worth understanding, because it looks like a failure but it is not a judgement on your work.

### Why Tessallite refuses instead of saving it anyway

It would be easy for Tessallite to shrug and save your measure unchecked. It deliberately does not, and the reason is what happens next if it did.

An expression that does not really work does not announce itself. It does not produce an error in the pivot. It produces a **column full of blanks** — and a column of blanks looks like a genuine answer ("there were no sales in that region"). You would not know to doubt it, because there is nothing on screen to doubt. That is the single worst outcome in a reporting tool: a wrong number wearing the costume of a right one.

Compare the two costs honestly:

- **Save it unchecked:** you are inconvenienced by nothing today, and possibly misled next month, permanently and silently.
- **Refuse to save it:** you are inconvenienced for a few seconds today, you can see exactly why, and you fix it by clicking again.

The second is a much better trade, so that is the one Tessallite makes. Note that only *saving a new measure* is affected — the outage does not touch measures you saved earlier, and it does not stop anyone querying or reporting. Nothing is broken for people reading your dashboards; you simply cannot add a new scratchpad measure until the checker is back.

If the message keeps appearing for more than a couple of minutes, it is not your model — tell your administrator that the query service is unreachable.

---

## Related

- [Measure Query Panel](measure-query-panel.md)
- [Live vs Aggregate](../querying/live-vs-aggregate.md)
- [Configure Row Security](configure-row-security.md)

---

← [Pivot Conditional Formatting](pivot-conditional-formatting.md) | [Home](../index.md) | [Live vs Aggregate →](../querying/live-vs-aggregate.md)
